"""Persistent Claude Code sessions hosted through Anthropic's native SDK.

The SDK owns the tool loop, context, permissions and subprocess protocol.
MAC only translates public events and interaction requests. Protocol reference:
claude-agent-sdk-python 0.2.168 and Claude Code sdk-tools.d.ts (2.1.150).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

import psutil
from claude_agent_sdk import (
    AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, CLIConnectionError,
    PermissionResultAllow, PermissionResultDeny, PermissionUpdate, ResultMessage, SystemMessage,
    TextBlock, ToolResultBlock, ToolUseBlock, UserMessage,
    create_sdk_mcp_server, tool as sdk_tool,
)

from mac_system.agents.approval_adapter import UserInputRequest, operation_approval
from mac_system.agents.root_runtime import (
    ProjectLeadRuntime, ProjectLeadRuntimeError, ToolContext, TurnResult, TurnSuperseded,
    _isolated_project_process_env, finish_cleanup,
)
from mac_system.utils.redaction import redact_text

logger = logging.getLogger(__name__)

_IDLE_GRACE_SECONDS = 2
_ABORTED = {"aborted_streaming", "aborted_tools"}


def _session_rule(name, context):
    """Only expose a native, unambiguous session rule for the requested tool."""
    suggestions = getattr(context, "suggestions", None)
    if (getattr(context, "agent_id", None) or not isinstance(suggestions, list)
            or len(suggestions) != 1 or not isinstance(suggestions[0], PermissionUpdate)):
        return None
    update = suggestions[0]
    if (update.type != "addRules" or update.destination != "session" or update.behavior != "allow"
            or update.mode is not None or update.directories is not None
            or not isinstance(update.rules, list) or len(update.rules) != 1):
        return None
    rule = update.rules[0]
    if getattr(rule, "tool_name", None) != name:
        return None
    content = rule.rule_content
    if content is not None and (not isinstance(content, str) or not content.strip()):
        return None
    scope = f"{name}({content})" if content else f"{name} 的全部操作"
    if len(scope) > 160 or not scope.isprintable() or redact_text(scope) != scope:
        return None
    # Freeze the SDK suggestion before displaying it. Never change its destination.
    return PermissionUpdate.from_dict(update.to_dict()), f"仅当前 Claude Code 会话允许 {scope}"


def claude_runtime_env(settings) -> dict[str, str]:
    """Provider credentials/models the Claude CLI needs, from MAC settings."""

    env = {}
    for field, key in (
        ("anthropic_api_key", "ANTHROPIC_API_KEY"),
        ("anthropic_auth_token", "ANTHROPIC_AUTH_TOKEN"),
        ("anthropic_base_url", "ANTHROPIC_BASE_URL"),
        ("anthropic_default_opus_model", "ANTHROPIC_DEFAULT_OPUS_MODEL"),
        ("anthropic_default_sonnet_model", "ANTHROPIC_DEFAULT_SONNET_MODEL"),
        ("anthropic_default_haiku_model", "ANTHROPIC_DEFAULT_HAIKU_MODEL"),
        ("claude_code_effort_level", "CLAUDE_CODE_EFFORT_LEVEL"),
    ):
        value = getattr(settings, field, None)
        if value:
            env[key] = value
    return env


class _PromptStream:
    """SDK 0.2.168 takes its write lock before calling the stdin stream."""

    def __init__(self, stream, check):
        self.stream, self.check, self.sender = stream, check, asyncio.current_task()

    async def send(self, data):
        if asyncio.current_task() is self.sender:
            self.check()
        await self.stream.send(data)

    async def aclose(self):
        await self.stream.aclose()


class ClaudeCodeThread(ProjectLeadRuntime):
    provider_id = "claude_code"
    display_name = "Claude Code"

    def __init__(self, *, claude_bin, cwd: Path, tools, event_handler=None,
                 server_request_handler=None, model=None, env=None,
                 silence_timeout_seconds=300, append_system_prompt=None,
                 builtin_tools=None, strict_mcp_config=False,
                 setting_sources=None):
        self.claude_bin, self.cwd = str(claude_bin), Path(cwd)
        self.thread_id = self.active_turn_id = None
        self.active_model = model
        self.env = dict(env or {})
        self.silence_timeout_seconds = silence_timeout_seconds
        self.append_system_prompt = append_system_prompt
        self.builtin_tools = builtin_tools
        self.strict_mcp_config = strict_mcp_config
        self.setting_sources = (
            ["user", "project", "local"]
            if setting_sources is None
            else list(setting_sources)
        )
        self.update_bindings(tools=tools, event_handler=event_handler,
                             server_request_handler=server_request_handler)
        self._client = self._reader = None
        self._inbound = asyncio.Queue()
        self._turn_lock = asyncio.Lock()
        self._input_lock = asyncio.Lock()
        self._terminal = asyncio.Event()
        self._terminal.set()
        self._pending_inputs = set()
        self._delegations = set()
        self._requests = 0
        self._steered = False
        self._interrupted = False
        self._closed = False

    def update_bindings(self, *, tools, event_handler, server_request_handler):
        self.tools = {item.name: item for item in tools}
        self.event_handler = event_handler
        self.server_request_handler = server_request_handler

    def _mcp_tool(self, definition):
        async def invoke(arguments):
            # Resolve the current binding; engines change between host turns.
            current = self.tools[definition.name]
            context = ToolContext(self.thread_id, self.active_turn_id,
                                  str(uuid4()), current.name, self._delegations)
            self._requests += 1
            try:
                value = (current.handler(arguments, context)
                         if len(inspect.signature(current.handler).parameters) >= 2
                         else current.handler(arguments))
                if current.mcp_only and inspect.isawaitable(value):
                    # The SDK owns the caller. Only cancel MAC's child operation.
                    task = asyncio.ensure_future(value)
                    self._delegations.add(task)
                    try:
                        value = await task
                    finally:
                        self._delegations.discard(task)
                elif inspect.isawaitable(value):
                    value = await value
                return {"content": [{"type": "text", "text": (
                    value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                )}]}
            finally:
                self._requests -= 1
        return sdk_tool(definition.name, definition.description, definition.input_schema)(invoke)

    async def _connect(self, *, resume):
        if self._client is not None:
            raise ProjectLeadRuntimeError("Claude session is already attached")
        # SDK merges overrides into os.environ. Empty removed keys as well as
        # cleaning PATH so child tools cannot inherit MAC's virtualenv.
        isolated = _isolated_project_process_env(os.environ)
        env = {key: "" for key in os.environ if key not in isolated}
        env.update(isolated)
        env.update(self.env)
        env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] = "1"
        system_prompt = {"type": "preset", "preset": "claude_code"}
        if self.append_system_prompt:
            system_prompt["append"] = self.append_system_prompt
        options = ClaudeAgentOptions(
            cli_path=self.claude_bin, cwd=self.cwd, model=self.active_model,
            resume=self.thread_id if resume else None,
            session_id=None if resume else self.thread_id,
            system_prompt=system_prompt,
            setting_sources=self.setting_sources,
            permission_mode="default", can_use_tool=self._permission,
            mcp_servers={"mac": create_sdk_mcp_server(
                "mac", tools=[self._mcp_tool(item) for item in self.tools.values()])},
            tools=self.builtin_tools,
            disallowed_tools=(["Agent", "Task"] if "delegate_tasks" in self.tools else []),
            strict_mcp_config=self.strict_mcp_config,
            extra_args={"replay-user-messages": None}, env=env,
            # Provider stderr may contain tool output; it is not a public event.
            stderr=lambda _line: None,
        )
        self._client = ClaudeSDKClient(options)
        self._inbound = asyncio.Queue()
        self._closed = False
        try:
            await self._client.connect()
        except BaseException as exc:
            try:
                await self.close()
            except (ProjectLeadRuntimeError, OSError) as cleanup_error:
                # A failed cleanup must not look like a retryable startup failure.
                raise RuntimeError(f"Claude Code startup cleanup failed: {cleanup_error}") from cleanup_error
            # The SDK wraps control-request timeouts in a plain Exception.
            if isinstance(exc, Exception) and isinstance(exc.__cause__, TimeoutError):
                raise ProjectLeadRuntimeError(str(exc)) from exc
            raise
        self._reader = asyncio.create_task(self._read_messages())

    async def create_thread(self, *, session_start_source=None):
        self.thread_id = str(uuid4())
        await self._connect(resume=False)
        return self.thread_id

    async def resume_thread(self, thread_id):
        self.thread_id = thread_id
        await self._connect(resume=True)
        return self.thread_id

    async def _read_messages(self):
        try:
            async for message in self._client.receive_messages():
                await self._inbound.put(message)
        except Exception as exc:
            await self._inbound.put(ProjectLeadRuntimeError(str(exc)))
        finally:
            await self._inbound.put(ProjectLeadRuntimeError("Claude Code connection closed"))

    async def _start_input(self, text):
        if not self.before_turn_start:
            return await self._send_input(text)
        # Keep SDK serialization, control messages and lock ownership intact.
        # Only this client's initial query uses the temporary stream wrapper.
        transport = getattr(self._client, "_transport", None)
        stream = getattr(transport, "_stdin_stream", None)
        if stream is None:
            raise ProjectLeadRuntimeError("Claude SDK input stream unavailable for automatic continuation")
        wrapped = _PromptStream(stream, self.check_turn_start)
        transport._stdin_stream = wrapped
        try:
            await self._send_input(text)
        except CLIConnectionError as exc:
            if isinstance(exc.__cause__, TurnSuperseded):
                raise exc.__cause__
            raise
        finally:
            if transport._stdin_stream is wrapped:
                transport._stdin_stream = stream

    async def _send_input(self, text, *, human=True):
        message_id = str(uuid4())
        self._pending_inputs.add(message_id)
        async def message():
            yield {"type": "user", "uuid": message_id,
                   "message": {"role": "user", "content": text},
                   **({"origin": {"kind": "human"}} if human else {}),
                   "parent_tool_use_id": None}
        try:
            await self._client.query(message(), session_id=self.thread_id)
        except BaseException:
            self._pending_inputs.discard(message_id)
            raise

    async def run_turn(self, text, *, output_schema=None):
        if output_schema is not None:
            raise ProjectLeadRuntimeError("Claude session output schema cannot change per turn")
        async with self._turn_lock:
            if self._client is None or self._closed:
                raise ProjectLeadRuntimeError("Claude session is not connected")
            self.active_turn_id = turn_id = str(uuid4())
            self._terminal.clear()
            self._pending_inputs.clear()
            self._steered = False
            self._interrupted = False
            events, tool_ids = [], {}
            pending_text = None
            result = None
            result_text = ""
            last_state = None
            native_idle = False
            further_activity = False

            def can_finish_without_idle():
                return (
                    result is not None
                    and result.deferred_tool_use is None
                    and last_state != "requires_action"
                    and not (
                        self._interrupted or self._pending_inputs
                        or self._requests or tool_ids or further_activity
                    )
                )

            async def complete_text(phase):
                nonlocal pending_text
                if pending_text:
                    await self.report_activity(events, {
                        "id": pending_text[0], "type": "agentMessage",
                        "text": pending_text[1], "phase": phase}, completed=True)
                    pending_text = None

            async def begin_text(value):
                nonlocal pending_text
                await complete_text("commentary")
                pending_text = (str(uuid4()), value)
                await self.report_activity(events, {
                    "id": pending_text[0], "type": "agentMessage", "text": ""}, completed=False)
                await self.report_text(events, pending_text[0], value)

            try:
                await self.report_turn(events)
                async with self._input_lock:
                    await self._start_input(text)
                while True:
                    # A native result ends the prompt. Give the CLI a short
                    # chance to report idle or reveal further work.
                    waiting_for_idle = can_finish_without_idle()
                    timeout = self.silence_timeout_seconds
                    if waiting_for_idle:
                        timeout = min(timeout, _IDLE_GRACE_SECONDS)
                    try:
                        message = await asyncio.wait_for(self._inbound.get(), timeout)
                    except asyncio.TimeoutError as exc:
                        if not waiting_for_idle:
                            if self._requests or tool_ids:
                                continue
                            logger.warning(
                                "Claude Code stream timed out (session=%s turn=%s "
                                "native_result=%s last_session_state=%s pending_inputs=%d "
                                "steered=%s further_activity=%s)",
                                self.thread_id, turn_id, result is not None, last_state,
                                len(self._pending_inputs), self._steered, further_activity,
                            )
                            raise ProjectLeadRuntimeError(
                                "Claude Code stream stopped responding"
                            ) from exc
                        message = None
                    if isinstance(message, Exception):
                        raise message
                    if isinstance(message, SystemMessage):
                        if message.subtype == "init":
                            native_id = message.data.get("session_id")
                            if native_id and native_id != self.thread_id:
                                raise ProjectLeadRuntimeError("Claude resumed a different session")
                            self.active_model = message.data.get("model") or self.active_model
                        elif message.subtype == "compact_boundary":
                            # The SDK reports a completed boundary, without
                            # a corresponding start time. Keep summaries private.
                            await self.report_activity(events, {
                                "id": str(uuid4()), "type": "contextCompaction",
                            }, completed=True)
                        elif message.subtype == "session_state_changed":
                            last_state = message.data.get("state")
                            native_idle = last_state == "idle"
                            if result is not None and last_state in {"running", "requires_action"}:
                                further_activity = True
                        elif (message.subtype == "task_started"
                              and message.data.get("task_type") in {"local_agent", "local_workflow"}):
                            further_activity = True
                    elif isinstance(message, UserMessage) and not message.parent_tool_use_id:
                        if message.uuid in self._pending_inputs:
                            self._pending_inputs.remove(message.uuid)
                            result = None
                            native_idle = False
                            await complete_text("commentary")
                        elif message.origin and message.origin.get("kind") != "human":
                            further_activity = True
                        if isinstance(message.content, list):
                            for block in message.content:
                                if isinstance(block, ToolResultBlock) and block.tool_use_id in tool_ids:
                                    item = tool_ids.pop(block.tool_use_id)
                                    await self.report_activity(events, item, completed=True)
                    elif isinstance(message, AssistantMessage) and not message.parent_tool_use_id:
                        native_idle = False
                        if result is not None:
                            further_activity = True
                        self.active_model = message.model
                        for block in message.content:
                            if isinstance(block, TextBlock) and block.text.strip():
                                await begin_text(block.text)
                            elif isinstance(block, ToolUseBlock):
                                await complete_text("commentary")
                                item = {"id": block.id, "type": "dynamicToolCall", "tool": block.name}
                                tool_ids[block.id] = item
                                await self.report_activity(events, item, completed=False)
                    elif isinstance(message, ResultMessage):
                        if message.session_id != self.thread_id:
                            raise ProjectLeadRuntimeError("Claude result belongs to another session")
                        # Background notifications have their own native results.
                        if message.origin is None or message.origin.get("kind") == "human":
                            # A native cancellation can also originate in a
                            # permission callback, before a steer is acknowledged.
                            if message.terminal_reason in _ABORTED:
                                self._interrupted = True
                            if self._pending_inputs and not self._interrupted:
                                continue
                            result = message
                            result_text = (
                                message.result or (pending_text[1] if pending_text else "")
                            ).strip()
                        else:
                            further_activity = True
                    async with self._input_lock:
                        # Recheck after the wait because steer may have queued
                        # a new input while the grace period was running.
                        idle_grace_elapsed = message is None and can_finish_without_idle()
                        # The SDK's cancellation result is terminal even when
                        # the interrupted tool never emits a separate idle.
                        aborted = result is not None and result.terminal_reason in _ABORTED
                        if (result is None or not (native_idle or idle_grace_elapsed or aborted)
                                or (self._pending_inputs and not self._interrupted)):
                            continue
                        if idle_grace_elapsed:
                            logger.info(
                                "Claude Code finished from native result without idle "
                                "(session=%s turn=%s last_session_state=%s)",
                                self.thread_id, turn_id, last_state,
                            )
                        interrupted = self._interrupted or aborted
                        final = result_text
                        status = ("interrupted" if interrupted else "completed"
                                  if not result.is_error and result.subtype == "success" and final
                                  else "failed")
                        if status == "completed":
                            if not pending_text or pending_text[1] != final:
                                await begin_text(final)
                            await complete_text("final_answer")
                        else:
                            await complete_text("commentary")
                        terminal = {"id": turn_id, "status": status}
                        if status == "failed":
                            terminal["error"] = {"message": "; ".join(result.errors or [])
                                                 or result.result or result.subtype}
                        await self.report_turn(events, terminal=terminal)
                        self.active_turn_id = None
                        return TurnResult(self.thread_id, turn_id, status,
                                          final if status == "completed" else None, tuple(events))
            except BaseException:
                # A dropped transport must not leave a writer running behind a
                # failed host turn. Never silently retry a submitted prompt.
                await self.close()
                raise
            finally:
                self.active_turn_id = None
                try:
                    if self._delegations:
                        for task in self._delegations:
                            if not getattr(task, "cancelling", lambda: False)():
                                task.cancel()
                        await finish_cleanup(asyncio.gather(*self._delegations, return_exceptions=True))
                finally:
                    self._terminal.set()

    async def _permission(self, name, arguments, context):
        if self._interrupted or self._closed:
            return PermissionResultDeny(message="Turn stopped", interrupt=True)
        if name in {f"mcp__mac__{key}" for key in self.tools}:
            return PermissionResultAllow()
        if self.server_request_handler is None or self.active_turn_id is None:
            return PermissionResultDeny(message="No active MAC interaction handler")
        self._requests += 1
        try:
            if name == "AskUserQuestion":
                native_questions = arguments.get("questions", [])
                questions = []
                for index, question in enumerate(native_questions):
                    title = question["question"]
                    options = question.get("options", [])
                    # Existing mobile cards are single-select. Preserve all
                    # native choices in text when Claude requests multiple.
                    if question.get("multiSelect"):
                        title += "\n可选多项，请填写选项名称：\n" + "\n".join(
                            f"{o['label']}：{o.get('description', '')}" for o in options)
                        options = None
                    questions.append({"id": str(index), "header": question.get("header", "选择"),
                                      "question": title, "options": options, "isOther": True})
                response = await self._host_request(
                    UserInputRequest(context.tool_use_id, questions))
                answers = response.get("answers", {})
                if any(not answers.get(str(i), {}).get("answers") for i in range(len(questions))):
                    return PermissionResultDeny(message="Question was cancelled or unanswered")
                return PermissionResultAllow(updated_input={**arguments, "answers": {
                    q["question"]: ", ".join(answers[str(i)]["answers"])
                    for i, q in enumerate(native_questions)}})
            # Only the native one-use allow response is eligible for a project grant.
            session = _session_rule(name, context)
            binding = self.thread_id, self.active_turn_id, self._client
            response = await self._host_request(operation_approval(
                runtime=self, pending=lambda: not self._closed and not self._interrupted,
                item_id=context.tool_use_id, cwd=str(self.cwd),
                reason=context.description or f"Claude Code 请求使用 {name}",
                command=(arguments.get("command") or "") if name == "Bash"
                        else f"{name} {json.dumps(arguments, ensure_ascii=False)}",
                choices=(("accept", "acceptForSession", "decline", "cancel")
                         if session else ("accept", "decline", "cancel")),
                session_description=session[1] if session else None,
            ))
            decision = response.get("decision")
            if decision == "acceptForSession":
                if (not session or self._closed or self._interrupted
                        or binding != (self.thread_id, self.active_turn_id, self._client)):
                    return PermissionResultDeny(message="No matching live Claude Code session rule")
                return PermissionResultAllow(updated_permissions=[session[0]])
            if decision == "cancel":
                self._interrupted = True
            return (PermissionResultAllow() if decision == "accept" else
                    PermissionResultDeny(message="MAC declined the operation", interrupt=decision == "cancel"))
        finally:
            self._requests -= 1

    async def notify_completion(self, thread_id, turn_id, text):
        async with self._input_lock:
            if (self._closed or self._interrupted or
                    (thread_id, turn_id) != (self.thread_id, self.active_turn_id)):
                return
            # SDK hosts may only stamp human provenance. Leave it unset here.
            await self._send_input(text, human=False)

    async def steer(self, turn_id, text):
        async with self._input_lock:
            if not self.active_turn_id or turn_id != self.active_turn_id:
                raise ProjectLeadRuntimeError("Claude active turn changed; input was not submitted")
            self._steered = True
            await self._send_input(text)

    async def interrupt(self, turn_id=None):
        if not self.active_turn_id:
            return False
        if turn_id is not None and turn_id != self.active_turn_id:
            raise ProjectLeadRuntimeError("Claude active turn changed")
        self._interrupted = True
        await self._client.interrupt()
        await asyncio.wait_for(self._terminal.wait(), 30)
        return True

    async def close(self):
        self._closed = True
        client, self._client = self._client, None
        if client is not None:
            # SDK 0.2.168 reaps its CLI. Also retain identities of child tools
            # before disconnect, so a switch cannot leave old writers behind.
            process = getattr(getattr(client, "_transport", None), "_process", None)
            children = []
            if process is not None:
                try:
                    children = psutil.Process(process.pid).children(recursive=True)
                except psutil.NoSuchProcess:
                    pass
            await client.disconnect()
            for child in reversed(children):
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            if children:
                _, alive = await asyncio.to_thread(psutil.wait_procs, children, timeout=3)
                for child in alive:
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
                _, alive = await asyncio.to_thread(psutil.wait_procs, alive, timeout=3)
                if any(p.is_running() and p.status() != psutil.STATUS_ZOMBIE for p in alive):
                    raise ProjectLeadRuntimeError("Claude child tools have not stopped")
        if self._reader:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        await self._inbound.put(ProjectLeadRuntimeError("Claude Code connection closed"))
        self._terminal.set()
