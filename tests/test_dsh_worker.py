import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mac_system.agents.dsh_worker import DshWorker
from mac_system.agents.local_mcp import MacMCP
from mac_system.agents.root_runtime import DynamicTool


def worker(home, base_url=None):
    return DshWorker(SimpleNamespace(
        dsh_bin=Path(".mac/dsh-runtime/node_modules/.bin/dsh"),
        dsh_home=home, deepseek_api_key="local-placeholder", deepseek_base_url=base_url,
    ))


@pytest.mark.parametrize(("base_url", "model"), [
    (None, "deepseek-flash"),
    ("https://api.deepseek.com/anthropic", "deepseek-flash"),
    ("https://ark.cn-beijing.volces.com/api/coding", "deepseek-v4-flash"),
    ("https://example.org/custom", "deepseek-flash"),
])
def test_dsh_uses_channel_model_without_changing_endpoint(tmp_path, base_url, model):
    worker(tmp_path, base_url).build_command("test", tmp_path, [])
    patch = json.loads((tmp_path / "profiles/mac-worker/cordis.patch.yml").read_text())
    configs = {p["id"]: p["config"] for p in patch[0]["insert"]}
    assert configs["agent-default-model"]["model"] == model
    assert configs["llm-deepseek-api-key"].get("baseURL") == base_url


def test_dsh_text_only_profile_and_private_mcp_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHER_API_KEY", "never-forward")
    runtime = worker(tmp_path)
    env = runtime._process_env({"DSH_HOME": str(tmp_path), "NODE_OPTIONS": "bad"})
    cmd = runtime.build_command("private task", tmp_path, [])
    profile = tmp_path / "profiles/mac-worker"
    plugins = json.loads((profile / "cordis.patch.yml").read_text())[0]["insert"]
    assert json.loads((profile / "package.json").read_text())["dsh"]["profile"]["bundles"] == []
    assert not any(p["id"].startswith(("mcp-", "tool-", "fs-", "subagent")) for p in plugins)
    assert "OTHER_API_KEY" not in env and "NODE_OPTIONS" not in env
    assert env["HOME"] == env["DSH_HOME"] == str(tmp_path)
    runtime._configure_mcp(cmd, env, {
        "url": "http://127.0.0.1:1234/mcp/", "timeout_seconds": 99,
        "headers": [{"name": "Authorization", "value": "Bearer test-only"}],
    })
    assert all(value not in " ".join(cmd) for value in ("test-only", "private task", "local-placeholder"))
    patch = Path(cmd[-1])
    assert patch.stat().st_mode & 0o777 == 0o600
    config = json.loads(patch.read_text())[0]["insert"][0]["config"]
    assert config["headers"] == {"Authorization": "Bearer test-only"}
    assert config["toolCallTimeoutMs"] == 99000


async def test_dsh_refuses_writes_and_drops_private_events(tmp_path):
    runtime = worker(tmp_path)
    denied = await runtime.execute("external", "write", "", tmp_path, tmp_path, [], None,
                                   ["Read", "Write"], [], 10)
    assert not denied.success and "read_only" in denied.logs
    assert runtime.delegation_catalog() == {"dsh": {"read_only"}}
    final, calls, _, error = runtime.parse_events([
        '{"type":"thinking","text":"private"}',
        '{"type":"tool_result","result":"private"}',
        '{"type":"status","phase":"turn_end","reason":{"kind":"error","error":{"message":"quota"}}}',
        '{"type":"final","text":"partial"}',
    ])
    assert (final, calls, error) == (None, [], "quota")
    assert runtime.parse_events(['{"type":"final","text":"incomplete"}'])[0] is None


def messages_stream(block):
    reason = "tool_use" if block["type"] == "tool_use" else "end_turn"
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


async def test_dsh_native_cli_discovers_and_calls_only_delegation_tools(tmp_path):
    """Real local CLI and loopback MCP, synthetic Messages responses and no real key."""
    if not worker(tmp_path).executable.is_file():
        pytest.skip("project-local DSH CLI unavailable")
    requests = []
    calls = []
    names = ["list_agents", "delegate_tasks"]

    async def respond(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        headers = dict(line.split(b": ", 1) for line in head.lower().split(b"\r\n") if b": " in line)
        data = json.loads(await reader.readexactly(int(headers[b"content-length"])))
        index = len(requests)
        requests.append(data)
        block = ({"type": "tool_use", "name": "mcp__mac__" + names[index],
                  "id": f"call-{index}", "input": {}} if index < len(names)
                 else {"type": "text", "text": "done"})
        body = messages_stream(block)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                     + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    def record(arguments, context):
        calls.append(context.tool_name)
        return {"receipt": context.tool_name}

    tools = {name: DynamicTool(name, name, {"type": "object", "properties": {}}, record, mcp_only=True)
             for name in names}
    mcp = MacMCP(SimpleNamespace(tools=tools, active_turn_id="turn", thread_id="worker", _requests=0),
                 extensions_only=True)
    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        endpoint = await mcp.start()
        try:
            result = await worker(tmp_path, base).execute(
                "external", "local example", "", tmp_path, tmp_path, [], None,
                ["Read"], [], 12, mcp_endpoint={**endpoint, "timeout_seconds": 12},
            )
        finally:
            await mcp.close()
    assert result.success, result.logs
    assert result.raw_result == "done" and not result.logs
    assert {t["name"] for t in requests[0]["tools"]} == {"mcp__mac__" + name for name in names}
    assert calls == names
    assert len(result.tool_calls) == 2
    assert result.cost_info["total_tokens"] == 24
    assert "receipt" in json.dumps(requests[-1]["messages"])
    assert mcp.token not in json.dumps(requests)


async def test_delegated_cli_error_preserves_provider_message_only(tmp_path):
    runtime = worker(tmp_path)
    executable = tmp_path / "dsh"
    executable.write_text(
        "#!/bin/sh\ncat <<'END'\n"
        '{"type":"thinking","text":"private-value"}\n'
        '{"type":"status","phase":"turn_end","reason":{"kind":"error","error":'
        '{"message":"quota exceeded Bearer veryprivateexamplevalue"}}}\nEND\n'
        'echo "private-stderr" >&2\nexit 1\n'
    )
    executable.chmod(0o700)
    runtime.executable = executable
    result = await runtime.execute(
        "external", "test", "", tmp_path, tmp_path, [], None, ["Read"], [], 10,
        mcp_endpoint={"url": "http://127.0.0.1:1234/mcp/", "timeout_seconds": 10,
                      "headers": [{"name": "Authorization", "value": "Bearer test-only"}]},
    )
    assert not result.success and result.failure["provider"] == "dsh"
    assert "quota exceeded" in result.failure["message"]
    assert "private" not in str(result.failure) + result.logs
