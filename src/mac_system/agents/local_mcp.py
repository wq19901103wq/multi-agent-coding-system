"""Per-session MAC tools over the standard MCP Streamable HTTP transport."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
import hmac
import inspect
import json
import secrets
import socket
from uuid import uuid4

import jsonschema
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Mount
import uvicorn

from mac_system.agents.approval_adapter import UserInputRequest
from mac_system.agents.root_runtime import ProjectLeadRuntimeError, ToolContext, finish_cleanup
from mac_system.utils.redaction import redact_text

_QUESTION_SCHEMA = {
    "type": "object", "required": ["questions"], "additionalProperties": False,
    "properties": {"questions": {
        "type": "array", "minItems": 1, "maxItems": 3,
        "items": {"type": "object", "required": ["id", "header", "question"],
                  "properties": {
                      "id": {"type": "string"}, "header": {"type": "string"},
                      "question": {"type": "string"},
                      "options": {"type": "array", "items": {
                          "type": "object", "required": ["label", "description"],
                          "properties": {"label": {"type": "string"},
                                         "description": {"type": "string"}}}},
                  }},
    }},
}


class _LocalServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        # Only the MAC service owns process signal handlers.
        yield


class MacMCP:
    """Private, per-runtime loopback endpoint using the official MCP server."""

    def __init__(self, runtime, *, extensions_only=False, on_invalid_arguments=None):
        self.extensions_only = extensions_only
        self.on_invalid_arguments = on_invalid_arguments
        self.runtime = runtime
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.task = None
        self.sock = None
        self.inflight = set()
        self._cancelling = set()

    def schema(self, name):
        if not self.extensions_only and name == "request_user_input":
            return _QUESTION_SCHEMA
        tool = self.runtime.tools.get(name)
        return tool.input_schema if tool and (not self.extensions_only or tool.mcp_only) else None

    async def list_tools(self, context, params):
        result = [types.Tool(name=t.name, description=t.description, inputSchema=t.input_schema,
                             annotations=(types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                                openWorldHint=False)
                                          if t.mcp_only and t.name == "list_agents" else None))
                  for t in self.runtime.tools.values() if t.name != "request_user_input"
                  and (not self.extensions_only or t.mcp_only)]
        if self.extensions_only:
            return types.ListToolsResult(tools=result)
        result.append(types.Tool(
            name="request_user_input", inputSchema=_QUESTION_SCHEMA,
            description="Ask the user up to three questions through MAC and wait for their answers."))
        return types.ListToolsResult(tools=result)

    async def call_tool(self, context, params):
        runtime = self.runtime
        if runtime.active_turn_id is None:
            raise ValueError("No active project turn")
        request = asyncio.current_task()
        self.inflight.add(request)
        runtime._requests += 1
        try:
            arguments = params.arguments or {}
            schema = self.schema(params.name)
            if schema is None:
                raise ValueError(f"Unknown MAC tool: {params.name}")
            try:
                jsonschema.validate(arguments, schema)
            except jsonschema.ValidationError as exc:
                if self.on_invalid_arguments is not None:
                    self.on_invalid_arguments(params.name)
                return types.CallToolResult(isError=True, content=[types.TextContent(
                    type="text", text=f"Invalid arguments for {params.name}: {exc.message}")])
            call_id = str(uuid4())
            if not self.extensions_only and params.name == "request_user_input":
                result = await runtime._host_request(UserInputRequest(call_id, arguments["questions"]))
            else:
                tool = runtime.tools.get(params.name)
                if tool is None:
                    raise ValueError(f"Unknown MAC tool: {params.name}")
                tool_context = ToolContext(runtime.thread_id, runtime.active_turn_id, call_id, params.name,
                                           self.inflight)
                signature = inspect.signature(tool.handler)
                result = (tool.handler(arguments, tool_context) if len(signature.parameters) >= 2
                          else tool.handler(arguments))
                if inspect.isawaitable(result):
                    result = await result
            return types.CallToolResult(content=[types.TextContent(
                type="text", text=json.dumps(result, ensure_ascii=False, default=str))])
        except ValueError as exc:
            if not self.extensions_only and not getattr(runtime.tools.get(params.name), "mcp_only", False):
                raise
            return types.CallToolResult(isError=True, content=[types.TextContent(
                type="text", text=redact_text(str(exc))[:500])])
        finally:
            self.inflight.discard(request)
            self._cancelling.discard(request)
            runtime._requests -= 1

    async def start(self):
        app = Server("mac", on_list_tools=self.list_tools, on_call_tool=self.call_tool,
                     get_tool_input_schema=self.schema)
        manager = StreamableHTTPSessionManager(app, json_response=True, stateless=True)

        async def endpoint(scope, receive, send):
            headers = dict(scope.get("headers", []))
            expected = f"Bearer {self.token}".encode()
            if not hmac.compare_digest(headers.get(b"authorization", b""), expected):
                await Response(status_code=401)(scope, receive, send)
                return
            await manager.handle_request(scope, receive, send)

        @asynccontextmanager
        async def lifespan(app):
            async with manager.run():
                yield

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        port = self.sock.getsockname()[1]
        application = Starlette(routes=[Mount("/mcp", app=endpoint)], lifespan=lifespan)
        self.server = _LocalServer(uvicorn.Config(application, log_level="error", access_log=False))
        self.task = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        async def ready():
            while not self.server.started:
                if self.task.done():
                    await self.task
                    raise ProjectLeadRuntimeError("MAC MCP endpoint failed to start")
                await asyncio.sleep(0.01)
        await asyncio.wait_for(ready(), 10)
        return {"type": "http", "name": "mac", "url": f"http://127.0.0.1:{port}/mcp/",
                "headers": [{"name": "Authorization", "value": f"Bearer {self.token}"}]}

    def cancel_pending(self):
        # A terminal notification can precede close(). Never interrupt cleanup
        # with a second cancel while a descendant is releasing its write claim.
        for request in self.inflight - self._cancelling:
            self._cancelling.add(request)
            request.add_done_callback(self._cancelling.discard)
            if not getattr(request, "cancelling", lambda: False)():
                request.cancel()

    async def cancel_and_wait(self):
        self.cancel_pending()
        if self.inflight:
            await finish_cleanup(asyncio.gather(*self.inflight, return_exceptions=True))

    async def close(self):
        # A caller can be cancelled while its child is already shutting down.
        await finish_cleanup(self._close())

    async def _close(self):
        try:
            await self.cancel_and_wait()
            if self.server:
                self.server.should_exit = True
            if self.task:
                try:
                    await asyncio.wait_for(asyncio.shield(self.task), 5)
                except Exception:
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)
        finally:
            if self.sock:
                self.sock.close()


@asynccontextmanager
async def worker_mcp(tools, context, timeout_seconds, *, on_invalid_arguments=None):
    """A worker gets only its own scoped MCP tools for the lifetime of its task."""
    from types import SimpleNamespace

    runtime = SimpleNamespace(
        tools={tool.name: tool for tool in tools}, thread_id=context.thread_id,
        active_turn_id=context.turn_id, _requests=0,
    )
    bridge = MacMCP(runtime, extensions_only=True, on_invalid_arguments=on_invalid_arguments)
    try:
        yield {**await bridge.start(), "timeout_seconds": timeout_seconds}
    finally:
        runtime.active_turn_id = None
        await bridge.close()
