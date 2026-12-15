"""Project limits through the real MAC dispatch path with offline workers."""
import asyncio

import pytest

from mac_system.agents.root_runtime import ToolContext
from mac_system.core import cloud_limits
from mac_system.models import Project
from tests.test_root_agent import _dispatch_fixture, _job, _worker_call, root_context


def setup_project(root_context, tmp_path):
    session, engine = root_context
    engine.settings.agent_config_path = tmp_path / "agents.json"
    engine._agent_config = {"codex_multi_agent_mode": "proactive"}
    return engine, session.get(Project, "proj-root")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [4, 8, 16])
async def test_project_parallel_batch(root_context, tmp_path, limit):
    engine, project = setup_project(root_context, tmp_path)
    if limit != 4:
        await engine.multi_agent_mode(project.id, str(limit))
    started, release = asyncio.Event(), asyncio.Event()
    entered = set()

    async def run(provider, task_prompt, **kwargs):
        entered.add(task_prompt)
        if len(entered) == limit:
            started.set()
        await release.wait()
        return task_prompt

    _dispatch_fixture(root_context, "claude_code", run)
    roster, dispatch = engine._delegation_tools(project)
    owned = set()
    context = ToolContext("thread", "turn", "start", dispatch.name, owned)
    tools = roster.handler({}, context)
    assert tools["max_tasks_per_call"] == limit
    assert tools["remaining_tasks_in_batch"] == max(8, limit)
    names = [f"unit-{i}" for i in range(limit)]
    await dispatch.handler({"action": "start", "tasks": [_job(name, "new_worker") for name in names]}, context)
    try:
        await asyncio.wait_for(started.wait(), 8)
        assert roster.handler({}, context)["project_capacity"] == {"limit": limit, "running": limit, "waiting": 0}
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*owned), 10)
    result = await dispatch.handler({"action": "result", "task_names": names}, context)
    assert [t["task_name"] for t in result["tasks"]] == names
    assert all(t["status"] == "completed" for t in result["tasks"])
    first = engine.store.get_agent(project.id, names[0])
    assert first.result["project_queue_ms"] == 0
    assert first.result["project_limit"] == limit
    assert cloud_limits.project_capacity(engine.settings, project)["running"] == 0


@pytest.mark.asyncio
async def test_project_limit_spans_batches_and_releases_on_cancel(root_context, tmp_path):
    engine, project = setup_project(root_context, tmp_path)
    await engine.multi_agent_mode(project.id, "1")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(provider, **kwargs):
        calls.append(provider)
        entered.set()
        await release.wait()
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "kimi_code", run)
    await send("a", _job("first", "codex"), action="start")
    await asyncio.wait_for(entered.wait(), 4)
    await send("b", _job("second", "dsh"), action="start")
    async def wait_for_queue():
        while cloud_limits.project_capacity(engine.settings, project)["waiting"] != 1:
            await asyncio.sleep(0.01)
    try:
        await asyncio.wait_for(wait_for_queue(), 3)
        assert calls == ["codex"]
        with pytest.raises(RuntimeError, match="设置未更改"):
            await engine.multi_agent_mode(project.id, "8")
        other = Project(id="independent", workspace_path=project.workspace_path)
        async with cloud_limits.project_slot(engine.settings, other, nested=False, deadline=None, on_wait=None):
            assert cloud_limits.project_capacity(engine.settings, other)["running"] == 1
        await send("cancel", action="cancel", task_name="first")
    finally:
        release.set()
    result = await send("collect", action="result", task_name="second", wait_seconds=5)
    assert result["status"] == "completed"
    assert engine.store.get_agent(project.id, "second").result["project_queue_ms"] > 0
    assert calls == ["codex", "dsh"]
    assert cloud_limits.project_capacity(engine.settings, project) == {"limit": 1, "running": 0, "waiting": 0}


@pytest.mark.asyncio
async def test_nested_project_limit_cannot_deadlock_or_bypass_parent(root_context, tmp_path):
    engine, project = setup_project(root_context, tmp_path)
    await engine.multi_agent_mode(project.id, "1")

    async def run(name, mcp_endpoint, **kwargs):
        assert name == "claude_code"
        reply = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("inner", "codex")])
        assert "项目并发名额已占满" in str(reply)
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "dsh", run)
    result = await asyncio.wait_for(send("one", _job("outer", "claude_code")), 4)
    assert result["success"]
