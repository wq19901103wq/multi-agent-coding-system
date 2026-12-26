"""Native provider construction for isolated Owner and preference-import turns."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jsonschema

from mac_system.agents.claude_runtime import ClaudeCodeThread, claude_runtime_env
from mac_system.agents.ds_models import is_quota_failure, model_default
from mac_system.agents.kimi_runtime import KimiWireThread
from mac_system.agents.lead_adapters import native_failure_message
from mac_system.agents.codex_runtime import CodexAppServerThread, _turn_error_code
from mac_system.agents.root_runtime import EventKind, ProjectLeadRuntime, TurnResult
from mac_system.config import Settings
from mac_system.utils.redaction import redact_text

if TYPE_CHECKING:
    from mac_system.core.project_owner import ProjectOwnerRuntimeContext


OWNER_PROVIDER_NAMES = {"codex": "Codex", "kimi_code": "Kimi", "claude_code": "Claude Code"}


def owner_builders(instructions: str):
    return {
        "codex": lambda context: _build_codex_owner_runtime(context, instructions=instructions),
        "kimi_code": lambda context: _KimiOwnerThread(context, instructions=instructions),
        "claude_code": lambda context: _build_claude_owner_runtime(context, instructions=instructions),
    }


def _isolated_codex(settings: Settings, owner_dir: Path, instructions: str, *,
                    tools, event_handler, timeout: int, review: bool = False,
                    model: str | None = None) -> ProjectLeadRuntime:
    return CodexAppServerThread(
        codex_bin=settings.codex_bin, cwd=owner_dir, tools=tools,
        developer_instructions=instructions, event_handler=event_handler,
        request_timeout_seconds=timeout,
        # The Owner already handles transport failure and authorized handoff.
        **({"continuation_max_attempts": 0} if review else {}),
        sandbox="read-only",
        approval_policy="never",
        ephemeral=True,
        environments=[],
        thread_config={
            "model": model or model_default("codex"),
            "model_provider": "mac_openai_https",
            "model_reasoning_effort": "xhigh",
            "model_reasoning_summary": "none",
            "model_providers.mac_openai_https": {
                "name": "OpenAI HTTPS",
                "wire_api": "responses",
                "requires_openai_auth": True,
                "supports_websockets": False,
                "stream_max_retries": 1 if review else 10,
            },
        },
        codex_home=owner_dir / "codex-home",
    )


def _build_codex_owner_runtime(
    context: ProjectOwnerRuntimeContext, *, instructions: str,
) -> ProjectLeadRuntime:
    return _isolated_codex(
        context.settings, context.owner_dir, instructions,
        tools=context.tools, event_handler=context.event_handler,
        review=True, model=context.model,
        timeout=min(180, max(30, context.settings.agent_timeout_seconds)),
    )


class _KimiOwnerThread(KimiWireThread):
    """Native Kimi loop with only the Owner's read-only management tools."""

    def __init__(self, context: ProjectOwnerRuntimeContext, *, instructions: str):
        self._spec_dir = tempfile.TemporaryDirectory(prefix="kimi-owner-", dir=context.owner_dir)
        spec_dir = Path(self._spec_dir.name)
        # Do not inherit Kimi's coding tools, subagents or the user's global
        # MCP servers. An explicit empty MCP file disables CLI auto-discovery.
        (spec_dir / "instructions.md").write_text(instructions, encoding="utf-8")
        agent_file = spec_dir / "agent.yaml"
        agent_file.write_text(json.dumps({"version": 1, "agent": {
            "name": "mac-project-owner", "system_prompt_path": "instructions.md",
            "tools": [], "subagents": {},
        }}), encoding="utf-8")
        mcp_file = spec_dir / "mcp.json"
        mcp_file.write_text('{"mcpServers": {}}', encoding="utf-8")
        super().__init__(
            kimi_bin=context.settings.kimi_bin, cwd=context.owner_dir,
            tools=context.tools, event_handler=context.event_handler,
            agent_file=agent_file, mcp_config_file=mcp_file,
            silence_timeout_seconds=context.settings.project_lead_silence_timeout_seconds,
        )

    async def run_turn(self, text, *, output_schema=None):
        # Wire has no native outputSchema. Keep this Owner-only translation
        # explicit; the caller validates the exact same schema and authority.
        return await super().run_turn(
            text + "\n只返回一个符合以下 JSON Schema 的 JSON 对象，不要 Markdown 围栏：\n"
            + json.dumps(output_schema, ensure_ascii=False)
        )

    async def close(self):
        await super().close()
        self._spec_dir.cleanup()


class _ClaudeOwnerThread(ClaudeCodeThread):
    """Owner turn with the JSON contract appended to the user text.

    Claude sessions cannot change an output schema per turn. Keep the
    Owner-only translation explicit; the caller validates the same schema.
    """

    async def run_turn(self, text, *, output_schema=None):
        if output_schema is None:
            return await super().run_turn(text)
        return await super().run_turn(
            text + "\n只返回一个符合以下 JSON Schema 的 JSON 对象，不要 Markdown 围栏：\n"
            + json.dumps(output_schema, ensure_ascii=False)
        )


def _build_claude_owner_runtime(
    context: ProjectOwnerRuntimeContext,
    *, instructions: str,
) -> ProjectLeadRuntime:
    # Built-in tools and user/project settings stay off: the Owner may only use
    # its explicit read-only MAC tools, from a directory outside the workspace.
    return _ClaudeOwnerThread(
        claude_bin=context.settings.claude_bin,
        model=context.settings.claude_model,
        cwd=context.owner_dir,
        tools=list(context.tools),
        event_handler=context.event_handler,
        env=claude_runtime_env(context.settings),
        silence_timeout_seconds=context.settings.project_lead_silence_timeout_seconds,
        append_system_prompt=instructions,
        builtin_tools=[],
        strict_mcp_config=True,
        setting_sources=[],
    )


def build_owner_memory_runtime(
    settings: Settings, owner_dir: Path, *, instructions: str
) -> ProjectLeadRuntime:
    return _isolated_codex(
        settings, owner_dir, instructions, tools=[], event_handler=None,
        timeout=min(240, max(60, settings.agent_timeout_seconds)),
    )


def _turn_failure_message(result: TurnResult) -> str:
    """Preserve the app-server failure when an Owner turn has no answer."""

    for event in reversed(result.events):
        error: Any = None
        if event.kind == EventKind.TURN_FINISHED:
            turn = event.payload.get("turn")
            if isinstance(turn, dict):
                error = turn.get("error")
        elif event.kind == EventKind.ERROR and event.payload.get("willRetry") is not True:
            error = event.payload.get("error")
        error = native_failure_message(error)
        message = " ".join(redact_text(str(error or "")).split())[:1_000]
        if message:
            return message
    return f"turn status={result.status}"


def owner_infrastructure_failure(result: TurnResult) -> bool:
    if result.status == "failed" and is_quota_failure(_turn_failure_message(result)):
        return True
    return _turn_error_code(result) in {
        "serverOverloaded", "responseStreamDisconnected", "responseStreamConnectionFailed",
        "httpConnectionFailed", "unauthorized", "usageLimitExceeded", "internalServerError",
        "responseTooManyFailedAttempts",
    }


def validate_owner_provider_output(provider: str, decoded: dict, schema: dict) -> None:
    if provider == "kimi_code":
        try:
            jsonschema.validate(decoded, schema)
        except jsonschema.ValidationError as exc:
            raise ValueError(exc.message) from exc
