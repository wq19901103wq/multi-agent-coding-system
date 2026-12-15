"""Billing account admission across clients, roles, loops and processes."""
import asyncio
import json
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace

import pytest

from mac_system.agents.root_runtime import ProjectLeadRuntimeRegistry, ToolContext, TurnResult
from mac_system.config import Settings
from mac_system.core import cloud_limits as limits
from mac_system.core.root_agent import close_root_threads
from tests.test_owner_failover import owner_takeover
from tests.test_project_owner import _question, owner_context
from tests.test_root_agent import _dispatch_fixture, _job, _worker_call, root_context


@pytest.fixture
def admin(tmp_path):
    settings = Settings(_env_file=None, AGENT_CONFIG_PATH=tmp_path / "agents.json",
                        ANTHROPIC_BASE_URL="https://api.deepseek.com/anthropic",
                        DEEPSEEK_BASE_URL="https://api.deepseek.com")
    path = limits.config_path(settings)
    path.parent.mkdir()
    path.write_text(json.dumps({"admin_human_id": "admin", "limits": {"kimi": 1}}))
    return SimpleNamespace(settings=settings, get_human_id=lambda value: value)


def test_routes_follow_billing_channel_and_subscription(admin):
    settings = admin.settings
    assert limits.account(settings, "kimi_code") == "kimi"
    assert limits.account(settings, "codex") == "openai"
    for provider in ("dsh", "claude_code"):
        assert limits.account(settings, provider) == "deepseek"
        context = {f"lead_channel_{provider}": "volcengine", f"lead_size_{provider}": "pro"}
        assert limits.account(settings, provider, project_context=context) == "volcengine"
    assert limits.account(settings, "pi", profile={"provider": "deepseek"}) == "deepseek"
    path = limits.config_path(settings)
    data = json.loads(path.read_text())
    data["accounts"] = {"dsh:deepseek": "team", "pi": "team"}
    path.write_text(json.dumps(data))
    limits.limit_command(admin, "admin", "team 2")
    assert limits.account(settings, "dsh") == limits.account(settings, "pi") == "team"
    assert limits.account(settings, "claude_code") == "deepseek"
    assert limits.capacity(settings, "team")["limit"] == 2


@pytest.mark.asyncio
async def test_live_resize_fifo_cancel_timeout_and_self_wait(admin):
    settings = admin.settings
    entered = []

    async def run(index, ready, release):
        async def waiting():
            ready.set()

        async with limits.slot(settings, "kimi", on_wait=waiting):
            entered.append(index)
            await release.wait()

    async def enqueue(index):
        ready, release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(run(index, ready, release))
        await asyncio.wait_for(ready.wait(), 2)
        return task, release

    async with limits.slot(settings, "kimi"):
        async with limits.slot(settings, "openai"):
            assert limits.capacity(settings, "openai")["running"] == 1
        with pytest.raises(limits.CapacityBusy):
            async with limits.slot(settings, "kimi", ancestors=("kimi",)):
                pytest.fail("same-account child should not run")
        with pytest.raises(asyncio.TimeoutError):
            async with limits.slot(settings, "kimi", deadline=monotonic() + 0.03):
                pytest.fail("expired worker should not run")
        first, allow_first = await enqueue(1)
        second, allow_second = await enqueue(2)
        third, _ = await enqueue(3)
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third
        assert "使用 1 · 上限 1 · 排队 2" in limits.limit_command(admin, "admin", "")
        limits.limit_command(admin, "admin", "kimi 2")
        async def wait_for_first():
            while not entered:
                await asyncio.sleep(0.02)
        await asyncio.wait_for(wait_for_first(), 2)
        assert entered == [1]
        assert "使用 2 · 上限 1 · 排队 1" in limits.limit_command(admin, "admin", "kimi 1")
        allow_first.set()
        await asyncio.wait_for(first, 2)
        assert limits.capacity(settings, "kimi")["waiting"] == 1
        limits.limit_command(admin, "admin", "kimi off")
        allow_second.set()
        await asyncio.wait_for(second, 2)
        assert entered == [1, 2]
    assert limits.capacity(settings, "kimi") == {
        "account": "kimi", "running": 0, "waiting": 0, "busy": False, "limit": None,
    }


@pytest.mark.asyncio
async def test_process_sees_other_lease_and_abrupt_exit_releases_it(admin):
    settings = admin.settings
    async with limits.slot(settings, "kimi"):
        subprocess.run([sys.executable, "-c", """
import asyncio, os, sys
from mac_system.config import Settings
from mac_system.core.cloud_limits import capacity, slot
settings = Settings(_env_file=None, AGENT_CONFIG_PATH=sys.argv[1])
assert capacity(settings, 'kimi')['busy']
async def run():
    async with slot(settings, 'deepseek'):
        assert capacity(settings, 'deepseek')['running'] == 1
        os._exit(0)
asyncio.run(run())
""", str(settings.agent_config_path)], check=True, timeout=10)
        assert limits.capacity(settings, "deepseek")["running"] == 0
        assert limits.capacity(settings, "kimi")["running"] == 1


@pytest.mark.asyncio
async def test_worker_shares_lead_capacity_and_never_substitutes(admin, root_context):
    _, engine = root_context
    engine.settings = admin.settings
    calls = []

    async def run(name, **kwargs):
        calls.append(name)
        assert limits.capacity(admin.settings, "kimi")["running"] == 1
        return "done"

    _, roster, send = _dispatch_fixture(root_context, "codex", run)
    async with limits.slot(admin.settings, "kimi"):
        agents = roster({}, ToolContext("thread", "turn", "list", "list_agents"))["agents"]
        busy = [agent["id"] for agent in agents if agent["capacity"].get("busy")]
        assert busy == ["kimi_code"]
        task = asyncio.create_task(send("first", _job("pinned", "kimi_code")))
        await asyncio.wait_for(wait_queued(admin), 3)
        assert not calls
    result = await asyncio.wait_for(task, 3)
    assert result["success"] and calls == ["kimi_code"]


async def wait_queued(admin):
    while not limits.capacity(admin.settings, "kimi")["waiting"]:
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_nested_delegation_same_subscription_fails_fast(admin, root_context):
    _, engine = root_context
    engine.settings = admin.settings
    limits.limit_command(admin, "admin", "deepseek 1")

    async def run(name, mcp_endpoint, **kwargs):
        assert name == "dsh"
        reply = await _worker_call(mcp_endpoint, "delegate_tasks", tasks=[_job("inner", "claude_code")])
        assert "并发名额" in str(reply)
        return "reported"

    _, _, send = _dispatch_fixture(root_context, "codex", run)
    result = await asyncio.wait_for(send("one", _job("outer", "dsh")), 4)
    assert result["success"], result


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "restart", "raise"])
async def test_queued_lead_stop_restart_or_resize(admin, root_context, action):
    _, engine = root_context
    engine.settings = admin.settings
    calls = []

    class Lead:
        thread_id = active_turn_id = None

        def __init__(self, context):
            pass

        async def create_thread(self, **kwargs):
            self.thread_id = "native"
            return self.thread_id

        async def run_turn(self, text):
            calls.append(text)
            assert limits.capacity(admin.settings, "kimi")["running"] == 2
            return TurnResult("native", "turn", "completed", None, ())

        async def close(self):
            pass

    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry()
    engine.lead_runtime_registry.register("kimi_code", Lead, display_name="Kimi")
    engine.store.ensure("proj-root", provider="kimi_code")
    async with limits.slot(admin.settings, "kimi"):
        task = asyncio.create_task(engine.run("proj-root", "start"))
        await asyncio.wait_for(wait_queued(admin), 3)
        assert not calls
        if action == "raise":
            limits.limit_command(admin, "admin", "kimi 2")
        elif action == "stop":
            assert await engine.interrupt("proj-root")
        else:
            await asyncio.wait_for(close_root_threads(), 3)
        result = await asyncio.wait_for(task, 3)
        assert result.status == ("completed" if action == "raise" else "interrupted")
        assert calls == (["start"] if action == "raise" else [])
        assert engine.store.ensure("proj-root").restart_recovery_pending == (action == "restart")
        assert limits.capacity(admin.settings, "kimi")["waiting"] == 0


@pytest.mark.asyncio
async def test_owner_cannot_block_on_same_account_or_fail_over(admin, owner_takeover):
    owner, project, calls, _ = owner_takeover
    owner.settings.agent_config_path = admin.settings.agent_config_path
    project.context = {"execution_provider": "kimi_code"}
    async with limits.slot(admin.settings, "kimi"):
        with pytest.raises(limits.CapacityBusy):
            await asyncio.wait_for(owner.decide(project, [_question()]), 2)
        assert not calls
