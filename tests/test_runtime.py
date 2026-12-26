import asyncio
import json
from pathlib import Path

import pytest

from mac_system.agents.runtime import (
    ClaudeCodeRuntime,
    CodexRuntime,
    FakeRuntime,
    KimiCodeRuntime,
    PiRuntime,
    RuntimeRouter,
    normalize_optional_nulls,
)
from mac_system.config import load_agent_config


def test_configured_external_codex_uses_luna(tmp_path):
    config = load_agent_config(Path(__file__).resolve().parents[1] / "agent_config.json")
    runtime = CodexRuntime(Path("/usr/bin/codex"), config["runtimes"]["codex"]["model"])

    command = runtime.build_command("read-only check", tmp_path, ["Read"])

    assert command[command.index("--model") + 1] == "gpt-6-luna"


def test_optional_nulls_are_omitted_without_changing_required_values():
    schema = {
        "type": "object",
        "required": ["required"],
        "properties": {
            "required": {"type": ["string", "null"]},
            "optional": {"type": "string"},
        },
    }
    assert normalize_optional_nulls(
        {"required": None, "optional": None}, schema
    ) == {"required": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [True, False])
@pytest.mark.parametrize("shell", [True, False])
async def test_claude_mcp_grants_only_callers_tools(tmp_path, monkeypatch, writer, shell):
    runtime = ClaudeCodeRuntime(Path("claude"))
    endpoint = {"headers": [{"value": "Bearer private-test-value"}], "url": "http://local.test"}

    if shell:
        endpoint["verify_shell"] = True

    async def capture(*args, **kwargs):
        assert "--dangerously-skip-permissions" not in args
        assert args[args.index("--tools") + 1] == "Read"
        assert args[args.index("--permission-mode") + 1] == "dontAsk"
        assert "--strict-mcp-config" in args
        expected = {"Read", "mcp__mac__list_agents", "mcp__mac__delegate_tasks"}
        if shell:
            expected.add("mcp__mac__verify_shell")
        if writer:
            expected.add("mcp__mac__write_file")
        assert set(args[args.index("--allowedTools") + 1].split(",")) == expected
        assert "private-test-value" not in " ".join(args)
        assert kwargs["env"]["MAC_MCP_TOKEN"] == "private-test-value"
        raise RuntimeError("command captured")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    async def invoke(tools):
        await runtime._run_session("external", "task", tmp_path / "s", tmp_path, None, tools, [], 30,
                                   mcp_endpoint=endpoint)

    with pytest.raises(ValueError, match="permissions"):
        await invoke([])
    with pytest.raises(RuntimeError, match="command captured"):
        await invoke(["Read", "Edit", "Write", "Bash"] if writer else ["Read"])


def test_claude_command_is_isolated_and_capability_scoped():
    runtime = ClaudeCodeRuntime(Path("/usr/bin/claude"), claude_model="model")
    command = runtime.build_command(
        task_prompt="objective",
        system_prompt_file=Path("/tmp/system.md"),
        worktree=Path("/tmp/workspace"),
        output_schema=Path("/tmp/result.json"),
        allowed_tools=["Read", "Edit"],
        readonly_dirs=[Path("/tmp/reference")],
    )
    assert command[0] == "/usr/bin/claude"
    assert command[command.index("--setting-sources") + 1] == ""
    assert command[command.index("--allowedTools") + 1] == "Read,Edit"
    assert "/tmp/reference" in command


def test_claude_empty_tools_really_disables_tools():
    command = ClaudeCodeRuntime(Path("claude"))._build_command(
        system_prompt_file=Path("/tmp/system.md"),
        allowed_tools=[],
        readonly_dirs=[],
    )
    assert command[command.index("--tools") + 1] == ""
    assert "--allowedTools" not in command


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"ok": true}', {"ok": True}),
        ('noise\n{"ok": true}\n', {"ok": True}),
        ('```json\n{"ok": true}\n```', {"ok": True}),
        ("not json", None),
    ],
)
def test_claude_result_parser(text, expected):
    assert ClaudeCodeRuntime(Path("claude"))._parse_json_output(text) == expected


def test_kimi_command_and_event_parser():
    runtime = KimiCodeRuntime(Path("/usr/local/bin/kimi"))
    command = runtime.build_command("objective", Path("/tmp/project"), ["Read", "Bash"])
    assert command[:3] == ["/usr/local/bin/kimi", "--work-dir", "/tmp/project"]
    assert command[command.index("--output-format") + 1] == "stream-json"
    final, tools, cost, error = runtime.parse_events([
        json.dumps({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
    ])
    assert final == "done"
    assert tools == []
    assert cost is None
    assert error is None


def test_kimi_tool_preface_is_not_a_final_answer():
    runtime = KimiCodeRuntime(Path('kimi'))
    final, tools, _, _ = runtime.parse_events([json.dumps({
        'role': 'assistant', 'content': 'I will read it',
        'tool_calls': [{'id': 'read-1', 'function': {'name': 'ReadFile', 'arguments': '{}'}}],
    })])
    assert not final and tools
    assert runtime.parse_events(['{"role":"assistant","content":"done"}'])[0] == "done"
    _, calls, _, _ = runtime.parse_events([json.dumps({
        'role': 'assistant', 'content': None,
        'tool_calls': [{'function': {'name': 'write_file', 'arguments': {
            'path': 'file', 'content': 'private', 'old_text': 'original'}}}],
    })])
    assert calls[0]["input"] == {"path": "file", "content_length": 7}


def test_pi_is_ephemeral_and_capability_scoped():
    runtime = PiRuntime(
        Path("/usr/local/bin/pi"),
        "deepseek-v4-flash",
        provider="deepseek",
        thinking="high",
    )
    readonly = runtime.build_command("objective", Path("/tmp/project"), ["Read"])
    writable = runtime.build_command(
        "objective", Path("/tmp/project"), ["Read", "Edit", "Write", "Bash"]
    )
    assert "--no-session" in readonly
    assert "--no-context-files" in readonly
    assert readonly[readonly.index("--tools") + 1] == "read,grep,find,ls"
    assert writable[writable.index("--tools") + 1] == "read,grep,find,ls,edit,write,bash"


def test_pi_parser_aggregates_usage():
    runtime = PiRuntime(Path("pi"))
    final, tools, cost, error = runtime.parse_events([
        json.dumps({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "usage": {
                    "input": 10,
                    "output": 2,
                    "cacheRead": 3,
                    "cacheWrite": 1,
                    "totalTokens": 16,
                    "cost": {"total": 0.001},
                },
            },
        })
    ])
    assert final == "done"
    assert tools == []
    assert cost["total_tokens"] == 16
    assert cost["estimated_cost_usd"] == pytest.approx(0.001)
    assert error is None


def test_codex_cli_permissions_are_derived_from_capabilities():
    runtime = CodexRuntime(Path("/usr/local/bin/codex"))
    readonly = runtime.build_command("objective", Path("/tmp/project"), ["Read"])
    writable = runtime.build_command("objective", Path("/tmp/project"), ["Write"])
    host = runtime.build_command(
        "objective", Path("/tmp/project"), ["Read", "HostAutomation"]
    )
    assert readonly[readonly.index("-s") + 1] == "read-only"
    assert writable[writable.index("-s") + 1] == "workspace-write"
    assert host[host.index("-s") + 1] == "danger-full-access"
    assert "--output-schema" not in writable
    assert "model_provider=mac_openai_https" in readonly
    assert "model_providers.mac_openai_https.supports_websockets=false" in readonly
    assert "model_providers.mac_openai_https.stream_max_retries=10" in readonly


def test_codex_jsonl_parser_extracts_final_message_and_usage():
    runtime = CodexRuntime(Path("codex"))
    final, tools, cost, error = runtime.parse_events([
        json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "pytest -q"},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "done"},
        }),
        json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 12, "output_tokens": 8},
        }),
    ])
    assert final == "done"
    assert tools[0]["name"] == "command_execution"
    assert cost == {"input_tokens": 12, "output_tokens": 8}
    assert error is None


def test_codex_jsonl_parser_treats_reconnect_error_as_transient_after_completion():
    runtime = CodexRuntime(Path("codex"))
    final, tools, cost, error = runtime.parse_events([
        json.dumps({"type": "error", "message": "Reconnecting... 2/5"}),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "error", "message": "Falling back to HTTPS"},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "done"},
        }),
        json.dumps({"type": "turn.completed", "usage": {"output_tokens": 1}}),
    ])
    assert final == "done"
    assert tools == []
    assert cost == {"output_tokens": 1}
    assert error is None


def test_codex_jsonl_parser_reports_error_without_successful_terminal_event():
    runtime = CodexRuntime(Path("codex"))
    final, tools, cost, error = runtime.parse_events([
        json.dumps({"type": "error", "message": "request timed out"}),
    ])
    assert final is None
    assert tools == []
    assert cost is None
    assert error == "request timed out"


@pytest.mark.asyncio
async def test_runtime_router_honors_explicit_provider(tmp_path):
    class CountingRuntime(FakeRuntime):
        def __init__(self):
            super().__init__({"external": {"success": True}})
            self.calls = 0

        async def execute(self, agent_type, *args, **kwargs):
            self.calls += 1
            return await super().execute(agent_type, *args, **kwargs)

    claude = CountingRuntime()
    kimi = CountingRuntime()
    router = RuntimeRouter(
        {"claude_code": claude, "kimi_code": kimi},
        {"external": "claude_code"},
    )
    result = await router.execute(
        agent_type="external",
        preferred_provider="kimi_code",
        task_prompt="objective",
        system_prompt="",
        workspace=tmp_path,
        worktree=tmp_path,
        context_files=[],
        output_schema=tmp_path / "unused.json",
        allowed_tools=[],
        readonly_dirs=[],
        timeout_seconds=5,
    )
    assert result.success
    assert kimi.calls == 1
    assert claude.calls == 0


def test_runtime_router_exposes_only_available_provider_profiles():
    router = RuntimeRouter(
        {
            "claude_code": FakeRuntime({}),
            "codex": FakeRuntime({}),
        },
        {},
        provider_profiles={
            "claude_code": {"description": "Claude"},
            "codex": {"description": "Codex", "model": "configured-model"},
            "unavailable": {"description": "Must not be exposed"},
        },
    )

    assert router.provider_profiles() == {
        "claude_code": {"description": "Claude"},
        "codex": {"description": "Codex", "model": "configured-model"},
    }


def test_runtime_router_rejects_unavailable_configured_provider():
    router = RuntimeRouter(
        {"claude_code": FakeRuntime({})},
        {"external": "missing-provider"},
    )

    with pytest.raises(RuntimeError, match="missing-provider"):
        router.provider_for("external")


@pytest.mark.asyncio
async def test_fake_runtime_is_deterministic(tmp_path):
    runtime = FakeRuntime({"external": {"success": True, "reply": "done"}})
    result = await runtime.execute(
        agent_type="external",
        task_prompt="objective",
        system_prompt="",
        workspace=tmp_path,
        worktree=tmp_path,
        context_files=[],
        output_schema=tmp_path / "unused.json",
        allowed_tools=[],
        readonly_dirs=[],
        timeout_seconds=5,
    )
    assert result.success
    assert result.output_json["reply"] == "done"


@pytest.mark.asyncio
async def test_verification_shell_bounds_and_unavailable(tmp_path, monkeypatch):
    from mac_system.agents import verification_shell as shell

    if shell.AVAILABLE:
        data = await shell.verify_shell(tmp_path, "python3 -c 'print(40000 * chr(97))'; exit 9", 10)
        assert data["truncated"] and len(data["output"]) <= 32768 and data["exit_code"] == 9
        with pytest.raises(ValueError, match="deadline"):
            await shell.verify_shell(tmp_path, "sleep 10", 0.2)
    monkeypatch.setattr(shell, "AVAILABLE", False)
    with pytest.raises(ValueError, match="unavailable"):
        await shell.verify_shell(tmp_path, "echo bad > bad", 1)
    assert not (tmp_path / "bad").exists()


def test_verification_shell_framework_library(tmp_path):
    from mac_system.agents import verification_shell as shell

    versions = tmp_path.resolve() / "Python.framework" / "Versions"
    prefix = versions / "3.10"
    prefix.mkdir(parents=True)
    current = versions / "Current"
    current.symlink_to(prefix, target_is_directory=True)
    library = prefix / "Python"
    library.touch()
    assert shell._framework_library(current.resolve()) == library

    regular = tmp_path.resolve() / "regular"
    regular.mkdir()
    outside = regular / "Python"
    outside.touch()
    assert shell._framework_library(regular) == regular / "lib"
    library.unlink()
    library.symlink_to(outside)
    assert shell._framework_library(prefix) == prefix / "lib"


@pytest.mark.asyncio
async def test_verification_shell_interpreter_isolation(tmp_path, monkeypatch):
    import shlex

    from mac_system.agents import verification_shell as shell

    if not shell.AVAILABLE:
        pytest.skip("macOS sandbox-exec required")
    work = tmp_path.resolve() / "work"
    work.mkdir()
    (work / "input").write_text("ok")
    outside = work.parent / "outside"
    outside.write_text("private")
    monkeypatch.setenv("PYTHONPATH", str(outside.parent))
    code = f"""
import errno
import os
from pathlib import Path
import socket

assert "PYTHONPATH" not in os.environ
assert Path("input").read_text() == "ok"
Path(os.environ["TMPDIR"], "output").write_text("ok")
for path, mode in [({str(outside)!r}, "r"), ("output", "w")]:
    try:
        with open(path, mode):
            raise AssertionError((path, mode))
    except PermissionError:
        pass
with socket.socket() as sock:
    assert sock.connect_ex(("127.0.0.1", 1)) in (errno.EACCES, errno.EPERM)
print("isolated")
"""
    data = await shell.verify_shell(work, f"python3 -c {shlex.quote(code)}", 10)
    assert data == {"exit_code": 0, "output": "isolated\n", "truncated": False}
    assert not (work / "output").exists()


@pytest.mark.parametrize(("module", "name"), [
    ("codex_worker", "CodexRuntime"),
    ("claude_worker", "ClaudeCodeRuntime"),
    ("pi_worker", "PiRuntime"),
    ("kimi_worker", "KimiCodeRuntime"),
])
def test_worker_imports_before_runtime_and_keeps_legacy_import(module, name):
    import subprocess
    import sys

    # Use fresh interpreters to exercise each possible first import.
    code = (
        f"from mac_system.agents.{module} import {name} as worker\n"
        "from mac_system.agents import runtime\n"
        f"assert runtime.{name} is worker\n"
        "assert issubclass(worker, runtime.AgentRuntime)\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_shared_worker_result_helpers(tmp_path):
    from mac_system.agents.runtime import parse_json_output, scan_output_files, strip_ansi

    for text in ('{"ok": true}', 'noise\n{"ok": true}\n', '```json\n{"ok": true}\n```',
                 json.dumps({"type": "result", "result": '{"ok": true}'})):
        assert parse_json_output(text) == {"ok": True}
    assert parse_json_output("not json") is None
    assert strip_ansi("\x1b[31mmessage\x1b[0m") == "message"
    for folder in (".git", ".mac", "output"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "report").touch()
    assert scan_output_files(tmp_path) == [Path("output/report")]


def test_claude_worker_helpers_are_compatible():
    from mac_system.agents.claude_worker import (
        api_failure_metadata, extract_api_error, extract_cost_info,
    )

    base = ClaudeCodeRuntime(Path("claude"), claude_model="model")
    assert base.provider_for("external") == "claude_code"
    env = base._env()
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == "180000"
    assert env["MAC_TOOL_TOTAL_TIMEOUT_MS"] == "900000"
    command = base.build_command(
        task_prompt="objective",
        system_prompt_file=Path("/tmp/system.md"),
        worktree=Path("/tmp/workspace"),
        output_schema=Path("/tmp/result.json"),
        allowed_tools=["Read"],
        readonly_dirs=[Path("/tmp/reference")],
    )
    assert command[0] == str(Path("claude"))
    assert command[command.index("--setting-sources") + 1] == ""
    assert command[command.index("--allowedTools") + 1] == "Read"
    assert command[command.index("--json-schema") + 1] == "/tmp/result.json"

    runtime = ClaudeCodeRuntime(Path("claude"))

    # API error extraction, including the appended status and JSON unwrap.
    event = {
        "is_error": True,
        "result": "API Error: 402 Insufficient Balance",
        "api_error_status": 402,
    }
    # Status is already present in the message, so it must not be duplicated.
    assert extract_api_error(event) == "API Error: 402 Insufficient Balance"
    assert runtime._extract_api_error(event) == extract_api_error(event)

    status_appended = {
        "is_error": True,
        "result": "API Error: rate limited",
        "api_error_status": 429,
    }
    assert extract_api_error(status_appended) == "API Error: rate limited (status=429)"

    wrapped = {"is_error": True, "result": json.dumps(
        {"result": "API Error: 429 rate limit"})}
    assert extract_api_error(wrapped) == "API Error: 429 rate limit"
    assert extract_api_error({"is_error": False, "result": "ok"}) is None
    assert extract_api_error(None) is None
    assert extract_api_error("not a dict") is None

    # Failure metadata classification without product-name routing.
    assert api_failure_metadata({"api_error_status": 429}, "rate limited")["retryable"] is True
    assert api_failure_metadata({"api_error_status": 402}, "Insufficient Balance")["retryable"] is False
    assert api_failure_metadata({}, "API Error: 503 Service Unavailable") == {
        "domain": "upstream_api",
        "status_code": 503,
        "retryable": True,
        "suggested_resolver": "root_agent",
    }
    assert api_failure_metadata({}, "downstream")["retryable"] is True
    assert runtime._api_failure_metadata({"api_error_status": 500}, "boom") == api_failure_metadata(
        {"api_error_status": 500}, "boom"
    )

    # Cost extraction from a stream-json result event and legacy text.
    cost_event = {
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "total_cost_usd": 0.03,
        "modelUsage": {"id": "model"},
    }
    assert extract_cost_info(cost_event) == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "estimated_cost_usd": 0.03,
        "model_usage": {"id": "model"},
    }
    assert runtime._extract_cost_info(cost_event) == extract_cost_info(cost_event)
    assert extract_cost_info("input tokens: 10 output tokens: 5 estimated cost: $0.02") == {
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
        "estimated_cost_usd": 0.02,
    }
    assert extract_cost_info(None) is None
    assert extract_cost_info("no usage here") is None


@pytest.mark.parametrize("provider", ["pi", "kimi_code"])
def test_worker_resumes_only_its_own_session(provider, tmp_path, monkeypatch):
    import hashlib
    from uuid import uuid4
    from mac_system.agents.runtime import WorkerSession

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    worker = PiRuntime(Path("pi")) if provider == "pi" else KimiCodeRuntime(Path("kimi"))
    env = {"KIMI_SHARE_DIR": str(tmp_path / "kimi-test")}
    recorded = []
    first = WorkerSession(None, recorded.append, "task")
    cmd = worker.build_command("work", tmp_path, [])
    worker._configure_worker_session(cmd, first, env)
    cwd = first.private_directory()
    if provider == "pi":
        assert "--no-session" not in cmd and cmd[cmd.index("--session-dir") + 1] == str(cwd)
        worker._observe_worker_session(json.dumps({"type": "session", "id": str(uuid4())}), first)
        target = cwd / f"time_{recorded[0]}.jsonl"
    else:
        assert cmd[cmd.index("--work-dir") + 1] == str(cwd)
        assert cmd[cmd.index("--session") + 1] == recorded[0]
        key = hashlib.md5(str(cwd).encode(), usedforsecurity=False).hexdigest()
        target = Path(env["KIMI_SHARE_DIR"]) / "sessions" / key / recorded[0] / "context.jsonl"
        target.parent.mkdir(parents=True)
    again = WorkerSession(recorded[0], recorded.append, "task")
    with pytest.raises(ValueError, match="unavailable"):
        worker._configure_worker_session(worker.build_command("resume", tmp_path, []), again, env)
    target.write_text("{}\n")
    cmd = worker.build_command("resume", tmp_path, [])
    worker._configure_worker_session(cmd, again, env)
    assert cmd[cmd.index("--session") + 1] == (str(target) if provider == "pi" else recorded[0])
    if provider == "pi":
        worker._observe_worker_session(json.dumps({"type": "session", "id": recorded[0]}), again)
    assert recorded == [recorded[0]] * 2
    with pytest.raises(ValueError, match="private worker directory"):
        WorkerSession(recorded[0], recorded.append, "other").private_directory()
    again.close()
    assert not cwd.exists()
