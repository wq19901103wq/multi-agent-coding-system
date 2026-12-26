"""A progress POST lost its acknowledgement just before the turn ended."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlmodel import SQLModel, Session, create_engine, select

from mac_system.core.notification_service import deliver_card, retry_notification
from mac_system.core.project_service import ProjectService
from mac_system.feishu.bridge import FeishuBridge
from mac_system.models import CardProjection, NotificationOutbox, Project


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", [True, False])
async def test_lost_progress_receipt_after_claim_expires(tmp_path, newer):
    db = create_engine("sqlite://")
    SQLModel.metadata.create_all(db)
    bridge = FeishuBridge("test", "test")
    # The server might have accepted the first POST. Simulate losing its
    # response, then accepting only a replay of the very same operation.
    bridge._request = AsyncMock(side_effect=[asyncio.CancelledError(), {"data": {"message_id": "original"}}])
    try:
        with Session(db) as session:
            session.add(Project(id="p", name="test", workspace_path=str(tmp_path), feishu_chat_id="chat"))
            session.commit()
            with pytest.raises(asyncio.CancelledError):
                await deliver_card(
                    ProjectService(session), bridge, dedupe_key="progress", project_id="p",
                    recipient_id="chat", recipient_type="chat_id", intent_type="progress",
                    card={"body": {}}, projection_key="running", subject_type="root_agent",
                    subject_id="p", lifecycle_status="running",
                )
            notice = session.exec(select(NotificationOutbox)).one()
            assert notice.status == "sending" and not notice.provider_message_id
            notice.created_at = notice.updated_at = datetime.utcnow() - timedelta(seconds=75)
            if newer:
                session.add(CardProjection(
                    id="done", projection_key="stopped", project_id="p", subject_id="p",
                    provider_message_id="later", lifecycle_status="interrupted",
                ))
            session.commit()

        with Session(db) as session:
            service = ProjectService(session)
            counts = service.recover_inflight_notifications(older_than_seconds=60)
            notice = session.exec(select(NotificationOutbox)).one()
            assert (counts, notice.status) == ({"retryable_updates": 1, "ambiguous_posts": 0}, "failed")
            key = bridge._request.call_args.kwargs["json_data"]["uuid"]
            assert notice.payload["delivery_uuid"] == key
            await retry_notification(service, bridge, notice)
            if newer:
                assert notice.status == "cancelled" and bridge._request.await_count == 1
            else:
                assert notice.status == "sent" and bridge._request.await_count == 2
                assert bridge._request.call_args.kwargs["json_data"]["uuid"] == key
    finally:
        await bridge.close()
        db.dispose()
