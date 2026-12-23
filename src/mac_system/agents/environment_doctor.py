"""Advisory checks for MAC delegation. Never run repository tools or load project settings."""

import re
import shlex
import shutil
import stat
from pathlib import Path

from mac_system.agents import verification_shell


# Only these constants can appear in a report or a worker instruction.
_MARKERS = {
    "pyproject.toml": "python3", "requirements.txt": "python3", "setup.py": "python3",
    "pytest.ini": "python3", "uv.lock": "uv", "poetry.lock": "poetry",
    "package.json": "node", "package-lock.json": "npm", "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun",
    "Cargo.toml": "cargo", "go.mod": "go", "Gemfile": "bundle",
}
_PYTHON_TOOLS = {"python3", "poetry", "uv"}
_BASE_COMMANDS = {"git", "rg"}
_COMMANDS = {*_BASE_COMMANDS, *_MARKERS.values(), "pytest", "ruff", "mypy", "pip", "jq", "make", "cmake", "tsc", "eslint"}
_MODULES = {"pytest", "pytest_asyncio", "ruff", "mypy", "pydantic", "sqlmodel", "sqlalchemy",
            "jsonschema", "httpx", "fastapi", "requests", "numpy", "pandas", "yaml"}
_CHECKS = _COMMANDS | {"python:" + name for name in _MODULES}


def missing_dependency(command: str, result: dict) -> str | None:
    """Only a failed direct invocation can nominate a check. Never retain the command or log."""
    if result["truncated"] or not result["exit_code"] or not command.strip():
        return None
    program = command.split(maxsplit=1)[0]
    output = result["output"].strip()
    if program in _COMMANDS and result["exit_code"] == 127:
        if re.fullmatch(r"(?:/bin/)?sh: (?:line \d+: |\d+: )?" + re.escape(program)
                        + r": (?:command )?not found", output):
            return program
    if program == "python3" and result["exit_code"] == 1 and output:
        match = re.fullmatch(r"(?:ModuleNotFoundError|(?:.*/)?python3): No module named '?(\w+)'?",
                             output.splitlines()[-1])
        if match and match[1] in _MODULES:
            return "python:" + match[1]
    return None


def _mode(path: Path) -> int:
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return 0


def _missing(commands: set[str], path: str | None = None) -> list[str]:
    return sorted(tool for tool in commands if not shutil.which(tool, path=path))


def preview(root: Path, *, offline: bool, native: bool, learned: tuple[str, ...] = ()) -> dict:
    """Cheap PATH hints for the caller. The native worker may change its environment."""
    try:
        markers = {name: tool for name, tool in _MARKERS.items() if stat.S_ISREG(_mode(root / name))}
        commands = {*_BASE_COMMANDS, *markers.values()}
        if commands & _PYTHON_TOOLS:
            commands.update(("python3", "pytest"))
        if "node" in commands and not commands & {"pnpm", "yarn", "bun"}:
            commands.add("npm")
        report = {"tools_by_file": markers}
        if "node" in commands and not stat.S_ISDIR(_mode(root / "node_modules")):
            report["node_modules"] = "no local directory"
        if offline:
            # A past failure adds a probe, never a verdict. Keep the static baseline separate.
            extra = _CHECKS.intersection(learned) - commands
            if commands & _PYTHON_TOOLS:
                extra.discard("python:pytest")
            report["verify_shell"] = {
                "missing_on_path": _missing(commands | (extra & _COMMANDS), verification_shell.search_path()),
                **({"extra_checks": sorted(extra)} if extra else {}),
            }
        if native:
            report["native_shell"] = {"status": "unverified", "missing_on_launch_path": _missing(commands)}
        return report
    except OSError:
        return {"status": "unknown"}


async def _probe_modules(root: Path, names: list[str], timeout: float) -> dict:
    # One isolated interpreter, fixed code and allowlisted top-level names only.
    # -I excludes the project, PYTHONPATH and user site. find_spec does not import the target.
    command = shlex.join([
        "python3", "-I", "-B", "-c", "import importlib.util, sys\n"
        "for name in sys.argv[1:]: print('found' if importlib.util.find_spec(name) else 'missing')",
        *names,
    ])
    try:
        result = await verification_shell.verify_shell(root, command, min(2.0, timeout))
        values = result["output"].strip().splitlines()
        if (result["exit_code"] == 0 and not result["truncated"] and len(values) == len(names)
                and set(values) <= {"found", "missing"}):
            return dict(zip(names, values))
    except (OSError, ValueError):
        pass
    return dict.fromkeys(names, "unknown")


def _missing_now(shell: dict) -> set[str]:
    missing = set(shell.get("missing_on_path", ()))
    missing.update("python:" + name for name, status in shell.get("python3_modules", {}).items()
                   if status == "missing")
    return missing


async def check_worker(root: Path, *, snapshot: bool, offline: bool, native: bool, timeout: float,
                       learned: tuple[str, ...] = (), repeated: tuple[str, ...] = ()) -> dict:
    """Recheck the actual copy, including after a restart or nested delegation."""
    report = preview(root, offline=offline, native=native, learned=learned)
    if snapshot:
        report["git_metadata"] = "excluded from private copy"
    if not offline and not native:
        report["shell"] = "not requested"
    if "verify_shell" in report:
        shell = report["verify_shell"]
        modules = {key.removeprefix("python:") for key in shell.get("extra_checks", ()) if key.startswith("python:")}
        if _PYTHON_TOOLS.intersection(report["tools_by_file"].values()):
            modules.add("pytest")
        if modules:
            shell["python3_modules"] = await _probe_modules(root, sorted(modules), timeout)
        # History only selects probes. Never repeat an old warning on an inconclusive recheck.
        if recurring := _missing_now(shell).intersection(learned, repeated):
            shell["repeat_warnings"] = sorted(recurring)
    return report


def feedback(report: dict, observed: set[str], *, learned: tuple[str, ...] = (),
             verification_counts: dict[str, int] | None = None) -> dict:
    """Evaluate the extra checks against the fixed checks and subsequent shell failures."""
    shell = report.get("verify_shell", {})
    extra = set(shell.get("extra_checks", ()))
    observed = observed & _CHECKS
    rechecked = (_CHECKS.intersection(learned) | extra) if shell else set()
    if not rechecked and not observed and not verification_counts:
        return {}
    missing = _missing_now(shell)
    modules = shell.get("python3_modules", {})
    # A Python dependency needs a positive probe. A failed or absent probe is not recovery.
    available = {name for name in rechecked if not name.startswith("python:") and name not in missing}
    available.update("python:" + name for name, status in modules.items() if status == "found")
    return {
        "observed_missing": sorted(observed),
        "additional_warnings": sorted(extra & missing),
        "missed": sorted(observed - missing),
        "repeated_after_warning": sorted(observed & missing),
        "resolved": sorted((rechecked & available) - observed),
        **({"verification": {key: verification_counts.get(key, 0) for key in ("passed", "failed", "errors")}}
           if verification_counts is not None else {}),
    }
