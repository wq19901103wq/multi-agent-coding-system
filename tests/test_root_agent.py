import asyncio
import importlib.util
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

import mac_system.core.delegation as delegation
import mac_system.core.root_agent as root_agent_module
from mac_system.agents.approval_adapter import UserInputRequest
from mac_system.agents.codex_approvals import (
    _native_approval_spec, _native_approval_resolution, codex_request,
)
from mac_system.agents.claude_runtime import ClaudeCodeThread
from mac_system.agents.codex_adapter import _codex_role_overrides
from mac_system.agents.codex_runtime import AppServerProtocolError, CodexAppServerThread
from mac_system.agents.root_runtime import (
    LeadCapabilities,
    _DELEGATION_GUIDANCE,
    AgentEvent,
    DynamicTool,
    ProjectLeadRuntimeContext,
    ProjectLeadRuntimeRegistry,
    ToolContext,
    TurnResult,
)
from mac_system.agents.runtime import AgentRuntimeResult, FakeRuntime
from mac_system.config import Settings
from mac_system.core.auto_recovery import build_disconnected_recovery_trigger
from mac_system.core.notification_service import (
    deliver_card,
    pending_maintenance_audits,
    pending_root_report_reconciliation,
    reconcile_maintenance_audit,
    reconcile_retried_root_report,
    retry_notification,
)
from mac_system.core.project_service import ProjectService
from mac_system.core.project_owner import ProjectOwnerResult
from mac_system.core.root_agent import (
    build_restart_recovery_trigger,
    _external_progress_detail,
    RootAgentEngine,
    _ProgressState,
    _TurnTiming,
    _external_progress_label,
    _external_tool_summary,
    _native_activity_card,
    _native_activity_detail,
    _native_child_summary,
    _native_status_card,
    _record_progress_small_step,
    _progress_card_body,
    _provider_selection_guidance,
    _root_profile_key,
    _start_progress_big_step,
    _turn_completion_card,
    resolve_root_user_input,
)
from mac_system.models import (
    ASYNC_USER_INPUT_STAGE,
    AgentSession,
    AgentWorkItem,
    Approval,
    BackendStatus,
    CardProjection,
    DynamicToolCall,
    EventLog,
    NotificationOutbox,
    Project,
    ProjectDecision,
    ProjectPolicy,
    ProjectOwnerReview,
    ProjectOwnerState,
    ProjectHistoryRound,
    ProjectUser,
    QuestionAnswer,
    QuestionInteraction,
    RootAgentSession,
)
from mac_system.core.root_sessions import RootSessionStore, recover_interrupted_native_turns
from mac_system.feishu import handlers as feishu_handlers
from mac_system.feishu.card import build_content_card
from mac_system.utils.usage import canonical_usage


class _FakeLeadBindings:
    def update_bindings(
        self, *, tools, event_handler, server_request_handler
    ) -> None:
        self.tools = {tool.name: tool for tool in tools}
        self.event_handler = event_handler
        self.server_request_handler = server_request_handler


def test_native_approval_specs_follow_codex_v2_response_shapes():
    command_questions, command_response = _native_approval_spec(
        "item/commandExecution/requestApproval",
        {
            "command": "git add -A",
            "cwd": "/workspace",
            "availableDecisions": ["accept", "acceptForSession", "decline"],
        },
    )
    assert "git add -A" in command_questions[0]["question"]
    assert command_response({"approval_decision": "允许本次"}) == {
        "decision": "accept"
    }
    assert command_response({"approval_decision": "本会话允许"}) == {
        "decision": "acceptForSession"
    }
    with pytest.raises(ValueError, match="native option"):
        command_response({"approval_decision": "不存在的选择"})

    execpolicy_decision = {
        "acceptWithExecpolicyAmendment": {
            "execpolicy_amendment": ["python", "-m", "pytest"],
        }
    }
    policy_questions, policy_response = _native_approval_spec(
        "item/commandExecution/requestApproval",
        {
            "command": "python -m pytest -q",
            "cwd": "/workspace",
            "availableDecisions": [
                "accept",
                execpolicy_decision,
                "cancel",
            ],
        },
    )
    policy_options = policy_questions[0]["options"]
    assert [option["label"] for option in policy_options] == [
        "允许本次",
        "允许规则：python -m pytest",
        "拒绝并停止",
    ]
    assert '["python", "-m", "pytest"]' in policy_questions[0]["reason"]
    assert "跨会话" in policy_questions[0]["reason"]
    assert "带有更多参数" in policy_questions[0]["reason"]
    assert policy_response(
        {"approval_decision": "允许规则：python -m pytest"}
    ) == {"decision": execpolicy_decision}

    network_decision = {
        "applyNetworkPolicyAmendment": {
            "network_policy_amendment": {
                "host": "packages.example.test",
                "action": "allow",
            }
        }
    }
    network_questions, network_response = _native_approval_spec(
        "item/commandExecution/requestApproval",
        {
            "command": "download dependencies",
            "cwd": "/workspace",
            "availableDecisions": ["accept", network_decision, "cancel"],
        },
    )
    network_label = network_questions[0]["options"][1]["label"]
    assert network_label == "本会话允许访问 packages.example.test"
    assert network_response({"approval_decision": network_label}) == {
        "decision": network_decision
    }

    permission_questions, permission_response = _native_approval_spec(
        "item/permissions/requestApproval",
        {
            "cwd": "/workspace",
            "permissions": {"fileSystem": {"write": ["/workspace/.git"]}},
        },
    )
    assert permission_questions[0]["question"].startswith("是否授予")
    assert permission_response({"approval_decision": "允许本轮"}) == {
        "permissions": {"fileSystem": {"write": ["/workspace/.git"]}},
        "scope": "turn",
    }
    assert permission_response({"approval_decision": "拒绝"}) == {
        "permissions": {},
        "scope": "turn",
    }
    with pytest.raises(ValueError, match="native option"):
        permission_response({"approval_decision": "不存在的选择"})


def test_native_approval_truncation_preserves_distinct_native_decisions():
    prefix = "x" * (99 - len("允许规则："))
    decisions = [
        {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": [prefix, suffix]}}
        for suffix in ("one  two", "token=private-value")
    ]
    questions, respond = _native_approval_spec(
        "item/commandExecution/requestApproval",
        {"command": "review token=private-value", "availableDecisions": decisions},
    )
    labels = [option["label"] for option in questions[0]["options"]]
    assert len(set(labels)) == 2
    assert all(label == label.strip() for label in labels)
    reason = questions[0]["reason"]
    for label, expected_suffix in zip(labels, ("one  two", "token=[REDACTED]")):
        assert f"「{label}」" in reason
        assert json.dumps([prefix, expected_suffix], ensure_ascii=False) in reason
    assert "private-value" not in str(questions)
    for label, decision in zip(labels, decisions):
        assert respond({"approval_decision": label}) == {"decision": decision}


@pytest.mark.asyncio
async def test_native_answer_preserves_legacy_option_whitespace(root_context, monkeypatch):
    session, engine = root_context
    label = "允许规则：" + "x" * 93 + " "
    decision = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["review"]}}
    interaction = await engine.service.create_question_interaction(
        "proj-root", None, 1, "ACTIVE", "root_agent", "native_approval", "legacy",
        [{"question_id": "approval_decision", "question": "执行审阅？",
          "options": [{"key": label, "label": label}], "allow_free_text": False}],
        request_item_id="legacy-approval",
    )
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    await engine.service.submit_question_answer(question.id, label, label, False, "user")
    await engine.service.resolve_question_interaction(interaction.id)
    engine.store.set_turn("proj-root", turn_id="turn-original", status="waiting_user")
    future = asyncio.get_running_loop().create_future()

    def respond(selected):
        assert selected["approval_decision"] == label
        return {"decision": decision}

    pending = root_agent_module._PendingUserRequest(
        "proj-root", interaction.id, "legacy-approval", asyncio.get_running_loop(),
        future, respond,
    )
    monkeypatch.setitem(root_agent_module._PENDING_USER_REQUESTS, interaction.id, pending)
    assert resolve_root_user_input(engine.service, interaction.id)
    assert await asyncio.wait_for(future, 1) == {"decision": decision}
    assert engine.store.ensure("proj-root").active_turn_id == "turn-original"
    assert engine.store.ensure("proj-root").status == "running"
    assert len(session.exec(select(QuestionAnswer)).all()) == 1


def test_file_approval_shows_operations_and_move_destination_without_diff():
    questions, response = _native_approval_spec(
        "item/fileChange/requestApproval",
        {"reason": None, "grantRoot": "/workspace"},
        file_changes=[
            {"path": "/workspace/new.txt", "kind": {"type": "add"}},
            {"path": "/workspace/old.txt", "kind": {"type": "delete"}},
            {
                "path": "/workspace/before.txt",
                "kind": {"type": "update", "move_path": "/workspace/after.txt"},
                "diff": "PRIVATE_SOURCE_CONTENT",
            },
        ],
    )
    reason = questions[0]["reason"]
    assert "新增：/workspace/new.txt" in reason
    assert "删除：/workspace/old.txt" in reason
    assert "修改：/workspace/before.txt → /workspace/after.txt" in reason
    assert "范围：/workspace" in reason
    assert "PRIVATE_SOURCE_CONTENT" not in str(questions)
    assert response({"approval_decision": "本会话允许"}) == {
        "decision": "acceptForSession"
    }


@pytest.mark.parametrize("mismatch", ["project", "thread", "turn", "item", "type", "event"])
def test_file_approval_scope_uses_exact_native_identity(root_context, mismatch):
    session, engine = root_context
    params = {"threadId": "child-thread", "turnId": "turn-1", "itemId": "patch-1"}
    meta = {
        "profile_type": "root_agent_event",
        "kind": "item/started",
        "thread_id": "child-thread",
        "turn_id": "turn-1",
        "payload": {"item": {
            "id": "patch-1", "type": "fileChange",
            "changes": [{"path": "/tmp/correct.patch", "kind": {"type": "add"},
                         "diff": "PRIVATE_SOURCE_CONTENT"}],
        }},
    }
    session.add(EventLog(project_id="proj-root", level="INFO", message="native item", meta=meta))
    session.commit()
    wrong = root_agent_module.json.loads(root_agent_module.json.dumps(meta))
    wrong["payload"]["item"]["changes"][0]["path"] = "/tmp/wrong.patch"
    if mismatch in {"thread", "turn"}:
        wrong[f"{mismatch}_id"] = "unrelated"
    elif mismatch == "item":
        wrong["payload"]["item"]["id"] = "unrelated"
    elif mismatch == "type":
        wrong["payload"]["item"]["type"] = "commandExecution"
    elif mismatch == "event":
        wrong["kind"] = "item/completed"
    session.add(EventLog(
        project_id="other-project" if mismatch == "project" else "proj-root",
        level="INFO", message="native item", meta=wrong,
    ))
    session.commit()
    def scope(raw):
        return codex_request("item/fileChange/requestApproval", raw).file_scope

    assert engine._native_file_changes("proj-root", scope(params)) == [
        {"path": "/tmp/correct.patch", "kind": {"type": "add"}}
    ]
    assert engine._native_file_changes("proj-root", scope({**params, "itemId": "missing"})) == []
    assert engine._native_file_changes("proj-root", scope({"itemId": "patch-1"})) == []


def test_restart_recovery_trigger_keeps_exact_human_reply_context():
    trigger = build_restart_recovery_trigger(
        "继续 Owner 决定：改用 DeepSeek 做 Judge",
        [{
            "text": "我是说生成样本改用火山 DeepSeek，Judge 继续用 Codex。",
            "origin": "human",
            "reply_to": {"request": "样本生成接口要切到哪里？"},
        }],
    )

    assert "继续 Owner 决定：改用 DeepSeek 做 Judge" in trigger
    assert "用户原始上下文（优先于上述 Owner 转述）" in trigger
    assert "Judge 继续用 Codex" in trigger
    assert "回复对象：样本生成接口要切到哪里" in trigger


def test_resume_recent_instructions_and_public_reports_keep_distinct_windows(root_context):
    from sqlalchemy import inspect

    session, engine = root_context
    for n in range(1, 23):
        origin = "human" if n <= 6 else "project_owner"
        instructions = [{"text": f"request-{n:02}", "origin": origin}]
        if n == 20:
            instructions.append({"origin": "human_steer", "text": "暂停导出", "reply_to": {"request": "是否导出？"}})
        session.add(ProjectHistoryRound(
            id=f"history-{n}", sequence=n, project_id="proj-root", request_origin=origin,
            user_instructions=instructions, report_content=f"public-{n:02}", report_ref=f"report:{n}",
        ))
    session.commit()
    session.expunge_all()
    recent = engine.service.recent_human_history_rounds("proj-root")
    assert [row.id for row in recent] == ["history-20", "history-6", "history-5", "history-4", "history-3"]
    assert all("report_content" in inspect(row).unloaded for row in recent)
    words = root_agent_module.latest_project_human_context(engine.service, "proj-root")
    assert [item["text"] for item in words] == ["暂停导出", "request-06", "request-05", "request-04", "request-03"]
    assert words[0]["source_ref"] == "history-20:instruction:2"
    assert words[0]["reply_to"]["request"] == "是否导出？"
    project = session.get(Project, "proj-root")
    for trigger in (engine._handoff_public_context(project, "继续"),
                    build_disconnected_recovery_trigger(project, RootAgentSession(last_user_request="继续"), session)):
        assert "public-17" not in trigger
        assert [trigger.index(f"public-{n}") for n in range(18, 23)] == sorted(
            trigger.index(f"public-{n}") for n in range(18, 23))


def test_native_approval_resolution_matches_native_outcome():
    assert _native_approval_resolution(
        {"decision": "cancel"}
    ) == ("✅ AI Project Owner 已代你选择，当前轮次已停止", "stopping")
    assert _native_approval_resolution(
        {"decision": "decline"}
    ) == (
        "✅ AI Project Owner 已代你选择，已拒绝本次操作并继续处理",
        "running",
    )
    assert _native_approval_resolution(
        {
            "decision": {
                "acceptWithExecpolicyAmendment": {
                    "execpolicy_amendment": ["python", "-m", "pytest"],
                }
            }
        }
    ) == ("✅ AI Project Owner 已代你选择，已允许并继续处理", "running")


@pytest.fixture
def root_context(tmp_path, request):
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS.clear()
    if getattr(request, "param", None) == "pooled":
        db = create_engine(
            f"sqlite:///{tmp_path / 'pool.db'}", pool_size=6, max_overflow=0, pool_timeout=0.2
        )
    else:
        db = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(db)
    workspace = tmp_path / "project"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    with Session(db) as session:
        project = Project(
            id="proj-root",
            name="个人 Agent",
            task_type="feature",
            description="完善个人 Agent",
            current_state="ACTIVE",
            execution_status="idle",
            workspace_path=str(workspace),
            context={"orchestration_mode": "root_agent"},
        )
        session.add(project)
        session.commit()
        engine = RootAgentEngine(
            session,
            FakeRuntime({}),
            Settings(PROJECTS_DIR=tmp_path),
        )
        yield session, engine
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS.clear()


@pytest.mark.parametrize("provider,name,mcp", [
    ("codex", "Codex", True), ("kimi_code", "Kimi", True),
    ("claude_code", "Claude Code", True), ("dsh", "DeepSeek Harness", True),
])
def test_adapter_identity_for_progress_and_approval(root_context, provider, name, mcp):
    _, engine = root_context
    registry = engine.lead_runtime_registry
    assert registry.supports_mcp(provider) is mcp
    assert registry.display_name(provider) == name
    assert registry.capabilities(provider).cumulative_usage is (provider == "codex")
    engine.store.ensure("proj-root", provider=provider)
    engine._turn_timings["proj-root"] = _TurnTiming(scheduled=1, run_started=1, provider=provider)
    engine._update_progress("proj-root", label="接续")
    state = engine._progress["proj-root"]
    assert (state.root_provider_name, state.executor) == (name, f"{name} Root")
    assert engine._approval_provider("proj-root") == name


@pytest.mark.parametrize("fallback", ["", "kimi_code"])
def test_continuation_settings_apply_only_to_codex_lead(root_context, fallback):
    _session, engine = root_context
    engine.settings = Settings(
        _env_file=None,
        PROJECT_LEAD_FAILOVER_PROVIDER=fallback,
        CODEX_CONTINUATION_MAX_ATTEMPTS=2,
        CODEX_CONTINUATION_WAIT_BUDGET_SECONDS=90,
        CODEX_CONTINUATION_JITTER_RATIO=0.25,
    )
    context = ProjectLeadRuntimeContext(
        cwd=Path(engine.service.require_project("proj-root").workspace_path),
        tools=(),
    )

    codex = engine.lead_runtime_registry.create("codex", context)
    kimi = engine.lead_runtime_registry.create("kimi_code", context)

    assert codex.continuation_max_attempts == 2
    assert codex.continuation_wait_budget_seconds == 90
    assert codex.continuation_jitter_ratio == 0.25
    assert not hasattr(kimi, "continuation_max_attempts")


def test_claude_lead_uses_native_settings_and_host_bindings(root_context):
    _session, engine = root_context
    engine.settings = Settings(_env_file=None, CLAUDE_BIN="/native/claude",
                               CLAUDE_MODEL="configured-model",
                               ANTHROPIC_AUTH_TOKEN="test-only-token",
                               ANTHROPIC_BASE_URL="https://provider.example")
    context = ProjectLeadRuntimeContext(cwd=Path("/project"), tools=())
    runtime = engine.lead_runtime_registry.create("claude_code", context)
    assert runtime.provider_id == "claude_code"
    assert runtime.append_system_prompt is None
    assert runtime.claude_bin == "/native/claude"
    assert runtime.active_model == "configured-model"
    assert runtime.cwd == context.cwd
    assert runtime.env["ANTHROPIC_AUTH_TOKEN"] == "test-only-token"
    assert runtime.env["ANTHROPIC_BASE_URL"] == "https://provider.example"
    assert "claude_code" in engine.lead_runtime_registry.available_providers()


@pytest.mark.asyncio
async def test_explicit_project_lead_switch_is_idle_and_does_not_run_turn(root_context):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "codex-thread")

    assert await engine.set_lead_provider("proj-root", "kimi_code") == (
        "codex", "kimi_code"
    )
    assert engine.store.ensure("proj-root").native_thread_id is None
    assert session.get(Project, "proj-root").context["execution_provider"] == "kimi_code"
    assert await engine.set_lead_provider("proj-root", "claude_code") == (
        "kimi_code", "claude_code"
    )
    assert engine.store.ensure("proj-root").provider == "claude_code"
    assert await engine.set_lead_provider("proj-root", "dsh") == ("claude_code", "dsh")
    assert engine.store.ensure("proj-root").provider == "dsh"
    with pytest.raises(RuntimeError, match="尚未接入"):
        await engine.set_lead_provider("proj-root", "unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "running"])
async def test_provider_switch_saves_without_waiting_for_turn(root_context, status):
    from mac_system.core.lock_manager import get_default_lock_manager

    session, engine = root_context
    engine.store.switch_provider("proj-root", "kimi_code")
    engine.store.set_native_thread("proj-root", "kimi-thread")
    engine.store.set_turn("proj-root", turn_id=None, status=status)
    context = dict(session.get(Project, "proj-root").context)
    lock = await get_default_lock_manager().acquire("proj-root")
    async with lock:
        assert await asyncio.wait_for(engine.set_lead_provider("proj-root", "codex"), 0.5) == (
            "kimi_code", "codex"
        )
        durable = engine.store.ensure("proj-root")
        assert durable.next_provider == "codex"
        assert durable.provider == "kimi_code"
        assert durable.native_thread_id == "kimi-thread"
        assert durable.status == status
        assert session.get(Project, "proj-root").context == context
    engine.store.set_turn("proj-root", turn_id=None, status="idle")
    await engine.multi_agent_mode("proj-root", "native")
    assert engine.store.ensure("proj-root").provider == "codex"
    assert not engine.store.ensure("proj-root").next_turn_settings


@pytest.mark.asyncio
async def test_owner_continuation_applies_choice_saved_before_restart(root_context, monkeypatch):
    session, engine = root_context
    engine.store.switch_provider("proj-root", "kimi_code")
    row = engine.store.set_native_thread("proj-root", "kimi-thread")
    row.next_turn_settings = {"provider": "codex", "new_thread": True}
    row.last_user_request = "continue"
    row.restart_recovery_pending = True
    session.commit()
    starts = []

    async def execute(project, text, state, **kwargs):
        active = engine.store.ensure(project.id)
        starts.append((active.provider, active.native_thread_id))
        if not active.native_thread_id:
            engine.store.set_native_thread(project.id, "fresh")
        turn = f"turn-{len(starts)}"
        thread = active.native_thread_id
        await engine._on_event(project.id, AgentEvent(
            "turn/started", thread, turn, {"turn": {"id": turn, "status": "inProgress"}},
        ))
        return None, TurnResult(thread, turn, "completed", "done", ())

    monkeypatch.setattr(engine, "_run_with_failover", execute)
    await engine.run("proj-root", "resume", request_origin="system_recovery",
                     recovery_thread_id="kimi-thread")
    await engine.run("proj-root", "after review", request_origin="project_owner")
    assert starts == [("kimi_code", "kimi-thread"), ("codex", None)]
    assert not row.next_turn_settings and row.active_turn_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status,turn_id", [("running", "active-turn"), ("idle", "active-turn")])
async def test_provider_switch_checks_durable_state_and_releases_lock(
    root_context, status, turn_id,
):
    _session, engine = root_context
    engine.store.set_native_thread("proj-root", "codex-thread")
    engine.store.set_turn("proj-root", turn_id=turn_id, status=status)
    assert await engine.set_lead_provider("proj-root", "kimi_code") == ("codex", "kimi_code")
    durable = engine.store.ensure("proj-root")
    assert durable.next_provider == "kimi_code"
    assert durable.provider == "codex"
    assert durable.native_thread_id == "codex-thread"
    assert durable.active_turn_id == turn_id
    assert await engine.set_lead_provider("proj-root", "codex") == ("kimi_code", "codex")
    assert not durable.next_turn_settings
    assert durable.native_thread_id == "codex-thread"


@pytest.mark.asyncio
async def test_provider_switch_preserves_unsubmitted_request_without_a_live_turn(root_context):
    session, engine = root_context
    engine.store.begin_turn("proj-root", user_request="not submitted")
    await engine.set_lead_provider("proj-root", "kimi_code")
    row = engine.store.ensure("proj-root")
    assert row.provider == "kimi_code" and not row.next_turn_settings
    assert row.status == "idle" and row.active_turn_id is None
    assert row.last_user_request == "not submitted"
    assert session.get(Project, "proj-root").context["queued_user_request_ts"]


@pytest.mark.asyncio
async def test_repeated_owner_dispatch_runs_one_review(root_context, monkeypatch):
    from unittest.mock import AsyncMock

    session, engine = root_context
    session.add(ProjectOwnerReview(
        id="review-repeated", project_id="proj-root", request_item_id="report:done",
        status="pending", outcome="pending",
    ))
    session.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    invocations = []
    async def review(self, project, **kwargs):
        invocations.append(kwargs["review_id"])
        entered.set()
        await release.wait()
        row = self.session.get(ProjectOwnerReview, kwargs["review_id"])
        row.status = "completed"
        self.session.add(row)
        self.session.commit()

    monkeypatch.setattr(root_agent_module, "_SERVICE_LOOP", asyncio.get_running_loop())
    monkeypatch.setattr(RootAgentEngine, "_review_delivered_report", review)
    monkeypatch.setattr("mac_system.feishu.accounts.create_feishu_bridge", lambda *args: AsyncMock())
    def dispatch():
        root_agent_module.schedule_project_owner_review(
            engine.bind, engine.runtime, engine.settings, "review-repeated"
        )

    dispatch()
    task = root_agent_module._OWNER_REVIEW_TASKS["review-repeated"]
    try:
        dispatch()  # duplicate before the job's database claim
        await asyncio.wait_for(entered.wait(), 1)
        dispatch()  # lost IPC acknowledgement while review is running
        assert root_agent_module._OWNER_REVIEW_TASKS["review-repeated"] is task
        release.set()
        await asyncio.wait_for(task, 1)
        assert invocations == ["review-repeated"]
        session.expire_all()
        assert session.get(ProjectOwnerReview, "review-repeated").status == "completed"
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_owner_initialization_error_closes_job_and_late_dispatch_is_ignored(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-test"
    session.commit()
    review = engine.service.ensure_project_owner_review_job(
        "proj-root", request_item_id="report:setup", native_turn_id="setup",
        title="report", content="done", user_request="request",
        report_card={"title": "report", "content": "done",
                     "message_id": "om-original", "projection_key": "root-result:setup:1"},
    )
    review_id = review.id
    def unavailable(*args):
        raise OSError("bridge unavailable")

    monkeypatch.setattr(root_agent_module, "_SERVICE_LOOP", asyncio.get_running_loop())
    monkeypatch.setattr("mac_system.feishu.accounts.create_feishu_bridge", unavailable)
    def dispatch():
        root_agent_module.schedule_project_owner_review(
            engine.bind, engine.runtime, engine.settings, review_id
        )
    dispatch()
    with pytest.raises(OSError, match="bridge unavailable"):
        await root_agent_module._OWNER_REVIEW_TASKS[review_id]
    session.expire_all()
    assert review.status == "failed" and review.last_error == "bridge unavailable"
    dispatch()
    assert review_id not in root_agent_module._OWNER_REVIEW_TASKS
    notice = session.exec(select(NotificationOutbox)).one()
    assert notice.status == "pending" and notice.attempt_count == 0
    assert notice.payload["lifecycle_status"] == "owner_review_failed"
    assert notice.payload["update_message_id"] == "om-original"
    assert "bridge unavailable" in str(notice.payload["card"])


def test_project_display_name_hides_internal_ids_and_compacts_long_names():
    internal = Project(
        id="proj-current",
        name="proj_20260806_151800_fad4f39ba9558e90",
        task_type="feature",
        description="test",
        workspace_path="/tmp/project",
    )
    named = Project(
        id="proj-named",
        name="这是一个很长但仍然有意义的用户项目名称",
        task_type="feature",
        description="test",
        workspace_path="/tmp/project",
    )

    assert RootAgentEngine._project_display_name(internal) == "当前项目"
    assert RootAgentEngine._project_display_name(named) == "这是一个很长但仍然有意义的用户项…"


def test_project_contract_tool_projects_existing_governance_without_new_state(
    root_context,
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    policy = engine.service.add_project_policies(
        project.id,
        [{
            "policy": "交互状态必须与后台一致",
            "evidence": "交互状态必须与后台一致",
            "source_ref": "message-policy",
            "kind": "explicit",
            "category": "interaction",
            "strength": "default",
            "source_time": "2026-08-15T09:00:00",
            "source_context": {
                "original_text": "交互状态必须与后台一致",
                "context_before": "先看最近一轮",
            },
        }],
        source_ref="message-policy",
    )[0]
    engine.service.add_project_policies(
        project.id,
        [{
            "policy": "旧格式规则不再进入活跃上下文",
            "evidence": "旧格式规则",
            "source_ref": "legacy-policy",
            "kind": "constraint",
            "category": "legacy",
        }],
        source_ref="legacy-policy",
    )
    decision = engine.service.create_project_decision(
        project.id,
        request_item_id="owner-next",
        native_turn_id="turn-owner",
        question="下一步",
        options=[],
        decision="先解决进度不可见",
        rationale="这是当前最大用户问题。",
        impact="手机端能判断是否卡住。",
        reversible=True,
        confidence="high",
        answer_payload={},
        context_refs=[],
        actor_model="owner-model",
        status="applied",
        decision_type="governance",
        execution_status="active",
        acceptance_criteria=["执行中持续显示当前动作"],
    )

    tool = next(
        item
        for item in engine._extension_tools(project)
        if item.name == "read_project_contract"
    )
    payload = tool.handler(
        {}, ToolContext("thread-1", "turn-1", "call-contract", tool.name)
    )

    assert "direction" not in payload
    assert payload["project_rules"][0]["policy_ref"] == policy.id
    assert payload["project_rules"][0]["source_type"] == "human"
    assert payload["project_rules"][0]["source_context"]["context_before"] == "先看最近一轮"
    assert len(payload["project_rules"]) == 1
    assert payload["unfinished_owner_commitments"][0]["decision_ref"] == decision.id


@pytest.mark.asyncio
async def test_human_request_enters_root_without_owner_preflight(
    root_context, monkeypatch
):
    session, engine = root_context
    session.add(ProjectUser(project_id="proj-root", open_id="ou-owner", role="owner"))
    project = session.get(Project, "proj-root")
    turns = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "root-after-alignment"
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, text):
            turns.append(text)
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-direct",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    result = await engine.run(project.id, "当前工作目录是什么？")

    assert result.status == "completed"
    assert turns == ["当前工作目录是什么？"]
    assert session.exec(select(ProjectDecision)).all() == []


@pytest.mark.asyncio
async def test_stop_cleans_provider_background_terminals(root_context):
    _session, engine = root_context
    calls = []

    class RunningRoot:
        async def interrupt(self, turn_id=None):
            calls.append(("interrupt", turn_id))
            return True

        async def clean_background_terminals(self):
            calls.append(("clean", None))

    engine.store.set_turn("proj-root", turn_id="turn-running", status="running")
    loop = asyncio.get_running_loop()
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = root_agent_module._RootHandle(
            RunningRoot(), loop, "codex"
        )

    assert await engine.interrupt("proj-root") is True
    assert calls == [("interrupt", "turn-running"), ("clean", None)]
    assert engine.store.ensure("proj-root").status == "idle"
    assert engine.service.require_project("proj-root").execution_status == "idle"


@pytest.mark.asyncio
async def test_stop_during_continuation_wait_preserves_thread_and_history(
    root_context, monkeypatch, tmp_path
):
    session, engine = root_context
    entered = asyncio.Event()
    requests = []
    turn_inputs = []
    runtime = CodexAppServerThread(codex_bin="codex", cwd=tmp_path, tools=[])
    runtime.thread_id = "thread-stop-wait"

    async def failed_turn(text, *, output_schema=None):
        turn_inputs.append(text)
        return TurnResult(
            thread_id=runtime.thread_id,
            turn_id="failed-turn",
            status="failed",
            final_message=None,
            events=(AgentEvent(
                kind="error",
                thread_id=runtime.thread_id,
                turn_id="failed-turn",
                payload={"error": {"codexErrorInfo": "responseStreamDisconnected"}},
            ),),
        )

    async def long_wait(_delay):
        entered.set()
        await asyncio.Event().wait()

    async def native_request(method, params):
        requests.append((method, params))
        return {}

    monkeypatch.setattr(runtime, "_run_turn_locked", failed_turn)
    monkeypatch.setattr(runtime, "_request", native_request)
    monkeypatch.setattr("mac_system.agents.codex_runtime._wait_for_server_capacity", long_wait)
    engine.store.set_native_thread("proj-root", runtime.thread_id)
    row = engine.store.begin_turn("proj-root", user_request="继续原任务")
    history_id = row.active_history_round_id
    engine.store.set_turn("proj-root", turn_id=None, status="idle")
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = root_agent_module._RootHandle(
            runtime, asyncio.get_running_loop(), "codex"
        )
    task = asyncio.create_task(runtime.run_turn("继续原任务"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert await asyncio.wait_for(engine.interrupt("proj-root"), 1) is True
        result = await asyncio.wait_for(task, 1)
        assert result.status == "interrupted"
        assert result.events[-1].payload["phase"] == "cancelled"
        assert turn_inputs == ["继续原任务"]
        assert requests == [(
            "thread/backgroundTerminals/clean", {"threadId": "thread-stop-wait"}
        )]
        assert engine.store.ensure("proj-root").native_thread_id == "thread-stop-wait"
        assert engine.store.ensure("proj-root").status == "idle"
        assert session.get(ProjectHistoryRound, history_id).report_status == "interrupted"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()


@pytest.mark.asyncio
async def test_shutdown_interrupts_active_root_before_closing_transport():
    calls = []

    class RunningRoot:
        active_turn_id = "turn-running"

        async def interrupt(self, turn_id=None):
            calls.append(("interrupt", turn_id))
            self.active_turn_id = None
            return True

        async def close(self):
            calls.append(("close", None))

    loop = asyncio.get_running_loop()
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["shutdown-project"] = (
            root_agent_module._RootHandle(RunningRoot(), loop, "codex")
        )

    await root_agent_module.close_root_threads()

    assert calls == [("interrupt", "turn-running"), ("close", None)]


@pytest.mark.asyncio
async def test_shutdown_queues_gracefully_interrupted_root_for_recovery(root_context):
    _session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")
    engine.store.begin_turn("proj-root", user_request="继续用户请求")
    engine.store.set_turn("proj-root", turn_id="turn-running", status="running")

    class RunningRoot:
        active_turn_id = "turn-running"

        async def interrupt(self, _turn_id=None):
            engine.store.finish_active_history_round(
                "proj-root", status="interrupted"
            )
            engine.store.set_turn("proj-root", turn_id=None, status="idle")
            self.active_turn_id = None
            return True

        async def close(self):
            return None

    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = (
            root_agent_module._RootHandle(
                RunningRoot(), asyncio.get_running_loop(), "codex", engine=engine
            )
        )

    await root_agent_module.close_root_threads()

    engine.session.expire_all()
    assert engine.store.ensure("proj-root").restart_recovery_pending is True
    assert engine.store.get_restart_recovery("proj-root") == (
        "thread-1", "继续用户请求", "human", None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "explicit_stop", "already_terminal", "should_recover"),
    [
        ("interrupted", False, False, True),
        ("completed", False, False, False),
        ("interrupted", True, False, False),
        ("completed", False, True, False),
    ],
)
async def test_shutdown_recovery_before_terminal_projection_finishes(
    root_context, monkeypatch, terminal_status, explicit_stop, already_terminal, should_recover
):
    _session, engine = root_context
    project_id = "proj-root"
    engine.store.set_native_thread(project_id, "thread-1")
    native_started = asyncio.Event()
    native_terminal = asyncio.Event()
    projecting_terminal = asyncio.Event()
    continue_shutdown = asyncio.Event()
    stop_requested = asyncio.Event()

    class RunningRoot:
        active_turn_id = "turn-running"

        async def interrupt(self, _turn_id=None):
            assert not already_terminal
            if explicit_stop and not stop_requested.is_set():
                stop_requested.set()
                await projecting_terminal.wait()
                return True
            self.active_turn_id = None
            native_terminal.set()
            await continue_shutdown.wait()
            return True

        async def clean_background_terminals(self):
            return None

        async def close(self):
            return None

    runtime = RunningRoot()

    async def run_native_turn(*_args, **_kwargs):
        engine.store.set_turn(
            project_id, turn_id=runtime.active_turn_id, status="waiting_user"
        )
        with root_agent_module._ROOT_THREADS_GUARD:
            root_agent_module._ROOT_THREADS[project_id] = root_agent_module._RootHandle(
                runtime, asyncio.get_running_loop(), "codex", engine=engine
            )
        native_started.set()
        await native_terminal.wait()
        return runtime, TurnResult(
            thread_id="thread-1",
            turn_id="turn-running",
            status=terminal_status,
            final_message=None,
            events=(),
        )

    async def block_terminal_projection(*_args, **_kwargs):
        assert _kwargs["restart_queued"] is should_recover
        projecting_terminal.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(engine, "_run_with_failover", run_native_turn)
    monkeypatch.setattr(engine, "_publish_turn_status", block_terminal_projection)
    run = asyncio.create_task(engine.run(project_id, "继续用户请求"))
    with root_agent_module._ROOT_TURN_TASKS_GUARD:
        root_agent_module._ROOT_TURN_TASKS.add(run)
    stop = shutdown = None
    try:
        await asyncio.wait_for(native_started.wait(), 2)
        if already_terminal:
            runtime.active_turn_id = None
        if explicit_stop:
            stop = asyncio.create_task(engine.interrupt(project_id))
            await asyncio.wait_for(stop_requested.wait(), 2)
        shutdown = asyncio.create_task(root_agent_module.close_root_threads())
        if already_terminal or explicit_stop:
            # A manual interrupt can be the only provider call. Deliver its
            # native terminal event while the stop acknowledgement is pending.
            handle = root_agent_module._ROOT_THREADS[project_id]
            async def wait_for_handoff():
                while handle.shutdown_round_id is None:
                    await asyncio.sleep(0)
            await asyncio.wait_for(wait_for_handoff(), 2)
            assert not shutdown.done()
            runtime.active_turn_id = None
            native_terminal.set()
        await asyncio.wait_for(projecting_terminal.wait(), 2)
        with Session(engine.bind) as restarted_session:
            store = root_agent_module.RootSessionStore(restarted_session)
            assert store.ensure(project_id).status == "idle"
            assert bool(store.get_restart_recovery(project_id)) is should_recover
        if stop is not None:
            assert await asyncio.wait_for(stop, 2)
        continue_shutdown.set()
        await asyncio.wait_for(shutdown, 2)
        assert run.cancelled()
        with Session(engine.bind) as restarted_session:
            store = root_agent_module.RootSessionStore(restarted_session)
            assert bool(store.get_restart_recovery(project_id)) is should_recover
    finally:
        with root_agent_module._ROOT_TURN_TASKS_GUARD:
            root_agent_module._ROOT_TURN_TASKS.discard(run)
        tasks = [task for task in (run, stop, shutdown) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_turn_timing_profile_contains_only_elapsed_protocol_milestones():
    timing = _TurnTiming(scheduled=100.0, run_started=100.125)
    timing.thread_ready = 100.5
    timing.turn_started = 100.75
    timing.first_item = 101.0
    timing.first_tool = 101.25
    timing.first_progress_card = 101.5
    timing.turn_completed = 103.0
    timing.final_card = 103.25
    timing.postprocess_completed = 104.0
    timing.protocol_duration_ms = 2_200

    profile = timing.profile(status="completed", turn_id="turn-1")

    assert profile == {
        "profile_type": "root_turn_timing",
        "turn_id": "turn-1",
        "status": "completed",
        "milestones_ms": {
            "queued": 0,
            "run_started": 125,
            "thread_ready": 500,
            "turn_started": 750,
            "first_item": 1000,
            "first_tool": 1250,
            "first_progress_card": 1500,
            "turn_completed": 3000,
            "final_card": 3250,
            "postprocess_completed": 4000,
            "total": 4000,
        },
        "protocol_duration_ms": 2200,
    }


def test_turn_timing_reports_per_turn_token_delta_not_thread_lifetime_total():
    timing = _TurnTiming(scheduled=1.0, run_started=1.0)
    timing.token_baseline = {
        "totalTokens": 100_000,
        "inputTokens": 90_000,
        "cachedInputTokens": 70_000,
        "outputTokens": 10_000,
    }
    timing.token_latest = {
        "totalTokens": 103_500,
        "inputTokens": 93_200,
        "cachedInputTokens": 72_800,
        "outputTokens": 10_300,
    }

    assert timing.turn_token_usage() == {
        "totalTokens": 3_500,
        "inputTokens": 3_200,
        "cachedInputTokens": 2_800,
        "outputTokens": 300,
    }
    assert timing.profile(status="completed", turn_id="turn-2")["token_usage"] == {
        "totalTokens": 3_500,
        "inputTokens": 3_200,
        "cachedInputTokens": 2_800,
        "outputTokens": 300,
    }


def test_turn_timing_counts_native_compaction_once_in_the_turn_delta():
    timing = _TurnTiming(scheduled=1.0, run_started=1.0)
    timing.token_baseline = {
        "totalTokens": 100_000,
        "inputTokens": 90_000,
        "outputTokens": 10_000,
    }
    timing.token_latest = {
        "totalTokens": 105_500,
        "inputTokens": 95_000,
        "outputTokens": 10_500,
    }
    timing.context_input_tokens = 18_400
    timing.context_compacted = True

    profile = timing.profile(status="completed", turn_id="turn-3")

    assert profile["token_usage"] == {
        "totalTokens": 5_500,
        "inputTokens": 5_000,
        "outputTokens": 500,
    }
    assert profile["context_input_tokens"] == 18_400
    assert profile["context_input_source"] == "last_model_input"
    assert profile["context_compacted"] is True


@pytest.mark.asyncio
async def test_oversized_resumed_thread_runs_original_messages_without_host_compaction(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine.store.set_native_thread(project.id, "persistent-thread")
    await engine.service.log_event(
        project.id,
        "INFO",
        "thread/tokenUsage/updated",
        meta={
            "kind": "thread/tokenUsage/updated",
            "thread_id": "persistent-thread",
            "payload": {
                "tokenUsage": {
                    "total": {"totalTokens": 1_000_000},
                    "last": {"inputTokens": 130_000},
                }
            },
        },
    )
    calls = []
    baselines = []
    workspaces = []

    class Root(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs["event_handler"]
            workspaces.append(kwargs["cwd"])

        async def create_thread(self):
            raise AssertionError("The existing thread must not be replaced")

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            calls.append(("resume", thread_id))
            return thread_id

        async def compact_thread(self):
            calls.append(("host-compact", self.thread_id))
            raise AssertionError("Compaction belongs to the native turn")

        async def run_turn(self, text):
            calls.append(("turn", text))
            baseline = engine._turn_timings[project.id].token_baseline
            baselines.append(baseline)
            await self.event_handler(AgentEvent(
                "thread/tokenUsage/updated", self.thread_id, "native-turn",
                {"tokenUsage": {
                    "total": {"totalTokens": baseline["totalTokens"] + 2_000},
                    "last": {"inputTokens": 130_000},
                }},
            ))
            return TurnResult(
                thread_id=self.thread_id,
                turn_id=f"native-turn-{len(baselines)}",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", Root)

    await engine.run(project.id, "先查看，不要修改文件")
    await engine.run(project.id, "继续查看当前状态")

    assert calls == [
        ("resume", "persistent-thread"),
        ("turn", "先查看，不要修改文件"),
        ("turn", "继续查看当前状态"),
    ]
    assert baselines == [{"totalTokens": 1_000_000}, {"totalTokens": 1_002_000}]
    assert [str(path) for path in workspaces] == [project.workspace_path]
    assert engine.store.ensure(project.id).native_thread_id == "persistent-thread"


@pytest.mark.asyncio
async def test_compaction_metrics_require_a_completed_root_item(root_context):
    _session, engine = root_context
    timing = _TurnTiming(scheduled=1.0, run_started=1.0, root_thread_id="root-thread")
    engine._turn_timings["proj-root"] = timing
    item = {"type": "contextCompaction", "id": "compact-1"}

    await engine._on_event("proj-root", AgentEvent(
        "item/started", "root-thread", "root-turn", {"item": item},
    ))
    assert timing.context_compacted is False

    await engine._on_event("proj-root", AgentEvent(
        "item/completed", "child-thread", "child-turn", {"item": item},
    ))
    assert timing.context_compacted is False

    await engine._on_event("proj-root", AgentEvent(
        "item/completed", "root-thread", "root-turn", {"item": item},
    ))
    assert timing.profile(status="completed", turn_id="root-turn")["context_compacted"] is True
    assert timing.turn_completed is None


def test_progress_card_attributes_token_usage_and_marks_unreported_providers():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=100.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="正在整理结果",
        root_usage={
            "totalTokens": 26_408,
            "inputTokens": 26_206,
            "cachedInputTokens": 24_064,
            "outputTokens": 202,
        },
        native_child_baselines={
            "child-1": {"totalTokens": 10, "inputTokens": 8, "outputTokens": 2}
        },
        native_child_latest={
            "child-1": {"totalTokens": 110, "inputTokens": 88, "outputTokens": 22}
        },
        native_child_models={"child-1": "gpt-5"},
        external_usage={"agent-1": ("Kimi Code", None)},
    )

    body = _progress_card_body(state, now_monotonic=101.0)

    assert "Token · Codex Root：26,408" in body
    assert "输入 26,206，其中缓存 24,064；输出 202" in body
    assert "Token · Codex 子 Agent：100" in body
    assert "Token · Kimi Code：后端未报告" in body
    assert "Token · 可核验合计：26,508（不含 1 个未报告执行项）" in body
    assert "执行链：Codex → Codex 子 Agent → Kimi Code" in body


def test_external_usage_normalizes_provider_specific_counter_names():
    usage = canonical_usage(
        {
            "input_tokens": 30,
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 5,
            "output_tokens": 10,
            "total_tokens": 65,
        }
    )

    assert usage == {
        "totalTokens": 65,
        "inputTokens": 30,
        "cacheReadInputTokens": 20,
        "cacheCreationInputTokens": 5,
        "outputTokens": 10,
    }


@pytest.mark.asyncio
async def test_root_uses_native_codex_environment_and_multi_agent(
    root_context, monkeypatch
):
    session, engine = root_context
    captured = {}

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "root-thread"
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, _text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-1",
                status="completed",
                final_message="已完成本轮工作",
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run("proj-root", "优化项目")

    assert captured["sandbox"] == "workspace-write"
    assert captured["approval_policy"] == "on-request"
    assert captured["environments"] is None
    assert captured["codex_home"] is None
    assert [tool.name for tool in captured["tools"]] == [
        "read_project_contract",
        "list_external_agents",
        "run_external_agent",
        "run_external_agents",
        "list_open_work_items",
        "settle_work_item",
        "propose_demand",
        "list_agents",
        "delegate_tasks",
    ]
    assert [t.name for t in captured["tools"] if t.mcp_only] == ["list_agents", "delegate_tasks"]
    assert captured["developer_instructions"] is None
    assert captured["thread_config"] == {
        "model": "gpt-6.2-sol",
        "model_reasoning_effort": "xhigh",
        "model_provider": "mac_openai_https",
        "model_providers.mac_openai_https": {
            "name": "OpenAI HTTPS",
            "wire_api": "responses",
            "requires_openai_auth": True,
            "supports_websockets": False,
            "stream_max_retries": 10,
        },
        "features.multi_agent_v2": {
            "enabled": True,
            "disable_native_tools": True,
            "root_agent_usage_hint_text": (
                "Earlier Codex slot counts apply only to native spawn_agent, disabled here. "
                "MAC delegation has no local concurrency slots. Each top-level submission shares "
                "its task limit with descendants. Independent batches can overlap."
            ),
            "multi_agent_mode_hint_text": _DELEGATION_GUIDANCE,
        },
        "features.default_mode_request_user_input": True,
        "sandbox_workspace_write.network_access": True,
    }
    root = session.exec(select(RootAgentSession)).one()
    assert root.native_thread_id == "root-thread"
    assert session.get(Project, "proj-root").execution_status == "idle"


@pytest.mark.asyncio
async def test_root_uses_persisted_project_lead_provider_through_registry(root_context):
    _session, engine = root_context
    turns: list[str] = []

    class AlternativeLead(_FakeLeadBindings):
        def __init__(self, context):
            self.thread_id = None
            self.active_turn_id = None
            self.active_model = "alternative-model"
            self.update_bindings(
                tools=list(context.tools),
                event_handler=context.event_handler,
                server_request_handler=context.server_request_handler,
            )

        async def create_thread(self, *, session_start_source=None):
            self.thread_id = "alternative-thread"
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, text, *, output_schema=None):
            turns.append(text)
            state = engine._progress["proj-root"]
            assert (state.root_provider_name, state.executor, state.root_model) == (
                "Pi", "Pi Root", "alternative-model",
            )
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="alternative-turn",
                status="completed",
                final_message=None,
                events=(),
            )

        async def steer(self, _turn_id, _text):
            return None

        async def interrupt(self, _turn_id=None):
            return True

        async def close(self):
            return None

    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("pi", AlternativeLead, display_name="Pi")
    engine.store.ensure("proj-root", provider="pi")

    await engine.run("proj-root", "由替代 Project Lead 执行")

    assert turns == ["由替代 Project Lead 执行"]


@pytest.mark.asyncio
async def test_project_messages_resume_the_same_native_root_thread(
    root_context, monkeypatch
):
    _, engine = root_context
    calls = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "persistent-root"
            calls.append(("create", self.thread_id))
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            calls.append(("resume", thread_id))
            return thread_id

        async def run_turn(self, text):
            calls.append(("turn", text))
            return TurnResult(
                thread_id=self.thread_id,
                turn_id=f"turn-{len(calls)}",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run("proj-root", "第一轮")
    await engine.run("proj-root", "第二轮")

    assert calls == [
        ("create", "persistent-root"),
        ("turn", "第一轮"),
        ("turn", "第二轮"),
    ]


@pytest.mark.asyncio
async def test_provider_contract_change_never_replaces_persistent_root_thread(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {**(project.context or {}), "root_agent_profile": "old-contract"}
    session.add(project)
    durable = engine.store.ensure(project.id)
    durable.native_thread_id = "existing-thread"
    durable.status = "failed"
    session.add(durable)
    session.commit()
    calls = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self, **_kwargs):
            calls.append("create")
            self.thread_id = "replacement-thread"
            return self.thread_id

        async def resume_thread(self, thread_id):
            calls.append(("resume", thread_id))
            self.thread_id = thread_id
            return thread_id

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    root = await engine._root_thread(project)

    assert root.thread_id == "existing-thread"
    assert calls == [("resume", "existing-thread")]
    assert engine.store.ensure(project.id).native_thread_id == "existing-thread"


@pytest.mark.asyncio
async def test_every_turn_seeds_a_big_step_from_the_user_request(
    root_context, monkeypatch
):
    _, engine = root_context
    observed_steps: list[str] = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "root-without-commentary"
            return self.thread_id

        async def run_turn(self, _text):
            observed_steps.extend(
                step.title for step in engine._progress["proj-root"].big_steps
            )
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-without-commentary",
                status="completed",
                final_message="直接回答，不产生 commentary 或工具事件。",
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run(
        "proj-root",
        "[内部卡片上下文]\n解释为什么简单问答有时没有大步骤",
        visible_request="解释为什么简单问答有时没有大步骤",
    )

    assert observed_steps == ["解释为什么简单问答有时没有大步骤"]


@pytest.mark.asyncio
async def test_runtime_exception_records_failure_with_current_visible_request(
    root_context, monkeypatch
):
    session, engine = root_context

    class FailingRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "failing-root"
            return self.thread_id

        async def run_turn(self, _text):
            raise RuntimeError("provider connection closed")

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FailingRoot)

    with pytest.raises(RuntimeError, match="provider connection closed"):
        await engine.run(
            "proj-root",
            "[内部卡片上下文]\n继续完成项目",
            visible_request="继续完成项目",
        )

    history = session.exec(select(ProjectHistoryRound)).one()
    assert [instruction["text"] for instruction in history.user_instructions] == ["继续完成项目"]
    assert history.report_status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_failure", [False, True])
async def test_runtime_exception_persists_failure_without_report_delivery(
    root_context, monkeypatch, delivery_failure
):
    session, engine = root_context

    class FailingRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs["event_handler"]

        async def create_thread(self):
            self.thread_id = "thread-transport-failed"
            return self.thread_id

        async def run_turn(self, _text):
            await self.event_handler(AgentEvent(
                "turn/started", self.thread_id, "turn-transport-failed",
                {"threadId": self.thread_id,
                 "turn": {"id": "turn-transport-failed", "status": "inProgress"}},
            ))
            raise RuntimeError("connection closed; api_key=sk-secret-value")

        async def close(self):
            return None

    class UnavailableBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            raise httpx.PoolTimeout("Feishu unavailable")

    if delivery_failure:
        project = session.get(Project, "proj-root")
        project.feishu_chat_id = "oc-chat"
        session.add(project)
        session.commit()
        engine.feishu_bridge = UnavailableBridge()
    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FailingRoot)

    with pytest.raises(RuntimeError, match="connection closed"):
        await engine.run(
            "proj-root", "[内部上下文]\n继续任务", visible_request="继续任务"
        )

    session.expire_all()
    history = session.exec(select(ProjectHistoryRound)).one()
    root = session.exec(select(RootAgentSession)).one()
    assert history.user_instructions[0]["text"] == "继续任务"
    assert history.native_thread_id == "thread-transport-failed"
    assert history.native_turn_id == "turn-transport-failed"
    assert history.report_status == "failed"
    assert history.completed_at is not None
    assert history.report_ref.startswith("root-failure_")
    assert "connection closed" in history.report_content
    assert "sk-secret-value" not in history.report_content
    assert root.status == "idle"
    assert root.active_history_round_id is None
    with Session(engine.bind) as restarted_session:
        reports = restarted_session.exec(select(NotificationOutbox).where(
            NotificationOutbox.intent_type == "report",
        )).all()
        if not delivery_failure:
            assert reports == []
            return
        report, = reports
        assert report.status == "failed"
        assert report.dedupe_key == history.report_ref

        class RecoveredBridge:
            async def _send_interactive(self, recipient, card, **_kwargs):
                assert recipient == "oc-chat"
                assert "connection closed" in str(card)
                return "om-recovered-failure"

        assert await retry_notification(
            ProjectService(restarted_session), RecoveredBridge(), report,
        ) == "om-recovered-failure"


@pytest.mark.asyncio
async def test_sent_final_report_survives_restart_before_reconciliation(root_context, monkeypatch):
    session, engine = root_context

    class RecordingBridge:
        async def _send_interactive(self, recipient, card, **_kwargs):
            assert recipient == "oc-chat"
            return "om-delivered-report"

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.store.set_native_thread(project.id, "thread-report")
    engine.store.begin_turn(project.id, user_request="交付这个结果")
    engine.store.set_turn(project.id, turn_id="turn-report", status="running")
    engine.feishu_bridge = RecordingBridge()
    result = TurnResult(
        thread_id="thread-report",
        turn_id="turn-report",
        status="completed",
        final_message="已经完成",
        events=(),
    )
    notice, = engine._stage_turn_report(
        project,
        result,
        user_request="交付这个结果",
        request_origin="human",
        parent_decision_id=None,
    )
    engine.store.finish_active_history_round(
        project.id, status="delivery_pending", native_turn_id=result.turn_id, commit=False
    )
    engine.store.set_turn(project.id, turn_id=None, status="idle")
    assert await retry_notification(engine.service, engine.feishu_bridge, notice)
    history_id = session.exec(select(ProjectHistoryRound)).one().id
    assert session.exec(select(ProjectOwnerReview)).all() == []
    engine.store.begin_turn(project.id, user_request="新一轮")
    active_history_id = engine.store.ensure(project.id).active_history_round_id

    with Session(engine.bind) as restarted_session:
        service = ProjectService(restarted_session)
        sent_report, = pending_root_report_reconciliation(service)
        delivered_id = sent_report.provider_message_id
        record_report = service.record_project_history_report

        def fail_before_review(*args, **kwargs):
            record_report(*args, **kwargs)
            restarted_session.flush()
            raise RuntimeError("interrupted before review was saved")

        with monkeypatch.context() as patch:
            patch.setattr(service, "record_project_history_report", fail_before_review)
            with pytest.raises(RuntimeError, match="interrupted before review"):
                reconcile_retried_root_report(service, sent_report, message_id=delivered_id)
        restarted_session.rollback()
        assert restarted_session.get(ProjectHistoryRound, history_id).report_status == "delivery_pending"
        sent_report, = pending_root_report_reconciliation(service)
        review = reconcile_retried_root_report(service, sent_report, message_id=delivered_id)
        assert review is not None
        assert review.input_payload["history_round_id"] == history_id
        assert review.input_payload["report_card"]["message_id"] == delivered_id
        assert pending_root_report_reconciliation(service) == []
        assert reconcile_retried_root_report(service, sent_report, message_id=delivered_id) is None
        assert restarted_session.get(ProjectHistoryRound, history_id).report_content == "已经完成"
        assert restarted_session.get(ProjectHistoryRound, active_history_id).report_status == "pending"
        store = root_agent_module.RootSessionStore(restarted_session)
        assert store.ensure(project.id).active_history_round_id == active_history_id
        assert len(restarted_session.exec(select(ProjectOwnerReview)).all()) == 1


@pytest.mark.asyncio
async def test_failed_native_turn_closes_history_even_without_feishu(
    root_context, monkeypatch
):
    session, engine = root_context

    class FailedRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "thread-failed"
            return self.thread_id

        async def run_turn(self, _text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-stream-failed",
                status="failed",
                final_message=None,
                events=(
                    AgentEvent(
                        "turn/completed",
                        self.thread_id,
                        "turn-stream-failed",
                        {
                            "turn": {
                                "id": "turn-stream-failed",
                                "status": "failed",
                                "error": {"message": "stream disconnected"},
                            }
                        },
                    ),
                ),
            )

        async def close(self):
            return None

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FailedRoot)

    result = await engine.run("proj-root", "继续完成当前主线")

    history = session.exec(select(ProjectHistoryRound)).one()
    root = session.exec(select(RootAgentSession)).one()
    assert result.status == "failed"
    assert history.native_turn_id == "turn-stream-failed"
    assert history.report_status == "failed"
    assert history.completed_at is not None
    assert "stream disconnected" in history.report_content
    from mac_system.core.agent_history import render_agent_history
    rendered = render_agent_history(session, "proj-root")
    assert "Codex · 会话" in rendered and "执行失败" in rendered
    assert "继续完成当前主线" in rendered and rendered.count("第 1 轮") == 1
    assert root.status == "idle"
    assert root.active_history_round_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["terminal", "reconnecting"])
async def test_native_recovered_answer_is_persisted_and_delivered_once(
    root_context, monkeypatch, failure_mode
):
    from tests.test_root_runtime import _CapacityProcess, _ReconnectingProcess

    session, engine = root_context
    engine.settings.codex_continuation_jitter_ratio = 0
    process = _CapacityProcess(
        failures=1,
        codex_error_info={"responseStreamDisconnected": {"httpStatusCode": None}},
        recovery_status="completed",
    )
    if failure_mode == "reconnecting":
        process = _ReconnectingProcess()
        engine.settings.project_lead_silence_timeout_seconds = 0.025
    waits = []

    async def fake_subprocess(*_args, **_kwargs):
        return process

    async def no_wait(delay_seconds):
        waits.append(delay_seconds)

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append(card)
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            return None

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-recovery-test"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    monkeypatch.setattr(
        "mac_system.agents.codex_runtime._wait_for_server_capacity", no_wait
    )
    monkeypatch.setattr(
        root_agent_module, "schedule_project_owner_review", lambda *a, **kw: None
    )

    try:
        result = await engine.run("proj-root", "保留并送达恢复成功的答案")
        # Replaying delivery must keep the same durable intent and card.
        await engine._publish_final(project, result)
    finally:
        await root_agent_module.close_root_threads()

    reports = session.exec(
        select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key == f"root-result:{result.turn_id}:1"
        )
    ).all()
    history = session.exec(select(ProjectHistoryRound)).one()
    assert process.turn_attempts == 2
    assert waits == [5.0]
    assert result.final_message == "done"
    assert len(reports) == 1
    assert reports[0].status == "sent"
    assert reports[0].provider_message_id
    assert "done" in str(reports[0].payload)
    assert sum("done" in str(card) for card in engine.feishu_bridge.cards) == 1
    assert history.native_turn_id == result.turn_id
    assert history.report_content == "done"
    assert history.report_status == "completed"
    assert history.completed_at is not None


@pytest.mark.asyncio
async def test_explicit_new_thread_replaces_history_without_changing_project(
    root_context, monkeypatch
):
    session, engine = root_context
    created: list[str] = []
    closed: list[str] = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self, *, session_start_source=None):
            self.thread_id = f"thread-{len(created) + 1}"
            created.append((self.thread_id, session_start_source))
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, _text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-1",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            closed.append(self.thread_id)

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run("proj-root", "第一轮")
    project_before = session.get(Project, "proj-root")
    workspace_before = project_before.workspace_path

    old_thread, new_thread = await engine.start_new_thread("proj-root")

    assert (old_thread, new_thread) == ("thread-1", None)
    assert created == [("thread-1", None)]
    assert closed == ["thread-1"]
    root = session.exec(select(RootAgentSession)).one()
    assert root.native_thread_id is None
    assert session.get(Project, "proj-root").workspace_path == workspace_before
    event = session.exec(
        select(EventLog).where(
            EventLog.message == "Native thread reset by explicit user command"
        )
    ).one()
    assert event.meta == {
        "old_thread_id": "thread-1",
        "new_thread_id": None,
        "replacement_pending": True,
    }

    await engine.run("proj-root", "新会话第一轮")

    assert created == [("thread-1", None), ("thread-2", "clear")]
    assert session.exec(select(RootAgentSession)).one().native_thread_id == "thread-2"
    assert "root_thread_reset_pending" not in (
        session.get(Project, "proj-root").context or {}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "running", "waiting_user"])
async def test_new_thread_saves_without_waiting_for_turn(root_context, status):
    from mac_system.core.lock_manager import get_default_lock_manager

    session, engine = root_context
    engine.store.set_native_thread("proj-root", "original-thread")
    turn_id = None if status == "idle" else "original-turn"
    engine.store.set_turn("proj-root", turn_id=turn_id, status=status)
    context = dict(session.get(Project, "proj-root").context)
    lock = await get_default_lock_manager().acquire("proj-root")
    async with lock:
        await asyncio.wait_for(engine.start_new_thread("proj-root"), 0.5)
        durable = engine.store.ensure("proj-root")
        assert durable.next_turn_settings["new_thread"]
        assert (durable.native_thread_id, durable.active_turn_id, durable.status) == (
            "original-thread", turn_id, status,
        )
        assert session.get(Project, "proj-root").context == context


@pytest.mark.asyncio
async def test_explicit_new_thread_preserves_active_turn(root_context):
    session, engine = root_context
    engine.store.set_turn("proj-root", turn_id="turn-active", status="running")

    assert session.get(Project, "proj-root").execution_status == "running"

    await engine.start_new_thread("proj-root")
    assert engine.store.ensure("proj-root").next_turn_settings["new_thread"]

    assert session.exec(select(RootAgentSession)).one().active_turn_id == "turn-active"


@pytest.mark.asyncio
async def test_set_lead_model_replaces_thread_and_applies_to_new_runtime(
    root_context, monkeypatch
):
    session, engine = root_context
    created: list[str] = []
    models: list[str] = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")
            models.append((kwargs.get("thread_config") or {}).get("model"))

        async def create_thread(self, *, session_start_source=None):
            self.thread_id = f"thread-{len(created) + 1}"
            created.append((self.thread_id, session_start_source))
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, _text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-1",
                status="completed",
                final_message="第一轮完成",
                events=(),
            )

        async def close(self):
            pass

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run("proj-root", "第一轮")
    history_before = session.exec(select(ProjectHistoryRound)).all()
    workspace_before = session.get(Project, "proj-root").workspace_path
    assert history_before, "第一轮应产生项目记录"

    old_model, new_model = await engine.set_lead_model("proj-root", "gpt-6-astra")

    assert (old_model, new_model) == (None, "gpt-6-astra")
    project = session.get(Project, "proj-root")
    assert project.context["lead_model"] == "gpt-6-astra"
    assert project.context["root_thread_reset_pending"] is True
    assert project.workspace_path == workspace_before
    assert session.exec(select(RootAgentSession)).one().native_thread_id is None

    await engine.run("proj-root", "新模型第一轮")

    assert created == [("thread-1", None), ("thread-2", "clear")]
    assert models == ["gpt-6.2-sol", "gpt-6-astra"]
    # 切换模型只替换原生对话线程；项目记录（指令与已送达汇报）全部保留。
    history_after = session.exec(select(ProjectHistoryRound)).all()
    assert [row.id for row in history_before] == [
        row.id for row in history_after[: len(history_before)]
    ]
    assert [row.user_instructions for row in history_before] == [
        row.user_instructions for row in history_after[: len(history_before)]
    ]

    # Restoring the default removes the override entirely.
    await engine.set_lead_model("proj-root", None)
    assert "lead_model" not in (session.get(Project, "proj-root").context or {})


@pytest.mark.asyncio
async def test_set_lead_model_can_revert_pending_choice_without_detaching(root_context):
    session, engine = root_context
    engine.store.set_turn("proj-root", turn_id="turn-active", status="running")

    await engine.set_lead_model("proj-root", "gpt-6-astra")
    row = engine.store.ensure("proj-root")
    assert row.next_context({})["lead_model"] == "gpt-6-astra"
    assert "lead_model" not in (session.get(Project, "proj-root").context or {})
    assert await engine.set_lead_model("proj-root", None) == ("gpt-6-astra", None)
    assert not row.next_turn_settings
    assert row.active_turn_id == "turn-active"


@pytest.mark.asyncio
async def test_set_lead_model_rejects_unsupported_provider(root_context):
    session, engine = root_context
    engine.store.ensure("proj-root", provider="kimi_code")

    with pytest.raises(RuntimeError, match="不支持 /model"):
        await engine.set_lead_model("proj-root", "gpt-6-astra")

    assert "lead_model" not in (session.get(Project, "proj-root").context or {})


@pytest.mark.asyncio
async def test_set_lead_model_same_choice_keeps_current_thread(
    root_context, monkeypatch
):
    session, engine = root_context
    created: list[str] = []

    class FakeRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}

        async def create_thread(self, *, session_start_source=None):
            self.thread_id = f"thread-{len(created) + 1}"
            created.append((self.thread_id, session_start_source))
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            return thread_id

        async def run_turn(self, _text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-1",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            pass

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    await engine.run("proj-root", "第一轮")

    # 选择与当前生效模型相同（含显式写默认名）：不替换线程、不丢对话。
    old_model, new_model = await engine.set_lead_model("proj-root", "gpt-6.2-sol")
    assert (old_model, new_model) == (None, "gpt-6.2-sol")
    old_model, new_model = await engine.set_lead_model("proj-root", None)
    assert (old_model, new_model) == (None, None)

    assert created == [("thread-1", None)]
    assert session.exec(select(RootAgentSession)).one().native_thread_id == "thread-1"
    assert "root_thread_reset_pending" not in (
        session.get(Project, "proj-root").context or {}
    )


@pytest.mark.asyncio
async def test_async_question_projects_once_and_retries_through_outbox(root_context):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.store.set_native_thread(project.id, "thread-1")
    sends = []

    class Bridge:
        async def _send_interactive(self, recipient, card, *, receive_id_type):
            sends.append((recipient, receive_id_type, card))
            if len(sends) == 1:
                raise httpx.ConnectError("temporary network outage")
            return "om-async-question"

    engine.feishu_bridge = Bridge()
    payload = {"item": {
        "type": "agentMessage", "id": "confirm-1", "delivery": "async",
        "questions": [{"title": "选择取舍？", "options": ["保留现状", "仅提供说明"]}],
    }}
    await engine._on_event(
        project.id, AgentEvent("item/completed", "child-thread", "turn-child", payload)
    )
    assert not session.exec(select(QuestionInteraction)).first()
    event = AgentEvent("item/completed", "thread-1", "turn-1", payload)
    await engine._on_event(project.id, event)
    await engine._on_event(project.id, event)

    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.stage == ASYNC_USER_INPUT_STAGE
    assert interaction.batch_key == "thread-1"
    assert engine.service.get_pending_question_interaction(project.id) is None
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    assert question.recommended_option is None
    notification = session.exec(select(NotificationOutbox)).one()
    assert notification.status == "failed"
    assert await retry_notification(engine.service, engine.feishu_bridge, notification) == "om-async-question"
    assert len(sends) == 2
    recipient, recipient_type, card = sends[-1]
    assert (recipient, recipient_type) == ("oc-chat", "chat_id")
    assert all(value in str(card) for value in ["选择取舍？", "保留现状", "仅提供说明"])
    assert session.get(NotificationOutbox, notification.id).status == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "steer", "idle", "defer", "draft", "submitted", "switched", "off", "correction",
    "late_off", "late_correction",
])
async def test_async_question_owner_respects_original_form_and_thread(root_context, monkeypatch, case):
    from unittest.mock import AsyncMock, Mock

    session, engine = root_context
    remind = Mock()
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", remind)
    monkeypatch.setattr(engine.settings, "wechat_choice_binding", "configured")
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.store.set_native_thread(project.id, "thread-1")
    engine.store.begin_turn(project.id, user_request="沿用现有样式")
    engine.store.set_turn(project.id, turn_id="turn-1", status="running")
    runtime = Mock(thread_id="thread-1", steer=AsyncMock())
    root_agent_module._ROOT_THREADS[project.id] = root_agent_module._RootHandle(
        runtime=runtime, loop=asyncio.get_running_loop(), provider="codex", engine=engine,
    )
    bridge = Mock(_send_interactive=AsyncMock(side_effect=["om-card", "om-receipt", "om-progress"]),
                  delete_message=AsyncMock(), close=AsyncMock())
    async def on_recall(_):
        if case == "late_off":
            engine.service.set_project_owner_enabled("proj-root", False)
        if case == "late_correction":
            engine.store.append_history_instruction("proj-root", "请等我决定")

    bridge.delete_message.side_effect = on_recall
    engine.feishu_bridge = bridge
    monkeypatch.setattr("mac_system.feishu.accounts.create_feishu_bridge", lambda *_: bridge)
    schedule = Mock()
    monkeypatch.setattr(root_agent_module, "schedule_root_turn", schedule)

    async def decide(self, project, questions):
        assert bridge._send_interactive.await_count == 1
        assert questions[0]["recommended_option"] is None
        interaction = self.session.exec(select(QuestionInteraction)).one()
        if case == "draft":
            self.service.set_question_selections(interaction.id, {"1": "改版"})
        if case == "submitted":
            await self.service.resolve_question_interaction(interaction.id, resolution_source="user")
        if case == "switched":
            self.store.set_native_thread(project.id, "replacement")
        if case == "off":
            self.service.set_project_owner_enabled(project.id, False)
        if case == "correction":
            self.store.append_history_instruction(project.id, "先暂停，不决定样式")
        if case == "idle":
            self.store.set_turn(project.id, turn_id=None, status="idle")
        return ProjectOwnerResult(
            outcome="defer" if case == "defer" else "decide",
            decision="沿用现有样式", rationale="已有明确要求", impact="随时可以改回",
            reversible=True, confidence="high", answers={"1": "沿用"},
            context_refs=("instruction",), answer_source_refs={"1": ("instruction",)},
        )

    monkeypatch.setattr(RootAgentEngine, "_project_owner_decide", decide)
    event = AgentEvent("item/completed", "thread-1", "turn-1", {"item": {
        "type": "agentMessage", "id": "ask", "delivery": "async",
        "questions": [{"title": "使用哪种样式？", "options": ["改版", "沿用"]}],
    }})
    await engine._on_event(project.id, event)
    interaction = session.exec(select(QuestionInteraction)).one()
    await root_agent_module._OWNER_REVIEW_TASKS[interaction.id]
    session.expire_all()
    await engine._on_event(project.id, event)
    if case == "defer":
        assert remind.call_count == 1
        assert remind.call_args.kwargs["interaction_id"] == interaction.id
    else:
        remind.assert_not_called()
    if case in ("steer", "idle"):
        assert interaction.resolution_source == "project_owner"
        assert session.exec(select(QuestionAnswer)).one().answer == "沿用"
        assert session.exec(select(ProjectDecision)).one().status == "applied"
        bridge.delete_message.assert_awaited_once_with("om-card")
        assert [n.intent_type for n in session.exec(select(NotificationOutbox)).all()
                if n.intent_type != "progress"] == ["question", "decision"]
    elif case.startswith("late_"):
        decision = session.exec(select(ProjectDecision)).one()
        assert decision.status == decision.execution_status == "superseded"
    else:
        assert interaction.status == ("answered" if case == "submitted" else "pending")
        assert not session.exec(select(ProjectDecision)).all()
        assert bridge._send_interactive.await_count == 1
    if case == "steer":
        runtime.steer.assert_awaited_once()
        assert runtime.steer.await_args.args[0] == "turn-1"
        assert "沿用" in runtime.steer.await_args.args[1]
        history = engine.service.get_project_history_round(project.id)
        assert history.user_instructions[-1]["origin"] == "project_owner"
    else:
        runtime.steer.assert_not_awaited()
    if case == "idle":
        schedule.assert_called_once()
        assert schedule.call_args.kwargs["request_origin"] == "project_owner"
        assert schedule.call_args.kwargs["expected_thread_id"] == "thread-1"
    else:
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_async_answer_never_runs_in_replacement_runtime(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine.store.set_native_thread(project.id, "thread-1")

    class ReplacementRuntime:
        thread_id = "replacement-thread"

        async def run_turn(self, _text):
            pytest.fail("Answer reached a different thread")

    async def root_thread(_project, **_kwargs):
        return ReplacementRuntime()

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    with pytest.raises(root_agent_module.ProjectThreadChangedError):
        await engine._run_with_failover(
            project, "保留现状", progress, expected_thread_id="thread-1"
        )


def _quota_failover_settings(root_context):
    workspace = Path(root_context[0].get(Project, "proj-root").workspace_path).parent
    return Settings(
        PROJECTS_DIR=workspace,
        PROJECT_LEAD_FAILOVER_PROVIDER="kimi_code",
        AGENT_CONFIG_PATH=workspace / "agent_config.json",
    )


class _QuotaThenCompleteRoot:
    """Codex runtime: first turn quota-exhausted, later turns complete."""

    def __init__(self, thread_id="codex-thread"):
        self.thread_id = thread_id
        self.active_model = "gpt-6.1-sol"
        self.turns = 0

    async def run_turn(self, text):
        self.turns += 1
        if self.turns == 1:
            return TurnResult(
                thread_id=self.thread_id, turn_id="quota-turn", status="failed",
                final_message=None,
                events=(AgentEvent(
                    kind="turn/completed", thread_id=self.thread_id,
                    turn_id="quota-turn",
                    payload={"turn": {"error": {"codexErrorInfo": "usageLimitExceeded",
                                                "message": "usage limit exceeded"}}},
                ),),
            )
        return TurnResult(self.thread_id, "next-turn", "completed", None, ())

    async def close(self):
        return None


class _AlwaysFailedRoot(_QuotaThenCompleteRoot):
    """Codex runtime failing every turn with an infrastructure error."""

    error_code = "internalServerError"

    async def run_turn(self, text):
        return TurnResult(
            thread_id=self.thread_id, turn_id="fail-turn", status="failed",
            final_message=None,
            events=(AgentEvent(
                kind="turn/completed", thread_id=self.thread_id,
                turn_id="fail-turn",
                payload={"turn": {"error": {"codexErrorInfo": self.error_code,
                                            "message": "upstream outage"}}},
            ),),
        )


class _CompletedRoot:
    thread_id = "codex-thread"
    active_model = "gpt-6.1-sol"

    async def run_turn(self, text):
        return TurnResult(self.thread_id, "ok-turn", "completed", None, ())

    async def close(self):
        return None


def _seed_turn_state(engine, project_id="proj-root"):
    engine._turn_timings[project_id] = root_agent_module._TurnTiming(
        scheduled=0.0, run_started=0.0
    )


@pytest.mark.asyncio
async def test_quota_failure_fails_over_despite_pinned_execution_provider(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "codex"}
    session.commit()
    engine.settings = _quota_failover_settings(root_context)
    cards = []

    class Bridge:
        async def _send_interactive(self, recipient, card, *, receive_id_type):
            cards.append((recipient, receive_id_type, card))
            return "om-handoff"

    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.feishu_bridge = Bridge()
    fake = _QuotaThenCompleteRoot()

    async def root_thread(_project, **_kwargs):
        return fake

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _, result = await engine._run_with_failover(project, "继续任务", progress)

    durable = engine.store.ensure("proj-root")
    assert durable.provider == "kimi_code"
    assert durable.provider_handoff["to_provider"] == "kimi_code"
    assert durable.provider_handoff["status"] == "completed"
    context = session.get(Project, "proj-root").context
    assert context["execution_provider"] == "kimi_code"
    assert context["quota_failover"]["original_provider"] == "codex"
    mark = session.get(BackendStatus, "codex:gpt-6.1-sol")
    assert mark is not None and mark.status == "quota_exhausted"
    assert result.status == "completed"
    assert any("自动接管" in str(card) for _recipient, _kind, card in cards)


@pytest.mark.asyncio
async def test_pinned_provider_hands_off_infrastructure_failure_once(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "codex"}
    session.commit()
    engine.settings = _quota_failover_settings(root_context)

    async def root_thread(_project, **_kwargs):
        return _AlwaysFailedRoot()

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _root, result = await engine._run_with_failover(project, "继续任务", progress)

    durable = engine.store.ensure("proj-root")
    assert durable.provider == "kimi_code"
    assert durable.provider_handoff["to_provider"] == "kimi_code"
    assert session.get(Project, "proj-root").context["execution_provider"] == "kimi_code"
    assert session.get(Project, "proj-root").context.get("quota_failover") is None
    assert session.get(BackendStatus, "codex") is None
    assert result.status == "failed"


@pytest.mark.asyncio
async def test_unpinned_quota_failure_fails_over_and_marks_restore(
    root_context, monkeypatch
):
    session, engine = root_context
    engine.settings = _quota_failover_settings(root_context)
    fake = _QuotaThenCompleteRoot()

    async def root_thread(_project, **_kwargs):
        return fake

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _root, result = await engine._run_with_failover(
        session.get(Project, "proj-root"), "继续任务", progress
    )

    assert engine.store.ensure("proj-root").provider == "kimi_code"
    context = session.get(Project, "proj-root").context
    assert context["quota_failover"]["original_provider"] == "codex"
    assert result.status == "completed"


@pytest.mark.asyncio
async def test_quota_failover_stays_taken_over_while_original_marked(root_context, monkeypatch):
    """An old quota mark never expires on its own. The takeover keeps running
    on the failover provider until an explicit switch or a detected success
    clears the original's mark (owner directive)."""
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {
        **project.context,
        "execution_provider": "kimi_code",
        "project_lead_provider": "kimi_code",
        "quota_failover": {"original_provider": "codex"},
    }
    session.commit()
    engine.settings = _quota_failover_settings(root_context)
    durable = engine.store.ensure("proj-root")
    durable.provider = "kimi_code"
    durable.native_thread_id = "kimi-thread"
    session.add(durable)
    session.add(BackendStatus(
        id="codex", status="quota_exhausted", detail="usage limit exceeded",
        updated_at=datetime.utcnow() - timedelta(minutes=31),
    ))
    session.commit()
    cards = []

    class Bridge:
        async def _send_interactive(self, recipient, card, *, receive_id_type):
            cards.append((recipient, receive_id_type, card))
            return "om-restore"

    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.feishu_bridge = Bridge()

    async def root_thread(_project, **_kwargs):
        return _CompletedRoot()

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _root, result = await engine._run_with_failover(project, "继续任务", progress)

    durable = engine.store.ensure("proj-root")
    assert durable.provider == "kimi_code"
    assert durable.provider_handoff in ({}, None)
    context = session.get(Project, "proj-root").context
    assert context.get("quota_failover") is not None
    assert result.status == "completed"
    assert not any("已自动切回" in str(card) for _recipient, _kind, card in cards)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [False, True])
async def test_temporary_codex_respects_original_kimi_availability(root_context, recovered):
    from mac_system.core.provider_status import record_backend_status

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    project.context = {
        **project.context, "execution_provider": "codex", "project_lead_provider": "codex",
        "quota_failover": {"original_provider": "kimi_code", "temporary_provider": "codex",
                           "original_model": "kimi-code/k3.1-pro"},
    }
    session.commit()
    engine.store.set_native_thread(project.id, "temporary-codex-thread")
    record_backend_status(session, "kimi_code", None, "quota_exhausted", "concurrency")
    if recovered:
        record_backend_status(session, "kimi_code", None, "ok", model="kimi-code/k3.1-pro")
    await engine._maybe_restore_quota_failover(project)
    row = engine.store.ensure(project.id)
    assert row.provider == project.context["execution_provider"] == ("kimi_code" if recovered else "codex")
    assert row.native_thread_id == (None if recovered else "temporary-codex-thread")
    assert bool(project.context.get("quota_failover")) is not recovered
    notices = session.exec(select(NotificationOutbox)).all()
    if recovered:
        assert len(notices) == 1 and notices[0].status == "pending"
        assert "已自动切回 Kimi" in str(notices[0].payload)
        assert "由 Codex 完成" in str(notices[0].payload)
    else:
        assert not notices


@pytest.mark.asyncio
async def test_quota_failover_restores_after_original_mark_cleared(root_context, monkeypatch):
    """A cleared mark is a probe of recovery: the takeover reverts to the
    original provider on the next turn with a fresh thread and a notice."""
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {
        **project.context,
        "execution_provider": "kimi_code",
        "project_lead_provider": "kimi_code",
        "quota_failover": {"original_provider": "codex"},
    }
    session.commit()
    engine.settings = _quota_failover_settings(root_context)
    durable = engine.store.ensure("proj-root")
    durable.provider = "kimi_code"
    durable.native_thread_id = "kimi-thread"
    session.add(durable)
    session.commit()
    cards = []

    class Bridge:
        async def _send_interactive(self, recipient, card, *, receive_id_type):
            cards.append((recipient, receive_id_type, card))
            return "om-restore"

    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.feishu_bridge = Bridge()

    async def root_thread(_project, **_kwargs):
        return _CompletedRoot()

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _root, result = await engine._run_with_failover(project, "继续任务", progress)

    durable = engine.store.ensure("proj-root")
    assert durable.provider == "codex"
    assert durable.native_thread_id is None
    assert durable.provider_handoff is None
    context = session.get(Project, "proj-root").context
    assert context.get("quota_failover") is None
    assert context["execution_provider"] == "codex"
    assert result.status == "completed"
    assert any("已自动切回" in str(card) for _recipient, _kind, card in cards)


@pytest.mark.asyncio
async def test_quota_failover_stays_while_mark_is_fresh(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {
        **project.context,
        "execution_provider": "kimi_code",
        "project_lead_provider": "kimi_code",
        "quota_failover": {"original_provider": "codex"},
    }
    session.commit()
    engine.settings = _quota_failover_settings(root_context)
    durable = engine.store.ensure("proj-root")
    durable.provider = "kimi_code"
    session.add(durable)
    session.add(BackendStatus(
        id="codex", status="quota_exhausted", detail="usage limit exceeded",
        updated_at=datetime.utcnow(),
    ))
    session.commit()

    async def root_thread(_project, **_kwargs):
        return _CompletedRoot()

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    _seed_turn_state(engine)

    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "正在续接")
    _root, result = await engine._run_with_failover(project, "继续任务", progress)

    assert engine.store.ensure("proj-root").provider == "kimi_code"
    assert session.get(Project, "proj-root").context.get("quota_failover") == {
        "original_provider": "codex"
    }
    assert result.status == "completed"


@pytest.mark.asyncio
async def test_native_event_projection_skips_stream_deltas_and_compacts_output(
    root_context,
):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "item/commandExecution/outputDelta",
            "thread-1",
            "turn-1",
            {"delta": "x" * 20_000},
        ),
    )
    await engine._on_event(
        "proj-root",
        AgentEvent(
            "turn/diff/updated",
            "thread-1",
            "turn-1",
            {"diff": "y" * 20_000},
        ),
    )
    assert list(session.exec(select(EventLog)).all()) == []

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "item/completed",
            "thread-1",
            "turn-1",
            {
                "item": {
                    "type": "commandExecution",
                    "id": "exec-1",
                    "command": "pytest -q",
                    "status": "completed",
                    "aggregatedOutput": "z" * 20_000,
                }
            },
        ),
    )

    event = session.exec(select(EventLog)).one()
    stored_output = event.meta["payload"]["item"]["aggregatedOutput"]
    assert len(stored_output) <= 4_000
    assert "output compacted" in stored_output


@pytest.mark.asyncio
async def test_terminal_native_event_does_not_restore_running_projection(root_context):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")
    engine.store.set_turn("proj-root", turn_id=None, status="idle")

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "turn/completed",
            "thread-1",
            "turn-1",
            {"turn": {"id": "turn-1", "status": "completed"}},
        ),
    )
    await engine._on_event(
        "proj-root",
        AgentEvent(
            "process/exited",
            "thread-1",
            "turn-1",
            {"processId": "terminal-1", "exitCode": 0},
        ),
    )
    await engine._on_event(
        "proj-root",
        AgentEvent(
            "item/completed",
            "thread-1",
            "turn-1",
            {
                "item": {
                    "type": "commandExecution",
                    "id": "exec-late",
                    "status": "interrupted",
                }
            },
        ),
    )

    root = session.exec(select(RootAgentSession)).one()
    project = session.get(Project, "proj-root")
    assert root.status == "idle"
    assert root.active_turn_id is None
    assert project.execution_status == "idle"


@pytest.mark.asyncio
async def test_child_token_events_are_counted_separately_from_root(root_context):
    _session, engine = root_context
    engine.store.set_native_thread("proj-root", "root-thread")
    engine._turn_timings["proj-root"] = _TurnTiming(
        scheduled=1.0,
        run_started=1.0,
        root_thread_id="root-thread",
        token_baseline={
            "totalTokens": 1_000,
            "inputTokens": 900,
            "outputTokens": 100,
        },
    )
    engine._update_progress("proj-root", label="正在处理")

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "thread/tokenUsage/updated",
            "child-thread",
            "child-turn",
            {
                "tokenUsage": {
                    "total": {
                        "totalTokens": 300,
                        "inputTokens": 250,
                        "outputTokens": 50,
                    }
                }
            },
        ),
    )

    timing = engine._turn_timings["proj-root"]
    state = engine._progress["proj-root"]
    assert timing.token_latest is None
    assert state.native_child_baselines["child-thread"] == {}
    assert state.native_child_latest["child-thread"]["totalTokens"] == 300

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "thread/tokenUsage/updated",
            "root-thread",
            "root-turn",
            {
                "tokenUsage": {
                    "total": {
                        "totalTokens": 1_200,
                        "inputTokens": 1_070,
                        "outputTokens": 130,
                    }
                }
            },
        ),
    )

    assert timing.token_latest == {
        "totalTokens": 1_200,
        "inputTokens": 1_070,
        "outputTokens": 130,
    }
    assert timing.turn_token_usage() == {
        "totalTokens": 200,
        "inputTokens": 170,
        "outputTokens": 30,
    }


@pytest.mark.asyncio
async def test_native_collaboration_visible_in_feishu_progress_and_result(
    root_context, monkeypatch,
):
    from tests.test_feishu import RecordingBridge

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    engine._progress_min_delivery_interval = 0
    engine.store.set_native_thread(project.id, "root-thread")
    engine._turn_timings[project.id] = _TurnTiming(
        scheduled=1.0,
        run_started=1.0,
        root_thread_id="root-thread",
    )
    engine._update_progress(project.id, label="正在并行验证")

    async def observe(kind, thread_id, turn_id, **payload):
        await engine._on_event(project.id, AgentEvent(kind, thread_id, turn_id, payload))

    await observe(
        "item/completed", "root-thread", "root-turn", item={
            "type": "collabAgentToolCall",
            "id": "spawn-1",
            "status": "completed",
            "receiverThreadIds": ["child-a", "child-b"],
            "model": "gpt-test",
            "prompt": "内部委派原文",
            "agentsStates": {"child-a": {"status": "running"}, "child-b": {"status": "running"}},
        },
    )
    await observe("turn/started", "child-a", "a-1", turn={"id": "a-1"})
    await observe("turn/started", "child-b", "b-1", turn={"id": "b-1"})
    await observe(
        "item/completed", "root-thread", "root-turn", item={
            "type": "agentMessage", "id": "root-note", "phase": "commentary",
            "text": "我正在核对两份独立证据。",
        },
    )
    await observe(
        "item/completed", "child-a", "a-1", item={
            "type": "agentMessage", "id": "a-note", "phase": "commentary",
            "text": "已核对确认卡投递路径。",
        },
    )
    await observe(
        "item/completed", "child-b", "b-1", item={
            "type": "subAgentActivity", "id": "b-to-root", "kind": "interacted",
            "agentThreadId": "root-thread", "agentPath": "/internal/agent-path",
        },
    )
    await engine._flush_progress_snapshots(project.id)

    state = engine._progress[project.id]
    assert state.big_steps[-1].title == "我正在核对两份独立证据。"
    assert "并行执行：2 个 Agent · 2 运行中" in root_agent_module._progress_card_view(state).current
    await observe("turn/completed", "child-a", "a-1", turn={"id": "a-1", "status": "completed"})
    await engine._flush_progress_snapshots(project.id)
    assert "Codex 子 Agent 1 · gpt-test · 已返回 · 已核对确认卡投递路径。" in str(bridge.updates[-1][1])

    await observe(
        "item/completed", "child-a", "a-1", item={
            "type": "commandExecution", "id": "late-tool", "status": "failed",
            "cwd": "/internal/working-dir", "aggregatedOutput": "工具原始输出",
        },
    )
    await observe(
        "item/completed", "child-b", "b-1", item={
            "type": "agentMessage", "id": "b-return", "phase": "final_answer",
            "text": "内部回传原文",
        },
    )
    await observe("turn/completed", "child-b", "b-1", turn={"id": "b-1", "status": "interrupted"})
    await observe("turn/started", "child-b", "b-2", turn={"id": "b-2"})
    await observe("turn/completed", "child-b", "b-1", turn={"id": "b-1", "status": "interrupted"})
    await observe(
        "item/completed", "root-thread", "root-turn", item={
            "type": "collabAgentToolCall", "id": "wait-1", "status": "completed",
            "agentsStates": {"child-a": {"status": "running"}, "child-b": {"status": "completed"}},
        },
    )
    assert state.agent_executions["native:child-b"].status == "running"
    await observe("turn/completed", "child-b", "b-2", turn={"id": "b-2", "status": "failed"})
    await engine._flush_progress_snapshots(project.id)

    view = root_agent_module._progress_card_view(state)
    detail_text = "\n".join(view.details[0][1])
    assert "并行执行：2 个 Agent · 1 已完成 · 1 失败" in view.current
    assert "Codex 子 Agent 1 · gpt-test · 已完成" in detail_text
    assert "Codex 子 Agent 2 · gpt-test · 失败" in detail_text
    assert view.details[0][2] is False

    async def skip_owner(*args, **kwargs):
        pass

    monkeypatch.setattr(engine, "_schedule_delivered_report_review", skip_owner)
    await engine._publish_final(
        project, TurnResult("root-thread", "root-turn", "completed", "最终核对结果。", ()),
    )
    result_card = str(bridge.cards[-1][2])
    assert "最终核对结果。" in result_card
    assert "本轮协作" in result_card
    assert "Codex 子 Agent 1 · gpt-test · 已返回 · 已核对确认卡投递路径。" in result_card
    assert "Codex 子 Agent 2 · gpt-test · 失败" in result_card
    assert "执行：Codex · " in result_card
    all_cards = str((bridge.cards, bridge.updates))
    for internal in ("root-thread", "child-a", "child-b", "/internal/", "内部委派原文", "内部回传原文", "工具原始输出"):
        assert internal not in all_cards


def test_latest_token_totals_filters_by_native_thread(root_context):
    _session, engine = root_context
    engine.store.append_event(
        "proj-root",
        AgentEvent(
            "thread/tokenUsage/updated",
            "root-thread",
            "root-turn",
            {"tokenUsage": {"total": {"totalTokens": 100}}},
        ),
    )
    engine.store.append_event(
        "proj-root",
        AgentEvent(
            "thread/tokenUsage/updated",
            "child-thread",
            "child-turn",
            {"tokenUsage": {"total": {"totalTokens": 900}}},
        ),
    )

    assert engine._latest_token_totals("proj-root", "root-thread") == {
        "totalTokens": 100
    }
    assert engine._latest_token_totals("proj-root", "child-thread") == {
        "totalTokens": 900
    }


def test_native_activity_cards_cover_official_item_lifecycle_without_fake_completion():
    assert _native_activity_card(
        "item/started",
        {"type": "commandExecution", "status": "inProgress"},
    ) == ("正在检查或验证项目", "purple", "running")
    assert _native_activity_card(
        "item/completed",
        {"type": "fileChange", "status": "completed"},
    ) == ("项目文件已更新，Codex 继续处理", "green", "running")
    assert _native_activity_card(
        "item/completed",
        {"type": "dynamicToolCall", "status": "failed"},
    ) == ("外部编码能力未完成，Codex 正在分析", "orange", "running")
    assert _native_activity_card(
        "item/completed",
        {"type": "agentMessage", "text": "已经定位问题，正在补回归。"},
    ) == ("已经定位问题，正在补回归。", "blue", "running")
    assert _native_activity_card(
        "item/started",
        {"type": "agentMessage", "text": ""},
    ) is None
    assert _native_activity_card(
        "item/completed",
        {
            "type": "reasoning",
            "summary": ["先定位协议边界，再补回归测试。"],
            "content": ["不应展示的内部推理"],
        },
    ) is None


def test_dynamic_tool_activity_hides_internal_protocol_identifier():
    detail = _native_activity_detail(
        {
            "type": "dynamicToolCall",
            "namespace": "mac",
            "tool": "run_external_agent",
        }
    )

    assert detail == "工具：外部 Coding-Agent"
    assert "run_external_agent" not in detail


def test_native_activity_detail_shows_tool_identity_without_arguments_or_output():
    from mac_system.core.root_agent import _native_activity_detail

    assert _native_activity_detail(
        {
            "type": "mcpToolCall",
            "server": "browser",
            "tool": "click",
            "arguments": {"secret": "do-not-show"},
        }
    ) == "工具：browser/click"
    detail = _native_activity_detail(
        {
            "type": "commandExecution",
            "cwd": "/workspace/site",
            "command": "curl -H 'Authorization: secret' example.com",
            "aggregatedOutput": "secret output",
        }
    )
    assert detail == (
        "命令：curl -H 'Authorization: [REDACTED]' example.com；目录：site"
    )
    assert "secret" not in detail
    assert _native_activity_detail(
        {
            "type": "commandExecution",
            "command": "sed -n '1,20p' README.md\ngit status --short",
        }
    ) == "命令：sed -n '1,20p' README.md ⏎ git status --short"


def test_native_retry_error_updates_progress_without_ending_turn():
    assert "找到可接管" in _native_status_card(
        "mac/continuationRetry", {"phase": "handoff_available", "attempt": 1},
    )[0]
    assert _native_status_card("turn/started", {}) == (
        "Codex 已开始处理本轮消息。",
        "purple",
        "running",
    )
    assert _native_status_card(
        "error",
        {
            "error": {"message": "Reconnecting... 2/5"},
            "willRetry": True,
        },
    ) == (
        "Codex 正在原生自动重试，尚未启动 MAC 追加续跑。",
        "orange",
        "running",
    )
    assert _native_status_card(
        "error",
        {
            "error": {"codexErrorInfo": "serverOverloaded"},
            "willRetry": False,
        },
    ) == (
        "所选模型暂时容量不足，本次原生执行正在结束。",
        "orange",
        "running",
    )
    assert _native_status_card("warning", {"message": "notice"}) is None


@pytest.mark.asyncio
async def test_host_retry_events_are_durable_without_faking_native_turn(
    root_context, monkeypatch
):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")
    engine.store.set_turn("proj-root", turn_id=None, status="idle")
    identities = []

    def queue_snapshot(project_id, *, event_identity):
        assert project_id == "proj-root"
        identities.append(event_identity)

    monkeypatch.setattr(engine, "_queue_progress_snapshot", queue_snapshot)
    for phase, attempt in (("waiting", 1), ("resuming", 1), ("waiting", 2)):
        payload = {
            "phase": phase,
            "attempt": attempt,
            "maxAttempts": 3,
            "delaySeconds": 30,
            "scheduledWaitSeconds": 30 * attempt,
            "waitBudgetSeconds": 210,
            "retryAt": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
        }
        await engine._on_event(
            "proj-root",
            AgentEvent("mac/continuationRetry", "thread-1", "turn-1", payload),
        )

    events = session.exec(
        select(EventLog).where(
            EventLog.message == "Root Agent event: mac/continuationRetry"
        )
    ).all()
    assert len(events) == 3
    assert [event.meta["payload"]["phase"] for event in events] == [
        "waiting", "resuming", "waiting"
    ]
    assert len(set(identities)) == 3
    state = engine._progress["proj-root"]
    assert state.continuation_retry["attempt"] == 2
    assert 0 < state.continuation_retry_due_monotonic - monotonic() <= 30
    assert "第 2/3 次" in root_agent_module._progress_card_view(state).current
    session.expire_all()
    assert engine.store.ensure("proj-root").status == "idle"
    assert engine.store.ensure("proj-root").active_turn_id is None
    assert engine.service.require_project("proj-root").execution_status == "idle"


def test_progress_card_reports_elapsed_and_stale_wait_without_fake_activity():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=115.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="正在检查或验证项目",
        narrative="已定位到 SSE 完成事件没有被前端识别，正在补回归测试。",
        child_summary="运行中 2，已完成 1",
    )
    _start_progress_big_step(state, "定位消息完成状态")
    _record_progress_small_step(
        state,
        key="inspect-sse",
        label="检查 SSE 完成事件",
        status="completed",
        detail="已确认前端没有识别完成事件",
    )
    _start_progress_big_step(state, "补充回归测试")
    _record_progress_small_step(
        state,
        key="run-tests",
        label="正在运行相关测试",
        status="running",
    )

    fresh = _progress_card_body(
        state,
        now_monotonic=125.0,
        now_at=state.last_event_at + timedelta(seconds=10),
    )
    assert "已用 25 秒" in fresh
    assert "卡片更新 01:02:13** · 最近执行活动 01:02:03（10 秒前）" in fresh
    assert "子 Agent：运行中 2，已完成 1" in fresh
    assert "**执行步骤**" in fresh
    assert "✅ 定位消息完成状态" in fresh
    assert "▶️ 补充回归测试" in fresh
    assert "**当前步骤详情**" in fresh
    assert "正在运行相关测试" in fresh
    assert "当前任务进度待确认" not in fresh

    stale = _progress_card_body(
        state,
        now_monotonic=150.0,
        now_at=state.last_event_at + timedelta(seconds=35),
    )
    assert "已用 50 秒" in stale
    assert "卡片更新 01:02:38** · 最近执行活动 01:02:03（35 秒前）" in stale
    assert "暂未收到新的执行事件，当前任务进度待确认" in stale
    assert "本轮仍在运行" not in stale


def test_progress_card_excludes_time_waiting_for_user():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=110.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="等待用户选择",
        suspended_started_monotonic=110.0,
    )

    waiting = _progress_card_body(state, now_monotonic=3_710.0)
    assert "已用 10 秒" in waiting

    state.suspended_started_monotonic = None
    state.suspended_seconds = 3_600.0
    resumed = _progress_card_body(state, now_monotonic=3_725.0)
    assert "已用 25 秒" in resumed


def test_progress_card_puts_overflow_behind_expandable_ellipsis():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=100.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="正在处理",
    )
    for index in range(10):
        _start_progress_big_step(state, f"大步骤 {index}")
    for index in range(9):
        _record_progress_small_step(
            state,
            key=f"small-{index}",
            label=f"小步骤 {index}",
            status="completed",
        )

    view = root_agent_module._progress_card_view(state, now_monotonic=101.0)
    card = root_agent_module._render_progress_card("[项目] 项目进展", state)
    panels = [
        element
        for element in card["body"]["elements"]
        if element.get("tag") == "collapsible_panel"
    ]

    assert "大步骤 0" not in "\n".join(view.steps)
    assert "小步骤 0" not in "\n".join(view.activities)
    assert "大步骤 0" in "\n".join(view.hidden_steps)
    assert "小步骤 0" in "\n".join(view.hidden_activities)
    assert [panel["header"]["title"]["content"] for panel in panels[:2]] == [
        "···",
        "···",
    ]
    assert all(panel["expanded"] is False for panel in panels[:2])

    elements = card["body"]["elements"]
    visible_big_step = next(
        element
        for element in elements
        if "大步骤 2" in str(element)
    )
    visible_small_step = next(
        element
        for element in elements
        if "小步骤 2" in str(element)
    )
    assert elements.index(panels[0]) < elements.index(visible_big_step)
    assert elements.index(visible_big_step) < elements.index(panels[1])
    assert elements.index(panels[1]) < elements.index(visible_small_step)


def test_progress_card_has_a_hard_bound_for_long_running_turns():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=100.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="正在处理",
    )
    for index in range(200):
        _start_progress_big_step(state, f"大步骤 {index}")
    for index in range(200):
        _record_progress_small_step(
            state,
            key=f"small-{index}",
            label=f"小步骤 {index}",
            status="completed",
        )
    for index in range(100):
        root_agent_module._upsert_agent_execution(
            state,
            f"agent-{index}",
            display=f"Agent {index}",
            kind="native",
            status="completed",
        )

    view = root_agent_module._progress_card_view(state, now_monotonic=101.0)
    card = root_agent_module._render_progress_card("[项目] 项目进展", state)

    assert len(view.steps) == 8
    assert len(view.hidden_steps) <= 4
    assert len(view.activities) == 7
    assert len(view.hidden_activities) <= 3
    assert len(view.details[0][1]) <= 9
    assert "已归档" in str(card)

    def count_card_elements(elements):
        return len(elements) + sum(
            count_card_elements(element.get("elements", [])) for element in elements
        )

    assert count_card_elements(card["body"]["elements"]) <= 40


@pytest.mark.asyncio
async def test_rejected_native_steer_is_queued_as_a_new_turn(root_context):
    _session, engine = root_context

    class StaleRuntime:
        async def steer(self, _turn_id, _text):
            raise AppServerProtocolError("turn is no longer active")

    engine.store.set_turn("proj-root", turn_id="stale-turn", status="running")
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = root_agent_module._RootHandle(
            runtime=StaleRuntime(),
            loop=asyncio.get_running_loop(),
            provider="codex",
        )

    assert await engine.steer("proj-root", "现在是什么状态") is False


@pytest.mark.asyncio
async def test_steer_without_known_turn_id_skips_native_steer(root_context):
    _session, engine = root_context

    class NoActiveTurnRuntime:
        active_turn_id = None

        def __init__(self):
            self.calls = []

        async def steer(self, turn_id, text):
            self.calls.append((turn_id, text))

    runtime = NoActiveTurnRuntime()
    # The row still says running but carries no turn id (finished native
    # turn, durable state lagging). A native steer cannot be addressed;
    # the input must fall through to a new turn without a doomed request.
    engine.store.set_turn("proj-root", turn_id=None, status="running")
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = root_agent_module._RootHandle(
            runtime=runtime,
            loop=asyncio.get_running_loop(),
            provider="codex",
        )

    assert await engine.steer("proj-root", "继续") is False
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_accepted_native_steer_updates_owning_progress_state(root_context):
    _session, engine = root_context

    class ActiveRuntime:
        def __init__(self):
            self.inputs = []

        async def steer(self, turn_id, text):
            self.inputs.append((turn_id, text))

    runtime = ActiveRuntime()
    current = monotonic()
    state = _ProgressState(
        started_monotonic=current,
        last_event_monotonic=current,
        last_event_at=datetime.now().astimezone(),
        label="正在处理",
    )
    _start_progress_big_step(state, "实现功能")
    engine._progress["proj-root"] = state
    engine.store.begin_turn(
        "proj-root",
        user_request="Owner 决定继续完成当前结果",
        request_origin="project_owner",
        parent_decision_id="decision-parent",
    )
    engine.store.set_turn("proj-root", turn_id="turn-active", status="running")
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS["proj-root"] = root_agent_module._RootHandle(
            runtime=runtime,
            loop=asyncio.get_running_loop(),
            provider="codex",
            engine=engine,
        )

    assert await engine.steer(
        "proj-root",
        "[卡片上下文]\n不要改数据库",
        visible_request="不要改数据库",
    ) is True
    assert runtime.inputs == [
        ("turn-active", "[卡片上下文]\n不要改数据库")
    ]
    assert state.label == "Codex 正在结合最新补充继续处理"
    assert state.big_steps[-1].small_steps[-1].label == "已收到本轮补充"
    assert state.big_steps[-1].small_steps[-1].detail == "不要改数据库"
    history = engine.service.get_project_history_round("proj-root")
    assert history is not None
    assert [item["text"] for item in history.user_instructions] == [
        "Owner 决定继续完成当前结果",
        "不要改数据库",
    ]
    assert [item["origin"] for item in history.user_instructions] == [
        "project_owner",
        "human_steer",
    ]
    await engine._flush_progress_snapshots("proj-root")


@pytest.mark.asyncio
@pytest.mark.parametrize("retrying", [False, True])
async def test_human_timeline_event_rotates_progress_to_a_new_card(
    root_context, retrying,
):
    _session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    engine._progress_min_delivery_interval = 0
    project = engine.service.require_project("proj-root")
    project.feishu_chat_id = "oc-chat"
    engine.service.session.add(project)
    engine.service.session.commit()
    engine.feishu_bridge = RecordingBridge()
    current = monotonic()
    state = _ProgressState(
        started_monotonic=current,
        last_event_monotonic=current,
        last_event_at=datetime.now().astimezone(),
        label="正在处理原请求",
    )
    _start_progress_big_step(state, "实现原请求")
    engine._progress[project.id] = state

    await engine._publish_progress_snapshot(project.id, event_identity="initial")
    old_key = root_agent_module._progress_projection_key(project.id, state)
    assert await engine.rotate_progress_for_timeline_event(project.id) is True

    if retrying:
        await engine._project_native_activity(
            project.id,
            AgentEvent(
                "mac/continuationRetry", "thread-1", "turn-1",
                {"phase": "resuming", "attempt": 1, "maxAttempts": 3},
            ),
        )
    else:
        state.label = "正在结合最新补充继续处理"
        engine._queue_progress_snapshot(project.id, event_identity="after-human-message")
    await engine._flush_progress_snapshots(project.id)

    assert state.projection_segment == 1
    assert engine.service.get_card_projection(old_key).lifecycle_status == (
        "archived_for_timeline_event"
    )
    assert len(engine.feishu_bridge.cards) == 2
    assert engine.feishu_bridge.updates == []


@pytest.mark.asyncio
async def test_progress_projection_backs_off_after_transport_failure(root_context):
    _session, engine = root_context

    class FailingBridge:
        def __init__(self):
            self.calls = 0

        async def _send_interactive(self, *args, **kwargs):
            self.calls += 1
            raise httpx.PoolTimeout("connection pool exhausted")

    project = engine.service.require_project("proj-root")
    project.feishu_chat_id = "oc-chat"
    engine.service.session.add(project)
    engine.service.session.commit()
    bridge = FailingBridge()
    engine.feishu_bridge = bridge
    now = monotonic()
    state = _ProgressState(
        started_monotonic=now,
        last_event_monotonic=now,
        last_event_at=datetime.now().astimezone(),
        label="正在处理请求",
    )
    engine._progress[project.id] = state

    await engine._publish_progress_snapshot(project.id, event_identity="first")
    await engine._publish_progress_snapshot(project.id, event_identity="second")

    assert bridge.calls == 1
    assert state.delivery_failures == 1
    assert state.next_delivery_attempt_monotonic > monotonic()


@pytest.mark.asyncio
async def test_failed_root_turn_records_redacted_cause(root_context):
    session, engine = root_context

    await engine._recover_failed_turn(
        "proj-root", RuntimeError("upstream reset; api_key=sk-secret-value")
    )

    failures = session.exec(
        select(EventLog).where(EventLog.message == "Root turn failed")
    ).all()
    assert len(failures) == 1
    assert failures[0].meta["error_type"] == "RuntimeError"
    assert "upstream reset" in failures[0].meta["error"]
    assert "sk-secret-value" not in str(failures[0].meta)


def test_completed_progress_card_uses_color_and_hides_small_steps():
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=101.0,
        last_event_at=datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc),
        label="本轮处理完成，项目可继续迭代。",
        status="completed",
    )
    _start_progress_big_step(state, "完成界面调整")
    state.big_steps[-1].status = "completed"
    _record_progress_small_step(
        state,
        key="pytest",
        label="运行测试",
        status="completed",
    )

    view = root_agent_module._progress_card_view(state, now_monotonic=102.0)
    card = root_agent_module._render_progress_card("[项目] 项目进展", state)

    assert view.current == ""
    assert view.activities == []
    assert "本轮处理完成" not in str(card)
    assert "运行测试" not in str(card)
    assert "完成界面调整" in str(card)
    assert card["header"]["template"] == "green"


def test_progress_big_step_survives_later_tool_activity(root_context):
    _session, engine = root_context
    engine._update_progress("proj-root", label="正在检查或验证项目")
    state = engine._progress["proj-root"]
    _start_progress_big_step(state, "已定位共同根因，正在补测试。")
    _record_progress_small_step(
        state,
        key="exec-1",
        label="正在检查或验证项目",
        status="running",
        detail="工具：终端命令；目录：site",
    )

    body = _progress_card_body(state)
    assert "▶️ 已定位共同根因，正在补测试。" in body
    assert "工具：终端命令；目录：site" in body


@pytest.mark.asyncio
async def test_native_commentary_remains_visible_during_following_tool(root_context):
    _session, engine = root_context
    await engine._project_native_activity(
        "proj-root",
        AgentEvent(
            "item/completed",
            "thread-1",
            "turn-1",
            {
                "item": {
                    "type": "agentMessage",
                    "id": "commentary-1",
                    "phase": "commentary",
                    "text": "已定位共同根因，正在补齐连续两轮测试。",
                }
            },
        ),
    )
    await engine._project_native_activity(
        "proj-root",
        AgentEvent(
            "item/started",
            "thread-1",
            "turn-1",
            {
                "item": {
                    "type": "commandExecution",
                    "id": "exec-1",
                    "status": "inProgress",
                    "cwd": "/workspace/site",
                }
            },
        ),
    )
    await engine._flush_progress_snapshots("proj-root")

    state = engine._progress["proj-root"]
    assert state.label == "正在检查或验证项目"
    assert state.narrative == "已定位共同根因，正在补齐连续两轮测试。"
    assert state.detail == "工具：终端命令；目录：site"
    assert state.big_steps[-1].title == "已定位共同根因，正在补齐连续两轮测试。"
    assert state.big_steps[-1].small_steps[-1].detail == "工具：终端命令；目录：site"


@pytest.mark.asyncio
async def test_kimi_wire_public_commentary_reaches_progress_card(
    root_context, monkeypatch, tmp_path,
):
    from mac_system.agents.kimi_runtime import KimiWireThread
    from tests.test_feishu import RecordingBridge
    from tests.test_kimi_runtime import WireProcess, started

    session, engine = root_context
    project = engine.service.require_project("proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.store.switch_provider("proj-root", "kimi_code")
    engine.store.set_native_thread("proj-root", "kimi-session-uuid")
    engine.feishu_bridge = RecordingBridge()
    engine._progress_min_delivery_interval = 0
    engine._update_progress("proj-root")
    state = engine._progress["proj-root"]
    state.root_provider_name = "Kimi"
    process = WireProcess()
    ready = asyncio.Event()

    async def spawn(*args, **kwargs):
        return process

    async def on_event(event):
        await engine._on_event("proj-root", event)
        if event.kind == "item/started" and event.payload["item"].get("type") == "nativeToolCall":
            ready.set()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runtime = KimiWireThread(
        kimi_bin="kimi", cwd=tmp_path, tools=[], event_handler=on_event,
        silence_timeout_seconds=1,
    )
    task = await started(runtime, process)
    try:
        process.text("已定位问题，正在检查配置。")
        process.event("ContentPart", {"type": "think", "think": "PRIVATE"})
        process.event("SubagentEvent", {"private": "PRIVATE"})
        process.event("ToolCall", {"id": "read", "function": {"name": "ReadFile"}})
        await asyncio.wait_for(ready.wait(), 1)
        await engine._flush_progress_snapshots("proj-root")

        assert not task.done()
        assert state.narrative == "已定位问题，正在检查配置。"
        assert state.big_steps[-1].title == "已定位问题，正在检查配置。"
        assert "已定位问题，正在检查配置。" in _progress_card_body(state)
        rendered = str(engine.feishu_bridge.cards + engine.feishu_bridge.updates)
        assert "已定位问题，正在检查配置。" in rendered
        assert "PRIVATE" not in rendered

        process.event("ToolResult", {"tool_call_id": "read", "output": "PRIVATE OUTPUT"})
        process.event("StepBegin", {"n": 2})
        process.text("检查结果。")
        process.finish()
        result = await task
        await engine._flush_progress_snapshots("proj-root")
        assert result.final_message == "检查结果。"
        assert "PRIVATE" not in repr(session.exec(select(EventLog)).all())
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()
        await engine._flush_progress_snapshots("proj-root")


@pytest.mark.asyncio
async def test_progress_delivery_is_non_blocking_coalesced_and_flushable(
    root_context, monkeypatch
):
    _session, engine = root_context
    engine._progress_min_delivery_interval = 0
    gate = asyncio.Event()
    delivered = []

    async def slow_delivery(project_id, *, event_identity):
        delivered.append((project_id, event_identity))
        await gate.wait()

    monkeypatch.setattr(engine, "_publish_progress_snapshot", slow_delivery)

    engine._queue_progress_snapshot("proj-root", event_identity="first")
    await asyncio.sleep(0)
    engine._queue_progress_snapshot("proj-root", event_identity="second")
    engine._queue_progress_snapshot("proj-root", event_identity="latest")

    assert delivered == [("proj-root", "first")]
    assert engine._pending_progress_delivery == {"proj-root": "latest"}

    gate.set()
    await engine._flush_progress_snapshots("proj-root")

    assert delivered == [
        ("proj-root", "first"),
        ("proj-root", "latest"),
    ]
    assert engine._pending_progress_delivery == {}
    assert engine._progress_delivery_tasks == {}


@pytest.mark.asyncio
async def test_terminal_flush_bypasses_progress_throttle(root_context, monkeypatch):
    _session, engine = root_context
    engine._progress_min_delivery_interval = 60
    engine._progress_last_delivery["proj-root"] = root_agent_module.monotonic()
    delivered = []

    async def record_delivery(project_id, *, event_identity):
        delivered.append((project_id, event_identity))

    monkeypatch.setattr(engine, "_publish_progress_snapshot", record_delivery)
    engine._queue_progress_snapshot("proj-root", event_identity="terminal-state")

    await asyncio.wait_for(
        engine._flush_progress_snapshots("proj-root"), timeout=0.5
    )

    assert delivered == [("proj-root", "terminal-state")]


@pytest.mark.asyncio
async def test_interaction_progress_freeze_completes_with_continuous_updates(
    root_context, monkeypatch
):
    _session, engine = root_context
    current = monotonic()
    state = _ProgressState(
        started_monotonic=current,
        last_event_monotonic=current,
        last_event_at=datetime.now().astimezone(),
        label="正在处理审批",
    )
    engine._progress["proj-root"] = state
    engine._progress_min_delivery_interval = 0
    delivered = []

    async def publish_progress(project_id, *, event_identity):
        delivered.append(event_identity)
        await asyncio.sleep(0)
        engine._queue_progress_snapshot(
            project_id, event_identity=f"followup-{len(delivered)}"
        )

    monkeypatch.setattr(engine, "_publish_progress_snapshot", publish_progress)
    engine._queue_progress_snapshot("proj-root", event_identity="before-approval")

    assert await asyncio.wait_for(
        engine._suspend_progress_for_interaction("proj-root"), timeout=0.5
    ) is True
    assert state.projection_suspended is True
    assert engine._pending_progress_delivery == {}
    assert engine._progress_delivery_tasks == {}
    assert len(delivered) <= 1


def test_native_child_summary_uses_official_states_without_thread_ids():
    summary = _native_child_summary(
        {
            "agentsStates": {
                "thread-secret-1": {"status": "running", "message": "work"},
                "thread-secret-2": {"status": "completed"},
                "thread-secret-3": {"status": "running"},
            }
        }
    )

    assert summary == "运行中 2，已完成 1"
    assert "thread-secret" not in summary


def test_native_turn_terminal_status_closes_shared_progress_projection():
    assert _turn_completion_card("completed") == (
        "本轮处理完成，项目可继续迭代。",
        "green",
        "completed",
    )
    assert _turn_completion_card("interrupted") == (
        "本轮已中止，项目可继续发送新消息。",
        "orange",
        "interrupted",
    )
    assert _turn_completion_card("failed") == (
        "本轮未完成，项目可直接重试。",
        "red",
        "failed",
    )


def test_native_turn_failure_detail_reads_authoritative_completion_error():
    result = TurnResult(
        thread_id="thread-1",
        turn_id="turn-1",
        status="failed",
        final_message=None,
        events=(
            AgentEvent(
                "turn/completed",
                "thread-1",
                "turn-1",
                {
                    "turn": {
                        "id": "turn-1",
                        "status": "failed",
                        "error": {"message": "Selected model is at capacity."},
                    }
                },
            ),
        ),
    )

    assert root_agent_module._turn_failure_detail(result) == (
        "Selected model is at capacity."
    )


@pytest.mark.asyncio
async def test_completed_report_is_published_before_owner_review(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    reviewed = []

    async def review(_project, job):
        reviewed.append((len(engine.feishu_bridge.cards), job.id))

    monkeypatch.setattr(engine, "_schedule_delivered_report_review", review)
    await engine._publish_final(
        project,
        TurnResult(
            thread_id="thread-1",
            turn_id="turn-report-review",
            status="completed",
            final_message="汇报正文",
            events=(),
        ),
        visible_request="只汇报当前状态，不要继续执行",
    )

    assert len(engine.feishu_bridge.cards) == 1
    assert "汇报正文" in str(engine.feishu_bridge.cards[0][2])
    job = session.exec(select(ProjectOwnerReview)).one()
    assert reviewed == [(1, job.id)]
    assert job.native_turn_id == "turn-report-review"
    assert job.input_payload["user_request"] == "只汇报当前状态，不要继续执行"
    assert job.input_payload["report_card"] == {
        "title": "[个人 Agent] 本轮结果",
        "content": "汇报正文",
        "page": 1,
        "total": 1,
        "color": "blue",
        "projection_key": "root-result:turn-report-review:1",
        "message_id": "om-1",
    }


@pytest.mark.parametrize("outcome", ["late", "failed", "cancelled"])
def test_report_retries_wait_for_earlier_pages(root_context, monkeypatch, outcome):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    engine.feishu_bridge = object()
    engine.store.begin_turn(project.id, user_request="report")
    engine.store.set_turn(project.id, turn_id="turn-pages", status="running")
    history = engine.service.record_project_history_report(
        project.id, native_turn_id="turn-pages", title="report", content="first second",
        report_ref="report:turn-pages", report_status="delivery_pending",
    )
    monkeypatch.setattr(root_agent_module, "split_markdown_sections", lambda _: ["first", "second"])
    first, last = engine._stage_turn_report(
        project, TurnResult("thread", "turn-pages", "completed", "first second", ()),
        user_request="report", request_origin="human", parent_decision_id=None,
    )
    session.commit()
    assert engine.service.list_retryable_notifications(min_age_seconds=0) == [first]
    if outcome == "late":
        # A previous sender delivered the last page before losing the first receipt.
        engine.service.finish_notification(last.id, provider_message_id="om-last")
        assert reconcile_retried_root_report(engine.service, last, message_id="om-last") is None
        assert engine.service.settle_undeliverable_root_reports() == 0
        engine.service.finish_notification(first.id, provider_message_id="om-first")
        assert reconcile_retried_root_report(engine.service, last, message_id="om-last")
        assert reconcile_retried_root_report(engine.service, last, message_id="om-last") is None
        assert session.exec(select(ProjectOwnerReview)).one().native_turn_id == "turn-pages"
        session.refresh(history)
        assert history.report_status == "completed"
    else:
        if outcome == "cancelled":
            first.status = "cancelled"
            session.commit()
            engine.service.finish_notification(first.id, provider_message_id="om-late")
            assert first.status == "cancelled"
        else:
            engine.service.finish_notification(first.id, error="rejected", retryable=False)
        assert engine.service.settle_undeliverable_root_reports() == 1
        assert engine.service.settle_undeliverable_root_reports() == 0
        session.refresh(history)
        assert history.report_status == "delivery_failed"
        assert session.exec(select(ProjectOwnerReview)).first() is None


@pytest.mark.asyncio
async def test_image_report_delivers_all_pages_before_one_owner_review(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    engine.settings.mac_public_base_url = "https://mac.example.test"
    engine.settings.mac_file_link_secret = "test-only"
    image = Path(project.workspace_path) / "plot.png"
    image.touch()
    pages = []
    reviews = []

    class Bridge:
        async def _send_interactive(self, recipient, card, **kwargs):
            assert recipient == "oc-chat"
            assert "![" not in str(card) and str(image) not in str(card)
            assert not reviews
            pages.append(card["body"]["elements"][0]["content"])
            return f"om-{len(pages)}"

    async def schedule(_project, job):
        reviews.append((len(pages), job.id))

    engine.feishu_bridge = Bridge()
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", schedule)
    result = TurnResult(
        thread_id="thread-image", turn_id="turn-image", status="completed", events=(),
        final_message=(
            f"![图一]( {image})\n\n" + "结果" * 1395
            + "\n\n![图二](https://example.com/compare.png)"
        ),
    )
    await engine._publish_final(project, result, visible_request="详细结果")
    job = session.exec(select(ProjectOwnerReview)).one()
    assert reviews == [(3, job.id)]
    assert pages[0].startswith("[图一](https://mac.example.test/files/proj-root/plot.png?sig=")
    assert pages[2] == "[图二](https://example.com/compare.png)"
    history = session.exec(select(ProjectHistoryRound)).one()
    assert history.report_status == "completed"
    assert history.report_content == job.input_payload["content"] == "\n\n".join(pages)
    assert job.input_payload["report_card"]["message_id"] == "om-3"


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_last_page", [False, True])
async def test_table_report_delivery_and_owner_review(root_context, monkeypatch, reject_last_page):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    sent, attempts, updates, reviews = [], [], [], []

    class Bridge:
        async def _send_interactive(self, recipient, card, **kwargs):
            assert recipient == "oc-chat" and not reviews
            element = card["body"]["elements"][0]
            attempts.append(element["tag"])
            if reject_last_page and len(attempts) == 2:
                httpx.Response(
                    400, json={"code": 230099}, request=httpx.Request("POST", "https://example.org")
                ).raise_for_status()
            sent.append(card)
            return f"om-{len(sent)}"

        async def update_card(self, message_id, card):
            updates.append((message_id, card))

    async def schedule(_project, job):
        reviews.append((len(sent), job.id))

    engine.feishu_bridge = Bridge()
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", schedule)
    tables = [f"|列{i}|结果|\n|---|---|\n|a|{i}|" for i in range(7)]
    link = "[图](https://example.org/plot.png)"
    full = "\n\n".join([*tables, link])
    result = TurnResult(
        thread_id="thread-table", turn_id="turn-table", status="completed", events=(),
        final_message=full.replace(link, "!" + link),
    )
    await engine._publish_final(project, result)
    job = session.exec(select(ProjectOwnerReview)).one()
    assert reviews == [(2, job.id)]
    assert attempts == ["markdown", "markdown"] + (["div"] if reject_last_page else [])
    assert sent[0]["body"]["elements"][0]["content"] == "\n\n".join(tables[:4])
    last = sent[1]["body"]["elements"][0]
    expected = "\n\n".join([*tables[4:], link])
    if reject_last_page:
        assert last == {"tag": "div", "text": {"tag": "plain_text", "content": expected}}
    else:
        assert last == {"tag": "markdown", "content": expected}
    assert session.exec(select(ProjectHistoryRound)).one().report_content == full
    assert job.input_payload["content"] == full
    assert job.input_payload["report_card"]["message_id"] == "om-2"
    notice = session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == "root-result:turn-table:2"
    )).one()
    assert notice.payload["card"] == sent[1]
    assert await retry_notification(engine.service, engine.feishu_bridge, notice) == "om-2"
    assert len(sent) == 2
    await engine._sync_report_owner_review_card(project, job)
    assert len(updates) == 1 and updates[0][0] == "om-2"
    assert updates[0][1]["body"]["elements"][0] == last
    assert "Owner" in str(updates[0][1])


@pytest.mark.asyncio
async def test_report_card_exposes_owner_review_lifecycle_without_extra_no_action_card(
    root_context, monkeypatch
):
    session, engine = root_context
    engine.store.ensure("proj-root")

    class RecordingBridge:
        def __init__(self):
            self.sent = []
            self.updated = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.sent.append((recipient, receive_id_type, card))
            return f"om-{len(self.sent)}"

        async def update_card(self, message_id, card):
            self.updated.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_project_owner_review",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._publish_final(
        project,
        TurnResult(
            thread_id="thread-1",
            turn_id="turn-owner-visible",
            status="completed",
            final_message="任务已完成，测试通过。",
            events=(),
        ),
        visible_request="完成并汇报",
    )

    assert len(bridge.sent) == 1
    assert len(bridge.updated) == 1
    assert "Project Owner · 审阅中" in str(bridge.updated[-1][1])
    review = session.exec(select(ProjectOwnerReview)).one()
    assert review.status == "pending"
    assert review.input_payload["report_card"]["message_id"] == "om-1"
    assert len(scheduled) == 1

    async def no_action(
        _owner, _project, *, title, content, user_request="", native_turn_id=None
    ):
        return ProjectOwnerResult(
            outcome="no_action",
            decision="",
            rationale="当前汇报没有待决策事项。",
            impact="",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
            usage={"inputTokens": 80, "outputTokens": 20, "totalTokens": 100},
            duration_seconds=4.6,
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", no_action
    )
    engine.service.mark_project_owner_review_running(review.id)
    await engine._review_delivered_report(
        project,
        turn_id="turn-owner-visible",
        title="[个人 Agent] 本轮结果",
        content="任务已完成，测试通过。",
        user_request="完成并汇报",
        review_id=review.id,
    )

    assert len(bridge.sent) == 1
    assert len(bridge.updated) == 2
    completed_card = bridge.updated[-1][1]
    assert "Project Owner · 已审阅 · 无需新决定 · 5 秒" in str(completed_card)
    assert "Agent 与用量详情" in str(completed_card)
    projection = engine.service.get_card_projection(
        "root-result:turn-owner-visible:1"
    )
    assert projection.lifecycle_status == "completed"


@pytest.mark.asyncio
async def test_delivered_maintenance_audit_resumes_same_root_without_fabricating_history(
    root_context, monkeypatch
):
    session, engine = root_context
    source = Path(__file__).resolve().parents[1] / "scripts/deploy_long_conversation_once.py"
    spec = importlib.util.spec_from_file_location("maintenance_resume_test", source)
    maintenance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(maintenance)
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.store.set_native_thread(project.id, "original-long-thread")
    engine.store.begin_turn(project.id, user_request="等已有任务自然结束，修复后核对长会话和飞书结果卡。")
    engine.store.set_turn(project.id, turn_id="original-turn", status="idle")
    before = [row.model_dump(mode="json") for row in session.exec(select(ProjectHistoryRound)).all()]
    notice_id = maintenance.notify(engine.bind, project.id, "resume", "restored",
                                   "重启完成，仍须真实验收。", owner_audit=True)
    session.expire_all()
    notice = session.get(NotificationOutbox, notice_id)
    notice.status = "sent"
    notice.provider_message_id = "om-maintenance-delivered"
    session.add(notice)
    session.commit()
    delivered, = pending_maintenance_audits(engine.service)
    review_id = reconcile_maintenance_audit(engine.service, delivered).id
    review = engine.service.mark_project_owner_review_running(review_id)
    assert engine.service.is_project_owner_review_current(review_id)

    class RecordingBridge:
        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            return "om-owner-audit"

        async def update_card(self, message_id, card):
            return None

    engine.feishu_bridge = RecordingBridge()

    async def review_report(_owner, _project, **kwargs):
        assert kwargs["request_origin"] == "owner_audit"
        assert kwargs["content"] == "重启完成，仍须真实验收。"
        assert not kwargs["native_turn_id"]
        return ProjectOwnerResult(
            outcome="decide", decision="继续已授权的原长会话与真实飞书验收。",
            rationale="维护完成还不等于验收完成。", impact="恢复本项目验收，不打断其他项目。",
            reversible=True, confidence="high", answers={}, context_refs=(),
            model="gpt-owner-test", continue_execution=True,
        )

    scheduled = []
    monkeypatch.setattr("mac_system.core.project_owner.ProjectOwner.review_report", review_report)
    monkeypatch.setattr(root_agent_module, "schedule_root_turn",
                        lambda *args, **kwargs: scheduled.append((args, kwargs)))
    payload = review.input_payload
    await engine._review_delivered_report(
        project, turn_id="", title=payload["title"], content=payload["content"],
        request_origin="owner_audit", review_id=review_id, request_item_id=review.request_item_id,
    )
    assert len(scheduled) == 1
    assert scheduled[0][0][3] == project.id
    assert "等已有任务自然结束" in scheduled[0][0][4]
    assert "真实飞书验收" in scheduled[0][0][4]
    assert scheduled[0][1]["request_origin"] == "project_owner"
    session.expire_all()
    assert session.exec(select(ProjectOwnerReview)).one().status == "completed"
    assert session.exec(select(RootAgentSession)).one().native_thread_id == "original-long-thread"
    assert [row.model_dump(mode="json") for row in session.exec(select(ProjectHistoryRound)).all()] == before


@pytest.mark.asyncio
async def test_durable_owner_review_propagates_runtime_failure(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    review = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-owner-fails",
        native_turn_id="turn-owner-fails",
        title="本轮结果",
        content="汇报正文",
        user_request="完成任务",
    )
    engine.service.mark_project_owner_review_running(review.id)

    async def fail(
        _owner, _project, *, title, content, user_request="", native_turn_id=None
    ):
        raise RuntimeError("owner provider unavailable")

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", fail
    )
    with pytest.raises(RuntimeError, match="owner provider unavailable"):
        await engine._review_delivered_report(
            project,
            turn_id="turn-owner-fails",
            title="本轮结果",
            content="汇报正文",
            review_id=review.id,
        )


@pytest.mark.asyncio
async def test_stale_owner_review_cannot_decide_or_update_project(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    stale = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-stale",
        native_turn_id="turn-stale",
        title="本轮结果",
        content="旧汇报",
        user_request="旧请求",
    )
    engine.service.mark_project_owner_review_running(stale.id)
    engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-newer",
        native_turn_id="turn-newer",
        title="本轮结果",
        content="新汇报",
        user_request="新请求",
    )

    async def decide(
        _owner, _project, *, title, content, user_request="", native_turn_id=None
    ):
        return ProjectOwnerResult(
            outcome="decide",
            decision="继续旧方向",
            rationale="旧汇报里的依据",
            impact="将启动旧任务",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
            continue_execution=True,
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", decide
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-stale",
        title="本轮结果",
        content="旧汇报",
        review_id=stale.id,
    )

    assert engine.service.get_project_owner_review_by_request_item_id(
        project.id, "report:turn-stale"
    ).status == "superseded"
    assert session.exec(select(ProjectDecision)).first() is None
    assert session.exec(select(ProjectOwnerState)).first() is None
    assert scheduled == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_message", "retry_payload", "stop_summary"),
    [
        (
            "provider at capacity",
            {
                "phase": "exhausted", "attempt": 2, "maxAttempts": 2,
                "stopReason": "attempt_limit",
            },
            "达到配置的次数上限",
        ),
        (
            "Selected model is at capacity. Please try a different model.",
            {
                "phase": "exhausted", "attempt": 3, "maxAttempts": 3,
                "stopReason": "attempts_exhausted",
            },
            "达到该错误类型的次数上限",
        ),
        ("provider at capacity", None, ""),
    ],
)
async def test_failed_terminal_status_stops_after_visible_failure_card(
    root_context, monkeypatch, failure_message, retry_payload, stop_summary
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, _message_id, card):
            self.cards.append(("update", "chat_id", card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    reviewed = []

    async def review(_project, **kwargs):
        reviewed.append((len(engine.feishu_bridge.cards), kwargs))

    monkeypatch.setattr(engine, "_schedule_delivered_report_review", review)
    events = [
        AgentEvent(
            "error",
            "thread-1",
            "turn-failed-review",
            {"error": {"message": failure_message, "codexErrorInfo": "serverOverloaded"}},
        ),
    ]
    if retry_payload is not None:
        events.append(
            AgentEvent(
                "mac/continuationRetry",
                "thread-1",
                "turn-failed-review",
                retry_payload,
            )
        )
    await engine._publish_turn_status(
        project,
        TurnResult(
            thread_id="thread-1",
            turn_id="turn-failed-review",
            status="failed",
            final_message=None,
            events=tuple(events),
        ),
        user_request="继续迭代，直到封箱期超额收益超过 10%",
    )

    assert len(engine.feishu_bridge.cards) == 2
    failure_card = str(engine.feishu_bridge.cards[-1][2])
    assert failure_message in failure_card
    if retry_payload is None:
        assert "本轮未完成，项目可直接重试。" in failure_card
        assert "自动续跑已停止" not in failure_card
    else:
        assert "本轮未完成，自动续跑已停止。" in failure_card
        assert "本轮未完成，项目可直接重试。" not in failure_card
        assert stop_summary in failure_card
        assert f"共追加 {retry_payload['attempt']} 次" in failure_card
        assert "未切换模型" in failure_card
    assert reviewed == []


@pytest.mark.asyncio
async def test_exception_failure_report_exposes_safe_error_and_stops(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, _message_id, card):
            self.cards.append(("update", "chat_id", card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    reviewed = []

    async def review(_project, **kwargs):
        reviewed.append(kwargs)

    monkeypatch.setattr(engine, "_schedule_delivered_report_review", review)
    await engine._recover_failed_turn(
        project.id,
        RuntimeError("provider connection closed"),
        user_request="修复连接问题并继续完成任务",
    )

    assert len(engine.feishu_bridge.cards) == 2
    assert "provider connection closed" in str(engine.feishu_bridge.cards[-1][2])
    assert reviewed == []


@pytest.mark.asyncio
async def test_failure_report_skips_demand_proposal_when_disabled(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine._agent_config = {"demand_discovery": {"enabled": False}}

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, _message_id, card):
            self.cards.append(("update", "chat_id", card))

    engine.feishu_bridge = RecordingBridge()

    async def review(_project, **kwargs):
        reviewed.append(kwargs)

    reviewed = []
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", review)
    await engine._recover_failed_turn(
        project.id,
        RuntimeError("provider connection closed"),
        user_request="修复连接问题并继续完成任务",
    )

    items = session.exec(select(AgentWorkItem)).all()
    assert items == []
    assert reviewed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("continue_execution", "wait_for"),
    [(True, ""), (False, ""), (True, "下次常规审阅出现试用样本")],
)
async def test_report_owner_decision_updates_result_card_and_schedules_root_followup(
    root_context, monkeypatch, continue_execution, wait_for
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    store = engine.store
    history = store.begin_turn(
        project.id,
        user_request="先选定样本生成接口。",
    )
    engine.service.append_project_history_instruction(
        history.active_history_round_id,
        "我是说用火山的 DeepSeek 生成样本，Judge 继续用 Codex。",
        reply_context={"request": "生成 C0 样本时使用哪个 DeepSeek 接口？"},
    )
    store.set_turn(project.id, turn_id="turn-report-owner", status="running")
    history_round = engine.service.get_project_history_round(
        project.id, round_id=history.active_history_round_id
    )
    assert history_round is not None
    report_message_id = await deliver_card(
        engine.service,
        bridge,
        dedupe_key="report-before-owner-review",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("本轮结果", "A、B 两个方案均已验证。"),
        project_id=project.id,
        projection_key="root-result:turn-report-owner:1",
        subject_type="root_turn",
        subject_id="turn-report-owner",
    )
    review_job = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-report-owner",
        native_turn_id="turn-report-owner",
        title="本轮结果",
        content="A、B 两个方案均已验证。",
        user_request="目标补充移动端入口",
        report_card={
            "title": "本轮结果",
            "content": "A、B 两个方案均已验证。",
            "message_id": report_message_id,
            "projection_key": "root-result:turn-report-owner:1",
        },
    )
    engine.service.mark_project_owner_review_running(review_job.id)
    monkeypatch.setattr(
        engine.service, "is_project_owner_review_current", lambda _review_id: True
    )

    async def review_report(
        _owner, _project, *, title, content, user_request="", native_turn_id=None
    ):
        assert title == "本轮结果"
        assert "两个方案" in content
        return ProjectOwnerResult(
            outcome="decide",
            decision="采用 A 方案",
            rationale="A 方案风险更低。",
            impact="按 A 方案继续实现。",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=("visible-report",),
            model="gpt-owner-test",
            continue_execution=continue_execution,
            wait_for=wait_for,
            project_policy_observations=({
                "policy": "移动端入口属于本项目验收范围",
                "evidence": "目标补充移动端入口",
                "source_ref": "current_request",
                "kind": "constraint",
                "category": "scope",
                "strength": "hard",
                "replaces": "",
            },),
        )

    scheduled = []
    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", review_report
    )
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-report-owner",
        title="本轮结果",
        content="A、B 两个方案均已验证。",
        user_request="目标补充移动端入口",
        review_id=review_job.id,
    )

    assert len(bridge.cards) == 1
    assert "本轮结果" in str(bridge.cards[0][2])
    assert len(bridge.updates) == 1
    assert bridge.updates[0][0] == report_message_id
    assert "Owner 决定" in str(bridge.updates[0][1])
    assert "采用 A 方案" in str(bridge.updates[0][1])
    assert "Owner 判断依据" in str(bridge.updates[0][1])
    if wait_for:
        assert "等待新情况" in str(bridge.updates[0][1])
        assert wait_for in str(bridge.updates[0][1])
    decision = session.exec(select(ProjectDecision)).one()
    review = session.exec(select(ProjectOwnerReview)).one()
    assert review.outcome == "decide"
    assert review.request_item_id == "report:turn-report-owner"
    assert session.exec(select(ProjectOwnerState)).all() == []
    policy = session.exec(select(ProjectPolicy)).one()
    assert policy.content == "移动端入口属于本项目验收范围"
    assert review.policy_updates[0]["source_ref"] == "current_request"
    assert decision.request_item_id == "report:turn-report-owner"
    assert decision.answer_payload["source"] == "report_review"
    assert decision.answer_payload["embedded_report"] is True
    should_schedule = continue_execution and not wait_for
    assert decision.answer_payload["continue_execution"] is should_schedule
    assert review.continue_execution is should_schedule
    assert decision.answer_payload.get("wait_for", "") == wait_for
    assert decision.answer_payload["human_context"] == [{
        "text": "我是说用火山的 DeepSeek 生成样本，Judge 继续用 Codex。",
        "origin": "human_steer",
        "time": history_round.user_instructions[1]["time"],
        "source_ref": f"{history_round.id}:instruction:2",
        "reply_to": {"request": "生成 C0 样本时使用哪个 DeepSeek 接口？"},
    }, {
        "text": "先选定样本生成接口。",
        "origin": "human",
        "time": history_round.user_instructions[0]["time"],
        "source_ref": f"{history_round.id}:instruction:1",
    }]
    assert decision.card_message_id == report_message_id
    assert len(scheduled) == int(should_schedule)
    expected_status = "waiting" if wait_for else "active" if should_schedule else "completed"
    assert decision.execution_status == expected_status
    assert decision.execution_rounds == int(should_schedule)
    if not should_schedule:
        return
    trigger = scheduled[0][0][4]
    assert "当前决定：采用 A 方案" in trigger
    assert trigger.count("用户原话：") == 1
    assert "生成 C0 样本时使用哪个 DeepSeek 接口" in trigger
    assert trigger.index("Judge 继续用 Codex") < trigger.index("采用 A 方案")
    assert "先选定样本生成接口" not in trigger
    assert "仅在已有授权范围内执行当前决定" in trigger
    assert "request_user_input" in trigger
    assert "完成个人 Agent 交付" not in trigger
    assert scheduled[0][1]["visible_request"].startswith("Owner 决定")
    assert scheduled[0][1]["request_origin"] == "project_owner"
    assert scheduled[0][1]["parent_decision_id"] == decision.id


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_owner_waiting_commitment_survives_unrelated_review_and_is_resolved(
    root_context, monkeypatch, resume
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:pilot",
        native_turn_id="turn-pilot",
        question="跟进精简试用",
        options=[],
        decision="收集试用结果",
        rationale="用户已选择试用。",
        impact="记录实际用量与耗时。",
        reversible=True,
        confidence="high",
        answer_payload={"continue_execution": True},
        context_refs=[],
        actor_model="gpt-owner-test",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
        acceptance_criteria=["记录整轮用量与耗时"],
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )
    reviews = {
        "turn-waiting": {
            "decision": "保留试用观察",
            "wait_for": "日常审阅出现需要查旧决定的真实事项",
            "continue_execution": True,
        },
        "turn-unrelated": {"decision": "本轮内存检查收尾"},
    }

    async def review_report(_owner, _project, *, native_turn_id, **_kwargs):
        return ProjectOwnerResult(
            outcome="decide",
            rationale="依据本轮公开证据。",
            impact="跟进已授权范围内的事项。",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
            **reviews[native_turn_id],
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", review_report
    )
    await engine._review_delivered_report(
        project,
        turn_id="turn-waiting",
        title="试用跟进",
        content="尚无真实样本。",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )
    waiting, = engine.service.get_open_project_commitments(project.id)
    assert parent.execution_status == "superseded"
    assert parent.execution_rounds == 1
    assert waiting.execution_status == "waiting"
    assert waiting.execution_rounds == 0
    assert scheduled == []

    await engine._review_delivered_report(
        project, turn_id="turn-unrelated", title="内存", content="内存检查完成。"
    )
    assert engine.service.get_open_project_commitments(project.id) == [waiting]
    assert scheduled == []

    reviews["turn-new-evidence"] = {
        "decision": "读取样本并比较用量" if resume else "已核对实际试用结果",
        "followup_ref": waiting.id,
        "continue_execution": resume,
    }
    await engine._review_delivered_report(
        project, turn_id="turn-new-evidence", title="试用", content="出现了真实样本。"
    )

    result = engine.service.get_project_decision_by_request_item_id(
        project.id, "report:turn-new-evidence"
    )
    assert result.answer_payload["followup_ref"] == waiting.id
    assert result.acceptance_criteria == ["记录整轮用量与耗时"]
    assert waiting.execution_status == ("superseded" if resume else "completed")
    assert len(scheduled) == int(resume)
    if resume:
        assert "当前决定：读取样本并比较用量" in scheduled[0][0][4]
        assert scheduled[0][1]["parent_decision_id"] == result.id
        assert engine.service.get_open_project_commitments(project.id) == [result]
    else:
        assert engine.service.get_open_project_commitments(project.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("continue_execution", [True, False])
@pytest.mark.parametrize("has_parent", [True, False])
async def test_report_owner_decide_publishes_next_step_options(
    root_context, monkeypatch, continue_execution, has_parent
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    store = engine.store
    history = store.begin_turn(
        project.id,
        user_request="其他实验和 Wiki 继续推进，实验先停下。",
    )
    store.set_turn(project.id, turn_id="turn-report-options", status="running")
    history_round = engine.service.get_project_history_round(
        project.id, round_id=history.active_history_round_id
    )
    assert history_round is not None
    parent = (
        engine.service.create_project_decision(
            project.id,
            request_item_id="report:options-parent",
            native_turn_id="turn-options-parent",
            question="完成已授权工作",
            options=[],
            decision="继续完成现有实验与整批 Wiki",
            rationale="用户已要求继续。",
            impact="不启动未选择的新方向。",
            reversible=True,
            confidence="high",
            answer_payload={"continue_execution": True},
            context_refs=["human:continue"],
            actor_model="gpt-owner-test",
            status="applied",
            decision_type="governance",
            execution_status="active",
            execution_rounds=1,
        )
        if has_parent
        else None
    )
    report_message_id = await deliver_card(
        engine.service,
        bridge,
        dedupe_key="report-before-owner-options",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("本轮结果", "实验与 Wiki 均有进展，提速方案仍待决定。"),
        project_id=project.id,
        projection_key="root-result:turn-report-options:1",
        subject_type="root_turn",
        subject_id="turn-report-options",
    )
    review_job = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-report-options",
        native_turn_id="turn-report-options",
        title="本轮结果",
        content="实验与 Wiki 均有进展，提速方案仍待决定。",
        user_request="",
        report_card={
            "title": "本轮结果",
            "content": "实验与 Wiki 均有进展，提速方案仍待决定。",
            "message_id": report_message_id,
            "projection_key": "root-result:turn-report-options:1",
        },
    )
    engine.service.mark_project_owner_review_running(review_job.id)
    monkeypatch.setattr(
        engine.service, "is_project_owner_review_current", lambda _review_id: True
    )

    async def review_report(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="decide",
            decision="继续完成现有实验与整批 Wiki",
            rationale="用户已明确授权继续，工作尚未完成。",
            impact="按原目标继续推进。",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=("visible-report",),
            model="gpt-owner-test",
            continue_execution=continue_execution,
            user_options=({
                "label": "采纳提速方案",
                "description": "用已验证的设计改造检索，缩短后续等待。",
                "action": "execute",
            }, {
                "label": "暂不改造",
                "description": "保持现状，只记录该方向。",
                "action": "record_only",
            }),
        )

    scheduled = []
    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", review_report
    )
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-report-options",
        title="本轮结果",
        content="实验与 Wiki 均有进展，提速方案仍待决定。",
        review_id=review_job.id,
        parent_decision_id=(parent.id if parent is not None else None),
    )

    assert len(scheduled) == int(continue_execution)
    if continue_execution:
        assert "继续完成现有实验与整批 Wiki" in scheduled[0][0][4]
    assert len(bridge.cards) == 2
    options_card = bridge.cards[-1][2]
    assert options_card["header"]["title"]["content"] == "AI 建议"
    buttons = [
        node
        for node in options_card["body"]["elements"]
        if node.get("tag") == "button"
    ]
    assert [button["text"]["content"] for button in buttons] == [
        "采纳提速方案",
        "暂不改造",
    ]
    decisions = session.exec(select(ProjectDecision)).all()
    advice = next(row for row in decisions if row.decision_type == "advice")
    assert advice.status == "requires_user"
    assert advice.answer_payload["continue_execution"] is continue_execution
    assert [option["label"] for option in advice.options] == [
        "采纳提速方案",
        "暂不改造",
    ]
    governance = [row for row in decisions if row.decision_type == "governance"][-1]
    assert governance.execution_status == (
        "active" if continue_execution else "completed"
    )
    review = session.exec(select(ProjectOwnerReview)).one()
    assert review.outcome == "decide"
    assert review.continue_execution is continue_execution
    assert advice.answer_payload["source_report"]["content"] == (
        "实验与 Wiki 均有进展，提速方案仍待决定。"
    )


@pytest.mark.asyncio
async def test_superseded_owner_review_still_persists_verified_user_rule(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    job = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:rule-correction",
        native_turn_id="turn-rule-correction",
        title="规则更正",
        content="已收到更正。",
        user_request="固定名单不要再用",
    )
    engine.service.mark_project_owner_review_running(job.id)

    async def review_report(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="no_action",
            decision="",
            rationale="",
            impact="",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=("round-new:instruction:1",),
            authority_refs=("round-new:instruction:1",),
            model="owner-test",
            project_policy_observations=({
                "policy": "固定名单不再作为基准",
                "evidence": "固定名单不要再用",
                "source_ref": "round-new:instruction:1",
                "source_time": "2026-08-15T13:00:00",
                "source_context": {
                    "original_text": "固定名单不要再用",
                },
                "kind": "definition",
                "category": "benchmark",
                "strength": "hard",
                "replaces": [],
            },),
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", review_report
    )
    monkeypatch.setattr(
        engine.service,
        "is_project_owner_review_current",
        lambda _review_id: False,
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-rule-correction",
        title="规则更正",
        content="已收到更正。",
        user_request="固定名单不要再用",
        review_id=job.id,
    )

    session.expire_all()
    assert session.get(ProjectOwnerReview, job.id).status == "superseded"
    rules = session.exec(select(ProjectPolicy)).all()
    assert [rule.content for rule in rules] == ["固定名单不再作为基准"]


@pytest.mark.asyncio
async def test_superseded_owner_review_closes_card_when_human_input_predates_it(
    root_context,
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.updates = []

        async def _send_interactive(self, _recipient, _card, receive_id_type="open_id"):
            return "om-owner-source"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    human_round = engine.service.begin_project_history_round(
        project.id,
        user_request="先把汇报说清楚",
        request_origin="human",
        started_at=datetime.utcnow() - timedelta(seconds=2),
    )
    human_round.user_instructions = [{
        **human_round.user_instructions[0],
        "time": (datetime.utcnow() - timedelta(seconds=2)).isoformat(),
    }]
    session.add(human_round)
    session.commit()
    message_id = await deliver_card(
        engine.service,
        bridge,
        dedupe_key="report-before-superseded-owner",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("本轮结果", "已完成汇报。"),
        project_id=project.id,
        projection_key="root-result:turn-superseded:1",
        subject_type="root_turn",
        subject_id="turn-superseded",
    )
    review = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-superseded",
        native_turn_id="turn-superseded",
        title="本轮结果",
        content="已完成汇报。",
        user_request="先把汇报说清楚",
        report_card={
            "title": "本轮结果",
            "content": "已完成汇报。",
            "message_id": message_id,
            "projection_key": "root-result:turn-superseded:1",
        },
    )
    review = engine.service.supersede_project_owner_review(review.id)

    await engine._sync_report_owner_review_card(project, review)

    assert len(bridge.updates) == 1
    assert bridge.updates[0][0] == "om-owner-source"
    assert "Project Owner · 已审阅 · 后续消息已接管" in str(
        bridge.updates[0][1]
    )
    projection = engine.service.get_card_projection(
        "root-result:turn-superseded:1"
    )
    assert projection.lifecycle_status == "superseded"


@pytest.mark.asyncio
async def test_owner_followup_closes_linked_decision_on_a_new_latest_card(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:turn-human",
        native_turn_id="turn-human",
        question="本轮汇报后的项目决定",
        options=[],
        decision="完成现有功能并跑通验收",
        rationale="用户要求把功能做完。",
        impact="在既定范围内继续。",
        reversible=True,
        confidence="high",
        answer_payload={
            "source": "report_review",
            "continue_execution": True,
            "human_context": [{
                "text": "先完成现有功能并跑通验收，不要转去做别的优化。",
                "origin": "human",
                "time": "2026-08-21T08:00:00",
                "source_ref": "human:finish-existing",
            }],
        },
        context_refs=["report:turn-human"],
        actor_model="gpt-owner-test",
        status="applied",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
        acceptance_criteria=["测试通过"],
    )
    parent = engine.service.update_project_decision(
        parent.id, status="applied", card_message_id="om-owner"
    )
    async def completed(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="no_action",
            decision="",
            rationale="验收已经全部通过。",
            impact="",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", completed
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-owner-execution",
        title="本轮结果",
        content="功能完成，测试通过。",
        user_request="Owner 决定：完成现有功能并跑通验收",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    updated = engine.service.get_project_decision(parent.id)
    assert updated.execution_status == "completed"
    assert updated.result_refs == ["report:turn-owner-execution"]
    # The decision ledger itself is authoritative; a stale compatibility
    # snapshot is intentionally no longer updated by current reviews.
    assert engine.service.get_active_project_decision(project.id) is None
    assert session.exec(select(ProjectDecision)).all() == [updated]
    assert scheduled == []
    assert engine.feishu_bridge.cards == []
    assert engine.feishu_bridge.updates == []
    assert updated.card_message_id == "om-owner"


def test_cited_delegation_context_never_skips_a_correction(root_context):
    _, engine = root_context
    service = engine.service
    earlier = service.begin_project_history_round("proj-root", user_request="分别迁移甲、乙、丙。")
    current = service.begin_project_history_round("proj-root", user_request="丙暂停。")
    service.append_project_history_instruction(current.id, "继续。")
    latest = root_agent_module._owner_human_context(current, None)[:1]
    refs = (f"{current.id}:instruction:2", f"{current.id}:instruction:1",
            f"{earlier.id}:instruction:1")
    cited = root_agent_module._cited_delegation_context
    assert cited(service, "proj-root", latest, refs) == "- 用户原话：丙暂停。\n- 用户原话：分别迁移甲、乙、丙。"
    assert not cited(service, "proj-root", latest, refs[::2])
    assert not cited(service, "proj-root", [], refs[1:])
    assert not cited(service, "proj-root", [], ("foreign:instruction:1",))
    long = service.begin_project_history_round("proj-root", user_request="资料" * 700 + "不要执行。")
    assert not cited(service, "proj-root", [], (f"{long.id}:instruction:1", *refs))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,cite", [("proactive", False), ("proactive", True), ("native", True)])
async def test_owner_followup_reworks_linked_decision_on_a_new_latest_card(
    root_context, monkeypatch, mode, cite
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:turn-human",
        native_turn_id="turn-human",
        question="本轮汇报后的项目决定",
        options=[],
        decision="完成现有功能并跑通验收",
        rationale="用户要求把功能做完。",
        impact="在既定范围内继续。",
        reversible=True,
        confidence="high",
        answer_payload={
            "source": "report_review",
            "continue_execution": True,
            "human_context": [{
                "text": "先完成现有功能并跑通桌面端和移动端验收，导出功能暂停。",
                "origin": "human",
                "time": "2026-08-21T08:00:00",
                "source_ref": "human:finish-existing",
            }, {
                "text": "先梳理当前可用的浏览器工具。",
                "origin": "human",
                "time": "2026-08-21T07:58:00",
                "source_ref": "human:inspect-browser",
            }],
        },
        context_refs=["report:turn-human"],
        actor_model="gpt-owner-test",
        status="applied",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
        acceptance_criteria=["真实浏览器验收通过"],
    )
    parent = engine.service.update_project_decision(
        parent.id, status="applied", card_message_id="om-owner"
    )

    engine._agent_config = {"codex_multi_agent_mode": mode}
    refs = ()
    if cite:
        assignment = engine.service.begin_project_history_round(
            project.id, user_request="桌面端和移动端各自验收，合写一份报告。"
        )
        limit = engine.service.begin_project_history_round(project.id, user_request="导出暂缓。")
        engine.service.begin_project_history_round(
            project.id, user_request="Owner 决定：查看桌面端进展", request_origin="project_owner"
        )
        refs = (f"{assignment.id}:instruction:1", f"{limit.id}:instruction:1")
    decision = "改用可用的浏览器继续已交办的验收"

    async def needs_revision(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="decide",
            decision=decision,
            rationale="实现已经完成，但原浏览器工具不可用。",
            impact="只改变验收工具，不扩大项目范围。",
            authority_refs=refs,
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
            continue_execution=True,
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", needs_revision
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-owner-rework",
        title="本轮未完成",
        content="实现完成，但桌面端原定的浏览器工具不可用。",
        user_request="Owner 决定：完成现有功能并跑通验收",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    updated = engine.service.get_project_decision(parent.id)
    assert updated.execution_status == "active"
    assert updated.execution_rounds == 2
    assert updated.result_refs == ["report:turn-owner-rework"]
    assert session.exec(select(ProjectDecision)).all() == [updated]
    assert len(scheduled) == 1
    trigger = scheduled[0][0][4]
    assert f"当前决定：{decision}" in trigger
    if cite and mode == "proactive":
        assert trigger.count("用户原话：") == 2
        assert trigger.index("导出暂缓") < trigger.index("桌面端和移动端各自验收") < trigger.index(decision)
        assert "已撤回和未交办的事项不得执行" in trigger
        assert "查看桌面端进展" not in trigger
    else:
        assert "用户原话：" not in trigger
    assert "完成现有功能并跑通验收" not in trigger
    assert "先梳理当前可用的浏览器工具" not in trigger
    assert "真实浏览器验收通过" not in trigger
    assert "以最新用户指令为准" in trigger
    assert "仅在已有授权范围内执行当前决定" in trigger
    assert [item["source_ref"] for item in updated.answer_payload["human_context"]] == [
        "human:finish-existing",
        "human:inspect-browser",
    ]
    assert scheduled[0][1]["visible_request"] == f"Owner 决定：{decision}"
    assert scheduled[0][1]["request_origin"] == "project_owner"
    assert scheduled[0][1]["parent_decision_id"] == parent.id
    # No source projection, so publish the new outcome without editing an old card.
    assert len(engine.feishu_bridge.cards) == 1
    assert decision in str(engine.feishu_bridge.cards[0])
    assert engine.feishu_bridge.updates == []
    assert updated.card_message_id == "om-owner"


@pytest.mark.asyncio
async def test_newer_human_round_supersedes_an_older_owner_followup(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:before-human-pause",
        native_turn_id="turn-before-human-pause",
        question="本轮汇报后的项目决定",
        options=[],
        decision="继续验证下一个候选",
        rationale="旧结果仍有后续工作。",
        impact="继续当前实验。",
        reversible=True,
        confidence="high",
        answer_payload={
            "source": "report_review",
            "continue_execution": True,
            "human_context": [{
                "text": "继续迭代",
                "origin": "human",
                "time": "2026-08-23T14:20:00",
                "source_ref": "human:continue",
            }],
        },
        context_refs=["report:before-human-pause"],
        actor_model="gpt-owner-test",
        status="applied",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
    )
    stale_owner_round = engine.service.begin_project_history_round(
        project.id,
        user_request="Owner 决定：继续验证下一个候选",
        request_origin="project_owner",
        parent_decision_id=parent.id,
        started_at=parent.created_at + timedelta(seconds=1),
    )
    pause_round = engine.service.begin_project_history_round(
        project.id,
        user_request="等下",
        request_origin="human",
        started_at=parent.created_at + timedelta(seconds=2),
    )
    engine.service.finish_unreported_project_history_round(
        pause_round.id, status="completed"
    )

    async def stale_continue(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="decide",
            decision="继续跑下一轮80题",
            rationale="旧 Owner 要求继续。",
            impact="将继续实验。",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
            continue_execution=True,
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", stale_continue
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-stale-owner-after-pause",
        title="本轮结果",
        content="旧 Owner 续跑只复述了原流程。",
        user_request="Owner 决定：继续验证下一个候选",
        request_origin="project_owner",
        parent_decision_id=parent.id,
        history_round_id=stale_owner_round.id,
    )

    review = engine.service.get_project_owner_review_by_request_item_id(
        project.id, "report:turn-stale-owner-after-pause"
    )
    assert review is not None
    assert review.status == "superseded"
    assert engine.service.get_project_decision(parent.id).execution_status == (
        "superseded"
    )
    assert scheduled == []
    assert session.exec(select(ProjectDecision)).all() == [
        engine.service.get_project_decision(parent.id)
    ]
    event = session.exec(
        select(EventLog).where(
            EventLog.message
            == "Project Owner result superseded by newer human instruction"
        )
    ).one()
    assert event.meta["newer_human_round_id"] == pause_round.id


def test_owner_freshness_ignores_human_input_that_predates_reviewed_round(
    root_context,
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    base = datetime.now() - timedelta(seconds=10)
    earlier_round = engine.service.begin_project_history_round(
        project.id,
        user_request="Owner 决定：整理汇报",
        request_origin="project_owner",
        started_at=base,
    )
    earlier_round.user_instructions = [
        *earlier_round.user_instructions,
        {
            "text": "汇报时说详细一点",
            "origin": "human_steer",
            "time": (base + timedelta(seconds=1)).isoformat(),
        },
    ]
    session.add(earlier_round)
    session.commit()
    reviewed_round = engine.service.begin_project_history_round(
        project.id,
        user_request="Owner 决定：按用户要求重新汇报",
        request_origin="project_owner",
        started_at=base + timedelta(seconds=2),
    )

    assert root_agent_module._newer_external_human_round(
        engine.service,
        project.id,
        after=reviewed_round.started_at,
        current_round_id=reviewed_round.id,
    ) is None


@pytest.mark.asyncio
async def test_report_owner_no_action_is_audited_without_card_or_followup(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")

    async def no_action(
        _owner, _project, *, title, content, user_request="", native_turn_id=None
    ):
        return ProjectOwnerResult(
            outcome="no_action",
            decision="无需新的项目决定",
            rationale="这只是完成汇报。",
            impact="",
            reversible=True,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", no_action
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-report-no-decision",
        title="本轮结果",
        content="任务已完成，测试通过。",
    )

    assert session.exec(select(ProjectDecision)).first() is None
    review = session.exec(select(ProjectOwnerReview)).one()
    assert review.outcome == "no_action"
    assert review.card_message_id is None
    assert scheduled == []


@pytest.mark.asyncio
async def test_report_owner_advice_appends_latest_actionable_choice_card(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:advice-parent",
        native_turn_id="turn-advice-parent",
        question="完成已经获批的修复",
        options=[],
        decision="完成修复并汇报验证状态",
        rationale="用户已经要求修复。",
        impact="不自动执行明早的真实链路操作。",
        reversible=True,
        confidence="high",
        answer_payload={"continue_execution": True},
        context_refs=["human:repair"],
        actor_model="gpt-owner-test",
        status="applied",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
    )
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    report_message_id = await deliver_card(
        engine.service,
        bridge,
        dedupe_key="report-before-owner-advice",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("本轮结果", "修复已完成，但真实链路要等明早验证。"),
        project_id=project.id,
        projection_key="root-result:turn-report-advice:1",
    )
    review_job = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-report-advice",
        native_turn_id="turn-report-advice",
        title="本轮结果",
        content="修复已完成，但真实链路要等明早验证。",
        user_request="",
        report_card={
            "title": "本轮结果",
            "content": "修复已完成，但真实链路要等明早验证。",
            "message_id": report_message_id,
            "projection_key": "root-result:turn-report-advice:1",
        },
    )
    engine.service.mark_project_owner_review_running(review_job.id)
    monkeypatch.setattr(
        engine.service, "is_project_owner_review_current", lambda _review_id: True
    )

    async def advise(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="advise",
            decision="明早首轮运行后核对浏览器导航和新增职位数",
            rationale="修复尚未经过允许时段内的真实链路验证。",
            impact="只读核对，不自动发送简历。",
            reversible=False,
            confidence="medium",
            answers={},
            context_refs=("visible-report",),
            user_options=({
                "label": "明早核对",
                "description": "在允许时段核对真实链路，不自动发送简历。",
                "action": "execute",
            }, {
                "label": "暂不核对",
                "description": "保留目前修复结果，不启动后续验证。",
                "action": "record_only",
            }),
            model="gpt-owner-test",
            usage={"inputTokens": 60, "outputTokens": 20, "totalTokens": 80},
            duration_seconds=9.7,
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", advise
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-report-advice",
        title="本轮结果",
        content="修复已完成，但真实链路要等明早验证。",
        review_id=review_job.id,
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    assert len(bridge.cards) == 2
    assert len(bridge.updates) == 1
    card = bridge.cards[-1][2]
    assert card["header"]["title"]["content"] == "AI 建议"
    assert "明早首轮运行" in str(card)
    buttons = [
        node
        for node in card["body"]["elements"]
        if node.get("tag") == "button"
    ]
    assert [button["text"]["content"] for button in buttons] == ["明早核对", "暂不核对"]
    decisions = session.exec(select(ProjectDecision)).all()
    decision = next(row for row in decisions if row.id != parent.id)
    assert decision.decision_type == "advice"
    assert decision.status == "requires_user"
    review = session.exec(select(ProjectOwnerReview)).one()
    assert review.outcome == "advise"
    assert review.card_message_id is None
    assert decision.card_message_id != report_message_id
    assert "embedded_report" not in decision.answer_payload
    assert decision.answer_payload["source_report"] == {
        "title": "本轮结果", "content": "修复已完成，但真实链路要等明早验证。",
    }
    assert "human_context" in decision.answer_payload
    completed_parent = engine.service.get_project_decision(parent.id)
    assert completed_parent.execution_status == "completed"
    assert completed_parent.result_refs == ["report:turn-report-advice"]
    assert engine.service.get_active_project_decision(project.id) is None
    assert scheduled == []


@pytest.mark.asyncio
async def test_report_owner_requires_user_schedules_native_question_followup(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    parent = engine.service.create_project_decision(
        project.id,
        request_item_id="report:parent",
        native_turn_id="turn-parent",
        question="执行已经获批的发布准备",
        options=[],
        decision="完成网站发布准备",
        rationale="用户已经要求完成准备工作。",
        impact="只准备，不公开发布。",
        reversible=True,
        confidence="high",
        answer_payload={"continue_execution": True},
        context_refs=["human:prepare"],
        actor_model="gpt-owner-test",
        status="applied",
        decision_type="governance",
        execution_status="active",
        execution_rounds=1,
    )

    async def require_user(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="require_user",
            decision="是否将网站公开发布",
            rationale="公开发布属于用户授权范围。",
            impact="网站将可被公网访问。",
            reversible=False,
            confidence="high",
            answers={},
            context_refs=("visible-report",),
            user_options=({
                "label": "暂不发布",
                "description": "保持本地可用，不开放公网。",
                "action": "record_only",
            }, {
                "label": "公开发布",
                "description": "授权将网站开放到公网。",
                "action": "execute",
            }),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", require_user
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-report-requires-user",
        title="本轮结果",
        content="网站已经准备好，需要决定是否公开发布。",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    decisions = session.exec(select(ProjectDecision)).all()
    decision = next(row for row in decisions if row.id != parent.id)
    assert decision.status == "requires_user"
    assert decision.card_message_id is None
    assert decision.answer_payload["requires_user"] is True
    assert "embedded_report" not in decision.answer_payload
    assert [option["label"] for option in decision.options] == [
        "暂不发布",
        "公开发布",
    ]
    completed_parent = engine.service.get_project_decision(parent.id)
    assert completed_parent.execution_status == "completed"
    assert completed_parent.result_refs == ["report:turn-report-requires-user"]
    assert engine.service.get_active_project_decision(project.id) is None
    assert scheduled == []


@pytest.mark.asyncio
async def test_report_owner_uncertainty_renders_choices_without_extra_root_round(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    report_message_id = await deliver_card(
        engine.service,
        bridge,
        dedupe_key="report-before-owner-choice",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("本轮结果", "稳定性和视觉效果都可以继续优化。"),
        project_id=project.id,
        projection_key="root-result:turn-owner-choice:1",
    )
    review_job = engine.service.ensure_project_owner_review_job(
        project.id,
        request_item_id="report:turn-owner-choice",
        native_turn_id="turn-owner-choice",
        title="本轮结果",
        content="稳定性和视觉效果都可以继续优化。",
        user_request="",
        report_card={
            "title": "本轮结果",
            "content": "稳定性和视觉效果都可以继续优化。",
            "message_id": report_message_id,
            "projection_key": "root-result:turn-owner-choice:1",
        },
    )
    engine.service.mark_project_owner_review_running(review_job.id)
    monkeypatch.setattr(
        engine.service, "is_project_owner_review_current", lambda _review_id: True
    )

    async def require_choice(_owner, _project, **_kwargs):
        return ProjectOwnerResult(
            outcome="require_user",
            decision="下一步优先稳定性还是视觉效果？",
            rationale="两项都合理，需要用户偏好。",
            impact="只影响下一步顺序。",
            reversible=False,
            confidence="low",
            answers={},
            context_refs=("visible-report",),
            user_options=(
                {"label": "优先稳定性", "description": "先修复已知故障"},
                {"label": "优先视觉效果", "description": "先完善页面体验"},
            ),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(
        "mac_system.core.project_owner.ProjectOwner.review_report", require_choice
    )
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_root_turn",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._review_delivered_report(
        project,
        turn_id="turn-owner-choice",
        title="本轮结果",
        content="稳定性和视觉效果都可以继续优化。",
        review_id=review_job.id,
    )

    decision = session.exec(select(ProjectDecision)).one()
    assert decision.status == "requires_user"
    assert [item["label"] for item in decision.options] == [
        "优先稳定性",
        "优先视觉效果",
    ]
    assert scheduled == []
    assert len(bridge.cards) == 2
    assert len(bridge.updates) == 1
    buttons = [
        node
        for node in bridge.cards[-1][2]["body"]["elements"]
        if node.get("tag") == "button"
    ]
    assert [button["text"]["content"] for button in buttons] == [
        "优先稳定性",
        "优先视觉效果",
    ]


@pytest.mark.asyncio
async def test_disabled_owner_skips_report_review_queue(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine.service.set_project_owner_enabled(project.id, False)
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()

    class Bridge:
        async def _send_interactive(self, *_args, **_kwargs):
            return "om-owner-disabled"

    engine.feishu_bridge = Bridge()
    scheduled = []
    monkeypatch.setattr(
        root_agent_module,
        "schedule_project_owner_review",
        lambda *args, **kwargs: scheduled.append((args, kwargs)),
    )

    await engine._publish_final(
        project,
        TurnResult("thread-1", "turn-owner-disabled", "completed", "任务已经完成。", ()),
        visible_request="完成任务",
    )

    assert session.exec(select(ProjectOwnerReview)).all() == []
    assert scheduled == []


@pytest.mark.asyncio
async def test_interrupted_turn_does_not_publish_partial_commentary_as_final(
    root_context,
):
    session, engine = root_context
    project = session.get(Project, "proj-root")

    await engine._publish_final(
        project,
        TurnResult(
            thread_id="thread-1",
            turn_id="turn-interrupted",
            status="interrupted",
            final_message="我准备执行下一步。",
            events=(),
        ),
    )

    from mac_system.models import NotificationOutbox

    assert session.exec(select(NotificationOutbox)).all() == []


@pytest.mark.asyncio
async def test_event_projection_failure_does_not_abort_native_turn(
    root_context, monkeypatch
):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")

    def fail_projection(*_args, **_kwargs):
        from sqlalchemy.exc import OperationalError

        raise OperationalError("UPDATE root_agent_sessions", {}, Exception("locked"))

    monkeypatch.setattr(
        "mac_system.core.root_agent.RootSessionStore.append_event",
        fail_projection,
    )

    await engine._on_event(
        "proj-root",
        AgentEvent(
            "item/completed",
            "thread-1",
            "turn-1",
            {"item": {"type": "agentMessage", "id": "message-1", "text": "done"}},
        ),
    )

    assert list(session.exec(select(EventLog)).all()) == []


@pytest.mark.asyncio
async def test_failed_turn_releases_transport_and_resumes_same_thread(
    root_context, monkeypatch
):
    session, engine = root_context
    calls = []

    class FakeRoot(_FakeLeadBindings):
        attempts = 0

        def __init__(self, **kwargs):
            self.thread_id = None
            self.tools = {}
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self):
            self.thread_id = "durable-thread"
            calls.append(("create", self.thread_id))
            return self.thread_id

        async def resume_thread(self, thread_id):
            self.thread_id = thread_id
            calls.append(("resume", thread_id))
            return thread_id

        async def run_turn(self, text):
            type(self).attempts += 1
            calls.append(("turn", text))
            if type(self).attempts == 1:
                raise RuntimeError("provider transport failed")
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-2",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            calls.append(("close", self.thread_id))

    monkeypatch.setattr("mac_system.agents.codex_adapter.CodexAppServerThread", FakeRoot)

    with pytest.raises(RuntimeError, match="provider transport failed"):
        await engine.run("proj-root", "第一轮")

    session.expire_all()
    root = session.exec(select(RootAgentSession)).one()
    assert root.native_thread_id == "durable-thread"
    assert root.status == "idle"
    assert root.active_turn_id is None
    assert root.last_error == "provider transport failed"
    assert session.get(Project, "proj-root").execution_status == "idle"
    first_history = session.exec(select(ProjectHistoryRound)).one()
    assert first_history.report_status == "failed"
    assert "provider transport failed" in first_history.report_content
    assert root.active_history_round_id is None
    assert await engine.steer("proj-root", "不会发给已结束的进程") is False

    await engine.run("proj-root", "第二轮")

    assert ("resume", "durable-thread") in calls
    assert calls.count(("close", "durable-thread")) == 1
    session.refresh(first_history)
    assert first_history.report_status == "failed"
    assert len(session.exec(select(ProjectHistoryRound)).all()) == 2


@pytest.mark.asyncio
async def test_same_request_id_is_isolated_across_projects(root_context, tmp_path):
    session, engine = root_context
    session.add(Project(
        id="proj-second", name="Second", task_type="feature", description="Second",
        current_state="ACTIVE", execution_status="idle", workspace_path=str(tmp_path / "second"),
        context={"orchestration_mode": "root_agent"},
    ))
    session.commit()
    engine.store.ensure("proj-second", provider="kimi_code")
    request = UserInputRequest("item-1", [{
        "id": "pick", "question": "Pick?", "options": [{"label": "A"}, {"label": "B"}],
    }])
    tasks = {project: asyncio.create_task(engine._on_server_request(project, request))
             for project in ("proj-root", "proj-second")}
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            interactions = session.exec(select(QuestionInteraction)).all()
            if len(interactions) == 2:
                break
        assert len(interactions) == 2
        for project, choice in (("proj-second", "B"), ("proj-root", "A")):
            interaction = next(i for i in interactions if i.project_id == project)
            question, = engine.service.get_questions_for_interaction(interaction.id)
            await engine.service.submit_question_answer(question.id, choice, choice, False, "human")
            await engine.service.resolve_question_interaction(interaction.id)
            assert resolve_root_user_input(engine.service, interaction.id)
            assert await asyncio.wait_for(tasks[project], 1) == {"answers": {"pick": {"answers": [choice]}}}
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_native_request_user_input_waits_for_durable_feishu_answer(root_context):
    session, engine = root_context
    request_task = asyncio.create_task(
        engine._request_user_input(
            "proj-root",
            codex_request("item/tool/requestUserInput", {
                "itemId": "request-1",
                "questions": [
                    {
                        "id": "style",
                        "header": "界面风格",
                        "question": "你更喜欢哪种风格？",
                        "isOther": True,
                        "isSecret": False,
                        "options": [
                            {"label": "现代简洁", "description": "减少装饰"},
                            {"label": "未来科技", "description": "更强视觉效果"},
                        ],
                    }
                ],
            }),
        )
    )

    for _ in range(50):
        await asyncio.sleep(0.01)
        interaction = session.exec(select(QuestionInteraction)).first()
        if interaction is not None:
            break
    else:
        raise AssertionError("request_user_input was not persisted")

    root = session.exec(select(RootAgentSession)).one()
    assert interaction.executor_label == "Codex · gpt-6.2-sol"
    assert root.status == "waiting_user"
    assert session.get(Project, "proj-root").execution_status == "waiting_user"

    service = ProjectService(session)
    question = service.get_questions_for_interaction(interaction.id)[0]
    await service.submit_question_answer(
        question.id,
        "未来科技",
        "未来科技",
        False,
        "ou-user",
    )
    await service.resolve_question_interaction(interaction.id)

    assert resolve_root_user_input(service, interaction.id) is True
    session.refresh(root)
    assert root.status == "running"
    response = await asyncio.wait_for(request_task, timeout=1)
    assert response == {"answers": {"style": {"answers": ["未来科技"]}}}
    assert interaction.request_item_id == "request-1"
    assert interaction.approval_id is None
    assert session.exec(select(Approval)).first() is None


@pytest.mark.asyncio
async def test_native_nonblocking_question_auto_resolves(root_context):
    session, engine = root_context
    response = await engine._request_user_input(
        "proj-root",
        codex_request("item/tool/requestUserInput", {
            "itemId": "request-auto",
            "autoResolutionMs": 10,
            "questions": [
                {
                    "id": "accent",
                    "header": "强调色",
                    "question": "偏好哪个强调色？",
                    "isOther": False,
                    "isSecret": False,
                    "options": [
                        {"label": "蓝色", "description": "冷色"},
                        {"label": "橙色", "description": "暖色"},
                    ],
                }
            ],
        }),
    )

    assert response == {"answers": {}}
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.status == "answered"
    assert interaction.resolution_source == "auto_resolution"
    assert session.get(Project, "proj-root").execution_status == "running"
    assert session.exec(select(RootAgentSession)).one().status == "running"


@pytest.mark.asyncio
async def test_project_owner_answers_native_question_and_publishes_decision_card(
    root_context, monkeypatch
):
    session, engine = root_context
    from unittest.mock import Mock
    reminder = Mock()
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", reminder)

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    await deliver_card(
        engine.service,
        bridge,
        dedupe_key="public-result-before-owner",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("上一轮结果", "现有界面采用蓝色简洁风格。"),
        project_id=project.id,
    )

    async def decide(_project, _questions):
        return ProjectOwnerResult(
            outcome="decide",
            decision="继续沿用蓝色简洁风格",
            rationale="上一轮结果已经明确采用该风格，延续它不会改变用户目标。",
            impact="保持界面一致性。",
            reversible=True,
            confidence="high",
            answers={"style": "现代简洁"},
            context_refs=("notification-public",),
            authority_refs=("policy-style",),
            answer_source_refs={"style": ("policy-style",)},
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", decide)
    response = await engine._request_user_input(
        project.id,
        codex_request("item/tool/requestUserInput", {
            "itemId": "request-owner-style",
            "questions": [{
                "id": "style",
                "header": "界面风格",
                "question": "继续用哪种风格？",
                "isOther": False,
                "isSecret": False,
                "options": [
                    {"label": "现代简洁", "description": "延续现有设计"},
                    {"label": "未来科技", "description": "整体重做"},
                ],
            }],
        }),
    )

    assert response == {"answers": {"style": {"answers": ["现代简洁"]}}}
    reminder.assert_not_called()
    decision = session.exec(select(ProjectDecision)).one()
    assert decision.status == "applied"
    assert decision.card_message_id == "om-3"
    assert decision.answer_payload == response
    assert decision.authority_refs == ["policy-style"]
    answer = session.exec(select(QuestionAnswer)).one()
    assert answer.source_refs == ["policy-style"]
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.card_message_id == "om-2"
    assert interaction.requested_to == "user"
    assert interaction.escalated_to_user is True
    assert interaction.resolution_source == "project_owner"
    original_question = str(bridge.cards[1][2])
    assert "需要确认 1 个问题" in original_question
    assert "继续用哪种风格" in original_question
    rendered = str(bridge.cards[-1][2])
    assert "AI 决策记录" in rendered
    assert "继续沿用蓝色简洁风格" in rendered
    assert "调整决定" in rendered
    assert bridge.deleted == ["om-2"]
    assert bridge.updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("approval_kind", "expected_choice", "expected_decision"),
    [
        ("commandExecution", "允许本次", "accept"),
        ("commandExecution", "拒绝并继续", "decline"),
        ("fileChange", "允许本次", "accept"),
        ("permissions", "本会话允许", None),
        ("mcp", "允许本次", "accept"),
        ("mcp", "拒绝本次", "decline"),
        ("mcp", "取消本次请求", "cancel"),
    ],
)
async def test_project_owner_can_resolve_native_approvals(
    root_context, monkeypatch, approval_kind, expected_choice, expected_decision,
):
    session, engine = root_context
    engine.store.set_native_thread("proj-root", "thread-1")
    engine.store.set_turn("proj-root", turn_id="turn-1", status="running")

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    owner_started = asyncio.Event()
    owner_continue = asyncio.Event()
    requested = {"fileSystem": {"write": ["/workspace/.git"]}, "network": {"enabled": True}}
    params = {
        "threadId": "thread-1", "turnId": "turn-1", "itemId": "exec-git-add",
        "command": "git add -A", "cwd": project.workspace_path,
        "reason": "需要写入受保护的 .git/index",
        "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"],
    }
    expected_response = {"decision": expected_decision}
    if approval_kind == "fileChange":
        params = {
            "threadId": "child-thread", "turnId": "child-turn", "itemId": "patch-1",
            "reason": None, "grantRoot": None,
        }
        engine.store.append_event(project.id, root_agent_module._durable_native_event(AgentEvent(
            kind="item/started", thread_id="child-thread", turn_id="child-turn",
            payload={"item": {
                "id": "patch-1", "type": "fileChange", "status": "inProgress",
                "changes": [{"path": "/private/tmp/dh-source-manifest.patch",
                             "kind": {"type": "add"}, "diff": "PRIVATE_SOURCE_CONTENT"}],
            }},
        )))
    elif approval_kind == "permissions":
        params["permissions"] = requested
        expected_response = {"permissions": requested, "scope": "session"}
    elif approval_kind == "mcp":
        params = {
            "threadId": "thread-1", "turnId": "turn-1", "serverName": "browser",
            "mode": "form", "message": "Allow browser to open a page?",
            "requestedSchema": {"type": "object", "properties": {}},
            "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_name": "new_page",
                      "tool_params": {"url": "https://example.com"}},
        }
        expected_response = {
            "action": expected_decision,
            "content": {} if expected_decision == "accept" else None,
            "_meta": None,
        }
    else:
        params["additionalPermissions"] = requested
        params["networkApprovalContext"] = {"host": "packages.example.test", "protocol": "https"}
    engine.feishu_bridge = RecordingBridge()

    async def decide(_project, questions):
        reason = questions[0]["reason"]
        if approval_kind == "fileChange":
            assert "新增：/private/tmp/dh-source-manifest.patch" in reason
            assert "PRIVATE_SOURCE_CONTENT" not in str(questions)
        elif approval_kind == "mcp":
            assert "https://example.com" in reason
            assert "new_page" in reason
            assert questions[0]["question"] == params["message"]
        else:
            assert "/workspace/.git" in reason
            assert '"network": {"enabled": true}' in reason
            if approval_kind == "commandExecution":
                assert "git add -A" in questions[0]["question"]
                assert "packages.example.test" in reason
        assert reason in str(engine.feishu_bridge.cards[0][2]).replace("\\n", "\n")
        owner_started.set()
        await owner_continue.wait()
        return ProjectOwnerResult(
            outcome="decide",
            decision=expected_choice,
            rationale="先核实申请需要的权限范围。" if expected_decision == "decline"
            else "这是当前任务内可撤销的常规操作。",
            impact="当前 Turn 可以继续处理用户任务。",
            reversible=True,
            confidence="high",
            answers={"approval_decision": expected_choice},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", decide)
    request_task = asyncio.create_task(
        engine._request_native_approval(
            project.id,
            codex_request("mcpServer/elicitation/request" if approval_kind == "mcp"
            else f"item/{approval_kind}/requestApproval",
            params),
        )
    )
    await asyncio.wait_for(owner_started.wait(), timeout=1)
    session.expire_all()
    assert session.get(Project, project.id).execution_status == "owner_reviewing"
    assert session.exec(select(RootAgentSession)).one().status == "owner_reviewing"
    assert session.exec(select(RootAgentSession)).one().active_turn_id == "turn-1"
    reviewing = session.exec(select(QuestionInteraction)).one()
    assert reviewing.requested_to == "project_owner"
    assert reviewing.escalated_to_user is False
    first_card = engine.feishu_bridge.cards[0][2]
    assert first_card["header"]["title"]["content"] == "Owner 审阅中"
    assert "提交答案" not in str(first_card)
    owner_continue.set()
    response = await asyncio.wait_for(request_task, timeout=1)

    assert response == expected_response
    # A native child approval must leave the caller's MCP binding intact.
    assert session.exec(select(RootAgentSession)).one().active_turn_id == "turn-1"
    decision = session.exec(select(ProjectDecision)).one()
    assert decision.answer_payload == response
    assert decision.status == "applied"
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.stage == "native_approval"
    assert interaction.resolution_source == "project_owner"
    assert interaction.escalated_to_user is False
    assert session.get(Project, project.id).execution_status == "running"
    assert len(engine.feishu_bridge.cards) == 2
    owner_decision = str(engine.feishu_bridge.cards[-1][2])
    assert "Project Owner" in owner_decision
    assert expected_choice in owner_decision
    assert engine.feishu_bridge.deleted == [interaction.card_message_id]
    assert engine.feishu_bridge.updates == []
    assert decision.card_message_id != interaction.card_message_id


@pytest.mark.asyncio
async def test_native_approval_resumes_after_outbox_sends_initially_failed_card(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    monkeypatch.setattr(
        root_agent_module, "_NATIVE_INTERACTION_CARD_RETRY_SECONDS", 0.01
    )
    first_send_failed = asyncio.Event()

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append(card)
            if len(self.cards) == 1:
                first_send_failed.set()
                raise httpx.ConnectError("temporary network outage")
            return f"om-{len(self.cards)}"

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    engine.feishu_bridge = RecordingBridge()
    owner_calls = []

    async def decide(_project, _questions):
        owner_calls.append(True)
        return ProjectOwnerResult(
            outcome="decide",
            decision="允许只读检查",
            rationale="只读取当前进程状态。",
            impact="Codex 可以继续当前检查。",
            reversible=True,
            confidence="high",
            answers={"approval_decision": "允许本次"},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", decide)
    request_task = asyncio.create_task(
        engine._request_native_approval(
            project.id,
            codex_request("item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "exec-retried-card",
                "command": "ps aux",
                "cwd": project.workspace_path,
                "availableDecisions": ["accept", "cancel"],
            }),
        )
    )
    await asyncio.wait_for(first_send_failed.wait(), timeout=1)
    assert owner_calls == []
    notification = session.exec(
        select(NotificationOutbox).where(NotificationOutbox.intent_type == "question")
    ).one()
    assert notification.status == "failed"
    await asyncio.sleep(0.04)
    assert notification.attempt_count == 1 and not request_task.done()
    engine.service.finish_notification(
        notification.id, provider_message_id="om-outbox-retry"
    )

    assert await asyncio.wait_for(request_task, timeout=2) == {
        "decision": "accept"
    }
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.card_message_id == "om-outbox-retry"
    assert interaction.resolution_source == "project_owner"
    assert owner_calls == [True]
    assert len([card for card in engine.feishu_bridge.cards if card["header"]["title"]["content"] == "Owner 审阅中"]) == 1


@pytest.mark.asyncio
async def test_native_approval_stops_if_outbox_marks_card_delivery_terminal(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    monkeypatch.setattr(
        root_agent_module, "_NATIVE_INTERACTION_CARD_RETRY_SECONDS", 0.01
    )
    first_send_failed = asyncio.Event()

    class BrokenBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            first_send_failed.set()
            raise httpx.ConnectError("temporary network outage")

    engine.feishu_bridge = BrokenBridge()
    request_task = asyncio.create_task(
        engine._request_native_approval(
            project.id,
            codex_request("item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "exec-terminal-card",
                "command": "ps aux",
                "cwd": project.workspace_path,
                "availableDecisions": ["accept", "cancel"],
            }),
        )
    )
    await asyncio.wait_for(first_send_failed.wait(), timeout=1)
    notification = session.exec(
        select(NotificationOutbox).where(NotificationOutbox.intent_type == "question")
    ).one()
    engine.service.finish_notification(
        notification.id, error="provider rejected card", retryable=False
    )
    with pytest.raises(RuntimeError, match="permanently failed"):
        await asyncio.wait_for(request_task, timeout=2)
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.status == "expired"
    assert interaction.resolution_source == "card_delivery_interrupted"


@pytest.mark.asyncio
async def test_native_approval_becomes_user_task_only_after_owner_defers(
    root_context, monkeypatch
):
    session, engine = root_context
    from unittest.mock import Mock
    reminder = Mock()
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", reminder)
    card_updated = asyncio.Event()

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))
            card_updated.set()

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()

    async def defer(_project, _questions):
        return ProjectOwnerResult(
            outcome="defer",
            decision="需要你确认是否允许定时外发项目日报",
            rationale="当前任务只覆盖本地整理，缺少外发授权。",
            impact="启用后第三方将定期收到项目日报。",
            reversible=False,
            confidence="low",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", defer)
    request_task = asyncio.create_task(
        engine._request_native_approval(
            project.id,
            codex_request("item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "exec-owner-defer",
                "command": "python enable_daily_report_delivery.py",
                "cwd": project.workspace_path,
                "reason": "启用项目日报的定时外发",
                "availableDecisions": ["accept", "cancel"],
            }),
        )
    )
    await asyncio.wait_for(card_updated.wait(), timeout=1)

    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.requested_to == "user"
    assert interaction.escalated_to_user is True
    reminder.assert_called_once_with(
        engine.service, event_key=f"interaction:{interaction.id}",
        project_id=project.id, interaction_id=interaction.id,
    )
    assert engine.feishu_bridge.cards[0][2]["header"]["title"]["content"] == (
        "Owner 审阅中"
    )
    user_card = engine.feishu_bridge.updates[-1][1]
    assert user_card["header"]["title"]["content"] == "需要确认 1 个问题"
    assert "需要你确认是否允许定时外发项目日报" in str(user_card)
    assert "提交答案" in str(user_card)

    claim = "user:test"
    assert engine.service.claim_question_interaction(
        interaction.id, resolution_source=claim
    )
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    await engine.service.submit_question_answer(
        question.id,
        "允许本次",
        "允许本次",
        False,
        "test-user",
        answer_source="user",
        commit=False,
    )
    assert engine.service.complete_question_interaction_claim(
        interaction.id,
        claimed_by=claim,
        resolution_source="user",
        commit=False,
    )
    session.commit()
    assert resolve_root_user_input(engine.service, interaction.id)
    assert await asyncio.wait_for(request_task, timeout=1) == {"decision": "accept"}


@pytest.mark.asyncio
async def test_project_owner_can_apply_native_execpolicy_amendment(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    amendment = {
        "acceptWithExecpolicyAmendment": {
            "execpolicy_amendment": ["python", "-m", "pytest"],
        }
    }

    async def decide(_project, questions):
        prefix = '["python", "-m", "pytest"]'
        assert prefix in questions[0]["reason"]
        assert any(
            prefix in element.get("content", "")
            for element in engine.feishu_bridge.cards[0][2]["body"]["elements"]
        )
        assert any(
            option["label"] == "允许规则：python -m pytest"
            for option in questions[0]["options"]
        )
        return ProjectOwnerResult(
            outcome="decide",
            decision="本会话允许项目内同类测试命令",
            rationale="这是当前任务中会重复执行的低风险验证命令。",
            impact="后续匹配命令无需重复审批。",
            reversible=True,
            confidence="high",
            answers={"approval_decision": "允许规则：python -m pytest"},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", decide)
    response = await engine._request_native_approval(
        project.id,
        codex_request("item/commandExecution/requestApproval",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "exec-tests",
            "command": "python -m pytest -q",
            "cwd": project.workspace_path,
            "reason": "运行项目回归测试",
            "availableDecisions": ["accept", amendment, "cancel"],
        }),
    )

    assert response == {"decision": amendment}
    decision = session.exec(select(ProjectDecision)).one()
    assert decision.answer_payload == response
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.resolution_source == "project_owner"
    assert "本会话允许项目内同类测试命令" in str(
        engine.feishu_bridge.cards[-1][2]
    )


@pytest.mark.asyncio
async def test_resolved_approval_starts_new_progress_card_below_decision(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []
            self.deleted = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

        async def delete_message(self, message_id):
            self.deleted.append(message_id)

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()
    engine._progress_min_delivery_interval = 0
    state = _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=100.0,
        last_event_at=datetime.now().astimezone(),
        label="正在检查项目",
    )
    _start_progress_big_step(state, "检查现有实现")
    engine._progress[project.id] = state
    await engine._publish_progress_snapshot(project.id, event_identity="initial")
    original_key = root_agent_module._progress_projection_key(project.id, state)

    async def decide(_project, _questions):
        return ProjectOwnerResult(
            outcome="decide",
            decision="本会话允许同类测试命令",
            rationale="当前持续任务会重复运行同类低风险检查。",
            impact="后续匹配命令不再重复询问。",
            reversible=True,
            confidence="high",
            answers={"approval_decision": "允许规则：python -m pytest"},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", decide)
    amendment = {
        "acceptWithExecpolicyAmendment": {
            "execpolicy_amendment": ["python", "-m", "pytest"],
        }
    }
    response = await engine._request_native_approval(
        project.id,
        codex_request("item/commandExecution/requestApproval",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "exec-tests-timeline",
            "command": "python -m pytest -q",
            "cwd": project.workspace_path,
            "reason": "运行回归测试",
            "availableDecisions": ["accept", amendment, "cancel"],
        }),
    )

    assert response == {"decision": amendment}
    assert state.projection_segment == 1
    assert state.projection_suspended is False
    assert engine.service.get_card_projection(original_key).lifecycle_status == (
        "archived_for_interaction"
    )
    owner_decision = str(engine.feishu_bridge.cards[-1][2])
    assert "AI 决策记录" in owner_decision
    assert "本会话允许同类测试命令" in owner_decision
    assert engine.feishu_bridge.deleted == ["om-2"]
    progress_title = f"[{engine._project_display_name(project)}] 项目进展"
    assert [str(card[2]["header"]["title"]["content"]) for card in engine.feishu_bridge.cards] == [
        progress_title,
        "Owner 审阅中",
        "AI 决策记录",
    ]

    await engine._project_native_activity(
        project.id,
        AgentEvent(
            "item/started",
            "thread-1",
            "turn-1",
            {
                "item": {
                    "type": "commandExecution",
                    "id": "exec-after-approval",
                    "status": "inProgress",
                    "cwd": project.workspace_path,
                    "command": "python -m pytest -q",
                }
            },
        ),
    )
    await engine._flush_progress_snapshots(project.id)

    assert [str(card[2]["header"]["title"]["content"]) for card in engine.feishu_bridge.cards] == [
        progress_title,
        "Owner 审阅中",
        "AI 决策记录",
        progress_title,
    ]
    assert engine.feishu_bridge.updates == []


@pytest.mark.asyncio
async def test_project_owner_defer_preserves_native_user_question(
    root_context, monkeypatch
):
    session, engine = root_context
    from unittest.mock import Mock
    reminder = Mock()
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", reminder)

    class RecordingBridge:
        def __init__(self):
            self.cards = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return f"om-{len(self.cards)}"

        async def update_card(self, _message_id, _card):
            return None

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    bridge = RecordingBridge()
    engine.feishu_bridge = bridge
    await deliver_card(
        engine.service,
        bridge,
        dedupe_key="public-result-before-owner-defer",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        card=build_content_card("上一轮结果", "项目已经准备完成。"),
        project_id=project.id,
    )

    async def defer(_project, _questions):
        return ProjectOwnerResult(
            outcome="defer",
            decision="需要用户选择发布位置",
            rationale="这是外部发布授权。",
            impact="会让项目公开可访问。",
            reversible=False,
            confidence="high",
            answers={},
            context_refs=(),
            model="gpt-owner-test",
        )

    monkeypatch.setattr(engine, "_project_owner_decide", defer)
    response = await engine._request_user_input(
        project.id,
        codex_request("item/tool/requestUserInput", {
            "itemId": "request-owner-defer",
            "autoResolutionMs": 10,
            "questions": [{
                "id": "publish",
                "header": "发布位置",
                "question": "要发布到公网吗？",
                "isOther": False,
                "isSecret": False,
                "options": [
                    {"label": "仅本机", "description": "不公开"},
                    {"label": "公网", "description": "公开访问"},
                ],
            }],
        }),
    )

    assert response == {"answers": {}}
    reminder.assert_called_once()
    assert session.exec(select(ProjectDecision)).all() == []
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.requested_to == "user"
    assert interaction.escalated_to_user is True


@pytest.mark.asyncio
async def test_project_owner_card_is_marked_failed_when_native_answer_cannot_persist(
    root_context, monkeypatch
):
    session, engine = root_context

    class RecordingBridge:
        def __init__(self):
            self.cards = []
            self.updates = []

        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            self.cards.append((recipient, receive_id_type, card))
            return "om-decision"

        async def update_card(self, message_id, card):
            self.updates.append((message_id, card))

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = RecordingBridge()

    interaction = await engine.service.create_question_interaction(
        project.id,
        None,
        1,
        "ACTIVE",
        "root_agent",
        "conversation",
        "root:request-owner-failed-apply",
        [{
            "question_id": "style",
            "question": "继续使用哪种风格？",
            "options": [{"key": "现代简洁", "label": "现代简洁"}],
            "sensitivity": "internal",
        }],
        request_item_id="request-owner-failed-apply",
    )
    interaction.card_message_id = "om-question"
    session.add(interaction)
    session.commit()

    async def fail_answer(*_args, **_kwargs):
        raise RuntimeError("persistence unavailable")

    monkeypatch.setattr(
        engine.service, "submit_question_answer", fail_answer
    )
    response = await engine._apply_project_owner_decision(
        project,
        "request-owner-failed-apply",
        [{
            "question_id": "style",
            "question": "继续使用哪种风格？",
            "options": [{"label": "现代简洁"}],
            "sensitivity": "internal",
        }],
        ProjectOwnerResult(
            outcome="decide",
            decision="继续沿用现代简洁风格",
            rationale="现有结果已经采用该风格。",
            impact="保持一致。",
            reversible=True,
            confidence="high",
            answers={"style": "现代简洁"},
            context_refs=("visible-result",),
            model="gpt-owner-test",
        ),
        interaction,
    )

    assert response is None
    decision = session.exec(select(ProjectDecision)).one()
    assert decision.status == "application_failed"
    assert session.get(QuestionInteraction, interaction.id).status == "pending"
    failed_card = engine.feishu_bridge.cards[-1][2]
    assert failed_card["header"]["template"] == "red"
    assert "已改为询问你" in str(failed_card)


@pytest.mark.asyncio
async def test_native_question_resumes_after_outbox_sends_initially_failed_card(
    root_context, monkeypatch
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    monkeypatch.setattr(
        root_agent_module, "_NATIVE_INTERACTION_CARD_RETRY_SECONDS", 0.01
    )
    first_send_failed = asyncio.Event()

    class BrokenOnceBridge:
        def __init__(self):
            self.sends = 0

        async def _send_interactive(self, *_args, **_kwargs):
            self.sends += 1
            first_send_failed.set()
            raise httpx.ConnectError("temporary network outage")

    engine.feishu_bridge = BrokenOnceBridge()
    request_task = asyncio.create_task(
        engine._request_user_input(
            project.id,
            codex_request("item/tool/requestUserInput", {
                "itemId": "question-retried-card",
                "questions": [{
                    "id": "color",
                    "question": "选择颜色",
                    "isSecret": True,
                    "options": [{"label": "blue", "description": "蓝色"}],
                }],
            }),
        )
    )
    await asyncio.wait_for(first_send_failed.wait(), timeout=1)
    notification = session.exec(
        select(NotificationOutbox).where(NotificationOutbox.intent_type == "question")
    ).one()
    assert notification.status == "failed"
    engine.service.finish_notification(
        notification.id, provider_message_id="om-question-retry"
    )
    for _ in range(100):
        await asyncio.sleep(0.01)
        interaction = session.exec(select(QuestionInteraction)).one()
        if interaction.card_message_id:
            break
    else:
        raise AssertionError("retried native question card did not resume")
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    await engine.service.submit_question_answer(
        question.id, "blue", "blue", False, "ou-user"
    )
    await engine.service.resolve_question_interaction(interaction.id)
    assert resolve_root_user_input(engine.service, interaction.id)
    assert await asyncio.wait_for(request_task, timeout=1) == {
        "answers": {"color": {"answers": ["blue"]}}
    }
    assert engine.feishu_bridge.sends == 1


@pytest.mark.asyncio
async def test_terminal_question_card_delivery_failure_does_not_hang_codex(
    root_context,
):
    session, engine = root_context

    class BrokenBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            raise RuntimeError("card transport unavailable")

    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.add(project)
    session.commit()
    engine.feishu_bridge = BrokenBridge()

    with pytest.raises(RuntimeError, match="card transport unavailable"):
        await engine._request_user_input(
            "proj-root",
            codex_request("item/tool/requestUserInput", {
                "itemId": "request-card-failed",
                "questions": [
                    {
                        "id": "color",
                        "header": "颜色",
                        "question": "选择颜色",
                        "isOther": False,
                        "isSecret": False,
                        "options": [
                            {"label": "blue", "description": "蓝色"},
                            {"label": "green", "description": "绿色"},
                        ],
                    }
                ],
            }),
        )
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.status == "expired"
    assert interaction.resolution_source == "card_delivery_interrupted"
    assert session.exec(select(QuestionAnswer)).all() == []
    assert resolve_root_user_input(ProjectService(session), interaction.id) is False


def test_extension_tool_list_does_not_reimplement_codex_multi_agent(root_context):
    _, engine = root_context
    project = engine.service.require_project("proj-root")
    names = [tool.name for tool in engine._extension_tools(project)]
    assert names == [
        "read_project_contract",
        "list_external_agents",
        "run_external_agent",
        "run_external_agents",
        "list_open_work_items",
        "settle_work_item",
        "propose_demand",
    ]
    assert not ({"spawn_agent", "send_message", "wait", "reviewer"} & set(names))


@pytest.mark.asyncio
async def test_external_tool_exposes_live_provider_evidence_without_routing_rules(
    root_context,
):
    _, engine = root_context
    project = engine.service.require_project("proj-root")
    tools = {tool.name: tool for tool in engine._extension_tools(project)}
    catalog = tools["list_external_agents"]
    run = tools["run_external_agent"]
    run_parallel = tools["run_external_agents"]
    evidence = await catalog.handler(
        {}, ToolContext("thread-1", "turn-1", "call-list", catalog.name)
    )

    assert evidence["providers"][0]["id"] == "FakeRuntime"
    assert "no recent execution samples" in evidence["selection_guidance"]
    assert "inspect the returned evidence" in evidence["selection_guidance"]
    assert "blocker shared by every agent" in evidence["selection_guidance"]
    assert "minimal sufficient task package" in evidence["selection_guidance"]
    assert "Do not try every provider" in evidence["selection_guidance"]
    assert "selection_reason" in run.input_schema["required"]
    assert "timeout_seconds" in run.input_schema["required"]
    assert "enum" not in run.input_schema["properties"]["provider"]
    reason_description = run.input_schema["properties"]["selection_reason"][
        "description"
    ]
    assert "same language as the user's request" in reason_description
    assert "avoid internal routing or protocol jargon" in reason_description
    assert (
        run.input_schema["properties"]["timeout_seconds"]["maximum"]
        == 86400
    )
    assert run_parallel.input_schema["properties"]["agents"]["minItems"] == 2
    assert run_parallel.input_schema["properties"]["agents"]["maxItems"] == 4


def test_provider_guidance_reports_only_aggregate_process_metrics():
    guidance = _provider_selection_guidance(
        {
            "codex": {
                "description": "Independent execution.",
                "mode": "headless_cli",
            }
        },
        {
            "codex": {
                "sample_count": 4,
                "completed_count": 3,
                "average_duration_seconds": 12.5,
                "average_tool_calls": 2.5,
                "average_cost_usd": 0.08,
            }
        },
    )

    assert "recent task completion 3/4" in guidance
    assert "average duration 12.5s" in guidance
    assert "average tool calls 2.5" in guidance
    assert "average reported cost $0.08" in guidance
    assert "headless_cli" in guidance


def test_codex_roles_are_operator_config_and_use_official_fields_only(tmp_path):
    overrides = _codex_role_overrides(
        {
            "codex_agent_roles": {
                "analyst": {
                    "enabled": True,
                    "description": "Analyze only.",
                    "nickname_candidates": ["Ada"],
                    "custom_pipeline": "forbidden",
                },
                "disabled": {
                    "enabled": False,
                    "description": "Do not expose.",
                },
            }
        },
        tmp_path,
    )

    assert overrides == {
        "agents.analyst": {
            "description": "Analyze only.",
            "nickname_candidates": ["Ada"],
        }
    }


def test_codex_role_files_resolve_from_operator_config_directory(tmp_path, monkeypatch):
    project = tmp_path / "bound-project"
    project.mkdir()
    monkeypatch.chdir(project)
    config_directory = tmp_path / "mac"
    absolute_role = tmp_path / "shared" / "other.toml"

    overrides = _codex_role_overrides(
        {"codex_agent_roles": {
            "git": {"config_file": "agent_roles/git.toml"},
            "other": {"config_file": str(absolute_role)},
        }},
        config_directory,
    )

    assert overrides == {
        "agents.git": {"config_file": str(config_directory / "agent_roles/git.toml")},
        "agents.other": {"config_file": str(absolute_role)},
    }


def test_codex_lead_exposes_configured_roles_in_native_spawn_tool(root_context, tmp_path):
    _, engine = root_context
    context = ProjectLeadRuntimeContext(cwd=tmp_path, tools=())
    engine._agent_config = {"codex_agent_roles": {"git": {"description": "Git delivery"}}}
    runtime = engine.lead_runtime_registry.create("codex", context)

    assert runtime.thread_config["features.multi_agent_v2"] == {
        "enabled": True,
        "hide_spawn_agent_metadata": False,
    }
    assert runtime.thread_config["agents.git"]["description"] == "Git delivery"

    engine._agent_config = {"codex_agent_roles": {"git": {"enabled": False}}}
    runtime = engine.lead_runtime_registry.create("codex", context)
    assert runtime.thread_config["features.multi_agent_v2"] is True
    assert "agents.git" not in runtime.thread_config


@pytest.mark.asyncio
async def test_multi_mode_resumes_same_thread_only_on_effective_change(root_context, monkeypatch):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    original = dict(project.context)
    engine._agent_config = {"codex_multi_agent_mode": "proactive"}
    engine.store.set_native_thread(project.id, "persisted")
    resumed, closed = [], []

    async def resume(runtime, thread_id):
        resumed.append(thread_id)
        runtime.thread_id = thread_id
        return thread_id

    async def close(runtime):
        closed.append(runtime)

    codex = CodexAppServerThread
    monkeypatch.setattr(codex, "resume_thread", resume)
    monkeypatch.setattr(codex, "close", close)
    first = await engine._root_thread(project)
    assert (first.thread_config["features.multi_agent_v2"]["multi_agent_mode_hint_text"]
            == _DELEGATION_GUIDANCE)
    assert first.thread_config["features.multi_agent_v2"]["disable_native_tools"] is True
    assert "model_auto_compact_token_limit" not in first.thread_config
    assert "model_auto_compact_token_limit_scope" not in first.thread_config
    legacy = {"list_external_agents", "run_external_agent", "run_external_agents"}
    for name in legacy:
        with pytest.raises(ValueError, match="MAC MCP"):
            first.tools[name].handler({}, None)
    assert await engine.multi_agent_mode(project.id, "native") == ("native", False)
    assert not closed
    native = await engine._root_thread(project)
    assert native.thread_config["features.multi_agent_v2"] is True
    assert native.thread_config["model_auto_compact_token_limit"] == 80_000
    assert "model_auto_compact_token_limit_scope" not in native.thread_config
    monkeypatch.setattr(engine, "_list_external_agents", lambda *_: "available")
    assert native.tools["list_external_agents"].handler({}, None) == "available"
    assert await engine.multi_agent_mode(project.id, "native") == ("native", False)
    assert await engine._root_thread(project) is native
    assert await engine.multi_agent_mode(project.id, "proactive") == ("proactive", False)
    restored = await engine._root_thread(project)
    assert {"list_agents", "delegate_tasks"} <= first.tools.keys() == restored.tools.keys()
    assert native.tools.keys() == first.tools.keys() - {"list_agents", "delegate_tasks"}
    assert restored.thread_config == first.thread_config
    for name in legacy:
        with pytest.raises(ValueError, match="MAC MCP"):
            restored.tools[name].handler({}, None)
    assert await engine.multi_agent_mode(project.id, "default") == ("proactive", True)
    assert await engine._root_thread(project) is restored
    assert closed == [first, native]
    assert resumed == ["persisted"] * 3
    assert engine.store.ensure(project.id).native_thread_id == "persisted"
    assert project.context == original


@pytest.mark.asyncio
async def test_claude_multi_mode_switch_and_native_resume(root_context, monkeypatch):
    from unittest.mock import AsyncMock

    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine._agent_config = {"codex_multi_agent_mode": "proactive"}
    options = []

    def client(config):
        options.append(config)
        return AsyncMock(_transport=None)

    monkeypatch.setattr("mac_system.agents.claude_runtime.ClaudeSDKClient", client)
    monkeypatch.setattr(ClaudeCodeThread, "_read_messages", AsyncMock())
    await engine.multi_agent_mode(project.id, "native")
    await engine.set_lead_provider(project.id, "claude_code")
    engine.store.set_native_thread(project.id, "claude-thread")
    preset = {"type": "preset", "preset": "claude_code"}
    await engine._root_thread(project)
    assert options[-1].system_prompt == preset
    assert await engine.multi_agent_mode(project.id, "default") == ("proactive", True)
    active = await engine._root_thread(project)
    assert {"list_agents", "delegate_tasks"} <= active.tools.keys()
    hint = options[-1].system_prompt["append"]
    assert hint == _DELEGATION_GUIDANCE
    assert "native Agent tool" not in hint and "run_in_background" not in hint
    assert options[-1].disallowed_tools == ["Agent", "Task"]
    legacy = {"list_external_agents", "run_external_agent", "run_external_agents"}
    assert not legacy & active.tools.keys()
    assert options[-1].system_prompt == {**preset, "append": hint}
    assert await engine.multi_agent_mode(project.id, "proactive") == ("proactive", False)
    assert await engine._root_thread(project) is active
    await engine.multi_agent_mode(project.id, "native")
    native = await engine._root_thread(project)
    assert not {"list_agents", "delegate_tasks"} & native.tools.keys()
    assert legacy <= native.tools.keys()
    assert not options[0].disallowed_tools and not options[-1].disallowed_tools
    assert options[-1].system_prompt == preset
    assert [o.resume for o in options] == ["claude-thread"] * 3
    assert engine.store.ensure(project.id).native_thread_id == "claude-thread"
    await engine.set_lead_provider(project.id, "codex")
    assert await engine.multi_agent_mode(project.id) == ("native", False)


@pytest.mark.asyncio
async def test_multi_mode_busy_can_query_but_cannot_interrupt(root_context):
    _, engine = root_context
    engine._agent_config = {}
    async with root_agent_module.get_default_lock_manager().try_acquire("proj-root") as held:
        assert held
        await engine.multi_agent_mode("proj-root", "proactive")
    engine.store.set_turn("proj-root", turn_id="live", status="running")
    assert await engine.multi_agent_mode("proj-root") == ("proactive", False)
    assert engine._project_multi_agent_mode(engine.service.require_project("proj-root")) == ("native", True)
    await engine.multi_agent_mode("proj-root", "default")
    assert engine.store.ensure("proj-root").active_turn_id == "live"
    assert await engine.multi_agent_mode("proj-root") == ("native", True)


@pytest.mark.asyncio
async def test_multi_mode_failed_rebind_keeps_thread(root_context, monkeypatch):
    session, engine = root_context
    engine._agent_config = {}
    project = session.get(Project, "proj-root")
    engine.store.set_native_thread(project.id, "existing")

    async def resume(runtime, thread_id):
        if runtime.thread_config["features.multi_agent_v2"] is not True:
            raise OSError("already has an active writer")
        runtime.thread_id = thread_id
        return thread_id

    async def unexpected_create(*args, **kwargs):
        pytest.fail("Mode switches cannot replace the native session")

    monkeypatch.setattr(CodexAppServerThread, "resume_thread", resume)
    monkeypatch.setattr(CodexAppServerThread, "create_thread", unexpected_create)
    await engine._root_thread(project)
    await engine.multi_agent_mode(project.id, "proactive")
    with pytest.raises(OSError, match="active writer"):
        await engine._root_thread(project)
    assert engine.store.ensure(project.id).native_thread_id == "existing"


def test_multi_agent_skill_is_complete_and_versioned(tmp_path):
    from mac_system.runtime_version import source_version

    package = Path(root_agent_module.__file__).resolve().parents[1]
    relative = Path("agents/skills/multi-agent/SKILL.md")
    skill = (package / relative).read_text(encoding="utf-8")
    assert skill.startswith("---\nname: multi-agent\n")
    assert "list_agents" in skill and "delegate_tasks" in skill
    assert "read_only" in skill and "workspace_write" in skill and "write_paths" in skill
    assert "simple lookups" in skill and "rephrasing" in skill and "independent judgment" in skill
    assert "net time saved" in skill and "handoff" in skill and "timeout_seconds" in skill
    assert "finish and verify" in skill and "requires" in skill
    assert "Group ready results with task_names" in skill
    for rule in (
        "At start, on resume and as blockers clear, scan all remaining work the user assigned",
        "Exclude examples and withdrawn work.",
        "Reuse ongoing work and results.",
        "Batch ready, uncovered whole deliverables first if independently verifiable despite shared setup/report.",
        "Split one only on request, for independent review or if no other whole deliverable qualifies.",
        "Run in parallel. Owners do routine steps and verify results.",
        "Reuse valid evidence.",
        "Reuse list_agents across a batch",
        "No preflight chat.",
    ):
        assert rule in skill and rule in root_agent_module._DELEGATION_VALUE
    assert _DELEGATION_GUIDANCE == f"Full multi-agent skill (mac_system/{relative})\n{skill}"

    (tmp_path / "__init__.py").touch()
    copy = tmp_path / relative
    copy.parent.mkdir(parents=True)
    copy.write_text(skill, encoding="utf-8")
    version = source_version(tmp_path)
    copy.write_text(skill + "changed\n", encoding="utf-8")
    assert source_version(tmp_path) != version


@pytest.mark.parametrize("expose_roles", [True, False])
def test_codex_delegation_mode_round_trip(root_context, tmp_path, expose_roles):
    _, engine = root_context
    context = ProjectLeadRuntimeContext(cwd=tmp_path, tools=())
    engine._agent_config = (
        {"codex_agent_roles": {"reviewer": {"description": "Review"}}}
        if expose_roles else {}
    )
    baseline = engine.lead_runtime_registry.create("codex", context).thread_config
    engine._agent_config["codex_multi_agent_mode"] = "proactive"
    runtime = engine.lead_runtime_registry.create("codex", context)
    active = runtime.thread_config["features.multi_agent_v2"]
    hint = _DELEGATION_GUIDANCE
    assert "all remaining work the user assigned" in hint
    assert "limits, ordering and pauses" in hint
    assert "only through MAC MCP" in hint and "without substituting" in hint
    assert len(hint) <= 1300  # Reserve room for Codex's host guidance.
    expected = {
        "enabled": True,
        "disable_native_tools": True,
        "root_agent_usage_hint_text": (
            "Earlier Codex slot counts apply only to native spawn_agent, disabled here. "
            "MAC delegation has no local concurrency slots. Each top-level submission shares "
            "its task limit with descendants. Independent batches can overlap."
        ),
        "multi_agent_mode_hint_text": _DELEGATION_GUIDANCE,
    }
    assert active == expected
    assert runtime.developer_instructions is None
    assert baseline["model_auto_compact_token_limit"] == 80_000
    assert "model_auto_compact_token_limit_scope" not in baseline
    assert runtime.thread_config == {
        **{k: v for k, v in baseline.items()
           if not k.startswith("agents.") and k != "model_auto_compact_token_limit"},
        "features.multi_agent_v2": expected,
    }
    for mode in ("native", "unknown", None, True):
        engine._agent_config["codex_multi_agent_mode"] = mode
        assert engine.lead_runtime_registry.create("codex", context).thread_config == baseline


def test_persisted_root_profile_changes_when_dynamic_tool_contract_changes():
    base = DynamicTool(
        name="bridge",
        description="old description",
        input_schema={
            "type": "object",
            "required": ["provider"],
            "properties": {"provider": {"type": "string"}},
        },
        handler=lambda _arguments, _context: {},
    )
    description_only = DynamicTool(
        name="bridge",
        description="new description and metrics",
        input_schema=base.input_schema,
        handler=base.handler,
    )
    changed_schema = DynamicTool(
        name="bridge",
        description=base.description,
        input_schema={
            **base.input_schema,
            "required": ["provider", "timeout_seconds"],
        },
        handler=base.handler,
    )

    assert _root_profile_key([base]) == _root_profile_key([description_only])
    assert _root_profile_key([base]) != _root_profile_key([changed_schema])


def test_external_progress_is_user_facing_and_does_not_expose_tool_input():
    detail = '{"name":"Read","input":{"file_path":"/secret/path"}}'
    label = _external_progress_label("codex", "tool", detail)
    assert label == "Codex 正在查看项目资料"
    assert "/secret/path" not in label
    assert _external_progress_detail("tool", detail) == "工具：Read"

    assert _external_progress_detail(
        "thinking", "不应展示的内部推理；token=sk-test-secret"
    ) is None
    assert _external_progress_label(
        "pi", "commentary", "正在核对协议"
    ) == "Pi 已汇报阶段进展，正在继续处理"


def test_external_tool_summary_excludes_inputs_and_outputs():
    summary = _external_tool_summary(
        [
            {"name": "Read", "input": {"file_path": "/secret"}},
            {"name": "Read", "output": "large output"},
            {"tool": "Bash", "input": {"command": "secret"}},
        ]
    )
    assert summary == {"count": 3, "names": ["Read", "Bash"]}
    assert "secret" not in str(summary)


@pytest.mark.asyncio
async def test_external_provider_keeps_public_text_with_tool_status(root_context):
    _session, engine = root_context
    await engine._project_external_agent_activity(
        "proj-root",
        "agent-1",
        "pi",
        "需要宿主自动化完成部署",
        "Pi 正在执行检查或测试",
        observed_detail="工具：bash",
        narrative="服务已重启，正在核对健康检查；token=sk-test-secret",
    )
    await engine._flush_progress_snapshots("proj-root")

    state = engine._progress["proj-root"]
    assert state.label == "Pi 正在执行检查或测试"
    assert state.narrative.startswith("服务已重启，正在核对健康检查")
    assert "sk-test-secret" not in state.narrative
    assert state.detail == "工具：bash"
    body = _progress_card_body(state)
    assert "当前执行：Pi" in body
    assert "… Pi · 后端未报告 · 运行中" in body
    assert "原因：需要宿主自动化完成部署" in body
    assert "交给 Pi 独立处理" in body
    assert "服务已重启，正在核对健康检查" in body
    assert len(state.big_steps) == 1
    assert body.count("需要宿主自动化完成部署") == 1

    await engine._project_external_agent_activity(
        "proj-root",
        "agent-1",
        "pi",
        "需要宿主自动化完成部署",
        "Pi 已完成外部任务，结果已返回 Codex",
        step_status="completed",
        usage={
            "input_tokens": 40,
            "cache_read_input_tokens": 30,
            "output_tokens": 10,
            "total_tokens": 80,
        },
        usage_final=True,
    )
    await engine._flush_progress_snapshots("proj-root")

    body = _progress_card_body(state)
    assert "Token · Pi：80（输入 40；缓存读取 30；输出 10）" in body
    assert "Token · Pi：后端未报告" not in body


@pytest.mark.asyncio
async def test_parallel_external_agents_keep_independent_steps_and_compact_summary(
    root_context,
):
    _session, engine = root_context

    await engine._project_external_agent_activity(
        "proj-root",
        "agent-pi",
        "pi",
        "独立检查接口",
        "Pi 正在验证接口",
        observed_detail="工具：bash",
    )
    await engine._project_external_agent_activity(
        "proj-root",
        "agent-kimi",
        "kimi_code",
        "并行检查界面",
        "Kimi Code 正在验证界面",
        observed_detail="工具：Read",
    )
    await engine._project_external_agent_activity(
        "proj-root",
        "agent-pi",
        "pi",
        "独立检查接口",
        "Pi 已完成外部任务，结果已返回 Codex",
        step_status="completed",
        usage={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
        usage_final=True,
    )
    await engine._flush_progress_snapshots("proj-root")

    state = engine._progress["proj-root"]
    view = root_agent_module._progress_card_view(state)
    body = _progress_card_body(state)

    assert "执行链：Codex → 并行（Pi、Kimi Code）" in body
    assert "并行执行：2 个 Agent · 1 运行中 · 1 已完成" in body
    assert "✓ Pi" in body
    assert "… Kimi Code" in body
    assert view.details[0][0] == "Agent 与用量详情"
    assert view.details[0][2] is False
    pi_step = next(step for step in state.big_steps if step.agent_id == "external:agent-pi")
    kimi_step = next(
        step for step in state.big_steps if step.agent_id == "external:agent-kimi"
    )
    assert pi_step.status == "completed"
    assert kimi_step.status == "running"
    assert any("Pi 已完成" in step.label for step in pi_step.small_steps)
    assert all("Pi 已完成" not in step.label for step in kimi_step.small_steps)


@pytest.mark.asyncio
async def test_project_provider_pin_filters_and_enforces_external_calls(root_context):
    session, engine = root_context

    class ProviderRuntime(FakeRuntime):
        def available_providers(self):
            return {'codex', 'kimi_code'}

        def provider_profiles(self):
            return {'codex': {'model': 'codex-model'}, 'kimi_code': {'model': 'kimi-model'}}

    engine.runtime = ProviderRuntime({})
    project = engine.service.require_project('proj-root')
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    session.add(project)
    session.commit()
    tools = {tool.name: tool for tool in engine._extension_tools(project)}
    catalog = await tools['list_external_agents'].handler(
        {}, ToolContext('thread', 'turn', 'catalog', 'list_external_agents')
    )
    assert [provider['id'] for provider in catalog['providers']] == ['codex']
    assert 'kimi' not in str(catalog).lower()
    arguments = {
        'provider': 'kimi_code', 'selection_reason': '检查接口',
        'task_name': 'check', 'message': '检查接口', 'access': 'read_only',
        'timeout_seconds': 60,
    }
    with pytest.raises(ValueError, match='not currently available'):
        await tools['run_external_agent'].handler(
            arguments, ToolContext('thread', 'turn', 'blocked', 'run_external_agent')
        )
    assert session.exec(select(AgentSession)).all() == []
    arguments['provider'] = 'codex'
    result = await tools['run_external_agent'].handler(
        arguments, ToolContext('thread', 'turn', 'allowed', 'run_external_agent')
    )
    assert result['success'] is True and result['provider'] == 'codex'


@pytest.mark.asyncio
async def test_external_provider_is_one_explicit_tool_call(root_context):
    session, engine = root_context
    project = engine.service.require_project("proj-root")
    tool = next(
        tool
        for tool in engine._extension_tools(project)
        if tool.name == "run_external_agent"
    )
    result = await tool.handler(
        {
            "provider": "FakeRuntime",
            "selection_reason": "用于独立检查界面",
            "task_name": "ui-check",
            "message": "检查界面",
            "access": "read_only",
            "timeout_seconds": 60,
        },
        ToolContext("thread-1", "turn-1", "call-1", tool.name),
    )

    assert result["success"] is True
    assert result["provider"] == "FakeRuntime"
    agent = session.exec(select(AgentSession)).one()
    assert agent.status == "completed"
    assert agent.objective == "检查界面"
    assert agent.result["selection_reason"] == "用于独立检查界面"
    assert agent.result["timeout_seconds"] == 60
    assert "tool_calls" not in result
    assert result["tool_activity"] == {"count": 0, "names": []}
    catalog = next(
        tool
        for tool in engine._extension_tools(project)
        if tool.name == "list_external_agents"
    )
    evidence = await catalog.handler(
        {}, ToolContext("thread-1", "turn-1", "call-list-after", catalog.name)
    )
    # FakeRuntime has no known billing route. Do not invent one from a default.
    assert "no recent execution samples" in evidence["selection_guidance"]


@pytest.mark.asyncio
async def test_external_provider_batch_really_executes_concurrently(root_context):
    session, engine = root_context

    class ParallelRuntime(FakeRuntime):
        def __init__(self):
            super().__init__({})
            self.active = 0
            self.max_active = 0
            self.both_started = asyncio.Event()

        async def execute(self, *args, **kwargs):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.active == 2:
                self.both_started.set()
            await self.both_started.wait()
            await asyncio.sleep(0)
            self.active -= 1
            return AgentRuntimeResult(
                success=True,
                output_json=None,
                output_files=[],
                logs="",
                cost_info=None,
                tool_calls=[],
                raw_result=f"完成 {kwargs['task_prompt']}",
            )

    runtime = ParallelRuntime()
    engine.runtime = runtime
    project = engine.service.require_project("proj-root")
    tool = next(
        tool
        for tool in engine._extension_tools(project)
        if tool.name == "run_external_agents"
    )
    result = await asyncio.wait_for(
        tool.handler(
            {
                "agents": [
                    {
                        "provider": "ParallelRuntime",
                        "selection_reason": "并行检查接口",
                        "task_name": "parallel-api",
                        "message": "检查接口",
                        "access": "read_only",
                        "timeout_seconds": 60,
                    },
                    {
                        "provider": "ParallelRuntime",
                        "selection_reason": "并行检查界面",
                        "task_name": "parallel-ui",
                        "message": "检查界面",
                        "access": "read_only",
                        "timeout_seconds": 60,
                    },
                ]
            },
            ToolContext("thread-1", "turn-1", "call-batch", tool.name),
        ),
        timeout=2,
    )

    assert runtime.max_active == 2
    assert result["parallel"] is True
    assert result["success"] is True
    assert {item["task_name"] for item in result["results"]} == {
        "parallel-api",
        "parallel-ui",
    }
    agents = session.exec(select(AgentSession)).all()
    assert len(agents) == 2
    assert all(agent.status == "completed" for agent in agents)


@pytest.mark.asyncio
async def test_external_provider_returns_failure_and_compact_activity_to_root(
    root_context,
):
    session, engine = root_context

    class RecordingRuntime(FakeRuntime):
        def __init__(self):
            super().__init__({})
            self.timeout_seconds = None

        async def execute(self, *args, **kwargs):
            self.timeout_seconds = kwargs["timeout_seconds"]
            return AgentRuntimeResult(
                success=False,
                output_json=None,
                output_files=[],
                logs="provider failed with a long diagnostic",
                cost_info=None,
                tool_calls=[
                    {"name": "Read", "input": {"file_path": "/secret/path"}}
                ],
                failure={"message": "provider unavailable"},
            )

    runtime = RecordingRuntime()
    engine.runtime = runtime
    project = engine.service.require_project("proj-root")
    tool = next(
        tool
        for tool in engine._extension_tools(project)
        if tool.name == "run_external_agent"
    )
    result = await tool.handler(
        {
            "provider": "RecordingRuntime",
            "selection_reason": "独立执行",
            "task_name": "bounded-check",
            "message": "检查项目",
            "access": "read_only",
            "timeout_seconds": 37,
        },
        ToolContext("thread-1", "turn-1", "call-failure", tool.name),
    )

    assert runtime.timeout_seconds == 37
    assert result["success"] is False
    assert "provider unavailable" in result["error"]
    assert result["tool_activity"] == {"count": 1, "names": ["Read"]}
    assert "/secret/path" not in str(result)
    agent = session.exec(select(AgentSession)).one()
    assert agent.result["tool_calls"][0]["input"]["file_path"] == "/secret/path"


def test_dsh_lead_uses_native_settings_and_host_bindings(root_context):
    _session, engine = root_context
    engine.settings = Settings(_env_file=None, DSH_BIN="/native/dsh", DSH_HOME="/native/home",
                               DEEPSEEK_API_KEY="test-only-token", DEEPSEEK_BASE_URL="https://provider.example")
    context = ProjectLeadRuntimeContext(cwd=Path("/project"), tools=())
    runtime = engine.lead_runtime_registry.create("dsh", context)
    assert runtime.provider_id == "dsh"
    assert runtime.dsh_bin == "/native/dsh"
    assert runtime.dsh_home == Path("/native/home")
    assert runtime.cwd == context.cwd
    assert runtime.env["DEEPSEEK_API_KEY"] == "test-only-token"
    assert runtime.env["DEEPSEEK_BASE_URL"] == "https://provider.example"
    assert "dsh" in engine.lead_runtime_registry.available_providers()


def test_codex_root_receives_browser_config_only_for_enabled_workspace(root_context, tmp_path):
    _, engine = root_context
    engine.settings.codex_chrome_workspaces = [tmp_path]
    enabled = engine.lead_runtime_registry.create("codex",
        ProjectLeadRuntimeContext(cwd=tmp_path, tools=())
    )
    disabled = engine.lead_runtime_registry.create("codex",
        ProjectLeadRuntimeContext(cwd=tmp_path / "other", tools=())
    )
    assert enabled.thread_config["mcp_servers.mac_chrome"]["args"][2] == "--autoConnect"
    assert "mcp_servers.mac_chrome" not in disabled.thread_config
    assert enabled.approval_policy == disabled.approval_policy == "on-request"


@pytest.mark.asyncio
async def test_active_writer_resume_rotates_to_fresh_thread(root_context, monkeypatch):
    """A writer-locked stale thread must rotate instead of failing the turn."""
    session, engine = root_context
    store = engine.store
    store.set_native_thread("proj-root", "stale-codex-thread")
    calls = []

    class WriterLockedRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self, *, session_start_source=None):
            calls.append(("create", session_start_source))
            self.thread_id = "fresh-codex-thread"
            return self.thread_id

        async def resume_thread(self, thread_id):
            calls.append(("resume", thread_id))
            raise AppServerProtocolError(
                "thread/resume failed: already has an active writer"
            )

        async def run_turn(self, text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-fresh",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        "mac_system.agents.codex_adapter.CodexAppServerThread", WriterLockedRoot
    )

    result = await engine.run("proj-root", "继续量子计算任务")

    assert result.status == "completed"
    assert calls == [
        ("resume", "stale-codex-thread"),
        ("create", "clear"),
    ]
    root = store.ensure("proj-root")
    assert root.native_thread_id == "fresh-codex-thread"
    assert root.status == "idle"
    project = session.get(Project, "proj-root")
    assert "root_thread_reset_pending" not in (project.context or {})


@pytest.mark.asyncio
async def test_active_writer_resume_not_rotated_when_expected_thread(
    root_context, monkeypatch
):
    """A decision-card reply pinned to a thread must not jump threads."""
    session, engine = root_context
    store = engine.store
    store.set_native_thread("proj-root", "decision-codex-thread")
    calls = []

    class WriterLockedRoot(_FakeLeadBindings):
        def __init__(self, **kwargs):
            self.thread_id = None
            self.event_handler = kwargs.get("event_handler")
            self.server_request_handler = kwargs.get("server_request_handler")

        async def create_thread(self, *, session_start_source=None):
            calls.append(("create", session_start_source))
            self.thread_id = "other-codex-thread"
            return self.thread_id

        async def resume_thread(self, thread_id):
            calls.append(("resume", thread_id))
            raise AppServerProtocolError(
                "thread/resume failed: already has an active writer"
            )

        async def run_turn(self, text):
            return TurnResult(
                thread_id=self.thread_id,
                turn_id="turn-decision",
                status="completed",
                final_message=None,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        "mac_system.agents.codex_adapter.CodexAppServerThread", WriterLockedRoot
    )

    with pytest.raises(AppServerProtocolError, match="active writer"):
        await engine.run(
            "proj-root", "同意", expected_thread_id="decision-codex-thread"
        )

    assert calls == [("resume", "decision-codex-thread")]
    root = store.ensure("proj-root")
    assert root.native_thread_id == "decision-codex-thread"
    assert root.status == "idle"
    project = session.get(Project, "proj-root")
    assert "root_thread_reset_pending" not in (project.context or {})


def test_recovery_trigger_includes_history_summary(root_context):
    session, engine = root_context
    store = engine.store
    store.set_native_thread("proj-root", "thread-1")
    store.begin_turn("proj-root", user_request="第一轮指令")
    round_id = store.ensure("proj-root").active_history_round_id
    store.set_turn(
        "proj-root",
        turn_id=None,
        status="idle",
        error="provider transport failed",
    )
    ProjectService(session).record_project_history_report(
        "proj-root",
        native_turn_id="turn-1",
        title="第一轮汇报",
        content="第一轮完成的内容",
        report_ref=f"report:{round_id}",
    )
    session.commit()
    row = store.ensure("proj-root")

    trigger = build_disconnected_recovery_trigger(
        session.get(Project, "proj-root"), row, session
    )

    assert "自动恢复" in trigger
    assert "第一轮指令" in trigger
    assert "第一轮完成的内容" in trigger


def test_mcp_approval_rejects_data_forms_and_persistent_choices():
    params = {
        'serverName': 'any-mcp', 'mode': 'form', 'message': 'Allow tool?',
        'requestedSchema': {'type': 'object', 'properties': {}},
        '_meta': {'codex_approval_kind': 'mcp_tool_call', 'tool_name': 'write',
                  'tool_params': {'api_key': 'secret-value', 'target': '/project/file'}},
    }
    questions, respond = _native_approval_spec('mcpServer/elicitation/request', params)
    assert 'secret-value' not in str(questions)
    assert '/project/file' in questions[0]['reason']
    with pytest.raises(ValueError):
        respond({'approval_decision': '本会话允许'})
    for change in (
        {'mode': 'url'},
        {'_meta': {}},
        {'requestedSchema': {'type': 'object', 'properties': {'password': {'type': 'string'}}}},
    ):
        with pytest.raises(RuntimeError, match='Unsupported MCP elicitation'):
            _native_approval_spec('mcpServer/elicitation/request', {**params, **change})
    for action in ('decline', 'cancel'):
        note, state = _native_approval_resolution({'action': action})
        assert state == 'running'
        assert '已允许' not in note
        assert '当前轮次已停止' not in note


@pytest.mark.asyncio
async def test_mcp_approval_dispatch_and_distinct_human_requests(root_context):
    session, engine = root_context
    params = {
        'threadId': 'thread-1', 'turnId': 'turn-1', 'serverName': 'browser',
        'mode': 'form', 'message': 'Allow tool?',
        'requestedSchema': {'type': 'object', 'properties': {}},
        '_meta': {'codex_approval_kind': 'mcp_tool_call', 'tool_name': 'new_page'},
    }
    identities = []
    for label, action in [('允许本次', 'accept'), ('拒绝本次', 'decline')]:
        task = asyncio.create_task(engine._on_server_request(
            'proj-root', codex_request('mcpServer/elicitation/request', params),
        ))
        await asyncio.sleep(0)
        interaction = session.exec(select(QuestionInteraction).where(
            QuestionInteraction.status == 'pending',
        )).one()
        identities.append(interaction.request_item_id)
        question = engine.service.get_questions_for_interaction(interaction.id)[0]
        await engine.service.submit_question_answer(question.id, label, label, False, 'user')
        await engine.service.resolve_question_interaction(interaction.id)
        assert resolve_root_user_input(engine.service, interaction.id)
        assert await asyncio.wait_for(task, 1) == {
            'action': action, 'content': {} if action == 'accept' else None, '_meta': None,
        }
    assert identities[0] != identities[1]


def _guard_fixture(root_context, *, provider="codex"):
    """Configure engine/project for direct _delegation_catalog guard tests."""
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {**(project.context or {}), "codex_multi_agent_mode": "proactive"}
    session.commit()
    engine.store.ensure(project.id, provider=provider)
    scope = delegation.DispatchScope(delegation.DispatchBudget())
    return session, engine, project, scope


def _live_handle(engine, *, thread_id, turn_id, closing=False):
    runtime = SimpleNamespace(thread_id=thread_id, active_turn_id=turn_id)
    loop = SimpleNamespace(is_running=lambda: True)
    return root_agent_module._RootHandle(runtime, loop, "codex", engine, closing=closing)


@pytest.mark.parametrize("closing", [False, True])
def test_delegation_guard_live_handle_pair_when_durable_turn_unbound(root_context, closing):
    """Fix B: a streaming turn bound only in the live handle still delegates.

    begin_turn starts the durable row with active_turn_id NULL; the native
    TURN_STARTED projection may lag or never arrive. The live handle pair is
    the authority, but only while the handle is alive and not closing.
    """
    session, engine, project, scope = _guard_fixture(root_context)
    handle = _live_handle(engine, thread_id="thread", turn_id="turn", closing=closing)
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS[project.id] = handle
    try:
        context = ToolContext("thread", "turn", "catalog", "list_agents")
        if closing:
            with pytest.raises(ValueError, match="delegation is not active"):
                engine._delegation_catalog(project.id, context, scope)
        else:
            assert engine._delegation_catalog(project.id, context, scope) == {}
    finally:
        with root_agent_module._ROOT_THREADS_GUARD:
            root_agent_module._ROOT_THREADS.pop(project.id, None)


def test_delegation_guard_denies_without_any_turn_anywhere(root_context):
    session, engine, project, scope = _guard_fixture(root_context)
    with pytest.raises(ValueError, match="delegation is not active"):
        engine._delegation_catalog(project.id, ToolContext("thread", "turn", "c", "list_agents"), scope)


def test_delegation_guard_accepts_durable_pair_without_live_handle(root_context):
    session, engine, project, scope = _guard_fixture(root_context)
    engine.store.set_native_thread(project.id, "thread")
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    assert engine._delegation_catalog(project.id, ToolContext("thread", "turn", "c", "list_agents"), scope) == {}


def test_delegation_guard_covers_durable_and_live_pairs_across_turn_advance(root_context):
    """Durable row lags on the old turn while the handle moved on: both the
    durable pair and the live handle pair stay valid authorities, a third
    context passes neither."""

    session, engine, project, scope = _guard_fixture(root_context)
    engine.store.set_native_thread(project.id, "thread")
    engine.store.set_turn(project.id, turn_id="old-turn", status="running")
    handle = _live_handle(engine, thread_id="thread", turn_id="new-turn")
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS[project.id] = handle
    try:
        assert engine._delegation_catalog(
            project.id, ToolContext("thread", "old-turn", "c", "list_agents"), scope
        ) == {}
        assert engine._delegation_catalog(
            project.id, ToolContext("thread", "new-turn", "c2", "list_agents"), scope
        ) == {}
        with pytest.raises(ValueError, match="delegation is not active"):
            engine._delegation_catalog(
                project.id, ToolContext("thread", "third-turn", "c3", "list_agents"), scope
            )
    finally:
        with root_agent_module._ROOT_THREADS_GUARD:
            root_agent_module._ROOT_THREADS.pop(project.id, None)


def _dispatch_fixture(root_context, lead, run):
    from mac_system.agents.runtime import RuntimeRouter

    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine.store.ensure(project.id, provider=lead)
    engine.store.set_native_thread(project.id, "thread")
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    engine._agent_config = {"codex_multi_agent_mode": "proactive",
                            "runtimes": {"disabled": {"enabled": False}}}

    class Worker:
        delegation_tools = ()

        def __init__(self, name, *access):
            self.name = name
            self.delegation_access = frozenset(access)

        async def execute(self, agent_type, **kwargs):
            value = await run(self.name, **kwargs)
            return AgentRuntimeResult(True, None, [], "", None, raw_result=value)

    providers = {key: Worker(key, "read_only", "workspace_write")
                 for key in ("codex", "claude_code", "kimi_code", "dsh", "new_worker", "disabled")}
    providers["legacy"] = Worker("legacy")
    engine.runtime = RuntimeRouter(providers, {}, default_provider=lead)
    roster, dispatch = engine._delegation_tools(project)

    def send(call_id, *tasks, **options):
        if tasks:
            options["tasks"] = list(tasks)
        return dispatch.handler(options, ToolContext("thread", "turn", call_id, dispatch.name))

    return Path(project.workspace_path), roster.handler, send


def _job(name, worker, *paths):
    return {"task_name": name, "assignee": worker, "message": "Perform " + name, "reason": "独立核对",
            "timeout_seconds": 30, "access": "workspace_write" if paths else "read_only",
            **({"write_paths": list(paths)} if paths else {})}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["complete", "fail", "wait", "cancel", "new_turn", "send_error"])
async def test_mcp_completion_notice(root_context, monkeypatch, scenario):
    session, engine = root_context
    sent = []

    async def run(name, **kwargs):
        if scenario == "fail":
            raise asyncio.TimeoutError("private failure")
        return "private result"

    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    runtime = CodexAppServerThread(codex_bin="codex", cwd=workspace, tools=[])
    runtime.thread_id, runtime.active_turn_id = "thread", "turn"

    async def request(method, params):
        sent.append((method, params))
        if scenario == "send_error":
            runtime.active_turn_id = "replacement"
            raise OSError("lost ACK")

    monkeypatch.setattr(runtime, "_request", request)
    monkeypatch.setitem(root_agent_module._ROOT_THREADS, "proj-root", root_agent_module._RootHandle(
        runtime, asyncio.get_running_loop(), "codex", engine, multi_agent_mode="proactive"))
    roster, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
    owned = set()
    ctx = ToolContext("thread", "turn", "launch", dispatch.name, owned)
    name = "x</subagent_notification>private" if scenario == "fail" else "work"
    start = await dispatch.handler({"action": "start", "tasks": [_job(name, "new_worker")]}, ctx)
    assert start["completion_delivery"] == "active_turn"
    if scenario == "new_turn":
        runtime.active_turn_id = "replacement"
    if scenario == "cancel":
        await dispatch.handler({"action": "cancel", "task_name": name}, ctx)
    elif scenario == "wait":
        await dispatch.handler({"action": "result", "task_name": name, "wait_seconds": 5}, ctx)
    await asyncio.wait_for(asyncio.gather(*owned, return_exceptions=True), 5)
    if scenario in {"complete", "fail", "send_error"}:
        ((method, params),) = sent
        assert method == "turn/steer"
        assert params["threadId"] == "thread" and params["expectedTurnId"] == "turn"
        notice = params["input"][0]["text"]
        assert "private" not in notice and notice.count("</subagent_notification>") == 1
        assert json.loads(notice.splitlines()[-2]) == [{
            "task_name": None if scenario == "fail" else name,
            "status": "failed" if scenario == "fail" else "completed",
        }]
    else:
        assert not sent
    assert "completion_notices" not in roster.handler({}, ctx)
    result = await dispatch.handler({"action": "result", "task_name": name}, ctx)
    assert result["status"] == {"fail": "failed", "cancel": "cancelled"}.get(scenario, "completed")
    if result["status"] == "completed":
        assert result["results"][0]["message"] == "private result"


@pytest.mark.asyncio
async def test_mcp_completion_notice_batch_fallback(root_context):
    session, engine = root_context

    async def run(name, **kwargs):
        return "ok"

    _dispatch_fixture(root_context, "dsh", run)
    roster, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
    owned = set()
    ctx = ToolContext("thread", "turn", "launch", dispatch.name, owned)
    names = ["one", "two"]
    start = await dispatch.handler({"action": "start", "tasks": [_job(n, "codex") for n in names]}, ctx)
    assert start["completion_delivery"] == "next_mcp_reply"
    await asyncio.wait_for(asyncio.gather(*owned), 5)
    assert roster.handler({}, ctx)["completion_notices"] == [
        {"task_name": n, "status": "completed"} for n in names]
    assert "completion_notices" not in roster.handler({}, ctx)
    for name in names:
        result = await dispatch.handler({"action": "result", "task_name": name}, ctx)
        assert result["success"] and "completion_notices" not in result


@pytest.mark.asyncio
async def test_claude_completion_notice_is_internal_and_bound(tmp_path):
    from types import SimpleNamespace

    runtime = ClaudeCodeThread(claude_bin="claude", cwd=tmp_path, tools=[])
    runtime.thread_id, runtime.active_turn_id = "thread", "turn"
    sent = []

    async def query(stream, session_id):
        assert session_id == "thread"
        async for message in stream:
            sent.append(message)
            if message["message"]["content"] == "error":
                raise OSError("send failed")

    runtime._client = SimpleNamespace(query=query)
    await runtime.notify_completion("thread", "old", "late")
    await runtime.notify_completion("other", "turn", "late")
    await runtime.notify_completion("thread", "turn", "ready")
    assert len(sent) == 1 and "origin" not in sent[0] and not runtime._steered
    await runtime.steer("turn", "user")
    assert sent[1]["origin"] == {"kind": "human"} and runtime._steered
    with pytest.raises(OSError):
        await runtime.notify_completion("thread", "turn", "error")
    assert runtime._pending_inputs == {sent[0]["uuid"], sent[1]["uuid"]}


@pytest.mark.asyncio
async def test_mcp_delegation_tools_checked_before_reservation(root_context):
    from mac_system.agents.dsh_worker import DshWorker
    from mac_system.agents.runtime import ClaudeCodeRuntime, CodexRuntime

    session, engine = root_context
    calls = []

    async def run(name, system_prompt, **kwargs):
        calls.append(name)
        assert "even rephrased" in system_prompt and "missing input" in system_prompt
        assert "coordination" in system_prompt and "headroom" in system_prompt
        assert root_agent_module._DELEGATION_VALUE in system_prompt
        assert "verification evidence" in system_prompt and "checks, results, gaps" in system_prompt
        return "ok"

    _, roster, send = _dispatch_fixture(root_context, "codex", run)
    _, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
    assert root_agent_module._DELEGATION_VALUE in dispatch.description
    assert "task_names" in dispatch.description
    assert "interdependent steps together" in dispatch.description and "finish and verify" in dispatch.description
    fields = dispatch.input_schema["properties"]["tasks"]["items"]["properties"]
    assert "in parallel" in fields["reason"]["description"]
    assert "If splitting one deliverable" in fields["reason"]["description"]
    assert "evidence" in fields["message"]["description"]
    assert "shell to run commands or tests" in fields["requires"]["description"]
    for name, adapter in (("codex", CodexRuntime), ("claude_code", ClaudeCodeRuntime), ("dsh", DshWorker)):
        engine.runtime.providers[name].delegation_tools = adapter.delegation_tools
    engine.runtime.providers["new_worker"].delegation_tools = ("parse",)
    rows = roster({}, ToolContext("thread", "turn", "lookup", "list_agents"))["agents"]
    assert {row["id"]: row["tools"] for row in rows} == {
        "codex": ["read_files", "shell"], "claude_code": list(ClaudeCodeRuntime.delegation_tools),
        "dsh": list(DshWorker.delegation_tools), "kimi_code": [], "new_worker": ["parse"]}
    good = {**_job("read", "claude_code"), "requires": ["read_files"]}
    for worker, tool in (("claude_code", "browser"), ("dsh", "browser")):
        with pytest.raises(ValueError, match="lacks required tools"):
            await send("bad", good, {**_job("bad", worker), "requires": [tool]}, action="start")
    assert not calls and not session.exec(select(AgentSession)).all()
    reply = await send("ok", good, _job("text", "dsh"),
                       {**_job("parse", "new_worker"), "requires": ["parse"]})
    assert reply["success"] and sorted(calls) == ["claude_code", "dsh", "new_worker"]


@pytest.mark.asyncio
async def test_mcp_complete_write_needs_verification_tools(root_context):
    session, engine = root_context
    calls = []

    async def run(name, worktree, **kwargs):
        calls.append(name)
        (worktree / "parser.py").write_text("def parse(value): return int(value)\n")
        (worktree / "test_parser.py").write_text("from parser import parse\nassert parse('1') == 1\n")
        return "ok"

    workspace, _, send = _dispatch_fixture(root_context, "claude_code", run)
    engine.runtime.providers["new_worker"].delegation_tools = ("read_files",)
    job = {**_job("parser", "new_worker", "parser.py", "test_parser.py"),
           "message": "Implement the parser and run its tests.", "requires": ["read_files", "shell"]}
    with pytest.raises(ValueError, match="lacks required tools"):
        await send("no-shell", job, action="start")
    assert not calls and not session.exec(select(AgentSession)).all()

    engine.runtime.providers["new_worker"].delegation_tools = ("read_files", "shell")
    reply = await send("complete", job)
    assert reply["success"] and len(reply["results"]) == 1
    result = reply["results"][0]
    assert result["patch"] and set(result["patch_base"]) == {"parser.py", "test_parser.py"}
    assert calls == ["new_worker"] and not (workspace / "parser.py").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [False, True])
async def test_mcp_retry_inherits_required_tools_before_reservation(root_context, restored):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    calls = []

    async def run(name, task_prompt, **kwargs):
        calls.append(name)
        if task_prompt == "Perform audit":
            raise asyncio.TimeoutError()
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    engine.runtime.providers["codex"].delegation_tools = ("shell",)
    history = engine.store.begin_turn(project.id, user_request="audit").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    await send("start", {**_job("audit", "codex"), "requires": ["shell"]}, action="start")
    assert (await send("get", action="result", task_name="audit", wait_seconds=5))["status"] == "failed"

    recovery = delegation.DispatchRecovery("thread", history)
    if restored:
        engine.store.set_turn(project.id, turn_id="turn2", status="running")
        _, dispatch = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", "turn2")

        def send(call_id, *tasks, **options):
            if tasks:
                options["tasks"] = list(tasks)
            return dispatch.handler(options, ToolContext("thread", "turn2", call_id, dispatch.name))

    try:
        retry = {**_job("retry", "dsh"), "retry_of": "audit"}
        with pytest.raises(ValueError, match="lacks required tools"):
            await send("blocked", _job("other", "new_worker"), retry, action="start")
        assert calls == ["codex"]
        assert [row.task_name for row in session.exec(select(AgentSession))] == ["audit"]
        await send("compatible", {**retry, "assignee": "codex"}, action="start")
        assert (await send("collect", action="result", task_name="retry", wait_seconds=5))["success"]
        assert engine.store.get_agent(project.id, "retry").result["resume"]["requires"] == ["shell"]
        text = {**retry, "task_name": "text", "message": "Review attached output: ok", "requires": []}
        await send("attached", text, action="start")
        assert (await send("reply", action="result", task_name="text", wait_seconds=5))["success"]
        assert calls == ["codex", "codex", "dsh"]
    finally:
        await recovery.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_mcp_duplicate_work_same_caller(root_context, background):
    session, _ = root_context
    ready, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(name, **kwargs):
        calls.append(name)
        ready.set()
        await release.wait()
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    first = _job("original", "claude_code")
    copy = {**first, "task_name": "renamed", "message": first["message"] + "\n", "timeout_seconds": 60}
    with pytest.raises(ValueError, match="Duplicate of original"):
        await send("batch", first, copy, action="start")
    assert not session.exec(select(AgentSession)).all()
    if background:
        await send("start", first, action="start")
    else:
        pending = asyncio.create_task(send("start", first))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        with pytest.raises(ValueError, match="original"):
            await send("repeat", _job("unrelated", "new_worker"), copy, action="start")
        # A second independent reviewer can receive the same blind input.
        await send("compare", {**first, "task_name": "blind", "assignee": "dsh"}, action="start")
    finally:
        release.set()
        if background:
            assert (await send("get", action="result", task_name="original", wait_seconds=5))["success"]
        else:
            assert (await pending)["success"]
    assert (await send("get2", action="result", task_name="blind", wait_seconds=5))["success"]
    assert sorted(calls) == ["claude_code", "dsh"]
    assert {row.task_name for row in session.exec(select(AgentSession))} == {"original", "blind"}
    # Inputs can change after completion. A new check must not reuse a stale response.
    assert (await send("fresh", copy))["success"]


@pytest.mark.asyncio
async def test_mcp_timeout_retry_cards(root_context, monkeypatch):
    from unittest.mock import AsyncMock
    from tests.test_feishu import RecordingBridge

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    bridge = engine.feishu_bridge = RecordingBridge()
    engine._progress_min_delivery_interval = 0
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", AsyncMock())
    ready, finish = asyncio.Event(), asyncio.Event()

    async def run(name, task_prompt, progress_callback, **kwargs):
        if task_prompt == "Perform audit":
            raise asyncio.TimeoutError("private error")
        if task_prompt == "Perform revised":
            await progress_callback("tool", '{"name":"Read","input":"private input"}')
            ready.set()
            await finish.wait()
        return "private worker response"

    _, _, send = _dispatch_fixture(root_context, "codex", run)

    async def collect(name):
        return await send("get-" + name, action="result", task_name=name, wait_seconds=5)

    first = {**_job("audit", "dsh"), "timeout_seconds": 150}
    await send("one", first, action="start")
    failed = await collect("audit")
    assert failed["status"] == "failed" and failed["results"][0]["error"] == "Task deadline exceeded"
    await send("two", _job("separate", "dsh"), action="start")
    assert (await collect("separate"))["success"]
    state = engine._progress[project.id]
    summary = root_agent_module._collaboration_summary
    assert "超时 · audit · 时限 150 秒" in summary(state) and "重试" not in summary(state)
    for task in ({**_job("wrong", "codex", "a"), "retry_of": "audit"},
                 {**_job("wrong", "codex"), "retry_of": "separate"},
                 {**_job("wrong", "dsh"), "retry_of": "unknown"}):
        with pytest.raises(ValueError, match="retry_of"):
            await send("invalid", task, action="start")
    retry = {**_job("revised", "dsh"), "retry_of": "audit", "timeout_seconds": 500}
    await send("three", retry, action="start")
    try:
        await asyncio.wait_for(ready.wait(), 5)
        await engine._flush_progress_snapshots(project.id)
        progress = str(bridge.updates[-1][1])
        assert "1 重试中" in progress and "1 已完成" in progress and "重试成功" not in progress
    finally:
        finish.set()
    assert (await collect("revised"))["success"]
    rows = {row.task_name: row for row in session.exec(select(AgentSession))}
    assert rows["audit"].status == "failed" and rows["audit"].result["timeout_limit_seconds"] == 150
    assert rows["revised"].status == "completed" and rows["revised"].result["retry_of"] == "audit"
    await engine._publish_final(project, TurnResult("thread", "turn", "completed", "已核对。", ()))
    final = str(bridge.cards[-1][2])
    assert "1 超时" in final and "1 重试成功" in final and "1 失败" not in final
    assert "重试成功 · 原任务 audit · revised" in final
    assert "private" not in str((bridge.cards, bridge.updates))


@pytest.mark.asyncio
async def test_mcp_timeout_provider_failure_and_retry_conflict(root_context, monkeypatch):
    from unittest.mock import AsyncMock
    from tests.test_feishu import RecordingBridge

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    bridge = engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", AsyncMock())

    async def run(name, task_prompt, worktree, **kwargs):
        if task_prompt == "Perform retry":
            (worktree / "a").write_text("patch")
        return "internal"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    original = engine.runtime.execute

    async def execute(*args, **kwargs):
        if kwargs["task_prompt"] in {"Perform slow", "Perform again"}:
            return AgentRuntimeResult(False, None, [], "private logs", None,
                                      failure={"message": "Task timed out", "detail": "private data"})
        return await original(*args, **kwargs)

    monkeypatch.setattr(engine.runtime, "execute", execute)
    await send("others", *(_job(str(i), "dsh") for i in range(4)))
    for name, previous in (("slow", None), ("again", "slow"), ("retry", "again")):
        task = _job(name, "claude_code", "a")
        if previous:
            task["retry_of"] = previous
        await send("start-" + name, task, action="start")
        result = await send("get-" + name, action="result", task_name=name, wait_seconds=5)
        assert result["status"] == ("completed" if name == "retry" else "failed")
    state = engine._progress[project.id]
    progress = root_agent_module._collaboration_summary(state, final=True)
    assert "2 超时" in progress and "待应用和验证" in progress
    (workspace / "a").write_text("changed")
    assert (await send("check", action="result", task_name="retry"))["status"] == "conflict"
    assert "private" not in str((bridge.cards, bridge.updates))
    reports = engine._stage_turn_report(
        project, TurnResult("thread", "turn", "failed", None, ()),
        user_request="测试", request_origin="human", parent_decision_id=None,
    )
    final = str(reports[-1].payload["card"])
    assert "slow · 时限 30 秒" in final and "again · 时限 30 秒" in final
    assert "应用情况待核对" in final and "成果未采纳" not in final
    assert "重试成功" not in final and "private" not in final


async def _worker_call(endpoint, name, **args):
    headers = {"Authorization": endpoint["headers"][0]["value"], "Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient(trust_env=False) as client:
        res = await client.post(endpoint["url"], headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        res.raise_for_status()
        return res.json()["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lead,peer", [("kimi_code", "dsh"), ("dsh", "kimi_code")])
async def test_mcp_private_reader_and_writer(root_context, lead, peer):
    from mac_system.agents.dsh_worker import DshWorker
    from mac_system.agents.kimi_worker import KimiCodeRuntime

    _, engine = root_context
    adapter = {"kimi_code": KimiCodeRuntime, "dsh": DshWorker}[peer]
    copies = []

    async def run(name, worktree, mcp_endpoint, task_prompt, **kwargs):
        assert name == peer
        if task_prompt == "Perform text":
            assert (await _worker_call(mcp_endpoint, "read_file", path="file"))["isError"]
            return "text only"
        assert worktree != workspace
        copies.append(worktree)
        for path in (".env", "../file", "link", "outside"):
            assert (await _worker_call(mcp_endpoint, "read_file", path=path))["isError"]
        assert (await _worker_call(mcp_endpoint, "write_file", path="other", content="bad"))["isError"]
        writing = task_prompt == "Perform edit"
        edited = await _worker_call(mcp_endpoint, "write_file", path="file", content="after")
        assert bool(edited.get("isError")) != writing
        read = await _worker_call(mcp_endpoint, "read_file", path="file")
        data = json.loads(read["content"][0]["text"])
        assert data["content"] == ("after" if writing else "before")
        assert not (await _worker_call(mcp_endpoint, "read_file", path="other"))["isError"]
        return "checked"

    workspace, roster, send = _dispatch_fixture(root_context, lead, run)
    (workspace / "file").write_text("before")
    (workspace / "other").write_text("public")
    (workspace / ".env").write_text("private")
    (workspace / "link").symlink_to(workspace / "file")
    worker = engine.runtime.providers[peer]
    worker.delegation_access = adapter.delegation_access
    worker.delegation_tools = adapter.delegation_tools
    worker.read_via_mcp = adapter.read_via_mcp
    rows = roster({}, ToolContext("thread", "turn", "lookup", "list_agents"))["agents"]
    row = next(a for a in rows if a["id"] == peer)
    assert row["access"] == ["read_only", "workspace_write"] and "read_files" in row["tools"]
    assert (await send("text", _job("text", peer)))["success"]
    for job in (_job("read", peer), _job("edit", peer, "file")):
        response = await send(job["task_name"], {**job, "requires": ["read_files"]})
        assert response["success"], response
    assert "+after" in response["results"][0]["patch"]
    assert (workspace / "file").read_text() == "before"
    assert len(copies) == 2 and not any(path.exists() for path in copies)


@pytest.mark.asyncio
@pytest.mark.parametrize("lead,peer", [("codex", "claude_code"), ("claude_code", "codex"),
                                       ("dsh", "new_worker"), ("kimi_code", "dsh")])
async def test_mcp_recipient_can_delegate_within_scope(root_context, lead, peer):
    session, engine = root_context
    calls = []

    async def run(name, mcp_endpoint, **kwargs):
        calls.append(name)
        if name == lead:
            return "verified"
        roster = await _worker_call(mcp_endpoint, "list_agents")
        rows = json.loads(roster["content"][0]["text"])
        assert rows["remaining_tasks_in_batch"] == 7
        assert 0 < rows["parent_remaining_seconds"] <= 30
        assert all(a["access"] == ["read_only"] for a in rows["agents"])
        for job in (_job("escape", "new_worker", "x.py"), _job("outer", lead)):
            denied = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[job])
            assert denied["isError"]
        reply = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("inner", lead)])
        return json.loads(reply["content"][0]["text"])["results"][0]["message"]

    _, roster, send = _dispatch_fixture(root_context, lead, run)
    catalog = roster({}, ToolContext("thread", "turn", "lookup", "list_agents"))
    assert catalog["parent_remaining_seconds"] is None
    assert {a["id"] for a in catalog["agents"]} == {"codex", "claude_code", "kimi_code", "dsh", "new_worker"}
    with pytest.raises(ValueError, match="unavailable"):
        await send("bad", _job("bad", "disabled"))
    result = await send("one", _job("outer", peer))
    assert result["success"] and result["results"][0]["message"] == "verified", result
    assert calls == [peer, lead]
    agents = {row.task_name: row for row in session.exec(select(AgentSession))}
    assert agents["inner"].result["parent_agent_id"] == agents["outer"].id
    assert "Bearer " not in str(agents)
    assert not (await send("repeat", _job("outer", peer)))["success"]
    assert calls == [peer, lead]
    engine.store.set_turn("proj-root", turn_id="later", status="running")
    with pytest.raises(ValueError, match="not active"):
        await send("stale", _job("stale", peer))
    engine.store.set_turn("proj-root", turn_id=None, status="idle")
    with pytest.raises(ValueError, match="not active"):
        await send("finished", _job("finished", peer))
    assert calls == [peer, lead]


@pytest.mark.asyncio
async def test_mcp_write_claims_and_isolation(root_context):
    started, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(name, worktree, **kwargs):
        assert worktree != workspace
        calls.append(name)
        (worktree / "a.py").write_text("result\n")
        started.set()
        await resume.wait()
        return "ok"

    workspace, _, send = _dispatch_fixture(root_context, "claude_code", run)
    original = workspace / "a.py"
    original.write_text("uncommitted\n")
    first = _job("feature-data-model-unification-step-01", "codex", "a.py")
    conflict = _job("two", "new_worker", "A.py")
    with pytest.raises(ValueError, match="conflict"):
        await send("batch", first, conflict)
    assert not calls
    task = asyncio.create_task(send("first", first))
    await asyncio.wait_for(started.wait(), 5)
    with pytest.raises(ValueError, match="conflict"):
        await send("parallel", conflict)
    original.write_text("user edit\n")
    resume.set()
    result = await task
    assert not result["success"] and result["integration"]["status"] == "conflict"
    stale = result["results"][0]
    assert stale["patch"] is None and stale["conflicts"] == ["a.py"]
    assert not stale["success"] and "Source changed" in stale["error"]
    notice = root_context[0].exec(select(AgentSession).where(
        AgentSession.task_name == first["task_name"])).one().latest_message
    assert "feature-data" in notice and "…" in notice and "step-01 · 文件已变化" in notice
    assert original.read_text() == "user edit\n"
    fresh = await send("later", _job("three", "new_worker", "a.py"))
    assert fresh["success"] and "-user edit\n+result" in fresh["results"][0]["patch"]
    assert fresh["integration"]["status"] == "needs_validation"
    assert calls == ["codex", "new_worker"]


@pytest.mark.asyncio
async def test_mcp_checks_early_result_at_batch_return_and_on_replay(root_context, monkeypatch):
    from unittest.mock import AsyncMock

    from tests.test_feishu import RecordingBridge

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    bridge = engine.feishu_bridge = RecordingBridge()
    engine._progress_min_delivery_interval = 0
    monkeypatch.setattr(engine, "_schedule_delivered_report_review", AsyncMock())
    done = asyncio.Event()
    calls = []
    execute = engine._run_external_agent

    async def observe(*args, **kwargs):
        item = await execute(*args, **kwargs)
        if item["task_name"] == "early":
            done.set()
        return item

    monkeypatch.setattr(engine, "_run_external_agent", observe)

    async def run(name, task_prompt, worktree, **kwargs):
        calls.append(name)
        if task_prompt == "Perform early":
            (worktree / "a").write_text("proposed\n")
        else:
            await asyncio.wait_for(done.wait(), 5)
            (workspace / "a").write_text("other editor\n")
            (worktree / "b").write_text("keep\n")
        return f"original reply from {name}"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    jobs = _job("early", "codex", "a"), _job("late", "new_worker", "b")
    result = await send("batch", *jobs)
    a, b = result["results"]
    assert not result["success"] and result["integration"]["status"] == "conflict"
    assert a["patch"] is None and a["conflicts"] == ["a"]
    assert b["success"] and "+keep" in b["patch"] and b["patch_base"] == {"b": None}
    assert (workspace / "a").read_text() == "other editor\n" and not (workspace / "b").exists()
    agents = {row.task_name: row for row in session.exec(select(AgentSession))}
    early, late = agents["early"], agents["late"]
    assert early.status == early.result["integration"] == "conflict"
    assert early.result["success"] is False and early.result["conflict_reason"] == "source_changed"
    assert early.result["conflicts"] == ["a"] and early.result["error"] == a["error"]
    assert late.status == "completed" and late.result["integration"] == "needs_validation"
    assert late.result["success"] is True and not late.result["conflicts"]
    for row in (early, late):
        assert row.result["execution_success"] and "pending_check" not in row.result
        assert row.result["message"] == f"original reply from {row.provider}"
    progress = str(bridge.updates[-1][1])
    assert "协作进展" in progress and "成果未采纳 · early · 文件已变化" in progress
    assert "late · 补丁通过冲突检查，待应用和验证" in progress

    (workspace / "b").write_text("another edit")
    replay = await send("batch", *jobs)
    assert all(r["patch"] is None and not r["success"] for r in replay["results"])
    assert len(calls) == 2
    session.refresh(late)
    assert late.status == "conflict" and late.result["conflicts"] == ["b"]
    assert late.result["message"] == b["message"] and late.result["success"] is False
    await engine._publish_final(project, TurnResult("thread", "turn", "completed", "核对完毕。", ()))
    final = str(bridge.cards[-1][2])
    assert "本轮协作" in final and "1 成果未采纳" in final and "1 应用待核对" in final
    assert "成果未采纳 · early · 文件已变化" in final
    assert "应用待核对 · late · 文件有变化" in final
    cards = str((bridge.cards, bridge.updates))
    for internal in ("original reply", "diff --git", "+proposed", "+keep"):
        assert internal not in cards


@pytest.mark.asyncio
async def test_mcp_cancel_during_patch_check_preserves_worker_reply(root_context, monkeypatch):
    session, _ = root_context

    async def run(name, worktree, **kwargs):
        (worktree / "a").write_text("proposal\n")
        return "worker finished"

    async def cancel_check(source, results):
        pending = session.exec(select(AgentSession)).one()
        assert pending.status == "running" and pending.result["pending_check"]
        assert pending.result["integration"] == "pending" and pending.result["success"] is None
        raise asyncio.CancelledError

    monkeypatch.setattr("mac_system.agents.delegation_workspace.check_patches", cancel_check)
    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    with pytest.raises(asyncio.CancelledError):
        await send("batch", _job("write", "new_worker", "a"))
    session.expire_all()
    row = session.exec(select(AgentSession)).one()
    assert row.status == "failed" and row.result["integration"] == "interrupted"
    assert row.result["execution_success"] and row.result["success"] is False
    assert row.result["message"] == "worker finished" and "pending_check" not in row.result
    assert "冲突检查中断" in row.latest_message and not (workspace / "a").exists()


@pytest.mark.asyncio
async def test_mcp_cancel_releases_claim(root_context):
    session, _ = root_context
    started = asyncio.Event()

    async def run(name, **kwargs):
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        (kwargs["worktree"] / "x.py").write_text("ok\n")
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    pending = asyncio.create_task(send("first", _job("pending", "new_worker", "x.py")))
    await asyncio.wait_for(started.wait(), 5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert session.exec(select(AgentSession)).one().status == "failed"
    assert (await send("next", _job("after", "new_worker", "x.py")))["success"]


@pytest.mark.parametrize("verify", [False, True])
@pytest.mark.parametrize("writer", [False, True])
def test_codex_mcp_worker_uses_native_tool_host(tmp_path, verify, writer):
    try:
        import tomllib
    except ImportError:  # Python 3.10
        import tomli as tomllib
    from mac_system.agents.runtime import CodexRuntime

    runtime = CodexRuntime(Path("codex"))
    for tools, sandbox in [(["Read"], "read-only"), (["Read", "Edit"], "workspace-write")]:
        command = runtime.build_command("test", tmp_path, tools)
        assert not any(item.startswith("features.multi_agent_v2=") for item in command)
        env = {}
        enable_check = verify and sandbox == "workspace-write"
        runtime._configure_mcp(command, env, {
            "headers": [{"value": "Bearer test-only-token"}],
            "url": "http://127.0.0.1:12345/mcp/", "timeout_seconds": 20,
            **({"verify_shell": True} if enable_check else {}),
            **({"write_file": True} if writer else {}),
        })
        assert "code_mode_host" not in command
        assert "sandbox_workspace_write.exclude_slash_tmp=true" in command
        assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in command
        assert command[command.index("-s") + 1] == sandbox
        assert env["MAC_MCP_TOKEN"] == "test-only-token" and "test-only-token" not in str(command)
        feature = tomllib.loads(next(item for item in command if item.startswith("features.multi_agent_v2=")))
        mode = feature["features"]["multi_agent_v2"]
        assert mode["enabled"] is True and mode["disable_native_tools"] is True
        assert "no local concurrency slots" in mode["root_agent_usage_hint_text"]
        assert mode["multi_agent_mode_hint_text"] == _DELEGATION_GUIDANCE
        config = tomllib.loads(next(item for item in command if item.startswith("mcp_servers.mac=")))
        expected = {"list_agents", "delegate_tasks"}
        if enable_check:
            expected.add("verify_shell")
        if writer and sandbox == "workspace-write":
            expected.add("write_file")
        assert config["mcp_servers"]["mac"]["tools"] == {
            name: {"approval_mode": "approve"} for name in expected
        }


@pytest.mark.asyncio
async def test_mcp_nested_writers_share_only_declared_files(root_context):
    copies = []

    async def run(name, worktree, mcp_endpoint, task_prompt, **kwargs):
        copies.append(worktree)
        if task_prompt == "Perform outer":
            (worktree / "a.py").write_text("parent\n")
            denied = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("bad", name, "b.py")])
            assert denied["isError"]
            read = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("read", name)])
            assert json.loads(read["content"][0]["text"])["results"][0]["message"] == "parent"
            await _worker_call(mcp_endpoint, "delegate_tasks", action="start", tasks=[_job("part", name, "a.py")])
            sub = await _worker_call(mcp_endpoint, "delegate_tasks", action="result", task_name="part", wait_seconds=5)
            result = json.loads(sub["content"][0]["text"])["results"][0]
            assert result["success"] and "-parent\n+part" in result["patch"]
            assert (worktree / "a.py").read_text() == "parent\n"
            receipt = await _worker_call(mcp_endpoint, "delegate_tasks", action="apply", task_name="part",
                                         patch_id=result["patch_id"])
            assert json.loads(receipt["content"][0]["text"])["application"] == "applied"
            assert (worktree / "a.py").read_text() == "part\n" and not (workspace / "a.py").exists()
            (worktree / "a.py").write_text("integrated\n")
        elif task_prompt == "Perform read":
            return (worktree / "a.py").read_text().strip()
        else:
            assert (worktree / "a.py").read_text() == "parent\n"
            (worktree / "a.py").write_text("part\n")
        return "done"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    result = await send("write", _job("outer", "codex", "a.py"))
    assert result["success"] and "+integrated" in result["results"][0]["patch"], result
    assert len(set(copies)) == 2 and not (workspace / "a.py").exists()


@pytest.mark.asyncio
async def test_mcp_explicit_access_and_scoped_file_edit(root_context):
    from jsonschema import ValidationError

    session, _ = root_context
    assert AgentSession.model_fields["access"].is_required()
    calls = []

    async def run(name, task_prompt, worktree, mcp_endpoint, **kwargs):
        calls.append((name, task_prompt))

        async def edit(path, content, **extra):
            response = await _worker_call(mcp_endpoint, "write_file", path=path, content=content, **extra)
            return not response["isError"]

        assert not await edit("other", "no")
        if task_prompt == "Perform edit":
            assert worktree != workspace
            assert await edit("dir/new", "first\n")
            assert not await edit("dir/new", "bad", old_text="missing")
            assert await edit("dir/new", "second", old_text="first")
            assert await edit("file", "after", old_text="before")
        else:
            assert not await edit("file", "no")
        return "ok"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    (workspace / "file").write_text("before\n")
    missing = _job("missing", "claude_code")
    del missing["access"]
    with pytest.raises(ValidationError, match="access"):
        await send("invalid", _job("read", "claude_code"), missing, action="start")
    assert not calls and not session.exec(select(AgentSession)).all()
    assert (await send("r", _job("read", "claude_code")))["success"]
    reply = await send("w", _job("edit", "claude_code", "dir/new", "file"))
    assert reply["success"], reply
    patch = reply["results"][0]["patch"]
    assert "+second" in patch and "+after" in patch
    assert (workspace / "file").read_text() == "before\n" and not (workspace / "dir").exists()
    assert calls == [("claude_code", "Perform read"), ("claude_code", "Perform edit")]


@pytest.mark.parametrize("attempt", [0, 1, 17])
def test_mcp_restart_requires_unfinished_interruption(attempt):
    row = AgentSession(status="failed", result={"interrupted": True, "resume": {"attempt": attempt, "expires": 1200}})
    original = row.result
    assert delegation.restartable(row)
    for changes in (
        {"cancelled": True}, {"success": False}, {"success": True}, {"execution_success": True},
        {"timeout_limit_seconds": 10}, {"interrupted": False}, {"resume": None},
        {"resume": {"attempt": 0}}, {"resume": {"expires": 1200}}, {"resume": {"attempt": -1, "expires": 1200}},
    ):
        row.result = {**original, **changes}
        assert not delegation.restartable(row), changes
    row.status, row.result = "completed", original
    assert not delegation.restartable(row)


def test_mcp_restart_dispatch_budget(monkeypatch):
    monkeypatch.setattr(delegation, "time", lambda: 1100)
    monkeypatch.setattr(delegation, "monotonic", lambda: 100)
    budget = delegation.restart_dispatch_budget
    prior = {"attempt": 0, "started": 200, "interrupted_at": 1000, "expires": 1200}
    # The service cap charges 800s of work, excluding 100s of known downtime.
    first = budget(prior, 1000, 1200, None)
    assert first["expires"] == 1500 and first["attempt"] == 1
    assert budget(prior, 1000, 1200, 137)["expires"] == 1137
    # Old records and crashes have no reliable stop time.
    assert budget({"expires": 1200}, 1000, 1200, None)["expires"] == 1400
    assert budget({"expires": 1200}, 1000, 1000, None)["expires"] == 1200
    with pytest.raises(ValueError, match="超时"):
        budget({**prior, "expires": 1100}, 1000, 1200, None)
    with pytest.raises(ValueError, match="当前时限"):
        budget(prior, 1000, 900, None)
    with pytest.raises(ValueError, match="父任务"):
        budget(prior, 1000, 1200, 100)
    assert prior["attempt"] == 0 and prior["expires"] == 1200
    # A second planned restart charges only the additional 100s of work.
    monkeypatch.setattr(delegation, "time", lambda: 1300)
    second = budget({**first, "interrupted_at": 1200}, 1000, 1200, None)
    assert second["attempt"] == 2 and second["expires"] == 1600
    assert "interrupted_at" not in second
    # A crash after that must not reset the total or reuse the previous stop time.
    monkeypatch.setattr(delegation, "time", lambda: 1400)
    assert budget(second, 1000, 1200, None)["expires"] == 1600
    with pytest.raises(ValueError, match="已无续跑时间"):
        budget(second, 1000, 1000, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("graceful,times_out", [(True, False), (False, False), (True, True)])
async def test_mcp_resume_bound_jobs(root_context, graceful, times_out, monkeypatch):
    from mac_system.core.root_sessions import recover_interrupted_external_agents, recover_interrupted_native_turns

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "delegation_batch_limit": "off" if graceful else 6}
    session.commit()
    started = asyncio.Event()
    calls = []
    engine.settings.agent_timeout_seconds = 1200
    timing = "原时限 540 秒 · 恢复时还剩 62 秒 · 续跑时限 540 秒"

    async def run(name, task_prompt, task_id, mcp_endpoint, **kwargs):
        calls.append((name, task_prompt, task_id))
        if task_prompt == "Perform done":
            assert not (await _worker_call(mcp_endpoint, "write_file", path="old", content="patch\n"))["isError"]
        elif task_prompt == "Perform work":
            listing = await _worker_call(mcp_endpoint, "list_agents")
            left = json.loads(listing["content"][0]["text"])["remaining_tasks_in_batch"]
            assert left == (None if graceful else 3)
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            assert timing in root_agent_module._collaboration_summary(engine._progress[project.id])
            if times_out:
                raise asyncio.TimeoutError()
            assert not (await _worker_call(mcp_endpoint, "write_file", path="new", content="resumed\n"))["isError"]
        else:
            await asyncio.Event().wait()
        return "ok"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    old = engine.store.begin_turn(project.id, user_request="do work").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    owned = set()
    _, dispatch = engine._delegation_tools(project)

    async def request(call_id, **args):
        return await dispatch.handler(args, ToolContext("thread", "turn", call_id, dispatch.name, owned))

    await request("launch", action="start", tasks=[_job("done", "claude_code", "old"),
                  {**_job("work", "claude_code", "new"), "timeout_seconds": 540}, _job("stop", "codex")])
    await asyncio.wait_for(started.wait(), 5)
    assert (await request("collect", action="result", task_name="done", wait_seconds=5))["success"]
    await request("stop", action="cancel", task_name="stop")
    assert (await request("collect-stop", action="result", task_name="stop", wait_seconds=5))["status"] == "cancelled"
    (workspace / "old").write_text("local edit\n")
    session.expire_all()
    job = engine.store.get_agent(project.id, "work")
    running, task_id = job.result, job.id
    assert job.status == "running" and running["resume"]["round"] == old
    monkeypatch.setattr(root_agent_module, "time", lambda: running["resume"]["expires"] - 62)
    monkeypatch.setattr(delegation, "time", root_agent_module.time)
    handle = root_agent_module._RootHandle(None, asyncio.get_running_loop(), "codex", shutdown_round_id=old)
    monkeypatch.setitem(root_agent_module._ROOT_THREADS, project.id, handle)
    for task in owned:
        task.cancel()
    await asyncio.gather(*owned, return_exceptions=True)
    session.expire_all()
    if graceful:
        assert job.result.get("interrupted") and not job.result.get("cancelled")
        engine.store.finish_active_history_round(project.id, status="interrupted")
        engine.store.set_turn(project.id, turn_id=None, status="idle")
        assert engine.store.mark_shutdown_interrupted_for_recovery(project.id, old)
    else:
        # Restore the committed mid-execution image that survives a hard exit.
        job.status, job.result = "running", running
        session.commit()
        assert recover_interrupted_external_agents(session) == [task_id]
    monkeypatch.delitem(root_agent_module._ROOT_THREADS, project.id)
    recover_interrupted_native_turns(session)
    assert engine.store.ensure(project.id).restart_recovery_pending
    new = engine.store.begin_turn(project.id, user_request="do work", request_origin="system_recovery").active_history_round_id
    assert (old != new) == graceful
    for thread, history in (("other", new), ("thread", "other")):
        unrelated = delegation.DispatchRecovery(thread, history)
        engine._delegation_tools(project, recovery=unrelated)
        assert "all unfinished deliverables within your assignment" in unrelated.prompt
        assert "action=result" not in unrelated.prompt and "claude_code" not in unrelated.prompt
        assert unrelated.restore is None
    recovery = delegation.DispatchRecovery("thread", new)
    _, restored = engine._delegation_tools(project, recovery=recovery)
    assert "work" in recovery.prompt and "claude_code" in recovery.prompt
    assert "Do not start duplicates" in recovery.prompt
    engine._turn_timings[project.id] = root_agent_module._TurnTiming(
        0, 0, history_round_id=new, root_thread_id="thread", dispatch_recovery=recovery)
    ctx = ToolContext("thread", "turn2", "result", restored.name)

    async def collect(name):
        return await restored.handler(dict(action="result", task_name=name, wait_seconds=5), ctx)

    before = list(calls)
    try:
        await engine._on_event(project.id, AgentEvent("turn/started", "thread", "turn2"))
        recovery.start("thread", "turn2")
        reply = await collect("work")
        assert "completion_notices" not in reply
        if times_out:
            assert reply["status"] == "failed" and reply["results"][0]["error"] == "Task deadline exceeded"
        else:
            assert reply["status"] == "completed" and "+resumed" in reply["results"][0]["patch"], reply
        final = root_agent_module._collaboration_summary(engine._progress[project.id], final=True)
        assert timing in final
        if times_out:
            assert "超时 · work · " + timing in final
        assert (await collect("stop"))["status"] == "cancelled"
        conflict = await collect("done")
        assert conflict["status"] == "conflict" and conflict["results"][0]["patch"] is None
        assert conflict["results"][0]["application"] == "unconfirmed"
        assert calls == [*before, ("claude_code", "Perform work", task_id)]
        session.expire_all()
        assert job.result["resume"]["attempt"] == 1 and job.access == "workspace_write"
        assert job.result["resume"]["limit_seconds"] == 540
        if times_out:
            assert job.result["timeout_limit_seconds"] == 540
        assert not (workspace / "new").exists()
    finally:
        await recovery.close()


def test_mcp_read_only_recovery_reuses_only_available_results():
    prompt = delegation.recovery_job_prompt
    review = AgentSession(task_name="audit", provider="codex", access="read_only", status="completed",
                          result={"success": True, "message": "review rejected PRIVATE_DETAIL"})
    text = prompt([review], fresh_copy=False)
    assert "Collect these existing jobs" not in text and '["audit", "codex"]' in text
    assert "missing, incomplete or uncertain" in text and "Never infer approval" in text
    assert "PRIVATE_DETAIL" not in text
    assert "Collect these existing jobs" in prompt([review], fresh_copy=True)
    for fields in ({"status": "running"}, {"status": "failed"}, {"access": "workspace_write"},
                   {"result": {"success": True}}, {"result": {"success": False, "message": "failed"}}):
        pending = review.model_copy(update=fields)
        assert "Collect these existing jobs" in prompt([pending], fresh_copy=False)


@pytest.mark.asyncio
async def test_mcp_patch_receipts_survive_restart(root_context):
    from mac_system.core.agent_history import render_agent_history

    session, engine = root_context
    project = session.get(Project, "proj-root")
    calls = []

    async def run(name, task_prompt, worktree, **kwargs):
        path = task_prompt.split()[-1]
        calls.append(path)
        (worktree / path).write_text("proposal\n")
        if path == "blocked":
            (workspace / path).write_text("local\n")
        return "worker claims applied"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    history = engine.store.begin_turn(project.id, user_request="write").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    await send("start", _job("edit", "codex", "edit", "unused"),
               _job("blocked", "claude_code", "blocked"), action="start")
    first = await send("collect", action="result", task_name="edit", wait_seconds=5)
    assert first["integration"]["status"] == "needs_validation"
    assert "_target" not in str(first) and "_receipt" not in str(first)
    blocked = await send("first", action="result", task_name="blocked", wait_seconds=5)
    assert blocked["status"] == "conflict" and "application" not in blocked["results"][0]
    session.expire_all()
    row = engine.store.get_agent(project.id, "edit")
    end = row.updated_at
    assert list(row.result["patch_target"]) == ["edit"]
    subprocess.run(["git", "apply", "-"], cwd=workspace, check=True, text=True,
                   input=first["results"][0]["patch"])
    (workspace / "unused").write_text("generated later")
    engine.store.set_turn(project.id, turn_id="turn2", status="running")

    async def restored_result(task_name, previous=None):
        recovery = delegation.DispatchRecovery("thread", history)
        _, tool = engine._delegation_tools(project, recovery=recovery)
        assert '["blocked", "claude_code"]' in recovery.prompt
        assert ('["edit", "codex"]' in recovery.prompt) == (previous is None)
        if previous:
            assert f'["edit", "{previous}"]' in recovery.prompt
        try:
            recovery.start("thread", "turn2")
            result = await tool.handler(dict(action="result", task_name=task_name),
                                        ToolContext("thread", "turn2", "result", tool.name))
            assert result["results"][0]["patch"] is None and "_target" not in str(result)
            return result
        finally:
            await recovery.close()

    applied = await restored_result("edit")
    assert applied["success"] and applied["integration"]["status"] == "applied"
    assert applied["results"][0]["application"] == "applied"
    assert "已确认应用" in render_agent_history(session, project.id)
    session.refresh(row)
    prompt = delegation.recovery_job_prompt
    assert "action=result" not in prompt([row], fresh_copy=False)
    assert '["edit", "codex"]' in prompt([row], fresh_copy=True)
    legacy = row.model_copy(update={"result": {**row.result, "patch_target": None}})
    assert '["edit", "codex"]' in prompt([legacy], fresh_copy=False)
    (workspace / "edit").write_text("next version")
    changed = await restored_result("edit", "applied")
    assert changed["results"][0]["application"] == "applied_changed"
    assert changed["results"][0]["conflicts"] == ["edit"]
    (workspace / "edit").unlink()
    assert (await restored_result("edit", "applied_changed"))["results"][0]["application"] == "applied_changed"
    refused = await restored_result("blocked", "applied_changed")
    assert refused["results"][0]["conflict_reason"] == "source_changed"
    assert refused["results"][0]["conflicts"] == ["blocked"]
    assert (workspace / "blocked").read_text() == "local\n"
    session.refresh(row)
    assert row.updated_at == end and "曾确认已应用" in row.latest_message
    assert sorted(calls) == ["blocked", "edit"]
    stats = render_agent_history(session, project.id, stats=True)
    assert "冲突，成果未采纳 1" in stats and "曾确认已应用，现状待核对 1" in stats


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_mcp_whole_outcomes_overlap_local_work(root_context, resumed):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    ready = set()
    calls = []
    both_started, local_done = asyncio.Event(), asyncio.Event()

    async def run(name, task_prompt, system_prompt, **kwargs):
        assert "Batch ready, uncovered whole deliverables first" in system_prompt
        calls.append(task_prompt)
        if task_prompt == "Perform web":
            return "web verified"
        ready.add(task_prompt)
        if len(ready) == 2:
            both_started.set()
        await local_done.wait()
        return task_prompt + " verified"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    if resumed:
        history = engine.store.begin_turn(
            project.id, user_request="Verify web, desktop and mobile independently for one report."
        ).active_history_round_id
        engine.store.set_turn(project.id, turn_id="turn", status="running")
        await send("web", _job("web", "codex"), action="start")
        assert (await send("done", action="result", task_name="web", wait_seconds=5))["success"]
        engine.store.set_turn(project.id, turn_id="turn2", status="running")
        recovery = delegation.DispatchRecovery("thread", history)
        _, dispatch = engine._delegation_tools(project, recovery=recovery)
        assert "all unfinished deliverables within your assignment" in recovery.prompt
        assert "before splitting one" in recovery.prompt and '["web", "codex"]' in recovery.prompt
        recovery.start("thread", "turn2")

        def send(call_id, *tasks, **options):
            if tasks:
                options["tasks"] = list(tasks)
            return dispatch.handler(options, ToolContext("thread", "turn2", call_id, dispatch.name))

    jobs = [_job("desktop", "claude_code"), _job("mobile", "codex")]
    try:
        await send("batch", *jobs, action="start")
        await asyncio.wait_for(both_started.wait(), 5)
        assert ready == {"Perform desktop", "Perform mobile"}
        if resumed:
            previous = await send("retrieve", action="result", task_name="web")
            assert "web verified" in str(previous["results"])
            assert calls.count("Perform web") == 1
    finally:
        local_done.set()
        if resumed:
            await recovery.close()
    for job in jobs:
        reply = await send("collect-" + job["task_name"], action="result",
                           task_name=job["task_name"], wait_seconds=5)
        assert reply["status"] == "completed"
        assert job["message"] + " verified" in str(reply["results"])


@pytest.mark.asyncio
async def test_mcp_batch_results_and_applied_receipts(root_context):
    from jsonschema import ValidationError

    session, engine = root_context

    async def run(name, task_prompt, worktree, **kwargs):
        path = task_prompt.split()[-1]
        if path != "review":
            (worktree / path).write_text("proposal\n")
        return "checks passed for " + path

    workspace, _, _ = _dispatch_fixture(root_context, "codex", run)
    _, dispatch = engine._delegation_tools(session.get(Project, "proj-root"))
    owned = set()
    ctx = ToolContext("thread", "turn", "launch", dispatch.name, owned)
    jobs = [_job("a", "codex", "a"), _job("b", "claude_code", "b"),
            _job("c", "codex", "c"), _job("review", "new_worker")]
    await dispatch.handler({"action": "start", "tasks": jobs}, ctx)
    await asyncio.wait_for(asyncio.gather(*owned), 5)

    def collect(**options):
        return dispatch.handler({"action": "result", **options}, ctx)

    names = ["b", "review", "a", "c"]
    for invalid in ([], ["a", "a"]):
        with pytest.raises(ValidationError):
            await collect(task_names=invalid)
    for extra in ({"task_name": "a"}, {"wait_seconds": 0}, {"tasks": jobs}, {"action": "cancel"}):
        with pytest.raises(ValueError, match="task_names"):
            await collect(task_names=names, **extra)
    with pytest.raises(ValueError, match="Unknown task_name"):
        await collect(task_names=["a", "unknown"])
    with pytest.raises(ValueError, match="not active for this session"):
        await dispatch.handler({"action": "result", "task_names": names},
                               ToolContext("thread", "other", "lookup", dispatch.name))
    assert engine.store.get_agent("proj-root", "a").result["patch_target"] == {}
    first = await collect(task_names=names)
    assert "completion_notices" not in first
    assert [item["task_name"] for item in first["tasks"]] == names
    b, review, a, c = first["tasks"]
    assert review["results"][0]["message"] == "checks passed for review"
    assert c["integration"]["status"] == "needs_validation" and not (workspace / "c").exists()
    for item in (a, b):
        subprocess.run(["git", "apply", "-"], cwd=workspace, check=True, text=True,
                       input=item["results"][0]["patch"])
    (workspace / "c").write_text("local\n")
    confirmed = await collect(task_names=["a", "b"])
    assert confirmed == {"tasks": [{"task_name": name, "status": "completed", "success": True,
                                    "application": "applied"} for name in ("a", "b")]}
    details = [await collect(task_name=name) for name in ("a", "b")]
    assert details[0]["results"][0]["message"] == "checks passed for a"
    assert all(item["integration"]["status"] == "applied" for item in details)
    short = len(json.dumps(confirmed))
    full = sum(len(json.dumps(item)) for item in details)
    print(f"Applied receipts, JSON characters: two single results {full}, grouped {short}")
    assert short < full
    with delegation.claim_writes(workspace, [{"claim_id": "other", "write_paths": ["b"]}],
                                        delegation.DispatchScope(delegation.DispatchBudget())):
        busy, ok = (await collect(task_names=["b", "a"]))["tasks"]
        assert busy["status"] == "collection_error" and "conflict" in busy["error"]
        assert ok == confirmed["tasks"][0]
    (workspace / "b").write_text("changed\n")
    unchanged, changed, conflict = (await collect(task_names=["a", "b", "c"]))["tasks"]
    assert unchanged == confirmed["tasks"][0]
    assert changed["results"][0]["application"] == "applied_changed"
    assert conflict["status"] == "conflict" and conflict["results"][0]["conflict_reason"] == "source_changed"
    assert (workspace / "c").read_text() == "local\n"


@pytest.mark.asyncio
async def test_mcp_background_independent_results_cancel_and_recheck(root_context):
    session, _ = root_context
    entered, stopped = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(name, task_prompt, worktree, **kwargs):
        calls.append(task_prompt)
        if task_prompt == "Perform slow":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        if task_prompt == "Perform fast":
            await entered.wait()
            (worktree / "fast").write_text("proposal\n")
        if task_prompt == "Perform new":
            (worktree / "slow").write_text("replacement\n")
        return task_prompt

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    batch = [_job("slow", "new_worker", "slow"), _job("fast", "codex", "fast")]
    start = await send("start", *batch, action="start")
    assert [item["task_name"] for item in start["tasks"]] == ["slow", "fast"]
    assert await send("start", *batch, action="start") == start
    try:
        fast = await send("collect", action="result", task_name="fast", wait_seconds=5)
        assert fast["status"] == "completed" and "+proposal" in fast["results"][0]["patch"]
        replies = await asyncio.wait_for(send("group", action="result", task_names=["slow", "fast"]), 5)
        pending, ready = replies["tasks"]
        assert pending["task_name"] == "slow" and pending["status"] == "running"
        assert ready == fast
        assert not stopped.is_set()
        assert (await send("slow?", action="status", task_name="slow"))["status"] == "running"
        assert (await send("poll", action="result", task_name="slow"))["status"] == "running"
        poll = asyncio.create_task(send("wait", action="result", task_name="slow", wait_seconds=10))
        await asyncio.sleep(0)
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
        assert not stopped.is_set()
        with pytest.raises(ValueError, match="conflict"):
            await send("overlap", _job("other", "codex", "slow"), action="start")
        (workspace / "fast").write_text("local\n")
        stale = await send("again", action="result", task_name="fast")
        assert stale["status"] == "conflict" and stale["results"][0]["patch"] is None
        assert await send("summary", action="status", task_name="fast") == {
            "task_name": "fast", "status": "conflict"}
        grouped = await send("busy", action="result", task_names=["slow", "fast"])
        assert grouped["tasks"][1]["results"][0]["conflict_reason"] == "source_changed"
        assert "应用情况待核对" in session.exec(select(AgentSession).where(
            AgentSession.task_name == "fast")).one().latest_message
        assert len(calls) == 2 and (workspace / "fast").read_text() == "local\n"
    finally:
        await send("stop", action="cancel", task_name="slow")
        cancelled = await send("end", action="result", task_name="slow", wait_seconds=5)
    assert stopped.is_set() and cancelled["status"] == "cancelled"
    assert (await send("reuse", _job("new", "codex", "slow")))["success"]


@pytest.mark.asyncio
async def test_mcp_background_reservations_are_atomic_even_before_start(root_context):
    calls = []

    async def run(name, task_prompt, **kwargs):
        calls.append(task_prompt)
        (kwargs["worktree"] / "file.py").write_text("replacement\n")
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "claude_code", run)
    job = _job("writer", "codex", "file.py")
    with pytest.raises(ValueError, match="conflict"):
        await send("bad", job, _job("duplicate", "codex", "FILE.py"), action="start")
    await send("launch", job, action="start")
    with pytest.raises(ValueError, match="already used"):
        await send("reuse", job, action="start")
    assert (await send("stop", action="cancel", task_name="writer"))["status"] == "cancelling"
    assert (await send("result", action="result", task_name="writer", wait_seconds=2))["status"] == "cancelled"
    assert (await send("after", _job("replacement", "codex", "file.py")))["success"]
    assert calls == ["Perform replacement"]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
async def test_mcp_waiting_workers_release_pool_connections(root_context):
    session, _ = root_context
    db = session.get_bind()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(name, mcp_endpoint, **kwargs):
        calls.append(name)
        if name == "codex":
            started = await _worker_call(mcp_endpoint, "delegate_tasks", action="start",
                                         tasks=[_job("child", "new_worker")])
            assert not started["isError"]
            reply = await _worker_call(mcp_endpoint, "delegate_tasks", action="result",
                                       task_name="child", wait_seconds=5)
            return json.loads(reply["content"][0]["text"])["results"][0]["message"]
        entered.set()
        await release.wait()
        return "verified"

    _, _, send = _dispatch_fixture(root_context, "dsh", run)
    baseline = db.pool.checkedout()
    await send("launch", _job("parent", "codex"), action="start")
    try:
        await asyncio.wait_for(entered.wait(), 5)
        held = db.pool.checkedout()
        with Session(db) as reader:
            running = {row.task_name: row.status for row in reader.exec(select(AgentSession))}
    finally:
        release.set()
        result = await send("collect", action="result", task_name="parent", wait_seconds=10)
    assert held == baseline
    assert running == {"parent": "running", "child": "running"}
    assert result["status"] == "completed" and result["results"][0]["message"] == "verified"
    assert (await send("again", action="result", task_name="parent"))["status"] == "completed"
    assert calls == ["codex", "new_worker"]
    with Session(db) as reader:
        assert {row.task_name: row.status for row in reader.exec(select(AgentSession))} == {
            "parent": "completed", "child": "completed"
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_close", [False, True])
async def test_mcp_background_child_ownership_and_shutdown(root_context, cancel_during_close):
    started, cleaned = asyncio.Event(), asyncio.Event()
    closing, release = asyncio.Event(), asyncio.Event()
    endpoints = []

    async def run(name, task_prompt, mcp_endpoint, **kwargs):
        endpoints.append(mcp_endpoint["url"])
        if task_prompt == "Perform parent":
            reply = await _worker_call(mcp_endpoint, "delegate_tasks", action="start",
                                       tasks=[_job("child", "new_worker"), _job("independent", "dsh")])
            assert not reply["isError"]
            assert json.loads(reply["content"][0]["text"])["completion_delivery"] == "next_mcp_reply"
            await asyncio.wait_for(started.wait(), 5)
            denied = await _worker_call(mcp_endpoint, "delegate_tasks", action="cancel", task_name="parent")
            assert denied["isError"]
            with pytest.raises(ValueError, match="Unknown task_name"):
                await send("wrong", action="cancel", task_name="child")
            collected = await _worker_call(mcp_endpoint, "delegate_tasks", action="result",
                                           task_name="independent", wait_seconds=5)
            assert json.loads(collected["content"][0]["text"])["results"][0]["message"] == "ok"
            return "parent finished"
        if task_prompt == "Perform child":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                cleaned.set()
        return "ok"

    _, _, send = _dispatch_fixture(root_context, "dsh", run)
    await send("launch", _job("parent", "codex"), action="start")
    try:
        await asyncio.wait_for(closing.wait(), 5)
        if cancel_during_close:
            cancel = await send("cancel", action="cancel", task_name="parent")
            assert cancel["status"] == "cancelling"
            await asyncio.sleep(0)
    finally:
        release.set()
    parent = await send("collect", action="result", task_name="parent", wait_seconds=10)
    assert parent["status"] == ("cancelled" if cancel_during_close else "completed"), parent
    assert cleaned.is_set()
    async with httpx.AsyncClient(trust_env=False) as client:
        for endpoint in endpoints:
            with pytest.raises(httpx.ConnectError):
                await client.get(endpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex", "test_agent"])
async def test_agent_history_native_turns_and_reused_threads(root_context, provider):
    from mac_system.core.agent_history import render_agent_history
    from mac_system.models import AgentTurnRecord

    session, engine = root_context
    project = "proj-root"
    if provider == "test_agent":
        engine.lead_runtime_registry.register(
            provider, lambda ctx: None, display_name="Custom",
            capabilities=LeadCapabilities(cumulative_usage=True, native_children=True),
        )
    engine.store.ensure(project, provider=provider)
    engine.store.set_native_thread(project, "root-thread")
    timing = engine._turn_timings[project] = _TurnTiming(
        scheduled=1, run_started=1, root_thread_id="root-thread", provider=provider,
    )
    engine._update_progress(project, label="并行处理")

    async def emit(kind, turn_id, thread="child-a", **payload):
        await engine._on_event(project, AgentEvent(kind, thread, turn_id, payload))

    await emit("item/completed", "r", "root-thread", item={
        "type": "subAgentActivity", "kind": "started", "agentThreadId": "child-a",
        "agentPath": "/root/check",
    })
    await emit("item/completed", "r", "root-thread", item={
        "type": "collabAgentToolCall", "tool": "spawnAgent", "receiverThreadIds": ["child-a"],
        "prompt": "检查文档 token=HIDDEN", "status": "completed",
    })
    for turn, total in (("one", 300), ("two", 450)):
        await emit("turn/started", turn, turn={"id": turn})
        await emit("item/completed", turn, item={
            "type": "agentMessage", "phase": "commentary", "text": "核对" + turn,
        })
        await emit("item/completed", turn, item={
            "type": "commandExecution", "aggregatedOutput": "原始工具输出",
        })
        await emit("thread/tokenUsage/updated", turn, tokenUsage={"total": {"totalTokens": total}})
        await emit("item/completed", turn, item={
            "type": "agentMessage", "phase": "final_answer", "text": "结论" + turn + " access_token=HIDDEN",
        })
        for _ in range(2):
            await emit("turn/completed", turn, turn={"id": turn, "status": "completed"})
    assert timing.token_latest is None
    assert "检查文档" not in str(timing.profile(status="completed", turn_id="r"))
    assert session.exec(select(ProjectHistoryRound)).all() == []
    with Session(session.get_bind()) as fresh:
        tasks = fresh.exec(select(AgentTurnRecord).order_by(AgentTurnRecord.turn_id)).all()
        assert {t.provider for t in tasks} == {provider}
        assert [(t.turn_id, t.tokens) for t in tasks] == [("one", 300), ("two", 150)]
        title = engine.lead_runtime_registry.display_name(provider)
        assert f"{title} 子 Agent" in _progress_card_body(engine._progress[project])
        assert "检查文档" in tasks[0].objective and tasks[1].objective == "首条进度 · 核对two"
        history = render_agent_history(fresh, project)
        assert "结论one" in history and "结论two" in history and "/root/check" in history
        assert "HIDDEN" not in str(tasks) and "原始工具输出" not in str(tasks)
        assert "450 Token" in render_agent_history(fresh, project, stats=True)


def test_agent_history_legacy_patch_has_no_delivery_evidence(root_context):
    from mac_system.core.agent_history import render_agent_history

    session, engine = root_context
    project = "proj-root"
    row = AgentSession(id="old", task_name="old", provider="codex", project_id=project,
                       root_agent_session_id=engine.store.ensure(project).id, access="workspace_write",
                       objective="write", status="conflict", latest_message="成果未采纳",
                       result=dict(integration="conflict", conflict_reason="source_changed", patch="secret patch"))
    session.add(row)
    session.commit()
    for stats in (False, True):
        page = render_agent_history(session, project, stats=stats)
        assert "应用情况待核对" in page and "未采纳" not in page and "secret patch" not in page
    assert row.result["integration"] == "conflict" and row.latest_message == "成果未采纳"


def test_agent_history_legacy_rounds_and_conflict_stats(root_context):
    from datetime import datetime, timedelta
    from mac_system.core.agent_history import render_agent_history
    from mac_system.models import AgentSession, EventLog

    session, engine = root_context
    project = "proj-root"
    start = datetime(2026, 1, 1)
    root = engine.store.ensure(project)
    for i, mark in enumerate(["conflict", "needs_validation", "pending", "interrupted", None]):
        session.add(AgentSession(
            id=f"job-{i}", task_name=f"task-{i}", provider="claude_code", project_id=project,
            root_agent_session_id=root.id, access="read_only", objective="核对数据 @all <at id=all> token=HIDDEN",
            status="failed" if mark is None else "completed",
            latest_message="同文件修改" if i == 0 else "内部日志",
            result={"integration": mark, "message": "候选已生成" if mark else "内部日志",
                    "cost": {"total_tokens": 1000, "estimated_cost_usd": 0.125} if i < 2 else {}},
            created_at=start + timedelta(seconds=i), updated_at=start + timedelta(seconds=i+10),
        ))
    session.add(ProjectHistoryRound(
        id="legacy", project_id=project, sequence=1, native_turn_id="historical",
        user_instructions=[{"text": "原始请求"}], report_content="已交付", report_status="completed",
        started_at=start - timedelta(minutes=1), completed_at=start,
    ))
    for p, tokens in [(project, 321), ("foreign", 888)]:
        session.add(EventLog(project_id=p, level="INFO", message="Root turn performance",
                             meta={"profile_type": "root_turn_timing", "turn_id": "historical",
                                   "token_usage": {"totalTokens": tokens}}))
    session.commit()
    page = render_agent_history(session, project)
    for fragment in ("冲突，成果未采纳", "同文件修改", "待应用和验证", "检查中断", "待冲突检查",
                     "执行失败", "10.0 秒", "1,000 Token", "$0.125000", "金额未报", "/agents history 2"):
        assert fragment in page
    for fragment in ("HIDDEN", "原始请求", "<at", "@all", "内部日志"):
        assert fragment not in page
    second = render_agent_history(session, project, page=2)
    assert "原始请求" in second and "已交付" in second and "321 Token" in second
    assert "助手未记录" in second and "888" not in second
    stats = render_agent_history(session, project, stats=True)
    assert "2,000 Token" in stats and "$0.250000（2/5 项）" in stats
    assert "冲突，成果未采纳 1" in stats and "321 Token" in stats and "888" not in stats
    assert "暂无任务记录" in render_agent_history(session, "foreign")


@pytest.mark.asyncio
async def test_mcp_writer_verifies_corrected_export_before_return(root_context):
    from mac_system.agents.runtime import CodexRuntime
    from mac_system.agents.verification_shell import AVAILABLE
    if not AVAILABLE:
        pytest.skip("requires macOS sandbox-exec")
    _, engine = root_context
    checks = []

    async def run(name, worktree, mcp_endpoint, system_prompt, **kwargs):
        assert mcp_endpoint["verify_shell"] and "verify_shell" in system_prompt
        assert "rerun affected checks" in system_prompt and "skipped or blocked" in system_prompt
        assert mcp_endpoint["write_file"]
        for value in ("wrong", "correct"):
            edited = await _worker_call(mcp_endpoint, "write_file", path="export.py", content=f"print({value!r})\n")
            assert not edited["isError"]
            result = await _worker_call(mcp_endpoint, "verify_shell", command=(
                'set -e; test ! -e "$TMPDIR/out"; python3 export.py > "$TMPDIR/out"; '
                'grep -qx correct "$TMPDIR/out"'))
            checks.append(json.loads(result["content"][0]["text"])["exit_code"])
        return "export checked"

    workspace, _, send = _dispatch_fixture(root_context, "claude_code", run)
    engine.runtime.providers["codex"].delegation_tools = CodexRuntime.delegation_tools
    reply = await send("export", {**_job("export", "codex", "export.py"), "requires": ["shell"]})
    assert reply["success"], reply["results"][0].get("error")
    assert checks == [1, 0]
    patch = reply["results"][0]["patch"]
    assert "correct" in patch and "wrong" not in patch and "TMPDIR" not in patch
    assert not (workspace / "export.py").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("writer,shell,available", [(False, True, True), (True, False, True), (True, True, False)])
async def test_mcp_native_worker_gets_no_unrequested_verifier(root_context, monkeypatch, writer, shell, available):
    from mac_system.agents import verification_shell
    monkeypatch.setattr(verification_shell, "AVAILABLE", available)
    _, engine = root_context

    async def run(name, mcp_endpoint, system_prompt, worktree, **kwargs):
        assert not mcp_endpoint.get("verify_shell") and "verify_shell" not in system_prompt
        assert bool(mcp_endpoint.get("write_file")) == writer
        assert ("rerun affected checks" in system_prompt) == writer
        denied = await _worker_call(mcp_endpoint, "verify_shell", command="true")
        assert denied["isError"]
        if writer:
            (worktree / "answer").write_text("result")
        return "done"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    engine.runtime.providers["new_worker"].delegation_tools = ("shell",)
    job = _job("check", "new_worker", *(["answer"] if writer else []))
    reply = await send("check", {**job, "requires": ["shell"] if shell else []})
    assert reply["success"], reply["results"][0].get("error")


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [False, True])
async def test_mcp_verification_shell(root_context, monkeypatch, writer):
    from mac_system.agents.runtime import ClaudeCodeRuntime
    from mac_system.agents.verification_shell import AVAILABLE
    if not AVAILABLE:
        assert "shell" not in ClaudeCodeRuntime.delegation_tools
        pytest.skip("requires macOS sandbox-exec")
    assert "shell" in ClaudeCodeRuntime.delegation_tools
    monkeypatch.setenv("MAC_MCP_TOKEN", "service-example")
    _, engine = root_context
    seen = []

    async def run(name, worktree, mcp_endpoint, **kwargs):
        assert worktree != workspace
        assert mcp_endpoint["verify_shell"] and "verify_shell" in kwargs["system_prompt"]
        assert not (worktree / ".env").exists()
        edited = await _worker_call(mcp_endpoint, "write_file", path="answer", content="edited")
        assert bool(edited.get("isError")) == (not writer)
        check = await _worker_call(mcp_endpoint, "verify_shell", command=(
            'set -e; test -z "$MAC_MCP_TOKEN"; echo tmp > "$TMPDIR/check"; '
            'python3 -c \'from pathlib import Path; print(Path("answer").read_text())\''))
        data = json.loads(check["content"][0]["text"])
        assert data["exit_code"] == 0, data
        assert data["output"].strip() == ("edited" if writer else "original")
        for command in ('echo bad > answer', f'cat "{workspace}/outside"', f'echo bad > "{workspace}/bad"',
                        """python3 -c 'import socket; socket.socket().bind(("127.0.0.1", 0))'"""):
            check = await _worker_call(mcp_endpoint, "verify_shell", command=command)
            data = json.loads(check["content"][0]["text"])
            assert data["exit_code"] != 0, (command, data)
        seen.append(worktree)
        return "checked"

    workspace, roster, send = _dispatch_fixture(root_context, "codex", run)
    worker = engine.runtime.providers["claude_code"]
    worker.delegation_tools = ClaudeCodeRuntime.delegation_tools
    worker.verification_via_mcp = ClaudeCodeRuntime.verification_via_mcp
    (workspace / "answer").write_text("original")
    (workspace / ".env").write_text("excluded")
    (workspace / "outside").write_text("outside")
    task = _job("verify", "claude_code", *(["answer"] if writer else []))
    reply = await send("one", {**task, "requires": ["shell"]})
    assert reply["success"], reply["results"][0].get("error")
    assert bool(reply["results"][0]["patch"]) == writer
    assert seen and not seen[0].exists()
    assert (workspace / "answer").read_text() == "original" and not (workspace / "bad").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,label", [
    ("write_blocked", "写入失败"), ("no_changes", "未交回"), ("empty_only", "仅新增空文件"),
    ("corrected", "待应用和验证"),
])
async def test_mcp_delivery_evidence_survives_restart(root_context, reason, label, monkeypatch):
    from mac_system.agents.runtime import CodexRuntime
    from mac_system.core.agent_history import render_agent_history

    session, engine = root_context
    project = session.get(Project, "proj-root")
    calls = []

    async def execute(**kwargs):
        calls.append(kwargs["task_prompt"])
        if reason == "empty_only":
            (kwargs["worktree"] / "draft").touch()
        if reason == "corrected":
            (kwargs["worktree"] / "draft").write_text("fixed")
        tool = "write_file" if reason in ("write_blocked", "corrected") else "verify_shell"
        event = dict(type="mcp_tool_call", server="mac", tool=tool, status="failed",
                     error={"message": "private error"}, arguments={"content": "private data"})
        events = [json.dumps({"type": "item.completed", "item": event})]
        tools = CodexRuntime(Path("codex")).parse_events(events)[1]
        assert "private" not in str(tools)
        return AgentRuntimeResult(True, None, [], "", None, tool_calls=tools, raw_result="All done")

    _, _, send = _dispatch_fixture(root_context, "codex", None)
    monkeypatch.setattr(engine.runtime, "execute", execute)
    history = engine.store.begin_turn(project.id, user_request="write").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    await send("start", _job("edit", "codex", "draft"), action="start")
    reply = await send("result", action="result", task_name="edit", wait_seconds=5)
    session.expire_all()
    row = engine.store.get_agent(project.id, "edit")
    assert row.result["execution_success"] and label in render_agent_history(session, project.id)
    assert label in root_agent_module._collaboration_summary(engine._progress[project.id], final=True)
    if reason == "corrected":
        assert reply["success"] and reply["results"][0]["patch_id"]
        return
    assert row.status == reply["status"] == "failed" and row.result["integration"] == reason
    assert not reply["success"] and reply["results"][0]["delivery"] == reason
    assert reply["results"][0]["patch"] is None
    assert all(secret not in str(row.result) for secret in ("private data", "private error"))
    assert reply["results"][0]["empty_files"] == (["draft"] if reason == "empty_only" else [])
    engine.store.set_turn(project.id, turn_id="turn2", status="running")
    recovery = delegation.DispatchRecovery("thread", history)
    _, tool = engine._delegation_tools(project, recovery=recovery)
    recovery.start("thread", "turn2")
    try:
        after = await tool.handler(dict(action="result", task_name="edit"),
                                   ToolContext("thread", "turn2", "get", tool.name))
        assert after == reply and len(calls) == 1
    finally:
        await recovery.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_mcp_apply_reviewed_patch_by_id(root_context, resumed):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    calls = []

    async def run(name, worktree, task_prompt, **kwargs):
        file = task_prompt.split()[-1]
        calls.append(file)
        if file != "reader":
            (worktree / file).write_text("proposed\n")
        return "checked"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    (workspace / "a").write_text("dirty\n")
    history = engine.store.begin_turn(project.id, user_request="edit").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    await send("start", _job("a", "codex", "a", "unused"), _job("b", "claude_code", "b"),
               _job("reader", "codex"), action="start")
    summary = await send("list", action="result", task_name="a", summary_only=True, wait_seconds=5)
    info = summary["results"][0]
    assert "patch" not in info and "patch_base" not in info and info["changed_files"] == ["a"]
    params = dict(action="apply", task_name="a", patch_id=info["patch_id"])
    with pytest.raises(ValueError, match="review"):
        await send("early", **params)
    await send("reader", action="result", task_name="reader", wait_seconds=5)
    with pytest.raises(ValueError, match="review"):
        await send("readonly", **{**params, "task_name": "reader"})
    b = await send("other", action="result", task_name="b", wait_seconds=5)
    with pytest.raises(ValueError, match="review"):
        await send("substitute", **{**params, "task_name": "b"})
    recovery = delegation.DispatchRecovery("thread", history)
    if resumed:
        engine.store.set_turn(project.id, turn_id="new", status="running")
        _, tool = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", "new")

        def send(key, **options):
            return tool.handler(options, ToolContext("thread", "new", key, tool.name))

        with pytest.raises(ValueError, match="review"):
            await send("stale", **{**params, "task_name": "b", "patch_id": b["results"][0]["patch_id"]})
    try:
        result = await send("full", action="result", task_names=["a", "b"])
        edit, other = [r["results"][0] for r in result["tasks"]]
        assert edit["patch_id"] == info["patch_id"] and "-dirty" in edit["patch"]
        with pytest.raises(ValueError, match="review"):
            await send("forged", **{**params, "patch_id": "a" * 64})
        with pytest.raises(ValueError, match="only"):
            await send("extra", **params, wait_seconds=0)
        assert (workspace / "a").read_text() == "dirty\n"
        with delegation.claim_writes(workspace, [{"claim_id": "parallel", "write_paths": ["a"]}],
                                            delegation.DispatchScope(delegation.DispatchBudget())):
            with pytest.raises(ValueError, match="conflict"):
                await send("busy", **params)
        receipt = await send("accept", **params)
        assert receipt["success"] and receipt["application"] == "applied" and "proposed" not in str(receipt)
        assert await send("repeat", **params) == receipt
        assert (workspace / "a").read_text() == "proposed\n"
        (workspace / "a").write_text("dirty\n")
        stale = await send("revert", **params)
        assert not stale["success"] and stale["application"] == "applied_changed"
        assert (workspace / "a").read_text() == "dirty\n"
        (workspace / "b").write_text("my concurrent edit")
        conflict = await send("drift", action="apply", task_name="b", patch_id=other["patch_id"])
        assert not conflict["success"] and conflict["conflicts"] == ["b"]
        assert (workspace / "b").read_text() == "my concurrent edit"
        assert sorted(calls) == ["a", "b", "reader"]
    finally:
        await recovery.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("background,resume", [(True, False), (True, True), (False, True)])
async def test_mcp_large_patch_review_and_apply(root_context, background, resume):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    calls = []
    data = "成果☀️\n" * 4500

    async def run(name, worktree, **kwargs):
        calls.append(name)
        (worktree / "a").write_text(data)
        (worktree / "b").write_text("tail" * 9000)
        return "ready"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    (workspace / "a").write_text("original")
    history = engine.store.begin_turn(project.id, user_request="edit").active_history_round_id
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    task = _job("large", "claude_code", "a", "b")
    get = dict(action="result", task_name="large")
    if background:
        await send("start", task, action="start")
        summary = (await send("summary", **get, wait_seconds=5, summary_only=True))["results"][0]
        assert summary["patch_bytes"] > 65536 and not ({"patch_chunk", "patch", "patch_base"} & summary.keys())
        with pytest.raises(ValueError, match="review"):
            await send("early", action="apply", task_name="large", patch_id=summary["patch_id"])
        first = (await send("group", action="result", task_names=["large"]))["tasks"][0]["results"][0]
    else:
        batch = await send("batch", task)
        assert batch == await send("batch", task)
        first = batch["results"][0]

    session.expire_all()
    row = engine.store.get_agent(project.id, "large")
    diff = row.result["patch"]
    assert row.status == "completed" and first["patch_bytes"] == len(diff.encode()) > 65536
    assert "patch" not in first and first["patch_chunk"] == diff[:first["next_patch_offset"]]
    cache = session.exec(select(DynamicToolCall)).all()
    assert len(cache) == 2 and all(row.id in str(c.result) and "成果" not in str(c.result) for c in cache)
    apply = dict(action="apply", task_name="large", patch_id=first["patch_id"])
    with pytest.raises(ValueError, match="review"):
        await send("partial", **apply)
    with pytest.raises(ValueError, match="in order"):
        await send("skip", **get, patch_offset=first["next_patch_offset"] + 1)
    with pytest.raises(ValueError, match="only"):
        await send("group-page", action="result", task_names=["large"], patch_offset=1)

    recovery = delegation.DispatchRecovery("thread", history)
    if resume:
        engine.store.set_turn(project.id, turn_id="new", status="running")
        _, tool = engine._delegation_tools(project, recovery=recovery)
        recovery.start("thread", "new")

        def send(key, **options):
            return tool.handler(options, ToolContext("thread", "new", key, tool.name))

        with pytest.raises(ValueError, match="in order"):
            await send("stale", **get, patch_offset=first["next_patch_offset"])
        restored = (await send("restored", **get))["results"][0]
        assert restored["patch_id"] == first["patch_id"] and restored["patch_chunk"] == first["patch_chunk"]
    try:
        page, chunks = first, [first["patch_chunk"]]
        while (offset := page["next_patch_offset"]) is not None:
            page = (await send("chunk", **get, patch_offset=offset))["results"][0]
            assert page["patch_id"] == first["patch_id"] and page["patch_offset"] == offset
            assert 0 < len(page["patch_chunk"].encode()) <= 65536
            assert (await send("repeat", **get, patch_offset=offset))["results"][0] == page
            chunks.append(page["patch_chunk"])
        assert "".join(chunks) == diff
        assert (workspace / "a").read_text() == "original" and not (workspace / "b").exists()
        receipt = await send("accept", **apply)
        assert receipt["application"] == "applied" and await send("again", **apply) == receipt
        assert (workspace / "a").read_text() == data and (workspace / "b").read_text() == "tail" * 9000
        assert calls == ["claude_code"]
    finally:
        await recovery.close()


@pytest.mark.asyncio
async def test_mcp_large_patch_rechecks_files_after_review(root_context):
    async def run(name, worktree, **kwargs):
        (worktree / "a").write_text("x" * 65536)
        return "ready"

    workspace, _, send = _dispatch_fixture(root_context, "codex", run)
    await send("start", _job("big", "codex", "a"), action="start")
    get = dict(action="result", task_name="big")
    page = (await send("first", **get, wait_seconds=5))["results"][0]
    (workspace / "a").write_text("concurrent edit")
    while (offset := page["next_patch_offset"]) is not None:
        page = (await send("read", **get, patch_offset=offset))["results"][0]
    rejected = await send("accept", action="apply", task_name="big", patch_id=page["patch_id"])
    assert not rejected["success"] and rejected["conflicts"] == ["a"]
    assert (workspace / "a").read_text() == "concurrent edit"


@pytest.mark.asyncio
@pytest.mark.parametrize("forecast", [True, False])
async def test_shutdown_progress_drain_preserves_terminal_reports(root_context, monkeypatch, forecast):
    from unittest.mock import AsyncMock

    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-test"
    engine.feishu_bridge = object()
    session.commit()
    engine.store.set_native_thread(project.id, "thread-1")
    engine.store.begin_turn(project.id, user_request="continue")
    engine.store.set_turn(project.id, turn_id="turn", status="running")
    state = engine._progress[project.id] = _ProgressState(0, 0, datetime.now().astimezone(), "running")
    posted, done = [], asyncio.Event()

    async def record(_, *, event_identity):
        posted.append(event_identity)
        await done.wait()

    class RunningRoot:
        active_turn_id = "turn"

        async def interrupt(self, _):
            engine._queue_progress_snapshot(project.id, event_identity="late-child")
            done.set()

        async def close(self):
            pass

    monkeypatch.setattr(engine, "_publish_progress_snapshot", record)
    engine._queue_progress_snapshot(project.id, event_identity="sending")
    await asyncio.sleep(0)
    engine._queue_progress_snapshot(project.id, event_identity="superseded")
    root_agent_module._ROOT_THREADS[project.id] = root_agent_module._RootHandle(
        RunningRoot(), asyncio.get_running_loop(), "codex", engine=engine)
    if forecast:
        assert not await root_agent_module.pause_root_progress_for_restart()
        engine._queue_progress_snapshot(project.id, event_identity="during-forecast")
        assert state.restarting and not engine._pending_progress_delivery
        assert not engine._progress_delivery_tasks[project.id].done()
    await root_agent_module.close_root_threads()
    assert state.restarting and posted == ["sending"] and not engine._pending_progress_delivery
    assert not engine._progress_delivery_tasks
    deliver = AsyncMock()
    monkeypatch.setattr(root_agent_module, "deliver_card", deliver)
    for status, queued, count in [("interrupted", True, 0), ("interrupted", False, 1),
                                  ("completed", False, 2), ("failed", False, 3)]:
        await engine._publish_turn_status(project, TurnResult("thread-1", "turn", status, None, ()),
                                          restart_queued=queued, user_request="request", reports=[])
        assert deliver.await_count == count


@pytest.mark.asyncio
async def test_restart_forecast_waits_for_foreign_loop_pause(monkeypatch):
    import threading
    from types import SimpleNamespace

    owner = asyncio.new_event_loop()
    service = asyncio.get_running_loop()
    started, entered = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    order = []

    def pause(project_id):
        assert asyncio.get_running_loop() is owner
        service.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        order.append(project_id)

    engine = SimpleNamespace(_pause_progress_for_restart=pause)
    stopped = asyncio.new_event_loop()
    monkeypatch.setattr(root_agent_module, "_ROOT_THREADS", {
        "worker": SimpleNamespace(engine=engine, loop=owner),
        "offline": SimpleNamespace(engine=engine, loop=stopped),
    })

    async def forecast():
        skipped = await root_agent_module.pause_root_progress_for_restart()
        order.append("forecast")
        return skipped

    owner.call_soon(service.call_soon_threadsafe, started.set)
    thread = threading.Thread(target=owner.run_forever)
    thread.start()
    try:
        await asyncio.wait_for(started.wait(), 2)
        task = asyncio.create_task(forecast())
        await asyncio.wait_for(entered.wait(), 2)
        assert not task.done() and not order
        release.set()
        assert await asyncio.wait_for(task, 2) == {"offline"}
        assert order == ["worker", "forecast"]
    finally:
        release.set()
        owner.call_soon_threadsafe(owner.stop)
        thread.join(4)
        owner.close()
        stopped.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_times_out", [False, True])
async def test_cancel_expires_old_card_when_terminal_cleanup_fails(
    root_context, monkeypatch, cleanup_times_out
):
    session, engine = root_context
    project_id = "proj-root"
    engine.store.begin_turn(project_id, user_request="原轮")
    engine.store.set_turn(project_id, turn_id="turn-running", status="waiting_user")
    session.add(QuestionInteraction(
        id="old", project_id=project_id, batch_key="old", card_message_id="card-old"
    ))
    session.commit()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleanup_done = asyncio.Event()
    provider_close_order = []

    class RunningRoot:
        active_turn_id = "turn-running"

        async def interrupt(self, turn_id):
            assert turn_id == "turn-running"
            self.active_turn_id = None
            return True

        async def clean_background_terminals(self):
            cleanup_started.set()
            try:
                await finish_cleanup.wait()
                raise AppServerProtocolError("cleanup failed")
            finally:
                cleanup_done.set()

        async def close(self):
            provider_close_order.append(cleanup_done.is_set())

    if cleanup_times_out:
        monkeypatch.setattr(root_agent_module, "_STOP_PROVIDER_SECONDS", 0.2)
    root_agent_module._ROOT_THREADS[project_id] = root_agent_module._RootHandle(
        RunningRoot(), asyncio.get_running_loop(), "codex", engine=engine
    )
    monkeypatch.setattr(feishu_handlers, "_chat_id", lambda *_: "chat-1")
    monkeypatch.setattr(feishu_handlers, "_active_project", lambda *_: engine.service.get_project(project_id))
    close_card = AsyncMock()
    send_card = AsyncMock()
    monkeypatch.setattr(feishu_handlers, "_close_historical_interaction", close_card)
    monkeypatch.setattr(feishu_handlers, "_send_card", send_card)
    ctx = SimpleNamespace(
        service=SimpleNamespace(
            get_pending_intent=lambda *_: None,
            user_can_access_project=lambda *_: True,
        ),
        orchestrator=SimpleNamespace(stop_root_turn=engine.stop_turn),
    )
    cancel = asyncio.create_task(feishu_handlers._handle_command(
        ctx, SimpleNamespace(open_id="human"), "/cancel"
    ))
    shutdown = None
    try:
        await asyncio.wait_for(cleanup_started.wait(), 2)
        shutdown = asyncio.create_task(root_agent_module.close_root_threads())
        if not cleanup_times_out:
            finish_cleanup.set()
        await asyncio.wait_for(asyncio.gather(cancel, shutdown), 2)
        assert provider_close_order == [True]
        close_card.assert_awaited_once_with(ctx, "card-old")
        send_card.assert_awaited_once()
        assert "后台终端是否已停止仍未确认" in send_card.await_args.args[3]
        assert send_card.await_args.kwargs["color"] == "orange"
        with Session(engine.bind) as restarted_session:
            assert restarted_session.get(QuestionInteraction, "old").status == "expired"
            assert not RootSessionStore(restarted_session).ensure(project_id).restart_recovery_pending
    finally:
        finish_cleanup.set()
        tasks = [task for task in (cancel, shutdown) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_stop_finalizes_old_cards_before_queued_turn(
    root_context, monkeypatch
):
    session, engine = root_context
    project_id = "proj-root"
    entered = asyncio.Event()
    release = asyncio.Event()
    engine.store.begin_turn(project_id, user_request="原轮")
    engine.store.set_turn(project_id, turn_id="turn-old", status="waiting_user")
    session.add(QuestionInteraction(
        id="old", project_id=project_id, batch_key="old", card_message_id="card-old"
    ))
    session.commit()

    class FinishingRoot:
        active_turn_id = "turn-old"

        async def interrupt(self, turn_id):
            assert turn_id == "turn-old"
            entered.set()
            await release.wait()
            self.active_turn_id = None
            engine.store.finish_active_history_round(project_id, status="interrupted")
            engine.store.set_turn(
                project_id, turn_id=None, status="idle", restart_recovery_pending=True
            )
            return False

    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS[project_id] = root_agent_module._RootHandle(
            FinishingRoot(), asyncio.get_running_loop(), "codex"
        )

    class NewTurnOpened(Exception):
        pass

    def begin_new_turn(*args, **kwargs):
        assert session.get(QuestionInteraction, "old").status == "expired"
        assert not engine.store.ensure(project_id).restart_recovery_pending
        session.add(QuestionInteraction(
            id="new", project_id=project_id, batch_key="new", card_message_id="card-new"
        ))
        session.commit()
        raise NewTurnOpened

    monkeypatch.setattr(engine.store, "begin_turn", begin_new_turn)
    first = asyncio.create_task(engine.stop_turn(project_id))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(engine.stop_turn(project_id))
    queued = asyncio.create_task(engine.run(project_id, "新轮"))
    try:
        await asyncio.sleep(0)
        assert not second.done()
        assert not queued.done()
        release.set()
        assert await asyncio.wait_for(asyncio.gather(first, second), 2) == [
            (True, ("card-old",)), (True, ("card-old",))
        ]
        with pytest.raises(NewTurnOpened):
            await asyncio.wait_for(queued, 2)
        assert session.get(QuestionInteraction, "new").status == "pending"
    finally:
        release.set()
        for task in (first, second, queued):
            task.cancel()
        await asyncio.gather(first, second, queued, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_waits_for_shutdown_close_and_cancels_recovery(root_context):
    session, engine = root_context
    project_id = "proj-root"
    engine.store.set_native_thread(project_id, "thread-1")
    engine.store.begin_turn(project_id, user_request="原轮")
    engine.store.set_turn(project_id, turn_id="turn-running", status="running")
    session.add(QuestionInteraction(
        id="old", project_id=project_id, batch_key="old", card_message_id="card-old"
    ))
    session.commit()
    closing = asyncio.Event()
    finish_close = asyncio.Event()

    class ClosingRoot:
        active_turn_id = "turn-running"

        async def interrupt(self, turn_id):
            return False

        async def close(self):
            self.active_turn_id = None
            closing.set()
            await finish_close.wait()

    root_agent_module._ROOT_THREADS[project_id] = root_agent_module._RootHandle(
        ClosingRoot(), asyncio.get_running_loop(), "codex", engine=engine
    )
    shutdown = asyncio.create_task(root_agent_module.close_root_threads())
    stop = None
    try:
        await asyncio.wait_for(closing.wait(), 2)
        stop = asyncio.create_task(engine.stop_turn(project_id))
        await asyncio.sleep(0)
        assert not stop.done()
        finish_close.set()
        assert await asyncio.wait_for(stop, 2) == (True, ("card-old",))
        await asyncio.wait_for(shutdown, 2)
        with Session(engine.bind) as restarted_session:
            assert project_id not in recover_interrupted_native_turns(restarted_session)
            assert RootSessionStore(restarted_session).get_restart_recovery(project_id) is None
            assert restarted_session.get(QuestionInteraction, "old").status == "expired"
    finally:
        finish_close.set()
        tasks = [task for task in (stop, shutdown) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["file"], indirect=True)
@pytest.mark.parametrize(
    "stop_at", ["codex_close", "handoff_card", "handoff_retry", "kimi_init", None],
)
async def test_stop_prevents_handoff_from_replaying_original_request(
    root_context, monkeypatch, stop_at,
):
    session, engine = root_context
    project_id = "proj-root"
    project = session.get(Project, project_id)
    project.feishu_chat_id = "test-chat"
    engine.settings = _quota_failover_settings(root_context)
    reached = asyncio.Event()
    resume = asyncio.Event()
    sent_prompts, sent_cards = [], []
    card_attempts = 0

    async def pause_at(boundary):
        if boundary == stop_at:
            reached.set()
            await resume.wait()

    class Codex(_AlwaysFailedRoot):
        active_turn_id = None

        async def close(self):
            await pause_at("codex_close")

    class Kimi(_CompletedRoot):
        async def run_turn(self, text):
            sent_prompts.append(text)
            return await super().run_turn(text)

    class Bridge:
        async def _send_interactive(self, recipient, card, *, receive_id_type):
            nonlocal card_attempts
            card_attempts += 1
            await pause_at("handoff_card")
            if card_attempts == 1 and stop_at == "handoff_retry":
                await pause_at("handoff_retry")
                request = httpx.Request("POST", "https://example.test/card")
                response = httpx.Response(429, request=request)
                raise httpx.HTTPStatusError("rate limited", request=request, response=response)
            sent_cards.append(card)
            return "handoff-card"

    codex = Codex()
    engine.feishu_bridge = Bridge()
    engine.store.set_native_thread(project_id, codex.thread_id)
    engine.store.begin_turn(project_id, user_request="原始任务")
    engine.store.set_turn(project_id, turn_id="fail-turn", status="running")
    round_id = engine.store.ensure(project_id).active_history_round_id
    session.add(QuestionInteraction(
        id="old", project_id=project_id, batch_key="old", card_message_id="card-old",
    ))
    session.commit()
    _seed_turn_state(engine)
    root_agent_module._ROOT_THREADS[project_id] = root_agent_module._RootHandle(
        codex, asyncio.get_running_loop(), "codex", engine=engine,
    )

    async def root_thread(_project, **_kwargs):
        durable = engine.store.ensure(project_id)
        if durable.provider == "codex":
            return codex
        await pause_at("kimi_init")
        kimi = Kimi()
        kimi.thread_id = durable.native_thread_id
        return kimi

    monkeypatch.setattr(engine, "_root_thread", root_thread)
    progress = _ProgressState(0.0, 0.0, datetime.now().astimezone(), "接续任务")
    turn = asyncio.create_task(engine._run_with_failover(project, "原始任务", progress))
    stop = None
    try:
        if stop_at is not None:
            await asyncio.wait_for(reached.wait(), 2)
            with Session(engine.bind) as stop_session:
                stopper = RootAgentEngine(stop_session, FakeRuntime({}), engine.settings)
                stop = asyncio.create_task(stopper.stop_turn(project_id))
                if stop_at == "codex_close":
                    await asyncio.sleep(0)
                    assert project_id in root_agent_module._ROOT_STOPS
                    assert not stop.done()
                    resume.set()
                assert await asyncio.wait_for(stop, 2) == (True, ("card-old",))
            resume.set()
        _, result = await asyncio.wait_for(turn, 2)

        with Session(engine.bind) as witness:
            durable = RootSessionStore(witness).ensure(project_id)
            if stop_at is None:
                assert result.status == "completed"
                # The outer _run owns the terminal commit, including report pages.
                assert engine.store.ensure(project_id).provider_handoff["status"] == "completed"
                assert len(sent_prompts) == 1 and "原始任务" in sent_prompts[0]
                assert len(sent_cards) == 1
                assert witness.exec(select(CardProjection)).one().lifecycle_status == "published"
            else:
                assert result.status == "interrupted"
                assert witness.get(ProjectHistoryRound, round_id).report_status == "interrupted"
                assert witness.get(QuestionInteraction, "old").status == "expired"
                assert durable.active_history_round_id is None
                assert not durable.restart_recovery_pending
                assert not sent_prompts
                if stop_at == "codex_close":
                    assert not durable.provider_handoff
                    assert not sent_cards
                else:
                    assert durable.provider_handoff["status"] == "interrupted"
            if stop_at in {"handoff_card", "handoff_retry"}:
                notice = witness.exec(select(NotificationOutbox)).one()
                assert notice.status == "cancelled"
                assert witness.exec(select(CardProjection)).first() is None
                assert await retry_notification(
                    ProjectService(witness), engine.feishu_bridge, notice,
                ) == notice.provider_message_id
                assert card_attempts == 1
                if stop_at == "handoff_retry":
                    assert not sent_cards
    finally:
        resume.set()
        tasks = [task for task in (stop, turn) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_queued_human_request_waits_for_delivered_report_review(root_context, monkeypatch):
    from mac_system.core import root_agent
    session, engine = root_context
    project = session.get(Project, "proj-root")
    engine.store.ensure(project.id)
    scheduled = datetime.utcnow()
    job = ProjectOwnerReview(id="review-queue", project_id=project.id, request_item_id="report:1",
                             native_turn_id="turn", status="running", outcome="", decision="",
                             rationale="", impact="", confidence="")
    session.add(job)
    session.commit()
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    monkeypatch.setitem(root_agent._OWNER_REVIEW_TASKS, job.id, task)
    pending = asyncio.create_task(engine._wait_for_report_review(project.id, scheduled, "follow up"))
    try:
        await asyncio.sleep(0)
        assert not pending.done()
        assert engine.store.ensure(project.id).last_user_request == "follow up"
        assert not engine.service.is_project_owner_review_current(job.id)
    finally:
        gate.set()
        await asyncio.wait_for(pending, 2)


def test_recovery_never_replays_failure_behind_newer_terminal_result(root_context):
    from mac_system.core.auto_recovery import auto_recovery_config, list_disconnected_candidates
    session, engine = root_context
    for status in ("failed", "missing_report", "interrupted"):
        engine.store.begin_turn("proj-root", user_request="work")
        engine.store.finish_active_history_round("proj-root", status=status)
        engine.store.set_turn("proj-root", turn_id=None, status="idle", error="old")
        projects = list_disconnected_candidates(session, auto_recovery_config({}))
        assert not projects
