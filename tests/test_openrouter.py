from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mac_system.agents import openrouter
from mac_system.agents.billing import billing_cloud
from mac_system.agents.claude_worker import ClaudeCodeRuntime
from mac_system.agents.lead_adapters import (
    alternate_model, backend_channel, changed_model_context, lead_backend_model, lead_models, selected_model,
    worker_model, worker_profile,
)
from mac_system.agents.root_runtime import ProjectLeadRuntimeContext, ProjectLeadRuntimeError
from mac_system.core.provider_status import record_backend_status, status_lines
from mac_system.models import Project
from tests.test_ds_models import settings
from tests.test_lead_failover import takeover
from tests.test_root_agent import root_context


@pytest.fixture
def configured(tmp_path):
    path = tmp_path / "example.key"
    path.write_text("sk-or-test-only\n")
    return settings(OPENROUTER_KEY_FILE=path)


def test_account_catalog_only_exact_free_routes(monkeypatch):
    url = "https://openrouter.ai/api/v1/models/user"
    free = {"prompt": "0", "completion": "0.0"}
    get = Mock(return_value=httpx.Response(200, request=httpx.Request("GET", url), json={"data": [
        {"id": "regular", "pricing": free},
        {"id": "openrouter/free", "pricing": free},
        {"id": "other/test:free", "pricing": free},
        {"id": "other/paid:free", "pricing": dict(free, request="0.1")},
        {"id": "unknown:free", "pricing": {}},
    ]}))
    monkeypatch.setattr(openrouter.httpx, "get", get)
    assert openrouter.free_models("example") == ["openrouter/free", "other/test:free"]
    get.assert_called_once_with(url, headers={"Authorization": "Bearer example"},
                                timeout=12, follow_redirects=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,model", openrouter.MODELS.items())
async def test_lead_openrouter_model_is_explicit_and_keeps_isolated_credentials(root_context, configured, alias, model):
    session, engine = root_context
    engine.settings = configured
    provider = "claude_code"
    choice = f"openrouter-{alias}"
    assert choice in {row["model"] for row in await lead_models(configured, provider, Path("."))}
    assert choice not in {row["model"] for row in await lead_models(configured, "dsh", Path("."))}
    with pytest.raises(RuntimeError):
        changed_model_context(configured, "dsh", {}, choice)
    _, context = changed_model_context(configured, provider, {}, choice)
    assert selected_model(provider, context) == choice
    assert "sk-or-" not in str(context)
    assert backend_channel(configured, provider, context) == "openrouter"
    assert lead_backend_model(configured, provider, context) == model
    assert billing_cloud(configured, provider, project_context=context) == "openrouter"
    assert billing_cloud(configured, provider) != "openrouter"
    assert alternate_model(configured, provider, context, lambda *a: False) is None
    runtime = engine.lead_runtime_registry.create(provider, ProjectLeadRuntimeContext(
        cwd=Path("."), tools=(), lead_model=choice))
    assert runtime.active_model == model and runtime.setting_sources == []
    assert runtime.env["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api"
    assert runtime.env["ANTHROPIC_AUTH_TOKEN"] == "sk-or-test-only"
    assert runtime.env["ANTHROPIC_API_KEY"] == ""
    assert all(value == model for key, value in runtime.env.items() if key.endswith("_MODEL"))
    record_backend_status(session, provider, "openrouter", "quota_exhausted", model=model)
    assert any("OpenRouter" in row and model in row for row in status_lines(session, configured))
    previous, reset = changed_model_context(configured, provider, context, None)
    assert previous == choice and not reset


@pytest.mark.asyncio
async def test_paid_deepseek_is_explicit_and_never_default_worker_route(configured):
    catalog = {row["model"]: row for row in await lead_models(configured, "claude_code", Path("."))}
    for alias, model in openrouter.PAID_MODELS.items():
        choice = f"openrouter-{alias}"
        assert "按量计费" in catalog[choice]["description"]
        assert "免费入口" not in catalog[choice]["description"]
        assert "免费入口" in catalog["openrouter-glm-5.3"]["description"]
        assert "按量计费" not in catalog["openrouter-glm-5.3"]["description"]
        assert not openrouter.is_free_worker("claude_code", model)
        assert openrouter.is_openrouter_model("claude_code", model)
    assert openrouter.is_free_worker("claude_code", openrouter.MODELS["glm-5.3"])

    paid = openrouter.PAID_MODELS["deepseek-v4.1-flash"]
    worker = SimpleNamespace(model="deepseek-v4-flash", openrouter_key_file=configured.openrouter_key_file)
    profile = worker_profile(configured, "claude_code", worker, {
        "prefer_openrouter_free": True,
        "alternate_models": [paid],
    }, {})
    assert profile["model"] == openrouter.MODELS["glm-5.3"]
    assert profile["models"] == [*openrouter.FREE_MODELS.values(), worker.model]
    profile = worker_profile(configured, "claude_code", worker, {"alternate_model": paid}, {})
    assert profile["models"] == [worker.model] and profile["model"] == worker.model


@pytest.mark.parametrize("paid", [*openrouter.PAID_MODELS.values(), "openrouter-deepseek-v4.1-flash"])
def test_paid_openrouter_worker_rejected_even_with_config_or_env_override(configured, tmp_path, paid):
    configured.claude_model = paid
    runtime = ClaudeCodeRuntime(
        claude_bin=tmp_path / "claude", claude_model=paid,
        openrouter_key_file=configured.openrouter_key_file,
        anthropic_base_url="https://api.deepseek.com/anthropic",
        anthropic_auth_token="official-token",
    )
    profile = worker_profile(configured, "claude_code", runtime, {}, {})
    assert profile["model"] is None and profile["models"] == []
    assert worker_model("claude_code", profile, configured) is None
    with pytest.raises(RuntimeError, match="仅限主助手"):
        runtime._env()
    runtime.model = "deepseek-v4-flash"
    with pytest.raises(RuntimeError, match="仅限主助手"):
        runtime._env({"ANTHROPIC_MODEL": paid})


@pytest.mark.asyncio
async def test_bad_key_or_unknown_model_never_borrows_other_credentials(configured):
    configured.openrouter_key_file.write_text("wrong key")
    assert not any("openrouter" in row["model"] for row in await lead_models(configured, "claude_code", Path(".")))
    for choice in ("openrouter-free", "openrouter-paid"):
        with pytest.raises(RuntimeError) as exc:
            changed_model_context(configured, "claude_code", {}, choice)
        assert "wrong key" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["quota exceeded", "image input not supported"])
@pytest.mark.parametrize("alias", ["free", "deepseek-v4.1-flash"])
async def test_openrouter_route_failure_never_auto_switches(takeover, configured, reason, alias):
    session, engine, calls, control = takeover
    configured.project_lead_failover_provider = "kimi_code"
    engine.settings = configured
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "claude_code",
                       "lead_channel_claude_code": "openrouter", "lead_size_claude_code": alias}
    session.commit()
    engine.store.ensure(project.id, provider="claude_code")
    engine.lead_runtime_registry.register("claude_code", lambda ctx: engine.lead_runtime_registry.create("kimi_code", ctx))
    control["kimi_code"] = ProjectLeadRuntimeError(reason)
    with pytest.raises(ProjectLeadRuntimeError, match=reason):
        await engine.run(project.id, "继续")
    assert sum(c[1] == "run" for c in calls) == 1
    assert engine.store.ensure(project.id).provider == "claude_code"
    assert selected_model("claude_code", project.context) == f"openrouter-{alias}"
