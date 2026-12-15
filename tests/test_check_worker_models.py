import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import check_worker_models as check
from scripts.kimi_code_models import current_token


@pytest.mark.asyncio
async def test_kimi_renews_only_expiring_credentials():
    expired = SimpleNamespace(expires_at=0, refresh_token="old")
    fresh = SimpleNamespace(expires_at=10**11, access_token="new", refresh_token="new")
    auth = Mock(load_tokens=Mock(side_effect=[expired, expired, fresh]),
                refresh_token=AsyncMock(return_value=fresh))
    assert await current_token(auth, "ref") is fresh
    assert await current_token(auth, "ref") is fresh
    auth.refresh_token.assert_awaited_once_with("old")
    auth.save_tokens.assert_called_once_with("ref", fresh)


@pytest.mark.asyncio
async def test_kimi_failed_or_racing_refresh_does_not_overwrite_login():
    expired = SimpleNamespace(expires_at=0, refresh_token="old")
    other = SimpleNamespace(expires_at=10**11)
    auth = Mock(load_tokens=Mock(side_effect=[expired, expired, other, expired, None]),
                refresh_token=AsyncMock(side_effect=[TimeoutError(), other, other]))
    with pytest.raises(TimeoutError):
        await current_token(auth, "ref")
    assert await current_token(auth, "ref") is other
    with pytest.raises(ValueError, match="Login ended"):
        await current_token(auth, "ref")
    auth.save_tokens.assert_not_called()


@pytest.mark.parametrize("output", ["stdout", "stderr"])
def test_pi_table_on_either_output_stream(monkeypatch, output):
    result = SimpleNamespace(stdout="", stderr="unrelated warning\n")
    setattr(result, output, "provider model context\ndeepseek test-flash 1M\nother test-pro 1M")
    monkeypatch.setattr(check.subprocess, "run", lambda *args, **kwargs: result)
    assert check.pi_catalog("pi", "deepseek") == ["test-flash"]


def test_catalog_failure_cannot_remove_models_or_expose_error_details():
    first = check.compare({}, ["a"], lambda: ["a", "b"], "initial")
    assert first["missing"] == [] and "last_change" not in first

    def failed():
        raise RuntimeError("sensitive provider error")

    for fetch in (failed, lambda: []):
        row = check.compare(first, ["b"], fetch, "unavailable")
        assert row["status"] == "unverified" and row["checked_at"] == "initial"
        assert "sensitive" not in str(row) and "missing" not in row
    row = check.compare(row, ["a"], lambda: ["b", "c"], "recovered")
    assert row["status"] == "ok" and row["missing"] == ["a"]
    assert row["last_change"] == {"at": "recovered", "added": ["c"], "removed": ["a"]}
    same = check.compare(row, ["c"], lambda: ["c", "b", "c"], "current")
    assert same["last_change"] == row["last_change"] and not same["missing"]


def test_catalog_uses_only_the_matching_ark_endpoint(monkeypatch):
    def get(url, **kwargs):
        assert url == check.ARK + "/v1/models" and not kwargs["follow_redirects"]
        rows = [{"id": "deepseek-example", "status": "Published", "api_supported": {"messages": True}},
                {"id": "deepseek-no-messages", "status": "Published"},
                {"id": "deepseek-retired", "status": "Retired", "api_supported": {"messages": True}}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": rows})

    monkeypatch.setattr(check.httpx, "get", get)
    with pytest.raises(ValueError):
        check.ds_catalog(check.ARK + "-other", "fixture")
    assert check.ds_catalog(check.ARK, "fixture") == ["deepseek-example"]


@pytest.fixture
def settings():
    return SimpleNamespace(anthropic_base_url=check.ARK + "/", deepseek_base_url=check.ARK,
                           anthropic_auth_token="fixture", anthropic_api_key=None,
                           deepseek_api_key="fixture", pi_bin="pi", kimi_bin="kimi")


def test_same_channel_shared_only_on_same_account(settings, monkeypatch):
    calls = []

    def read(base, key):
        calls.append(base)
        return ["model"]

    monkeypatch.setattr(check, "ds_catalog", read)
    profiles = {"claude_code": {"models": ["model"]}, "dsh": {"models": ["other"]}}
    first = check.snapshot(settings, profiles, profiles, {}, "initial")
    assert calls == [check.ARK]
    assert first["channels"]["volcengine"]["workers"] == ["claude_code", "dsh"]
    assert not first["workers"]["claude_code"]["missing"]
    assert first["workers"]["dsh"]["missing"] == ["other"]
    settings.deepseek_api_key = "separate"
    second = check.snapshot(settings, profiles, profiles, first, "next")
    assert len(calls) == 3 and len(second["channels"]) == 2
    assert "fixture" not in json.dumps(second) and "separate" not in json.dumps(second)


def test_pi_cloud_and_local_histories_are_independent(settings, monkeypatch):
    profiles = {"pi": {"provider": "deepseek", "models": ["local-id"]}}
    old = {"workers": {"pi": {"source": "local CLI", "models": ["local-id"]}}}
    monkeypatch.setattr(check, "pi_catalog", lambda *args: ["local-id"])
    monkeypatch.setattr(check, "pi_deepseek_catalog", lambda binary: ["cloud-id"])
    first = check.snapshot(settings, profiles, {}, old, "initial")
    pi = first["workers"]["pi"]
    assert not pi["delegation"] and "last_change" not in first["channels"]["deepseek"]
    assert pi["cloud_only"] == ["cloud-id"] and pi["local_only"] == ["local-id"]
    assert not pi["local"]["missing"]

    monkeypatch.setattr(check, "pi_deepseek_catalog", lambda binary: [])
    second = check.snapshot(settings, profiles, {}, first, "failure")
    pi = second["workers"]["pi"]
    assert pi["status"] == "unverified" and pi["checked_at"] == "initial"
    assert pi["local"]["status"] == "ok" and "local_only" not in pi
    monkeypatch.setattr(check, "pi_catalog", lambda *args: [])
    monkeypatch.setattr(check, "pi_deepseek_catalog", lambda binary: ["cloud-id", "new"])
    third = check.snapshot(settings, profiles, {}, second, "recovered")
    assert third["channels"]["deepseek"]["last_change"]["added"] == ["new"]
    assert "cloud_only" not in third["workers"]["pi"]


@pytest.mark.skipif(not shutil.which("node"), reason="Pi requires Node")
@pytest.mark.parametrize("endpoint, explicit, allowed", [
    (check.DEEPSEEK, True, True), ("https://api.deepseek.com.example", True, False),
    (check.DEEPSEEK, False, False),
])
def test_pi_sdk_uses_only_its_verified_route(tmp_path, monkeypatch, endpoint, explicit, allowed):
    binary = tmp_path / "pi"
    binary.touch(mode=0o700)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    (tmp_path / "index.js").write_text("""
        export const AuthStorage = { create: () => ({
            get: () => process.env.EXPLICIT === '1' ? {type: 'api_key', key: 'native'} : undefined,
        }) };
        export const ModelRegistry = { create: () => ({
            getError: () => null,
            getAll: () => [{provider: 'deepseek', baseUrl: process.env.MODEL_BASE}],
            getApiKeyForProvider: () => 'native',
        }) };
        global.fetch = async (url, options) => {
            if (url !== 'https://api.deepseek.com/models' || options.redirect !== 'error' ||
                process.env.NODE_TLS_REJECT_UNAUTHORIZED !== '1' ||
                options.headers.Authorization !== 'Bearer native') throw Error('wrong channel');
            return {ok: true, json: async () => ({data: [{id: 'channel-model'}]})};
        };
    """)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unrelated")
    monkeypatch.setenv("MODEL_BASE", endpoint)
    monkeypatch.setenv("EXPLICIT", str(int(explicit)))
    monkeypatch.setenv("NODE_TLS_REJECT_UNAUTHORIZED", "0")
    if allowed:
        assert check.pi_deepseek_catalog(binary) == ["channel-model"]
    else:
        with pytest.raises(check.subprocess.CalledProcessError):
            check.pi_deepseek_catalog(binary)
