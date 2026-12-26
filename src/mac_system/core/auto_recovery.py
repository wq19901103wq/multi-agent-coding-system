"""Disconnected-project auto recovery.

Scan unsubmitted requests, abandoned startup and explicitly parked open
rounds. A terminal failure is never permission to submit another turn.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import update
from sqlmodel import Session, select

from mac_system.core.project_service import ProjectService
from mac_system.agents.root_runtime import EventKind
from mac_system.models import Project, ProjectHistoryRound, RootAgentSession

_DEFAULT_INTERVAL_SECONDS = 60
QUEUED_REQUEST_KEY = "queued_user_request_ts"
PENDING_CONTINUATION = "pending_continuation"


def exhausted_without_answer(result) -> bool:
    """Require a real terminal boundary. No inference from exception text."""
    if not result or result.final_message or not result.turn_id or not result.events:
        return False
    last = result.events[-1]
    if (last.kind != EventKind.RETRY or last.turn_id != result.turn_id
            or last.thread_id != result.thread_id or not last.payload.get("attempt")
            or last.payload.get("phase") != "exhausted"
            or last.payload.get("stopReason") not in {"attempt_limit", "attempts_exhausted", "wait_budget"}):
        return False
    if result.status != "failed" and not (
        result.status == "interrupted" and last.payload.get("errorCode") == "macStreamWatchdogTimeout"
    ):
        return False
    for event in reversed(result.events):
        if (event.kind == EventKind.TURN_FINISHED and event.thread_id == result.thread_id
                and event.turn_id == result.turn_id):
            turn = event.payload.get("turn") or {}
            return turn.get("id") == result.turn_id and turn.get("status") == result.status
    return False


def open_continuation(service, project, row):
    """An unfinished round may resume only under its original binding and authority."""
    context = project.context or {}
    pending = context.get(PENDING_CONTINUATION)
    if (not isinstance(pending, dict) or project.status != "active" or project.execution_status != "waiting_external"
            or row.status != "idle" or row.active_turn_id or row.restart_recovery_pending
            or not row.native_thread_id or not row.last_user_request
            or context.get("runtime_reset_required") or context.get("auto_recovery_paused")
            or context.get(QUEUED_REQUEST_KEY) or row.next_turn_settings
            or pending.get("binding") != [project.workspace_path, project.bot_account_id, project.feishu_chat_id]
            or not isinstance(pending.get("source"), list) or len(pending["source"]) != 3
            or pending.get("thread") != row.native_thread_id or pending["source"][0] != row.provider
            or context.get("execution_provider") not in (None, "", row.provider)
            or not row.active_history_round_id or pending.get("round") != row.active_history_round_id):
        return None
    history = service.session.get(ProjectHistoryRound, row.active_history_round_id)
    if (not history or history.project_id != project.id or history.native_thread_id != row.native_thread_id
            or history.report_status != "pending" or history.report_ref
            or history.parent_decision_id != row.last_parent_decision_id
            or service.session.exec(select(ProjectHistoryRound.id).where(
                ProjectHistoryRound.project_id == project.id,
                ProjectHistoryRound.sequence > history.sequence,
            ).limit(1)).first()):
        return None
    if history.parent_decision_id:
        decision = service.get_project_decision(history.parent_decision_id)
        if not decision or decision.project_id != project.id:
            return None
        # A consumed execute choice is a human assignment. Only legacy Owner
        # dispatches depend on an active Owner decision.
        if decision.status == "resolved_by_user":
            return pending if decision.execution_status == "submitted" else None
        if (decision.status != "applied" or decision.execution_status != "active"
                or not service.is_project_owner_enabled(project.id)):
            return None
    return pending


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
        elif context.get(PENDING_CONTINUATION) and not context.get(QUEUED_REQUEST_KEY):
            if not open_continuation(ProjectService(session), project, row):
                continue
        elif not context.get(QUEUED_REQUEST_KEY) or project.execution_status == "running":
            continue
        candidates.append((project, row))
    return candidates


def schedule_recovery(orchestrator, session, project, row, scanned_at):
    """Use the account's existing scheduler. Never turn a parked job into a new request."""
    if (project.context or {}).get(PENDING_CONTINUATION) and not project.context.get(QUEUED_REQUEST_KEY):
        return orchestrator.schedule_waiting_continuation(project, row)
    trigger = build_disconnected_recovery_trigger(project, row, session)
    if not stamp_recovery_attempt(session, project, scanned_at, row=row):
        return False
    session.commit()
    orchestrator.schedule_root_agent(
        project.id, trigger, visible_request="[自动恢复] 上次执行中断，正在自动续接",
        request_origin="system_recovery",
    )
    return True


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
