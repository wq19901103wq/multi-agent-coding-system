import json
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import check_worker_models as check
from scripts.kimi_code_models import current_token


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    monkeypatch.setattr(check, "STATE", tmp_path)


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


@pytest.fixture
def openrouter(monkeypatch):
    module = SimpleNamespace(read_key=Mock(return_value="test-key"),
                             free_models=Mock(return_value=["example/model:free"]))
    monkeypatch.setitem(sys.modules, "mac_system.agents.openrouter", module)
    return module


def test_openrouter_requires_explicit_binding(settings, openrouter):
    assert check.snapshot(settings, {}, {}, {}, "first")["channels"] == {}
    settings.openrouter_key_file = None
    assert check.snapshot(settings, {}, {}, {}, "second")["channels"] == {}
    openrouter.read_key.assert_not_called()
    openrouter.free_models.assert_not_called()


def test_openrouter_without_key_skips_fetch(settings, openrouter, tmp_path):
    settings.openrouter_key_file = tmp_path / "unused"
    openrouter.read_key.return_value = None
    report = check.snapshot(settings, {}, {}, {}, "initial")
    assert report["channels"]["openrouter"]["status"] == "unverified"
    assert "models" not in report["channels"]["openrouter"]
    openrouter.read_key.assert_called_once_with(settings)
    openrouter.free_models.assert_not_called()


def test_openrouter_is_only_a_channel(settings, openrouter, monkeypatch, tmp_path):
    profiles = {"dsh": {"models": ["existing"]}}
    monkeypatch.setattr(check, "ds_catalog", lambda *args: ["existing"])
    legacy = {"workers": {"dsh": {"source": "provider", "models": ["old"]}}}
    baseline = check.snapshot(settings, profiles, profiles, legacy, "initial")
    settings.openrouter_key_file = tmp_path / "unused"
    report = check.snapshot(settings, profiles, profiles, legacy, "initial")
    row = report["channels"].pop("openrouter")
    assert report == baseline
    assert row["models"] == ["example/model:free"] and row["status"] == "ok"
    assert row["workers"] == row["choices"] == row["missing"] == []
    assert "test-key" not in json.dumps(row)
    openrouter.free_models.assert_called_once_with("test-key")


def test_openrouter_retains_catalog_on_failure_and_rebaselines_on_key_change(
    settings, openrouter, tmp_path,
):
    settings.openrouter_key_file = tmp_path / "unused"
    first = check.snapshot(settings, {}, {}, {}, "first")
    openrouter.free_models.return_value = ["example/added:free"]
    second = check.snapshot(settings, {}, {}, first, "second")
    cached = second["channels"]["openrouter"]
    assert cached["last_change"]["added"] == ["example/added:free"]

    openrouter.free_models.side_effect = TimeoutError("private error detail")
    failed = check.snapshot(settings, {}, {}, second, "offline")
    row = failed["channels"]["openrouter"]
    assert row["status"] == "unverified" and row["error"] == "TimeoutError"
    for field in ("models", "scope", "last_change", "checked_at"):
        assert row[field] == cached[field]

    openrouter.read_key.return_value = "replacement-key"
    openrouter.free_models.side_effect = None
    openrouter.free_models.return_value = ["example/new:free"]
    fresh = check.snapshot(settings, {}, {}, failed, "changed")
    row = fresh["channels"]["openrouter"]
    assert row["models"] == ["example/new:free"] and row["scope"] != cached["scope"]
    assert "last_change" not in row and fresh["workers"] == {}
    assert "replacement-key" not in json.dumps(fresh)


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


@pytest.mark.parametrize("shared", [True, False])
def test_replaced_account_starts_a_new_baseline_on_the_same_route(settings, monkeypatch, shared):
    if not shared:
        settings.anthropic_auth_token = "other"
    profiles = {"claude_code": {}, "dsh": {}}
    models = ["previous"]
    monkeypatch.setattr(check, "ds_catalog", lambda base, key: models.copy())
    first = check.snapshot(settings, profiles, {}, {}, "first")
    route = first["workers"]["dsh"]["channel"]
    models.append("added")
    second = check.snapshot(settings, profiles, {}, first, "same")
    assert second["channels"][route]["last_change"]["added"] == ["added"]
    settings.deepseek_api_key = "replacement"
    if shared:
        settings.anthropic_auth_token = settings.deepseek_api_key
    models.clear()
    failed = check.snapshot(settings, profiles, {}, second, "offline")
    assert failed["channels"][route]["status"] == "unverified"
    models.append("different")
    fresh = check.snapshot(settings, profiles, {}, failed, "changed")
    assert fresh["channels"][route]["models"] == ["different"]
    assert "last_change" not in fresh["channels"][route]
    assert "replacement" not in json.dumps(fresh)
    assert (check.STATE / ".scope-key").stat().st_mode & 0o077 == 0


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
            getApiKeyForProvider: () => process.env.PI_TEST_KEY,
        }) };
        global.fetch = async (url, options) => {
            if (url !== 'https://api.deepseek.com/models' || options.redirect !== 'error' ||
                process.env.NODE_TLS_REJECT_UNAUTHORIZED !== '1' ||
                options.headers.Authorization !== 'Bearer ' + process.env.PI_TEST_KEY) throw Error('wrong channel');
            return {ok: true, json: async () => ({data: [{id: 'channel-model'}]})};
        };
    """)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unrelated")
    monkeypatch.setenv("PI_TEST_KEY", "native")
    monkeypatch.setenv("MODEL_BASE", endpoint)
    monkeypatch.setenv("EXPLICIT", str(int(explicit)))
    monkeypatch.setenv("NODE_TLS_REJECT_UNAUTHORIZED", "0")
    if allowed:
        first = check.pi_deepseek_catalog(binary)
        assert first.models == ["channel-model"]
        monkeypatch.setenv("PI_TEST_KEY", "replacement")
        assert check.pi_deepseek_catalog(binary).scope != first.scope
    else:
        with pytest.raises(check.subprocess.CalledProcessError):
            check.pi_deepseek_catalog(binary)
