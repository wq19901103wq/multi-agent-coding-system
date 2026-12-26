"""One entry per coding client. MAC uses only the capabilities it exposes."""
from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from mac_system.agents import openrouter
from mac_system.agents.claude_runtime import ClaudeCodeThread, claude_runtime_env
from mac_system.agents.claude_worker import ClaudeCodeRuntime
from mac_system.agents.codex_adapter import build_codex
from mac_system.agents.codex_runtime import CodexAppServerThread
from mac_system.agents.codex_worker import CodexRuntime
from mac_system.agents.ds_models import ds_model_runtime
from mac_system.agents.dsh_runtime import DshACPThread
from mac_system.agents.dsh_worker import DshWorker
from mac_system.agents.kimi_runtime import KimiWireThread
from mac_system.agents.kimi_worker import KimiCodeRuntime
from mac_system.agents.pi_worker import PiRuntime
from mac_system.agents.root_runtime import (
    LeadCapabilities, ProjectLeadRuntime, ProjectLeadRuntimeContext,
    ProjectLeadRuntimeRegistry, _DELEGATION_GUIDANCE,
)
from mac_system.agents.runtime import AgentRuntime
from mac_system.config import Settings


@dataclass(frozen=True, kw_only=True)
class CodingAgent:
    name: str
    session: Callable[[Settings, dict, ProjectLeadRuntimeContext], ProjectLeadRuntime] | None = None
    task: Callable[[Settings, dict], AgentRuntime | None] | None = None
    alias: str = ""
    mcp: bool = False
    capabilities: LeadCapabilities = LeadCapabilities()
    task_label: str = ""
    short_name: str = ""


def build_kimi(settings, _config, context):
    return KimiWireThread(
        kimi_bin=settings.kimi_bin, cwd=context.cwd, tools=list(context.tools),
        model=context.lead_model,
        tool_timeout_seconds=settings.agent_timeout_seconds,
        event_handler=context.event_handler, server_request_handler=context.server_request_handler,
        silence_timeout_seconds=settings.project_lead_silence_timeout_seconds,
    )


def build_dsh(settings, _config, context):
    env = {}
    for field, key in (("deepseek_api_key", "DEEPSEEK_API_KEY"),
                       ("deepseek_base_url", "DEEPSEEK_BASE_URL")):
        value = getattr(settings, field)
        if value:
            env[key] = value
    model = None
    if context.lead_model:
        model, env = ds_model_runtime(settings, "dsh", context.lead_model)
    return DshACPThread(
        dsh_bin=settings.dsh_bin, dsh_home=settings.dsh_home,
        cwd=context.cwd, tools=list(context.tools), env=env, model=model,
        event_handler=context.event_handler, server_request_handler=context.server_request_handler,
        silence_timeout_seconds=settings.project_lead_silence_timeout_seconds,
    )


def build_claude(settings, _config, context):
    model = settings.claude_model or None
    env = claude_runtime_env(settings)
    if context.lead_model:
        model, overrides = ds_model_runtime(settings, "claude_code", context.lead_model)
        env.update(overrides)
    return ClaudeCodeThread(
        claude_bin=settings.claude_bin, cwd=context.cwd, tools=list(context.tools),
        event_handler=context.event_handler, server_request_handler=context.server_request_handler,
        model=model, env=env,
        setting_sources=[] if env.get("ANTHROPIC_BASE_URL") == openrouter.BASE else None,
        append_system_prompt=(
            _DELEGATION_GUIDANCE if context.multi_agent_mode == "proactive" else None
        ),
        silence_timeout_seconds=settings.project_lead_silence_timeout_seconds,
    )


def _available(binary) -> bool:
    return bool(binary and (Path(binary).is_file() or shutil.which(str(binary))))


def _claude_task(settings, _config):
    claude = ClaudeCodeRuntime(
        claude_bin=settings.claude_bin,
        anthropic_api_key=settings.anthropic_api_key,
        anthropic_auth_token=settings.anthropic_auth_token,
        claude_model=settings.claude_model,
        anthropic_base_url=settings.anthropic_base_url,
        anthropic_default_opus_model=settings.anthropic_default_opus_model,
        anthropic_default_sonnet_model=settings.anthropic_default_sonnet_model,
        anthropic_default_haiku_model=settings.anthropic_default_haiku_model,
        claude_code_effort_level=settings.claude_code_effort_level,
        api_timeout_ms=settings.api_timeout_ms,
        openrouter_key_file=getattr(settings, "openrouter_key_file", None),
    )
    # The legacy router needs its default even when delegation is disabled.
    if not _available(settings.claude_bin):
        claude.delegation_access = frozenset()
    return claude


def _dsh_task(settings, _config):
    if _available(settings.dsh_bin):
        worker = DshWorker(settings)
        if worker.api_key or worker.credentials.is_file():
            return worker
    return None


def cli_task(runtime, binary_setting, *options):
    """Bind a standard CLI to its executable and explicitly supported options."""
    def build(settings, config):
        binary = getattr(settings, binary_setting, None)
        if _available(binary):
            return runtime(binary, config.get("model"), **{k: config.get(k) for k in options})
        return None
    return build


ADAPTERS = {
    CodexAppServerThread.provider_id: CodingAgent(
        name=CodexAppServerThread.display_name, session=build_codex, mcp=True,
        task=cli_task(CodexRuntime, "codex_bin"),
        capabilities=LeadCapabilities(persistent_tools=True, cumulative_usage=True, native_children=True),
    ),
    KimiWireThread.provider_id: CodingAgent(
        name=KimiWireThread.display_name, alias="kimi", task_label="Kimi Code",
        session=build_kimi, mcp=True, task=cli_task(KimiCodeRuntime, "kimi_bin"),
    ),
    ClaudeCodeThread.provider_id: CodingAgent(
        name=ClaudeCodeThread.display_name, alias="claude",
        session=build_claude, mcp=True, task=_claude_task,
    ),
    DshACPThread.provider_id: CodingAgent(
        name=DshACPThread.display_name, short_name="DSH",
        session=build_dsh, mcp=True, task=_dsh_task,
    ),
    PiRuntime.provider_name: CodingAgent(
        name="Pi", task=cli_task(PiRuntime, "pi_bin", "provider", "thinking"),
    ),
}


def build_lead_registry(get_settings, get_agent_config) -> ProjectLeadRuntimeRegistry:
    """Bind the current settings only when opening a new transport."""
    def installed(provider):
        adapter = ADAPTERS.get(provider)
        name = (adapter and adapter.alias) or provider
        binary = getattr(get_settings(), f"{name}_bin", None)
        return bool(binary and shutil.which(str(binary)))

    registry = ProjectLeadRuntimeRegistry(installed=installed)
    for provider, adapter in ADAPTERS.items():
        if adapter.session is not None:
            registry.register(
                provider, lambda context, build=adapter.session: build(get_settings(), get_agent_config(), context),
                display_name=adapter.name, mcp=adapter.mcp, capabilities=adapter.capabilities,
            )
    return registry


def session_commands() -> dict[str, str]:
    return {agent.alias or key: key for key, agent in ADAPTERS.items() if agent.session is not None}


def worker_display(provider):
    agent = ADAPTERS.get(provider)
    return (agent.task_label or agent.name) if agent else provider


def short_display(provider):
    agent = ADAPTERS.get(provider)
    return (agent.short_name or agent.name) if agent else provider
