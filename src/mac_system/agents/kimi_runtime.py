"""Persistent Kimi Project Lead using Kimi CLI's native Wire 1.3 protocol.

Kimi owns tools, context and its agent loop. Only public events are projected;
ThinkPart and subagent conversations never enter MAC's handoff/history.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import tempfile
from pathlib import Path
from uuid import uuid4

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from mac_system.agents.process_lifecycle import stop_process_tree
from mac_system.agents.approval_adapter import UserInputRequest, operation_approval
from mac_system.agents.local_mcp import MacMCP
from mac_system.agents.root_runtime import (
    NativeApprovalHandler, ProjectLeadRuntime, ProjectLeadRuntimeError, ToolContext, request_wire_approval,
    TurnResult, _DELEGATION_GUIDANCE, _isolated_project_process_env, finish_cleanup,
)
from mac_system.utils.redaction import redact_text


logger = logging.getLogger(__name__)


class KimiWireError(ProjectLeadRuntimeError):
    pass


KIMI_FLASH = "k3.2-flash"
KIMI_FLASH_KEY = f"kimi-code/{KIMI_FLASH}"


def _flash_profile(env: dict[str, str]) -> str:
    """Bind Flash to the CLI's own Kimi Code account, even with a stale model list."""
    share_dir = Path(env.get("KIMI_SHARE_DIR") or Path.home() / ".kimi").absolute()
    try:
        with (share_dir / "config.toml").open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise KimiWireError("无法读取 Kimi Code 配置，请用 Kimi CLI 登录后重试。") from exc
    provider = "managed:kimi-code"
    providers = data.get("providers")
    profile = providers.get(provider) if isinstance(providers, dict) else None
    if (not isinstance(profile, dict) or profile.get("type") != "kimi"
            or not profile.get("oauth")
            or str(profile.get("base_url", "")).rstrip("/") != "https://api.kimi.com/coding/v1"):
        raise KimiWireError("缺少 Kimi Code 官方登录配置，请用 Kimi CLI 登录后重试。")
    # CLI 1.17 resolves --model against its local table *before* applying
    # KIMI_MODEL_NAME. The older entry supplies only the same account binding.
    models = data.get("models")
    if not isinstance(models, dict):
        models = {}
    key = KIMI_FLASH_KEY if KIMI_FLASH_KEY in models else "kimi-code/kimi-for-coding"
    model = models.get(key)
    if not isinstance(model, dict) or model.get("provider") != provider:
        raise KimiWireError("请在 Kimi CLI 中使用 /model 刷新 Kimi Code 模型目录。")
    for name in ("KIMI_BASE_URL", "KIMI_API_KEY"):
        env.pop(name, None)
    env.update(KIMI_SHARE_DIR=str(share_dir), KIMI_MODEL_NAME=KIMI_FLASH, KIMI_MODEL_MAX_CONTEXT_SIZE="1048576",
               KIMI_MODEL_CAPABILITIES="thinking,image_in,video_in")
    return key


def kimi_mcp_options(directory: Path, endpoint: dict, *, worker: bool) -> list[str]:
    """A per-process agent spec and MCP file replace native delegation in managed mode."""
    spec = directory / "agent.yaml"
    config = directory / "mcp.json"
    if worker:
        # No native filesystem, shell, subagents, global MCP servers or skills.
        (directory / "system.md").write_text("Follow the supplied task contract.", encoding="utf-8")
        skills = directory / "skills"
        skills.mkdir()
        agent = {"name": "mac-worker", "system_prompt_path": "system.md", "tools": [], "subagents": {}}
    else:
        agent = {
            "extend": "default", "subagents": {},
            "exclude_tools": ["kimi_cli.tools.multiagent:Task", "kimi_cli.tools.multiagent:CreateSubagent"],
            "system_prompt_args": {"ROLE_ADDITIONAL": _DELEGATION_GUIDANCE},
        }
    spec.write_text(json.dumps({"version": 1, "agent": agent}), encoding="utf-8")
    server = {"url": endpoint["url"], "headers": {
        entry["name"]: entry["value"] for entry in endpoint["headers"]
    }}
    with config.open("x", encoding="utf-8") as handle:
        config.chmod(0o600)
        json.dump({"mcpServers": {"mac": server}}, handle)
    options = ["--agent-file", str(spec), "--mcp-config-file", str(config)]
    if worker:
        options.extend(["--skills-dir", str(skills)])
    return options


class KimiWireThread(ProjectLeadRuntime):
    provider_id = "kimi_code"
    display_name = "Kimi"

    def __init__(self, *, kimi_bin, cwd, tools, event_handler=None,
                 server_request_handler=None, model=None, request_timeout_seconds=60,
                 silence_timeout_seconds=300, tool_timeout_seconds=600, agent_file=None, mcp_config_file=None):
        self.kimi_bin = str(kimi_bin)
        self.cwd = Path(cwd)
        self.active_model = model
        self.thread_id = None
        self.active_turn_id = None
        self.request_timeout_seconds = request_timeout_seconds
        self.silence_timeout_seconds = silence_timeout_seconds
        self.tool_timeout_seconds = max(silence_timeout_seconds, tool_timeout_seconds)
        self.agent_file = agent_file
        self.mcp_config_file = mcp_config_file
        self._mcp = self._launch_dir = None
        self._requests = 0
        self.update_bindings(tools=tools, event_handler=event_handler,
                             server_request_handler=server_request_handler)
        self._process = None
        self._reader = None
        self._stderr = None
        self._pending = {}
        self._closing = False
        self._interrupted = False
        self._sequence = 0
        self._prompt_id = None
        self._prompt_start: asyncio.Event | None = None
        self._inbound = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._terminal = asyncio.Event()
        self._terminal.set()

    def update_bindings(self, *, tools, event_handler, server_request_handler):
        self.tools = {t.name: t for t in tools}
        self.event_handler = event_handler
        self.server_request_handler = server_request_handler

    async def create_thread(self, *, session_start_source=None):
        return await self.resume_thread(str(uuid4()))

    async def resume_thread(self, thread_id):
        if self._process is not None:
            await self.close()
        self.thread_id = thread_id
        self._inbound = asyncio.Queue()
        self._closing = False
        # --yolo keeps parity with the Codex (approval_policy="never") and
        # Claude (--dangerously-skip-permissions) links: MAC centrally owns
        # approval surfacing, so the Kimi process must not emit an
        # ApprovalRequest per sensitive tool call.
        command = [self.kimi_bin, "--work-dir", str(self.cwd), "--session",
                   thread_id, "--wire", "--yolo"]
        if self.agent_file is not None:
            command += ["--agent-file", str(self.agent_file)]
        if self.mcp_config_file is not None:
            command += ["--mcp-config-file", str(self.mcp_config_file)]
        env = _isolated_project_process_env(os.environ)
        if self.active_model:
            profile = _flash_profile(env) if self.active_model == KIMI_FLASH else self.active_model
            command += ["--model", profile]
        try:
            if any(tool.mcp_only for tool in self.tools.values()):
                if self.agent_file is not None or self.mcp_config_file is not None:
                    raise KimiWireError("Cannot override an isolated Kimi agent profile")
                self._launch_dir = tempfile.TemporaryDirectory(prefix="mac-kimi-lead-")
                self._mcp = MacMCP(self, extensions_only=True)
                command += kimi_mcp_options(Path(self._launch_dir.name), await self._mcp.start(), worker=False)
            self._process = await asyncio.create_subprocess_exec(
                *command, cwd=str(self.cwd), env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
                limit=16 * 1024 * 1024,
            )
            self._reader = asyncio.create_task(self._read())
            self._stderr = asyncio.create_task(self._drain_stderr())
            result = await self._request("initialize", {
                "protocol_version": "1.3", "client": {"name": "mac-system", "version": "1.0"},
                "capabilities": {"supports_question": True},
                "external_tools": [{"name": t.name, "description": t.description,
                                    "parameters": t.input_schema} for t in self.tools.values() if not t.mcp_only],
            })
            if (result.get("external_tools") or {}).get("rejected"):
                raise KimiWireError("Kimi rejected MAC extension tools")
            return thread_id
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise

    def _next_id(self):
        self._sequence += 1
        return str(self._sequence)

    async def _write(self, message):
        async with self._write_lock:
            if message.get("method") == "prompt" and self._prompt_start is not None:
                if self._prompt_start.is_set():
                    return False
                # No await before stdin.write. Interrupts after the write
                # must cancel the provider's turn instead.
                self.check_turn_start()
                self._prompt_start = None
            if self._process is None or self._process.returncode is not None:
                raise KimiWireError("Kimi process is not running")
            self._process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await self._process.stdin.drain()
            return True

    async def _request(self, method, params=None):
        request_id = self._next_id()
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params or {}})
            return await asyncio.wait_for(future, self.request_timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise KimiWireError(f"Kimi {method} timed out") from exc
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def _read(self):
        error = "Kimi wire closed"
        try:
            while line := await self._process.stdout.readline():
                message = json.loads(line)
                request_id = message.get("id")
                if not message.get("method") and request_id in self._pending:
                    future = self._pending[request_id]
                    if not future.done():
                        if message.get("error"):
                            future.set_exception(KimiWireError(str(message["error"])))
                        else:
                            future.set_result(message.get("result") or {})
                else:
                    await self._inbound.put(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = f"Kimi wire error: {exc}"
        finally:
            if not self._closing:
                returncode = self._process.returncode if self._process else None
                if returncode not in (None, 0):
                    error = f"{error}; kimi exited with code {returncode}"
                logger.warning("%s", error)
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(KimiWireError(error))
            await self._inbound.put({"closed": error})

    async def _drain_stderr(self):
        # Native structured errors are surfaced through prompt responses.
        # Unstructured stderr (crashes, auth/balance errors) must reach MAC
        # logs; previously a silent exit left "wire closed" with no reason.
        mcp = self._mcp
        while line := await self._process.stderr.readline():
            line_text = line.decode(errors="replace").rstrip()
            if mcp:
                line_text = line_text.replace(mcp.token, "[REDACTED]")
            logger.warning("kimi stderr: %s", redact_text(line_text))

    async def run_turn(self, text, *, output_schema=None):
        if output_schema is not None:
            raise KimiWireError("Kimi Wire does not support native output schemas")
        async with self._turn_lock:
            start_cancelled = self._prompt_start = asyncio.Event()
            try:
                if (self._process is None or self._process.returncode is not None
                        or (self._reader is not None and self._reader.done())):
                    # Reconnect before submitting a new request, without
                    # replaying a prompt that may have executed tools.
                    await self.resume_thread(self.thread_id or str(uuid4()))
            except Exception:
                if not start_cancelled.is_set():
                    raise
            finally:
                self._prompt_start = None
            if start_cancelled.is_set():
                return TurnResult(self.thread_id or "", "", "interrupted", None, ())
            self._prompt_start = start_cancelled
            self.active_turn_id = str(uuid4())
            self._interrupted = False
            turn_id = self.active_turn_id
            self._terminal.clear()
            events, parts, requests, tool_ids = [], [], set(), {}
            message_id = None

            async def complete_public_message(phase):
                nonlocal message_id
                if message_id is not None:
                    await self.report_activity(events, {"id": message_id, "type": "agentMessage",
                                 "text": "".join(parts).strip(), "phase": phase}, completed=True)
                parts.clear()
                message_id = None

            self._prompt_id = self._next_id()
            try:
                await self.report_turn(events)
                prompt = {"id": self._prompt_id, "method": "prompt",
                          "params": {"user_input": text}}
                if start_cancelled.is_set() or not await self._write(prompt):
                    await self.report_turn(events, terminal={"id": turn_id, "status": "interrupted"})
                    return TurnResult(self.thread_id, turn_id, "interrupted", None, tuple(events))
                while True:
                    try:
                        message = await asyncio.wait_for(
                            self._inbound.get(),
                            self.tool_timeout_seconds if tool_ids else self.silence_timeout_seconds,
                        )
                    except asyncio.TimeoutError as exc:
                        for task in list(requests):
                            if task.done():
                                requests.remove(task)
                                task.result()
                        if requests or self._requests:
                            continue
                        if tool_ids:
                            raise KimiWireError("Kimi tool stopped responding") from exc
                        raise KimiWireError("Kimi model stream stopped responding") from exc
                    if "closed" in message:
                        raise KimiWireError(message["closed"])
                    if message.get("id") == self._prompt_id and not message.get("method"):
                        for task in list(requests):
                            if task.done():
                                requests.remove(task)
                                task.result()
                        error = message.get("error")
                        native_status = (message.get("result") or {}).get("status")
                        final = "".join(parts).strip()
                        status = ("interrupted" if native_status == "cancelled" else
                                  "completed" if native_status == "finished" and final
                                  and not error and not tool_ids and not requests and not self._requests
                                  else "failed")
                        payload = {"id": turn_id, "status": status}
                        if status == "failed":
                            if error:
                                reason = str(error)
                            elif native_status != "finished":
                                reason = f"Kimi returned terminal status: {native_status or 'no status'}"
                            elif tool_ids or requests or self._requests:
                                reason = ("Kimi finished with unfinished tool calls or host requests; "
                                          "completion could not be confirmed")
                            else:
                                reason = "Kimi finished without a final answer (empty response)"
                            payload["error"] = {"message": reason}
                        await complete_public_message(
                            "final_answer" if status == "completed" else "commentary"
                        )
                        await self.report_turn(events, terminal=payload)
                        return TurnResult(self.thread_id, turn_id, status,
                                          final if status == "completed" else None, tuple(events))
                    envelope = message.get("params") or {}
                    kind, payload = envelope.get("type"), envelope.get("payload") or {}
                    if message.get("method") == "request":
                        task = asyncio.create_task(self._answer(message))
                        requests.add(task)
                        # Keep tasks until their result is checked (no lost exceptions).
                    elif kind == "StepBegin":
                        await complete_public_message("commentary")
                    elif kind == "ContentPart" and payload.get("type") == "text":
                        delta = str(payload.get("text") or "")
                        if not delta:
                            continue
                        if message_id is None:
                            message_id = f"{turn_id}:message:{uuid4()}"
                            await self.report_activity(events, {"id": message_id, "type": "agentMessage", "text": ""}, completed=False)
                        parts.append(delta)
                        await self.report_text(events, message_id, delta)
                    elif kind == "ToolCall":
                        await complete_public_message("commentary")
                        name = (payload.get("function") or {}).get("name")
                        item_type = ("dynamicToolCall" if name in {"run_external_agent", "run_external_agents"}
                                     else "nativeToolCall")
                        tool_ids[payload["id"]] = (item_type, name)
                        await self.report_activity(events, {
                            "id": payload["id"], "type": item_type, "tool": name,
                        }, completed=False)
                    elif kind == "ToolResult":
                        item_type, name = tool_ids.pop(payload.get("tool_call_id"), ("nativeToolCall", None))
                        await self.report_activity(events, {
                            "id": payload.get("tool_call_id"), "type": item_type, "tool": name,
                            "status": "failed" if (payload.get("return_value") or {}).get("is_error") else "completed",
                        }, completed=True)
                    elif kind in {"CompactionBegin", "CompactionEnd"}:
                        await self.report_activity(events, {"id": "compaction", "type": "contextCompaction"}, completed=kind == "CompactionEnd")
                    # Other ContentParts include private thinking. Never
                    # persist them, SubagentEvent, or raw tool outputs.
                    for task in list(requests):
                        if task.done():
                            requests.remove(task)
                            task.result()
            finally:
                self._prompt_start = None
                self.active_turn_id = None
                if self._mcp:
                    await self._mcp.cancel_and_wait()
                for task in requests:
                    task.cancel()
                await asyncio.gather(*requests, return_exceptions=True)
                self._prompt_id = None
                self._terminal.set()

    async def _answer(self, message):
        request_id = message["id"]
        envelope = message["params"]
        kind, payload = envelope["type"], envelope["payload"]
        item_id = f"kimi:{self.thread_id}:{request_id}"
        try:
            if kind == "ToolCallRequest":
                tool = self.tools[payload["name"]]
                if tool.mcp_only:
                    raise KimiWireError("Use the private MAC MCP endpoint for this tool")
                arguments = payload.get("arguments") or "{}"
                arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
                context = ToolContext(self.thread_id, self.active_turn_id,
                                      payload["id"], payload["name"])
                value = (tool.handler(arguments, context) if len(inspect.signature(tool.handler).parameters) >= 2
                         else tool.handler(arguments))
                if inspect.isawaitable(value):
                    value = await value
                result = {"tool_call_id": payload["id"], "return_value": {
                    "is_error": False, "output": json.dumps(value, ensure_ascii=False, default=str),
                    "message": "", "display": [],
                }}
            elif kind == "ApprovalRequest":
                request = operation_approval(
                    runtime=self, pending=lambda: not self._closing and not self._interrupted
                    and self._process is not None and self._process.returncode is None,
                    item_id=item_id, cwd=str(self.cwd),
                    command=str(payload.get("description") or payload.get("action") or ""),
                    reason="Kimi 请求授权：" + str(payload.get("sender") or ""),
                    choices=("accept", "acceptForSession", "decline"),
                )
                response = await request_wire_approval(self, request, {
                    "id": request_id, "result": {"request_id": payload["id"], "response": "approve"},
                })
                if response is None:
                    return
                decision = {"accept": "approve", "acceptForSession": "approve_for_session"}.get(
                    response.get("decision"), "reject")
                result = {"request_id": payload["id"], "response": decision}
            elif kind == "QuestionRequest":
                questions = []
                for index, q in enumerate(payload["questions"]):
                    multi = q.get("multi_select", False)
                    text = q["question"]
                    if multi:
                        text += "\n可多选，请输入选项名称并以逗号分隔：\n" + "\n".join(
                            f"{o['label']}：{o.get('description', '')}" for o in q.get("options", []))
                    questions.append({"id": str(index), "question": text,
                                      "header": q.get("header", ""), "isOther": True,
                                      "options": [] if multi else q.get("options", [])})
                response = await self._host_request(UserInputRequest(item_id, questions))
                result = {"request_id": payload["id"], "answers": {
                    q["question"]: ",".join((response.get("answers", {}).get(str(i)) or {}).get("answers", []))
                    for i, q in enumerate(payload["questions"])
                }}
            else:
                raise KimiWireError(f"Unsupported Kimi request: {kind}")
            await self._write({"id": request_id, "result": result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if kind == "ApprovalRequest" and isinstance(self.server_request_handler, NativeApprovalHandler):
                # The pipe may already have accepted the response. Never reply twice.
                await self._inbound.put({"closed": f"Kimi approval response failed: {exc}"})
                return
            await self._write({"id": request_id, "error": {"code": -32603, "message": str(exc)}})

    async def notify_completion(self, thread_id, turn_id, text):
        # The turn drains its own MCP tasks before a new prompt can start.
        if self._mcp and turn_id and (thread_id, turn_id) == (self.thread_id, self.active_turn_id):
            await self.steer(turn_id, text)

    async def steer(self, turn_id, text):
        if not self.active_turn_id or turn_id != self.active_turn_id:
            raise KimiWireError("No active Kimi turn to steer")
        await self._request("steer", {"user_input": text})

    async def interrupt(self, turn_id=None):
        if self.active_turn_id and turn_id is not None and turn_id != self.active_turn_id:
            raise KimiWireError("Kimi turn changed before interrupt")
        if self._prompt_start is not None:
            self._prompt_start.set()
            return True
        if not self.active_turn_id:
            return True
        self._interrupted = True
        await self._request("cancel")
        try:
            await asyncio.wait_for(self._terminal.wait(), self.request_timeout_seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def close(self):
        self._closing = True
        async with self._close_lock:
            await finish_cleanup(self._close())

    async def _close(self):
        process = self._process
        if self._mcp:
            await self._mcp.close()
            self._mcp = None
        if self._launch_dir:
            self._launch_dir.cleanup()
            self._launch_dir = None
        if process is not None and process.returncode is None:
            # Mark a controlled shutdown so _read's EOF does not log a
            # misleading "wire closed"; a process that already crashed keeps
            # its crash warning.
            self._closing = True
        if process is not None:
            await stop_process_tree(process, isolated_group=True)
        for task in (self._reader, self._stderr):
            if task:
                task.cancel()
        await asyncio.gather(*(t for t in (self._reader, self._stderr) if t), return_exceptions=True)
        self._process = self._reader = self._stderr = None
        self.active_turn_id = None
        self._terminal.set()
