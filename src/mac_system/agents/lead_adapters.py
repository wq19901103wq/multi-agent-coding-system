"""Project model choices and explicit handoff policies."""
from __future__ import annotations

from mac_system.agents import openrouter
from mac_system.agents.claude_runtime import ClaudeCodeThread
from mac_system.agents.codex_adapter import codex_models, handoff_error
from mac_system.agents.ds_models import (
    DS_PROVIDERS, alternate_channel, compose_ds_choice, ds_model_catalog, ds_model_name, ds_model_runtime,
    ds_worker_models, dsh_credentials_path, effective_channel, model_context_key, model_default,
    parse_ds_choice, read_ds_selection, selection_to_choice, write_ds_selection,
)
from mac_system.agents.dsh_runtime import DshACPThread
from mac_system.agents.kimi_runtime import KIMI_FLASH, KimiWireThread
from mac_system.agents.codex_runtime import CodexAppServerThread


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


def native_failure_message(error):
    """Keep the terminal quota code even when its localized message is opaque."""
    if not isinstance(error, dict):
        return error
    info = native_error_info(error)
    message = error.get("message")
    if message and (info == "usageLimitExceeded" or
                    isinstance(info, dict) and "usageLimitExceeded" in info):
        return f"usageLimitExceeded: {message}"
    return message or info


def selected_model(provider, context):
    if provider in DS_PROVIDERS:
        return selection_to_choice(read_ds_selection(context, provider))
    return (context or {}).get(model_context_key(provider)) or None


async def lead_models(settings, provider, cwd):
    if provider == KimiWireThread.provider_id:
        return [{"model": KIMI_FLASH, "displayName": "Kimi K3.2 Flash",
                 "description": "适合日常编程，支持 1M 上下文，使用 Kimi Code 会员额度。"}]
    if provider in DS_PROVIDERS:
        models = ds_model_catalog(settings)
        if provider == "claude_code" and openrouter.read_key(settings):
            models.extend({
                "model": f"openrouter-{alias}", "displayName": f"OpenRouter · {name}",
                "description": (
                    "免费入口，可能限流。主助手手动选择，不自动切到付费渠道。"
                    if alias in openrouter.FREE_MODELS else
                    "付费入口，按量计费。主助手手动选择，不自动切换渠道。"
                ),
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
        raise RuntimeError("请先切换到 Claude Code 再选择 OpenRouter 模型。")
    if provider in DS_PROVIDERS:
        selection = parse_ds_choice(choice) if choice else (None, None)
        if selection is None:
            raise RuntimeError("未知 DS 模型选项，请发送 `/model` 选择渠道和型号。")
        if choice:
            ds_model_runtime(settings, provider, choice)
        if read_ds_selection(context, provider) == selection:
            return old, None
        return old, write_ds_selection(updated, provider, *selection)
    if provider == KimiWireThread.provider_id:
        if choice not in (None, KIMI_FLASH):
            raise RuntimeError(f"Kimi 仅支持 /model {KIMI_FLASH} 或 /model default。")
    elif provider != CodexAppServerThread.provider_id:
        raise RuntimeError("当前执行助手不支持 /model。")
    default = model_default(provider)
    if (old or default) == (choice or default):
        return old, None
    if choice is None:
        updated.pop(model_context_key(provider), None)
    else:
        updated[model_context_key(provider)] = choice
    return old, updated


def worker_profile(settings, provider, worker, config, agent_config):
    """Expose only public fields and models available on this route."""
    profile = {k: config[k] for k in ("description", "mode", "provider") if config.get(k) is not None}
    if getattr(worker, "model", None):
        worker.model, alternate = ds_worker_models(
            settings, provider, worker.model, agent_config.get("worker_models_by_endpoint", {})
        )
        alternatives = config.get("alternate_models", [config.get("alternate_model") or alternate])
        if not isinstance(alternatives, list):
            raise ValueError(f"Expected alternate_models to be a list for {provider}")
        models = [worker.model]
        for choice in alternatives:
            if isinstance(choice, str) and choice.strip() and choice.strip() not in models:
                models.append(choice.strip())
        profile.update(model=worker.model, models=models)
    if (provider == ClaudeCodeThread.provider_id and config.get("prefer_openrouter_free")
            and worker.openrouter_key_file):
        free = list(openrouter.FREE_MODELS.values()) if openrouter.read_key(worker) else []
        # A configured but unreadable free key must not make paid execution implicit.
        profile.update(model=openrouter.MODELS["glm-5.3"] if free else None,
                       models=free + [m for m in profile.get("models", []) if m not in free])
    if provider == ClaudeCodeThread.provider_id and "models" in profile:
        # Paid OpenRouter routes are reserved for the project lead's explicit
        # /model choice and must never enter delegated worker configuration.
        profile["models"] = [m for m in profile["models"]
                             if not openrouter.is_paid_model(provider, m)]
        if openrouter.is_paid_model(provider, profile.get("model")):
            profile["model"] = None
    return profile


def worker_model(provider, profile, settings):
    configured = settings.claude_model if provider == ClaudeCodeThread.provider_id else None
    model = str(profile.get("model") or "").strip() or configured or None
    return None if openrouter.is_paid_model(provider, model) else model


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


def observed_backend_model(provider, configured, reported):
    """Codex reports its active model. Other clients may report a dated alias."""
    name = reported.strip() if isinstance(reported, str) else None
    return (name or configured) if provider == CodexAppServerThread.provider_id else (configured or name)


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
    return choice


def quota_fallback(settings, provider, registered, unavailable):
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
                choice = compose_ds_choice(channel, "flash")
                _, env = ds_model_runtime(settings, candidate, choice)
            except RuntimeError:
                continue
            if (candidate == DshACPThread.provider_id and channel == "deepseek"
                    and not env.get("DEEPSEEK_API_KEY") and not dsh_credentials_path(settings).is_file()):
                continue
            # Pin both fields even on the default channel. Its default model may be different.
            return candidate, choice
    return None
