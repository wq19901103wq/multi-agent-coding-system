"""Run the local Kimi CLI against a loopback model and MAC's real MCP transport."""
import asyncio
import json
from pathlib import Path
import shutil
import sys

import pytest

from mac_system.agents.ds_models import is_quota_failure
from mac_system.agents.kimi_runtime import KimiWireThread
from mac_system.agents.kimi_worker import KimiCodeRuntime
from mac_system.agents.local_mcp import worker_mcp
from mac_system.agents.root_runtime import DynamicTool, ToolContext


@pytest.fixture
async def local_kimi(tmp_path, monkeypatch):
    binary = shutil.which("kimi")
    if not binary:
        pytest.skip("Kimi CLI unavailable")
    requests, actions, seen = [], [], []

    async def respond(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        size = next(line.split(b":")[1] for line in header.lower().splitlines()
                    if line.startswith(b"content-length:"))
        requests.append(json.loads(await reader.readexactly(int(size))))
        if actions:
            name = actions.pop(0)
            delta = {"tool_calls": [{"index": 0, "id": f"call-{len(requests)}", "type": "function",
                                     "function": {"name": name, "arguments": "{}"}}]}
        else:
            delta = {"content": "done"}
        data = {"id": "example", "object": "chat.completion.chunk", "model": "local", "created": 1,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
        body = f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n".encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    def record(arguments, context):
        seen.append(context)
        return {"received": context.tool_name}

    def tool(name):
        actions.append(name)
        return DynamicTool(name, name, {"type": "object", "properties": {}}, record, mcp_only=True)

    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("KIMI_SHARE_DIR", str(share))
    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        (share / "config.toml").write_text(
            'default_model = "local"\n[providers.test]\ntype = "openai_legacy"\n'
            f'base_url = "{base}"\napi_key = "local-placeholder"\n'
            '[models.local]\nprovider = "test"\nmodel = "local"\nmax_context_size = 65536\n')
        yield Path(binary), requests, seen, tool


def tool_names(request):
    return {t["function"]["name"] for t in request["tools"]}


async def test_kimi_lead_managed_then_native_resume(tmp_path, local_kimi):
    binary, requests, seen, tool = local_kimi
    work = tmp_path / "work"
    work.mkdir()
    lead = KimiWireThread(kimi_bin=binary, cwd=work, tools=[tool("list_agents"), tool("delegate_tasks")])
    try:
        session = await lead.create_thread()
        profile = Path(lead._launch_dir.name)
        result = await asyncio.wait_for(lead.run_turn("check"), 20)
        assert result.final_message == "done"
        names = tool_names(requests[0])
        assert {"list_agents", "delegate_tasks", "ReadFile"} <= names
        assert not {"Task", "CreateSubagent"} & names
        assert [c.tool_name for c in seen] == ["list_agents", "delegate_tasks"]
        assert all(c.thread_id == session and c.turn_id == result.turn_id for c in seen)
        assert lead._mcp.token not in json.dumps(requests)
        lead.update_bindings(tools=[], event_handler=None, server_request_handler=None)
        assert await lead.resume_thread(session) == session
        assert lead._mcp is None and not profile.exists()
        assert (await asyncio.wait_for(lead.run_turn("continue"), 20)).final_message == "done"
        names = tool_names(requests[-1])
        assert "Task" in names and not {"list_agents", "delegate_tasks"} & names
    finally:
        await lead.close()


async def test_kimi_worker_uses_only_scoped_mcp(tmp_path, local_kimi):
    binary, requests, seen, tool = local_kimi
    runtime = KimiCodeRuntime(binary, "local")
    names = ["list_agents", "delegate_tasks", "read_file", "write_file"]
    context = ToolContext("thread", "turn", "id", "delegate_tasks")
    async with worker_mcp([tool(name) for name in names], context, 20) as endpoint:
        result = await runtime.execute(
            "external", "check", "", tmp_path, tmp_path, [], None,
            ["Read", "Edit", "Write", "Bash"], [], 20, mcp_endpoint={**endpoint, "write_file": True})
        assert result.success and result.raw_result == "done", result.failure
        assert not result.logs and [c.tool_name for c in seen] == names
        assert tool_names(requests[0]) == set(names)
        assert "received" in json.dumps(requests[-1])
        assert endpoint["headers"][0]["value"] not in json.dumps(requests)


_CONCURRENT = "Error code: 403 - You've reached your concurrent request limit."
_USAGE = "Error code: 429 - You've reached your 5-hour usage limit."


@pytest.mark.parametrize(("stdout", "message", "answer"), [
    (_CONCURRENT + " private provider detail", _CONCURRENT, None),
    ("Error code: 403 - Concurrency limit triggered: private provider detail",
     "Error code: 403 - Concurrency limit triggered.", None),
    ('Error code: 429 - ' + repr({"error": {"type": "rate_limit_error",
        "message": "You've reached your 5-hour usage limit. private provider detail"}}),
     _USAGE, None),
    (json.dumps({"role": "tool", "content": _CONCURRENT}), "provider returned no final answer", None),
    (json.dumps({"role": "user", "content": _USAGE}), "provider returned no final answer", None),
    (json.dumps({"role": "assistant", "content": _USAGE}), None, _USAGE),
    (json.dumps({"role": "assistant", "content": "done"}) + "\n" + _CONCURRENT, None, "done"),
    ("Error code: 403 - Access denied", "provider returned no final answer", None),
    ("", "provider returned no final answer", None),
])
async def test_kimi_worker_terminal_diagnostic(tmp_path, monkeypatch, stdout, message, answer):
    runtime = KimiCodeRuntime(Path(sys.executable))
    stderr = _CONCURRENT + " private stderr detail"
    script = f"import sys; print({stdout!r}); print({stderr!r}, file=sys.stderr)"
    monkeypatch.setattr(runtime, "build_command", lambda *_: [sys.executable, "-c", script])
    monkeypatch.setattr(runtime, "_configure_mcp", lambda *_: None)

    result = await runtime.execute(
        "external", "check", "", tmp_path, tmp_path, [], None, ["Read"], [], 20,
        mcp_endpoint={"write_file": False},
    )

    assert result.success == (answer is not None)
    assert result.raw_result == answer
    if message is None:
        assert result.failure is None
    else:
        assert result.failure == {"provider": "kimi_code", "message": message}
        assert is_quota_failure(result.failure["message"]) == (
            message in {_CONCURRENT, _USAGE, "Error code: 403 - Concurrency limit triggered."}
        )
    assert "private" not in result.logs
