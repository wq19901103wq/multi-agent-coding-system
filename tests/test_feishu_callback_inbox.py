import asyncio
import hashlib
import json
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import lark_oapi as lark
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select

from mac_system import database
from mac_system.api import feishu_routes
from mac_system.core.notification_service import deliver_card
from mac_system.core.project_service import ProjectService
from mac_system.feishu import callback_inbox, handlers, ws_client
from mac_system.feishu.accounts import FeishuBotAccount
from mac_system.feishu.callback_inbox import (
    FeishuCallbacksPaused,
    admit_callback,
    begin_callback,
    callback_drain_status,
    claim_callback,
    complete_callback,
    fail_callback,
    record_callback_processed,
    unresolved_callback_status,
)
from mac_system.feishu.models import ButtonAction, MessageAttachment, TextMessage
from mac_system.feishu.ws_client import FeishuWebSocketClient
from mac_system.models import (
    Approval, FeishuCallbackReceipt, FeishuEventLog, NotificationOutbox, Project,
    Question, QuestionInteraction,
)


@pytest.fixture
def callback_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'callback.db'}")
    monkeypatch.setattr(database, "_engine", engine)
    database.init_db()
    yield engine
    engine.dispose()


@pytest.fixture
def message():
    return TextMessage(
        "user",
        "message",
        "hello",
        False,
        chat_id="group",
        chat_type="group",
        created_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
        attachments=[MessageAttachment("file", "file", "notes.txt")],
    )


def test_queue_survives_restart_and_dedup_is_per_account(callback_db, message):
    with Session(callback_db) as session:
        assert admit_callback(session, "first", "same", message, background=True) == "queued"
        assert admit_callback(session, "second", "same", message, background=True) == "queued"
        assert admit_callback(session, "first", "same", message, background=True) == "queued"
    with Session(callback_db) as session:
        assert callback_drain_status(session, pause=True) == {
            "paused": True, "queued": 2, "claimed": 0, "processing": 0,
            "uncertain": 0, "drained": False,
        }
        receipt_id = "message:message"
        assert callback_inbox.queued_callback_ids(session, "first") == [receipt_id]
        assert claim_callback(session, "first", receipt_id, "first-claim") == (message, "same")
        assert claim_callback(session, "first", receipt_id, "second-claim") is None
        assert admit_callback(session, "first", "same", message, background=True) == "busy"
        assert not ProjectService(session, bot_account_id="first").is_event_processed("same")
        assert not ProjectService(session, bot_account_id="second").is_event_processed("same")
        status = callback_drain_status(session)
        assert (status["queued"], status["claimed"], status["drained"]) == (1, 1, False)
        assert begin_callback(session, "first", receipt_id, "first-claim")
        status = callback_drain_status(session)
        assert (status["queued"], status["processing"], status["drained"]) == (1, 1, False)
        with pytest.raises(FeishuCallbacksPaused):
            admit_callback(session, "first", "new", replace(message, message_id="new"), background=True)
        complete_callback(session, "first", receipt_id, "first-claim")
        assert ProjectService(session, bot_account_id="first").is_event_processed("same")
        assert admit_callback(session, "first", "same", message, background=True) == "duplicate"
        assert session.get(FeishuCallbackReceipt, ("first", receipt_id)).payload is None
        assert claim_callback(session, "second", receipt_id, "second-claim") == (message, "same")
        assert begin_callback(session, "second", receipt_id, "second-claim")
        complete_callback(session, "second", receipt_id, "second-claim")
        assert callback_drain_status(session)["drained"]


def test_abandoned_claim_recovers_without_replaying_uncertain_handler(
    callback_db, message, monkeypatch,
):
    receipt_id = "message:message"
    with Session(callback_db) as session:
        admit_callback(session, "bot", "event", message, background=True)
        claim_callback(session, "bot", receipt_id, "original")
        assert callback_drain_status(session)["claimed"] == 1
        assert callback_inbox.queued_callback_ids(session, "bot") == []

        monkeypatch.setattr(callback_inbox, "host_execution_has_exited", lambda witness: True)
        assert callback_inbox.queued_callback_ids(session, "bot") == [receipt_id]
        assert claim_callback(session, "bot", receipt_id, "replacement") == (message, "event")
        fail_callback(session, "bot", receipt_id, "original")
        assert not begin_callback(session, "bot", receipt_id, "original")
        assert begin_callback(session, "bot", receipt_id, "replacement")
        assert callback_inbox.queued_callback_ids(session, "bot") == []
        assert admit_callback(session, "bot", "event", message, background=True) == "uncertain"
        assert callback_drain_status(session, pause=True)["uncertain"] == 1


@pytest.mark.parametrize("business_committed", [False, True])
def test_processing_crash_exposes_unresolved_receipt_without_replay(
    callback_db, monkeypatch, business_committed,
):
    click = ButtonAction(
        open_id="user", action="submit_question_answer", approval_id="question",
        state="ACTIVE", decision_id=None, option_key=None,
        chat_id="chat", message_id="card", extras={"answer": "private form value"},
    )
    receipt_id = "event:click"
    with Session(callback_db) as session:
        admit_callback(session, "bot", "click", click, background=True)
        assert claim_callback(session, "bot", receipt_id, "worker") is not None
        assert begin_callback(session, "bot", receipt_id, "worker")
        if business_committed:
            # Simulate a handler that committed its effect and exited before
            # writing the terminal audit and completing the receipt.
            session.add(Project(id="effect", name="Applied", workspace_path="/tmp"))
            session.commit()

    monkeypatch.setattr(callback_inbox, "host_execution_has_exited", lambda witness: True)
    with Session(callback_db) as session:
        receipt = session.get(FeishuCallbackReceipt, ("bot", receipt_id))
        assert receipt.processing_started_at is not None
        phase_at = receipt.processing_started_at.isoformat()
        assert unresolved_callback_status(session) == [{
            "bot_account_id": "bot", "receipt_id": receipt_id, "provider_event_id": "click",
            "event_type": "card", "action": "submit_question_answer", "status": "processing",
            "last_recorded_phase": "processing", "phase_at_utc": phase_at,
            "terminal_evidence": "no_matching_processed_audit", "processed_audit_id": None,
            "no_replay": True,
        }]
        assert session.get(FeishuCallbackReceipt, ("bot", receipt_id)).status == "processing"
        record_callback_processed(ProjectService(session, bot_account_id="other"), click, "click")
        service = ProjectService(session, bot_account_id="bot")
        record_callback_processed(service, replace(click, message_id="other-card"), "click")
        assert callback_drain_status(session, pause=True)["uncertain"] == 1
        assert admit_callback(session, "bot", "click", click, background=True) == "uncertain"
        assert claim_callback(session, "bot", receipt_id, "retry") is None
        assert (session.get(Project, "effect") is not None) == business_committed

        record_callback_processed(service, click, "click")
        evidence, = unresolved_callback_status(session)
        assert evidence["status"] == "uncertain"
        assert evidence["terminal_evidence"] == "matching_processed_audit"
        assert callback_drain_status(session)["drained"]
        assert unresolved_callback_status(session) == []


@pytest.mark.parametrize("processed", [False, True])
def test_legacy_admission_requires_matching_terminal_audit(callback_db, message, processed):
    with Session(callback_db) as session:
        service = ProjectService(session, bot_account_id="bot")
        service.mark_event_processed("legacy", "message")
        for bot_account_id, status in [
            ("other-bot", "processed"), ("bot", "received"),
            ("bot", "processed" if processed else "duplicate"),
        ]:
            ProjectService(session, bot_account_id=bot_account_id).log_feishu_event(
                open_id=message.open_id, chat_id=message.chat_id, chat_type=message.chat_type,
                event_type="message", event_id="legacy", message_id=message.message_id,
                text=None, action=None, feishu_created_at=None, status=status,
            )
        session.commit()
        result = admit_callback(session, "bot", "legacy", message, background=True)
        assert result == ("duplicate" if processed else "uncertain")
        assert callback_drain_status(session, pause=True)["drained"] is processed


@pytest.mark.parametrize("pause_wins", [False, True])
def test_pause_and_admission_serialize(callback_db, message, monkeypatch, pause_wins):
    lock_acquired = Event()
    competing_call = Event()
    release_lock = Event()
    lock_gate = callback_inbox._lock_gate

    def hold_first_transaction(session):
        if lock_acquired.is_set():
            competing_call.set()
            return lock_gate(session)
        paused = lock_gate(session)
        lock_acquired.set()
        if not release_lock.wait(timeout=5):
            raise TimeoutError("Test did not release the SQLite lock")
        return paused

    monkeypatch.setattr(callback_inbox, "_lock_gate", hold_first_transaction)

    def admit():
        with Session(callback_db) as session:
            return admit_callback(session, "first", "race", message, background=True)

    def pause():
        with Session(callback_db) as session:
            return callback_drain_status(session, pause=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(pause if pause_wins else admit)
        try:
            assert lock_acquired.wait(timeout=5)
            second = pool.submit(admit if pause_wins else pause)
            assert competing_call.wait(timeout=5)
            assert not second.done()
        finally:
            release_lock.set()
        if pause_wins:
            assert first.result(timeout=5)["drained"]
            with pytest.raises(FeishuCallbacksPaused):
                second.result(timeout=5)
        else:
            assert first.result(timeout=5) == "queued"
            assert second.result(timeout=5)["queued"] == 1


def event_payload(event_id, event_type, event):
    return {
        "schema": "2.0",
        "header": {"event_id": event_id, "event_type": event_type, "token": "test-token"},
        "event": event,
    }


@pytest.fixture
def text_event():
    return event_payload("text", "im.message.receive_v1", {
        "sender": {"sender_id": {"open_id": "user"}, "sender_type": "user"},
        "message": {
            "message_id": "message",
            "message_type": "text",
            "chat_id": "target-group",
            "chat_type": "group",
            "content": '{"text": "hello"}',
        },
    })


@pytest.fixture
def bot_account():
    return FeishuBotAccount(
        id="bot", app_id="app", app_secret="test-secret",
        verification_token="test-token", encrypt_key="test-key",
    )


@pytest.fixture
def http_client(callback_db, bot_account, monkeypatch):
    monkeypatch.setattr(feishu_routes, "get_feishu_bot_account", lambda _: bot_account)
    monkeypatch.setattr(feishu_routes, "build_agent_runtime", lambda *_: object())
    app = FastAPI()
    app.include_router(feishu_routes.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize("reconcile_by", ["retry", "drain"])
def test_http_preserves_handler_context_and_reconciles_unfinished_work(
    callback_db, bot_account, http_client, text_event, monkeypatch, reconcile_by,
):
    async def handle_text(ctx, msg):
        assert (ctx.bot_account_id, ctx.chat_id, ctx.chat_type) == (
            bot_account.id, "target-group", "group",
        )
        with Session(callback_db) as other:
            receipt = other.get(FeishuCallbackReceipt, (bot_account.id, "message:message"))
            assert receipt.status == "processing"

    handle_message = AsyncMock(side_effect=handle_text)
    handle_card = AsyncMock(side_effect=RuntimeError("callback failed"))
    monkeypatch.setattr(feishu_routes, "handle_text_message", handle_message)
    monkeypatch.setattr(feishu_routes, "handle_card_action", handle_card)
    card = event_payload("card", "card.action.trigger", {
        "operator": {"operator_id": {"open_id": "user"}},
        "context": {"open_message_id": "original-card"},
        "action": {"value": {"action": "submit_question_answer", "chat_id": "target-group"}},
    })
    url = "/feishu/events"
    assert http_client.post(url, json=text_event).json() == {"status": "ok"}
    assert http_client.post(url, json=text_event).json() == {"status": "ok"}
    handle_message.assert_awaited_once()
    assert http_client.post(url, json=card).status_code == 500
    ctx, action = handle_card.await_args.args
    assert (ctx.chat_id, ctx.chat_type, action.chat_id) == (
        "target-group", "p2p", "target-group",
    )
    retry = http_client.post(url, json=card)
    assert retry.status_code == 503
    assert retry.json() == {"detail": "FEISHU_CALLBACK_UNCERTAIN"}
    handle_card.assert_awaited_once()
    with Session(callback_db) as session:
        status = callback_drain_status(session, pause=True)
        assert status["uncertain"] == 1
        assert not status["drained"]
    card["header"]["event_id"] = "new-card"
    blocked = http_client.post(url, json=card)
    assert blocked.status_code == 503
    assert blocked.json() == {"detail": "FEISHU_CALLBACKS_PAUSED"}
    with Session(callback_db) as session:
        assert session.get(FeishuCallbackReceipt, (bot_account.id, "event:new-card")) is None
        fields = {
            "open_id": action.open_id,
            "chat_id": action.chat_id,
            "chat_type": action.chat_type,
            "event_type": "card",
            "event_id": "card",
            "message_id": action.message_id,
            "action": action.action,
            "text": None,
            "feishu_created_at": None,
            "status": "processed",
        }
        service = ProjectService(session, bot_account_id=bot_account.id)
        for mismatch in [
            {"event_id": "another-click"},
            {"message_id": "another-card"},
            {"open_id": "another-user"},
            {"chat_id": "another-chat"},
            {"action": "select_question_option"},
            {"event_type": "message"},
            {"status": "received"},
        ]:
            service.log_feishu_event(**{**fields, **mismatch})
        ProjectService(session, bot_account_id="other-bot").log_feishu_event(**fields)
        session.commit()
        assert callback_drain_status(session)["uncertain"] == 1
    card["header"]["event_id"] = "card"
    assert http_client.post(url, json=card).status_code == 503

    with Session(callback_db) as session:
        ProjectService(session, bot_account_id=bot_account.id).log_feishu_event(**fields)
        session.commit()
        terminal_audit_id = session.exec(select(FeishuEventLog.id).order_by(
            FeishuEventLog.id.desc(),
        )).first()
    if reconcile_by == "retry":
        assert http_client.post(url, json=card).json() == {"status": "ok"}
    else:
        with Session(callback_db) as session:
            assert callback_drain_status(session)["drained"]

    assert http_client.post(url, json=card).json() == {"status": "ok"}
    handle_card.assert_awaited_once()
    with Session(callback_db) as session:
        assert callback_drain_status(session)["drained"]
        receipt = session.get(FeishuCallbackReceipt, (bot_account.id, "event:card"))
        assert (receipt.status, receipt.payload) == ("completed", None)
        assert ProjectService(session, bot_account_id=bot_account.id).is_event_processed("card")
        audit = session.exec(select(FeishuEventLog).where(FeishuEventLog.status == "reconciled")).one()
        assert audit.detail == f"receipt=event:card; processed_audit_id={terminal_audit_id}"


def test_http_retries_pre_handler_failure(callback_db, bot_account, http_client, text_event, monkeypatch):
    runtime = feishu_routes.build_agent_runtime

    def unavailable(*_):
        raise RuntimeError("runtime unavailable")

    handle_message = AsyncMock()
    monkeypatch.setattr(feishu_routes, "handle_text_message", handle_message)
    monkeypatch.setattr(feishu_routes, "build_agent_runtime", unavailable)
    assert http_client.post("/feishu/events", json=text_event).status_code == 500
    handle_message.assert_not_awaited()
    with Session(callback_db) as session:
        receipt = session.get(FeishuCallbackReceipt, (bot_account.id, "message:message"))
        assert receipt.status == "queued"
        assert receipt.claim_id is None
        assert receipt.background is False
    monkeypatch.setattr(feishu_routes, "build_agent_runtime", runtime)
    assert http_client.post("/feishu/events", json=text_event).json() == {"status": "ok"}
    handle_message.assert_awaited_once()


@pytest.mark.parametrize("reconcile_by", ["retry", "drain"])
def test_http_handler_terminal_audit_uses_original_receipt_id(
    callback_db, bot_account, http_client, text_event, monkeypatch, reconcile_by,
):
    def fail(*args):
        raise RuntimeError("unavailable")

    runtime = feishu_routes.build_agent_runtime
    complete = feishu_routes.complete_callback
    handle_message = AsyncMock()
    monkeypatch.setattr(feishu_routes, "handle_text_message", handle_message)
    monkeypatch.setattr(feishu_routes, "build_agent_runtime", fail)
    url = "/feishu/events"
    assert http_client.post(url, json=text_event).status_code == 500
    monkeypatch.setattr(feishu_routes, "build_agent_runtime", runtime)
    monkeypatch.setattr(feishu_routes, "complete_callback", fail)
    text_event["header"]["event_id"] = "delivery-two"
    assert http_client.post(url, json=text_event).status_code == 500
    with Session(callback_db) as session:
        receipt = session.get(FeishuCallbackReceipt, (bot_account.id, "message:message"))
        assert receipt.status == "uncertain"
        terminal = session.exec(select(FeishuEventLog).where(
            FeishuEventLog.status == "processed",
        )).one()
        assert terminal.event_id == "text"
    monkeypatch.setattr(feishu_routes, "complete_callback", complete)
    text_event["header"]["event_id"] = "delivery-three"
    if reconcile_by == "retry":
        assert http_client.post(url, json=text_event).json() == {"status": "ok"}
    with Session(callback_db) as session:
        assert callback_drain_status(session, pause=True)["drained"]
    assert http_client.post(url, json=text_event).json() == {"status": "ok"}
    handle_message.assert_awaited_once()


@pytest.fixture
def question_card(callback_db, bot_account):
    with Session(callback_db) as session:
        session.add(Project(
            id="project", workspace_path="/tmp", name="Example",
            bot_account_id=bot_account.id, feishu_chat_id="chat",
        ))
        session.add(QuestionInteraction(
            id="interaction", project_id="project", batch_key="thread",
            card_message_id="question-card",
        ))
        session.add(Question(
            id="question-row", interaction_id="interaction", question_id="question",
            question="Which option?", options=[
                {"key": "one", "label": "First", "description": "Use the first option."},
                {"key": "two", "label": "Second", "description": "Use the second option."},
            ],
        ))
        session.add(Approval(
            id="legacy", project_id="project", state="ACTIVE", approval_type="question",
            payload={"question_interaction_id": "interaction"},
        ))
        session.commit()

    def click(event_id, option):
        return event_payload(event_id, "card.action.trigger", {
            "operator": {"open_id": "user"},
            "context": {"open_message_id": "question-card"},
            "action": {"value": {
                "action": "select_question_option", "approval_id": "legacy",
                "chat_id": "chat", "question_id": "question", "option_key": option,
            }},
        })

    return click


def test_http_accepts_sdk_signed_card_clicks(bot_account, http_client, question_card):
    timestamp, nonce = "1765500000", "test-nonce"
    for event_id, option, current in [
        ("click-1", "one", "one"), ("click-2", "two", "two"), ("click-1", "one", "two"),
    ]:
        payload = question_card(event_id, option)
        del payload["header"]["token"]
        body = json.dumps(payload).encode()
        signature = hashlib.sha256((timestamp + nonce + bot_account.encrypt_key).encode() + body)
        response = http_client.post("/feishu/events", content=body, headers={
            "X-Lark-Signature": signature.hexdigest(),
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
        })
        assert response.status_code == 200
        card = response.json()["card"]
        assert card["type"] == "raw"
        assert f"已选：{current}" in json.dumps(card["data"], ensure_ascii=False)


def test_question_selection_binds_to_delivered_card_before_root_saves_id(
    callback_db, bot_account, http_client, question_card,
):
    with Session(callback_db) as session:
        interaction = session.get(QuestionInteraction, "interaction")
        interaction.card_message_id = None
        session.commit()
        service = ProjectService(session, bot_account_id=bot_account.id)
        bridge = SimpleNamespace(_send_interactive=AsyncMock(return_value="question-card"))
        asyncio.run(deliver_card(
            service, bridge, dedupe_key="question-delivery", recipient_id="chat",
            recipient_type="chat_id", intent_type="question", card={},
            project_id="project", projection_key="question:interaction",
            subject_type="question_interaction", subject_id="interaction",
        ))

    url = "/feishu/events"
    wrong = question_card("wrong", "two")
    wrong["event"]["context"]["open_message_id"] = "wrong-card"
    assert http_client.post(url, json=wrong).json()["toast"]["type"] == "warning"
    with Session(callback_db) as session:
        interaction = session.get(QuestionInteraction, "interaction")
        assert interaction.selected_options == {}
        delivery = session.exec(select(NotificationOutbox)).one()
        delivery.bot_account_id = "other"
        session.commit()

    assert http_client.post(url, json=question_card("wrong-account", "two")).json()["toast"][
        "type"
    ] == "warning"
    with Session(callback_db) as session:
        delivery = session.exec(select(NotificationOutbox)).one()
        delivery.bot_account_id = bot_account.id
        session.commit()

    first = question_card("first", "one")
    assert "card" in http_client.post(url, json=first).json()
    assert "card" in http_client.post(url, json=question_card("second", "two")).json()
    replay = http_client.post(url, json=first).json()["card"]["data"]
    assert "已选：two" in json.dumps(replay, ensure_ascii=False)
    with Session(callback_db) as session:
        interaction = session.get(QuestionInteraction, "interaction")
        assert interaction.card_message_id is None
        assert interaction.selected_options == {"question": "two"}


@pytest.mark.parametrize("changed", [{"status": "answered"}, {"card_message_id": "replacement"}])
def test_question_selection_does_not_refresh_inactive_card(
    callback_db, http_client, question_card, changed,
):
    click = question_card("first", "one")
    url = "/feishu/events"
    assert "card" in http_client.post(url, json=click).json()
    with Session(callback_db) as session:
        interaction = session.get(QuestionInteraction, "interaction")
        for field, value in changed.items():
            setattr(interaction, field, value)
        session.commit()
    assert http_client.post(url, json=click).json() == {"status": "ok"}
    assert http_client.post(url, json=question_card("inactive", "two")).json() == {
        "toast": {"type": "warning", "content": "这张卡片已经提交或失效。"},
    }
    with Session(callback_db) as session:
        assert session.get(QuestionInteraction, "interaction").selected_options == {"question": "one"}


def test_question_selection_rolls_back_with_its_receipt(
    callback_db, bot_account, http_client, question_card, monkeypatch,
):
    complete = handlers.complete_callback

    def fail(session, *args):
        session.flush()
        raise RuntimeError("receipt unavailable")

    monkeypatch.setattr(handlers, "complete_callback", fail)
    click = question_card("selection", "two")
    url = "/feishu/events"
    assert http_client.post(url, json=click).status_code == 500
    with Session(callback_db) as session:
        assert session.get(QuestionInteraction, "interaction").selected_options == {}
        receipt = session.get(FeishuCallbackReceipt, (bot_account.id, "event:selection"))
        assert receipt.status == "queued"
        assert session.exec(select(FeishuEventLog)).first() is None
    monkeypatch.setattr(handlers, "complete_callback", complete)
    assert "card" in http_client.post(url, json=click).json()
    with Session(callback_db) as session:
        assert session.get(QuestionInteraction, "interaction").selected_options == {"question": "two"}


def test_ws_dispatch_waits_for_admission_and_preserves_sync_card(
    callback_db, bot_account, http_client, message, text_event, question_card, monkeypatch,
):
    account = bot_account
    client = FeishuWebSocketClient(account)
    handle_http_message = AsyncMock()
    monkeypatch.setattr(feishu_routes, "handle_text_message", handle_http_message)
    assert http_client.post("/feishu/events", json=text_event).json() == {"status": "ok"}
    first_click = question_card("http-click", "one")
    assert "card" in http_client.post("/feishu/events", json=first_click).json()
    with Session(callback_db) as session:
        assert admit_callback(
            session, account.id, "previous", replace(message, message_id="previous"), background=True,
        ) == "queued"

    scheduled = []
    dispatch_result = Future()

    def start_queued(event_id):
        with Session(callback_db) as session:
            assert session.get(FeishuCallbackReceipt, (account.id, event_id)).status == "queued"
        scheduled.append(event_id)

    class FakeTransport:
        def __init__(self, *args, event_handler, **kwargs):
            self.dispatch = event_handler._do_without_validation

        def start(self):
            try:
                assert scheduled == ["message:previous"]
                text_event["header"]["event_id"] = "ws-overlap"
                self.dispatch(json.dumps(text_event).encode())
                assert scheduled == ["message:previous"]
                handle_http_message.assert_awaited_once()
                text_event["header"]["event_id"] = "ws-new"
                text_event["event"]["message"]["message_id"] = "current"
                self.dispatch(json.dumps(text_event).encode())
                assert scheduled == ["message:previous", "message:current"]
                action = question_card("sync", "two")
                result = self.dispatch(json.dumps(action).encode())
                assert result.card.type == "raw"
                assert "已选：two" in json.dumps(result.card.data, ensure_ascii=False)
                result = self.dispatch(json.dumps(first_click).encode())
                assert "已选：two" in json.dumps(result.card.data, ensure_ascii=False)
                replay = http_client.post("/feishu/events", json=action).json()["card"]
                assert replay["data"] == result.card.data

                action["header"]["event_id"] = "async"
                action["event"]["action"]["value"]["action"] = "submit_question_answer"
                result = self.dispatch(json.dumps(action).encode())
                assert result.toast.type == "success"
                assert scheduled == ["message:previous", "message:current", "event:async"]
                with Session(callback_db) as session:
                    receipt = session.get(FeishuCallbackReceipt, (account.id, "event:sync"))
                    assert receipt.status == "completed"
                    callback_drain_status(session, pause=True)
                action["header"]["event_id"] = "paused"
                result = self.dispatch(json.dumps(action).encode())
                assert result.toast.type == "warning"
                assert "未接收" in result.toast.content
                text_event["header"]["event_id"] = "paused-message"
                text_event["event"]["message"]["message_id"] = "paused-message"
                with pytest.raises(FeishuCallbacksPaused):
                    self.dispatch(json.dumps(text_event).encode())
            except BaseException as exc:
                dispatch_result.set_exception(exc)
            else:
                dispatch_result.set_result(None)
            finally:
                client._stop_event.set()
                lark.ws.client.loop.close()

    monkeypatch.setattr(client, "_start_queued_callback", start_queued)
    monkeypatch.setattr(client, "_poll_connection_status", lambda _: None)
    monkeypatch.setattr(lark.ws, "Client", FakeTransport)
    monkeypatch.setattr(lark.ws.client, "loop", lark.ws.client.loop)
    # Use a separate thread, as in production. Re-raise dispatcher test
    # failures hidden by the socket client's reconnect loop.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(client._run).result(timeout=10)
    dispatch_result.result(timeout=1)


def test_ws_worker_start_failure_leaves_receipt_for_recovery(
    callback_db, bot_account, message, monkeypatch,
):
    client = FeishuWebSocketClient(bot_account)
    receipt_id = "message:message"
    handle_message = AsyncMock()
    monkeypatch.setattr(ws_client, "handle_text_message", handle_message)
    monkeypatch.setattr(ws_client, "_get_bot_open_id", AsyncMock(return_value=None))
    fail_context = True

    @asynccontextmanager
    async def handler_context(_):
        if fail_context:
            raise RuntimeError("context unavailable")
        with Session(callback_db) as session:
            yield ws_client.FeishuHandlerContext(
                service=ProjectService(session, bot_account_id=bot_account.id),
                bridge=None, orchestrator=None,
            )

    monkeypatch.setattr(client, "_handler_context", handler_context)
    with Session(callback_db) as session:
        admit_callback(session, bot_account.id, "event", message, background=True)

    class UnavailableThread:
        def __init__(self, *, target, daemon):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

    class InlineThread:
        def __init__(self, *, target, daemon):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(ws_client.threading, "Thread", UnavailableThread)
    client._start_queued_callback(receipt_id)
    handle_message.assert_not_awaited()
    with Session(callback_db) as session:
        assert callback_inbox.queued_callback_ids(session, bot_account.id) == [receipt_id]
    monkeypatch.setattr(ws_client.threading, "Thread", InlineThread)
    client._resume_queued_callbacks()
    handle_message.assert_not_awaited()
    with Session(callback_db) as session:
        assert callback_inbox.queued_callback_ids(session, bot_account.id) == [receipt_id]
    fail_context = False
    client._resume_queued_callbacks()
    handle_message.assert_awaited_once()
    with Session(callback_db) as session:
        assert callback_drain_status(session, pause=True)["drained"]


def test_ws_group_message_without_mention_has_terminal_receipt(
    callback_db, bot_account, message, monkeypatch,
):
    client = FeishuWebSocketClient(bot_account)
    receipt_id = "message:message"
    monkeypatch.setattr(ws_client, "_get_bot_open_id", AsyncMock(return_value="bot-user"))
    handler = AsyncMock()
    monkeypatch.setattr(ws_client, "handle_text_message", handler)
    with Session(callback_db) as session:
        admit_callback(session, bot_account.id, "ignored", message, background=True)
        claimed, event_id = claim_callback(session, bot_account.id, receipt_id, "claim")
    asyncio.run(client._process_callback(claimed, receipt_id, event_id, "claim"))
    handler.assert_not_awaited()
    with Session(callback_db) as session:
        assert callback_drain_status(session, pause=True)["drained"]
        terminal = session.exec(select(FeishuEventLog)).one()
        assert (terminal.event_id, terminal.status) == ("ignored", "processed")
