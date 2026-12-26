"""Private working copies for MCP readers, verification and reviewed edits."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path

from mac_system.core.project_files import _is_public_file
from mac_system.utils.redaction import redact_text


# The size of a tool reply is independent of the private trial/apply budget.
INLINE_PATCH_BYTES = 64 * 1024
_MAX_FILES = 16 * 1024 * 1024
_MAX_PATCH = 16 * 1024 * 1024


def _safe_file(path: Path) -> bool:
    lowered = Path(str(path).casefold())
    return _is_public_file(lowered) and ".ssh" not in lowered.parts


def normalize_write_paths(paths: list[str]) -> list[str]:
    """Accept exact project-relative names. Treat macOS aliases as duplicates."""
    if not isinstance(paths, list) or not paths:
        raise ValueError("workspace_write requires explicit write_paths")
    keys = set()
    for name in paths:
        if (not isinstance(name, str) or not name or name != name.strip()
                or not name.isprintable() or any(c in name for c in "\\:*?[]")):
            raise ValueError("Expected an exact project-relative file path")
        path = Path(name)
        if (not path.parts or path.is_absolute() or ".." in path.parts
                or path.as_posix() != name or not _safe_file(path)):
            raise ValueError("Unsafe write path")
        key = unicodedata.normalize("NFC", name).casefold()
        if key in keys:
            raise ValueError("Duplicate write path")
        keys.add(key)
    return list(paths)


def _copy_project(source: Path, dest: Path, paths: list[str]) -> None:
    # Copy actual working bytes, including dirty and newly created source files.
    # No checkout, index refresh, hooks or refs in the user's repository.
    source = source.resolve(strict=True)
    for name in paths:
        target = source / name
        if target.resolve() != target or (target.exists() and not target.is_file()):
            raise ValueError("Write path must be a regular file without symlinks")
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files",
         "-z", "--cached", "--others", "--exclude-standard", "--deduplicate", "--", "."],
        cwd=source, capture_output=True, timeout=30,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    if result.returncode:
        raise ValueError("A private snapshot requires a readable Git working tree")
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        name = Path(os.fsdecode(raw))
        src = source / name
        if (name.is_absolute() or ".." in name.parts or not _safe_file(name)
                or src.resolve() != src or not src.is_file()):
            continue
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, target, follow_symlinks=False)
    if any((source / name).exists() and not (dest / name).exists() for name in paths):
        raise ValueError("An existing write path is excluded from the Git snapshot")


def _inventory(root: Path, declared: set[str]) -> tuple[dict, dict]:
    """Keep the baseline outside the worker's filesystem."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Invalid working copy")
    owned, other = {}, {}
    remaining = _MAX_FILES
    for item in root.rglob("*"):
        name = item.relative_to(root)
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Non-regular file in working copy")
        if name.as_posix() in declared:
            remaining -= info.st_size
            if remaining < 0:
                raise ValueError("Declared files exceed 16 MiB")
            owned[name] = (info.st_mode, item.read_bytes())
        else:
            digest = hashlib.sha256()
            with item.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            other[name] = (info.st_mode, digest.digest())
    return owned, other


@contextmanager
def _open_source(root: Path, name: Path):
    """Read a live caller file without following a replaced directory or leaf."""
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        try:
            for part in name.parts[:-1]:
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(name.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            yield None
            return
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield info, stream


def _fingerprint(mode: int, content: bytes) -> dict:
    return {"mode": stat.S_IMODE(mode), "sha256": hashlib.sha256(content).hexdigest()}


class _WorkingCopy:
    keep_for_restart = False
    reopened = False

    def __init__(self, directory: Path, workspace: Path, paths: list[str], parent: _WorkingCopy | None):
        self.path = directory / "work"
        self.path.mkdir()
        self._declared = set(paths)
        if parent is None:
            _copy_project(workspace, self.path, paths)
        else:
            parent._fork(self.path)
        self._before, self._other = _inventory(self.path, self._declared)
        self.empty_creations: list[str] = []
        self.base: dict[str, dict | None] = {name: None for name in paths}
        self.base.update({str(name): _fingerprint(*entry) for name, entry in self._before.items()})

    def checkpoint(self) -> dict:
        """Only host-owned fingerprints go in SQLite. Unsubmitted edits stay private."""
        info = self.path.parent.stat()
        digest = hashlib.sha256()
        for name, (mode, content_hash) in sorted(self._other.items()):
            digest.update(os.fsencode(name) + b"\0" + mode.to_bytes(4, "big") + content_hash)
        return {"directory": str(self.path.parent), "device": info.st_dev, "inode": info.st_ino,
                "base": self.base, "other": digest.hexdigest()}

    @classmethod
    def reopen(cls, saved: dict, source: Path, paths: list[str]) -> _WorkingCopy:
        """Rebuild the *original* diff base, never treating a draft as the baseline."""
        directory = Path(saved["directory"])
        info = directory.lstat()
        if (directory.parent != Path(tempfile.gettempdir()).resolve()
                or not directory.name.startswith(("mac-write-", "mac-read-"))
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or (info.st_dev, info.st_ino) != (saved["device"], saved["inode"])):
            raise ValueError("Private worker directory changed during restart")
        copy = cls.__new__(cls)
        copy.reopened = True
        copy.path = directory / "work"
        copy._declared = set(paths)
        copy.empty_creations = []
        copy.base = saved["base"]
        copy._before = {}
        if set(copy.base) != copy._declared or _stage_base(source, None, copy.base, originals=copy._before):
            raise ValueError("Worker source changed during restart")
        _, copy._other = _inventory(copy.path, copy._declared)
        if copy.checkpoint() != saved:
            raise ValueError("Changes outside declared write_paths during restart")
        return copy

    async def read_file(self, path: str, offset: int = 0) -> dict:
        """Read a bounded UTF-8 excerpt of an inventoried snapshot file."""
        return await _offload(self._read_file, path, offset)

    def _read_file(self, path: str, offset: int) -> dict:
        name = Path(normalize_write_paths([path])[0])
        if path not in self._declared and name not in self._other:
            raise ValueError("File outside the private snapshot")
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid character offset")
        with _open_source(self.path, name) as source:
            if source is None:
                raise ValueError("File missing from the private snapshot")
            info, stream = source
            if info.st_nlink != 1 or info.st_size > _MAX_FILES:
                raise ValueError("Expected a private regular file within the size limit")
            try:
                text = stream.read(_MAX_FILES + 1).decode("utf-8")
            except UnicodeError:
                raise ValueError("Expected a UTF-8 file") from None
        if "\x00" in text:
            raise ValueError("Binary file")
        text = redact_text(text)
        end = offset + 16384
        return {"path": path, "content": text[offset:end],
                "next_offset": end if len(text) > end else None}

    def write_file(self, path: str, content: str, old_text: str | None = None) -> dict:
        """Bounded UTF-8 edit in this worker's private copy, never the checkout."""
        if path not in self._declared:
            raise ValueError("File outside declared write_paths")
        name = Path(path)
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(self.path, flags)
            stack.callback(os.close, parent)
            for component in name.parts[:-1]:
                try:
                    os.mkdir(component, dir_fd=parent)
                except FileExistsError:
                    pass
                parent = os.open(component, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            mode = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if old_text is None:
                mode |= os.O_CREAT
            with os.fdopen(os.open(name.name, mode, 0o644, dir_fd=parent), "r+b") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Expected a private regular file")
                if old_text is not None:
                    original = stream.read(_MAX_FILES + 1).decode("utf-8")
                    if info.st_size > _MAX_FILES or original.count(old_text) != 1:
                        raise ValueError("Expected one exact match for old_text")
                    content = original.replace(old_text, content, 1)
                data = content.encode("utf-8")
                if len(data) > _MAX_FILES:
                    raise ValueError("File too large")
                stream.seek(0)
                stream.write(data)
                stream.truncate()
        return {"path": path, "bytes": len(data)}

    def _fork(self, dest: Path) -> None:
        # Private copies have no Git metadata. Inherit the original allowlist
        # plus the parent's declared creations, never arbitrary scratch files.
        for name in self._other.keys() | {Path(p) for p in self._declared}:
            with _open_source(self.path, name) as source:
                if source is None:
                    continue
                info, stream = source
                if info.st_nlink != 1:
                    raise ValueError("Hard link in parent working copy")
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as output:
                    shutil.copyfileobj(stream, output)
                target.chmod(info.st_mode & 0o777)

    async def patch(self) -> str:
        return await _offload(self._patch)

    def _patch(self) -> str:
        after, other = _inventory(self.path, self._declared)
        if other != self._other:
            raise ValueError("Changes outside declared write_paths")
        added = after.keys() - self._before.keys()
        self.empty_creations = (
            sorted(map(str, added)) if added and not any(after[p][1] for p in added)
            and all(after.get(p) == old for p, old in self._before.items()) else []
        )
        # Git supplies apply-compatible modes, deletions and missing final newlines.
        # Bound reads even for unexpectedly large/generated diffs.
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as output:
            directory = Path(temp)
            for side, files in (("a", self._before), ("b", after)):
                (directory / side).mkdir()
                for name, (mode, content) in files.items():
                    target = directory / side / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    target.chmod(mode & 0o777)
            result = subprocess.run(
                ["git", "diff", "--no-index", "--no-prefix", "--no-renames",
                 "--no-ext-diff", "--no-textconv", "--", "a", "b"],
                cwd=directory, stdout=output, stderr=subprocess.DEVNULL, timeout=30,
                env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                     "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(directory.parent)},
            )
            if result.returncode not in (0, 1):
                raise ValueError("Could not build delegation patch")
            output.seek(0)
            data = output.read(_MAX_PATCH + 1)
        if len(data) > _MAX_PATCH:
            raise ValueError("Delegation patch exceeds 16 MiB")
        if b"\nBinary files " in data or b"\0" in data:
            raise ValueError("Binary delegation patch is unsupported")
        patch = data.decode("utf-8")
        if redact_text(patch) != patch or "PRIVATE KEY-----" in patch:
            raise ValueError("Sensitive content detected in delegation patch")
        return patch


def _stage_base(source: Path, dest: Path | None, base: dict, *, originals=None) -> list[str]:
    """Compare declared files safely. Stage only when a trial tree is requested."""
    conflicts = []
    remaining = _MAX_FILES
    for path, expected in base.items():
        try:
            with _open_source(source, Path(path)) as current:
                if current is None:
                    if expected is not None:
                        conflicts.append(path)
                    continue
                info, stream = current
                if expected is None or info.st_size > remaining or (dest is None and info.st_nlink != 1):
                    conflicts.append(path)
                    continue
                content = stream.read(remaining + 1)
                remaining -= len(content)
                if remaining < 0 or _fingerprint(info.st_mode, content) != expected:
                    conflicts.append(path)
                    continue
                if originals is not None:
                    originals[Path(path)] = (info.st_mode, content)
                if dest is None:
                    continue
                target = dest / path
                target.parent.mkdir(parents=True, exist_ok=True)
                # Never reset an earlier patch's changes if a path is repeated.
                with target.open("xb") as output:
                    output.write(content)
                target.chmod(info.st_mode & 0o777)
        except (OSError, ValueError):
            conflicts.append(path)
    return conflicts


def _patch_target(dest: Path, base: dict) -> dict:
    """Fingerprint just the files changed by Git in the private trial tree."""
    target = {}
    for path, before in base.items():
        with _open_source(dest, Path(path)) as current:
            after = None
            if current is not None:
                info, stream = current
                after = _fingerprint(info.st_mode, stream.read(_MAX_FILES + 1))
            if after != before:
                target[path] = after
    return target


def _trial_apply(dest: Path, patch: str, *, only=(), reverse=False) -> bool:
    try:
        result = subprocess.run(
            ["git", "apply", "--no-index", "--whitespace=nowarn",
             *(["--reverse"] if reverse else []),
             *("--include=" + path for path in only), "-"],
            cwd=dest, input=patch.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(dest.parent)},
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _check_patches(source: Path, results: list[dict]) -> dict:
    # Called with the entire batch still reserved, including on a cached reply.
    # Git applies each patch atomically to the same throwaway tree. No checkout,
    # index, hooks, project commands or user files are modified.
    blocked = False
    with tempfile.TemporaryDirectory(prefix="mac-integrate-") as temp:
        dest = Path(temp).resolve()
        for item in results:
            if not item.get("patch"):
                continue
            receipt = item.pop("_receipt", None)
            base = item.get("patch_base") or {}
            try:
                normalize_write_paths(list(base))
            except ValueError:
                blocked = True
                item.update(success=False, patch=None, conflict_reason="invalid_base",
                            error="Invalid or missing patch baseline. Regenerate this task.")
                continue
            # A successful private trial is not delivery. Only a later collection
            # may compare against a previously issued patch, never a worker claim.
            target = (receipt or {}).get("patch_target") or {}
            previous = (receipt or {}).get("integration")
            confirmed = previous in ("applied", "applied_changed")
            if target and target.keys() <= base.keys():
                changes = _stage_base(source, None, target)
                if not changes:
                    item.update(application="applied", patch=None)
                    continue
            else:
                changes = (receipt or {}).get("conflicts") or list(base)
            # Never offer a known applied patch again, even after a full revert.
            if confirmed or previous == "unconfirmed":
                conflicts = changes
            else:
                conflicts = _stage_base(source, dest, base)
            if not conflicts and _trial_apply(dest, item["patch"]):
                if receipt is None:
                    continue
                if target:
                    item["changed_files"] = list(target)
                    continue
                try:
                    target = _patch_target(dest, base)
                except (ValueError, OSError):
                    target = {}
                if target:
                    item["_target"] = target
                    item["changed_files"] = list(target)
                    continue
            error = "Source changed or is unsafe" if conflicts else "Combined trial apply failed"
            if conflicts and (target or previous in ("legacy", "unconfirmed") or confirmed):
                item["application"] = "applied_changed" if confirmed else "unconfirmed"
                error = ("Previously applied, current files differ or cannot be checked" if confirmed
                         else "Cannot confirm application after file changes or unsafe paths")
                if target:
                    conflicts = changes
            blocked = True
            item.update(success=False, patch=None, conflicts=conflicts or list(base or {}),
                        conflict_reason="source_changed" if conflicts else "trial_failed",
                        error=f"{error}. Reconcile against current files before retrying.")
    if results and all(item.get("application") == "applied" for item in results):
        return {"status": "applied", "next_step": "Changes already present. Do not reapply. Verify combined changes."}
    return {
        "status": "conflict" if blocked else "needs_validation",
        "next_step": "Reconcile conflicts. Review full result, then apply by task_name and patch_id if provided. "
                     "After manual application of a background patch, recollect before editing. Test the combined changes.",
    }


async def check_patches(source: Path, results: list[dict]) -> dict:
    return await _offload(_check_patches, source, results)


def _apply_reviewed(source: Path, patch: str, base: dict, target: dict) -> bool:
    """Only MAC-generated, trialed diffs. Don't touch the index or Git metadata."""
    normalize_write_paths(list(base))
    if not target or not target.keys() <= base.keys():
        raise ValueError("Missing delivery receipt")
    if any(set(Path(p.casefold()).parts) & {".agents", ".codex", ".aws"} for p in target):
        raise ValueError("Protected path. Review manually.")
    if source.resolve(strict=True) != source or _stage_base(source, None, base):
        return False
    return _trial_apply(source, patch, only=target)


async def apply_reviewed(source: Path, patch: str, base: dict, target: dict) -> bool:
    return await _offload(_apply_reviewed, source, patch, base, target)


def _undo_reviewed(source: Path, patch: str, base: dict, target: dict) -> dict:
    """Only reverse changes still identical to the applied receipt. Leave other declared files alone."""
    paths = normalize_write_paths(list(base))

    def conflict(names):
        return {"status": "conflict", "conflicts": sorted(names)}

    if (not isinstance(target, dict) or not target or not target.keys() <= base.keys()
            or not isinstance(patch, str) or len(patch.encode()) > _MAX_PATCH
            or source.resolve(strict=True) != source):
        return conflict(paths)
    if any(set(Path(p.casefold()).parts) & {".agents", ".codex", ".aws"} for p in target):
        return conflict(target)
    original = {name: base[name] for name in target}
    if any(original[p] == target[p] for p in target):
        return conflict(target)
    # Reuse the same no-follow reads, link checks, byte bounds and mode hashes as forward apply.
    if changed := _stage_base(source, None, target):
        if not _stage_base(source, None, original):
            return {"status": "already_undone", "conflicts": []}
        return conflict(changed)
    with tempfile.TemporaryDirectory(prefix="mac-undo-") as temp:
        trial = Path(temp).resolve()
        if (_stage_base(source, trial, target) or not _trial_apply(trial, patch, only=target, reverse=True)
                or _stage_base(trial, None, original)):
            return conflict(target)
    if changed := _stage_base(source, None, target):
        return conflict(changed)
    if not _trial_apply(source, patch, only=target, reverse=True):
        return conflict(target)
    if changed := _stage_base(source, None, original):
        return conflict(changed)
    return {"status": "undone", "conflicts": []}


async def undo_reviewed(source: Path, patch: str, base: dict, target: dict) -> dict:
    return await _offload(_undo_reviewed, source, patch, base, target)


async def _offload(fn, *args):
    # A cancelled coroutine must not race directory cleanup with a live copy.
    work = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await work
        raise


@asynccontextmanager
async def isolated_workspace(workspace: Path, write_paths: list[str], *, parent: _WorkingCopy | None = None,
                             checkpoint: dict | None = None):
    paths = normalize_write_paths(write_paths) if write_paths else []
    copy = None
    if checkpoint:
        copy = await _offload(_WorkingCopy.reopen, checkpoint, parent.path if parent else workspace, paths)
        directory = copy.path.parent
    else:
        directory = Path(tempfile.mkdtemp(prefix="mac-write-" if paths else "mac-read-")).resolve()
    try:
        if copy is None:
            copy = await _offload(_WorkingCopy, directory, workspace, paths, parent)
        yield copy
    finally:
        if not copy or not copy.keep_for_restart:
            await asyncio.to_thread(shutil.rmtree, directory)
