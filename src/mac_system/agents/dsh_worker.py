"""Isolated DSH worker with no native tools and optional scoped MAC tools."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

from mac_system.agents.ds_models import ds_model_name, effective_channel
from mac_system.agents.runtime import _McpOnlyCliRuntime, try_parse_json
from mac_system.config import Settings


class DshWorker(_McpOnlyCliRuntime):
    provider_name = "dsh"
    supports_worker_resume = True
    isolated_without_mcp = True
    materializes_worktree_changes = False

    def _configure_worker_session(self, cmd, session, env):
        cwd = session.private_directory()
        # DSH's headless runner requires the original cwd and a persistence
        # backend. The MCP patch and launch profile remain in the disposable home.
        path = Path(env["DSH_HOME"]) / "profiles/mac-worker/cordis.patch.yml"
        profile = json.loads(path.read_text())
        plugins = profile[0]["insert"]
        # Use the headless reader without a search index, as in dsh-base.
        state = {
            "session-persistence-jsonl": {"root": str(cwd / "sessions")},
            "session-query-sqlite": {"path": ":memory:", "openAt": "never"},
            "session-checkpoint-policy": {},
        }
        plugins[2:2] = [{"id": name, "name": "@deepseek-ai/dsh-" + name, "config": config}
                        for name, config in state.items()]
        if session.resume_id:
            runner = next(entry for entry in plugins if entry["id"] == "headless")
            runner["config"]["sessionId"] = "session-" + session.resume_id
        path.write_text(json.dumps(profile), encoding="utf-8")
        return cwd

    def _observe_worker_session(self, line, session):
        event = try_parse_json(line)
        if event and event.get("type") == "session":
            identity = event.get("sessionId") or ""
            if not identity.startswith("session-") or event.get("cwd") != str(session.private_directory()):
                raise ValueError("Unexpected DSH worker session")
            session.started(identity.removeprefix("session-"))

    def __init__(self, settings: Settings):
        binary = settings.dsh_bin.expanduser()
        executable = Path(shutil.which(str(binary)) or binary).absolute()
        # Ark's Coding Plan accepts the versioned Flash ID, not DSH's native alias.
        channel = effective_channel(settings, self.provider_name, None)
        model = ds_model_name("flash") if channel == "volcengine" else "deepseek-flash"
        super().__init__(executable, model=model)
        self.api_key = settings.deepseek_api_key
        self.base_url = settings.deepseek_base_url
        home = settings.dsh_home or Path.home() / ".dsh"
        self.credentials = home.expanduser().absolute() / ".credentials.yaml"

    def build_command(self, prompt: str, worktree: Path, allowed_tools: list[str]) -> list[str]:
        # DSH's bundled headless profile includes shell, MCP and delegation tools.
        # Compose an empty registry instead. Its native loop requires the tools
        # service, but no tool implementations or workspace are mounted.
        profile = worktree / "profiles" / "mac-worker"
        profile.mkdir(parents=True)
        (profile / "package.json").write_text(json.dumps({
            "name": "dsh-profile-mac-worker", "private": True, "dependencies": {},
            "dsh": {"profile": {"bundles": []}},
        }), encoding="utf-8")
        plugins = {
            "llm": {}, "session": {}, "session-projection": {}, "agent": {},
            "agent-default-model": {"provider": "deepseek-official", "model": self.model},
            "llm-deepseek-api-key": {"baseURL": self.base_url} if self.base_url else {},
            "system-prompt": {}, "tools": {"mode": "native"}, "agent-loop": {},
            "headless": {"task": prompt, "json": True},
        }
        if not self.api_key:
            plugins["credentials-local"] = {"path": str(self.credentials), "watch": False}
        entries = [{"id": name, "name": f"@deepseek-ai/dsh-{name}", "config": config}
                   for name, config in plugins.items()]
        (profile / "cordis.patch.yml").write_text(
            json.dumps([{"insert": entries}]), encoding="utf-8",
        )
        return [str(self.executable), "--profile", "mac-worker"]

    def _configure_mcp(self, cmd: list[str], env: dict[str, str], endpoint: dict) -> None:
        # Only the patch path is public in argv. The private directory is removed
        # on normal exit, exceptions, timeout, and cancellation.
        patch = Path(env["DSH_HOME"]) / "mac-mcp.json"
        config = {
            "serverName": "mac", "transport": "streamable-http", "url": endpoint["url"],
            "headers": {item["name"]: item["value"] for item in endpoint["headers"]},
            "toolCallTimeoutMs": 1000 * endpoint["timeout_seconds"],
            "failOnStartupError": True, "reconnect": {"enabled": False},
        }
        plugin = {"id": "mac-mcp", "name": "@deepseek-ai/dsh-mcp-client", "config": config}
        with patch.open("x", encoding="utf-8") as stream:
            patch.chmod(0o600)
            json.dump([{"insert": [plugin]}], stream)
        cmd.extend(["--patch", str(patch)])

    def _process_env(self, runtime_env: dict[str, str] | None) -> dict[str, str]:
        home = runtime_env["worker_home"]
        node = Path(shutil.which("node") or "/usr/bin/node")
        return {
            "PATH": os.pathsep.join((str(self.executable.parent), str(node.parent), os.defpath)),
            "HOME": home, "DSH_HOME": home,
            **({"DEEPSEEK_API_KEY": self.api_key} if self.api_key else {}),
        }

    def parse_events(
        self, lines: list[str],
    ) -> tuple[str | None, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        final = error = None
        completed = False
        usage: dict[str, int] = {}
        calls = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "final" and isinstance(event.get("text"), str):
                final = event["text"]
            elif kind == "error":
                error = str(event.get("message") or "DSH failed")
            elif kind == "tool_call":
                calls.append({"name": event.get("tool"), "id": event.get("callId")})
            elif kind == "status" and event.get("phase") == "turn_end":
                reason = event.get("reason")
                if not isinstance(reason, dict):
                    return None, calls, usage or None, "Invalid DSH turn_end"
                completed = reason.get("kind") == "completed"
                if not completed:
                    detail = reason.get("error")
                    error = detail.get("message") if isinstance(detail, dict) else None
                    error = error or reason.get("kind") or "DSH turn failed"
            elif kind == "status" and event.get("phase") == "step_end":
                step = event.get("usage")
                if not isinstance(step, dict):
                    continue
                for field, key in (
                    ("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
                    ("cacheReadTokens", "cache_read_input_tokens"),
                    ("cacheWriteTokens", "cache_creation_input_tokens"),
                    ("reasoningTokens", "reasoning_output_tokens"),
                    ("totalTokens", "total_tokens"),
                ):
                    value = step.get(field)
                    if isinstance(value, int):
                        usage[key] = usage.get(key, 0) + value
        return (final if completed else None), calls, usage or None, error
