import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import signal
import shutil
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

import psutil
from jsonschema import RefResolver
from jsonschema.validators import validator_for

from mac_system.agents import verification_shell
from mac_system.utils.redaction import redact_secrets, redact_text

logger = logging.getLogger(__name__)


def normalize_optional_nulls(
    output: dict[str, Any], output_schema: Path | dict[str, Any]
) -> dict[str, Any]:
    """Omit nulls only where the schema declares an optional non-null field.

    Model providers commonly serialize an absent optional value as ``null``.
    JSON Schema distinguishes that from omission, but retrying a full Agent
    turn for this representation-only difference is wasteful. Required fields,
    unknown fields, and fields whose schema accepts null remain untouched and
    therefore still fail or pass through the normal validator.
    """
    try:
        root = (
            output_schema
            if isinstance(output_schema, dict)
            else json.loads(output_schema.read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError):
        return output

    def allows_null(schema: Any) -> bool:
        if not isinstance(schema, dict):
            return False
        schema_type = schema.get("type")
        if schema_type == "null" or (
            isinstance(schema_type, list) and "null" in schema_type
        ):
            return True
        if schema.get("const", object()) is None:
            return True
        if None in (schema.get("enum") or []):
            return True
        return any(
            allows_null(candidate)
            for keyword in ("anyOf", "oneOf")
            for candidate in (schema.get(keyword) or [])
        )

    def visit(value: Any, schema: Any) -> Any:
        if not isinstance(schema, dict):
            return value
        if isinstance(value, dict):
            properties = schema.get("properties") or {}
            required = set(schema.get("required") or [])
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                property_schema = properties.get(key)
                if (
                    item is None
                    and key not in required
                    and isinstance(property_schema, dict)
                    and not allows_null(property_schema)
                ):
                    continue
                normalized[key] = visit(item, property_schema)
            return normalized
        if isinstance(value, list):
            item_schema = schema.get("items")
            return [visit(item, item_schema) for item in value]
        return value

    normalized = visit(output, root)
    return normalized if isinstance(normalized, dict) else output


def validate_agent_output(
    output: dict[str, Any], output_schema: Path
) -> str | None:
    """Return a compact contract error, or ``None`` for a valid output."""
    try:
        schema = json.loads(output_schema.read_text(encoding="utf-8"))
        validator_cls = validator_for(schema)
        validator_cls.check_schema(schema)
        schema_store: dict[str, Any] = {}
        for sibling in output_schema.resolve().parent.glob("*.json"):
            try:
                candidate = json.loads(sibling.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            schema_store[sibling.resolve().as_uri()] = candidate
            schema_store[sibling.name] = candidate
            if candidate.get("$id"):
                schema_store[str(candidate["$id"])] = candidate
        resolver = RefResolver(
            base_uri=output_schema.resolve().parent.as_uri() + "/",
            referrer=schema,
            store=schema_store,
        )
        errors = sorted(
            validator_cls(schema, resolver=resolver).iter_errors(output),
            key=lambda item: list(item.absolute_path),
        )
    except Exception as exc:
        return f"unable to validate output schema {output_schema}: {exc}"
    if not errors:
        return None
    # Return a bounded set instead of only the first error.  A model otherwise
    # sees that an alias is forbidden but not which canonical required fields
    # are missing, and has to guess a second invalid shape on retry.
    messages: list[str] = []
    for error in errors:
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        message = f"schema violation at {location}: {error.message}"
        if message not in messages:
            messages.append(message)
        if len(messages) >= 8:
            break
    return "; ".join(messages)


def strip_ansi(text: str) -> str:
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_escape.sub("", text)


def scan_output_files(worktree: Path) -> list[Path]:
    files: list[Path] = []
    for path in worktree.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(worktree)
        parts = rel.parts
        if parts and parts[0] in (".git", ".mac"):
            continue
        files.append(rel)
    return files


def parse_json_output(text: str) -> dict[str, Any] | None:
    """Parse a provider result into one JSON object, or ``None``.

    Provider CLIs emit the single requested JSON object either directly, inside
    a result envelope, or wrapped in a short Markdown fence/preface.  All workers and the Owner use the same parser.
    """
    text = text.strip()
    if not text:
        return None
    # Try to unwrap a Claude Code result envelope first.
    try:
        envelope = json.loads(text)
    except json.JSONDecodeError:
        envelope = None
    if isinstance(envelope, dict):
        if envelope.get("type") == "result" and isinstance(envelope.get("result"), str):
            try:
                return json.loads(envelope["result"])
            except json.JSONDecodeError:
                return None
        return envelope
    # Models occasionally wrap the one protocol object in a short preface
    # and/or a Markdown fence. Decode from each object boundary and allow a
    # harmless suffix instead of requiring the entire remainder to be JSON.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            parsed, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def try_parse_json(text: str) -> dict[str, Any] | None:
    """Decode one JSONL event line, requiring a JSON object."""
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def summarize_tool_input(block: dict[str, Any]) -> dict[str, Any]:
    """Return progress-safe metadata without embedding artifact contents."""
    name = block.get("name")
    value = block.get("input")
    if not isinstance(value, dict):
        return {}
    if name in ("write_file", "mcp__mac__write_file"):
        content = value.get("content", "")
        return {"path": value.get("path"), "content_length": len(content) if isinstance(content, str) else None}
    if name in ("delegate_tasks", "mcp__mac__delegate_tasks", "verify_shell", "mcp__mac__verify_shell"):
        return {}
    if name == "Write":
        content = value.get("content", "")
        return {
            "file_path": value.get("file_path"),
            "content_length": len(content) if isinstance(content, str) else None,
        }
    if name == "Edit":
        old = value.get("old_string", "")
        new = value.get("new_string", "")
        return {
            "file_path": value.get("file_path"),
            "old_length": len(old) if isinstance(old, str) else None,
            "new_length": len(new) if isinstance(new, str) else None,
            "replace_all": bool(value.get("replace_all", False)),
        }
    if name == "Bash":
        return {"command": str(value.get("command", ""))[:200]}
    summary: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, str):
            summary[key] = item[:200]
        elif isinstance(item, (int, float, bool)) or item is None:
            summary[key] = item
    return summary


# Runtime instances are intentionally short-lived: API requests and Feishu
# events each construct their own orchestrator/runtime.  Cancellation must
# therefore use a process registry shared by all instances in this process.
_ACTIVE_PROCESS_LOCK = threading.Lock()
_ACTIVE_PROCESSES: dict[str, asyncio.subprocess.Process] = {}
_CANCELLED_TASK_IDS: set[str] = set()
_STREAM_READER_LIMIT = 16 * 1024 * 1024


class _DetachedToolProcessGuard:
    """Track and reap tool process groups spawned outside the CLI group.

    Claude Code starts Bash tools in a new session. Consequently killing the
    Claude process group does not kill a timed-out command: it becomes an
    orphan and a later model turn can launch a duplicate. Track every detached
    descendant while ancestry is still observable, enforce a wall-clock limit,
    and reap all recorded groups when the Agent turn ends.
    """

    def __init__(
        self,
        owner_pid: int,
        max_age_seconds: float,
        max_total_active_seconds: float | None = None,
    ):
        self.owner_pid = owner_pid
        self.max_age_seconds = max_age_seconds
        self.max_total_active_seconds = max_total_active_seconds
        self._first_seen: dict[int, float] = {}
        self._charged_until: dict[int, float] = {}
        self.total_active_seconds = 0.0
        self.total_budget_exceeded = False

    def poll(self) -> list[int]:
        now = time.monotonic()
        wall_now = time.time()
        try:
            owner_pgid = os.getpgid(self.owner_pid) if os.name != "nt" else None
            descendants = psutil.Process(self.owner_pid).children(recursive=True)
        except (ProcessLookupError, psutil.Error):
            descendants = []
            owner_pgid = None

        observed_groups: set[int] = set()
        for child in descendants:
            try:
                group_id = os.getpgid(child.pid) if os.name != "nt" else child.pid
            except (ProcessLookupError, psutil.Error):
                continue
            if group_id == owner_pgid:
                continue
            observed_groups.add(group_id)
            try:
                observed_age = max(0.0, wall_now - child.create_time())
            except (ProcessLookupError, psutil.Error):
                observed_age = 0.0
            self._first_seen.setdefault(group_id, now - observed_age)
            self._charged_until.setdefault(group_id, now - observed_age)

        # Finished short-lived commands disappear from the owner's descendant
        # tree.  Keeping their process groups in the charging map billed them
        # forever, so several completed one-second probes could exhaust a
        # five-minute budget in under a minute.  Retain a detached group only
        # while the OS still reports that group as alive.
        for group_id in list(self._charged_until):
            if group_id in observed_groups:
                continue
            try:
                if os.name != "nt":
                    os.killpg(group_id, 0)
                else:
                    psutil.Process(group_id)
            except (ProcessLookupError, PermissionError, psutil.Error):
                self._first_seen.pop(group_id, None)
                self._charged_until.pop(group_id, None)

        # Charge subprocess time independently of command spelling. This
        # bounds repeated, equivalent, or newly invented expensive commands
        # without encoding test-framework keywords in MAC.
        for group_id, charged_until in list(self._charged_until.items()):
            self.total_active_seconds += max(0.0, now - charged_until)
            self._charged_until[group_id] = now
        if (
            self.max_total_active_seconds is not None
            and self.total_active_seconds >= self.max_total_active_seconds
        ):
            self.total_budget_exceeded = True

        overdue: list[int] = []
        for group_id, first_seen in list(self._first_seen.items()):
            if (
                not self.total_budget_exceeded
                and now - first_seen < self.max_age_seconds
            ):
                continue
            if self._kill_group(group_id):
                overdue.append(group_id)
            self._first_seen.pop(group_id, None)
            self._charged_until.pop(group_id, None)
        return overdue

    def cleanup(self) -> None:
        for group_id in list(self._first_seen):
            self._kill_group(group_id)
            self._first_seen.pop(group_id, None)
            self._charged_until.pop(group_id, None)

    @staticmethod
    def _kill_group(group_id: int) -> bool:
        try:
            if os.name != "nt":
                os.killpg(group_id, signal.SIGKILL)
            else:
                psutil.Process(group_id).kill()
            return True
        except (ProcessLookupError, psutil.Error):
            return False
@dataclass
class AgentRuntimeResult:
    success: bool
    output_json: dict[str, Any] | None
    output_files: list[Path]
    logs: str
    cost_info: dict[str, Any] | None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    # Machine-readable failure ownership. Callers use this to distinguish a
    # transient execution failure from an upstream condition that cannot be
    # repaired by immediately rerunning the same Agent.
    failure: dict[str, Any] | None = None
    # Provider prose is retained for explicitly read-only callers that can
    # safely degrade to an answer when the JSON envelope is malformed.
    raw_result: str | None = None


@dataclass
class WorkerSession:
    """Identity of one delegated CLI, never a project or a 'last session' lookup."""
    resume_id: str | None
    save: Callable[[str], None]
    task_id: str = ""
    confirmed: bool = field(default=False, init=False)
    _directory: Path | None = field(default=None, init=False)

    def __post_init__(self):
        if self.resume_id is not None:
            self.resume_id = str(UUID(self.resume_id))

    def started(self, native_id: str) -> None:
        if not isinstance(native_id, str) or str(UUID(native_id)) != native_id:
            raise ValueError("Invalid worker session identity")
        if self.resume_id and native_id != self.resume_id:
            raise ValueError("Worker resumed an unexpected session")
        if not self.confirmed:
            self.save(native_id)
            self.resume_id = native_id
            self.confirmed = True

    def private_directory(self) -> Path:
        """Stable cwd for directory-scoped CLIs. Keep per-launch MCP secrets elsewhere."""
        if self._directory is None:
            if not self.task_id:
                raise ValueError("Missing worker task identity")
            name = hashlib.sha256(self.task_id.encode()).hexdigest()
            path = Path(tempfile.gettempdir()).resolve() / ("mac-session-" + name)
            if not self.resume_id:
                path.mkdir(mode=0o700)
            if (path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid()
                    or path.stat().st_mode & 0o077):
                raise ValueError("Missing or invalid private worker directory")
            self._directory = path
        return self._directory

    def close(self):
        if self._directory is not None:
            shutil.rmtree(self._directory)
            self._directory = None


class AgentRuntime(ABC):
    # Runtime capability used by the Orchestrator's Coder artifact contract.
    # Production runtimes execute filesystem tools in the task worktree. Test
    # doubles may intentionally return only structured outputs.
    materializes_worktree_changes: bool = True
    # An executor must explicitly support the requested isolation level.
    delegation_access: frozenset[str] = frozenset()
    # Local tools in the delegated process, independent of MAC's scoped write_file.
    delegation_tools: tuple[str, ...] = ()
    verification_via_mcp = False
    read_via_mcp = False
    supports_worker_resume = False

    def can_resume_worker(self, provider: str) -> bool:
        return self.supports_worker_resume

    def uses_mcp_reader(self, provider: str) -> bool:
        return self.read_via_mcp

    def uses_verification_shell(self, provider: str) -> bool:
        return self.verification_via_mcp

    def delegation_tools_for(self, provider: str) -> tuple[str, ...]:
        return self.delegation_tools

    def delegation_catalog(self) -> dict[str, frozenset[str]]:
        return {name: self.delegation_access for name in self.available_providers()
                if self.delegation_access}

    @abstractmethod
    async def execute(
        self,
        agent_type: str,
        task_prompt: str,
        system_prompt: str,
        workspace: Path,
        worktree: Path,
        context_files: list[Path],
        output_schema: Path | None,
        allowed_tools: list[str],
        readonly_dirs: list[Path],
        timeout_seconds: int,
        task_id: str | None = None,
        progress_callback: Callable[[str, str], Awaitable[None]] | None = None,
        runtime_env: dict[str, str] | None = None,
        max_tool_calls: int | None = None,
        preferred_provider: str | None = None,
        *, mcp_endpoint: dict | None = None,
    ) -> AgentRuntimeResult:
        ...

    @abstractmethod
    def cancel(self, task_id: str) -> None:
        """Best-effort cancellation of a running task."""
        ...

    def provider_for(self, agent_type: str) -> str:
        """Return the provider that will execute an Agent."""
        return self.__class__.__name__

    def available_providers(self) -> set[str]:
        """Return provider identifiers the runtime can actually execute."""
        return {self.provider_for("")}

    def provider_profiles(self) -> dict[str, dict[str, Any]]:
        """Return model-visible, non-secret provider selection metadata."""
        return {provider: {} for provider in self.available_providers()}

    def resolve_worker_model(self, provider: str, requested: str | None = None) -> str | None:
        """Only accept a model advertised for this worker and its current route."""
        profile = self.provider_profiles().get(provider, {})
        if requested is None:
            if "models" in profile and not profile.get("model"):
                raise ValueError("Model unavailable. Choose an available model explicitly.")
            return profile.get("model") if profile.get("models") else None
        if not isinstance(requested, str) or requested not in profile.get("models", ()):
            raise ValueError("Model unavailable for this assignee. Choose an exact id from profile.models.")
        return requested


class _ProcessRuntime(AgentRuntime):
    """All worker instances share task IDs so a different instance can cancel a task."""

    _processes: dict[str, asyncio.subprocess.Process]
    model: str | None = None

    def cancel(self, task_id: str) -> None:
        proc = self._processes.pop(task_id, None)
        with _ACTIVE_PROCESS_LOCK:
            proc = _ACTIVE_PROCESSES.pop(task_id, None) or proc
        if proc is not None:
            self._terminate(proc)

    @staticmethod
    def _terminate(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass

    @classmethod
    def cancel_all_active(cls) -> list[str]:
        with _ACTIVE_PROCESS_LOCK:
            active = list(_ACTIVE_PROCESSES.items())
            _ACTIVE_PROCESSES.clear()
        for _, proc in active:
            cls._terminate(proc)
        return [task_id for task_id, _ in active]

    @staticmethod
    def active_task_ids() -> list[str]:
        with _ACTIVE_PROCESS_LOCK:
            return sorted(_ACTIVE_PROCESSES)


class _JsonLineCliRuntime(_ProcessRuntime):
    """Shared process lifecycle for non-interactive JSONL coding CLIs."""

    provider_name = "cli"

    def __init__(self, executable: Path, model: str | None = None):
        self.executable = Path(executable)
        self.model = model
        self._processes: dict[str, asyncio.subprocess.Process] = {}

    def provider_for(self, agent_type: str) -> str:
        return self.provider_name

    @abstractmethod
    def build_command(
        self,
        prompt: str,
        worktree: Path,
        allowed_tools: list[str],
    ) -> list[str]:
        ...

    @abstractmethod
    def parse_events(
        self, lines: list[str]
    ) -> tuple[str | None, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        """Return final text, tool calls, cost info and provider error."""
        ...

    def _missing_answer_diagnostic(self, stdout_lines: list[str]) -> str | None:
        return None

    def _process_env(self, runtime_env: dict[str, str] | None) -> dict[str, str]:
        return {**os.environ, **(runtime_env or {})}

    def _configure_mcp(self, cmd: list[str], env: dict[str, str], endpoint: dict) -> None:
        raise ValueError("This runtime has no MCP transport")

    def _configure_worker_session(self, cmd: list[str], session: WorkerSession, env: dict) -> Path | None:
        raise ValueError("This runtime has no native worker sessions")

    def _observe_worker_session(self, line: str, session: WorkerSession) -> None:
        raise ValueError("This runtime has no native worker sessions")

    async def execute(
        self,
        agent_type: str,
        task_prompt: str,
        system_prompt: str,
        workspace: Path,
        worktree: Path,
        context_files: list[Path],
        output_schema: Path | None,
        allowed_tools: list[str],
        readonly_dirs: list[Path],
        timeout_seconds: int,
        task_id: str | None = None,
        progress_callback: Callable[[str, str], Awaitable[None]] | None = None,
        runtime_env: dict[str, str] | None = None,
        max_tool_calls: int | None = None,
        preferred_provider: str | None = None,
        *, mcp_endpoint: dict | None = None,
        worker_session: WorkerSession | None = None,
    ) -> AgentRuntimeResult:
        prompt = task_prompt
        if system_prompt:
            prompt = (
                "<system_contract>\n"
                + system_prompt
                + "\n</system_contract>\n\n<task>\n"
                + task_prompt
                + "\n</task>"
            )
        if output_schema is not None:
            prompt += (
                "\n\nFollow the system contract above. Return exactly one JSON "
                "object; do not wrap it in Markdown."
            )
        cmd = self.build_command(prompt, worktree, allowed_tools)

        def _result_output_files() -> list[Path]:
            if set(allowed_tools).issubset({"Read"}):
                return []
            return scan_output_files(worktree)

        env = self._process_env(runtime_env)
        if mcp_endpoint:
            self._configure_mcp(cmd, env, mcp_endpoint)
        cwd = worktree
        if worker_session:
            cwd = self._configure_worker_session(cmd, worker_session, env) or worktree
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            limit=_STREAM_READER_LIMIT,
            start_new_session=os.name != "nt",
        )
        tool_process_guard = _DetachedToolProcessGuard(
            proc.pid,
            max_age_seconds=float(
                env.get("MAC_TOOL_PROCESS_TIMEOUT_SECONDS", "300")
            ),
        )

        subprocess_budget_exceeded = False

        async def _watch_tool_processes() -> None:
            nonlocal subprocess_budget_exceeded
            while proc.returncode is None:
                overdue_groups = tool_process_guard.poll()
                if overdue_groups:
                    logger.warning(
                        "terminated overdue detached tool process groups; "
                        "task_id=%s provider=%s groups=%s",
                        task_id,
                        self.provider_name,
                        overdue_groups,
                    )
                if tool_process_guard.total_budget_exceeded:
                    subprocess_budget_exceeded = True
                    self._terminate(proc)
                    break
                await asyncio.sleep(0.25)

        tool_guard_task = asyncio.create_task(_watch_tool_processes())
        if task_id:
            self._processes[task_id] = proc
            with _ACTIVE_PROCESS_LOCK:
                _ACTIVE_PROCESSES[task_id] = proc
        try:
            stdout_lines: list[str] = []
            stderr_task = asyncio.create_task(proc.stderr.read())
            observed_tool_calls: list[dict[str, Any]] = []
            observed_tool_keys: set[str] = set()
            observed_progress_texts: set[str] = set()
            tool_budget_exceeded = False

            async def _collect_stdout() -> None:
                nonlocal tool_budget_exceeded
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    clean = strip_ansi(
                        raw_line.decode("utf-8", errors="replace").rstrip("\n")
                    )
                    if not clean.strip():
                        continue
                    stdout_lines.append(clean)
                    if worker_session and not worker_session.confirmed:
                        self._observe_worker_session(clean, worker_session)
                    if progress_callback or max_tool_calls is not None:
                        line_text, line_tools, _, _ = self.parse_events([clean])
                        if (
                            progress_callback
                            and line_text
                            and line_text not in observed_progress_texts
                        ):
                            observed_progress_texts.add(line_text)
                            await progress_callback(
                                "commentary", redact_text(line_text)[:500]
                            )
                        for call in line_tools:
                            call_key = json.dumps(
                                call, ensure_ascii=False, sort_keys=True, default=str
                            )
                            if call_key in observed_tool_keys:
                                continue
                            observed_tool_keys.add(call_key)
                            observed_tool_calls.append(call)
                            if progress_callback:
                                await progress_callback(
                                    "tool", json.dumps(call, ensure_ascii=False)
                                )
                    if (
                        max_tool_calls is not None
                        and len(observed_tool_calls) > max_tool_calls
                    ):
                        tool_budget_exceeded = True
                        self._terminate(proc)
                        break
                await proc.wait()

            try:
                await asyncio.wait_for(_collect_stdout(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                self._terminate(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                stderr_task.cancel()
                return AgentRuntimeResult(
                    False, None, [], f"{self.provider_name} timed out", None,
                    failure={"provider": self.provider_name, "message": "Task timed out"}
                    if mcp_endpoint else None,
                )
            stderr = await stderr_task
            if subprocess_budget_exceeded:
                return AgentRuntimeResult(
                    False,
                    None,
                    _result_output_files(),
                    (
                        "Cumulative subprocess budget exceeded: "
                        f"allowed {tool_process_guard.max_total_active_seconds:.1f}s"
                    ),
                    None,
                    observed_tool_calls,
                )
            if tool_budget_exceeded:
                return AgentRuntimeResult(
                    False,
                    None,
                    _result_output_files(),
                    f"Tool-call budget exceeded: allowed {max_tool_calls}",
                    None,
                    observed_tool_calls,
                )
            stdout_text = "\n".join(stdout_lines)
            stderr_text = strip_ansi(stderr.decode("utf-8", errors="replace"))
            final_text, tool_calls, cost_info, provider_error = self.parse_events(
                stdout_lines
            )
            if worker_session and not worker_session.confirmed and not provider_error and proc.returncode == 0:
                provider_error = "Worker did not confirm its session identity"
            logs = stdout_text + ("\n--- stderr ---\n" + stderr_text if stderr_text else "")
            if provider_error or proc.returncode != 0 or not (final_text or "").strip():
                diagnostic = None
                if not provider_error and proc.returncode == 0:
                    diagnostic = self._missing_answer_diagnostic(stdout_lines)
                error = diagnostic or provider_error or (
                    f"process exited with status {proc.returncode}"
                    if proc.returncode != 0 else "provider returned no final answer"
                )
                return AgentRuntimeResult(
                    False,
                    None,
                    _result_output_files(),
                    f"{self.provider_name} error: {error}" if diagnostic
                    else logs + f"\n{self.provider_name} error: {error}",
                    cost_info,
                    tool_calls,
                    failure={"provider": self.provider_name, "message": redact_text(str(error))[:1000]}
                    if mcp_endpoint or diagnostic else None,
                )
            if output_schema is None:
                return AgentRuntimeResult(
                    True,
                    None,
                    _result_output_files(),
                    logs,
                    cost_info,
                    tool_calls,
                    raw_result=(final_text or "").strip() or None,
                )
            output_json = parse_json_output(final_text or "")
            if output_json is None:
                return AgentRuntimeResult(
                    False,
                    None,
                    _result_output_files(),
                    logs + "\nInvalid agent output: result is not a JSON object",
                    cost_info,
                    tool_calls,
                    raw_result=(final_text or "").strip() or None,
                )
            output_json = normalize_optional_nulls(
                redact_secrets(output_json), output_schema
            )
            contract_error = validate_agent_output(output_json, output_schema)
            if contract_error:
                return AgentRuntimeResult(
                    False,
                    None,
                    _result_output_files(),
                    logs + f"\nInvalid agent output: {contract_error}",
                    cost_info,
                    tool_calls,
                    raw_result=(final_text or "").strip() or None,
                )
            return AgentRuntimeResult(
                True,
                output_json,
                _result_output_files(),
                logs,
                cost_info,
                tool_calls,
            )
        finally:
            tool_guard_task.cancel()
            tool_process_guard.poll()
            tool_process_guard.cleanup()
            if task_id:
                self._processes.pop(task_id, None)
                with _ACTIVE_PROCESS_LOCK:
                    if _ACTIVE_PROCESSES.get(task_id) is proc:
                        _ACTIVE_PROCESSES.pop(task_id, None)
            if proc.returncode is None:
                self._terminate(proc)
                await asyncio.wait_for(proc.wait(), timeout=5)


class _McpOnlyCliRuntime(_JsonLineCliRuntime):
    """A delegated CLI sees a private launch directory and only the host's MCP tools."""

    delegation_access = frozenset({"read_only", "workspace_write"})
    verification_via_mcp = verification_shell.AVAILABLE
    read_via_mcp = True
    delegation_tools = ("read_files", "shell") if verification_via_mcp else ("read_files",)
    isolated_without_mcp = False

    async def execute(
        self, agent_type: str, task_prompt: str, system_prompt: str, workspace: Path,
        worktree: Path, context_files: list[Path], output_schema: Path | None,
        allowed_tools: list[str], readonly_dirs: list[Path], timeout_seconds: int,
        task_id: str | None = None,
        progress_callback: Callable[[str, str], Awaitable[None]] | None = None,
        runtime_env: dict[str, str] | None = None, max_tool_calls: int | None = None,
        preferred_provider: str | None = None,
        *, mcp_endpoint: dict | None = None,
        worker_session: WorkerSession | None = None,
    ) -> AgentRuntimeResult:
        if worker_session and not mcp_endpoint:
            raise ValueError("Managed worker sessions require MCP delegation")
        if mcp_endpoint is None and not self.isolated_without_mcp:
            return await super().execute(
                agent_type, task_prompt, system_prompt, workspace, worktree, context_files,
                output_schema, allowed_tools, readonly_dirs, timeout_seconds, task_id,
                progress_callback, runtime_env, max_tool_calls, preferred_provider,
            )

        tools = set(allowed_tools)
        if mcp_endpoint is None:
            if tools - {"Read"}:
                return AgentRuntimeResult(False, None, [], "Only read_only tasks without MCP", None)
        else:
            writer = tools == {"Read", "Edit", "Write", "Bash"}
            if not writer and tools != {"Read"}:
                return AgentRuntimeResult(False, None, [], "Unsupported delegation permissions", None)
            if not mcp_endpoint or writer != (mcp_endpoint.get("write_file") is True):
                return AgentRuntimeResult(False, None, [], "write_file does not match granted permissions", None)

        # Never expose the worktree, its startup files or native tools to the CLI.
        with tempfile.TemporaryDirectory(prefix="mac-worker-") as home:
            result = await super().execute(
                agent_type, task_prompt, system_prompt, Path(home), Path(home), [],
                output_schema, [], [], timeout_seconds, task_id, progress_callback,
                runtime_env={"worker_home": home}, max_tool_calls=max_tool_calls if mcp_endpoint else 0,
                mcp_endpoint=mcp_endpoint, worker_session=worker_session,
            )
        # Raw events can include private reasoning, file contents and transport details.
        result.logs = "" if result.success else redact_text(result.logs.split("\n")[-1])
        return result


# Keep legacy imports without eagerly loading any adapter.
_WORKER_REEXPORT_MODULES: dict[str, str] = {
    "ClaudeCodeRuntime": "claude_worker",
    "CodexRuntime": "codex_worker",
    "KimiCodeRuntime": "kimi_worker",
    "PiRuntime": "pi_worker",
}


def __getattr__(name: str) -> Any:
    module_name = _WORKER_REEXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"mac_system.agents.{module_name}"), name)


class RuntimeRouter(AgentRuntime):
    """Route a request to exactly the provider selected by the caller.

    This transport does not invent retry or fallback policy. A failed external
    tool call is returned to the calling Agent, whose native turn loop owns
    the next decision.
    """

    _USAGE_FIELDS = (
        "input_tokens",
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
        "estimated_cost_usd",
    )

    def __init__(
        self,
        providers: dict[str, AgentRuntime],
        agent_providers: dict[str, str],
        default_provider: str = "claude_code",
        provider_profiles: dict[str, dict[str, Any]] | None = None,
    ):
        if default_provider not in providers:
            raise ValueError(f"Default runtime provider is unavailable: {default_provider}")
        self.providers = providers
        self.agent_providers = agent_providers
        self.default_provider = default_provider
        self._provider_profiles = {
            provider: dict((provider_profiles or {}).get(provider, {}))
            for provider in providers
        }
        # Keep cancellation at the router boundary so an execution cannot be
        # resurrected between subprocess lifecycle transitions.
        self._active_task_ids: set[str] = set()
        self._cancelled_task_ids: set[str] = set()

    def provider_for(self, agent_type: str) -> str:
        selected = self.agent_providers.get(agent_type, self.default_provider)
        if selected not in self.providers:
            raise RuntimeError(
                f"Configured runtime provider is unavailable for {agent_type}: {selected}"
            )
        return selected

    def available_providers(self) -> set[str]:
        return set(self.providers)

    def delegation_catalog(self) -> dict[str, frozenset[str]]:
        return {name: worker.delegation_access for name, worker in self.providers.items()
                if worker.delegation_access}

    def delegation_tools_for(self, provider: str) -> tuple[str, ...]:
        return self.providers[provider].delegation_tools

    def uses_mcp_reader(self, provider: str) -> bool:
        return getattr(self.providers[provider], "read_via_mcp", False)

    def can_resume_worker(self, provider: str) -> bool:
        return getattr(self.providers[provider], "supports_worker_resume", False)

    def uses_verification_shell(self, provider: str) -> bool:
        return getattr(self.providers[provider], "verification_via_mcp", False)

    def provider_profiles(self) -> dict[str, dict[str, Any]]:
        return {
            provider: dict(profile)
            for provider, profile in self._provider_profiles.items()
        }

    @classmethod
    def _runtime_attempt(
        cls,
        provider: str,
        result: AgentRuntimeResult,
        *,
        runtime_blocked: bool = False,
    ) -> dict[str, Any]:
        attempt: dict[str, Any] = {
            "provider": provider,
            "success": bool(result.success and not runtime_blocked),
        }
        for key in cls._USAGE_FIELDS:
            value = (result.cost_info or {}).get(key)
            if isinstance(value, (int, float)):
                attempt[key] = value
        if "total_tokens" not in attempt:
            input_tokens = attempt.get("input_tokens")
            output_tokens = attempt.get("output_tokens")
            if isinstance(input_tokens, (int, float)) and isinstance(
                output_tokens, (int, float)
            ):
                attempt["total_tokens"] = input_tokens + output_tokens
        if not attempt["success"]:
            if runtime_blocked:
                reason = "runtime_blocker"
            elif isinstance(result.failure, dict) and result.failure.get("domain"):
                reason = str(result.failure["domain"])
            elif "Cumulative subprocess budget exceeded" in result.logs:
                reason = "subprocess_budget_exceeded"
            elif "Tool-call budget exceeded" in result.logs:
                reason = "tool_call_budget_exceeded"
            elif "Invalid agent output" in result.logs:
                reason = "invalid_agent_output"
            elif " error:" in result.logs:
                reason = "provider_error"
            else:
                reason = "provider_failure"
            attempt["failure_reason"] = reason
        return attempt

    @classmethod
    def _attach_runtime_attempts(
        cls,
        result: AgentRuntimeResult,
        attempts: list[dict[str, Any]],
    ) -> None:
        combined = dict(result.cost_info or {})
        combined["runtime_attempts"] = attempts
        for key in cls._USAGE_FIELDS:
            values = [
                attempt[key]
                for attempt in attempts
                if isinstance(attempt.get(key), (int, float))
            ]
            if values:
                combined[key] = sum(values)
        result.cost_info = combined

    async def execute(self, agent_type: str, *args: Any, **kwargs: Any) -> AgentRuntimeResult:
        preferred_provider = kwargs.pop("preferred_provider", None)
        task_id = kwargs.get("task_id")
        if task_id:
            self._active_task_ids.add(task_id)
            self._cancelled_task_ids.discard(task_id)
            with _ACTIVE_PROCESS_LOCK:
                _CANCELLED_TASK_IDS.discard(task_id)
        if preferred_provider is not None and preferred_provider not in self.providers:
            return AgentRuntimeResult(
                success=False,
                output_json=None,
                output_files=[],
                logs=f"runtime provider is unavailable: {preferred_provider}",
                cost_info=None,
                failure={
                    "domain": "provider_unavailable",
                    "provider": preferred_provider,
                },
            )
        provider = preferred_provider or self.provider_for(agent_type)
        logger.info("runtime route agent_type=%s provider=%s", agent_type, provider)
        try:
            worker = self.providers[provider]
            requested = kwargs.pop("model", None)
            if requested is not None or agent_type == "external":
                model = self.resolve_worker_model(provider, requested)
                # Bind this invocation only. Keep the shared process registry for cancellation.
                if model and model != getattr(worker, "model", None):
                    worker = copy(worker)
                    worker.model = model
            result = await worker.execute(agent_type, *args, **kwargs)
            self._attach_runtime_attempts(
                result,
                [self._runtime_attempt(provider, result)],
            )
            result.logs = f"runtime_provider={provider}\n" + result.logs
            return result
        finally:
            if task_id:
                self._active_task_ids.discard(task_id)
                self._cancelled_task_ids.discard(task_id)
                with _ACTIVE_PROCESS_LOCK:
                    _CANCELLED_TASK_IDS.discard(task_id)

    def cancel(self, task_id: str) -> None:
        if task_id in self._active_task_ids:
            self._cancelled_task_ids.add(task_id)
        # Feishu handlers and background project workers can own different
        # RuntimeRouter instances. Keep the cancellation latch process-wide so
        # another instance cannot mistake the exit for an uncancelled failure.
        with _ACTIVE_PROCESS_LOCK:
            _CANCELLED_TASK_IDS.add(task_id)
        for runtime in self.providers.values():
            runtime.cancel(task_id)


def build_agent_runtime(settings: Any, agent_config: dict[str, Any]) -> AgentRuntime:
    """Build the production provider registry and per-Agent router."""
    # Concrete workers import shared helpers from this module, so resolve them
    # at call time instead of module import time.
    from mac_system.agents.claude_worker import ClaudeCodeRuntime
    from mac_system.agents import openrouter
    from mac_system.agents.codex_worker import CodexRuntime
    from mac_system.agents.ds_models import ds_worker_models
    from mac_system.agents.kimi_worker import KimiCodeRuntime
    from mac_system.agents.pi_worker import PiRuntime

    claude = ClaudeCodeRuntime(
        claude_bin=settings.claude_bin,
        anthropic_api_key=settings.anthropic_api_key,
        anthropic_auth_token=settings.anthropic_auth_token,
        claude_model=settings.claude_model,
        anthropic_base_url=settings.anthropic_base_url,
        anthropic_default_opus_model=settings.anthropic_default_opus_model,
        anthropic_default_sonnet_model=settings.anthropic_default_sonnet_model,
        anthropic_default_haiku_model=settings.anthropic_default_haiku_model,
        claude_code_effort_level=settings.claude_code_effort_level,
        api_timeout_ms=settings.api_timeout_ms,
        openrouter_key_file=getattr(settings, "openrouter_key_file", None),
    )
    providers: dict[str, AgentRuntime] = {"claude_code": claude}
    runtime_cfg = agent_config.get("runtimes", {})

    def _available(path: Path) -> bool:
        return path.is_file() or shutil.which(str(path)) is not None

    if not _available(Path(settings.claude_bin)):
        claude.delegation_access = frozenset()
    if (runtime_cfg.get("dsh", {}).get("enabled", True)
            and getattr(settings, "dsh_bin", None) and _available(Path(settings.dsh_bin))):
        from mac_system.agents.dsh_worker import DshWorker

        worker = DshWorker(settings)
        if worker.api_key or worker.credentials.is_file():
            providers["dsh"] = worker
    if runtime_cfg.get("kimi_code", {}).get("enabled", True) and _available(settings.kimi_bin):
        providers["kimi_code"] = KimiCodeRuntime(
            settings.kimi_bin, runtime_cfg.get("kimi_code", {}).get("model")
        )
    if runtime_cfg.get("codex", {}).get("enabled", True) and _available(settings.codex_bin):
        providers["codex"] = CodexRuntime(
            settings.codex_bin, runtime_cfg.get("codex", {}).get("model")
        )
    if runtime_cfg.get("pi", {}).get("enabled", True) and _available(settings.pi_bin):
        pi_cfg = runtime_cfg.get("pi", {})
        providers["pi"] = PiRuntime(
            settings.pi_bin,
            pi_cfg.get("model"),
            provider=pi_cfg.get("provider"),
            thinking=pi_cfg.get("thinking"),
        )
    assignments = {
        agent: cfg.get("runtime", "claude_code")
        for agent, cfg in agent_config.get("agents", {}).items()
    }
    for agent, selected in assignments.items():
        if selected not in providers:
            raise ValueError(
                f"Configured runtime provider is unavailable for {agent}: {selected}"
            )
    profile_fields = ("description", "mode", "provider")
    provider_profiles = {
        provider: {
            field: runtime_cfg.get(provider, {}).get(field)
            for field in profile_fields
            if runtime_cfg.get(provider, {}).get(field) is not None
        }
        for provider in providers
    }
    for name, worker in providers.items():
        if not worker.model:
            continue
        worker.model, alternate = ds_worker_models(
            settings, name, worker.model, agent_config.get("worker_models_by_endpoint", {})
        )
        config = runtime_cfg.get(name, {})
        alternatives = config.get("alternate_models", [config.get("alternate_model") or alternate])
        if not isinstance(alternatives, list):
            raise ValueError(f"Expected alternate_models to be a list for {name}")
        models = [worker.model]
        for choice in alternatives:
            if isinstance(choice, str) and choice.strip() and choice.strip() not in models:
                models.append(choice.strip())
        provider_profiles[name].update(model=worker.model, models=models)
    if runtime_cfg.get("claude_code", {}).get("prefer_openrouter_free") and claude.openrouter_key_file:
        profile = provider_profiles["claude_code"]
        free = list(openrouter.MODELS.values()) if openrouter.read_key(claude) else []
        # A configured but unreadable free key must not make paid execution implicit.
        profile.update(model=openrouter.MODELS["glm-5.3"] if free else None,
                       models=free + [m for m in profile.get("models", []) if m not in free])
    return RuntimeRouter(
        providers,
        assignments,
        provider_profiles=provider_profiles,
    )


class FakeRuntime(AgentRuntime):
    """Runtime for testing that returns predefined outputs."""

    materializes_worktree_changes = False

    def __init__(self, outputs: dict[str, dict[str, Any]]):
        self.outputs = outputs

    async def execute(
        self,
        agent_type: str,
        task_prompt: str,
        system_prompt: str,
        workspace: Path,
        worktree: Path,
        context_files: list[Path],
        output_schema: Path | None,
        allowed_tools: list[str],
        readonly_dirs: list[Path],
        timeout_seconds: int,
        task_id: str | None = None,
        progress_callback: Callable[[str, str], Awaitable[None]] | None = None,
        runtime_env: dict[str, str] | None = None,
        max_tool_calls: int | None = None,
        preferred_provider: str | None = None,
    ) -> AgentRuntimeResult:
        output = self.outputs.get(agent_type)
        if output is None:
            output = {"success": True}
        return AgentRuntimeResult(
            success=output.get("success", True),
            output_json=output,
            output_files=[],
            logs=str(output.get("_runtime_logs", "fake runtime")),
            cost_info=None,
            tool_calls=list(output.get("_runtime_tool_calls", [])),
            failure=(
                dict(output["_runtime_failure"])
                if isinstance(output.get("_runtime_failure"), dict)
                else None
            ),
        )

    def cancel(self, task_id: str) -> None:
        pass
