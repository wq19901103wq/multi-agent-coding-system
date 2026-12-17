"""Resolve the billing route of the actual client, independent of its MAC role."""
from __future__ import annotations

from mac_system.agents.ds_models import DS_PROVIDERS, effective_channel, selection_to_choice, read_ds_selection
from mac_system.agents.openrouter import is_free_worker


CLOUDS = {"kimi": "Kimi", "openai": "OpenAI", "deepseek": "DeepSeek 官方",
          "volcengine": "火山方舟", "anthropic": "Anthropic", "openrouter": "OpenRouter"}


def billing_cloud(settings, provider: str, *, project_context=None, profile=None) -> str | None:
    # Only a project lead receives an explicit /model selection. Workers and
    # isolated Owner clients resolve their own defaults even in the same project.
    if provider in DS_PROVIDERS:
        if project_context is None and is_free_worker(provider, (profile or {}).get("model")):
            return "openrouter"
        selection = selection_to_choice(read_ds_selection(project_context, provider))
        channel = effective_channel(settings, provider, selection)
        if channel:
            return channel
    if provider == "pi":
        return (profile or {}).get("provider")
    return {"kimi_code": "kimi", "codex": "openai", "claude_code": "anthropic",
            "dsh": "deepseek"}.get(provider)
