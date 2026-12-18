"""Common persistent coding agent lifecycle, events and host bindings."""
from __future__ import annotations

import asyncio
import inspect
import json
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar

from mac_system.agents.approval_adapter import ApprovalRequest, UserInputRequest

JsonObject = dict[str, Any]
ToolHandler = Callable[..., Awaitable[Any] | Any]
EventHandler = Callable[["AgentEvent"], Awaitable[None] | None]
ServerRequestHandler = Callable[[ApprovalRequest | UserInputRequest], Awaitable[JsonObject] | JsonObject]


@dataclass(frozen=True)
class NativeApprovalReply:
    is_pending: Callable[[], bool]
    send: Callable[
        [JsonObject, Callable[[Callable[[], None]], bool], Callable[[], None]],
        Awaitable[bool],
    ]


@dataclass(frozen=True)
class NativeApprovalHandler:
    on_request: ServerRequestHandler
    on_approval: Callable[[ApprovalRequest, NativeApprovalReply], Awaitable[JsonObject | None]]

    def __call__(self, request: ApprovalRequest | UserInputRequest) -> Awaitable[JsonObject] | JsonObject:
        return self.on_request(request)


async def write_native_approval(writer, write_to_transport, submit, confirm, timeout):
    """Hold the caller's pipe lock until this one-shot reply has drained."""
    low, high = writer.transport.get_write_buffer_limits()

    async def flush_and_confirm() -> None:
        # drain() surfaces deferred write errors. With both water
        # marks at zero it also waits for all buffered bytes.
        await asyncio.wait_for(writer.drain(), timeout)
        if writer.transport.get_write_buffer_size():
            raise OSError("Native approval response did not leave the write buffer")
        confirm()

    writer.transport.set_write_buffer_limits(high=0, low=0)
    try:
        if not submit(write_to_transport):
            return False
        sending = asyncio.create_task(flush_and_confirm())
        try:
            await asyncio.shield(sending)
        except asyncio.CancelledError:
            # The turn may end while drain is unwinding. Preserve
            # its transport outcome before the caller releases its
            # database session. Never retry the request.
            await sending
            raise
        return True
    finally:
        writer.transport.set_write_buffer_limits(high=high, low=low)


async def request_wire_approval(runtime, request: ApprovalRequest, once_message: JsonObject):
    """Kimi Wire and DSH ACP use the same JSON-RPC pipe and one-shot commit boundary."""
    handler = runtime.server_request_handler
    if not isinstance(handler, NativeApprovalHandler):
        return await runtime._host_request(replace(request, authorization=None))
    process = runtime._process

    def pending():
        return (process is not None and runtime._process is process and process.returncode is None
                and process.stdin is not None and not process.stdin.is_closing()
                and runtime.active_turn_id == request.turn_id)

    async def send(result, submit, confirm):
        if result != {"decision": "accept"}:
            return False
        data = (json.dumps({"jsonrpc": "2.0", **once_message}) + "\n").encode()
        async with runtime._write_lock:
            if not pending():
                return False
            writer = process.stdin
            return await write_native_approval(
                writer, lambda: writer.write(data), submit, confirm, runtime.request_timeout_seconds,
            )

    return await handler.on_approval(request, NativeApprovalReply(pending, send))


_HOST_RUNTIME_ENV_KEYS = {
    "CONDA_DEFAULT_ENV",
    "CONDA_PREFIX",
    "CONDA_PROMPT_MODIFIER",
    "PIP_PREFIX",
    "PIP_TARGET",
    "PYTHONHOME",
    "PYTHONPATH",
    "UV_ACTIVE",
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "VIRTUAL_ENV_PROMPT",
    "_OLD_VIRTUAL_PATH",
}


_SKILL_PATH = Path(__file__).with_name("skills") / "multi-agent" / "SKILL.md"
_DELEGATION_GUIDANCE = (
    "Full multi-agent skill (mac_system/agents/skills/multi-agent/SKILL.md)\n"
    + _SKILL_PATH.read_text(encoding="utf-8")
)


def _isolated_project_process_env(source: Mapping[str, str]) -> dict[str, str]:
    """Keep service credentials/network config but drop its Python runtime.

    Project Lead shell commands are children of the native runtime.
    If MAC itself was launched from its maintenance virtualenv, blindly
    inheriting that environment makes project-level ``python``, ``pip`` and
    ``uv run --active`` mutate MAC's own dependencies.  The project may still
    discover or create an environment inside its workspace normally.
    """

    result = {
        key: value
        for key, value in source.items()
        if key not in _HOST_RUNTIME_ENV_KEYS
    }
    virtual_env = str(
        source.get("VIRTUAL_ENV") or source.get("CONDA_PREFIX") or ""
    ).strip()
    path_value = str(source.get("PATH") or "")
    if virtual_env and path_value:
        runtime_bin = os.path.normcase(
            os.path.realpath(os.path.join(virtual_env, "bin"))
        )
        result["PATH"] = os.pathsep.join(
            entry
            for entry in path_value.split(os.pathsep)
            if not entry
            or os.path.normcase(os.path.realpath(entry)) != runtime_bin
        )
    return result


class TurnSuperseded(Exception):
    """The user superseded a pending input before the provider received it."""


class ProjectLeadRuntimeError(RuntimeError):
    """Base error exposed by every Project Lead runtime implementation."""

    # Only when a native terminal receipt and the host retry record both exist.
    exhausted_turn: TurnResult | None = None


@dataclass(frozen=True)
class DynamicTool:
    """One MAC extension offered to a coding agent."""

    name: str
    description: str
    input_schema: JsonObject
    handler: ToolHandler
    defer_loading: bool = False
    mcp_only: bool = False


class EventKind:
    """Stable MAC event keys shared with existing session history and cards."""

    TURN_STARTED = "turn/started"
    TURN_FINISHED = "turn/completed"
    ACTIVITY_STARTED = "item/started"
    ACTIVITY_FINISHED = "item/completed"
    MESSAGE_DELTA = "item/agentMessage/delta"
    USAGE = "thread/tokenUsage/updated"
    RETRY = "mac/continuationRetry"
    ERROR = "error"


@dataclass(frozen=True)
class AgentEvent:
    """Coding agent event projected to MAC storage and UI."""

    kind: str
    thread_id: str
    turn_id: str | None
    payload: JsonObject = field(default_factory=dict)


async def finish_cleanup(awaitable) -> None:
    """Drain owned work before propagating a cancellation of its caller."""
    cleanup = asyncio.ensure_future(awaitable)
    cancelled = None
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as exc:
            cancelled = exc
    cleanup.result()
    if cancelled is not None:
        raise cancelled


@dataclass(frozen=True)
class ToolContext:
    thread_id: str
    turn_id: str
    call_id: str
    tool_name: str
    # Background work belongs to the active caller, not the short MCP request.
    background_tasks: set[asyncio.Task] | None = field(default=None, compare=False, repr=False)

    def track(self, task: asyncio.Task) -> None:
        if self.background_tasks is not None:
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)


@dataclass(frozen=True)
class TurnResult:
    thread_id: str
    turn_id: str
    status: str
    final_message: str | None
    events: tuple[AgentEvent, ...]


@dataclass(frozen=True)
class ProjectLeadRuntimeContext:
    """Provider-neutral inputs required to host one persistent project Agent."""

    cwd: Path
    tools: tuple[DynamicTool, ...]
    event_handler: EventHandler | None = None
    server_request_handler: ServerRequestHandler | None = None
    # Optional per-project override for the provider's default model. Fixed
    # at native thread creation; changing it starts a new thread.
    lead_model: str | None = None
    # May be changed when resuming the same native conversation.
    multi_agent_mode: str | None = None


class ProjectLeadRuntime(ABC):
    """Stable contract between MAC and a persistent Project Lead backend.

    Provider implementations own their native conversation and tool protocol.
    MAC relies only on this lifecycle, so adding another Project Lead does not
    require changing the project execution loop.
    """

    provider_id: ClassVar[str]
    display_name: ClassVar[str]
    thread_id: str | None
    active_turn_id: str | None
    active_model: str | None
    event_handler: EventHandler | None
    server_request_handler: ServerRequestHandler | None
    # Bound only for the current host turn. Adapters may yield further
    # retries to an eligible backup, but never select or start it.
    handoff_available: Callable[[], bool] | None = None
    before_turn_start: Callable[[], None] | None = None

    def check_turn_start(self) -> None:
        """After transport waits, immediately before the first native submission."""
        check, self.before_turn_start = self.before_turn_start, None
        if check:
            check()

    async def _host_request(self, request: ApprovalRequest | UserInputRequest) -> JsonObject:
        if self.server_request_handler is None:
            raise ProjectLeadRuntimeError("No active MAC interaction handler")
        result = self.server_request_handler(request)
        return await result if inspect.isawaitable(result) else result

    async def publish_event(self, event: AgentEvent, events: list[AgentEvent]) -> None:
        events.append(event)
        if self.event_handler is not None:
            value = self.event_handler(event)
            if inspect.isawaitable(value):
                await value

    async def report_turn(self, events: list[AgentEvent], *, terminal: JsonObject | None = None) -> None:
        kind = EventKind.TURN_FINISHED if terminal is not None else EventKind.TURN_STARTED
        turn = terminal if terminal is not None else {"id": self.active_turn_id, "status": "inProgress"}
        await self.publish_event(AgentEvent(kind, self.thread_id, self.active_turn_id, {"turn": turn}), events)

    async def report_activity(self, events: list[AgentEvent], item: JsonObject, *, completed: bool) -> None:
        kind = EventKind.ACTIVITY_FINISHED if completed else EventKind.ACTIVITY_STARTED
        await self.publish_event(AgentEvent(kind, self.thread_id, self.active_turn_id, {"item": item}), events)

    async def report_text(self, events: list[AgentEvent], item_id: str, text: str) -> None:
        await self.publish_event(AgentEvent(
            EventKind.MESSAGE_DELTA, self.thread_id, self.active_turn_id, {"itemId": item_id, "delta": text}
        ), events)

    @abstractmethod
    def update_bindings(
        self,
        *,
        tools: list[DynamicTool],
        event_handler: EventHandler | None,
        server_request_handler: ServerRequestHandler | None,
    ) -> None:
        """Refresh MAC-owned tools and callbacks without replacing the thread."""

    @abstractmethod
    async def create_thread(self, *, session_start_source: str | None = None) -> str:
        """Create and attach a fresh native conversation."""

    @abstractmethod
    async def resume_thread(self, thread_id: str) -> str:
        """Attach an existing native conversation."""

    @abstractmethod
    async def run_turn(
        self, text: str, *, output_schema: JsonObject | None = None
    ) -> TurnResult:
        """Run one native turn and return its terminal projection.

        Continuation requests follow the adapter's native protocol.
        """

    async def probe_provider_reachable(self, timeout_seconds: float = 5.0) -> bool | None:
        """Best-effort probe of the provider's network path.

        ``False`` means the path is positively broken, so bounded continuation
        retries would only burn the wait budget; ``None`` means the runtime
        cannot decide and callers must keep the native retry plan unchanged.
        """

        return None

    @abstractmethod
    async def steer(self, turn_id: str | None, text: str) -> None:
        """Append user input to the currently active turn."""

    @abstractmethod
    async def interrupt(self, turn_id: str | None = None) -> bool:
        """Interrupt the active turn while preserving the conversation."""

    async def clean_background_terminals(self) -> None:
        """Stop provider-owned background terminals when the provider supports it."""

        return None

    @abstractmethod
    async def close(self) -> None:
        """Release the transport without deleting provider-owned history."""


ProjectLeadRuntimeBuilder = Callable[
    [ProjectLeadRuntimeContext], ProjectLeadRuntime
]


@dataclass(frozen=True)
class LeadCapabilities:
    """Only claim optional protocol features that the adapter implements."""

    persistent_tools: bool = False
    cumulative_usage: bool = False
    native_children: bool = False


_BASIC_CAPABILITIES = LeadCapabilities()


class ProjectLeadRuntimeRegistry:
    """Explicit composition point for Project Lead provider implementations."""

    def __init__(
        self,
        builders: Mapping[str, ProjectLeadRuntimeBuilder] | None = None,
        *,
        installed: Callable[[str], bool] | None = None,
    ) -> None:
        self._installed = installed
        self._builders: dict[str, ProjectLeadRuntimeBuilder] = {}
        self._mcp_leads: set[str] = set()
        self._names: dict[str, str] = {}
        self._capabilities: dict[str, LeadCapabilities] = {}
        for provider, builder in (builders or {}).items():
            self.register(provider, builder)

    def register(
        self, provider: str, builder: ProjectLeadRuntimeBuilder, *, mcp: bool = True,
        display_name: str | None = None, capabilities: LeadCapabilities = _BASIC_CAPABILITIES,
    ) -> None:
        provider_id = provider.strip()
        if not provider_id:
            raise ValueError("Project Lead provider id cannot be empty")
        if provider_id in self._builders:
            raise ValueError(f"Project Lead provider already registered: {provider_id}")
        self._builders[provider_id] = builder
        self._names[provider_id] = display_name or provider_id
        self._capabilities[provider_id] = capabilities
        if mcp:
            self._mcp_leads.add(provider_id)

    def supports_mcp(self, provider: str) -> bool:
        return provider in self._mcp_leads

    def display_name(self, provider: str) -> str:
        return self._names.get(provider, provider)

    def capabilities(self, provider: str) -> LeadCapabilities:
        return self._capabilities.get(provider, _BASIC_CAPABILITIES)

    def create(
        self, provider: str, context: ProjectLeadRuntimeContext
    ) -> ProjectLeadRuntime:
        try:
            builder = self._builders[provider]
        except KeyError as exc:
            available = ", ".join(sorted(self._builders)) or "none"
            raise ProjectLeadRuntimeError(
                f"Project Lead provider is not registered: {provider}; "
                f"available: {available}"
            ) from exc
        return builder(context)

    def available_providers(self) -> tuple[str, ...]:
        return tuple(sorted(self._builders))

    def handoff_providers(self) -> set[str]:
        """Only locally runnable sessions may shorten another assistant's recovery."""
        return {p for p in self._builders if self._installed is None or self._installed(p)}
