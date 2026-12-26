"""Vision-failure auto-switch tests (C plan: 图片类 400 自动换视觉执行体).

The owner picked "C. 系统级自动切换": when a text-only model rejects image
input ("Model only support text input"), the runtime should automatically
switch the project's execution provider to one that supports vision (codex)
and retry the turn. Unlike quota failovers, vision capability is not restored
by switching channel, so the switch is permanent until the user explicitly
changes provider.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

import mac_system.core.root_agent as root
from mac_system.agents.ds_models import is_vision_failure
from mac_system.agents.root_runtime import (
    AgentEvent,
    ProjectLeadRuntimeRegistry,
    TurnResult,
)
from mac_system.config import Settings
from mac_system.models import EventLog
from tests.test_root_agent import root_context


def settings(**overrides):
    return Settings(_env_file=None, **{
        "DEEPSEEK_API_KEY": "official-test-key",
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
        "ANTHROPIC_AUTH_TOKEN": "old-test-token",
        **overrides,
    })


def _vision_turn_result(thread_id="t-vision", message="Model only support text input"):
    return TurnResult(thread_id, "turn-1", "failed", None, (
        AgentEvent(kind="turn/completed", thread_id=thread_id, turn_id="turn-1",
                   payload={"turn": {"id": "turn-1", "status": "failed",
                                     "error": {"message": message}}}),
    ))


def _progress_state(project):
    return root._ProgressState(started_monotonic=0.0, last_event_monotonic=0.0,
                               last_event_at=project.updated_at, label="")


# ---------------------------------------------------------------- detection


def test_is_vision_failure_true_for_text_only_model_errors():
    messages = [
        "Model only support text input, please user text prompt",
        "The model only supports text input. Image input is not supported.",
        "vision: this model does not support image input (400)",
        "图片和视频输入暂不支持，请使用文本输入",
        "model only support text input",
    ]
    for m in messages:
        assert is_vision_failure(m), f"expected vision failure: {m}"


def test_is_vision_failure_false_for_unrelated_errors():
    messages = [
        "API Error: 402 Insufficient Balance",
        "You've reached your concurrent request limit",
        "connection timed out",
        "stream encountered an error",
        "invalid api key",
        "",
        None,
    ]
    for m in messages:
        assert not is_vision_failure(m), f"unexpected vision failure: {m}"


# ---------------------------------------------------------------- switching


@pytest.mark.asyncio
async def test_vision_failure_auto_switches_to_codex_and_retries_turn(root_context):
    """claude_code (DeepSeek, text-only) gets a vision 400 -> switch to codex."""
    session, engine = root_context
    engine.settings = settings()
    project = session.get(root.Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="claude_code")
    engine.store.set_native_thread("proj-root", "old-ds-thread")
    claude_runtime = AsyncMock(thread_id="old-ds-thread")
    claude_runtime.run_turn = AsyncMock(return_value=_vision_turn_result("old-ds-thread"))
    codex_runtime = AsyncMock(thread_id="new-codex-thread")
    codex_runtime.run_turn = AsyncMock(return_value=TurnResult(
        "new-codex-thread", "turn-2", "completed", "看完了图表", ()))
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("claude_code", lambda context: claude_runtime)
    engine.lead_runtime_registry.register("codex", lambda context: codex_runtime)
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    _, result = await engine._run_with_failover(project, "看一下这张图表", _progress_state(project))
    assert result.status == "completed"
    assert codex_runtime.run_turn.await_count == 1
    durable = engine.store.ensure("proj-root")
    assert durable.provider == "codex"
    assert durable.native_thread_id is None
    context = session.get(root.Project, "proj-root").context
    assert context["execution_provider"] == "codex"
    assert any("图片" in (row.message or "") or "vision" in (row.message or "").lower()
               for row in session.exec(select(EventLog).where(EventLog.project_id == "proj-root")))


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["missing", "model", "during_close", "after_tool"])
async def test_vision_failure_without_codex_keeps_project_unchanged(root_context, block):
    """No codex provider registered -> report failure, do not touch the project."""
    session, engine = root_context
    engine.settings = settings()
    project = session.get(root.Project, "proj-root")
    project.feishu_chat_id = None
    engine.store.ensure("proj-root", provider="claude_code")
    engine.store.set_native_thread("proj-root", "keep-ds-thread")
    project.context = {**project.context, "lead_model": "gpt-6-luna"}
    session.commit()
    claude_runtime = AsyncMock(thread_id="keep-ds-thread")
    claude_runtime.run_turn = AsyncMock(return_value=_vision_turn_result("keep-ds-thread"))
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("claude_code", lambda context: claude_runtime)
    target = AsyncMock()
    if block != "missing":
        engine.lead_runtime_registry.register("codex", lambda context: target)
    model = root.lead_backend_model(engine.settings, "codex", project.context)
    assert model == "gpt-6-luna"
    if block == "model":
        root.record_backend_status(session, "codex", None, "quota_exhausted", model=model)
    if block == "during_close":
        original = engine._release_root
        async def close(*args):
            await original(*args)
            root.record_backend_status(session, "codex", None, "quota_exhausted", model=model)
        engine._release_root = close
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    if block == "after_tool":
        engine._turn_timings["proj-root"].first_tool = 1.0
    _, result = await engine._run_with_failover(project, "看一下这张图表", _progress_state(project))
    assert result.status == "failed"
    assert engine.store.ensure("proj-root").provider == "claude_code"
    target.run_turn.assert_not_awaited()
    assert engine.store.ensure("proj-root").native_thread_id == "keep-ds-thread"
    assert (session.get(root.Project, "proj-root").context or {}).get("execution_provider") is None


@pytest.mark.asyncio
async def test_vision_failure_from_vision_capable_providers_does_not_switch(root_context):
    """Kimi/Codex already support vision; a vision 400 there must not switch."""
    session, engine = root_context
    engine.settings = settings()
    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine._turn_timings["proj-root"] = root._TurnTiming(scheduled=0.0, run_started=0.0)
    for provider in ("kimi_code", "codex"):
        project = session.get(root.Project, "proj-root")
        project.feishu_chat_id = None
        durable = engine.store.ensure("proj-root")
        durable.provider = provider
        durable.native_thread_id = f"keep-{provider}-thread"
        session.add(durable)
        session.commit()
        runtime = AsyncMock(thread_id=f"keep-{provider}-thread")
        runtime.run_turn = AsyncMock(return_value=_vision_turn_result(f"keep-{provider}-thread"))
        engine.lead_runtime_registry.register(
            provider, lambda context, runtime=runtime: runtime)
        _, result = await engine._run_with_failover(project, "看一下这张图", _progress_state(project))
        assert result.status == "failed"
        assert engine.store.ensure("proj-root").provider == provider
        assert engine.store.ensure("proj-root").native_thread_id == f"keep-{provider}-thread"
        engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()