"""Run with Kimi's Python interpreter so credentials stay with its native SDK."""

import asyncio
import json
import os
import time


async def current_token(auth, ref):
    token = auth.load_tokens(ref)
    if not token:
        raise ValueError("Login required")
    if token.expires_at > time.time() + 15:
        return token
    if not token.refresh_token:
        raise ValueError("Login required")
    fresh = await auth.refresh_token(token.refresh_token)
    # Never undo a concurrent logout or overwrite a newer interactive login.
    current = auth.load_tokens(ref)
    if not current:
        raise ValueError("Login ended")
    if current != token:
        return current
    if not fresh.access_token or not fresh.refresh_token or fresh.expires_at <= time.time():
        raise ValueError("Invalid refresh response")
    auth.save_tokens(ref, fresh)
    return fresh


async def catalog():
    from kimi_cli.auth import oauth
    from kimi_cli.auth.platforms import get_platform_by_id, list_models
    from kimi_cli.config import get_config_file, load_config

    if not get_config_file().is_file():
        raise ValueError("Missing Kimi config")
    provider = load_config().providers["managed:kimi-code"]
    platform = get_platform_by_id("kimi-code")
    if not (provider.base_url.rstrip("/") == platform.base_url == "https://api.kimi.com/coding/v1"):
        raise ValueError("Unverified catalog endpoint")
    host = os.getenv("KIMI_CODE_OAUTH_HOST") or os.getenv("KIMI_OAUTH_HOST") or oauth.DEFAULT_OAUTH_HOST
    if host.rstrip("/") != "https://auth.kimi.com":
        raise ValueError("Unverified login endpoint")
    ref = provider.oauth
    if not ref or ref.storage != "file" or ref.key != oauth.KIMI_CODE_OAUTH_KEY:
        raise ValueError("Unverified login reference")
    token = await current_token(oauth, ref)
    models = await list_models(platform, token.access_token)
    return ["kimi-code/" + model.id for model in models]


if __name__ == "__main__":
    print(json.dumps(asyncio.run(catalog())))
