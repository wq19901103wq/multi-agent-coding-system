"""Opt-in review, patch undo and completion groups on the shared MAC dispatch path."""

import asyncio
import hashlib
import json
import subprocess

import pytest

from mac_system.agents.root_runtime import ToolContext
from mac_system.core.delegation import DispatchRecovery, restored_call
from mac_system.models import Project
from tests.test_root_agent import _dispatch_fixture, _job, root_context as root_context


@pytest.mark.asyncio
async def test_review_paths_deliver_only_selected_diff_and_keep_receipt(root_context):
    session, engine = root_context
    calls = []

    async def run(name, system_prompt, task_prompt, worktree, **kwargs):
        calls.append((system_prompt, task_prompt, worktree))
        return "review complete"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    engine.runtime.providers["new_worker"].delegation_tools = ("read_files",)
    selected = workspace / "selected.txt"
    selected.write_text("old line\n")
    subprocess.run(["git", "add", "selected.txt"], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "base"], cwd=workspace, check=True)
    selected.write_text("new line\n")
    (workspace / "other.txt").write_text("excluded change\n")
    job = dict(_job("inspect", "new_worker"), review_paths=["selected.txt"])
    with pytest.raises(ValueError, match="read_files"):
        await send("missing", job, action="start")
    job["requires"] = ["read_files"]
    with pytest.raises(ValueError, match="read_only"):
        await send("write", dict(job, access="workspace_write", write_paths=["selected.txt"]), action="start")
    await send("review", job, action="start")
    reply = await send("get", action="result", task_name="inspect", wait_seconds=5)
    assert reply["success"], reply
    system, prompt, copy = calls[0]
    assert copy != workspace and "new line" not in system and "excluded change" not in prompt
    evidence = json.loads(prompt.splitlines()[-1])
    diff = evidence.pop("diff")
    assert "-old line" in diff and "+new line" in diff
    assert hashlib.sha256(diff.encode()).hexdigest() == evidence["sha256"]
    row = engine.store.get_agent("proj-root", "inspect")
    assert evidence == reply["results"][0]["review"] == row.result["review"]
    assert row.objective == job["message"] and "new line" not in str(row.result) + str(reply)
    assert restored_call(row)["review_paths"] == ["selected.txt"]
    plain = await send("plain", _job("plain", "new_worker"))
    assert "review" not in plain["results"][0] and calls[-1][1] == "Perform plain"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["same", "later", "manual", "other_thread"])
async def test_undo_requires_actual_mac_write_and_same_project_session(root_context, mode):
    session, engine = root_context

    async def run(name, worktree, **kwargs):
        (worktree / "file").write_text("after\n")
        return "done"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    project = session.get(Project, "proj-root")
    history = engine.store.begin_turn(project.id, user_request="edit").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    path = workspace / "file"
    path.write_text("before\n")
    await send("launch", _job("edit", "new_worker", "file", "unused"), action="start")
    reply = await send("get", action="result", task_name="edit", wait_seconds=5)
    patch_id = reply["results"][0]["patch_id"]
    args = dict(task_name="edit", patch_id=patch_id)
    if mode == "manual":
        path.write_text("after\n")
    applied = await send("accept", action="apply", **args)
    assert applied["application"] == "applied" and path.read_text() == "after\n"
    if mode in ("later", "other_thread"):
        thread = "other" if mode == "other_thread" else "thread"
        engine.store.set_native_thread(project.id, thread)
        engine.store.set_turn(project.id, turn_id="later", status="running")
        _, dispatch = engine._delegation_tools(project)

        def send(call_id, **kwargs):
            return dispatch.handler(kwargs, ToolContext(thread, "later", call_id, dispatch.name))

    preview = dict(task_name="edit", action="undo_preview")
    if mode in ("manual", "other_thread"):
        with pytest.raises(ValueError, match="matching MAC-applied"):
            await send("preview", **preview)
        assert path.read_text() == "after\n"
        return

    with pytest.raises(ValueError, match="undo_preview"):
        await send("no-preview", action="undo", **args)
    receipt = await send("preview", **preview)
    assert receipt["changed_files"] == ["file"] and receipt["patch_id"] == patch_id
    with pytest.raises(ValueError, match="mismatch"):
        await send("invalid", action="undo", task_name="edit", patch_id="0" * 64)
    path.write_text("my later edit\n")
    conflict = await send("changed", action="undo", **args)
    assert conflict["conflicts"] == ["file"] and path.read_text() == "my later edit\n"
    path.write_text("after\n")
    (workspace / "unused").write_text("unrelated\n")
    assert (await send("restore", action="undo", **args))["application"] == "undone"
    assert path.read_text() == "before\n" and (workspace / "unused").read_text() == "unrelated\n"
    assert (await send("again", action="undo", **args))["application"] == "already_undone"
    if mode == "same":
        replay = await send("replay", action="apply", **args)
        assert not replay["success"] and replay["application"] == "undone"
        result = await send("get-again", action="result", task_name="edit")
        assert result["integration"]["status"] == "undone" and not result["results"][0]["patch"]
    else:
        recovery = DispatchRecovery("thread", history)
        _, dispatch = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", "later")
        try:
            result = await send("after-restart", action="result", task_name="edit")
            assert result["integration"]["status"] == "undone" and not result["results"][0]["patch"]
        finally:
            await recovery.close()
    assert path.read_text() == "before\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["success", "failure", "cancel", "collected"])
async def test_notify_all_waits_only_for_siblings_and_does_not_replay(root_context, monkeypatch, ending):
    session, engine = root_context
    gate = asyncio.Event()
    notices = []

    async def run(name, task_prompt, **kwargs):
        if task_prompt == "Perform last":
            await gate.wait()
            if ending == "failure":
                raise RuntimeError("failed")
        return "ok"

    async def receive(thread, turn, message):
        notices.append(json.loads(message.splitlines()[-2]))

    _dispatch_fixture(root_context, "codex", run)
    active = ending != "success"
    if active:
        monkeypatch.setattr(engine, "_completion_recipient", lambda project_id: receive)
    roster, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
    owned = set()
    ctx = ToolContext("thread", "turn", "start", dispatch.name, owned)
    names = ["first", "last"]
    jobs = [_job(n, "new_worker") for n in names]
    await dispatch.handler({"action": "start", "tasks": jobs, "notify_when": "all"}, ctx)
    tasks = set(owned)
    try:
        # Observe actual task completion without collecting its result or querying status.
        done, _ = await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert done and "completion_notices" not in roster.handler({}, ctx)
        assert not notices
        group = [restored_call(engine.store.get_agent("proj-root", n))["notification_group"] for n in names]
        assert group[0] and group[0] == group[1]
        if ending == "collected":
            await dispatch.handler({"action": "result", "task_name": "first"}, ctx)
        if ending == "cancel":
            await dispatch.handler({"action": "cancel", "task_name": "last"}, ctx)
        if not active:
            other = set()
            ctx2 = ToolContext("thread", "turn", "other", dispatch.name, other)
            await dispatch.handler({"action": "start", "tasks": [_job("independent", "new_worker")]}, ctx2)
            await asyncio.wait_for(asyncio.gather(*other), 5)
            assert roster.handler({}, ctx)["completion_notices"] == [
                {"task_name": "independent", "status": "completed"}]
    finally:
        gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
    if not active:
        notices.append(roster.handler({}, ctx)["completion_notices"])
    expected = [{"task_name": "first", "status": "completed"}] if ending != "collected" else []
    if ending != "cancel":
        expected.append({"task_name": "last", "status": "failed" if ending == "failure" else "completed"})
    assert notices == [expected]
    assert "completion_notices" not in roster.handler({}, ctx)
