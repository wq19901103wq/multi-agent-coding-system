"""Small read-mostly admin view for native Codex project threads."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import select

from mac_system.agents.orchestrator import AgentOrchestrator
from mac_system.api import workflow_view
from mac_system.config import get_settings
from mac_system.core.project_service import ProjectNotFoundError, ProjectService
from mac_system.models import (
    EventLog,
    ProjectHistoryRound,
    ProjectOwnerReview,
    Question,
    QuestionAnswer,
    QuestionInteraction,
    RootAgentSession,
)

from mac_system.api.dependencies import get_orchestrator, get_project_service


router = APIRouter(prefix="/admin", tags=["admin"])


def _admin_token(token: str | None = Query(None)) -> str | None:
    if get_settings().admin_token and token != get_settings().admin_token:
        raise HTTPException(status_code=403, detail="INVALID_ADMIN_TOKEN")
    return token


def _time(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.replace(tzinfo=timezone.utc).astimezone().strftime("%m-%d %H:%M:%S")


def _activity_href(token: str | None) -> str:
    suffix = f"?token={html.escape(token)}" if token else ""
    return f"/admin/agent-activity{suffix}"


def _page(title: str, body: str, token: str | None) -> str:
    projects_url = workflow_view.admin_href(token=token)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f6f8fa;color:#24292f;margin:0;padding:24px}}
main{{max-width:1200px;margin:auto}}nav,.card{{background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:18px;margin-bottom:18px}}
nav a{{color:#0969da;text-decoration:none;font-weight:600;margin-right:16px}}table{{width:100%;border-collapse:collapse}}th,td{{padding:10px;border-bottom:1px solid #d8dee4;text-align:left;vertical-align:top}}
.mono{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}}.muted{{color:#57606a}}button{{padding:6px 10px;margin-right:6px}}
</style></head><body><main><nav><a href="{projects_url}">MAC 项目</a><a href="{_activity_href(token)}">Agent 活动</a></nav>{body}</main></body></html>"""


_ACTIVITY_SOURCE_LIMIT = 60
_ACTIVITY_TIMELINE_LIMIT = 100
_DAILY_AUDIT_STATE = Path(__file__).resolve().parents[3] / ".mac" / "documentation-audit"


def _agent_status_section(service: ProjectService) -> str:
    """Live per-project handler state, projected read-only from the database."""

    rows = []
    for project in service.list_projects():
        if project.status == "cancelled":
            continue
        root = service.session.exec(
            select(RootAgentSession).where(
                RootAgentSession.project_id == project.id
            )
        ).first()
        active_reviews = len(service.session.exec(
            select(ProjectOwnerReview.id).where(
                ProjectOwnerReview.project_id == project.id,
                ProjectOwnerReview.status.in_(["pending", "running"]),
            )
        ).all())
        pending_questions = len(service.session.exec(
            select(Question.id)
            .join(QuestionInteraction, QuestionInteraction.id == Question.interaction_id)
            .where(
                QuestionInteraction.project_id == project.id,
                QuestionInteraction.status == "pending",
                Question.status == "pending",
            )
        ).all())
        root_busy = root is not None and root.status not in {"idle", "failed"}
        if project.execution_status == "idle" and not active_reviews \
                and not pending_questions and not root_busy:
            continue
        handler = []
        if root_busy or project.execution_status in {"running", "idle"}:
            handler.append("Project Lead")
        if active_reviews or project.execution_status == "owner_reviewing":
            handler.append(f"Project Owner（审阅中 ×{active_reviews or 1}）")
        if pending_questions:
            handler.append(f"等待用户 ×{pending_questions}")
        rows.append(
            "<tr>"
            f"<td>{html.escape(project.name or project.id)}</td>"
            f"<td>{html.escape(project.execution_status)}</td>"
            f"<td>{html.escape('、'.join(handler) or '-')}</td>"
            f"<td>{_time(project.updated_at)}</td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="4" class="muted">所有项目当前空闲。</td></tr>')
    return (
        '<section class="card"><h2>当前谁在处理</h2><table><thead><tr>'
        "<th>项目</th><th>执行状态</th><th>处理方</th><th>更新</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></section>"
    )


def _agent_timeline_section(service: ProjectService) -> str:
    """Merged read-only timeline: who was triggered, when, and with what result."""

    entries: list[tuple[datetime, str, str, str, str]] = []
    projects = {project.id: project.name or project.id for project in service.list_projects()}
    rounds = service.session.exec(
        select(ProjectHistoryRound)
        .order_by(ProjectHistoryRound.started_at.desc())
        .limit(_ACTIVITY_SOURCE_LIMIT)
    ).all()
    for row in rounds:
        entries.append((
            row.started_at,
            "Project Lead",
            f"执行轮 #{row.sequence}（触发：{row.request_origin}）",
            projects.get(row.project_id, row.project_id),
            row.report_status or "进行中",
        ))
    reviews = service.session.exec(
        select(ProjectOwnerReview)
        .order_by(ProjectOwnerReview.created_at.desc())
        .limit(_ACTIVITY_SOURCE_LIMIT)
    ).all()
    for review in reviews:
        duration = review.actor_duration_seconds
        result = review.status
        if review.status == "completed" and review.outcome:
            result = f"completed · {review.outcome}"
        if isinstance(duration, (int, float)):
            result += f" · {max(0, round(duration))}s"
        entries.append((
            review.created_at,
            "Project Owner",
            "轮次审阅",
            projects.get(review.project_id, review.project_id),
            result,
        ))
    answers = service.session.exec(
        select(QuestionAnswer, Question, QuestionInteraction)
        .join(Question, Question.id == QuestionAnswer.question_id)
        .join(QuestionInteraction, QuestionInteraction.id == Question.interaction_id)
        .where(QuestionAnswer.answer_source.in_(["user", "project_owner"]))  # noqa: E712
        .order_by(QuestionAnswer.responded_at.desc())
        .limit(_ACTIVITY_SOURCE_LIMIT)
    ).all()
    for answer, question, interaction in answers:
        owner = answer.answer_source == "project_owner"
        entries.append((
            answer.responded_at,
            "Project Owner" if owner else "用户",
            ("代答" if owner else "作答") + f"：{question.question[:60]}",
            projects.get(interaction.project_id, interaction.project_id),
            str(answer.answer_label or answer.answer or "")[:80],
        ))
    entries.sort(key=lambda item: item[0] or datetime.min, reverse=True)
    rows = "".join(
        "<tr>"
        f"<td>{_time(when)}</td>"
        f"<td>{html.escape(agent)}</td>"
        f"<td>{html.escape(action)}</td>"
        f"<td>{html.escape(project)}</td>"
        f"<td>{html.escape(result)}</td>"
        "</tr>"
        for when, agent, action, project, result in entries[:_ACTIVITY_TIMELINE_LIMIT]
    )
    return (
        '<section class="card"><h2>活动时间线</h2><table><thead><tr>'
        "<th>时间</th><th>Agent</th><th>动作</th><th>项目</th><th>结果</th>"
        "</tr></thead><tbody>" + rows + "</tbody></table></section>"
    )


def _scheduled_jobs_section() -> str:
    last_run: dict[str, object] = {}
    path = _DAILY_AUDIT_STATE / "last_run.json"
    try:
        if path.is_file() and not path.is_symlink():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                last_run = loaded
    except (OSError, ValueError):
        last_run = {}
    finished = html.escape(str(last_run.get("finished_at") or "未运行"))
    status = str(last_run.get("status") or "-")
    pool = last_run.get("requirements_pool")
    # 仅需求池模式把结果放在顶层 status；全量模式包在 requirements_pool 下。
    pool_only = {"pool_updated", "no_pool_change"}
    if isinstance(pool, dict):
        docs_status, pool_status = status, str(pool.get("status") or "-")
    elif status in pool_only:
        docs_status, pool_status = "-", status
    else:
        docs_status, pool_status = status, "-"
    docs_status, pool_status = html.escape(docs_status), html.escape(pool_status)
    return (
        '<section class="card"><h2>定时任务</h2><table><thead><tr>'
        "<th>任务</th><th>最近运行</th><th>结果</th>"
        "</tr></thead><tbody>"
        f"<tr><td>每日文档巡检</td><td>{finished}</td><td>{docs_status}</td></tr>"
        f"<tr><td>每日梳理（需求池）</td><td>{finished}</td><td>{pool_status}</td></tr>"
        "</tbody></table></section>"
    )


@router.get("/agent-activity", response_class=HTMLResponse)
def agent_activity(
    token: str | None = Depends(_admin_token),
    service: ProjectService = Depends(get_project_service),
) -> HTMLResponse:
    body = (
        _agent_status_section(service)
        + _agent_timeline_section(service)
        + _scheduled_jobs_section()
    )
    return HTMLResponse(_page("MAC Agent 活动", body, token))


@router.get("/projects", response_class=HTMLResponse)
def projects(
    token: str | None = Depends(_admin_token),
    service: ProjectService = Depends(get_project_service),
) -> HTMLResponse:
    rows = []
    for project in service.list_projects():
        root = service.session.exec(
            select(RootAgentSession).where(
                RootAgentSession.project_id == project.id
            )
        ).first()
        root_status = root.status if root else "not_started"
        detail_url = workflow_view.admin_href(project.id, token=token)
        workflow_url = workflow_view.admin_href(project.id, token=token, workflow=True)
        rows.append(
            "<tr>"
            f'<td><a href="{detail_url}">{html.escape(project.name or project.id)}</a></td>'
            f"<td>{html.escape(project.status)}</td>"
            f"<td>{html.escape(project.execution_status)}</td>"
            f"<td>{html.escape(root_status)}</td>"
            f'<td class="mono">{html.escape(project.workspace_path)}</td>'
            f"<td>{_time(project.updated_at)}</td>"
            f'<td><a href="{workflow_url}">协作看板</a></td>'
            "</tr>"
        )
    body = (
        '<section class="card"><h1>项目</h1><table><thead><tr>'
        "<th>项目</th><th>生命周期</th><th>执行</th><th>Codex</th><th>工作目录</th><th>更新</th><th>查看</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></section>"
    )
    return HTMLResponse(_page("MAC 项目", body, token))


@router.get("/projects/{project_id}", response_class=HTMLResponse)
def project_detail(
    project_id: str,
    token: str | None = Depends(_admin_token),
    service: ProjectService = Depends(get_project_service),
) -> HTMLResponse:
    try:
        project = service.require_project(project_id)
    except ProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="PROJECT_NOT_FOUND") from exc
    root = service.session.exec(
        select(RootAgentSession).where(
            RootAgentSession.project_id == project.id
        )
    ).first()
    events = service.get_project_events(project.id, limit=80)
    event_rows = "".join(
        "<tr>"
        f"<td>{_time(event.created_at)}</td>"
        f"<td>{html.escape(event.level)}</td>"
        f"<td>{html.escape(event.message)}</td>"
        "</tr>"
        for event in events
    )
    token_field = f'<input type="hidden" name="token" value="{html.escape(token)}">' if token else ""
    controls = ""
    if project.status != "cancelled":
        controls = (
            f'<form method="post" action="/admin/projects/{project.id}/cancel">{token_field}'
            '<button type="submit">取消项目</button></form>'
        )
    workflow_url = workflow_view.admin_href(project.id, token=token, workflow=True)
    body = f"""
<section class="card"><h1>{html.escape(project.name or project.id)}</h1>
<p><a href="{workflow_url}">打开协作看板</a></p>
<p><strong>项目：</strong><span class="mono">{html.escape(project.id)}</span></p>
<p><strong>生命周期：</strong>{html.escape(project.status)}　<strong>执行：</strong>{html.escape(project.execution_status)}</p>
<p><strong>Codex thread：</strong><span class="mono">{html.escape(root.native_thread_id if root and root.native_thread_id else '-')}</span></p>
<p><strong>当前 turn：</strong><span class="mono">{html.escape(root.active_turn_id if root and root.active_turn_id else '-')}</span></p>
<p><strong>工作目录：</strong><span class="mono">{html.escape(project.workspace_path)}</span></p>{controls}</section>
<section class="card"><h2>原生事件</h2><table><thead><tr><th>时间</th><th>级别</th><th>事件</th></tr></thead><tbody>{event_rows}</tbody></table></section>
"""
    return HTMLResponse(_page(project.name or project.id, body, token))


@router.get("/projects/{project_id}/workflow", response_class=HTMLResponse)
def project_workflow(
    project_id: str,
    round_number: int | None = Query(None, alias="round", ge=1, le=2**63 - 1),
    token: str | None = Depends(_admin_token),
    service: ProjectService = Depends(get_project_service),
) -> HTMLResponse:
    if not get_settings().admin_token:
        raise HTTPException(status_code=503, detail="ADMIN_TOKEN_REQUIRED")
    return workflow_view.workflow_response(service, project_id, round_number, token or "")


@router.get("/projects/{project_id}/profile")
def project_profile(
    project_id: str,
    _token: str | None = Depends(_admin_token),
    service: ProjectService = Depends(get_project_service),
) -> dict[str, object]:
    project = service.require_project(project_id)
    root = service.session.exec(
        select(RootAgentSession).where(
            RootAgentSession.project_id == project.id
        )
    ).first()
    timing_rows = service.session.exec(
        select(EventLog)
        .where(
            EventLog.project_id == project.id,
            EventLog.message == "Root turn performance",
        )
        .order_by(EventLog.created_at.desc())
        .limit(20)
    ).all()
    return {
        "project_id": project.id,
        "execution_status": project.execution_status,
        "native_thread_id": root.native_thread_id if root else None,
        "active_turn_id": root.active_turn_id if root else None,
        "event_count": root.event_cursor if root else 0,
        "last_error": root.last_error if root else None,
        "recent_turn_timings": [row.meta for row in timing_rows],
    }


@router.post("/projects/{project_id}/cancel")
async def cancel_project(
    project_id: str,
    token: str | None = Depends(_admin_token),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator),
) -> RedirectResponse:
    await orchestrator.cancel_project(project_id, reason="管理员取消")
    suffix = f"?token={token}" if token else ""
    return RedirectResponse(f"/admin/projects/{project_id}{suffix}", status_code=303)


@router.post("/projects/{project_id}/tick")
async def tick_project(
    project_id: str,
    token: str | None = Depends(_admin_token),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator),
) -> RedirectResponse:
    orchestrator.schedule_root_agent(project_id, "继续当前任务")
    suffix = f"?token={token}" if token else ""
    return RedirectResponse(f"/admin/projects/{project_id}{suffix}", status_code=303)
