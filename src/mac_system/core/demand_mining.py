"""P3.2 LLM demand mining: distill abstract demands from owner conversation.

A background drain schedules one Root turn per project that received new
owner instructions since the last run. Root reviews a compact transcript
excerpt and proposes each genuinely valuable, still-missing demand through
the ``propose_demand`` tool. Proposals persist as ``user_demand`` ledger rows
with a confirm/ignore card; nothing is auto-delegated (kind is outside the
auto_delegation whitelist, and the card keeps the manual confirm path).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from sqlmodel import Session, select

from mac_system.core.agent_work_items import propose_item
from mac_system.core.project_service import ProjectService
from mac_system.feishu.card import build_content_card
from mac_system.models import AgentWorkItem, ProjectHistoryRound

_USER_DEMAND_KIND = "user_demand"
_DEFAULT_COOLDOWN_SECONDS = 6 * 3600
_DEFAULT_MAX_INSTRUCTIONS = 40
_DEFAULT_MIN_NEW_INSTRUCTIONS = 1
_DEFAULT_MAX_PER_SCAN = 5
_FIRST_MINE_WINDOW_DAYS = 7
_TITLE_LIMIT = 200
_DESCRIPTION_LIMIT = 1_000
_EVIDENCE_LIMIT = 2_000
_CARD_EVIDENCE_LIMIT = 400
_CARD_ERROR_LIMIT = 400


def demand_mining_config(agent_config: dict) -> dict:
    block = dict(agent_config.get("demand_mining") or {})
    return {
        "enabled": bool(block.get("enabled", True)),
        "cooldown_seconds": int(block.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS)),
        "min_new_instructions": int(
            block.get("min_new_instructions", _DEFAULT_MIN_NEW_INSTRUCTIONS)
        ),
        "max_instructions": int(block.get("max_instructions", _DEFAULT_MAX_INSTRUCTIONS)),
        "max_per_scan": int(block.get("max_per_scan", _DEFAULT_MAX_PER_SCAN)),
    }


def recent_user_instructions(
    session: Session,
    project_id: str,
    *,
    after: datetime | None,
    limit: int,
    first_mine_window_days: int = _FIRST_MINE_WINDOW_DAYS,
) -> list[dict]:
    """Flatten owner instructions received after ``after`` (oldest first).

    For a project that was never mined (``after is None``) the window is
    bounded to the last ``first_mine_window_days`` so the first run does not
    flood proposal cards with months of history.
    """
    after = after or (datetime.utcnow() - timedelta(days=first_mine_window_days))
    rows = session.exec(
        select(ProjectHistoryRound)
        .where(ProjectHistoryRound.project_id == project_id)
        .order_by(ProjectHistoryRound.started_at)
    ).all()
    collected: list[dict] = []
    for row in rows:
        for instruction in row.user_instructions or []:
            if not isinstance(instruction, dict):
                continue
            text = str(instruction.get("text") or "").strip()
            if not text:
                continue
            try:
                timestamp = datetime.fromisoformat(
                    str(instruction.get("time") or "")
                )
            except ValueError:
                continue
            if timestamp > after:
                collected.append(
                    {
                        "text": text,
                        "origin": str(instruction.get("origin") or "human"),
                        "time": timestamp.isoformat(timespec="seconds"),
                    }
                )
    return collected[-limit:] if limit > 0 else collected


def should_mine(session: Session, config: dict, project) -> bool:
    """Eligibility: enabled, reachable chat, cooldown elapsed, new input."""
    if not config.get("enabled"):
        return False
    if project is None or not project.feishu_chat_id:
        return False
    if project.status != "active":
        return False
    if project.demand_mined_at is not None:
        cooldown = timedelta(
            seconds=int(config.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS))
        )
        if datetime.utcnow() - project.demand_mined_at < cooldown:
            return False
    min_new = int(config.get("min_new_instructions", _DEFAULT_MIN_NEW_INSTRUCTIONS))
    fresh = recent_user_instructions(
        session,
        project.id,
        after=project.demand_mined_at,
        limit=min_new,
    )
    return len(fresh) >= min_new


def project_ledger_summary(session: Session, project_id: str, limit: int = 20) -> str:
    """Recent ledger rows for a project, so mining can see what already exists.

    Rendered as ``- [status] title`` lines; empty when the project has no
    ledger history yet. Read-only — mining never touches ledger state.
    """

    rows = session.exec(
        select(AgentWorkItem)
        .where(AgentWorkItem.project_id == project_id)
        .order_by(AgentWorkItem.updated_at.desc())
        .limit(limit)
    ).all()
    if not rows:
        return ""
    return "\n".join(
        f"- [{row.status}] {row.title}"
        for row in rows
    )


def build_mining_instruction(
    project,
    instructions: list[dict],
    *,
    existing_summary: str = "",
) -> str:
    """Instruction for one Root turn: review the excerpt, propose demands."""
    display_name = str(project.name or project.id)
    transcript = "\n".join(
        f"- [{item.get('time', '')}] {item.get('text', '')}"
        for item in instructions[-20:]
    )
    current_state = (
        f"\n<已有台账｜仅作现状参考，不得展开>\n{existing_summary}\n</已有台账>\n"
        if existing_summary
        else "\n（该项目暂无台账记录。）\n"
    )
    return (
        f"【需求发现｜对话提炼】项目「{display_name}」的最近对话摘录如下"
        f"（{len(instructions)} 条新指令）：\n<对话摘录>\n{transcript}\n</对话摘录>\n"
        "该项目的已有台账/work items（含已完成、进行中、待确认）如下，"
        "用于核对现状：\n"
        f"{current_state}"
        "请从这些对话中提炼值得系统长期跟进的抽象、通用需求——例如用户表达过的不满、"
        "反复提及的事项、隐含的期待、或可沉淀为系统能力的流程/体验改进（不限于这些例子，"
        "请自行判断对话中流露出的一切高价值需求）。\n"
        "约束：\n"
        "- **先核对现状**：对照上面的已有台账，凡是已在台账中覆盖（含已完成、进行中、"
        "已有提案/待确认）的需求，一律不要重复提出；\n"
        "- 只提出当前系统尚未覆盖、且真正有价值的需求；每条需求调用一次独立的 "
        "propose_demand 工具，title 用一句话概括需求；\n"
        "- evidence 必须引用对话原文或具体观察作为依据；description 说明期望的系统行为；\n"
        "- 每轮最多提出 3 条（只选价值最高、最确定的三条）；\n"
        "- 不提出琐碎、一次性、或已被现有提案覆盖的内容。"
    )


def _title_key(title: str) -> str:
    normalized = " ".join(str(title).split()).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _compact(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…"


def propose_user_demand(
    service: ProjectService,
    *,
    project_id: str,
    title: str,
    description: str = "",
    evidence: str = "",
    category: str = "",
    role_suggestion: str = "",
    priority: str = "normal",
    proposed_by: str = "root",
) -> AgentWorkItem | None:
    """Persist one LLM-distilled demand as a deduped, manually-confirmed proposal.

    Returns ``None`` when the same normalized title was already proposed
    (repeated owner emphasis is deliberately deduped into one card).
    """
    title = _compact(title, _TITLE_LIMIT)
    description = _compact(description, _DESCRIPTION_LIMIT)
    evidence = _compact(evidence, _EVIDENCE_LIMIT)
    category = _compact(category, 80)
    if not title:
        return None
    project = service.get_project(project_id)
    if project is None:
        return None
    display_name = str(project.name or project_id)
    signal_json = json.dumps(
        {
            "kind": _USER_DEMAND_KIND,
            "project_id": project_id,
            "category": category,
            "evidence": evidence,
            "mined_by": str(proposed_by),
        },
        ensure_ascii=False,
    )
    item = propose_item(
        service.session,
        dedupe_key=f"demand:user:{project_id}:{_title_key(title)}",
        kind=_USER_DEMAND_KIND,
        title=f"[{display_name}] {title}",
        description=description,
        signal_json=signal_json,
        project_id=project_id,
        role_suggestion=role_suggestion,
        priority=priority,
        proposed_by=proposed_by,
    )
    if item is None:
        return None
    if not project.feishu_chat_id:
        return item
    card = build_content_card(
        f"[{display_name}] 需求发现｜对话提炼",
        (
            "系统从最近对话中提炼出一条可跟进的需求。\n\n"
            f"**提议需求**：{_compact(title, _CARD_ERROR_LIMIT)}\n"
            f"**类别**：{category or '未分类'}\n"
            f"**优先级**：{priority}\n"
            f"**建议职能**：{role_suggestion or '未指定'}\n\n"
            f"**依据**（对话原文摘录）：\n{_compact(evidence, _CARD_EVIDENCE_LIMIT)}\n\n"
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


def mark_mined(service: ProjectService, project_id: str) -> datetime | None:
    """Record that a mining turn was scheduled for this project."""
    project = service.get_project(project_id)
    if project is None:
        return None
    now = datetime.utcnow()
    project.demand_mined_at = now
    project.updated_at = now
    service.session.add(project)
    service.session.commit()
    return now