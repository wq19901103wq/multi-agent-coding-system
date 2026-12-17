"""Register built-in coding agents and map project settings to their native clients."""
from __future__ import annotations

from mac_system.agents import openrouter
from mac_system.agents.claude_runtime import ClaudeCodeThread, claude_runtime_env
from mac_system.agents.codex_adapter import build_codex, codex_models, handoff_error
from mac_system.agents.ds_models import (
    DS_PROVIDERS, alternate_channel, compose_ds_choice, ds_model_catalog, ds_model_name, ds_model_runtime,
    effective_channel, model_context_key, model_default,
    parse_ds_choice, read_ds_selection, selection_to_choice, write_ds_selection,
)
from mac_system.agents.dsh_runtime import DshACPThread
from mac_system.agents.kimi_runtime import KimiWireThread
from mac_system.agents.codex_runtime import CodexAppServerThread
from mac_system.agents.root_runtime import (
    LeadCapabilities,
    ProjectLeadRuntimeRegistry,
    _DELEGATION_GUIDANCE,
)


# Existing explicit policies. Registering an adapter never opts it into a
# provider switch or grants it access to a different provider's async cards.
DEFAULT_LEAD_PROVIDER = CodexAppServerThread.provider_id
HANDOFF_SOURCE = CodexAppServerThread.provider_id
HANDOFF_TARGET = KimiWireThread.provider_id
ASYNC_CARD_PROVIDER = CodexAppServerThread.provider_id
VISION_TARGET = CodexAppServerThread.provider_id
QUOTA_FALLBACKS = {KimiWireThread.provider_id: (ClaudeCodeThread.provider_id, DshACPThread.provider_id)}


def classify_handoff(provider, result):
    return handoff_error(result) if provider == HANDOFF_SOURCE else (False, False)


def native_error_info(error):
    return error.get("codexErrorInfo") if isinstance(error, dict) else None


def build_kimi(settings, context):
    return KimiWireThread(
        kimi_bin=settings.kimi_bin, cwd=context.cwd, tools=list(context.tools),
        tool_timeout_seconds=settings.agent_timeout_seconds,
        event_handler=context.event_handler, server_request_handler=context.server_request_handler,
        silence_timeout_seconds=settings.project_lead_silence_timeout_seconds,
    )


def build_dsh(settings, context):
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


def build_claude(settings, context):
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


def build_lead_registry(get_settings, get_agent_config) -> ProjectLeadRuntimeRegistry:
    """Read the current configuration when constructing a transport, including on rebind."""
    registry = ProjectLeadRuntimeRegistry()
    registry.register(
        CodexAppServerThread.provider_id,
        lambda context: build_codex(get_settings(), get_agent_config(), context),
        display_name=CodexAppServerThread.display_name,
        capabilities=LeadCapabilities(persistent_tools=True, cumulative_usage=True,
                                      native_children=True),
    )
    for adapter, builder in (
        (ClaudeCodeThread, build_claude),
        (DshACPThread, build_dsh),
        (KimiWireThread, build_kimi),
    ):
        registry.register(
            adapter.provider_id, lambda context, build=builder: build(get_settings(), context),
            display_name=adapter.display_name,
        )
    return registry


def selected_model(provider, context):
    if provider in DS_PROVIDERS:
        return selection_to_choice(read_ds_selection(context, provider))
    return (context or {}).get(model_context_key(provider)) or None


async def lead_models(settings, provider, cwd):
    if provider in DS_PROVIDERS:
        models = ds_model_catalog(settings)
        if provider == "claude_code" and openrouter.read_key(settings):
            models.extend({
                "model": f"openrouter-{alias}", "displayName": f"OpenRouter · {name}",
                "description": "免费入口，可能限流。主助手手动选择，不自动切到付费渠道。",
            } for alias, name in openrouter.MODELS.items())
        return models
    if provider == CodexAppServerThread.provider_id:
        return await codex_models(settings, cwd)
    raise RuntimeError("当前执行助手不支持 /model；不会替你切换执行助手。")


def changed_model_context(settings, provider, context, choice):
    """Validate before detaching. None means keep the existing native session."""
    old = selected_model(provider, context)
    updated = dict(context or {})
    if choice and choice.startswith("openrouter-") and provider != "claude_code":
        raise RuntimeError("请先切换到 Claude Code 再选择 OpenRouter 免费模型。")
    if provider in DS_PROVIDERS:
        selection = parse_ds_choice(choice) if choice else (None, None)
        if selection is None:
            raise RuntimeError("未知 DS 模型选项，请发送 `/model` 选择渠道和型号。")
        if choice:
            ds_model_runtime(settings, provider, choice)
        if read_ds_selection(context, provider) == selection:
            return old, None
        return old, write_ds_selection(updated, provider, *selection)
    if provider != CodexAppServerThread.provider_id:
        raise RuntimeError("当前执行助手不支持 /model。")
    default = model_default(provider)
    if (old or default) == (choice or default):
        return old, None
    if choice is None:
        updated.pop(model_context_key(provider), None)
    else:
        updated[model_context_key(provider)] = choice
    return old, updated


_WORKER_NAMES = {
    CodexAppServerThread.provider_id: CodexAppServerThread.display_name,
    ClaudeCodeThread.provider_id: ClaudeCodeThread.display_name,
    DshACPThread.provider_id: DshACPThread.display_name,
    KimiWireThread.provider_id: "Kimi Code",
    "pi": "Pi",
}


def worker_display(provider):
    return _WORKER_NAMES.get(provider, provider)


def worker_model(provider, profile, settings):
    configured = settings.claude_model if provider == ClaudeCodeThread.provider_id else None
    return str(profile.get("model") or "").strip() or configured or None


def worker_channel(settings, provider, model):
    if openrouter.is_free_worker(provider, model):
        return "openrouter"
    return backend_channel(settings, provider, {})


def backend_channel(settings, provider, context):
    if provider not in DS_PROVIDERS:
        return None
    channel, _ = read_ds_selection(context, provider)
    return channel or effective_channel(settings, provider, None)


def lead_backend_model(settings, provider, context):
    if provider in DS_PROVIDERS:
        channel, size = read_ds_selection(context, provider)
        if channel == "openrouter":
            return openrouter.MODELS[size]
        if size:
            return ds_model_name(size)
        return settings.claude_model if provider == ClaudeCodeThread.provider_id else None
    return selected_model(provider, context) or model_default(provider)


def alternate_model(settings, provider, context, unavailable):
    """Return an available, validated channel choice or leave the session alone."""
    previous = selected_model(provider, context)
    rejected = set()
    while True:
        candidate = alternate_channel(settings, provider, previous, exclude=rejected)
        if candidate is None:
            return None
        if not unavailable(provider, candidate):
            break
        rejected.add(candidate)
    try:
        choice = compose_ds_choice(candidate, "flash")
        ds_model_runtime(settings, provider, choice)
    except RuntimeError:
        return None
    return choice, write_ds_selection(context, provider, candidate, "flash")


def quota_fallback(settings, provider, registered, context, unavailable):
    for candidate in QUOTA_FALLBACKS.get(provider, ()):
        if candidate not in registered:
            continue
        default = effective_channel(settings, candidate, None)
        channels = ([default] if default else []) + [
            channel for channel in ("volcengine", "deepseek") if channel != default]
        for channel in channels:
            if unavailable(candidate, channel):
                continue
            try:
                ds_model_runtime(settings, candidate, compose_ds_choice(channel, "flash"))
            except RuntimeError:
                continue
            # Pin both fields even on the default channel. Its default model may be different.
            updated = write_ds_selection(context, candidate, channel, "flash")
            return candidate, channel, updated
    return None
