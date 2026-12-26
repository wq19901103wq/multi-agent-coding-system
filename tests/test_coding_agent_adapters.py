"""One client declaration drives session selection and scoped task execution."""
import pytest

from mac_system.agents import adapters
from mac_system.agents.root_runtime import LeadCapabilities, ProjectLeadRuntimeContext
from mac_system.agents.runtime import FakeRuntime, build_agent_runtime
from mac_system.config import Settings
from mac_system.feishu.handlers import handle_text_message
from tests.test_feishu import ctx, message


@pytest.mark.asyncio
async def test_one_registration_drives_both_capabilities(monkeypatch, tmp_path):
    class Example(FakeRuntime):
        delegation_access = frozenset({"read_only"})
        delegation_tools = ("read_files",)
        supports_worker_resume = True

    def new_session(settings, config, context):
        return settings, config, context

    monkeypatch.setattr(adapters, "ADAPTERS", {
        "example": adapters.CodingAgent(
            name="Example", session=new_session, task=lambda settings, config: Example({}),
        )
    })
    settings = Settings(_env_file=None)
    config = {}
    registry = adapters.build_lead_registry(lambda: settings, lambda: config)
    router = build_agent_runtime(settings, config)
    assert registry.available_providers() == ("example",)
    assert registry.display_name("example") == adapters.worker_display("example") == "Example"
    assert not registry.supports_mcp("example")
    assert registry.capabilities("example") == LeadCapabilities()
    assert router.delegation_catalog() == {"example": {"read_only"}}
    assert router.delegation_tools_for("example") == ("read_files",)
    assert router.can_resume_worker("example")
    result = await router.execute(
        "external", "hello", "", tmp_path, tmp_path, [], None, [], [], 10,
        preferred_provider="example",
    )
    assert result.success and result.cost_info["runtime_attempts"][0]["provider"] == "example"

    # Loading a fresh config must not detach or disable the project interface.
    settings = Settings(_env_file=None, PROJECTS_DIR=tmp_path)
    config = {"runtimes": {"example": {"enabled": False}}}
    assert not build_agent_runtime(settings, config).available_providers()
    context = ProjectLeadRuntimeContext(tmp_path, ())
    assert registry.create("example", context) == (settings, config, context)


@pytest.mark.asyncio
async def test_commands_and_status_only_offer_session_capable_clients(ctx, monkeypatch):
    monkeypatch.setitem(adapters.ADAPTERS, "demo_cli", adapters.CodingAgent(
        name="Demo", alias="demo", session=lambda *args: None,
    ))
    monkeypatch.setitem(adapters.ADAPTERS, "batch", adapters.CodingAgent(
        name="Batch", task=lambda *args: FakeRuntime({}),
    ))
    project = await ctx.service.create_project(
        "site", "feature", "initial", creator_open_id="ou-user", feishu_chat_id="oc-chat"
    )
    ctx.service.set_chat_user_context("oc-chat", "ou-user", project.id)
    await handle_text_message(ctx, message("/agent"))
    card = str(ctx.bridge.cards[-1][2])
    assert "/agent demo" in card
    assert "Demo：未确认" in card
    assert "/agent batch" not in card and "Batch" not in card
    for command in ("batch", "demo", "demo_cli"):
        await handle_text_message(ctx, message("/agent " + command))
    assert ctx.orchestrator.providers_set == [(project.id, "demo_cli")] * 2
    assert ctx.orchestrator.scheduled == []
