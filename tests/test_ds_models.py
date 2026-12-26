import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

import mac_system.core.root_agent as root
from mac_system.models import EventLog
from mac_system.agents.ds_models import (
    alternate_channel, channel_context_key, compose_ds_choice, ds_model_runtime,
    is_quota_failure, migrate_legacy_ds_selection, model_context_key, model_default,
    parse_ds_choice, read_ds_selection, selection_to_choice, size_context_key,
    write_ds_selection,
)
from mac_system.agents.root_runtime import (
    AgentEvent, ProjectLeadRuntimeContext, ProjectLeadRuntimeRegistry, TurnResult,
)
from mac_system.config import Settings
from mac_system.models import Project
from tests.test_root_agent import _installed_cli, root_context


def settings(**overrides):
    return Settings(_env_file=None, **{
        "PROJECT_LEAD_FAILOVER_PROVIDER": "",
        "DEEPSEEK_API_KEY": "official-test-key",
        "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
        "ANTHROPIC_BASE_URL": "https://old.example",
        "ANTHROPIC_AUTH_TOKEN": "old-test-token",
        "ANTHROPIC_API_KEY": "old-test-key",
        "VOLCENGINE_API_KEY": "ark-test-key",
        "OPENROUTER_KEY_FILE": None,
        **overrides,
    })


@pytest.mark.parametrize("provider", ["claude_code", "dsh"])
@pytest.mark.parametrize("channel", ["deepseek", "volcengine"])
@pytest.mark.parametrize("size", ["flash", "pro"])
def test_selected_channel_reaches_native_runtime(root_context, provider, channel, size):
    _, engine = root_context
    engine.settings = settings()
    context = ProjectLeadRuntimeContext(cwd=Path("/project"), tools=(), lead_model=f"{channel}-{size}")
    runtime = engine.lead_runtime_registry.create(provider, context)
    expected_url = "https://api.deepseek.com/anthropic" if channel == "deepseek" else engine.settings.volcengine_base_url
    expected_key = "official-test-key" if channel == "deepseek" else "ark-test-key"
    assert (runtime.active_model if provider == "claude_code" else runtime.model) == f"deepseek-v4-{size}"
    if provider == "claude_code":
        assert runtime.env["ANTHROPIC_BASE_URL"] == expected_url
        assert runtime.env["ANTHROPIC_AUTH_TOKEN"] == expected_key
        assert runtime.env["ANTHROPIC_API_KEY"] == ""
        for tier in ("OPUS", "SONNET", "HAIKU"):
            assert runtime.env[f"ANTHROPIC_DEFAULT_{tier}_MODEL"] == f"deepseek-v4-{size}"
    else:
        assert runtime.env == {"DEEPSEEK_BASE_URL": expected_url, "DEEPSEEK_API_KEY": expected_key}


def test_dsh_automatic_handoff_requires_key_or_native_credentials(tmp_path):
    from mac_system.agents.lead_adapters import quota_fallback

    config = settings(DEEPSEEK_API_KEY=None, DSH_HOME=tmp_path, VOLCENGINE_API_KEY=None)
    def route():
        return quota_fallback(config, "kimi_code", {"dsh"}, lambda *_: False)

    assert route() is None
    (tmp_path / ".credentials.yaml").write_text("fixture: true")
    assert route() == ("dsh", "deepseek-flash")


def test_official_credentials_never_reuse_other_channel_key():
    config = settings(DEEPSEEK_API_KEY=None)
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        ds_model_runtime(config, "claude_code", "deepseek-flash")
    # DSH may use its native credential store when no explicit key exists.
    _, env = ds_model_runtime(config, "dsh", "deepseek-flash")
    assert "DEEPSEEK_API_KEY" not in env
    config.anthropic_base_url = "https://api.deepseek.com/anthropic/"
    assert ds_model_runtime(config, "claude_code", "deepseek-pro")[1]["ANTHROPIC_AUTH_TOKEN"] == "old-test-token"


@pytest.mark.parametrize("overrides", [
    {"DEEPSEEK_API_KEY": "ark-test-key"},
    {"DEEPSEEK_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding"},
    {"DEEPSEEK_BASE_URL": "https://api.deepseek.com.example/v1"},
    {"DEEPSEEK_API_KEY": None, "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
     "ANTHROPIC_AUTH_TOKEN": "ark-test-key"},
])
def test_channel_switch_does_not_forward_a_foreign_credential(root_context, overrides):
    from mac_system.agents.lead_adapters import alternate_model, quota_fallback
    from mac_system.core.provider_status import status_lines

    config = settings(**overrides)
    session, _ = root_context
    def unavailable(_provider, channel):
        return channel == "volcengine"

    for provider in ("claude_code", "dsh"):
        context = write_ds_selection({}, provider, "volcengine", "flash")
        assert alternate_channel(config, provider, "volcengine-flash") is None
        assert alternate_model(config, provider, context, unavailable) is None
        with pytest.raises(RuntimeError, match="独立的官方凭据"):
            ds_model_runtime(config, provider, "deepseek-flash")
        assert ds_model_runtime(config, provider, "volcengine-flash")[0] == "deepseek-v4-flash"
    assert quota_fallback(config, "kimi_code", {"claude_code", "dsh"}, unavailable) is None
    lines = [line for line in status_lines(session, config) if "（官方）" in line]
    assert len(lines) == 2 and all("暂不可用" in line and "test-key" not in line for line in lines)


def test_separate_official_token_with_ark_default():
    config = settings(DEEPSEEK_BASE_URL="https://ark.cn-beijing.volces.com/api/coding",
                      DEEPSEEK_API_KEY="ark-test-key", ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic")
    assert alternate_channel(config, "dsh", "volcengine-flash") == "deepseek"
    assert ds_model_runtime(config, "dsh", "deepseek-flash")[1]["DEEPSEEK_API_KEY"] == "old-test-token"
    assert ds_model_runtime(config, "claude_code", "deepseek-pro")[1]["ANTHROPIC_AUTH_TOKEN"] == "old-test-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude_code", "dsh"])
async def test_missing_key_or_invalid_choice_preserves_conversation(root_context, provider):
    session, engine = root_context
    engine.settings = settings(VOLCENGINE_API_KEY=None)
    engine.store.ensure("proj-root", provider=provider)
    engine.store.set_native_thread("proj-root", "keep-thread")
    runtime = AsyncMock()
    root._ROOT_THREADS["proj-root"] = root._RootHandle(runtime, asyncio.get_running_loop(), provider)
    before = dict(session.get(Project, "proj-root").context)
    assert [row["model"] for row in await engine.list_lead_models("proj-root")] == ["deepseek-flash", "deepseek-pro"]
    for choice, error in [("volcengine-flash", "VOLCENGINE_API_KEY"), ("unlisted", "未知 DS 模型")]:
        with pytest.raises(RuntimeError, match=error):
            await engine.set_lead_model("proj-root", choice)
    assert engine.store.ensure("proj-root").native_thread_id == "keep-thread"
    assert session.get(Project, "proj-root").context == before
    runtime.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_choices_are_isolated_by_project_and_provider(root_context):
    session, engine = root_context
    engine.settings = settings()
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "lead_model": "codex-choice"}
    other = Project(id="other", name="other", task_type="feature", description="other",
                    workspace_path=project.workspace_path, context={
                        channel_context_key("dsh"): "deepseek",
                        size_context_key("dsh"): "pro",
                    })
    session.add_all([project, other])
    session.commit()
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    for provider, choice in [("claude_code", "volcengine-flash"), ("dsh", "deepseek-pro")]:
        captured = []
        runtime = AsyncMock(thread_id="new-thread")
        engine.lead_runtime_registry.register(provider, lambda context: captured.append(context.lead_model) or runtime)
        await engine.set_lead_provider(project.id, provider)
        engine.store.set_native_thread(project.id, "old-thread")
        assert await engine.set_lead_model(project.id, choice) == (None, choice)
        assert engine.store.ensure(project.id).native_thread_id is None
        # The registry receives the provider-specific choice, not the Codex override.
        assert await engine._root_thread(project) is runtime
        assert captured == [choice]
        engine.store.set_native_thread(project.id, "new-thread")
        assert await engine.set_lead_model(project.id, choice) == (choice, choice)
        assert engine.store.ensure(project.id).native_thread_id == "new-thread"
    assert project.context["lead_model"] == "codex-choice"
    assert read_ds_selection(project.context, "claude_code") == ("volcengine", "flash")
    assert read_ds_selection(project.context, "dsh") == ("deepseek", "pro")
    assert "lead_model_claude_code" not in project.context
    assert other.context == {channel_context_key("dsh"): "deepseek",
                             size_context_key("dsh"): "pro"}
    await engine.set_lead_model(project.id, None)
    assert read_ds_selection(project.context, "dsh") == (None, None)
    assert channel_context_key("dsh") not in project.context
    assert read_ds_selection(project.context, "claude_code") == ("volcengine", "flash")


@pytest.mark.asyncio
async def test_model_switch_rechecks_provider_after_waiting_for_lock(root_context):
    _, engine = root_context
    lock = await root.get_default_lock_manager().acquire("proj-root")
    async with lock:
        pending = asyncio.create_task(engine.set_lead_model("proj-root", "volcengine-flash", expected_provider="claude_code"))
        await asyncio.sleep(0)
        engine.store.switch_provider("proj-root", "dsh")
        engine.store.set_native_thread("proj-root", "keep-dsh-thread")
    with pytest.raises(RuntimeError, match="执行助手已变化"):
        await pending
    assert engine.store.ensure("proj-root").native_thread_id == "keep-dsh-thread"


def test_parse_and_compose_ds_choice_are_inverse_and_single_sourced():
    for channel in ("deepseek", "volcengine"):
        for size in ("flash", "pro"):
            choice = compose_ds_choice(channel, size)
            assert parse_ds_choice(choice) == (channel, size)
            assert selection_to_choice((channel, size)) == choice
    assert selection_to_choice((None, None)) is None
    # None / display sentinel / unknown values all mean "host default".
    assert parse_ds_choice(None) is None
    assert parse_ds_choice("default") is None
    assert parse_ds_choice("gpt-6.2-sol") is None
    with pytest.raises(RuntimeError, match="未知 DS 渠道"):
        compose_ds_choice("azure", "flash")


def test_model_default_is_none_for_ds_assistants():
    assert model_default("codex") == "gpt-6.2-sol"
    assert model_default("claude_code") is None
    assert model_default("dsh") is None


def test_read_write_ds_selection_uses_separate_keys_and_migrates_legacy():
    # Fresh write stores channel/size keys, never the combined wire string.
    context = write_ds_selection({"unrelated": 1}, "dsh", "volcengine", "pro")
    assert context == {"unrelated": 1,
                       channel_context_key("dsh"): "volcengine",
                       size_context_key("dsh"): "pro"}
    assert read_ds_selection(context, "dsh") == ("volcengine", "pro")
    assert selection_to_choice(read_ds_selection(context, "dsh")) == "volcengine-pro"

    # Legacy combined key is still readable and a write migrates it away.
    legacy = {"lead_model_dsh": "deepseek-pro"}
    assert read_ds_selection(legacy, "dsh") == ("deepseek", "pro")
    migrated = migrate_legacy_ds_selection(legacy, "dsh")
    assert read_ds_selection(migrated, "dsh") == ("deepseek", "pro")
    assert "lead_model_dsh" not in migrated

    # Invalid or empty values mean the host default.
    assert read_ds_selection({"lead_model_dsh": "gpt-6.2-sol"}, "dsh") == (None, None)
    assert read_ds_selection({}, "dsh") == (None, None)
    assert read_ds_selection(
        {channel_context_key("dsh"): "volcengine", size_context_key("dsh"): "bogus"},
        "dsh") == ("volcengine", "flash")

    # Resetting to the default removes both keys and the legacy key.
    cleared = write_ds_selection(context, "dsh", None, None)
    assert channel_context_key("dsh") not in cleared
    assert size_context_key("dsh") not in cleared
    with pytest.raises(RuntimeError, match="未知 DS 渠道/规格组合"):
        write_ds_selection({}, "dsh", "azure", "flash")


def test_quota_failure_detection_covers_claude_and_dsh_errors():
    assert is_quota_failure("API Error: 402 Insufficient Balance (request_id: abc)")
    assert is_quota_failure('{"message": "Insufficient Balance (request_id: x)", "code": "QUOTA", "status": 402}')
    assert is_quota_failure("HTTP 402 billing_error: payment required")
    assert is_quota_failure("Provider quota exceeded for this account")
    assert is_quota_failure("Error code: 403 - You've reached your concurrent request limit. "
                            "Please wait for your ongoing requests to finish.")
    assert is_quota_failure('{"type":"error","error":{"type":"access_terminated_error"}}')
    assert not is_quota_failure("HTTP 500 internal server error")
    assert not is_quota_failure("connection refused")
    assert not is_quota_failure("")


def test_alternate_channel_prefers_configured_key_and_skips_current():
    # Explicit deepseek choice -> volcengine when the ark key exists.
    assert alternate_channel(settings(), "claude_code", "deepseek-flash") == "volcengine"
    # Current channel inferred from the anthropic base URL, not only /model state.
    assert alternate_channel(settings(), "claude_code", None) == "deepseek"
    # Current volcengine -> back to official for both providers (DSH native store counts).
    assert alternate_channel(settings(VOLCENGINE_API_KEY=None), "claude_code", "volcengine-flash") == "deepseek"
    assert alternate_channel(settings(), "dsh", "volcengine-flash") == "deepseek"
    # No alternate configured. DSH can still fall back to its native official
    # credential store, so "no explicit key" is not "no channel" for DSH.
    assert alternate_channel(settings(VOLCENGINE_API_KEY=None), "claude_code", "deepseek-flash") is None
    assert alternate_channel(settings(DEEPSEEK_API_KEY=None, VOLCENGINE_API_KEY=None), "dsh", "volcengine-flash") == "deepseek"


def _quota_turn_result(thread_id="t-quota", message="API Error: 402 Insufficient Balance"):
    return TurnResult(thread_id, "turn-1", "failed", None, (
        AgentEvent(kind="turn/completed", thread_id=thread_id, turn_id="turn-1",
                   payload={"turn": {"id": "turn-1", "status": "failed",
                                     "error": {"message": message}}}),
    ))


_KIMI_LIMIT_DETAIL = ("Error code: 403 - {'error': {'message': \"You've reached your concurrent "
                      "request limit. Please wait for your ongoing requests to finish and try "
                      "again.\", 'type': 'access_terminated_error'}}")


@pytest.mark.asyncio
async def test_kimi_quota_failure_auto_switches_provider_and_retries_turn(root_context):
    session, engine = root_context
    engine.settings = settings(ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic")
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="kimi_code")
    engine.store.set_native_thread("proj-root", "old-kimi-thread")
    kimi_runtime = AsyncMock(thread_id="old-kimi-thread")
    kimi_runtime.run_turn = AsyncMock(return_value=_quota_turn_result(
        "old-kimi-thread", message=_KIMI_LIMIT_DETAIL))
    claude_runtime = AsyncMock(thread_id="new-claude-thread")
    claude_runtime.run_turn = AsyncMock(return_value=TurnResult(
        "new-claude-thread", "turn-2", "completed", "完成", ()))
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("kimi_code", lambda context: kimi_runtime)
    engine.lead_runtime_registry.register("claude_code", lambda context: claude_runtime)
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    progress = root._ProgressState(started_monotonic=0.0, last_event_monotonic=0.0,
                                   last_event_at=project.updated_at, label="")
    _, result = await engine._run_with_failover(project, "继续", progress)
    assert result.status == "completed"
    assert claude_runtime.run_turn.await_count == 1
    durable = engine.store.ensure("proj-root")
    assert durable.provider == "claude_code"
    assert durable.native_thread_id is None
    context = session.get(Project, "proj-root").context
    assert context["execution_provider"] == "claude_code"
    assert read_ds_selection(context, "claude_code") == ("deepseek", "flash")
    assert "quota_failover" not in context
    assert any(row.message == "Quota takeover" and row.meta["from_provider"] == "kimi_code"
               for row in session.exec(select(EventLog).where(EventLog.project_id == "proj-root")))


@pytest.mark.asyncio
async def test_kimi_quota_failure_records_backend_status_and_success_clears_it(root_context):
    from mac_system.core.provider_status import unusable_backend
    session, engine = root_context
    engine.settings = settings(ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic")
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="kimi_code")
    engine.store.set_native_thread("proj-root", "old-kimi-thread")
    kimi_runtime = AsyncMock(thread_id="old-kimi-thread")
    kimi_runtime.run_turn = AsyncMock(return_value=_quota_turn_result(
        "old-kimi-thread", message=_KIMI_LIMIT_DETAIL))
    claude_runtime = AsyncMock(thread_id="new-claude-thread")
    claude_runtime.run_turn = AsyncMock(return_value=TurnResult(
        "new-claude-thread", "turn-2", "completed", "完成", ()))
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("kimi_code", lambda context: kimi_runtime)
    engine.lead_runtime_registry.register("claude_code", lambda context: claude_runtime)
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    progress = root._ProgressState(started_monotonic=0.0, last_event_monotonic=0.0,
                                   last_event_at=project.updated_at, label="")
    _, result = await engine._run_with_failover(project, "继续", progress)
    assert result.status == "completed"
    # The failure marked Kimi quota-exhausted; the successful retry on Claude
    # marked that backend ok (no-op when there was no mark).
    assert unusable_backend(session, "kimi_code", None) is not None
    assert unusable_backend(session, "claude_code", None) is None
    # A later successful turn on Kimi clears its mark.
    from mac_system.core.provider_status import record_backend_status
    record_backend_status(session, "kimi_code", None, "ok")
    assert unusable_backend(session, "kimi_code", None) is None


@pytest.mark.asyncio
async def test_proactive_switch_avoids_turn_on_fresh_quota_mark(root_context):
    from mac_system.core.provider_status import record_backend_status
    session, engine = root_context
    engine.settings = settings(ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic")
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="kimi_code")
    engine.store.set_native_thread("proj-root", "old-kimi-thread")
    record_backend_status(session, "kimi_code", None, "quota_exhausted", _KIMI_LIMIT_DETAIL)
    kimi_runtime = AsyncMock(thread_id="old-kimi-thread")
    kimi_runtime.run_turn = AsyncMock(return_value=TurnResult(
        "old-kimi-thread", "turn-1", "completed", "不该执行", ()))
    claude_runtime = AsyncMock(thread_id="new-claude-thread")
    claude_runtime.run_turn = AsyncMock(return_value=TurnResult(
        "new-claude-thread", "turn-2", "completed", "完成", ()))
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("kimi_code", lambda context: kimi_runtime)
    engine.lead_runtime_registry.register("claude_code", lambda context: claude_runtime)
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    progress = root._ProgressState(started_monotonic=0.0, last_event_monotonic=0.0,
                                   last_event_at=project.updated_at, label="")
    _, result = await engine._run_with_failover(project, "继续", progress)
    assert result.status == "completed"
    kimi_runtime.run_turn.assert_not_awaited()
    assert claude_runtime.run_turn.await_count == 1
    assert engine.store.ensure("proj-root").provider == "claude_code"


@pytest.mark.asyncio
async def test_kimi_switch_skips_channels_marked_quota_exhausted(root_context, tmp_path):
    from mac_system.core.provider_status import record_backend_status
    session, engine = root_context
    engine.settings = settings(CLAUDE_BIN=_installed_cli(tmp_path, "claude"))
    engine.store.ensure("proj-root", provider="kimi_code")
    engine.store.set_native_thread("proj-root", "old-kimi-thread")
    project = session.get(Project, "proj-root")
    # Volcengine is configured but freshly marked; the switch must fall back
    # to the official channel and persist that explicit selection.
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted")
    observed = engine._backend_observation(project, "kimi_code")
    assert await engine._auto_switch_quota(project, _KIMI_LIMIT_DETAIL, observed) is True
    context = session.get(Project, "proj-root").context
    assert engine.store.ensure("proj-root").provider == "claude_code"
    assert context[channel_context_key("claude_code")] == "deepseek"
    assert context[size_context_key("claude_code")] == "flash"


@pytest.mark.asyncio
async def test_kimi_quota_failure_without_usable_target_keeps_project_unchanged(root_context):
    session, engine = root_context
    engine.settings = settings()
    # No alternate assistant registered: nothing to switch to, alert only.
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.store.ensure("proj-root", provider="kimi_code")
    engine.store.set_native_thread("proj-root", "keep-kimi-thread")
    project = session.get(Project, "proj-root")
    before_provider = engine.store.ensure("proj-root").provider
    before_context = dict(project.context or {})
    observed = engine._backend_observation(project, "kimi_code")
    assert await engine._auto_switch_quota(project, _KIMI_LIMIT_DETAIL, observed) is False
    assert engine.store.ensure("proj-root").provider == before_provider
    assert engine.store.ensure("proj-root").native_thread_id == "keep-kimi-thread"
    assert session.get(Project, "proj-root").context == before_context


@pytest.mark.asyncio
async def test_quota_failure_auto_switches_channel_and_retries_turn(root_context):
    session, engine = root_context
    engine.settings = settings(ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic")
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="claude_code")
    engine.store.set_native_thread("proj-root", "old-thread")
    runtime = AsyncMock(thread_id="old-thread")
    runtime.run_turn = AsyncMock(side_effect=[_quota_turn_result("old-thread"),
                                              TurnResult("new-thread", "turn-2", "completed", "完成", ())])
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("claude_code", lambda context: runtime)
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    progress = root._ProgressState(started_monotonic=0.0, last_event_monotonic=0.0,
                                   last_event_at=project.updated_at, label="")
    _, result = await engine._run_with_failover(project, "继续", progress)
    assert result.status == "completed"
    assert runtime.run_turn.await_count == 2
    assert read_ds_selection(session.get(Project, "proj-root").context, "claude_code") == ("volcengine", "flash")
    assert "lead_model_claude_code" not in project.context
    assert "quota_failover" not in project.context
    assert engine.store.ensure("proj-root").native_thread_id is None
    assert any("quota" in (row.message or "").lower()
               for row in session.exec(select(EventLog).where(EventLog.project_id == "proj-root")))


@pytest.mark.asyncio
async def test_saved_channel_survives_legacy_return_marker_and_recovery(root_context, monkeypatch):
    from mac_system.core.provider_status import record_backend_status

    session, engine = root_context
    engine.settings = settings()
    project = session.get(Project, "proj-root")
    project.context = write_ds_selection({
        **project.context, "execution_provider": "claude_code",
        "quota_failover": {
            "original_provider": "claude_code", "temporary_provider": "claude_code",
            "original_channel": "deepseek", "original_choice": "deepseek-pro",
        },
    }, "claude_code", "volcengine", "flash")
    engine.store.ensure(project.id, provider="claude_code")
    engine.store.set_native_thread(project.id, "working-thread")
    record_backend_status(session, "claude_code", "deepseek", "ok")
    session.expire_all()
    runtime = AsyncMock(thread_id="working-thread", active_model="deepseek-v4-flash")
    runtime.run_turn.return_value = TurnResult("working-thread", "turn-3", "completed", "完成", ())
    monkeypatch.setattr(engine, "_root_thread", AsyncMock(return_value=runtime))
    engine._turn_timings[project.id] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    progress = root._ProgressState(0.0, 0.0, project.updated_at, "")
    await engine._run_with_failover(project, "继续", progress)
    runtime.run_turn.assert_awaited_once()
    assert read_ds_selection(project.context, "claude_code") == ("volcengine", "flash")
    assert engine.store.ensure(project.id).native_thread_id == "working-thread"


@pytest.mark.asyncio
async def test_quota_failure_without_alternative_keeps_project_unchanged(root_context):
    session, engine = root_context
    engine.settings = settings(DEEPSEEK_API_KEY=None, VOLCENGINE_API_KEY=None)
    engine.store.ensure("proj-root", provider="dsh")
    engine.store.set_native_thread("proj-root", "keep-thread")
    project = session.get(Project, "proj-root")
    project.context = {"lead_model_dsh": "deepseek-pro"}
    session.add(project)
    session.commit()
    before = dict(project.context)
    observed = engine._backend_observation(project, "dsh")
    assert await engine._auto_switch_quota(project, "402 Insufficient Balance", observed) is False
    assert engine.store.ensure("proj-root").native_thread_id == "keep-thread"
    assert session.get(Project, "proj-root").context == before


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude_code", "dsh"])
async def test_ds_model_switch_saves_for_busy_project(root_context, provider):
    _, engine = root_context
    engine.settings = settings()
    engine.store.ensure("proj-root", provider=provider)
    engine.store.set_turn("proj-root", turn_id="active", status="running")
    await engine.set_lead_model("proj-root", "volcengine-flash")
    row = engine.store.ensure("proj-root")
    assert read_ds_selection(row.next_context({}), provider) == ("volcengine", "flash")
    assert row.active_turn_id == "active"
    assert read_ds_selection(engine.service.require_project("proj-root").context, provider) == (None, None)


def test_provider_usage_window_exhaustion():
    from mac_system.agents.ds_models import is_quota_failure
    assert is_quota_failure("Request rejected (429) · You have exceeded the 5-hour usage quota.")
    assert not is_quota_failure("Request rejected (429) · Please slow down.")


@pytest.mark.asyncio
async def test_saved_ds_choice_cannot_redirect_kimi_handoff_to_exhausted_channel(root_context, tmp_path):
    from mac_system.core.provider_status import record_backend_status, unusable_backend

    session, engine = root_context
    engine.settings = settings(ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic",
                               CLAUDE_MODEL="deepseek-v4-pro",
                               CLAUDE_BIN=_installed_cli(tmp_path, "claude"))
    engine.store.ensure("proj-root", provider="kimi_code")
    project = session.get(Project, "proj-root")
    project.context = write_ds_selection(project.context, "claude_code", "volcengine", "flash")
    record_backend_status(session, "claude_code", "deepseek", "quota_exhausted", model="deepseek-v4-pro")
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted", model="deepseek-v4-flash")
    observed = engine._backend_observation(project, "kimi_code")
    assert await engine._auto_switch_quota(project, _KIMI_LIMIT_DETAIL, observed)
    assert engine._backend_observation(project, "claude_code") == ("claude_code", "deepseek", "deepseek-v4-flash")
    await engine.set_lead_provider(project.id, "claude_code")
    assert unusable_backend(session, "claude_code", "deepseek", "deepseek-v4-pro")
    assert unusable_backend(session, "claude_code", "volcengine", "deepseek-v4-flash")
    await engine.set_lead_model(project.id, "volcengine-flash")
    assert not unusable_backend(session, "claude_code", "volcengine", "deepseek-v4-flash")


@pytest.mark.asyncio
async def test_manual_dsh_default_preserves_block_on_named_models(root_context):
    from mac_system.core.provider_status import record_backend_status, unusable_backend

    session, engine = root_context
    engine.settings = settings(DEEPSEEK_BASE_URL="https://ark.cn-beijing.volces.com/api/coding")
    engine.store.ensure("proj-root", provider="codex")
    record_backend_status(session, "dsh", "volcengine", "quota_exhausted")
    await engine.set_lead_provider("proj-root", "dsh")
    assert not unusable_backend(session, "dsh", "volcengine")
    assert unusable_backend(session, "dsh", "volcengine", "deepseek-v4-flash")
    assert unusable_backend(session, "dsh", "volcengine", "deepseek-v4-pro")
