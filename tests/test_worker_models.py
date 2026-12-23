"""Model choice is scoped to one worker invocation, including recovery."""
import asyncio
import json
from pathlib import Path

import pytest
from sqlmodel import select

from mac_system.agents.root_runtime import ToolContext
from mac_system.agents.runtime import AgentRuntimeResult, build_agent_runtime
from mac_system.config import Settings, load_agent_config
from mac_system.core.delegation import DispatchRecovery
from mac_system.models import AgentSession
from tests.test_root_agent import _dispatch_fixture, _job, root_context as root_context


LUNA, SOL, ASTRA = "gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra"
FLASH, PRO = "deepseek-v4-flash", "deepseek-v4-pro"
ARK = "https://ark.cn-beijing.volces.com/api/coding"
ARK_FLASH = "deepseek-v4-1-flash-1214-261214"


@pytest.fixture
def router(tmp_path):
    config = load_agent_config(Path(__file__).resolve().parents[1] / "agent_config.json")
    # Exercise the optional Kimi adapter even while production delegation is off.
    config["runtimes"]["kimi_code"]["enabled"] = True
    binary = tmp_path / "cli"
    binary.touch()
    settings = Settings(
        _env_file=None, OPENROUTER_KEY_FILE=None, CODEX_BIN=binary, CLAUDE_BIN=binary, KIMI_BIN=binary, PI_BIN=binary,
        DSH_BIN=binary, DSH_HOME=tmp_path, DEEPSEEK_BASE_URL=ARK,
        DEEPSEEK_API_KEY="fixture", ANTHROPIC_BASE_URL=ARK + "/",
        CLAUDE_MODEL=FLASH, AGENT_CONFIG_PATH=tmp_path / "agent_config.json",
    )
    return build_agent_runtime(settings, config)


@pytest.mark.asyncio
async def test_kimi_can_lead_but_cannot_receive_mac_tasks(root_context, tmp_path):
    session, engine = root_context
    _, roster, send = _dispatch_fixture(root_context, "kimi_code", None)
    binary = tmp_path / "cli"
    binary.touch()
    config = load_agent_config(Path(__file__).resolve().parents[1] / "agent_config.json")
    settings = Settings(_env_file=None, OPENROUTER_KEY_FILE=None, KIMI_BIN=binary, CODEX_BIN=binary)
    engine._agent_config = config
    engine.runtime = build_agent_runtime(settings, config)
    assert "kimi_code" in engine.lead_runtime_registry.available_providers()
    assert "kimi_code" not in engine.runtime.available_providers()
    ctx = ToolContext("thread", "turn", "lookup", "list_agents")
    candidates = {item["id"] for item in roster({}, ctx)["agents"]}
    assert "codex" in candidates and "kimi_code" not in candidates
    for paths in ((), ("example.py",)):
        with pytest.raises(ValueError, match="Assignee or access unavailable"):
            await send("stale", _job("old-choice", "kimi_code", *paths), action="start")
    assert not session.exec(select(AgentSession)).all()


@pytest.mark.asyncio
async def test_worker_models_are_native_names_on_the_configured_route(router, tmp_path, monkeypatch):
    profiles = router.provider_profiles()
    assert profiles["codex"]["models"] == [LUNA, SOL, ASTRA]
    assert profiles["kimi_code"]["models"] == ["kimi-code/kimi-for-coding", "kimi-code/k3.1-pro"]
    assert router.resolve_worker_model("kimi_code") == "kimi-code/kimi-for-coding"
    assert router.resolve_worker_model("codex", SOL) == SOL
    assert profiles["pi"]["models"] == [FLASH]
    for name in ("claude_code", "dsh"):
        assert profiles[name]["models"] == [ARK_FLASH]
        assert router.resolve_worker_model(name) == ARK_FLASH
        for removed in (PRO, "deepseek-v4-1-flash-economy-261017", "deepseek-v4-1-flash-261017"):
            with pytest.raises(ValueError, match="Model unavailable"):
                router.resolve_worker_model(name, removed)
    for name, profile in profiles.items():
        assert profile["model"] == profile["models"][0]
        default = router.providers[name]

        async def capture(self, agent_type):
            if name == "claude_code":
                cmd = self._build_command(tmp_path / "instructions", ["Read"], [])
                assert self._env()["ANTHROPIC_MODEL"] == ARK_FLASH
                assert self._env()["ANTHROPIC_BASE_URL"] == ARK + "/"
            else:
                cmd = self.build_command("probe", tmp_path, ["Read"])
            if name == "dsh":
                cfg = json.loads((tmp_path / "profiles/mac-worker/cordis.patch.yml").read_text())
                model = next(x for x in cfg[0]["insert"] if x["id"] == "agent-default-model")["config"]
                assert model == {"provider": "deepseek-official", "model": ARK_FLASH}
                assert self.base_url == ARK
            else:
                assert cmd[cmd.index("--model") + 1] == profile["models"][-1]
            assert self._processes is default._processes
            return AgentRuntimeResult(True, None, [], "", None)

        monkeypatch.setattr(type(default), "execute", capture)
        await router.execute("external", preferred_provider=name, model=profile["models"][-1])
        assert default.model == profile["model"]
        with pytest.raises(ValueError, match="Model unavailable"):
            await router.execute("external", preferred_provider=name, model="arbitrary")


def test_worker_models_follow_exact_endpoint_and_keep_custom_defaults():
    from mac_system.agents.ds_models import ds_worker_models

    settings = Settings(_env_file=None, ANTHROPIC_BASE_URL=ARK, DEEPSEEK_BASE_URL=ARK + "-other")
    routes = {ARK: {"model": ARK_FLASH}}
    assert ds_worker_models(settings, "claude_code", FLASH, routes) == (ARK_FLASH, None)
    assert ds_worker_models(settings, "claude_code", "custom", routes) == ("custom", None)
    assert ds_worker_models(settings, "dsh", FLASH, routes) == (FLASH, None)
    assert ds_worker_models(settings, "pi", FLASH, routes) == (FLASH, None)
    settings.deepseek_base_url = None
    assert ds_worker_models(settings, "dsh", "deepseek-flash", routes) == ("deepseek-flash", None)


@pytest.mark.asyncio
async def test_models_isolated_parallel_rejected_before_reservation_and_visible(
    root_context, router, monkeypatch
):
    session, engine = root_context
    _, roster, send = _dispatch_fixture(root_context, "codex", None)
    engine.runtime = router
    evidence = roster({}, ToolContext("thread", "turn", "lookup", "list_agents"))
    profiles = {a["id"]: a["profile"] for a in evidence["agents"]}
    assert "lowest-cost" in evidence["selection_guidance"]
    assert profiles["codex"]["model"] == LUNA and profiles["codex"]["models"] == [LUNA, SOL, ASTRA]
    first = _job("first", "codex")
    second = dict(_job("second", "codex"), model=ASTRA)
    for invalid in (PRO, "gpt-6.1-sol", "high", "--model", "astra"):
        with pytest.raises(ValueError, match="Model unavailable"):
            await send("bad", first, dict(second, model=invalid), action="start")
    assert not session.exec(select(AgentSession)).all()
    calls = {}
    both = asyncio.Event()

    async def run(self, agent_type, task_id, task_prompt, **kwargs):
        calls[task_id] = self.model
        if len(calls) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        assert self.model == calls[task_id]
        return AgentRuntimeResult(True, None, [], "", None, raw_result=self.model)

    monkeypatch.setattr(type(router.providers["codex"]), "execute", run)
    result = await send("parallel", first, second)
    assert result["success"], result
    assert [r["message"] for r in result["results"]] == [LUNA, ASTRA]
    assert [r["model"] for r in result["results"]] == [LUNA, ASTRA]
    session.expire_all()
    for row in session.exec(select(AgentSession)):
        assert row.result["model"] == calls[row.id]
        assert row.result["cloud"] == "openai"
        step = engine._progress["proj-root"].agent_executions["external:" + row.id]
        assert step.model == calls[row.id]
    entries = roster({}, ToolContext("thread", "turn", "after", "list_agents"))["agents"]
    metrics = next(item["recent_metrics"] for item in entries if item["id"] == "codex")
    assert (metrics["cloud"], metrics["model"], metrics["sample_count"]) == ("openai", LUNA, 1)
    assert metrics["other_models"][ASTRA]["sample_count"] == 1
    assert router.providers["codex"].model == LUNA


@pytest.mark.asyncio
async def test_retry_and_restored_result_keep_model(root_context, router, monkeypatch):
    session, engine = root_context
    _, _, send = _dispatch_fixture(root_context, "codex", None)
    engine.runtime = router
    project = engine.service.require_project("proj-root")
    history = engine.store.begin_turn(project.id, user_request="review").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    calls = []

    async def run(self, agent_type, **kwargs):
        calls.append(self.model)
        if len(calls) == 1:
            raise asyncio.TimeoutError()
        return AgentRuntimeResult(True, None, [], "", None, raw_result=self.model)

    monkeypatch.setattr(type(router.providers["codex"]), "execute", run)
    started = await send("s", dict(_job("audit", "codex"), model=ASTRA), action="start")
    assert started["tasks"][0]["model"] == ASTRA
    failed = await send("r", action="result", task_name="audit", wait_seconds=5)
    assert failed["status"] == "failed" and failed["model"] == ASTRA
    engine.store.set_turn(project.id, turn_id="later", status="running")
    recovery = DispatchRecovery("thread", history)
    _, restored = engine._delegation_tools(project, recovery=recovery)
    recovery.start("thread", "later")

    async def request(call_id, **args):
        return await restored.handler(args, ToolContext("thread", "later", call_id, restored.name))

    try:
        retry = dict(_job("retry", "codex"), retry_of="audit")
        await request("again", tasks=[retry], action="start")
        reply = await request("get", action="result", task_name="retry", wait_seconds=5)
        assert reply["results"][0]["model"] == ASTRA
        assert calls == [ASTRA, ASTRA]
    finally:
        await recovery.close()


@pytest.mark.asyncio
async def test_crash_before_worker_id_does_not_reopen_an_unidentified_directory(root_context):
    from mac_system.agents.runtime import WorkerSession
    from mac_system.core.delegation import DispatchBudget, DispatchScope, reserve_jobs
    from mac_system.core.root_sessions import recover_interrupted_external_agents

    session, engine = root_context
    project = engine.service.require_project("proj-root")
    launched = []
    native = "123e4567-e89b-12d3-a456-426614174000"

    async def run(provider, task_id, worker_session, **kwargs):
        assert worker_session.resume_id is None and worker_session.task_id == task_id
        directory = worker_session.private_directory()
        assert directory != orphan and not any(directory.iterdir())
        launched.append(task_id)
        worker_session.started(native)
        # The next launch with a confirmed ID must still find this directory.
        session.expire_all()
        row = session.get(AgentSession, task_id)
        again = WorkerSession(row.native_session_id, lambda _: None, task_id,
                              directory_key=row.result["resume"]["directory_key"])
        assert again.private_directory() == directory
        return "done"

    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    engine.runtime.providers["new_worker"].supports_worker_resume = True
    history = engine.store.begin_turn(project.id, user_request="read").active_history_round_id
    call = dict(provider="new_worker", task_name="check", message="check", access="read_only",
                selection_reason="test", write_paths=[], requires=[], timeout_seconds=30)
    reserve_jobs(session, project.id, workspace.resolve(), ToolContext("thread", "turn", "start", "delegate_tasks"),
                 DispatchScope(DispatchBudget()), [call])
    row = session.get(AgentSession, call["reservation"])
    row.status = "running"
    session.commit()
    # The old process is gone. Only its directory and the pre-ID database row survived.
    old = WorkerSession(None, lambda _: None, row.id)
    orphan = old.private_directory()
    marker = orphan / "unconfirmed.jsonl"
    marker.write_text("old")
    first, stale = DispatchRecovery("thread", history), DispatchRecovery("thread", history)
    try:
        assert recover_interrupted_external_agents(session) == [row.id]
        engine.store.set_turn(project.id, turn_id="turn2", status="running")
        _, dispatch = engine._delegation_tools(project, recovery=first)
        engine._delegation_tools(project, recovery=stale)
        first.start("thread", "turn2")
        stale.start("thread", "turn2")
        result = await dispatch.handler({"action": "result", "task_name": "check", "wait_seconds": 5},
                                        ToolContext("thread", "turn2", "get", dispatch.name))
        assert result["success"], result
        assert launched == [row.id] and not stale.tasks
        assert marker.read_text() == "old"
    finally:
        await first.close()
        await stale.close()
        old.close()


@pytest.mark.asyncio
async def test_worker_restart_during_reopen_then_user_stop(root_context, monkeypatch):
    from mac_system.core import root_agent as root

    session, engine = root_context
    project = engine.service.require_project("proj-root")
    opened = asyncio.Event()
    native = "123e4567-e89b-12d3-a456-426614174000"
    directories, completed = [], []

    async def run(provider, task_prompt, worker_session, **kwargs):
        if task_prompt == "Perform done":
            completed.append(task_prompt)
            return "saved answer"
        assert worker_session.resume_id == (native if directories else None)
        directories.append(worker_session.private_directory())
        if len(directories) != 2:  # Second shutdown hits before the CLI confirms its session.
            worker_session.started(native)
        opened.set()
        await asyncio.Event().wait()

    _dispatch_fixture(root_context, "codex", run)
    engine.runtime.providers["new_worker"].supports_worker_resume = True
    history = engine.store.begin_turn(project.id, user_request="read").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    _, dispatch = engine._delegation_tools(project)
    tasks = set()
    ctx = ToolContext("thread", "turn", "start", dispatch.name, tasks)
    await dispatch.handler({"action": "start", "tasks": [_job("done", "new_worker"), _job("live", "new_worker")]}, ctx)
    for turn in ("turn2", "turn3", "turn4"):
        result = await dispatch.handler({"action": "result", "task_name": "done", "wait_seconds": 5}, ctx)
        assert result["results"][0]["message"] == "saved answer"
        await asyncio.wait_for(opened.wait(), 5)
        opened.clear()
        if turn == "turn4":
            await dispatch.handler({"action": "cancel", "task_name": "live"}, ctx)
            stopped = await dispatch.handler({"action": "result", "task_name": "live", "wait_seconds": 5}, ctx)
            assert stopped["status"] == "cancelled"
        handle = root._RootHandle(None, asyncio.get_running_loop(), "codex", shutdown_round_id=history)
        monkeypatch.setitem(root._ROOT_THREADS, project.id, handle)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        monkeypatch.delitem(root._ROOT_THREADS, project.id)
        session.expire_all()
        engine.store.set_turn(project.id, turn_id=turn, status="running")
        recovery = DispatchRecovery("thread", history)
        _, dispatch = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", turn)
        tasks = recovery.tasks
        ctx = ToolContext("thread", turn, "collect", dispatch.name)
    assert (await dispatch.handler({"action": "result", "task_name": "live"}, ctx))["status"] == "cancelled"
    assert directories == [directories[0]] * 3 and not directories[0].exists()
    assert completed == ["Perform done"]
    assert not tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
async def test_quota_is_visible_before_slow_card_returns(root_context, router, monkeypatch):
    from mac_system.agents.orchestrator import AgentOrchestrator

    session, engine = root_context
    _, roster, send = _dispatch_fixture(root_context, "codex", None)
    engine.runtime = router
    ctx = ToolContext("thread", "turn", "lookup", "list_agents")
    waiting, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_card(*args, **kwargs):
        waiting.set()
        await release.wait()

    async def rejected(self, *args, **kwargs):
        await waiting.wait()
        returned.set()
        return AgentRuntimeResult(False, None, [], "", None, failure={"message": "quota exceeded"})

    monkeypatch.setattr(engine, "_publish_progress_snapshot", slow_card)
    monkeypatch.setattr(type(router.providers["codex"]), "execute", rejected)
    await send("start", _job("limited", "codex"), action="start")
    try:
        await asyncio.wait_for(returned.wait(), 3)
        # Wait until the worker reaches its presentation flush, with the first card still blocked.
        await asyncio.wait_for(engine._progress_flush_events.setdefault("proj-root", asyncio.Event()).wait(), 3)
        row = session.exec(select(AgentSession)).one()
        assert row.status == "failed" and row.result["cloud"] == "openai"
        agent = next(a for a in roster({}, ctx)["agents"] if a["id"] == "codex")
        assert agent["profile"]["models"] == [SOL, ASTRA]
        assert agent["recent_metrics"]["sample_count"] == 0
        catalog = AgentOrchestrator(engine.service, router).provider_catalog()
        entry = next(a for a in catalog if a["provider"] == "codex")
        assert entry["model"] == LUNA and entry["status"] == "unavailable"
        with pytest.raises(ValueError, match="Model unavailable"):
            await send("stale", _job("blocked", "codex"), action="start")
    finally:
        release.set()
        result = await send("collect", action="result", task_name="limited", wait_seconds=5)
    assert result["status"] == "failed"
    assert len(session.exec(select(AgentSession)).all()) == 1


@pytest.mark.asyncio
async def test_quota_settles_attempt_and_hides_only_rejected_model(root_context, router, monkeypatch):
    from mac_system.agents.claude_worker import api_failure_metadata
    from mac_system.core.provider_status import record_backend_status, unusable_backend

    session, engine = root_context
    _, roster, send = _dispatch_fixture(root_context, "codex", None)
    engine.runtime = router
    engine.settings.anthropic_base_url = ARK
    project = engine.service.require_project("proj-root")
    ctx = ToolContext("thread", "turn", "lookup", "list_agents")
    error = api_failure_metadata({"api_error_status": 429}, "You have exceeded the weekly usage quota.")
    assert not error["retryable"]
    calls = []

    async def reject(self, agent_type, **kwargs):
        calls.append(self.model)
        return AgentRuntimeResult(False, None, [], "", None, failure=error)

    monkeypatch.setattr(type(router.providers["claude_code"]), "execute", reject)
    await send("start", _job("attempt", "claude_code"), action="start")
    result = await send("get", action="result", task_name="attempt", wait_seconds=5)
    assert result["status"] == "failed"
    session.expire_all()
    assert unusable_backend(session, "claude_code", "volcengine", ARK_FLASH)
    assert not unusable_backend(session, "claude_code", "deepseek", ARK_FLASH)
    assert not unusable_backend(session, "claude_code", "volcengine", PRO)
    record_backend_status(session, "codex", None, "quota_exhausted", model=LUNA)
    for entries in [roster({}, ctx)["agents"], (await engine._list_external_agents(project, {}, ctx))["providers"]]:
        profiles = {item["id"]: item["profile"] for item in entries}
        assert "claude_code" not in profiles
        assert profiles["codex"]["models"] == [SOL, ASTRA]
        assert profiles["codex"]["model"] is None
    for task in [dict(_job("again", "claude_code"), retry_of="attempt"), _job("other", "codex")]:
        with pytest.raises(ValueError, match="Model unavailable"):
            await send("stale", task, action="start")
    assert calls == [ARK_FLASH]
    assert engine._resolve_worker_model("codex", ASTRA) == ASTRA
    assert (await send("get2", action="result", task_name="attempt"))["status"] == "failed"
    assert len(session.exec(select(AgentSession)).all()) == 1


@pytest.mark.asyncio
async def test_claude_free_worker_isolated_from_paid_quota_and_credentials(root_context, tmp_path, monkeypatch):
    from mac_system.agents import openrouter
    from mac_system.agents.billing import billing_cloud
    from mac_system.core.provider_status import record_backend_status, unusable_backend

    session, engine = root_context
    _, roster, send = _dispatch_fixture(root_context, "codex", None)
    key = tmp_path / "router.key"
    key.write_text("sk-or-test-only")
    config = load_agent_config(Path(__file__).resolve().parents[1] / "agent_config.json")
    settings = Settings(_env_file=None, OPENROUTER_KEY_FILE=key, CLAUDE_BIN=key,
                        ANTHROPIC_BASE_URL=ARK, ANTHROPIC_AUTH_TOKEN="ark-only", CLAUDE_MODEL=FLASH)
    engine.settings.anthropic_base_url = ARK
    engine.runtime = router = build_agent_runtime(settings, config)
    provider = "claude_code"
    glm, vision, free = openrouter.FREE_MODELS.values()
    profile = router.provider_profiles()[provider]
    assert profile["model"] == glm and profile["models"] == [glm, vision, free, ARK_FLASH]
    assert billing_cloud(settings, provider, profile=profile) == "openrouter"
    assert "sk-or-" not in str(profile)
    ctx = ToolContext("thread", "turn", "lookup", "list_agents")

    def available():
        return next(item["profile"] for item in roster({}, ctx)["agents"] if item["id"] == provider)

    record_backend_status(session, provider, "volcengine", "quota_exhausted", model=ARK_FLASH)
    assert available()["models"] == [glm, vision, free]
    worker = router.providers[provider]
    calls = []

    async def run(self, agent_type, **kwargs):
        calls.append(self.model)
        env = self._env({"ANTHROPIC_API_KEY": "wrong", "ANTHROPIC_BASE_URL": ARK})
        assert env["ANTHROPIC_BASE_URL"] == openrouter.BASE
        assert env["ANTHROPIC_API_KEY"] == "" and env["ANTHROPIC_AUTH_TOKEN"] == "sk-or-test-only"
        assert env["ANTHROPIC_MODEL"] == env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == self.model
        assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == self.model
        assert self.model in self._build_command(tmp_path / "input", ["Read"], [])
        if self.model == glm:
            return AgentRuntimeResult(False, None, [], "", None, failure={"message": "quota exceeded"})
        return AgentRuntimeResult(True, None, [], "", None, raw_result=self.model)

    monkeypatch.setattr(type(worker), "execute", run)
    await send("s", _job("free-text", provider), action="start")
    result = await send("get", action="result", task_name="free-text", wait_seconds=5)
    assert result["status"] == "failed" and calls == [glm]
    assert available()["model"] is None and available()["models"] == [vision, free]
    assert session.exec(select(AgentSession)).one().result["cloud"] == "openrouter"
    assert unusable_backend(session, provider, "openrouter", glm)
    assert not unusable_backend(session, provider, "volcengine", glm)
    with pytest.raises(ValueError, match="Model unavailable"):
        await send("silent", _job("silent", provider), action="start")
    with pytest.raises(ValueError, match="paid route"):
        await send("paid", dict(_job("paid", "codex"), retry_of="free-text"), action="start")
    replies = await send("v", dict(_job("vision", provider), model=vision), dict(_job("router", provider), model=free))
    assert replies["success"] and set(calls) == {glm, vision, free}
    assert worker._env()["ANTHROPIC_AUTH_TOKEN"] == "ark-only"
    key.write_text("invalid")
    with pytest.raises(RuntimeError, match="密钥"):
        await router.execute("external", preferred_provider=provider)
    with pytest.raises(ValueError, match="Model unavailable"):
        build_agent_runtime(settings, config).resolve_worker_model(provider)


@pytest.mark.asyncio
async def test_mac_submission_size_does_not_limit_concurrent_workers(root_context):
    started, release = set(), asyncio.Event()
    ready = asyncio.Event()

    async def run(provider, **kwargs):
        started.add(kwargs["task_id"])
        if len(started) == 5:
            ready.set()
        await release.wait()
        return "ok"

    _, roster, send = _dispatch_fixture(root_context, "codex", run)
    limit = roster({}, ToolContext("thread", "turn", "lookup", "list_agents"))["max_tasks_per_call"]
    assert limit == 8
    tasks = [_job(f"independent-{i}", "codex") for i in range(5)]
    try:
        await send("batch1", *tasks[:4], action="start")
        await send("batch2", *tasks[4:], action="start")
        await asyncio.wait_for(ready.wait(), 5)
    finally:
        release.set()
        for i, task in enumerate(tasks):
            result = await send(f"get-{i}", action="result", task_name=task["task_name"], wait_seconds=5)
            assert result["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("graceful", [True, False])
async def test_codex_worker_resumes_exact_thread_and_unsubmitted_draft(root_context, router, monkeypatch, graceful):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from mac_system.core import root_agent as root
    from mac_system.core.root_sessions import recover_interrupted_external_agents, recover_interrupted_native_turns
    from mac_system.agents import runtime

    session, engine = root_context
    workspace, _, _ = _dispatch_fixture(root_context, "codex", None)
    (workspace / "draft.txt").write_text("original\n")
    engine.runtime = router
    project = engine.service.require_project("proj-root")
    history = engine.store.begin_turn(project.id, user_request="write").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    _, dispatch = engine._delegation_tools(project)
    tasks, calls = set(), []
    saved = asyncio.Event()
    native = "123e4567-e89b-12d3-a456-426614174000"
    monkeypatch.setattr(runtime._DetachedToolProcessGuard, "poll", lambda _: [])
    observe = runtime.WorkerSession.started

    def capture(self, identity):
        observe(self, identity)
        saved.set()

    monkeypatch.setattr(runtime.WorkerSession, "started", capture)

    async def spawn(*cmd, cwd, env, **kwargs):
        path = Path(cwd) / "draft.txt"
        assert "--ephemeral" not in cmd and "--last" not in cmd
        assert cmd[cmd.index("-s") + 1] == "workspace-write"
        assert cmd[cmd.index("--model") + 1] == LUNA
        assert cmd[cmd.index("-C") + 1] == cwd
        proc = SimpleNamespace(stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader(),
                               returncode=0, pid=0, wait=AsyncMock(return_value=0))
        proc.stderr.feed_eof()
        proc.stdout.feed_data((json.dumps({"type": "thread.started", "thread_id": native}) + "\n").encode())
        if not calls:
            assert "resume" not in cmd and path.read_text() == "original\n"
            path.write_text("part one\n")
        else:
            assert cmd[-3:-1] == ("resume", native) and "finish only what remains" in cmd[-1]
            assert calls[0][0] == cwd and all(token != env["MAC_MCP_TOKEN"] for _, token in calls)
            if len(calls) == 1:
                assert path.read_text() == "part one\n"
                path.write_text("part one\npart two\n")
            else:
                assert path.read_text() == "part one\npart two\n"
                path.write_text("part one\npart two\npart three\n")
        if len(calls) == 2:
            proc.stdout.feed_data(b'{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
                                  b'{"type":"turn.completed"}\n')
            proc.stdout.feed_eof()
        calls.append((cwd, env["MAC_MCP_TOKEN"]))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await dispatch.handler({"action": "start", "tasks": [_job("draft", "codex", "draft.txt")]},
                           ToolContext("thread", "turn", "start", dispatch.name, tasks))
    for turn in ("turn2", "turn3"):
        await asyncio.wait_for(saved.wait(), 5)
        saved.clear()
        session.expire_all()
        job = engine.store.get_agent(project.id, "draft")
        assert job.status == "running" and job.native_session_id == native
        running = job.result
        handle = root._RootHandle(None, asyncio.get_running_loop(), "codex", shutdown_round_id=history)
        monkeypatch.setitem(root._ROOT_THREADS, project.id, handle)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        monkeypatch.delitem(root._ROOT_THREADS, project.id)
        session.expire_all()
        if graceful:
            engine.store.finish_active_history_round(project.id, status="interrupted")
            engine.store.set_turn(project.id, turn_id=None, status="idle")
            assert engine.store.mark_shutdown_interrupted_for_recovery(project.id, history)
        else:
            # Only the pre-cancellation database image and private directory survive a hard exit.
            job.status, job.result = "running", running
            session.commit()
            assert recover_interrupted_external_agents(session) == [job.id]
        assert Path(calls[0][0]).exists()
        recover_interrupted_native_turns(session)
        history = engine.store.begin_turn(project.id, user_request="write",
                                          request_origin="system_recovery").active_history_round_id
        engine.store.set_turn(project.id, turn_id=turn, status="running")
        recovery = DispatchRecovery("thread", history)
        _, restored = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", turn)
        tasks = recovery.tasks
    try:
        reply = await restored.handler({"action": "result", "task_name": "draft", "wait_seconds": 5},
                                       ToolContext("thread", "turn3", "collect", restored.name))
        assert reply["success"], reply
        assert "-original\n+part one\n+part two\n+part three" in reply["results"][0]["patch"]
        assert (workspace / "draft.txt").read_text() == "original\n"
        assert len(calls) == 3 and not Path(calls[0][0]).exists()
        session.expire_all()
        assert job.native_session_id == native and job.result["resume"]["attempt"] == 2
    finally:
        await recovery.close()
