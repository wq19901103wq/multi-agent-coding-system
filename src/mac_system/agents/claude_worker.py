"""Claude Code stream-json worker and native result parsing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mac_system.agents import openrouter, verification_shell
from mac_system.agents.ds_models import backend_failure_kind
from mac_system.agents.runtime import (
    AgentRuntimeResult, WorkerSession, _ProcessRuntime, _ACTIVE_PROCESSES, _ACTIVE_PROCESS_LOCK,
    _DetachedToolProcessGuard, _STREAM_READER_LIMIT, normalize_optional_nulls,
    parse_json_output, scan_output_files, strip_ansi, summarize_tool_input,
    try_parse_json, validate_agent_output,
)
from mac_system.utils.redaction import redact_secrets, redact_text

# Claude Code process and tool budget defaults.  These bound tool subprocesses
# at the process layer because Claude Code otherwise lets a model-started Bash
# command outlive the useful turn for many minutes; the CLI may request a
# longer timeout only up to the hard ceiling.
BASH_DEFAULT_TIMEOUT_MS = "180000"
BASH_MAX_TIMEOUT_MS = "300000"
MAC_TOOL_TOTAL_TIMEOUT_MS = "900000"

logger = logging.getLogger("mac_system.agents.runtime")


def extract_api_error(result_event: dict[str, Any]) -> str | None:
    """Return a human-readable API error message if the result event
    represents an upstream API failure, else ``None``.

    Claude Code CLI reports upstream API errors (402 Insufficient Balance,
    429 rate limit, 5xx server errors, network failures) by setting
    ``is_error: true`` and putting a plain-text message in ``result`` like
    ``"API Error: 402 Insufficient Balance"``. The optional
    ``api_error_status`` field carries the HTTP code. We surface these
    explicitly so callers do not mistake them for malformed LLM JSON.
    """
    if not isinstance(result_event, dict):
        return None
    if not result_event.get("is_error"):
        return None
    result_text = str(result_event.get("result", "") or "")
    api_status = result_event.get("api_error_status")
    # Strip surrounding JSON envelope if the result text itself is JSON.
    if result_text.startswith("{"):
        try:
            inner = json.loads(result_text)
            if isinstance(inner, dict) and isinstance(inner.get("result"), str):
                result_text = inner["result"]
        except json.JSONDecodeError:
            pass
    if "API Error" in result_text or backend_failure_kind(result_text):
        message = result_text.strip()
        if api_status and str(api_status) not in message:
            message = f"{message} (status={api_status})"
        return message[:300]
    # Generic fallback: is_error=true with no recognizable API string.
    if api_status:
        return f"upstream API error (status={api_status})"
    return result_text.strip()[:300] or "upstream API error"


def api_failure_metadata(
    result_event: dict[str, Any], message: str
) -> dict[str, Any]:
    """Classify an upstream HTTP failure from protocol semantics.

    This deliberately does not route on product names or prose keywords.
    A status supplied by the runtime is authoritative; the standardized
    three-digit status in an ``API Error`` envelope is only a compatibility
    fallback for providers that omit ``api_error_status``.
    """
    raw_status = result_event.get("api_error_status")
    status: int | None = None
    try:
        status = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        status = None
    if status is None:
        match = re.search(r"\bAPI Error:\s*([1-5]\d{2})\b", str(message), re.IGNORECASE)
        if match:
            status = int(match.group(1))

    retryable = (
        status is None
        or status in {408, 409, 425, 429}
        or 500 <= status <= 599
    )
    kind = backend_failure_kind(message)
    # Preserve the denial category across the worker boundary without sending
    # the upstream response body (which can contain account information).
    safe_message = {
        "balance": "Insufficient balance", "concurrency": "Concurrent request limit",
        "access": "access_terminated_error", "billing": "billing_error",
        "model_quota": "Model quota exceeded", "quota": "Provider quota exceeded",
        "plan_quota": "Plan usage quota exceeded",
    }.get(kind)
    return {
        "domain": "upstream_api",
        "status_code": status,
        "retryable": retryable and not kind,
        **({"message": safe_message} if safe_message else {}),
        "suggested_resolver": "root_agent",
    }


def extract_cost_info(data: dict[str, Any] | str | None) -> dict[str, Any] | None:
    if not data:
        return None
    # Stream-json result event
    if isinstance(data, dict):
        usage = data.get("usage", {})
        total_cost = data.get("total_cost_usd")
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        total_tokens = None
        if input_tokens is not None and output_tokens is not None:
            total_tokens = input_tokens + output_tokens
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "estimated_cost_usd": total_cost,
            "model_usage": data.get("modelUsage"),
        }
    # Legacy stderr scraping
    text = str(data)
    tokens_match = re.search(
        r"input tokens[:\s]+(\d+).*?output tokens[:\s]+(\d+)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    cost_match = re.search(
        r"(?:estimated cost|cost)[:\s]+\$?([\d.]+)",
        text,
        re.IGNORECASE,
    )
    if tokens_match:
        input_tokens = int(tokens_match.group(1))
        output_tokens = int(tokens_match.group(2))
        cost = None
        if cost_match:
            cost = float(cost_match.group(1))
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "estimated_cost_usd": cost,
        }
    return None


class ClaudeCodeRuntime(_ProcessRuntime):
    """Run a Claude CLI stream-json session. Claude executes its own tools."""

    # Retain the existing entry points for clients of the Claude worker.
    _extract_api_error = staticmethod(extract_api_error)
    _api_failure_metadata = staticmethod(api_failure_metadata)
    _extract_cost_info = staticmethod(extract_cost_info)
    _try_parse_json = staticmethod(try_parse_json)
    _strip_ansi = staticmethod(strip_ansi)
    _summarize_tool_input = staticmethod(summarize_tool_input)

    def _parse_json_output(self, text: str) -> dict[str, Any] | None:
        return parse_json_output(text)

    def _scan_output_files(self, worktree: Path) -> list[Path]:
        return scan_output_files(worktree)

    supports_worker_resume = True
    delegation_access = frozenset({"read_only", "workspace_write"})
    verification_via_mcp = verification_shell.AVAILABLE
    delegation_tools = ("read_files", "shell") if verification_via_mcp else ("read_files",)

    def __init__(
        self,
        claude_bin: Path,
        anthropic_api_key: str | None = None,
        claude_model: str | None = None,
        anthropic_base_url: str | None = None,
        anthropic_auth_token: str | None = None,
        anthropic_default_opus_model: str | None = None,
        anthropic_default_sonnet_model: str | None = None,
        anthropic_default_haiku_model: str | None = None,
        claude_code_effort_level: str | None = None,
        api_timeout_ms: int | None = None,
        openrouter_key_file: Path | None = None,
    ):
        self.claude_bin = Path(claude_bin)
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self.anthropic_api_key = anthropic_api_key
        self.anthropic_auth_token = anthropic_auth_token
        self.model = claude_model
        self.anthropic_base_url = anthropic_base_url
        self.anthropic_default_opus_model = anthropic_default_opus_model
        self.anthropic_default_sonnet_model = anthropic_default_sonnet_model
        self.anthropic_default_haiku_model = anthropic_default_haiku_model
        self.claude_code_effort_level = claude_code_effort_level
        self.api_timeout_ms = api_timeout_ms
        self.openrouter_key_file = openrouter_key_file

    def provider_for(self, agent_type: str) -> str:
        return "claude_code"

    def _env(self, runtime_env: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        if self.anthropic_api_key:
            env["ANTHROPIC_API_KEY"] = self.anthropic_api_key
        if self.anthropic_auth_token:
            env["ANTHROPIC_AUTH_TOKEN"] = self.anthropic_auth_token
            if not self.anthropic_api_key:
                # Claude Code CLI checks ANTHROPIC_API_KEY for auth; when using
                # a third-party Anthropic-compatible provider (e.g. DeepSeek),
                # the auth token doubles as the API key.
                env["ANTHROPIC_API_KEY"] = self.anthropic_auth_token
        if self.anthropic_base_url:
            env["ANTHROPIC_BASE_URL"] = self.anthropic_base_url
        if self.model:
            env["ANTHROPIC_MODEL"] = self.model
        if self.anthropic_default_opus_model:
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = self.anthropic_default_opus_model
        if self.anthropic_default_sonnet_model:
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = self.anthropic_default_sonnet_model
        if self.anthropic_default_haiku_model:
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = self.anthropic_default_haiku_model
        if self.claude_code_effort_level:
            env["CLAUDE_CODE_EFFORT_LEVEL"] = self.claude_code_effort_level
        if self.api_timeout_ms is not None:
            env["API_TIMEOUT_MS"] = str(self.api_timeout_ms)
        # Claude Code otherwise lets a model-started Bash command outlive the
        # useful turn for many minutes. Bound the default at the process layer;
        # the CLI may request a longer timeout only up to the hard ceiling.
        env["BASH_DEFAULT_TIMEOUT_MS"] = BASH_DEFAULT_TIMEOUT_MS
        env["BASH_MAX_TIMEOUT_MS"] = BASH_MAX_TIMEOUT_MS
        # A sequence of different/equivalent commands can otherwise consume
        # the full per-command timeout repeatedly. Enforce one generic total
        # subprocess budget for the Agent turn as well.  The total must still
        # accommodate a bounded integration suite with several independent
        # real-API calls: a five-minute ceiling killed healthy Tester turns
        # after their third/fourth 45-60 second external check and forced the
        # entire evidence-gathering pass to restart.  Per-command limits and
        # the Agent deadline remain the primary runaway guards.
        env["MAC_TOOL_TOTAL_TIMEOUT_MS"] = MAC_TOOL_TOTAL_TIMEOUT_MS
        # Disable non-essential traffic to reduce overhead.
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        env.update(runtime_env or {})
        if openrouter.is_free_worker("claude_code", self.model):
            # Override inherited endpoint, credentials and auxiliary models together.
            env.update(openrouter.model_env(self, self.model))
        # Check both --model and the final CLI environment, including auxiliary models.
        if openrouter.is_paid_model("claude_code", self.model) or any(
            openrouter.is_paid_model("claude_code", value)
            for key, value in env.items()
            if key == "CLAUDE_CODE_SUBAGENT_MODEL" or (key.startswith("ANTHROPIC_") and key.endswith("_MODEL"))
        ):
            raise RuntimeError("付费 OpenRouter 模型仅限主助手通过 /model 手动选择。")
        return env

    def build_command(
        self,
        task_prompt: str,
        system_prompt_file: Path,
        worktree: Path,
        output_schema: Path,
        allowed_tools: list[str],
        readonly_dirs: list[Path],
    ) -> list[str]:
        """Backward-compatible command builder retained for callers/tests."""
        cmd = [
            str(self.claude_bin),
            "-p",
            task_prompt,
            "--system-prompt-file",
            str(system_prompt_file),
            "--output-format",
            "json",
            "--json-schema",
            str(output_schema),
            "--allowedTools",
            ",".join(allowed_tools),
            "--dangerously-skip-permissions",
            "--setting-sources",
            "",
            "--bare",
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        for d in readonly_dirs:
            cmd.extend(["--add-dir", str(d)])
        return cmd

    def _build_command(
        self,
        system_prompt_file: Path,
        allowed_tools: list[str],
        readonly_dirs: list[Path],
    ) -> list[str]:
        cmd = [
            str(self.claude_bin),
            "--output-format", "stream-json",
            "--input-format", "stream-json",
            "--replay-user-messages",
            "--verbose",
            "--system-prompt-file", str(system_prompt_file),
            # MAC owns the model endpoint and credential configuration. Do not
            # load ~/.claude or project-local settings, whose env block can
            # silently replace the explicitly configured provider and cause
            # authentication failures.
            "--setting-sources", "",
            "--bare",
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        # Claude treats an empty --allowedTools value as the default tool set.
        # Its explicit no-tools form is `--tools ""`.
        if allowed_tools:
            tool_list = ",".join(allowed_tools)
            # --allowedTools only controls which tools skip an approval prompt;
            # it is not a capability whitelist. --tools is the actual surface.
            cmd.extend(["--tools", tool_list, "--allowedTools", tool_list])
        else:
            cmd.extend(["--tools", "", "--strict-mcp-config"])
        for d in readonly_dirs:
            cmd.extend(["--add-dir", str(d)])
        # The orchestrator observes and auto-approves tool calls centrally.
        cmd.append("--dangerously-skip-permissions")
        return cmd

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
        # Write system prompt to temp file
        with tempfile.NamedTemporaryFile(
            mode="w", suffix="_system_prompt.md", delete=False, encoding="utf-8"
        ) as f:
            f.write(system_prompt)
            system_prompt_file = Path(f.name)

        try:
            return await self._run_session(
                agent_type=agent_type,
                task_prompt=task_prompt,
                system_prompt_file=system_prompt_file,
                worktree=worktree,
                output_schema=output_schema,
                allowed_tools=allowed_tools,
                readonly_dirs=readonly_dirs,
                timeout_seconds=timeout_seconds,
                task_id=task_id,
                progress_callback=progress_callback,
                runtime_env=runtime_env,
                max_tool_calls=max_tool_calls,
                mcp_endpoint=mcp_endpoint,
                worker_session=worker_session,
            )
        finally:
            try:
                system_prompt_file.unlink()
            except FileNotFoundError:
                pass

    async def _run_session(
        self,
        agent_type: str,
        task_prompt: str,
        system_prompt_file: Path,
        worktree: Path,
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
        # Claude's native Edit/Write accept absolute paths. A delegated writer
        # edits through the worker's private, path-scoped MCP endpoint only.
        writer = bool(mcp_endpoint and set(allowed_tools) == {"Read", "Edit", "Write", "Bash"})
        if mcp_endpoint and not writer and set(allowed_tools) != {"Read"}:
            raise ValueError("Unsupported Claude delegation permissions")
        if worker_session is not None and not mcp_endpoint:
            raise ValueError("Claude worker sessions require MCP delegation")
        cmd = self._build_command(
            system_prompt_file=system_prompt_file,
            allowed_tools=["Read"] if mcp_endpoint else allowed_tools,
            readonly_dirs=readonly_dirs,
        )
        resume_id = getattr(worker_session, "resume_id", None)
        if resume_id is not None:
            cmd.extend(["--resume", resume_id])

        def _result_output_files() -> list[Path]:
            # A read-only turn cannot have materialized artifacts. Recursively
            # scanning a large repository here made a correctly terminated
            # Coordinator spend minutes in cleanup after hitting its budget.
            if mcp_endpoint or set(allowed_tools).issubset({"Read"}):
                return []
            return scan_output_files(worktree)

        process_env = self._env(runtime_env)
        if mcp_endpoint:
            cmd.remove("--dangerously-skip-permissions")
            process_env["MAC_MCP_TOKEN"] = mcp_endpoint["headers"][0]["value"].removeprefix("Bearer ")
            config = {"mcpServers": {"mac": {
                "type": "http", "url": mcp_endpoint["url"],
                "headers": {"Authorization": "Bearer ${MAC_MCP_TOKEN}"},
            }}}
            cmd[cmd.index("--allowedTools") + 1] += ",mcp__mac__list_agents,mcp__mac__delegate_tasks"
            if mcp_endpoint.get("verify_shell"):
                cmd[cmd.index("--allowedTools") + 1] += ",mcp__mac__verify_shell"
            if writer:
                cmd[cmd.index("--allowedTools") + 1] += ",mcp__mac__write_file"
            cmd.extend(["--mcp-config", json.dumps(config), "--strict-mcp-config",
                        "--permission-mode", "dontAsk"])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(worktree),
            env=process_env,
            # Claude tool_use events are one JSON line and Write/Edit inputs
            # can contain an entire artifact. The asyncio default (~64 KiB)
            # is too small for second-round planning artifacts.
            limit=_STREAM_READER_LIMIT,
            # Put Claude and any tool subprocesses it launches in their own
            # process group so cancellation terminates the whole execution.
            start_new_session=os.name != "nt",
        )
        if task_id:
            self._processes[task_id] = proc
            with _ACTIVE_PROCESS_LOCK:
                _ACTIVE_PROCESSES[task_id] = proc
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        result_event: dict[str, Any] | None = None
        tool_calls: list[dict[str, Any]] = []
        # The CLI emits cumulative assistant snapshots: the same thinking /
        # text / tool_use block reappears in every later snapshot of the same
        # message.  Forward each block once, otherwise every thinking card is
        # shown to the user N times.
        seen_progress_texts: set[str] = set()
        seen_tool_use_keys: set[str] = set()

        stdout_queue: asyncio.Queue[Any] = asyncio.Queue()
        stderr_queue: asyncio.Queue[Any] = asyncio.Queue()

        async def _read_stream(stream: asyncio.StreamReader, queue: asyncio.Queue[Any]) -> None:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\n")
                await queue.put(text)

        async def _send_message(msg: dict[str, Any]) -> None:
            line = json.dumps(msg, ensure_ascii=False)
            if proc.stdin is None:
                return
            proc.stdin.write((line + "\n").encode("utf-8"))
            await proc.stdin.drain()

        # Sentinel: when _read_stream finishes (stdout pipe closed),
        # put this into the queue so the main loop can exit early
        # instead of waiting forever.
        _STREAM_CLOSED = object()

        class _StreamError:
            def __init__(self, error: BaseException):
                self.error = error

        async def _read_stream_with_sentinel():
            try:
                await _read_stream(proc.stdout, stdout_queue)
            except BaseException as exc:
                await stdout_queue.put(_StreamError(exc))
            finally:
                await stdout_queue.put(_STREAM_CLOSED)

        stdout_task = asyncio.create_task(_read_stream_with_sentinel())
        stderr_task = asyncio.create_task(_read_stream(proc.stderr, stderr_queue))
        tool_process_guard = _DetachedToolProcessGuard(
            proc.pid,
            max_age_seconds=float(process_env["BASH_DEFAULT_TIMEOUT_MS"]) / 1000.0,
            max_total_active_seconds=float(
                process_env["MAC_TOOL_TOTAL_TIMEOUT_MS"]
            ) / 1000.0,
        )
        tool_total_budget_logged = False

        def _cleanup_process() -> None:
            if not task_id:
                return
            if self._processes.get(task_id) is proc:
                del self._processes[task_id]
            with _ACTIVE_PROCESS_LOCK:
                if _ACTIVE_PROCESSES.get(task_id) is proc:
                    del _ACTIVE_PROCESSES[task_id]

        # Send the user prompt immediately.  The stream-json process may not
        # emit any output (including the init event) until it sees input.
        await _send_message({
            "type": "user",
            "message": {"role": "user", "content": task_prompt},
        })

        try:
            loop = asyncio.get_event_loop()
            deadline = loop.time() + timeout_seconds


            while True:
                overdue_groups = tool_process_guard.poll()
                if overdue_groups:
                    logger.warning(
                        "terminated overdue detached tool process groups; "
                        "task_id=%s groups=%s",
                        task_id,
                        overdue_groups,
                    )
                if (
                    tool_process_guard.total_budget_exceeded
                    and not tool_total_budget_logged
                ):
                    tool_total_budget_logged = True
                    logger.warning(
                        "agent cumulative subprocess budget exceeded; "
                        "task_id=%s budget_seconds=%.1f observed_seconds=%.1f",
                        task_id,
                        tool_process_guard.max_total_active_seconds,
                        tool_process_guard.total_active_seconds,
                    )
                if tool_process_guard.total_budget_exceeded:
                    # The cumulative budget is a turn-level deadline, not a
                    # per-command timeout.  Merely killing the current detached
                    # command lets the model immediately issue another Bash
                    # call and spin until the separate tool-count limit.  Stop
                    # the owning CLI as soon as the cumulative budget is spent.
                    if proc.returncode is None:
                        if os.name != "nt":
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        else:
                            proc.kill()
                    return AgentRuntimeResult(
                        success=False,
                        output_json=None,
                        output_files=_result_output_files(),
                        logs=(
                            "Cumulative subprocess budget exceeded: "
                            f"allowed {tool_process_guard.max_total_active_seconds:.1f}s"
                        ),
                        cost_info=None,
                        tool_calls=tool_calls,
                    )
                remaining = deadline - loop.time()
                if remaining <= 0:
                    logger.info("EXIT deadline reached (task=%s)", task_id)
                    break
                # Poll in short intervals so we can detect a dead process
                # early instead of waiting until the deadline.
                # Keep the guard responsive even while the CLI is quiet; a
                # five-second queue wait allowed detached commands to overshoot
                # a turn budget and still return a seemingly successful result.
                poll_timeout = min(0.25, remaining)
                try:
                    line = await asyncio.wait_for(stdout_queue.get(), timeout=poll_timeout)
                except asyncio.TimeoutError:
                    # If the subprocess has already exited, there will be
                    # no more events — bail out instead of waiting until
                    # the deadline.
                    if proc.returncode is not None:
                        break

                    continue

                # Stream-closed sentinel — the subprocess stdout pipe
                # has been closed, so no more events will arrive.  Bail out
                # even if the asyncio process object hasn't updated yet.
                if line is _STREAM_CLOSED:
                    break
                if isinstance(line, _StreamError):
                    raise RuntimeError(
                        f"Claude stdout reader failed: {line.error}"
                    ) from line.error

                # Strip ANSI escape sequences for diagnostics.
                clean_line = strip_ansi(line).rstrip()
                stdout_lines.append(clean_line)

                event = try_parse_json(clean_line)
                if event is None:
                    continue

                event_type = event.get("type")

                logger.info(
                    "EVENT %s (task=%s)", event_type, task_id,
                )

                if (
                    worker_session is not None
                    and event_type == "system"
                    and event.get("subtype") == "init"
                ):
                    session_id = event.get("session_id")
                    if session_id:
                        worker_session.started(session_id)
                elif event_type == "assistant":
                    msg = event.get("message", {})
                    content = msg.get("content", [])
                    if isinstance(content, dict):
                        content = [content]
                    for block in content:
                        if block.get("type") in ("thinking", "text") and progress_callback:
                            full_text = block.get("text", "")
                            txt = redact_text(full_text)[:500]
                            if txt.strip() and full_text not in seen_progress_texts:
                                seen_progress_texts.add(full_text)
                                await progress_callback(
                                    "commentary"
                                    if block.get("type") == "text"
                                    else "thinking",
                                    txt.strip()
                                    if block.get("type") == "text"
                                    else "",
                                )
                        if block.get("type") == "tool_use":
                            tool_key = block.get("id") or json.dumps(
                                [block.get("name"), block.get("input")],
                                sort_keys=True,
                                default=str,
                            )
                            if tool_key in seen_tool_use_keys:
                                continue
                            seen_tool_use_keys.add(tool_key)
                            tool_calls.append({
                                "name": block.get("name"),
                                "input": summarize_tool_input(block),
                            })
                            if (
                                max_tool_calls is not None
                                and len(tool_calls) > max_tool_calls
                            ):
                                logger.warning(
                                    "agent tool-call budget exceeded; task_id=%s "
                                    "budget=%s observed=%s",
                                    task_id,
                                    max_tool_calls,
                                    len(tool_calls),
                                )
                                if os.name != "nt":
                                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                                else:
                                    proc.kill()
                                return AgentRuntimeResult(
                                    success=False,
                                    output_json=None,
                                    output_files=_result_output_files(),
                                    logs=(
                                        "Tool-call budget exceeded: "
                                        f"allowed {max_tool_calls}"
                                    ),
                                    cost_info=None,
                                    tool_calls=tool_calls,
                                )
                            if progress_callback:
                                await progress_callback("tool", json.dumps({
                                    "name": block.get("name"),
                                    "input": summarize_tool_input(block),
                                }))
                            logger.info(
                                "TOOL %s delegated to Claude CLI (task=%s)",
                                block.get("name"), task_id,
                            )



                elif event_type == "result":
                    result_event = event
                    break

            # Drain stderr for diagnostics.
            while not stderr_task.done():
                try:
                    line = await asyncio.wait_for(stderr_queue.get(), timeout=1.0)
                    stderr_lines.append(line)
                except asyncio.TimeoutError:
                    break

            logs = "\n".join(stdout_lines + ["--- stderr ---"] + stderr_lines)

            if result_event:
                if openrouter.is_free_worker("claude_code", self.model):
                    # The CLI's Anthropic price estimate is not an OpenRouter charge.
                    result_event["total_cost_usd"] = 0
                # Detect API-level errors (e.g. DeepSeek 402 Insufficient Balance,
                # rate limits, network failures) before attempting JSON parse.
                # Claude Code CLI surfaces these as ``is_error: true`` plus a
                # ``result`` string like "API Error: 402 Insufficient Balance".
                # Without this check, we report a misleading "result is not a
                # JSON object" message that hides the real cause.
                api_error = extract_api_error(result_event)
                if api_error:
                    api_failure = api_failure_metadata(
                        result_event, api_error
                    )
                    logger.warning(
                        "agent API error; task_id=%s error=%s",
                        task_id,
                        api_error,
                    )
                    return AgentRuntimeResult(
                        success=False,
                        output_json=None,
                        output_files=_result_output_files(),
                        logs=logs + f"\nAPI error: {api_error}",
                        cost_info=extract_cost_info(result_event),
                        tool_calls=tool_calls,
                        failure=api_failure,
                    )
                if worker_session and not worker_session.confirmed:
                    return AgentRuntimeResult(
                        False, None, [], logs, extract_cost_info(result_event), tool_calls,
                        failure={"provider": "claude_code", "message": "Claude worker session ID missing"},
                    )
                raw_result = str(result_event.get("result", "") or "")
                if output_schema is None:
                    return AgentRuntimeResult(
                        success=not result_event.get("is_error", False),
                        output_json=None,
                        output_files=_result_output_files(),
                        logs=logs,
                        cost_info=extract_cost_info(result_event),
                        tool_calls=tool_calls,
                        raw_result=raw_result.strip() or None,
                    )
                output_json = parse_json_output(raw_result)
                if output_json is None:
                    preview = raw_result[:500]
                    logger.warning(
                        "agent output JSON parse failed; task_id=%s preview=%r",
                        task_id,
                        preview,
                    )
                    return AgentRuntimeResult(
                        success=False,
                        output_json=None,
                        output_files=_result_output_files(),
                        logs=logs + "\nInvalid agent output: result is not a JSON object",
                        cost_info=extract_cost_info(result_event),
                        tool_calls=tool_calls,
                        raw_result=raw_result.strip() or None,
                    )
                output_json = normalize_optional_nulls(
                    redact_secrets(output_json), output_schema
                )
                contract_error = validate_agent_output(output_json, output_schema)
                if contract_error:
                    try:
                        preview = json.dumps(output_json, ensure_ascii=False)[:800]
                    except (TypeError, ValueError):
                        preview = repr(output_json)[:800]
                    logger.warning(
                        "agent output schema validation failed; task_id=%s error=%s preview=%s",
                        task_id,
                        contract_error,
                        preview,
                    )
                    return AgentRuntimeResult(
                        success=False,
                        output_json=None,
                        output_files=_result_output_files(),
                        logs=logs + f"\nInvalid agent output: {contract_error}",
                        cost_info=extract_cost_info(result_event),
                        tool_calls=tool_calls,
                        raw_result=str(raw_result or "").strip() or None,
                    )
                return AgentRuntimeResult(
                    success=not result_event.get("is_error", False) and output_json is not None,
                    output_json=output_json,
                    output_files=_result_output_files(),
                    logs=logs,
                    cost_info=extract_cost_info(result_event),
                    tool_calls=tool_calls,
                )

            return AgentRuntimeResult(
                success=False,
                output_json=None,
                output_files=[],
                logs="No result event received before timeout",
                cost_info=None,
                tool_calls=tool_calls,
            )

        finally:
            tool_process_guard.poll()
            tool_process_guard.cleanup()
            _cleanup_process()
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                if proc.returncode is None:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                pass
            stdout_task.cancel()
            stderr_task.cancel()
