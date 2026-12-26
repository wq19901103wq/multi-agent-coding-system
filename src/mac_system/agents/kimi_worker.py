"""Kimi coding-agent CLI JSONL worker (provider-specific command/event parsing).

The shared subprocess lifecycle lives in ``mac_system.agents.runtime._JsonLineCliRuntime``;
this module owns only the Kimi CLI command surface and JSONL event parsing.
``KimiCodeRuntime`` is re-exported from ``mac_system.agents.runtime`` for import
compatibility.
"""

import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from mac_system.agents.kimi_runtime import kimi_mcp_options
from mac_system.agents.runtime import (
    _McpOnlyCliRuntime,
    summarize_tool_input,
    try_parse_json,
)


class KimiCodeRuntime(_McpOnlyCliRuntime):
    provider_name = "kimi_code"
    supports_worker_resume = True

    def _configure_worker_session(self, cmd, session, env):
        # Kimi scopes --session to --work-dir and will silently create a
        # new conversation if the old context is absent. Require it on resume.
        cwd = session.private_directory()
        if session.resume_id:
            key = hashlib.md5(str(cwd).encode(), usedforsecurity=False).hexdigest()
            context = Path(env["KIMI_SHARE_DIR"]) / "sessions" / key / session.resume_id / "context.jsonl"
            if not context.is_file() or not context.stat().st_size:
                raise ValueError("Kimi worker session context unavailable")
        identity = session.resume_id or str(uuid4())
        cmd[cmd.index("--work-dir") + 1] = str(cwd)
        cmd.extend(["--session", identity])
        # In print mode the caller assigns the ID, as in the Kimi Wire adapter.
        session.started(identity)
        return cwd

    def _process_env(self, runtime_env: dict[str, str] | None) -> dict[str, str]:
        if not runtime_env or "worker_home" not in runtime_env:
            return super()._process_env(runtime_env)
        # Keep the CLI's own login and model settings. No service credentials,
        # shell startup files or project-specific Python environment.
        keys = ("PATH", "LANG", "KIMI_API_KEY", "KIMI_BASE_URL", "KIMI_MODEL_NAME",
                "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "SSL_CERT_FILE")
        return {
            **{key: os.environ[key] for key in keys if key in os.environ},
            "HOME": runtime_env["worker_home"],
            "KIMI_SHARE_DIR": os.environ.get("KIMI_SHARE_DIR") or str(Path.home() / ".kimi"),
            "NO_PROXY": "localhost,127.0.0.1",
        }

    def _configure_mcp(self, cmd: list[str], env: dict[str, str], endpoint: dict) -> None:
        cmd.extend(kimi_mcp_options(Path(env["HOME"]), endpoint, worker=True))

    def build_command(
        self, prompt: str, worktree: Path, allowed_tools: list[str]
    ) -> list[str]:
        cmd = [
            str(self.executable),
            "--work-dir", str(worktree),
            "--print",
            "--output-format", "stream-json",
            "--yolo",
            "--prompt", prompt,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        return cmd

    def _missing_answer_diagnostic(self, stdout_lines: list[str]) -> str | None:
        # PrintUI prints str(ChatProviderError) as terminal plain text.
        # Assistant and tool messages from its stream-json printer are JSON.
        if not stdout_lines:
            return None
        line = stdout_lines[-1].strip()
        prefix, separator, message = line.partition(" - ")
        if not separator or prefix not in {"Error code: 403", "Error code: 429"}:
            return None
        if message.startswith("{"):
            # The OpenAI SDK formats its decoded response body using Python repr.
            if len(message) > 8192:
                return None
            try:
                body = ast.literal_eval(message)
            except (ValueError, SyntaxError, RecursionError):
                return None
            error = body.get("error", body) if isinstance(body, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str):
            if re.match(r"Concurrency limit triggered(?:[:.]|$)", message, re.IGNORECASE):
                return f"{prefix} - Concurrency limit triggered."
            match = re.match(r"You've reached your (?:concurrent request|(?:\d+-(?:hour|day)|weekly|monthly) usage) limit(?=\.|$)", message)
            if match:
                return f"{prefix} - {match[0]}."
        return None

    def parse_events(
        self, lines: list[str]
    ) -> tuple[str | None, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        final_text: str | None = None
        tool_calls: list[dict[str, Any]] = []
        for line in lines:
            event = try_parse_json(line)
            if not event:
                continue
            if event.get("error"):
                return final_text, tool_calls, None, str(event["error"])
            # Kimi serializes a single text part as a bare string in stream-json.
            content = event.get("content") or []
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            elif isinstance(content, dict):
                content = [content]
            if event.get("role") == "assistant":
                # Current Kimi stream-json uses OpenAI-style top-level calls.
                # A tool-use message is not a final answer.
                final_text = None
                texts = [
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                if texts and not event.get("tool_calls") and not any(
                    isinstance(block, dict) and block.get("type") in {"tool_use", "tool_call"}
                    for block in content
                ):
                    final_text = "\n".join(texts)
            for call in event.get("tool_calls") or []:
                function = call.get("function") or {}
                raw_input = function.get("arguments") or {}
                if isinstance(raw_input, str):
                    try:
                        raw_input = json.loads(raw_input)
                    except ValueError:
                        raw_input = {}
                tool_calls.append({
                    "name": function.get("name"),
                    "input": summarize_tool_input({
                        "name": function.get("name"), "input": raw_input,
                    }) if isinstance(raw_input, dict) else {},
                })
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in {"tool_use", "tool_call"}:
                    raw_input = block.get("input") or block.get("arguments") or {}
                    safe_input = (
                        summarize_tool_input({
                            "name": block.get("name") or block.get("tool_name"),
                            "input": raw_input,
                        })
                        if isinstance(raw_input, dict)
                        else {}
                    )
                    tool_calls.append({
                        "name": block.get("name") or block.get("tool_name"),
                        "input": safe_input,
                    })
        return final_text, tool_calls, None, None
