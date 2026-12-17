import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlmodel import Session, select

from mac_system.api import main
from mac_system.core import root_agent as root
from mac_system.core.notification_service import retry_notification
from mac_system.core.project_service import ProjectService
from mac_system.feishu.bridge import FeishuBridge
from mac_system.models import NotificationOutbox, Project, ProjectDecision, ProjectOwnerReview
from tests.test_root_agent import root_context


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("after_enqueue", [False, True])
@pytest.mark.parametrize("with_options", [False, True])
async def test_owner_result_and_outbox_commit_together(
    root_context, monkeypatch, existing, after_enqueue, with_options
):
    session, engine = root_context
    service = engine.service
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "chat"
    engine.store.ensure(project.id)
    parent_id = None
    if existing:
        parent_id = service.create_project_decision(
            project.id, request_item_id="report:prev", native_turn_id="prev", question="原决定",
            options=[], decision="继续", rationale="", impact="", reversible=True, confidence="high",
            answer_payload={}, context_refs=[], actor_model=None, decision_type="governance",
            execution_status="active", execution_rounds=1,
        ).id
    review_id = service.ensure_project_owner_review_job(
        project.id, request_item_id="report:turn", native_turn_id="turn", title="结果",
        content="已完成一部分", user_request="做完", parent_decision_id=parent_id,
    ).id
    service.mark_project_owner_review_running(review_id)
    model = AsyncMock(return_value=root.ProjectOwnerResult(
        outcome="decide", decision="继续原任务", rationale="尚未完成", impact="补齐剩余部分",
        reversible=True, confidence="high", answers={}, context_refs=(), continue_execution=True,
        user_options=({"label": "保持原方案", "description": "按原范围推进", "action": "record_only"},)
        if with_options else (),
    ))
    monkeypatch.setattr(root.ProjectOwner, "review_report", model)
    enqueue = service.enqueue_notification

    def interrupted(**kwargs):
        if kwargs["intent_type"] == "advice":
            return enqueue(**kwargs)
        if after_enqueue:
            enqueue(**kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(service, "enqueue_notification", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await engine._review_delivered_report(
            project, turn_id="turn", title="结果", content="已完成一部分",
            review_id=review_id, parent_decision_id=parent_id,
        )
    session.rollback()
    monkeypatch.setattr(service, "enqueue_notification", enqueue)
    review = session.get(ProjectOwnerReview, review_id)
    decision = session.exec(select(ProjectDecision).where(ProjectDecision.decision_type == "governance")).one_or_none()
    notice = session.exec(select(NotificationOutbox).where(NotificationOutbox.intent_type == "report")).one_or_none()
    advice = session.exec(select(ProjectDecision).where(ProjectDecision.decision_type == "advice")).one_or_none()
    choice = session.exec(select(NotificationOutbox).where(NotificationOutbox.intent_type == "advice")).one_or_none()
    assert bool(advice) == bool(choice) == (after_enqueue and with_options)
    if after_enqueue:
        assert review.status == "completed" and notice.status == "pending"
        assert decision.answer_payload["pending_owner_turn"]["receipt_key"] == notice.dedupe_key
        assert decision.execution_rounds == 1 + existing
        assert not service.list_recoverable_project_owner_reviews()
        assert not service.delivered_owner_turns()
        if with_options:
            delivered = {}

            async def accept(recipient, card, *, receive_id_type, delivery_uuid):
                assert delivery_uuid
                return delivered.setdefault(delivery_uuid, "options" if len(delivered) else "decision")

            bridge = Mock(spec=FeishuBridge)
            bridge._send_interactive = AsyncMock(side_effect=accept)
            with Session(session.get_bind()) as restarted:
                recovered = ProjectService(restarted)
                options = restarted.get(NotificationOutbox, choice.id)
                assert await retry_notification(recovered, bridge, options) is None
                assert [n.id for n in recovered.list_retryable_notifications(min_age_seconds=0)] == [notice.id]
                assert await retry_notification(recovered, bridge, restarted.get(NotificationOutbox, notice.id)) == "decision"
                assert [n.id for n in recovered.list_retryable_notifications(min_age_seconds=0)] == [choice.id]
                # Feishu accepted the post. Interrupt exactly between the receipt
                # update and the projection that makes the real button clickable.
                with monkeypatch.context() as crash:
                    crash.setattr(recovered, "upsert_card_projection", Mock(side_effect=asyncio.CancelledError))
                    with pytest.raises(asyncio.CancelledError):
                        await retry_notification(recovered, bridge, options)
                restarted.rollback()
                assert options.status == "sending" and not options.provider_message_id
                assert not restarted.get(ProjectDecision, advice.id).card_message_id
            with Session(session.get_bind()) as restarted:
                recovered = ProjectService(restarted)
                assert recovered.recover_inflight_notifications()["retryable_updates"] == 1
                options = restarted.get(NotificationOutbox, choice.id)
                assert await retry_notification(recovered, bridge, options) == "options"
                assert await retry_notification(recovered, bridge, options) == "options"
                assert "保持原方案" in str(bridge._send_interactive.await_args.args[1])
                assert bridge._send_interactive.await_count == 3
                assert list(delivered.values()) == ["decision", "options"]
                assert restarted.get(ProjectDecision, advice.id).card_message_id == "options"
                assert recovered.claim_owner_choice(advice.id, "保持原方案", "user", "feishu", message_id="options")
                assert not recovered.claim_owner_choice(advice.id, "保持原方案", "user", "feishu", message_id="options")
    else:
        assert review.status == "running" and notice is None
        assert (decision.execution_rounds == 1 if existing else decision is None)
        assert service.list_recoverable_project_owner_reviews() == [review]
    model.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["retry", "stop", "owner_off", "newer", "terminal", "new_card"])
async def test_only_current_delivered_decision_starts_once(root_context, monkeypatch, outcome):
    session, engine = root_context
    bind = session.get_bind()
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "chat"
    engine.store.ensure(project.id)
    review = ProjectOwnerReview(
        id="review", project_id=project.id, request_item_id="report:turn",
        native_turn_id="turn", decision="继续原任务", outcome="decide",
        rationale="核对剩余的交付项", impact="只做剩余部分", authority_refs=["human:current"],
        actor_model="owner-fixture", actor_usage={"input_tokens": 237, "output_tokens": 10},
        status="completed", continue_execution=True,
        input_payload={"report_card": {"message_id": "old-report", "projection_key": "report:turn"}},
    )
    session.add(review)
    session.commit()
    decision = engine.service.create_project_decision(
        project.id, request_item_id=review.request_item_id, native_turn_id="turn",
        question="本轮决定", options=[], decision=review.decision, rationale="", impact="",
        reversible=True, confidence="high", answer_payload={}, context_refs=[], actor_model=None,
        decision_type="governance", execution_status="active", status="pending_delivery",
    )
    decision_id = decision.id
    bridge = SimpleNamespace(update_card=AsyncMock(side_effect=httpx.ReadTimeout("lost reply")))
    engine.feishu_bridge = bridge
    schedule = Mock()
    monkeypatch.setattr(root, "schedule_root_turn", schedule)
    await engine._continue_after_owner_card(project, review, decision, "继续", parent_decision=None)
    schedule.assert_not_called()
    session.expire_all()
    assert decision.status == "pending_delivery"
    notice = session.exec(select(NotificationOutbox)).one()
    assert notice.status == "failed" and not notice.provider_message_id
    if outcome == "terminal":
        engine.service.finish_notification(notice.id, error="denied", retryable=False)
        engine.service.settle_undeliverable_root_reports()
        assert decision.status == "delivery_failed"
        assert not engine.service.delivered_owner_turns()
        return
    bridge.update_card.side_effect = None
    expected_receipt = "old-report"
    if outcome == "new_card":
        from mac_system.core.notification_service import deliver_card
        bridge._send_interactive = AsyncMock(side_effect=["later", "new-decision"])
        await deliver_card(
            engine.service, bridge, project_id=project.id, dedupe_key="later-event",
            recipient_id="chat", recipient_type="chat_id", intent_type="report", card={"body": {}},
        )
        expected_receipt = "new-decision"
    with Session(bind) as other:
        service = ProjectService(other)
        retry = other.get(NotificationOutbox, notice.id)
        assert await retry_notification(service, bridge, retry) == expected_receipt
        assert await retry_notification(service, bridge, retry) == expected_receipt
        if outcome == "new_card":
            assert bridge._send_interactive.await_count == 2
            assert bridge.update_card.await_count == 1
            sent_card = str(bridge._send_interactive.await_args.args[1])
            for field in ("继续原任务", "核对剩余的交付项", "只做剩余部分", "human:current",
                          "owner-fixture", "237", "Owner 判断依据", "Agent 与用量详情"):
                assert field in sent_card
        else:
            assert bridge.update_card.await_count == 2
        assert main._outbox_accounts(other)[project.bot_account_id] == [(project.id, review.id)]
    root.schedule_project_owner_review(bind, engine.runtime, engine.settings, review.id)
    schedule.assert_called_once()
    assert schedule.call_args.args[4] == "继续"
    if outcome == "stop":
        await engine.stop_turn(project.id)
    if outcome == "owner_off":
        engine.service.set_project_owner_enabled(project.id, False)
    if outcome == "newer":
        engine.service.begin_project_history_round(project.id, user_request="暂停")
    claimed = engine._claim_owner_turn(project, decision_id, review.id)
    assert claimed == (outcome in {"retry", "new_card"})
    if claimed:
        # Crash before begin_turn must leave the original receipt recoverable.
        session.rollback()
        assert engine._claim_owner_turn(project, decision_id, review.id)
        engine.store.begin_turn(project.id, user_request="继续", request_origin="project_owner",
                                parent_decision_id=decision_id)
    assert not engine._claim_owner_turn(project, decision_id, review.id)
    root.schedule_project_owner_review(bind, engine.runtime, engine.settings, review.id)
    schedule.assert_called_once()
    assert session.get(ProjectOwnerReview, review.id).status == "completed"


@pytest.mark.asyncio
async def test_busy_account_does_not_hide_or_block_another_account(root_context, monkeypatch):
    session, engine = root_context
    bind = session.get_bind()
    for i in range(22):
        row = engine.service.enqueue_notification(
            dedupe_key=f"card-{i}", recipient_id="room", recipient_type="chat_id", intent_type="report",
            bot_account_id="slow" if i < 21 else "fast", payload={"card": {"id": i}},
        )
        row.updated_at = datetime.utcnow() - timedelta(minutes=3, seconds=22-i)
        session.add(row)
    session.commit()
    @contextmanager
    def scope():
        with Session(bind) as other:
            yield other

    started, done = asyncio.Event(), asyncio.Event()
    calls = []
    async def retry(service, bridge, notice):
        calls.append((notice.bot_account_id, service.session))
        if notice.bot_account_id == "slow":
            started.set()
            await asyncio.Event().wait()
        await started.wait()
        service.finish_notification(notice.id, provider_message_id="receipt")
        done.set()

    sleep = asyncio.sleep
    async def tick(_):
        await sleep(0.001)
    monkeypatch.setattr(main.asyncio, "sleep", tick)
    monkeypatch.setattr(main, "session_scope", scope)
    monkeypatch.setattr(main, "get_feishu_bot_accounts", lambda _: {"slow": 1, "fast": 2})
    monkeypatch.setattr(main, "create_feishu_bridge", lambda *_: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(main, "retry_notification", retry)
    drain = asyncio.create_task(main._drain_notification_outbox(bind, engine.runtime, engine.settings))
    try:
        await asyncio.wait_for(done.wait(), 2)
        await sleep(0.03)
        assert sorted(k for k, _ in calls) == ["fast", "slow"]
        assert calls[0][1] is not calls[1][1]
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
