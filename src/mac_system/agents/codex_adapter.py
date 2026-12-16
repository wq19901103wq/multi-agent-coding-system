"""Codex Project Lead startup, model catalog and supported app-server settings."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from mac_system.agents.ds_models import model_default
from mac_system.agents.codex_runtime import CodexAppServerThread, _codex_mcp_only, _turn_error_code
from mac_system.agents.root_runtime import ProjectLeadRuntime, ProjectLeadRuntimeContext


def _codex_multi_agent_config(mode: object, *, expose_roles: bool) -> bool | dict[str, Any]:
    # Preserve both original wire shapes when the mode is native, absent or unknown.
    if mode == "proactive":
        return _codex_mcp_only()
    return {"enabled": True, "hide_spawn_agent_metadata": False} if expose_roles else True


def _codex_role_overrides(
    agent_config: dict[str, Any], config_directory: Path,
) -> dict[str, Any]:
    """Translate operator config to Codex's official ``agents.<role>`` layer."""

    configured = agent_config.get("codex_agent_roles")
    if not isinstance(configured, dict):
        return {}
    overrides: dict[str, Any] = {}
    official_fields = ("description", "config_file", "nickname_candidates")
    for role_name, raw_role in configured.items():
        if not isinstance(role_name, str) or not isinstance(raw_role, dict):
            continue
        if raw_role.get("enabled", True) is not True:
            continue
        role = {
            field: raw_role[field]
            for field in official_fields
            if raw_role.get(field) is not None
        }
        config_file = role.get("config_file")
        if isinstance(config_file, str) and config_file:
            path = Path(config_file).expanduser()
            if not path.is_absolute():
                path = config_directory / path
            role["config_file"] = str(path.resolve())
        if role:
            overrides[f"agents.{role_name}"] = role
    return overrides


def build_codex(settings, agent_config, context: ProjectLeadRuntimeContext) -> ProjectLeadRuntime:
    """Compose the default Project Lead from the Codex-native adapter."""

    mode = context.multi_agent_mode or agent_config.get("codex_multi_agent_mode")
    role_overrides = {} if mode == "proactive" else _codex_role_overrides(
        agent_config, settings.agent_config_path.parent,
    )
    return CodexAppServerThread(
        codex_bin=settings.codex_bin,
        silence_timeout_seconds=settings.project_lead_silence_timeout_seconds,
        # With takeover enabled, one brief continuation is enough. Don't
        # spend the whole standalone retry budget before the backup starts.
        continuation_max_attempts=(min(1, settings.codex_continuation_max_attempts)
                                   if settings.project_lead_failover_provider
                                   else settings.codex_continuation_max_attempts),
        continuation_wait_budget_seconds=(
            settings.codex_continuation_wait_budget_seconds
        ),
        continuation_jitter_ratio=settings.codex_continuation_jitter_ratio,
        provider_probe_enabled=settings.codex_provider_probe_enabled,
        proxy_recovery_enabled=settings.codex_proxy_recovery_enabled,
        proxy_recovery_socket=settings.codex_proxy_recovery_socket,
        proxy_recovery_cooldown_seconds=(
            settings.codex_proxy_recovery_cooldown_seconds
        ),
        cwd=context.cwd,
        tools=list(context.tools),
        # Do not replace or augment Codex's native workflow prompt.
        developer_instructions=None,
        event_handler=context.event_handler,
        server_request_handler=context.server_request_handler,
        # Switching delegation must not change the execution sandbox.
        sandbox="workspace-write",
        approval_policy="on-request",
        ephemeral=False,
        environments=None,
        thread_config={
            # A per-project ``/model`` choice overrides the built-in
            # default; the model is fixed when the native thread starts.
            "model": context.lead_model or model_default("codex"),
            "model_reasoning_effort": "xhigh",
            # The built-in OpenAI provider enables Responses over
            # WebSocket and cannot be overridden. This environment's
            # proxy accepts HTTPS but makes every WebSocket turn burn
            # through Codex's retry budget before falling back. Define an
            # equivalent authenticated provider through Codex's official
            # per-thread config surface and select HTTPS from the start.
            "model_provider": "mac_openai_https",
            "model_providers.mac_openai_https": {
                "name": "OpenAI HTTPS",
                "wire_api": "responses",
                "requires_openai_auth": True,
                "supports_websockets": False,
                "stream_max_retries": 10,
            },
            # Let Codex use the selected model's compaction limit and
            # headroom. Preserve the original mode as the rollback path.
            **({} if mode == "proactive" else {"model_auto_compact_token_limit": 80_000}),
            # Codex hides the agent_type parameter and role descriptions by
            # default. Expose them when the operator registers roles.
            "features.multi_agent_v2": _codex_multi_agent_config(
                mode, expose_roles=bool(role_overrides),
            ),
            "features.default_mode_request_user_input": True,
            "sandbox_workspace_write.network_access": True,
            **role_overrides,
            **settings.chrome_mcp_config(context.cwd),
        },
        codex_home=None,
    )


async def codex_models(settings, cwd: Path):
    # A separate catalog connection cannot disturb the active project
    # thread, and does not start a model turn or spend inference tokens.
    catalog = CodexAppServerThread(
        codex_bin=settings.codex_bin, cwd=cwd,
        tools=[], startup_timeout_seconds=15, request_timeout_seconds=15,
    )
    try:
        return await asyncio.wait_for(catalog.list_models(), timeout=25)
    finally:
        await catalog.close()


def handoff_error(result):
    """Only structured infrastructure failures can justify an opt-in takeover."""
    code = _turn_error_code(result)
    return code in {
        "serverOverloaded", "responseStreamDisconnected",
        "responseStreamConnectionFailed", "httpConnectionFailed",
        "unauthorized", "usageLimitExceeded", "internalServerError",
        "responseTooManyFailedAttempts",
    }, code == "usageLimitExceeded"
