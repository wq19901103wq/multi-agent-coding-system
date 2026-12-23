from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path

import pytest

from mac_system.agents import review_diff as module


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    return root


def test_review_diff_combines_index_worktree_add_and_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "redact_text", lambda value: value)
    root = repo(tmp_path)
    (root / "nested").mkdir()
    (root / "nested/edited.txt").write_text("base\n", encoding="utf-8")
    (root / "nested/deleted.txt").write_text("remove me\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    (root / "nested/edited.txt").write_text("staged\n", encoding="utf-8")
    git(root, "add", "nested/edited.txt")
    (root / "nested/edited.txt").write_text("working\n", encoding="utf-8")
    (root / "nested/deleted.txt").unlink()
    (root / "nested/added.txt").write_text("new\n", encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    for name in ("nested/edited.txt", "nested/deleted.txt", "nested/added.txt"):
        source = root / name
        target = snapshot / name
        if source.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())

    result = asyncio.run(module.review_diff(
        root, snapshot, ["nested/edited.txt", "nested/deleted.txt", "nested/added.txt"]))
    assert result["base"] == git(root, "rev-parse", "HEAD")
    assert result["paths"] == ["nested/edited.txt", "nested/deleted.txt", "nested/added.txt"]
    assert "working" in result["diff"] and "staged" not in result["diff"]
    assert "--- a/nested/deleted.txt" in result["diff"]
    assert "+++ /dev/null" in result["diff"]
    assert "--- /dev/null" in result["diff"]
    assert "+++ b/nested/added.txt" in result["diff"]
    assert result["sha256"] == hashlib.sha256(result["diff"].encode()).hexdigest()


def test_review_diff_rejects_stale_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "redact_text", lambda value: value)
    root = repo(tmp_path)
    target = root / "file.txt"
    target.write_text("old\n", encoding="utf-8")
    git(root, "add", "file.txt")
    git(root, "commit", "-qm", "base")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "file.txt").write_text("snapshot\n", encoding="utf-8")
    target.write_text("changed after copy\n", encoding="utf-8")

    with pytest.raises(ValueError, match="stale"):
        asyncio.run(module.review_diff(root, snapshot, ["file.txt"]))


def test_review_diff_rejects_binary_without_echoing_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "redact_text", lambda value: value)
    root = repo(tmp_path)
    (root / "binary.bin").write_bytes(b"base")
    git(root, "add", "binary.bin")
    git(root, "commit", "-qm", "base")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "binary.bin").write_bytes(b"\x00sample")
    (root / "binary.bin").write_bytes(b"\x00sample")

    with pytest.raises(ValueError, match="Binary"):
        asyncio.run(module.review_diff(root, snapshot, ["binary.bin"]))


@pytest.mark.parametrize("case", ["ignored", "symlink", "redacted", "oversize", "protected", "invalid_utf8"])
def test_review_diff_rejects_unsafe_inputs_without_returning_contents(tmp_path, monkeypatch, case):
    root = repo(tmp_path)
    (root / ".gitignore").write_text("ignored.txt\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "-qm", "base")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    name = {"ignored": "ignored.txt", "protected": ".codex/settings"}.get(case, "file.txt")
    content = b"private fixture\n"
    if case == "oversize":
        content += b"a" * (48 * 1024)
    if case == "invalid_utf8":
        content += b"\xff"
    if case == "redacted":
        monkeypatch.setattr(module, "redact_text", lambda text: text.replace("private", "[masked]"))
    for parent in (root, snapshot):
        path = parent / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if case == "symlink":
            path.symlink_to(root / ".gitignore")
        else:
            path.write_bytes(content)
    with pytest.raises(ValueError) as exc:
        asyncio.run(module.review_diff(root, snapshot, [name]))
    assert "private fixture" not in str(exc.value)
