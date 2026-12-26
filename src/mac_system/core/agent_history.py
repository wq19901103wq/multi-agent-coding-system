"""Project-scoped execution receipts. No model calls or conversation replay."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite

from sqlalchemy import and_, case, func, literal, text, union_all
from sqlmodel import Session, select

from mac_system.agents.adapters import worker_display
from mac_system.agents.root_runtime import AgentEvent, EventKind
from mac_system.models import AgentSession, AgentTurnRecord, EventLog, ProjectHistoryRound
from mac_system.utils.redaction import redact_text
from mac_system.utils.usage import canonical_usage


def _brief(value, limit=500):
    text = " ".join(redact_text(str(value or "")).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


@dataclass
class NativeReceipts:
    """Only keep task labels, the first public progress note and the final answer."""

    names: dict[str, str] = field(default_factory=dict)
    assignments: dict[str, str] = field(default_factory=dict)
    turns: dict[tuple[str, str], AgentTurnRecord] = field(default_factory=dict)

    def record(self, session: Session, project_id: str, root_thread: str,
               event: AgentEvent, baselines: dict[str, dict[str, int]], *, provider: str) -> None:
        thread, turn = event.thread_id, event.turn_id
        item = event.payload.get("item")
        if event.kind == EventKind.ACTIVITY_FINISHED and isinstance(item, dict):
            if item.get("type") == "subAgentActivity" and item.get("kind") == "started" and item.get("agentThreadId"):
                self.names[item.get("agentThreadId")] = _brief(item.get("agentPath"), 100)
            if item.get("type") == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
                for child in item.get("receiverThreadIds") or []:
                    self.assignments[child] = _brief(item.get("prompt"))
        if not thread or thread == root_thread or not turn:
            return
        key = thread, turn
        if event.kind == EventKind.TURN_STARTED:
            self.turns.setdefault(key, AgentTurnRecord(
                project_id=project_id, thread_id=thread, turn_id=turn, provider=provider,
                started_at=datetime.utcnow(), status="running",
            ))
            return
        row = self.turns.get(key)
        if row is None:
            return
        if event.kind == EventKind.ACTIVITY_FINISHED and isinstance(item, dict) and item.get("type") == "agentMessage":
            if item.get("phase") == "final_answer":
                row.outcome = _brief(item.get("text"), 1000)
            elif item.get("phase") == "commentary" and not row.objective and item.get("text"):
                row.objective = "首条进度 · " + _brief(item["text"])
        elif event.kind == EventKind.USAGE:
            usage = event.payload.get("tokenUsage") or {}
            row.thread_tokens = canonical_usage(usage.get("total")).get("totalTokens")
        elif event.kind == EventKind.TURN_FINISHED:
            self.turns.pop(key)
            row.status = (event.payload.get("turn") or {}).get("status") or "unknown"
            row.finished_at = datetime.utcnow()
            row.name = self.names.get(thread) or ""
            row.objective = self.assignments.pop(thread, "") or row.objective
            if session.get(AgentTurnRecord, (project_id, thread, turn)):
                return
            if row.thread_tokens is not None:
                previous = session.exec(
                    select(AgentTurnRecord)
                    .where(AgentTurnRecord.project_id == project_id, AgentTurnRecord.thread_id == thread,
                           AgentTurnRecord.provider == provider)
                    .order_by(AgentTurnRecord.finished_at.desc()).limit(1)
                ).first()
                baseline = canonical_usage(baselines.get(thread)).get("totalTokens", 0)
                if previous and previous.thread_tokens is not None:
                    baseline = max(previous.thread_tokens, baseline)
                # A gap with no counter cannot be attributed to this turn.
                if (not previous or previous.thread_tokens is not None) and row.thread_tokens >= baseline:
                    row.tokens = row.thread_tokens - baseline
            session.add(row)
            session.commit()


_PAGE_SIZE = 5
_LABELS = {
    "completed": "执行完成", "failed": "执行失败", "interrupted": "已中断",
    "pending": "待回执", "running": "执行中", "conflict": "冲突，成果未采纳",
    "checking": "待冲突检查", "needs_validation": "待应用和验证",
    "applied": "已确认应用，仍需验证", "unconfirmed": "应用情况待核对",
    "applied_changed": "曾确认已应用，现状待核对",
    "undone": "补丁已撤销",
    "no_changes": "未交回改动", "empty_only": "仅新增空文件", "write_blocked": "写入失败，未交付",
    "check_interrupted": "检查中断，应用情况待核对", "missing_report": "缺少报告",
    "delivery_failed": "报告投递失败", "delivery_pending": "报告待投递",
    "cancelled": "已取消",
}


def _safe(text, limit=100):
    return _brief(text, limit).translate(str.maketrans("<>[]`*@", "＜＞［］｀＊＠"))


def _receipts(project_id, *, sqlite):
    # Sort/page over identifiers and measurements only, never the reports or tool logs.
    a, t, h = AgentSession, AgentTurnRecord, ProjectHistoryRound
    integration = a.result["integration"].as_string()
    # Legacy source drift alone cannot establish rejection. Do not rewrite history.
    uncertain = and_(integration == "conflict", a.result["conflict_reason"].as_string() == "source_changed",
                     a.result["patch_target"].as_string().is_(None), a.result["patch"].as_string().is_not(None))
    external = select(
        literal("派工").label("kind"), a.id.label("key"), literal("").label("thread"),
        a.provider, a.status, a.created_at.label("start"), a.updated_at.label("end"),
        a.result["cost"].label("cost"), case((uncertain, "unconfirmed"), else_=integration).label("integration"),
        a.result["interrupted"].as_boolean().label("interrupted"), literal(None).label("tokens"),
        (a.latest_message == "已取消").label("cancelled"), a.result["model"].as_string().label("model"),
    ).where(a.project_id == project_id)
    native = select(
        literal("原生子任务"), t.turn_id, t.thread_id, t.provider, t.status, t.started_at,
        t.finished_at, literal(None), literal(None), literal(None), t.tokens, literal(False), literal(None),
    ).where(t.project_id == project_id, t.thread_id != "")
    root = select().select_from(h).outerjoin(t, and_(
        t.project_id == h.project_id, t.thread_id == "", t.turn_id == h.id,
    )).where(h.project_id == project_id)
    tokens = t.tokens
    if sqlite:
        # Pre-existing round profiles. Match the expression index on SQLite
        # exactly, and only attribute unambiguous turn ids within this project.
        turn_id = func.json_extract(EventLog.meta, "$.turn_id")
        profiles = select(
            turn_id.label("turn_id"),
            func.max(func.json_extract(EventLog.meta, "$.token_usage.totalTokens")).label("tokens"),
        ).where(
            text("json_extract(meta, '$.profile_type') = 'root_turn_timing' AND json_extract(meta, '$.kind') IS NULL"),
            EventLog.project_id == project_id, turn_id.is_not(None),
        ).group_by(turn_id).having(func.count() == 1).subquery()
        root = root.outerjoin(profiles, profiles.c.turn_id == h.native_turn_id)
        tokens = func.coalesce(t.tokens, profiles.c.tokens)
    root = root.add_columns(
        literal("会话"), h.id, literal(""), t.provider, h.report_status, h.started_at,
        h.completed_at, literal(None), literal(None), literal(None), tokens, literal(False), literal(None),
    )
    return union_all(external, native, root).subquery()


def _metrics(r):
    status = r.status
    if r.integration:
        status = {"pending": "checking", "interrupted": "check_interrupted"}.get(r.integration, r.integration)
    elif r.interrupted:
        status = "interrupted"
    elif status == "failed" and r.cancelled:
        status = "cancelled"
    cost = r.cost if isinstance(r.cost, dict) else {}
    usd = cost.get("estimated_cost_usd")
    if type(usd) not in (float, int) or not isfinite(usd) or usd < 0:
        usd = None
    seconds = (r.end - r.start).total_seconds() if r.end and r.start and status not in (
        "running", "pending", "checking"
    ) else None
    tokens = r.tokens if r.tokens is not None else canonical_usage(cost).get("totalTokens")
    return status, seconds, tokens, usd


def _details(session, project_id, r):
    if r.kind == "会话":
        row = session.get(ProjectHistoryRound, r.key)
        instructions = [i.get("text") for i in row.user_instructions or [] if isinstance(i, dict)]
        return f"第 {row.sequence} 轮", " / ".join(filter(None, instructions)), row.report_content or row.report_title
    if r.kind == "原生子任务":
        row = session.get(AgentTurnRecord, (project_id, r.thread, r.key))
        return f"{row.name or '子任务'} · {r.thread[-8:]}", row.objective, row.outcome
    row = session.get(AgentSession, r.key)
    result = row.result or {}
    # An external provider error can contain raw CLI logs. Only use public
    # integration notices, task answers or the host's own interruption notice.
    outcome = None
    if r.integration == "unconfirmed" and "patch_target" not in result:
        outcome = "文件已变化，旧记录缺少应用凭据"
    elif r.integration in ("conflict", "unconfirmed", "applied_changed", "undone",
                           "no_changes", "empty_only", "write_blocked"):
        outcome = row.latest_message
    elif r.integration == "interrupted":
        outcome = "冲突检查中断，请重新核对补丁"
    elif r.interrupted:
        outcome = "任务已中断"
    elif r.status == "completed" and not result.get("error"):
        outcome = result.get("message") or row.latest_message
    return row.task_name, row.objective, outcome


def _executor(r):
    name = _safe(worker_display(r.provider) or "助手未记录", 32)
    return " · ".join([name, *([_safe(r.model)] if r.model else []), r.kind])


def _amount(value):
    return f"${value:.6f}" if value is not None else "金额未报"


def render_agent_history(session: Session, project_id: str, *, page: int = 1, stats: bool = False) -> str:
    records = _receipts(project_id, sqlite=session.get_bind().dialect.name == "sqlite")
    query = select(*records.c)
    if stats:
        groups = defaultdict(Counter)
        for r in session.exec(query):
            counts = groups[_executor(r)]
            counts["n"] += 1
            status, seconds, tokens, usd = _metrics(r)
            counts[_LABELS.get(status, "未确认")] += 1
            for key, value in (("seconds", seconds), ("tokens", tokens), ("usd", usd)):
                if value is not None:
                    counts[key] += value
                    counts[key + "_known"] += 1
        lines = []
        for name, c in sorted(groups.items()):
            statuses = "，".join(f"{k} {c[k]}" for k in (*_LABELS.values(), "未确认") if c[k])
            elapsed = f"耗时合计 {c['seconds']:.1f} 秒（{c['seconds_known']} 项）" if c["seconds_known"] else "耗时未报"
            tokens = f"{c['tokens']:,} Token（{c['tokens_known']} 项）" if c["tokens_known"] else "Token 未报"
            amount = "估算 " + _amount(c["usd"]) if c["usd_known"] else "金额未报"
            lines.append(
                f"**{name}** · {c['n']} 项\n{statuses}\n"
                f"{elapsed} · {tokens}\n{amount}（{c['usd_known']}/{c['n']} 项）"
            )
        if not lines:
            return "本项目暂无任务记录。"
        return "\n\n".join(lines) + "\n\n按执行回执统计。执行完成不代表已采纳或质量达标。并行耗时分别计入。"

    rows = session.exec(query.order_by(
        records.c.start.desc(), records.c.kind, records.c.thread, records.c.key
    ).offset((page - 1) * _PAGE_SIZE).limit(_PAGE_SIZE + 1)).all()
    if not rows:
        return "本项目暂无任务记录。" if page == 1 else "本页没有记录。发送 `/agents history` 回到第一页。"
    lines = [f"第 {page} 页 · 按开始时间倒序 · 本机时间"]
    for r in rows[:_PAGE_SIZE]:
        name, objective, outcome = _details(session, project_id, r)
        status, seconds, tokens, usd = _metrics(r)
        start = r.start.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        elapsed = f"{seconds:.1f} 秒" if seconds is not None else "耗时待确认"
        usage = f"{tokens:,} Token" if tokens is not None else "Token 未报"
        lines.append(
            f"**{_executor(r)}** · {_safe(name, 65)} · {_LABELS.get(status, '未确认')}\n"
            f"{start} · {elapsed} · {usage} · {_amount(usd)}\n"
            f"任务 · {_safe(objective, 125) or '未记录'}\n结果 · {_safe(outcome, 175) or '暂无公开摘要'}"
        )
    if len(rows) > _PAGE_SIZE:
        lines.append(f"下一页 `/agents history {page + 1}`")
    lines.append("金额为已报估算。执行完成不代表已采纳。")
    return "\n\n".join(lines)
