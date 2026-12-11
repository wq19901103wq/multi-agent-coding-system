"""Shared work ledger: propose, confirm, claim, and settle agent work items.

Every agent may read every row (mutual visibility); writes are serialized
through status transitions plus a ``claim_token``, so two executors cannot
run the same item.
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, select

from mac_system.models import AgentWorkItem
from mac_system.utils.identifiers import generate_id

_CLAIMABLE_STATUSES = {"proposed", "confirmed"}
_ACTIVE_STATUSES = {"proposed", "confirmed", "assigned", "running"}
_FINAL_STATUSES = {"completed", "failed", "dismissed"}


def _now() -> datetime:
    return datetime.utcnow()


def build_delegation_instruction(
    item: AgentWorkItem, claim_token: str, *, auto: bool = False
) -> str:
    """Shared delegation instruction handed to the executing Root turn."""
    origin = "系统已自动接续需求提案" if auto else "已确认需求提案"
    return (
        f"{origin}（item_id={item.id}）：{item.title}\n"
        f"建议职能：{item.role_suggestion or '未指定'}；优先级：{item.priority}。\n"
        "请用 list_external_agents 查看可用执行体，选取一个合适执行体，用 "
        "run_external_agent 以 read_only 权限委派一条分析任务（task_name 用提案 id）。"
        f"完成后调用 settle_work_item 结算：item_id={item.id}，"
        f"claim_token={claim_token}，executor=所选执行体，"
        "status=completed（价值不足时 status=failed 并说明原因）。"
    )


def propose_item(
    session: Session,
    *,
    dedupe_key: str,
    kind: str,
    title: str,
    description: str = "",
    signal_json: str = "",
    project_id: str | None = None,
    role_suggestion: str = "",
    executor_suggestion: str = "",
    priority: str = "normal",
    proposed_by: str = "root",
    auto_triggered: bool = False,
) -> AgentWorkItem | None:
    """Persist one proposal unless the same dedupe key was already seen."""
    existing = session.exec(
        select(AgentWorkItem).where(AgentWorkItem.dedupe_key == dedupe_key)
    ).first()
    if existing is not None:
        return None
    row = AgentWorkItem(
        id=generate_id("work-item"),
        project_id=project_id,
        kind=kind,
        title=title,
        description=description,
        signal_json=signal_json,
        dedupe_key=dedupe_key,
        role_suggestion=role_suggestion,
        executor_suggestion=executor_suggestion,
        priority=priority,
        proposed_by=proposed_by,
        auto_triggered=auto_triggered,
    )
    session.add(row)
    session.commit()
    return row


def confirm_item(session: Session, item_id: str) -> AgentWorkItem | None:
    """Move a proposal to confirmed; return None when not open."""
    row = session.get(AgentWorkItem, item_id)
    if row is None or row.status != "proposed":
        return None
    row.status = "confirmed"
    row.confirmed_at = _now()
    row.updated_at = _now()
    session.add(row)
    session.commit()
    return row


def claim_item(
    session: Session,
    item_id: str,
    claim_token: str,
    *,
    executor: str = "",
) -> AgentWorkItem | None:
    """Optimistically claim an open item for one executor.

    The status check and token write happen in one commit; a concurrent
    claimer sees the item as already assigned and gets ``None``.
    """
    row = session.get(AgentWorkItem, item_id)
    if row is None or row.status not in _CLAIMABLE_STATUSES:
        return None
    row.status = "assigned"
    row.claim_token = claim_token
    if executor:
        row.assigned_executor = executor
    row.updated_at = _now()
    session.add(row)
    session.commit()
    return row


def mark_running(session: Session, item_id: str, claim_token: str) -> bool:
    row = session.get(AgentWorkItem, item_id)
    if row is None or row.status != "assigned" or row.claim_token != claim_token:
        return False
    row.status = "running"
    row.updated_at = _now()
    session.add(row)
    session.commit()
    return True


def settle_item(
    session: Session,
    item_id: str,
    claim_token: str,
    *,
    status: str,
    outcome_json: str = "",
    executor: str = "",
) -> AgentWorkItem | None:
    """Finalize an item; the claim token must match the one from the claim."""
    if status not in _FINAL_STATUSES:
        raise ValueError(f"status must be one of {sorted(_FINAL_STATUSES)}")
    row = session.get(AgentWorkItem, item_id)
    if row is None or row.status not in _ACTIVE_STATUSES:
        return None
    if row.status in {"running", "assigned"} and (not row.claim_token or row.claim_token != claim_token):
        return None
    row.status = status
    row.outcome_json = outcome_json
    if executor:
        row.assigned_executor = executor
    row.completed_at = _now()
    row.updated_at = _now()
    session.add(row)
    session.commit()
    return row


def dismiss_item(session: Session, item_id: str) -> AgentWorkItem | None:
    """Close an item without work (duplicate, out of scope, declined)."""
    row = session.get(AgentWorkItem, item_id)
    if row is None or row.status not in _ACTIVE_STATUSES:
        return None
    row.status = "dismissed"
    row.completed_at = _now()
    row.updated_at = _now()
    session.add(row)
    session.commit()
    return row


def get_item(session: Session, item_id: str) -> AgentWorkItem | None:
    return session.get(AgentWorkItem, item_id)