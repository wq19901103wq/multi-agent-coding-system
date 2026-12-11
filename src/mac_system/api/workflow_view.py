"""Server-rendered view of native collaboration and project notes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
from sqlmodel import select

from mac_system.core.project_service import ProjectNotFoundError, ProjectService
from mac_system.core.project_workflow import (
    AgentLane, Delivery, parallel_seconds, read_delivery, read_owner_review, read_project_notes, read_round_workflow,
)
from mac_system.core.workflow_links import mobile_workflow_path
from mac_system.models import Project, ProjectHistoryRound, RootAgentSession


NOTES_DIR = Path(".mac/documentation-audit")
SHANGHAI = ZoneInfo("Asia/Shanghai")
STATUS_LABELS = {
    "completed": "已完成", "failed": "失败", "interrupted": "已中断", "cancelled": "已取消",
    "pending": "待处理", "running": "处理中", "skipped": "已跳过", "unreported": "无结果卡",
    "inProgress": "进行中", "blocked": "已阻塞", "error": "出错", "no_report": "无结果卡",
}


def workflow_response(
    service: ProjectService, project_id: str, round_number: int | None, credential: str, *, mobile: bool = False,
) -> HTMLResponse:
    try:
        project = service.require_project(project_id)
    except ProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="PROJECT_NOT_FOUND") from exc

    history = select(ProjectHistoryRound).where(ProjectHistoryRound.project_id == project.id)
    if round_number is not None:
        selected = service.session.exec(history.where(ProjectHistoryRound.sequence == round_number)).first()
    else:
        selected = service.session.exec(history.order_by(ProjectHistoryRound.sequence.desc()).limit(1)).first()
    if selected is None and round_number is not None:
        raise HTTPException(status_code=404, detail="ROUND_NOT_FOUND")

    older = newer = None
    active = False
    lanes = []
    delivery = review = None
    if selected is not None:
        older = service.session.exec(
            history.where(ProjectHistoryRound.sequence < selected.sequence)
            .order_by(ProjectHistoryRound.sequence.desc()).limit(1)
        ).first()
        newer = service.session.exec(
            history.where(ProjectHistoryRound.sequence > selected.sequence)
            .order_by(ProjectHistoryRound.sequence).limit(1)
        ).first()
        root = service.session.exec(
            select(RootAgentSession).where(RootAgentSession.project_id == project.id)
        ).first()
        active = bool(
            root and root.active_history_round_id == selected.id and selected.completed_at is None
            and (root.status == "running" or (root.active_turn_id and root.active_turn_id == selected.native_turn_id))
        )
        lanes = read_round_workflow(service.session, selected, newer)
        delivery = read_delivery(service.session, selected)
        review = read_owner_review(service.session, selected)

    page = render(
        project, credential, selected, older.sequence if older else None, newer.sequence if newer else None,
        active, lanes, delivery, review, read_project_notes(NOTES_DIR, project.id),
        pinned_round=round_number is not None, mobile=mobile,
    )
    return HTMLResponse(page, headers=workflow_headers(mobile=mobile))


def workflow_headers(*, mobile: bool, script_hash: str | None = None) -> dict[str, str]:
    policy = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    if script_hash:
        policy += f"; script-src 'sha256-{script_hash}'"
    headers = {
        "Cache-Control": "private, no-store" if mobile else "no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": policy,
    }
    if mobile:
        headers["Cross-Origin-Opener-Policy"] = "same-origin"
    return headers


def admin_href(
    project_id: str | None = None, *, token: str | None = None,
    workflow: bool = False, round_number: int | None = None,
) -> str:
    path = "/admin/projects"
    if project_id is not None:
        path += f"/{quote(project_id, safe='')}"
    if workflow:
        path += "/workflow"
    query: dict[str, str | int] = {}
    if token:
        query["token"] = token
    if round_number is not None:
        query["round"] = round_number
    return escape(path + (f"?{urlencode(query)}" if query else ""))


def _time(value: datetime | None, pattern: str = "%m-%d %H:%M:%S") -> str:
    if value is None:
        return "无时间记录"
    return value.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).strftime(pattern)


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    minutes, remainder = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    prefix = f"{hours} 小时 " if hours else ""
    return f"{prefix}{minutes} 分 {remainder:02d} 秒"


def _status(status: str) -> str:
    return escape(STATUS_LABELS.get(status, status) or "无状态记录")


def _timeline(lanes: list[AgentLane]) -> str:
    points = [
        moment for lane in lanes for moment in [
            lane.observed_at,
            *(boundary for span in lane.turns for boundary in (span.started_at, span.finished_at)),
        ] if moment is not None
    ]
    if not points:
        return '<p class="empty">这一轮还没有可用于绘制时间线的原生事件。</p>'
    origin = min(points)
    total = max((max(points) - origin).total_seconds(), 1)

    def offset(moment: datetime) -> float:
        return 100 * (moment - origin).total_seconds() / total

    ticks = "".join(
        f'<span style="--at:{fraction * 100}%">{_time(origin + timedelta(seconds=fraction * total), "%H:%M:%S")}</span>'
        for fraction in (0, .25, .5, .75, 1)
    )
    rows = []
    for index, lane in enumerate(lanes):
        marks = []
        intervals = []
        for span in sorted(lane.turns, key=lambda item: item.started_at or item.finished_at or origin):
            start, end = span.started_at, span.finished_at
            if start is not None and end is not None and end >= start:
                elapsed = (end - start).total_seconds()
                description = f"{_time(start, '%H:%M:%S')} – {_time(end, '%H:%M:%S')} · {_duration(elapsed)} · {_status(span.status)}"
                marks.append(f'<span class="bar" title="{description}" style="--at:{offset(start):.4f}%;--width:{100 * elapsed / total:.4f}%"></span>')
                intervals.append(description)
            elif start is not None or end is not None:
                moment = start if start is not None else end
                description = f"只记录{'开始' if start is not None else '结束'} · {_time(moment, '%H:%M:%S')}"
                marks.append(f'<span class="dot" title="{description}" style="--at:{offset(moment):.4f}%"></span>')
                intervals.append(description)
        if not marks and lane.observed_at is not None:
            marks.append(f'<span class="dot" style="--at:{offset(lane.observed_at):.4f}%"></span>')
            intervals.append(f"已观察到协作关系 · {_time(lane.observed_at, '%H:%M:%S')} · 无对应执行区间")
        if not intervals:
            intervals.append("缺少原生开始与结束事件")
        parent = f"由 {escape(lane.parent)} 发起" if lane.parent else "主会话"
        role = "lead" if index == 0 else "agent"
        rows.append(
            f'<div class="lane {role}"><div class="lane-name"><strong>{escape(lane.name)}</strong>'
            f'<small>{parent}</small></div><div class="track" aria-hidden="true">{"".join(marks)}</div>'
            f'<ul class="intervals"><li>{"</li><li>".join(intervals)}</li></ul></div>'
        )
    return (
        f'<div class="chart-scroll" aria-label="执行时间线">'
        f'<div class="timeline"><div class="axis"><span>北京时间</span><div class="ticks" aria-hidden="true">{ticks}</div></div>'
        f'{"".join(rows)}</div></div>'
        '<p class="legend"><span class="dot-key"></span>圆点表示只观察到单个时间点。并行时间按不同子 Agent 完整区间的重合计算。</p>'
    )


def _notes(snapshot: tuple[dict, datetime] | None) -> str:
    if snapshot is None:
        return '<p class="empty">这个项目暂无可读取的文档快照。项目绑定的每日任务写入后，刷新即可查看。</p>'
    notes, updated = snapshot
    groups = []
    for key, heading in (
        ("requirements", "用户要求"), ("decisions", "已定决定"),
        ("lessons", "经验与教训"), ("pending", "待处理"),
    ):
        items = []
        entries = notes.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("text"), str) or not entry["text"].strip():
                    continue
                refs = entry.get("refs")
                refs = [ref for ref in refs if isinstance(ref, str) and ref.strip()] if isinstance(refs, list) else []
                sources = ""
                if refs:
                    source_items = "".join(f"<li>{escape(ref)}</li>" for ref in refs)
                    sources = f"<details><summary>查看来源（{len(refs)}）</summary><ul>{source_items}</ul></details>"
                items.append(f"<li>{escape(entry['text'])}{sources}</li>")
        content = f'<ul class="notes-list">{"".join(items)}</ul>' if items else '<p class="muted">暂无条目</p>'
        groups.append(f'<section class="notes-group"><h3>{heading}</h3>{content}</section>')
    return (
        f'<p class="muted section-caption">每日文档任务 · 更新于 {_time(updated, "%Y-%m-%d %H:%M:%S")}（北京时间）</p>'
        f'<div class="notes-grid">{"".join(groups)}</div>'
    )


def render(
    project: Project, credential: str, selected: ProjectHistoryRound | None, older: int | None,
    newer: int | None, active: bool, lanes: list[AgentLane], delivery: Delivery | None,
    review: tuple[str, datetime] | None, notes: tuple[dict, datetime] | None, *, pinned_round: bool,
    mobile: bool = False,
) -> str:
    name = escape(project.name or project.id)
    sequence = selected.sequence if selected else None
    path = escape(mobile_workflow_path(project.id)) if mobile else admin_href(project.id, workflow=True)
    method = "post" if mobile else "get"
    credential_name = "ticket" if mobile else "token"
    field = f'<input type="hidden" name="{credential_name}" value="{escape(credential)}">'

    def navigate(label: str, round_number: int | None = None, *, css: str = "button") -> str:
        if mobile:
            round_field = f'<input type="hidden" name="round" value="{round_number}">' if round_number else ""
            return (
                f'<form method="post" action="{path}">{field}{round_field}'
                f'<button type="submit" class="{css}">{label}</button></form>'
            )
        url = admin_href(project.id, token=credential, workflow=True, round_number=round_number)
        return f'<a class="{css}" href="{url}">{label}</a>'

    previous_link = navigate("← 上一轮", older) if older else ""
    next_link = navigate("下一轮 →", newer) if newer else ""
    latest_link = navigate("最新轮次")
    refresh = navigate("刷新数据", sequence if pinned_round else None, css="button secondary")
    permalink = ""
    top = '<span class="wordmark">MAC<span> / 协作看板</span></span>'
    if not mobile:
        top = (
            f'<a class="wordmark" href="{admin_href(token=credential)}">MAC<span> / 项目</span></a>'
            f'<a href="{admin_href(project.id, token=credential)}">项目详情</a>'
        )
        if selected:
            url = admin_href(project.id, token=credential, workflow=True, round_number=sequence)
            permalink = f'<a href="{url}">本轮链接</a>'

    current = f"R{sequence}" if sequence else "暂无轮次"
    phase = "当前轮次" if active else "历史轮次"
    title = escape(selected.report_title or phase) if selected else "首轮执行后将显示协作记录"
    round_meta = (
        f'{_time(selected.started_at)} · {"进行中" if active else _status(selected.report_status)}'
        if selected else ""
    )
    children = lanes[1:]
    has_observed_span = any(
        span.started_at and span.finished_at and span.started_at < span.finished_at
        for child in children for span in child.turns
    )
    elapsed = _duration(parallel_seconds(children)) if has_observed_span else "—"
    if delivery and delivery.recorded:
        receipt = f"已回执 {delivery.acknowledged} / {delivery.recorded} 张"
        if delivery.last_acknowledged_at:
            receipt += f" · {_time(delivery.last_acknowledged_at)}"
    else:
        receipt = "无结果卡投递记录"
    owner = f"{_status(review[0])} · {_time(review[1])}" if review else "无结果审阅记录"
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>{name} · MAC 协作看板</title><style>{CSS}</style></head>
<body><header class="top"><div class="shell top-inner">{top}</div></header>
<main class="shell"><header class="hero"><div><h1>{name}</h1><p>协作看板</p></div>
{refresh}</header>
<nav class="section-nav" aria-label="页面目录"><a href="#collaboration">协作时间线</a><a href="#delivery">交付与审阅</a><a href="#notes">项目沉淀</a></nav>
<section class="panel" id="collaboration"><div class="panel-head"><div><h2>协作时间线</h2><p>{round_meta}</p></div>
<div class="actions">{previous_link}{next_link}{latest_link}
<form method="{method}" action="{path}">{field}
<label for="round">轮次</label><input id="round" name="round" type="number" min="1" inputmode="numeric" required value="{sequence or ''}">
<button type="submit" class="button">跳转</button></form></div></div>
<div class="round"><span class="round-id">{current}</span><h3>{title}</h3>{permalink}</div>
<dl class="metrics"><div><dt>有协作记录的子 Agent</dt><dd>{len(children) if lanes else '—'}</dd></div>
<div><dt>观察到的并行时间</dt><dd>{elapsed}</dd></div></dl>
{_timeline(lanes)}</section>
<section class="panel" id="delivery"><h2>交付与审阅</h2><dl class="delivery">
<div><dt>飞书结果卡</dt><dd>{receipt}</dd><dd class="muted">回执来自飞书发送接口。</dd></div>
<div><dt>Project Owner</dt><dd>{owner}</dd><dd class="muted">项目结果审阅。</dd></div></dl></section>
<section class="panel" id="notes"><h2>项目沉淀</h2>{_notes(notes)}</section></main></body></html>'''


CSS = """
:root{color-scheme:light;--bg:#f4f7fb;--ink:#142239;--muted:#4e5c72;--line:#dae3ed;--brand:#144eb6;--teal:#087263}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
a{color:var(--brand);text-underline-offset:3px}a:focus-visible,button:focus-visible,input:focus-visible,[tabindex]:focus-visible{outline:2px solid var(--brand);outline-offset:3px}
.shell{width:min(1180px,calc(100% - 48px));margin:auto}.top{background:#122641;color:#fff}.top-inner{min-height:62px;display:flex;align-items:center;justify-content:space-between}.top a{color:#fff;text-decoration:none}.wordmark{font-weight:750;font-size:17px}.wordmark span{font-weight:500;color:#d1def2}
.hero{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;padding:36px 0 24px}.hero p,.panel-head p{margin:4px 0 0;color:var(--muted)}h1,h2,h3{margin:0;line-height:1.3;overflow-wrap:anywhere}h1{font-size:clamp(28px,4vw,42px);letter-spacing:-.025em}h2{font-size:22px}h3{font-size:16px}
.section-nav{display:flex;flex-wrap:wrap;gap:9px 26px;margin-bottom:16px}.section-nav a{font-weight:650}.panel{background:#fff;border:1px solid var(--line);border-radius:16px;margin-bottom:18px;padding:24px;scroll-margin-top:12px}.panel-head,.round{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.actions,.actions form{display:flex;flex-wrap:wrap;align-items:center;gap:7px}.actions form{margin:0}.actions label{margin-left:4px;color:var(--muted)}
.button,input{min-height:36px;border:1px solid #becbdc;border-radius:7px;background:#fff;color:var(--ink);font:inherit;padding:5px 10px}.button{text-decoration:none;display:inline-flex;align-items:center;cursor:pointer}.button:hover{background:#eff5ff;border-color:#859fc4}.secondary{color:var(--brand)}input[type=number]{width:82px}
.round{justify-content:flex-start;margin-top:18px;padding:12px;background:#f2f6fd;border-radius:8px}.round a{margin-left:auto}.round-id{color:var(--brand);font-weight:750}.metrics,.delivery{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:16px 0}.metrics>div,.delivery>div,.notes-group{border:1px solid var(--line);padding:12px 15px;border-radius:10px;min-width:0}.metrics dt,.delivery dt{color:var(--muted)}dd{margin:2px 0 0}.metrics dd{font-size:24px;font-weight:750;font-variant-numeric:tabular-nums}.delivery dd{overflow-wrap:anywhere}
.chart-scroll{overflow-x:auto;padding:4px 0}.timeline{min-width:560px}.axis,.lane{display:grid;grid-template-columns:minmax(160px,22%) 1fr;gap:4px 16px;padding:8px 12px;align-items:center}.axis{color:var(--muted);font-size:12px;font-variant-numeric:tabular-nums}.ticks{position:relative;min-height:19px}.ticks span{position:absolute;left:var(--at);transform:translateX(-50%);white-space:nowrap}.ticks span:first-child{transform:none}.ticks span:last-child{transform:translateX(-100%)}
.lane{border-top:1px solid var(--line);--bar:var(--teal)}.lane.lead{--bar:var(--brand)}.lane-name{overflow-wrap:anywhere}.lane-name small{display:block;color:var(--muted)}.track{position:relative;height:24px;border:1px solid var(--line);border-radius:5px;background:repeating-linear-gradient(90deg,#f0f5fb 0,#f0f5fb calc(25% - 1px),#dae3ed calc(25% - 1px),#dae3ed 25%)}.bar,.dot{position:absolute;left:var(--at);background:var(--bar)}.bar{top:5px;height:12px;width:var(--width);min-width:2px;border-radius:3px}.dot{top:8px;width:7px;height:7px;border-radius:50%;transform:translateX(-50%)}.intervals{grid-column:2;margin:0;padding:0;list-style:none;color:var(--muted);font-size:13px;font-variant-numeric:tabular-nums}.legend{margin:10px 0 0;color:var(--muted);font-size:13px}.dot-key{display:inline-block;width:7px;height:7px;background:var(--teal);border-radius:50%;margin-right:6px;vertical-align:2px}
.delivery{margin-bottom:0}.muted{color:var(--muted);font-size:13px}.section-caption{margin:6px 0 14px}.notes-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.notes-list{margin:8px 0 0;padding-left:20px}.notes-list>li{margin-top:8px;white-space:pre-wrap;overflow-wrap:anywhere}.notes-list details{margin-top:3px;color:var(--muted);font-size:13px}.notes-list summary{cursor:pointer;color:var(--brand)}.notes-list details ul{padding-left:17px}.empty{margin:14px 0 0;padding:14px;background:#f4f7fb;border-radius:8px;color:var(--muted)}
@media(max-width:680px){
  .shell{width:calc(100% - 24px)}.top-inner{min-height:48px}.hero{padding:24px 0 16px;flex-wrap:wrap}.panel{padding:15px}
  .notes-grid,.delivery{grid-template-columns:1fr}.actions,.actions form{gap:5px}.round a{margin-left:0}
  .button,input,.section-nav a{min-height:44px}.section-nav a{display:inline-flex;align-items:center}
  input[type=number]{font-size:16px}.panel-head,.actions{min-width:0}
  .timeline{min-width:0}.axis,.lane{grid-template-columns:minmax(0,1fr);gap:4px;padding:8px 4px}
  .ticks span:nth-child(even){display:none}.intervals{grid-column:1;overflow-wrap:anywhere}
  .metrics>div{padding:9px;overflow-wrap:anywhere}.metrics dd{font-size:20px}
}
"""
