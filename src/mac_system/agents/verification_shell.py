"""One offline verification command in a worker's private Git snapshot."""
import asyncio
import os
from pathlib import Path
import signal
import sys
import tempfile

from mac_system.utils.redaction import redact_text


_SEATBELT = "/usr/bin/sandbox-exec"
AVAILABLE = sys.platform == "darwin" and os.access(_SEATBELT, os.X_OK)
_OUTPUT_LIMIT = 32 * 1024
# Pass paths as data, never interpolate user-controlled strings into the profile.
# Even a writer must use write_file. Commands can only write disposable output.
_PROFILE = """
(version 1)
(deny default)
(allow process-exec process-fork sysctl-read)
(allow file-read-metadata (path-ancestors (param "WORK"))
    (path-ancestors (param "BIN")) (path-ancestors (param "SCRATCH")))
(allow file-read-metadata (path-ancestors (param "PYTHON_LIBRARY")))
(allow file-read* file-map-executable
    (literal (param "PYTHON_LIBRARY"))
    (subpath (param "BIN")) (subpath (param "LIB"))
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/System/Library") (subpath "/Library/Developer/CommandLineTools")
    (subpath "/Library/Apple/usr/libexec/oah"))
(allow file-read*
    (subpath (param "WORK")) (literal "/") (literal "/private/var/select/sh")
    (subpath "/System/Volumes/Preboot/Cryptexes/OS")
    (literal "/dev/urandom") (literal "/dev/random"))
(allow file-read* file-write* (subpath (param "SCRATCH")) (literal "/dev/null"))
"""


def search_path() -> str:
    return f"{Path(sys.base_prefix).resolve()}/bin:/usr/bin:/bin"


def _framework_library(prefix: Path) -> Path:
    if prefix.parent.name == "Versions" and prefix.parent.parent.name == "Python.framework":
        library = prefix / "Python"
        # Reject symlinks that leave the interpreter's existing read boundary.
        if library.is_file() and library.resolve() == library:
            return library
    # An inert literal within a directory the profile already permits.
    return prefix / "lib"


async def verify_shell(work: Path, command: str, timeout: float) -> dict:
    if not AVAILABLE or timeout <= 0:
        raise ValueError("Isolated verification unavailable or task expired")
    python = Path(sys.base_prefix).resolve()
    if python == python.parent:
        raise ValueError("Invalid interpreter prefix")
    with tempfile.TemporaryDirectory(prefix="mac-check-") as temp:
        scratch = str(Path(temp).resolve())
        env = {"HOME": scratch, "TMPDIR": scratch, "PATH": search_path(),
               "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
        output = bytearray()
        truncated = False
        try:
            proc = await asyncio.create_subprocess_exec(
                _SEATBELT, "-D", f"WORK={work}", "-D", f"SCRATCH={scratch}",
                "-D", f"BIN={python}/bin", "-D", f"LIB={python}/lib",
                "-D", f"PYTHON_LIBRARY={_framework_library(python)}",
                "-p", _PROFILE, "/bin/sh", "-c", command,
                env=env, cwd=work, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        except OSError as exc:
            raise ValueError("Could not start isolated verification") from exc

        async def collect():
            nonlocal truncated
            while chunk := await proc.stdout.read(8192):
                room = _OUTPUT_LIMIT - len(output)
                output.extend(chunk[:room])
                truncated |= len(chunk) > room
            await proc.wait()

        try:
            await asyncio.wait_for(collect(), timeout)
        except asyncio.TimeoutError as exc:
            raise ValueError("Verification exceeded the task deadline") from exc
        finally:
            # Include children still holding the pipe or running in the background.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            # A full pipe can keep asyncio's wait() pending after SIGKILL.
            if not proc.stdout.at_eof() or proc.returncode is None:
                try:
                    await asyncio.wait_for(collect(), 1)
                except asyncio.TimeoutError:
                    # A detached descendant may still hold a duplicate pipe.
                    pass
        return {"exit_code": proc.returncode, "output": redact_text(output.decode(errors="replace")),
                "truncated": truncated}
