"""Compare MAC worker choices with native catalogs, without starting a model turn."""
import asyncio
from functools import lru_cache
import json
import os
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import sys

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mac_system.agents.codex_adapter import codex_models
from mac_system.agents.runtime import build_agent_runtime
from mac_system.config import get_agent_config, get_settings

STATE = ROOT / ".mac" / "worker-models"
ARK = "https://ark.cn-beijing.volces.com/api/coding"


@lru_cache(maxsize=2)
def ark_catalog(base, key):
    # Never forward a key to a URL supplied by the model choices or a redirect.
    if (base or "").rstrip("/") != ARK or not key:
        raise ValueError("Unsupported endpoint")
    response = httpx.get(ARK + "/v1/models", headers={"Authorization": f"Bearer {key}"},
                         follow_redirects=False, timeout=12)
    response.raise_for_status()
    return [m["id"] for m in response.json()["data"] if m["id"].startswith("deepseek-")
            and m.get("status") == "Published" and m.get("api_supported", {}).get("messages")]


def kimi_catalog(binary):
    # Use Kimi's installed auth library. No login, refresh, or token in argv/output.
    python = Path(shutil.which(str(binary))).resolve().with_name("python")
    query = """
import asyncio, json
from kimi_cli.auth.oauth import load_tokens
from kimi_cli.auth.platforms import get_platform_by_id, list_models
from kimi_cli.config import get_config_file, load_config
if not get_config_file().is_file():
    raise SystemExit(1)
provider = load_config().providers['managed:kimi-code']
platform = get_platform_by_id('kimi-code')
if not (provider.base_url.rstrip('/') == platform.base_url == 'https://api.kimi.com/coding/v1'):
    raise SystemExit(1)
if not provider.oauth or provider.oauth.storage != 'file':
    raise SystemExit(1)
token = load_tokens(provider.oauth)
models = asyncio.run(list_models(platform, token.access_token))
print(json.dumps(['kimi-code/' + m.id for m in models]))
"""
    result = subprocess.run([python, "-I", "-c", query], capture_output=True, text=True,
                            check=True, timeout=18)
    return json.loads(result.stdout)


def pi_catalog(binary, provider):
    result = subprocess.run(
        [binary, "--no-extensions", "--no-context-files", "--no-skills", "--no-prompt-templates",
         "--offline", "--list-models", provider], check=True, capture_output=True,
        text=True, timeout=15, env={**os.environ, "NO_COLOR": "1"},
    )
    # Some Pi versions print the entire table on stderr, even on success.
    return [parts[1] for line in (result.stdout + "\n" + result.stderr).splitlines()
            if len(parts := line.split()) >= 2 and parts[0] == provider]


def compare(previous, choices, fetch, now):
    """An unavailable catalog is not evidence that a model disappeared."""
    report = {"choices": choices}
    try:
        models = sorted(set(fetch()))
        if not models or not all(isinstance(model, str) and model for model in models):
            raise ValueError("Empty or invalid catalog")
    except Exception as exc:
        error = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            error = f"HTTP {exc.response.status_code}"
        retained = {k: previous[k] for k in ("models", "checked_at", "last_change") if k in previous}
        return {**retained, **report, "status": "unverified", "error": error}
    report.update(status="ok", models=models, checked_at=now,
                  missing=sorted(set(choices) - set(models)))
    old = previous.get("models")
    if old and models != old:
        report["last_change"] = {"at": now, "added": sorted(set(models) - set(old)),
                                 "removed": sorted(set(old) - set(models))}
    elif "last_change" in previous:
        report["last_change"] = previous["last_change"]
    return report


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    target = STATE / "latest.json"
    old = json.loads(target.read_text())["workers"] if target.exists() else {}
    settings = get_settings()
    runtime = build_agent_runtime(settings, get_agent_config())
    profiles = runtime.provider_profiles()
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    readers = {
        "codex": lambda: [row["model"] for row in asyncio.run(codex_models(settings, ROOT))
                          if not row.get("hidden")],
        "kimi_code": lambda: kimi_catalog(settings.kimi_bin),
        "pi": lambda: pi_catalog(settings.pi_bin, profiles["pi"]["provider"]),
        "claude_code": lambda: ark_catalog(settings.anthropic_base_url,
                                         settings.anthropic_auth_token or settings.anthropic_api_key),
        "dsh": lambda: ark_catalog(settings.deepseek_base_url, settings.deepseek_api_key),
    }
    workers = {}
    for name, fetch in readers.items():
        choices = profiles.get(name, {}).get("models", [])
        row = compare(old.get(name, {}), choices, fetch, now)
        row["source"] = "local CLI" if name == "pi" else "provider"
        row["delegation"] = name in runtime.delegation_catalog()
        workers[name] = row
        print(now, name, row["status"], row.get("error", ""), "missing", row.get("missing", []))
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps({"attempted_at": now, "workers": workers}, indent=2) + "\n")
    temp.replace(target)


if __name__ == "__main__":
    main()
