from __future__ import annotations

import asyncio
import stat
import subprocess
from pathlib import Path

import pytest

from mac_system.agents.delegation_workspace import _fingerprint, undo_reviewed


def _patch(tmp_path: Path, name: str, before: bytes | None, after: bytes | None):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    if before is not None:
        (a / name).parent.mkdir(parents=True, exist_ok=True)
        (a / name).write_bytes(before)
    if after is not None:
        (b / name).parent.mkdir(parents=True, exist_ok=True)
        (b / name).write_bytes(after)
    result = subprocess.run(
        ["git", "diff", "--no-index", "--no-prefix", "--no-renames", "--", "a", "b"],
        cwd=tmp_path, capture_output=True,
    )
    assert result.returncode == 1
    return result.stdout.decode()


def _fp(data: bytes | None):
    return None if data is None else _fingerprint(stat.S_IFREG | 0o644, data)


@pytest.mark.parametrize(("before", "after"), [
    (None, b"created\n"),
    (b"before\n", b"after\n"),
    (b"deleted\n", None),
])
def test_undo_reviewed_round_trip_and_idempotent(tmp_path, before, after):
    source = tmp_path / "project"
    source.mkdir()
    name = "nested/file.txt"
    patch = _patch(tmp_path, name, before, after)
    path = source / name
    if after is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(after)
    base, target = {name: _fp(before)}, {name: _fp(after)}

    result = asyncio.run(undo_reviewed(source, patch, base, target))

    assert result == {"status": "undone", "conflicts": []}
    assert (path.read_bytes() if path.exists() else None) == before
    assert asyncio.run(undo_reviewed(source, patch, base, target)) == {
        "status": "already_undone", "conflicts": []
    }


def test_undo_rejects_later_manual_edit_and_symlink(tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    patch = _patch(tmp_path, "file", b"old\n", b"reviewed\n")
    name = "file"
    base, target = {name: _fp(b"old\n")}, {name: _fp(b"reviewed\n")}
    (source / name).write_bytes(b"later edit\n")
    assert asyncio.run(undo_reviewed(source, patch, base, target))["status"] == "conflict"
    (source / name).unlink()
    outside = tmp_path / "outside"
    outside.write_bytes(b"reviewed\n")
    (source / name).symlink_to(outside)
    assert asyncio.run(undo_reviewed(source, patch, base, target))["status"] == "conflict"
    assert outside.read_bytes() == b"reviewed\n"


def test_undo_rejects_unlisted_and_protected_paths(tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    (source / "one").write_bytes(b"new\n")
    patch = _patch(tmp_path, "one", b"old\n", b"new\n")
    assert asyncio.run(undo_reviewed(
        source, patch, {"one": _fp(b"old\n")}, {"one": _fp(b"new\n"), "two": None}
    ))["status"] == "conflict"
    protected = ".codex/config"
    assert asyncio.run(undo_reviewed(
        source, patch, {protected: _fp(b"old\n")}, {protected: _fp(b"new\n")}
    ))["status"] == "conflict"
    assert (source / "one").read_bytes() == b"new\n"
