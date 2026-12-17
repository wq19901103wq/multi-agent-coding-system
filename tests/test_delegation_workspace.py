import asyncio
import subprocess
import sys

import pytest

from mac_system.agents.delegation_workspace import check_patches, isolated_workspace, normalize_write_paths


def _git(root, *args, data=None):
    return subprocess.run(["git", *args], cwd=root, input=data, capture_output=True, check=True)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "draft.txt").write_text("staged\n")
    (tmp_path / "old.txt").write_text("old\n")
    (tmp_path / ".gitignore").write_text("ignored\n")
    _git(tmp_path, "add", ".")
    (tmp_path / "draft.txt").write_text("dirty")
    (tmp_path / "extra.txt").write_text("untracked")
    (tmp_path / "ignored").write_text("not shared")
    (tmp_path / ".env").write_text("private")
    (tmp_path / "link").symlink_to(tmp_path)
    return tmp_path


def test_normalize_write_paths():
    assert normalize_write_paths(["src/a.py"]) == ["src/a.py"]
    for paths in ([], ["."], ["./src"], ["a/../b"], ["a//b"], ["src/"],
                  ["src/*"], ["/etc/passwd"], [".GIT/index"], ["x/.env"],
                  ["x/.git/config"], ["a", "A"], ["\u00e9", "e\u0301"]):
        with pytest.raises(ValueError):
            normalize_write_paths(paths)


async def test_read_file_is_paged_and_limited_to_snapshot(repo):
    (repo / "large").write_text("页" * 16384 + "end")
    (repo / "binary").write_bytes(b"abc\x00def")
    (repo / "config").write_text("password=private")
    async with isolated_workspace(repo, []) as work:
        first = await work.read_file("large")
        assert first["content"] == "页" * 16384 and first["next_offset"] == 16384
        last = await work.read_file("large", first["next_offset"])
        assert last["content"] == "end" and last["next_offset"] is None
        assert "private" not in (await work.read_file("config"))["content"]
        (work.path / "scratch").write_text("never inventoried")
        for name in ("binary", "ignored", "scratch", ".env", "../draft.txt", "link/old.txt"):
            with pytest.raises(ValueError):
                await work.read_file(name)
        (work.path / "old.txt").unlink()
        (work.path / "old.txt").symlink_to(repo / "ignored")
        with pytest.raises(OSError):
            await work.read_file("old.txt")


async def test_concurrent_snapshots_return_patches_without_touching_source(repo):
    index = (repo / ".git/index").read_bytes()

    async def edit(label):
        paths = ["draft.txt", "old.txt", "src/new file.py"]
        async with isolated_workspace(repo, paths) as work:
            assert (work.path / "draft.txt").read_text() == "dirty"
            assert (work.path / "extra.txt").read_text() == "untracked"
            for name in ("link", ".git", ".env", "ignored"):
                assert not (work.path / name).exists()
            (work.path / "draft.txt").write_text(label)
            (work.path / "old.txt").unlink()
            (work.path / "src").mkdir()
            (work.path / "src/new file.py").write_text("print('ok')\n")
            patch = await work.patch()
            assert f"+{label}" in patch and "deleted file mode" in patch
            assert "new file mode" in patch
            _git(repo, "apply", "--check", "-", data=patch.encode())
        assert not work.path.exists()

    await asyncio.gather(edit("first"), edit("second"))
    assert (repo / ".git/index").read_bytes() == index
    assert (repo / "draft.txt").read_text() == "dirty"
    assert (repo / "old.txt").exists()
    assert not (repo / "src").exists()


async def test_refuse_unsafe_snapshots_and_patches(repo):
    for path in ["link/draft.txt", "ignored"]:
        with pytest.raises(ValueError):
            async with isolated_workspace(repo, [path]):
                pytest.fail("unsafe write path")
    async with isolated_workspace(repo, ["draft.txt"]) as work:
        assert await work.patch() == ""
        target = work.path / "draft.txt"
        for content, reason in [(b"\0raw", "Binary"), (b"password=private", "Sensitive"),
                                (b"x" * 65536 + b"\0tail", "Binary"),
                                (b"x" * 65536 + b"\npassword=private", "Sensitive")]:
            target.write_bytes(content)
            with pytest.raises(ValueError, match=reason):
                await work.patch()
        target.unlink()
        target.symlink_to(repo / "draft.txt")
        with pytest.raises(ValueError, match="Non-regular"):
            await work.patch()
        target.unlink()
        (work.path / "extra.txt").unlink()
        with pytest.raises(ValueError, match="outside declared"):
            await work.patch()
    assert (repo / "extra.txt").read_text() == "untracked"


async def test_large_patch_is_bounded_even_when_both_file_versions_fit(repo):
    half = b"x" * (8 * 1024 * 1024)
    (repo / "draft.txt").write_bytes(half)
    async with isolated_workspace(repo, ["draft.txt"]) as work:
        (work.path / "draft.txt").write_bytes(half + b"!")
        with pytest.raises(ValueError, match="patch exceeds 16 MiB"):
            await work.patch()


async def test_refuse_non_git_workspace(tmp_path):
    with pytest.raises(ValueError, match="Git working tree"):
        async with isolated_workspace(tmp_path, ["new"]):
            pytest.fail("non-Git project")


async def test_patch_receipt_requires_all_changed_files_and_modes(repo):
    async with isolated_workspace(repo, ["draft.txt", "old.txt", "extra.txt"]) as worker:
        (worker.path / "draft.txt").write_text("new")
        (worker.path / "old.txt").unlink()
        raw = dict(success=True, patch=await worker.patch(), patch_base=worker.base)
    issued = dict(raw, _receipt={})
    assert (await check_patches(repo, [issued]))["status"] == "needs_validation"
    target = issued["_target"]
    assert set(target) == {"draft.txt", "old.txt"} and target["old.txt"] is None
    receipt = {"patch_target": target, "integration": "needs_validation"}

    async def collect():
        item = dict(raw, _receipt=receipt)
        await check_patches(repo, [item])
        assert item["patch"] is None and "_receipt" not in item
        return item["application"]

    _git(repo, "apply", "-", data=raw["patch"].encode())
    (repo / "extra.txt").write_text("unrelated")
    (repo / "old.txt").write_text("restored")
    assert await collect() == "unconfirmed"
    (repo / "old.txt").unlink()
    assert await collect() == "applied"
    receipt["integration"] = "applied"
    draft = repo / "draft.txt"
    draft.chmod(draft.stat().st_mode ^ 0o100)
    assert await collect() == "applied_changed"
    draft.rename(repo / "other")
    (repo / "other").chmod(target["draft.txt"]["mode"])
    draft.symlink_to("other")
    assert await collect() == "applied_changed"


async def test_trial_merge_clean_and_conflicting_patches(repo):
    index = (repo / ".git/index").read_bytes()
    async with isolated_workspace(repo, ["draft.txt", "old.txt"]) as first:
        (first.path / "draft.txt").write_text("new")
        (first.path / "old.txt").unlink()
        edit = dict(success=True, patch=await first.patch(), patch_base=first.base)
    async with isolated_workspace(repo, ["src/new file.py"]) as second:
        (second.path / "src").mkdir()
        (second.path / "src/new file.py").write_text("print(42)\n")
        create = dict(success=True, patch=await second.patch(), patch_base=second.base)
    status = await check_patches(repo, [edit, create])
    assert status["status"] == "needs_validation" and "Test the combined" in status["next_step"]
    assert edit["success"] and create["success"]
    # A repeated hunk cannot be applied twice to the combined tree.
    duplicate = dict(create)
    assert (await check_patches(repo, [create, duplicate]))["status"] == "conflict"
    assert "trial apply failed" in duplicate["error"] and duplicate["patch"] is None
    assert duplicate["conflict_reason"] == "trial_failed" and duplicate["conflicts"] == ["src/new file.py"]
    assert create["success"] and create["patch"] and "conflict_reason" not in create
    assert (repo / "draft.txt").read_text() == "dirty" and (repo / "old.txt").exists()
    assert not (repo / "src").exists() and (repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("change", ["mode", "deleted", "symlink", "directory", "content"])
async def test_base_drift_is_blocked_even_outside_the_hunk(repo, change):
    target = repo / "old.txt"
    target.write_text("old\n" + "line\n" * 30)
    async with isolated_workspace(repo, ["old.txt"]) as work:
        (work.path / "old.txt").write_text("new\n" + "line\n" * 30)
        item = dict(success=True, patch=await work.patch(), patch_base=work.base)
    if change == "mode":
        target.chmod(target.stat().st_mode ^ 0o100)
    elif change == "content":
        target.write_text(target.read_text() + "new unrelated line\n")
        _git(repo, "apply", "--check", "-", data=item["patch"].encode())
    else:
        target.unlink()
        if change == "symlink":
            target.symlink_to(repo / "draft.txt")
        elif change == "directory":
            target.mkdir()
    assert (await check_patches(repo, [item]))["status"] == "conflict"
    assert not item["success"] and item["conflicts"] == ["old.txt"] and item["patch"] is None
    assert item["conflict_reason"] == "source_changed"


async def test_parent_link_replacement_and_missing_base_fail_closed(repo):
    async with isolated_workspace(repo, ["dir/new"]) as work:
        (work.path / "dir").mkdir()
        (work.path / "dir/new").write_text("proposed\n")
        patch = await work.patch()
    (repo / "dir").symlink_to(repo)
    items = [dict(success=True, patch=patch, patch_base=work.base), dict(success=True, patch=patch)]
    assert (await check_patches(repo, items))["status"] == "conflict"
    assert items[0]["conflicts"] == ["dir/new"] and "baseline" in items[1]["error"]
    assert [item["conflict_reason"] for item in items] == ["source_changed", "invalid_base"]
    assert all(item["patch"] is None for item in items)
    assert not (repo / "new").exists()
    missing_project = dict(success=True, patch=patch, patch_base=work.base)
    assert (await check_patches(repo / "gone", [missing_project]))["status"] == "conflict"


async def test_clean_trial_apply_still_requires_cross_file_validation(repo):
    (repo / "source.py").write_text('value = "42"\n')
    (repo / "view.py").write_text('from source import value\nprint("#" + str(value))\n')

    def render(directory):
        return subprocess.run([sys.executable, "-B", "view.py"], cwd=directory, capture_output=True)

    results = []
    for path, content in [("source.py", "value = 42\n"),
                          ("view.py", 'from source import value\nprint("#" + value)\n')]:
        async with isolated_workspace(repo, [path]) as work:
            (work.path / path).write_text(content)
            assert render(work.path).stdout == b"#42\n"
            results.append(dict(success=True, patch=await work.patch(), patch_base=work.base))
    assert (await check_patches(repo, results))["status"] == "needs_validation"
    for item in results:
        _git(repo, "apply", "-", data=item["patch"].encode())
    assert b"TypeError" in render(repo).stderr
    (repo / "view.py").write_text('from source import value\nprint(f"#{value}")\n')
    assert render(repo).stdout == b"#42\n"


async def test_apply_reviewed_mixed_files_preserves_index(repo):
    from mac_system.agents.delegation_workspace import apply_reviewed
    index = (repo / ".git/index").read_bytes()
    async with isolated_workspace(repo, ["old.txt", "draft.txt", "new file.txt"]) as work:
        (work.path / "draft.txt").write_text("")
        (work.path / "old.txt").unlink()
        (work.path / "new file.txt").write_text("added")
        item = dict(patch=await work.patch(), patch_base=work.base, _receipt={})
        assert not work.empty_creations
    await check_patches(repo, [item])
    args = repo, item["patch"], work.base, item["_target"]
    assert await apply_reviewed(*args)
    assert not await apply_reviewed(*args)
    assert (repo / "draft.txt").read_text() == "" and not (repo / "old.txt").exists()
    assert (repo / "new file.txt").read_text() == "added"
    assert (repo / ".git/index").read_bytes() == index


async def test_apply_reviewed_rejects_unsafe_files(repo):
    from mac_system.agents.delegation_workspace import apply_reviewed
    async with isolated_workspace(repo, ["old.txt"]) as work:
        (work.path / "old.txt").write_text("changed")
        item = dict(patch=await work.patch(), patch_base=work.base, _receipt={})
    await check_patches(repo, [item])
    (repo / "outside").hardlink_to(repo / "old.txt")
    assert not await apply_reviewed(repo, item["patch"], work.base, item["_target"])
    assert (repo / "outside").read_text() == "old\n"
    with pytest.raises(ValueError, match="Protected"):
        await apply_reviewed(repo, item["patch"], {".codex/a": None}, {".codex/a": {}})


@pytest.mark.asyncio
async def test_resumed_workspace_requires_same_directory_base_and_allowed_files(repo):
    import shutil
    async with isolated_workspace(repo, ["draft.txt"]) as work:
        checkpoint = work.checkpoint()
        work.write_file("draft.txt", "in progress")
        work.keep_for_restart = True
    try:
        for invalid in (dict(checkpoint, inode=0), dict(checkpoint, other="changed")):
            with pytest.raises(ValueError):
                async with isolated_workspace(repo, ["draft.txt"], checkpoint=invalid):
                    pytest.fail("unexpected access")
        (repo / "draft.txt").write_text("new user edit")
        with pytest.raises(ValueError, match="source changed"):
            async with isolated_workspace(repo, ["draft.txt"], checkpoint=checkpoint):
                pytest.fail("unexpected overwrite")
        assert (repo / "draft.txt").read_text() == "new user edit"
    finally:
        shutil.rmtree(work.path.parent)
