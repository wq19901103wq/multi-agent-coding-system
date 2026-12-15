"""Disconnected-project auto recovery.

A project can silently stop making progress: the native thread is stuck
(``already has an active writer``), a round failed and no one picked it up,
or a queued human request never reached ``begin_turn``.  None of the
disabled demand layers drives it, so this drain scans for such projects and
schedules one ``system_recovery`` Root turn per cooldown window.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy import func, update
from sqlmodel import Session, select

from mac_system.core.project_service import ProjectService
from mac_system.models import Project, ProjectHistoryRound, RootAgentSession

_DEFAULT_INTERVAL_SECONDS = 60
_DEFAULT_COOLDOWN_SECONDS = 1_800
_DEFAULT_MAX_PER_SCAN = 3
_DEFAULT_FAILED_ROUND_WINDOW_HOURS = 6

QUEUED_REQUEST_KEY = "queued_user_request_ts"
LAST_ATTEMPT_KEY = "auto_recovery_last_attempt_ts"


def auto_recovery_config(agent_config: dict) -> dict:
    block = dict(agent_config.get("auto_recovery") or {})
    return {
        "enabled": bool(block.get("enabled", True)),
        "interval_seconds": int(
            block.get("interval_seconds", _DEFAULT_INTERVAL_SECONDS)
        ),
        "cooldown_seconds": int(
            block.get("cooldown_seconds", _DEFAULT_COOLDOWN_SECONDS)
        ),
        "max_per_scan": int(block.get("max_per_scan", _DEFAULT_MAX_PER_SCAN)),
        "failed_round_window_hours": int(
            block.get("failed_round_window_hours", _DEFAULT_FAILED_ROUND_WINDOW_HOURS)
        ),
    }


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(tz=None).replace(tzinfo=None)
    return parsed


def _recovery_candidate(
    session: Session,
    project: Project,
    row: RootAgentSession,
    config: dict,
) -> bool:
    """True when the project is idle-disconnected and past its cooldown."""
    if project.status != "active":
        return False
    if row.status != "idle" or row.active_turn_id is not None:
        return False
    if project.execution_status in {"running", "owner_reviewing", "waiting_user"}:
        return False
    context = project.context or {}
    if context.get("runtime_reset_required") or context.get("auto_recovery_paused"):
        return False
    last_attempt = _parse_iso(context.get(LAST_ATTEMPT_KEY))
    if last_attempt is not None:
        elapsed = (datetime.utcnow() - last_attempt).total_seconds()
        if elapsed < int(config["cooldown_seconds"]):
            return False
    if context.get(QUEUED_REQUEST_KEY):
        return True
    if str(row.last_error or "").strip() and str(
        row.last_user_request or ""
    ).strip():
        return True
    window = datetime.utcnow() - timedelta(
        hours=int(config["failed_round_window_hours"])
    )
    # A new request can be recovered, but a pre-cancellation failure must
    # never be the reason to replay it.
    cancelled_at = _parse_iso(context.get("auto_recovery_cancelled_at"))
    if cancelled_at is not None:
        window = max(window, cancelled_at)
    recent_failed = session.exec(
        select(ProjectHistoryRound.id)
        .where(
            ProjectHistoryRound.project_id == project.id,
            ProjectHistoryRound.report_status.in_(("failed", "missing_report")),
            ProjectHistoryRound.started_at >= window,
        )
        .limit(1)
    ).first()
    return recent_failed is not None


def list_disconnected_candidates(
    session: Session, config: dict
) -> list[tuple[Project, RootAgentSession]]:
    """Return projects that look disconnected and are past their cooldown."""
    candidates: list[tuple[Project, RootAgentSession]] = []
    for project in session.exec(select(Project)).all():
        row = session.exec(
            select(RootAgentSession).where(
                RootAgentSession.project_id == project.id
            )
        ).first()
        if row is None:
            continue
        if not _recovery_candidate(session, project, row, config):
            continue
        candidates.append((project, row))
        if len(candidates) >= int(config["max_per_scan"]):
            break
    return candidates


def stamp_recovery_attempt(session: Session, project: Project, scanned_at: datetime) -> bool:
    """Claim only the scanned version, without overwriting a concurrent reset."""
    now = datetime.utcnow()
    result = session.execute(
        update(Project)
        .where(Project.id == project.id, Project.updated_at == scanned_at)
        .values(
            context=func.json_set(Project.context, f"$.{LAST_ATTEMPT_KEY}", now.isoformat()),
            updated_at=now,
        ).execution_options(synchronize_session=False)
    )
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
