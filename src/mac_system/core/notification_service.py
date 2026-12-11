"""Reliable delivery boundary for user-visible interactive notifications."""

from __future__ import annotations

import asyncio
from typing import Any
from datetime import datetime

import httpx
from sqlmodel import select

from mac_system.core.project_service import ProjectService
from mac_system.core.project_files import rewrite_card_project_file_links
from mac_system.core.wechat_notifications import queue_wechat_reminder
from mac_system.models import NotificationOutbox, ProjectOwnerReview


def is_retryable_delivery_error(exc: Exception) -> bool:
    """Classify provider failures by transport semantics, never message text."""
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


def _is_card_schema_conflict(exc: httpx.HTTPStatusError) -> bool:
    """Feishu rejects in-place updates that switch between card schema 1.0 and 2.0."""
    if exc.response.status_code != 400:
        return False
    try:
        body = exc.response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    detail = f"{body.get('code', '')} {body.get('msg', '')}"
    return "200830" in detail or "can not change schema" in detail


async def deliver_card(
    service: ProjectService,
    bridge: Any,
    *,
    dedupe_key: str,
    recipient_id: str,
    recipient_type: str,
    intent_type: str,
    card: dict[str, Any],
    bot_account_id: str | None = None,
    project_id: str | None = None,
    conversation_id: str | None = None,
    update_message_id: str | None = None,
    projection_key: str | None = None,
    subject_type: str = "notification",
    subject_id: str | None = None,
    lifecycle_status: str | None = None,
    selected_action: str | None = None,
    view_state: str | None = None,
    resolved_by: str | None = None,
    resulting_state: str | None = None,
) -> str | None:
    """Deliver one card once per stable intent key.

    The intent is committed before calling Feishu. Replaying an already-sent
    intent returns its recorded message id without posting a duplicate.
    """
    if project_id:
        project = service.get_project(project_id)
        if project is not None:
            card = rewrite_card_project_file_links(
                card, project, service.settings
            )
    notification = service.enqueue_notification(
        dedupe_key=dedupe_key,
        recipient_id=recipient_id,
        recipient_type=recipient_type,
        intent_type=intent_type,
        payload={
            "card": card,
            "update_message_id": update_message_id,
            "projection_key": projection_key,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "lifecycle_status": lifecycle_status,
            "selected_action": selected_action,
            "view_state": view_state,
            "resolved_by": resolved_by,
            "resulting_state": resulting_state,
        },
        project_id=project_id,
        conversation_id=conversation_id,
        bot_account_id=bot_account_id,
    )
    if intent_type == "report" and lifecycle_status == "failed" and project_id:
        queue_wechat_reminder(
            service, event_key=f"failure:{dedupe_key}", project_id=project_id,
        )
    if (project_id and subject_type == "project_decision" and subject_id
            and lifecycle_status == "requires_user"):
        queue_wechat_reminder(
            service, event_key=f"decision:{subject_id}", project_id=project_id,
            decision_id=subject_id,
        )
    effective_projection_key = (
        projection_key
        or (f"provider:{update_message_id}" if update_message_id else dedupe_key)
    )
    effective_subject_id = subject_id or notification.id
    effective_lifecycle = lifecycle_status or (
        "pending" if intent_type in {"decision", "question"} else "published"
    )
    if notification.status == "sent":
        service.upsert_card_projection(
            projection_key=effective_projection_key,
            subject_type=subject_type,
            subject_id=effective_subject_id,
            card_kind=intent_type,
            provider_message_id=notification.provider_message_id,
            project_id=project_id,
            conversation_id=conversation_id,
            lifecycle_status=effective_lifecycle,
            selected_action=selected_action,
            view_state=view_state,
            resolved_by=resolved_by,
            resulting_state=resulting_state,
        )
        return notification.provider_message_id

    claimed = service.claim_notification(notification.id)
    if claimed is None:
        # Another handler owns an in-flight claim. Do not issue a second POST.
        return notification.provider_message_id

    try:
        for attempt in range(2):
            try:
                if update_message_id:
                    await bridge.update_card(update_message_id, card)
                    message_id = update_message_id
                else:
                    message_id = await bridge._send_interactive(
                        recipient_id, card, receive_id_type=recipient_type
                    )
                break
            except httpx.HTTPStatusError as exc:
                if update_message_id and _is_card_schema_conflict(exc):
                    # An existing message keeps its original card schema; a V1/V2
                    # switch cannot be PATCHed in place. Publish the latest state
                    # at the newest timeline position instead of freezing the card.
                    message_id = await bridge._send_interactive(
                        recipient_id, card, receive_id_type=recipient_type
                    )
                    break
                # Feishu occasionally returns a transient 400/429 while a
                # sequence of cards is posted. These statuses acknowledge that
                # the card was not accepted, so one bounded retry cannot create
                # a duplicate provider message.
                if attempt or exc.response.status_code not in {400, 429}:
                    raise
                await asyncio.sleep(0.5)
    except Exception as exc:
        retryable = is_retryable_delivery_error(exc)
        service.finish_notification(
            claimed.id, error=str(exc)[:1000], retryable=retryable
        )
        service.upsert_card_projection(
            projection_key=effective_projection_key,
            subject_type=subject_type,
            subject_id=effective_subject_id,
            card_kind=intent_type,
            provider_message_id=update_message_id,
            project_id=project_id,
            conversation_id=conversation_id,
            lifecycle_status=(
                "delivery_failed" if retryable else "delivery_terminal_failed"
            ),
            selected_action=selected_action,
            view_state=view_state,
            resolved_by=resolved_by,
            resulting_state=resulting_state,
            last_error=str(exc)[:1000],
        )
        raise
    service.finish_notification(
        claimed.id, provider_message_id=message_id or update_message_id
    )
    service.upsert_card_projection(
        projection_key=effective_projection_key,
        subject_type=subject_type,
        subject_id=effective_subject_id,
        card_kind=intent_type,
        provider_message_id=message_id or update_message_id,
        project_id=project_id,
        conversation_id=conversation_id,
        lifecycle_status=effective_lifecycle,
        selected_action=selected_action,
        view_state=view_state,
        resolved_by=resolved_by,
        resulting_state=resulting_state,
    )
    if intent_type == "progress" and effective_projection_key:
        service.prune_sent_progress_notifications(
            projection_key=effective_projection_key,
            keep_notification_id=claimed.id,
        )
    return message_id or update_message_id


async def retry_notification(service: ProjectService, bridge: Any, notification: Any) -> str | None:
    """Replay one persisted outbox intent through the normal idempotent boundary."""
    payload = dict(notification.payload or {})
    card = payload.get("card")
    if not isinstance(card, dict):
        service.finish_notification(
            notification.id, error="persisted notification payload has no card"
        )
        return None
    return await deliver_card(
        service,
        bridge,
        dedupe_key=notification.dedupe_key,
        recipient_id=notification.recipient_id,
        recipient_type=notification.recipient_type,
        intent_type=notification.intent_type,
        card=card,
        bot_account_id=notification.bot_account_id,
        project_id=notification.project_id,
        conversation_id=notification.conversation_id,
        update_message_id=payload.get("update_message_id"),
        projection_key=payload.get("projection_key"),
        subject_type=payload.get("subject_type") or "notification",
        subject_id=payload.get("subject_id"),
        lifecycle_status=payload.get("lifecycle_status"),
        selected_action=payload.get("selected_action"),
        view_state=payload.get("view_state"),
        resolved_by=payload.get("resolved_by"),
        resulting_state=payload.get("resulting_state"),
    )


def pending_maintenance_audits(service: ProjectService) -> list[NotificationOutbox]:
    """Find delivered maintenance reports whose Owner audit was not yet saved."""
    payload = NotificationOutbox.payload
    request_key = payload["subject_id"].as_string()
    has_review = select(ProjectOwnerReview.id).where(
        ProjectOwnerReview.project_id == NotificationOutbox.project_id,
        ProjectOwnerReview.request_item_id == request_key,
    ).exists()
    return list(service.session.exec(
        select(NotificationOutbox)
        .where(
            NotificationOutbox.intent_type == "maintenance",
            NotificationOutbox.status == "sent",
            NotificationOutbox.provider_message_id != "",
            NotificationOutbox.project_id.is_not(None),
            payload["subject_type"].as_string() == "maintenance_report",
            request_key != "",
            ~has_review,
        )
        .order_by(NotificationOutbox.created_at)
    ).all())


def reconcile_maintenance_audit(service: ProjectService, notice: NotificationOutbox):
    card = notice.payload["card"]
    title = card["header"]["title"]["content"]
    content = "\n\n".join(str(element.get("content") or "")
                          for element in card["body"]["elements"]
                          if element.get("tag") == "markdown")
    return service.ensure_project_owner_review_job(
        notice.project_id, request_item_id=notice.payload["subject_id"],
        native_turn_id=None, request_origin="owner_audit", title=title,
        content=content, user_request="", report_card={
            "title": title, "content": content, "page": 1, "total": 1,
            "message_id": notice.provider_message_id,
        },
    )


def reconcile_retried_root_report(
    service: ProjectService,
    notification: Any,
    *,
    message_id: str | None,
) -> Any | None:
    """Finalize one Root report only after its durable retry reached Feishu."""

    payload = dict(notification.payload or {})
    if (
        notification.intent_type != "report"
        or payload.get("subject_type") != "root_turn"
        or not notification.project_id
        or not message_id
    ):
        return None
    turn_id = str(payload.get("subject_id") or "").strip()
    card = payload.get("card")
    if not turn_id or not isinstance(card, dict):
        return None
    header = card.get("header")
    title_node = header.get("title") if isinstance(header, dict) else None
    title = str(title_node.get("content") or "") if isinstance(title_node, dict) else ""
    body = card.get("body")
    elements = body.get("elements") if isinstance(body, dict) else None
    content = "\n\n".join(
        str(item.get("content") or "")
        for item in (elements or [])
        if isinstance(item, dict)
        and item.get("tag") == "markdown"
        and str(item.get("content") or "").strip()
    )
    if not title or not content:
        return None
    history = service.record_project_history_report(
        notification.project_id,
        native_turn_id=turn_id,
        title=title,
        content=content,
        report_ref=notification.dedupe_key,
        report_status=(
            "failed" if payload.get("lifecycle_status") == "failed" else "completed"
        ),
    )
    user_request = "\n".join(
        str(item.get("text") or "").strip()
        for item in (history.user_instructions or [])
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    )
    project = service.require_project(notification.project_id)
    reset_at = (project.context or {}).get("runtime_reset_at")
    if reset_at and notification.created_at <= datetime.fromisoformat(reset_at):
        # Deliver/retain the successful report, but an explicit reset cancels
        # its old automatic continuation even if delivery finished later.
        return None
    return service.ensure_project_owner_review_job(
        notification.project_id,
        request_item_id=f"report:{turn_id}",
        native_turn_id=turn_id,
        title=title,
        content=content,
        user_request=user_request,
        report_card={
            "title": title,
            "content": content,
            "page": 1,
            "total": 1,
            "color": "red" if payload.get("lifecycle_status") == "failed" else "blue",
            "projection_key": payload.get("projection_key"),
            "message_id": message_id,
        },
        request_origin=history.request_origin,
        parent_decision_id=history.parent_decision_id,
    )
