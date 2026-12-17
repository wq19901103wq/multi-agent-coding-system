"""MAC host loop for a persistent Project Lead Agent.

The current default runtime is the Codex 0.144.1 adapter, not a MAC workflow
engine. MAC supplies transport, durable projections and mobile interaction;
the project loop depends only on ``ProjectLeadRuntime``.
Reference: openai/codex commit 44918ea10c0f99151c6710411b4322c2f5c96bea.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import unicodedata
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from concurrent.futures import Future as ConcurrentFuture
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import ceil
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy import func, update
from sqlmodel import Session, select
import jsonschema

from mac_system.agents.root_runtime import (
    EventKind,
    AgentEvent,
    DynamicTool,
    NativeApprovalHandler,
    NativeApprovalReply,
    ProjectLeadRuntime,
    ProjectLeadRuntimeContext,
    ProjectLeadRuntimeError,
    ProjectLeadRuntimeRegistry,
    ToolContext,
    TurnResult,
)
from mac_system.agents.approval_adapter import (
    ApprovalRequest, UserInputRequest, _request_user_input_response,
)
from mac_system.agents.delegation_workspace import INLINE_PATCH_BYTES
from mac_system.agents.billing import billing_cloud
from mac_system.agents.openrouter import is_free_worker
from mac_system.agents.lead_adapters import (
    ASYNC_CARD_PROVIDER, HANDOFF_SOURCE, HANDOFF_TARGET, QUOTA_FALLBACKS, VISION_TARGET,
    alternate_model, backend_channel, build_lead_registry, changed_model_context,
    classify_handoff, lead_backend_model, lead_models, native_error_info, quota_fallback, selected_model,
    worker_channel, worker_display, worker_model,
)
from mac_system.agents.ds_models import DS_PROVIDERS, is_quota_failure, is_vision_failure
from mac_system.agents.process_lifecycle import snapshot_host_execution, host_execution_has_exited
from mac_system.agents.runtime import AgentRuntime, WorkerSession
from mac_system.config import Settings, load_agent_config
from mac_system.core.lock_manager import ProjectLockManager, get_default_lock_manager
from mac_system.core.provider_status import (
    clear_backend_marks, record_backend_status, unusable_backend,
)
from mac_system.core.notification_service import (
    deliver_card,
    plain_report_card,
    is_retryable_delivery_error,
    reconcile_retried_root_report,
    retry_notification,
)
from mac_system.core.agent_history import NativeReceipts
from mac_system.core.agent_work_items import settle_item
from mac_system.core.demand_discovery import (
    demand_discovery_config,
    propose_failed_round,
)
from mac_system.core.demand_mining import propose_user_demand
from mac_system.core.project_files import rewrite_project_file_links
from mac_system.core.result_sanitize import sanitize_result_content
from mac_system.core.wechat_notifications import queue_wechat_reminder
from mac_system.core.project_owner import (
    ProjectOwner,
    ProjectOwnerResult,
)
from mac_system.core.project_service import ProjectService, generate_id
from mac_system.core.root_progress import (
    _AgentExecution as _AgentExecution,
    _ProgressBigStep as _ProgressBigStep,
    _ProgressCardView as _ProgressCardView,
    _ProgressSmallStep as _ProgressSmallStep,
    _ProgressState as _ProgressState,
    _agent_detail_lines as _agent_detail_lines,
    _agent_status_overview as _agent_status_overview,
    _collaboration_summary,
    _complete_progress_big_step as _complete_progress_big_step,
    _continuation_retry_summary,
    _duration_label as _duration_label,
    _execution_chain_summary as _execution_chain_summary,
    _execution_participants as _execution_participants,
    _normalize_agent_status as _normalize_agent_status,
    _progress_card_body as _progress_card_body,
    _progress_card_view as _progress_card_view,
    _progress_projection_key as _progress_projection_key,
    _progress_text as _progress_text,
    _progress_usage_lines as _progress_usage_lines,
    _record_progress_small_step as _record_progress_small_step,
    _render_progress_card as _render_progress_card,
    _start_progress_big_step as _start_progress_big_step,
    _sum_usage as _sum_usage,
    _upsert_agent_execution as _upsert_agent_execution,
    _usage_delta as _usage_delta,
    _usage_overview as _usage_overview,
)
from mac_system.core.root_sessions import (
    SHUTDOWN_INTERRUPTED_ERROR,
    RootSessionStore,
    prune_redundant_native_event_snapshots,
)
from mac_system.feishu.card import (
    build_content_card,
    build_project_decision_card,
    build_question_batch_card,
)
from mac_system.models import (
    CardProjection,
    ASYNC_USER_INPUT_STAGE,
    AgentSession,
    AgentTurnRecord,
    AgentWorkItem,
    Approval,
    EventLog,
    NotificationOutbox,
    Project,
    ProjectDecision,
    ProjectHistoryRound,
    ProjectOwnerReview,
    QuestionInteraction,
    RootAgentSession,
)
from mac_system.utils.formatting import split_markdown_sections
from mac_system.utils.redaction import redact_secrets, redact_text
from mac_system.utils.usage import canonical_usage, token_usage_summary

if TYPE_CHECKING:
    from mac_system.agents.delegation_workspace import _WorkingCopy
    from mac_system.feishu.bridge import FeishuBridge


logger = logging.getLogger(__name__)
_ROOT_PROFILE_VERSION = "codex-native-root-v2"
_PROGRESS_HEARTBEAT_SECONDS = 60
_PROGRESS_DELIVERY_BACKOFF_SECONDS = (15, 30, 60, 120)
_NATIVE_INTERACTION_CARD_RETRY_SECONDS = 15


@dataclass
class _RootHandle:
    runtime: ProjectLeadRuntime
    loop: asyncio.AbstractEventLoop
    provider: str
    engine: "RootAgentEngine | None" = None
    closing: bool = False
    close_result: ConcurrentFuture[bool] | None = None
    shutdown_round_id: str | None = None
    stop_round_id: str | None = None
    multi_agent_mode: str | None = None


@dataclass
class _PendingUserRequest:
    project_id: str
    interaction_id: str
    item_id: str
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[dict[str, Any]]
    response_builder: Callable[[dict[str, str]], dict[str, Any]]


@dataclass
class _TurnTiming:
    """Process-local milestones for one native Codex turn.

    Values are monotonic timestamps.  The durable profile stores only elapsed
    milliseconds, so clock changes and private prompt/tool payloads never leak
    into performance records.
    """

    scheduled: float
    run_started: float
    thread_ready: float | None = None
    turn_started: float | None = None
    first_item: float | None = None
    first_tool: float | None = None
    first_progress_card: float | None = None
    turn_completed: float | None = None
    final_card: float | None = None
    postprocess_completed: float | None = None
    protocol_duration_ms: int | None = None
    root_thread_id: str | None = None
    token_baseline: dict[str, int] | None = None
    token_latest: dict[str, int] | None = None
    context_input_tokens: int | None = None
    context_compacted: bool = False
    history_round_id: str | None = None
    dispatch_recovery: _DispatchRecovery | None = None
    provider: str | None = None
    receipts: NativeReceipts = field(default_factory=NativeReceipts)

    def mark_once(self, field_name: str) -> None:
        if getattr(self, field_name) is None:
            setattr(self, field_name, monotonic())

    def profile(self, *, status: str, turn_id: str | None) -> dict[str, Any]:
        end = (
            self.postprocess_completed
            or self.final_card
            or self.turn_completed
            or monotonic()
        )

        def elapsed(value: float | None) -> int | None:
            if value is None:
                return None
            return max(0, round((value - self.scheduled) * 1000))

        profile = {
            "profile_type": "root_turn_timing",
            "turn_id": turn_id,
            "status": status,
            "milestones_ms": {
                "queued": 0,
                "run_started": elapsed(self.run_started),
                "thread_ready": elapsed(self.thread_ready),
                "turn_started": elapsed(self.turn_started),
                "first_item": elapsed(self.first_item),
                "first_tool": elapsed(self.first_tool),
                "first_progress_card": elapsed(self.first_progress_card),
                "turn_completed": elapsed(self.turn_completed),
                "final_card": elapsed(self.final_card),
                "postprocess_completed": elapsed(self.postprocess_completed),
                "total": elapsed(end),
            },
            "protocol_duration_ms": self.protocol_duration_ms,
        }
        usage = self.turn_token_usage()
        if usage:
            profile["token_usage"] = usage
        if isinstance(self.context_input_tokens, int):
            # app-server's ``tokenUsage.last`` is one model request and thus
            # reflects the actual context presented to the model. The per-turn
            # cumulative delta repeats cached context across every tool cycle
            # and must not be used as a context-size observation.
            profile["context_input_tokens"] = self.context_input_tokens
            profile["context_input_source"] = "last_model_input"
        if self.context_compacted:
            profile["context_compacted"] = True
        return profile

    def turn_token_usage(self) -> dict[str, int]:
        # Native compaction is part of the turn and its usage is already in
        # the cumulative counter. Count that delta once, like all other work.
        return _usage_delta(self.token_baseline, self.token_latest)


_ROOT_THREADS: dict[str, _RootHandle] = {}
_ROOT_THREADS_GUARD = threading.Lock()
_ROOT_STOPS: dict[str, ConcurrentFuture[tuple[bool, tuple[str, ...]]]] = {}
_ROOT_HANDOFF_STARTS: dict[str, str] = {}
# Serialize short command edits across Feishu loops, never wait for a whole turn.
_SETTINGS_LOCKS = ProjectLockManager()
_PENDING_USER_REQUESTS: dict[str, _PendingUserRequest] = {}
_PENDING_USER_REQUESTS_GUARD = threading.Lock()
_SERVICE_LOOP: asyncio.AbstractEventLoop | None = None
_SERVICE_LOOP_GUARD = threading.Lock()
_ROOT_TURN_TASKS: set[asyncio.Task[Any] | ConcurrentFuture[Any]] = set()
_ROOT_TURN_TASKS_GUARD = threading.Lock()
_OWNER_REVIEW_TASKS: dict[str, asyncio.Task[Any] | ConcurrentFuture[Any]] = {}
_PROJECT_WORK: dict[str, set[asyncio.Task[Any]]] = {}
_PROJECT_RESET_EPOCH: dict[str, int] = {}
_PROJECT_RESETTING: set[str] = set()
_PROJECT_NATIVE_RESET: set[str] = set()
_PROJECT_RESET_TASKS: dict[str, asyncio.Task[Any]] = {}
_RESET_WAIT_SECONDS = 30.0
# Interruption and cleanup share a deadline shorter than shutdown's native
# handoff wait, so provider close cannot get stuck behind an explicit stop.
_STOP_PROVIDER_SECONDS = 15.0


class ProjectResetError(ProjectLeadRuntimeError):
    """Input was not accepted because explicit reset superseded it."""


class ProjectThreadChangedError(ProjectLeadRuntimeError):
    """An answer can only be delivered to the Codex thread that asked."""


class BackgroundTerminalCleanupError(ProjectLeadRuntimeError):
    """The turn stopped, but stopping its background terminals failed."""

    def __init__(self, expired_card_ids: tuple[str, ...]) -> None:
        super().__init__("Stopped the turn but could not confirm background terminal cleanup")
        self.expired_card_ids = expired_card_ids


@asynccontextmanager
async def _project_work(project_id: str, epoch: int | None = None):
    """Track host work so explicit reset can cancel even lock waiters."""
    task = asyncio.current_task()
    assert task is not None
    with _ROOT_THREADS_GUARD:
        if project_id in _PROJECT_RESETTING or (
            epoch is not None and epoch != _PROJECT_RESET_EPOCH.get(project_id, 0)
        ):
            raise ProjectResetError("项目正在重置或旧请求已被 /reset 取消，请重置完成后重新发送。")
        work = _PROJECT_WORK.setdefault(project_id, set())
        registered = task not in work
        work.add(task)
    try:
        yield
    finally:
        with _ROOT_THREADS_GUARD:
            work = _PROJECT_WORK.get(project_id)
            if work is not None and registered:
                work.discard(task)
                if not work:
                    _PROJECT_WORK.pop(project_id, None)


def register_root_service_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """Bind long-lived root turns to the FastAPI lifespan loop."""

    global _SERVICE_LOOP
    with _SERVICE_LOOP_GUARD:
        _SERVICE_LOOP = loop


def _owner_human_context(
    history_round: Any | None,
    parent_decision: ProjectDecision | None,
    *,
    fallback_text: str = "",
) -> list[dict[str, Any]]:
    """Return the human words an Owner decision is proxying, newest first."""

    inherited = (
        (parent_decision.answer_payload or {}).get("human_context")
        if parent_decision is not None
        else []
    )
    context: list[dict[str, Any]] = [
        dict(item) for item in inherited if isinstance(item, dict)
    ] if isinstance(inherited, list) else []
    if history_round is not None:
        for index, item in enumerate(history_round.user_instructions or [], start=1):
            if not isinstance(item, dict) or not str(
                item.get("origin") or ""
            ).startswith("human"):
                continue
            value = {
                key: item[key]
                for key in ("text", "origin", "time")
                if item.get(key)
            }
            value["source_ref"] = f"{history_round.id}:instruction:{index}"
            if isinstance(item.get("reply_to"), dict) and item["reply_to"]:
                value["reply_to"] = dict(item["reply_to"])
            context.append(value)
    elif fallback_text.strip() and not context:
        context.append({"text": fallback_text.strip(), "origin": "human"})

    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in reversed(context):
        key = (
            str(item.get("source_ref") or ""),
            str(item.get("time") or ""),
            str(item.get("text") or ""),
        )
        if not key[2] or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique[:12]


def _render_owner_human_context(context: list[dict[str, Any]]) -> str:
    """Render exact human context without turning it into another abstraction."""

    rows: list[str] = []
    for item in context:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        row = f"- 用户原话：{text}"
        reply_to = item.get("reply_to")
        if isinstance(reply_to, dict):
            reply = str(
                reply_to.get("request")
                or reply_to.get("result")
                or reply_to.get("summary")
                or ""
            ).strip()
            if reply:
                row += f"\n  回复对象：{reply}"
        rows.append(row)
    return "\n".join(rows)


def _cited_delegation_context(
    service: ProjectService,
    project_id: str,
    latest: list[dict[str, Any]],
    authority_refs: tuple[str, ...],
) -> str:
    """Keep a cited assignment visible without skipping a newer correction."""
    refs = {ref for ref in authority_refs if ":instruction:" in ref}
    anchor = latest[0].get("source_ref") if latest else None
    if not refs or (latest and (anchor not in refs or len(refs) == 1)):
        return ""

    # Use only a contiguous, newest-first prefix of local human instructions.
    # Never import a parent decision's cached text or truncate a restriction.
    rows: list[str] = []
    for history in service.get_project_history_rounds(project_id, limit=5, newest_first=True):
        for item in _owner_human_context(history, None):
            ref = item["source_ref"]
            if ref not in refs or (anchor and ref != anchor):
                return "\n".join(rows)
            if anchor:
                anchor = None
                continue
            row = _render_owner_human_context([item])
            if len(rows) == 3 or len("\n".join([*rows, row])) > 1200:
                return "\n".join(rows)
            rows.append(row)
    return "\n".join(rows)


def latest_project_human_context(
    service: ProjectService,
    project_id: str,
    *,
    parent_decision_id: str | None = None,
) -> list[dict[str, Any]]:
    """Recover the latest exact human context for continuation/restart."""

    parent_decision = (
        service.get_project_decision(parent_decision_id)
        if parent_decision_id
        else None
    )
    context: list[dict[str, Any]] = []
    for history_round in service.recent_human_history_rounds(project_id):
        context.extend(_owner_human_context(history_round, None))
    context.extend(_owner_human_context(None, parent_decision))

    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in context:
        key = (
            str(item.get("source_ref") or ""),
            str(item.get("time") or ""),
            str(item.get("text") or ""),
        )
        if not key[2] or key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique[:12]


def _newer_external_human_round(
    service: ProjectService,
    project_id: str,
    *,
    after: datetime,
    current_round_id: str | None = None,
) -> Any | None:
    """Return newer human authority that the reviewed round does not contain.

    A human steer recorded on the reviewed round is part of that round.  A
    separate human round after the decision/review boundary supersedes an
    older Owner continuation, even when that continuation finishes later.
    This is timeline ordering, not a second workflow state machine.
    """

    def local_naive(value: datetime) -> datetime:
        if value.tzinfo is not None:
            return value.astimezone().replace(tzinfo=None)
        return value

    boundary = local_naive(after)
    for row in service.get_project_history_rounds(
        project_id, newest_first=True
    ):
        if current_round_id and row.id == current_round_id:
            continue
        for item in row.user_instructions or []:
            if not isinstance(item, dict) or not str(
                item.get("origin") or ""
            ).startswith("human"):
                continue
            observed_at = row.started_at
            if item.get("time"):
                try:
                    observed_at = datetime.fromisoformat(str(item["time"]))
                except ValueError:
                    pass
            if local_naive(observed_at) > boundary:
                return row
    return None


def build_restart_recovery_trigger(
    user_request: str,
    human_context: list[dict[str, Any]],
) -> str:
    """Build restart continuation without replacing humans with Owner prose."""

    trigger = (
        "MAC 服务重启中断了上一轮执行。请在同一个项目会话中先检查"
        "已经完成的工作、当前工作区和公开状态，然后继续完成用户上一轮请求。"
        "不要重复已经完成的不可逆动作；状态不确定时先只读检查。\n\n"
        f"用户上一轮请求：\n{user_request}"
    )
    rendered = _render_owner_human_context(human_context)
    if rendered:
        trigger += "\n\n用户原始上下文（优先于上述 Owner 转述）：\n" + rendered
    return trigger


def _persist_queued_request(
    bind: Any,
    project_id: str,
    user_request: str,
    request_origin: str,
    scheduled_at: datetime,
) -> None:
    """Persist a queued human request so a restart cannot drop it.

    The scheduled turn runs as an in-memory asyncio task; only reaching
    ``begin_turn`` writes ``last_user_request`` durably. Internal requests
    (demand mining etc.) must not overwrite the last real user request, so
    they are skipped here.
    """

    if request_origin not in {"human", "human_aligned"} or not user_request.strip():
        return
    try:
        with Session(bind) as session:
            RootSessionStore(session).pend_queued_request(
                project_id, user_request, scheduled_at=scheduled_at
            )
    except Exception:
        logger.warning(
            "Failed to persist queued request for %s; continuing in-memory",
            project_id,
            exc_info=True,
        )


def project_has_live_work(project_id: str) -> bool:
    """Only the account process knows whether this project is executing."""
    with _ROOT_THREADS_GUARD:
        handle = _ROOT_THREADS.get(project_id)
        return bool(_PROJECT_WORK.get(project_id) or project_id in _PROJECT_RESETTING
                    or project_id in _ROOT_STOPS or (handle and handle.runtime.active_turn_id))


def schedule_root_turn(
    bind: Any,
    runtime: AgentRuntime,
    settings: Settings,
    project_id: str,
    trigger: str,
    *,
    actor_open_id: str | None = None,
    visible_request: str | None = None,
    request_origin: str = "human",
    parent_decision_id: str | None = None,
    reply_context: dict[str, Any] | None = None,
    expected_thread_id: str | None = None,
    recovery_thread_id: str | None = None,
) -> None:
    """Submit a root turn to the application loop and return immediately."""

    scheduled_monotonic = monotonic()
    scheduled_at = _now()
    with _ROOT_THREADS_GUARD:
        if project_id in _PROJECT_RESETTING:
            raise ProjectResetError("项目正在重置，请完成后重新发送。")
        scheduled_epoch = _PROJECT_RESET_EPOCH.get(project_id, 0)
    _persist_queued_request(bind, project_id, trigger, request_origin, scheduled_at)

    async def execute_inner() -> None:
        bridge = None
        try:
            with Session(bind) as session:
                project = ProjectService(session).require_project(project_id)
                from mac_system.feishu.accounts import create_feishu_bridge

                bridge = create_feishu_bridge(settings, project.bot_account_id)
                engine = RootAgentEngine(
                    session,
                    runtime,
                    settings,
                    bot_account_id=project.bot_account_id,
                    feishu_bridge=bridge,
                )
                await engine.run(
                    project_id,
                    trigger,
                    actor_open_id=actor_open_id,
                    scheduled_monotonic=scheduled_monotonic,
                    scheduled_at=scheduled_at,
                    visible_request=visible_request,
                    request_origin=request_origin,
                    parent_decision_id=parent_decision_id,
                    reply_context=reply_context,
                    expected_thread_id=expected_thread_id,
                    recovery_thread_id=recovery_thread_id,
                )
        finally:
            if bridge is not None:
                await bridge.close()

    async def execute() -> None:
        try:
            async with _project_work(project_id, scheduled_epoch):
                await execute_inner()
        except (ProjectResetError, ProjectThreadChangedError) as exc:
            if request_origin == "human":
                with Session(bind) as session:
                    service = ProjectService(session)
                    project = service.require_project(project_id)
                    service.enqueue_notification(
                        dedupe_key=generate_id("reset-cancelled-input"),
                        recipient_id=project.feishu_chat_id or actor_open_id or project.id,
                        recipient_type="chat_id" if project.feishu_chat_id else "open_id",
                        intent_type="interaction", project_id=project_id,
                        bot_account_id=project.bot_account_id,
                        payload={"card": build_content_card(
                            "消息未执行",
                            str(exc) if isinstance(exc, ProjectThreadChangedError) else
                            "这条排队消息已被 /reset 取消；如仍需执行，请在重置成功后重新发送。",
                            color="orange",
                        )},
                    )

    with _SERVICE_LOOP_GUARD:
        target = _SERVICE_LOOP
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if target is None or target.is_closed() or not target.is_running():
        target = current
    if target is None:
        raise RuntimeError("Root Agent service loop is not running")
    if target is current:
        task: asyncio.Task[Any] | ConcurrentFuture[Any] = asyncio.create_task(
            execute(), name=f"mac-root-{project_id}"
        )
    else:
        task = asyncio.run_coroutine_threadsafe(execute(), target)
    with _ROOT_TURN_TASKS_GUARD:
        _ROOT_TURN_TASKS.add(task)

    def finished(done: asyncio.Task[Any] | ConcurrentFuture[Any]) -> None:
        with _ROOT_TURN_TASKS_GUARD:
            _ROOT_TURN_TASKS.discard(done)
        if not done.cancelled() and done.exception() is not None:
            logger.error(
                "Background root Agent turn failed for %s: %s",
                project_id,
                done.exception(),
            )

    task.add_done_callback(finished)


def schedule_project_owner_review(
    bind: Any,
    runtime: AgentRuntime,
    settings: Settings,
    review_id: str,
) -> None:
    """Run durable Owner post-processing without holding the project lock."""

    with Session(bind) as lookup:
        review = lookup.get(ProjectOwnerReview, review_id)
        if review is None or review.status not in {"pending", "running"}:
            return
        project_id = review.project_id
    with _ROOT_THREADS_GUARD:
        if project_id in _PROJECT_RESETTING:
            return
        scheduled_epoch = _PROJECT_RESET_EPOCH.get(project_id, 0)

    async def execute_inner() -> None:
        bridge = None
        try:
            with Session(bind) as session:
                service = ProjectService(session)
                review = service.mark_project_owner_review_running(review_id)
                if review is None:
                    return
                payload = dict(review.input_payload or {})
                project = service.get_project(review.project_id)
                if project is None:
                    service.fail_project_owner_review(
                        review.id, "Project no longer exists"
                    )
                    return
                if (project.context or {}).get("runtime_reset_required"):
                    service.supersede_project_owner_review(review.id)
                    return
                from mac_system.feishu.accounts import create_feishu_bridge

                try:
                    bridge = create_feishu_bridge(settings, project.bot_account_id)
                    engine = RootAgentEngine(
                        session, runtime, settings,
                        bot_account_id=project.bot_account_id, feishu_bridge=bridge,
                    )
                    await engine._review_delivered_report(
                        project,
                        turn_id=str(review.native_turn_id or ""),
                        title=str(payload.get("title") or "本轮结果"),
                        content=str(payload.get("content") or ""),
                        user_request=str(payload.get("user_request") or ""),
                        request_origin=str(
                            payload.get("request_origin") or review.request_origin or "human"
                        ),
                        parent_decision_id=(
                            str(payload.get("parent_decision_id"))
                            if payload.get("parent_decision_id")
                            else review.parent_decision_id
                        ),
                        history_round_id=(
                            str(payload.get("history_round_id"))
                            if payload.get("history_round_id")
                            else None
                        ),
                        review_id=review.id,
                        request_item_id=review.request_item_id,
                    )
                except Exception as exc:
                    session.rollback()
                    failed = service.fail_project_owner_review(
                        review_id, redact_text(str(exc) or type(exc).__name__)
                    )
                    if failed is not None:
                        try:
                            await RootAgentEngine._deliver_owner_review_status(
                                service, bridge, project, failed
                            )
                        except Exception:
                            logger.warning(
                                "Could not expose failed Project Owner review %s",
                                review.id,
                                exc_info=True,
                            )
                    raise
        finally:
            if bridge is not None:
                await bridge.close()

    async def execute() -> None:
        async with _project_work(project_id, scheduled_epoch):
            await execute_inner()

    _schedule_owner_job(review_id, execute)


def _schedule_owner_job(review_id: str, execute: Callable[[], Any]) -> None:
    """Run Owner work on the account loop without blocking native event delivery."""
    with _SERVICE_LOOP_GUARD:
        target = _SERVICE_LOOP
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if target is None or target.is_closed() or not target.is_running():
        target = current
    if target is None:
        raise RuntimeError("Root Agent service loop is not running")
    with _ROOT_TURN_TASKS_GUARD:
        # Startup recovery and an outbox acknowledgement retry can both
        # dispatch this durable job. The account process owns one invocation,
        # including while its database status has not yet changed to running.
        existing = _OWNER_REVIEW_TASKS.get(review_id)
        if existing is not None and not existing.done():
            return
        if target is current:
            task: asyncio.Task[Any] | ConcurrentFuture[Any] = asyncio.create_task(
                execute(), name=f"mac-owner-review-{review_id}"
            )
        else:
            task = asyncio.run_coroutine_threadsafe(execute(), target)
        _OWNER_REVIEW_TASKS[review_id] = task
        _ROOT_TURN_TASKS.add(task)

    def finished(done: asyncio.Task[Any] | ConcurrentFuture[Any]) -> None:
        with _ROOT_TURN_TASKS_GUARD:
            _ROOT_TURN_TASKS.discard(done)
            if _OWNER_REVIEW_TASKS.get(review_id) is done:
                _OWNER_REVIEW_TASKS.pop(review_id, None)
        if not done.cancelled() and done.exception() is not None:
            logger.error(
                "Background Project Owner review failed for %s: %s",
                review_id,
                done.exception(),
            )

    task.add_done_callback(finished)


def _now() -> datetime:
    return datetime.utcnow()


def _compact_text(value: Any, *, limit: int = 4_000) -> str | None:
    if not isinstance(value, str):
        return None
    if len(value) <= limit:
        return value
    half = (limit - 40) // 2
    return f"{value[:half]}\n... [output compacted] ...\n{value[-half:]}"


_SELECTION_GUIDANCE = (
    "Honor explicit agent, channel and model choices. Prefer the lowest-cost capable model: "
    "Claude Code with free OpenRouter GLM for routine work or free Nemotron for images when listed. "
    "Respect project data restrictions. Never silently upgrade or retry a free job on a paid route. "
    "Reserve premium models for unusually difficult tasks."
)

_WORKER_MODEL_FIELD = {
    "type": "string", "minLength": 1,
    "description": (
        "Optional exact ID from this assignee's profile.models. Use profile.model by default. "
        "Honor the user's choice. Prefer low cost. Only upgrade for genuinely complex work. "
        "Same-assignee retries retain the prior model when omitted."
    ),
}


def worker_catalog(session, settings, runtime, providers):
    """Use the same available routes and recent samples for all worker directories."""
    profiles = runtime.provider_profiles()
    available = {}
    routes = {}
    for name in providers:
        profile = profiles.get(name) or {}
        default = worker_model(name, profile, settings)
        models = profile.get("models", [default])
        usable = [m for m in models if unusable_backend(
            session, name, worker_channel(settings, name, m), m) is None]
        if not usable:
            continue
        if default and not profile.get("model") and "models" not in profile:
            profile = {**profile, "model": default}
        if profile.get("models") and usable != models:
            # An alternate model may cost more. Require an explicit choice.
            profile = {**profile, "models": usable,
                       "model": profile.get("model") if profile.get("model") in usable else None}
        available[name] = profile
        for model in usable:
            cloud = billing_cloud(settings, name, profile={**profile, "model": model})
            if model and cloud:
                routes[name, model] = (name, cloud, model)

    samples = RootSessionStore(session).provider_metrics(set(routes.values()))
    metrics = {name: {"sample_count": 0} for name in available}
    for (name, model), route in routes.items():
        sample = samples[route]
        if model == available[name].get("model"):
            metrics[name].update(sample, cloud=route[1], model=model)
        elif sample["sample_count"]:
            metrics[name].setdefault("other_models", {})[model] = dict(sample, cloud=route[1])
    return available, metrics


def _provider_selection_guidance(
    profiles: dict[str, dict[str, Any]],
    metrics: dict[str, dict[str, Any]],
) -> str:
    """Build compact evidence for Root's provider choice without routing it."""
    lines = [
        "Select a provider deliberately. Honor an explicit user choice. Otherwise "
        "use the configured descriptions and recent task metrics below; do not "
        "route by keywords or silently fall back. When the current attempt fails "
        "or is blocked, inspect the returned evidence before choosing another "
        "provider: do not repeat a blocker shared by every agent. If an independent "
        "provider can plausibly add value, call one deliberately with a minimal "
        "sufficient task package containing the relevant failure evidence and "
        "acceptance criteria. Do not try every provider or build a fallback chain.",
    ]
    for provider in sorted(profiles):
        profile = profiles[provider]
        description = str(profile.get("description") or "No configured description.")
        configured = [
            f"{key}={profile[key]}"
            for key in ("mode", "provider", "model")
            if profile.get(key)
        ]
        metric = metrics.get(provider, {})
        sample_count = int(metric.get("sample_count") or 0)
        if sample_count:
            completed = int(metric.get("completed_count") or 0)
            measured = (
                f"recent task completion {completed}/{sample_count}, "
                f"average duration {metric.get('average_duration_seconds')}s, "
                f"average tool calls {metric.get('average_tool_calls')}"
            )
            if "average_cost_usd" in metric:
                measured += f", average reported cost ${metric['average_cost_usd']}"
        else:
            measured = "no recent execution samples"
        suffix = f" ({', '.join(configured)})" if configured else ""
        lines.append(f"- {provider}: {description}{suffix}; {measured}.")
    return "\n".join(lines)


DEFAULT_BATCH_LIMIT = 8
BATCH_LIMIT_KEY = "delegation_batch_limit"


def delegation_batch_limit(context: dict | None) -> int | None:
    # A null context edit removes a project override. Only an explicit "off" removes the cap.
    value = (context or {}).get(BATCH_LIMIT_KEY)
    if value == "off":
        return None
    return value if type(value) is int and value > 0 else DEFAULT_BATCH_LIMIT


@dataclass
class _DispatchBudget:
    remaining: int | None = DEFAULT_BATCH_LIMIT  # Shared across all branches of a top-level batch.
    batch_id: str = field(default_factory=lambda: uuid4().hex)

    def count(self, tasks: int) -> None:
        if self.remaining is not None:
            self.remaining = max(0, self.remaining - tasks)


@dataclass
class _DispatchRecovery:
    """One caller's registry, bound only for a confirmed restart of the same round."""
    thread_id: str
    round_id: str
    prompt: str = ""
    restore: Callable | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)

    def start(self, thread_id, turn_id):
        if self.restore and self.thread_id == thread_id:
            restore, self.restore = self.restore, None
            restore(ToolContext(thread_id, turn_id, uuid4().hex, "delegate_tasks", self.tasks))

    async def close(self):
        self.restore = None
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


@dataclass(frozen=True)
class _DispatchScope:
    budget: _DispatchBudget
    parents: tuple[str, ...] = ()
    parent_id: str | None = None
    objectives: tuple[str, ...] = ()
    write_paths: tuple[str, ...] | None = None
    snapshot: _WorkingCopy | None = None
    deadline: float | None = None
    verify_shell: bool = False
    read_files: bool = False


def _recovery_job_prompt(rows: list[AgentSession], *, fresh_copy: bool) -> str:
    """Keep every job addressable, but don't require rereading confirmed patches."""
    pending, confirmed, available = [], [], []
    for row in rows:
        data = row.result
        state = data.get("integration")
        # A restarted worker lost its private copy. Its old receipts refer to that copy.
        if (not fresh_copy and row.access == "workspace_write" and data.get("patch_target")
                and data.get("patch") and (row.status, state) in (
                    ("completed", "applied"), ("conflict", "applied_changed"))):
            confirmed.append((row.task_name, state))
        elif (not fresh_copy and row.access == "read_only" and row.status == "completed"
              and data.get("success") is True and data.get("message") and not data.get("error")):
            # Execution success says nothing about receipt or a reviewer's verdict.
            available.append((row.task_name, row.provider))
        else:
            pending.append((row.task_name, row.provider))
    prompt = " Do not start duplicates."
    if pending:
        prompt += (" Collect these existing jobs via delegate_tasks action=result by task_name "
                   "(name, assignee): " + json.dumps(pending, ensure_ascii=False))
    if available:
        prompt += (" Read-only jobs (name, assignee). Reuse exact results already in this thread. "
                   "For any missing, incomplete or uncertain result, collect by name via delegate_tasks "
                   "action=result before proceeding. Never infer approval from completion: "
                   + json.dumps(available, ensure_ascii=False))
    if confirmed:
        prompt += (" Previously applied patches (name, last check). Do not replay. "
                   "Review current files for applied_changed and verify combined changes. "
                   "Fetch details by name only if needed: " + json.dumps(confirmed, ensure_ascii=False))
    return prompt


def _restart_dispatch_budget(saved: dict, requested: int, limit: int, parent_deadline: float | None) -> dict:
    """Charge work before the interruption against the existing service and parent limits."""
    now = time()
    remaining = saved["expires"] - now
    if remaining <= 0 or requested > limit:
        raise ValueError("原任务已超时或超过当前时限")
    # A hard exit has no stop timestamp. Charge the gap conservatively, as for old records.
    started = saved.get("started", saved["expires"] - requested)
    spent = max(0, saved.get("interrupted_at", now) - started)
    seconds = min(requested, limit - spent)
    if parent_deadline is not None:
        seconds = min(seconds, parent_deadline - monotonic())
    if seconds <= 0:
        raise ValueError("父任务或子任务已无续跑时间")
    return {**saved, "attempt": 1, "remaining_seconds": ceil(remaining), "expires": now + seconds}


@dataclass
class _DispatchJob:
    call_id: str
    call: dict
    task: asyncio.Future
    cancelling: bool = False
    announced: bool = False
    collectors: int = 0
    offered_patch: str | None = None
    review_id: str | None = None
    reviewed_chars: int = 0

    def patch_id(self, item):
        # Bind the exact bytes and file baseline to this caller's reservation.
        payload = [self.call["reservation"], item["patch_base"]]
        data = item["patch"].encode()
        if len(data) <= INLINE_PATCH_BYTES:
            # Preserve existing receipt IDs, including across an upgrade.
            return hashlib.sha256(json.dumps([*payload, item["patch"]], sort_keys=True).encode()).hexdigest()
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode())
        digest.update(data)
        return digest.hexdigest()

    def offer_patch(self, item, *, summary_only=False):
        patch_id = self.patch_id(item)
        size = len(item["patch"].encode())
        result = dict(item, patch_id=patch_id, patch_bytes=size)
        if summary_only:
            result.pop("patch")
            result.pop("patch_base")
        elif size <= INLINE_PATCH_BYTES:
            self.offered_patch = patch_id
        else:
            if self.review_id != patch_id:
                self.review_id, self.reviewed_chars = patch_id, 0
                self.offered_patch = None
            # A partial diff must never look like a complete, applicable patch.
            result.update(self.patch_chunk(result.pop("patch"), 0))
        return result

    def patch_chunk(self, patch, offset):
        # The job owns an immutable result. Allow repeated reads but never a
        # gap, even after a restart (the new job starts with no review state).
        if not self.review_id or not patch or not 0 <= offset <= self.reviewed_chars or offset >= len(patch):
            raise ValueError("Collect the result first, then follow next_patch_offset in order")
        end = min(offset + 16384, len(patch))
        self.reviewed_chars = max(self.reviewed_chars, end)
        if end == len(patch):
            self.offered_patch = self.review_id
        return {"patch_id": self.review_id, "patch_offset": offset,
                "next_patch_offset": end if end < len(patch) else None, "patch_chunk": patch[offset:end]}

    def terminal_status(self):
        if self.task.cancelled():
            return "cancelled"
        if self.task.exception():
            return "failed"
        outcome = self.task.result()[1]
        if outcome.get("integration", {}).get("status") == "conflict":
            return "conflict"
        return "completed" if outcome["success"] else "failed"


# One MAC process can run multiple event loops and projects bound to one checkout.
# Reserve entire batches before any CLI starts. Refuse conflicts without waiting
# on a parent which is itself waiting for the child.
_WRITE_GUARD = threading.Lock()
_WRITE_CLAIMS: dict[Path, str] = {}


@contextmanager
def _claim_writes(workspace: Path, calls: list[dict], scope: _DispatchScope):
    claims = {}
    base = workspace.resolve()
    with _WRITE_GUARD:
        for task in calls:
            for path in task.get("write_paths", ()):
                key = Path(unicodedata.normalize("NFC", str(base / path)).casefold())
                for other in (*_WRITE_CLAIMS, *claims):
                    if other == key or key in other.parents or other in key.parents:
                        # Only the owner may pass a subset of its files down its own branch.
                        if other not in claims and _WRITE_CLAIMS[other] in scope.parents:
                            continue
                        raise ValueError(f"Concurrent write conflict: {path}. Split files or retry later.")
                claims[key] = task["claim_id"]
        previous = {k: _WRITE_CLAIMS[k] for k in claims if k in _WRITE_CLAIMS}
        _WRITE_CLAIMS.update(claims)
    try:
        yield
    finally:
        with _WRITE_GUARD:
            for key in claims:
                _WRITE_CLAIMS.pop(key, None)
            _WRITE_CLAIMS.update(previous)


_DELEGATION_ROUTE = (
    "Delegate only through MAC MCP list_agents and delegate_tasks. "
    "Do not use native delegation, legacy external tools or direct CLI calls to delegate. "
    "If the user names an assignee, use that exact catalog ID. If unavailable or "
    "unsuccessful, report why without substituting another agent or doing its task locally. "
)

_DELEGATION_VALUE = (
    "At start, on resume and as blockers clear, scan all remaining work the user assigned within scope. "
    "Respect limits, ordering and pauses. Exclude examples and withdrawn work. "
    "Delegate on request, for necessary independent judgment or clear overall time savings from parallel work "
    "after startup, context transfer, coordination, waiting, review and merge. "
    "Keep short tasks, simple searches, counts, small edits, minor follow-ups and immediate blockers local. "
    "Reuse ongoing work and results. Compare deliverables across the assignment before focusing on one. "
    "Batch ready, uncovered whole deliverables first if independently verifiable despite shared setup/report. "
    "Split one only on request, for independent review or if no other whole deliverable qualifies. "
    "Keep interdependent steps together. Run in parallel. Owners do routine steps and verify results. "
    "Reuse valid evidence. Check combined changes, gaps and required validations. Use the fewest agents needed. "
    "Check inputs and environment from available evidence. Reuse list_agents across a batch for access and "
    "tools to finish and verify. No preflight chat. "
    "Supply missing inputs first. If no qualified assignee is available, keep optional work local "
    "and report blocked required delegation. "
    "Declare all tools needed for execution and verification in requires. "
    "Budget timeout_seconds for setup and the full task with headroom. Early completion returns immediately. "
)


def _legacy_delegation_disabled(_arguments, _context):
    raise ValueError("Use MAC MCP list_agents and delegate_tasks in proactive mode.")


def _root_profile_key(tools: list[DynamicTool]) -> str:
    """Version persisted threads by the dynamic-tool protocol they contain.

    Codex 0.144.1 accepts dynamic tools only on ``thread/start``. Its official
    ``thread/resume`` protocol cannot replace them, so resuming a thread with a
    changed schema would give the model and MAC handler different contracts.
    """

    contract = [
        {"name": tool.name, "input_schema": tool.input_schema}
        for tool in sorted(tools, key=lambda item: item.name)
    ]
    digest = hashlib.sha256(
        json.dumps(contract, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return f"{_ROOT_PROFILE_VERSION}:{digest}"


def _external_progress_label(provider: str, kind: str, detail: str) -> str | None:
    """Translate external CLI progress into concise user-facing activity."""
    display = worker_display(provider)
    if kind == "thinking":
        return f"{display} 正在分析任务"
    if kind == "commentary":
        return f"{display} 已汇报阶段进展，正在继续处理"
    if kind != "tool":
        return None
    try:
        tool = str((json.loads(detail) or {}).get("name") or "").lower()
    except (TypeError, ValueError, json.JSONDecodeError):
        tool = ""
    if tool in {"read", "grep", "find", "search", "ls", "glob"}:
        action = "正在查看项目资料"
    elif tool in {"edit", "write", "file_change"}:
        action = "正在修改项目文件"
    elif tool in {"bash", "command", "shell", "command_execution"}:
        action = "正在执行检查或测试"
    elif tool in {"browser", "host_automation"}:
        action = "正在操作本机应用"
    else:
        action = "正在继续执行任务"
    return f"{display} {action}"


def _external_progress_detail(kind: str, detail: str) -> str | None:
    """Keep provider activity useful while excluding tool arguments and output."""

    if kind != "tool":
        return None
    try:
        payload = json.loads(detail) or {}
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = {}
    name = str(payload.get("name") or payload.get("tool") or "").strip()
    return f"工具：{name[:120]}" if name else "工具：编码工具"


def _external_tool_summary(tool_calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Return useful activity evidence without reinjecting tool payloads."""
    names: list[str] = []
    for call in tool_calls:
        name = call.get("name") or call.get("tool") or call.get("type")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return {"count": len(tool_calls), "names": names[:12]}


def _native_child_summary(item: dict[str, Any]) -> str | None:
    """Summarize Codex's official child-agent states without exposing IDs."""

    raw_states = item.get("agentsStates")
    if not isinstance(raw_states, dict) or not raw_states:
        return None
    labels = {
        "pendingInit": "准备中",
        "running": "运行中",
        "interrupted": "已中止",
        "completed": "已完成",
        "errored": "异常",
        "shutdown": "已关闭",
        "notFound": "不可用",
    }
    counts: dict[str, int] = {}
    for value in raw_states.values():
        status = value.get("status") if isinstance(value, dict) else value
        status_text = str(status or "unknown")
        counts[status_text] = counts.get(status_text, 0) + 1
    return "，".join(
        f"{labels.get(status, status)} {count}"
        for status, count in counts.items()
    )


def _upsert_native_child(
    state: _ProgressState,
    thread_id: str,
    *,
    model: str | None = None,
    status: str | None = None,
) -> _AgentExecution:
    key = f"native:{thread_id}"
    existing = state.agent_executions.get(key)
    state.native_child_models[thread_id] = model or state.native_child_models.get(thread_id)
    if existing is None:
        number = sum(row.kind == "native" for row in state.agent_executions.values()) + 1
        display = f"{state.root_provider_name} 子 Agent {number}"
    else:
        display = existing.display
    return _upsert_agent_execution(
        state,
        key,
        display=display,
        kind="native",
        status=status,
        model=model,
    )


def _durable_native_event(event: AgentEvent) -> AgentEvent | None:
    """Keep Codex execution untouched while storing only stable UI boundaries."""

    kind_lower = event.kind.lower()
    if (
        kind_lower.endswith("delta")
        or event.kind
        in {
            "turn/diff/updated",
            "item/commandExecution/terminalInteraction",
        }
        or not event.kind
    ):
        return None

    payload = dict(event.payload)
    item = payload.get("item")
    if event.kind in {EventKind.ACTIVITY_STARTED, EventKind.ACTIVITY_FINISHED} and isinstance(item, dict):
        item_type = str(item.get("type") or "")
        compact_item = {
            key: item[key]
            for key in (
                "type",
                "id",
                "status",
                "command",
                "cwd",
                "processId",
                "exitCode",
                "kind",
                "tool",
                "server",
                "namespace",
                "pluginId",
                "durationMs",
                "path",
                "phase",
                "senderThreadId",
                "receiverThreadIds",
                "agentThreadId",
                "agentPath",
                "model",
                "reasoningEffort",
            )
            if key in item
        }
        if (
            event.kind == EventKind.ACTIVITY_FINISHED
            and item_type == "agentMessage"
            and item.get("delivery") == "async"
            and isinstance(item.get("questions"), list)
        ):
            compact_item["delivery"] = "async"
            compact_item["questions"] = [
                {
                    "title": question["title"],
                    "options": [
                        option for option in (question.get("options") or [])
                        if isinstance(option, str) and option.strip()
                    ] if isinstance(question.get("options"), list) else [],
                }
                for question in item["questions"]
                if isinstance(question, dict)
                and isinstance(question.get("title"), str)
                and question["title"].strip()
            ]
        if item_type == "collabAgentToolCall":
            raw_states = item.get("agentsStates")
            if isinstance(raw_states, dict):
                compact_item["agentsStates"] = {
                    str(thread_id): {"status": state.get("status")}
                    for thread_id, state in raw_states.items()
                    if isinstance(state, dict) and state.get("status")
                }
        if item_type == "commandExecution":
            output = _compact_text(item.get("aggregatedOutput"))
            if output is not None:
                compact_item["aggregatedOutput"] = output
        elif item_type == "fileChange":
            compact_item["changes"] = [
                {
                    "path": change.get("path"),
                    "kind": change.get("kind"),
                }
                for change in item.get("changes", [])
                if isinstance(change, dict)
            ]
        else:
            text = _compact_text(item.get("text"), limit=12_000)
            if text is not None:
                compact_item["text"] = text
        payload["item"] = compact_item

    return AgentEvent(
        kind=event.kind,
        thread_id=event.thread_id,
        turn_id=event.turn_id,
        payload=payload,
    )


def _native_activity_card(
    event_kind: str, item: dict[str, Any], provider: str = "Codex"
) -> tuple[str, str, str] | None:
    """Translate official Codex item lifecycle into user-facing progress.

    Item completion is not project completion.  Every projection therefore
    remains a running progress card until the native turn itself finishes.
    """

    item_type = str(item.get("type") or "")
    status = str(item.get("status") or "")
    started = event_kind == EventKind.ACTIVITY_STARTED or status == "inProgress"
    failed = status in {"failed", "declined"}

    if item_type == "agentMessage":
        text = str(item.get("text") or "").strip()
        if event_kind != EventKind.ACTIVITY_FINISHED or not text:
            return None
        return text[:1_200], "blue", "running"

    if item_type == "subAgentActivity":
        if event_kind != EventKind.ACTIVITY_FINISHED:
            return None
        label = {
            "started": "已启动子 Agent",
            "interacted": "Agent 之间已交换进展",
            "completed": "子 Agent 已返回",
            "interrupted": "子 Agent 已中断",
        }.get(item.get("kind"))
        return (label, "blue", "running") if label else None

    if item_type == "reasoning":
        # Private reasoning lifecycle is protocol noise, not a useful user
        # step. Public commentary remains the source for meaningful progress.
        return None

    if item_type == "plan":
        if started:
            return "正在整理执行步骤", "purple", "running"
        text = str(item.get("text") or "").strip()
        label = f"执行计划：{text[:600]}" if text else "执行计划已更新"
        return label, "blue", "running"

    labels = {
        "commandExecution": (
            "正在检查或验证项目",
            f"已完成一次检查或验证，{provider} 继续处理",
            f"一次检查或验证未通过，{provider} 正在分析",
        ),
        "fileChange": (
            "正在修改项目文件",
            f"项目文件已更新，{provider} 继续处理",
            f"文件修改未完成，{provider} 正在分析",
        ),
        "dynamicToolCall": (
            "正在调用外部编码能力",
            f"外部编码能力已返回，{provider} 继续处理",
            f"外部编码能力未完成，{provider} 正在分析",
        ),
        "nativeToolCall": (
            "正在使用项目工具",
            f"工具已返回结果，{provider} 继续处理",
            f"工具调用未完成，{provider} 正在分析",
        ),
        "mcpToolCall": (
            "正在使用已连接的工具",
            f"工具已返回结果，{provider} 继续处理",
            f"工具调用未完成，{provider} 正在分析",
        ),
        "webSearch": (
            "正在查找所需资料",
            f"资料查找完成，{provider} 继续处理",
            f"资料查找未完成，{provider} 正在分析",
        ),
        "collabAgentToolCall": (
            "正在协调子 Agent",
            "已收到子 Agent 协作状态",
            "子 Agent 协作操作未完成",
        ),
        "contextCompaction": (
            "正在整理较长会话的上下文",
            f"上下文已整理，{provider} 继续处理",
            f"上下文整理未完成，{provider} 正在分析",
        ),
        "imageView": (
            "正在查看项目图片",
            f"图片已查看，{provider} 继续处理",
            f"图片查看未完成，{provider} 正在分析",
        ),
        "imageGeneration": (
            "正在生成图片",
            f"图片已生成，{provider} 继续处理",
            f"图片生成未完成，{provider} 正在分析",
        ),
    }
    wording = labels.get(item_type)
    if wording is None:
        return None
    if started:
        return wording[0], "purple", "running"
    if failed:
        return wording[2], "orange", "running"
    return wording[1], "green", "running"


def _native_activity_detail(item: dict[str, Any]) -> str:
    """Describe the active native tool with a short, redacted summary."""

    item_type = str(item.get("type") or "")
    if item_type == "commandExecution":
        cwd = str(item.get("cwd") or "").strip()
        raw_command = redact_text(str(item.get("command") or "")).replace(
            "\n", " ⏎ "
        )
        command = _progress_text(raw_command, 180)
        parts = [f"命令：{command}" if command else "工具：终端命令"]
        if cwd:
            parts.append(f"目录：{Path(cwd).name}")
        return "；".join(parts)
    if item_type == "fileChange":
        paths = [
            str(change.get("path") or "").strip()
            for change in (item.get("changes") or [])
            if isinstance(change, dict) and str(change.get("path") or "").strip()
        ]
        if paths:
            shown = "、".join(paths[:3])
            suffix = f" 等 {len(paths)} 个文件" if len(paths) > 3 else ""
            return f"文件：{shown}{suffix}"
        return "工具：文件修改"
    if item_type == "nativeToolCall":
        return "工具：" + _progress_text(str(item.get("tool") or "项目工具"), 100)
    if item_type == "mcpToolCall":
        server = str(item.get("server") or "").strip()
        tool = str(item.get("tool") or "").strip()
        name = "/".join(part for part in (server, tool) if part)
        return f"工具：{name}" if name else "工具：已连接能力"
    if item_type == "dynamicToolCall":
        # Dynamic tool identifiers are protocol/API names (for example
        # ``run_external_agent``), not useful mobile UI copy. The provider,
        # model and selection reason are already projected as a real step.
        return "工具：外部 Coding-Agent"
    if item_type == "imageView":
        path = str(item.get("path") or "").strip()
        return f"图片：{Path(path).name}" if path else "工具：图片查看"
    return ""


def _native_status_card(
    event_kind: str, payload: dict[str, Any], provider: str = "Codex"
) -> tuple[str, str, str] | None:
    """Translate official non-item turn status into the shared progress card."""

    if event_kind == EventKind.TURN_STARTED:
        return f"{provider} 已开始处理本轮消息。", "purple", "running"
    if event_kind == EventKind.RETRY:
        phase = payload.get("phase")
        color = "green" if phase == "recovered" else "orange"
        return _continuation_retry_summary(payload), color, "running"
    if event_kind != "error":
        return None
    error = payload.get("error")
    if (
        isinstance(error, dict)
        and native_error_info(error) == "serverOverloaded"
    ):
        if payload.get("willRetry") is True:
            return f"所选模型暂时容量不足，{provider} 正在原生自动重试。", "orange", "running"
        return "所选模型暂时容量不足，本次原生执行正在结束。", "orange", "running"
    if payload.get("willRetry") is True:
        return f"{provider} 正在原生自动重试，尚未启动 MAC 追加续跑。", "orange", "running"
    return f"{provider} 本轮遇到错误，正在结束本轮。", "red", "running"


def _turn_completion_card(status: str) -> tuple[str, str, str]:
    """Map the official turn terminal status without inventing a workflow state."""

    if status == "completed":
        return "本轮处理完成，项目可继续迭代。", "green", "completed"
    if status == "interrupted":
        return "本轮已中止，项目可继续发送新消息。", "orange", "interrupted"
    return "本轮未完成，项目可直接重试。", "red", "failed"


def _turn_failure_detail(result: TurnResult) -> str | None:
    """Return the provider's terminal error without classifying the failure.

    ``turn/completed`` is the authoritative lifecycle event, while some app-
    server versions also emit a preceding ``error`` notification.  Read both
    protocol shapes so the mobile projection does not replace a useful native
    error with the generic phrase "本轮未完成".
    """

    for event in reversed(result.events):
        error: Any = None
        if event.kind == EventKind.TURN_FINISHED:
            turn = event.payload.get("turn")
            if isinstance(turn, dict):
                error = turn.get("error")
        elif event.kind == "error":
            error = event.payload.get("error")
        if isinstance(error, dict):
            error = error.get("message") or native_error_info(error)
        detail = _compact_text(redact_text(str(error or "")), limit=1_200)
        if detail:
            return detail
    return None


class RootAgentEngine:
    """Map one MAC project to one persistent Project Lead thread."""

    def __init__(
        self,
        session: Session,
        runtime: AgentRuntime,
        settings: Settings,
        *,
        bot_account_id: str = "default",
        feishu_bridge: FeishuBridge | None = None,
        lead_runtime_registry: ProjectLeadRuntimeRegistry | None = None,
    ) -> None:
        # ``runtime`` hosts optional external coding-agent tool calls. The
        # Project Lead runtime separately owns the project conversation.
        self.session = session
        self.runtime = runtime
        self.settings = settings
        self.feishu_bridge = feishu_bridge
        self.bind = session.get_bind()
        self.service = ProjectService(session, bot_account_id=bot_account_id)
        self.store = RootSessionStore(
            session, default_provider=settings.project_lead_provider
        )
        self.project: Project | None = None
        self._progress: dict[str, _ProgressState] = {}
        self._progress_delivery_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_progress_delivery: dict[str, str] = {}
        self._progress_last_delivery: dict[str, float] = {}
        self._progress_flush_events: dict[str, asyncio.Event] = {}
        self._progress_min_delivery_interval = 1.5 if feishu_bridge is not None else 0.0
        self._turn_timings: dict[str, _TurnTiming] = {}
        self._turn_handoffs: dict[str, asyncio.Event] = {}
        self._agent_config = load_agent_config(settings.agent_config_path)
        self.lead_runtime_registry = lead_runtime_registry or build_lead_registry(
            lambda: self.settings, lambda: self._agent_config,
        )

    @asynccontextmanager
    async def _edit_turn_settings(self, project_id: str):
        """Edit the saved choices without taking ownership from a running turn."""
        async with await _SETTINGS_LOCKS.acquire(project_id):
            async with get_default_lock_manager().try_acquire(project_id) as idle:
                self.session.expire_all()
                project = self.service.require_project(project_id)
                row = self.store.ensure(project_id, provider=(project.context or {}).get("execution_provider"))
                if (project_id in _PROJECT_RESETTING or (project.context or {}).get("runtime_reset_required")
                        or row.status == "resetting"):
                    raise RuntimeError("清理尚未确认，设置未更改。请先用 /reset 确认停止。")
                # An abandoned startup has no native turn to finish. Preserve its
                # request for recovery instead of deferring the switch forever.
                if (idle and row.status == "running" and not row.active_turn_id
                        and not row.restart_recovery_pending and not project_has_live_work(project_id)):
                    project.context = {**(project.context or {}), "queued_user_request_ts": _now().isoformat()}
                    self.store.finish_active_history_round(project_id, status="interrupted", commit=False)
                    self.store.set_turn(project_id, turn_id=None, status="idle")
                pending = dict(row.next_turn_settings or {})
                current = project.context or {}
                desired = row.next_context(current)
                yield row, pending, desired
                # Only persist keys changed by a command. The active turn can
                # still change unrelated fields, e.g. during provider failover.
                changes = {key: desired.get(key) for key in current.keys() | desired.keys()
                           if current.get(key) != desired.get(key)}
                if changes:
                    pending["context"] = changes
                else:
                    pending.pop("context", None)
                if pending.get("provider") == row.provider:
                    pending.pop("provider")
                if pending != (row.next_turn_settings or {}):
                    row.next_turn_settings = pending
                    row.updated_at = _now()
                    self.session.commit()
                if idle:
                    await self._apply_turn_settings(project, row)

    async def _apply_turn_settings(self, project: Project, row: RootAgentSession) -> None:
        """Called with both locks. Attach choices and clear the pending edit atomically."""
        pending = row.next_turn_settings
        if (not pending or row.restart_recovery_pending
                or row.status != "idle" or row.active_turn_id is not None):
            return
        provider = row.next_provider
        switching = provider != row.provider
        old_model = selected_model(provider, project.context)
        new_model = selected_model(provider, row.next_context(project.context))
        fresh = pending.get("new_thread") or old_model != new_model
        if switching or fresh:
            with _ROOT_THREADS_GUARD:
                handle = _ROOT_THREADS.get(project.id)
            if handle is not None:
                await self._release_root(project.id, handle.runtime)
                # Closing a transport may yield to an emergency reset.
                self.session.refresh(project)
                self.session.refresh(row)
                if (project.id in _PROJECT_RESETTING or (project.context or {}).get("runtime_reset_required")
                        or row.restart_recovery_pending or row.status != "idle" or row.active_turn_id
                        or row.next_turn_settings != pending):
                    raise RuntimeError("会话状态已变化，已保存的设置将在下一轮应用。")
        old_thread_id = row.native_thread_id
        if switching:
            self.store.switch_provider(project.id, provider, commit=False)
        context = row.next_context(project.context)
        if switching or old_model != new_model:
            self._clear_chosen_backend(provider, context, commit=False)
        if fresh:
            row.native_thread_id = None
            context["root_thread_reset_pending"] = True
            meta = {"old_thread_id": old_thread_id, "new_thread_id": None, "replacement_pending": True}
            message = "Native thread reset by explicit user command"
            if old_model != new_model:
                message = "Project default model changed by explicit user command"
                meta.update(old_model=old_model, new_model=new_model, provider=provider)
            self.session.add(EventLog(project_id=project.id, level="INFO", message=message, meta=meta))
        project.context = context
        project.updated_at = row.updated_at = _now()
        row.next_turn_settings = {}
        self.session.commit()

    def _project_multi_agent_mode(self, project: Project) -> tuple[str, bool]:
        return self._mode_from_context(project.context or {})

    def _mode_from_context(self, context: dict) -> tuple[str, bool]:
        override = context.get("codex_multi_agent_mode")
        if override in ("native", "proactive"):
            return override, False
        default = self._agent_config.get("codex_multi_agent_mode")
        return ("proactive" if default == "proactive" else "native"), True

    async def multi_agent_mode(
        self, project_id: str, action: str = "status"
    ) -> tuple[str, bool]:
        """Return the project delegation mode and whether it follows the default."""
        limit = re.fullmatch(r"limit\s+(default|off|[1-9][0-9]*)", action)
        if not limit and action not in ("status", "native", "proactive", "default"):
            raise ValueError("未知派工模式，设置未更改。")
        if limit:
            value = limit[1]
            if value.isdigit():
                try:
                    value = int(value)
                except ValueError:
                    raise ValueError("派工上限不是有效正整数，设置未更改。") from None
        if action == "status":
            self.session.expire_all()
            project = self.service.require_project(project_id)
            row = self.store.settings_view(project)
            if not self.lead_runtime_registry.supports_mcp(row.next_provider):
                raise RuntimeError("当前助手暂未接入 MAC 派工工具，无法使用 `/multi`。")
            return self._mode_from_context(row.next_context(project.context))
        async with self._edit_turn_settings(project_id) as (row, _, context):
            if not self.lead_runtime_registry.supports_mcp(row.next_provider):
                raise RuntimeError("当前助手暂未接入 MAC 派工工具，无法使用 `/multi`。")
            if limit:
                if value == "default":
                    context.pop(BATCH_LIMIT_KEY, None)
                else:
                    context[BATCH_LIMIT_KEY] = value
            elif action == "default":
                context.pop("codex_multi_agent_mode", None)
            else:
                context["codex_multi_agent_mode"] = action
            return self._mode_from_context(context)

    async def set_lead_provider(
        self, project_id: str, provider: str
    ) -> tuple[str, str]:
        if provider not in self.lead_runtime_registry.available_providers():
            raise RuntimeError("该助手尚未接入项目主会话，不能安全切换。")
        async with self._edit_turn_settings(project_id) as (row, pending, context):
            if row.provider == provider:
                self._clear_chosen_backend(provider, context)
            context.pop("quota_failover", None)
            pending["provider"] = provider
            return row.next_provider, provider

    async def run(self, project_id: str, trigger: str, **kwargs: Any) -> TurnResult | None:
        async with _project_work(project_id):
            return await self._run(project_id, trigger, **kwargs)

    async def _wait_for_report_review(
        self, project_id: str, scheduled_at: datetime, request: str,
    ) -> None:
        """An input already queued before delivery must not overtake that review."""
        review = self.session.exec(
            select(ProjectOwnerReview)
            .where(ProjectOwnerReview.project_id == project_id,
                   ProjectOwnerReview.created_at >= scheduled_at,
                   ProjectOwnerReview.native_turn_id.is_not(None))
            .order_by(ProjectOwnerReview.created_at.desc()).limit(1)
        ).first()
        if not review or review.status not in {"pending", "running"}:
            return
        if not self.service.is_project_owner_enabled(project_id):
            return
        # The original enqueue may have happened while the previous turn
        # was still running. Give the human instruction priority over an
        # automatic Owner continuation and preserve it across a restart.
        self.session.expire_all()
        if not (self.service.require_project(project_id).context or {}).get("queued_user_request_ts"):
            self.store.pend_queued_request(project_id, request, scheduled_at=scheduled_at)
        if review.status == "pending":
            schedule_project_owner_review(self.bind, self.runtime, self.settings, review.id)
        with _ROOT_TURN_TASKS_GUARD:
            task = _OWNER_REVIEW_TASKS.get(review.id)
        if task is not None:
            if isinstance(task, ConcurrentFuture):
                task = asyncio.wrap_future(task)
            # A review failure is recorded on its own card. It does not
            # discard the queued input, and cancelling input cannot cancel it.
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            self.session.expire_all()

    async def _run(
        self,
        project_id: str,
        trigger: str,
        *,
        actor_open_id: str | None = None,
        scheduled_monotonic: float | None = None,
        scheduled_at: datetime | None = None,
        visible_request: str | None = None,
        request_origin: str = "human",
        parent_decision_id: str | None = None,
        reply_context: dict[str, Any] | None = None,
        expected_thread_id: str | None = None,
        recovery_thread_id: str | None = None,
    ) -> TurnResult | None:
        project = self.service.require_project(project_id)
        if project.bot_account_id != self.service.bot_account_id:
            self.service.bot_account_id = project.bot_account_id
        self.project = project
        if (project.context or {}).get("runtime_reset_required"):
            raise ProjectResetError("上次 /reset 尚未确认清理成功，请先重新执行 /reset。")
        current_user_request = (
            visible_request if visible_request is not None else trigger
        )
        lock = await get_default_lock_manager().acquire(project_id)
        async with lock:
            if scheduled_at is not None and request_origin in {"human", "human_aligned"}:
                await self._wait_for_report_review(project_id, scheduled_at, trigger)
            if request_origin == "system_recovery" and not recovery_thread_id and scheduled_at:
                self.session.expire_all()
                row = self.store.ensure(project_id)
                if row.updated_at > scheduled_at or row.active_turn_id or row.restart_recovery_pending:
                    return
            while True:
                with _ROOT_THREADS_GUARD:
                    stop = _ROOT_STOPS.get(project_id)
                if stop is not None:
                    try:
                        await asyncio.shield(asyncio.wrap_future(stop))
                    except Exception:
                        # The stop callers receive the error. Queued input can
                        # proceed once the stop has released the turn boundary.
                        pass
                    continue
                # Closing a cached runtime may await a stop. Never do that
                # under _ROOT_THREADS_GUARD. Recheck before beginning work.
                if recovery_thread_id is None and not expected_thread_id:
                    async with await _SETTINGS_LOCKS.acquire(project_id):
                        self.session.expire_all()
                        if project_id in _PROJECT_RESETTING or (project.context or {}).get("runtime_reset_required"):
                            raise ProjectResetError("清理尚未确认，请先重新执行 /reset。")
                        await self._apply_turn_settings(project, self.store.settings_view(project))
                with _ROOT_THREADS_GUARD:
                    if project_id in _ROOT_STOPS:
                        continue
                    self.session.expire_all()
                    # The recovery scanner and the Feishu account run in different
                    # processes. A locally queued recovery may predate the reset.
                    context = self.service.require_project(project_id).context or {}
                    if context.get("runtime_reset_required"):
                        raise ProjectResetError("清理尚未确认，请先重新执行 /reset。")
                    if request_origin == "system_recovery" and (
                        context.get("auto_recovery_paused")
                        or (scheduled_at and scheduled_at.isoformat() <= context.get("auto_recovery_cancelled_at", ""))
                    ):
                        return
                    interrupted = None
                    if recovery_thread_id is not None:
                        recovery = self.store.get_restart_recovery(project_id)
                        if recovery is None or recovery[0] != recovery_thread_id:
                            return
                    elif request_origin in {"human", "human_aligned"}:
                        # A human message can win the lock before the scheduled restart.
                        # Resume once on the original thread with that message included.
                        # The later startup job sees the consumed marker and exits.
                        interrupted = self.store.get_restart_recovery(project_id)
                        if interrupted:
                            recovery_thread_id, previous_request, _, previous_parent = interrupted
                            history = latest_project_human_context(
                                self.service, project_id, parent_decision_id=previous_parent,
                            )
                            trigger = (
                                build_restart_recovery_trigger(previous_request, history)
                                + "\n\n用户最新消息（优先于上面的恢复请求）：\n" + trigger
                            )
                    if expected_thread_id and request_origin == "project_owner" and parent_decision_id:
                        decision = self.service.get_project_decision(parent_decision_id)
                        if not decision or decision.project_id != project_id or decision.status != "applied":
                            return
                        if (not self.service.is_project_owner_enabled(project_id)
                                or project.status != "active"
                                or not self.store.matches_async_card_thread(project_id, expected_thread_id)
                                or _newer_external_human_round(self.service, project_id, after=decision.created_at)):
                            self.service.update_project_decision(
                                decision.id, status="superseded", execution_status="superseded",
                            )
                            return
                    if expected_thread_id and not self.store.matches_async_card_thread(
                        project_id, expected_thread_id
                    ):
                        raise ProjectThreadChangedError("原 Codex 会话已切换，这条卡片答复未发送。")
                    if interrupted:
                        begun = self.store.begin_turn(
                            project_id, user_request=previous_request, request_origin="system_recovery",
                            parent_decision_id=previous_parent,
                        )
                        self.store.append_history_instruction(
                            project_id, current_user_request, actor_open_id=actor_open_id,
                            origin=request_origin, reply_context=reply_context,
                        )
                    else:
                        begun = self.store.begin_turn(
                            project_id,
                            user_request=current_user_request,
                            actor_open_id=actor_open_id,
                            request_origin=request_origin,
                            parent_decision_id=parent_decision_id,
                            reply_context=reply_context,
                        )
                    break
            # The startup job was claimed by its durable handoff id. Only a
            # real native id may enter thread/resume or dispatch recovery.
            if recovery_thread_id and not begun.native_thread_id:
                recovery_thread_id = None
            run_started = monotonic()
            request_scheduled_at = scheduled_monotonic or run_started
            self._turn_timings[project_id] = _TurnTiming(
                scheduled=request_scheduled_at,
                run_started=run_started,
                history_round_id=begun.active_history_round_id,
                dispatch_recovery=(_DispatchRecovery(recovery_thread_id, begun.active_history_round_id)
                                   if recovery_thread_id and begun.active_history_round_id else None),
                provider=begun.provider,
            )
            project = self.service.require_project(project_id)
            root: ProjectLeadRuntime | None = None
            heartbeat: asyncio.Task[None] | None = None
            native_turn_completed = False
            handoff = self._turn_handoffs[project_id] = asyncio.Event()
            try:
                if request_origin == "human_aligned":
                    settled_alignment = []
                    for decision in self.service.get_project_decisions(
                        project.id, limit=100
                    ):
                        payload = decision.answer_payload or {}
                        if (
                            decision.decision_type == "alignment"
                            and decision.status == "resolved_by_user"
                            and str(payload.get("source_request") or "").strip()
                            == str(current_user_request or "").strip()
                            and decision.user_override
                        ):
                            settled_alignment.append(decision)
                    if settled_alignment:
                        settled_alignment.sort(key=lambda item: item.updated_at)
                        settled_text = "\n".join(
                            f"- {item.decision} → 用户选择：{item.user_override}"
                            for item in settled_alignment
                        )
                        trigger = (
                            f"{trigger}\n\n[以下是本次执行前多轮对齐中用户已经明确"
                            "选择的全部结果边界。它们共同生效，不得只保留最后一项：]\n"
                            f"{settled_text}"
                        )
                current = monotonic()
                provider_name = self.lead_runtime_registry.display_name(begun.provider)
                initial_model = lead_backend_model(self.settings, begun.provider, project.context)
                progress_state = _ProgressState(
                    started_monotonic=current,
                    last_event_monotonic=current,
                    last_event_at=datetime.now().astimezone(),
                    label="正在准备项目上下文",
                    root_provider_name=provider_name,
                    root_model=initial_model,
                    model=initial_model,
                    executor=f"{provider_name} Root",
                )
                # Short native Codex turns may answer directly without a
                # commentary or tool event. Seed one truthful big step from
                # the already-visible user request so the progress card does
                # not depend on commentary being emitted by chance.
                _start_progress_big_step(
                    progress_state,
                    current_user_request,
                    executor=f"{provider_name} Root",
                    model=initial_model,
                )
                self._progress[project_id] = progress_state
                self._queue_progress_snapshot(
                    project_id,
                    event_identity=generate_id("root-start"),
                )
                heartbeat = asyncio.create_task(
                    self._progress_heartbeat(project_id),
                    name=f"mac-progress-{project_id}",
                )
                root, result = await self._run_with_failover(
                    project, trigger, progress_state, expected_thread_id=expected_thread_id,
                    **({"recovery_thread_id": recovery_thread_id} if recovery_thread_id else {}),
                )
                with _ROOT_THREADS_GUARD:
                    handle = _ROOT_THREADS.get(project_id)
                    shutdown_round_id = (
                        handle.shutdown_round_id
                        if handle is not None and handle.runtime is root
                        and handle.shutdown_round_id != handle.stop_round_id
                        # A manual stop can still be awaiting the native acknowledgement.
                        and project_id not in _ROOT_STOPS
                        else None
                    )
                    restart_queued = False
                    if shutdown_round_id is not None and result.status == "interrupted":
                        # Commit the continuation before any await or idle projection.
                        restart_queued = self.store.mark_shutdown_interrupted_for_recovery(
                            project_id, shutdown_round_id, native_interruption_confirmed=True
                        )
                timing = self._turn_timings[project_id]
                timing.mark_once("turn_completed")
                progress_state.root_usage = timing.turn_token_usage()
                reports = self._stage_turn_report(
                    project, result, user_request=current_user_request,
                    request_origin=request_origin, parent_decision_id=parent_decision_id,
                )
                self.store.finish_active_history_round(
                    project_id,
                    status=(
                        "delivery_pending" if reports
                        else "missing_report" if result.status == "completed"
                        else result.status
                    ),
                    native_turn_id=result.turn_id,
                    commit=False,
                )
                self.store.set_turn(project_id, turn_id=None, status="idle")
                native_turn_completed = True
                handoff.set()
                await self._stop_progress_heartbeat(heartbeat)
                heartbeat = None
                await self._flush_progress_snapshots(project_id)
                try:
                    await self._publish_turn_status(
                        project,
                        result,
                        restart_queued=restart_queued,
                        user_request=current_user_request,
                        request_origin=request_origin,
                        parent_decision_id=parent_decision_id,
                        reports=reports,
                    )
                except Exception:
                    logger.warning(
                        "Root completion projection failed for %s",
                        project_id,
                        exc_info=True,
                    )
                if result.final_message:
                    try:
                        await self._publish_final(
                            project,
                            result,
                            visible_request=current_user_request,
                            request_origin=request_origin,
                            parent_decision_id=parent_decision_id,
                            reports=reports,
                        )
                    except Exception:
                        logger.warning(
                            "Root final projection failed for %s",
                            project_id,
                            exc_info=True,
                        )
                timing.mark_once("final_card")
                timing.mark_once("postprocess_completed")
                self._persist_turn_timing(project_id, result.status, result.turn_id)
                return result
            except BaseException as exc:
                await self._stop_progress_heartbeat(heartbeat)
                heartbeat = None
                if isinstance(exc, asyncio.CancelledError):
                    await self._cancel_progress_snapshots(project_id)
                else:
                    await self._flush_progress_snapshots(project_id)
                if root is None:
                    with _ROOT_THREADS_GUARD:
                        handle = _ROOT_THREADS.get(project_id)
                    if handle is not None:
                        root = handle.runtime
                if root is not None:
                    try:
                        await self._release_root(project_id, root)
                    except Exception:
                        logger.warning(
                            "Failed to close failed native Agent transport for %s",
                            project_id,
                            exc_info=True,
                        )
                    finally:
                        root = None
                # A failed commit leaves SQLAlchemy's Session unusable until a
                # rollback. Recovery uses a new short transaction so cleanup
                # cannot be prevented by the failure that triggered it.
                reported_exc = (
                    exc
                    if isinstance(exc, Exception)
                    else RuntimeError(SHUTDOWN_INTERRUPTED_ERROR)
                )
                if native_turn_completed:
                    # Result delivery and Owner review are post-processing.
                    # A shutdown here must not replay a Codex turn that already
                    # completed and may already have changed the workspace.
                    try:
                        self.store.set_turn(
                            project_id, turn_id=None, status="idle", error=None
                        )
                    except Exception:
                        logger.warning(
                            "Failed to keep completed Root turn idle during shutdown",
                            exc_info=True,
                        )
                else:
                    await self._recover_failed_turn(
                        project_id,
                        reported_exc,
                        user_request=current_user_request if isinstance(exc, Exception) else None,
                        request_origin=request_origin,
                        parent_decision_id=parent_decision_id,
                    )
                timing = self._turn_timings.get(project_id)
                if timing is not None:
                    timing.mark_once("turn_completed")
                    timing.mark_once("final_card")
                    timing.mark_once("postprocess_completed")
                    self._persist_turn_timing(project_id, "failed", None)
                raise
            finally:
                handoff.set()
                self._turn_handoffs.pop(project_id, None)
                await self._stop_progress_heartbeat(heartbeat)
                self._progress.pop(project_id, None)
                self._turn_timings.pop(project_id, None)

    async def steer(self, project_id: str, text: str, **kwargs: Any) -> bool:
        async with _project_work(project_id):
            return await self._steer(project_id, text, **kwargs)

    async def _steer(
        self,
        project_id: str,
        text: str,
        *,
        actor_open_id: str | None = None,
        visible_request: str | None = None,
        reply_context: dict[str, Any] | None = None,
        expected_thread_id: str | None = None,
        origin: str = "human_steer",
    ) -> bool:
        if project_id in _PROJECT_RESETTING or (
            self.service.require_project(project_id).context or {}
        ).get("runtime_reset_required"):
            raise ProjectResetError("项目正在重置或清理尚未确认，请 /reset 成功后重新发送。")
        row = self.store.ensure(project_id)
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project_id)
        if (
            handle is None
            or row.status not in {"running", "owner_reviewing", "waiting_user"}
        ):
            return False
        current = asyncio.get_running_loop()
        # Durable state can lag the native turn boundary in both directions:
        # a finished turn may leave the row marked running with no turn id,
        # or the row may not yet carry the newly started turn id.
        active_turn_id = row.active_turn_id or getattr(
            handle.runtime, "active_turn_id", None
        )
        if not active_turn_id:
            # A native steer cannot be addressed without a turn id (Codex
            # rejects a null expectedTurnId). Queue the input as a new turn
            # instead of burning a round trip on a request that must fail.
            return False

        async def apply_steer() -> None:
            if expected_thread_id:
                with Session(self.bind) as session:
                    if not RootSessionStore(session).matches_async_card_thread(
                        project_id, expected_thread_id
                    ):
                        raise ProjectThreadChangedError(
                            "原 Codex 会话已切换，这条卡片答复未发送。"
                        )
                if handle.provider != ASYNC_CARD_PROVIDER or handle.runtime.thread_id != expected_thread_id:
                    raise ProjectThreadChangedError(
                        "原 Codex 会话已切换，这条卡片答复未发送。"
                    )
            await handle.runtime.steer(active_turn_id, text)
            if handle.engine is not None:
                handle.engine._record_steered_message(
                    project_id,
                    visible_request if visible_request is not None else text,
                    actor_open_id=actor_open_id,
                    reply_context=reply_context,
                    origin=origin,
                )

        try:
            if handle.loop is current:
                await apply_steer()
            elif handle.loop.is_running():
                pending = asyncio.run_coroutine_threadsafe(
                    apply_steer(), handle.loop
                )
                await asyncio.wrap_future(pending)
            else:
                return False
        except ProjectThreadChangedError:
            raise
        except ProjectLeadRuntimeError:
            # Durable state can briefly lag the native turn boundary. Preserve
            # the user's message by letting the caller enqueue it as the next
            # turn instead of dropping the Feishu event.
            logger.warning(
                "Native steer rejected for %s; queueing input as a new turn",
                project_id,
                exc_info=True,
            )
            return False
        return True

    async def rotate_progress_for_timeline_event(self, project_id: str) -> bool:
        """Move live progress onto a new chronological card segment.

        Provider turn ownership and Feishu chronology are independent.  A
        newer human-visible event freezes the previous card even when the
        provider will accept the message through ``turn/steer`` in the same
        native turn.
        """

        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project_id)
        target = (
            handle.engine
            if handle is not None and handle.engine is not None
            else self
        )

        async def rotate() -> bool:
            return await target._rotate_progress_for_timeline_event(project_id)

        current = asyncio.get_running_loop()
        if handle is None or handle.loop is current:
            return await rotate()
        if not handle.loop.is_running():
            return False
        pending = asyncio.run_coroutine_threadsafe(rotate(), handle.loop)
        return await asyncio.wrap_future(pending)

    def _record_steered_message(
        self,
        project_id: str,
        visible_request: str,
        *,
        actor_open_id: str | None = None,
        reply_context: dict[str, Any] | None = None,
        origin: str = "human_steer",
    ) -> None:
        """Expose an accepted native steer on the owning turn's progress card.

        The user message is already durable in the provider thread.  This is a
        presentation projection only: it does not create a second turn or a
        receipt card.  A pending question suspends the progress projection, so
        its newer question card is updated by the Feishu adapter instead.
        """

        self.store.append_history_instruction(
            project_id,
            visible_request,
            origin=origin,
            actor_open_id=actor_open_id,
            reply_context=reply_context,
        )
        state = self._progress.get(project_id)
        if state is None:
            return
        state.last_event_monotonic = monotonic()
        state.last_event_at = datetime.now().astimezone()
        if state.projection_suspended:
            return
        compact = _progress_text(visible_request, 220)
        _record_progress_small_step(
            state,
            key=generate_id("user-steer"),
            label="已收到本轮补充",
            status="completed",
            detail=compact or None,
        )
        state.label = f"{state.root_provider_name} 正在结合最新补充继续处理"
        self._queue_progress_snapshot(
            project_id,
            event_identity=generate_id("root-steer"),
        )

    async def interrupt(self, project_id: str) -> bool:
        """Stop the current provider work without ending its persistent thread."""
        interrupted, _ = await self.stop_turn(project_id)
        return interrupted

    async def stop_turn(self, project_id: str) -> tuple[bool, tuple[str, ...]]:
        """Return the stop result and obsolete card IDs from the same boundary."""
        with _ROOT_THREADS_GUARD:
            stop = _ROOT_STOPS.get(project_id)
            if stop is None:
                self.session.expire_all()
                row = self.store.ensure(project_id)
                turn_id = row.active_turn_id
                round_id = row.active_history_round_id
                handle = _ROOT_THREADS.get(project_id)
                close_result = handle.close_result if handle is not None else None
                shutdown_round_id = handle.shutdown_round_id if handle is not None else None
                handoff_start = (
                    round_id is not None
                    and _ROOT_HANDOFF_STARTS.get(project_id) == round_id
                    and (handle is None or handle.provider == (row.provider_handoff or {}).get("to_provider"))
                )
                if handoff_start or handle is None or not (
                    round_id or turn_id or shutdown_round_id or handle.runtime.active_turn_id
                ):
                    card_ids = self._expire_stopped_interactions(self.service, project_id)
                    if not (handoff_start or row.restart_recovery_pending):
                        self.session.commit()
                        return False, card_ids
                    if handle is not None:
                        handle.stop_round_id = handle.shutdown_round_id
                    self.store.finish_provider_handoff(project_id, "interrupted", commit=False)
                    self.store.finish_active_history_round(
                        project_id, status="interrupted", commit=False
                    )
                    self.store.set_turn(
                        project_id, turn_id=None, status="idle", restart_recovery_pending=False
                    )
                    return True, card_ids
                if close_result is None and not handle.loop.is_running():
                    raise RuntimeError("执行线程不可用，无法确认已停止。")
                round_id = round_id or shutdown_round_id
                stop = _ROOT_STOPS[project_id] = ConcurrentFuture()
                start_stop = True
            else:
                start_stop = False
        if not start_stop:
            return await asyncio.shield(asyncio.wrap_future(stop))

        async def stop_provider_work() -> tuple[bool, tuple[str, ...]]:
            interrupted = False
            cleanup_error = None
            if close_result is not None:
                if not await asyncio.shield(asyncio.wrap_future(close_result)):
                    raise RuntimeError("执行进程退出尚未确认。")
            else:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _STOP_PROVIDER_SECONDS
                interrupted = await asyncio.wait_for(
                    handle.runtime.interrupt(turn_id), timeout=_STOP_PROVIDER_SECONDS
                )
                if interrupted:
                    try:
                        await asyncio.wait_for(
                            handle.runtime.clean_background_terminals(),
                            timeout=deadline - loop.time(),
                        )
                    except Exception as exc:
                        cleanup_error = exc
            with _ROOT_THREADS_GUARD, Session(self.bind) as session:
                store = RootSessionStore(session)
                row = store.ensure(project_id)
                same_active_round = (
                    row.active_history_round_id == round_id
                    if round_id is not None
                    else turn_id is not None and row.active_turn_id == turn_id
                )
                same_interrupted_round = False
                if round_id is not None and row.active_history_round_id is None and row.status == "idle":
                    latest = session.exec(
                        select(ProjectHistoryRound)
                        .where(ProjectHistoryRound.project_id == project_id)
                        .order_by(ProjectHistoryRound.sequence.desc())
                        .limit(1)
                    ).first()
                    same_interrupted_round = (
                        latest is not None and latest.id == round_id
                        and latest.report_status == "interrupted"
                    )
                same_round = same_active_round or same_interrupted_round
                stopped = same_round and (
                    interrupted or row.restart_recovery_pending or close_result is not None
                )
                if same_round or (round_id is None and turn_id is None):
                    card_ids = self._expire_stopped_interactions(
                        ProjectService(session), project_id
                    )
                else:
                    card_ids = ()
                if stopped:
                    store.finish_provider_handoff(project_id, "interrupted", commit=False)
                    store.finish_active_history_round(
                        project_id, status="interrupted", commit=False
                    )
                    store.set_turn(
                        project_id, turn_id=None, status="idle", restart_recovery_pending=False
                    )
                    handle.stop_round_id = round_id
                else:
                    session.commit()
            if cleanup_error is not None:
                raise BackgroundTerminalCleanupError(card_ids) from cleanup_error
            return interrupted or stopped, card_ids

        def finish_stop(done):
            with _ROOT_THREADS_GUARD:
                _ROOT_STOPS.pop(project_id, None)
            try:
                stop.set_result(done.result())
            except Exception as exc:
                stop.set_exception(exc)
            except asyncio.CancelledError:
                stop.set_exception(RuntimeError("停止请求被取消，无法确认已停止。"))

        current = asyncio.get_running_loop()
        operation = stop_provider_work()
        try:
            if close_result is not None or handle.loop is current:
                pending = asyncio.create_task(operation)
            else:
                pending = asyncio.run_coroutine_threadsafe(operation, handle.loop)
        except RuntimeError as exc:
            operation.close()
            pending = ConcurrentFuture()
            pending.set_exception(exc)
        pending.add_done_callback(finish_stop)
        return await asyncio.shield(asyncio.wrap_future(stop))

    @staticmethod
    def _expire_stopped_interactions(
        service: ProjectService, project_id: str
    ) -> tuple[str, ...]:
        interactions = service.expire_pending_question_interactions(
            project_id, resolution_source="turn_stopped", commit=False
        )
        return tuple(item.card_message_id for item in interactions if item.card_message_id)

    def _fence_native(self, project_id: str, witness: dict | None = None) -> None:
        # Update only the control keys. The running turn has a separate
        # Session and may still be recording unrelated project information.
        self.session.execute(
            update(RootAgentSession).where(RootAgentSession.project_id == project_id).values(
                next_turn_settings=func.json_remove(
                    RootAgentSession.next_turn_settings, "$.context.codex_multi_agent_mode"
                )
            ).execution_options(synchronize_session=False)
        )
        context = func.json_set(
            func.json_remove(Project.context, "$.queued_user_request_ts", "$.auto_recovery_last_attempt_ts"),
            "$.codex_multi_agent_mode", "native",
            "$.runtime_reset_required", func.json("true"),
            "$.auto_recovery_paused", func.json("true"),
            "$.auto_recovery_cancelled_at", _now().isoformat(),
        )
        if witness:
            context = func.json_insert(context, "$.runtime_reset_host_witness",
                                       func.json(json.dumps(witness)))
        self.session.execute(
            update(Project).where(Project.id == project_id).values(
                context=context, updated_at=_now(),
            ).execution_options(synchronize_session=False)
        )

    async def emergency_native(self, project_id: str) -> None:
        """Disable MAC dispatch at ingress, even if the owner loop is wedged."""
        self.session.expire_all()
        live = self.store.settings_view(self.service.require_project(project_id))
        if not self.lead_runtime_registry.supports_mcp(live.provider):
            raise RuntimeError("当前助手暂未接入 MAC 派工工具，无法使用 `/multi`。")
        # If the owner loop cannot even begin cleanup, a later /reset still
        # needs evidence of which old host must have exited after a restart.
        try:
            witness = snapshot_host_execution()
        except Exception:
            logger.warning("Could not snapshot host at ingress, retrying during reset", exc_info=True)
            witness = None
        self._fence_native(project_id, witness)
        await self.service.log_event(project_id, "WARNING", "Explicit /multi emergency requested")
        self.session.commit()
        with _ROOT_THREADS_GUARD:
            _PROJECT_NATIVE_RESET.add(project_id)
            _PROJECT_RESETTING.add(project_id)
        try:
            await self.reset_project_runtime(project_id)
        except Exception as exc:
            raise ProjectResetError(str(exc)) from exc

    async def reset_project_runtime(self, project_id: str) -> None:
        """Force-stop only this project's execution; retain native history."""
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project_id)
        with _SERVICE_LOOP_GUARD:
            target = handle.loop if handle is not None else _SERVICE_LOOP
        current = asyncio.get_running_loop()
        if target is not None and target is not current:
            if not target.is_running():
                raise RuntimeError("执行线程不可用，无法确认清理；未宣称恢复成功。")
            pending = asyncio.run_coroutine_threadsafe(
                self._reset_on_owner_loop(project_id), target
            )
            try:
                timeout = 10 if project_id in _PROJECT_NATIVE_RESET else 75
                await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(pending)), timeout)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("重置执行线程未及时响应；清理结果尚未确认，请勿认为已经恢复。") from exc
        else:
            await self._reset_on_owner_loop(project_id)

    async def _reset_on_owner_loop(self, project_id: str) -> None:
        async def execute() -> None:
            # The command and owning execution may use different loops and
            # SQLAlchemy Sessions. Never move the handler Session across them.
            with Session(self.bind) as session:
                engine = RootAgentEngine(
                    session, self.runtime, self.settings,
                    bot_account_id=self.service.bot_account_id,
                )
                await engine._force_reset(project_id)

        task = _PROJECT_RESET_TASKS.get(project_id)
        if task is None or task.done():
            task = asyncio.create_task(execute(), name=f"mac-reset-{project_id}")
            _PROJECT_RESET_TASKS[project_id] = task
            # Retrieve failures even if a disconnected command caller stops
            # waiting. Keep cleanup alive independently of message transport.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.shield(task)

    async def _force_reset(self, project_id: str) -> None:
        current = asyncio.get_running_loop()
        project = self.service.require_project(project_id)
        previous_status = self.store.ensure(project_id).status
        old_witness = (project.context or {}).get("runtime_reset_host_witness")
        with _ROOT_THREADS_GUARD:
            _PROJECT_RESETTING.add(project_id)
            _PROJECT_RESET_EPOCH[project_id] = _PROJECT_RESET_EPOCH.get(project_id, 0) + 1
            handle = _ROOT_THREADS.get(project_id)
            work = list(_PROJECT_WORK.get(project_id, ()))
        try:
            project.context = {
                **(project.context or {}), "runtime_reset_required": True,
                "runtime_reset_at": _now().isoformat(),
            }
            self.session.add(project)
            self.session.commit()
            # Retain the original witness across retries. Replacing it with
            # the new worker's PID would prevent post-restart recovery.
            witness = old_witness or snapshot_host_execution()
            project.context = {**project.context, "runtime_reset_host_witness": witness}
            self.session.add(project)
            self.session.commit()
            if handle is None and not work and previous_status in {"running", "waiting_user", "owner_reviewing", "resetting"}:
                if not old_witness or not host_execution_has_exited(old_witness):
                    raise RuntimeError("没有执行归属记录，且旧宿主或其执行仍未确认退出；不能安全清理。请先由维护者核查旧进程，再 /reset。")
            # Do not acquire the project lock or depend on a JSON-RPC reply:
            # both may be exactly what is wedged. Cancellation releases host
            # waits; close uses the owned OS process group, not a name search.
            waits = set()
            for task in work:
                if task.get_loop() is current:
                    task.cancel()
                    waits.add(task)
                    continue
                # Feishu handlers own short-lived loops in other threads.
                # Register completion on that loop before cancellation, so
                # its run_until_complete may close immediately afterwards.
                # Awaiting a second coroutine there would race loop shutdown.
                stopped: ConcurrentFuture = ConcurrentFuture()

                def cancel_and_observe(target=task, result=stopped) -> None:
                    def completed(done) -> None:
                        error = None if done.cancelled() else done.exception()
                        if error is None:
                            result.set_result(None)
                        else:
                            result.set_exception(error)

                    if target.done():
                        completed(target)
                    else:
                        target.add_done_callback(completed)
                        target.cancel()

                if task.done():
                    cancel_and_observe()
                elif not task.get_loop().is_running():
                    stopped.set_exception(RuntimeError("旧消息执行线程不可用，无法确认退出。"))
                else:
                    try:
                        task.get_loop().call_soon_threadsafe(cancel_and_observe)
                    except RuntimeError as exc:
                        stopped.set_exception(exc)
                waits.add(asyncio.wrap_future(stopped))
            cleanup = (
                asyncio.create_task(self._release_root(project_id, handle.runtime))
                if handle is not None else None
            )
            if cleanup is not None:
                waits.add(cleanup)
            if waits:
                done, pending = await asyncio.wait(waits, timeout=_RESET_WAIT_SECONDS)
                if pending:
                    for task in pending:
                        task.add_done_callback(lambda item: None if item.cancelled() else item.exception())
                    raise RuntimeError("旧执行或进程清理超时，尚未确认停止；项目保持隔离，可再次 /reset。")
                if cleanup is not None:
                    cleanup.result()  # Failure must keep the project fenced.
                for task in done:
                    if not task.cancelled():
                        error = task.exception()
                        if error is not None:
                            raise RuntimeError(f"旧执行清理失败：{error}") from error

            self.session.expire_all()
            self.service.expire_pending_question_interactions(
                project_id, resolution_source="project_reset"
            )
            for interaction in self.session.exec(select(QuestionInteraction).where(
                QuestionInteraction.project_id == project_id,
                QuestionInteraction.status == "resolving",
            )).all():
                interaction.status = "expired"
                interaction.resolution_source = "project_reset"
                self.session.add(interaction)
            for review in self.session.exec(select(ProjectOwnerReview).where(
                ProjectOwnerReview.project_id == project_id,
                ProjectOwnerReview.status.in_(("pending", "running")),
            )).all():
                self.service.supersede_project_owner_review(review.id)
            self.store.finish_active_history_round(project_id, status="interrupted")
            row = self.store.set_turn(project_id, turn_id=None, status="idle")
            row.restart_recovery_pending = False
            self.session.add(row)
            project = self.service.require_project(project_id)
            context = dict(project.context or {})
            context.pop("runtime_reset_required", None)
            context.pop("runtime_reset_host_witness", None)
            # A cancelled turn may have flushed an older context during close.
            if project_id in _PROJECT_NATIVE_RESET:
                context["codex_multi_agent_mode"] = "native"
            if project_id in _PROJECT_NATIVE_RESET or context.get("auto_recovery_paused"):
                context["auto_recovery_paused"] = True
                context["auto_recovery_cancelled_at"] = _now().isoformat()
                context.pop("queued_user_request_ts", None)
                context.pop("auto_recovery_last_attempt_ts", None)
            project.context = context
            self.session.add(project)
            await self.service.log_event(project_id, "INFO", "Project execution reset by explicit /reset", {
                "native_thread_id": row.native_thread_id,
                "cancelled_host_tasks": len(work), "process_cleanup_confirmed": True,
            })
            self.session.commit()
            with _ROOT_THREADS_GUARD:
                if _ROOT_THREADS.get(project_id) is handle:
                    _ROOT_THREADS.pop(project_id, None)
                _PROJECT_RESET_EPOCH[project_id] += 1
                _PROJECT_RESETTING.discard(project_id)
                _PROJECT_NATIVE_RESET.discard(project_id)
        except BaseException as exc:
            self.session.rollback()
            self.session.expire_all()
            row = self.store.set_turn(project_id, turn_id=None, status="resetting", error=str(exc))
            row.restart_recovery_pending = False
            self.session.add(row)
            if project_id in _PROJECT_NATIVE_RESET:
                self._fence_native(project_id, old_witness)
            self.session.commit()
            raise

    async def start_new_thread(
        self, project_id: str
    ) -> tuple[str | None, str | None]:
        """Detach at an idle boundary. Never create an empty native thread."""
        async with self._edit_turn_settings(project_id) as (row, pending, _):
            pending["new_thread"] = True
            return row.native_thread_id, None

    async def list_lead_models(self, project_id: str) -> list[dict[str, Any]]:
        project = self.service.require_project(project_id)
        provider = self.store.settings_view(project).next_provider
        return await lead_models(self.settings, provider, Path(project.workspace_path))

    async def set_lead_model(
        self, project_id: str, model: str | None, *, expected_provider: str | None = None
    ) -> tuple[str | None, str | None]:
        """Validate against the selected assistant, including an earlier /agent edit."""
        async with self._edit_turn_settings(project_id) as (row, _, context):
            provider = row.next_provider
            if expected_provider is not None and provider != expected_provider:
                raise RuntimeError("执行助手已变化，请重新发送 `/model`。")
            old_model, updated = changed_model_context(self.settings, provider, context, model)
            if updated is not None:
                context.clear()
                context.update(updated)
            else:
                self._clear_chosen_backend(provider, context)
            context.pop("quota_failover", None)
            return old_model, model

    def _clear_chosen_backend(self, provider, context, *, commit=True):
        clear_backend_marks(self.session, provider, backend_channel(self.settings, provider, context),
                            lead_backend_model(self.settings, provider, context), commit=commit)

    async def _run_with_failover(
        self, project, trigger, progress_state, *, expected_thread_id: str | None = None,
        recovery_thread_id: str | None = None,
    ):
        """One host-visible takeover per turn after native recovery is exhausted.

        Only runtime failures cross this boundary. Delivery/Owner/DB errors
        after a successful turn can never cause a second execution.
        """
        pinned_thread_id = recovery_thread_id or expected_thread_id
        if not pinned_thread_id and (self.store.ensure(project.id).provider_handoff or {}).get("status") != "pending":
            await self._maybe_restore_quota_failover(project)
        durable = self.store.ensure(project.id)
        round_id = durable.active_history_round_id
        handoff = durable.provider_handoff or {}
        # Restart can land between persisting the target and starting its turn.
        # Resume only that handoff. A pinned card must never start a takeover.
        if (expected_thread_id is not None or handoff.get("to_provider") != durable.provider
                or (recovery_thread_id and handoff.get("to_thread_id") != recovery_thread_id)):
            handoff = {}

        channel_retried = False
        quota_model = None

        def handoff_round_is_active():
            row = self.store.ensure(project.id)
            self.session.refresh(row)
            return round_id is None or row.active_history_round_id == round_id

        def interrupted_handoff():
            row = self.store.ensure(project.id)
            return None, TurnResult(row.native_thread_id or "", "", "interrupted", None, ())

        async def execute(text, *, starting_handoff=False):
            nonlocal channel_retried, quota_model
            if starting_handoff:
                with _ROOT_THREADS_GUARD:
                    if not handoff_round_is_active():
                        return interrupted_handoff()
            provider = self.store.ensure(project.id).provider
            provider_name = self.lead_runtime_registry.display_name(provider)
            if progress_state.root_provider_name != provider_name:
                timing = self._turn_timings[project.id]
                progress_state.external_usage["previous-root"] = (
                    f"{progress_state.root_provider_name} Root", timing.turn_token_usage(),
                )
                timing.token_baseline = timing.token_latest = None
                progress_state.root_usage = {}
                progress_state.root_provider_name = provider_name
                progress_state.executor = f"{provider_name} Root"
                progress_state.root_model = progress_state.model = lead_backend_model(
                    self.settings, provider, project.context)
                _start_progress_big_step(progress_state, "故障后接续任务", executor=progress_state.executor)
            try:
                root = await self._root_thread(
                    project, expected_thread_id=pinned_thread_id
                )
            except (ProjectLeadRuntimeError, OSError):
                if starting_handoff:
                    with _ROOT_THREADS_GUARD:
                        if not handoff_round_is_active():
                            return interrupted_handoff()
                raise
            if recovery_thread_id and root.thread_id != recovery_thread_id:
                raise ProjectThreadChangedError("重启前的会话已切换，未启动续跑。")
            if expected_thread_id and (
                provider != ASYNC_CARD_PROVIDER or root.thread_id != expected_thread_id
            ):
                raise ProjectThreadChangedError("原 Codex 会话已切换，这条卡片答复未发送。")
            timing = self._turn_timings[project.id]
            timing.provider = provider
            timing.thread_ready = monotonic()
            timing.root_thread_id = root.thread_id
            if self.lead_runtime_registry.capabilities(provider).cumulative_usage:
                timing.token_baseline = self._latest_token_totals(project.id, root.thread_id)
            active_model = getattr(root, "active_model", None)
            progress_state.root_model = progress_state.model = active_model or progress_state.root_model
            if progress_state.big_steps and progress_state.big_steps[-1].executor == f"{provider_name} Root":
                progress_state.big_steps[-1].model = progress_state.root_model
            if not pinned_thread_id and not channel_retried and not starting_handoff:
                # Proactive: a fresh quota mark from an earlier failure means
                # this backend will fail again; switch before wasting a turn.
                provider_now = self.store.ensure(project.id).provider
                observed = self._backend_observation(project, provider_now, active_model)
                stale = unusable_backend(self.session, *observed)
                if stale is not None:
                    if provider_now == HANDOFF_SOURCE and self._can_failover(project.id):
                        return await run_handoff(
                            self._handoff_public_context(project, text),
                            reason=stale.detail, quota_override=True, original_model=observed[2],
                        )
                    if await self._auto_switch_quota(project, stale.detail or "额度或并发受限", observed, text):
                        channel_retried = True
                        pending = self.store.ensure(project.id).provider_handoff
                        return await run_handoff(pending["public_context"], pending=pending)
                    raise ProjectLeadRuntimeError(f"{provider_now} 已标记额度受限，当前无可用接管目标。")
            if starting_handoff:
                with _ROOT_THREADS_GUARD:
                    if not handoff_round_is_active():
                        return interrupted_handoff()
                    _ROOT_HANDOFF_STARTS.pop(project.id, None)
            runtime_error: ProjectLeadRuntimeError | None = None
            recovery = timing.dispatch_recovery
            try:
                result = await root.run_turn(text + recovery.prompt if recovery else text)
            except ProjectLeadRuntimeError as exc:
                runtime_error, result = exc, None
            finally:
                if recovery:
                    timing.dispatch_recovery = None
                    await recovery.close()
            # Some clients first report their model during the turn.
            progress_state.root_model = getattr(root, "active_model", None) or progress_state.root_model
            if progress_state.executor == f"{provider_name} Root":
                progress_state.model = progress_state.root_model
            quota_detail = str(runtime_error) if runtime_error is not None else (
                (_turn_failure_detail(result) or "") if result is not None and result.status == "failed" else "")
            quota_switch = False
            quota_error = result is not None and result.status == "failed" and classify_handoff(provider, result)[1]
            if quota_error or (quota_detail and is_quota_failure(quota_detail)):
                provider_now = self.store.ensure(project.id).provider
                obs = self._backend_observation(project, provider_now, active_model)
                quota_model = obs[2]
                record_backend_status(
                    self.session, obs[0], obs[1], "quota_exhausted", redact_text(quota_detail), model=obs[2])
                # A later API call can exhaust quota after native tool use.
                # Do not replay a partially executed prompt on a new channel.
                can_retry = not starting_handoff and not pinned_thread_id and not channel_retried and not (
                    result and any(e.kind in {"item/started", "item/completed"}
                                   and (e.payload.get("item") or {}).get("type") in {
                                       "commandExecution", "fileChange", "dynamicToolCall", "mcpToolCall", "nativeToolCall"
                                   } for e in result.events)
                )
                if can_retry and timing.first_tool is None:
                    quota_switch = await self._auto_switch_quota(project, quota_detail, obs, text)
            if quota_switch:
                channel_retried = True
                pending = self.store.ensure(project.id).provider_handoff
                return await run_handoff(pending["public_context"], pending=pending)
            if (not pinned_thread_id and not starting_handoff and not channel_retried
                    and is_vision_failure(quota_detail)
                    and backend_channel(self.settings, provider, project.context) != "openrouter"):
                # A text-only model rejected image input. Switching billing
                # channel cannot help (the model still cannot see), so move
                # the project to a vision-capable execution provider.
                vision_switch = await self._auto_switch_vision_provider(project, quota_detail)
                if vision_switch:
                    channel_retried = True
                    self._update_progress(
                        project.id,
                        label="当前模型不支持图片，已切换视觉助手重试",
                        detail="",
                    )
                    return await execute(text)
            if runtime_error is not None:
                raise runtime_error
            if result.status == "completed":
                observed = self._backend_observation(
                    project, self.store.ensure(project.id).provider, active_model)
                if unusable_backend(self.session, observed[0], observed[1], observed[2]) is not None:
                    record_backend_status(
                        self.session, observed[0], observed[1], "ok", model=observed[2])
            return root, result

        async def run_handoff(text, *, pending=None, reason=None, quota_override=False, original_model=None):
            with _ROOT_THREADS_GUARD:
                if not handoff_round_is_active():
                    return interrupted_handoff()
                if round_id is not None:
                    _ROOT_HANDOFF_STARTS[project.id] = round_id
                handle = _ROOT_THREADS.get(project.id)
            try:
                if pending is None:
                    # Confirm that the previous runtime and its writers have
                    # exited before persisting or starting a replacement.
                    if handle is not None:
                        await self._release_root(project.id, handle.runtime)
                    handoff_reason = redact_text(reason or "Codex provider unavailable")
                    if quota_override:
                        handoff_reason += "\n该失败为额度/配额耗尽。原助手在被探测到可用之前不会自动切回；" \
                                          "如需马上用回原助手，请手动切换。"
                    while True:
                        with _ROOT_THREADS_GUARD:
                            stop = _ROOT_STOPS.get(project.id)
                            if stop is None:
                                if not handoff_round_is_active():
                                    return interrupted_handoff()
                                row = self.store.prepare_provider_handoff(
                                    project.id, provider=HANDOFF_TARGET, thread_id=str(uuid4()),
                                    reason=handoff_reason[:1200], public_context=text,
                                    quota_failover={
                                        "original_provider": HANDOFF_SOURCE,
                                        "original_model": original_model or quota_model,
                                        "switched_at": _now().isoformat(),
                                        "quota_detail": redact_text(reason or "")[:300],
                                    } if quota_override else None,
                                )
                                pending = dict(row.provider_handoff)
                                break
                        try:
                            await asyncio.shield(asyncio.wrap_future(stop))
                        except Exception:
                            # The stop caller receives the failure separately.
                            pass
                    await self._flush_progress_snapshots(project.id)
                with _ROOT_THREADS_GUARD:
                    if not handoff_round_is_active():
                        return interrupted_handoff()
                    if "notice_id" in pending:
                        notice = (self.session.get(NotificationOutbox, pending["notice_id"])
                                  if pending["notice_id"] else None)
                    else:
                        notice = self._stage_handoff_notice(project, pending)
                await self._send_switch_notice(notice)
                root, result = await execute(text, starting_handoff=True)
                with _ROOT_THREADS_GUARD:
                    self.session.refresh(self.store.ensure(project.id))
                    # _run commits this with the report outbox, closed history
                    # round and idle projection. No intermediate restart point.
                    self.store.finish_provider_handoff(project.id, result.status, commit=False)
                return root, result
            finally:
                with _ROOT_THREADS_GUARD:
                    _ROOT_HANDOFF_STARTS.pop(project.id, None)

        if handoff.get("status") == "pending":
            return await run_handoff(
                handoff["public_context"] + "\n\n当前续接请求：\n" + trigger, pending=handoff
            )

        async def transfer_recovery():
            # A restart pins the first resume, not the whole turn. A reply to a
            # native question, by contrast, belongs exclusively to its thread.
            nonlocal pinned_thread_id, recovery_thread_id
            if not recovery_thread_id or expected_thread_id or channel_retried:
                return None
            if not await self._switch_interrupted(project, trigger, recovery_thread_id, round_id):
                return None
            pinned_thread_id = recovery_thread_id = None
            timing = self._turn_timings[project.id]
            if timing.dispatch_recovery:
                await timing.dispatch_recovery.close()
                timing.dispatch_recovery = None
            pending = self.store.ensure(project.id).provider_handoff
            return await run_handoff(pending["public_context"], pending=pending)

        if recovery_thread_id and not expected_thread_id:
            observed = self._backend_observation(project, durable.provider)
            if unusable_backend(self.session, *observed):
                replacement = await transfer_recovery()
                if replacement:
                    return replacement
                raise ProjectLeadRuntimeError("原助手额度受限，当前没有可用的接管助手。")

        reason = None
        quota_override = False
        try:
            root, result = await execute(trigger)
        except (ProjectThreadChangedError, ProjectResetError, BackgroundTerminalCleanupError):
            raise
        except (ProjectLeadRuntimeError, OSError) as exc:
            if pinned_thread_id or channel_retried:
                replacement = await transfer_recovery()
                if replacement:
                    return replacement
                raise
            failure_detail = str(exc)
            quota_override = is_quota_failure(failure_detail)
            if not self._can_failover(project.id):
                raise
            reason = failure_detail
        else:
            # Retain the adapter's bounded native retries and its successful
            # result. Interrupted/declined turns and normal task failures stay
            # with their provider; only structured infrastructure errors move.
            if not expected_thread_id and not channel_retried and result.status == "failed":
                eligible, quota_error = classify_handoff(self.store.ensure(project.id).provider, result)
                failure_detail = _turn_failure_detail(result) or ""
                quota_override = (
                    quota_error
                    or is_quota_failure(failure_detail))
                if recovery_thread_id:
                    if eligible or quota_override:
                        replacement = await transfer_recovery()
                        if replacement:
                            return replacement
                    return root, result
                if (self._can_failover(project.id)
                        and (eligible or quota_override)):
                    reason = failure_detail or "Codex provider unavailable"
                else:
                    return root, result
            else:
                return root, result

        return await run_handoff(
            self._handoff_public_context(project, trigger),
            reason=reason,
            quota_override=quota_override,
        )

    def _can_failover(self, project_id: str) -> bool:
        row = self.store.ensure(project_id)
        project = self.service.require_project(project_id)
        return (
            self.settings.project_lead_failover_provider == HANDOFF_TARGET
            and row.provider == HANDOFF_SOURCE
            and unusable_backend(self.session, HANDOFF_TARGET, None) is None
            and (project.context or {}).get("execution_provider") in (None, "", HANDOFF_SOURCE)
            and self.store.can_prepare_provider_handoff(project_id, provider=HANDOFF_TARGET)
        )

    async def _maybe_restore_quota_failover(self, project) -> None:
        """Revert a temporary quota takeover once the original backend is usable.

        Runs at the start of every turn while a takeover marker exists. The
        mark never expires on its own: only a successful run on the original
        backend or an explicit user switch clears it. When it is gone, the
        original provider resumes with a fresh thread and the user gets a
        notification card.
        """

        marker = (project.context or {}).get("quota_failover")
        original = marker.get("original_provider") if isinstance(marker, dict) else None
        # Older takeovers always ran on Kimi. An explicit reverse takeover
        # keeps the same recovery condition without changing who may start one.
        temporary = marker.get("temporary_provider", HANDOFF_TARGET) if original else None
        if (not original or original not in self.lead_runtime_registry.available_providers()
                or not temporary):
            return
        if unusable_backend(self.session, original, marker.get("original_channel"), marker.get("original_model")) is not None:
            return
        durable = self.store.ensure(project.id)
        if durable.provider != temporary:
            # An explicit user switch already restored the provider; only the
            # stale marker needs removal.
            context = {**(project.context or {})}
            context.pop("quota_failover", None)
            project.context = context
            project.updated_at = _now()
            self.session.add(project)
            self.session.commit()
            return
        round_id = durable.active_history_round_id
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project.id)
        if handle is not None:
            await self._release_root(project.id, handle.runtime)
            self.session.refresh(durable)
            self.session.refresh(project)
            if (durable.provider != temporary or durable.active_history_round_id != round_id
                    or project.id in _ROOT_STOPS or project.id in _PROJECT_RESETTING):
                raise ProjectThreadChangedError("项目执行已变化，取消本次回切。")
        previous = durable.provider
        context = {**(project.context or {})}
        context.pop("quota_failover", None)
        if original in DS_PROVIDERS and "original_choice" in marker:
            _, restored = changed_model_context(self.settings, original, context, marker["original_choice"])
            if restored is not None:
                context = restored
        context["execution_provider"] = original
        context["project_lead_provider"] = original
        project.context = context
        await self.service.log_event(
            project.id,
            "INFO",
            "Temporary quota failover reverted after quota recovery",
            {"from_provider": previous, "to_provider": original},
        )
        label = self.lead_runtime_registry.display_name(original)
        substitute = self.lead_runtime_registry.display_name(previous)
        notice = self._prepare_quota_handoff(
            project, durable, original, "",
            f"[{self._project_display_name(project)}] 已自动切回 {label}",
            f"{label} 已恢复可用。临时接管期间由 {substitute} 完成的工作与记录均已保留。",
            restore=True,
        )
        if not round_id:
            durable.provider_handoff = None
        self.session.commit()
        if not round_id:
            await self._send_switch_notice(notice)

    def _handoff_public_context(self, project, trigger, previous=None):
        # Only the current project's public management history, never native
        # rollouts, reasoning, tool output or another project's conversations.
        history = reversed(self.service.get_project_history_rounds(project.id, limit=5, newest_first=True))
        public = [{"instructions": row.user_instructions,
                   "report": row.report_content if row.report_ref else "",
                   "report_status": row.report_status} for row in history]
        intro = (f"MAC 自动接管：原 {worker_display(previous)} 执行已停止。请在新会话接续同一项目。\n"
                 if previous else "MAC 自动接管：原 Codex 执行已停止。你在新的 Kimi 会话中接续同一项目。\n")
        return (
            intro +
            "先只读核实当前工作区、已完成工作和公开状态；不得重复已完成的外部或不可逆操作。"
            "不确定某项操作是否完成时先核查，无法核查就提问。用户原话优先于旧报告和 Owner 转述。\n"
            f"工作区：{project.workspace_path}\n"
            "本项目最近公开指令及报告：\n" + json.dumps(public, ensure_ascii=False, default=str)
            + "\n当前请求：\n" + trigger
        )

    def _stage_handoff_notice(self, project, handoff) -> NotificationOutbox | None:
        """Persist the notice while the handoff can still be stopped atomically."""
        if not project.feishu_chat_id:
            return None
        key = f"provider-handoff:{handoff['id']}"
        return self.service.enqueue_notification(
            dedupe_key=key,
            recipient_id=project.feishu_chat_id, recipient_type="chat_id", intent_type="report",
            project_id=project.id,
            payload={
                "card": build_content_card(
                    f"[{self._project_display_name(project)}] 助手自动接管",
                    "Codex 未能恢复，旧执行已停止。项目已切换到 Kimi，已有工作和原会话记录已保留。"
                    "\n\n原因：" + handoff["reason"], color="orange",
                ),
                "projection_key": key,
                "subject_type": "root_agent",
                "subject_id": project.id,
                "lifecycle_status": "published",
            },
        )

    def _backend_observation(
        self, project, provider: str, model: str | None = None,
    ) -> tuple[str, str | None, str | None]:
        """Provider + effective DS channel + model identifying the backend instance."""

        name = model.strip() if isinstance(model, str) else None
        configured = lead_backend_model(self.settings, provider, project.context)
        model_id = (name or configured) if provider == HANDOFF_SOURCE else (configured or name)
        return provider, backend_channel(self.settings, provider, project.context), model_id

    def _backend_unavailable(self, provider, channel):
        # Both alternate_model and quota_fallback select the Flash instance.
        from mac_system.agents.ds_models import ds_model_name
        return unusable_backend(self.session, provider, channel, ds_model_name("flash")) is not None

    async def _switch_interrupted(self, project, trigger, thread_id, round_id):
        """Pick one registered, permitted route for a failed restart, never a card reply."""
        self.session.refresh(project)
        row = self.store.ensure(project.id)
        self.session.refresh(row)
        provider = row.provider
        context = project.context or {}
        if (self.settings.project_lead_failover_provider != HANDOFF_TARGET
                or not round_id or row.active_history_round_id != round_id
                or self._worker_restarting(project.id, round_id)
                or row.native_thread_id != thread_id or context.get("auto_recovery_paused")
                or context.get("execution_provider") not in (None, "", provider)
                or (row.provider_handoff or {}).get("status") == "pending"
                or backend_channel(self.settings, provider, context) == "openrouter"):
            return False

        registered = set(self.lead_runtime_registry.available_providers()) - {provider}
        source = self._backend_observation(project, provider)
        for target in (HANDOFF_SOURCE, HANDOFF_TARGET):
            if target in registered and not unusable_backend(
                    self.session, *self._backend_observation(project, target)):
                return await self._switch_temporary(
                    project, row, source, round_id, target, None, trigger, thread_id=thread_id)
        # Reuse the validated Flash routes when the configured backup is blocked.
        fallback = quota_fallback(self.settings, HANDOFF_TARGET, registered, context, self._backend_unavailable)
        if not fallback:
            return False
        target, _, updated = fallback
        return await self._switch_temporary(
            project, row, source, round_id, target, selected_model(target, updated), trigger,
            thread_id=thread_id)

    async def _auto_switch_quota(self, project, detail, observed, trigger=""):
        """Choose one eligible replacement. Codex-origin handoffs use run_handoff."""
        provider, channel, model = observed
        if channel == "openrouter":
            return False
        if provider not in DS_PROVIDERS and provider not in QUOTA_FALLBACKS:
            return False
        self.session.expire_all()
        project = self.service.require_project(project.id)
        row = self.store.ensure(project.id)
        if row.provider != provider:
            return False
        round_id = row.active_history_round_id
        registered = self.lead_runtime_registry.available_providers()
        context = dict(project.context or {})
        alternate = (alternate_model(self.settings, provider, context, self._backend_unavailable)
                     if provider in DS_PROVIDERS else None)
        if alternate:
            choice, context = alternate
            target = provider
        elif (self.settings.project_lead_failover_provider == HANDOFF_TARGET
              and HANDOFF_SOURCE in registered
              and not unusable_backend(self.session, *self._backend_observation(project, HANDOFF_SOURCE))):
            target, choice = HANDOFF_SOURCE, None
        else:
            replacement = quota_fallback(self.settings, provider, registered, context, self._backend_unavailable)
            if replacement is None:
                if provider in DS_PROVIDERS:
                    await self._publish_ds_quota_alert(project, provider, detail, None)
                else:
                    await self._publish_switch_notice(
                        project, f"quota-unavailable:{provider}", "助手额度或并发受限",
                        f"{worker_display(provider)} 已受限，当前没有可用的接管助手。本轮已停止。",
                    )
                return False
            target, _, context = replacement
            choice = selected_model(target, context)

        return await self._switch_temporary(project, row, observed, round_id, target, choice, trigger)

    async def _switch_temporary(self, project, row, observed, round_id, target, choice, trigger,
                                *, thread_id=None):
        provider, channel, model = observed
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project.id)
        if handle is not None:
            await self._release_root(project.id, handle.runtime)
        # A stop or a human switch may have won while the old writer was closing.
        self.session.refresh(row)
        self.session.refresh(project)
        if (row.provider != provider or row.active_history_round_id != round_id
                or project.id in _ROOT_STOPS or project.id in _PROJECT_RESETTING
                or (thread_id and (row.native_thread_id != thread_id
                                   or (project.context or {}).get("auto_recovery_paused")
                                   or (project.context or {}).get("runtime_reset_required")
                                   or (project.context or {}).get("execution_provider") not in (None, "", provider)))):
            raise ProjectThreadChangedError("项目执行已变化，取消本次接管。")
        context = dict(project.context or {})
        if choice:
            _, updated = changed_model_context(self.settings, target, context, choice)
            if updated is not None:
                context = updated
        if unusable_backend(self.session, target, backend_channel(self.settings, target, context),
                            lead_backend_model(self.settings, target, context)):
            return False

        now = _now()
        marker = dict((project.context or {}).get("quota_failover") or {
            "original_provider": provider, "original_channel": channel, "original_model": model,
            "original_choice": selected_model(provider, project.context),
        })
        marker.update(temporary_provider=target, switched_at=now.isoformat())
        project.context = {
            **context, "execution_provider": target, "project_lead_provider": target,
            "quota_failover": marker,
        }
        reason = "重启后未能恢复" if thread_id else "的额度或并发受限"
        await self.service.log_event(
            project.id, "WARNING", "Temporary restart takeover" if thread_id else "Temporary quota takeover",
            {"from_provider": provider, "to_provider": target, "choice": choice,
             "original_provider": marker["original_provider"], "history_round_id": round_id},
        )
        target_label = worker_display(target) + (f"（{choice}）" if choice else "")
        self._prepare_quota_handoff(
            project, row, target, trigger,
            f"[{self._project_display_name(project)}] {target_label} 临时接管",
            f"{worker_display(provider)} {reason}。{target_label} 将接续未完成的工作。"
            "原选择已保留，确认恢复可用后在下一轮切回。",
        )
        self.session.commit()
        return True

    def _prepare_quota_handoff(self, project, row, target, trigger, title, body, *, restore=False):
        # Codex assigns native ids at thread/start. Until then the handoff id
        # identifies the recovery claim and its single outbox notification.
        handoff_id = generate_id("handoff")
        notice = self._stage_switch_notice(
            project, "provider-handoff", title, body, handoff_id=handoff_id,
            color="green" if restore else "orange",
        )
        row.provider_handoff = {
            "id": handoff_id, "round_id": row.active_history_round_id, "status": "pending",
            "from_provider": row.provider, "from_thread_id": row.native_thread_id,
            "to_provider": target, "to_thread_id": None, "restore": restore,
            "public_context": self._handoff_public_context(project, trigger, row.provider),
            "notice_id": notice.id if notice else None,
        }
        row.provider, row.native_thread_id, row.active_turn_id = target, None, None
        if row.active_history_round_id:
            row.status = project.execution_status = "running"
        row.last_error = None
        row.updated_at = project.updated_at = _now()
        self.session.add_all([project, row])
        return notice

    async def _auto_switch_vision_provider(self, project, vision_detail: str) -> bool:
        """Move a text-only-model project to the vision-capable Codex assistant.

        Runs inside the project turn lock after a vision-capability failure,
        which occurs before any model output, so retrying the same prompt on
        the new provider cannot double-apply work. Unlike quota failovers the
        switch is permanent: text-only models cannot gain vision later, so
        there is no automatic revert. The user may switch back via ``/agent``.
        """

        if self.store.ensure(project.id).provider not in DS_PROVIDERS:
            return False
        if VISION_TARGET not in self.lead_runtime_registry.available_providers():
            await self._publish_vision_alert(project, vision_detail, None)
            return False
        self.session.expire_all()
        project = self.service.require_project(project.id)
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project.id)
        if handle is not None:
            await self._release_root(project.id, handle.runtime)
        durable = self.store.ensure(project.id)
        previous = durable.provider
        durable.provider = VISION_TARGET
        durable.native_thread_id = None
        durable.provider_handoff = None
        durable.restart_recovery_pending = False
        durable.last_error = None
        durable.updated_at = _now()
        project.context = {
            **(project.context or {}),
            "execution_provider": VISION_TARGET,
            "project_lead_provider": VISION_TARGET,
        }
        project.updated_at = _now()
        self.session.add(durable)
        self.session.add(project)
        await self.service.log_event(
            project.id,
            "WARNING",
            "Lead provider auto-switched after vision-capability failure",
            {
                "from_provider": previous,
                "to_provider": VISION_TARGET,
                "vision_detail": redact_text(vision_detail)[:300],
            },
        )
        self.session.commit()
        await self._publish_vision_alert(project, vision_detail, VISION_TARGET)
        return True

    async def _send_switch_notice(self, notice: NotificationOutbox | None) -> None:
        if notice is None or self.feishu_bridge is None:
            return
        try:
            await retry_notification(self.service, self.feishu_bridge, notice)
        except Exception:
            # The durable outbox owns delivery. A network error cannot undo a switch.
            logger.warning("Switch notice delivery failed: %s", notice.id, exc_info=True)

    def _stage_switch_notice(self, project, event, title, body, *, color="orange", handoff_id=None):
        if not project.feishu_chat_id:
            return
        row = self.store.ensure(project.id)
        turn = row.active_history_round_id or row.active_turn_id or generate_id("switch")
        key = f"{event}:{handoff_id}" if handoff_id else f"{event}:{project.id}:{turn}"
        return self.service.enqueue_notification(
            dedupe_key=key, project_id=project.id, recipient_id=project.feishu_chat_id, commit=False,
            recipient_type="chat_id", intent_type="report",
            payload={"card": build_content_card(title, body, color=color),
                     "projection_key": key, "subject_type": "root_agent", "subject_id": project.id,
                     "lifecycle_status": "published", "resulting_state": "running"},
        )

    async def _publish_switch_notice(self, project, event, title, body):
        notice = self._stage_switch_notice(project, event, title, body)
        self.session.commit()
        await self._send_switch_notice(notice)

    async def _publish_vision_alert(self, project, vision_detail, new_provider):
        """User-visible card for a vision-capability failure and any auto switch."""

        if new_provider is not None:
            label = self.lead_runtime_registry.display_name(new_provider)
            title = f"[{self._project_display_name(project)}] 当前模型不支持图片，已切换 {label}"
            body = (
                f"当前模型返回图片输入不支持（{_compact_text(redact_text(vision_detail), limit=300)}），"
                f"它只能处理文本。已自动切换到 `{new_provider}`（支持图片），本轮正在新助手上重试，无需操作。"
                f"\n本项目之后继续使用 {label}，不会自动切回；如需换回原助手，发送 `/agent` 切换。"
            )
        else:
            title = f"[{self._project_display_name(project)}] 当前模型不支持图片告警"
            body = (
                f"当前模型返回图片输入不支持（{_compact_text(redact_text(vision_detail), limit=300)}），"
                "且没有已注册的视觉执行体可用。"
                "\n请稍后重试，或在该项目发送 `/agent` 手动切换到支持图片的助手。"
            )
        await self._publish_switch_notice(project, f"vision-alert:{new_provider}", title, body)

    async def _publish_ds_quota_alert(self, project, provider, quota_detail, new_choice):
        """User-visible billing alert; also the record of an automatic switch."""

        assistant = self.lead_runtime_registry.display_name(provider)
        if new_choice is not None:
            title = f"[{self._project_display_name(project)}] {assistant} 额度受限，已自动切换"
            body = (
                f"当前渠道额度受限（{_compact_text(redact_text(quota_detail), limit=300)}）。"
                f"已自动切换到 `{new_choice}`，本轮正在新渠道重试，无需操作。"
                "\n额度恢复后可以用 `/model` 切回原渠道。"
            )
        else:
            title = f"[{self._project_display_name(project)}] {assistant} 额度受限"
            body = (
                f"当前渠道额度受限（{_compact_text(redact_text(quota_detail), limit=300)}），"
                "且没有其他已配置的可用渠道。"
                "\n额度恢复后可重试，也可以用 `/model` 选择其他可用渠道。"
            )
        await self._publish_switch_notice(project, f"ds-quota-alert:{provider}:{new_choice}", title, body)

    async def _root_thread(
        self, project: Project, *, expected_thread_id: str | None = None
    ) -> ProjectLeadRuntime:
        current_loop = asyncio.get_running_loop()
        extension_tools = self._extension_tools(project)
        root_profile = _root_profile_key(extension_tools)
        execution_provider = (project.context or {}).get("execution_provider")
        configured_provider = execution_provider or self.settings.project_lead_provider.strip() or self.store.default_provider
        durable = self.store.ensure(project.id, provider=configured_provider)
        provider = durable.provider
        if execution_provider and provider != execution_provider:
            raise ProjectLeadRuntimeError(
                "Project execution provider does not match its durable session; "
                "stop the previous runtime and explicitly switch the session first"
            )
        mode = (self._project_multi_agent_mode(project)[0]
                if self.lead_runtime_registry.supports_mcp(provider) else None)
        if mode == "proactive":
            # Some adapters persist tool specs when a thread starts. Keep the slots
            # for native rollback, but reject even calls from a resumed old spec.
            legacy = {"list_external_agents", "run_external_agent", "run_external_agents"}
            persistent_tools = self.lead_runtime_registry.capabilities(provider).persistent_tools
            extension_tools = [
                replace(tool, handler=_legacy_delegation_disabled,
                        description="Native mode only. In proactive mode use MAC MCP "
                                    "list_agents and delegate_tasks. " + tool.description)
                if tool.name in legacy else tool
                for tool in extension_tools
                if persistent_tools or tool.name not in legacy
            ]
            timing = self._turn_timings.get(project.id)
            extension_tools.extend(self._delegation_tools(project, recovery=timing and timing.dispatch_recovery))
        runtime_context = ProjectLeadRuntimeContext(
            cwd=Path(project.workspace_path),
            tools=tuple(extension_tools),
            event_handler=lambda event: self._on_event(project.id, event),
            server_request_handler=NativeApprovalHandler(
                on_request=lambda request: self._on_server_request(project.id, request),
                on_approval=lambda request, reply: self._request_native_approval(
                    project.id, request, reply=reply,
                ),
            ),
            lead_model=selected_model(provider, project.context),
            multi_agent_mode=mode,
        )
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project.id)
        if handle is not None and handle.closing:
            await self._release_root(project.id, handle.runtime)
            handle = None
        root = handle.runtime if handle is not None else None
        # Delegation guidance is fixed per transport. Rebind on next use, keeping
        # the native thread even if this resume attempt fails.
        mode_changed = handle is not None and handle.multi_agent_mode != runtime_context.multi_agent_mode
        if handle is not None and (
            handle.loop is not current_loop or handle.provider != provider or mode_changed
        ):
            await self._release_root(project.id, root)
            root = None

        if root is None:
            root = self.lead_runtime_registry.create(provider, runtime_context)
            with _ROOT_THREADS_GUARD:
                _ROOT_THREADS[project.id] = _RootHandle(
                    root, current_loop, provider, self, multi_agent_mode=runtime_context.multi_agent_mode
                )
        else:
            root.update_bindings(
                tools=extension_tools,
                event_handler=runtime_context.event_handler,
                server_request_handler=runtime_context.server_request_handler,
            )
            # A persistent provider transport may be reused by a later engine
            # instance.  Progress and interaction projections belong to the
            # engine that owns the current turn.
            handle.engine = self

        if root.thread_id is None:
            if durable.native_thread_id:
                # Resume the provider-owned conversation by its opaque id.
                # Provider-specific tool contracts remain inside the adapter.
                try:
                    await root.resume_thread(durable.native_thread_id)
                except (ProjectLeadRuntimeError, OSError) as exc:
                    text = str(exc)
                    writer_locked = (
                        "already has an active writer" in text
                        or "stopped responding" in text
                    )
                    if writer_locked and not expected_thread_id and not mode_changed:
                        # Killing an app-server while its turn is live leaves
                        # the persisted Codex thread with an active writer; a
                        # later resume cannot attach and restart recovery
                        # repeatedly fails. Rotate to a fresh thread instead
                        # of failing the whole turn again. The thread id is
                        # cleared so the create_thread branch below runs.
                        await self._release_root(project.id, root)
                        with _ROOT_THREADS_GUARD:
                            _ROOT_THREADS[project.id] = _RootHandle(
                                root, current_loop, provider, self, multi_agent_mode=runtime_context.multi_agent_mode
                            )
                        self.store.clear_native_thread(project.id)
                        project.context = {
                            **(project.context or {}),
                            "root_thread_reset_pending": True,
                        }
                        project.updated_at = _now()
                        self.session.add(project)
                        self.session.commit()
                    else:
                        raise
            if root.thread_id is None:
                reset_pending = bool(
                    (project.context or {}).get("root_thread_reset_pending")
                )
                if reset_pending:
                    native_id = await root.create_thread(
                        session_start_source="clear"
                    )
                else:
                    native_id = await root.create_thread()
                self.store.set_native_thread(project.id, native_id)
                next_context = dict(project.context or {})
                next_context.pop("root_thread_reset_pending", None)
                project.context = {
                    **next_context,
                    "orchestration_mode": "root_agent",
                    "project_lead_provider": provider,
                    "root_agent_profile": root_profile,
                }
                project.updated_at = _now()
                self.session.add(project)
                self.session.commit()
        return root

    def _extension_tools(self, project: Project) -> list[DynamicTool]:
        """Expose a stable bridge to MAC's optional coding CLI providers.

        Dynamic tools are fixed by Codex at thread/start. Availability and
        recent metrics therefore come from a live read tool rather than being
        embedded into a schema or description that would become stale.
        """

        external_agent_required = [
            "provider",
            "selection_reason",
            "task_name",
            "message",
            "access",
            "timeout_seconds",
        ]
        external_agent_properties = {
            "model": _WORKER_MODEL_FIELD,
            "provider": {
                "type": "string",
                "description": (
                    "A currently available provider id returned by "
                    "list_external_agents."
                ),
            },
            "selection_reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": 300,
                "description": (
                    "Short user-facing reason this provider adds value for "
                    "this task. Use the same language as the user's request "
                    "and avoid internal routing or protocol jargon."
                ),
            },
            "task_name": {
                "type": "string",
                "minLength": 1,
                "description": "Unique stable label for this execution.",
            },
            "message": {
                "type": "string",
                "minLength": 1,
                "description": "Complete task sent unchanged to the provider.",
            },
            "access": {
                "type": "string",
                "enum": [
                    "read_only",
                    "workspace_write",
                    "host_automation",
                ],
            },
            "timeout_seconds": {
                "type": "integer",
                "minimum": 10,
                "maximum": 86400,
                "description": (
                    "Hard deadline for this provider call. Choose a value "
                    "that matches the bounded task and the configured limit; "
                    "the process is stopped when the deadline expires."
                ),
            },
        }
        return [
            DynamicTool(
                name="read_project_contract",
                description=(
                    "Read the current project direction with its authority status, "
                    "success criteria, durable user rules with original-source "
                    "context, and still-valid unfinished Owner "
                    "commitments. Use it when the requested outcome, scope, or "
                    "acceptance meaning may conflict with earlier decisions. It "
                    "contains no implementation plan and does not replace normal "
                    "code or repository inspection."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {},
                },
                handler=lambda arguments, context: self._read_project_contract(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="list_external_agents",
                description=(
                    "List the optional external coding-agent CLIs currently "
                    "available to this MAC project, including non-secret "
                    "capability metadata and recent process metrics. Call this "
                    "before choosing run_external_agent when an external CLI "
                    "could add value."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {},
                },
                handler=lambda arguments, context: self._list_external_agents(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="run_external_agent",
                description=(
                    "Run one task with an optional external coding-agent CLI. "
                    "Use list_external_agents for the live provider catalog and "
                    "selection evidence."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": external_agent_required,
                    "properties": external_agent_properties,
                },
                handler=lambda arguments, context: self._run_external_agent(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="run_external_agents",
                description=(
                    "Run two to four independent optional external coding-agent "
                    "CLI tasks concurrently and return all results together. Use "
                    "this instead of sequential run_external_agent calls when the "
                    "tasks do not depend on one another or the user asks for parallel "
                    "execution. Root still chooses every provider and task from live "
                    "list_external_agents evidence."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["agents"],
                    "properties": {
                        "agents": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 4,
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": external_agent_required,
                                "properties": external_agent_properties,
                            },
                        }
                    },
                },
                handler=lambda arguments, context: self._run_external_agents(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="list_open_work_items",
                description=(
                    "List the open work-item proposals (proposed, confirmed, "
                    "assigned, running) recorded on the shared agent ledger for "
                    "this project. Every agent sees every row; use it before "
                    "picking up or settling delegated work."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "default": 20,
                        },
                    },
                },
                handler=lambda arguments, context: self._list_open_work_items(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="settle_work_item",
                description=(
                    "Record the final outcome of a delegated work-item ledger "
                    "row: status completed or failed, with the outcome, the "
                    "executor that ran it, and the claim_token from the "
                    "delegation instruction. Settlement writes back into the "
                    "shared ledger so every agent sees the result."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["item_id", "status", "claim_token"],
                    "properties": {
                        "item_id": {"type": "string"},
                        "status": {"type": "string", "enum": ["completed", "failed"]},
                        "outcome": {"type": "string"},
                        "executor": {"type": "string"},
                        "claim_token": {"type": "string"},
                    },
                },
                handler=lambda arguments, context: self._settle_work_item(
                    project, arguments, context
                ),
            ),
            DynamicTool(
                name="propose_demand",
                description=(
                    "Propose one abstract, general demand distilled from your "
                    "conversation with the project owner: dissatisfaction, "
                    "repeated requests, implied needs, or workflow improvements "
                    "worth pursuing. Persists a proposal card the owner can "
                    "confirm or ignore; nothing is auto-started. Call once per "
                    "demand, with concrete evidence quoted from the conversation."
                ),
                input_schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["title", "description", "evidence"],
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 4,
                            "maxLength": 200,
                            "description": (
                                "One-sentence demand title (deduplication key)."
                            ),
                        },
                        "description": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1000,
                            "description": "Expected system behavior this demand asks for.",
                        },
                        "evidence": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 2000,
                            "description": (
                                "Quoted conversation原文 or concrete observation "
                                "that supports this demand."
                            ),
                        },
                        "category": {
                            "type": "string",
                            "maxLength": 80,
                            "description": "Optional free-form category label.",
                        },
                        "role_suggestion": {
                            "type": "string",
                            "maxLength": 40,
                            "description": "Optional suggested role to receive the work.",
                        },
                        "priority": {
                            "type": "string",
                            "enum": ["low", "normal", "high"],
                            "default": "normal",
                        },
                    },
                },
                handler=lambda arguments, context: self._propose_demand(
                    project, arguments, context
                ),
            ),
        ]

    def _read_project_contract(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> dict[str, Any]:
        """Project existing governance records as one compact read-only view."""

        del arguments, context
        policies = [
            item
            for item in self.service.get_project_policies(project.id)
            if item.kind in {"explicit", "inferred"}
        ]
        commitments = self.service.get_open_project_commitments(project.id, limit=10)
        return {
            "project_rules": [
                {
                    "policy_ref": item.id,
                    "kind": item.kind,
                    "content": item.content,
                    "authority_level": (
                        "human_explicit"
                        if item.kind == "explicit"
                        else (
                            "advisory_inference"
                            if item.kind == "inferred"
                            else "legacy_unclassified"
                        )
                    ),
                    "evidence": item.evidence,
                    "source_ref": item.source_ref,
                    "source_type": item.source_actor,
                    "source_time": (
                        item.source_time.isoformat(timespec="seconds")
                        if item.source_time
                        else item.created_at.isoformat(timespec="seconds")
                    ),
                    "source_context": dict(item.source_context or {}),
                    "supersedes": list(item.supersedes_refs or []),
                    "updated_at": item.updated_at.isoformat(timespec="seconds"),
                }
                for item in policies
            ],
            "unfinished_owner_commitments": [
                {
                    "decision_ref": item.id,
                    "decision": item.decision,
                    "acceptance_criteria": list(item.acceptance_criteria),
                    "execution_status": item.execution_status,
                    **(
                        {"wait_for": (item.answer_payload or {}).get("wait_for", "")}
                        if item.execution_status == "waiting" else {}
                    ),
                    "updated_at": item.updated_at.isoformat(timespec="seconds"),
                }
                for item in commitments
            ],
        }

    async def _list_external_agents(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> dict[str, Any]:
        """Return current provider evidence without changing project state."""

        del arguments, context
        profiles, metrics = worker_catalog(
            self.session, self.settings, self.runtime, self._available_external_providers(project)
        )
        providers = sorted(profiles)
        return {
            "providers": [
                {
                    "id": provider,
                    "profile": dict(profiles.get(provider) or {}),
                    "recent_metrics": dict(metrics.get(provider) or {}),
                }
                for provider in providers
            ],
            "configured_timeout_limit_seconds": max(
                10, self.settings.agent_timeout_seconds
            ),
            "selection_guidance": _provider_selection_guidance(profiles, metrics) + " " + _SELECTION_GUIDANCE,
        }

    def _list_open_work_items(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> dict[str, Any]:
        """Shared ledger rows other agents can see and settle (mutual visibility)."""
        del context
        limit = max(1, min(int(arguments.get("limit") or 20), 50))
        open_statuses = ["proposed", "confirmed", "assigned", "running"]
        with Session(self.bind) as session:
            rows = session.exec(
                select(AgentWorkItem)
                .where(
                    AgentWorkItem.project_id == project.id,
                    AgentWorkItem.status.in_(open_statuses),
                )
                .order_by(AgentWorkItem.created_at)
                .limit(limit)
            ).all()
        return {
            "work_items": [
                {
                    "id": row.id,
                    "kind": row.kind,
                    "title": row.title,
                    "status": row.status,
                    "role_suggestion": row.role_suggestion or None,
                    "executor_suggestion": row.executor_suggestion or None,
                    "priority": row.priority or "normal",
                    "proposed_by": row.proposed_by or "root",
                    "created_at": (
                        row.created_at.isoformat() if row.created_at else None
                    ),
                }
                for row in rows
            ]
        }

    def _settle_work_item(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> dict[str, Any]:
        """Write the delegated outcome back to the shared ledger."""
        del project, context
        item_id = str(arguments["item_id"]).strip()
        status = str(arguments["status"])
        claim_token = str(arguments.get("claim_token") or "")
        outcome = " ".join(str(arguments.get("outcome") or "").split())[:2000]
        executor = str(arguments.get("executor") or "")[:64]
        with Session(self.bind) as session:
            item = settle_item(
                session,
                item_id,
                claim_token,
                status=status,
                outcome_json=json.dumps(
                    {
                        "outcome": outcome,
                        "executor": executor,
                        "settled_at": datetime.utcnow().isoformat(),
                    },
                    ensure_ascii=False,
                ),
                executor=executor,
            )
        if item is None:
            return {
                "ok": False,
                "reason": "item is not open, or the claim token does not match",
            }
        return {"ok": True, "item_id": item.id, "status": item.status}

    def _propose_demand(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> dict[str, Any]:
        """Persist one LLM-distilled demand with a manually-confirmed card."""
        del context
        if project is None:
            return {"ok": False, "reason": "unknown project"}
        with Session(self.bind) as session:
            item = propose_user_demand(
                ProjectService(session),
                project_id=project.id,
                title=str(arguments.get("title") or ""),
                description=str(arguments.get("description") or ""),
                evidence=str(arguments.get("evidence") or ""),
                category=str(arguments.get("category") or ""),
                role_suggestion=str(arguments.get("role_suggestion") or ""),
                priority=str(arguments.get("priority") or "normal"),
            )
            if item is None:
                return {
                    "ok": False,
                    "reason": (
                        "duplicate or invalid proposal (same title was already "
                        "proposed, or a required field was empty)"
                    ),
                }
            # Read fields before the session closes; commit expired the row.
            return {
                "ok": True,
                "item_id": item.id,
                "title": item.title,
                "priority": item.priority,
                "status": item.status,
                "confirm_via": "proposal card / work_item_confirm",
            }

    def _delegation_catalog(self, project_id: str, context: ToolContext, scope: _DispatchScope) -> dict[str, list[str]]:
        # A stale transport or an old catalog never grants execution rights.
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project_id)
            handle_pair = None
            if handle is not None and not handle.closing:
                runtime = getattr(handle, "runtime", None)
                loop = getattr(handle, "loop", None)
                if runtime is not None and loop is not None and loop.is_running():
                    handle_pair = (
                        getattr(runtime, "thread_id", None),
                        getattr(runtime, "active_turn_id", None),
                    )
        with Session(self.bind) as session:
            current = session.get(Project, project_id)
            root = RootSessionStore(session).ensure(project_id)
            # Durable state can lag the native turn boundary: a live turn may
            # stream for a while before its TURN_STARTED projection binds the
            # row, or a restart recovery may leave the row idle while the
            # handle still owns the turn. Accept either the durable pair or a
            # live, non-closing handle pair, keeping thread and turn from the
            # same authority; a session with no turn anywhere still fails.
            durable_pair = (root.native_thread_id, root.active_turn_id)
            identity_matches = (
                durable_pair == (context.thread_id, context.turn_id)
                or (handle_pair is not None and handle_pair == (context.thread_id, context.turn_id))
            )
            if (not current or project_id in _PROJECT_RESETTING
                    or (current.context or {}).get("runtime_reset_required")
                    or not context.thread_id or not context.turn_id
                    or not identity_matches
                    or not self.lead_runtime_registry.supports_mcp(root.provider)
                    or self._project_multi_agent_mode(current)[0] != "proactive"):
                raise ValueError("MAC delegation is not active for this session")
            if scope.parent_id:
                parent = session.get(AgentSession, scope.parent_id)
                if (not parent or parent.project_id != project_id or parent.status != "running"
                        or monotonic() >= scope.deadline):
                    raise ValueError("Parent task is no longer active")
            allowed = {"read_only"}
            if scope.write_paths != ():
                allowed.add("workspace_write")
            config = self._agent_config.get("runtimes", {})
            return {
                name: sorted(access & allowed)
                for name, access in self.runtime.delegation_catalog().items()
                if access & allowed
                and config.get(name, {}).get("enabled", True)
            }

    def _resolve_worker_model(self, provider, requested):
        model = self.runtime.resolve_worker_model(provider, requested)
        name = model or worker_model(provider, self.runtime.provider_profiles().get(provider) or {}, self.settings)
        with Session(self.bind) as session:
            if unusable_backend(session, provider, worker_channel(self.settings, provider, name), name):
                raise ValueError("Model unavailable after quota rejection. Refresh the agent list and choose an available model.")
        return model

    def _delegation_tools(self, project: Project, scope: _DispatchScope | None = None,
                          *, recovery: _DispatchRecovery | None = None) -> list[DynamicTool]:
        limit = max(10, self.settings.agent_timeout_seconds)
        budget = delegation_batch_limit(project.context)
        text = {"type": "string", "minLength": 1, "pattern": r"\S"}
        fields = {
            "assignee": {**text, "description": "Exact id you chose from list_agents."},
            "task_name": {**text, "description": "Unique task name in this project."},
            "message": {**text, "description": "One complete outcome, required inputs, scope, acceptance criteria "
                                               "and evidence to return."},
            "reason": {**text, "maxLength": 300,
                       "description": "In the user's language, explain the explicit request, need for independent "
                                      "judgment or which other outcome you will advance in parallel to save time. "
                                      "If splitting one deliverable, say why that takes priority."},
            "access": {"type": "string", "enum": ["read_only", "workspace_write"],
                       "description": "The caller must choose access for each task. No default."},
            "timeout_seconds": {
                "type": "integer", "minimum": 10, "maximum": limit,
                "description": "Execution budget per attempt, separate from result polling. Allow generous "
                               "time for complex work including setup, tools and validation. The parent deadline "
                               "and configured total limit still apply across a restart.",
            },
        }
        required = list(fields)
        fields["model"] = _WORKER_MODEL_FIELD
        fields["requires"] = {
            "type": "array", "items": text, "uniqueItems": True,
            "description": "List local tools for the work and its checks. Include shell to run commands or tests. "
                           "Write access alone does not provide shell or guarantee dependencies in the isolated copy. "
                           "Retries inherit omitted requirements. Use [] for self-contained text. "
                           "This grants no permissions.",
        }
        fields["retry_of"] = {
            **text, "description": "For a retry, give the failed task_name from this caller and turn. "
                                  "Use action=start, a new task_name and the same access and file scope.",
        }
        fields["write_paths"] = {
            "type": "array", "items": text, "minItems": 1, "uniqueItems": True,
            "description": "Required only for workspace_write. Exact relative Git file paths. "
                           "Writes run in isolated copies and return a patch for review.",
        }
        schema = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["start", "status", "result", "cancel", "apply"]},
                "task_name": text,
                "patch_id": {"type": "string", "pattern": "^[a-f0-9]{64}$",
                             "description": "With action=apply and task_name only, after reviewing that result."},
                "patch_offset": {"type": "integer", "minimum": 1,
                                 "description": "For a large diff, pass next_patch_offset with action=result "
                                                "and one task_name. Review all chunks before applying."},
                "summary_only": {"type": "boolean", "description": "For result, omit diffs and baselines. "
                                 "Collect full result before applying."},
                "task_names": {
                    "type": "array", "items": text, "minItems": 1, "uniqueItems": True,
                    "description": "For action=result alone. Collect ready results in order without waiting. "
                                   "Confirmed applied changes return short receipts. Use task_name for details.",
                },
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 30},
                "tasks": {
                    "type": "array", "minItems": 1,
                    "items": {"type": "object", "additionalProperties": False,
                              "properties": fields, "required": required},
                },
            },
        }

        def roster(arguments, context):
            current = scope or _DispatchScope(_DispatchBudget(budget))
            catalog = self._delegation_catalog(project.id, context, current)
            if current.budget.remaining == 0:
                catalog = {}
            with Session(self.bind) as session:
                profiles, metrics = worker_catalog(session, self.settings, self.runtime, catalog)
            return {
                "agents": [
                    {"id": name, "access": catalog[name], "tools": list(self.runtime.delegation_tools_for(name)),
                     "profile": profiles.get(name, {}),
                     **({"read_files": "Require read_files to read UTF-8 files by path in a private Git snapshot."}
                        if self.runtime.uses_mcp_reader(name) else {}),
                     **({"shell": "Require shell for offline checks in a private Git snapshot. "
                                  "Python 3 standard library, only $TMPDIR writable."}
                        if self.runtime.uses_verification_shell(name) else {}),
                     "recent_metrics": metrics.get(name, {})}
                    for name in sorted(profiles)
                ],
                "configured_timeout_limit_seconds": limit,
                "parent_remaining_seconds": (None if current.deadline is None
                                             else max(0, int(current.deadline - monotonic()))),
                "remaining_tasks_in_batch": current.budget.remaining,
                "max_tasks_per_call": current.budget.remaining,
                "selection_guidance": _SELECTION_GUIDANCE,
                "permitted_write_paths": current.write_paths,
                **notices(context),
            }

        # One registry per caller binding. A sibling cannot collect or cancel
        # another caller's work, even if it knows the project-wide task name.
        jobs: dict[tuple[str, str, str], _DispatchJob] = {}
        synchronous = {}

        def notices(context):
            # Claim on this caller's event loop before any I/O. A direct
            # result waiter already receives the entire outcome.
            ready = []
            for (thread, turn, name), job in jobs.items():
                if ((thread, turn) == (context.thread_id, context.turn_id)
                        and not job.announced and not job.collectors and not job.cancelling
                        and job.task.done() and not job.task.cancelled()):
                    job.announced = True
                    ready.append({"task_name": name, "status": job.terminal_status()})
            return {"completion_notices": ready} if ready else {}

        def recipient():
            # Scoped CLI workers share the enclosing turn IDs, never its input
            # channel. They receive notices on their own MCP replies instead.
            if scope is not None:
                return None
            with _ROOT_THREADS_GUARD:
                handle = _ROOT_THREADS.get(project.id)
                if (handle and handle.engine is self and handle.loop is asyncio.get_running_loop()
                        and handle.multi_agent_mode == "proactive" and not handle.closing
                        and not handle.stop_round_id and not handle.shutdown_round_id
                        and project.id not in _PROJECT_RESETTING):
                    return getattr(handle.runtime, "notify_completion", None)

        async def notify_when_ready(job, context, current, send):
            await asyncio.wait({job.task})
            if (job.announced or job.collectors or job.cancelling or job.task.cancelled()
                    or recipient() != send):
                return
            try:
                self._delegation_catalog(project.id, context, current)
                ready = notices(context).get("completion_notices")
                if not ready:
                    return
                # No agent output, error, prompt or patch in the input stream.
                for item in ready:
                    if not re.fullmatch(r"[\w.-]{1,100}", item["task_name"]):
                        item["task_name"] = None
                text = ("<subagent_notification>\n[MAC] Internal task status only. "
                        "Collect via delegate_tasks action=result with task_name or task_names.\n"
                        + json.dumps(ready, ensure_ascii=False) + "\n</subagent_notification>")
                await asyncio.wait_for(send(context.thread_id, context.turn_id, text), timeout=5)
            except Exception as exc:
                # Delivery may have succeeded even if its acknowledgement was
                # lost. Do not replay or change the underlying job's result.
                logger.warning("MAC completion notice unavailable (%s)", type(exc).__name__)

        def work_key(owner, call):
            # Preserve formatting inside the task (code, data) and independent reviewers.
            return (owner, call["provider"], call["access"], tuple(sorted(call["write_paths"])),
                    call["message"].strip())

        project_path = Path(project.workspace_path).resolve()
        source = scope.snapshot.path if scope and scope.snapshot else project_path

        def public_results(batch):
            return [
                {"assignee": item["provider"], **{k: item.get(k) for k in (
                    "task_name", "success", "message", "message_truncated", "error", "patch")},
                 **({"model": item["model"]} if item.get("model") else {}),
                 **({"delivery": item["delivery"], "execution_success": True,
                     "empty_files": item.get("empty_files", [])} if item.get("delivery") else {}),
                 **({"patch_base": item.get("patch_base")} if item.get("patch") else {})}
                for item in batch["results"]
            ]

        async def checked(batch, *, collecting=True):
            # Keep the raw tool cache intact for a fresh base check at collection.
            results = public_results(batch)
            response = {"results": results}
            patches = [item for item in results if item["patch"]]
            if patches:
                from mac_system.agents.delegation_workspace import check_patches

                if collecting:
                    # Only MAC's durable receipt can attest to prior delivery.
                    # The worker's message and the cached reply are not evidence.
                    with Session(self.bind) as session:
                        store = RootSessionStore(session)
                        for item in patches:
                            data = store.get_agent(project.id, item["task_name"]).result
                            previous = data.get("integration")
                            if "patch_target" not in data:
                                if previous == "needs_validation":
                                    previous = "legacy"
                                elif data.get("conflict_reason") == "source_changed":
                                    previous = "unconfirmed"
                            item["_receipt"] = {"patch_target": data.get("patch_target"),
                                                "integration": previous, "conflicts": data.get("conflicts")}
                response["integration"] = await check_patches(source, patches)
                await self._record_patch_checks(project.id, patches)
            response["success"] = all(item["success"] for item in results)
            return response

        async def execute(calls, context, current, *, collecting=True):
            try:
                batch = await self._run_external_agents(project, {"agents": calls}, context, delegated=current)
                # Both the single-call and batch replay caches carry only a
                # reference for large diffs. Resolve it in this caller's scope.
                for call, item in zip(calls, batch["results"]):
                    if ref := item.get("patch_ref"):
                        with Session(self.bind) as session:
                            row = session.get(AgentSession, ref)
                            if (not row or row.project_id != project.id or row.task_name != call["task_name"]
                                    or row.id != call.get("reservation", ref) or row.provider != call["provider"]
                                    or row.access != call["access"] or row.result.get("cancelled")
                                    or row.result.get("parent_agent_id") != current.parent_id
                                    or row.result.get("write_paths") != call["write_paths"]
                                    or not row.result.get("patch")):
                                raise ValueError("Large patch unavailable for this task")
                            call["reservation"] = ref
                            item.update(patch=row.result["patch"], patch_base=row.result["patch_base"])
                return batch, await checked(batch, collecting=collecting)
            except (Exception, asyncio.CancelledError):
                await self._record_patch_checks(project.id, calls, interrupted=True)
                raise

        def schedule(call, context, current, claim, index):
            child = replace(context, call_id=f"{context.call_id}:job:{index}")
            task = asyncio.create_task(execute([call], child, current, collecting=False))

            def finished(done):
                claim.close()
                # Even cancellation before the coroutine first runs must close
                # the durable reservation. Normal completions already did so.
                error = None if done.cancelled() else done.exception()
                if not done.cancelled() and not error and done.result()[1]["success"]:
                    return
                with Session(self.bind) as session:
                    row = session.get(AgentSession, call["reservation"])
                    if row and row.status == "pending":
                        self._finish_interrupted_agent(session, row, done.cancelled(), "派工未启动")

            task.add_done_callback(finished)
            context.track(task)
            job = _DispatchJob(context.call_id, call, task)
            jobs[context.thread_id, context.turn_id, call["task_name"]] = job
            if send := recipient():
                context.track(asyncio.create_task(notify_when_ready(job, context, current, send)))

        async def inspect_job(job, current, action, wait_seconds, summary_only=False, patch_offset=None):
            task = job.task
            name = job.call["task_name"]
            if action == "cancel" and not task.done() and not job.cancelling:
                with Session(self.bind) as session:
                    row = session.get(AgentSession, job.call["reservation"])
                    if row and row.status in ("pending", "running"):
                        row.result = {**row.result, "cancelled": True}
                        session.commit()
                job.cancelling = task.cancel()
            if wait_seconds and not task.done():
                # Cancelling the poll must never cancel the work.
                await asyncio.wait({task}, timeout=wait_seconds)
            reply = {"task_name": name}
            if job.call.get("model"):
                reply["model"] = job.call["model"]
            if not task.done():
                reply["status"] = "cancelling" if job.cancelling else "running"
                state = self._progress.get(project.id)
                if state:
                    with Session(self.bind) as session:
                        row = RootSessionStore(session).get_agent(project.id, name)
                        step = row and state.agent_executions.get(f"external:{row.id}")
                        if step and step.activity:
                            reply["activity"] = _progress_text(step.activity, 160)
                return reply
            if task.cancelled():
                return {**reply, "status": "cancelled", "success": False}
            if exc := task.exception():
                return {**reply, "status": "failed", "success": False, "error": redact_text(str(exc))[:500]}
            raw, outcome = task.result()
            if patch_offset is not None:
                # Continue the same checked result without replaying the Git
                # trial for every chunk. Apply always rechecks the live files.
                chunk = job.patch_chunk(outcome["results"][0].get("patch"), patch_offset)
                return {**reply, "status": job.terminal_status(), "success": True, "results": [chunk]}
            if action == "result" and "integration" in outcome:
                item = outcome["results"][0]
                if outcome["integration"]["status"] != "conflict" or item.get("application"):
                    with _claim_writes(project_path, [job.call], current):
                        outcome.update(await checked(raw))
                elif item.get("conflict_reason"):
                    # A terminal rejection still needs its reason on a resumed card.
                    await self._record_patch_checks(project.id, [item])
            reply["status"] = job.terminal_status()
            if action == "result":
                reply.update(outcome)
                item = outcome["results"][0]
                if item.get("patch") and item["success"]:
                    reply["results"] = [job.offer_patch(item, summary_only=summary_only)]
            return reply

        async def apply_job(job, current, context, patch_id):
            from mac_system.agents.delegation_workspace import apply_reviewed

            call = job.call
            if (patch_id != job.offered_patch or job.cancelling or call["access"] != "workspace_write"
                    or (current.write_paths is not None and
                        (not current.snapshot or not set(call["write_paths"]) <= set(current.write_paths)))):
                raise ValueError("Collect and review the full result for this task first")
            raw, outcome = job.task.result()
            item = raw["results"][0]
            if not item["success"] or not item.get("patch") or patch_id != job.patch_id(item):
                raise ValueError("Invalid patch receipt")
            with _claim_writes(project_path, [call], current):
                outcome.update(await checked(raw))
                if outcome["integration"]["status"] == "needs_validation":
                    # Recheck active caller and persisted scope after the async trial.
                    catalog = self._delegation_catalog(project.id, context, current)
                    with Session(self.bind) as session:
                        row = session.get(AgentSession, call["reservation"])
                        active = session.get(Project, project.id)
                        if (not active or Path(active.workspace_path).resolve() != project_path
                                or not row or row.project_id != project.id or row.task_name != call["task_name"]
                                or row.status != "completed" or row.access != "workspace_write"
                                or "workspace_write" not in catalog.get(row.provider, ())
                                or row.result.get("parent_agent_id") != current.parent_id
                                or row.result.get("cancelled") or row.result.get("integration") != "needs_validation"
                                or row.result.get("patch") != item["patch"]
                                or row.result.get("patch_base") != item["patch_base"]
                                or set(item["patch_base"]) != set(call["write_paths"])):
                            raise ValueError("Patch or authorization changed. Recheck the task.")
                        target = row.result.get("patch_target")
                    written = await apply_reviewed(source, item["patch"], item["patch_base"], target)
                    # Git exit alone cannot confirm delivery. This also handles a
                    # previously applied patch whose reply was lost.
                    outcome.update(await checked(raw))
                    if not written and outcome["integration"]["status"] == "needs_validation":
                        return {"task_name": call["task_name"], "success": False,
                                "application": "not_applied", "error": "Git could not apply the reviewed patch. "
                                "Check file permissions, links and the current result before manual integration."}
                result = outcome["results"][0]
                applied = outcome["integration"]["status"] == "applied"
                return {"task_name": call["task_name"], "success": applied,
                        "application": result.get("application", "not_applied"),
                        "integration": outcome["integration"],
                        **({} if applied else {"conflicts": result.get("conflicts", []),
                                               "error": result.get("error") or
                                               "Application not confirmed. Check files and result before manual integration."})}

        async def dispatch(arguments, context):
            jsonschema.validate(arguments, schema)
            current = scope or _DispatchScope(_DispatchBudget(budget))
            catalog = self._delegation_catalog(project.id, context, current)
            action = arguments.get("action")
            owner = (context.thread_id, context.turn_id)
            grouped = "task_names" in arguments
            if "patch_offset" in arguments and (
                    action != "result" or arguments.keys() != {"action", "task_name", "patch_offset"}
                    or type(arguments["patch_offset"]) is not int):
                raise ValueError("Use patch_offset only with action=result and one task_name")
            if action == "apply":
                if arguments.keys() != {"action", "task_name", "patch_id"}:
                    raise ValueError("Use apply with only task_name and patch_id")
                job = jobs.get((*owner, arguments["task_name"]))
                if not job:
                    raise ValueError("Unknown task_name for this caller and turn")
                return await apply_job(job, current, context, arguments["patch_id"])
            if "patch_id" in arguments or ("summary_only" in arguments and action != "result"):
                raise ValueError("Only apply accepts patch_id and only result accepts summary_only")
            if grouped and (action != "result" or arguments.keys() - {"action", "task_names", "summary_only"}):
                raise ValueError("Use task_names only with action=result and no other arguments.")
            if action in ("status", "result", "cancel"):
                if "tasks" in arguments or ("wait_seconds" in arguments and action != "result"):
                    raise ValueError("Use task_name only. wait_seconds is optional for result.")
                names = arguments["task_names"] if grouped else [arguments.get("task_name")]
                selected = [jobs.get((*owner, name)) for name in names]
                if None in selected:
                    raise ValueError("Unknown task_name for this caller and turn")
                replies = []
                for job in selected:
                    job.collectors += 1
                try:
                    for job in selected:
                        try:
                            reply = await inspect_job(job, current, action, arguments.get("wait_seconds", 0),
                                                      arguments.get("summary_only", False), arguments.get("patch_offset"))
                        except ValueError as exc:
                            if not grouped:
                                raise
                            # A busy file must not hide the other jobs' results.
                            replies.append({"task_name": job.call["task_name"], "status": "collection_error",
                                            "success": False, "error": redact_text(str(exc))[:500]})
                            continue
                        if job.task.done():
                            job.announced = True
                        if not grouped:
                            return reply
                        if reply.get("success") and reply.get("integration", {}).get("status") == "applied":
                            # Keep the cached outcome intact for single-task inspection.
                            reply = {"task_name": reply["task_name"], "status": reply["status"],
                                     "success": True, "application": "applied"}
                        replies.append(reply)
                    return {"tasks": replies}
                finally:
                    for job in selected:
                        job.collectors -= 1
            if "tasks" not in arguments or "task_name" in arguments or "wait_seconds" in arguments:
                raise ValueError("Supply tasks to start a batch")
            names = [task["task_name"] for task in arguments["tasks"]]
            if len(set(names)) != len(names):
                raise ValueError("Each task needs a unique task_name")
            existing = [jobs.get((*owner, name)) for name in names]
            if any(existing):
                if action == "start" and all(job and job.call_id == context.call_id for job in existing):
                    states = [await inspect_job(job, current, "status", 0) for job in existing]
                    for job in existing:
                        if job.task.done():
                            job.announced = True
                    return {"tasks": states}
                if action is not None or any(job and (job.call_id != context.call_id
                                                      or not job.call.get("synchronous")) for job in existing):
                    raise ValueError("Task name already used. Collect results by task_name.")
            calls = []
            for task in arguments["tasks"]:
                if " ".join(task["message"].split()) in current.objectives:
                    raise ValueError("Cannot delegate an ancestor's task unchanged")
                paths = []
                if task["access"] == "workspace_write":
                    from mac_system.agents.delegation_workspace import normalize_write_paths

                    paths = normalize_write_paths(task.get("write_paths", []))
                    if not paths or (current.write_paths is not None and
                                     not set(paths).issubset(current.write_paths)):
                        raise ValueError("Write paths must be within your assigned files")
                elif "write_paths" in task:
                    raise ValueError("read_only tasks cannot claim files")
                if task["access"] not in catalog.get(task["assignee"], ()):
                    raise ValueError("Assignee or access unavailable. Refresh list_agents.")
                inherited_tools = []
                requested_model = task.get("model")
                if previous := task.get("retry_of"):
                    prior = jobs.get((*owner, previous))
                    if (action != "start" or prior is None or prior.cancelling
                            or prior.call["access"] != task["access"]
                            or set(prior.call["write_paths"]) != set(paths)
                            or (await inspect_job(prior, current, "status", 0))["status"] != "failed"):
                        raise ValueError("retry_of must reference your failed job with the same access and files")
                    inherited_tools = prior.call["requires"]
                    if requested_model is None and prior.call["provider"] == task["assignee"]:
                        requested_model = prior.call.get("model")
                model = self._resolve_worker_model(task["assignee"], requested_model)
                if (previous and is_free_worker(prior.call["provider"], prior.call.get("model"))
                        and not is_free_worker(task["assignee"], model)):
                    raise ValueError("A free OpenRouter task cannot be retried on a paid route.")
                requires = task.get("requires", inherited_tools)
                if requires and not set(requires).issubset(self.runtime.delegation_tools_for(task["assignee"])):
                    raise ValueError("Assignee lacks required tools. Supply the inputs or report the limitation.")
                calls.append({
                    "provider": task["assignee"], "selection_reason": task["reason"],
                    **({"model": model} if model else {}),
                    "write_paths": paths, "claim_id": uuid4().hex,
                    "requires": requires,
                    **({"retry_of": previous} if previous else {}),
                    **{k: task[k] for k in ("task_name", "message", "access", "timeout_seconds")},
                })
            # Check the whole batch before reservations, including work restored after restart.
            # A finished task may have different inputs now. Never cache by prompt alone.
            active = {work_key(owner, job.call): name for (thread, turn, name), job in jobs.items()
                      if (thread, turn) == owner and not job.task.done()}
            batch = {}
            for call in calls:
                key = work_key(owner, call)
                if key in batch:
                    raise ValueError(f"Duplicate of {batch[key]} in this batch. Submit it only once.")
                if key in active:
                    raise ValueError(f"Already running. Collect {active[key]} with action=result.")
                if key in synchronous:
                    raise ValueError(f"Already running in a synchronous batch. Await {synchronous[key]}.")
                batch[key] = call["task_name"]
            # A retry lookup above can yield. Check the shared count just before admission.
            remaining = current.budget.remaining
            if remaining is not None and len(calls) > remaining:
                raise ValueError(f"Batch limit exceeded: {remaining} tasks remaining including descendants. "
                                 "No tasks started. See /multi for this project's setting.")
            if action is None:  # Older clients expect ordered, joint trial results.
                with _claim_writes(project_path, calls, current):
                    current.budget.count(len(calls))
                    synchronous.update(batch)
                    try:
                        raw, outcome = await execute(calls, context, current)
                        # Legacy synchronous callers still receive ordered trial
                        # results. Bind oversized edits for the same review/apply
                        # path as background jobs, without dispatching again.
                        for index, item in enumerate(outcome["results"]):
                            original = raw["results"][index]
                            if not original.get("patch_ref") or not item.get("patch"):
                                continue
                            job = existing[index]
                            if not job:
                                future = asyncio.get_running_loop().create_future()
                                future.set_result(({"results": [original]}, {
                                    "success": True, "results": [item],
                                    "integration": {"status": "needs_validation"},
                                }))
                                call = dict(calls[index], synchronous=True)
                                job = _DispatchJob(context.call_id, call, future, announced=True)
                                jobs[(*owner, item["task_name"])] = job
                            outcome["results"][index] = job.offer_patch(item)
                        return outcome
                    finally:
                        for key in batch:
                            del synchronous[key]

            # Reserve the entire batch before scheduling. Each completion releases
            # its own files, including cancellation before the coroutine starts.
            with ExitStack() as rollback:
                claims = []
                for call in calls:
                    claim = ExitStack()
                    claim.enter_context(_claim_writes(project_path, [call], current))
                    rollback.callback(claim.close)
                    claims.append(claim)
                with Session(self.bind) as session:
                    store = RootSessionStore(session)
                    if any(store.get_agent(project.id, name) for name in names):
                        raise ValueError("Task name already exists in this project")
                    root = store.ensure(project.id)
                    for call in calls:
                        call["reservation"] = generate_id("agent")
                        started = time()
                        seconds = call["timeout_seconds"]
                        if current.deadline is not None:
                            seconds = min(seconds, current.deadline - monotonic())
                        session.add(AgentSession(
                            id=call["reservation"], project_id=project.id, root_agent_session_id=root.id,
                            task_name=call["task_name"], provider=call["provider"], access=call["access"],
                            objective=call["message"], status="pending", result={
                                "selection_reason": redact_text(call["selection_reason"])[:300],
                                **({"model": call["model"]} if call.get("model") else {}),
                                "parent_agent_id": current.parent_id, "write_paths": call["write_paths"],
                                "timeout_seconds": call["timeout_seconds"], "batch_id": current.budget.batch_id,
                                **({"retry_of": call["retry_of"]} if call.get("retry_of") else {}),
                                "resume": {"round": root.active_history_round_id, "thread": context.thread_id,
                                           "workspace": str(project_path), "started": started, "expires": started + seconds,
                                           "attempt": 0, "requires": call["requires"]},
                            }))
                    session.commit()
                current.budget.count(len(calls))
                for index, (call, claim) in enumerate(zip(calls, claims)):
                    schedule(call, context, current, claim, index)
                rollback.pop_all()
            return {"tasks": [{"task_name": call["task_name"], "status": "running",
                               **({"model": call["model"]} if call.get("model") else {})}
                              for call in calls]}

        if recovery:
            # Only the original caller can collect these jobs. Each restarted
            # worker binds its own direct children through this same path.
            with Session(self.bind) as session:
                root = RootSessionStore(session).ensure(project.id)
                rows = session.exec(select(AgentSession).where(
                    AgentSession.project_id == project.id, AgentSession.root_agent_session_id == root.id,
                    AgentSession.result["resume"]["round"].as_string() == recovery.round_id,
                    AgentSession.result["resume"]["thread"].as_string() == recovery.thread_id,
                    AgentSession.result["resume"]["workspace"].as_string() == str(project_path),
                    AgentSession.result["parent_agent_id"].as_string() == (scope.parent_id if scope else None),
                )).all()
                budgets = {}
                if rows and not scope:
                    for key, used in session.exec(select(
                            AgentSession.result["batch_id"].as_string(), func.count(AgentSession.id)
                    ).where(AgentSession.project_id == project.id,
                            AgentSession.result["batch_id"].as_string().in_({r.result["batch_id"] for r in rows})
                    ).group_by(AgentSession.result["batch_id"].as_string())):
                        budgets[key] = _DispatchBudget(budget, key)
                        budgets[key].count(used)

            def restore(context):
                for index, row in enumerate(rows):
                    data = row.result
                    saved = data["resume"]
                    current = scope or _DispatchScope(budgets[data["batch_id"]])
                    call = dict(provider=row.provider, task_name=row.task_name, access=row.access,
                                message=row.objective, selection_reason=data["selection_reason"],
                                write_paths=data["write_paths"], timeout_seconds=data["timeout_seconds"],
                                requires=saved.get("requires", []), claim_id=uuid4().hex, reservation=row.id)
                    if data.get("model"):
                        call["model"] = data["model"]
                    error = data.get("error") or row.latest_message
                    if (row.status == "failed" and data.get("interrupted") and not saved["attempt"]
                            and not data.get("cancelled") and not data.get("execution_success")
                            and "success" not in data and "timeout_limit_seconds" not in data):
                        try:
                            renewed = _restart_dispatch_budget(saved, call["timeout_seconds"], limit, current.deadline)
                            catalog = self._delegation_catalog(project.id, context, current)
                            if row.access not in catalog.get(row.provider, ()):
                                raise ValueError("原执行者或权限已不可用")
                            profile = self.runtime.provider_profiles().get(row.provider) or {}
                            # A CLI may report a fixed default but accept no model argument.
                            # Check that default without forging an explicit selection.
                            if call.get("model") and not profile.get("models"):
                                if call["model"] != worker_model(row.provider, profile, self.settings):
                                    raise ValueError("原子任务的默认模型已变化")
                                call.pop("model")
                            self._resolve_worker_model(row.provider, call.get("model"))
                            if row.native_session_id and not self.runtime.can_resume_worker(row.provider):
                                raise ValueError("原执行者已不支持恢复该会话")
                            if data.get("cloud") and data["cloud"] != billing_cloud(
                                self.settings, row.provider, profile={**profile, "model": data.get("model")}
                            ):
                                raise ValueError("原子任务的云渠道已变化")
                            if call["requires"] and not set(call["requires"]).issubset(
                                    self.runtime.delegation_tools_for(row.provider)):
                                raise ValueError("原执行者已不支持任务所需的工具")
                            if row.access == "workspace_write":
                                from mac_system.agents.delegation_workspace import normalize_write_paths
                                paths = normalize_write_paths(call["write_paths"])
                                if current.write_paths is not None and not set(paths).issubset(current.write_paths):
                                    raise ValueError("写入范围已变化")
                            with ExitStack() as claim:
                                claim.enter_context(_claim_writes(project_path, [call], current))
                                with Session(self.bind) as writer:
                                    # Atomically consume this interruption once, before launching.
                                    retry = {**data, "resume": renewed}
                                    if "model" not in call:
                                        retry.pop("model", None)
                                    retry.pop("interrupted")
                                    retry.pop("error", None)
                                    changed = writer.execute(update(AgentSession).where(
                                        AgentSession.id == row.id, AgentSession.status == "failed",
                                        AgentSession.result == data,
                                    ).values(status="pending", result=retry, latest_message="正在续接子任务"))
                                    if changed.rowcount != 1:
                                        raise ValueError("子任务状态已变化")
                                    writer.commit()
                                schedule(call, context, current, claim.pop_all(), index)
                            continue
                        except ValueError as exc:
                            error = str(exc)
                    # Finished work only needs its reply and (if any) a fresh
                    # patch check on collection. Never re-run a paid execution.
                    message = data.get("message") or ""
                    success = row.status == "completed"
                    raw = {"results": [{**data, "success": success, "provider": row.provider,
                           "task_name": row.task_name, "message": _compact_text(message, limit=8000) or "",
                           "message_truncated": len(message) > 8000, "error": None if success else error}]}
                    outcome = {"success": success, "results": public_results(raw)}
                    if row.status == "conflict":
                        item = outcome["results"][0]
                        item.update(patch=None, conflict_reason=data.get("conflict_reason"),
                                    conflicts=data.get("conflicts", []))
                        if data.get("patch") and data.get("integration") in ("unconfirmed", "applied_changed"):
                            item["application"] = data["integration"]
                            raw["results"][0].update(success=True, error=None)
                        elif (data.get("patch") and "patch_target" not in data
                              and data.get("conflict_reason") == "source_changed"):
                            # Old receipts cannot distinguish collection from first delivery.
                            item.update(application="unconfirmed", error="Prior application unknown. Check files.")
                            raw["results"][0].update(success=True, error=None)
                        outcome["integration"] = {"status": "conflict"}
                    elif data.get("patch") and not data.get("cancelled"):
                        raw["results"][0].update(success=True, error=None)
                        outcome["integration"] = {"status": "needs_validation"}
                    future = asyncio.get_running_loop().create_future()
                    if data.get("cancelled"):
                        future.cancel()
                    else:
                        future.set_result((raw, outcome))
                    # The recovery prompt already lists persisted terminal jobs.
                    jobs[context.thread_id, context.turn_id, row.task_name] = _DispatchJob(
                        context.call_id, call, future, announced=True)

            recovery.prompt = ("\n\n[MAC] Recheck all unfinished deliverables within your assignment. "
                               "Consider whole deliverables for parallel work before splitting one.")
            if rows:
                recovery.restore = restore
                recovery.prompt += _recovery_job_prompt(
                    rows, fresh_copy=scope is not None and not (scope.snapshot and scope.snapshot.reopened)
                )

        async def delegate(arguments, context):
            reply = await dispatch(arguments, context)
            if arguments.get("action") == "start":
                reply["completion_delivery"] = "active_turn" if recipient() else "next_mcp_reply"
            return {**reply, **notices(context)}

        tools = [
            DynamicTool("list_agents", "List teammates, access, local tools ([] means text only) and recent outcomes. "
                        "Use the user's specified assignee without substitution. Otherwise choose "
                        "an available assignee before calling delegate_tasks.",
                        {"type": "object", "properties": {}, "additionalProperties": False},
                        roster, mcp_only=True),
            DynamicTool("delegate_tasks", "Use action=start with one or more tasks to run in the background. "
                        "Each top-level batch shares its limit with descendants. Check list_agents for "
                        "remaining_tasks_in_batch (null means unlimited). Independent batches can overlap. "
                        "Completion notices arrive in the active turn or on the next MAC reply as indicated. "
                        "Work in parallel without polling. Group ready results with action=result and task_names. "
                        "Use action=status, result or cancel with one task_name from this caller. "
                        "For patch_chunk, read each next_patch_offset with action=result, task_name and "
                        "patch_offset until null. "
                        "After reviewing the complete diff, use action=apply with task_name and patch_id if provided. "
                        "It confirms application, not tests. Never echo the diff into a command. "
                        "When retrying a failed job, link the new task with retry_of. "
                        "Only result accepts wait_seconds (0–30, default 0). Collect before finishing "
                        "or outstanding tasks are cancelled. Omitting action waits for the whole batch. "
                        + _DELEGATION_VALUE + "The same criteria apply at every level within scope. "
                        "Specify access. Use disjoint writes. "
                        "Writes need exact write_paths and return an unapplied patch. Check integration "
                        "and test combined changes. No automatic reassignment.",
                        schema, delegate, mcp_only=True),
        ]
        if scope and scope.read_files and scope.snapshot:
            async def read_file(arguments, context):
                self._delegation_catalog(project.id, context, scope)
                try:
                    result = await scope.snapshot.read_file(**arguments)
                    return {**result, **notices(context)}
                except OSError as exc:
                    raise ValueError("File missing or unsafe in private copy") from exc

            tools.append(DynamicTool(
                "read_file", "Read a UTF-8 file from the private Git snapshot, including edits. "
                "Use a project-relative path. Continue at next_offset until null.",
                {"type": "object", "additionalProperties": False, "required": ["path"],
                 "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 4096},
                                "offset": {"type": "integer", "minimum": 0}}},
                read_file, mcp_only=True))
        if scope and scope.verify_shell and scope.snapshot:
            from mac_system.agents.verification_shell import verify_shell

            async def verify(arguments, context):
                self._delegation_catalog(project.id, context, scope)
                result = await verify_shell(scope.snapshot.path, arguments["command"], scope.deadline - monotonic())
                return {**result, **notices(context)}

            tools.append(DynamicTool(
                "verify_shell", "Run an offline shell command in the read-only private snapshot, including "
                "your current edits. Only $TMPDIR is writable and is discarded after each command. "
                "Use python3 for Python checks. Inspect exit_code and output.",
                {"type": "object", "additionalProperties": False, "required": ["command"],
                 "properties": {"command": {"type": "string", "minLength": 1, "maxLength": 16384}}},
                verify, mcp_only=True))
        if scope and scope.write_paths and scope.snapshot:
            def write_file(arguments, context):
                self._delegation_catalog(project.id, context, scope)
                try:
                    return {**scope.snapshot.write_file(**arguments), **notices(context)}
                except OSError as exc:
                    raise ValueError("File missing or unsafe in private copy") from exc

            tools.append(DynamicTool(
                "write_file", "Write UTF-8 content to one assigned file in your private copy. "
                "Supply old_text to replace one exact match instead of overwriting the file.",
                {"type": "object", "additionalProperties": False, "required": ["path", "content"],
                 "properties": {"path": {"type": "string", "enum": list(scope.write_paths)},
                                "content": {"type": "string", "maxLength": 65536},
                                "old_text": {"type": "string", "minLength": 1, "maxLength": 65536}}},
                write_file, mcp_only=True))
        return tools

    @staticmethod
    def _worker_restarting(project_id, round_id):
        with _ROOT_THREADS_GUARD:
            handle = _ROOT_THREADS.get(project_id)
            return bool(handle and round_id and handle.shutdown_round_id == round_id
                        and handle.stop_round_id != round_id)

    @staticmethod
    def _finish_interrupted_agent(session, row, cancelled, reason):
        data = dict(row.result)
        round_id = data.get("resume", {}).get("round")
        if (cancelled and not data.get("cancelled")
                and RootAgentEngine._worker_restarting(row.project_id, round_id)):
            data["interrupted"] = True
            data["resume"] = {**data["resume"], "interrupted_at": time()}
            reason = "服务重启中断了子任务"
        elif cancelled:
            data["cancelled"] = True
        RootSessionStore(session).update_agent(row, status="failed", latest_message=reason, result=data)

    def _available_external_providers(self, project: Project) -> set[str]:
        providers = set(self.runtime.available_providers())
        execution_provider = (project.context or {}).get("execution_provider")
        return providers & {execution_provider} if execution_provider else providers

    async def _record_patch_checks(
        self, project_id: str, items: list[dict], *, interrupted: bool = False,
    ) -> None:
        """Project trial results without changing the replayable provider output."""
        def label(value: str, limit: int) -> str:
            text = " ".join(redact_text(value).split())
            if len(text) <= limit:
                return text
            return text[:limit // 2] + "…" + text[-(limit // 2 - 1):]

        reasons = {
            "invalid_base": "缺少有效的文件基线，请重新生成补丁",
            "source_changed": "文件已变化或无法安全核对，请按现状重新核对",
            "trial_failed": "补丁无法合并，请核对改动或重新生成",
        }
        notices = []
        with Session(self.bind) as session:
            store = RootSessionStore(session)
            for item in items:
                target = item.pop("_target", None)
                row = store.get_agent(project_id, item["task_name"])
                if row is None:
                    continue
                result = dict(row.result)
                claim = result.pop("pending_check", None)
                if interrupted and claim != item["claim_id"]:
                    continue
                reason = item.get("conflict_reason")
                paths = item.get("conflicts", [])
                application = item.get("application")
                if target:
                    result["patch_target"] = target
                if interrupted:
                    integration, status = "interrupted", "failed"
                    detail = "冲突检查中断，应用情况待核对"
                elif application == "applied":
                    integration, status = application, "completed"
                    detail = "已确认应用，仍需验证"
                elif reason:
                    integration, status = application or "conflict", "conflict"
                    detail = {
                        "applied_changed": "曾确认已应用，当前文件有变化或无法核对",
                        "unconfirmed": "文件有变化或无法安全核对，应用情况待核对",
                    }.get(application, reasons[reason])
                    if paths:
                        detail += "（" + label("、".join(paths), 42)
                        detail += (f" 等 {len(paths)} 项" if len(paths) > 1 else "") + "）"
                else:
                    integration, status = "needs_validation", "completed"
                    detail = "补丁通过冲突检查，待应用和验证"
                task = label(row.task_name, 32)
                notice = f"{task} · {detail}".translate(str.maketrans("<>[]", "＜＞［］"))
                latest = f"成果未采纳 · {notice}" if integration == "conflict" else notice
                if not interrupted:
                    result.pop("interrupted", None)
                result.update(execution_success=True, integration=integration,
                              success=status == "completed", conflicts=paths, conflict_reason=reason,
                              error=latest if interrupted else item.get("error"))
                if row.result == result and row.status == status:
                    state = self._progress.get(project_id)
                    if state and f"external:{row.id}" in state.agent_executions:
                        continue
                elif claim:
                    store.update_agent(row, status=status, latest_message=latest, result=result)
                else:
                    # Rechecking an existing delivery adds no worker time or usage.
                    row.status, row.latest_message, row.result = status, latest, result
                    session.commit()
                step_status = integration if status == "conflict" else status
                notices.append((row.id, row.provider, result, step_status, notice, latest))
        for agent_id, provider, result, status, notice, latest in notices:
            await self._project_external_agent_activity(
                project_id, agent_id, provider, result["selection_reason"], latest,
                step_status=status, public_update=notice, usage=result.get("cost"), usage_final=True,
                retry_of=result.get("retry_of"),
            )
        if notices:
            await self._flush_progress_snapshots(project_id)

    async def _run_external_agent(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
        *, delegated: _DispatchScope | None = None,
    ) -> dict[str, Any]:
        """Execute exactly one explicitly selected provider call."""

        # Each native request gets its own persistence session. Codex can issue
        # dynamic tool calls concurrently, and sharing one SQLAlchemy Session
        # across those coroutines would turn supported provider parallelism into
        # unsafe re-entrant transaction state.
        # Reading committed IDs must not reopen a transaction for the entire
        # provider wait. Final status is read and written in a fresh session.
        tool_session = Session(self.bind, expire_on_commit=False)
        tool_store = RootSessionStore(tool_session)

        owned_id = None
        timeout_limit = None
        resume_note = None

        async def execute(tool_call_id: str) -> dict[str, Any]:
            nonlocal owned_id, timeout_limit, resume_note
            provider = str(arguments["provider"])
            model = self._resolve_worker_model(provider, arguments.get("model"))
            profile = self.runtime.provider_profiles().get(provider) or {}
            name = model or worker_model(provider, profile, self.settings)
            channel = worker_channel(self.settings, provider, name)
            cloud = billing_cloud(self.settings, provider, profile={**profile, "model": name})
            if delegated:
                catalog = self._delegation_catalog(project.id, context, delegated)
                if arguments["access"] not in catalog.get(provider, ()):
                    raise ValueError("Assignee or access unavailable. Refresh list_agents.")
            elif provider not in self._available_external_providers(project):
                raise ValueError(
                    f"External provider is not currently available: {provider}. "
                    "Call list_external_agents and choose one of its provider ids."
                )
            selection_reason = " ".join(
                redact_text(str(arguments["selection_reason"])).split()
            )[:300]
            task_name = str(arguments["task_name"])
            message = str(arguments["message"])
            access = str(arguments["access"])
            timeout_seconds = int(arguments["timeout_seconds"])
            if timeout_seconds > max(10, self.settings.agent_timeout_seconds):
                raise ValueError(
                    "Requested external provider timeout exceeds the configured limit"
                )
            capabilities = {
                "read_only": ["Read"],
                "workspace_write": ["Read", "Edit", "Write", "Bash"],
                "host_automation": [
                    "Read",
                    "Edit",
                    "Write",
                    "Bash",
                    "HostAutomation",
                ],
            }[access]
            if delegated and arguments.get("reservation"):
                agent = tool_session.get(AgentSession, arguments["reservation"])
                if (not agent or agent.status != "pending" or agent.project_id != project.id
                        or agent.task_name != task_name or agent.provider != provider
                        or agent.result.get("model") != arguments.get("model")
                        or agent.access != access or agent.objective != message
                        or agent.result.get("cancelled")
                        or agent.result["parent_agent_id"] != delegated.parent_id
                        or agent.result["write_paths"] != arguments["write_paths"]):
                    raise ValueError("Delegation reservation no longer available")
                agent.result = {**agent.result, "spawn_tool_call_id": tool_call_id}
            else:
                agent = tool_store.create_agent(
                    project.id,
                    task_name=task_name,
                    provider=provider,
                    access=access,
                    objective=message,
                    tool_call_id=tool_call_id,
                    selection_reason=selection_reason,
                )
            owned_id = agent.id
            display = worker_display(provider)
            initial_activity = f"已选择 {display}，正在启动外部任务"
            lineage = ({"parent_agent_id": delegated.parent_id, "write_paths": arguments["write_paths"],
                        "batch_id": delegated.budget.batch_id}
                       if delegated else {})
            if name:
                lineage["model"] = name
            if cloud:
                lineage["cloud"] = cloud
            resume = agent.result.get("resume")
            deadline = monotonic() + timeout_seconds
            effective_limit = timeout_seconds
            if delegated:
                if resume:
                    deadline = min(deadline, monotonic() + resume["expires"] - time())
                if delegated.deadline is not None:
                    deadline = min(deadline, delegated.deadline)
                effective_limit = max(0, ceil(deadline - monotonic()))
                if resume and "remaining_seconds" in resume:
                    resume = {**resume, "limit_seconds": effective_limit}
                    resume_note = (f"原时限 {timeout_seconds} 秒 · 恢复时还剩 {resume['remaining_seconds']} 秒"
                                   f" · 续跑时限 {effective_limit} 秒")
            if resume:
                lineage["resume"] = resume
            native_id = agent.native_session_id if resume and resume["attempt"] else None
            if previous := agent.result.get("retry_of"):
                lineage["retry_of"] = previous
            tool_store.update_agent(
                agent, status="running", latest_message=initial_activity,
                result={**agent.result, **lineage},
            )
            await self._project_external_agent_activity(
                project.id,
                agent.id,
                provider,
                selection_reason,
                initial_activity,
                step_status="running",
                selected_model=model,
                retry_of=previous,
                task_name=task_name,
                resume_note=resume_note,
            )

            last_activity = initial_activity

            async def on_progress(kind: str, detail: str) -> None:
                nonlocal last_activity
                activity = _external_progress_label(provider, kind, detail)
                if activity is None:
                    return
                if activity == last_activity and kind != "commentary":
                    return
                last_activity = activity
                # The progress card is the live projection. Persisting every
                # transient activity string in a second transaction creates
                # avoidable SQLite writer contention with the outbox while the
                # provider is running. The durable AgentSession is written at
                # start and once at completion.
                await self._project_external_agent_activity(
                    project.id,
                    agent.id,
                    provider,
                    selection_reason,
                    activity,
                    observed_detail=_external_progress_detail(kind, detail),
                    narrative=(
                        " ".join(redact_text(detail).split())[:1_200]
                        if kind == "commentary"
                        else None
                    ),
                    # Tool completion is not a terminal result from the worker.
                    step_status="running",
                )

            patch = None
            patch_base = None
            delivery = {}
            try:
                workspace = Path(project.workspace_path)
                instruction = ""
                options = {"model": model} if model else {}
                if delegated:
                    timing = self._turn_timings.get(project.id)
                    lineage["history_round_id"] = timing.history_round_id if timing else None
                async with AsyncExitStack() as stack:
                    if delegated:
                        from mac_system.agents import verification_shell
                        from mac_system.agents.local_mcp import worker_mcp

                        paths = tuple(arguments["write_paths"])
                        snapshot = delegated.snapshot
                        checkpoint = (resume or {}).get("snapshot")
                        if snapshot:
                            workspace = snapshot.path
                        # Writers already have a private copy. Use the same disposable
                        # output space even when their native shell excludes /tmp.
                        verify = ("shell" in arguments.get("requires", ())
                                  and verification_shell.AVAILABLE
                                  and (bool(paths) or self.runtime.uses_verification_shell(provider)))
                        read_files = ("read_files" in arguments.get("requires", ())
                                      and self.runtime.uses_mcp_reader(provider))
                        if paths or verify or read_files or checkpoint:
                            from mac_system.agents.delegation_workspace import isolated_workspace

                            snapshot = await stack.enter_async_context(
                                isolated_workspace(workspace, list(paths), parent=snapshot, checkpoint=checkpoint)
                            )
                            workspace = snapshot.path
                            if resume and not resume["attempt"]:
                                # Bind the host's original base before granting the worker access.
                                resume = {**resume, "snapshot": snapshot.checkpoint()}
                                tool_store.update_agent(agent, status="running", latest_message=initial_activity,
                                                        result={**agent.result, "resume": resume})

                                def retain_interrupted_copy(exc_type, exc, traceback):
                                    if isinstance(exc, asyncio.CancelledError):
                                        snapshot.keep_for_restart = self._worker_restarting(project.id, resume["round"])

                                stack.push(retain_interrupted_copy)
                        if resume and self.runtime.can_resume_worker(provider):
                            def save_worker_id(session_id):
                                with Session(self.bind) as db:
                                    saved = db.execute(update(AgentSession).where(
                                        AgentSession.id == agent.id, AgentSession.status == "running",
                                        AgentSession.result["spawn_tool_call_id"].as_string() == tool_call_id,
                                        AgentSession.native_session_id == native_id,
                                    ).values(native_session_id=session_id))
                                    if saved.rowcount != 1:
                                        raise RuntimeError("Worker attempt is no longer current")
                                    db.commit()

                            native = WorkerSession(native_id, save_worker_id, agent.id)
                            options["worker_session"] = native

                            def close_worker_session(exc_type, exc, traceback):
                                if (not isinstance(exc, asyncio.CancelledError) or resume["attempt"]
                                        or not native.confirmed or not self._worker_restarting(project.id, resume["round"])):
                                    native.close()

                            stack.push(close_worker_session)
                            if native_id:
                                message = (
                                    "MAC restarted. Resume the same assignment in this session. "
                                    "Check existing work first and finish only what remains. "
                                    "Use the current tools and do not repeat completed actions.\n" + message
                                )
                        child = _DispatchScope(
                            budget=delegated.budget, parent_id=agent.id,
                            parents=(*delegated.parents, arguments["claim_id"]),
                            objectives=(*delegated.objectives, " ".join(message.split())),
                            write_paths=paths, snapshot=snapshot, deadline=deadline, verify_shell=verify,
                            read_files=read_files,
                        )
                        instruction = _DELEGATION_ROUTE + _DELEGATION_VALUE + (
                            "Do the assigned analysis or review yourself. Never forward it even rephrased. "
                            "If blocked, report the missing input or capability to the caller. "
                            "Follow the requested output format. Keep verification evidence concise "
                            "(scope, checks, results, gaps). Avoid repeating patches or logs. "
                            "Use action=start then action=result before finishing. Group ready results with task_names."
                        )
                        if read_files:
                            instruction += " Use MAC read_file to inspect project-relative paths in your private copy."
                        if verify:
                            instruction += (" Use MAC verify_shell for offline checks needing temporary files. "
                                            "Write and check outputs in its private $TMPDIR in the same call. "
                                            "Report the command and result.")
                        if paths:
                            instruction += (" Check the final changes against the acceptance criteria before returning. "
                                            "Fix in-scope issues and rerun affected checks. Flag skipped or blocked "
                                            "checks and why. Prefer MAC write_file for scoped edits. "
                                            "Declared files together and the text diff must each fit in 16 MiB. "
                                            "Edit only these files in your isolated copy, do not commit: "
                                            + json.dumps(paths, ensure_ascii=False))
                        recovery = (_DispatchRecovery(context.thread_id, resume["round"])
                                    if resume and resume["attempt"] else None)
                        tools = self._delegation_tools(project, child, recovery=recovery)
                        options["mcp_endpoint"] = await stack.enter_async_context(
                            worker_mcp(tools, context, timeout_seconds))
                        if paths:
                            options["mcp_endpoint"]["write_file"] = True
                        if verify:
                            options["mcp_endpoint"]["verify_shell"] = True
                        # Setup may have yielded while the user disabled delegation.
                        if access not in self._delegation_catalog(project.id, context, delegated).get(provider, ()):
                            raise ValueError("Assignee or access unavailable. Refresh list_agents.")
                        self._resolve_worker_model(provider, model)
                        if recovery:
                            stack.push_async_callback(recovery.close)
                            recovery.start(context.thread_id, context.turn_id)
                            instruction += recovery.prompt
                    execution = self.runtime.execute(
                        agent_type="external",
                        preferred_provider=provider,
                        task_prompt=message,
                        system_prompt=instruction,
                        workspace=workspace,
                        worktree=workspace,
                        context_files=[],
                        output_schema=None,
                        allowed_tools=capabilities,
                        readonly_dirs=[],
                        timeout_seconds=timeout_seconds,
                        task_id=agent.id,
                        progress_callback=on_progress,
                        **options,
                    )
                    result = await asyncio.wait_for(execution, timeout=deadline - monotonic())
                    observed_at = _now()
                    if delegated and paths and result.success:
                        patch = await snapshot.patch()
                        patch_base = snapshot.base
                        if not patch or snapshot.empty_creations:
                            reason = "empty_only" if snapshot.empty_creations else "no_changes"
                            if any(call.get("write_failed") for call in result.tool_calls):
                                reason = "write_blocked"
                            delivery = {"delivery": reason, "execution_success": True,
                                        "empty_files": snapshot.empty_creations}
                            patch = None
            except asyncio.TimeoutError as exc:
                timeout_limit = effective_limit
                raise RuntimeError("Task deadline exceeded") from exc
            answer = result.raw_result
            if answer is None and result.output_json is not None:
                answer = json.dumps(result.output_json, ensure_ascii=False)
            answer = redact_text(answer or "")
            failure_detail = None
            if delivery:
                failure_detail = {
                    "write_blocked": "写入失败，未交回有效改动",
                    "empty_only": "仅新增空文件，请核对是否符合预期",
                    "no_changes": "未交回文件改动，请核对是否无需修改",
                }[delivery["delivery"]]
            if not result.success:
                if (result.failure or {}).get("message") == "Task timed out":
                    timeout_limit = effective_limit
                    lineage["timeout_limit_seconds"] = timeout_limit
                if result.failure:
                    failure_detail = redact_text(
                        json.dumps(result.failure, ensure_ascii=False)
                    )
                elif delegated:
                    failure_detail = "Worker failed without a structured error"
                elif result.logs:
                    failure_detail = _compact_text(
                        redact_text(result.logs), limit=4_000
                    )
            stored_payload = {
                **lineage,
                **delivery,
                "success": result.success and not delivery,
                "provider": provider,
                "selection_reason": selection_reason,
                "task_name": task_name,
                "timeout_seconds": timeout_seconds,
                "message": answer,
                "error": failure_detail,
                "cost": result.cost_info,
                "tool_calls": ([{"name": item.get("name") or item.get("tool") or item.get("type")}
                                for item in result.tool_calls] if delegated else result.tool_calls),
            }
            status = "completed" if result.success else "failed"
            latest = answer or failure_detail
            if delivery:
                status, latest = "failed", failure_detail
                stored_payload["integration"] = delivery["delivery"]
            patch_reply = {}
            if patch:
                status, latest = "running", "已生成补丁，等待冲突检查"
                stored_payload.update(success=None, execution_success=True, integration="pending",
                                      pending_check=arguments["claim_id"], patch_target={})
                large = len(patch.encode()) > INLINE_PATCH_BYTES
                if resume or large:
                    stored_payload.update(patch=patch, patch_base=patch_base)
                if large and not resume:
                    stored_payload["resume"] = {
                        "round": tool_store.ensure(project.id).active_history_round_id,
                        "thread": context.thread_id, "workspace": str(Path(project.workspace_path).resolve()),
                        "attempt": 0, "requires": arguments.get("requires", []),
                    }
                patch_reply = {"patch_ref": agent.id} if large else {"patch": patch, "patch_base": patch_base}
            # The outbox commits its claim before network I/O. Persist this
            # attempt and its availability before waiting for any progress card.
            with Session(self.bind) as result_session:
                persisted_agent = result_session.get(AgentSession, agent.id)
                if persisted_agent is None:
                    raise RuntimeError(f"external agent session disappeared: {agent.id}")
                if persisted_agent.status != "running" or persisted_agent.result.get("spawn_tool_call_id") != tool_call_id:
                    raise RuntimeError("Worker attempt is no longer current")
                # Commit the exact attempt and its backend observation together.
                if result.success or is_quota_failure(failure_detail or ""):
                    record_backend_status(result_session, provider, channel,
                                          "ok" if result.success else "quota_exhausted",
                                          failure_detail or "", model=name, commit=False,
                                          observed_at=observed_at)
                RootSessionStore(result_session).update_agent(
                    persisted_agent,
                    status=status,
                    latest_message=latest,
                    result=stored_payload,
                )
            completion_activity = (
                f"{display} 已完成外部任务，结果已返回派工方"
                if result.success
                else f"{display} 未完成外部任务，错误已返回派工方"
            )
            estimated_cost = (result.cost_info or {}).get("estimated_cost_usd")
            if isinstance(estimated_cost, (int, float)):
                with Session(self.bind) as cost_session:
                    cost_project = cost_session.get(Project, project.id)
                    if cost_project is not None:
                        cost_project.total_cost_usd = float(
                            cost_project.total_cost_usd or 0
                        ) + float(estimated_cost)
                        cost_project.updated_at = _now()
                        cost_session.add(cost_project)
                        cost_session.commit()
            await self._project_external_agent_activity(
                project.id,
                agent.id,
                provider,
                selection_reason,
                latest if patch or delivery else completion_activity,
                observed_detail=(
                    f"工具调用：{len(result.tool_calls)} 次"
                    if result.tool_calls
                    else "未调用工具"
                ),
                narrative=None if delegated or timeout_limit is not None else (latest or "")[:1_200] or None,
                step_status="undelivered" if delivery else status,
                public_update=(f"{_progress_text(task_name, 40)} · {failure_detail}"
                               .translate(str.maketrans("<>[]", "＜＞［］")) if delivery else None),
                timeout_limit=timeout_limit,
                resume_note=resume_note,
                task_name=task_name,
                retry_of=previous,
                usage=result.cost_info,
                usage_final=True,
            )
            await self._flush_progress_snapshots(project.id)
            return {
                **delivery,
                **({"model": model} if model else {}),
                "success": result.success and not delivery,
                "provider": provider,
                "selection_reason": selection_reason,
                "task_name": task_name,
                "timeout_seconds": timeout_seconds,
                "message": _compact_text(answer, limit=8_000) or "",
                "message_truncated": len(answer) > 8_000,
                **patch_reply,
                "error": failure_detail,
                "cost": result.cost_info,
                "tool_activity": _external_tool_summary(result.tool_calls),
            }

        try:
            return await tool_store.execute_tool_once(
                project.id, context, arguments, execute
            )
        except (Exception, asyncio.CancelledError) as exc:
            # A cancellation can also arrive while projecting progress. Only
            # close our own unfinished row. Patch checks own pending results.
            if owned_id:
                with Session(self.bind) as session:
                    row = session.get(AgentSession, owned_id)
                    if row and row.status == "running" and not row.result.get("pending_check"):
                        cancelled = isinstance(exc, asyncio.CancelledError)
                        reason = "已取消" if cancelled else (redact_text(str(exc))[:4000] or "执行失败")
                        if timeout_limit is not None and not cancelled:
                            row.result = {**row.result, "timeout_limit_seconds": timeout_limit}
                        self._finish_interrupted_agent(session, row, cancelled, reason)
                        notice = _progress_text(row.task_name, 32) + (" · 已取消" if cancelled else " · 执行失败")
                        await self._project_external_agent_activity(
                            project.id, row.id, row.provider, row.result["selection_reason"], notice,
                            step_status="interrupted" if cancelled else "failed", public_update=notice,
                            resume_note=resume_note,
                            task_name=row.task_name, timeout_limit=None if cancelled else timeout_limit,
                        )
            raise
        finally:
            tool_session.close()

    async def _run_external_agents(
        self,
        project: Project,
        arguments: dict[str, Any],
        context: ToolContext,
        *, delegated: _DispatchScope | None = None,
    ) -> dict[str, Any]:
        """Execute one native batch request as concurrent provider calls."""

        agents = arguments.get("agents")
        if delegated and (not isinstance(agents, list) or not agents):
            raise ValueError("delegate_tasks requires at least one task")
        if not delegated and (not isinstance(agents, list) or not 2 <= len(agents) <= 4):
            raise ValueError("run_external_agents requires two to four agent tasks")
        task_names = [
            str(agent.get("task_name") or "")
            for agent in agents
            if isinstance(agent, dict)
        ]
        if len(task_names) != len(agents) or len(set(task_names)) != len(task_names):
            raise ValueError("Each parallel external agent needs a unique task_name")
        if not delegated:
            for item in agents:
                self._resolve_worker_model(item["provider"], item.get("model"))

        # Keep the committed call ID available without holding a connection
        # while the batch awaits its workers.
        batch_session = Session(self.bind, expire_on_commit=False)
        batch_store = RootSessionStore(batch_session)

        async def execute(_tool_call_id: str) -> dict[str, Any]:
            calls = []
            for index, agent_arguments in enumerate(agents):
                child_context = ToolContext(
                    thread_id=context.thread_id,
                    turn_id=context.turn_id,
                    call_id=f"{context.call_id}:{index}",
                    tool_name="run_external_agent",
                )
                calls.append(
                    self._run_external_agent(
                        project, dict(agent_arguments), child_context, delegated=delegated
                    )
                )
            raw_results = await asyncio.gather(*calls, return_exceptions=True)
            results: list[dict[str, Any]] = []
            for agent_arguments, raw_result in zip(agents, raw_results):
                if isinstance(raw_result, asyncio.CancelledError):
                    raise raw_result
                if isinstance(raw_result, Exception):
                    results.append(
                        {
                            "success": False,
                            "provider": str(agent_arguments.get("provider") or ""),
                            **({"model": agent_arguments["model"]} if agent_arguments.get("model") else {}),
                            "task_name": str(agent_arguments.get("task_name") or ""),
                            "error": _compact_text(
                                redact_text(str(raw_result)), limit=4_000
                            ),
                        }
                    )
                else:
                    results.append(raw_result)
            return {
                "success": all(result.get("success") is True for result in results),
                "parallel": len(results) > 1,
                "results": results,
            }

        try:
            return await batch_store.execute_tool_once(
                project.id, context, arguments, execute
            )
        finally:
            batch_session.close()

    @staticmethod
    async def _stop_progress_heartbeat(
        task: asyncio.Task[None] | None,
    ) -> None:
        if task is None:
            return
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            task.result()

    async def _progress_heartbeat(self, project_id: str) -> None:
        """Refresh elapsed/staleness fields without inventing Agent activity."""

        while True:
            # A progress card is a status indicator, not a transport
            # keepalive.  Refreshing it every 15 seconds made a half-open
            # Feishu connection accumulate requests until httpx exhausted its
            # pool.  Native activity still projects immediately.
            await asyncio.sleep(_PROGRESS_HEARTBEAT_SECONDS)
            self._queue_progress_snapshot(
                project_id,
                event_identity=generate_id("root-heartbeat"),
            )

    def _update_progress(
        self,
        project_id: str,
        *,
        label: str | None = None,
        color: str | None = None,
        detail: str | None = None,
        narrative: str | None = None,
        child_summary: str | None = None,
        observed_event: bool = True,
    ) -> None:
        state = self._progress.get(project_id)
        if state is None:
            current = monotonic()
            timing = self._turn_timings.get(project_id)
            provider = timing.provider if timing and timing.provider else self.store.default_provider
            name = self.lead_runtime_registry.display_name(provider)
            state = _ProgressState(
                root_provider_name=name,
                executor=f"{name} Root",
                started_monotonic=current,
                last_event_monotonic=current,
                last_event_at=datetime.now().astimezone(),
                label=label or "主助手正在处理本轮消息",
            )
            self._progress[project_id] = state
        if label is not None:
            state.label = label
        if color is not None:
            state.color = color
        if detail is not None:
            state.detail = detail
        if narrative is not None:
            state.narrative = narrative
        if child_summary is not None:
            state.child_summary = child_summary
        if observed_event:
            state.last_event_monotonic = monotonic()
            state.last_event_at = datetime.now().astimezone()

    async def _publish_progress_snapshot(
        self,
        project_id: str,
        *,
        event_identity: str,
    ) -> None:
        state = self._progress.get(project_id)
        if (
            state is None
            or state.projection_suspended
            or self.feishu_bridge is None
        ):
            return
        if monotonic() < state.next_delivery_attempt_monotonic:
            return
        try:
            with Session(self.bind) as projection_session:
                service = ProjectService(projection_session)
                project = service.require_project(project_id)
                if not project.feishu_chat_id:
                    return
                projection_key = _progress_projection_key(project.id, state)
                projection = service.get_card_projection(projection_key)
                await deliver_card(
                    service,
                    self.feishu_bridge,
                    dedupe_key=f"{projection_key}:{event_identity}",
                    recipient_id=project.feishu_chat_id,
                    recipient_type="chat_id",
                    intent_type="progress",
                    card=_render_progress_card(
                        f"[{self._project_display_name(project)}] 项目进展",
                        state,
                    ),
                    project_id=project.id,
                    update_message_id=(
                        projection.provider_message_id
                        if projection is not None
                        and projection.lifecycle_status == "running"
                        else None
                    ),
                    projection_key=projection_key,
                    subject_type="root_agent",
                    subject_id=project.id,
                    lifecycle_status="running",
                    resulting_state=project.execution_status,
                )
                timing = self._turn_timings.get(project_id)
                if timing is not None:
                    timing.mark_once("first_progress_card")
        except Exception:
            state.delivery_failures += 1
            backoff_index = min(
                state.delivery_failures - 1,
                len(_PROGRESS_DELIVERY_BACKOFF_SECONDS) - 1,
            )
            state.next_delivery_attempt_monotonic = (
                monotonic() + _PROGRESS_DELIVERY_BACKOFF_SECONDS[backoff_index]
            )
            logger.warning("Failed to project Root Agent progress", exc_info=True)
        else:
            state.delivery_failures = 0
            state.next_delivery_attempt_monotonic = 0.0

    def _persist_turn_timing(
        self,
        project_id: str,
        status: str,
        turn_id: str | None,
    ) -> None:
        """Persist one compact timing profile without affecting the turn."""

        timing = self._turn_timings.get(project_id)
        if timing is None:
            return
        try:
            with Session(self.bind) as profile_session:
                row = EventLog(
                    project_id=project_id,
                    level="INFO",
                    message="Root turn performance",
                    meta=timing.profile(status=status, turn_id=turn_id),
                )
                profile_session.add(row)
                if timing.history_round_id and timing.provider:
                    profile_session.merge(AgentTurnRecord(
                        project_id=project_id, thread_id="", turn_id=timing.history_round_id,
                        provider=timing.provider, status=status,
                        tokens=canonical_usage(timing.turn_token_usage()).get("totalTokens"),
                    ))
                profile_session.commit()
                prune_redundant_native_event_snapshots(
                    profile_session, project_id=project_id
                )
            self._maybe_warn_context_size(project_id, timing)
        except Exception:
            logger.warning(
                "Failed to persist Root turn timing for %s",
                project_id,
                exc_info=True,
            )

    def _maybe_warn_context_size(self, project_id: str, timing: Any) -> None:
        """Nudge once per day when the thread context grows past the threshold.

        Large contexts make every later turn slower; the hint points at the
        built-in `/new` escape hatch without changing execution behavior.
        """

        try:
            tokens = timing.context_input_tokens
            threshold = self.settings.context_size_warning_tokens
            if not isinstance(tokens, int) or threshold <= 0 or tokens < threshold:
                return
            project = self.service.get_project(project_id)
            if project is None or not project.feishu_chat_id:
                return
            day = datetime.now().strftime("%Y-%m-%d")
            key = f"context-hint-{project_id}-{day}"
            self.service.enqueue_notification(
                dedupe_key=key,
                project_id=project_id,
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="progress",
                payload={
                    "card": build_content_card(
                        "提示：当前会话上下文已偏大",
                        f"本对话约 **{tokens // 1000}K** tokens，继续累积每轮会明显变慢。"
                        "简单任务建议发 `/new` 开新会话（项目目录不变；"
                        "需要延续的先让我把交接要点写进 README）。",
                        color="orange",
                    ),
                    "projection_key": key,
                    "subject_type": "context_hint",
                    "subject_id": key,
                    "lifecycle_status": "published",
                },
            )
            self.service.session.commit()
        except Exception:
            logger.warning(
                "Failed to enqueue context size hint for %s", project_id, exc_info=True
            )

    def _latest_token_totals(
        self,
        project_id: str,
        thread_id: str | None,
    ) -> dict[str, int] | None:
        """Read one native thread's latest cumulative counter."""

        for row in self.service.get_project_events(project_id, limit=500):
            meta = row.meta if isinstance(row.meta, dict) else {}
            if meta.get("kind") != EventKind.USAGE:
                continue
            if thread_id is not None and meta.get("thread_id") != thread_id:
                continue
            payload = meta.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            usage = payload.get("tokenUsage")
            usage = usage if isinstance(usage, dict) else {}
            total = usage.get("total")
            if not isinstance(total, dict):
                continue
            return {
                key: int(value)
                for key, value in total.items()
                if isinstance(value, int)
            }
        return None

    def _queue_progress_snapshot(
        self,
        project_id: str,
        *,
        event_identity: str,
    ) -> None:
        """Coalesce UI updates without blocking Codex's native event stream."""

        state = self._progress.get(project_id)
        if state is not None and (state.projection_suspended or state.restarting):
            self._pending_progress_delivery.pop(project_id, None)
            return

        self._pending_progress_delivery[project_id] = event_identity
        task = self._progress_delivery_tasks.get(project_id)
        if task is not None and not task.done():
            return

        async def deliver_latest() -> None:
            try:
                while True:
                    # Do not spend another throttle interval merely to learn
                    # that no newer snapshot exists.  This was adding a fixed
                    # 1.5 seconds after every completed turn.
                    if project_id not in self._pending_progress_delivery:
                        return
                    wait_for = max(
                        self._progress_last_delivery.get(project_id, 0.0)
                        + self._progress_min_delivery_interval,
                        state.resume_progress_at if state else 0.0,
                    ) - monotonic()
                    if wait_for > 0:
                        flush_event = self._progress_flush_events.setdefault(
                            project_id, asyncio.Event()
                        )
                        try:
                            await asyncio.wait_for(
                                flush_event.wait(), timeout=wait_for
                            )
                        except asyncio.TimeoutError:
                            pass
                        flush_event.clear()
                    identity = self._pending_progress_delivery.pop(project_id, None)
                    if identity is None:
                        return
                    await self._publish_progress_snapshot(
                        project_id,
                        event_identity=identity,
                    )
                    self._progress_last_delivery[project_id] = monotonic()
            finally:
                self._progress_delivery_tasks.pop(project_id, None)
                self._progress_flush_events.pop(project_id, None)

        self._progress_delivery_tasks[project_id] = asyncio.create_task(
            deliver_latest(),
            name=f"mac-progress-delivery-{project_id}",
        )

    async def _suspend_progress_for_interaction(self, project_id: str) -> bool:
        """Freeze the current progress card before appending an interaction.

        Feishu can update a card in place but cannot move it in the message
        timeline.  Once a question or approval is appended below a progress
        card, that earlier card must become a historical snapshot; otherwise a
        later tool event would appear visually above the decision that enabled
        it.
        """

        state = self._progress.get(project_id)
        if state is None or state.projection_suspended:
            return False
        state.projection_suspended = True
        try:
            self._pending_progress_delivery.pop(project_id, None)
            delivery_task = self._progress_delivery_tasks.get(project_id)
            if delivery_task is not None:
                flush = self._progress_flush_events.get(project_id)
                if flush:
                    flush.set()
                await asyncio.shield(delivery_task)
            state.suspended_started_monotonic = monotonic()
            projection_key = _progress_projection_key(project_id, state)
            projection = self.service.get_card_projection(projection_key)
            if projection is not None:
                self.service.upsert_card_projection(
                    projection_key=projection.projection_key,
                    subject_type=projection.subject_type,
                    subject_id=projection.subject_id,
                    card_kind=projection.card_kind,
                    provider_message_id=projection.provider_message_id,
                    project_id=projection.project_id,
                    conversation_id=projection.conversation_id,
                    lifecycle_status="archived_for_interaction",
                    selected_action=projection.selected_action,
                    resolved_by=projection.resolved_by,
                    resulting_state="waiting_user",
                )
        except (Exception, asyncio.CancelledError):
            if self._progress.get(project_id) is state:
                self._resume_progress_after_interaction(project_id)
            raise
        return True

    async def _rotate_progress_for_timeline_event(self, project_id: str) -> bool:
        """Archive the current card so later activity must append a new one."""

        state = self._progress.get(project_id)
        if state is None or state.projection_suspended:
            return False
        previous_projection_key = _progress_projection_key(project_id, state)
        # Change the key before cancelling queued work.  Any delivery that has
        # not yet selected its target will therefore resolve to the new
        # segment; the cancellation prevents an already-throttled snapshot
        # from patching the older card after the human message.
        state.projection_segment += 1
        await self._cancel_progress_snapshots(project_id)
        self._progress_last_delivery.pop(project_id, None)
        projection = self.service.get_card_projection(previous_projection_key)
        if projection is not None:
            self.service.upsert_card_projection(
                projection_key=projection.projection_key,
                subject_type=projection.subject_type,
                subject_id=projection.subject_id,
                card_kind=projection.card_kind,
                provider_message_id=projection.provider_message_id,
                project_id=projection.project_id,
                conversation_id=projection.conversation_id,
                lifecycle_status="archived_for_timeline_event",
                selected_action=projection.selected_action,
                resolved_by=projection.resolved_by,
                resulting_state=projection.resulting_state,
            )
        return True

    def _resume_progress_after_interaction(self, project_id: str) -> None:
        """Start a fresh card segment below the resolved interaction."""

        state = self._progress.get(project_id)
        if state is None or not state.projection_suspended:
            return
        if state.suspended_started_monotonic is not None:
            state.suspended_seconds += max(
                0.0, monotonic() - state.suspended_started_monotonic
            )
            state.suspended_started_monotonic = None
        state.projection_segment += 1
        state.projection_suspended = False
        # A new timeline segment should not inherit the previous card's
        # delivery throttle; the next real Codex event may be immediate.
        self._progress_last_delivery.pop(project_id, None)

    def _pause_progress_for_restart(self, project_id: str) -> None:
        state = self._progress.get(project_id)
        if state is not None:
            state.restarting = True
            self._pending_progress_delivery.pop(project_id, None)
            if wake := self._progress_flush_events.get(project_id):
                wake.set()

    async def _flush_progress_snapshots(self, project_id: str) -> None:
        """Wait until the latest queued UI state is durably projected."""

        while True:
            task = self._progress_delivery_tasks.get(project_id)
            if task is None:
                if project_id not in self._pending_progress_delivery:
                    return
                self._queue_progress_snapshot(
                    project_id,
                    event_identity=self._pending_progress_delivery[project_id],
                )
                task = self._progress_delivery_tasks.get(project_id)
            if task is not None:
                flush_event = self._progress_flush_events.setdefault(
                    project_id, asyncio.Event()
                )
                flush_event.set()
                await task

    async def _cancel_progress_snapshots(self, project_id: str) -> None:
        """Drop stale non-terminal UI work when the owning turn is cancelled."""

        self._pending_progress_delivery.pop(project_id, None)
        flush_event = self._progress_flush_events.pop(project_id, None)
        if flush_event is not None:
            flush_event.set()
        task = self._progress_delivery_tasks.pop(project_id, None)
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _project_external_agent_activity(
        self,
        project_id: str,
        agent_id: str,
        provider: str,
        selection_reason: str,
        activity: str,
        observed_detail: str | None = None,
        narrative: str | None = None,
        step_status: str = "running",
        usage: dict[str, Any] | None = None,
        usage_final: bool = False,
        public_update: str | None = None,
        task_name: str = "",
        retry_of: str | None = None,
        timeout_limit: int | None = None,
        resume_note: str | None = None,
        selected_model: str | None = None,
    ) -> None:
        """Update the shared progress card from actual external CLI events."""
        def task_label(name: str) -> str:
            return _progress_text(name, 40).translate(str.maketrans("<>[]", "＜＞［］"))

        if timeout_limit is not None:
            public_update = task_label(task_name)
            if not resume_note:
                public_update += f" · 时限 {timeout_limit} 秒"
            activity = f"任务超时 · {public_update}" + (f" · {resume_note}" if resume_note else "")
        elif resume_note and not public_update:
            public_update = task_label(task_name)
        elif retry_of and step_status == "running":
            activity = f"正在重试 {task_label(retry_of)}"
        elif retry_of and task_name and step_status in {"completed", "failed"}:
            public_update = task_label(task_name)
        if narrative is not None:
            narrative = " ".join(redact_text(narrative).split())[:1_200]
        self._update_progress(
            project_id,
            label=activity,
            color="purple",
            detail=observed_detail or "",
            narrative=narrative,
        )
        state = self._progress.get(project_id)
        if state is not None:
            display = worker_display(provider)
            profile = self.runtime.provider_profiles().get(provider, {})
            execution_key = f"external:{agent_id}"
            existing = state.agent_executions.get(execution_key)
            model = selected_model or (existing and existing.model) or worker_model(provider, profile, self.settings)
            is_new_execution = existing is None
            running_before = any(
                execution.status == "running"
                for execution in state.agent_executions.values()
            )
            execution = _upsert_agent_execution(
                state,
                execution_key,
                display=display,
                kind="external",
                status=step_status,
                model=model,
                activity=narrative or activity,
                detail=observed_detail,
                selection_reason=selection_reason,
            )
            if public_update is not None:
                execution.public_update = public_update
            if resume_note:
                execution.resume_note = resume_note
            if retry_of is not None:
                execution.retry_of = task_label(retry_of)
            execution.timed_out = timeout_limit is not None
            if agent_id not in state.external_usage:
                state.external_usage[agent_id] = (display, None)
            if usage_final:
                state.external_usage[agent_id] = (
                    display,
                    canonical_usage(usage) or None,
                )
            if is_new_execution:
                _start_progress_big_step(
                    state,
                    f"交给 {display} 独立处理",
                    executor=display,
                    model=model,
                    selection_reason=selection_reason,
                    agent_id=execution_key,
                    complete_previous=not running_before,
                )
            state.external_agent_id = agent_id
            state.executor = display
            state.model = model
            state.selection_reason = selection_reason
            small_step_label = narrative or activity
            _record_progress_small_step(
                state,
                key=f"external:{agent_id}:{activity}:{small_step_label}",
                label=small_step_label,
                status=step_status,
                detail=observed_detail,
                agent_id=execution_key,
            )
            if step_status in {"completed", "failed", "interrupted", "conflict", "unconfirmed", "applied_changed", "undelivered"}:
                _complete_progress_big_step(
                    state,
                    "failed" if step_status in {"conflict", "unconfirmed", "applied_changed", "undelivered"} else step_status,
                    agent_id=execution_key,
                )
        self._queue_progress_snapshot(
            project_id,
            event_identity=f"external:{agent_id}:{activity}",
        )

    async def _on_event(self, project_id: str, event: AgentEvent) -> None:
        # Codex owns token streaming. Persist stable event boundaries only;
        # high-frequency output/diff events remain inside the native turn.
        if event.kind == "account/rateLimits/updated":
            return
        durable = _durable_native_event(event)
        if durable is None:
            return
        timing = self._turn_timings.get(project_id)
        state = self._progress.get(project_id)
        is_root_event = bool(
            timing is not None
            and timing.root_thread_id
            and durable.thread_id == timing.root_thread_id
        )
        if timing is not None and is_root_event:
            if durable.kind == EventKind.TURN_STARTED:
                timing.mark_once("turn_started")
            elif durable.kind in {EventKind.ACTIVITY_STARTED, EventKind.ACTIVITY_FINISHED}:
                timing.mark_once("first_item")
                item = durable.payload.get("item")
                if (
                    durable.kind == EventKind.ACTIVITY_FINISHED
                    and isinstance(item, dict)
                    and item.get("type") == "contextCompaction"
                ):
                    timing.context_compacted = True
                if isinstance(item, dict) and str(item.get("type") or "") in {
                    "commandExecution",
                    "fileChange",
                    "dynamicToolCall",
                    "mcpToolCall",
                    "nativeToolCall",
                    "webSearch",
                    "collabAgentToolCall",
                    "subAgentActivity",
                    "imageView",
                    "imageGeneration",
                }:
                    timing.mark_once("first_tool")
            elif durable.kind == EventKind.TURN_FINISHED:
                timing.mark_once("turn_completed")
                turn = durable.payload.get("turn")
                if isinstance(turn, dict):
                    duration = turn.get("durationMs")
                    if isinstance(duration, int):
                        timing.protocol_duration_ms = max(0, duration)
            elif durable.kind == EventKind.USAGE:
                usage = durable.payload.get("tokenUsage")
                usage = usage if isinstance(usage, dict) else {}
                total = usage.get("total")
                if isinstance(total, dict):
                    timing.token_latest = {
                        key: int(value)
                        for key, value in total.items()
                        if isinstance(value, int)
                    }
                last = usage.get("last")
                last = last if isinstance(last, dict) else {}
                context_input = last.get("inputTokens")
                if isinstance(context_input, int):
                    timing.context_input_tokens = context_input
        if state is not None and timing is not None and timing.root_thread_id and not is_root_event:
            child_thread_id = str(durable.thread_id or "").strip()
            if child_thread_id and durable.kind == EventKind.USAGE:
                if child_thread_id not in state.native_child_baselines:
                    state.native_child_baselines[child_thread_id] = (
                        self._latest_token_totals(project_id, child_thread_id) or {}
                    )
                usage = durable.payload.get("tokenUsage")
                usage = usage if isinstance(usage, dict) else {}
                total = usage.get("total")
                if isinstance(total, dict):
                    state.native_child_latest[child_thread_id] = {
                        key: int(value)
                        for key, value in total.items()
                        if isinstance(value, int)
                    }
                    _upsert_native_child(state, child_thread_id)
        if (
            state is not None
            and timing is not None
            and timing.root_thread_id
            and durable.kind in {EventKind.ACTIVITY_STARTED, EventKind.ACTIVITY_FINISHED}
        ):
            item = durable.payload.get("item")
            if isinstance(item, dict):
                item_type = str(item.get("type") or "")
                model = str(item.get("model") or "").strip() or None
                child_statuses: dict[str, str | None] = {}
                if item_type == "collabAgentToolCall":
                    receivers = item.get("receiverThreadIds")
                    if isinstance(receivers, list):
                        child_statuses.update((str(value), None) for value in receivers if value)
                    states = item.get("agentsStates")
                    if isinstance(states, dict):
                        child_statuses.update(
                            (str(child_id), str(value["status"]))
                            for child_id, value in states.items()
                            if isinstance(value, dict) and value.get("status")
                        )
                elif item_type == "subAgentActivity" and durable.kind == EventKind.ACTIVITY_FINISHED:
                    child_id = str(item.get("agentThreadId") or "").strip()
                    kind = item.get("kind")
                    if child_id and kind in {"started", "completed", "interrupted"}:
                        child_statuses[child_id] = kind
                for child_id, status in child_statuses.items():
                    if child_id in {timing.root_thread_id, durable.thread_id}:
                        continue
                    existing = state.agent_executions.get(f"native:{child_id}")
                    # Parent snapshots lack child turn correlation. Once a child
                    # lifecycle is visible, only that lifecycle changes its status.
                    if existing and (existing.native_turn_id or existing.status != "running"):
                        status = None
                    if status == "shutdown":
                        status = "interrupted"
                    _upsert_native_child(state, child_id, model=model, status=status)
        # Native event projection is observability, not part of Codex's
        # execution transaction. A locked/broken projection database must not
        # abort the provider turn or poison its owning Session.
        try:
            with Session(self.bind) as event_session:
                event_store = RootSessionStore(event_session)
                event_store.append_event(project_id, durable)
                native = event_store.ensure(project_id)
                if (
                    durable.turn_id
                    and durable.thread_id == native.native_thread_id
                    and durable.kind == EventKind.TURN_STARTED
                ):
                    # Only the native lifecycle start may open a turn. Tool,
                    # token and process notifications can arrive after
                    # turn/completed (notably while background terminals are
                    # being cleaned) and must never resurrect an idle project.
                    event_store.set_turn(
                        project_id, turn_id=durable.turn_id, status="running"
                    )
                    if timing and timing.dispatch_recovery and timing.history_round_id == native.active_history_round_id:
                        timing.dispatch_recovery.start(durable.thread_id, durable.turn_id)
                if (
                    durable.kind == EventKind.ACTIVITY_FINISHED
                    and durable.thread_id
                    and native.provider == ASYNC_CARD_PROVIDER
                    and durable.thread_id == native.native_thread_id
                ):
                    await self._publish_async_question(
                        ProjectService(event_session), project_id, durable
                    )
                if (state and timing and timing.root_thread_id
                        and timing.provider in (None, native.provider)
                        and self.lead_runtime_registry.capabilities(native.provider).native_children):
                    timing.receipts.record(
                        event_session, project_id, timing.root_thread_id, event,
                        state.native_child_baselines, provider=native.provider,
                    )
        except Exception:
            logger.warning(
                "Dropped native Agent event projection for %s (%s)",
                project_id,
                durable.kind,
                exc_info=True,
            )
        self._update_progress(project_id)
        await self._project_native_activity(project_id, durable)

    async def _publish_async_question(
        self, service: ProjectService, project_id: str, event: AgentEvent
    ) -> None:
        item = event.payload.get("item")
        if (
            self.feishu_bridge is None
            or not isinstance(item, dict)
            or item.get("delivery") != "async"
            or not item.get("id")
            or not item.get("questions")
        ):
            return
        project = service.require_project(project_id)
        if not project.feishu_chat_id or project.status == "cancelled":
            return
        request_key = f"async:{event.thread_id}:{item['id']}"
        if service.get_question_interaction_by_request_item_id(project_id, request_key):
            return
        questions = [
            {
                "question_id": str(index),
                "question": question["title"],
                "sensitivity": "secret" if question.get("isSecret") else "internal",
                "options": [
                    {"key": option, "label": option} for option in question["options"]
                ],
                "allow_free_text": True,
            }
            for index, question in enumerate(item["questions"], start=1)
        ]
        await self._rotate_progress_for_timeline_event(project_id)
        service.session.expire_all()
        if (
            project.status == "cancelled"
            or not project.feishu_chat_id
            or not RootSessionStore(service.session).matches_async_card_thread(project_id, event.thread_id)
            or service.get_question_interaction_by_request_item_id(project_id, request_key)
        ):
            return
        interaction = await service.create_question_interaction(
            project_id,
            None,
            1,
            "ACTIVE",
            "root_agent",
            ASYNC_USER_INPUT_STAGE,
            event.thread_id,
            questions,
            executor_label=self._card_executor(project),
            request_item_id=request_key,
            commit=False,
        )
        interaction_id = interaction.id
        message_id = await deliver_card(
            service,
            self.feishu_bridge,
            dedupe_key=f"root-async-question:{project_id}:{request_key}",
            recipient_id=project.feishu_chat_id,
            recipient_type="chat_id",
            intent_type="question",
            card=build_question_batch_card(
                interaction_id,
                interaction_id,
                questions,
                self.lead_runtime_registry.display_name(ASYNC_CARD_PROVIDER),
                ASYNC_USER_INPUT_STAGE,
                executor_label=interaction.executor_label,
                project_name=self._project_display_name(project),
                chat_id=project.feishu_chat_id,
                chat_type=project.feishu_chat_type,
            ),
            project_id=project_id,
            projection_key=f"question:{interaction_id}",
            subject_type="question_interaction",
            subject_id=interaction_id,
        )
        if message_id:
            if (service.is_project_owner_enabled(project_id)
                    and all(q["options"] for q in questions)
                    and not any(q.get("isSecret") for q in item["questions"])):
                account_id, chat_id = project.bot_account_id, project.feishu_chat_id
                _schedule_owner_job(
                    interaction_id,
                    lambda: self._review_async_question(
                        project_id, interaction_id, account_id, chat_id, event.turn_id,
                    ),
                )
            elif self.settings.wechat_choice_binding and not any(
                q.get("isSecret") for q in item["questions"]
            ):
                queue_wechat_reminder(
                    service, event_key=f"interaction:{interaction_id}",
                    project_id=project_id, interaction_id=interaction_id,
                )

    async def _review_async_question(
        self, project_id: str, interaction_id: str, account_id: str, chat_id: str,
        turn_id: str | None,
    ) -> None:
        # The event session is short lived. Use the owning account's loop and
        # a separate session and bridge, as for post-report Owner reviews.
        from mac_system.feishu.accounts import create_feishu_bridge

        async with _project_work(project_id):
            bridge = create_feishu_bridge(self.settings, account_id)
            if bridge is None:
                return
            try:
                with Session(self.bind) as session:
                    engine = RootAgentEngine(
                        session, self.runtime, self.settings,
                        bot_account_id=account_id, feishu_bridge=bridge,
                    )
                    await engine._answer_async_question(project_id, interaction_id, chat_id, turn_id)
            finally:
                await bridge.close()

    async def _answer_async_question(
        self, project_id: str, interaction_id: str, chat_id: str, turn_id: str | None,
    ) -> None:
        project = self.service.require_project(project_id)
        interaction = self.service.get_question_interaction(interaction_id)
        if (not interaction or interaction.project_id != project_id
                or interaction.stage != ASYNC_USER_INPUT_STAGE or not interaction.request_item_id):
            return
        thread_id = interaction.batch_key
        item_id = interaction.request_item_id
        root = self.store.ensure(project_id)
        round_id = root.active_history_round_id
        history = self.session.get(ProjectHistoryRound, round_id) if round_id else None
        instructions = list(history.user_instructions or []) if history else []

        def still_current(*, answered: bool = False) -> bool:
            self.session.expire_all()
            return (
                interaction.status == ("answered" if answered else "pending")
                and (not answered or interaction.resolution_source == "project_owner")
                and not interaction.selected_options
                and project.status == "active" and project.feishu_chat_id == chat_id
                and project.bot_account_id == self.service.bot_account_id
                and not (project.context or {}).get("runtime_reset_required")
                and self.service.is_project_owner_enabled(project_id)
                and self.store.matches_async_card_thread(project_id, thread_id)
                and (not root.active_turn_id or root.active_turn_id == turn_id)
                and root.active_history_round_id in (round_id, None)
                and (not history or history.user_instructions == instructions)
            )

        if not still_current():
            return
        questions = [q.model_dump() for q in self.service.get_questions_for_interaction(interaction_id)]
        if not questions or any(q["sensitivity"] == "secret" or not q["options"] for q in questions):
            return
        result = await self._project_owner_decide(project, questions)
        if not still_current():
            return
        if result.outcome != "decide":
            if self.settings.wechat_choice_binding:
                queue_wechat_reminder(
                    self.service, event_key=f"interaction:{interaction_id}",
                    project_id=project_id, interaction_id=interaction_id,
                )
            return
        await self.rotate_progress_for_timeline_event(project_id)
        if not still_current():
            return
        response = await self._apply_project_owner_decision(
            project, item_id, questions, result, interaction,
        )
        if response is None:
            return
        # Async cards have no outstanding server request. Return the answer
        # to the same native thread, never as a new instruction from a human.
        lines = [f"{q['question']}\n答复：{result.answers[q['question_id']]}" for q in questions]
        text = "[AI Project Owner 代答，仅在已有授权内继续]\n" + "\n\n".join(lines)
        decision = self.service.get_project_decision_by_request_item_id(project_id, item_id)
        if not decision:
            return

        def superseded() -> bool:
            if still_current(answered=True) and decision.status == "applied":
                return False
            if decision.status == "applied":
                self.service.update_project_decision(
                    decision.id, status="superseded", execution_status="superseded",
                )
            return True

        # Recall, receipt delivery and a rejected steer all yield to human input.
        if superseded() or await self.steer(
            project_id, text, origin="project_owner", expected_thread_id=thread_id,
        ):
            return
        if superseded():
            return
        schedule_root_turn(
            self.bind, self.runtime, self.settings, project_id, text,
            request_origin="project_owner", parent_decision_id=decision.id,
            expected_thread_id=thread_id,
        )

    async def _project_native_activity(self, project_id: str, event: AgentEvent) -> None:
        state = self._progress.get(project_id)
        timing = self._turn_timings.get(project_id)
        if (
            state is not None
            and timing is not None
            and timing.root_thread_id
            and event.thread_id
            and event.thread_id != timing.root_thread_id
        ):
            self._project_native_child_activity(project_id, state, event.thread_id, event)
            return

        provider = state.root_provider_name if state else "Agent"
        item = event.payload.get("item")
        if event.kind in {EventKind.ACTIVITY_STARTED, EventKind.ACTIVITY_FINISHED} and isinstance(item, dict):
            activity = _native_activity_card(event.kind, item, provider)
            event_identity = str(item.get("id") or "item")
        else:
            activity = _native_status_card(event.kind, event.payload, provider)
            error = event.payload.get("error")
            message = error.get("message") if isinstance(error, dict) else "status"
            event_identity = f"{event.turn_id or 'turn'}:{message}"
            if event.kind == EventKind.RETRY:
                event_identity += (
                    f":{event.payload.get('phase')}:{event.payload.get('attempt')}"
                )
        if activity is None:
            return
        label, color, _lifecycle = activity
        child_summary = _native_child_summary(item) if isinstance(item, dict) else None
        detail = _native_activity_detail(item) if isinstance(item, dict) else ""
        narrative = None
        item_type = str(item.get("type") or "") if isinstance(item, dict) else ""
        if isinstance(item, dict) and str(item.get("type") or "") == "agentMessage":
            phase = str(item.get("phase") or "")
            text = " ".join(redact_text(str(item.get("text") or "")).split())
            if event.kind == EventKind.ACTIVITY_FINISHED and text and phase == "commentary":
                # Commentary is Codex's public, user-facing progress text. Keep
                # the latest one visible while later tool events update the
                # current activity; do not expose private reasoning content.
                narrative = text[:1_200]
                label = f"{provider} 已汇报阶段进展，正在继续处理"
        self._update_progress(
            project_id,
            label=label,
            color=color,
            detail=detail,
            narrative=narrative,
            child_summary=child_summary,
            observed_event=False,
        )
        state = self._progress.get(project_id)
        if state is not None:
            if event.kind == EventKind.RETRY:
                state.continuation_retry = dict(event.payload)
                state.continuation_retry_due_monotonic = None
                retry_at = event.payload.get("retryAt")
                if event.payload.get("phase") == "waiting" and isinstance(retry_at, str):
                    deadline = datetime.fromisoformat(retry_at)
                    state.continuation_retry_due_monotonic = monotonic() + max(
                        0, (deadline - datetime.now().astimezone()).total_seconds()
                    )
            observed_model = None
            if isinstance(item, dict):
                observed_model = str(item.get("model") or "").strip() or None
            observed_model = observed_model or state.root_model
            if narrative:
                state.external_agent_id = None
                _start_progress_big_step(
                    state,
                    narrative,
                    executor=f"{provider} Root",
                    model=observed_model,
                )
            elif item_type and item_type != "agentMessage":
                if item_type == "dynamicToolCall" and event.kind == EventKind.ACTIVITY_FINISHED:
                    state.external_agent_id = None
                    _start_progress_big_step(
                        state,
                        "整理外部 coding-agent 返回结果",
                        executor=f"{provider} Root",
                        model=observed_model,
                    )
                if state.external_agent_id is None:
                    state.executor = f"{provider} Root"
                    state.model = observed_model
                    state.selection_reason = None
                status = "running" if event.kind == EventKind.ACTIVITY_STARTED else "completed"
                if str(item.get("status") or "") in {"failed", "declined"}:
                    status = "failed"
                _record_progress_small_step(
                    state,
                    key=event_identity,
                    label=label,
                    status=status,
                    detail=detail or None,
                )
            elif not item_type and event.kind != EventKind.TURN_STARTED:
                _record_progress_small_step(
                    state,
                    key=event_identity,
                    label=label,
                    status=(
                        "completed"
                        if event.payload.get("phase") == "recovered"
                        else "failed"
                        if event.payload.get("phase") == "exhausted"
                        else "running"
                    ),
                )
        self._queue_progress_snapshot(
            project_id,
            event_identity=f"{event_identity}:{event.kind}",
        )

    def _project_native_child_activity(
        self, project_id: str, state: _ProgressState, thread_id: str, event: AgentEvent
    ) -> None:
        existing = state.agent_executions.get(f"native:{thread_id}")
        if event.kind == EventKind.TURN_STARTED and event.turn_id:
            if existing and existing.native_turn_id == event.turn_id:
                return
            execution = _upsert_native_child(state, thread_id, status="running")
            execution.native_turn_id = event.turn_id
            execution.activity = execution.public_update = None
        elif event.kind == EventKind.TURN_FINISHED:
            turn = event.payload.get("turn")
            status = turn.get("status") if isinstance(turn, dict) else None
            if status not in {"completed", "failed", "interrupted"}:
                return
            if existing and existing.native_turn_id not in {None, event.turn_id}:
                return
            execution = _upsert_native_child(state, thread_id, status=status)
            execution.native_turn_id = event.turn_id
            execution.activity = None
        elif event.kind in {EventKind.ACTIVITY_STARTED, EventKind.ACTIVITY_FINISHED}:
            item = event.payload.get("item")
            if not isinstance(item, dict):
                return
            if existing and (
                existing.status != "running"
                or (existing.native_turn_id and existing.native_turn_id != event.turn_id)
            ):
                return
            item_type = item.get("type")
            if item_type == "agentMessage":
                if event.kind != EventKind.ACTIVITY_FINISHED or item.get("phase") != "commentary":
                    return
                public_update = _progress_text(str(item.get("text") or ""), 120)
                if not public_update:
                    return
                execution = _upsert_native_child(state, thread_id)
                execution.public_update = public_update
            elif item_type not in {"plan", "reasoning"}:
                activity = _native_activity_card(event.kind, item, state.root_provider_name)
                if activity is None:
                    return
                execution = _upsert_native_child(state, thread_id)
                execution.activity = activity[0]
            else:
                return
        else:
            return
        self._queue_progress_snapshot(project_id, event_identity=f"child:{thread_id}:{event.kind}")

    @staticmethod
    def _turn_status_details(result: TurnResult):
        label, color, lifecycle = _turn_completion_card(result.status)
        failure_detail = (
            _turn_failure_detail(result) if result.status == "failed" else None
        )
        retry_payload = next(
            (
                event.payload for event in reversed(result.events)
                if event.kind == EventKind.RETRY
            ),
            None,
        )
        retry_summary = _continuation_retry_summary(retry_payload) if retry_payload else ""
        if (
            result.status == "failed"
            and retry_payload is not None
            and retry_payload.get("phase") == "exhausted"
        ):
            label = "本轮未完成，自动续跑已停止。"
        return label, color, lifecycle, retry_payload, failure_detail, retry_summary

    async def _publish_turn_status(
        self,
        project: Project,
        result: TurnResult,
        *,
        user_request: str,
        request_origin: str = "human",
        parent_decision_id: str | None = None,
        reports: list[NotificationOutbox] | None = None,
        restart_queued: bool = False,
    ) -> None:
        """Close the shared progress projection when the native turn finishes."""

        # Startup owns the live card once a continuation is durable. A terminal
        # "interrupted" edit competes with recovery and can outlive the client.
        if restart_queued and result.status == "interrupted":
            return
        label, color, lifecycle, retry_payload, failure_detail, retry_summary = (
            self._turn_status_details(result)
        )
        if result.status == "failed" and reports is None:
            reports = self._stage_turn_report(
                project, result, user_request=user_request,
                request_origin=request_origin, parent_decision_id=parent_decision_id,
            )
            self.session.commit()
        if self.feishu_bridge is None or not project.feishu_chat_id:
            return
        progress_label = (
            f"本轮未完成：{failure_detail}"
            if failure_detail
            else label
        )
        state = self._progress.get(project.id)
        if state is not None:
            if retry_payload is not None:
                state.continuation_retry = dict(retry_payload)
            if state.projection_suspended:
                self._resume_progress_after_interaction(project.id)
            state.status = lifecycle
            self._update_progress(
                project.id,
                label=progress_label,
                color=color,
                detail="",
                observed_event=True,
            )
            _complete_progress_big_step(
                state,
                lifecycle,
            )
            body = None
        else:
            body = f"**当前进展**：{progress_label}"
            if retry_summary:
                body += f"\n\n{retry_summary}"
        projection_key = (
            _progress_projection_key(project.id, state)
            if state is not None
            else f"root-agent:{project.id}:activity:{result.turn_id}:terminal"
        )
        projection = self.service.get_card_projection(projection_key)
        try:
            await deliver_card(
                self.service,
                self.feishu_bridge,
                dedupe_key=f"{projection_key}:{result.turn_id}:completed",
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="progress",
                card=(
                    _render_progress_card(
                        f"[{self._project_display_name(project)}] 项目进展",
                        state,
                        color=color,
                    )
                    if state is not None
                    else build_content_card(
                        f"[{self._project_display_name(project)}] 项目进展",
                        body or "",
                        color=color,
                    )
                ),
                project_id=project.id,
                update_message_id=(
                    projection.provider_message_id if projection is not None else None
                ),
                projection_key=projection_key,
                subject_type="root_agent",
                subject_id=project.id,
                lifecycle_status=lifecycle,
                resulting_state="idle",
            )
        except Exception:
            # A stale or temporarily unreachable progress card must never
            # suppress the immutable terminal failure report below.
            logger.warning(
                "Root terminal progress projection failed for %s",
                project.id,
                exc_info=True,
            )
        if result.status == "failed" and reports:
            notice = reports[0]
            try:
                message_id = await retry_notification(self.service, self.feishu_bridge, notice)
                reconcile_retried_root_report(self.service, notice, message_id=message_id)
            except Exception:
                logger.warning(
                    "Root failure report is pending durable delivery for %s",
                    project.id,
                    exc_info=True,
                )

    async def _on_server_request(
        self, project_id: str, request: UserInputRequest | ApprovalRequest
    ) -> dict[str, Any]:
        if isinstance(request, UserInputRequest):
            return await self._request_user_input(project_id, request)
        if isinstance(request, ApprovalRequest):
            return await self._request_native_approval(project_id, request)
        raise RuntimeError("Unsupported coding agent request")

    async def _project_owner_decide(
        self,
        project: Project,
        questions: list[dict[str, Any]],
    ) -> ProjectOwnerResult:
        """Consult one isolated Project Owner without changing the Root thread."""

        if not self.service.is_project_owner_enabled(project.id):
            raise RuntimeError("Project Owner 已关闭")
        root_session = self.store.ensure(project.id)
        return await ProjectOwner(self.service, self.settings).decide(
            project,
            questions,
            request_context={
                "text": root_session.last_user_request or "",
                "origin": root_session.last_request_origin or "human",
                "parent_decision_id": root_session.last_parent_decision_id,
            },
        )

    async def _apply_project_owner_decision(
        self,
        project: Project,
        item_id: str,
        questions: list[dict[str, Any]],
        result: ProjectOwnerResult,
        interaction: QuestionInteraction,
        response_builder: Callable[[dict[str, str]], dict[str, Any]] = _request_user_input_response,
        approval: ApprovalRequest | None = None,
    ) -> dict[str, Any] | None:
        """Apply an isolated Owner answer to the original interaction.

        The native question interaction remains the lifecycle source of truth.
        Project Owner adds a durable decision record and answers that same
        interaction. The old interactive card is then closed; the later Owner
        decision is appended at the newest point in the chat timeline.
        """

        if result.outcome != "decide" or not result.answers:
            return None
        if not self.service.is_project_owner_enabled(project.id):
            return None
        selected = {
            question["question_id"]: result.answers[question["question_id"]]
            for question in questions
            if question["question_id"] in result.answers
        }
        if len(selected) != len(questions):
            return None
        current_interaction = self.service.get_question_interaction(interaction.id)
        if current_interaction is None or current_interaction.status != "pending":
            # Another responder may have completed the original card while the
            # isolated Owner was thinking. The first durable response wins.
            return None
        response = response_builder(selected)
        resulting_state = approval.resolution(response)[1] if approval else "running"
        existing = self.service.get_project_decision_by_request_item_id(
            project.id, item_id
        )
        if existing is not None and existing.status == "applied":
            return dict(existing.answer_payload or response)
        if not self.service.claim_question_interaction(
            interaction.id, resolution_source="project_owner"
        ):
            # The user completed the original card after the Owner started but
            # before its result was ready. The durable first responder wins.
            return None
        durable = self.store.ensure(project.id)
        question_text = "；".join(
            str(question.get("question") or "") for question in questions
        )
        options = [
            {
                "question_id": question["question_id"],
                "label": option.get("label"),
                "description": option.get("description"),
            }
            for question in questions
            for option in question.get("options") or []
        ]
        decision = self.service.create_project_decision(
            project.id,
            request_item_id=item_id,
            native_turn_id=durable.active_turn_id,
            question=question_text,
            options=options,
            decision=result.decision,
            rationale=result.rationale,
            impact=result.impact,
            reversible=result.reversible,
            confidence=result.confidence,
            answer_payload=response,
            context_refs=list(result.context_refs),
            authority_refs=list(result.authority_refs),
            actor_model=result.model,
            actor_usage=result.usage,
            actor_duration_seconds=result.duration_seconds,
            status="applying",
            decision_type=(
                "approval" if interaction.stage == "native_approval" else "question"
            ),
        )
        if self.feishu_bridge is None or not project.feishu_chat_id:
            self.service.update_project_decision(
                decision.id, status="application_failed"
            )
            self.service.release_question_interaction(
                interaction.id, resolution_source="project_owner"
            )
            return None
        try:
            stored_questions = self.service.get_questions_for_interaction(interaction.id)
            for question in stored_questions:
                value = result.answers[question.question_id]
                await self.service.submit_question_answer(
                    question.id,
                    value,
                    value,
                    False,
                    "project_owner",
                    answer_source="project_owner",
                    source_refs=list(
                        result.answer_source_refs.get(question.question_id, ())
                    ),
                    commit=False,
                )
            if not self.service.complete_question_interaction_claim(
                interaction.id,
                claimed_by="project_owner",
                resolution_source="project_owner",
                commit=False,
            ):
                raise RuntimeError("Project Owner reservation was lost")
            decision.status = "applied"
            decision.updated_at = _now()
            self.session.add(decision)
            self.session.commit()
        except Exception:
            self.session.rollback()
            failed = self.service.update_project_decision(
                decision.id, status="application_failed"
            )
            self.service.release_question_interaction(
                interaction.id, resolution_source="project_owner"
            )
            if interaction.stage == "native_approval":
                logger.warning(
                    "Project Owner approval could not be applied; preserving original approval card",
                    exc_info=True,
                )
                return None
            failed_card = build_project_decision_card(
                failed.id,
                project_name=self._project_display_name(project),
                question=failed.question,
                decision=failed.decision,
                rationale=failed.rationale,
                impact=failed.impact,
                reversible=failed.reversible,
                status=failed.status,
                actor_model=failed.actor_model,
                actor_usage=failed.actor_usage,
                actor_duration_seconds=failed.actor_duration_seconds,
                chat_id=project.feishu_chat_id,
                chat_type=project.feishu_chat_type,
            )
            try:
                await deliver_card(
                    self.service,
                    self.feishu_bridge,
                    dedupe_key=f"project-owner-application-failed:{failed.id}",
                    recipient_id=project.feishu_chat_id,
                    recipient_type="chat_id",
                    intent_type="decision",
                    card=failed_card,
                    project_id=project.id,
                    update_message_id=failed.card_message_id,
                    projection_key=f"decision:{failed.id}",
                    subject_type="project_decision",
                    subject_id=failed.id,
                    lifecycle_status="application_failed",
                    resulting_state="running",
                )
            except Exception:
                logger.warning(
                    "Could not update failed Project Owner decision card",
                    exc_info=True,
                )
            logger.warning(
                "Project Owner decision could not be applied; asking the user instead",
                exc_info=True,
            )
            return None

        recalled = False
        if interaction.card_message_id:
            try:
                await self.feishu_bridge.delete_message(interaction.card_message_id)
                recalled = True
            except Exception:
                # The durable interaction already rejects late callbacks. Do
                # not rewrite the historical card with facts that happened
                # later merely because Feishu could not recall the message.
                logger.warning(
                    "Project Owner answer applied but old interaction card could not be recalled",
                    exc_info=True,
                )
        self.service.upsert_card_projection(
            projection_key=f"question:{interaction.id}",
            project_id=project.id,
            subject_type="question_interaction",
            subject_id=interaction.id,
            card_kind="question",
            provider_message_id=interaction.card_message_id,
            lifecycle_status="recalled" if recalled else "closed_unrecalled",
            selected_action="project_owner",
            resolved_by="project_owner",
            resulting_state=resulting_state,
        )

        # Only claim success publicly after the selected answer and the native
        # question lifecycle are durable. The decision card is the later event;
        # notification delivery can retry independently
        # without rolling back an answer Codex has already received.
        card = build_project_decision_card(
            decision.id,
            project_name=self._project_display_name(project),
            question=decision.question,
            decision=decision.decision,
            rationale=decision.rationale,
            impact=decision.impact,
            reversible=decision.reversible,
            status="applied",
            actor_model=decision.actor_model,
            actor_usage=decision.actor_usage,
            actor_duration_seconds=decision.actor_duration_seconds,
            chat_id=project.feishu_chat_id,
            chat_type=project.feishu_chat_type,
        )
        try:
            message_id = await deliver_card(
                self.service,
                self.feishu_bridge,
                dedupe_key=f"project-owner:{project.id}:{item_id}",
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="decision",
                card=card,
                project_id=project.id,
                projection_key=f"decision:{decision.id}",
                subject_type="project_decision",
                subject_id=decision.id,
                lifecycle_status="applied",
                resulting_state="running",
            )
        except Exception:
            logger.warning(
                "Project Owner answer applied but decision card delivery failed",
                exc_info=True,
            )
        else:
            self.service.update_project_decision(
                decision.id,
                status="applied",
                card_message_id=message_id,
            )
        return response

    async def _publish_owner_needs_user(
        self,
        project: Project,
        *,
        request_item_id: str,
        native_turn_id: str | None,
        question: str,
        result: ProjectOwnerResult,
        interaction: QuestionInteraction | None = None,
        questions: list[dict[str, Any]] | None = None,
        presentation_status: str = "requires_user",
        decision_type: str | None = None,
        source_request: str = "",
        public_context: dict[str, Any] | None = None,
    ) -> ProjectDecision | None:
        """Persist an Owner recommendation, embedding report reviews in-place."""

        existing = self.service.get_project_decision_by_request_item_id(
            project.id, request_item_id
        )
        if existing is not None:
            return existing
        if interaction is not None:
            # The original native interaction is already the authoritative
            # unresolved choice. A defer is not a second project decision.
            return None
        options = list(result.user_options)
        decision = self.service.create_project_decision(
            project.id,
            request_item_id=request_item_id,
            native_turn_id=native_turn_id,
            question=question,
            options=options,
            decision=result.decision,
            rationale=result.rationale,
            impact=result.impact,
            reversible=False,
            confidence=result.confidence or "low",
            answer_payload={
                "requires_user": True,
                **redact_secrets(public_context or {}),
                **(
                    {"source_request": redact_text(source_request)[:4_000]}
                    if source_request
                    else {}
                ),
                "continue_execution": result.continue_execution,
            },
            context_refs=list(result.context_refs),
            authority_refs=list(result.authority_refs),
            actor_model=result.model,
            actor_usage=result.usage,
            actor_duration_seconds=result.duration_seconds,
            status="requires_user",
            decision_type=decision_type or (
                "approval_assessment"
                if interaction is not None and interaction.stage == "native_approval"
                else "assessment"
            ),
        )
        if self.feishu_bridge is None or not project.feishu_chat_id:
            return decision
        card = build_project_decision_card(
            decision.id,
            project_name=self._project_display_name(project),
            question=decision.question,
            decision=decision.decision,
            rationale=decision.rationale,
            impact=decision.impact,
            reversible=False,
            options=list(decision.options or []),
            status=presentation_status,
            actor_model=decision.actor_model,
            actor_usage=decision.actor_usage,
            actor_duration_seconds=decision.actor_duration_seconds,
            chat_id=project.feishu_chat_id,
            chat_type=project.feishu_chat_type,
        )
        try:
            await deliver_card(
                self.service,
                self.feishu_bridge,
                dedupe_key=f"project-owner-needs-user:{project.id}:{request_item_id}",
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type=("advice" if presentation_status == "advice" else "decision"),
                card=card,
                project_id=project.id,
                projection_key=f"decision:{decision.id}",
                subject_type="project_decision",
                subject_id=decision.id,
                lifecycle_status="requires_user",
                resulting_state="waiting_user",
            )
        except Exception:
            if decision.status == "requires_user" and not decision.card_message_id:
                self.service.update_project_decision(decision.id, status="delivery_failed")
            logger.warning("Project Owner assessment card delivery failed", exc_info=True)
            return decision
        return self.service.get_project_decision(decision.id)

    async def _sync_governance_decision_card(
        self, project: Project, decision: ProjectDecision
    ) -> None:
        """Append the latest governance state without rewriting its old card."""

        if bool((decision.answer_payload or {}).get("embedded_report")):
            return

        if (
            self.feishu_bridge is None
            or not project.feishu_chat_id
            or not decision.card_message_id
        ):
            return
        card = build_project_decision_card(
            decision.id,
            project_name=self._project_display_name(project),
            question=decision.question,
            decision=decision.decision,
            rationale=decision.rationale,
            impact=decision.impact,
            reversible=decision.reversible,
            status=decision.status,
            user_override=decision.user_override,
            actor_model=decision.actor_model,
            actor_usage=decision.actor_usage,
            actor_duration_seconds=decision.actor_duration_seconds,
            chat_id=project.feishu_chat_id,
            chat_type=project.feishu_chat_type,
            execution_status=decision.execution_status,
            execution_rounds=decision.execution_rounds,
        )
        try:
            message_id = await deliver_card(
                self.service,
                self.feishu_bridge,
                dedupe_key=(
                    f"governance-decision-update:{decision.id}:"
                    f"{decision.updated_at.isoformat()}"
                ),
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="decision",
                card=card,
                project_id=project.id,
                projection_key=f"decision:{decision.id}",
                subject_type="project_decision",
                subject_id=decision.id,
                lifecycle_status=decision.execution_status,
                resulting_state=project.execution_status,
            )
            if message_id and message_id != decision.card_message_id:
                self.service.update_project_decision(
                    decision.id,
                    status=decision.status,
                    card_message_id=message_id,
                    execution_status=decision.execution_status,
                )
        except Exception:
            logger.warning(
                "Could not sync Project Owner governance decision %s",
                decision.id,
                exc_info=True,
            )

    async def _review_delivered_report(
        self,
        project: Project,
        *,
        turn_id: str,
        title: str,
        content: str,
        user_request: str = "",
        request_origin: str = "human",
        parent_decision_id: str | None = None,
        history_round_id: str | None = None,
        review_id: str | None = None,
        request_item_id: str | None = None,
    ) -> None:
        """Let the isolated Owner review one user-visible logical report.

        The report is already delivered before this method runs. A decision is
        appended after it and only then, when requested by the Owner, handed
        back to the persistent Root thread as a new native turn.
        """

        source_id = request_item_id or f"report:{turn_id}"
        if not self.service.is_project_owner_enabled(project.id):
            if review_id is not None:
                superseded = self.service.supersede_project_owner_review(review_id)
                if superseded is not None:
                    await self._sync_report_owner_review_card(project, superseded)
            return
        existing_review = self.service.get_project_owner_review_by_request_item_id(
            project.id, source_id
        )
        existing_decision = self.service.get_project_decision_by_request_item_id(
            project.id, source_id
        )
        if existing_decision is not None:
            if (review_id is not None and existing_review is not None
                    and existing_review.id == review_id and existing_review.status == "running"):
                self.service.supersede_project_owner_review(review_id)
            return
        if existing_review is not None and (
            review_id is None
            or existing_review.id != review_id
            or existing_review.status not in {"pending", "running"}
        ):
            return
        try:
            review_kwargs: dict[str, Any] = {
                "title": title,
                "content": content,
                "user_request": user_request,
                "native_turn_id": turn_id,
            }
            if history_round_id:
                review_kwargs["history_round_id"] = history_round_id
            if request_origin != "human":
                review_kwargs["request_origin"] = request_origin
            if parent_decision_id:
                review_kwargs["parent_decision_id"] = parent_decision_id
            result = await ProjectOwner(
                self.service, self.settings
            ).review_report(project, **review_kwargs)
        except Exception:
            logger.warning(
                "Project Owner could not review delivered report %s",
                turn_id,
                exc_info=True,
            )
            # Durable background jobs must not remain ``running`` forever.
            # Let their scheduler record the failure and reconcile the source
            # report card. Direct diagnostic calls keep the historical
            # best-effort behavior.
            if review_id is not None:
                raise
            return
        if not self.service.is_project_owner_enabled(project.id):
            if review_id is not None:
                superseded = self.service.supersede_project_owner_review(review_id)
                if superseded is not None:
                    await self._sync_report_owner_review_card(project, superseded)
            return
        if review_id is not None:
            self.service.session.expire_all()
            current_review = self.service.session.get(ProjectOwnerReview, review_id)
            if current_review is None or current_review.status != "running":
                if current_review is not None:
                    await self._sync_report_owner_review_card(project, current_review)
                return
        if result.wait_for and result.continue_execution:
            result = replace(result, continue_execution=False)
        review_context_refs = list(
            dict.fromkeys([source_id, *result.context_refs])
        )
        review = self.service.create_project_owner_review(
            project.id,
            request_item_id=source_id,
            native_turn_id=turn_id,
            outcome=result.outcome,
            decision=result.decision,
            rationale=result.rationale,
            impact=result.impact,
            confidence=result.confidence,
            context_refs=review_context_refs,
            authority_refs=list(result.authority_refs),
            actor_model=result.model,
            actor_usage=result.usage,
            actor_duration_seconds=result.duration_seconds,
            continue_execution=result.continue_execution,
            memory_updates=list(result.preference_observations),
            policy_updates=list(result.project_policy_observations),
            status="completed",
            review_id=review_id,
            request_origin=request_origin,
            parent_decision_id=parent_decision_id,
        )
        # Rule extraction records user authority independently of this review's
        # conclusion. Persist it before a newer report can supersede the review,
        # or a correction that arrived during review could be lost.
        owner_open_id = self.service.get_project_owner_open_id(project.id)
        authority_actor_ids: set[str] = set()
        authority_round = self.service.get_project_history_round(
            project.id,
            round_id=history_round_id,
            native_turn_id=(None if history_round_id else turn_id),
        )
        if authority_round is not None:
            authority_actor_ids = {
                str(item.get("actor_open_id") or "").strip()
                for item in (authority_round.user_instructions or [])
                if isinstance(item, dict)
                and str(item.get("origin") or "").startswith("human")
                and str(item.get("actor_open_id") or "").strip()
            }
        preference_owner_id = (
            next(iter(authority_actor_ids))
            if len(authority_actor_ids) == 1
            else owner_open_id if not authority_actor_ids else None
        )
        if preference_owner_id and result.preference_observations:
            self.service.add_owner_memories(
                preference_owner_id,
                list(result.preference_observations),
                project_id=project.id,
                source_ref=source_id,
            )
        # Multi-human governance is intentionally not implemented yet. A
        # non-owner can steer the current turn, but cannot silently rewrite the
        # durable project rules of the single supported human Owner.
        policy_actor_is_owner = (
            not authority_actor_ids
            or authority_actor_ids == {str(owner_open_id or "")}
        )
        if result.project_policy_observations and policy_actor_is_owner:
            self.service.add_project_policies(
                project.id,
                list(result.project_policy_observations),
                source_ref=source_id,
            )
        if (
            review_id is not None
            and not self.service.is_project_owner_review_current(review.id)
        ):
            superseded = self.service.supersede_project_owner_review(review.id)
            if superseded is not None:
                await self._sync_report_owner_review_card(project, superseded)
            return
        # The Owner conclusion is a current judgment over human authority,
        # history and unfinished decisions. It does not maintain a separate
        # workflow state machine or schedule autonomous wake-ups.
        parent_decision = (
            self.service.get_project_decision(parent_decision_id)
            if parent_decision_id
            else None
        )
        human_request = user_request if request_origin == "human" else ""
        human_context = _owner_human_context(
            authority_round,
            parent_decision,
            fallback_text=human_request,
        )
        if not human_context:
            human_context = latest_project_human_context(
                self.service,
                project.id,
                parent_decision_id=parent_decision_id,
            )

        # The model may correctly review an old report while a newer human
        # round is already present.  Re-check immediately before applying any
        # Owner outcome: an older continuation must never overtake a newer
        # human correction, pause or replacement request.
        # Compare against the execution round being reviewed, not an older
        # linked Owner decision. Human input that predates this round was
        # already available to it and must not make its result look stale.
        freshness_boundary = (
            authority_round.started_at
            if authority_round is not None
            else review.created_at
        )
        newer_human_round = _newer_external_human_round(
            self.service,
            project.id,
            after=freshness_boundary,
            current_round_id=(authority_round.id if authority_round is not None else None),
        )
        if newer_human_round is not None:
            superseded_review = self.service.supersede_project_owner_review(
                review.id
            )
            if (
                parent_decision is not None
                and parent_decision.execution_status == "active"
            ):
                parent_decision = self.service.update_project_decision(
                    parent_decision.id,
                    status=parent_decision.status,
                    execution_status="superseded",
                    result_ref=source_id,
                )
            await self.service.log_event(
                project.id,
                "INFO",
                "Project Owner result superseded by newer human instruction",
                {
                    "review_id": review.id,
                    "reviewed_round_id": (
                        authority_round.id if authority_round is not None else None
                    ),
                    "newer_human_round_id": newer_human_round.id,
                },
            )
            self.service.session.commit()
            if superseded_review is not None:
                await self._sync_report_owner_review_card(
                    project,
                    superseded_review,
                    parent_decision=parent_decision,
                )
            return

        if result.outcome == "no_action":
            if parent_decision is not None:
                parent_decision = self.service.update_project_decision(
                    parent_decision.id,
                    status=parent_decision.status,
                    execution_status="completed",
                    result_ref=source_id,
                )
            await self._sync_report_owner_review_card(
                project, review, parent_decision=parent_decision
            )
            return

        if result.outcome == "advise" and result.decision:
            # This execution round has ended. The advice is a separate,
            # non-executing user choice and must not leave the old Owner
            # commitment looking unfinished in later reviews.
            if parent_decision is not None:
                parent_decision = self.service.update_project_decision(
                    parent_decision.id,
                    status=parent_decision.status,
                    execution_status="completed",
                    result_ref=source_id,
                )
            await self._sync_report_owner_review_card(
                project, review, parent_decision=parent_decision
            )
            await self._publish_owner_needs_user(
                project,
                request_item_id=source_id,
                native_turn_id=turn_id,
                question="本轮汇报后的建议",
                result=result,
                presentation_status="advice",
                decision_type="advice",
                public_context={
                    "human_context": human_context,
                    "source_report": {"title": title, "content": content},
                },
            )
            return

        if result.outcome == "require_user" and result.decision:
            # A newly requested user choice owns any possible continuation.
            # Close the report's parent commitment so it cannot be revived as
            # parallel unfinished work after the user answers something else.
            if parent_decision is not None:
                parent_decision = self.service.update_project_decision(
                    parent_decision.id,
                    status=parent_decision.status,
                    execution_status="completed",
                    result_ref=source_id,
                )
            await self._sync_report_owner_review_card(
                project, review, parent_decision=parent_decision
            )
            await self._publish_owner_needs_user(
                project,
                request_item_id=source_id,
                native_turn_id=turn_id,
                question="本轮汇报后的项目决定",
                result=result,
                public_context={
                    "human_context": human_context,
                    "source_report": {"title": title, "content": content},
                },
            )
            return

        if result.outcome != "decide" or not result.decision:
            await self._sync_report_owner_review_card(project, review)
            return

        trigger = ""
        if result.continue_execution:
            latest_instruction = _owner_human_context(
                authority_round, None, fallback_text=human_request
            )[:1]
            rendered_instruction = _render_owner_human_context(latest_instruction)
            if self._project_multi_agent_mode(project)[0] == "proactive":
                cited = _cited_delegation_context(
                    self.service, project.id, latest_instruction, result.authority_refs
                )
                if cited:
                    rendered_instruction += (
                        ("\n\n" if rendered_instruction else "")
                        + "近期引用（新到旧），仅用于辨认当前决定下仍有效的交办范围。"
                        "遵守最新限制，示例、已撤回和未交办的事项不得执行。\n" + cited
                    )
            trigger = (
                (f"{rendered_instruction}\n\n" if rendered_instruction else "")
                + f"[AI Project Owner 自动续推]\n当前决定：{result.decision}\n"
                "以最新用户指令为准，仅在已有授权范围内执行当前决定。"
                "如需用户确认，使用 request_user_input。"
            )

        if (
            parent_decision is not None
            and result.continue_execution
            and not result.followup_ref
        ):
            parent_decision = self.service.update_project_decision(
                parent_decision.id,
                status=parent_decision.status,
                execution_status="active",
                result_ref=source_id,
                increment_execution_rounds=True,
            )
            await self._sync_report_owner_review_card(
                project, review, parent_decision=parent_decision
            )
            schedule_root_turn(
                self.bind,
                self.runtime,
                self.settings,
                project.id,
                trigger,
                visible_request=f"Owner 决定：{result.decision}",
                request_origin="project_owner",
                parent_decision_id=parent_decision.id,
            )
            if result.user_options:
                await self._publish_owner_needs_user(
                    project,
                    request_item_id=f"{source_id}:next-step-options",
                    native_turn_id=turn_id,
                    question="本轮推进中的下一步选择",
                    result=result,
                    presentation_status="advice",
                    decision_type="advice",
                    public_context={
                        "human_context": human_context,
                        "source_report": {"title": title, "content": content},
                    },
                )
            return

        waiting_decision = None
        if result.followup_ref:
            waiting_decision = self.service.get_project_decision(result.followup_ref)
            if (
                waiting_decision is None
                or waiting_decision.project_id != project.id
                or waiting_decision.decision_type != "governance"
                or waiting_decision.status not in {"applied", "adjusted"}
                or waiting_decision.execution_status != "waiting"
            ):
                await self._sync_report_owner_review_card(
                    project, review, conclusion="等待事项已变更"
                )
                return

        if parent_decision is not None and not result.wait_for:
            parent_decision = self.service.update_project_decision(
                parent_decision.id,
                status=parent_decision.status,
                execution_status="completed",
                result_ref=source_id,
            )

        if not result.wait_for and (waiting_decision is None or result.continue_execution):
            previous_active = self.service.get_active_project_decision(project.id)
            if previous_active is not None:
                self.service.update_project_decision(
                    previous_active.id,
                    status=previous_active.status,
                    execution_status="superseded",
                    result_ref=source_id,
                )

        report_card = dict((review.input_payload or {}).get("report_card") or {})
        previous_commitment = waiting_decision or parent_decision
        decision = self.service.create_project_decision(
            project.id,
            request_item_id=source_id,
            native_turn_id=turn_id,
            question="本轮汇报后的项目决定",
            options=[],
            decision=result.decision,
            rationale=result.rationale,
            impact=result.impact,
            reversible=result.reversible,
            confidence=result.confidence,
            answer_payload={
                "source": "report_review",
                **(
                    {"embedded_report": True, "report_card": report_card}
                    if report_card
                    else {}
                ),
                "continue_execution": result.continue_execution,
                "human_context": human_context,
                **({"wait_for": result.wait_for} if result.wait_for else {}),
                **({"followup_ref": waiting_decision.id} if waiting_decision else {}),
            },
            context_refs=review_context_refs,
            authority_refs=list(result.authority_refs),
            actor_model=result.model,
            actor_usage=result.usage,
            actor_duration_seconds=result.duration_seconds,
            status="pending_delivery",
            decision_type="governance",
            execution_status=(
                "waiting" if result.wait_for
                else "active" if result.continue_execution
                else "completed"
            ),
            execution_rounds=(1 if result.continue_execution else 0),
            acceptance_criteria=(
                list(previous_commitment.acceptance_criteria)
                if previous_commitment is not None
                else []
            ),
        )
        # Publish the replacement commitment and close the previous one together.
        if result.wait_for and parent_decision is not None and parent_decision is not waiting_decision:
            parent_decision = self.service.update_project_decision(
                parent_decision.id,
                status=parent_decision.status,
                execution_status="superseded",
                result_ref=source_id,
                commit=False,
            )
        if waiting_decision is not None:
            self.service.update_project_decision(
                waiting_decision.id,
                status=waiting_decision.status,
                execution_status=(
                    "superseded" if result.wait_for or result.continue_execution
                    else "completed"
                ),
                result_ref=source_id,
                commit=False,
            )
        message_id = str(report_card.get("message_id") or "").strip()
        decision = self.service.update_project_decision(
            decision.id,
            status="applied",
            card_message_id=(message_id or None),
        )
        await self._sync_report_owner_review_card(
            project, review, decision=decision, parent_decision=parent_decision
        )

        if result.continue_execution:
            schedule_root_turn(
                self.bind,
                self.runtime,
                self.settings,
                project.id,
                trigger,
                visible_request=f"Owner 决定：{result.decision}",
                request_origin="project_owner",
                parent_decision_id=decision.id,
            )
        if result.user_options:
            await self._publish_owner_needs_user(
                project,
                request_item_id=f"{source_id}:next-step-options",
                native_turn_id=turn_id,
                question=(
                    "本轮推进中的下一步选择"
                    if result.continue_execution
                    else "本轮汇报后的下一步选择"
                ),
                result=result,
                presentation_status="advice",
                decision_type="advice",
                public_context={
                    "human_context": human_context,
                    "source_report": {"title": title, "content": content},
                },
            )

    async def _sync_report_owner_review_card(
        self,
        project: Project,
        review: Any,
        *,
        conclusion: str | None = None,
        service: ProjectService | None = None,
        decision: ProjectDecision | None = None,
        parent_decision: ProjectDecision | None = None,
    ) -> None:
        """Project durable Owner state back onto the source report card."""

        if self.feishu_bridge is None or not project.feishu_chat_id:
            return
        await self._deliver_owner_review_status(
            service or self.service, self.feishu_bridge, project, review,
            conclusion=conclusion, decision=decision, parent_decision=parent_decision,
        )

    @staticmethod
    async def _deliver_owner_review_status(
        projection_service: ProjectService, bridge: Any, project: Project, review: Any,
        *, conclusion: str | None = None, decision: ProjectDecision | None = None,
        parent_decision: ProjectDecision | None = None,
    ) -> None:
        if not project.feishu_chat_id:
            return
        report_card = dict((review.input_payload or {}).get("report_card") or {})
        projection_key = str(report_card.get("projection_key") or "").strip()
        if not projection_key:
            return
        projection = projection_service.get_card_projection(projection_key)
        # Freeze a historical report. A handoff card may now be below it,
        # so publish the outcome separately without repeating the report.
        newer = False
        if projection is not None:
            newer = projection_service.session.exec(
                select(CardProjection.id).where(
                    CardProjection.project_id == project.id,
                    CardProjection.created_at > projection.created_at,
                    CardProjection.provider_message_id.is_not(None),
                ).limit(1)
            ).first()
            if _newer_external_human_round(
                projection_service, project.id, after=projection.created_at,
            ) is not None:
                return
            if newer:
                if review.status in {"pending", "running", "superseded"}:
                    return
                projection_key = f"owner-review-outcome:{review.id}"
                if projection_service.get_card_projection(projection_key):
                    return
        message_id = str(
            report_card.get("message_id")
            or (projection.provider_message_id if projection is not None else "")
            or ""
        ).strip()
        if not message_id:
            return

        current_project = projection_service.get_project(project.id) or project
        execution_status_text = {
            "idle": "当前空闲",
            "running": "正在执行",
            "owner_reviewing": "Owner 审阅中",
            "waiting_user": "等待你决定",
            "waiting_external": "等待外部条件",
        }.get(
            current_project.execution_status,
            f"执行 {current_project.execution_status}",
        )

        duration = review.actor_duration_seconds
        duration_text = (
            f" · {max(0, round(duration))} 秒"
            if isinstance(duration, (int, float))
            else ""
        )
        if review.status in {"pending", "running"}:
            visible_status = "Project Owner · 审阅中"
            lifecycle = "owner_reviewing"
            details: list[tuple[str, list[str], bool]] = []
        elif review.status == "failed":
            visible_status = "Project Owner · 审阅未完成"
            lifecycle = "owner_review_failed"
            details = [
                (
                    "Owner 审阅详情",
                    [f"失败原因：{str(review.last_error or '后端未返回具体原因')[:1_000]}"],
                    False,
                )
            ]
        elif review.status == "superseded":
            visible_status = "Project Owner · 已审阅 · 后续消息已接管"
            lifecycle = "superseded"
            details = []
        else:
            if decision is None:
                decision = projection_service.get_project_decision_by_request_item_id(
                    project.id, str(review.request_item_id or "")
                )
            wait_for = (
                (decision.answer_payload or {}).get("wait_for")
                if decision is not None and decision.execution_status == "waiting"
                else None
            )
            outcome_text = conclusion or {
                "no_action": "无需新决定",
                "advise": "有一项建议",
                "require_user": "需要你决定",
                "decide": "已决定",
            }.get(str(review.outcome or ""), "审阅完成")
            if wait_for:
                outcome_text = "等待新情况"
            visible_status = (
                f"Project Owner · 已审阅 · {outcome_text}{duration_text}"
            )
            lifecycle = "completed"
            review_rows: list[str] = []
            if review.rationale:
                review_rows.append(f"判断依据：{review.rationale}")
            if review.impact:
                review_rows.append(f"结果影响：{review.impact}")
            if wait_for:
                review_rows.append(f"等待条件：{wait_for}")
            if review.authority_refs:
                review_rows.append(
                    "依据来源：" + "；".join(str(item) for item in review.authority_refs)
                )
            if parent_decision is not None:
                review_rows.append(
                    {
                        "active": "上一决定仍在执行",
                        "completed": "上一决定已完成",
                        "blocked": "上一决定受阻",
                        "needs_revision": "上一决定需要调整",
                        "superseded": "上一决定已被替代",
                    }.get(
                        parent_decision.execution_status,
                        f"上一决定：{parent_decision.execution_status}",
                    )
                )
            if review.memory_updates:
                review_rows.append(
                    "记住的偏好："
                    + "；".join(
                        str(item.get("preference") or "")
                        for item in review.memory_updates
                        if isinstance(item, dict) and item.get("preference")
                    )
                )
            if review.policy_updates:
                review_rows.append(
                    "项目原则："
                    + "；".join(
                        str(item.get("policy") or "")
                        for item in review.policy_updates
                        if isinstance(item, dict) and item.get("policy")
                    )
                )
            agent_rows = [
                "Project Owner"
                + (f" · {review.actor_model}" if review.actor_model else " · 模型未报告")
            ]
            usage_line = token_usage_summary(
                "Project Owner", canonical_usage(review.actor_usage)
            )
            agent_rows.append(usage_line or "Token · Project Owner：后端未报告")
            details = []
            if review_rows:
                details.append(("Owner 判断依据", review_rows, False))
            details.append(("Agent 与用量详情", agent_rows, False))

        owner_review = None
        if review.status == "completed" and review.outcome == "decide":
            owner_review = {
                "outcome": review.outcome,
                "decision": review.decision,
                "decision_id": decision.id if decision is not None else "",
                "options": list(decision.options or []) if decision is not None else [],
                "reversible": bool(decision.reversible) if decision is not None else False,
                "chat_id": project.feishu_chat_id,
                "chat_type": project.feishu_chat_type,
            }

        card = build_content_card(
            "Project Owner 审阅结果" if newer else str(report_card.get("title") or "本轮结果"),
            (review.decision or visible_status) if newer else str(report_card.get("content") or ""),
            page=1 if newer else int(report_card.get("page") or 1),
            total=1 if newer else int(report_card.get("total") or 1),
            color=str(report_card.get("color") or "blue"),
            footer=[*report_card.get("footer", []), visible_status, execution_status_text],
            details=details,
            owner_review=owner_review,
        )
        if report_card.get("plain_report") and not newer:
            card = plain_report_card(card)
        try:
            await deliver_card(
                projection_service,
                bridge,
                dedupe_key=(
                    f"project-owner-source-status:{review.id}:"
                    f"{review.status}:{review.outcome}:{conclusion or ''}"
                ),
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="report",
                card=card,
                project_id=project.id,
                update_message_id=None if newer else message_id,
                projection_key=projection_key,
                subject_type="root_turn",
                subject_id=str(review.native_turn_id or review.id),
                lifecycle_status=lifecycle,
                resulting_state="idle",
            )
        except Exception:
            # Card delivery has its own durable outbox retry lifecycle. It must
            # not roll a successfully completed Owner judgment back to failed,
            # or prevent a pending review from being scheduled.
            logger.warning(
                "Project Owner source card sync failed for %s",
                review.id,
                exc_info=True,
            )

    async def _schedule_delivered_report_review(
        self, project: Project, review: ProjectOwnerReview,
    ) -> None:
        """Refresh the report card and schedule its already durable review."""
        if review.status == "pending":
            await self._sync_report_owner_review_card(project, review)
            schedule_project_owner_review(
                self.bind,
                self.runtime,
                self.settings,
                review.id,
            )

    async def _escalate_native_approval_to_user(
        self,
        project: Project,
        interaction: QuestionInteraction,
        questions: list[dict[str, Any]],
        *,
        request_key: str,
        owner_result: ProjectOwnerResult | None = None,
        pending_notice: str | None = None,
    ) -> None:
        """Turn one unresolved Owner review into an actual human approval.

        The original native approval remains the lifecycle source of truth.
        Updating that same unfinished card preserves timeline order while the
        routing fields make clear that the user was asked only after Owner
        could not reliably complete the approval.
        """

        current = self.service.get_question_interaction(interaction.id)
        if current is None or current.status != "pending":
            return
        current.requested_to = "user"
        current.escalated_to_user = True
        self.session.add(current)
        self.session.commit()
        if (
            self.feishu_bridge is None
            or not project.feishu_chat_id
            or not current.card_message_id
        ):
            return

        owner_decision = None
        if owner_result is not None:
            owner_decision = {
                "decision": owner_result.decision,
                "rationale": owner_result.rationale,
                "impact": owner_result.impact,
                "status": "requires_user",
            }
        card = build_question_batch_card(
            current.id,
            current.id,
            questions,
            self.lead_runtime_registry.display_name(self.store.ensure(project.id).provider),
            "native_approval",
            executor_label=current.executor_label,
            state="ROOT_AGENT_WAITING_USER",
            project_name=self._project_display_name(project),
            chat_id=project.feishu_chat_id,
            chat_type=project.feishu_chat_type,
            owner_decision=owner_decision,
            pending_notice=pending_notice,
        )
        try:
            await deliver_card(
                self.service,
                self.feishu_bridge,
                dedupe_key=f"root-native-approval-escalated:{request_key}",
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="question",
                card=card,
                project_id=project.id,
                update_message_id=current.card_message_id,
                projection_key=f"question:{current.id}",
                subject_type="question_interaction",
                subject_id=current.id,
                lifecycle_status="pending",
                resulting_state="waiting_user",
            )
        except Exception:
            logger.warning(
                "Native approval could not be switched to user confirmation",
                exc_info=True,
            )

    def _approval_provider(self, project_id: str) -> str:
        return self.lead_runtime_registry.display_name(self.store.ensure(project_id).provider)

    def _card_executor(self, project: Project) -> str:
        """Capture the original executor once, including any model reported mid-turn."""
        state = self._progress.get(project.id)
        if state:
            with _ROOT_THREADS_GUARD:
                handle = _ROOT_THREADS.get(project.id)
                active = getattr(handle.runtime, "active_model", None) if handle and handle.engine is self else None
            return f"{state.root_provider_name} · {active or state.root_model or '模型未报告'}"
        provider = self.store.settings_view(project).provider
        model = lead_backend_model(self.settings, provider, project.context)
        return f"{self.lead_runtime_registry.display_name(provider)} · {model or '模型未报告'}"

    def _native_file_changes(
        self, project_id: str, scope: tuple[str, str, str],
    ) -> list[dict[str, Any]]:
        """Only return the public paths/kinds of this exact thread, turn and item."""
        if not all(scope):
            return []
        thread_id, turn_id, item_id = scope
        meta = self.session.exec(
            select(EventLog.meta).where(
                EventLog.project_id == project_id,
                EventLog.meta["profile_type"].as_string() == "root_agent_event",
                EventLog.meta["kind"].as_string() == EventKind.ACTIVITY_STARTED,
                EventLog.meta["thread_id"].as_string() == thread_id,
                EventLog.meta["turn_id"].as_string() == turn_id,
                EventLog.meta["payload"]["item"]["id"].as_string() == item_id,
                EventLog.meta["payload"]["item"]["type"].as_string() == "fileChange",
            ).order_by(EventLog.id.desc()).limit(1)
        ).first()
        if not isinstance(meta, dict):
            return []
        changes = meta["payload"]["item"].get("changes")
        return [
            {"path": change.get("path"), "kind": change.get("kind")}
            for change in changes or []
            if isinstance(change, dict)
        ]

    async def _deliver_native_interaction_card(
        self,
        *,
        interaction: QuestionInteraction,
        delivery: dict[str, Any],
    ) -> str:
        """Keep the native request pending until its original card is visible.

        The outbox can finish a failed send independently. Re-entering its
        idempotent delivery boundary observes that success without posting a
        duplicate, then lets the waiting Owner/user flow resume.
        """

        retrying = False
        while True:
            if retrying:
                # The outbox drain uses another Session, so refresh its status.
                self.session.expire_all()
                notification = self.session.exec(
                    select(NotificationOutbox).where(
                        NotificationOutbox.dedupe_key == delivery["dedupe_key"]
                    )
                ).first()
                if notification is not None and notification.status == "terminal_failed":
                    raise RuntimeError(
                        "Native interaction card delivery permanently failed: "
                        f"{notification.last_error or notification.id}"
                    )
                if (
                    notification is not None
                    and notification.status == "sent"
                    and notification.provider_message_id
                ):
                    # The outbox already projected this card. Reading its ID
                    # directly avoids re-opening a card the user just answered.
                    interaction.card_message_id = notification.provider_message_id
                    self.session.add(interaction)
                    self.session.commit()
                    return notification.provider_message_id
            try:
                message_id = await deliver_card(
                    self.service, self.feishu_bridge, **delivery
                )
            except Exception as exc:
                if not is_retryable_delivery_error(exc):
                    raise
                if not retrying:
                    logger.warning(
                        "Native interaction card delivery interrupted; waiting to retry",
                        exc_info=True,
                    )
            else:
                if message_id:
                    interaction.card_message_id = message_id
                    self.session.add(interaction)
                    self.session.commit()
                    return message_id
            retrying = True
            await asyncio.sleep(_NATIVE_INTERACTION_CARD_RETRY_SECONDS)

    async def _apply_automatic_native_approval(
        self,
        project: Project,
        interaction: QuestionInteraction,
        questions: list[dict[str, Any]],
        response_builder: Callable[[dict[str, str]], dict[str, Any]],
        request: ApprovalRequest,
        reply: NativeApprovalReply | None,
        grant: dict[str, str],
        card_message_id: str,
        *, project_turn_id: str | None,
    ) -> dict[str, Any] | None:
        question = questions[0]
        question_id = question["question_id"]
        options = question["options"]
        if request.authorization is None or request.matches_grant is None:
            return None
        for option in options:
            choice = option["key"]
            response = response_builder({question_id: choice})
            if request.matches_grant(response):
                break
        else:
            return None

        source = "approval_policy"
        note = ("✅ 已按项目设置自动处理，审批响应已写入本机执行进程的输入管道"
                if reply is not None else "✅ 已按项目设置自动处理，仅允许本次操作")
        turn_id = request.turn_id or project_turn_id
        authority_refs = [grant["authority_ref"]]
        project_id = project.id
        interaction_id = interaction.id
        request_key = interaction.request_item_id
        decision_fields = dict(
            request_item_id=request_key, native_turn_id=turn_id,
            question=question["question"], options=options, decision=choice,
            rationale="私聊项目和用户身份匹配已登记的授权，" + (
                "仅授予本轮请求的权限。" if "scope" in response else "仅允许本次操作。"
            ),
            reversible=False, confidence="high", answer_payload=response,
            context_refs=[interaction_id], authority_refs=authority_refs,
            actor_model=None, actor_usage=None, decision_type="approval",
        )
        decision = None
        receipt = None

        def original_card_is_pending() -> bool:
            return self.session.exec(
                select(NotificationOutbox.id)
                .join(CardProjection, CardProjection.project_id == NotificationOutbox.project_id)
                .where(
                    NotificationOutbox.dedupe_key == f"root-native-approval:{request_key}",
                    NotificationOutbox.project_id == project_id,
                    NotificationOutbox.status == "sent",
                    NotificationOutbox.provider_message_id == card_message_id,
                    NotificationOutbox.recipient_id == grant["chat_id"],
                    NotificationOutbox.bot_account_id == grant["bot_account_id"],
                    CardProjection.projection_key == f"question:{interaction_id}",
                    CardProjection.provider_message_id == card_message_id,
                    CardProjection.lifecycle_status == "pending",
                )
            ).first() is not None

        def reserve() -> bool:
            nonlocal decision
            if (
                not self.service.claim_question_interaction(
                    interaction_id, resolution_source=source, commit=False,
                )
                or request.authorization(self.service, project_id) != grant
                or not original_card_is_pending()
            ):
                self.session.rollback()
                return False
            decision = self.service.create_project_decision(
                project_id, **decision_fields, impact="", status="send_uncertain", commit=False,
            )
            decision.actor = source
            return True

        def submit(write_to_transport: Callable[[], None]) -> bool:
            try:
                if not reserve():
                    return False
                # Commit the claim and audit before the pipe can receive bytes.
                self.session.commit()

                # Recheck after reacquiring the write lock. Keep the lock
                # through enqueueing bytes, then release it before awaiting drain.
                self.session.exec(text("BEGIN IMMEDIATE"))
                claim = self.service.get_question_interaction(interaction_id)
                owns_claim = (
                    claim is not None
                    and claim.project_id == project_id
                    and claim.request_item_id == request_key
                    and claim.status == "resolving"
                    and claim.resolution_source == source
                )
                if (
                    not owns_claim
                    or claim.card_message_id != card_message_id
                    or request.authorization(self.service, project_id) != grant
                    or not original_card_is_pending()
                    or not reply.is_pending()
                ):
                    if owns_claim:
                        claim.status = "pending"
                        claim.resolution_source = None
                    decision.status = "not_sent"
                    self.session.commit()
                    return False

                write_to_transport()
                self.session.commit()
                return True
            except Exception:
                self.session.rollback()
                raise

        def confirm() -> None:
            nonlocal receipt
            assert decision is not None
            try:
                (stored_question,) = self.service.get_questions_for_interaction(interaction_id)
                self.service.record_question_answer(
                    stored_question.id, choice, choice, False, source,
                    answer_source=source, source_refs=authority_refs, commit=False,
                )
                if not self.service.complete_question_interaction_claim(
                    interaction_id, claimed_by=source, resolution_source=source, commit=False,
                ):
                    raise RuntimeError("Automatic approval reservation was lost")
                decision.status = "applied"
                decision.impact = note
                self.session.add(decision)
                interaction.requested_to = source
                interaction.escalated_to_user = False
                self.session.add(interaction)
                card = build_question_batch_card(
                    interaction_id, interaction_id, questions,
                    self._approval_provider(project.id), "native_approval",
                    executor_label=interaction.executor_label,
                    state="ROOT_AGENT_WAITING_USER",
                    project_name=self._project_display_name(project),
                    chat_id=grant["chat_id"], chat_type="p2p",
                    submitted_answers={question_id: choice}, resolution_note=note,
                )
                receipt = self.service.enqueue_notification(
                    dedupe_key=f"root-native-approval-auto:{project_id}:{request_key}",
                    recipient_id=grant["chat_id"], recipient_type="chat_id",
                    bot_account_id=grant["bot_account_id"],
                    intent_type="question", project_id=project_id,
                    payload={
                        "card": card,
                        "projection_key": f"question:{interaction_id}",
                        "subject_type": "question_interaction",
                        "subject_id": interaction_id,
                        "lifecycle_status": "answered",
                        "selected_action": choice,
                        "resolved_by": source,
                        "resulting_state": "running",
                    },
                    commit=False,
                )
                self.session.commit()
            except Exception:
                self.session.rollback()
                raise

        if reply is None:
            # The SDK callback consumes the returned choice. Commit it with
            # the receipt before returning, without claiming a transport ACK.
            try:
                if request.callback_pending is None or not reserve():
                    return None
                confirm()
            except Exception:
                self.session.rollback()
                raise
        elif not await reply.send(response, submit, confirm):
            return None

        durable = self.store.ensure(project_id)
        if durable.active_turn_id == project_turn_id and durable.status in {"owner_reviewing", "waiting_user"}:
            self.store.set_turn(project_id, turn_id=project_turn_id, status="running")
        if reply is not None and request.callback_pending is None:
            try:
                await retry_notification(self.service, self.feishu_bridge, receipt)
            except Exception:
                logger.warning("Automatic approval receipt delivery failed", exc_info=True)
        return response

    async def _request_native_approval(
        self,
        project_id: str,
        request: ApprovalRequest,
        *,
        reply: NativeApprovalReply | None = None,
    ) -> dict[str, Any] | None:
        """Each live operation gets its own card, authorization check and transport receipt."""
        project = self.service.require_project(project_id)
        if not request.request_key:
            raise RuntimeError("Native approval request is incomplete")
        def closed() -> bool:
            return request.callback_pending is not None and not request.callback_pending(self.service, project_id)

        if closed():
            return {"decision": "decline"}
        request_key = f"{request.request_key}:{uuid4().hex}"
        changes = self._native_file_changes(project_id, request.file_scope) if request.file_scope else None
        questions, response_builder = request.describe(self._approval_provider(project.id), changes)
        questions = [{**question, "request_kind": "approval"} for question in questions]
        can_reply = reply is not None or request.callback_pending is not None
        grant = (request.authorization(self.service, project_id)
                 if can_reply and request.authorization is not None else None)
        owner_first = bool(
            request.owner_eligible
            and self.feishu_bridge is not None
            and project.feishu_chat_id
            and self.service.is_project_owner_enabled(project.id)
        )
        interaction = await self.service.create_question_interaction(
            project.id,
            None,
            1,
            "ACTIVE",
            "root_agent",
            "native_approval",
            request_key,
            questions,
            executor_label=self._card_executor(project),
            request_item_id=request_key,
            requested_to="project_owner" if owner_first else "user",
            escalated_to_user=not owner_first,
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        pending = _PendingUserRequest(
            project.id,
            interaction.id,
            request_key,
            loop,
            future,
            response_builder,
        )
        interaction_id = interaction.id
        with _PENDING_USER_REQUESTS_GUARD:
            _PENDING_USER_REQUESTS[interaction_id] = pending
        # Native child approvals name their own turn, not the project MCP binding.
        request_turn_id = (request.turn_id if request.callback_pending is not None
                           else self.store.ensure(project_id).active_turn_id)
        card_delivered = False
        progress_suspended = False
        progress_state = self._progress.get(project_id)
        try:
            if grant is None:
                self.store.set_turn(
                    project.id,
                    turn_id=request_turn_id,
                    status="owner_reviewing" if owner_first else "waiting_user",
                    reason=questions[0]["question"],
                )

            if self.feishu_bridge is not None and project.feishu_chat_id:
                progress_suspended = await self._suspend_progress_for_interaction(
                    project.id
                )
                card = build_question_batch_card(
                    interaction.id,
                    interaction.id,
                    questions,
                    self._approval_provider(project.id),
                    "native_approval",
                    executor_label=interaction.executor_label,
                    state="ROOT_AGENT_WAITING_USER",
                    project_name=self._project_display_name(project),
                    chat_id=project.feishu_chat_id,
                    chat_type=project.feishu_chat_type,
                    owner_reviewing=owner_first,
                    checking_policy=grant is not None,
                )
                card_message_id = await self._deliver_native_interaction_card(
                    interaction=interaction,
                    delivery={
                        "dedupe_key": f"root-native-approval:{request_key}",
                        "recipient_id": project.feishu_chat_id,
                        "recipient_type": "chat_id",
                        "intent_type": "question",
                        "card": card,
                        "project_id": project.id,
                        "projection_key": f"question:{interaction.id}",
                        "subject_type": "question_interaction",
                        "subject_id": interaction.id,
                        "lifecycle_status": "pending",
                        "resulting_state": (
                            "running" if grant else "owner_reviewing" if owner_first else "waiting_user"
                        ),
                    },
                )
                card_delivered = True

            if closed():
                return {"decision": "decline"}
            if future.done():
                return await future
            if card_delivered and grant is not None:
                approved = await self._apply_automatic_native_approval(
                    project, interaction, questions, response_builder, request, reply,
                    grant, card_message_id, project_turn_id=request_turn_id,
                )
                if approved is not None:
                    return None if reply is not None else approved
                if closed():
                    return {"decision": "decline"}
                if not owner_first:
                    self.store.set_turn(project_id, turn_id=request_turn_id, status="waiting_user",
                                        reason=questions[0]["question"])
            if card_delivered and reply is not None:
                if not reply.is_pending():
                    return None
                if future.done():
                    return await future
            if card_delivered and owner_first:
                self.store.set_turn(
                    project.id,
                    turn_id=request_turn_id,
                    status="owner_reviewing",
                    reason=f"AI Project Owner 正在审阅：{questions[0]['question']}",
                )
                try:
                    owner_result = await self._project_owner_decide(project, questions)
                    if closed():
                        return {"decision": "decline"}
                    if future.done():
                        return await future
                    owner_response = await self._apply_project_owner_decision(
                        project,
                        request_key,
                        questions,
                        owner_result,
                        interaction,
                        response_builder,
                        approval=request,
                    )
                    if owner_response is not None:
                        self.store.set_turn(
                            project.id,
                            turn_id=request_turn_id,
                            status="running",
                        )
                        return owner_response
                    self.store.set_turn(
                        project.id,
                        turn_id=request_turn_id,
                        status="waiting_user",
                        reason=questions[0]["question"],
                    )
                    await self._escalate_native_approval_to_user(
                        project,
                        interaction,
                        questions,
                        request_key=request_key,
                        owner_result=owner_result,
                    )
                except Exception:
                    self.store.set_turn(
                        project.id,
                        turn_id=request_turn_id,
                        status="waiting_user",
                        reason=questions[0]["question"],
                    )
                    logger.warning(
                        "Project Owner could not review native approval; preserving user choice",
                        exc_info=True,
                    )
                    await self._escalate_native_approval_to_user(
                        project,
                        interaction,
                        questions,
                        request_key=request_key,
                        pending_notice=(
                            "AI Project Owner 本次审阅未完成，请你确认后继续。"
                        ),
                    )
            if not future.done():
                queue_wechat_reminder(
                    self.service, event_key=f"interaction:{interaction.id}",
                    project_id=project.id, interaction_id=interaction.id,
                )
            return await future
        finally:
            with _PENDING_USER_REQUESTS_GUARD:
                if _PENDING_USER_REQUESTS.get(interaction_id) is pending:
                    _PENDING_USER_REQUESTS.pop(interaction_id, None)
                other_pending = any(
                    request.project_id == project_id
                    for request in _PENDING_USER_REQUESTS.values()
                )
            if not future.done():
                future.cancel()
            try:
                expired = self.service.expire_native_approval(
                    interaction_id,
                    request_key,
                    resolution_source=(
                        "native_request_closed" if card_delivered else "card_delivery_interrupted"
                    ),
                )
                if expired and not other_pending:
                    durable = self.store.ensure(project_id)
                    if (
                        durable.active_turn_id == request_turn_id
                        and durable.status in {"owner_reviewing", "waiting_user"}
                    ):
                        self.store.set_turn(project_id, turn_id=request_turn_id, status="running")
            finally:
                if progress_suspended and self._progress.get(project_id) is progress_state:
                    self._resume_progress_after_interaction(project_id)
                    # Consecutive approvals already show live progress. Keep
                    # the latest snapshot for a quiet gap or terminal flush.
                    progress_state.resume_progress_at = monotonic() + 8.0

    async def _request_user_input(
        self, project_id: str, request: UserInputRequest
    ) -> dict[str, Any]:
        project = self.service.require_project(project_id)
        item_id = request.item_id
        raw_questions = request.questions
        if not item_id or not raw_questions:
            raise RuntimeError("Native request_user_input request is incomplete")

        questions: list[dict[str, Any]] = []
        for raw in raw_questions:
            question_id = str(raw.get("id") or "").strip()
            options = [
                {
                    "key": str(option.get("label") or ""),
                    "label": str(option.get("label") or ""),
                    "description": str(option.get("description") or ""),
                }
                for option in (raw.get("options") or [])
                if str(option.get("label") or "").strip()
            ]
            questions.append(
                {
                    "question_id": question_id,
                    "decision_key": question_id,
                    "kind": "decision",
                    "question": str(raw.get("question") or ""),
                    "reason": str(raw.get("header") or ""),
                    "options": options,
                    "allow_free_text": bool(raw.get("isOther")) or not options,
                    "sensitivity": "secret" if raw.get("isSecret") else "internal",
                    "request_kind": "question",
                }
            )

        existing = self.service.get_project_decision_by_request_item_id(
            project.id, item_id
        )
        if existing is not None and existing.status == "applied":
            return dict(existing.answer_payload or {"answers": {}})
        interaction = await self.service.create_question_interaction(
            project.id,
            None,
            1,
            "ACTIVE",
            "root_agent",
            "conversation",
            f"root:{item_id}",
            questions,
            executor_label=self._card_executor(project),
            request_item_id=item_id,
            requested_to="user",
            escalated_to_user=True,
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        pending = _PendingUserRequest(
            project.id,
            interaction.id,
            item_id,
            loop,
            future,
            _request_user_input_response,
        )
        with _PENDING_USER_REQUESTS_GUARD:
            _PENDING_USER_REQUESTS[interaction.id] = pending
        durable = self.store.ensure(project.id)
        self.store.set_turn(
            project.id,
            turn_id=durable.active_turn_id,
            status="waiting_user",
            reason=questions[0]["question"],
        )

        owner_eligible = not any(
            question["sensitivity"] == "secret" for question in questions
        )
        question_card_delivered = False
        progress_suspended = False
        if self.feishu_bridge is not None and project.feishu_chat_id:
            progress_suspended = await self._suspend_progress_for_interaction(
                project.id
            )
            card = build_question_batch_card(
                interaction.id,
                interaction.id,
                questions,
                "root_agent",
                "conversation",
                executor_label=interaction.executor_label,
                state="ROOT_AGENT_WAITING_USER",
                project_name=self._project_display_name(project),
                chat_id=project.feishu_chat_id,
                chat_type=project.feishu_chat_type,
            )
            try:
                await self._deliver_native_interaction_card(
                    interaction=interaction,
                    delivery={
                        "dedupe_key": f"root-question:{project.id}:{item_id}",
                        "recipient_id": project.feishu_chat_id,
                        "recipient_type": "chat_id",
                        "intent_type": "question",
                        "card": card,
                        "project_id": project.id,
                        "projection_key": f"question:{interaction.id}",
                        "subject_type": "question_interaction",
                        "subject_id": interaction.id,
                        "lifecycle_status": "pending",
                        "resulting_state": (
                            "owner_reviewing" if owner_eligible else "waiting_user"
                        ),
                    },
                )
            except (Exception, asyncio.CancelledError):
                if progress_suspended:
                    self._resume_progress_after_interaction(project.id)
                    progress_suspended = False
                if interaction.status == "pending":
                    interaction.status = "expired"
                    interaction.resolution_source = "card_delivery_interrupted"
                    self.session.add(interaction)
                    self.session.commit()
                with _PENDING_USER_REQUESTS_GUARD:
                    if _PENDING_USER_REQUESTS.get(interaction.id) is pending:
                        _PENDING_USER_REQUESTS.pop(interaction.id, None)
                raise
            else:
                question_card_delivered = True

        try:
            if future.done():
                return await future
            can_consult_owner = bool(
                question_card_delivered
                and owner_eligible
                and self.service.is_project_owner_enabled(project.id)
            )
            if can_consult_owner:
                self.store.set_turn(
                    project.id,
                    turn_id=durable.active_turn_id,
                    status="owner_reviewing",
                    reason=f"AI Project Owner 正在审阅：{questions[0]['question']}",
                )
                try:
                    owner_result = await self._project_owner_decide(project, questions)
                    if future.done():
                        return await future
                    owner_response = await self._apply_project_owner_decision(
                        project,
                        item_id,
                        questions,
                        owner_result,
                        interaction,
                    )
                    if owner_response is not None:
                        durable = self.store.ensure(project.id)
                        self.store.set_turn(
                            project.id,
                            turn_id=durable.active_turn_id,
                            status="running",
                        )
                        return owner_response
                    self.store.set_turn(
                        project.id,
                        turn_id=durable.active_turn_id,
                        status="waiting_user",
                        reason=questions[0]["question"],
                    )
                    # The native question already contains the unresolved
                    # choice. A deferred Owner answer adds no new judgment, so
                    # do not duplicate it as a second "AI decision" card.
                except Exception:
                    self.store.set_turn(
                        project.id,
                        turn_id=durable.active_turn_id,
                        status="waiting_user",
                        reason=questions[0]["question"],
                    )
                    logger.warning(
                        "Project Owner could not decide; preserving native user question",
                        exc_info=True,
                    )

            if not future.done():
                queue_wechat_reminder(
                    self.service, event_key=f"interaction:{interaction.id}",
                    project_id=project.id, interaction_id=interaction.id,
                )
            auto_resolution_ms = request.timeout_ms
            if isinstance(auto_resolution_ms, (int, float)):
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(future),
                        timeout=float(auto_resolution_ms) / 1000.0,
                    )
                except asyncio.TimeoutError:
                    for question in self.service.get_questions_for_interaction(
                        interaction.id
                    ):
                        if question.status == "pending":
                            await self.service.submit_question_answer(
                                question.id,
                                None,
                                None,
                                True,
                                request.timeout_actor,
                                answer_source="auto_resolution",
                                commit=False,
                            )
                    await self.service.resolve_question_interaction(
                        interaction.id,
                        commit=False,
                        resolution_source="auto_resolution",
                    )
                    if interaction.approval_id:
                        await self.service.respond_approval(
                            interaction.approval_id,
                            "auto_resolution",
                            request.timeout_actor,
                            commit=False,
                        )
                    self.session.commit()
                    durable = self.store.ensure(project.id)
                    self.store.set_turn(
                        project.id,
                        turn_id=durable.active_turn_id,
                        status="running",
                    )
                    if self.feishu_bridge is not None and project.feishu_chat_id:
                        recalled = False
                        if interaction.card_message_id:
                            try:
                                await self.feishu_bridge.delete_message(
                                    interaction.card_message_id
                                )
                                recalled = True
                            except Exception:
                                logger.warning(
                                    "Timed-out question card could not be recalled",
                                    exc_info=True,
                                )
                        self.service.upsert_card_projection(
                            projection_key=f"question:{interaction.id}",
                            project_id=project.id,
                            subject_type="question_interaction",
                            subject_id=interaction.id,
                            card_kind="question",
                            provider_message_id=interaction.card_message_id,
                            lifecycle_status=(
                                "recalled" if recalled else "closed_unrecalled"
                            ),
                            selected_action="auto_resolution",
                            resolved_by=request.timeout_actor,
                            resulting_state="running",
                        )
                        await deliver_card(
                            self.service,
                            self.feishu_bridge,
                            dedupe_key=f"root-question-timeout:{project.id}:{item_id}",
                            recipient_id=project.feishu_chat_id,
                            recipient_type="chat_id",
                            intent_type="question",
                            card=build_content_card(
                                f"[{self._project_display_name(project)}] 已继续",
                                "用户未在限定时间内回复；主助手将按最佳判断继续。",
                                color="orange",
                            ),
                            project_id=project.id,
                            projection_key=f"question:{interaction.id}:auto-resolution",
                            subject_type="question_resolution",
                            subject_id=interaction.id,
                            lifecycle_status="auto_resolved",
                            resolved_by=request.timeout_actor,
                            resulting_state="running",
                        )
                    return {"answers": {}}
            return await future
        finally:
            if progress_suspended:
                current_interaction = self.service.get_question_interaction(
                    interaction.id
                )
                if (
                    current_interaction is not None
                    and current_interaction.status != "pending"
                ):
                    self._resume_progress_after_interaction(project.id)
            with _PENDING_USER_REQUESTS_GUARD:
                current = _PENDING_USER_REQUESTS.get(interaction.id)
                if current is pending:
                    _PENDING_USER_REQUESTS.pop(interaction.id, None)

    def _stage_turn_report(
        self,
        project: Project,
        result: TurnResult,
        *,
        user_request: str,
        request_origin: str,
        parent_decision_id: str | None,
    ) -> list[NotificationOutbox]:
        """Stage every report page in the transaction that closes the turn."""

        project_name = self._project_display_name(project)
        if result.status == "completed" and result.final_message:
            title = f"[{project_name}] 本轮结果"
            color = "blue"
            prefix = f"root-result:{result.turn_id}"
            content = rewrite_project_file_links(
                sanitize_result_content(result.final_message), project, self.settings
            )
            state = self._progress.get(project.id)
            if state is not None and content.strip():
                collaboration = _collaboration_summary(state, final=True)
                if collaboration:
                    content = f"{content.rstrip()}\n\n{collaboration}"
        elif result.status == "failed":
            title = f"[{project_name}] 本轮未完成"
            color = "red"
            prefix = f"root-status:{result.turn_id}:report"
            label, _, _, _, detail, retry_summary = self._turn_status_details(result)
            content = label
            if detail:
                content += f"\n\n**失败原因**：{detail}"
            if retry_summary:
                content += f"\n\n**自动续跑**：{retry_summary}"
            state = self._progress.get(project.id)
            if state and any(step.status in {"conflict", "unconfirmed", "applied_changed"} or step.timed_out or step.retry_of
                             for step in state.agent_executions.values()):
                content += "\n\n" + _collaboration_summary(state, final=True)
            content += "\n\n项目仍保持可继续状态；任务未标记为完成。"
        else:
            return []

        if self.feishu_bridge is None or not project.feishu_chat_id:
            if color == "blue":
                self.service.enqueue_notification(
                    dedupe_key=prefix,
                    recipient_id=project.feishu_chat_id or project.id,
                    recipient_type="chat_id",
                    intent_type="report",
                    payload={"title": title, "content": content, "kind": "result"},
                    project_id=project.id,
                    commit=False,
                )
            else:
                self.service.record_project_history_report(
                    project.id, native_turn_id=result.turn_id,
                    title=title, content=content, report_ref=f"report:{result.turn_id}",
                    report_status="failed", fallback_user_request=user_request,
                    request_origin=request_origin, parent_decision_id=parent_decision_id,
                    commit=False,
                )
            return []

        chunks = split_markdown_sections(content) if color == "blue" else [content]
        footer = ([f"执行：{state.root_provider_name} · {state.root_model or '模型未报告'}"]
                  if state else [])
        notices = []
        for page, chunk in enumerate(chunks, start=1):
            key = f"{prefix}:{page}" if color == "blue" else prefix
            payload = {
                "card": build_content_card(title, chunk, page=page, total=len(chunks), color=color, footer=footer),
                "projection_key": key,
                "subject_type": "root_turn",
                "subject_id": result.turn_id,
                "lifecycle_status": result.status,
                "resulting_state": "idle",
                "root_result_page": page,
            }
            if page == len(chunks):
                payload["root_report"] = {
                    "title": title,
                    "content": content,
                    "last_page": chunk,
                    "footer": footer,
                    "total": len(chunks),
                    "color": color,
                    "user_request": user_request,
                    "request_origin": request_origin,
                    "parent_decision_id": parent_decision_id,
                }
            notices.append(self.service.enqueue_notification(
                dedupe_key=key,
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="report",
                payload=payload,
                project_id=project.id,
                commit=False,
            ))
        return notices

    async def _publish_final(
        self,
        project: Project,
        result: TurnResult,
        *,
        visible_request: str = "",
        request_origin: str = "human",
        parent_decision_id: str | None = None,
        reports: list[NotificationOutbox] | None = None,
    ) -> None:
        # Interrupted native turns may carry partial commentary. Only a
        # completed turn produces a success report.
        if result.status != "completed":
            return
        if reports is None:
            reports = self._stage_turn_report(
                project, result, user_request=visible_request,
                request_origin=request_origin, parent_decision_id=parent_decision_id,
            )
            self.session.commit()
        for notice in reports:
            try:
                if not await retry_notification(self.service, self.feishu_bridge, notice):
                    return
            except Exception:
                self.session.rollback()
                logger.warning("Root result card delivery failed", exc_info=True)
                return
        timing = self._turn_timings.get(project.id)
        if timing is not None:
            timing.mark_once("final_card")
        if not reports:
            return
        final_notice = reports[-1]
        try:
            review = reconcile_retried_root_report(
                self.service, final_notice, message_id=final_notice.provider_message_id,
            )
        except Exception:
            self.session.rollback()
            raise
        if review is not None:
            await self._schedule_delivered_report_review(project, review)

    async def _recover_failed_turn(
        self,
        project_id: str,
        exc: Exception,
        *,
        user_request: str | None = None,
        request_origin: str = "human",
        parent_decision_id: str | None = None,
    ) -> None:
        """Commit a failure and its delivery intent together with the idle state."""

        try:
            self.session.rollback()
        except Exception:
            logger.warning("Failed to roll back Root Agent Session", exc_info=True)
        try:
            with Session(self.bind) as recovery_session:
                service = ProjectService(
                    recovery_session, bot_account_id=self.service.bot_account_id
                )
                project = service.require_project(project_id)
                recovery_store = RootSessionStore(recovery_session)
                native_turn_id = recovery_store.ensure(project_id).active_turn_id
                error = redact_text(str(exc))[:1200]
                failure_id = generate_id("root-failure")
                history = notice = None
                if user_request is not None:
                    recovery_store.finish_provider_handoff(project_id, "failed", commit=False)
                    title = f"[{self._project_display_name(project)}] 本轮未完成"
                    visible_error = _compact_text(error, limit=1_200)
                    content = (
                        "项目助手未能完成本轮工作；项目未被标记为完成。"
                        "系统已记录错误，可以直接重试。"
                    )
                    if visible_error:
                        content += f"\n\n**错误信息**：{visible_error}"
                    report_key = f"{failure_id}:report"
                    history = service.record_project_history_report(
                        project_id,
                        native_turn_id=native_turn_id or "",
                        title=title,
                        content=content,
                        report_ref=report_key,
                        report_status="failed",
                        fallback_user_request=user_request,
                        request_origin=request_origin,
                        parent_decision_id=parent_decision_id,
                        commit=False,
                    )
                    if self.feishu_bridge is not None and project.feishu_chat_id:
                        notice = service.enqueue_notification(
                            dedupe_key=report_key,
                            recipient_id=project.feishu_chat_id,
                            recipient_type="chat_id",
                            intent_type="report",
                            payload={
                                "card": build_content_card(title, content, color="red"),
                                "projection_key": report_key,
                                "subject_type": "root_turn",
                                "subject_id": project_id,
                                "lifecycle_status": "failed",
                                "resulting_state": "idle",
                            },
                            project_id=project_id,
                            commit=False,
                        )
                recovery_session.add(EventLog(
                    project_id=project_id,
                    level="ERROR",
                    message="Root turn failed",
                    meta={
                        "error_type": type(exc).__name__,
                        "error": error,
                    },
                ))
                recovery_store.set_turn(
                    project_id,
                    turn_id=None,
                    status="idle",
                    error=error,
                    reason=f"Root Agent failed: {error}",
                )
                if history is not None:
                    try:
                        if (self._agent_config.get("demand_discovery") or {}).get(
                            "enabled", True
                        ):
                            propose_failed_round(
                                service,
                                project_id=project_id,
                                history=history,
                                error_text=visible_error,
                                enabled=demand_discovery_config(self._agent_config)["enabled"],
                            )
                    except Exception:
                        recovery_session.rollback()
                        logger.warning("Demand discovery failed to propose work item", exc_info=True)
                if notice is not None:
                    await self._publish_failure(project, service, failure_id, notice)
        except Exception:
            logger.error(
                "Failed to recover durable Root Agent state for %s",
                project_id,
                exc_info=True,
            )

    async def _publish_failure(
        self,
        project: Project,
        delivery_service: ProjectService,
        failure_id: str,
        notice: NotificationOutbox,
    ) -> None:
        try:
            self._update_progress(
                project.id,
                label="本轮未完成，已停止；可以直接重试",
                color="red",
                detail="",
            )
            state = self._progress.get(project.id)
            if state is not None:
                if state.projection_suspended:
                    self._resume_progress_after_interaction(project.id)
                state.status = "failed"
                _complete_progress_big_step(state, "failed")
            projection_key = (
                _progress_projection_key(project.id, state)
                if state is not None
                else f"root-agent:{project.id}:activity:{failure_id}:terminal"
            )
            projection = delivery_service.get_card_projection(projection_key)
            await deliver_card(
                delivery_service,
                self.feishu_bridge,
                dedupe_key=f"{failure_id}:progress",
                recipient_id=project.feishu_chat_id,
                recipient_type="chat_id",
                intent_type="progress",
                card=(
                    _render_progress_card(
                        f"[{self._project_display_name(project)}] 项目进展",
                        state,
                        color="red",
                    )
                    if state is not None
                    else build_content_card(
                        f"[{self._project_display_name(project)}] 项目进展",
                        "**当前进展**：本轮未完成，已停止；可以直接重试。",
                        color="red",
                    )
                ),
                project_id=project.id,
                update_message_id=(
                    projection.provider_message_id if projection is not None else None
                ),
                projection_key=projection_key,
                subject_type="root_agent",
                subject_id=project.id,
                lifecycle_status="failed",
                resulting_state="idle",
            )
        except Exception:
            delivery_service.session.rollback()
            logger.warning("Root failure progress projection failed", exc_info=True)
        try:
            await retry_notification(delivery_service, self.feishu_bridge, notice)
        except Exception:
            logger.warning("Root failure card delivery failed", exc_info=True)

    @staticmethod
    async def _release_root(project_id: str, root: ProjectLeadRuntime) -> None:
        # Keep ownership until shutdown is confirmed. A failed close must not
        # allow a subsequent request to create a second writer.
        while True:
            with _ROOT_THREADS_GUARD:
                handle = _ROOT_THREADS.get(project_id)
                if handle is None or handle.runtime is not root:
                    handle = None
                    break
                existing_close = handle.close_result
                stop = _ROOT_STOPS.get(project_id)
                if existing_close is None and stop is None:
                    handle.closing = True
                    handle.close_result = ConcurrentFuture()
                    break
            if existing_close is not None:
                if await asyncio.shield(asyncio.wrap_future(existing_close)):
                    return
                raise RuntimeError("Cannot confirm previous provider stopped")
            try:
                await asyncio.shield(asyncio.wrap_future(stop))
            except Exception:
                # The command caller receives its failure separately.
                pass
        try:
            if handle is None or handle.loop is asyncio.get_running_loop():
                await root.close()
            elif handle.loop.is_running():
                pending = asyncio.run_coroutine_threadsafe(root.close(), handle.loop)
                await asyncio.wrap_future(pending)
            else:
                raise RuntimeError("Cannot confirm previous provider stopped: its event loop is unavailable")
        except BaseException:
            if handle is not None:
                with _ROOT_THREADS_GUARD:
                    handle.close_result.set_result(False)
                    handle.close_result = None
            raise
        with _ROOT_THREADS_GUARD:
            if handle is not None:
                handle.close_result.set_result(True)
                if (
                    _ROOT_THREADS.get(project_id) is handle
                    and handle.shutdown_round_id is None
                    and project_id not in _PROJECT_RESETTING
                ):
                    _ROOT_THREADS.pop(project_id, None)

    @staticmethod
    def _project_display_name(project: Project) -> str:
        name = str(project.name or "").strip()
        if not name or "\n" in name:
            return "当前项目"
        if re.fullmatch(r"proj_\d{8}_\d{6}_[0-9a-f]{16}", name):
            return "当前项目"
        return name if len(name) <= 16 else f"{name[:16]}…"


def resolve_root_user_input(
    service: ProjectService,
    interaction_id: str,
) -> bool:
    """Return durable Feishu answers to the blocked native Codex request."""

    interaction = service.get_question_interaction(interaction_id)
    if interaction is None:
        return False
    item_id = str(interaction.request_item_id or "")
    if not item_id and interaction.approval_id:
        approval = service.session.get(Approval, interaction.approval_id)
        item_id = (
            str((approval.payload or {}).get("root_request_item_id") or "")
            if approval
            else ""
        )
    if not item_id:
        return False
    with _PENDING_USER_REQUESTS_GUARD:
        pending = _PENDING_USER_REQUESTS.get(interaction.id)
    if (
        pending is None
        or pending.project_id != interaction.project_id
        or pending.item_id != item_id
        or pending.interaction_id != interaction.id
    ):
        return False

    selected: dict[str, str] = {}
    for question in service.get_questions_for_interaction(interaction.id):
        answer = service.get_question_answer(question.id)
        if answer is None:
            continue
        # Native option labels are opaque identities. In-flight approvals may
        # contain whitespace at a display truncation boundary; preserve the
        # exact durable human selection when returning it to that request.
        value = str(answer.answer_label or answer.answer or "")
        selected[question.question_id] = value
    response = pending.response_builder(selected)

    def deliver() -> None:
        if not pending.future.done():
            pending.future.set_result(response)

    pending.loop.call_soon_threadsafe(deliver)
    store = RootSessionStore(service.session)
    durable = store.ensure(interaction.project_id)
    store.set_turn(
        interaction.project_id,
        turn_id=durable.active_turn_id,
        status="running",
    )
    return True


async def pause_root_progress_for_restart() -> set[str]:
    """Return projects whose owner loop could not confirm a pause in time."""
    current = asyncio.get_running_loop()
    with _ROOT_THREADS_GUARD:
        handles = list(_ROOT_THREADS.items())

    async def pause_owner(project_id, handle):
        if handle.engine is None:
            return
        if handle.loop is current:
            handle.engine._pause_progress_for_restart(project_id)
            return
        if not handle.loop.is_running():
            return project_id

        async def pause():
            handle.engine._pause_progress_for_restart(project_id)

        work = pause()
        try:
            ack = asyncio.run_coroutine_threadsafe(work, handle.loop)
        except RuntimeError:
            work.close()
            return project_id
        future = asyncio.wrap_future(ack)
        done, _ = await asyncio.wait({future}, timeout=2)
        if not done:
            future.cancel()
            return project_id
        if future.cancelled() or future.exception() is not None:
            return project_id

    skipped = {p for p in await asyncio.gather(*(pause_owner(*pair) for pair in handles)) if p}
    if skipped:
        logger.warning("Skipping restart forecast for %d unconfirmed progress pauses", len(skipped))
    return skipped


async def close_root_threads() -> None:
    """Stop active native turns, then close their transports during shutdown."""

    current = asyncio.get_running_loop()
    with _ROOT_THREADS_GUARD:
        handles = list(_ROOT_THREADS.items())
    async def interrupt_before_close(project_id: str, handle: _RootHandle) -> None:
        """Use Codex's terminal interrupt boundary before ending its process.

        Killing an app-server while its turn is live leaves the persisted Codex
        thread with an active writer.  A later ``thread/resume`` then cannot
        attach, so restart recovery repeatedly fails instead of recovering the
        user's work.  ``interrupt`` waits for Codex's terminal event; this
        bounded wrapper only falls back to close when that confirmation cannot
        arrive during shutdown.
        """

        async def interrupt_on_owner_loop() -> None:
            engine = handle.engine
            handoff = engine._turn_handoffs.get(project_id) if engine is not None else None
            turn_id = handle.runtime.active_turn_id
            delivery = None
            if engine is not None and (turn_id or (handoff and not handoff.is_set())):
                try:
                    with Session(engine.bind) as session:
                        row = RootSessionStore(session).ensure(project_id)
                        if row.status in {"running", "owner_reviewing", "waiting_user"}:
                            with _ROOT_THREADS_GUARD:
                                handle.shutdown_round_id = row.active_history_round_id
                            state = engine._progress.get(project_id)
                            if state and handle.shutdown_round_id and handle.shutdown_round_id != handle.stop_round_id:
                                # Drop only superseded snapshots. Let a post already
                                # in flight finish before the account transport closes.
                                engine._pause_progress_for_restart(project_id)
                                delivery = engine._progress_delivery_tasks.get(project_id)
                except Exception:
                    logger.warning(
                        "Could not capture active Root round before shutdown: %s",
                        project_id,
                        exc_info=True,
                    )
            with _ROOT_THREADS_GUARD:
                stop = _ROOT_STOPS.get(project_id)
            if stop is not None:
                try:
                    await asyncio.shield(asyncio.wrap_future(stop))
                except Exception:
                    logger.warning("Explicit Root stop failed during shutdown: %s", project_id)
                turn_id = handle.runtime.active_turn_id
            if turn_id and handle.close_result is None:
                await handle.runtime.interrupt(turn_id)
            if handoff is not None:
                # The provider reader can clear active_turn_id before the
                # Root coroutine has committed the result or continuation.
                await handoff.wait()
            if delivery and not delivery.done():
                await asyncio.wait({delivery}, timeout=2)

        try:
            if handle.loop is current:
                await asyncio.wait_for(interrupt_on_owner_loop(), timeout=20)
            elif handle.loop.is_running():
                pending = asyncio.run_coroutine_threadsafe(
                    interrupt_on_owner_loop(), handle.loop
                )
                await asyncio.wait_for(asyncio.wrap_future(pending), timeout=20)
            else:
                logger.warning(
                    "Cannot interrupt active Root turn before shutdown: event loop is unavailable"
                )
        except Exception:
            logger.warning(
                "Native Root turn did not confirm interruption before shutdown",
                exc_info=True,
            )

    # Do this before cancelling host tasks.  Their readers receive the native
    # terminal event that clears Codex's writer ownership.
    await asyncio.gather(
        *(interrupt_before_close(project_id, handle) for project_id, handle in handles),
        return_exceptions=True,
    )

    with _ROOT_TURN_TASKS_GUARD:
        turn_tasks = list(_ROOT_TURN_TASKS)
        _ROOT_TURN_TASKS.clear()
    with _ROOT_THREADS_GUARD:
        active_tasks = {task for tasks in _PROJECT_WORK.values() for task in tasks}
    for task in turn_tasks:
        if isinstance(task, asyncio.Task):
            active_tasks.add(task)
        else:
            # A cancelled thread-safe proxy is not evidence that the Task
            # exited. Its running Task is also registered in _PROJECT_WORK.
            task.cancel()
    tasks_by_loop: dict[asyncio.AbstractEventLoop, set[asyncio.Task[Any]]] = {}
    for task in active_tasks - {asyncio.current_task()}:
        tasks_by_loop.setdefault(task.get_loop(), set()).add(task)

    async def cancel_and_join(tasks: set[asyncio.Task[Any]]) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=10)
        if pending:
            logger.warning("%d Root host tasks did not stop before shutdown", len(pending))

    joins = []
    for loop, tasks in tasks_by_loop.items():
        if loop is current:
            joins.append(cancel_and_join(tasks))
        elif loop.is_running():
            pending = asyncio.run_coroutine_threadsafe(cancel_and_join(tasks), loop)
            joins.append(asyncio.wrap_future(pending))
    for result in await asyncio.gather(*joins, return_exceptions=True):
        if isinstance(result, BaseException):
            logger.warning("Could not join Root host tasks before shutdown", exc_info=result)

    for project_id, handle in handles:
        try:
            with _ROOT_THREADS_GUARD:
                still_owned = _ROOT_THREADS.get(project_id) is handle
            if still_owned:
                await RootAgentEngine._release_root(project_id, handle.runtime)
        except Exception:
            logger.warning("Failed to close root Agent thread", exc_info=True)
        try:
            with _ROOT_THREADS_GUARD:
                history_round_id = handle.shutdown_round_id
                if (
                    handle.engine is not None and history_round_id
                    and history_round_id != handle.stop_round_id
                ):
                    with Session(handle.engine.bind) as session:
                        RootSessionStore(session).mark_shutdown_interrupted_for_recovery(
                            project_id, history_round_id
                        )
        except Exception:
            logger.warning(
                "Could not queue interrupted Root turn for restart recovery: %s",
                project_id,
                exc_info=True,
            )
        finally:
            with _ROOT_THREADS_GUARD:
                if _ROOT_THREADS.get(project_id) is handle:
                    _ROOT_THREADS.pop(project_id, None)
                stop = _ROOT_STOPS.get(project_id)
            if stop is not None:
                try:
                    await asyncio.shield(asyncio.wrap_future(stop))
                except Exception:
                    logger.warning("Explicit Root stop failed during provider close: %s", project_id)

    with _PENDING_USER_REQUESTS_GUARD:
        pending_requests = list(_PENDING_USER_REQUESTS.values())
        _PENDING_USER_REQUESTS.clear()
    for pending in pending_requests:
        pending.loop.call_soon_threadsafe(pending.future.cancel)
