import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from mac_system.config import Settings
from mac_system.core.notification_service import deliver_card, retry_notification
from mac_system.core.project_service import ProjectService
from mac_system.core.root_sessions import RootSessionStore
from mac_system.core.wechat_notifications import (
    queue_overdue_questions, queue_wechat_reminder, retry_wechat_reminder,
)
from mac_system.models import (
    ASYNC_USER_INPUT_STAGE, NotificationOutbox, Project, ProjectDecision, ProjectUser,
    QuestionInteraction,
)


@pytest.fixture
def service(tmp_path):
    (tmp_path / "account.json").write_text(json.dumps({
        "botToken": "private-bot-token", "botId": "bot", "userId": "recipient",
        "baseUrl": "https://ilinkai.weixin.qq.com/",
    }))
    (tmp_path / "state.json").write_text(json.dumps({
        "contextTokens": {"bot:recipient": "private-context"},
    }))
    bind = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(bind)
    with Session(bind) as session:
        value = ProjectService(session)
        value.settings = Settings(_env_file=None, WECHAT_NOTIFICATIONS_ENABLED=True,
                                  WECHAT_CREDENTIALS_DIR=tmp_path)
        session.add(Project(id="p", name="Demo", workspace_path=str(tmp_path),
                            feishu_chat_id="oc-demo"))
        session.add(QuestionInteraction(id="q", project_id="p", batch_key="native",
                                        stage="native_approval", requested_to="project_owner"))
        session.commit()
        yield value


def queue(service, interaction=True):
    return queue_wechat_reminder(service, event_key="interaction:q" if interaction else "failure:turn",
                                 project_id="p", interaction_id="q" if interaction else None)


def user_waiting(service):
    interaction = service.get_question_interaction("q")
    interaction.requested_to = "user"
    service.session.add(interaction)
    service.session.commit()
    return interaction


def fake_api(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr("mac_system.core.wechat_notifications.httpx.AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "sent", "rejected", "ambiguous", "answered", "switched", "group", "legacy", "off",
])
async def test_overdue_question_never_posts_another_card(service, monkeypatch, case):
    interaction = user_waiting(service)
    interaction.stage = ASYNC_USER_INPUT_STAGE
    interaction.created_at = datetime.utcnow() - timedelta(minutes=31)
    project = service.require_project("p")
    if case == "group":
        project.feishu_chat_type = "group"
    service.session.add(ProjectUser(project_id="p", open_id="ou-owner", role="owner"))
    service.session.commit()
    store = RootSessionStore(service.session)
    store.set_native_thread("p", "native")
    bridge = AsyncMock()
    bridge._send_interactive.return_value = "om-original"
    await deliver_card(
        service, bridge, dedupe_key="original", project_id="p", recipient_id="oc-demo",
        recipient_type="chat_id", intent_type="question", card={"text": "private question"},
        projection_key="question:q", subject_type="question_interaction", subject_id="q",
    )
    if case == "legacy":
        notice = service.enqueue_notification(
            project_id="p", recipient_id="oc-demo", recipient_type="chat_id",
            dedupe_key="question-reminder-q", intent_type="progress",
            payload={"card": {}, "subject_type": "question_reminder"},
        )
        await retry_notification(service, bridge, notice)
        assert notice.status == "terminal_failed"
    if case == "off":
        service.settings.wechat_notifications_enabled = False

    def scan(minutes=30):
        queue_overdue_questions(service, cutoff=datetime.utcnow() - timedelta(minutes=minutes))

    scan(32)
    wechat = select(NotificationOutbox).where(NotificationOutbox.channel == "wechat")
    assert not service.session.exec(wechat).all()
    scan()
    scan()
    if case in {"legacy", "off"}:
        assert not service.session.exec(wechat).all()
        bridge._send_interactive.assert_awaited_once()
        return
    row = service.session.exec(wechat).one()
    assert "private" not in row.payload["text"]
    assert "原卡发送时间" in row.payload["text"]

    def respond(request):
        if case == "ambiguous":
            raise httpx.ReadTimeout("unknown", request=request)
        return httpx.Response(200, json={"ret": 0 if case == "sent" else -2})

    fake_api(monkeypatch, respond)
    await retry_wechat_reminder(service, row)
    scan()
    scan()
    urgent = service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.intent_type == "question_urgent",
    )).all()
    if case in {"sent", "ambiguous", "group"}:
        assert not urgent
    else:
        (fallback,) = urgent
        if case == "answered":
            await service.resolve_question_interaction("q")
        if case == "switched":
            store.set_native_thread("p", "another")
        await retry_notification(service, bridge, fallback)
        await retry_notification(service, bridge, fallback)
        if case == "rejected":
            bridge.urgent_app.assert_awaited_once_with("om-original", "ou-owner")
            assert fallback.status == "sent"
        else:
            bridge.urgent_app.assert_not_called()
            assert fallback.status == "terminal_failed"
    bridge._send_interactive.assert_awaited_once()
    bridge.update_card.assert_not_called()


def test_reminders_require_user_waiting_and_dedupe_without_secrets(service):
    assert queue(service) is None
    user_waiting(service)
    row = queue(service)
    assert queue(service).id == row.id
    assert row.channel == "wechat"
    assert row.recipient_id == "recipient"
    assert "审批" in row.payload["text"]
    assert "openChatId=oc-demo" in row.payload["text"]
    assert "private" not in json.dumps(row.payload)
    service.settings.wechat_notifications_enabled = False
    assert queue(service, False) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("response_body", [{"ret": 0}, {"message_id": "wechat-message-id"},
                                          {"message_id": 12345678901234567890}])
async def test_delivery_uses_existing_context_and_sends_once(service, monkeypatch, response_body):
    user_waiting(service)
    row = queue(service)
    requests = []

    def respond(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body["msg"]["context_token"] == "private-context"
        assert body["msg"]["to_user_id"] == "recipient"
        assert request.headers["Authorization"] == "Bearer private-bot-token"
        return httpx.Response(200, json=response_body)

    fake_api(monkeypatch, respond)
    await retry_wechat_reminder(service, row)
    await retry_wechat_reminder(service, row)
    assert len(requests) == 1
    assert row.status == "sent"
    assert row.attempt_count == 1
    if "message_id" in response_body:
        assert row.provider_message_id == str(response_body["message_id"])


@pytest.mark.asyncio
async def test_resolved_interaction_cancels_queued_reminder(service, monkeypatch):
    interaction = user_waiting(service)
    row = queue(service)
    interaction.status = "answered"
    service.session.add(interaction)
    service.session.commit()
    fake_api(monkeypatch, lambda _: pytest.fail("resolved interaction must not send"))
    await retry_wechat_reminder(service, row)
    assert row.status == "terminal_failed"
    assert row.attempt_count == 0


@pytest.mark.parametrize("failure,expected", [
    ("business", "terminal_failed"), ("connect", "failed"),
    ("read_timeout", "terminal_failed"), ("rate_limit", "failed"),
    ("unconfirmed", "terminal_failed"), ("conflicting_ack", "terminal_failed"),
])
@pytest.mark.asyncio
async def test_delivery_failure_semantics(service, monkeypatch, failure, expected):
    row = queue(service, False)

    def respond(request):
        if failure == "connect":
            raise httpx.ConnectError("offline", request=request)
        if failure == "read_timeout":
            raise httpx.ReadTimeout("unknown delivery", request=request)
        if failure == "rate_limit":
            return httpx.Response(429)
        if failure == "unconfirmed":
            return httpx.Response(200, json={})
        if failure == "conflicting_ack":
            return httpx.Response(200, json={"ret": -2, "message_id": "not-accepted"})
        return httpx.Response(200, json={"ret": -14, "errmsg": "private provider response"})

    fake_api(monkeypatch, respond)
    await retry_wechat_reminder(service, row)
    assert row.status == expected
    assert "private" not in row.last_error


@pytest.mark.asyncio
async def test_failure_reports_queue_even_if_feishu_fails_and_dedupe(service):
    bridge = type("Bridge", (), {"_send_interactive": AsyncMock(side_effect=httpx.ConnectError("offline"))})()
    for intent, lifecycle in [("progress", "failed"), ("report", "published")]:
        with pytest.raises(httpx.ConnectError):
            await deliver_card(service, bridge, dedupe_key=f"{intent}:{lifecycle}",
                               recipient_id="chat", recipient_type="chat_id", intent_type=intent,
                               card={}, project_id="p", lifecycle_status=lifecycle)
    assert service.session.exec(select(NotificationOutbox).where(NotificationOutbox.channel == "wechat")).all() == []
    for _ in range(2):
        with pytest.raises(httpx.ConnectError):
            await deliver_card(service, bridge, dedupe_key="failed-turn", recipient_id="chat",
                               recipient_type="chat_id", intent_type="report", card={},
                               project_id="p", lifecycle_status="failed")
    assert len(service.session.exec(select(NotificationOutbox).where(NotificationOutbox.channel == "wechat")).all()) == 1


@pytest.mark.asyncio
async def test_outbox_dispatches_wechat_without_feishu_accounts(service, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from mac_system.api import main

    row = queue(service, False)
    row.updated_at = datetime.utcnow() - timedelta(seconds=10)
    service.session.add(row)
    service.session.commit()

    @contextmanager
    def scope():
        yield service.session

    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError

    send = AsyncMock()
    monkeypatch.setattr(main, "get_feishu_bot_accounts", lambda _: {})
    monkeypatch.setattr(main, "session_scope", scope)
    monkeypatch.setattr(main, "ProjectService", lambda _: service)
    monkeypatch.setattr(main.asyncio, "sleep", tick)
    monkeypatch.setattr(main, "retry_wechat_reminder", send)
    monkeypatch.setattr(main, "retry_notification", AsyncMock(side_effect=AssertionError("wrong channel")))
    with pytest.raises(asyncio.CancelledError):
        await main._drain_notification_outbox(service.session.get_bind(), None, service.settings)
    send.assert_awaited_once_with(service, row)


def owner_choice(service, *, status="requires_user", project_id="p", continue_execution=False):
    decision = ProjectDecision(
        id="choice", project_id=project_id, question="private question",
        decision="private recommendation", rationale="private rationale",
        options=[{"id": "go", "label": "private option"}], status=status,
        decision_type="advice",
        answer_payload={"continue_execution": continue_execution},
    )
    service.session.add(decision)
    service.session.commit()
    return decision


@pytest.mark.asyncio
async def test_only_successful_advice_retry_replaces_old_choice_and_queues_reminder(service):
    old = owner_choice(service)
    old.request_item_id = "report:old"
    new = ProjectDecision(
        id="new", project_id="p", request_item_id="report:new:next-step-options",
        question="继续吗？", decision="继续", rationale="测试", options=[{"label": "继续"}],
        status="requires_user", decision_type="advice",
    )
    service.session.add(new)
    service.session.commit()
    bridge = AsyncMock()
    bridge._send_interactive.side_effect = ["om-old", httpx.ConnectError("offline"), "om-new"]

    async def publish(row):
        return await deliver_card(
            service, bridge, dedupe_key=row.id, recipient_id="oc-demo", recipient_type="chat_id",
            intent_type="advice", card={}, project_id="p", projection_key=f"decision:{row.id}",
            subject_type="project_decision", subject_id=row.id, lifecycle_status="requires_user",
        )

    await publish(old)
    with pytest.raises(httpx.ConnectError):
        await publish(new)
    service.update_project_decision(new.id, status="delivery_failed")
    assert service.open_owner_choice(old.id)
    assert not service.open_owner_choice(new.id)
    notice = service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == new.id)).one()
    assert await retry_notification(service, bridge, notice) == "om-new"
    assert service.open_owner_choice(new.id).card_message_id == "om-new"
    assert old.status == "superseded"
    await publish(old)
    assert service.get_card_projection("decision:choice").lifecycle_status == "superseded"
    assert bridge._send_interactive.await_count == 3
    reminders = service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.channel == "wechat")).all()
    assert len(reminders) == 2
    stale = next(n for n in reminders if n.payload["decision_id"] == old.id)
    await retry_wechat_reminder(service, stale)
    assert stale.status == "terminal_failed" and not stale.attempt_count
    assert not service.claim_owner_choice(old.id, "继续", "ou-owner", "wechat")
    assert service.claim_owner_choice(new.id, "继续", "ou-owner", "feishu", message_id="om-new")


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["advice", "decision"])
async def test_owner_choice_cards_notify_once_across_card_publications(service, intent):
    owner_choice(service)
    bridge = type("Bridge", (), {"_send_interactive": AsyncMock(return_value="card")})()
    for publication in ("initial", "retry", "replacement"):
        await deliver_card(
            service, bridge, dedupe_key=f"{intent}:{publication}",
            recipient_id="chat", recipient_type="chat_id", intent_type=intent,
            card={}, project_id="p", subject_type="project_decision",
            subject_id="choice", lifecycle_status="requires_user",
        )
    rows = service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.channel == "wechat")).all()
    assert len(rows) == 1
    assert rows[0].dedupe_key == "wechat:decision:choice"
    assert rows[0].payload["decision_id"] == "choice"
    assert "选择" in rows[0].payload["text"]
    assert "Demo" in rows[0].payload["text"]
    assert "openChatId=oc-demo" in rows[0].payload["text"]
    assert "private" not in json.dumps(rows[0].payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["applied", "resolved_by_user"])
async def test_owner_handled_or_answered_choice_does_not_notify(service, status):
    owner_choice(service, status=status)
    bridge = type("Bridge", (), {"_send_interactive": AsyncMock(return_value="card")})()
    await deliver_card(
        service, bridge, dedupe_key="stale-choice-card", recipient_id="chat",
        recipient_type="chat_id", intent_type="advice", card={}, project_id="p",
        subject_type="project_decision", subject_id="choice", lifecycle_status="requires_user",
    )
    assert service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.channel == "wechat")).all() == []


def test_owner_choice_cannot_notify_another_project(service):
    owner_choice(service, project_id="another-project")
    assert queue_wechat_reminder(
        service, event_key="decision:choice", project_id="p", decision_id="choice",
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["advice", "decision"])
async def test_optional_choice_while_owner_continues_does_not_notify(service, intent):
    owner_choice(service, continue_execution=True)
    bridge = type("Bridge", (), {"_send_interactive": AsyncMock(return_value="card")})()
    await deliver_card(
        service, bridge, dedupe_key="parallel-options", recipient_id="chat",
        recipient_type="chat_id", intent_type=intent, card={}, project_id="p",
        subject_type="project_decision", subject_id="choice", lifecycle_status="requires_user",
    )
    assert service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.channel == "wechat")).all() == []
    bridge._send_interactive.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded_by", ["answered", "continuing"])
async def test_owner_choice_superseded_before_delivery_is_not_sent(service, monkeypatch, superseded_by):
    decision = owner_choice(service)
    row = queue_wechat_reminder(
        service, event_key="decision:choice", project_id="p", decision_id=decision.id,
    )
    if superseded_by == "answered":
        decision.status = "resolved_by_user"
    else:
        decision.answer_payload = {"continue_execution": True}
    service.session.add(decision)
    service.session.commit()
    fake_api(monkeypatch, lambda _: pytest.fail("answered decision must not be sent"))
    await retry_wechat_reminder(service, row)
    assert row.status == "terminal_failed"
    assert row.attempt_count == 0
    assert "resolved" in row.last_error


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "async", "conversation", "advice", "record_only", "embedded", "retry", "question_retry",
    "changed", "ambiguous", "quoted", "unbound", "approval", "feishu_first", "replaced",
    "receipt_retry", "rebound", "changed_chat", "receipt_timeout", "superseded",
])
async def test_bound_wechat_number_uses_original_action_once(service, monkeypatch, kind):
    from unittest.mock import Mock
    from mac_system.core.wechat_choices import binding_for, route_reply, submit_reply
    from mac_system.core.wechat_notifications import _account
    from mac_system.feishu.handlers import FeishuHandlerContext
    from mac_system.models import EventLog, Question

    account = _account(service)
    receipts = select(NotificationOutbox).where(NotificationOutbox.intent_type == "choice_receipt")
    human = service.get_human_id("ou-owner")
    service.settings.wechat_choice_binding = binding_for(account, human if kind != "unbound" else "someone-else")
    service.session.add(ProjectUser(project_id="p", open_id="ou-owner", role="owner"))
    form = user_waiting(service)
    form.stage = "native_approval" if kind == "approval" else ASYNC_USER_INPUT_STAGE
    if kind == "conversation":
        form.stage = "conversation"
        resolve = Mock(return_value=True)
        monkeypatch.setattr("mac_system.core.root_agent.resolve_root_user_input", resolve)
    opts = [{"key": "keep", "label": "保留"}, {"key": "go", "label": "继续"}]
    if kind == "record_only":
        opts[1]["action"] = "record_only"
    question = Question(id="q1", interaction_id="q", question_id="1", question="继续还是保留？", options=opts)
    service.session.add(question)
    service.session.commit()
    RootSessionStore(service.session).set_native_thread("p", "native")
    bridge = AsyncMock()
    bridge._send_interactive.return_value = "om-original"
    await deliver_card(service, bridge, dedupe_key="original", project_id="p", recipient_id="oc-demo",
                       recipient_type="chat_id", intent_type="question", card={},
                       projection_key="question:q", subject_type="question_interaction", subject_id="q")
    requests = []

    def respond(request):
        if request.url.path.endswith("/getupdates"):
            return httpx.Response(200, json={"msgs": [{
                "from_user_id": account["userId"], "to_user_id": account["botId"],
                "message_type": 1, "message_id": 3, "create_time_ms": now,
                "item_list": [{"type": 1, "text_item": {"text": "2"},
                               "ref_msg": {"svr_id": "18446744073709551614"}}],
            }]})
        requests.append(json.loads(request.content)["msg"]["item_list"][0]["text_item"]["text"])
        if len(requests) == 2 and kind == "receipt_retry":
            raise httpx.ConnectError("offline", request=request)
        if len(requests) == 2 and kind == "receipt_timeout":
            raise httpx.ReadTimeout("unknown delivery", request=request)
        if kind in {"quoted", "superseded"}:
            return httpx.Response(200, json={"message_id": 2**64 - 1 - len(requests)})
        return httpx.Response(200, json={"ret": 0})

    fake_api(monkeypatch, respond)
    owner = kind in {"advice", "record_only", "embedded", "retry", "feishu_first", "replaced", "superseded"}
    if not owner:
        notice = queue(service)
        await retry_wechat_reminder(service, notice)
        assert notice.status == "sent"
        if kind in {"approval", "unbound"}:
            assert "继续还是保留" not in requests[0]
            assert "choice" not in notice.payload
            assert not service.session.exec(receipts).all()
            return
        assert "1. 保留" in requests[0] and "2. 继续" in requests[0]

    if owner or kind in {"ambiguous", "quoted"}:
        decision = owner_choice(service)
        decision.options = opts
        decision.card_message_id = "om-decision"
        if kind == "advice":
            decision.answer_payload = {"jev_hint": {"option": 1, "probability": 0.91, "threshold": 0.9}}
        if kind == "embedded":
            decision.answer_payload = {"embedded_report": True, "report_card": {
                "projection_key": "report:turn", "subject_id": "turn", "content": "原始报告",
            }}
        service.session.commit()
        bridge._send_interactive.return_value = "om-decision"
        await deliver_card(
            service, bridge, dedupe_key="advice", project_id="p", recipient_id="oc-demo",
            recipient_type="chat_id", intent_type="advice", card={},
            projection_key="report:turn" if kind == "embedded" else "decision:choice",
            subject_id="turn" if kind == "embedded" else "choice",
            subject_type="root_turn" if kind == "embedded" else "project_decision",
            lifecycle_status="requires_user",
        )
        choice = queue_wechat_reminder(service, project_id="p", event_key="decision:choice", decision_id="choice")
        await retry_wechat_reminder(service, choice)
        assert "2. 继续" in requests[-1]
        if kind == "advice":
            assert "JEV 偏好预测 · 第 1 项" in requests[-1]
        if kind == "record_only":
            assert "2. 继续【仅记录】" in requests[-1]
    if kind == "changed":
        question.options = list(reversed(opts))
        service.session.commit()

    orchestrator = Mock(rotate_root_progress_for_timeline_event=AsyncMock())
    ctx = FeishuHandlerContext(bridge, service, orchestrator)
    bridge.reset_mock()
    if kind in {"retry", "question_retry"}:
        bridge.update_card.side_effect = [httpx.ConnectError("offline"), None]

    async def dispatch(account_id, project_id, payload):
        assert (account_id, project_id) == ("default", "p")
        # Between the inbox match and the account handler, the original
        # card may have changed or a Feishu action may have won the claim.
        if kind == "feishu_first":
            assert service.claim_owner_choice("choice", "保留", "ou-owner", "feishu")
        if kind == "replaced":
            service.get_card_projection_by_message_id("om-decision").subject_id = "another-choice"
            service.session.commit()
        await submit_reply(ctx, project_id, payload)

    send = AsyncMock(side_effect=dispatch)
    now = int(datetime.now(timezone.utc).timestamp() * 1000) + 100
    if kind == "superseded":
        decision.request_item_id = "report:before"
        service.session.add(ProjectDecision(
            id="after", project_id="p", request_item_id="report:after", decision_type="advice",
            question="继续？", decision="继续", rationale="已执行", options=opts,
            status="resolved_by_user", card_message_id="om-after",
        ))
        service.session.commit()
        assert service.supersede_report_advice() == 1
        service.session.commit()
        await route_reply(service, account, send, "3", now, "2", quoted_id=choice.provider_message_id)
        send.assert_not_awaited()
        assert decision.user_override is None and not service.session.exec(receipts).all()
        hint = service.session.exec(select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key.like("wechat:guidance:%"))).one()
        await retry_wechat_reminder(service, hint)
        assert "已被新建议替代" in requests[-1] and "未提交" in requests[-1]
        return
    if kind == "quoted":
        from functools import partial
        from mac_system.core.wechat_inbox import receive_choices

        assert "引用" in requests[0]
        await receive_choices(service, partial(route_reply, service, account, send))
        assert decision.status == "requires_user"
    else:
        await route_reply(service, account, send, "1", now - 5000, "2")
        await route_reply(service, account, send, "2", now, "9")
        send.assert_not_awaited()
        await route_reply(service, account, send, "3", now, "2")
    if kind in {"feishu_first", "replaced"}:
        send.assert_awaited_once()
        bridge.update_card.assert_not_awaited()
        bridge._send_interactive.assert_not_awaited()
        orchestrator.schedule_root_agent.assert_not_called()
        assert decision.user_override == ("保留" if kind == "feishu_first" else None)
        assert not service.session.exec(receipts).all()
        return
    if kind == "changed":
        send.assert_not_awaited()
        assert not service.session.exec(receipts).all()
        return
    if kind == "ambiguous":
        send.assert_not_awaited()
        assert not service.session.exec(receipts).all()
        hint = service.session.exec(select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key.startswith("wechat:guidance:"))).one()
        await retry_wechat_reminder(service, hint)
        assert hint.status == "sent" and "未提交" in requests[-1]
        for item in (choice, notice):
            assert "#" + item.payload["choice"][:6].upper() + " 2" in requests[-1]
        await route_reply(service, account, send, "4", now, "#" + notice.payload["choice"][:6] + " 2")
    await route_reply(service, account, send, "3", now, "2")
    send.assert_awaited_once()
    assert ctx.choice_channel == "feishu"
    target = "om-decision" if owner else "om-original"
    bridge.update_card.assert_awaited_once()
    original, card = bridge.update_card.await_args.args
    assert original == target and "微信已作答" in str(card) and "继续" in str(card)
    if owner:
        assert ("未启动新任务" if kind == "record_only" else "已提交执行") in str(card["body"])
    assert "button" not in str(card) and "submit_selected_options" not in str(card)
    if kind == "embedded":
        assert "原始报告" in str(card)
    if kind in {"retry", "question_retry"}:
        pending = service.session.exec(select(NotificationOutbox).where(
            NotificationOutbox.status == "failed", NotificationOutbox.channel == "feishu")).one()
        assert pending.payload["update_message_id"] == target
        if kind == "question_retry":
            assert form.card_message_id == target
        await retry_notification(service, bridge, pending)
        assert bridge.update_card.await_count == 2 and bridge.update_card.await_args.args == (target, card)
    bridge.delete_message.assert_not_awaited()
    bridge._send_interactive.assert_not_awaited()
    projection = service.get_card_projection_by_message_id(target)
    assert projection.lifecycle_status == "resolved_by_user"
    assert projection.selected_action == "继续"
    if kind == "conversation":
        resolve.assert_called_once_with(service, "q")
    if kind in {"record_only", "conversation"}:
        orchestrator.schedule_root_agent.assert_not_called()
    else:
        orchestrator.schedule_root_agent.assert_called_once()
    if owner:
        assert decision.user_override == "继续"
        assert decision.card_message_id == target
        assert service.claim_owner_choice("choice", "保留", "ou-owner", "feishu") is None
    else:
        assert form.status == "answered" and form.card_message_id == target
        assert not service.claim_question_interaction("q", resolution_source="user:ou-owner")
        assert service.get_question_answer("q1").answer == "go"
        if kind != "conversation":
            assert orchestrator.schedule_root_agent.call_args.kwargs["expected_thread_id"] == "native"
    event = service.session.exec(select(EventLog).where(EventLog.message == "User choice recorded")).one()
    assert event.meta["channel"] == "wechat"
    receipt = service.session.exec(receipts).one()
    assert receipt.channel == "wechat" and receipt.payload["choice_receipt"] == event.id
    assert "继续" not in str(receipt.payload) and "choice" not in receipt.payload
    before = len(requests)
    if kind == "rebound":
        service.settings.wechat_choice_binding = binding_for(account, "another-user")
    if kind == "changed_chat":
        project = service.require_project("p")
        project.feishu_chat_id = "other-chat"
        service.session.commit()
    await retry_wechat_reminder(service, receipt)
    await retry_wechat_reminder(service, receipt)
    if kind in {"rebound", "changed_chat"}:
        assert receipt.status == "terminal_failed" and len(requests) == before
        return
    if kind == "receipt_timeout":
        assert receipt.status == "terminal_failed" and len(requests) == before + 1
        return
    assert receipt.status == "sent"
    assert len(requests) == before + (2 if kind == "receipt_retry" else 1)
    expected = "已记录选项 2「继续」，不会启动任务" if kind == "record_only" else "已提交选项 2「继续」"
    assert requests[-1] == f"MAC · Demo\n✅ {expected}"
    send.assert_awaited_once()


def test_choice_receipt_rolls_back_with_uncommitted_answer(service):
    decision = owner_choice(service)
    original = queue_wechat_reminder(service, project_id="p", event_key="decision:choice", decision_id=decision.id)
    original.status = "sent"
    original.payload = {**original.payload, "choice": "a" * 64}
    service.session.commit()
    service.update_project_decision(
        decision.id, status="resolved_by_user", user_override="private option",
        user_choice_actor="ou-owner", choice_channel="wechat", commit=False,
    )
    receipts = select(NotificationOutbox).where(NotificationOutbox.intent_type == "choice_receipt")
    assert service.session.exec(receipts).one().status == "pending"
    service.session.rollback()
    assert decision.status == "requires_user"
    assert not service.session.exec(receipts).all()


@pytest.mark.asyncio
async def test_renewal_uses_last_private_contact_not_outgoing_or_stale_reminder(service, monkeypatch):
    from mac_system.core.wechat_choices import HOUR, queue_window_warning
    from mac_system.core.wechat_inbox import _path, _write
    from mac_system.core.wechat_notifications import _account
    from scripts import wechat_window

    account = _account(service)
    path = _path(service, account)
    now = 1800000000000
    last = now - 23 * HOUR
    _write(path, {"context_time": last, "context": "first"})
    assert queue_window_warning(service, account, now_ms=now - 1) is None
    assert queue_window_warning(service, account, now_ms=now + HOUR) is None
    notice = queue_window_warning(service, account, now_ms=now)
    assert notice.id == queue_window_warning(service, account, now_ms=now + 1000).id
    assert "续" in notice.payload["text"]
    _write(path, {"context_time": now, "context": "new"})
    fake_api(monkeypatch, lambda _: pytest.fail("a renewed window needs no warning"))
    await retry_wechat_reminder(service, notice)
    assert notice.status == "terminal_failed"
    monkeypatch.setattr(wechat_window, "time", lambda: (now + 23 * HOUR) / 1000)
    target = wechat_window.binding_for(account, "")
    assert await wechat_window.check(service, "other") == "recipient_changed"
    async def receive(*_):
        _write(path, {"context_time": now + 23 * HOUR, "context": "renewed"})
    monkeypatch.setattr(wechat_window, "receive_choices", receive)
    assert await wechat_window.check(service, target) == "refreshed"
    assert await wechat_window.check(service, target) == "not_due"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sent", "rejected", "expired", "unavailable"])
async def test_window_notifier_sends_once_with_fresh_context(service, monkeypatch, mode):
    from mac_system.core.wechat_inbox import _path, _write
    from scripts import wechat_window

    account = wechat_window._account(service)
    expected = wechat_window.binding_for(account, "")
    _write(_path(service, account), {"context_time": 1800000000000, "context": "new-context"})
    now = 1800000000000 + 23.5 * wechat_window.HOUR
    monkeypatch.setattr(wechat_window, "time", lambda: now / 1000)
    monkeypatch.setattr("mac_system.core.wechat_notifications.time", lambda: now / 1000)
    poll = AsyncMock(side_effect=wechat_window.InboxError if mode == "unavailable" else None)
    monkeypatch.setattr(wechat_window, "receive_choices", poll)
    desktop = []
    monkeypatch.setattr(wechat_window.subprocess, "run", lambda args, **kw: desktop.append(args))
    calls = []
    def respond(request):
        calls.append(json.loads(request.content)["msg"])
        return httpx.Response(200, json={"ret": -2 if mode == "rejected" else 0})
    fake_api(monkeypatch, respond)
    if mode == "expired":
        notice = wechat_window.queue_window_warning(service, account, now_ms=now)
        now += wechat_window.HOUR
        await retry_wechat_reminder(service, notice)
        assert notice.status == "terminal_failed"
        assert await wechat_window.check(service, expected) == "expired"
        assert not desktop and not calls
        return
    if mode in ("rejected", "unavailable"):
        for _ in range(2):
            assert (await wechat_window.check(service, expected)).endswith("desktop_sent")
        assert len(desktop) == 1 and len(calls) == int(mode == "rejected")
        return
    assert await wechat_window.check(service, expected) == "sent"
    poll.side_effect = wechat_window.InboxError
    assert await wechat_window.check(service, expected) == "sent"
    assert not desktop and len(calls) == 1 and calls[0]["context_token"] == "new-context"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["sent", "terminal_failed", "failed", "absent"])
async def test_managed_window_uses_gui_only_as_backup(service, monkeypatch, state):
    from mac_system.core.wechat_inbox import _path, _write
    from scripts import wechat_window as job

    account = job._account(service)
    expected = job.binding_for(account, "")
    service.settings.wechat_choice_binding = job.binding_for(account, "owner")
    last = 1800000000000
    now = last + 23 * job.HOUR
    _write(_path(service, account), {"context_time": last, "context": "valid"})
    monkeypatch.setattr(job, "time", lambda: now / 1000)
    monkeypatch.setattr("mac_system.core.wechat_notifications.time", lambda: now / 1000)
    poll = AsyncMock(side_effect=AssertionError("GUI must not consume the inbox"))
    monkeypatch.setattr(job, "receive_choices", poll)
    fake_api(monkeypatch, lambda _: pytest.fail("no extra WeChat post"))
    alerts = []
    monkeypatch.setattr(job.subprocess, "run", lambda args, **kw: alerts.append(args))
    if state != "absent":
        row = job.queue_window_warning(service, account, now_ms=now)
        row.status = state
        service.session.commit()
    await job.check(service, expected)
    assert len(alerts) == int(state == "terminal_failed")
    now += job.HOUR // 2
    for _ in range(2):
        await job.check(service, expected)
    assert len(alerts) == int(state != "sent")
    poll.assert_not_awaited()
    if state == "failed":
        await retry_wechat_reminder(service, row)
        assert row.status == "terminal_failed"
    if state == "absent":
        assert job.queue_window_warning(service, account, now_ms=now) is None


@pytest.mark.asyncio
async def test_rejected_window_waits_for_new_inbound_contact(service, monkeypatch):
    from mac_system.core.wechat_inbox import _path, _write
    from mac_system.core.wechat_notifications import _account
    path = _path(service, _account(service))
    _write(path, {"context": "private-context", "context_time": 1})
    sent = []

    def respond(request):
        sent.append(json.loads(request.content)["msg"]["context_token"])
        return httpx.Response(200, json={"ret": -2 if len(sent) == 1 else 0})

    fake_api(monkeypatch, respond)
    for i in range(3):
        if i == 2:
            stamp = datetime.now(timezone.utc) + timedelta(seconds=1)
            _write(path, {"context": "fresh", "context_time": int(stamp.timestamp() * 1000)})
        row = queue_wechat_reminder(service, event_key=f"failure:{i}", project_id="p")
        await retry_wechat_reminder(service, row)
        assert row.status == ("sent" if i == 2 else "terminal_failed")
    assert sent == ["private-context", "fresh"]


@pytest.mark.asyncio
@pytest.mark.parametrize("subject,phase", [("root_agent", "running"), ("root_turn", "owner_reviewing")])
async def test_delayed_status_never_reopens_finished_card(service, subject, phase):
    from mac_system.models import CardProjection
    notice = service.enqueue_notification(
        dedupe_key="late-update", recipient_id="oc-demo", recipient_type="chat_id", project_id="p",
        intent_type="progress", payload={"projection_key": "old", "subject_type": subject,
                                         "lifecycle_status": phase, "card": {"body": {}}},
    )
    service.session.add(CardProjection(id="new", project_id="p", projection_key="new", subject_id="p",
                                       provider_message_id="om-new", lifecycle_status="completed"))
    service.session.commit()
    bridge = AsyncMock()
    await retry_notification(service, bridge, notice)
    assert notice.status == "cancelled" and not bridge.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False])
async def test_lost_send_ack_reuses_feishu_uuid(service, expired):
    from mac_system.feishu.bridge import FeishuBridge
    bridge = FeishuBridge("test", "test")
    bridge._request = AsyncMock(side_effect=[asyncio.CancelledError(), {"data": {"message_id": "om-1"}}])
    try:
        with pytest.raises(asyncio.CancelledError):
            await deliver_card(service, bridge, dedupe_key="one-send", project_id="p",
                               recipient_id="oc-demo", recipient_type="chat_id", intent_type="report",
                               card={"body": {}}, subject_type="root_turn")
        row = service.session.exec(select(NotificationOutbox)).one()
        assert row.status == "sending"
        uuid = bridge._request.call_args.kwargs["json_data"]["uuid"]
        assert row.payload["delivery_uuid"] == uuid
        if expired:
            row.created_at = datetime.utcnow() - timedelta(hours=2)
            service.session.commit()
        service.recover_inflight_notifications()
        await retry_notification(service, bridge, row)
        if expired:
            assert row.status == "terminal_failed" and bridge._request.await_count == 1
        else:
            assert row.status == "sent" and bridge._request.await_count == 2
            assert bridge._request.call_args.kwargs["json_data"]["uuid"] == uuid
    finally:
        await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_fallback", [False, True])
async def test_unknown_legacy_send_and_expired_schema_fallback_do_not_repost(service, schema_fallback):
    from mac_system.feishu.bridge import FeishuBridge
    bridge = FeishuBridge("test", "test")
    bridge._request = AsyncMock(side_effect=asyncio.CancelledError())
    try:
        if schema_fallback:
            request = httpx.Request("PATCH", "https://open.feishu.cn/card")
            response = httpx.Response(400, json={"msg": "200830"}, request=request)
            bridge.update_card = AsyncMock(side_effect=httpx.HTTPStatusError(
                "schema conflict", response=response, request=request))
            with pytest.raises(asyncio.CancelledError):
                await deliver_card(service, bridge, dedupe_key="schema", project_id="p",
                                   recipient_id="oc-demo", recipient_type="chat_id", intent_type="progress",
                                   card={"body": {}}, update_message_id="original")
            row = service.session.exec(select(NotificationOutbox)).one()
            assert row.payload["delivery_uuid"] and row.status == "sending"
            row.created_at = datetime.utcnow() - timedelta(hours=2)
            service.session.commit()
            service.recover_inflight_notifications()
        else:
            row = service.enqueue_notification(
                dedupe_key="legacy", project_id="p", recipient_id="oc-demo", recipient_type="chat_id",
                intent_type="progress", payload={"card": {"body": {}}})
            service.claim_notification(row.id)
            service.finish_notification(row.id, error="timeout")
        await retry_notification(service, bridge, row)
        assert row.status == "terminal_failed"
        assert bridge._request.await_count == int(schema_fallback)
    finally:
        await bridge.close()
