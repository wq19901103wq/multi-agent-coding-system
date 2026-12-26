"""OpenRouter routes for Claude Code's native Messages client.

Free models are the only default worker routes; paid DeepSeek routes are
available only by explicit lead selection and never enter automatic failover.
"""

from pathlib import Path

import httpx


BASE = "https://openrouter.ai/api"
FREE_MODELS = {
    "glm-5.3": "z-ai/glm-5.3:free",
    "nemotron": "nvidia/nemotron-3.5-super-vl:free",
    "free": "openrouter/free",
}
PAID_MODELS = {
    "deepseek-v4.1-flash": "deepseek/deepseek-v4.1-flash",
}
MODELS = {**FREE_MODELS, **PAID_MODELS}


def is_free_worker(provider: str, model: str | None) -> bool:
    return provider == "claude_code" and model in FREE_MODELS.values()


def is_paid_model(provider: str, model: str | None) -> bool:
    if provider != "claude_code" or not model:
        return False
    name = model.strip()
    return name in PAID_MODELS.values() or (
        name.startswith("openrouter-") and name.removeprefix("openrouter-") in PAID_MODELS
    )


def is_openrouter_model(provider: str, model: str | None) -> bool:
    return provider == "claude_code" and model in MODELS.values()


def read_key(settings) -> str | None:
    path = getattr(settings, "openrouter_key_file", None)
    if not path:
        return None
    try:
        key = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return key if key.startswith("sk-or-") and key.isprintable() and " " not in key else None


def free_models(key: str) -> list[str]:
    response = httpx.get(
        BASE + "/v1/models/user", headers={"Authorization": f"Bearer {key}"},
        timeout=12, follow_redirects=False,
    )
    response.raise_for_status()
    result = set()
    for row in response.json()["data"]:
        name, prices = row["id"], row.get("pricing") or {}
        if not (name.endswith(":free") or name == "openrouter/free"):
            continue
        if (prices.get("prompt") is not None and prices.get("completion") is not None
                and all(float(prices.get(field, 0)) == 0 for field in ("prompt", "completion", "request"))):
            result.add(name)
    return sorted(result)


def runtime(settings, provider, alias):
    if provider != "claude_code" or alias not in MODELS:
        raise RuntimeError("请在 Claude Code 的 /model 中选择 OpenRouter 模型。")
    model = MODELS[alias]
    return model, model_env(settings, model)


def model_env(settings, model: str) -> dict[str, str]:
    if model not in MODELS.values():
        raise RuntimeError("无效的 OpenRouter 模型。")
    key = read_key(settings)
    if not key:
        raise RuntimeError("OpenRouter 密钥文件不可用，请检查 OPENROUTER_KEY_FILE。")
    return {
        "ANTHROPIC_BASE_URL": BASE,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        **{f"ANTHROPIC_DEFAULT_{tier}_MODEL": model for tier in ("OPUS", "SONNET", "HAIKU")},
    }
