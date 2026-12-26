from __future__ import annotations

import asyncio
import os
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
        ["git", "diff", "--no-index", "--no-prefix", "--no-renames",
         "--no-ext-diff", "--no-textconv", "--", "a", "b"],
        cwd=tmp_path, capture_output=True,
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
    )
    assert result.returncode == 1, result.stderr.decode()
    return result.stdout.decode(), {name: _fp(a / name)}, {name: _fp(b / name)}


def _fp(path: Path):
    return _fingerprint(path.stat().st_mode, path.read_bytes()) if path.exists() else None


@pytest.mark.parametrize(("before", "after"), [
    (None, b"created\n"),
    (b"before\n", b"after\n"),
    (b"deleted\n", None),
])
def test_undo_reviewed_round_trip_and_idempotent(tmp_path, before, after):
    source = tmp_path.resolve() / "project"
    source.mkdir()
    name = "nested/file.txt"
    patch, base, target = _patch(source.parent, name, before, after)
    path = source / name
    if after is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(after)

    result = asyncio.run(undo_reviewed(source, patch, base, target))

    assert result == {"status": "undone", "conflicts": []}
    assert (path.read_bytes() if path.exists() else None) == before
    assert _fp(path) == base[name]
    assert asyncio.run(undo_reviewed(source, patch, base, target)) == {
        "status": "already_undone", "conflicts": []
    }


def test_undo_rejects_later_manual_edit_and_symlink(tmp_path):
    source = tmp_path.resolve() / "project"
    source.mkdir()
    name = "file"
    patch, base, target = _patch(source.parent, name, b"old\n", b"reviewed\n")
    (source / name).write_bytes(b"later edit\n")
    assert asyncio.run(undo_reviewed(source, patch, base, target))["status"] == "conflict"
    (source / name).unlink()
    outside = tmp_path / "outside"
    outside.write_bytes(b"reviewed\n")
    (source / name).symlink_to(outside)
    assert asyncio.run(undo_reviewed(source, patch, base, target))["status"] == "conflict"
    assert outside.read_bytes() == b"reviewed\n"


def test_undo_rejects_unlisted_and_protected_paths(tmp_path):
    source = tmp_path.resolve() / "project"
    source.mkdir()
    (source / "one").write_bytes(b"new\n")
    patch, base, target = _patch(source.parent, "one", b"old\n", b"new\n")
    assert asyncio.run(undo_reviewed(
        source, patch, base, {**target, "two": None}
    ))["status"] == "conflict"
    protected = ".codex/config"
    assert asyncio.run(undo_reviewed(
        source, patch, {protected: base["one"]}, {protected: target["one"]}
    ))["status"] == "conflict"
    assert (source / "one").read_bytes() == b"new\n"
