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
# A session left "running" by begin_turn without a native turn id is stuck:
# nothing can steer it and the scan below previously never picked it up.
_DEFAULT_STALE_RUNNING_GRACE_SECONDS = 900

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
        "stale_running_grace_seconds": int(
            block.get(
                "stale_running_grace_seconds",
                _DEFAULT_STALE_RUNNING_GRACE_SECONDS,
            )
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
    """True when the project is disconnected and past its cooldown."""
    if project.status != "active":
        return False
    if row.restart_recovery_pending or row.active_turn_id is not None or row.status not in {"idle", "running"}:
        return False
    # begin_turn starts the durable row as "running" with no native turn id
    # (root_sessions.py set_turn(turn_id=None)) and projects that same state
    # onto Project.execution_status. If no turn event ever binds one, the
    # session is stuck; the old idle-only gate never rescues it, so the stale
    # running row itself is the disconnect signal. A live turn keeps updating
    # the row through append_event, so only rows that have gone stale qualify.
    stale_running = False
    if row.status == "running":
        grace = int(
            config.get(
                "stale_running_grace_seconds",
                _DEFAULT_STALE_RUNNING_GRACE_SECONDS,
            )
        )
        stale_running = row.updated_at is None or (
            datetime.utcnow() - row.updated_at
        ).total_seconds() >= grace
        if not stale_running:
            return False
    if project.execution_status in {"owner_reviewing", "waiting_user"}:
        return False
    if project.execution_status == "running" and not stale_running:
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
    # A real begin_turn consumes the queued stamp and clears last_error, so a
    # stuck running row carries none of the older signals: its staleness is
    # the only remaining evidence that the turn never bound.
    if stale_running:
        return True
    window = datetime.utcnow() - timedelta(
        hours=int(config["failed_round_window_hours"])
    )
    # A new request can be recovered, but a pre-cancellation failure must
    # never be the reason to replay it.
    cancelled_at = _parse_iso(context.get("auto_recovery_cancelled_at"))
    if cancelled_at is not None:
        window = max(window, cancelled_at)
    # Do not revive an old failure after a later success, stop or delivery.
    latest = session.exec(
        select(ProjectHistoryRound.report_status, ProjectHistoryRound.started_at)
        .where(ProjectHistoryRound.project_id == project.id)
        .order_by(ProjectHistoryRound.sequence.desc())
        .limit(1)
    ).first()
    if latest is None:
        return bool(str(row.last_error or "").strip() and str(row.last_user_request or "").strip())
    return latest.report_status in {"failed", "missing_report"} and latest.started_at >= window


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
        .values(
            context=func.json_set(Project.context, f"$.{LAST_ATTEMPT_KEY}", now.isoformat()),
            updated_at=now,
        ).execution_options(synchronize_session=False)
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
