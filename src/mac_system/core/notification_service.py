"""Reliable delivery boundary for user-visible interactive notifications."""

from __future__ import annotations

import asyncio
from typing import Any
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import func
from sqlmodel import select, update

from mac_system.core.project_service import ProjectService
from mac_system.core.project_files import rewrite_card_project_file_links
from mac_system.core.wechat_notifications import notify_original_card, queue_wechat_reminder
from mac_system.feishu.bridge import FeishuBridge
from mac_system.models import CardProjection, NotificationOutbox, ProjectOwnerReview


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


def _is_card_content_rejection(exc: httpx.HTTPStatusError) -> bool:
    if exc.response.status_code != 400:
        return False
    try:
        body = exc.response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and str(body.get("code")) == "230099"


def plain_report_card(card: dict[str, Any]) -> dict[str, Any]:
    """Keep the rendered page and any Owner controls, without parsing Markdown."""
    body = card["body"]
    first, *rest = body["elements"]
    text = {"tag": "plain_text", "content": first["content"]}
    return {**card, "body": {**body, "elements": [{"tag": "div", "text": text}, *rest]}}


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
    owner_review_id: str | None = None,
    update_hint: str | None = None,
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
            **({"owner_review_id": owner_review_id} if owner_review_id else {}),
            **({"update_hint": update_hint} if update_message_id and update_hint else {}),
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
    # A worker that failed to initialize its Feishu client can still persist
    # the card. Leave it unclaimed for the normal account outbox drain.
    if bridge is None:
        return notification.provider_message_id if notification.status == "sent" else None
    if intent_type == "report" and lifecycle_status == "failed" and project_id:
        queue_wechat_reminder(
            service, event_key=f"failure:{dedupe_key}", project_id=project_id,
        )
    effective_projection_key = (
        projection_key
        or (f"provider:{update_message_id}" if update_message_id else dedupe_key)
    )
    effective_subject_id = subject_id or notification.id
    effective_lifecycle = lifecycle_status or (
        "pending" if intent_type in {"decision", "question"} else "published"
    )

    def record_delivery(message_id: str | None) -> None:
        service.upsert_card_projection(
            projection_key=effective_projection_key,
            subject_type=subject_type,
            subject_id=effective_subject_id,
            card_kind=intent_type,
            provider_message_id=message_id,
            project_id=project_id,
            conversation_id=conversation_id,
            lifecycle_status=effective_lifecycle,
            selected_action=selected_action,
            view_state=view_state,
            resolved_by=resolved_by,
            resulting_state=resulting_state,
        )
        if (message_id and project_id and subject_type == "project_decision"
                and subject_id and lifecycle_status == "requires_user"):
            queue_wechat_reminder(
                service, event_key=f"decision:{subject_id}", project_id=project_id,
                decision_id=subject_id,
            )

    if notification.status == "sent":
        # A replay of an old POST cannot replace a later card or its receipt.
        is_form = subject_type in ("question_interaction", "project_decision") and (
            effective_lifecycle in ("pending", "requires_user")
        )
        if not is_form or not service.get_card_projection(effective_projection_key):
            record_delivery(notification.provider_message_id)
        return notification.provider_message_id

    # Feishu deduplicates message UUIDs for one hour. Bind a stable UUID to
    # the outbox row before the first POST, including across a process restart.
    post_options = {}
    if isinstance(bridge, FeishuBridge):
        delivery_uuid = notification.payload.get("delivery_uuid")
        if not notification.attempt_count:
            delivery_uuid = str(uuid5(NAMESPACE_URL, notification.id))
        if delivery_uuid:
            post_options["delivery_uuid"] = delivery_uuid
    claimed = service.claim_notification(notification.id, **post_options)
    if claimed is None:
        # Another handler owns an in-flight claim. Do not issue a second POST.
        return notification.provider_message_id

    def can_post() -> bool:
        # A PATCH can become a POST on schema conflict. Never retrofit a
        # UUID on an unkeyed retry or replay a POST outside the window.
        if not isinstance(bridge, FeishuBridge) or (
            post_options and claimed.created_at >= datetime.utcnow() - timedelta(minutes=55)
        ):
            return True
        service.finish_notification(claimed.id, error="Unkeyed or expired Feishu card post",
                                    retryable=False)
        return False

    try:
        for attempt in range(2):
            try:
                if update_message_id:
                    # The original page already showed this note. Keep it on
                    # PATCH only, including on retries that fall back to POST.
                    patch = card
                    if hint := claimed.payload.get("update_hint"):
                        body = card["body"]
                        note = {"tag": "markdown", "content": hint, "text_size": "notation"}
                        patch = {**card, "body": {**body, "elements": [*body["elements"], note]}}
                    await bridge.update_card(update_message_id, patch)
                    message_id = update_message_id
                else:
                    if not can_post():
                        return None
                    message_id = await bridge._send_interactive(
                        recipient_id, card, receive_id_type=recipient_type, **post_options
                    )
                break
            except httpx.HTTPStatusError as exc:
                if update_message_id and _is_card_schema_conflict(exc):
                    # An existing message keeps its original card schema; a V1/V2
                    # switch cannot be PATCHed in place. Publish the latest state
                    # at the newest timeline position instead of freezing the card.
                    if not can_post():
                        return None
                    message_id = await bridge._send_interactive(
                        recipient_id, card, receive_id_type=recipient_type, **post_options
                    )
                    break
                # Feishu occasionally returns a transient 400/429 while a
                # sequence of cards is posted. These statuses acknowledge that
                # the card was not accepted, so one bounded retry cannot create
                # a duplicate provider message.
                if attempt or exc.response.status_code not in {400, 429}:
                    raise
                if (
                    not update_message_id and intent_type == "report"
                    and subject_type == "root_turn" and lifecycle_status == "completed"
                    and claimed.payload.get("root_result_page")
                    and _is_card_content_rejection(exc)
                    and card["body"]["elements"][0]["tag"] == "markdown"
                ):
                    # Retry only this rejected page. Persist the actual rendering
                    # so crash recovery and subsequent Owner updates keep it.
                    card = plain_report_card(card)
                    changed = service.session.exec(
                        update(NotificationOutbox)
                        .where(NotificationOutbox.id == claimed.id, NotificationOutbox.status == "sending")
                        .values(payload={**claimed.payload, "card": card, "plain_report": True})
                    )
                    service.session.commit()
                    if not changed.rowcount:
                        return None
                await asyncio.sleep(0.5)
                status = service.session.exec(
                    select(NotificationOutbox.status).where(NotificationOutbox.id == claimed.id)
                ).one()
                if status != "sending":
                    return None
    except Exception as exc:
        retryable = is_retryable_delivery_error(exc)
        finished = service.finish_notification(
            claimed.id, error=str(exc)[:1000], retryable=retryable
        )
        if finished.status == "cancelled":
            return None
        service.upsert_card_projection(
            projection_key=effective_projection_key,
            subject_type=subject_type,
            subject_id=effective_subject_id,
            card_kind=intent_type,
            provider_message_id=update_message_id,
            project_id=project_id,
            conversation_id=conversation_id,
            lifecycle_status=(
                "delivery_failed" if finished.status == "failed" else "delivery_terminal_failed"
            ),
            selected_action=selected_action,
            view_state=view_state,
            resolved_by=resolved_by,
            resulting_state=resulting_state,
            last_error=str(exc)[:1000],
        )
        raise
    # The projection commit below also binds buttons to this message. Until
    # then a crash must leave a recoverable claim, never an unbound sent card.
    finished = service.finish_notification(
        claimed.id, provider_message_id=message_id or update_message_id, commit=False
    )
    if finished.status == "cancelled":
        return None
    record_delivery(message_id or update_message_id)
    if intent_type == "progress" and effective_projection_key:
        service.prune_sent_progress_notifications(
            projection_key=effective_projection_key,
            keep_notification_id=claimed.id,
        )
    return message_id or update_message_id


async def retry_notification(service: ProjectService, bridge: Any, notification: Any) -> str | None:
    """Replay one persisted outbox intent through the normal idempotent boundary."""
    payload = dict(notification.payload or {})
    if notification.status in ("failed", "pending"):
        subject_id = payload.get("subject_id")
        if receipt_key := payload.get("after_owner_card"):
            # A choice can be staged before its decision in the same transaction.
            # Never display it above that decision, even on another drain worker.
            prior = service.session.exec(select(NotificationOutbox).where(
                NotificationOutbox.dedupe_key == receipt_key,
                NotificationOutbox.project_id == notification.project_id,
                NotificationOutbox.bot_account_id == notification.bot_account_id,
                NotificationOutbox.recipient_id == notification.recipient_id,
            ).execution_options(populate_existing=True)).first()
            if prior and prior.status in {"pending", "failed", "sending"}:
                return None
            if not prior or prior.status != "sent" or not prior.provider_message_id:
                service.finish_notification(notification.id, error="Owner decision unavailable", retryable=False)
                return None
        review_id = payload.get("owner_review_id")
        if payload.get("owner_turn_decision_id"):
            service.finish_notification(notification.id, error="Owner decision superseded", retryable=False)
            return None
        if review_id:
            project = service.get_project(notification.project_id)
            review = service.session.get(ProjectOwnerReview, review_id, populate_existing=True)
            if (not project or not review or review.status not in {"completed", "failed"}
                    or not service.owner_turn_is_current(project, review, notification)):
                service.finish_notification(notification.id, error="Owner review superseded", retryable=False)
                return None
            if payload.get("update_message_id") and service.session.exec(select(CardProjection.id).where(
                CardProjection.project_id == notification.project_id,
                CardProjection.created_at > notification.created_at,
                CardProjection.provider_message_id.is_not(None),
                CardProjection.projection_key != payload["projection_key"],
            ).limit(1)).first():
                # Repost the same rendered result page, including the Owner section.
                # Older outbox records also contain a separate review-only card.
                payload.pop("owner_standalone_card", None)
                payload.update(update_message_id=None, projection_key=f"owner-review-outcome:{review_id}")
                notification.payload = payload
                service.session.commit()
        if (notification.project_id and payload.get("projection_key")
                and (payload.get("subject_type"), payload.get("lifecycle_status")) in {
                    ("root_agent", "running"), ("root_agent", "waiting_external"), ("root_turn", "owner_reviewing"),
                }):
            # A delayed snapshot must never put a finished turn back in progress.
            newer = service.session.exec(select(CardProjection.id).where(
                CardProjection.project_id == notification.project_id,
                CardProjection.provider_message_id.is_not(None),
                (CardProjection.created_at > notification.created_at) |
                ((CardProjection.projection_key == payload["projection_key"]) &
                 (CardProjection.updated_at > notification.updated_at) &
                 CardProjection.last_error.is_(None)),
            ).limit(1)).first()
            if newer:
                service.session.execute(update(NotificationOutbox).where(
                    NotificationOutbox.id == notification.id,
                    NotificationOutbox.status.in_(("pending", "failed")),
                ).values(status="cancelled"))
                service.session.commit()
                return None
        if (payload.get("subject_type") == "project_decision"
                and payload.get("lifecycle_status") == "requires_user"
                and not service.open_owner_choice(subject_id, for_delivery=True)):
            service.finish_notification(notification.id, error="Choice superseded", retryable=False)
            return None
        if (payload.get("subject_type") == "question_interaction"
                and notification.intent_type == "question"
                and payload.get("lifecycle_status") in (None, "pending")):
            form = service.get_question_interaction(subject_id)
            if not form or form.status != "pending":
                service.finish_notification(notification.id, error="Question closed", retryable=False)
                return None
    if payload.get("subject_type") == "question_reminder":
        service.finish_notification(notification.id, error="Legacy reminder retired", retryable=False)
        return None
    if notification.intent_type == "question_urgent":
        await notify_original_card(service, bridge, notification)
        return None
    page = payload.get("root_result_page", 1)
    if page > 1:
        prefix = notification.dedupe_key.rsplit(":", 1)[0]
        previous = service.session.exec(
            select(NotificationOutbox.status).where(
                NotificationOutbox.dedupe_key == f"{prefix}:{page - 1}",
            )
        ).first()
        if previous != "sent":
            return None
    card = payload.get("card")
    if not isinstance(card, dict):
        service.finish_notification(
            notification.id, error="persisted notification payload has no card",
            retryable=False,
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


def pending_root_report_reconciliation(service: ProjectService) -> list[NotificationOutbox]:
    """Find reports sent immediately before the sender stopped."""
    return list(service.session.exec(
        select(NotificationOutbox).where(
            NotificationOutbox.intent_type == "report",
            NotificationOutbox.status == "sent",
            NotificationOutbox.payload["root_report"]["title"].as_string().is_not(None),
        )
    ).all())


def _reconcile_staged_root_report(
    service: ProjectService, notification: NotificationOutbox, payload: dict[str, Any],
) -> ProjectOwnerReview | None:
    report = payload.pop("root_report", None)
    if not report or not notification.provider_message_id:
        return None
    turn_id = payload["subject_id"]
    total = report["total"]
    if total > 1:
        page = NotificationOutbox.payload["root_result_page"].as_integer()
        sent_pages = service.session.exec(
            select(func.count(func.distinct(page))).where(
                NotificationOutbox.project_id == notification.project_id,
                NotificationOutbox.intent_type == "report",
                NotificationOutbox.payload["subject_id"].as_string() == turn_id,
                page.between(1, total),
                NotificationOutbox.status == "sent",
                NotificationOutbox.provider_message_id.is_not(None),
            )
        ).one()
        if sent_pages != total:
            return None
    claimed = service.session.exec(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == notification.id,
            NotificationOutbox.status == "sent",
            NotificationOutbox.payload["root_report"]["title"].as_string().is_not(None),
        )
        .values(payload=payload)
    )
    if not claimed.rowcount:
        service.session.rollback()
        return None
    report_staged_at = notification.created_at
    history = service.record_project_history_report(
        notification.project_id,
        native_turn_id=turn_id,
        title=report["title"],
        content=report["content"],
        report_ref=f"report:{turn_id}",
        report_status="failed" if report["color"] == "red" else "completed",
        fallback_user_request=report["user_request"],
        request_origin=report["request_origin"],
        parent_decision_id=report["parent_decision_id"],
        report_staged_at=report_staged_at,
        commit=False,
    )
    project = service.require_project(notification.project_id)
    reset_at = (project.context or {}).get("runtime_reset_at")
    review = None
    if (
        report["color"] == "blue"
        and service.is_project_owner_enabled(project.id)
        and (not reset_at or report_staged_at > datetime.fromisoformat(reset_at))
    ):
        review = service.ensure_project_owner_review_job(
            project.id,
            request_item_id=f"report:{turn_id}",
            native_turn_id=turn_id,
            title=report["title"],
            content=report["content"],
            user_request=report["user_request"],
            history_round=history,
            report_card={
                "title": report["title"],
                "content": report["last_page"],
                "footer": report.get("footer", []),
                "context_hint": report.get("context_hint"),
                **({"plain_report": True} if payload.get("plain_report") else {}),
                "page": report["total"],
                "total": report["total"],
                "color": report["color"],
                "projection_key": payload["projection_key"],
                "message_id": notification.provider_message_id,
            },
            commit=False,
        )
    # The claim, history and Owner job must survive or roll back together.
    service.session.commit()
    return review


def reconcile_retried_root_report(
    service: ProjectService,
    notification: Any,
    *,
    message_id: str | None,
) -> Any | None:
    """Finalize one Root report only after its durable retry reached Feishu."""

    payload = dict(notification.payload or {})
    if payload.get("root_result_page"):
        return _reconcile_staged_root_report(service, notification, payload)
    if (
        notification.intent_type != "report"
        or payload.get("subject_type") != "root_turn"
        # Owner status cards share the source turn and message. A PATCH
        # acknowledgement is not a new result and cannot replace its text.
        or not notification.dedupe_key.startswith(("root-result:", "root-status:"))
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
    if service.get_project_owner_review_by_request_item_id(
        notification.project_id, f"report:{turn_id}"
    ) is not None:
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
        report_staged_at=notification.created_at,
    )
    if history.report_status == "failed" or not service.is_project_owner_enabled(notification.project_id):
        return None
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
