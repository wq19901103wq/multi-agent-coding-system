"""Durable admission and drain evidence for Feishu callbacks."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from typing import Literal

import psutil
from sqlalchemy import case, func, update
from sqlmodel import Session, select

from mac_system.agents.process_lifecycle import host_execution_has_exited
from mac_system.core.project_service import ProjectService
from mac_system.database import session_scope
from mac_system.feishu.models import ButtonAction, MessageAttachment, TextMessage
from mac_system.models import FeishuCallbackGate, FeishuCallbackReceipt, FeishuEventLog

Callback = TextMessage | ButtonAction
Admission = Literal["queued", "claimed", "busy", "duplicate", "uncertain"]


class FeishuCallbacksPaused(RuntimeError):
    pass


def callback_receipt_id(callback: Callback, provider_event_id: str | None) -> str:
    if isinstance(callback, TextMessage):
        if isinstance(callback.message_id, str) and callback.message_id.strip():
            return f"message:{callback.message_id}"
    elif isinstance(provider_event_id, str) and provider_event_id.strip():
        return f"event:{provider_event_id}"
    raise ValueError("Feishu callback has no stable event identity")


def _lock_gate(session: Session) -> bool:
    # Take the writer lock before inspecting admission. Pausing this same row
    # fences receipt creation in all account processes and the HTTP process.
    locked = session.exec(
        update(FeishuCallbackGate)
        .where(FeishuCallbackGate.id == 1)
        .values(paused=FeishuCallbackGate.paused)
    )
    if locked.rowcount != 1:
        raise RuntimeError("Feishu callback gate is unavailable")
    return session.exec(
        select(FeishuCallbackGate.paused).where(FeishuCallbackGate.id == 1)
    ).one()


def admit_callback(
    session: Session,
    account_id: str,
    provider_event_id: str | None,
    callback: Callback,
    *,
    background: bool = False,
    claim_id: str | None = None,
) -> Admission:
    if not background and not claim_id:
        raise ValueError("A synchronous callback requires a claim ID")
    event_id = callback_receipt_id(callback, provider_event_id)
    paused = _lock_gate(session)
    receipt = session.get(FeishuCallbackReceipt, (account_id, event_id))
    if not isinstance(provider_event_id, str) or not provider_event_id.strip():
        provider_event_id = None
    if receipt is None:
        event_type = "message" if isinstance(callback, TextMessage) else "card"
        legacy_seen = bool(
            provider_event_id
            and ProjectService(session, bot_account_id=account_id).is_event_processed(provider_event_id)
        )
        if paused and not legacy_seen:
            session.rollback()
            raise FeishuCallbacksPaused("Feishu callback admission is paused")

        payload = asdict(callback)
        if callback.created_at is not None:
            payload["created_at"] = callback.created_at.isoformat()
        receipt = FeishuCallbackReceipt(
            bot_account_id=account_id,
            event_id=event_id,
            event_type=event_type,
            provider_event_id=provider_event_id,
            background=background,
            status="uncertain" if legacy_seen else "queued",
            payload=payload,
        )
        session.add(receipt)
    else:
        _recover_abandoned(receipt)
        if receipt.status == "queued" and not receipt.provider_event_id:
            receipt.provider_event_id = provider_event_id

    if receipt.status == "uncertain":
        _reconcile_callback(session, receipt)
    result: Admission
    if receipt.status == "completed":
        result = "duplicate"
    elif receipt.status == "uncertain":
        result = "uncertain"
    elif receipt.status != "queued" or (receipt.background and not background):
        result = "busy"
    elif background:
        receipt.background = True
        result = "queued"
    else:
        assert claim_id is not None
        _claim(receipt, claim_id)
        result = "claimed"
    session.commit()
    return result


def _terminal_callback_audit(
    session: Session, receipt: FeishuCallbackReceipt,
) -> tuple[FeishuEventLog | None, str]:
    payload = receipt.payload or {}
    message_id = payload.get("message_id")
    if not message_id or not payload.get("open_id"):
        return None, "missing_message_or_actor"
    receipt_id = (
        f"message:{message_id}" if receipt.event_type == "message"
        else f"event:{receipt.provider_event_id}"
    )
    if receipt.event_id != receipt_id:
        return None, "receipt_identity_mismatch"
    match = session.exec(
        select(FeishuEventLog)
        .where(
            FeishuEventLog.bot_account_id == receipt.bot_account_id,
            FeishuEventLog.event_id == (receipt.provider_event_id or receipt.event_id),
            FeishuEventLog.event_type == receipt.event_type,
            FeishuEventLog.message_id == message_id,
            FeishuEventLog.open_id == payload["open_id"],
            FeishuEventLog.chat_id == payload.get("chat_id"),
            FeishuEventLog.action == payload.get("action"),
            FeishuEventLog.status == "processed",
        )
        .order_by(FeishuEventLog.id)
        .limit(1)
    ).first()
    if match is None:
        return None, "no_matching_processed_audit"
    return match, "matching_processed_audit"


def _reconcile_callback(session: Session, receipt: FeishuCallbackReceipt) -> None:
    """Resolve an uncertain receipt using the handler's terminal audit."""
    match, _ = _terminal_callback_audit(session, receipt)
    if match is None:
        return
    if receipt.provider_event_id:
        ProjectService(session, bot_account_id=receipt.bot_account_id).record_processed_event(
            receipt.provider_event_id, receipt.event_type
        )
    _complete_receipt(receipt)
    session.add(FeishuEventLog(
        bot_account_id=match.bot_account_id,
        open_id=match.open_id,
        chat_id=match.chat_id,
        chat_type=match.chat_type,
        event_id=match.event_id,
        event_type=match.event_type,
        message_id=match.message_id,
        action=match.action,
        status="reconciled",
        detail=f"receipt={receipt.event_id}; processed_audit_id={match.id}",
    ))


def _claim(receipt: FeishuCallbackReceipt, claim_id: str) -> None:
    worker = psutil.Process()
    receipt.worker_pid = worker.pid
    receipt.worker_created_at = worker.create_time()
    receipt.claim_id = claim_id
    receipt.status = "claimed"


def _recover_abandoned(receipt: FeishuCallbackReceipt) -> None:
    if receipt.status not in {"claimed", "processing"}:
        return
    if receipt.worker_pid is None or receipt.worker_created_at is None:
        receipt.status = "uncertain"
        receipt.worker_pid = None
        receipt.worker_created_at = None
        receipt.claim_id = None
        return
    witness = {"processes": [{
        "pid": receipt.worker_pid, "created_at": receipt.worker_created_at,
    }]}
    if host_execution_has_exited(witness):
        # No handler may execute until begin_callback commits. Once that
        # boundary is crossed, a handler can have committed external effects.
        receipt.status = "queued" if receipt.status == "claimed" else "uncertain"
        receipt.worker_pid = None
        receipt.worker_created_at = None
        receipt.claim_id = None


def _recover_callbacks(session: Session, account_id: str | None = None) -> None:
    query = select(FeishuCallbackReceipt).where(
        FeishuCallbackReceipt.status.in_(("claimed", "processing")),
    )
    if account_id is not None:
        query = query.where(FeishuCallbackReceipt.bot_account_id == account_id)
    for receipt in session.exec(query).all():
        _recover_abandoned(receipt)


def queued_callback_ids(session: Session, account_id: str) -> list[str]:
    _lock_gate(session)
    _recover_callbacks(session, account_id)
    event_ids = list(session.exec(
        select(FeishuCallbackReceipt.event_id)
        .where(
            FeishuCallbackReceipt.bot_account_id == account_id,
            FeishuCallbackReceipt.status == "queued",
            FeishuCallbackReceipt.background.is_(True),
        )
        .order_by(FeishuCallbackReceipt.created_at)
    ).all())
    session.commit()
    return event_ids


def claim_callback(
    session: Session, account_id: str, event_id: str, claim_id: str,
) -> tuple[Callback, str | None] | None:
    _lock_gate(session)
    receipt = session.get(FeishuCallbackReceipt, (account_id, event_id))
    if receipt is None or receipt.status != "queued" or not receipt.background:
        session.rollback()
        return None
    assert receipt.payload is not None
    payload = dict(receipt.payload)
    if payload["created_at"] is not None:
        payload["created_at"] = datetime.fromisoformat(payload["created_at"])
    if receipt.event_type == "message":
        payload["attachments"] = [
            MessageAttachment(**item) for item in payload["attachments"]
        ]
        callback = TextMessage(**payload)
    else:
        callback = ButtonAction(**payload)
    provider_event_id = receipt.provider_event_id
    _claim(receipt, claim_id)
    session.commit()
    return callback, provider_event_id


def begin_callback(
    session: Session, account_id: str, event_id: str, claim_id: str, *, commit: bool = True,
) -> bool:
    started = session.exec(
        update(FeishuCallbackReceipt)
        .where(
            FeishuCallbackReceipt.bot_account_id == account_id,
            FeishuCallbackReceipt.event_id == event_id,
            FeishuCallbackReceipt.status == "claimed",
            FeishuCallbackReceipt.claim_id == claim_id,
        )
        .values(status="processing", processing_started_at=datetime.utcnow())
    )
    if commit:
        session.commit()
    return started.rowcount == 1


def complete_callback(session: Session, account_id: str, event_id: str, claim_id: str) -> None:
    _lock_gate(session)
    receipt = session.get(FeishuCallbackReceipt, (account_id, event_id))
    if receipt is None or receipt.status != "processing" or receipt.claim_id != claim_id:
        raise RuntimeError("Feishu callback is not processing")
    if receipt.provider_event_id:
        ProjectService(session, bot_account_id=account_id).record_processed_event(
            receipt.provider_event_id, receipt.event_type
        )
    _complete_receipt(receipt)
    session.commit()


def record_callback_processed(
    service: ProjectService, callback: Callback, audit_id: str, *, commit: bool = True,
) -> None:
    message = isinstance(callback, TextMessage)
    service.log_feishu_event(
        open_id=callback.open_id,
        chat_id=callback.chat_id,
        chat_type=callback.chat_type,
        event_type="message" if message else "card",
        event_id=audit_id,
        message_id=callback.message_id,
        text=None,
        action=None if message else callback.action,
        feishu_created_at=callback.created_at,
        status="processed",
        commit=commit,
    )


def _complete_receipt(receipt: FeishuCallbackReceipt) -> None:
    receipt.status = "completed"
    receipt.payload = None
    receipt.worker_pid = None
    receipt.worker_created_at = None
    receipt.claim_id = None


def fail_callback(session: Session, account_id: str, event_id: str, claim_id: str) -> None:
    """Release a pre-handler claim, or retain a receipt for reconciliation."""
    session.exec(
        update(FeishuCallbackReceipt)
        .where(
            FeishuCallbackReceipt.bot_account_id == account_id,
            FeishuCallbackReceipt.event_id == event_id,
            FeishuCallbackReceipt.claim_id == claim_id,
            FeishuCallbackReceipt.status.in_(("claimed", "processing")),
        )
        .values(
            status=case(
                (FeishuCallbackReceipt.status == "claimed", "queued"),
                else_="uncertain",
            ),
            worker_pid=None,
            worker_created_at=None,
            claim_id=None,
        )
    )
    session.commit()


def callback_drain_status(
    session: Session, *, pause: bool | None = None
) -> dict[str, bool | int]:
    """Fence new callbacks and report unfinished work without exposing payloads."""
    paused = _lock_gate(session)
    if pause is not None and pause != paused:
        session.exec(
            update(FeishuCallbackGate)
            .where(FeishuCallbackGate.id == 1)
            .values(paused=pause)
        )
        paused = pause
    _recover_callbacks(session)
    for receipt in session.exec(
        select(FeishuCallbackReceipt).where(FeishuCallbackReceipt.status == "uncertain")
    ):
        _reconcile_callback(session, receipt)
    unfinished = dict(session.exec(
        select(FeishuCallbackReceipt.status, func.count())
        .where(FeishuCallbackReceipt.status != "completed")
        .group_by(FeishuCallbackReceipt.status)
    ).all())
    session.commit()
    return {
        "paused": paused,
        "queued": unfinished.get("queued", 0),
        "claimed": unfinished.get("claimed", 0),
        "processing": unfinished.get("processing", 0),
        "uncertain": unfinished.get("uncertain", 0),
        "drained": paused and not unfinished,
    }


def unresolved_callback_status(session: Session) -> list[dict]:
    """Inspect receipts past the retry boundary without changing their state."""
    receipts = session.exec(
        select(FeishuCallbackReceipt)
        .where(FeishuCallbackReceipt.status.in_(("processing", "uncertain")))
        .order_by(
            FeishuCallbackReceipt.created_at,
            FeishuCallbackReceipt.bot_account_id,
            FeishuCallbackReceipt.event_id,
        )
    )
    unresolved = []
    for receipt in receipts:
        match, reason = _terminal_callback_audit(session, receipt)
        last_phase = "processing" if receipt.processing_started_at else "receipt_created"
        phase_at = receipt.processing_started_at or receipt.created_at
        unresolved.append({
            "bot_account_id": receipt.bot_account_id,
            "receipt_id": receipt.event_id,
            "provider_event_id": receipt.provider_event_id,
            "event_type": receipt.event_type,
            "action": (receipt.payload or {}).get("action"),
            "status": receipt.status,
            "last_recorded_phase": last_phase,
            "phase_at_utc": phase_at.isoformat(),
            "terminal_evidence": reason,
            "processed_audit_id": match.id if match else None,
            "no_replay": True,
        })
    return unresolved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pause", "status", "resume"))
    parser.add_argument(
        "--unresolved", action="store_true",
        help="List processing and uncertain receipts without reconciling or replaying them.",
    )
    args = parser.parse_args()
    if args.unresolved:
        if args.action != "status":
            parser.error("--unresolved is only available with status")
        with session_scope() as session:
            print(json.dumps(unresolved_callback_status(session)))
        return
    pause = {"pause": True, "status": None, "resume": False}[args.action]
    with session_scope() as session:
        print(json.dumps(callback_drain_status(session, pause=pause)))


if __name__ == "__main__":
    main()
