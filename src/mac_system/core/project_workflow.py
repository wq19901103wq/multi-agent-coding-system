"""Read-only projection of the collaboration records MAC already stores."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, literal_column, or_
from sqlmodel import Session, select

from mac_system.models import EventLog, NotificationOutbox, ProjectHistoryRound, ProjectOwnerReview


@dataclass
class TurnSpan:
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status: str = ""


@dataclass
class AgentLane:
    name: str
    parent: str = ""
    turns: list[TurnSpan] = field(default_factory=list)
    observed_at: datetime | None = None


@dataclass
class Assignment:
    observed_at: datetime
    start_after: datetime | None = None
    name: str = ""


@dataclass
class Delivery:
    recorded: int
    acknowledged: int
    last_acknowledged_at: datetime | None


def read_round_workflow(
    session: Session, round_: ProjectHistoryRound, next_round: ProjectHistoryRound | None
) -> list[AgentLane]:
    if not round_.native_thread_id or not round_.native_turn_id:
        return []

    # Use the native event index and read only the two public collaboration
    # item types and turn boundaries. Other item bodies (commands, messages,
    # and reasoning) have no place in the dashboard.
    kind = func.json_extract(EventLog.meta, literal_column("'$.kind'"))
    item_type = func.json_extract(EventLog.meta, literal_column("'$.payload.item.type'"))
    query = select(EventLog).where(
        EventLog.project_id == round_.project_id,
        func.json_extract(EventLog.meta, literal_column("'$.profile_type'")) == "root_agent_event",
        kind.in_(("turn/started", "turn/completed", "item/started", "item/completed")),
        or_(kind.in_(("turn/started", "turn/completed")),
            item_type.in_(("subAgentActivity", "collabAgentToolCall"))),
        EventLog.created_at >= round_.started_at,
    )
    if round_.completed_at is not None:
        query = query.where(EventLog.created_at <= round_.completed_at)
    if next_round is not None:
        query = query.where(EventLog.created_at < next_round.started_at)
    rows = session.exec(query.order_by(EventLog.id)).all()
    return _project_lanes(rows, (round_.native_thread_id, round_.native_turn_id))


def _project_lanes(events: list[EventLog], root_key: tuple[str, str]) -> list[AgentLane]:
    turns: dict[tuple[str, str], TurnSpan] = {}
    assignments: dict[tuple[str, str], dict[str, Assignment]] = defaultdict(dict)
    call_starts: dict[tuple[str, str, str], datetime] = {}
    for event in events:
        meta = event.meta
        payload = meta.get("payload") or {}
        turn = payload.get("turn") or {}
        thread_id = meta.get("thread_id") or payload.get("threadId")
        turn_id = meta.get("turn_id") or payload.get("turnId") or turn.get("id")
        if not thread_id or not turn_id:
            continue
        key = (thread_id, turn_id)
        kind = meta["kind"]
        if kind == "turn/started":
            span = turns.setdefault(key, TurnSpan())
            if span.started_at is None:
                span.started_at = event.created_at
        elif kind == "turn/completed":
            span = turns.setdefault(key, TurnSpan())
            if span.finished_at is None:
                span.finished_at = event.created_at
                span.status = turn.get("status") or ""
        else:
            item = payload.get("item") or {}
            activity = item.get("kind")
            name = ""
            if item.get("type") == "subAgentActivity" and activity in {
                "started", "completed", "interrupted"
            }:
                receivers = [item.get("agentThreadId")]
                name = str(item.get("agentPath") or "").removeprefix("/root/")
                start_after = event.created_at if activity == "started" else None
            elif (
                item.get("type") == "collabAgentToolCall"
                and item.get("tool") in {"spawnAgent", "sendInput", "resumeAgent"}
                and item.get("senderThreadId") in {None, thread_id}
            ):
                receivers = item.get("receiverThreadIds") or []
                call_id = item.get("id")
                start_after = (
                    call_starts.setdefault((*key, call_id), event.created_at)
                    if call_id else event.created_at
                )
            else:
                continue
            for receiver in receivers:
                if not receiver or receiver in {thread_id, root_key[0]}:
                    continue
                edge = assignments[key].setdefault(receiver, Assignment(event.created_at))
                if edge.start_after is None:
                    edge.start_after = start_after
                if name:
                    edge.name = name

    if root_key not in turns and root_key not in assignments:
        return []
    by_thread: dict[str, list[tuple[tuple[str, str], TurnSpan]]] = defaultdict(list)
    for key, span in turns.items():
        by_thread[key[0]].append((key, span))

    lead = AgentLane("Project Lead", turns=[turns[root_key]] if root_key in turns else [])
    lanes = {root_key[0]: lead}
    queue = [(root_key, lead)]
    seen_turns = {root_key}
    for key, parent in queue:
        parent_end = turns[key].finished_at if key in turns else None
        for thread_id, edge in assignments[key].items():
            lane = lanes.get(thread_id)
            if lane is None:
                lane = lanes[thread_id] = AgentLane(
                    edge.name or f"Agent · {thread_id[-8:]}", parent.name, observed_at=edge.observed_at
                )
            if edge.start_after is None:
                continue
            for turn_key, span in by_thread[thread_id]:
                if (
                    turn_key not in seen_turns and span.started_at is not None
                    and span.started_at >= edge.start_after
                    and (parent_end is None or span.started_at <= parent_end)
                ):
                    seen_turns.add(turn_key)
                    lane.turns.append(span)
                    queue.append((turn_key, lane))
    return list(lanes.values())


def parallel_seconds(children: list[AgentLane]) -> float:
    """Measure wall-clock overlap of recorded turn intervals from distinct children."""
    boundaries = []
    for lane_index, lane in enumerate(children):
        for span in lane.turns:
            if span.started_at and span.finished_at and span.started_at < span.finished_at:
                boundaries.extend(((span.started_at, lane_index, 1), (span.finished_at, lane_index, -1)))
    active: dict[int, int] = defaultdict(int)
    previous = None
    seconds = 0.0
    for moment, lane_index, change in sorted(boundaries):
        if previous is not None and len(active) >= 2:
            seconds += (moment - previous).total_seconds()
        active[lane_index] += change
        if not active[lane_index]:
            del active[lane_index]
        previous = moment
    return seconds


def read_delivery(session: Session, round_: ProjectHistoryRound) -> Delivery:
    if not round_.native_turn_id:
        return Delivery(0, 0, None)
    prefix = f"root-result:{round_.native_turn_id}"
    rows = session.exec(
        select(NotificationOutbox.status, NotificationOutbox.provider_message_id, NotificationOutbox.updated_at)
        .where(
            NotificationOutbox.project_id == round_.project_id,
            NotificationOutbox.channel == "feishu",
            NotificationOutbox.intent_type == "report",
            or_(NotificationOutbox.dedupe_key == prefix,
                NotificationOutbox.dedupe_key.startswith(f"{prefix}:", autoescape=True)),
        )
    ).all()
    acknowledgments = [updated for status, message_id, updated in rows if status == "sent" and message_id]
    return Delivery(len(rows), len(acknowledgments), max(acknowledgments, default=None))


def read_owner_review(session: Session, round_: ProjectHistoryRound) -> tuple[str, datetime] | None:
    if not round_.native_turn_id:
        return None
    return session.exec(
        select(ProjectOwnerReview.status, ProjectOwnerReview.updated_at)
        .where(
            ProjectOwnerReview.project_id == round_.project_id,
            ProjectOwnerReview.native_turn_id == round_.native_turn_id,
            ProjectOwnerReview.request_item_id == f"report:{round_.native_turn_id}",
        )
        .order_by(ProjectOwnerReview.created_at.desc(), ProjectOwnerReview.id.desc())
        .limit(1)
    ).first()


def read_project_notes(directory: Path, project_id: str) -> tuple[dict, datetime] | None:
    """Read the daily job's structured notes atomically, using its project binding."""
    binding_path = directory / "project.json"
    state_path = directory / "project-notes-state.json"
    try:
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        if not isinstance(binding, dict) or binding.get("project_id") != project_id:
            return None
        with state_path.open(encoding="utf-8") as source:
            state = json.load(source)
            modified = datetime.utcfromtimestamp(os.fstat(source.fileno()).st_mtime)
    except (OSError, ValueError):
        return None
    if isinstance(state, dict) and state.get("project_id") == project_id:
        notes = state.get("notes")
        if isinstance(notes, dict):
            return notes, modified
    return None
