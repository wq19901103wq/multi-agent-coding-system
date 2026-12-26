"""Route replies to already delivered choices, without interpreting ordinary chat."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from time import time

from sqlalchemy.dialects.sqlite import insert
from sqlmodel import select

from mac_system.core.project_service import ProjectService
from mac_system.core.wechat_inbox import StaleLoginError, inbox_lock, last_contact_ms, receive_choices
from mac_system.core.wechat_notifications import _account, _pending_card
from mac_system.database import session_scope
from mac_system.feishu.models import ButtonAction
from mac_system.models import EventLog, NotificationOutbox, ProcessedEvent, ProjectUser
from mac_system.utils.redaction import redact_text

logger = logging.getLogger(__name__)
HOUR = 3_600_000


def binding_for(account: dict, human_id: str) -> str:
    ids = [account["botId"], account["userId"], human_id]
    return hashlib.sha256(json.dumps(ids).encode()).hexdigest()


@dataclass(frozen=True)
class Choice:
    digest: str
    text: str
    actor: str
    message_id: str
    keys: tuple[str, ...]
    question_id: str | None


def _bound_owner(service, account, notice):
    if not notice.project_id or notice.recipient_id != account["userId"]:
        return None
    p = service.get_project(notice.project_id)
    if (not p or p.bot_account_id != notice.bot_account_id or p.status != "active"
            or p.feishu_chat_type != "p2p" or not p.feishu_chat_id
            or (p.context or {}).get("runtime_reset_required")):
        return None
    owners = service.session.exec(select(ProjectUser.open_id).where(
        ProjectUser.project_id == p.id, ProjectUser.role == "owner",
    )).all()
    if len(owners) != 1:
        return None
    actor = owners[0]
    local = ProjectService(service.session, bot_account_id=p.bot_account_id)
    binding = binding_for(account, local.get_human_id(actor))
    if not service.settings.wechat_notifications_enabled or binding != service.settings.wechat_choice_binding:
        return None
    return p, actor, binding


def choice_for(service, account, notice) -> Choice | None:
    """Rebuild the exact displayed choice at send, receipt and claim time."""
    owner = _bound_owner(service, account, notice)
    if not owner:
        return None
    p, actor, binding = owner
    interaction_id = notice.payload.get("interaction_id")
    decision_id = notice.payload.get("decision_id")
    question_id = None
    if interaction_id and not decision_id:
        form = service.get_question_interaction(interaction_id)
        if (not form or form.project_id != p.id or form.stage not in {"conversation", "async_user_input"}
                or form.selected_options or form.approval_id):
            return None
        card = _pending_card(service, form)
        questions = service.get_questions_for_interaction(interaction_id)
        if (not card or len(questions) != 1
                or (form.card_message_id and form.card_message_id != card.provider_message_id)):
            return None
        q = questions[0]
        if q.status != "pending" or q.multiple or q.sensitivity != "internal" or q.secret_env_var:
            return None
        question_id, prompt, options = q.question_id, q.question, q.options
        message_id = card.provider_message_id
    elif decision_id and not interaction_id:
        decision = service.open_owner_choice(decision_id)
        if (not decision or decision.project_id != p.id
                or decision.decision_type != "advice" or not decision.card_message_id
                or (decision.answer_payload or {}).get("continue_execution")):
            return None
        message_id = decision.card_message_id
        projection = service.get_card_projection_by_message_id(message_id)
        if projection:
            expected = {("project_decision", decision.id)}
            payload = decision.answer_payload or {}
            if payload.get("embedded_report"):
                report = payload.get("report_card") or {}
                expected.add(("root_turn", report.get("subject_id") or decision.native_turn_id or decision.id))
            if projection.project_id != p.id or (projection.subject_type, projection.subject_id) not in expected:
                return None
        if not service.session.exec(select(NotificationOutbox.id).where(
            NotificationOutbox.project_id == p.id, NotificationOutbox.status == "sent",
            NotificationOutbox.recipient_id == p.feishu_chat_id,
            NotificationOutbox.bot_account_id == p.bot_account_id,
            NotificationOutbox.provider_message_id == message_id,
        )).first():
            return None
        prompt = f"{decision.question}\n{decision.decision}"
        options = decision.options
    else:
        return None
    if not options or len(options) > 9 or not all(isinstance(o, dict) for o in options):
        return None
    labels = [str(o.get("label") or "").strip() for o in options]
    keys = tuple(str(o.get("key") or label) if interaction_id else label for o, label in zip(options, labels))
    if (not all(labels) or len(set(keys)) != len(keys) or len(set(labels)) != len(labels)
            or any("\n" in label or "\r" in label for label in labels)):
        return None
    subject = [binding, p.id, p.bot_account_id, p.feishu_chat_id, actor, message_id,
               interaction_id, decision_id, question_id, prompt, options]
    digest = hashlib.sha256(json.dumps(subject, sort_keys=True).encode()).hexdigest()
    code = digest[:6].upper()
    lines = [f"MAC · {p.name or p.id}  #{code}", prompt]
    for n, (label, option) in enumerate(zip(labels, options), 1):
        detail = option.get("description")
        effect = ""
        if decision_id:
            effect = {"execute": "【执行】", "record_only": "【仅记录】"}.get(option.get("action"), "")
        lines.append(f"{n}. {label}{effect}" + (f"（{detail}）" if detail else ""))
    lines.append("长按这条消息，点「引用」后回复选项数字。只有这一题时，也可以直接回数字。")
    text = "\n".join(lines)
    if decision_id and (hint := (decision.answer_payload or {}).get("jev_hint")):
        prediction = f"JEV 偏好预测 · 第 {hint['option']} 项（偏好分 {hint['probability']:.1%}）"
        with_hint = "\n".join([*lines[:2], prediction, *lines[2:]])
        if len(with_hint.encode()) <= 1800:
            text = with_hint
    if len(text.encode()) > 1800 or redact_text(text) != text:
        return None
    return Choice(digest, text, actor, message_id, keys, question_id)


def _recent(service, account, now):
    return service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.channel == "wechat", NotificationOutbox.status == "sent",
        NotificationOutbox.recipient_id == account["userId"],
        NotificationOutbox.updated_at >= now - timedelta(hours=24),
    ).order_by(NotificationOutbox.updated_at.desc())).all()


def _quoted_notice(notices, quoted_id):
    matches = [n for n in notices if quoted_id and n.provider_message_id == quoted_id]
    return matches[0] if len(matches) == 1 else None


def match_reply(service, account, created_ms: int, text: str, *, now: datetime,
                quoted_id: str | None = None):
    parsed = re.fullmatch(r"(?:#?([0-9a-fA-F]{6})\s+)?([1-9])", text.strip())
    if not parsed:
        return None
    code, digit = parsed.groups()
    incoming = datetime.utcfromtimestamp(created_ms / 1000)
    if incoming > now + timedelta(seconds=30) or incoming < now - timedelta(hours=24):
        return None
    notices = _recent(service, account, now)
    if quoted_id is not None:
        # Bind before filtering pending choices. A stale or ambiguous quote must
        # not be reinterpreted as a reply to whichever question is still open.
        target = _quoted_notice(notices, quoted_id)
        if target is None:
            return None
        notices = [target]
    matches = []
    latest = None
    for notice in notices:
        digest = notice.payload.get("choice")
        if not digest:
            continue
        latest = latest or notice.id
        if code and not digest.startswith(code.lower()):
            continue
        choice = choice_for(service, account, notice)
        if choice and choice.digest == digest:
            matches.append((notice, choice))
    if len(matches) != 1:
        return None
    notice, choice = matches[0]
    if (not code and latest != notice.id) or notice.updated_at >= incoming or int(digit) > len(choice.keys):
        return None
    return notice, choice, int(digit) - 1


async def submit_reply(ctx, project_id: str, data: dict) -> None:
    """Runs in the owning Feishu process so native futures and steer stay local."""
    from mac_system.feishu.handlers import handle_card_action

    service = ctx.service
    account = _account(service)
    found = match_reply(service, account, data["created_ms"], data["number"],
                        now=datetime.utcnow(), quoted_id=data.get("quoted_id"))
    if not found:
        return
    notice, choice, index = found
    if (choice.digest != data.get("digest") or notice.id != data["notice_id"] or notice.project_id != project_id
            or notice.bot_account_id != ctx.bot_account_id):
        return
    project = service.require_project(project_id)
    interaction = notice.payload.get("interaction_id")
    decision = notice.payload.get("decision_id")
    await handle_card_action(replace(ctx, choice_channel="wechat"), ButtonAction(
        open_id=choice.actor, approval_id=interaction or decision, decision_id=decision,
        action="answer_question_option" if interaction else "select_owner_option",
        option_key=choice.keys[index], state="ROOT_AGENT_WAITING_USER",
        extras={"interaction_id": interaction, "question_id": choice.question_id},
        chat_id=project.feishu_chat_id, chat_type="p2p", message_id=choice.message_id,
    ))


def _choice_key(meta):
    if meta.get("decision_id"):
        return f"decision:{meta['decision_id']}"
    return f"interaction:{meta['interaction_id']}"


def queue_choice_receipt(service, event: EventLog) -> None:
    """Only a recorded WeChat answer to an actual sent choice gets a receipt."""
    if event.meta.get("skipped") or not event.meta.get("choice"):
        return
    key = _choice_key(event.meta)
    original = service.session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == f"wechat:{key}",
        NotificationOutbox.project_id == event.project_id,
        NotificationOutbox.channel == "wechat", NotificationOutbox.status == "sent",
    )).first()
    if not original or not original.payload.get("choice"):
        return
    project = service.require_project(event.project_id)
    service.enqueue_notification(
        channel="wechat", dedupe_key=f"wechat:receipt:{key}", project_id=event.project_id,
        recipient_id=original.recipient_id, recipient_type="ilink_user_id", intent_type="choice_receipt",
        payload={"choice_receipt": event.id, "origin": original.id,
                 "binding": _receipt_binding(service, project)}, commit=False,
    )


def _receipt_binding(service, project):
    scope = [service.settings.wechat_choice_binding, project.bot_account_id, project.feishu_chat_id]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def receipt_text(service, account, notice):
    """Resolve the private label only after rechecking the original account and owner."""
    owner = _bound_owner(service, account, notice)
    if not owner:
        return None
    project, actor, _ = owner
    if notice.payload.get("binding") != _receipt_binding(service, project):
        return None
    event = service.session.get(EventLog, notice.payload["choice_receipt"])
    original = service.session.get(NotificationOutbox, notice.payload["origin"])
    if (not event or event.project_id != project.id or event.message != "User choice recorded"
            or event.meta.get("channel") != "wechat" or event.meta.get("responded_by") != actor
            or not original or original.channel != "wechat" or original.dedupe_key != f"wechat:{_choice_key(event.meta)}"
            or original.project_id != project.id or original.recipient_id != notice.recipient_id
            or original.bot_account_id != notice.bot_account_id or original.status != "sent"
            or not original.payload.get("choice")):
        return None
    meta = event.meta
    label = str(meta["choice"]).strip()
    labels = [str(option["label"]).strip() for option in meta["options"]]
    number = f" {labels.index(label) + 1}" if label in labels else ""
    recorded = meta.get("choice_action") == "record_only"
    status = "已记录" if recorded else "已提交"
    text = f"MAC · {project.name or project.id}\n✅ {status}选项{number}「{label}」"
    if recorded:
        text += "，不会启动任务"
    return text if len(text.encode()) <= 1800 and redact_text(text) == text else None


def _quoted_guidance(service, account, target, binding):
    """Explain the referenced form only, even when it is no longer actionable."""
    owner = _bound_owner(service, account, target)
    if not owner or binding != _receipt_binding(service, owner[0]):
        return None
    sent = target.updated_at.replace(tzinfo=timezone.utc).astimezone()
    subject = f"你引用的 {sent:%H:%M} 这道题"
    interaction_id = target.payload.get("interaction_id")
    decision_id = target.payload.get("decision_id")
    if interaction_id:
        form = service.get_question_interaction(interaction_id)
        if not form or form.project_id != target.project_id:
            return None
        answered = form.status == "answered"
        answered_at = form.answered_at
        if form.status == "resolving":
            return f"{subject}正在处理，未重复提交。"
        if form.status == "pending" and form.selected_options:
            return f"{subject}已在飞书暂存选项。请在飞书确认提交，本次微信回复未提交。"
    elif decision_id:
        decision = service.get_project_decision(decision_id)
        if not decision or decision.project_id != target.project_id:
            return None
        answered = decision.status == "resolved_by_user"
        answered_at = decision.overridden_at
        if decision.status == "superseded":
            return f"{subject}已被新建议替代，本次回复未提交。请查看最新建议。"
    else:
        return None
    if answered:
        stamp = answered_at.replace(tzinfo=timezone.utc).astimezone() if answered_at else None
        when = f"（{stamp:%H:%M}）" if stamp else ""
        return f"{subject}已作答{when}，原选择不变，无需再次提交。"
    choice = choice_for(service, account, target)
    if not choice or choice.digest != target.payload["choice"]:
        return f"{subject}已失效或内容有变，本次回复未提交。请查看飞书中的最新状态。"
    return f"{subject}未提交。请引用原题，只回复 1 到 {len(choice.keys)} 之间的选项数字。"


def guidance_text(service, account, payload, *, now):
    """Rebuild references without copying prompts, options or answers."""
    if not service.settings.wechat_choice_binding or payload.get("account") != binding_for(account, ""):
        return None
    incoming = datetime.utcfromtimestamp(payload["created_ms"] / 1000)
    if not now - timedelta(hours=24) <= incoming <= now + timedelta(seconds=30):
        return None
    notices = _recent(service, account, now)
    if payload.get("target"):
        target = next((n for n in notices if n.id == payload["target"]), None)
        if not target or not target.payload.get("choice") or target.updated_at >= incoming:
            return None
        return _quoted_guidance(service, account, target, payload.get("binding"))
    lines = []
    for notice in notices:
        if notice.id not in payload["notices"] or notice.updated_at >= incoming:
            continue
        choice = choice_for(service, account, notice)
        if not choice or choice.digest != notice.payload.get("choice"):
            continue
        if payload.get("quote_error") == "not_choice":
            return "你引用的消息不是选择题，本次未提交。请引用带有选项的原题，再回复数字。"
        if payload.get("quote_error"):
            return "收到数字，但无法确认引用的是哪道题，本次未提交。请在飞书原卡确认。"
        code = choice.digest[:6].upper()
        replies = " / ".join(f"#{code} {n}" for n in range(1, len(choice.keys) + 1))
        sent = notice.updated_at.replace(tzinfo=timezone.utc).astimezone()
        line = f"{sent:%m-%d %H:%M:%S} · {replies}"
        if len(("\n".join(lines) + line).encode()) > 1400:
            lines.append("还有其他待答题，请对照原消息的题号回复。")
            break
        lines.append(line)
    if not lines:
        return None
    return ("这次选择未提交。未找到可匹配的引用或题号，请引用原题并只回复选项数字。\n"
            "如果无法引用，也可按原题发送时间复制对应的回复。\n" + "\n".join(lines))


def queue_reply_guidance(service, account, created_ms, *, now, quoted_id=None):
    recent = _recent(service, account, now)
    payload = {
        "account": binding_for(account, ""), "created_ms": created_ms,
        "notices": [n.id for n in recent if n.payload.get("choice")],
    }
    if quoted_id is not None:
        target = _quoted_notice(recent, quoted_id)
        if target and target.payload.get("choice"):
            project = service.get_project(target.project_id)
            if not project:
                return
            payload["target"] = target.id
            payload["binding"] = _receipt_binding(service, project)
            payload["notices"] = [target.id]
        else:
            payload["quote_error"] = "not_choice" if target else ("unknown_id" if quoted_id else "missing_id")
    if not guidance_text(service, account, payload, now=now):
        return
    bucket = int(now.replace(tzinfo=timezone.utc).timestamp()) // 60
    scope = [payload.get("target"), payload.get("quote_error"), payload["notices"]]
    hint_key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    service.enqueue_notification(
        channel="wechat", dedupe_key=f"wechat:guidance:{payload['account']}:{hint_key}:{bucket}",
        recipient_id=account["userId"], recipient_type="ilink_user_id", intent_type="reminder",
        payload={"guidance": payload}, commit=False,
    )


async def route_reply(service, account, dispatch, message_id, created_ms, text, quoted_id=None):
    # Ordinary conversation never becomes a command and is never persisted.
    if not re.fullmatch(r"(?:#?[0-9a-fA-F]{6}\s+)?[0-9]{1,3}", text.strip()):
        return
    key = "wechat-choice:" + hashlib.sha256(
        json.dumps([account["botId"], account["userId"], message_id]).encode()
    ).hexdigest()
    if service.session.get(ProcessedEvent, key):
        return
    now = datetime.utcnow()
    found = match_reply(service, account, created_ms, text, now=now, quoted_id=quoted_id)
    if found:
        notice, choice, _ = found
        data = {"notice_id": notice.id, "created_ms": created_ms, "number": text.strip(),
                "digest": choice.digest, "quoted_id": quoted_id}
        await dispatch(notice.bot_account_id, notice.project_id, data)
    # The inbox cursor may replay a failed dispatch. Only acknowledge after
    # dispatch, or atomically with guidance so ambiguity cannot later vanish.
    claimed = service.session.exec(insert(ProcessedEvent).values(
        event_id=key, event_type="wechat_choice",
    ).on_conflict_do_nothing())
    if claimed.rowcount and not found:
        queue_reply_guidance(service, account, created_ms, now=now, quoted_id=quoted_id)
    service.session.commit()


def desktop_warning_sent(service, account, last: int) -> bool:
    return service.session.exec(select(NotificationOutbox.id).where(
        NotificationOutbox.dedupe_key == f"desktop:renew:{binding_for(account, '')}:{last}",
        NotificationOutbox.status == "sent",
    )).first() is not None


def queue_window_warning(service, account, *, now_ms: int, commit: bool = True) -> NotificationOutbox | None:
    """Estimate the reply window from private inbound evidence, never our own sends."""
    last = last_contact_ms(service, account)
    if not service.settings.wechat_notifications_enabled or not last or not 23 * HOUR <= now_ms - last < 24 * HOUR:
        return None
    if desktop_warning_sent(service, account, last):
        return None
    deadline = datetime.fromtimestamp((last + 24 * HOUR) / 1000)
    return service.enqueue_notification(
        channel="wechat", dedupe_key=f"wechat:renew:{binding_for(account, '')}:{last}", commit=commit,
        recipient_id=account["userId"], recipient_type="ilink_user_id", intent_type="reminder",
        payload={"renewal": last, "text": (
            f"MAC · 微信回复窗口预计在 {deadline:%m-%d %H:%M} 到期。"
            "请在这个微信对话里回复“续”保持联系。"
        )},
    )


async def monitor_choices(settings, ws_clients):
    while True:
        try:
            with inbox_lock(settings):
                await _monitor_choices(settings, ws_clients)
        except OSError:
            await asyncio.sleep(30)


async def _monitor_choices(settings, ws_clients):
    from mac_system.feishu.accounts import get_feishu_bot_account
    from mac_system.feishu.ws_client import _deliver_wechat_choice

    async def dispatch(account_id, project_id, data):
        if settings.feishu_transport == "websocket":
            await ws_clients[account_id].submit_wechat_choice(project_id, data)
        else:
            await _deliver_wechat_choice(get_feishu_bot_account(settings, account_id), project_id, data)

    while True:
        delay = 1
        try:
            with session_scope() as session:
                service = ProjectService(session)
                account = _account(service)

                async def reply(message_id, created_ms, text, quoted_id=None):
                    if binding_for(_account(service), "") == binding_for(account, ""):
                        await route_reply(service, account, dispatch, message_id, created_ms, text, quoted_id)

                await receive_choices(service, reply)
                queue_window_warning(service, account, now_ms=int(time() * 1000))
        except StaleLoginError:
            logger.warning("WeChat login expired, waiting for a renewed login")
            delay = 3600
        except Exception as exc:
            logger.warning("WeChat receive failed (%s)", type(exc).__name__)
            delay = 30
        await asyncio.sleep(delay)
