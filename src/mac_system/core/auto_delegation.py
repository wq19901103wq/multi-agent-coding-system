"""P3 auto-continuation: authorize and dispatch open work items autonomously.

Read-only domain by default: both the work-item kind and the project must
fall inside the authorized set, within the daily delegation budget, the
retry ceiling and the daily auto-spend stop-loss. Everything outside stays
on the manual proposal path, so the system only becomes autonomous where it
was explicitly authorized and within the cost ceiling (§11 design guardrail).
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, func, select

from mac_system.core.agent_work_items import (
    build_delegation_instruction,
    claim_item,
    confirm_item,
)
from mac_system.core.project_service import ProjectService
from mac_system.models import AgentSession, AgentWorkItem

AUTO_READ_ONLY_KINDS = ("failed_round", "audit_finding", "research_signal")
DEFAULT_DAILY_COST_LIMIT_USD = 5.0


def _today_start_utc() -> datetime:
    now = datetime.utcnow()
    return datetime(now.year, now.month, now.day)


def auto_delegation_config(agent_config: dict) -> dict:
    block = dict(agent_config.get("auto_delegation") or {})
    return {
        "enabled": bool(block.get("enabled", False)),
        "projects": [str(p) for p in (block.get("projects") or [])],
        "daily_limit": int(block.get("daily_limit", 5)),
        "retry_limit": int(block.get("retry_limit", 3)),
        "kinds": [
            str(k) for k in (block.get("kinds") or list(AUTO_READ_ONLY_KINDS))
        ],
        # §11 成本累计阈值（美元/日，UTC 自然日）；0 = 关闭停损。
        "daily_cost_limit_usd": float(
            block.get("daily_cost_limit_usd", DEFAULT_DAILY_COST_LIMIT_USD)
        ),
    }


def auto_spend_today(session: Session) -> float:
    """Sum of today's USD cost from auto-delegated external agent runs.

    Attribution follows the delegation convention that ``task_name`` on the
    agent session equals the ledger item id; only items whose ledger rows are
    auto-triggered count, so manual (P2) delegations are excluded. The per-day
    boundary makes the guardrail self-reset on the next UTC day.
    """
    start = _today_start_utc()
    auto_item_ids = {
        row
        for row in session.exec(
            select(AgentWorkItem.id).where(AgentWorkItem.auto_triggered.is_(True))
        ).all()
    }
    if not auto_item_ids:
        return 0.0
    rows = session.exec(
        select(AgentSession).where(
            AgentSession.task_name.in_(auto_item_ids),
            AgentSession.created_at >= start,
        )
    ).all()
    total = 0.0
    for row in rows:
        cost = (row.result.get("cost") or {}).get("estimated_cost_usd")
        if isinstance(cost, (int, float)):
            total += float(cost)
    return round(total, 4)


def cost_guardrail_exceeded(session: Session, config: dict) -> bool:
    """True when today's auto spend already hit the stop-loss ceiling."""
    limit = float(config.get("daily_cost_limit_usd", DEFAULT_DAILY_COST_LIMIT_USD))
    if limit <= 0:
        return False
    return auto_spend_today(session) >= limit


def should_auto_delegate(
    session: Session, *, config: dict, item: AgentWorkItem
) -> bool:
    """Authority check: enabled, open proposal, kind x project, budgets."""
    if not config.get("enabled"):
        return False
    if item is None or item.status != "proposed":
        return False
    if item.kind not in config.get("kinds"):
        return False
    if item.project_id not in config.get("projects"):
        return False
    if count_auto_today(session, item.project_id) >= int(
        config.get("daily_limit", 5)
    ):
        return False
    if count_recent_auto_failures(
        session, item.project_id, item.kind
    ) >= int(config.get("retry_limit", 3)):
        return False
    if cost_guardrail_exceeded(session, config):
        return False
    return True


def count_auto_today(session: Session, project_id: str | None) -> int:
    if not project_id:
        return 0
    start = _today_start_utc()
    return int(
        session.exec(
            select(func.count(AgentWorkItem.id)).where(
                AgentWorkItem.project_id == project_id,
                AgentWorkItem.auto_triggered.is_(True),
                AgentWorkItem.created_at >= start,
            )
        ).one()
    )


def count_recent_auto_failures(
    session: Session, project_id: str | None, kind: str
) -> int:
    if not project_id:
        return 0
    start = _today_start_utc()
    return int(
        session.exec(
            select(func.count(AgentWorkItem.id)).where(
                AgentWorkItem.project_id == project_id,
                AgentWorkItem.kind == kind,
                AgentWorkItem.auto_triggered.is_(True),
                AgentWorkItem.status == "failed",
                AgentWorkItem.updated_at >= start,
            )
        ).one()
    )


def auto_confirm_and_delegate(
    service: ProjectService, item_id: str, claim_token: str
) -> str | None:
    """Confirm, claim, and build the delegation instruction for one item.

    Returns the instruction when the item was open and got claimed, ``None``
    otherwise (already processed or raced away). The caller schedules the
    instruction through the normal Root turn channel.
    """
    session = service.session
    item = session.get(AgentWorkItem, item_id)
    if item is None or item.status != "proposed":
        return None
    item.auto_triggered = True
    session.add(item)
    session.commit()
    confirmed = confirm_item(session, item_id)
    if confirmed is None:
        return None
    claimed = claim_item(session, item_id, claim_token, executor="root")
    if claimed is None:
        return None
    return build_delegation_instruction(claimed, claim_token, auto=True)