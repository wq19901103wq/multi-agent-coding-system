"""Approval grants, delivery races and native request lifetimes."""
import asyncio
import hashlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import event
from sqlmodel import Session, select

import mac_system.core.root_agent as root_agent_module
from mac_system.agents.approval_adapter import operation_approval
from mac_system.agents.claude_runtime import ClaudeCodeThread, PermissionResultAllow
from mac_system.agents.codex_approvals import MCP_ELICITATION, codex_request
from mac_system.agents.codex_runtime import CodexAppServerThread, _verified_computer_bridge
from mac_system.agents.dsh_runtime import DshACPThread
from mac_system.agents.kimi_runtime import KimiWireThread
from mac_system.agents.root_runtime import NativeApprovalHandler, NativeApprovalReply
from mac_system.core.root_agent import resolve_root_user_input
from mac_system.models import (
    CardProjection,
    NotificationOutbox,
    Project,
    ProjectChat,
    ProjectDecision,
    ProjectUser,
    QuestionAnswer,
    QuestionInteraction,
    UserIdentityLink,
)
from tests import test_root_agent

root_context = test_root_agent.root_context

_AUTHORIZED_COMMAND = {
    "command": "git status",
    "cwd": "/repo",
    "environmentId": "local",
}


def mcp_params():
    return {
        "threadId": "thread-1", "turnId": "turn-1", "serverName": "cua_repl", "environmentId": "local",
        "mode": "form", "message": "Allow app access?",
        "requestedSchema": {"type": "object", "properties": {}},
        "_meta": {
            "callId": "call-1", "codex_approval_kind": "mcp_tool_call", "tool_name": "get_app_state",
            "connector_id": "computer-use",
            "tool_params": {"app": "example"}, "persist": ["session", "always"], "riskLevel": "low",
        },
    }


@pytest.fixture
def authorized_native_approval(root_context):
    session, _engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    binding = ProjectChat(
        id="origin-binding", project_id=project.id, chat_id="oc-chat",
    )
    member = ProjectUser(project_id=project.id, open_id="ou-owner", role="owner")
    identity = UserIdentityLink(
        id="identity-link", open_id=member.open_id,
        human_id="feishu-user:owner", feishu_user_id="owner",
    )
    project.approval_config = {
        "mode": "auto",
        "authorization": {
            "project_id": project.id,
            "chat_binding_id": binding.id,
            "chat_id": binding.chat_id,
            "bot_account_id": project.bot_account_id,
            "owner_open_id": member.open_id,
            "identity_link_id": identity.id,
            "human_id": identity.human_id,
            "authority_ref": "human-instruction",
            "authority_text": "所有的审批可以直接过 不必交给我",
            "commands": [_AUTHORIZED_COMMAND.copy()],
        },
    }
    session.add_all([binding, member, identity])
    session.commit()
    return project.id


def enable_once(session, project_id, scope="native_once"):
    project = session.get(Project, project_id)
    grant = dict(project.approval_config["authorization"])
    del grant["commands"]
    project.approval_config = {"mode": "auto", "authorization": {**grant, "scope": scope}}
    session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter,binary,outcome", [(ClaudeCodeThread, "claude_bin", "sent")] + [
    (adapter, binary, result) for adapter, binary in [(KimiWireThread, "kimi_bin"), (DshACPThread, "dsh_bin")]
    for result in ("sent", "write_failed", "drain_failed", "buffered")
])
async def test_callback_approval_uses_native_once_without_model(
    root_context, authorized_native_approval, monkeypatch, tmp_path, adapter, binary, outcome,
):
    session, engine = root_context
    pid = authorized_native_approval
    enable_once(session, pid)
    handler = NativeApprovalHandler(
        on_request=lambda request: engine._on_server_request(pid, request),
        on_approval=lambda request, reply: engine._request_native_approval(pid, request, reply=reply),
    )
    runtime = adapter(**{binary: "unused"}, cwd=tmp_path, tools=[], server_request_handler=handler)
    engine.store.ensure(pid, provider=runtime.provider_id)
    engine.store.set_native_thread(pid, "thread")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    runtime.thread_id, runtime.active_turn_id = "thread", "turn-1"
    def on_write(_):
        assert session.exec(select(ProjectDecision)).one().status == "send_uncertain"
        if outcome == "write_failed":
            raise BrokenPipeError("pipe closed")

    writer = Mock()
    writer.write.side_effect = on_write
    writer.is_closing.return_value = False
    writer.transport.get_write_buffer_limits.return_value = (1024, 4096)
    writer.transport.get_write_buffer_size.return_value = int(outcome == "buffered")
    writer.drain = AsyncMock(side_effect=BrokenPipeError() if outcome == "drain_failed" else None)
    runtime._process = SimpleNamespace(returncode=None, stdin=writer)
    runtime._write = AsyncMock()
    cards = []

    class Bridge:
        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            assert recipient == "oc-chat"
            if not cards:
                assert session.exec(select(ProjectDecision)).first() is None
                assert "自动审批中" in str(card) and "Owner 审阅中" not in str(card)
            cards.append(str(card))
            return f"om-{len(cards)}"

    engine.feishu_bridge = Bridge()
    monkeypatch.setattr(root_agent_module.ProjectOwner, "decide", AsyncMock(side_effect=pytest.fail.Exception("Owner")))
    if adapter is ClaudeCodeThread:
        result = await runtime._permission("Bash", {"command": "pwd"},
                                           SimpleNamespace(tool_use_id="call", description="Bash"))
        assert isinstance(result, PermissionResultAllow)
        assert not result.updated_permissions
    elif adapter is KimiWireThread:
        await runtime._answer({"id": "req", "params": {
            "type": "ApprovalRequest", "payload": {"id": "call", "description": "pwd"},
        }})
    else:
        await runtime._permission({"id": "req", "params": {
            "sessionId": "thread", "toolCall": {"toolCallId": "call"},
            "options": [{"kind": "allow_always", "optionId": "forever"},
                        {"kind": "allow_once", "optionId": "once"}],
        }}, {"call": {"title": "bash", "rawInput": {"command": "pwd"}}})
    if adapter is not ClaudeCodeThread:
        runtime._write.assert_not_called()
        writer.write.assert_called_once()
        data = json.loads(writer.write.call_args.args[0])
        assert data == {"jsonrpc": "2.0", "id": "req", "result": (
            {"request_id": "call", "response": "approve"} if adapter is KimiWireThread
            else {"outcome": {"outcome": "selected", "optionId": "once"}}
        )}
    assert len(cards) == 1
    decision = session.exec(select(ProjectDecision)).one()
    if outcome != "sent":
        assert not runtime._inbound.empty()
        assert decision.status == "send_uncertain"
        assert session.exec(select(QuestionInteraction)).one().status == "expired"
        assert session.exec(select(QuestionAnswer)).first() is None
        assert session.exec(select(NotificationOutbox)).one().status == "sent"
        return
    assert decision.actor == "approval_policy" and decision.status == "applied"
    assert decision.answer_payload == {"decision": "accept"}
    assert not decision.actor_model and not decision.actor_usage
    assert session.exec(select(QuestionAnswer)).one().source_refs == ["human-instruction"]
    assert engine.store.ensure(pid).status == "running"
    receipt = session.exec(select(NotificationOutbox).where(NotificationOutbox.status == "pending")).one()
    await root_agent_module.retry_notification(engine.service, engine.feishu_bridge, receipt)
    await root_agent_module.retry_notification(engine.service, engine.feishu_bridge, receipt)
    assert len(cards) == 2 and "允许本次" in cards[1]
    note = "仅允许本次操作" if adapter is ClaudeCodeThread else "已写入本机执行进程的输入管道"
    assert note in cards[1]
    assert all(runtime.display_name in card for card in cards)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "commands", "identity", "no_once", "missing", "revoked", "interrupted", "thread", "provider", "turn",
])
async def test_callback_never_approves_outside_grant_or_live_turn(
    root_context, authorized_native_approval, monkeypatch, case,
):
    session, engine = root_context
    pid = authorized_native_approval
    engine.store.ensure(pid, provider="kimi_code")
    engine.store.set_native_thread(pid, "thread")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    if case != "commands":
        enable_once(session, pid)
    if case == "identity":
        session.get(UserIdentityLink, "identity-link").human_id = "different"
        session.commit()
    runtime = SimpleNamespace(provider_id="dsh" if case == "provider" else "kimi_code",
                              display_name="Kimi", active_turn_id="turn-1",
                              thread_id="other" if case == "thread" else "thread", stopped=False)
    request = operation_approval(
        runtime=runtime, pending=lambda: not runtime.stopped, item_id="call", reason="shell",
        cwd="/repo", command="" if case == "missing" else "git status",
        choices=("acceptForSession", "decline") if case == "no_once" else ("accept", "decline"),
    )
    if case in {"commands", "identity", "no_once", "missing"}:
        assert request.authorization(engine.service, pid) is None
        return

    class Bridge:
        async def _send_interactive(self, *args, **kwargs):
            if case == "revoked":
                assert "操作审批" in str(args) and "自动审批中" not in str(args)
                assert "若授权已失效" in str(args) and "提交答案" in str(args)
                session.get(Project, pid).approval_config = {"mode": "normal"}
                session.commit()
            elif case == "turn":
                engine.store.set_turn(pid, turn_id="new", status="running")
            else:
                runtime.stopped = True
            return "om-first"

    engine.feishu_bridge = Bridge()
    monkeypatch.setattr(root_agent_module.ProjectOwner, "decide", AsyncMock(side_effect=pytest.fail.Exception("Owner")))
    if case == "revoked":
        reminded = asyncio.Event()
        monkeypatch.setattr(engine.service, "is_project_owner_enabled", lambda _: False)
        monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", lambda *a, **kw: reminded.set())
        task = asyncio.create_task(engine._on_server_request(pid, request))
        await asyncio.wait_for(reminded.wait(), 1)
        assert engine.store.ensure(pid).status == "waiting_user"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await engine._on_server_request(pid, request) == {"decision": "decline"}
        assert engine.store.ensure(pid).active_turn_id == ("new" if case == "turn" else "turn-1")
    assert session.exec(select(ProjectDecision)).first() is None
    assert session.exec(select(QuestionAnswer)).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
@pytest.mark.parametrize(
    "kind,decisions", [
        ("command", ["accept"]), ("command", ["acceptForSession", "accept"]),
        ("commandExecution", None), ("commandExecution", ["acceptForSession", "accept"]),
        ("fileChange", None), ("permissions", None), ("mcp", None), ("computer_use_once", None),
    ],
)
async def test_automatic_native_approval_persists_answer_and_receipt(
    root_context, authorized_native_approval, monkeypatch, kind, decisions,
):
    session, engine = root_context
    project_id = authorized_native_approval
    scope = "computer_use_once" if kind == "computer_use_once" else "native_once"
    if kind == "computer_use_once":
        kind = "mcp"
    if kind == "mcp":
        engine.store.set_native_thread(project_id, "thread-1")
    engine.store.set_turn(project_id, turn_id="turn-1", status="running")
    permissions = {"network": {"enabled": True}}
    if kind != "command":
        enable_once(session, project_id, scope)
    expected_response = ({"permissions": permissions, "scope": "turn"}
                         if kind == "permissions" else {"decision": "accept"})
    if kind == "mcp":
        expected_response = {"action": "accept", "content": {}, "_meta": None}

    deliveries = []

    class RecordingBridge:
        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            deliveries.append((recipient, card))
            if len(deliveries) == 1:
                assert session.exec(select(ProjectDecision)).first() is None
                assert "自动审批中" in str(card) and "Owner 审阅中" not in str(card)
                return "om-original"
            decision = session.exec(select(ProjectDecision)).one()
            assert decision.status == "applied"
            assert decision.answer_payload == expected_response
            raise httpx.ConnectError("Feishu unavailable")

    async def unexpected_owner(*args):
        pytest.fail("The approval policy should answer before Owner review")

    async def send(response, submit, confirm):
        assert len(deliveries) == 1
        assert response == expected_response

        def write():
            with sqlite3.connect(session.get_bind().url.database, timeout=0) as other:
                assert other.execute(
                    "SELECT status FROM project_decisions"
                ).fetchone() == ("send_uncertain",)
                assert other.execute(
                    "SELECT status, resolution_source FROM question_interactions"
                ).fetchone() == ("resolving", "approval_policy")
                assert other.execute("SELECT count(*) FROM question_answers").fetchone() == (0,)
                with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                    other.execute("BEGIN IMMEDIATE")

        assert submit(write)
        assert session.exec(select(ProjectDecision)).one().status == "send_uncertain"
        assert session.exec(select(QuestionAnswer)).first() is None
        assert session.exec(select(NotificationOutbox)).one().status == "sent"
        session.rollback()
        with sqlite3.connect(session.get_bind().url.database, timeout=0) as other:
            other.execute("BEGIN IMMEDIATE")
        confirm()
        assert session.exec(select(ProjectDecision)).one().status == "applied"
        return True

    engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(root_agent_module.ProjectOwner, "decide", unexpected_owner)
    method = f"item/{'commandExecution' if kind == 'command' else kind}/requestApproval"
    params = {"turnId": "turn-1", "itemId": "test-approval"}
    if kind == "mcp":
        method, params = MCP_ELICITATION, mcp_params()
    if kind == "permissions":
        params.update(permissions=permissions, cwd="/repo")
    if kind == "commandExecution":
        params.update(command="git diff", cwd="/repo", proposedExecpolicyAmendment=["git"])
    if kind == "command":
        params.update(_AUTHORIZED_COMMAND)
    if decisions is not None:
        params.update(availableDecisions=decisions)
    result = await asyncio.wait_for(
        engine._request_native_approval(
            project_id, codex_request(method, params, mcp_origin=lambda: True),
            reply=NativeApprovalReply(lambda: True, send),
        ),
        timeout=1,
    )
    assert result is None

    assert len(deliveries) == 2
    rendered = str(deliveries[1][1])
    assert ("允许本轮" if kind == "permissions" else "允许本次") in rendered
    assert "已按项目设置自动处理" in rendered
    assert "提交答案" not in rendered
    interaction = session.exec(select(QuestionInteraction)).one()
    assert interaction.status == "answered"
    assert interaction.resolution_source == "approval_policy"
    assert not interaction.escalated_to_user
    answer = session.exec(select(QuestionAnswer)).one()
    assert answer.answer_source == "approval_policy"
    assert answer.source_refs == ["human-instruction"]
    assert [
        row.status for row in session.exec(
            select(NotificationOutbox).order_by(NotificationOutbox.created_at)
        )
    ] == ["sent", "failed"]
    assert session.get(Project, project_id).execution_status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "legacy_mode", "malformed", "extra_chat", "different_bot", "different_owner",
        "additional_member", "unverified_identity", "relinked_identity",
        "revoked_during_write", "grant_replaced_during_delivery", "rebound_during_delivery",
        "wrong_card_id", "wrong_card_chat", "wrong_card_bot", "unsent_card",
        "session_only", "rules_only", "deny_only",
        "missing_command", "missing_environment", "other_command", "other_directory",
        "other_environment", "additional_permissions", "child_request", "network_request",
        "policy_amendment", "file_change", "permission_grant", "other_provider",
        "no_command_scope", "mcp_commands_only", "mcp_revoked",
    ],
)
async def test_automatic_native_approval_falls_back_to_native_card(
    root_context, authorized_native_approval, monkeypatch, case,
):
    session, engine = root_context
    project_id = authorized_native_approval
    project = session.get(Project, project_id)
    binding = session.get(ProjectChat, "origin-binding")
    identity = session.get(UserIdentityLink, "identity-link")
    method = "item/commandExecution/requestApproval"
    params = {
        "itemId": "native-fallback", **_AUTHORIZED_COMMAND,
        "availableDecisions": ["accept", "cancel"],
    }
    if case in {"mcp_commands_only", "mcp_revoked"}:
        engine.store.set_native_thread(project_id, "thread-1")
        engine.store.set_turn(project_id, turn_id="turn-1", status="running")
        if case == "mcp_revoked":
            enable_once(session, project_id)
        method, params = MCP_ELICITATION, mcp_params()
    elif case == "legacy_mode":
        project.approval_config = {"mode": "auto"}
    elif case == "malformed":
        project.approval_config = {"mode": "auto", "authorization": "human-instruction"}
    elif case == "extra_chat":
        session.add(ProjectChat(
            id="extra-binding", project_id=project_id, chat_id="oc-group",
            chat_type="group", relation="linked",
        ))
    elif case == "different_bot":
        binding.bot_account_id = "other-bot"
    elif case == "different_owner":
        owner = session.get(ProjectUser, (project_id, "ou-owner"))
        owner.role = "editor"
    elif case == "additional_member":
        session.add(ProjectUser(project_id=project_id, open_id="ou-editor"))
    elif case == "unverified_identity":
        identity.feishu_user_id = None
    elif case == "relinked_identity":
        identity.human_id = "feishu-user:different-human"
    elif case == "session_only":
        params["availableDecisions"] = ["acceptForSession"]
    elif case == "rules_only":
        params["availableDecisions"] = [{
            "acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["git", "status"]},
        }]
    elif case == "deny_only":
        params["availableDecisions"] = ["decline", "cancel"]
    elif case == "missing_command":
        del params["command"]
    elif case == "missing_environment":
        del params["environmentId"]
    elif case == "other_command":
        params["command"] = "git push origin main"
        params["commandActions"] = [{"type": "unknown", "command": "git status"}]
    elif case == "other_directory":
        params["cwd"] = "/different-repo"
    elif case == "other_environment":
        params["environmentId"] = "remote"
    elif case == "additional_permissions":
        params["additionalPermissions"] = {"network": {"enabled": True}}
    elif case == "child_request":
        params["approvalId"] = "child-approval"
    elif case == "network_request":
        params["networkApprovalContext"] = {"host": "example.com", "protocol": "https"}
    elif case == "policy_amendment":
        params["proposedExecpolicyAmendment"] = ["git"]
    elif case == "file_change":
        method = "item/fileChange/requestApproval"
    elif case == "permission_grant":
        method = "item/permissions/requestApproval"
        params["permissions"] = {"network": {"enabled": True}}
    elif case == "other_provider":
        params["provider"] = "Claude Code"
    elif case == "no_command_scope":
        grant = dict(project.approval_config["authorization"])
        del grant["commands"]
        project.approval_config = {"mode": "auto", "authorization": grant}
    session.commit()
    assert project.approval_config["mode"] == "auto"

    async def send(_response, submit, _confirm):
        if case in {"revoked_during_write", "mcp_revoked"}:
            with Session(session.get_bind()) as other_session:
                revoked = other_session.get(Project, project_id)
                revoked.approval_config = {"mode": "normal"}
                other_session.commit()

        def unexpected_write():
            pytest.fail("An invalid grant or a mismatched card must never reach the pipe")

        assert not submit(unexpected_write)
        return False

    original_delivery = engine._deliver_native_interaction_card

    async def deliver_and_change_binding(**kwargs):
        message_id = await original_delivery(**kwargs)
        with Session(session.get_bind()) as other:
            replacement = other.get(Project, project_id)
            if case == "grant_replaced_during_delivery":
                grant = {**replacement.approval_config["authorization"], "authority_ref": "new-grant"}
                replacement.approval_config = {"mode": "auto", "authorization": grant}
            elif case == "rebound_during_delivery":
                new_binding = other.get(ProjectChat, "origin-binding")
                new_binding.chat_id = "oc-new-chat"
                replacement.feishu_chat_id = new_binding.chat_id
                grant = {**replacement.approval_config["authorization"], "chat_id": new_binding.chat_id}
                replacement.approval_config = {"mode": "auto", "authorization": grant}
            elif case in {"wrong_card_id", "wrong_card_chat", "wrong_card_bot", "unsent_card"}:
                row = other.exec(select(NotificationOutbox)).one()
                field, value = {
                    "wrong_card_id": ("provider_message_id", "om-wrong"),
                    "wrong_card_chat": ("recipient_id", "oc-wrong"),
                    "wrong_card_bot": ("bot_account_id", "wrong-bot"),
                    "unsent_card": ("status", "failed"),
                }[case]
                setattr(row, field, value)
            other.commit()
        return message_id

    monkeypatch.setattr(engine, "_deliver_native_interaction_card", deliver_and_change_binding)

    reminder_sent = asyncio.Event()

    def remind(*_args, **_kwargs):
        reminder_sent.set()

    class RecordingBridge:
        async def _send_interactive(self, recipient, card, receive_id_type="open_id"):
            assert "提交答案" in str(card)
            return "om-pending-approval"

    engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(engine.service, "is_project_owner_enabled", lambda _: False)
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", remind)
    request = asyncio.create_task(engine._request_native_approval(
        project_id, codex_request(method, params, mcp_origin=lambda: True),
        reply=NativeApprovalReply(lambda: True, send),
    ))
    try:
        await asyncio.wait_for(reminder_sent.wait(), timeout=1)
        assert not request.done()
        interaction = session.exec(select(QuestionInteraction)).one()
        assert interaction.status == "pending"
        assert interaction.escalated_to_user
        assert session.exec(select(ProjectDecision)).first() is None
    finally:
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request


@pytest.mark.asyncio
@pytest.mark.parametrize("root_context", ["pooled"], indirect=True)
@pytest.mark.parametrize("change", ["revoked", "card_closed", "transport_closed", "claim_lost"])
async def test_automatic_native_approval_revalidates_after_reservation_commit(
    root_context, authorized_native_approval, monkeypatch, change,
):
    session, engine = root_context
    pending = True
    checked = asyncio.Event()
    project_id = authorized_native_approval

    class RecordingBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            return "om-original"

    async def send(_response, submit, _confirm):
        def change_before_write(_session):
            nonlocal pending
            with Session(session.get_bind()) as other:
                assert other.exec(select(ProjectDecision)).one().status == "send_uncertain"
                if change == "revoked":
                    other.get(Project, project_id).approval_config = {"mode": "normal"}
                elif change == "card_closed":
                    other.exec(select(CardProjection)).one().lifecycle_status = "expired"
                elif change == "claim_lost":
                    claim = other.exec(select(QuestionInteraction)).one()
                    claim.status = "expired"
                    claim.resolution_source = "native_request_closed"
                else:
                    pending = False
                other.commit()

        event.listen(session, "after_commit", change_before_write, once=True)

        def unexpected_write():
            pytest.fail("A stale reservation must not reach the transport")

        assert not submit(unexpected_write)
        decision = session.exec(select(ProjectDecision)).one()
        assert decision.status == "not_sent"
        interaction = session.exec(select(QuestionInteraction)).one()
        expected_claim = (
            ("expired", "native_request_closed") if change == "claim_lost" else ("pending", None)
        )
        assert (interaction.status, interaction.resolution_source) == expected_claim
        assert session.exec(select(QuestionAnswer)).first() is None
        assert session.exec(select(NotificationOutbox)).one().status == "sent"
        checked.set()
        return False

    engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(engine.service, "is_project_owner_enabled", lambda _: False)
    monkeypatch.setattr(root_agent_module, "queue_wechat_reminder", lambda *a, **kw: None)
    request = asyncio.create_task(engine._request_native_approval(
        project_id, codex_request("item/commandExecution/requestApproval",
        {"itemId": "native-race", **_AUTHORIZED_COMMAND,
         "availableDecisions": ["accept", "decline"]}),
        reply=NativeApprovalReply(lambda: pending, send),
    ))
    try:
        await asyncio.wait_for(checked.wait(), timeout=1)
        if change == "transport_closed":
            assert await request is None
    finally:
        if not request.done():
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        else:
            await request


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "write_failed", "deferred_write_error", "human_answered", "completed_while_draining",
])
async def test_automatic_native_approval_preserves_actual_outcome(
    root_context, authorized_native_approval, monkeypatch, case,
):
    session, engine = root_context
    project_id = authorized_native_approval

    class RecordingBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            return "om-original"

    async def send(_response, submit, confirm):
        if case == "write_failed":
            def broken_pipe():
                raise BrokenPipeError("approval stream closed")

            submit(broken_pipe)
            pytest.fail("Expected a pipe write failure")
        if case == "deferred_write_error":
            assert submit(lambda: None)
            raise BrokenPipeError("approval stream closed during drain")
        if case == "completed_while_draining":
            assert submit(lambda: None)
            confirm()
            raise asyncio.CancelledError
        interaction = session.exec(select(QuestionInteraction)).one()
        question, = engine.service.get_questions_for_interaction(interaction.id)
        claim = "user:test"
        assert engine.service.claim_question_interaction(
            interaction.id, resolution_source=claim,
        )
        await engine.service.submit_question_answer(
            question.id, "拒绝并继续", "拒绝并继续", False, "test-user",
            answer_source="user", commit=False,
        )
        assert engine.service.complete_question_interaction_claim(
            interaction.id, claimed_by=claim, resolution_source="user", commit=False,
        )
        session.commit()
        assert resolve_root_user_input(engine.service, interaction.id)
        await asyncio.sleep(0)
        def unexpected_write():
            pytest.fail("The human responder already submitted the answer")

        assert not submit(unexpected_write)
        return False

    engine.feishu_bridge = RecordingBridge()
    monkeypatch.setattr(engine.service, "is_project_owner_enabled", lambda _: False)
    request = engine._request_native_approval(
        project_id, codex_request("item/commandExecution/requestApproval",
        {"itemId": "native-race", **_AUTHORIZED_COMMAND,
         "availableDecisions": ["accept", "decline"]}),
        reply=NativeApprovalReply(lambda: True, send),
    )
    if case in {"write_failed", "deferred_write_error"}:
        with pytest.raises(BrokenPipeError):
            await request
        assert session.exec(select(ProjectDecision)).one().status == "send_uncertain"
        assert session.exec(select(QuestionInteraction)).one().status == "expired"
        assert session.exec(select(QuestionAnswer)).first() is None
    elif case == "completed_while_draining":
        with pytest.raises(asyncio.CancelledError):
            await request
        assert session.exec(select(ProjectDecision)).one().status == "applied"
        assert session.exec(select(QuestionInteraction)).one().status == "answered"
        assert session.exec(select(QuestionAnswer)).one().answer_source == "approval_policy"
        assert {row.status for row in session.exec(select(NotificationOutbox))} == {"sent", "pending"}
        return
    else:
        assert await request == {"decision": "decline"}
        assert session.exec(select(ProjectDecision)).first() is None
        interaction = session.exec(select(QuestionInteraction)).one()
        assert interaction.status == "answered"
        assert interaction.resolution_source == "user"
    assert session.exec(select(NotificationOutbox)).one().status == "sent"


@pytest.mark.asyncio
async def test_closed_native_approval_cancels_old_card_without_touching_new_turn(
    root_context, monkeypatch,
):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "oc-chat"
    session.commit()
    send_started = asyncio.Event()

    class HangingBridge:
        async def _send_interactive(self, *_args, **_kwargs):
            send_started.set()
            await asyncio.Future()

    engine.feishu_bridge = HangingBridge()
    monkeypatch.setattr(engine.service, "is_project_owner_enabled", lambda _: False)
    request = asyncio.create_task(engine._request_native_approval(
        project.id, codex_request("item/commandExecution/requestApproval",
        {"itemId": "old-approval", "turnId": "old-turn"}),
    ))
    await asyncio.wait_for(send_started.wait(), timeout=1)
    engine.store.set_turn(project.id, turn_id="new-turn", status="waiting_user")
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert session.exec(select(QuestionInteraction)).one().status == "expired"
    assert session.exec(select(NotificationOutbox)).one().status == "cancelled"
    assert engine.store.ensure(project.id).active_turn_id == "new-turn"
    assert engine.store.ensure(project.id).status == "waiting_user"


def test_native_once_excludes_other_scopes(root_context, authorized_native_approval):
    session, engine = root_context
    project = session.get(Project, authorized_native_approval)
    grant = dict(project.approval_config["authorization"])
    del grant["commands"]
    project.approval_config = {"mode": "auto", "authorization": {**grant, "scope": "native_once"}}
    session.commit()
    for method, overrides in [
        ("item/commandExecution/requestApproval", {"kind": "humanCommand"}),
        ("item/commandExecution/requestApproval", {"kind": "writeStdin"}),
        ("item/commandExecution/requestApproval", {"availableDecisions": ["decline"]}),
        ("item/commandExecution/requestApproval", {"networkApprovalContext": {}}),
        ("item/permissions/requestApproval", {"permissions": {}}),
        ("item/fileChange/requestApproval", {"provider": "Claude"}),
        ("mcpServer/elicitation/request", {}),
    ]:
        assert engine.service.get_native_approval_authorization(
            project.id, method, {**_AUTHORIZED_COMMAND, **overrides}
        ) is None


def test_computer_use_grant_excludes_other_approvals(root_context, authorized_native_approval):
    session, engine = root_context
    pid = authorized_native_approval
    engine.store.set_native_thread(pid, "thread-1")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    enable_once(session, pid, "computer_use_once")
    params = mcp_params()
    params["_meta"]["tool_name"] = "press_key"
    request = codex_request(MCP_ELICITATION, params, mcp_origin=lambda: True)
    assert request.authorization(engine.service, pid)["scope"] == "computer_use_once"
    assert request.authorization(engine.service, "other-project") is None
    assert engine.service.get_operation_approval_authorization(pid) is None
    for method, data in [
        ("item/commandExecution/requestApproval", _AUTHORIZED_COMMAND),
        ("item/fileChange/requestApproval", {}),
        ("item/permissions/requestApproval", {"permissions": {"network": {"enabled": True}}}),
    ]:
        assert engine.service.get_native_approval_authorization(pid, method, data) is None
    project = session.get(Project, pid)
    grant = project.approval_config["authorization"]
    for extra in ({"commands": [_AUTHORIZED_COMMAND]}, {"chat_id": "other"}, {"human_id": "other"}):
        project.approval_config = {"mode": "auto", "authorization": {**grant, **extra}}
        session.commit()
        assert request.authorization(engine.service, pid) is None
    project.approval_config = {"mode": "normal"}
    session.commit()
    assert request.authorization(engine.service, pid) is None


@pytest.mark.parametrize("scope", ["native_once", "computer_use_once"])
def test_mcp_grant_only_covers_live_one_time_tool_calls(root_context, authorized_native_approval, tmp_path, scope):
    session, engine = root_context
    pid = authorized_native_approval
    engine.store.set_native_thread(pid, "thread-1")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    enable_once(session, pid, scope)
    params = mcp_params()
    runtime = CodexAppServerThread(codex_bin="codex", cwd=tmp_path, tools=[])
    runtime.thread_id = "thread-1"
    def status(value):
        runtime._observe_notification({"method": "mcpServer/startupStatus/updated", "params": {
            "threadId": "thread-1", "name": "cua_repl", "environmentId": "local", "status": value,
        }})
    status("starting")
    status("ready")
    item = {"type": "mcpToolCall", "server": "cua_repl", "tool": "js", "id": "call-1",
            "pluginId": "unified-computer-use@openai-bundled"}
    event = {"threadId": "thread-1", "turnId": "turn-1", "item": item}
    params["_meta"]["pluginId"] = item["pluginId"]  # server-supplied metadata is insufficient
    assert codex_request(MCP_ELICITATION, params).authorization(engine.service, pid) is None
    for change in ({"threadId": "child"}, {"turnId": "prior"},
                   {"item": {**item, "pluginId": "untrusted@another-market"}},
                   {"item": {**item, "pluginId": "other@openai-bundled"}},
                   {"item": {**item, "tool": "js_reset"}},
                   {"item": {**item, "server": "untrusted"}}, {"item": {**item, "id": "other"}}):
        runtime._observe_notification({"method": "item/started", "params": {**event, **change}})
        assert runtime._mcp_origin(params) is None
    runtime._observe_notification({"method": "item/started", "params": event})
    origin = runtime._mcp_origin(params)
    assert runtime._mcp_origin({**params, "environmentId": "remote"}) is None
    # Ordinary and sensitive elicitations from this very same in-flight call
    # must not inherit the enclosing JS call's eligibility.
    for fields in (
        {"codex_requires_user_input": True}, {"codex_sensitive_action": True},
        {"codex_strict_auto_review": True}, {"codex_request_type": "input"},
        {"riskLevel": None}, {"riskLevel": "high"}, {"connector_id": "another-connector"},
        {"codex_approval_kind": "browser_auth"},
    ):
        same = {**params, "_meta": {**params["_meta"], **fields}}
        other = codex_request(MCP_ELICITATION, same, mcp_origin=runtime._mcp_origin(same))
        assert other.authorization(engine.service, pid) is None
    request = codex_request(MCP_ELICITATION, params, mcp_origin=origin)
    assert request.authorization(engine.service, pid)["scope"] == scope
    once = {"action": "accept", "content": {}, "_meta": None}
    session_choice = {**once, "_meta": {"persist": "session"}}
    assert request.automatic({"session": session_choice, "once": once}) == "once"
    assert not request.matches_grant(session_choice)
    assert not request.matches_grant({**once, "content": {"confirmed": True}})
    for change in (
        {"turnId": None}, {"turnId": "old"}, {"threadId": "child"}, {"provider": "other"},
        {"mode": "url"}, {"serverName": ""}, {"_meta": {}},
        {"_meta": {**params["_meta"], "tool_name": ""}},
        {"requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}}},
    ):
        other = codex_request(MCP_ELICITATION, {**params, **change}, mcp_origin=origin)
        assert other.authorization(engine.service, pid) is None
    runtime._observe_notification({"method": "item/completed", "params": event})
    assert request.authorization(engine.service, pid) is None
    runtime._observe_notification({"method": "item/started", "params": event})
    assert request.authorization(engine.service, pid) is None
    live = runtime._mcp_origin(params)
    status("ready")  # repeated readiness summary keeps the original binding
    assert live()
    status("starting")
    status("ready")
    assert not live() and runtime._mcp_origin(params) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", ["session", ["session", "always"]])
async def test_session_access_requires_explicit_app_choice(root_context, authorized_native_approval, persist):
    session, engine = root_context
    pid = authorized_native_approval
    engine.store.set_native_thread(pid, "thread-1")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    enable_once(session, pid)
    before = json.dumps(session.get(Project, pid).approval_config, sort_keys=True)
    params = mcp_params()
    params["_meta"].update(riskLevel="high", persist=persist, tool_params={"app": "com.google.Chrome"})
    request = codex_request(MCP_ELICITATION, params, mcp_origin=lambda: True)
    assert request.authorization(engine.service, pid) is None
    send = AsyncMock()
    engine.feishu_bridge = SimpleNamespace(_send_interactive=AsyncMock(return_value="om-manual"))
    pending = asyncio.create_task(engine._request_native_approval(
        pid, request, reply=NativeApprovalReply(lambda: True, send),
    ))
    await asyncio.sleep(0)
    interaction = session.exec(select(QuestionInteraction).where(QuestionInteraction.status == "pending")).one()
    card = str(engine.feishu_bridge._send_interactive.await_args)
    assert "com.google.Chrome" in card and "高风险" in card and "粘贴" in card
    assert "允许本次" in card and "本会话允许" in card and "永久允许" not in card
    assert not pending.done()
    send.assert_not_awaited()
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    await engine.service.submit_question_answer(question.id, "本会话允许", "本会话允许", False, "user")
    await engine.service.resolve_question_interaction(interaction.id)
    assert resolve_root_user_input(engine.service, interaction.id)
    response = await asyncio.wait_for(pending, 1)
    assert response == {"action": "accept", "content": {}, "_meta": {"persist": "session"}}
    assert request.automatic({"本会话允许": response}) is None
    assert not request.matches_grant(response)
    assert json.dumps(session.get(Project, pid).approval_config, sort_keys=True) == before
    assert session.exec(select(ProjectDecision)).first() is None


@pytest.mark.parametrize("overrides,meta,origin", [
    ({}, {}, None), ({}, {}, lambda: False),
    ({"environmentId": "remote"}, {}, lambda: True),
    ({"serverName": "other"}, {}, lambda: True),
    ({"provider": "other"}, {}, lambda: True),
    ({}, {"persist": None}, lambda: True),
    ({}, {"persist": ["always"]}, lambda: True),
    ({}, {"persist": "session,always"}, lambda: True),
    ({}, {"persist": {"session": True}}, lambda: True),
    ({}, {"connector_id": "other"}, lambda: True),
    ({}, {"tool_params": {"app": " "}}, lambda: True),
    ({}, {"tool_params": {"app": "example", "scope": "other"}}, lambda: True),
    ({}, {"codex_sensitive_action": True}, lambda: True),
    ({}, {"codex_strict_auto_review": True}, lambda: True),
    ({}, {"codex_request_type": "input"}, lambda: True),
])
def test_session_access_rejects_unoffered_or_untrusted_choice(overrides, meta, origin):
    params = {**mcp_params(), **overrides}
    params["_meta"].update(meta)
    request = codex_request(MCP_ELICITATION, params, mcp_origin=origin)
    questions, build = request.describe("Codex", None)
    assert [opt["key"] for opt in questions[0]["options"]] == ["允许本次", "拒绝本次", "取消本次请求"]
    for invalid in ("本会话允许", "永久允许"):
        with pytest.raises(ValueError):
            build({"approval_decision": invalid})


def test_approval_binds_running_bridge_to_reviewed_registration(tmp_path, monkeypatch):
    binary = tmp_path / "bridge"
    binary.write_bytes(b"verified")
    plugin = tmp_path / ".codex-plugin/plugin.json"
    plugin.parent.mkdir()
    plugin.write_text('{"mcpServers":"./.mcp.json"}')
    config = tmp_path / ".mcp.json"
    spec = {"command": str(binary), "args": ["--mode"], "env": {"PROFILE": "local"}}
    config.write_text(json.dumps({"mcpServers": {"cua_repl": spec}}))
    hashes = ":".join(hashlib.sha256(p.read_bytes()).hexdigest() for p in (plugin, config, binary))
    monkeypatch.setenv("MAC_CUA_CONFIG", str(config))
    monkeypatch.setenv("MAC_CUA_SHA256", hashes)
    child = Mock()
    child.exe.return_value = str(binary)
    child.cmdline.return_value = [str(binary), "--mode"]
    child.create_time.return_value = binary.stat().st_mtime + 60
    child.environ.return_value = {"PROFILE": "local"}
    parent = Mock()
    parent.children.return_value = [child]
    monkeypatch.setattr("mac_system.agents.codex_runtime.psutil.Process", lambda pid: parent)
    ready = child.create_time.return_value + 1
    assert _verified_computer_bridge(42, ready - 2) is None
    other = Mock()
    other.cmdline.return_value = [str(binary)]
    parent.children.return_value = [other, child]
    assert _verified_computer_bridge(42, ready) is child
    other.cmdline.return_value = child.cmdline.return_value
    for children in ([child, other], [other, child], [child, child]):
        parent.children.return_value = children
        assert _verified_computer_bridge(42, ready) is None
    parent.children.return_value = [child]
    for method, changed in ((child.exe, "/other"), (child.create_time, 1),
                            (child.cmdline, ["other"]), (child.environ, {"PROFILE": "other"})):
        saved, method.return_value = method.return_value, changed
        assert _verified_computer_bridge(42, ready) is None
        method.return_value = saved
    for path in (binary, config, plugin):
        saved = path.read_bytes()
        path.write_bytes(saved + b" ")
        assert _verified_computer_bridge(42, ready) is None
        path.write_bytes(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,choice,action", [
    ("url", "取消本次请求", "cancel"), ("form", "拒绝本次", "decline"),
    ("explicit-input", "取消本次请求", "cancel"),
])
async def test_mcp_data_or_url_waits_for_manual_resolution(
    root_context, authorized_native_approval, mode, choice, action,
):
    session, engine = root_context
    pid = authorized_native_approval
    engine.store.set_native_thread(pid, "thread-1")
    engine.store.set_turn(pid, turn_id="turn-1", status="running")
    enable_once(session, pid)
    params = mcp_params()
    params["mode"] = mode
    if mode == "url":
        params.pop("requestedSchema")
        params["url"] = "https://example.invalid/?auth=private-test-value"
    elif mode == "explicit-input":
        params["mode"] = "form"
        params["_meta"]["codex_requires_user_input"] = True
        params["_meta"]["tool_params"]["value"] = "private-test-value"
    else:
        params["requestedSchema"]["properties"]["name"] = {"type": "string", "default": "private-test-value"}
    request = codex_request(MCP_ELICITATION, params, mcp_origin=lambda: True)
    assert request.authorization(engine.service, pid) is None
    engine.feishu_bridge = SimpleNamespace(_send_interactive=AsyncMock(return_value="om-manual"))
    pending = asyncio.create_task(engine._request_native_approval(
        pid, request, reply=NativeApprovalReply(lambda: True, AsyncMock()),
    ))
    await asyncio.sleep(0)
    interaction = session.exec(select(QuestionInteraction).where(QuestionInteraction.status == "pending")).one()
    card = str(engine.feishu_bridge._send_interactive.await_args)
    assert "private-test-value" not in card and "允许本次" not in card and "本会话允许" not in card and choice in card
    assert not pending.done()
    question = engine.service.get_questions_for_interaction(interaction.id)[0]
    await engine.service.submit_question_answer(question.id, choice, choice, False, "user")
    await engine.service.resolve_question_interaction(interaction.id)
    assert resolve_root_user_input(engine.service, interaction.id)
    assert await asyncio.wait_for(pending, 1) == {"action": action, "content": None, "_meta": None}
