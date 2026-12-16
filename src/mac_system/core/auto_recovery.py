"""Disconnected-project auto recovery.

The scanner handles unsubmitted requests and abandoned startup. A terminal
failure is never permission to submit another turn. Interrupted service
restarts have their own continuation on the original thread.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import update
from sqlmodel import Session, select

from mac_system.core.project_service import ProjectService
from mac_system.models import Project, RootAgentSession

_DEFAULT_INTERVAL_SECONDS = 60
QUEUED_REQUEST_KEY = "queued_user_request_ts"


def auto_recovery_config(agent_config: dict) -> dict:
    block = agent_config.get("auto_recovery") or {}
    return {
        "enabled": bool(block.get("enabled", True)),
        "interval_seconds": max(1, int(block.get("interval_seconds", _DEFAULT_INTERVAL_SECONDS))),
    }


def list_disconnected_candidates(
    session: Session, config: dict
) -> list[tuple[Project, RootAgentSession]]:
    """The account worker checks for live work before claiming a snapshot."""
    if not config.get("enabled", True):
        return []
    rows = session.exec(
        select(Project, RootAgentSession)
        .join(RootAgentSession, RootAgentSession.project_id == Project.id)
        .where(
            Project.status == "active",
            Project.execution_status.not_in(("owner_reviewing", "waiting_user")),
            RootAgentSession.status.in_(("idle", "running")),
            RootAgentSession.active_turn_id.is_(None),
            RootAgentSession.restart_recovery_pending.is_(False),
        )
    )
    candidates = []
    for project, row in rows:
        context = project.context or {}
        if context.get("runtime_reset_required") or context.get("auto_recovery_paused"):
            continue
        if row.status == "running":
            if not row.active_history_round_id or not (row.last_user_request or "").strip():
                continue
        elif not context.get(QUEUED_REQUEST_KEY) or project.execution_status == "running":
            continue
        candidates.append((project, row))
    return candidates


def stamp_recovery_attempt(
    session: Session,
    project: Project,
    scanned_at: datetime,
    *,
    row: RootAgentSession | None = None,
) -> bool:
    """Claim only the scanned version, without overwriting a concurrent reset.

    When the caller passes the scanned session row, the claim additionally
    requires the row's staleness snapshot to be unchanged: a turn that bound
    or a heartbeat that refreshed ``updated_at`` in the meantime voids the
    claim, since recovery is only meant for rows that really stalled.
    """
    now = datetime.utcnow()
    stmt = (
        update(Project)
        .where(Project.id == project.id, Project.updated_at == scanned_at)
        .values(updated_at=now).execution_options(synchronize_session=False)
    )
    if row is not None:
        stmt = stmt.where(
            select(RootAgentSession.id)
            .where(
                RootAgentSession.id == row.id,
                RootAgentSession.updated_at == row.updated_at,
                RootAgentSession.status == row.status,
                RootAgentSession.active_turn_id.is_(None),
            )
            .exists()
        )
    result = session.execute(stmt)
    return result.rowcount == 1


def build_disconnected_recovery_trigger(
    project: Project,
    row: RootAgentSession,
    session: Session,
) -> str:
    """Build a recovery instruction carrying the last request plus history.

    A rotated thread starts fresh with no native rollout, so the trigger
    must embed the recent public rounds for context (mirroring the restart
    recovery trigger while keeping its own wording).
    """

    service = ProjectService(session)
    history = reversed(service.get_project_history_rounds(project.id, limit=5, newest_first=True))
    public = [
        {
            "instructions": r.user_instructions,
            "report": r.report_content if r.report_ref else "",
            "report_status": r.report_status,
        }
        for r in history
    ]
    request = str(row.last_user_request or "").strip() or "继续项目任务"
    return (
        "上一轮执行中断，现在自动恢复本项目的任务。请在同一个项目会话中先只读检查"
        "已经完成的工作、当前工作区和公开状态，然后继续完成用户的请求；"
        "不要重复已经完成的不可逆动作；状态不确定时先核查，无法核查就提问。\n"
        f"工作区：{project.workspace_path}\n"
        "本项目最近公开指令及报告：\n"
        + json.dumps(public, ensure_ascii=False, default=str)
        + f"\n用户请求：\n{request}"
    )
