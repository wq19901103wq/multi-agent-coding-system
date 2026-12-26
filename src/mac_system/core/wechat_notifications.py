"""Private reminders through the existing OpenClaw iLink bot login."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
from time import time
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse

import httpx
from sqlmodel import select

from mac_system.core.project_service import ProjectService
from mac_system.core.root_sessions import RootSessionStore
from mac_system.models import ASYNC_USER_INPUT_STAGE, NotificationOutbox, QuestionInteraction

logger = logging.getLogger(__name__)


def _pending_card(service: ProjectService, interaction: QuestionInteraction) -> NotificationOutbox | None:
    """Only the delivered question in its original account and thread is eligible."""
    project = service.get_project(interaction.project_id)
    if (not project or project.status != "active" or not project.feishu_chat_id
            or interaction.status != "pending" or interaction.requested_to != "user"
            or (project.context or {}).get("runtime_reset_required")):
        return None
    if interaction.stage == ASYNC_USER_INPUT_STAGE and not RootSessionStore(
        service.session
    ).matches_async_card_thread(project.id, interaction.batch_key):
        return None
    projection = service.get_card_projection(f"question:{interaction.id}")
    if (not projection or projection.lifecycle_status != "pending"
            or projection.subject_type != "question_interaction" or projection.subject_id != interaction.id
            or projection.project_id != project.id or not projection.provider_message_id):
        return None
    return service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.provider_message_id == projection.provider_message_id,
        NotificationOutbox.project_id == project.id,
        NotificationOutbox.bot_account_id == project.bot_account_id,
        NotificationOutbox.recipient_id == project.feishu_chat_id,
        NotificationOutbox.intent_type == "question",
        NotificationOutbox.status == "sent",
    )).first()


def queue_overdue_questions(service: ProjectService, *, cutoff: datetime) -> None:
    if not service.settings.wechat_notifications_enabled:
        return
    for interaction in service.session.exec(select(QuestionInteraction).where(
        QuestionInteraction.status == "pending", QuestionInteraction.created_at < cutoff,
        QuestionInteraction.requested_to == "user",
    )).all():
        key = f"interaction:{interaction.id}"
        if service.session.exec(select(NotificationOutbox.id).where(
            NotificationOutbox.dedupe_key.in_([
                f"question-reminder-{interaction.id}", f"urgent:{key}",
            ])
        )).first():
            continue
        card = _pending_card(service, interaction)
        if not card:
            continue
        # Native questions may already have notified at escalation. Share that key.
        notice = service.session.exec(select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key == f"wechat:{key}"
        )).first()
        if notice is None:
            queue_wechat_reminder(service, event_key=key, project_id=interaction.project_id,
                                  interaction_id=interaction.id, card_sent_at=card.updated_at)
        elif notice.status == "terminal_failed" and notice.payload.get("context_rejected"):
            project = service.require_project(interaction.project_id)
            owner = service.get_project_owner_open_id(project.id)
            if owner and project.feishu_chat_type == "p2p":
                service.enqueue_notification(
                    dedupe_key=f"urgent:{key}", project_id=project.id,
                    recipient_id=owner, recipient_type="open_id", intent_type="question_urgent",
                    payload={"interaction_id": interaction.id, "message_id": card.provider_message_id},
                )


async def notify_original_card(service: ProjectService, bridge, notice: NotificationOutbox) -> None:
    """One in-app buzz on the original private card, never SMS or phone."""
    if not service.claim_notification(notice.id):
        return
    interaction = service.get_question_interaction(notice.payload["interaction_id"])
    project = service.get_project(notice.project_id)
    card = _pending_card(service, interaction) if interaction else None
    if (not service.settings.wechat_notifications_enabled or not card or not project
            or card.project_id != project.id or card.bot_account_id != notice.bot_account_id
            or project.feishu_chat_type != "p2p"
            or service.get_project_owner_open_id(project.id) != notice.recipient_id
            or card.provider_message_id != notice.payload["message_id"]):
        service.finish_notification(notice.id, error="Reminder superseded", retryable=False)
        return
    try:
        await bridge.urgent_app(card.provider_message_id, notice.recipient_id)
    except Exception as exc:
        service.finish_notification(notice.id, error=f"Feishu urgent app failed ({type(exc).__name__})",
                                    retryable=False)
        logger.warning("Could not alert original question id=%s", interaction.id)
        return
    service.finish_notification(notice.id, provider_message_id=card.provider_message_id)


def _account(service: ProjectService) -> dict:
    directory = service.settings.wechat_credentials_dir.expanduser()
    account = json.loads((directory / "account.json").read_text())
    if not all(account.get(key) for key in ("botToken", "botId", "userId")):
        raise ValueError("WeChat bot login is incomplete")
    base_url = account.get("baseUrl") or "https://ilinkai.weixin.qq.com/"
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or parsed.netloc != "ilinkai.weixin.qq.com":
        raise ValueError("Unsupported WeChat bot API host")
    account["baseUrl"] = base_url.rstrip("/") + "/"
    return account


def ilink_headers(account: dict) -> dict:
    return {
        "AuthorizationType": "ilink_bot_token",
        "Authorization": "Bearer " + account["botToken"],
        "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
    }


def queue_wechat_reminder(
    service: ProjectService,
    *,
    event_key: str,
    project_id: str,
    interaction_id: str | None = None,
    decision_id: str | None = None,
    card_sent_at: datetime | None = None,
) -> NotificationOutbox | None:
    """Stage a private reminder without copying question contents to the outbox.

    Numbered choices are rendered only after checking the recipient at delivery.
    """
    if not service.settings.wechat_notifications_enabled:
        return None
    try:
        project = service.require_project(project_id)
        if interaction_id and decision_id:
            return None
        interaction = None
        if interaction_id:
            interaction = service.get_question_interaction(interaction_id)
            if (interaction is None or interaction.project_id != project_id
                    or interaction.status != "pending"
                    or interaction.requested_to != "user"):
                return None
        if decision_id:
            decision = service.open_owner_choice(decision_id)
            if (decision is None or decision.project_id != project_id
                    or (decision.answer_payload or {}).get("continue_execution") is True):
                return None
        account = _account(service)
        if decision_id:
            summary = "有一项选择需要你确认，请到飞书处理。"
        elif interaction is None:
            summary = "本轮执行失败，请到飞书查看错误。"
        elif interaction.stage == "native_approval":
            summary = "有一项审批需要你确认，请到飞书处理。"
        else:
            summary = "有问题需要你回答，请到飞书处理。"
        text = f"MAC · {project.name or project.id}\n{summary}"
        if card_sent_at:
            sent = card_sent_at.replace(tzinfo=timezone.utc).astimezone()
            text += f"\n原卡发送时间 {sent:%m-%d %H:%M}"
        if project.feishu_chat_id:
            text += "\nhttps://applink.feishu.cn/client/chat/open?" + urlencode(
                {"openChatId": project.feishu_chat_id}
            )
        return service.enqueue_notification(
            channel="wechat",
            dedupe_key=f"wechat:{event_key}",
            recipient_id=account["userId"],
            recipient_type="ilink_user_id",
            intent_type="reminder",
            project_id=project_id,
            payload={"text": text, "interaction_id": interaction_id,
                     "decision_id": decision_id},
        )
    except Exception:
        service.session.rollback()
        logger.warning("Could not queue WeChat reminder project=%s", project_id)
        return None


async def retry_wechat_reminder(
    service: ProjectService, notification: NotificationOutbox, *, allow_retry: bool = True
) -> None:
    """Drain one intent; ambiguous POST results are never automatically resent."""
    if notification.status not in {"pending", "failed"}:
        return
    if not service.settings.wechat_notifications_enabled:
        service.finish_notification(
            notification.id, error="WeChat reminders disabled", retryable=False,
        )
        return
    payload = notification.payload or {}
    interaction_id = payload.get("interaction_id")
    if interaction_id:
        interaction = service.get_question_interaction(interaction_id)
        if (interaction is None or interaction.status != "pending"
                or interaction.requested_to != "user"
                or (interaction.stage == ASYNC_USER_INPUT_STAGE
                    and not _pending_card(service, interaction))
                or interaction.project_id != notification.project_id):
            service.finish_notification(
                notification.id, error="Reminder superseded: interaction resolved",
                retryable=False,
            )
            return
    decision_id = payload.get("decision_id")
    if decision_id:
        decision = service.open_owner_choice(decision_id)
        if (decision is None
                or decision.project_id != notification.project_id
                or (decision.answer_payload or {}).get("continue_execution") is True):
            service.finish_notification(
                notification.id, error="Reminder superseded: decision resolved or nonblocking",
                retryable=False,
            )
            return
    claimed = service.claim_notification(notification.id)
    if claimed is None:
        return
    try:
        account = _account(service)
        if account["userId"] != claimed.recipient_id:
            raise ValueError("WeChat recipient changed; refusing queued delivery")
        from mac_system.core.wechat_inbox import last_contact_ms, latest_context
        if payload.get("renewal"):
            from mac_system.core.wechat_choices import HOUR, binding_for, desktop_warning_sent
            last = last_contact_ms(service, account)
            if (last != payload["renewal"] or not 23 * HOUR <= int(time() * 1000) - last < 24 * HOUR
                    or claimed.dedupe_key != f"wechat:renew:{binding_for(account, '')}:{last}"
                    or desktop_warning_sent(service, account, last)):
                service.finish_notification(claimed.id, error="Window changed or expired", retryable=False)
                return
        context = latest_context(service, account)
        if context:
            # iLink rejects a spent conversation window with -2. A new
            # inbound message restores it. Don't keep posting into that window.
            last = last_contact_ms(service, account)
            previous = service.session.exec(select(NotificationOutbox).where(
                NotificationOutbox.channel == "wechat",
                NotificationOutbox.recipient_id == claimed.recipient_id,
                NotificationOutbox.status.in_(("sent", "terminal_failed")),
                NotificationOutbox.updated_at >= datetime.utcfromtimestamp(last / 1000),
            ).order_by(NotificationOutbox.updated_at.desc()).limit(1)).first()
            if previous and previous.payload.get("context_rejected"):
                claimed.payload = {**payload, "context_rejected": True}
                raise ValueError("WeChat context rejected. Awaiting a new inbound message")
        if not context:
            state_path = service.settings.wechat_credentials_dir.expanduser() / "state.json"
            state = json.loads(state_path.read_text())
            context = (state.get("contextTokens") or {}).get(
                f"{account['botId']}:{claimed.recipient_id}"
            )
        if not context:
            claimed.payload = {**payload, "context_rejected": True}
            raise ValueError("WeChat conversation context is unavailable")
        client_id = "mac-" + hashlib.sha256(claimed.id.encode()).hexdigest()[:32]
        if claimed.intent_type == "choice_receipt":
            from mac_system.core.wechat_choices import receipt_text
            text = receipt_text(service, account, claimed)
            if not text:
                service.finish_notification(claimed.id, error="Choice receipt superseded", retryable=False)
                return
        elif payload.get("guidance"):
            from mac_system.core.wechat_choices import guidance_text
            text = guidance_text(service, account, payload["guidance"], now=datetime.utcnow())
            if not text:
                service.finish_notification(claimed.id, error="Choice guidance superseded", retryable=False)
                return
        else:
            text = payload["text"]
        if service.settings.wechat_choice_binding and (decision_id or interaction_id):
            from mac_system.core.wechat_choices import choice_for
            choice = choice_for(service, account, claimed)
            if choice:
                text = choice.text
                claimed.payload = {**payload, "choice": choice.digest}
                service.session.commit()
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            response = await client.post(
                account["baseUrl"] + "ilink/bot/sendmessage",
                headers=ilink_headers(account),
                json={
                    "msg": {
                        "from_user_id": "",
                        "to_user_id": claimed.recipient_id,
                        "client_id": client_id,
                        "message_type": 2,
                        "message_state": 2,
                        "item_list": [{"type": 1, "text_item": {"text": text}}],
                        "context_token": context,
                    },
                    "base_info": {"channel_version": "1.0.0"},
                },
            )
        response.raise_for_status()
        result = response.json()
        codes = {key: result[key] for key in ("ret", "errcode") if key in result}
        message_id = result.get("message_id")
        confirmed_id = str(message_id) if (
            (type(message_id) is int and message_id > 0)
            or (isinstance(message_id, str) and message_id.strip())
        ) else None
        # iLink may omit the default success code and return only message_id.
        if ((not codes and not confirmed_id)
                or any(type(value) is not int or value != 0 for value in codes.values())):
            if not confirmed_id and codes.get("ret") == -2:
                claimed.payload = {**payload, "context_rejected": True}
            # Never persist an arbitrary provider message containing private data.
            safe_codes = {key: value for key, value in codes.items() if type(value) is int}
            raise ValueError(f"WeChat send rejected or unconfirmed: {safe_codes}")
    except Exception as exc:
        retryable = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
        if isinstance(exc, httpx.HTTPStatusError):
            retryable = exc.response.status_code == 429
            error = f"WeChat send HTTP {exc.response.status_code}"
        elif isinstance(exc, ValueError):
            error = str(exc)
        else:
            error = f"WeChat send failed ({type(exc).__name__}); delivery may be unknown"
        service.finish_notification(claimed.id, error=error, retryable=retryable and allow_retry)
        logger.warning("WeChat reminder failed id=%s: %s", claimed.id, error)
        return
    service.finish_notification(claimed.id, provider_message_id=confirmed_id or client_id)
