"""Kimi coding-agent CLI JSONL worker (provider-specific command/event parsing).

The shared subprocess lifecycle lives in ``mac_system.agents.runtime._JsonLineCliRuntime``;
this module owns only the Kimi CLI command surface and JSONL event parsing.
``KimiCodeRuntime`` is re-exported from ``mac_system.agents.runtime`` for import
compatibility.
"""

import json
from pathlib import Path
from typing import Any

from mac_system.agents.runtime import (
    _JsonLineCliRuntime,
    summarize_tool_input,
    try_parse_json,
)


class KimiCodeRuntime(_JsonLineCliRuntime):
    provider_name = "kimi_code"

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
            content = event.get("content", [])
            if isinstance(content, dict):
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