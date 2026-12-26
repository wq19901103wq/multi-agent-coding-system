"""Explicit DS channel choices shared by the Claude and DSH hosts."""

from __future__ import annotations

import re
from pathlib import Path

from mac_system.agents import openrouter


DS_PROVIDERS = {"claude_code", "dsh"}
DS_CHANNELS = ("deepseek", "volcengine")
DS_SIZES = ("flash", "pro")
# Wire/picker format: one string "{channel}-{size}". This is an option id on
# the Feishu boundary only; persistence uses the separate channel/size keys.
DS_MODELS = {
    f"{channel}-{size}": (channel, size)
    for channel in DS_CHANNELS
    for size in DS_SIZES
}


def dsh_credentials_path(settings) -> Path:
    home = settings.dsh_home or Path.home() / ".dsh"
    return home.expanduser().absolute() / ".credentials.yaml"


def ds_model_name(size: str) -> str:
    """The wire model name is a presentation detail derived from the size."""

    if size not in DS_SIZES:
        raise RuntimeError(f"未知 DS 规格：{size}")
    return f"deepseek-v4-{size}"


def model_context_key(provider: str) -> str:
    return "lead_model" if provider == "codex" else f"lead_model_{provider}"


def channel_context_key(provider: str) -> str:
    return f"lead_channel_{provider}"


def size_context_key(provider: str) -> str:
    return f"lead_size_{provider}"


def read_ds_selection(context: dict | None, provider: str) -> tuple[str | None, str | None]:
    """(channel, size) persisted for a DS provider; (None, None) = host default.

    Reads the current keys first and falls back to the legacy combined
    ``lead_model_{provider}`` string, so rows migrate lazily on first write.
    """

    context = context or {}
    channel = context.get(channel_context_key(provider))
    size = context.get(size_context_key(provider))
    if channel == "openrouter":
        if provider != "claude_code" or size not in openrouter.MODELS:
            raise RuntimeError("无效的 OpenRouter 模型设置。")
        return channel, size
    if channel in DS_CHANNELS:
        return channel, size if size in DS_SIZES else "flash"
    parsed = parse_ds_choice(context.get(model_context_key(provider)))
    if parsed is not None:
        return parsed
    return None, None


def write_ds_selection(
    context: dict | None, provider: str, channel: str | None, size: str | None,
) -> dict:
    """Return ``context`` with the DS selection normalized.

    channel=None removes the selection (host default). The legacy combined key
    is always dropped, so every write also finishes a lazy migration.
    """

    context = dict(context or {})
    context.pop(model_context_key(provider), None)
    if channel is None:
        context.pop(channel_context_key(provider), None)
        context.pop(size_context_key(provider), None)
        return context
    if (parse_ds_choice(f"{channel}-{size}") != (channel, size)
            or (channel == "openrouter" and provider != "claude_code")):
        raise RuntimeError(f"未知 DS 渠道/规格组合：{channel}-{size}")
    context[channel_context_key(provider)] = channel
    context[size_context_key(provider)] = size
    return context


def selection_to_choice(selection: tuple[str | None, str | None]) -> str | None:
    """Wire choice string for a selection; None when it is the host default."""

    channel, size = selection
    return compose_ds_choice(channel, size) if channel else None


def migrate_legacy_ds_selection(context: dict | None, provider: str) -> dict:
    """Normalize one project's context, converting a legacy combined key if present."""

    channel, size = read_ds_selection(context, provider)
    return write_ds_selection(context, provider, channel, size)


def model_default(provider: str) -> str | None:
    """Built-in default model; None means the assistant's own interface default
    (for Claude/DSH that is whatever the configured base URL/credentials say)."""

    return "gpt-6.2-sol" if provider == "codex" else None


def parse_ds_choice(choice: str | None) -> tuple[str, str] | None:
    """Split a persisted DS choice into (channel, size).

    None means the host default (``.env`` base URL/credentials). The literal
    "default" is a display sentinel used by picker buttons, never persisted.
    """

    if choice and choice in DS_MODELS:
        return DS_MODELS[choice]
    if choice and choice.startswith("openrouter-"):
        alias = choice.removeprefix("openrouter-")
        if alias in openrouter.MODELS:
            return "openrouter", alias
    return None


def compose_ds_choice(channel: str, size: str) -> str:
    """The single place that builds a persisted DS choice string."""

    choice = f"{channel}-{size}"
    if parse_ds_choice(choice) != (channel, size):
        raise RuntimeError(f"未知 DS 渠道/规格组合：{choice}")
    return choice


def ds_model_catalog(settings) -> list[dict]:
    return [
        {
            "model": choice,
            "displayName": f"{'DeepSeek 官方' if channel == 'deepseek' else '火山方舟'} · {ds_model_name(size)}",
            "description": "使用各渠道独立的账户和额度。",
        }
        for choice, (channel, size) in DS_MODELS.items()
        if channel != "volcengine" or settings.volcengine_api_key
    ]


def backend_failure_kind(detail: str) -> str:
    """Classify explicit billing or concurrency denials without retaining text."""

    text = (detail or "").lower()
    if any(marker in text for marker in (
        "insufficient balance", "credit balance is insufficient", "extra usage balance has run out",
    )) or re.search(
        r"""(?:^\s*|\bhttp\s+|\b(?:api error|error code|status(?:_code)?["']?)\s*:\s*)402\b""", text
    ):
        return "balance"
    if ("concurrent request limit" in text or "concurrency limit triggered" in text
            or "concurrency limit exceeded" in text):
        return "concurrency"
    if "access_terminated_error" in text:
        return "access"
    if "billing_error" in text or "billing error" in text:
        return "billing"
    if ("setlimitexceeded" in text or "model quota exceeded" in text
            or "model-specific usage limit" in text or "model usage limit" in text
            or re.search(r"usage limit for (?:the |this )?(?:[^\s]+ )?model\b", text)):
        return "model_quota"
    if ("plan usage quota exceeded" in text or re.search(
            r"\bexceeded (?:your |the )?(?:\d+[- ]hour|weekly|monthly) usage quota\b", text)):
        return "plan_quota"
    if ("usagelimitexceeded" in text or "usage_limit_reached" in text
            or "usage limit" in text or "quota exceeded" in text
            or re.search(r"""["']code["']\s*:\s*["']quota["']""", text)
            or re.search(r"\bexceeded (?:your |the )?(?:(?:\d+[- ]\w+|daily|weekly|monthly) )?usage quota\b", text)):
        return "quota"
    return ""


def shared_backend_limit(provider: str, channel: str | None, detail: str) -> bool:
    """Scope known account/plan denials. Do not widen an unspecified model failure."""
    kind = backend_failure_kind(detail)
    if provider == "codex" and channel is None:
        return kind in {"quota", "plan_quota"}
    if provider == "kimi_code" and channel is None:
        return kind in {"quota", "plan_quota", "balance", "concurrency"}
    if channel and kind == "balance":
        return True
    return channel == "volcengine" and kind == "plan_quota"


def is_quota_failure(detail: str) -> bool:
    """Compatibility predicate for explicit exhausted/blocked backend failures."""

    return bool(backend_failure_kind(detail))


_VISION_MARKERS = (
    # DeepSeek text-only models reject image content blocks with this 400.
    "model only support text input",
    "supports text input",
    "image input is not supported",
    "image input not supported",
    "images are not supported",
    "does not support image",
    "doesn't support image",
    "图片输入暂不支持",
    "图像输入暂不支持",
    "图片和视频输入暂不支持",
    "不支持图片",
    "不支持图像",
)


def is_vision_failure(detail: str | None) -> bool:
    """Recognize "this model cannot see images" errors (vs. quota/transient).

    Text-only models (DeepSeek v4 on either billing channel) reject any image
    content block before producing output. The failure is structural: it will
    recur on every retry with the same model, so the fix is switching to a
    vision-capable execution provider, not a channel or timing retry.
    """

    text = (detail or "").lower()
    return any(marker in text for marker in _VISION_MARKERS)


def _base_url_channel(base_url: str | None) -> str | None:
    if not base_url:
        return None
    if "volces.com" in base_url:
        return "volcengine"
    if "deepseek.com" in base_url:
        return "deepseek"
    return None


def effective_channel(settings, provider: str, choice: str | None) -> str | None:
    """Which billing channel a project currently resolves to."""

    parsed = parse_ds_choice(choice)
    if parsed is not None:
        return parsed[0]
    # Single inference point for the implicit default channel: the base URL
    # domain configured in .env decides which billing account a project uses
    # when no explicit /model choice is stored.
    base = (settings.anthropic_base_url if provider == "claude_code"
            else settings.deepseek_base_url)
    return _base_url_channel(base)


def ds_worker_models(settings, provider: str, model: str, by_endpoint: dict) -> tuple[str, str | None]:
    """Apply a verified pair only to Flash workers on the matching endpoint."""
    if provider not in DS_PROVIDERS:
        return model, None
    base = settings.anthropic_base_url if provider == "claude_code" else settings.deepseek_base_url
    endpoint = (base or "").rstrip("/")
    pair = by_endpoint.get(endpoint)
    if pair and model in {"deepseek-flash", ds_model_name("flash"), pair["model"]}:
        return pair["model"], pair.get("alternate_model")
    return model, None


def official_ds_key(settings) -> str | None:
    """A DSH key follows its configured endpoint, even when named DEEPSEEK_API_KEY."""
    key = settings.deepseek_api_key
    base = (settings.deepseek_base_url or "").rstrip("/")
    if key and key != settings.volcengine_api_key and (
        not base or base == "https://api.deepseek.com" or base.startswith("https://api.deepseek.com/")
    ):
        return key
    if (settings.anthropic_base_url or "").rstrip("/") == "https://api.deepseek.com/anthropic":
        token = settings.anthropic_auth_token or settings.anthropic_api_key
        if token and token != settings.volcengine_api_key:
            return token
        if token:
            raise RuntimeError("DeepSeek 官方渠道不可用，请配置独立的官方凭据。")
    if key:
        # DSH inherits this environment variable even when its overlay omits it.
        raise RuntimeError("DeepSeek 官方渠道不可用，请配置独立的官方凭据。")
    return None


def alternate_channel(
    settings, provider: str, choice: str | None, *, exclude: set | frozenset = frozenset(),
) -> str | None:
    """Pick another configured billing channel, preferring an explicit API key.

    DSH can resolve the official DeepSeek key from its native credential store,
    so the official channel counts as configured even without DEEPSEEK_API_KEY.
    ``exclude`` skips channels (e.g. recently marked quota-exhausted).
    """

    current = effective_channel(settings, provider, choice)
    if current == "openrouter":
        return None
    candidates = []
    try:
        official_usable = bool(official_ds_key(settings)) or provider == "dsh"
    except RuntimeError:
        official_usable = False
    if official_usable:
        candidates.append("deepseek")
    if settings.volcengine_api_key:
        candidates.append("volcengine")
    for channel in candidates:
        if channel != current and channel not in exclude:
            return channel
    return None


def ds_model_runtime(settings, provider: str, choice: str) -> tuple[str, dict[str, str]]:
    """Resolve an explicit choice without changing global CLI configuration."""

    parsed = parse_ds_choice(choice)
    if parsed is None:
        raise RuntimeError("未知 DS 模型选项，请发送 `/model` 选择渠道和型号。")
    channel, size = parsed
    if channel == "openrouter":
        return openrouter.runtime(settings, provider, size)
    model = ds_model_name(size)
    if channel == "volcengine":
        if not settings.volcengine_api_key:
            raise RuntimeError("火山方舟渠道未配置 API Key，请先配置 VOLCENGINE_API_KEY。")
        base_url, key = settings.volcengine_base_url, settings.volcengine_api_key
    else:
        base_url = "https://api.deepseek.com/anthropic"
        key = official_ds_key(settings)
        if not key and provider == "claude_code":
            raise RuntimeError("DeepSeek 官方渠道未配置 API Key，请先配置 DEEPSEEK_API_KEY。")
        # DSH can resolve the official key from its native credential store.
    if provider == "dsh":
        return model, {
            "DEEPSEEK_BASE_URL": base_url,
            **({"DEEPSEEK_API_KEY": key} if key else {}),
        }
    return model, {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": model,
        **{f"ANTHROPIC_DEFAULT_{size}_MODEL": model for size in ("OPUS", "SONNET", "HAIKU")},
    }
