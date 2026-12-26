"""Codex coding-agent CLI JSONL worker (provider-specific command/event parsing).

The shared subprocess lifecycle lives in ``mac_system.agents.runtime._JsonLineCliRuntime``;
this module owns only the Codex CLI command surface, MCP wiring and JSONL event
parsing.  ``CodexRuntime`` is re-exported from ``mac_system.agents.runtime`` for
import compatibility.
"""

from pathlib import Path
from typing import Any

from mac_system.agents.runtime import (
    WorkerSession,
    _JsonLineCliRuntime,
    try_parse_json,
)


class CodexRuntime(_JsonLineCliRuntime):
    provider_name = "codex"
    supports_worker_resume = True
    delegation_access = frozenset({"read_only", "workspace_write"})
    delegation_tools = ("read_files", "shell")

    def _configure_worker_session(self, cmd: list[str], session: WorkerSession, env: dict) -> None:
        # Keep exec-wide sandbox, model, cwd and this attempt's MCP options before resume.
        cmd.remove("--ephemeral")
        if session.resume_id:
            cmd[-1:-1] = ["resume", session.resume_id]

    def _observe_worker_session(self, line: str, session: WorkerSession) -> None:
        event = try_parse_json(line)
        if event and event.get("type") == "thread.started":
            session.started(event.get("thread_id"))

    def _configure_mcp(self, cmd: list[str], env: dict[str, str], endpoint: dict) -> None:
        from mac_system.agents.codex_runtime import (
            _codex_config_toml_value,
            _codex_delegation_config,
            _codex_mcp_only,
        )

        env["MAC_MCP_TOKEN"] = endpoint["headers"][0]["value"].removeprefix("Bearer ")
        config = _codex_delegation_config(endpoint["url"], endpoint["timeout_seconds"])
        if endpoint.get("verify_shell"):
            config["tools"]["verify_shell"] = {"approval_mode": "approve"}
        # Non-interactive exec cannot answer an approval prompt. The per-worker
        # endpoint enforces the declared file list in its own private snapshot.
        if endpoint.get("write_file") and "-s" in cmd and cmd[cmd.index("-s") + 1] == "workspace-write":
            config["tools"]["write_file"] = {"approval_mode": "approve"}
        cmd[2:2] = ["-c", "mcp_servers.mac=" + _codex_config_toml_value(config),
                    "-c", "features.multi_agent_v2=" + _codex_config_toml_value(_codex_mcp_only()),
                    "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                    "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                    "-c", 'shell_environment_policy.exclude=["MAC_MCP_TOKEN"]']

    def build_command(
        self, prompt: str, worktree: Path, allowed_tools: list[str]
    ) -> list[str]:
        # Shell access is also needed by read-only validation agents. Only
        # explicit file-editing tools grant a writable Codex sandbox.
        # Some read-only validation agents must create browser profiles,
        # screenshots and service logs. ``SandboxWrite`` grants the Codex
        # process a writable execution sandbox without exposing Edit/Write as
        # an application-level tool; the agent prompt still forbids changing
        # delivery sources.
        can_write = bool(
            {"Edit", "Write", "SandboxWrite"}.intersection(allowed_tools)
        )
        # Real-entry acceptance on macOS needs to launch a browser, create its
        # profile/Mach ports, and often bind a loopback HTTP server. Those host
        # capabilities cannot work in Codex's Seatbelt workspace sandbox.
        # Keep this an explicit, acceptance-only capability instead of silently
        # weakening every Codex-backed Agent.
        needs_host_automation = "HostAutomation" in allowed_tools
        sandbox_mode = (
            "danger-full-access"
            if needs_host_automation
            else ("workspace-write" if can_write else "read-only")
        )
        cmd = [
            str(self.executable), "exec",
            "--ephemeral",
            "--ignore-user-config",
            # Match the native Root transport on this installation.  The
            # authenticated proxy supports Responses over HTTPS but not the
            # built-in provider's WebSocket path; selecting the official
            # config surface up front avoids spending the whole provider
            # deadline on WebSocket retries.
            "-c", "model_provider=mac_openai_https",
            "-c", 'model_providers.mac_openai_https.name="OpenAI HTTPS"',
            "-c", 'model_providers.mac_openai_https.wire_api="responses"',
            "-c", "model_providers.mac_openai_https.requires_openai_auth=true",
            "-c", "model_providers.mac_openai_https.supports_websockets=false",
            "-c", "model_providers.mac_openai_https.stream_max_retries=10",
            "--skip-git-repo-check",
            "-C", str(worktree),
            "--json",
            "-s", sandbox_mode,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        cmd.append(prompt)
        return cmd

    def parse_events(
        self, lines: list[str]
    ) -> tuple[str | None, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        final_text: str | None = None
        tool_calls: list[dict[str, Any]] = []
        cost_info: dict[str, Any] | None = None
        last_transient_error: str | None = None
        turn_completed = False
        for line in lines:
            event = try_parse_json(line)
            if not event:
                continue
            event_type = event.get("type")
            if event_type == "turn.failed":
                return final_text, tool_calls, cost_info, str(
                    event.get("error") or event.get("message") or event
                )
            if event_type == "error":
                # Codex may emit transport errors while reconnecting and then
                # complete the same turn over HTTPS. Keep the diagnostic, but
                # let the authoritative terminal event decide the outcome.
                last_transient_error = str(
                    event.get("error") or event.get("message") or event
                )
                continue
            if event_type == "item.completed":
                item = event.get("item", {})
                item_type = item.get("type")
                if item_type == "agent_message":
                    final_text = item.get("text") or final_text
                elif item_type == "error":
                    last_transient_error = str(
                        item.get("error") or item.get("message") or item
                    )
                elif item_type in {"command_execution", "file_change", "mcp_tool_call"}:
                    failed_write = item.get("status") == "failed" and (
                        item_type == "file_change" or (item_type == "mcp_tool_call"
                        and item.get("server") == "mac" and item.get("tool") == "write_file")
                    )
                    tool_calls.append({
                        "name": item_type,
                        **({"write_failed": True} if failed_write else {}),
                        "input": {
                            key: (
                                len(item.get(key))
                                if key == "changes" and isinstance(item.get(key), list)
                                else str(item.get(key))[:200]
                            )
                            for key in ("command", "path", "changes", "server", "tool")
                            if item.get(key) is not None
                        },
                    })
            elif event_type == "turn.completed":
                turn_completed = True
                usage = event.get("usage")
                if isinstance(usage, dict):
                    cost_info = dict(usage)
        return (
            final_text,
            tool_calls,
            cost_info,
            None if turn_completed else last_transient_error,
        )
