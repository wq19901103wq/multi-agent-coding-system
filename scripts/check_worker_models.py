"""Compare MAC worker choices with native catalogs, without starting a model turn."""
import asyncio
from functools import partial
import hmac
import json
import os
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import sys
from typing import NamedTuple

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mac_system.agents.billing import billing_cloud
from mac_system.agents.codex_adapter import codex_models
from mac_system.agents.runtime import build_agent_runtime
from mac_system.config import get_agent_config, get_settings

STATE = ROOT / ".mac" / "worker-models"
ARK = "https://ark.cn-beijing.volces.com/api/coding"
DEEPSEEK = "https://api.deepseek.com"


class AccountCatalog(NamedTuple):
    models: list[str]
    scope: str


def scope_key():
    """Host-local HMAC key, kept out of catalog reports and CLI arguments."""
    path = STATE / ".scope-key"
    if not path.exists():
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(os.urandom(32))
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError("Invalid scope key")
    return key


def account_scope(endpoint, key):
    return hmac.digest(scope_key(), f"{endpoint}\0{key}".encode(), "sha256").hex()[:32]


def scoped_ds_catalog(base, key):
    scope = account_scope(base, key)
    return AccountCatalog(ds_catalog(base, key), scope)


def openrouter_catalog(settings):
    from mac_system.agents.openrouter import free_models, read_key

    key = read_key(settings)
    if not key:
        raise ValueError("OpenRouter key unavailable")
    scope = account_scope("https://openrouter.ai/api/v1", key)
    return AccountCatalog(free_models(key), scope)


def ds_catalog(base, key):
    # Never forward a key to a URL supplied by the model choices or a redirect.
    if not key:
        raise ValueError("Unsupported endpoint")
    if base == ARK:
        url = ARK + "/v1/models"
    elif base in {DEEPSEEK, DEEPSEEK + "/anthropic"}:
        url = DEEPSEEK + "/models"
    else:
        raise ValueError("Unsupported endpoint")
    response = httpx.get(url, headers={"Authorization": f"Bearer {key}"},
                         follow_redirects=False, timeout=12)
    response.raise_for_status()
    if base != ARK:
        return [m["id"] for m in response.json()["data"]]
    return [m["id"] for m in response.json()["data"] if m["id"].startswith("deepseek-")
            and m.get("status") == "Published" and m.get("api_supported", {}).get("messages")]


def kimi_catalog(binary):
    python = Path(shutil.which(str(binary))).resolve().with_name("python")
    result = subprocess.run([python, "-I", Path(__file__).with_name("kimi_code_models.py")],
                            capture_output=True, text=True, check=True, timeout=30)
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


def pi_deepseek_catalog(binary):
    env = {**os.environ, "NODE_TLS_REJECT_UNAUTHORIZED": "1"}
    env.pop("NODE_OPTIONS", None)
    result = subprocess.run(
        ["node", Path(__file__).with_name("pi_deepseek_models.mjs"), shutil.which(str(binary))],
        cwd=Path.home(), env=env, input=scope_key(), check=True, capture_output=True, timeout=30,
    )
    payload = json.loads(result.stdout)
    return AccountCatalog(payload["models"], payload["scope"])


def channel_readers(settings, profiles):
    """Only share a lookup when the endpoint and the actual account agree."""
    channels = {}
    workers = {}
    routes = {
        "claude_code": ((settings.anthropic_base_url or "").rstrip("/"),
                        settings.anthropic_auth_token or settings.anthropic_api_key),
        "dsh": ((settings.deepseek_base_url or "").rstrip("/"), settings.deepseek_api_key),
    }
    for name, profile in profiles.items():
        cloud = billing_cloud(settings, name, profile=profile)
        if name == "codex":
            fetch = lambda: [row["model"] for row in asyncio.run(codex_models(settings, ROOT))]
        elif name == "kimi_code":
            fetch = partial(kimi_catalog, settings.kimi_bin)
        elif name == "pi" and cloud == "deepseek":
            fetch = partial(pi_deepseek_catalog, settings.pi_bin)
        elif name in routes and cloud in {"volcengine", "deepseek"}:
            fetch = partial(scoped_ds_catalog, *routes[name])
            # Pi's credential stays inside Pi and cannot be compared to these keys.
            if routes["claude_code"] != routes["dsh"]:
                cloud = f"{cloud}:{name}"
            elif cloud == "deepseek":
                cloud = "deepseek:api"
        else:
            # Never probe a custom endpoint or borrow another worker's credentials.
            cloud = f"unverified:{name}"
            fetch = lambda: []
        workers[name] = cloud
        channels.setdefault(cloud, fetch)
    if getattr(settings, "openrouter_key_file", None):
        channels["openrouter"] = partial(openrouter_catalog, settings)
    return channels, workers


def compare(previous, choices, fetch, now):
    """An unavailable catalog is not evidence that a model disappeared."""
    report = {"choices": choices}
    try:
        raw = fetch()
        scope = None
        if isinstance(raw, AccountCatalog):
            raw, scope = raw
            if not isinstance(scope, str) or len(scope) != 32:
                raise ValueError("Invalid catalog scope")
        if not isinstance(raw, list):
            raise ValueError("Invalid catalog")
        models = sorted(set(raw))
        if not models or not all(isinstance(model, str) and model for model in models):
            raise ValueError("Empty or invalid catalog")
    except Exception as exc:
        error = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            error = f"HTTP {exc.response.status_code}"
        retained = {k: previous[k] for k in ("scope", "models", "checked_at", "last_change") if k in previous}
        return {**retained, **report, "status": "unverified", "error": error}
    # A new credential (or a pre-scope report) needs a fresh successful baseline.
    if previous.get("scope") != scope:
        previous = {}
    if scope:
        report["scope"] = scope
    report.update(status="ok", models=models, checked_at=now,
                  missing=sorted(set(choices) - set(models)))
    old = previous.get("models")
    if old and models != old:
        report["last_change"] = {"at": now, "added": sorted(set(models) - set(old)),
                                 "removed": sorted(set(old) - set(models))}
    elif "last_change" in previous:
        report["last_change"] = previous["last_change"]
    return report


def snapshot(settings, profiles, delegation, previous, now):
    readers, bindings = channel_readers(settings, profiles)
    channels = {}
    for channel, fetch in readers.items():
        members = sorted(name for name, route in bindings.items() if route == channel)
        choices = sorted({m for name in members for m in profiles[name].get("models", [])})
        old = previous.get("channels", {}).get(channel, {})
        if members and "channels" not in previous:
            # Migrate only sources that the old monitor queried online.
            prior = previous.get("workers", {}).get(members[0], {})
            if prior.get("source") == "provider" and channel in {"openai", "kimi", "volcengine"}:
                old = prior
        channels[channel] = dict(compare(old, choices, fetch, now), workers=members)

    workers = {}
    for name, channel in bindings.items():
        choices = profiles[name].get("models", [])
        row = {**channels[channel], "choices": choices, "channel": channel,
               "delegation": name in delegation, "source": "provider"}
        del row["workers"]
        row.pop("scope", None)
        if row["status"] == "ok":
            row["missing"] = sorted(set(choices) - set(row["models"]))
        if name == "pi":
            prior = previous.get("workers", {}).get(name, {})
            # Pre-channel reports contained only the offline Pi table.
            local = prior if prior.get("source") == "local CLI" else prior.get("local", {})
            read = partial(pi_catalog, settings.pi_bin, profiles[name].get("provider"))
            row["local"] = compare(local, choices, read, now)
            if row["status"] == row["local"]["status"] == "ok":
                remote_ids, local_ids = set(row["models"]), set(row["local"]["models"])
                row["cloud_only"] = sorted(remote_ids - local_ids)
                row["local_only"] = sorted(local_ids - remote_ids)
        workers[name] = row
    return {"attempted_at": now, "channels": channels, "workers": workers}


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    target = STATE / "latest.json"
    old = json.loads(target.read_text()) if target.exists() else {}
    settings = get_settings()
    runtime = build_agent_runtime(settings, get_agent_config())
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    report = snapshot(settings, runtime.provider_profiles(), runtime.delegation_catalog(), old, now)
    for channel, row in report["channels"].items():
        print(now, channel, row["workers"], row["status"], row.get("error", ""),
              "unmatched IDs", row.get("missing", []))
    if "pi" in report["workers"]:
        pi = report["workers"]["pi"]
        print(now, "pi local", pi["local"]["status"], "cloud only", pi.get("cloud_only"))
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(report, indent=2) + "\n")
    temp.replace(target)


if __name__ == "__main__":
    main()
