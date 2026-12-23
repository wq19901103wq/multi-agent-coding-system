"""Bounded, read-only diff between HEAD and an isolated snapshot."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import subprocess
from pathlib import Path

from mac_system.agents.delegation_workspace import _open_source, normalize_write_paths
from mac_system.utils.redaction import redact_text

_MAX_DIFF = 48 * 1024
_MAX_FILE = 48 * 1024
_MAX_FILES = 32
_TIMEOUT = 15


def _git(source: Path, args: list[str], *, limit: int = 4096) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"})
    try:
        result = subprocess.run(["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *args], cwd=source,
                                capture_output=True, timeout=_TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Unable to read the Git baseline") from None
    if result.returncode or len(result.stdout) > limit:
        raise ValueError("Unable to read the Git baseline")
    return result.stdout


def _read_regular(root: Path, name: Path) -> bytes | None:
    try:
        with _open_source(root, name) as opened:
            if opened is None:
                return None
            info, stream = opened
            if info.st_nlink != 1 or info.st_size > _MAX_FILE:
                raise ValueError("Unsafe or oversized diff input")
            data = stream.read(_MAX_FILE + 1)
            if len(data) > _MAX_FILE or b"\0" in data:
                raise ValueError("Binary or oversized diff input")
            data.decode("utf-8")
            return data
    except (OSError, UnicodeError):
        raise ValueError("Unsafe diff input") from None


def _review_diff(source: Path, snapshot: Path, paths: list[str]) -> dict:
    source = Path(source)
    snapshot = Path(snapshot)
    try:
        root = source.resolve(strict=True)
        if not root.is_dir() or source != root:
            raise ValueError("Source must be a resolved Git worktree directory")
        top = Path(os.fsdecode(_git(root, ["rev-parse", "--show-toplevel"]).removesuffix(b"\n"))).resolve(strict=True)
        if top != root:
            raise ValueError("Source must be the Git worktree root")
        head = _git(root, ["rev-parse", "--verify", "HEAD^{commit}"]).decode("ascii").strip()
        if len(head) not in (40, 64) or any(c not in "0123456789abcdef" for c in head):
            raise ValueError("Invalid Git baseline")
        names = normalize_write_paths(paths)
        if len(names) > _MAX_FILES:
            raise ValueError("Too many diff paths")
        snap = snapshot.resolve(strict=True)
        if not snap.is_dir() or snapshot.is_symlink() or (snap / ".git").exists():
            raise ValueError("Invalid isolated snapshot")
        chunks: list[str] = []
        for name in names:
            rel = Path(name)
            if any(part.casefold() in {".git", ".agents", ".codex", ".aws", ".ssh"} for part in rel.parts):
                raise ValueError("Protected diff path")
            # Reject ignored paths, including untracked ignored files, without consulting filters.
            ignored = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "check-ignore", "--quiet", "--no-index", "--", name],
                cwd=root, capture_output=True, timeout=_TIMEOUT,
                env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1",
                     "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0"})
            if ignored.returncode == 0:
                raise ValueError("Ignored diff path")
            if ignored.returncode != 1:
                raise ValueError("Unable to check diff path")
            # Resolve the committed blob directly; no checkout, index refresh or filters.
            entry = _git(root, ["ls-tree", "-z", head, "--", name], limit=8192)
            base = None
            if entry:
                record = entry.rstrip(b"\0").split(b"\t", 1)
                if len(record) != 2 or os.fsdecode(record[1]) != name:
                    raise ValueError("Invalid Git tree entry")
                metadata = record[0].split()
                if len(metadata) != 3 or metadata[0] not in (b"100644", b"100755") or metadata[1] != b"blob":
                    raise ValueError("Links and special Git entries are unsupported")
                oid = metadata[2].decode("ascii")
                if int(_git(root, ["cat-file", "-s", oid])) > _MAX_FILE:
                    raise ValueError("Oversized baseline")
                base = _git(root, ["cat-file", "blob", oid], limit=_MAX_FILE)
                if b"\0" in base:
                    raise ValueError("Binary diff input")
                base.decode("utf-8")
            current = _read_regular(snap, rel)
            if _read_regular(root, rel) != current:
                raise ValueError("Snapshot is stale")
            if current is None and base is None:
                continue
            if current == base:
                continue
            old = [] if base is None else base.decode("utf-8").splitlines(keepends=True)
            new = [] if current is None else current.decode("utf-8").splitlines(keepends=True)
            file_diff = list(difflib.unified_diff(
                old, new, fromfile="a/" + name if base is not None else "/dev/null",
                tofile="b/" + name if current is not None else "/dev/null"))
            chunks.extend(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                          for line in file_diff)
            if sum(len(part.encode("utf-8")) for part in chunks) > _MAX_DIFF:
                raise ValueError("Diff exceeds 48 KiB")
        diff = "".join(chunks)
        if not diff:
            raise ValueError("No effective diff")
        if redact_text(diff) != diff:
            raise ValueError("Sensitive content detected in diff")
        encoded = diff.encode("utf-8")
        if len(encoded) > _MAX_DIFF:
            raise ValueError("Diff exceeds 48 KiB")
        return {"base": head, "paths": names, "diff": diff,
                "sha256": hashlib.sha256(encoded).hexdigest()}
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ValueError("Unable to create a safe diff") from None


async def review_diff(source: Path, snapshot: Path, paths: list[str]) -> dict:
    return await asyncio.wait_for(
        asyncio.to_thread(_review_diff, source, snapshot, paths), timeout=_TIMEOUT * 2 + 2
    )
