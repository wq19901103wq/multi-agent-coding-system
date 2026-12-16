import asyncio
import hmac
import json
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlmodel import Session

from mac_system.agents.orchestrator import AgentOrchestrator
from mac_system.agents.runtime import build_agent_runtime
from mac_system.config import get_agent_config, get_settings
from mac_system.core.project_service import ProjectService
from mac_system.database import get_session
from mac_system.feishu import FeishuBridge
from mac_system.feishu.accounts import get_feishu_bot_account
from mac_system.feishu.callback_inbox import (
    FeishuCallbacksPaused,
    admit_callback,
    begin_callback,
    callback_receipt_id,
    complete_callback,
    fail_callback,
    record_callback_processed,
)
from mac_system.feishu.handlers import (
    FeishuHandlerContext,
    handle_card_action,
    handle_question_selection_callback,
    handle_text_message,
)
from mac_system.feishu.models import ButtonAction, TextMessage
from mac_system.models import FeishuCallbackReceipt

router = APIRouter(prefix="/feishu", tags=["feishu"])


@router.post("/events")
async def feishu_events(
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    settings = get_settings()
    account = get_feishu_bot_account(settings)
    if account is None:
        raise HTTPException(status_code=503, detail="FEISHU_NOT_CONFIGURED")
    bridge = FeishuBridge(
        app_id=account.app_id,
        app_secret=account.app_secret,
        encrypt_key=account.encrypt_key,
        verification_token=account.verification_token,
    )
    body_bytes = await request.body()

    # Require either a valid request signature or the legacy verification
    # token.  Merely omitting the signature must never bypass authentication.
    signature = request.headers.get("X-Lark-Signature", "")
    timestamp = request.headers.get("X-Lark-Request-Timestamp", "")
    nonce = request.headers.get("X-Lark-Request-Nonce", "")
    try:
        payload = json.loads(body_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="INVALID_JSON") from exc

    if signature and not bridge.verify_request(timestamp, nonce, body_bytes, signature):
        raise HTTPException(status_code=401, detail="INVALID_SIGNATURE")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="INVALID_PAYLOAD")
    try:
        payload = bridge.decrypt_payload(payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="INVALID_ENCRYPTED_PAYLOAD") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("header", {}), dict):
        raise HTTPException(status_code=400, detail="INVALID_PAYLOAD")
    header = payload.get("header", {})
    if not signature:
        supplied_token = payload.get("token") or header.get("token")
        if (
            not isinstance(supplied_token, str)
            or not account.verification_token
            or not hmac.compare_digest(supplied_token.encode(), account.verification_token.encode())
        ):
            raise HTTPException(status_code=401, detail="MISSING_SIGNATURE")
    if header.get("app_id", account.app_id) != account.app_id:
        raise HTTPException(status_code=401, detail="INVALID_APP_ID")

    if "challenge" in payload:
        return {"challenge": payload["challenge"]}

    event_type = header.get("event_type")
    if event_type not in {"im.message.receive_v1", "card.action.trigger"}:
        return {"status": "ignored"}

    if event_type == "im.message.receive_v1":
        callback = bridge.parse_text_message(payload)
    else:
        callback = bridge.parse_button_action(payload)
    event_id = header.get("event_id")
    account_id = account.id
    try:
        receipt_id = callback_receipt_id(callback, event_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="FEISHU_CALLBACK_ID_REQUIRED") from exc

    claim_id = uuid4().hex
    card = None
    try:
        admission = admit_callback(session, account_id, event_id, callback, claim_id=claim_id)
        if admission == "uncertain":
            raise HTTPException(status_code=503, detail="FEISHU_CALLBACK_UNCERTAIN")
        if admission not in {"claimed", "duplicate"}:
            raise HTTPException(status_code=503, detail="FEISHU_CALLBACK_UNFINISHED")
        service = ProjectService(session, bot_account_id=account_id)
        if isinstance(callback, ButtonAction) and callback.action == "select_question_option":
            response = handle_question_selection_callback(
                service, callback, receipt_id, event_id,
                claim_id if admission == "claimed" else None,
            )
            return response or {"status": "ok"}
        elif admission == "claimed":
            receipt = session.get(FeishuCallbackReceipt, (account_id, receipt_id))
            audit_id = receipt.provider_event_id or receipt_id
            runtime = build_agent_runtime(settings, get_agent_config())
            orchestrator = AgentOrchestrator(service, runtime, feishu_bridge=bridge)
            service.register_user_identity(
                callback.open_id, user_id=callback.user_id, union_id=callback.union_id,
            )
            ctx = FeishuHandlerContext(
                bridge=bridge,
                service=service,
                orchestrator=orchestrator,
                bot_account_id=account_id,
                chat_id=callback.chat_id,
                chat_type=callback.chat_type,
            )
            if not begin_callback(session, account_id, receipt_id, claim_id):
                raise HTTPException(status_code=503, detail="FEISHU_CALLBACK_UNFINISHED")
            if isinstance(callback, TextMessage):
                await handle_text_message(ctx, callback)
            else:
                card = await handle_card_action(ctx, callback)
            record_callback_processed(service, callback, audit_id)
            complete_callback(session, account_id, receipt_id, claim_id)
    except FeishuCallbacksPaused as exc:
        raise HTTPException(status_code=503, detail="FEISHU_CALLBACKS_PAUSED") from exc
    except (Exception, asyncio.CancelledError):
        session.rollback()
        fail_callback(session, account_id, receipt_id, claim_id)
        raise
    if card:
        return {"card": {"type": "raw", "data": card}}
    return {"status": "ok"}
