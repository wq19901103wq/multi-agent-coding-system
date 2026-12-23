"""One-shot launchd worker. Run by absolute path with Python -I -S, stdlib only."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager

MANIFEST = "PUBLIC_MANIFEST.json"
MAX_MANIFEST = 4 * 1024 * 1024
CHUNK = 1024 * 1024


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


@contextmanager
def subdirectory(root: int | None, parts):
    directory = os.dup(root) if root is not None else os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if part in ("", ".", ".."):
                raise ValueError("invalid directory")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def regular_file(root: int, name: str):
    # A symlink swap between validation and open must never escape the workspace.
    parts = name.split("/")
    if any(not part or part.startswith(".") or "\x00" in part for part in parts):
        raise ValueError("invalid manifest path")
    with subdirectory(root, parts[:-1]) as directory:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("expected a single regular file")
            yield stream


def entries(root: int) -> dict[str, str]:
    with regular_file(root, MANIFEST) as stream:
        raw = stream.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise ValueError("oversized manifest")
    data = json.loads(raw)
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or not 1 <= len(files) <= 20000:
        raise ValueError("invalid manifest")
    result = {}
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("invalid entry")
        name, digest = entry.get("path"), entry.get("sha256")
        if (not isinstance(name, str) or not name or name in result or name == MANIFEST
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError("invalid entry")
        result[name] = digest
    return result


def run(db: sqlite3.Connection, job_id: str) -> None:
    # A second launch, even after an ambiguous bootstrap response, cannot claim
    # a job already owned by another process or overwrite a terminal result.
    with db:
        now = time.time()
        claimed = db.execute("""
            UPDATE manifest_jobs SET state=CASE WHEN state='cancelling' THEN 'cancelled'
                ELSE 'running' END, pid=?, started=?, heartbeat=?
            WHERE id=? AND pid IS NULL AND state IN ('queued','cancelling')
        """, (os.getpid(), now, now, job_id))
        if not claimed.rowcount:
            return
        job = db.execute("SELECT * FROM manifest_jobs WHERE id=?", (job_id,)).fetchone()

    checked = total = mismatches = 0
    last_update = 0.0

    def checkpoint(state: str = "running", error: str = "") -> bool:
        nonlocal last_update
        with db:
            updated = db.execute("""
                UPDATE manifest_jobs SET checked=?, total=?, mismatches=?, heartbeat=?,
                    state=CASE WHEN state='cancelling' OR NOT EXISTS (
                        SELECT 1 FROM projects WHERE id=manifest_jobs.project_id
                        AND workspace_path=manifest_jobs.workspace AND status!='cancelled'
                    ) THEN 'cancelled' ELSE ? END, error=?
                WHERE id=? AND state IN ('running','cancelling')
                RETURNING state
            """, (checked, total, mismatches, time.time(), state, error, job_id)).fetchone()
        last_update = time.monotonic()
        return bool(updated and updated["state"] == "running")

    if not checkpoint():
        return
    try:
        workspace = Path(job["workspace"])
        if workspace.anchor != "/" or len(workspace.parts) < 2:
            raise ValueError("invalid workspace")
        with subdirectory(None, workspace.parts[1:]) as root:
            files = entries(root)
            total = len(files)
            if not checkpoint():
                return
            for name, expected in files.items():
                digest = hashlib.sha256()
                with regular_file(root, name) as stream:
                    before = os.fstat(stream.fileno())
                    while block := stream.read(CHUNK):
                        digest.update(block)
                        # Give interactive work priority during this pilot (<=64 MiB/s).
                        time.sleep(len(block) / (64 * CHUNK))
                        if time.monotonic() - last_update >= 0.5 and not checkpoint():
                            return
                    after = os.fstat(stream.fileno())
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError("file changed during verification")
                mismatches += digest.hexdigest() != expected
                checked += 1
                if time.monotonic() - last_update >= 0.5 and not checkpoint():
                    return
    except (ValueError, OSError, RecursionError, OverflowError):
        checkpoint("failed", "invalid_or_unreadable_input")
        return
    checkpoint("failed" if mismatches else "succeeded", "mismatch" if mismatches else "")


if __name__ == "__main__":
    with closing(connect(Path(sys.argv[1]))) as connection:
        run(connection, sys.argv[2])
