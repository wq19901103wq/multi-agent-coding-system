"""Pi coding-agent CLI JSONL worker (provider-specific command/event parsing).

The shared subprocess lifecycle lives in ``mac_system.agents.runtime._JsonLineCliRuntime``;
this module owns only the Pi CLI command surface and JSONL event parsing.
``PiRuntime`` is re-exported from ``mac_system.agents.runtime`` for import
compatibility.
"""

from pathlib import Path
from typing import Any

from mac_system.agents.runtime import (
    _JsonLineCliRuntime,
    summarize_tool_input,
    try_parse_json,
)


class PiRuntime(_JsonLineCliRuntime):
    """Drive Pi's ephemeral JSONL mode with MAC-owned context and tools.

    Pi can discover user-level context files, skills and extensions.  MAC turns
    that discovery off deliberately: every stage must receive only the system
    contract, WorkItem context and capabilities selected by the Orchestrator.
    Provider authentication remains Pi-owned and is resolved at the process
    boundary without copying credentials into project state.
    """

    provider_name = "pi"
    supports_worker_resume = True

    def _configure_worker_session(self, cmd, session, env):
        directory = session.private_directory()
        cmd.remove("--no-session")
        cmd[1:1] = ["--session-dir", str(directory)]
        if session.resume_id:
            # Pi accepts partial UUIDs and searches globally. Use only the exact local file.
            files = list(directory.glob(f"*_{session.resume_id}.jsonl"))
            if len(files) != 1 or files[0].is_symlink() or not files[0].is_file():
                raise ValueError("Pi worker session unavailable")
            cmd[1:1] = ["--session", str(files[0])]

    def _observe_worker_session(self, line, session):
        event = try_parse_json(line)
        if event and event.get("type") == "session":
            session.started(event.get("id"))

    def __init__(
        self,
        executable: Path,
        model: str | None = None,
        *,
        provider: str | None = None,
        thinking: str | None = None,
    ):
        super().__init__(executable, model)
        self.provider = provider
        self.thinking = thinking

    @staticmethod
    def _pi_tools(allowed_tools: list[str]) -> list[str]:
        tools: list[str] = []
        if "Read" in allowed_tools:
            tools.extend(["read", "grep", "find", "ls"])
        if "Edit" in allowed_tools:
            tools.append("edit")
        if "Write" in allowed_tools:
            tools.append("write")
        if any(
            capability in allowed_tools
            for capability in ("Bash", "SandboxWrite", "HostAutomation")
        ):
            tools.append("bash")
        return list(dict.fromkeys(tools))

    def build_command(
        self, prompt: str, worktree: Path, allowed_tools: list[str]
    ) -> list[str]:
        cmd = [
            str(self.executable),
            "--mode", "json",
            "--print",
            "--no-session",
            "--no-context-files",
            "--no-skills",
            "--no-extensions",
            "--no-prompt-templates",
            "--offline",
        ]
        tools = self._pi_tools(allowed_tools)
        if tools:
            cmd.extend(["--tools", ",".join(tools)])
        else:
            cmd.append("--no-tools")
        if self.provider:
            cmd.extend(["--provider", self.provider])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.thinking:
            cmd.extend(["--thinking", self.thinking])
        cmd.append(prompt)
        return cmd

    @staticmethod
    def _message_text(message: Any) -> str | None:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return None
        content = message.get("content") or []
        if isinstance(content, dict):
            content = [content]
        texts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(texts) if texts else None

    def parse_events(
        self, lines: list[str]
    ) -> tuple[str | None, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        final_text: str | None = None
        tool_calls: list[dict[str, Any]] = []
        usage_totals = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
        observed_usage = False
        for line in lines:
            event = try_parse_json(line)
            if not event:
                continue
            event_type = str(event.get("type") or "")
            if event_type in {"error", "agent_error"}:
                return final_text, tool_calls, (
                    usage_totals if observed_usage else None
                ), str(event.get("error") or event.get("message") or event)

            if event_type == "tool_execution_start":
                raw_args = event.get("args") or {}
                safe_input = (
                    summarize_tool_input({
                        "name": event.get("toolName"),
                        "input": raw_args,
                    })
                    if isinstance(raw_args, dict)
                    else {}
                )
                tool_calls.append({
                    "name": event.get("toolName"),
                    "input": safe_input,
                })

            if event_type != "message_end":
                continue
            message = event.get("message") or {}
            text = self._message_text(message)
            if text:
                final_text = text
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            observed_usage = True
            input_tokens = int(usage.get("input") or 0)
            output_tokens = int(usage.get("output") or 0)
            cache_read = int(usage.get("cacheRead") or 0)
            cache_write = int(usage.get("cacheWrite") or 0)
            usage_totals["input_tokens"] += input_tokens
            usage_totals["output_tokens"] += output_tokens
            usage_totals["cache_read_input_tokens"] += cache_read
            usage_totals["cache_creation_input_tokens"] += cache_write
            usage_totals["total_tokens"] += int(
                usage.get("totalTokens")
                or input_tokens + output_tokens + cache_read + cache_write
            )
            cost = usage.get("cost") or {}
            if isinstance(cost, dict):
                usage_totals["estimated_cost_usd"] += float(cost.get("total") or 0)

        return (
            final_text,
            tool_calls,
            usage_totals if observed_usage else None,
            None,
        )
