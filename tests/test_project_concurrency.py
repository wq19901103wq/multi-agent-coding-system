"""Parallel dispatch and deferred turn settings with offline workers."""
import asyncio
import json

import pytest

from mac_system.agents.root_runtime import ToolContext
from mac_system.models import Project
from tests.test_root_agent import _dispatch_fixture, _job, _worker_call, root_context


def setup_project(root_context, tmp_path):
    session, engine = root_context
    engine.settings.agent_config_path = tmp_path / "agents.json"
    engine._agent_config = {"codex_multi_agent_mode": "proactive"}
    return engine, session.get(Project, "proj-root")


@pytest.mark.asyncio
async def test_project_parallel_batch(root_context, tmp_path):
    engine, project = setup_project(root_context, tmp_path)
    limit = 8
    project.context = {**project.context, "delegation_concurrency": 1}
    engine.session.commit()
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
    assert tools["remaining_tasks_in_batch"] == limit
    names = [f"unit-{i}" for i in range(limit)]
    await dispatch.handler({"action": "start", "tasks": [_job(name, "new_worker") for name in names]}, context)
    try:
        await asyncio.wait_for(started.wait(), 8)
        assert "project_capacity" not in roster.handler({}, context)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*owned), 10)
    result = await dispatch.handler({"action": "result", "task_names": names}, context)
    assert [t["task_name"] for t in result["tasks"]] == names
    assert all(t["status"] == "completed" for t in result["tasks"])
    first = engine.store.get_agent(project.id, names[0])
    assert "project_queue_ms" not in first.result
    assert "project_limit" not in first.result


@pytest.mark.asyncio
@pytest.mark.parametrize("value,limit", [("default", 8), ("2", 2), ("12", 12), ("off", None)])
async def test_batch_limit_counts_descendants_and_resets_for_each_submission(root_context, tmp_path, value, limit):
    engine, project = setup_project(root_context, tmp_path)
    await engine.multi_agent_mode(project.id, "limit " + value)
    counts = []

    async def run(name, task_prompt, mcp_endpoint, **kwargs):
        if task_prompt != "Perform outer":
            return "ok"
        async def remaining():
            reply = await _worker_call(mcp_endpoint, "list_agents")
            return json.loads(reply["content"][0]["text"])["remaining_tasks_in_batch"]

        counts.append(await remaining())
        tasks = [_job(f"child-{i}", "codex") for i in range((limit or 11) - 1)]
        reply = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=tasks)
        assert not reply.get("isError"), reply
        counts.append(await remaining())
        reply = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("extra", "codex")])
        assert bool(reply.get("isError")) == (limit is not None)
        return "ok"

    _, roster, send = _dispatch_fixture(root_context, "codex", run)
    ctx = ToolContext("thread", "turn", "lookup", "list_agents")
    assert roster({}, ctx)["remaining_tasks_in_batch"] == limit
    if limit:
        with pytest.raises(ValueError, match="Batch limit exceeded"):
            await send("bad", *[_job(f"bad-{i}", "codex") for i in range(limit + 1)], action="start")
        assert engine.store.get_agent(project.id, "bad-0") is None
    result = await send("one", _job("outer", "claude_code"))
    assert result["success"], result
    assert counts == ([limit - 1, 0] if limit else [None, None])
    assert roster({}, ctx)["remaining_tasks_in_batch"] == limit
    assert (await send("next", _job("independent", "codex")))["success"]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
@pytest.mark.parametrize("human_first", [False, True])
async def test_turn_settings_survive_recovery_and_apply_once_on_next_turn(root_context, tmp_path, human_first):
    from sqlmodel import Session
    from mac_system.agents.root_runtime import ProjectLeadRuntimeRegistry, TurnResult
    from mac_system.core.root_agent import RootAgentEngine

    session, engine = root_context
    project_id = "proj-root"
    engine.settings.agent_config_path = tmp_path / "agents.json"
    engine.settings.volcengine_api_key = "test-only-key"
    engine.store.set_native_thread(project_id, "original")
    engine.store.set_turn(project_id, turn_id="live", status="waiting_user")
    with Session(session.get_bind()) as other:
        commands = RootAgentEngine(other, engine.runtime, engine.settings)
        await commands.set_lead_provider(project_id, "dsh")
        with pytest.raises(RuntimeError, match="执行助手已变化"):
            await commands.set_lead_model(project_id, "old-card", expected_provider="codex")
        await commands.set_lead_model(project_id, "volcengine-flash", expected_provider="dsh")
        await commands.start_new_thread(project_id)
        await commands.multi_agent_mode(project_id, "native")
        await commands.multi_agent_mode(project_id, "limit off")
        with pytest.raises(ValueError):
            await commands.multi_agent_mode(project_id, "19")

    # A write from the running session cannot overwrite settings saved by Feishu.
    project = session.get(Project, project_id)
    project.context = {**project.context, "unrelated": "preserved"}
    row = engine.store.ensure(project_id)
    assert (row.native_thread_id, row.active_turn_id) == ("original", "live")
    row.last_user_request = "before shutdown"
    engine.store.set_turn(project_id, turn_id=None, status="idle", restart_recovery_pending=True)
    seen = []
    inputs = []

    class Lead:
        thread_id = active_turn_id = active_model = None

        def __init__(self, context):
            self.context = context

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def create_thread(self, *, session_start_source=None):
            assert session_start_source == "clear"
            self.thread_id = "fresh"
            return self.thread_id

        async def run_turn(self, text):
            inputs.append(text)
            seen.append((self.thread_id, engine.store.ensure(project_id).provider,
                         self.context.lead_model, self.context.multi_agent_mode))
            return TurnResult(self.thread_id, text, "completed", None, ())

        async def close(self):
            pass

        def update_bindings(self, **kwargs):
            pass

    engine._agent_config = {"codex_multi_agent_mode": "proactive"}
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry({"codex": Lead, "dsh": Lead})
    if human_first:
        assert not engine.store.pend_queued_request(project_id, "new input")
        assert engine.store.get_restart_recovery(project_id)[1] == "before shutdown"
        with pytest.raises(RuntimeError):
            engine.store.switch_provider(project_id, "dsh")
        await engine.run(project_id, "new input", actor_open_id="actor")
        assert "before shutdown" in inputs[0] and inputs[0].count("new input") == 1
        history = engine.service.get_project_history_rounds(project_id)[-1]
        assert history.user_instructions[-1]["text"] == "new input"
        assert history.user_instructions[-1]["actor_open_id"] == "actor"
    await engine.run(project_id, "recover", request_origin="system_recovery", recovery_thread_id="original")
    assert seen == [("original", "codex", None, "proactive")]
    assert "delegation_batch_limit" not in project.context
    assert not engine.store.ensure(project_id).restart_recovery_pending
    assert engine.store.ensure(project_id).next_turn_settings
    await engine.run(project_id, "next")
    assert seen[1] == ("fresh", "dsh", "volcengine-flash", "native")
    assert not engine.store.ensure(project_id).next_turn_settings
    assert project.context["unrelated"] == "preserved"
    assert project.context["delegation_batch_limit"] == "off"
    assert "root_thread_reset_pending" not in project.context


@pytest.mark.asyncio
async def test_agent_switch_does_not_wait_for_an_abandoned_start(root_context, tmp_path):
    engine, project = setup_project(root_context, tmp_path)
    engine.store.ensure(project.id, provider="kimi_code")
    engine.store.begin_turn(project.id, user_request="finish existing work")
    await engine.set_lead_provider(project.id, "codex")
    row = engine.store.ensure(project.id)
    assert row.provider == "codex" and not row.next_turn_settings
    assert row.status == "idle" and not row.active_turn_id
    assert row.last_user_request == "finish existing work"
    assert project.context.get("queued_user_request_ts")


@pytest.mark.parametrize("fallback,configured,expected", [("", 8, 8), ("kimi_code", 8, 1), ("kimi_code", 0, 0)])
def test_codex_continuation_budget_accounts_for_takeover(tmp_path, fallback, configured, expected):
    from mac_system.agents.codex_adapter import build_codex
    from mac_system.agents.root_runtime import ProjectLeadRuntimeContext
    from mac_system.config import Settings
    settings = Settings(_env_file=None, PROJECT_LEAD_FAILOVER_PROVIDER=fallback,
                        CODEX_CONTINUATION_MAX_ATTEMPTS=configured)
    client = build_codex(settings, {}, ProjectLeadRuntimeContext(tmp_path, ()))
    assert client.continuation_max_attempts == expected
