import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlmodel import select

from mac_system.agents.codex_runtime import AppServerProtocolError
from mac_system.agents import owner_adapters
from mac_system.agents.root_runtime import AgentEvent, TurnResult
from mac_system.config import Settings
from mac_system.core.project_owner import (
    ProjectOwner, ProjectOwnerRuntimeContext, ProjectOwnerRuntimeRegistry, default_project_owner_runtime_registry,
)
from mac_system.core.provider_status import record_backend_status, unusable_backend
from mac_system.core.root_agent import RootAgentEngine
from mac_system.models import BackendStatus, EventLog, NotificationOutbox
from tests.test_project_owner import owner_context, _question


@pytest.fixture
def owner_takeover(owner_context):
    service, project, _ = owner_context
    project.feishu_chat_id = 'oc-owner-test'
    service.session.add(project)
    service.session.commit()
    calls = []
    control = {'error': AppServerProtocolError('connection failed'), 'stage': 'run',
               'close_error': False, 'backup_error': False, 'invalid': False}
    decision = dict(outcome='defer', decision='', rationale='缺少用户依据',
                    importance='unknown', wrong_choice_cost='unknown',
                    impact='保留原问题', reversible=False, confidence='low', answers=[])

    class Runtime:
        def __init__(self, provider, context):
            self.provider = provider
            self.active_model = context.model or provider
            self.thread_id = provider + '-owner'
            calls.append((provider, 'build'))

        async def create_thread(self):
            calls.append((self.provider, 'create'))
            if self.provider == 'codex' and control['stage'] == 'create':
                raise control['error']

        async def run_turn(self, text, *, output_schema=None):
            calls.append((self.provider, 'run'))
            if self.provider == 'codex' and control['stage'] == 'hang':
                await asyncio.Event().wait()
            if self.provider == 'codex' and control['stage'] == 'run':
                if isinstance(control['error'], Exception):
                    raise control['error']
                return TurnResult(self.thread_id, 'turn', 'failed', None, (
                    AgentEvent('turn/completed', self.thread_id, 'turn', {'turn': {
                        'error': {'codexErrorInfo': control['error'], 'message': 'network unavailable'},
                    }}),
                ))
            if control['backup_error']:
                raise AppServerProtocolError('backup unavailable')
            value = {**decision, 'unexpected': True} if control['invalid'] else decision
            return TurnResult(self.thread_id, 'turn', 'completed', json.dumps(value), ())

        async def close(self):
            calls.append((self.provider, 'close'))
            if control['close_error']:
                raise RuntimeError('writers still alive')

    registry = ProjectOwnerRuntimeRegistry({p: (lambda ctx, p=p: Runtime(p, ctx))
                                          for p in ('codex', 'kimi_code')})
    settings = Settings(PROJECT_LEAD_FAILOVER_PROVIDER='kimi_code', PROJECT_OWNER_PROVIDER='codex')
    return ProjectOwner(service, settings, runtime_registry=registry), project, calls, control


@pytest.fixture
def owner_multi_provider(owner_context):
    service, project, _ = owner_context
    project.feishu_chat_id = 'oc-owner-test'
    service.session.add(project)
    service.session.commit()
    calls = []
    failing = {'codex', 'claude_code'}
    decision = dict(outcome='defer', decision='', rationale='缺少用户依据',
                    importance='unknown', wrong_choice_cost='unknown',
                    impact='保留原问题', reversible=False, confidence='low', answers=[])

    class Runtime:
        def __init__(self, provider, context):
            self.provider = self.active_model = provider
            self.thread_id = provider + '-owner'
            calls.append((provider, 'build'))

        async def create_thread(self):
            calls.append((self.provider, 'create'))

        async def run_turn(self, text, *, output_schema=None):
            calls.append((self.provider, 'run'))
            if self.provider in failing:
                raise AppServerProtocolError(f'{self.provider} unavailable')
            return TurnResult(self.thread_id, 'turn', 'completed',
                              json.dumps(decision), ())

        async def close(self):
            calls.append((self.provider, 'close'))

    registry = ProjectOwnerRuntimeRegistry({
        provider: (lambda ctx, provider=provider: Runtime(provider, ctx))
        for provider in ('codex', 'kimi_code', 'claude_code')
    })
    settings = Settings(PROJECT_LEAD_FAILOVER_PROVIDER='kimi_code',
                        PROJECT_OWNER_PROVIDER='codex')
    return ProjectOwner(service, settings, runtime_registry=registry), project, calls, failing


@pytest.mark.asyncio
async def test_project_provider_pin_fails_over_after_outage(owner_takeover):
    owner, project, calls, _ = owner_takeover
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    result = await owner.decide(project, [_question()])
    assert result.outcome == 'defer'
    assert ('codex', 'build') in calls
    assert calls.count(('kimi_code', 'run')) == 1
    notices = owner.service.session.exec(select(NotificationOutbox)).all()
    assert len(notices) == 1 and notices[0].status == 'pending'


@pytest.mark.asyncio
async def test_project_provider_pin_overrides_owner_default(owner_takeover):
    owner, project, calls, control = owner_takeover
    owner.settings.project_owner_provider = 'kimi_code'
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    control['stage'] = 'none'
    result = await owner.decide(project, [_question()])
    assert result.outcome == 'defer'
    assert ('codex', 'build') in calls
    assert not any(provider == 'kimi_code' for provider, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage,error', [
    ('create', OSError('cannot connect')), ('run', asyncio.TimeoutError()),
    ('run', AppServerProtocolError('stdout closed')),
    ('run', {'httpConnectionFailed': {'httpStatusCode': None}}),
    ('run', {'responseTooManyFailedAttempts': {'httpStatusCode': None}}),
])
async def test_owner_outage_switches_once_after_close_with_durable_notice(owner_takeover, stage, error):
    owner, project, calls, control = owner_takeover
    control.update(stage=stage, error=error)
    result = await owner.decide(project, [_question()])
    assert result.outcome == 'defer' and result.answers == {}
    assert calls.index(('codex', 'close')) < calls.index(('kimi_code', 'build'))
    assert calls.count(('kimi_code', 'run')) == 1
    notices = owner.service.session.exec(select(NotificationOutbox)).all()
    assert len(notices) == 1 and notices[0].status == 'pending'
    events = owner.service.session.exec(select(EventLog).where(
        EventLog.message == 'Project Owner provider handoff')).all()
    assert len(events) == 1 and events[0].meta['to_provider'] == 'kimi_code'
    assert 'human_mainline' in events[0].meta['context']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['disabled', 'close_failure', 'backup_failure', 'cancelled'])
async def test_owner_failover_never_loops_or_ignores_cancellation(owner_takeover, mode):
    owner, project, calls, control = owner_takeover
    if mode == 'disabled':
        owner.settings.project_lead_failover_provider = ''
    elif mode == 'close_failure':
        control['close_error'] = True
    elif mode == 'backup_failure':
        control['backup_error'] = True
    else:
        control.update(stage='create', error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError if mode == 'cancelled' else RuntimeError):
        await owner.decide(project, [_question()])
    assert calls.count(('kimi_code', 'build')) == (1 if mode == 'backup_failure' else 0)


@pytest.mark.asyncio
async def test_owner_hung_primary_leaves_backup_time_in_the_same_budget(owner_takeover, monkeypatch):
    from mac_system.core import project_owner
    owner, project, calls, control = owner_takeover
    control["stage"] = "hang"
    owner.settings.agent_timeout_seconds = 600
    elapsed = 0
    timeouts = []
    wait_for = asyncio.wait_for

    async def scaled(coro, *, timeout):
        nonlocal elapsed
        timeouts.append(timeout)
        try:
            return await wait_for(coro, 0.02)
        except asyncio.TimeoutError:
            elapsed += timeout
            raise

    monkeypatch.setattr(project_owner, "monotonic", lambda: elapsed)
    monkeypatch.setattr(project_owner.asyncio, "wait_for", scaled)
    result = await owner.decide(project, [_question()])
    assert result.outcome == "defer"
    assert timeouts == [300, 300]
    assert calls.index(("codex", "close")) < calls.index(("kimi_code", "build"))
    assert calls.count(("kimi_code", "run")) == 1


@pytest.mark.asyncio
async def test_owner_keeps_sol_after_project_astra_restores_shared_quota(owner_context, monkeypatch):
    service, project, _ = owner_context
    settings = Settings(PROJECT_LEAD_FAILOVER_PROVIDER="", PROJECT_OWNER_PROVIDER="codex")
    sol, astra = "gpt-6.2-sol", "gpt-6.3-astra"
    project.context = {"execution_provider": "codex"}
    record_backend_status(service.session, "codex", None, "quota_exhausted", "usage limit", model=sol)
    lead = RootAgentEngine(service.session, Mock(), settings)
    await lead.set_lead_model(project.id, astra)
    assert unusable_backend(service.session, "codex", None, sol)
    assert not unusable_backend(service.session, "codex", None, astra)
    record_backend_status(service.session, "codex", None, "ok", model=astra)
    starts = []

    class ReviewThread:
        def __init__(self, **kwargs):
            self.active_model = kwargs["thread_config"]["model"]
            assert kwargs["ephemeral"] and kwargs["sandbox"] == "read-only"
            assert kwargs["approval_policy"] == "never"
            starts.append(self.active_model)

        async def create_thread(self):
            return "isolated-thread"

        async def run_turn(self, text, *, output_schema):
            return TurnResult("isolated-thread", "review", "completed", json.dumps({
                "outcome": "advise", "decision": "交付已完成", "rationale": "结果已送达",
                "impact": "无后续工作", "reversible": True, "confidence": "high",
                "answers": [], "continue_execution": False, "preference_observations": [],
                "project_policy_observations": [], "user_options": [
                    {"label": "记录结果", "description": "保留本次核对结果", "action": "record_only"}
                ],
            }), ())

        async def close(self):
            pass

    monkeypatch.setattr(owner_adapters, "CodexAppServerThread", ReviewThread)
    owner = ProjectOwner(service, settings)
    result = await owner.review_report(project, title="完成", content="已核对", user_request="核对一下")
    assert starts == [sol] and result.model == sol
    assert project.context["lead_model"] == astra
    assert service.session.get(BackendStatus, f"codex:{astra}").status == "ok"
    assert not unusable_backend(service.session, "codex", None, sol)
    assert not unusable_backend(service.session, "codex", None, astra)

    record_backend_status(service.session, "codex", None, "quota_exhausted", "usage limit", model=astra)
    with pytest.raises(RuntimeError, match="账户级.*未发起"):
        await owner.review_report(project, title="另一次", content="已核对", user_request="再核对")
    assert starts == [sol]


@pytest.mark.asyncio
async def test_owner_keeps_terminal_quota_code_when_message_is_generic(owner_takeover):
    owner, project, calls, control = owner_takeover
    project.context = {"execution_provider": "codex", "lead_model": "gpt-6.3-astra"}
    control["error"] = "usageLimitExceeded"
    await owner.decide(project, [_question()])
    mark = unusable_backend(owner.service.session, "codex", None, "gpt-6.3-astra")
    assert mark and "usageLimitExceeded" in mark.detail
    assert mark.id == "codex"
    assert unusable_backend(owner.service.session, "codex", None, "gpt-6.2-sol")
    assert calls.count(("kimi_code", "run")) == 1


@pytest.mark.asyncio
async def test_owner_transient_failure_never_blocks_codex(owner_takeover):
    owner, project, _, control = owner_takeover
    control["error"] = AppServerProtocolError("HTTP 429 Please slow down")
    await owner.decide(project, [_question()])
    assert not unusable_backend(owner.service.session, "codex", None, "gpt-6.2-sol")


@pytest.mark.asyncio
async def test_quota_mark_skips_owner_start_and_preserves_one_handoff(owner_takeover):
    owner, project, calls, _ = owner_takeover
    record_backend_status(owner.service.session, "codex", None, "quota_exhausted", model="gpt-6.2-sol")
    result = await owner.decide(project, [_question()])
    assert result.outcome == "defer"
    assert [name for name, action in calls if action == "build"] == ["kimi_code"]
    assert len(owner.service.session.exec(select(NotificationOutbox)).all()) == 1


@pytest.mark.asyncio
async def test_kimi_owner_invalid_schema_gets_bounded_correction(owner_takeover):
    owner, project, calls, control = owner_takeover
    control['invalid'] = True
    with pytest.raises(RuntimeError, match='结构化结果无效'):
        await owner.decide(project, [_question()])
    assert calls.count(('codex', 'run')) == 1
    assert calls.count(('kimi_code', 'run')) == 2


@pytest.mark.asyncio
async def test_owner_task_error_does_not_change_provider(owner_takeover):
    owner, project, calls, control = owner_takeover
    control['error'] = 'contextWindowExceeded'
    with pytest.raises(RuntimeError, match='未返回可用'):
        await owner.decide(project, [_question()])
    assert not any(p == 'kimi_code' for p, _ in calls)


@pytest.mark.asyncio
async def test_pinned_claude_owner_hands_off_through_all_registered_providers(
        owner_multi_provider):
    owner, project, calls, failing = owner_multi_provider
    failing.clear()
    failing.update({'claude_code', 'kimi_code'})
    project.context = {**(project.context or {}), 'execution_provider': 'claude_code'}
    result = await owner.decide(project, [_question()])
    assert result.outcome == 'defer'
    assert [provider for provider, action in calls if action == 'build'] == [
        'claude_code', 'kimi_code', 'codex']
    assert calls.index(('claude_code', 'close')) < calls.index(('kimi_code', 'build'))
    assert calls.index(('kimi_code', 'close')) < calls.index(('codex', 'build'))
    events = owner.service.session.exec(select(EventLog).where(
        EventLog.message == 'Project Owner provider handoff')).all()
    assert [(event.meta['from_provider'], event.meta['to_provider'])
            for event in events] == [
        ('claude_code', 'kimi_code'), ('kimi_code', 'codex')]
    assert len(owner.service.session.exec(select(NotificationOutbox)).all()) == 2


@pytest.mark.asyncio
async def test_owner_failover_requires_explicit_switch(owner_multi_provider):
    owner, project, calls, failing = owner_multi_provider
    failing.add('claude_code')
    owner.settings.project_lead_failover_provider = ''
    project.context = {**(project.context or {}), 'execution_provider': 'claude_code'}
    with pytest.raises(RuntimeError):
        await owner.decide(project, [_question()])
    assert not any(provider == 'kimi_code' for provider, _ in calls)


@pytest.mark.asyncio
async def test_owner_unregistered_preferred_provider_uses_registered_fallback(
        owner_multi_provider):
    owner, project, calls, failing = owner_multi_provider
    failing.clear()
    project.context = {**(project.context or {}), 'execution_provider': 'retired_provider'}
    result = await owner.decide(project, [_question()])
    assert result.outcome == 'defer'
    assert ('kimi_code', 'run') in calls
    assert not any(provider == 'retired_provider' for provider, _ in calls)


@pytest.mark.asyncio
async def test_kimi_owner_uses_empty_native_tools_and_explicit_empty_mcp(tmp_path, monkeypatch):
    from tests.test_kimi_runtime import WireProcess
    process = WireProcess()
    observed = {}

    async def spawn(*args, **kwargs):
        observed['command'] = args
        return process

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    runtime = default_project_owner_runtime_registry().create("kimi_code", ProjectOwnerRuntimeContext(
        settings=Settings(), owner_dir=tmp_path, tools=[], event_handler=lambda event: None,
    ))
    spec_dir = Path(runtime.agent_file).parent
    try:
        await runtime.create_thread()
        args = observed['command']
        spec = json.loads(Path(args[args.index('--agent-file') + 1]).read_text())
        assert spec['agent']['tools'] == [] and spec['agent']['subagents'] == {}
        assert 'extend' not in spec['agent']
        assert json.loads(Path(args[args.index('--mcp-config-file') + 1]).read_text()) == {'mcpServers': {}}
        task = asyncio.create_task(runtime.run_turn('owner request', output_schema={'type': 'object'}))
        while not hasattr(process, 'prompt_id'):
            await asyncio.sleep(0)
        process.text('{}')
        process.finish()
        assert (await task).final_message == '{}'
        prompt = next(m for m in process.messages if m.get('method') == 'prompt')
        assert 'JSON Schema' in prompt['params']['user_input']
    finally:
        await runtime.close()
    assert not spec_dir.exists()


@pytest.mark.asyncio
async def test_weekly_quota_hands_approval_to_backup_and_skips_exhausted_owner(owner_multi_provider, monkeypatch):
    owner, project, calls, failing = owner_multi_provider
    owner.settings.claude_model = "requested-flash"
    owner.settings.anthropic_base_url = "https://ark.cn-beijing.volces.com/api/coding"
    project.context = {"execution_provider": "claude_code"}
    create = owner.runtime_registry.create

    def runtime(provider, context):
        value = create(provider, context)
        if provider == "claude_code":
            async def run(*args, **kwargs):
                value.active_model = "dated-flash"
                return TurnResult(value.thread_id, "turn", "failed", None, (
                    AgentEvent("turn/completed", value.thread_id, "turn", {"turn": {"error": {
                        "message": "API Error: Request rejected (429) · You have exceeded the weekly usage quota."
                    }}}),
                ))
            value.run_turn = run
        return value

    monkeypatch.setattr(owner.runtime_registry, "create", runtime)
    for _ in range(2):
        assert (await owner.decide(project, [_question()])).outcome == "defer"
    assert unusable_backend(owner.service.session, "claude_code", "volcengine", "requested-flash")
    assert calls.count(("claude_code", "build")) == 1
    assert calls.count(("kimi_code", "run")) == 2
    assert calls.index(("claude_code", "close")) < calls.index(("kimi_code", "build"))
