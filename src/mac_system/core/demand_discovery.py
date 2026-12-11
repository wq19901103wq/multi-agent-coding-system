"""Demand discovery agent (v1): turn signals into visible work proposals.

Signal -> classify -> dedupe -> proposal card. The first real signal source
is a failed Root round. Classification is rule-based in v1; the proposal
card is persisted through the notification outbox so the drain loop retries
delivery without blocking the caller.
"""

from __future__ import annotations

import json

from mac_system.core.agent_work_items import propose_item
from mac_system.core.project_service import ProjectService
from mac_system.feishu.card import build_content_card
from mac_system.models import AgentWorkItem, ProjectHistoryRound

_FAILED_ROUND_ROLE = "需求分析"
_FAILED_ROUND_PRIORITY = "high"
_SIGNAL_ERROR_LIMIT = 300
_CARD_ERROR_LIMIT = 400


def demand_discovery_config(agent_config: dict) -> dict:
    block = dict(agent_config.get("demand_discovery") or {})
    return {
        "enabled": bool(block.get("enabled", True)),
    }


def _compact(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…"


def propose_failed_round(
    service: ProjectService,
    *,
    project_id: str,
    history: ProjectHistoryRound,
    error_text: str,
    requested_by: str = "root",
    enabled: bool = True,
) -> AgentWorkItem | None:
    """Classify one failed Root round into a deduped work proposal.

    Returns the ledger row when newly proposed, ``None`` when the same
    round was already proposed (consumed-signal tracking) or when the
    discovery agent is disabled.
    """
    if not enabled:
        return None
    project = service.get_project(project_id)
    if project is None:
        return None
    display_name = str(project.name or project_id)
    round_id = str(history.id)
    signal_json = json.dumps(
        {
            "kind": "failed_round",
            "project_id": project_id,
            "round_id": round_id,
            "request_origin": str(history.request_origin or "human"),
            "error": _compact(error_text, _SIGNAL_ERROR_LIMIT),
        },
        ensure_ascii=False,
    )
    item = propose_item(
        service.session,
        dedupe_key=f"demand:failed_round:{project_id}:{round_id}",
        kind="failed_round",
        title=f"[{display_name}] 本轮未完成：需求分析提案",
        description=(
            "系统发现一轮未完成的工作，建议由「需求分析」职能从失败原因中判读"
            "是缺陷、新需求还是执行问题，并给出后续建议。"
        ),
        signal_json=signal_json,
        project_id=project_id,
        role_suggestion=_FAILED_ROUND_ROLE,
        priority=_FAILED_ROUND_PRIORITY,
        proposed_by=requested_by,
    )
    if item is None:
        return None
    if not project.feishu_chat_id:
        return item
    card = build_content_card(
        f"[{display_name}] 需求发现｜本轮未完成",
        (
            "系统自动发现了一条待分析信号。\n\n"
            f"**信号类型**：失败轮次（{round_id[:16]}…）\n"
            f"**建议职能**：{_FAILED_ROUND_ROLE}\n"
            f"**优先级**：{_FAILED_ROUND_PRIORITY}\n\n"
            f"**错误摘要**：\n{_compact(error_text, _CARD_ERROR_LIMIT)}\n\n"
            "点「确认派发」进入委派队列；此提案将出现在执行体的开放台账中。"
        ),
        color="orange",
    )
    body = card["body"]
    body["elements"].extend(
        [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "确认派发"},
                "type": "primary_filled",
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "action": "work_item_confirm",
                            "project_id": project_id,
                            "item_id": item.id,
                        },
                    }
                ],
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "忽略"},
                "type": "default",
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "action": "work_item_dismiss",
                            "project_id": project_id,
                            "item_id": item.id,
                        },
                    }
                ],
            },
        ]
    )
    service.enqueue_notification(
        dedupe_key=item.dedupe_key,
        recipient_id=project.feishu_chat_id,
        recipient_type="chat_id",
        intent_type="work_item_proposal",
        payload={
            "card": card,
            "subject_type": "work_item_proposal",
            "subject_id": item.id,
            "lifecycle_status": "requires_user",
        },
        project_id=project_id,
        conversation_id=project.feishu_chat_id,
    )
    return item