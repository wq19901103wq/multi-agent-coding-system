"""Persistence boundary for the native root thread and MAC extensions."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import delete, func, literal_column
from sqlmodel import Session, select, update

from mac_system.agents.adapters import worker_display
from mac_system.agents.lead_adapters import (
    ASYNC_CARD_PROVIDER, DEFAULT_LEAD_PROVIDER, HANDOFF_SOURCE, HANDOFF_TARGET,
)
from mac_system.agents.root_runtime import AgentEvent, EventKind, ToolContext
from mac_system.core.auto_recovery import PENDING_CONTINUATION
from mac_system.core.project_service import ProjectService, generate_id
from mac_system.models import (
    ASYNC_USER_INPUT_STAGE,
    AgentSession,
    Approval,
    RootAgentSession,
    DynamicToolCall,
    EventLog,
    NotificationOutbox,
    Project,
    ProjectDecision,
    ProjectHistoryRound,
    QuestionInteraction,
)


def _now() -> datetime:
    return datetime.utcnow()


# Persisted restart marker. Keep its original spelling for pending sessions.
SHUTDOWN_INTERRUPTED_ERROR = (
    "MAC service shutdown interrupted the native Codex turn"
)


def _restart_target(row: RootAgentSession) -> str | None:
    """An unbound takeover has a MAC identity until thread/start returns."""
    if row.native_thread_id:
        return row.native_thread_id
    handoff = row.provider_handoff or {}
    if (row.active_history_round_id and handoff.get("round_id") == row.active_history_round_id
            and handoff.get("status") == "pending" and handoff.get("to_provider") == row.provider
            and not handoff.get("to_thread_id")):
        return handoff["id"]
    return None


class RootSessionStore:
    """Small transactional API; it does not decide project workflow."""

    def __init__(self, session: Session, *, default_provider: str = DEFAULT_LEAD_PROVIDER):
        self.session = session
        self.default_provider = default_provider.strip() or DEFAULT_LEAD_PROVIDER

    def matches_async_card_thread(self, project_id: str, thread_id: str) -> bool:
        return self.session.exec(
            select(RootAgentSession.id).where(
                RootAgentSession.project_id == project_id,
                RootAgentSession.provider == ASYNC_CARD_PROVIDER,
                RootAgentSession.native_thread_id == thread_id,
            )
        ).first() is not None

    def settings_view(self, project: Project) -> RootAgentSession:
        """Reading command state must not create a session or pin its provider."""
        row = self.session.exec(select(RootAgentSession).where(
            RootAgentSession.project_id == project.id
        )).first()
        return row or RootAgentSession(
            project_id=project.id,
            provider=(project.context or {}).get("execution_provider") or self.default_provider,
        )

    def ensure(
        self, project_id: str, provider: str | None = None
    ) -> RootAgentSession:
        existing = self.session.exec(
            select(RootAgentSession).where(
                RootAgentSession.project_id == project_id
            )
        ).first()
        if existing is not None:
            return existing
        selected_provider = (provider or self.default_provider).strip() or self.default_provider
        row = RootAgentSession(
            id=generate_id("coord"),
            project_id=project_id,
            provider=selected_provider,
        )
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)
        return row

    def set_native_thread(self, project_id: str, native_thread_id: str) -> RootAgentSession:
        row = self.ensure(project_id)
        pending = row.provider_handoff or {}
        if not row.native_thread_id and pending and _restart_target(row):
            row.provider_handoff = {**pending, "to_thread_id": native_thread_id}
        row.native_thread_id = native_thread_id
        if row.active_history_round_id:
            history = self.session.get(
                ProjectHistoryRound, row.active_history_round_id
            )
            if history is not None:
                history.native_thread_id = native_thread_id
                history.updated_at = _now()
                self.session.add(history)
        self.session.add(row)
        return self.set_turn(project_id, turn_id=None, status="running" if row.active_history_round_id else "idle")

    def clear_native_thread(self, project_id: str) -> RootAgentSession:
        """Detach the project from its current native thread.

        This is only used by the explicit project-level ``/newthread`` control.
        The old native history remains on disk; MAC simply stops resuming it.
        """

        row = self.ensure(project_id)
        row.native_thread_id = None
        self.session.add(row)
        return self.set_turn(project_id, turn_id=None, status="idle")

    def switch_provider(self, project_id: str, provider: str, *, commit: bool = True) -> tuple[str, str]:
        """Allow other next-turn settings to commit with the provider change."""

        row = self.ensure(project_id)
        if row.status != "idle" or row.active_turn_id is not None or row.restart_recovery_pending:
            raise RuntimeError("当前项目仍在处理消息，不能直接替换运行中的会话。")
        previous = row.provider
        if previous == provider:
            return previous, provider
        old_thread_id = row.native_thread_id
        if row.provider_handoff:
            self.session.add(EventLog(
                project_id=project_id,
                level="INFO",
                message="Previous provider handoff archived by explicit user command",
                meta={"provider_handoff": dict(row.provider_handoff)},
            ))
        row.provider = provider
        row.native_thread_id = None
        row.provider_handoff = None
        row.restart_recovery_pending = False
        row.last_error = None
        row.updated_at = _now()
        project = self.session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project not found: {project_id}")
        context = {
            **(project.context or {}),
            "execution_provider": provider,
            "project_lead_provider": provider,
        }
        context.pop("quota_failover", None)
        project.context = context
        project.updated_at = _now()
        self.session.add(row)
        self.session.add(project)
        self.session.add(EventLog(
            project_id=project_id,
            level="INFO",
            message="Project Lead provider changed by explicit user command",
            meta={"from_provider": previous, "to_provider": provider,
                  "old_thread_id": old_thread_id},
        ))
        if commit:
            self.session.commit()
        return previous, provider

    def can_prepare_provider_handoff(
        self, project_id: str, *, provider: str,
    ) -> bool:
        row = self.ensure(project_id)
        handoff = row.provider_handoff
        if not handoff:
            return True
        return (
            row.provider == HANDOFF_SOURCE
            and provider == HANDOFF_TARGET
            and (
                handoff.get("to_provider") == HANDOFF_TARGET
                or (
                    handoff.get("from_provider") == HANDOFF_TARGET
                    and handoff.get("to_provider") == HANDOFF_SOURCE
                    and handoff.get("status") == "completed"
                )
            )
        )

    def prepare_provider_handoff(
        self, project_id: str, *, provider: str, thread_id: str,
        reason: str, public_context: str, quota_failover: dict | None = None,
    ) -> RootAgentSession:
        """Commit target identity + public handoff before starting its process.

        The caller must first stop the previous runtime and all its writers.
        The original provider/thread remain available for audit, never reused
        as a different provider's conversation identifier.
        """
        row = self.ensure(project_id)
        if row.provider_handoff:
            if not self.can_prepare_provider_handoff(project_id, provider=provider):
                raise ValueError("This project already has a provider handoff")
            # Returning to Codex is an explicit provider change, not an
            # automatic retry loop. Preserve the previous cycle for audit.
            self.session.add(EventLog(
                project_id=project_id, level="INFO",
                message=f"Previous provider handoff archived after return to {worker_display(row.provider)}",
                meta={"provider_handoff": dict(row.provider_handoff)},
            ))
        row.provider_handoff = {
            "id": generate_id("handoff"), "from_provider": row.provider,
            "from_thread_id": row.native_thread_id, "to_provider": provider,
            "to_thread_id": thread_id, "reason": reason,
            "public_context": public_context, "status": "pending",
        }
        row.provider = provider
        row.native_thread_id = thread_id
        row.active_turn_id = None
        row.status = "running"
        row.updated_at = _now()
        project = self.session.get(Project, project_id)
        # Commit both provider fields with the target thread. A restart
        # between those writes used to leave the old provider pinned.
        context = {**(project.context or {}), "project_lead_provider": provider}
        if context.get("execution_provider") or quota_failover:
            context["execution_provider"] = provider
        if quota_failover:
            context["quota_failover"] = quota_failover
            self.session.add(EventLog(
                project_id=project_id, level="WARNING", message="Temporary quota failover to Kimi",
                meta={**quota_failover, "to_provider": provider},
            ))
        project.context = context
        project.execution_status = "running"
        if row.active_history_round_id:
            history = self.session.get(ProjectHistoryRound, row.active_history_round_id)
            if history:
                history.native_thread_id = thread_id
                self.session.add(history)
        self.session.add(project)
        self.session.add(row)
        self.session.commit()
        return row

    def finish_provider_handoff(
        self, project_id: str, status: str, *, commit: bool = True,
    ) -> None:
        row = self.ensure(project_id)
        if (row.provider_handoff or {}).get("status") == "pending":
            row.provider_handoff = {**row.provider_handoff, "status": status}
            self.session.add(row)
            if status == "interrupted":
                self.session.exec(
                    update(NotificationOutbox)
                    .where(
                        NotificationOutbox.project_id == project_id,
                        NotificationOutbox.dedupe_key == f"provider-handoff:{row.provider_handoff['id']}",
                        NotificationOutbox.status.in_(["pending", "failed", "sending"]),
                    )
                    .values(status="cancelled", updated_at=_now())
                )
            if row.provider_handoff.get("restore"):
                row.provider_handoff = None
            if commit:
                self.session.commit()

    def set_turn(
        self,
        project_id: str,
        *,
        turn_id: str | None,
        status: str,
        error: str | None = None,
        reason: str | None = None,
        restart_recovery_pending: bool | None = None,
    ) -> RootAgentSession:
        """Persist the native turn and its user-facing Project projection atomically.

        ``RootAgentSession`` is the execution source of truth.  The Project fields
        are a denormalized UI/API projection and must never be updated separately
        for a native turn.
        """

        row = self.ensure(project_id)
        # turn/started is persisted in an independent event session. The
        # caller may still have a cached None, which would suppress the
        # terminal UPDATE and block an already saved provider switch.
        self.session.refresh(row, attribute_names=["active_turn_id", "status", "last_error"])
        row.active_turn_id = turn_id
        row.status = status
        row.last_error = error
        if restart_recovery_pending is not None:
            row.restart_recovery_pending = restart_recovery_pending
        row.updated_at = _now()
        project = self.session.get(Project, project_id)
        if project is None:
            raise ValueError(f"Project not found: {project_id}")
        # Native lifecycle events are projected through a short independent
        # Session. Refresh only the execution fields before assigning them so
        # this owning boundary cannot mistake a stale in-memory value for an
        # unchanged database value and skip the terminal UPDATE.
        self.session.refresh(
            project,
            attribute_names=[
                "execution_status",
                "waiting_reason",
                "waiting_since",
                "updated_at",
            ],
        )
        project.execution_status = status
        project.waiting_reason = reason
        project.waiting_since = _now() if status.startswith("waiting") else None
        project.updated_at = _now()
        self.session.add(row)
        self.session.add(project)
        self.session.commit()
        return row

    def begin_turn(
        self,
        project_id: str,
        *,
        user_request: str,
        actor_open_id: str | None = None,
        request_origin: str = "human",
        parent_decision_id: str | None = None,
        reply_context: dict[str, Any] | None = None,
        recovery_request: str | None = None,
        additional_instruction: dict[str, Any] | None = None,
    ) -> RootAgentSession:
        """Persist the request needed for safe restart recovery, then run."""

        row = self.ensure(project_id)
        history_service = ProjectService(self.session)
        active_history = (
            self.session.get(ProjectHistoryRound, row.active_history_round_id)
            if row.active_history_round_id
            else None
        )
        if (
            active_history is None
            or active_history.report_status != "pending"
            or request_origin != "system_recovery"
        ):
            # A graceful shutdown can close the public round before restart.
            # Only carry its jobs over for the queued recovery, never new input.
            previous = None
            if (request_origin == "system_recovery" and row.restart_recovery_pending
                    and not row.active_history_round_id and row.native_thread_id):
                previous = self.session.exec(
                    select(ProjectHistoryRound).where(ProjectHistoryRound.project_id == project_id)
                    .order_by(ProjectHistoryRound.sequence.desc()).limit(1)
                ).first()
            if active_history is not None and active_history.report_status == "pending":
                history_service.finish_unreported_project_history_round(
                    active_history.id
                )
            active_history = history_service.begin_project_history_round(
                project_id,
                user_request=user_request,
                actor_open_id=actor_open_id,
                request_origin=request_origin,
                parent_decision_id=parent_decision_id,
                reply_context=reply_context,
                native_thread_id=row.native_thread_id,
                commit=False,
            )
            row.active_history_round_id = active_history.id
            if (previous and previous.report_status == "interrupted"
                    and previous.native_thread_id in (None, row.native_thread_id)):
                for agent in self.session.exec(select(AgentSession).where(
                    AgentSession.project_id == project_id, AgentSession.root_agent_session_id == row.id,
                    AgentSession.result["resume"]["round"].as_string() == previous.id,
                    AgentSession.result["resume"]["thread"].as_string() == row.native_thread_id,
                )):
                    agent.result = {**agent.result, "resume": {**agent.result["resume"], "round": active_history.id}}
        if additional_instruction:
            history_service.append_project_history_instruction(
                active_history.id, **additional_instruction, commit=False,
            )
        if (
            row.last_user_request and request_origin != "owner_audit"
        ) or not row.last_user_request:
            row.last_user_request = (recovery_request or user_request).strip() or row.last_user_request
        if request_origin in {"human", "human_aligned"}:
            history_service.consume_user_choice(project_id, parent_decision_id)
        # Restart is a transport event. Preserve the original assignment's
        # thread restriction through successive interruptions.
        if additional_instruction or request_origin != "system_recovery" or row.last_request_origin != "task_continuation":
            row.last_request_origin = request_origin
        row.last_parent_decision_id = parent_decision_id
        row.restart_recovery_pending = False
        project_row = self.session.get(Project, project_id)
        self.consume_queued_request(project_row)
        if project_row is not None:
            self.clear_continuation(project_row)
            if (request_origin in {"human", "human_aligned"} and user_request.strip()
                    and (project_row.context or {}).get("auto_recovery_paused")):
                context = dict(project_row.context)
                context.pop("auto_recovery_paused")
                project_row.context = context
            project_row.updated_at = _now()
        self.session.add(row)
        if project_row is not None:
            self.session.add(project_row)
        # The recovery marker (or queued message) and running state must change
        # in the same commit, so another restart cannot lose the request.
        return self.set_turn(project_id, turn_id=None, status="running")

    def append_history_instruction(
        self,
        project_id: str,
        text: str,
        *,
        actor_open_id: str | None = None,
        origin: str = "human_steer",
        reply_context: dict[str, Any] | None = None,
    ) -> ProjectHistoryRound | None:
        row = self.ensure(project_id)
        if not row.active_history_round_id:
            return None
        return ProjectService(self.session).append_project_history_instruction(
            row.active_history_round_id,
            text,
            actor_open_id=actor_open_id,
            origin=origin,
            reply_context=reply_context,
        )

    def finish_active_history_round(
        self,
        project_id: str,
        *,
        status: str,
        native_turn_id: str | None = None,
        commit: bool = True,
    ) -> ProjectHistoryRound | None:
        """Close the active public history round at a known terminal boundary."""

        row = self.ensure(project_id)
        if not row.active_history_round_id:
            return None
        self.clear_continuation(self.session.get(Project, project_id))
        history = ProjectService(self.session).finish_unreported_project_history_round(
            row.active_history_round_id,
            status=status,
            commit=False,
        )
        if history is not None and native_turn_id:
            history.native_turn_id = native_turn_id
            self.session.add(history)
        row.active_history_round_id = None
        row.updated_at = _now()
        self.session.add(row)
        if commit:
            self.session.commit()
        return history

    @staticmethod
    def clear_continuation(project):
        if project and PENDING_CONTINUATION in (project.context or {}):
            context = dict(project.context)
            context.pop(PENDING_CONTINUATION)
            project.context = context
            if project.execution_status == "waiting_external":
                project.execution_status = "idle"
                project.waiting_reason = project.waiting_since = None

    def get_restart_recovery(
        self, project_id: str
    ) -> tuple[str, str, str, str | None] | None:
        """Return one startup recovery without clearing it prematurely.

        ``begin_turn`` clears the flag once the scheduled task actually owns
        the project lock. If the service exits between discovery and task
        startup, the next process can still recover it.
        """

        row = self.ensure(project_id)
        project = self.session.get(Project, project_id)
        request = str(row.last_user_request or "").strip()
        target = _restart_target(row)
        if (
            not row.restart_recovery_pending
            or not request
            or not target
            or project is None
            or project.status != "active"
            or (project.context or {}).get("runtime_reset_required")
            or (project.context or {}).get("auto_recovery_paused")
            or (row.last_request_origin == "task_continuation"
                and not ProjectService(self.session).claimed_task_active(project, row))
        ):
            return None
        return (
            target,
            request,
            row.last_request_origin or "human",
            row.last_parent_decision_id,
        )

    def pend_queued_request(
        self, project_id: str, user_request: str, *, scheduled_at: datetime | None = None
    ) -> bool:
        """Persist a scheduled-but-not-yet-run human request for recovery.

        ``schedule_root_turn`` runs tasks as in-memory asyncio coroutines;
        traffic scheduled this way that never reaches ``begin_turn`` (task
        cancelled, process restart) would otherwise vanish silently.  This
        records the request plus a timestamp so a later recovery scan can
        pick the project back up. A native turn is steered instead. An
        automatic remainder that hasn't reached the provider yields to input.
        """

        row = self.ensure(project_id)
        replacing_task = row.last_request_origin == "task_continuation" and (
            row.status == "running" or row.restart_recovery_pending
        )
        if row.active_turn_id is not None or (
            not replacing_task and (row.status != "idle" or row.restart_recovery_pending)
        ):
            return False
        request = str(user_request or "").strip()
        if not request:
            return False
        # A delayed writer must not undo an emergency cancellation, even
        # when the Feishu worker has already finished cleaning up.
        stamp = (scheduled_at or _now()).isoformat()
        result = self.session.execute(
            Project.__table__.update().where(
                Project.id == project_id,
                func.coalesce(func.json_extract(Project.context, "$.runtime_reset_required"), 0) == 0,
                func.coalesce(func.json_extract(Project.context, "$.auto_recovery_cancelled_at"), "") < stamp,
            ).values(
                context=func.json_set(
                    func.json_remove(Project.context, "$.auto_recovery_paused"),
                    "$.queued_user_request_ts", stamp,
                ),
                updated_at=_now(),
            )
        )
        if result.rowcount != 1:
            self.session.rollback()
            return False
        project = self.session.get(Project, project_id, populate_existing=True)
        if replacing_task or (project.context or {}).get(PENDING_CONTINUATION):
            self.finish_active_history_round(project_id, status="interrupted", commit=False)
        if replacing_task:
            row.status = "idle"
            row.restart_recovery_pending = False
            row.last_parent_decision_id = None
        row.last_user_request = request
        row.last_request_origin = "human"
        self.session.add(row)
        self.session.commit()
        return True

    @staticmethod
    def consume_queued_request(project: Project) -> None:
        """Clear the queued-request stamp once a turn actually began."""
        if project is None or not (project.context or {}).get("queued_user_request_ts"):
            return
        project.context = {
            **(project.context or {}),
            "queued_user_request_ts": None,
        }

    def mark_shutdown_interrupted_for_recovery(
        self,
        project_id: str,
        history_round_id: str,
        *,
        native_interruption_confirmed: bool = False,
    ) -> bool:
        """Remember a gracefully interrupted turn after its terminal event.

        Shutdown first asks the native runtime to interrupt. That can either
        close the history round (``interrupted``) before startup recovery
        scans it, or leave the round open and the Root session idle when the
        host task is cancelled between the interrupt and the terminal write;
        both states need one safe continuation after restart.
        """

        row = self.ensure(project_id)
        project = self.session.get(Project, project_id)
        history = self.session.get(ProjectHistoryRound, history_round_id)
        latest_history = self.session.exec(
            select(ProjectHistoryRound)
            .where(ProjectHistoryRound.project_id == project_id)
            .order_by(ProjectHistoryRound.sequence.desc())
            .limit(1)
        ).first()
        if (
            project is None
            or project.status != "active"
            or history is None
            or history.project_id != project_id
            or latest_history is None
            or latest_history.id != history_round_id
            or not _restart_target(row)
            or not str(row.last_user_request or "").strip()
        ):
            return False
        gracefully_closed = (
            row.status == "idle"
            and row.active_history_round_id is None
            and history.report_status == "interrupted"
        )
        round_still_open = (
            row.active_history_round_id == history_round_id
            and history.report_status == "pending"
            and (
                row.status in {"running", "idle"}
                or (
                    native_interruption_confirmed
                    and row.status in {"waiting_user", "owner_reviewing"}
                )
            )
        )
        if not (gracefully_closed or round_still_open):
            return False
        row.restart_recovery_pending = True
        row.updated_at = _now()
        self.session.add(row)
        self.session.commit()
        return True

    def append_event(self, project_id: str, event: AgentEvent) -> int:
        row = self.ensure(project_id)
        row.event_cursor += 1
        row.updated_at = _now()
        self.session.add(row)
        self.session.add(
            EventLog(
                project_id=project_id,
                level="INFO",
                message=f"Root Agent event: {event.kind}",
                meta={
                    "profile_type": "root_agent_event",
                    "root_agent_session_id": row.id,
                    "event_cursor": row.event_cursor,
                    "thread_id": event.thread_id,
                    "turn_id": event.turn_id,
                    "kind": event.kind,
                    "payload": event.payload,
                },
            )
        )
        self.session.commit()
        return row.event_cursor

    async def execute_tool_once(
        self,
        project_id: str,
        context: ToolContext,
        arguments: dict[str, Any],
        executor: Callable[[str], Any],
    ) -> Any:
        """Persist before side effects and replay a completed result by call id."""
        root = self.ensure(project_id)
        existing = self.session.exec(
            select(DynamicToolCall).where(
                DynamicToolCall.native_thread_id == context.thread_id,
                DynamicToolCall.native_turn_id == context.turn_id,
                DynamicToolCall.native_call_id == context.call_id,
            )
        ).first()
        if existing is not None and existing.status == "completed":
            return existing.result.get("value")
        if existing is None:
            existing = DynamicToolCall(
                id=generate_id("ctool"),
                project_id=project_id,
                root_agent_session_id=root.id,
                native_thread_id=context.thread_id,
                native_turn_id=context.turn_id,
                native_call_id=context.call_id,
                tool_name=context.tool_name,
                arguments=arguments,
                status="running",
            )
            self.session.add(existing)
            self.session.commit()
        else:
            existing.status = "running"
            existing.updated_at = _now()
            self.session.add(existing)
            self.session.commit()

        try:
            value = executor(existing.id)
            if hasattr(value, "__await__"):
                value = await value
        except (Exception, asyncio.CancelledError) as exc:
            existing.status = "failed"
            existing.error_message = str(exc) or "Cancelled"
            existing.updated_at = _now()
            self.session.add(existing)
            self.session.commit()
            raise
        existing.status = "completed"
        existing.result = {"value": value}
        existing.error_message = None
        existing.updated_at = _now()
        self.session.add(existing)
        self.session.commit()
        return value

    def get_agent(self, project_id: str, task_name: str) -> AgentSession | None:
        return self.session.exec(
            select(AgentSession).where(
                AgentSession.project_id == project_id,
                AgentSession.task_name == task_name,
            )
        ).first()

    def list_agents(self, project_id: str) -> list[AgentSession]:
        return list(
            self.session.exec(
                select(AgentSession)
                .where(AgentSession.project_id == project_id)
                .order_by(AgentSession.created_at)
            ).all()
        )

    def provider_metrics(
        self,
        routes: set[tuple[str, str, str]],
        *,
        sample_limit: int = 20,
    ) -> dict[tuple[str, str, str], dict[str, float | int]]:
        """Aggregate recent outcomes independently for each provider route."""
        metrics: dict[tuple[str, str, str], dict[str, float | int]] = {}
        for provider, cloud, model in routes:
            # Never load messages or full patches for a directory lookup.
            rows = self.session.exec(
                select(
                    AgentSession.status, AgentSession.created_at, AgentSession.updated_at,
                    AgentSession.result["execution_success"].as_boolean().label("executed"),
                    func.json_array_length(AgentSession.result, "$.tool_calls").label("tools"),
                    func.json_extract(AgentSession.result, "$.cost.estimated_cost_usd").label("cost"),
                )
                .where(
                    AgentSession.provider == provider,
                    AgentSession.status.in_(("completed", "failed", "conflict")),
                    AgentSession.result["cloud"].as_string() == cloud,
                    AgentSession.result["model"].as_string() == model,
                )
                .order_by(AgentSession.created_at.desc(), AgentSession.id.desc())
                .limit(max(0, sample_limit))
            ).all()
            if not rows:
                metrics[(provider, cloud, model)] = {"sample_count": 0}
                continue

            durations = [
                max(0.0, (row.updated_at - row.created_at).total_seconds())
                for row in rows
            ]
            costs = [row.cost for row in rows if isinstance(row.cost, (int, float))]
            metric: dict[str, float | int] = {
                "sample_count": len(rows),
                "completed_count": sum(row.status == "completed" for row in rows),
                "execution_completed_count": sum(
                    row.executed if row.executed is not None else row.status == "completed"
                    for row in rows
                ),
                "average_duration_seconds": round(sum(durations) / len(rows), 1),
                "average_tool_calls": round(sum(row.tools or 0 for row in rows) / len(rows), 1),
            }
            if costs:
                metric["average_cost_usd"] = round(sum(costs) / len(costs), 4)
                metric["cost_sample_count"] = len(costs)
            metrics[(provider, cloud, model)] = metric
        return metrics

    def create_agent(
        self,
        project_id: str,
        *,
        task_name: str,
        provider: str,
        access: str,
        objective: str,
        tool_call_id: str,
        selection_reason: str | None = None,
    ) -> AgentSession:
        existing = self.get_agent(project_id, task_name)
        if existing is not None:
            raise ValueError(
                f"external agent task name already exists: {task_name}"
            )
        root = self.ensure(project_id)
        row = AgentSession(
            id=generate_id("agent"),
            project_id=project_id,
            root_agent_session_id=root.id,
            task_name=task_name,
            provider=provider,
            access=access,
            objective=objective,
            status="pending",
            result={
                "spawn_tool_call_id": tool_call_id,
                "selection_reason": selection_reason,
            },
        )
        self.session.add(row)
        self.session.commit()
        self.session.refresh(row)
        return row

    def update_agent(
        self,
        row: AgentSession,
        *,
        status: str,
        latest_message: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> AgentSession:
        row.status = status
        row.latest_message = latest_message
        if result is not None:
            row.result = result
        row.updated_at = _now()
        self.session.add(row)
        self.session.commit()
        return row


def recover_interrupted_native_turns(session: Session) -> list[str]:
    """Reconcile every native runtime projection after process startup.

    Native thread ids remain resumable, but an in-flight turn and its server
    requests belong to the app-server process that owned them. On MAC process
    startup there cannot be a live owner for rows marked running, waiting, or
    resolving. Project, session, approval, and question projections are all
    normalized from that single fact, including stale rows left by older MAC
    versions that already marked the Root session idle.
    """

    changed_projects: set[str] = set()
    roots = list(session.exec(select(RootAgentSession)).all())
    root_by_project = {row.project_id: row for row in roots}
    for row in roots:
        project = session.get(Project, row.project_id)
        if project is not None and (project.context or {}).get("runtime_reset_required"):
            row.restart_recovery_pending = False
            row.status = "resetting"
            session.add(row)
            continue
        active_history = (
            session.get(ProjectHistoryRound, row.active_history_round_id)
            if row.active_history_round_id
            else None
        )
        has_pending_history = bool(
            active_history is not None
            and active_history.report_status == "pending"
        )
        was_interrupted = (
            row.status in {"running", "owner_reviewing", "waiting_user"}
            or row.last_error == SHUTDOWN_INTERRUPTED_ERROR
            # A transport can fail before turn/start and leave the project
            # idle with an open history round. After process restart no old
            # writer survives, so this unfinished request needs one safe
            # continuation rather than remaining silently pending forever.
            or (
                row.status == "idle"
                and has_pending_history
                and bool(row.last_error)
            )
        )
        if was_interrupted:
            if (
                _restart_target(row)
                and str(row.last_user_request or "").strip()
                and (has_pending_history or row.restart_recovery_pending)
                and (project is None or project.status == "active")
            ):
                row.restart_recovery_pending = True
            else:
                row.restart_recovery_pending = False
            row.status = "idle"
            row.active_turn_id = None
            row.last_error = (
                f"Previous native {worker_display(row.provider)} turn was interrupted by service restart"
            )
            row.updated_at = _now()
            session.add(row)
            changed_projects.add(row.project_id)
        elif row.restart_recovery_pending:
            # Graceful shutdown already emitted turn/completed(interrupted)
            # and projected idle, but still owes one safe continuation.
            changed_projects.add(row.project_id)
        if (row.restart_recovery_pending and row.last_request_origin == "task_continuation"
                and project and not ProjectService(session).claimed_task_active(project, row)):
            row.restart_recovery_pending = False
            RootSessionStore(session).finish_active_history_round(row.project_id, status="interrupted", commit=False)
            session.add(row)

    for project in session.exec(select(Project)).all():
        root = root_by_project.get(project.id)
        has_live_projection = bool(
            root is not None
            and root.status in {"running", "owner_reviewing", "waiting_user"}
        )
        if (
            project.execution_status in {"running", "owner_reviewing", "waiting_user"}
            and not has_live_projection
        ):
            project.execution_status = "idle"
            project.waiting_reason = None
            project.waiting_since = None
            project.updated_at = _now()
            session.add(project)
            changed_projects.add(project.id)

    orphaned_interactions = list(
        session.exec(
            select(QuestionInteraction).where(
                QuestionInteraction.status.in_(("pending", "resolving")),
                QuestionInteraction.agent == "root_agent",
            )
        ).all()
    )
    for interaction in orphaned_interactions:
        root = root_by_project.get(interaction.project_id)
        if interaction.stage == ASYNC_USER_INPUT_STAGE:
            if (
                root is not None
                and root.provider == ASYNC_CARD_PROVIDER
                and root.native_thread_id == interaction.batch_key
            ):
                if interaction.status == "resolving":
                    # The reservation was committed before the atomic answer write.
                    interaction.status = "pending"
                    interaction.resolution_source = None
                    session.add(interaction)
                    changed_projects.add(interaction.project_id)
                continue
        elif root is not None and root.status == "waiting_user":
            continue
        interaction.status = "expired"
        interaction.resolution_source = "native_turn_interrupted"
        interaction.answered_at = _now()
        session.add(interaction)
        changed_projects.add(interaction.project_id)

    for approval in session.exec(
        select(Approval).where(
            Approval.status == "pending",
            Approval.state == "ROOT_AGENT_WAITING_USER",
        )
    ).all():
        root = root_by_project.get(approval.project_id)
        if root is not None and root.status == "waiting_user":
            continue
        approval.status = "expired"
        approval.response = "native_turn_interrupted"
        approval.responded_by = "system"
        approval.responded_at = _now()
        session.add(approval)
        changed_projects.add(approval.project_id)

    for decision in session.exec(
        select(ProjectDecision).where(ProjectDecision.status == "applying")
    ).all():
        decision.status = "application_failed"
        decision.updated_at = _now()
        session.add(decision)
        changed_projects.add(decision.project_id)

    # A click may have committed just before the process died. Transfer it
    # once to the existing restart request, never to an Owner dispatch.
    for choice in session.exec(select(ProjectDecision).where(
        ProjectDecision.status == "resolved_by_user", ProjectDecision.execution_status == "user_queued",
    ).order_by(ProjectDecision.overridden_at, ProjectDecision.id)):
        root = root_by_project.get(choice.project_id)
        project = session.get(Project, choice.project_id)
        queued = (choice.answer_payload or {}).get("queued_user_input") or {}
        context = (project.context or {}) if project else {}
        choice.answer_payload = {k: v for k, v in choice.answer_payload.items() if k != "queued_user_input"}
        choice.execution_status = "cancelled"
        changed_projects.add(choice.project_id)
        if (not root or not project or project.status != "active" or not queued.get("text")
                or not choice.overridden_at or not choice.user_override
                or context.get("runtime_reset_required") or context.get("auto_recovery_paused")
                or context.get("auto_recovery_cancelled_at", "") >= choice.overridden_at.isoformat()
                or queued.get("binding") != [project.bot_account_id, project.feishu_chat_id,
                                             project.workspace_path, root.native_thread_id]):
            continue
        request = queued["text"]
        if root.last_request_origin == "task_continuation":
            RootSessionStore(session).finish_active_history_round(project.id, status="interrupted", commit=False)
        elif root.restart_recovery_pending or context.get("queued_user_request_ts"):
            prior = root.last_user_request or ""
            if prior and prior != request:
                request = prior + "\n\n用户已提交的补充选择（请先核对是否已处理）：\n" + request
        root.last_user_request = request
        root.last_request_origin = "human"
        root.last_parent_decision_id = choice.id
        if _restart_target(root):
            root.restart_recovery_pending = True
        else:
            project.context = {**context, "queued_user_request_ts": choice.overridden_at.isoformat()}
        choice.execution_status = "submitted"

    if changed_projects:
        session.commit()
    return sorted(changed_projects)


def recover_interrupted_external_agents(session: Session) -> list[str]:
    """Close provider rows whose owning MAC process no longer exists.

    External coding-agent processes are children of the MAC service and cannot
    survive a service restart as resumable work. Leaving their durable rows in
    ``pending`` or ``running`` makes the mobile UI advertise work that has no
    owner, so startup records the interruption explicitly.
    """

    rows = list(
        session.exec(
            select(AgentSession).where(
                AgentSession.status.in_(("pending", "running"))
            )
        ).all()
    )
    if not rows:
        return []
    message = "External provider execution was interrupted by MAC service restart"
    for row in rows:
        row.status = "failed"
        result = dict(row.result or {})
        if result.pop("pending_check", None):
            result.update(success=False, integration="interrupted")
            row.latest_message = "服务重启中断了冲突检查，应用情况待核对"
        else:
            row.latest_message = message
        row.result = {**result, "error": row.latest_message, "interrupted": True}
        row.updated_at = _now()
        session.add(row)
    session.commit()
    return [row.id for row in rows]


def prune_redundant_native_event_snapshots(
    session: Session,
    *,
    project_id: str | None = None,
) -> dict[str, int]:
    """Compact MAC observability snapshots that the agent already persists.

    Native command output deltas and diff streams are transient UI input and
    must not become a second rollout store. For cumulative token counters only
    the newest row per native thread is needed as the next turn's baseline;
    per-turn usage is already stored in compact performance profiles.
    """

    native_event = (
        func.json_extract(EventLog.meta, literal_column("'$.profile_type'"))
        == "root_agent_event"
    )
    event_kind = func.json_extract(EventLog.meta, literal_column("'$.kind'"))
    thread_id = func.json_extract(EventLog.meta, literal_column("'$.thread_id'"))
    verbose_kinds = (
        "item/commandExecution/outputDelta",
        "turn/diff/updated",
    )
    verbose_query = delete(EventLog).where(native_event, event_kind.in_(verbose_kinds))
    token_query = (
        select(EventLog.id, EventLog.project_id, thread_id)
        .where(native_event, event_kind == EventKind.USAGE)
        .order_by(EventLog.project_id, thread_id, EventLog.created_at.desc(), EventLog.id.desc())
    )
    if project_id is not None:
        verbose_query = verbose_query.where(EventLog.project_id == project_id)
        token_query = token_query.where(EventLog.project_id == project_id)
    removed_verbose = session.exec(
        verbose_query.execution_options(synchronize_session=False)
    ).rowcount
    removed_tokens = 0
    previous_group: tuple[str, str] | None = None
    duplicate_ids: list[int] = []
    for event_id, event_project_id, event_thread_id in session.exec(token_query):
        group = (event_project_id, str(event_thread_id or "").strip())
        if not group[1]:
            continue
        if group == previous_group:
            duplicate_ids.append(event_id)
        else:
            previous_group = group
    for start in range(0, len(duplicate_ids), 500):
        batch = duplicate_ids[start:start + 500]
        removed_tokens += session.exec(
            delete(EventLog)
            .where(EventLog.id.in_(batch))
            .execution_options(synchronize_session=False)
        ).rowcount
    if removed_verbose or removed_tokens:
        session.commit()
    return {
        "verbose_events": removed_verbose,
        "token_snapshots": removed_tokens,
    }
