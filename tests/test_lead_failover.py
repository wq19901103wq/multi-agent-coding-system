import asyncio
import json

import httpx
import pytest
from sqlmodel import select

from tests import test_root_agent
from tests.test_root_agent import _FakeLeadBindings
from mac_system.agents.codex_runtime import AppServerProtocolError
from mac_system.agents.root_runtime import (
    AgentEvent,
    ProjectLeadRuntimeError,
    ProjectLeadRuntimeRegistry,
    TurnResult,
)
from mac_system.core import root_agent as module
from mac_system.core.notification_service import retry_notification
from mac_system.core.root_sessions import recover_interrupted_native_turns
from mac_system.models import NotificationOutbox, Project, ProjectHistoryRound
from mac_system.models import EventLog

root_context = test_root_agent.root_context

class Bridge:
    def __init__(self):
        self.cards = []
        self.fail_result = False

    async def _send_interactive(self, recipient, card, receive_id_type='chat_id'):
        if self.fail_result and 'TAKEOVER_ANSWER' in str(card):
            raise httpx.ConnectError('delivery unavailable')
        self.cards.append(card)
        return f'om-{len(self.cards)}'

    async def update_card(self, message_id, card):
        pass


@pytest.fixture
def takeover(root_context, monkeypatch):
    session, engine = root_context
    engine.settings.project_lead_failover_provider = 'kimi_code'
    engine.feishu_bridge = Bridge()
    project = session.get(Project, 'proj-root')
    project.feishu_chat_id = 'oc-test'
    session.add(project)
    session.commit()
    monkeypatch.setattr(module, 'schedule_project_owner_review', lambda *a, **kw: None)
    calls = []
    control = {'codex': AppServerProtocolError('transport unavailable'),
               'kimi_code': 'completed', 'close_fails': False}

    class Lead(_FakeLeadBindings):
        def __init__(self, provider, context):
            self.provider = provider
            self.thread_id = None
            self.active_model = None
            self.update_bindings(tools=context.tools, event_handler=context.event_handler,
                                 server_request_handler=context.server_request_handler)
            calls.append((provider, 'build'))

        async def create_thread(self):
            self.thread_id = 'original-codex-session'
            return self.thread_id

        async def resume_thread(self, thread_id):
            if control.get("resume_error") == self.provider:
                raise AppServerProtocolError("native transport unavailable")
            self.thread_id = thread_id
            calls.append((self.provider, 'resume', thread_id))
            return thread_id

        async def run_turn(self, text):
            calls.append((self.provider, 'run', text))
            if control.get("after_tool") == self.provider:
                engine._turn_timings["proj-root"].first_tool = 1
            outcome = control[self.provider]
            if isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, TurnResult):
                return outcome
            turn = {'id': self.provider + '-turn', 'status': outcome}
            if control.get('code'):
                turn['error'] = {'codexErrorInfo': control['code'], 'message': 'upstream unavailable'}
            return TurnResult(self.thread_id, turn['id'], outcome,
                              'TAKEOVER_ANSWER' if outcome == 'completed' else None,
                              (AgentEvent('turn/completed', self.thread_id, turn['id'], {'turn': turn}),))

        async def close(self):
            calls.append((self.provider, 'close'))
            if control['close_fails']:
                raise RuntimeError('writers still alive')

    engine.lead_runtime_registry = ProjectLeadRuntimeRegistry({
        provider: (lambda context, p=provider: Lead(p, context))
        for provider in ('codex', 'kimi_code')
    })
    return session, engine, calls, control


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', [AppServerProtocolError('transport unavailable'), 'failed'])
async def test_configured_takeover_also_covers_selected_codex(takeover, outcome):
    session, engine, calls, control = takeover
    project = session.get(Project, 'proj-root')
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    session.add(project)
    session.commit()
    control.update(codex=outcome, code='httpConnectionFailed')
    result = await engine.run(project.id, '继续')
    assert result.status == 'completed'
    assert engine.store.ensure(project.id).provider == project.context['execution_provider'] == 'kimi_code'
    assert engine.store.ensure(project.id).provider_handoff['status'] == 'completed'
    assert calls.count(('kimi_code', 'build')) == 1


@pytest.mark.asyncio
async def test_project_provider_pin_overrides_default_for_new_thread(takeover):
    session, engine, calls, control = takeover
    engine.settings.project_lead_provider = 'kimi_code'
    project = session.get(Project, 'proj-root')
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    session.add(project)
    session.commit()
    control['codex'] = 'completed'
    result = await engine.run(project.id, '继续')
    assert result.status == 'completed'
    assert engine.store.ensure(project.id).provider == 'codex'
    assert not any(call[0] == 'kimi_code' for call in calls)


@pytest.mark.asyncio
async def test_project_provider_pin_rejects_cross_provider_resume(takeover):
    session, engine, calls, _ = takeover
    project = session.get(Project, 'proj-root')
    project.context = {**(project.context or {}), 'execution_provider': 'codex'}
    session.add(project)
    row = engine.store.ensure(project.id, provider='kimi_code')
    row.native_thread_id = 'kimi-native-id'
    session.add(row)
    session.commit()
    with pytest.raises(ProjectLeadRuntimeError, match='durable session'):
        await engine._root_thread(project)
    assert calls == []


@pytest.mark.asyncio
async def test_takeover_stops_old_writer_and_preserves_answer_once(takeover):
    session, engine, calls, control = takeover
    # Another project's public instructions must never enter the handoff.
    other = Project(id='other', name='other', task_type='feature', description='OTHER_SECRET', workspace_path='/tmp/other')
    session.add(other)
    session.commit()
    engine.store.begin_turn('other', user_request='OTHER_SECRET')
    result = await engine.run('proj-root', '继续当前任务')
    assert result.status == 'completed'
    row = engine.store.ensure('proj-root')
    handoff = row.provider_handoff
    assert row.provider == 'kimi_code' and handoff['from_thread_id'] == 'original-codex-session'
    assert row.native_thread_id != handoff['from_thread_id']
    assert calls.index(('codex', 'close')) < calls.index(('kimi_code', 'build'))
    assert '继续当前任务' in handoff['public_context'] and 'OTHER_SECRET' not in handoff['public_context']
    assert handoff['status'] == 'completed'
    history = session.exec(select(ProjectHistoryRound).where(ProjectHistoryRound.project_id == 'proj-root')).one()
    assert history.report_content == 'TAKEOVER_ANSWER' and history.report_ref
    project = session.get(Project, 'proj-root')
    notice = engine._stage_handoff_notice(project, handoff)
    await retry_notification(engine.service, engine.feishu_bridge, notice)
    await engine._publish_final(project, result)
    assert sum('助手自动接管' in str(c) for c in engine.feishu_bridge.cards) == 1
    assert sum('TAKEOVER_ANSWER' in str(c) for c in engine.feishu_bridge.cards) == 1
    assert len([c for c in calls if c[:2] == ('kimi_code', 'run')]) == 1


@pytest.mark.asyncio
async def test_close_failure_blocks_takeover_and_future_writer(takeover):
    session, engine, calls, control = takeover
    control['close_fails'] = True
    for _ in range(2):
        with pytest.raises(RuntimeError, match='writers still alive'):
            await engine.run('proj-root', '继续')
    assert not any(c[0] == 'kimi_code' for c in calls)
    assert len([c for c in calls if c[:2] == ('codex', 'run')]) == 1
    assert not engine.store.ensure('proj-root').provider_handoff


@pytest.mark.asyncio
@pytest.mark.parametrize('old_status', ['pending', 'completed', 'failed'])
async def test_return_to_codex_allows_new_cycle_without_replaying_old_handoff(takeover, old_status):
    session, engine, calls, control = takeover
    row = engine.store.ensure('proj-root')
    old = {'id': 'old-handoff', 'to_provider': 'kimi_code', 'status': old_status,
           'public_context': 'STALE_HANDOFF_CONTEXT', 'reason': 'old outage'}
    row.provider_handoff = old
    session.add(row)
    session.commit()
    result = await engine.run('proj-root', 'current request')
    assert result.status == 'completed'
    assert row.provider == 'kimi_code'
    assert row.provider_handoff['id'] != old['id']
    assert 'STALE_HANDOFF_CONTEXT' not in str(calls)
    archives = session.exec(select(EventLog).where(EventLog.message ==
        'Previous provider handoff archived after return to Codex')).all()
    assert len(archives) == 1 and archives[0].meta['provider_handoff'] == old
    assert not engine._can_failover('proj-root')


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["kimi_code", "dsh", "claude_code"])
async def test_completed_reverse_handoff_allows_takeover_and_preserves_progress(takeover, source):
    session, engine, calls, control = takeover
    row = engine.store.set_native_thread('proj-root', 'returned-codex-session')
    old = {'id': 'return-handoff', 'from_provider': source,
           'from_thread_id': 'previous-session', 'to_provider': 'codex',
           'status': 'completed', 'public_context': 'STALE_HANDOFF_CONTEXT'}
    row.provider_handoff = old
    session.add(row)
    session.commit()
    engine.store.begin_turn('proj-root', user_request='之前的已授权任务')
    history = session.get(ProjectHistoryRound, row.active_history_round_id)
    history.report_content = '成功结果全部保留；抽样方案待确认'
    history.report_ref = 'delivered-progress'
    history.report_status = 'completed'
    session.add(history)
    session.commit()
    engine.store.finish_active_history_round('proj-root', status='completed')

    assert engine._can_failover('proj-root')
    result = await engine.run('proj-root', '保留进度继续')

    assert result.status == 'completed'
    handoff = row.provider_handoff
    assert handoff['from_thread_id'] == 'returned-codex-session'
    assert handoff['status'] == 'completed'
    assert '成功结果全部保留；抽样方案待确认' in handoff['public_context']
    assert '保留进度继续' in handoff['public_context']
    assert 'STALE_HANDOFF_CONTEXT' not in str(calls)
    assert calls.index(('codex', 'close')) < calls.index(('kimi_code', 'build'))
    archives = session.exec(select(EventLog).where(EventLog.message ==
        'Previous provider handoff archived after return to Codex')).all()
    assert len(archives) == 1 and archives[0].meta['provider_handoff'] == old
    assert not engine._can_failover('proj-root')


@pytest.mark.asyncio
@pytest.mark.parametrize('old_status', ['pending', 'failed', 'interrupted'])
@pytest.mark.parametrize('structured_failure', [False, True])
async def test_incomplete_reverse_handoff_keeps_original_failure_without_takeover(
    takeover, old_status, structured_failure,
):
    session, engine, calls, control = takeover
    row = engine.store.ensure('proj-root')
    old = {'id': 'return-handoff', 'from_provider': 'kimi_code',
           'to_provider': 'codex', 'status': old_status,
           'reason': '用户要求切回 Codex',
           'public_context': '返回时保存的进度'}
    row.provider_handoff = old
    session.add(row)
    session.commit()

    assert not engine._can_failover('proj-root')
    if structured_failure:
        control.update(codex='failed', code='responseStreamDisconnected')
        result = await engine.run('proj-root', '继续')
        assert result.status == 'failed'
    else:
        with pytest.raises(AppServerProtocolError, match='transport unavailable'):
            await engine.run('proj-root', '继续')

    assert calls.count(('codex', 'close')) == (0 if structured_failure else 1)
    assert not any(call[0] == 'kimi_code' for call in calls)
    assert row.provider == 'codex'
    assert row.provider_handoff['id'] == old['id']


@pytest.mark.asyncio
async def test_native_retry_exhaustion_enters_takeover(takeover):
    session, engine, calls, control = takeover
    control.update(codex='failed', code={'responseTooManyFailedAttempts': {'httpStatusCode': None}})
    result = await engine.run('proj-root', 'continue after outage')
    assert result.status == 'completed'
    assert engine.store.ensure('proj-root').provider == 'kimi_code'


@pytest.mark.asyncio
@pytest.mark.parametrize('status,code', [('completed', None), ('interrupted', 'serverOverloaded'),
                                       ('failed', 'contextWindowExceeded'), ('failed', None)])
async def test_normal_terminal_outcomes_never_switch(takeover, status, code):
    session, engine, calls, control = takeover
    control.update(codex=status, code=code)
    result = await engine.run('proj-root', '继续')
    assert result.status == status
    assert not any(c[0] == 'kimi_code' for c in calls)


@pytest.mark.asyncio
async def test_structured_infrastructure_failure_and_backup_failure(takeover):
    session, engine, calls, control = takeover
    control.update(codex='failed', code='usageLimitExceeded', kimi_code='failed')
    result = await engine.run('proj-root', '继续')
    assert result.status == 'failed' and result.final_message is None
    assert engine.store.ensure('proj-root').provider_handoff['status'] == 'failed'
    assert len([c for c in calls if c[1] == 'build']) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_pending_handoff_resumes_durable_target_and_deduplicates_notice(takeover, restart):
    session, engine, calls, control = takeover
    engine.store.set_native_thread('proj-root', 'old-codex')
    if restart:
        engine.store.begin_turn('proj-root', user_request='原始任务')
    row = engine.store.prepare_provider_handoff('proj-root', provider='kimi_code', thread_id='durable-kimi',
                                               reason='offline', public_context='保留的公开进度')
    session.expire_all()
    project = session.get(Project, 'proj-root')
    assert row.status == 'running'
    assert row.active_turn_id is None
    assert project.execution_status == 'running'
    notice = engine._stage_handoff_notice(project, row.provider_handoff)
    await retry_notification(engine.service, engine.feishu_bridge, notice)
    session.expire_all()  # reconstruct the durable state after a transport loss
    if restart:
        assert 'proj-root' in recover_interrupted_native_turns(session)
        target, request, *_ = engine.store.get_restart_recovery('proj-root')
        assert (target, request) == ('durable-kimi', '原始任务')
        result = await engine.run('proj-root', '重启后继续', request_origin='system_recovery',
                                  recovery_thread_id=target)
        assert engine.store.get_restart_recovery('proj-root') is None
    else:
        result = await engine.run('proj-root', '重启后继续')
    assert result.status == 'completed'
    assert engine.store.ensure('proj-root').provider_handoff['status'] == 'completed'
    assert len([c for c in calls if c[1] == 'run']) == 1
    assert ('kimi_code', 'resume', 'durable-kimi') in calls
    assert not any(c[0] == 'codex' for c in calls)
    assert '保留的公开进度' in next(c[2] for c in calls if c[1] == 'run')
    assert sum('助手自动接管' in str(c) for c in engine.feishu_bridge.cards) == 1
    with pytest.raises(ValueError, match='already'):
        engine.store.prepare_provider_handoff('proj-root', provider='kimi_code', thread_id='new', reason='', public_context='')


@pytest.mark.asyncio
async def test_delivery_failure_retries_answer_without_rerunning_takeover(takeover):
    session, engine, calls, control = takeover
    engine.feishu_bridge.fail_result = True
    result = await engine.run('proj-root', '继续')
    assert result.status == 'completed'
    outbox = session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == f'root-result:{result.turn_id}:1')).one()
    assert outbox.status != 'sent' and 'TAKEOVER_ANSWER' in json.dumps(outbox.payload)
    assert engine.store.ensure('proj-root').status == 'idle'
    engine.feishu_bridge.fail_result = False
    await retry_notification(engine.service, engine.feishu_bridge, outbox)
    assert outbox.status == 'sent'
    assert len([c for c in calls if c[1] == 'run']) == 2


@pytest.mark.asyncio
async def test_stopped_owner_loop_blocks_new_writer_and_thread_reset(takeover):
    session, engine, calls, control = takeover
    control['codex'] = 'completed'
    await engine.run('proj-root', '继续')
    handle = module._ROOT_THREADS['proj-root']
    original_loop = handle.loop
    dead_loop = asyncio.new_event_loop()
    dead_loop.close()
    handle.loop = dead_loop
    try:
        with pytest.raises(RuntimeError, match='event loop is unavailable'):
            await engine.start_new_thread('proj-root')
        assert module._ROOT_THREADS['proj-root'] is handle
        assert engine.store.ensure('proj-root').native_thread_id == 'original-codex-session'
        with pytest.raises(RuntimeError, match='event loop is unavailable'):
            await engine.run('proj-root', '继续')
        assert len([c for c in calls if c[1] == 'build']) == 1
    finally:
        handle.loop = original_loop
        await engine._release_root('proj-root', handle.runtime)


def test_takeover_progress_names_current_provider_without_rewriting_text():
    label, _, _ = module._native_activity_card('item/completed', {
        'type': 'nativeToolCall', 'tool': 'ReadFile', 'status': 'completed',
    }, provider='Kimi')
    assert 'Kimi' in label and 'Codex' not in label and '外部编码' not in label
    user_text = 'Codex 故障已记录，正在由 Kimi 接续。'
    assert module._native_activity_card('item/completed', {
        'type': 'agentMessage', 'text': user_text,
    }, provider='Kimi')[0] == user_text


@pytest.mark.asyncio
async def test_handoff_notice_network_failure_does_not_block_replacement(takeover, monkeypatch):
    session, engine, calls, _ = takeover
    send = engine.feishu_bridge._send_interactive

    async def flaky(recipient, card, **kwargs):
        if '助手自动接管' in str(card):
            raise httpx.ConnectError("offline")
        return await send(recipient, card, **kwargs)

    monkeypatch.setattr(engine.feishu_bridge, "_send_interactive", flaky)
    assert (await engine.run("proj-root", "继续")).status == "completed"
    notice = session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("provider-handoff:"))).one()
    assert notice.status == "failed"
    assert len([c for c in calls if c[:2] == ("kimi_code", "run")]) == 1


@pytest.mark.asyncio
async def test_switch_alert_replay_is_scoped_to_round_and_target(takeover):
    session, engine, calls, _ = takeover
    project = session.get(Project, "proj-root")
    bridge = engine.feishu_bridge
    engine.feishu_bridge = None

    async def alert(provider):
        await engine._publish_ds_quota_alert(project, provider, "weekly usage quota")

    engine.store.begin_turn(project.id, user_request="第一次")
    await alert("claude_code")
    pending = session.exec(select(NotificationOutbox)).one()
    assert pending.status == "pending"
    engine.feishu_bridge = bridge
    await alert("claude_code")
    await alert("claude_code")
    await alert("dsh")
    engine.store.begin_turn(project.id, user_request="第二次")
    await alert("claude_code")
    assert len(bridge.cards) == 3
    rows = session.exec(select(NotificationOutbox)).all()
    assert len(rows) == 3 and all(row.status == "sent" and row.attempt_count == 1 for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [False, True])
async def test_kimi_quota_hands_off_to_codex_once(takeover, marked):
    from mac_system.core.provider_status import record_backend_status, unusable_backend

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "kimi_code"}
    session.commit()
    engine.store.ensure(project.id, provider="kimi_code")
    detail = "403 - You've reached your concurrent request limit."
    control.update(kimi_code=ProjectLeadRuntimeError(detail), codex="completed")
    if marked:
        record_backend_status(session, "kimi_code", None, "quota_exhausted", detail)
    result = await engine.run(project.id, "继续未完成的对照")
    assert result.status == "completed"
    assert unusable_backend(session, "kimi_code", None)
    assert calls.index(("kimi_code", "close")) < calls.index(("codex", "build"))
    runs = [c for c in calls if c[1] == "run"]
    assert [c[0] for c in runs] == (["codex"] if marked else ["kimi_code", "codex"])
    assert "继续未完成的对照" in runs[-1][2] and "不得重复" in runs[-1][2]
    assert "quota_failover" not in project.context
    assert engine.store.ensure(project.id).provider == project.context["execution_provider"] == "codex"
    notice = session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("provider-handoff:"))).one()
    assert notice.status == "sent" and notice.attempt_count == 1
    assert session.exec(select(ProjectHistoryRound)).one().report_ref
    assert "后续沿用" in str(notice.payload) and "临时" not in str(notice.payload)
    record_backend_status(session, "kimi_code", None, "ok")
    previous_thread = engine.store.ensure(project.id).native_thread_id
    control["codex"] = TurnResult(previous_thread, "next-turn", "completed", "第二轮完成", ())
    assert (await engine.run(project.id, "再核对一项")).status == "completed"
    assert [c[0] for c in calls if c[1] == "run"][-1] == "codex"
    assert engine.store.ensure(project.id).native_thread_id == previous_thread
    assert len(session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("provider-handoff:"))).all()) == 1
    await engine.set_lead_provider(project.id, "kimi_code")
    assert engine.store.ensure(project.id).provider == "kimi_code"


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_quota_target_failure_never_cycles(takeover, blocked):
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "kimi_code"}
    session.commit()
    engine.store.ensure(project.id, provider="kimi_code")
    control["kimi_code"] = ProjectLeadRuntimeError("You have exceeded the weekly usage quota")
    if blocked:
        record_backend_status(session, "codex", None, "quota_exhausted", model="gpt-6.2-sol")
    with pytest.raises(ProjectLeadRuntimeError):
        await engine.run(project.id, "继续")
    runs = [c[0] for c in calls if c[1] == "run"]
    assert runs == (["kimi_code"] if blocked else ["kimi_code", "codex"])


@pytest.mark.asyncio
async def test_exhausted_ds_channel_can_reach_codex_without_scheduling_a_return(takeover):
    from mac_system.core.provider_status import record_backend_status
    from tests.test_ds_models import settings

    session, engine, _, _ = takeover
    engine.settings = settings(PROJECT_LEAD_FAILOVER_PROVIDER="kimi_code", VOLCENGINE_API_KEY=None)
    engine.store.ensure("proj-root", provider="dsh")
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "lead_channel_dsh": "deepseek", "lead_size_dsh": "pro"}
    session.commit()
    observed = engine._backend_observation(project, "dsh")
    record_backend_status(session, *observed[:2], "quota_exhausted", model=observed[2])
    assert await engine._auto_switch_quota(project, "quota exceeded", observed)
    assert "quota_failover" not in project.context
    assert project.context["lead_channel_dsh"] == "deepseek" and project.context["lead_size_dsh"] == "pro"
    assert engine.store.ensure(project.id).provider == "codex"


@pytest.mark.asyncio
async def test_quota_after_tool_does_not_replay_the_request(takeover):
    from mac_system.core.provider_status import unusable_backend

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "kimi_code"}
    session.commit()
    engine.store.ensure(project.id, provider="kimi_code")
    control.update(kimi_code=ProjectLeadRuntimeError("quota exceeded"), after_tool="kimi_code")
    with pytest.raises(ProjectLeadRuntimeError, match="quota exceeded"):
        await engine.run(project.id, "保留已完成操作")
    assert unusable_backend(session, "kimi_code", None)
    assert [c[0] for c in calls if c[1] == "run"] == ["kimi_code"]


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["queued", "sent", "bound", "stopped"])
async def test_restart_during_quota_handoff_keeps_one_target_and_one_notice(takeover, boundary):
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    project.context = {**project.context, "execution_provider": "kimi_code"}
    session.commit()
    engine.store.ensure(project.id, provider="kimi_code")
    engine.store.set_native_thread(project.id, "previous-kimi")
    row = engine.store.begin_turn(project.id, user_request="核对进度后继续")
    original_round = row.active_history_round_id
    control["codex"] = "completed"
    record_backend_status(session, "kimi_code", None, "quota_exhausted")
    assert await engine._auto_switch_quota(
        project, "quota exceeded", ("kimi_code", None, None), "接管前的公开请求")
    pending = row.provider_handoff
    assert pending["to_provider"] == "codex" and row.native_thread_id is None
    assert pending["from_thread_id"] == "previous-kimi" and pending["round_id"] == original_round
    notice = session.get(NotificationOutbox, pending["notice_id"])
    assert notice.status == "pending"
    if boundary == "sent":
        await retry_notification(engine.service, engine.feishu_bridge, notice)
    elif boundary == "bound":
        engine.store.set_native_thread(project.id, "assigned-by-codex")
        assert row.provider_handoff["to_thread_id"] == "assigned-by-codex"
    session.expire_all()
    assert project.id in recover_interrupted_native_turns(session)
    claim, request, *_ = engine.store.get_restart_recovery(project.id)
    assert claim == ("assigned-by-codex" if boundary == "bound" else pending["id"])
    if boundary == "stopped":
        stopped, _ = await engine.stop_turn(project.id)
        assert stopped and notice.status == "cancelled"
    result = await engine.run(project.id, "恢复后继续", visible_request=request,
                              request_origin="system_recovery", recovery_thread_id=claim)
    assert engine.store.get_restart_recovery(project.id) is None
    if boundary == "stopped":
        assert result is None and not calls
        return
    assert result.status == "completed"
    assert [c[0] for c in calls if c[1] == "run"] == ["codex"]
    resumes = [c[2] for c in calls if c[1] == "resume"]
    assert resumes == (["assigned-by-codex"] if boundary == "bound" else [])
    prompt = next(c[2] for c in calls if c[1] == "run")
    assert "恢复后继续" in prompt and "核对进度后继续" in prompt
    assert session.exec(select(ProjectHistoryRound)).one().id == original_round
    assert notice.status == "sent" and notice.attempt_count == 1
    assert len(session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("provider-handoff:"))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["codex-to-kimi", "quota"])
async def test_first_committed_handoff_result_is_already_closed_and_deliverable(takeover, path):
    from sqlalchemy import event
    from sqlmodel import Session
    from mac_system.models import RootAgentSession

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    target = "kimi_code" if path == "codex-to-kimi" else "codex"
    if target == "codex":
        engine.store.ensure(project.id, provider="kimi_code")
        project.context = {**project.context, "execution_provider": "kimi_code"}
        control.update(kimi_code=ProjectLeadRuntimeError("quota exceeded"), codex="completed")
        session.commit()
    snapshots = []

    @event.listens_for(session, "after_commit")
    def first_result(_):
        if snapshots or not any(c[:2] == (target, "run") for c in calls):
            return
        # Observe the exact first durable boundary following the provider
        # response, before any follow-up send or state repair can hide a gap.
        with Session(engine.bind) as witness:
            row = witness.exec(select(RootAgentSession)).one()
            history = witness.exec(select(ProjectHistoryRound)).one()
            pages = witness.exec(select(NotificationOutbox).where(
                NotificationOutbox.dedupe_key.startswith("root-result:"))).all()
            snapshots.append((row.status, row.active_history_round_id, history.report_status,
                              (row.provider_handoff or {}).get("status"), [p.status for p in pages],
                              recover_interrupted_native_turns(witness)))

    try:
        assert (await engine.run(project.id, "执行一次")).status == "completed"
    finally:
        event.remove(session, "after_commit", first_result)
    assert snapshots == [("idle", None, "delivery_pending",
                          "completed", ["pending"], [])]

def _restart_case(takeover, provider="codex"):
    session, engine, calls, control = takeover
    pid = "proj-root"
    engine.store.ensure(pid, provider=provider)
    engine.store.set_native_thread(pid, "saved-thread")
    row = engine.store.begin_turn(pid, user_request="保留已完成的对照，只整理未完成的结果")
    original_round = row.active_history_round_id
    assert pid in recover_interrupted_native_turns(session)
    thread, request, *_ = engine.store.get_restart_recovery(pid)
    return original_round, dict(project_id=pid, trigger="恢复时先检查公开记录", visible_request=request,
                                request_origin="system_recovery", recovery_thread_id=thread)


def _exhausted_turn(watchdog=False):
    status = "interrupted" if watchdog else "failed"
    events = (
        AgentEvent("turn/completed", "saved-thread", "failed-id", {
            "turn": {"id": "failed-id", "status": status},
        }),
        AgentEvent("mac/continuationRetry", "saved-thread", "failed-id", {
            "phase": "exhausted", "attempt": 2, "stopReason": "attempt_limit",
            "errorCode": "macStreamWatchdogTimeout" if watchdog else "responseStreamDisconnected",
        }),
    )
    turn = TurnResult("saved-thread", "failed-id", status, None, events)
    if not watchdog:
        return turn
    error = AppServerProtocolError("model stopped responding")
    error.exhausted_turn = turn
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "original", "backup", "stop", "newer", "disabled", "new_session", "revoked", "rebound", "blocked",
    "owner_off", "record_only", "legacy_owner_off",
])
async def test_open_round_waits_for_new_evidence_before_recovery(takeover, monkeypatch, case):
    from mac_system.agents import orchestrator
    from mac_system.core.auto_recovery import list_disconnected_candidates, schedule_recovery
    from mac_system.core.provider_status import record_backend_status
    from mac_system.models import ProjectOwnerReview
    from unittest.mock import Mock

    session, engine, calls, control = takeover
    project = session.get(Project, "proj-root")
    pid = project.id
    engine.store.set_native_thread(pid, "saved-thread")
    parent = engine.service.create_project_decision(
        pid, request_item_id="report:prior", native_turn_id="prior", question="继续",
        options=[{"label": "继续", "action": "execute"}], decision="继续原任务",
        rationale="", impact="", reversible=True, confidence="high",
        answer_payload={}, context_refs=[], actor_model=None, decision_type="advice", status="requires_user",
    )
    request = "只完成剩余部分"
    assert engine.service.claim_owner_choice(parent.id, "继续", "user", "feishu", execution_request=request)
    record_backend_status(session, "kimi_code", None, "quota_exhausted")
    record_backend_status(session, "codex", None, "ok", model="gpt-6.2-sol")
    control["codex"] = _exhausted_turn(case == "backup")
    result = await engine.run(pid, request, parent_decision_id=parent.id, reply_context={"subject_ref": parent.id})
    assert result.status == project.execution_status == "waiting_external"
    session.refresh(parent)
    assert (parent.status, parent.execution_status) == ("resolved_by_user", "submitted")
    row = engine.store.ensure(pid)
    original = row.active_history_round_id
    assert original and row.status == "idle" and not row.active_turn_id
    assert not session.exec(select(ProjectOwnerReview)).all()
    assert pid not in recover_interrupted_native_turns(session)
    assert not engine.continuation_route(project, row)
    assert calls.count(("codex", "close")) == 1
    assert session.exec(select(NotificationOutbox).where(
        NotificationOutbox.payload["lifecycle_status"].as_string() == "waiting_external",
    )).one().status == "sent"
    host = orchestrator.AgentOrchestrator(engine.service, engine.runtime)
    monkeypatch.setattr(host, "_engine", lambda: engine)
    schedule = Mock()
    monkeypatch.setattr(orchestrator, "schedule_root_turn", schedule)
    [(candidate, pending)] = list_disconnected_candidates(session, {})
    assert not schedule_recovery(host, session, candidate, pending, candidate.updated_at)
    record_backend_status(session, "codex", None, "ok", model="unrelated-model")
    assert not schedule_recovery(host, session, candidate, pending, candidate.updated_at)
    schedule.assert_not_called()
    if case == "backup":
        record_backend_status(session, "kimi_code", None, "ok")
    else:
        record_backend_status(session, "codex", None, "ok", model="gpt-6.2-sol")
    assert schedule_recovery(host, session, candidate, pending, candidate.updated_at)
    assert schedule.call_count == 1
    args = schedule.call_args
    assert args.kwargs["continuation_id"] == original
    if case == "stop":
        assert (await engine.stop_turn(pid))[0]
    elif case == "newer":
        assert engine.store.pend_queued_request(pid, "先暂停原工作")
    elif case == "disabled":
        engine.settings.project_lead_failover_provider = ""
    elif case == "new_session":
        await engine.start_new_thread(pid)
    elif case in {"revoked", "record_only"}:
        parent.execution_status = "cancelled" if case == "revoked" else "not_applicable"
        session.commit()
    elif case in {"owner_off", "legacy_owner_off"}:
        if case == "legacy_owner_off":
            parent.status, parent.execution_status = "applied", "active"
            session.commit()
        engine.service.set_project_owner_enabled(pid, False)
    elif case == "rebound":
        project.feishu_chat_id = "other-chat"
        session.commit()
    elif case == "blocked":
        record_backend_status(session, "codex", None, "quota_exhausted", model="gpt-6.2-sol")
    control["codex"] = "completed"
    resumed = await engine.run(*args.args[3:], **args.kwargs)
    if case not in {"backup", "original", "owner_off"}:
        assert resumed is None
        assert [c for c in calls if c[1] == "run"] == [("codex", "run", "只完成剩余部分")]
        return
    assert resumed.status == "completed"
    assert await engine.run(*args.args[3:], **args.kwargs) is None
    history = session.exec(select(ProjectHistoryRound)).one()
    assert history.id == original and history.report_ref and history.parent_decision_id == parent.id
    assert history.request_origin == "human"
    if case != "owner_off":
        assert session.exec(select(ProjectOwnerReview)).one().parent_decision_id == parent.id
    assert not list_disconnected_candidates(session, {})
    runs = [c for c in calls if c[1] == "run"]
    assert len(runs) == 2
    if case != "backup":
        assert runs[-1] == ("codex", "run", "")
        assert calls.count(("codex", "resume", "saved-thread")) == 2
    else:
        assert runs[-1][0] == "kimi_code" and "只完成剩余部分" in runs[-1][2]
        assert calls.count(("codex", "build")) == 1
        assert row.provider_handoff["from_thread_id"] == "saved-thread"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["disabled", "wrong_turn", "no_receipt", "no_attempt", "changed", "answer", "card"])
async def test_no_automatic_reattempt_of_closed_failure(takeover, case):
    from dataclasses import replace
    from mac_system.core.auto_recovery import list_disconnected_candidates
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, control = takeover
    engine.store.set_native_thread("proj-root", "saved-thread")
    record_backend_status(session, "kimi_code", None, "quota_exhausted")
    result = _exhausted_turn()
    if case == "disabled":
        engine.settings.project_lead_failover_provider = ""
    if case == "wrong_turn":
        result = replace(result, turn_id="different")
    if case == "no_receipt":
        result = replace(result, events=result.events[1:])
    if case == "no_attempt":
        result.events[-1].payload["attempt"] = 0
    if case == "changed":
        result.events[-1].payload["stopReason"] = "error_changed"
    if case == "answer":
        result = replace(result, final_message="已交付")
    control["codex"] = result
    await engine.run("proj-root", "原任务", expected_thread_id="saved-thread" if case == "card" else None)
    assert not list_disconnected_candidates(session, {})
    assert not engine.store.ensure("proj-root").active_history_round_id


def test_missing_cli_is_not_a_handoff_route(root_context, tmp_path):
    import sys

    _, engine = root_context
    engine.settings.project_lead_failover_provider = "kimi_code"
    engine.settings.kimi_bin = tmp_path / "missing"
    assert "kimi_code" in engine.lead_runtime_registry.available_providers()
    assert not engine._can_failover("proj-root")
    engine.settings.kimi_bin = sys.executable
    assert engine._can_failover("proj-root")


@pytest.mark.asyncio
@pytest.mark.parametrize("case,waits,switch", [
    ("ready", [5], True),
    ("restart_ready", [5], True),
    ("restart_blocked", [5, 15], False),
    ("blocked_during_retry", [5, 15], False),
    ("usable_again", [5, 15], True),
    ("disabled", [5, 15], False),
    ("card_reply", [5, 15], False),
    ("missing", [5, 15], False),
])
async def test_live_backup_controls_same_thread_continuations(takeover, monkeypatch, case, waits, switch):
    from mac_system.agents.codex_adapter import build_codex
    from mac_system.agents.codex_runtime import CodexAppServerThread
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, _ = takeover
    settings = engine.settings
    settings.codex_provider_probe_enabled = False
    settings.codex_continuation_jitter_ratio = 0
    settings.codex_continuation_max_attempts = 3
    if case == "disabled":
        settings.project_lead_failover_provider = ""
    if case in {"restart_blocked", "usable_again"}:
        record_backend_status(session, "kimi_code", None, "quota_exhausted")
    if case.startswith("restart"):
        original, kwargs = _restart_case(takeover)
    else:
        original = None
        engine.store.set_native_thread("proj-root", "saved-thread")
        kwargs = dict(project_id="proj-root", trigger="保留已完成的对照")
        if case == "card_reply":
            kwargs["expected_thread_id"] = "saved-thread"

    # Exercise the real Codex retry loop and the host. Stub only the native
    # transport, the timer, and the replacement assistant.
    previous = engine.lead_runtime_registry
    registry = ProjectLeadRuntimeRegistry({"codex": lambda ctx: build_codex(settings, {}, ctx)})
    if case != "missing":
        registry.register("kimi_code", lambda ctx: previous.create("kimi_code", ctx))
    engine.lead_runtime_registry = registry
    inputs, delays = [], []

    async def resume(self, thread_id):
        self.thread_id = thread_id
        return thread_id

    async def no_wait(self, seconds):
        delays.append(seconds)

    async def native(self, text, **kwargs):
        assert self.thread_id == "saved-thread"
        inputs.append(text)
        if case == "blocked_during_retry" and len(inputs) == 2:
            record_backend_status(session, "kimi_code", None, "quota_exhausted")
        if case == "usable_again" and len(inputs) == 3:
            record_backend_status(session, "kimi_code", None, "ok")
        if not switch and len(inputs) == 3:
            return TurnResult(self.thread_id, "final", "completed", "原会话已恢复", ())
        turn = {"id": f"failed-{len(inputs)}", "status": "failed",
                "error": {"codexErrorInfo": "responseStreamDisconnected", "message": "lost stream"}}
        return TurnResult(self.thread_id, turn["id"], "failed", None, (
            AgentEvent("turn/completed", self.thread_id, turn["id"], {"turn": turn}),
        ))

    monkeypatch.setattr(CodexAppServerThread, "resume_thread", resume)
    monkeypatch.setattr(CodexAppServerThread, "_wait_for_continuation", no_wait)
    monkeypatch.setattr(CodexAppServerThread, "_run_turn_locked", native)
    result = await engine.run(**kwargs)
    assert result.status == "completed"
    assert delays == waits
    assert inputs[0] and inputs[1:] == [""] * len(waits)
    assert calls.count(("kimi_code", "build")) == int(switch)
    history = session.exec(select(ProjectHistoryRound)).one()
    assert not original or original == history.id
    assert history.report_ref and history.report_content == ("TAKEOVER_ANSWER" if switch else "原会话已恢复")
    row = engine.store.ensure("proj-root")
    if switch:
        assert row.provider_handoff["from_thread_id"] == "saved-thread"
        assert row.provider_handoff["status"] == "completed"
        assert "保留已完成的对照" in row.provider_handoff["public_context"]
    else:
        assert row.provider == "codex" and row.native_thread_id == "saved-thread"
        assert not row.provider_handoff


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["resume", "disconnect", "structured", "marked", "reverse"])
async def test_restart_failure_hands_off_once_in_same_round(takeover, failure):
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, control = takeover
    source, target = ("kimi_code", "codex") if failure == "reverse" else ("codex", "kimi_code")
    original_round, kwargs = _restart_case(takeover, source)
    control[target] = "completed"
    control[source] = AppServerProtocolError("Codex connection did not recover within the bounded same-thread continuation attempts")
    if failure == "resume":
        control["resume_error"] = source
    if failure == "structured":
        control.update(codex="failed", code="responseStreamDisconnected")
    if failure == "marked":
        record_backend_status(session, source, None, "quota_exhausted")
    result = await engine.run(**kwargs)
    assert result.status == "completed"
    if failure == "marked":
        assert not any(c[0] == source for c in calls)
    else:
        assert calls.index((source, "close")) < calls.index((target, "build"))
    assert not any(c[:2] == (target, "resume") for c in calls)
    runs = [c for c in calls if c[:2] == (target, "run")]
    assert len(runs) == 1 and "保留已完成的对照" in runs[0][2] and "不得重复" in runs[0][2]
    assert engine.store.ensure("proj-root").provider_handoff["status"] == "completed"
    history = session.exec(select(ProjectHistoryRound)).one()
    assert history.id == original_round and history.report_ref and history.report_content == "TAKEOVER_ANSWER"
    assert len(session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key.startswith("provider-handoff:"))).all()) == 1
    assert await engine.run(**kwargs) is None
    assert calls.count((target, "build")) == 1


@pytest.mark.asyncio
async def test_restart_skips_blocked_kimi_and_channel_without_retrying_source(takeover):
    from mac_system.core.provider_status import record_backend_status
    from tests.test_ds_models import settings

    session, engine, calls, control = takeover
    engine.settings = settings(PROJECT_LEAD_FAILOVER_PROVIDER="kimi_code")
    _, kwargs = _restart_case(takeover)
    record_backend_status(session, "kimi_code", None, "quota_exhausted")
    record_backend_status(session, "claude_code", "volcengine", "quota_exhausted", model="deepseek-v4-flash")
    def create(context):
        assert context.lead_model == "deepseek-flash"
        client = engine.lead_runtime_registry.create("codex", context)
        client.provider = "claude_code"
        return client
    engine.lead_runtime_registry.register("claude_code", create)
    control["claude_code"] = "completed"
    assert (await engine.run(**kwargs)).status == "completed"
    assert [c[0] for c in calls if c[1] == "run"] == ["codex", "claude_code"]
    context = session.get(Project, "proj-root").context
    assert context["execution_provider"] == "claude_code" and "quota_failover" not in context


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["disabled", "no_target", "close", "changed", "terminal", "backup"])
async def test_restart_does_not_override_stop_policy_or_replay_failed_work(takeover, blocked):
    from mac_system.core.provider_status import record_backend_status

    session, engine, calls, control = takeover
    _, kwargs = _restart_case(takeover)
    if blocked == "disabled":
        engine.settings.project_lead_failover_provider = ""
    elif blocked == "no_target":
        record_backend_status(session, "kimi_code", None, "quota_exhausted")
    elif blocked == "close":
        control["close_fails"] = True
    elif blocked == "changed":
        control["codex"] = module.ProjectThreadChangedError("new thread")
    elif blocked == "terminal":
        control["codex"] = "failed"
    elif blocked == "backup":
        control["kimi_code"] = AppServerProtocolError("backup unavailable")
    if blocked == "terminal":
        assert (await engine.run(**kwargs)).status == "failed"
    else:
        with pytest.raises(RuntimeError):
            await engine.run(**kwargs)
    assert [c[0] for c in calls if c[1] == "run"] == (
        ["codex", "kimi_code"] if blocked == "backup" else ["codex"])


@pytest.mark.parametrize(
    "handoff_status,old_round,active_round,expected",
    [
        ("failed", "same", "same", False),
        ("interrupted", "same", "same", False),
        ("completed", "same", "same", False),
        ("pending", "old", "new", False),
        ("failed", "old", None, False),
        ("failed", None, "new", False),
        ("interrupted", None, "new", False),
        ("failed", "old", "new", True),
        ("interrupted", "old", "new", True),
    ],
)
def test_handoff_blocking_respects_round_identity_and_legacy_records(
    takeover, handoff_status, old_round, active_round, expected,
):
    session, engine, _, _ = takeover
    row = engine.store.ensure("proj-root")
    row.active_history_round_id = active_round
    row.provider_handoff = {
        "id": "historical-handoff", "from_provider": "kimi_code",
        "to_provider": "codex", "status": handoff_status,
        **({"round_id": old_round} if old_round else {}),
    }
    session.add(row)
    session.commit()

    assert engine._can_failover("proj-root") is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", ["failed", "interrupted"])
@pytest.mark.parametrize("old_source", ["dsh", "kimi_code", "claude_code"])
async def test_new_round_can_take_over_after_historical_handoff_failure(takeover, old_status, old_source):
    session, engine, calls, control = takeover
    row = engine.store.ensure("proj-root")
    row.provider_handoff = {
        "id": "old-handoff", "from_provider": old_source,
        "to_provider": "codex", "status": old_status,
        "round_id": "closed-old-round", "reason": "prior failure",
        "public_context": "old public progress",
    }
    session.add(row)
    session.commit()
    control.update(codex="failed", code="responseStreamDisconnected")

    result = await engine.run("proj-root", "new authorized round")

    assert result.status == "completed"
    assert [call[0] for call in calls if call[1] == "run"] == ["codex", "kimi_code"]
    assert row.provider_handoff["round_id"] == session.exec(select(ProjectHistoryRound)).one().id
    assert "old public progress" not in str(calls)
    assert row.provider_handoff["status"] == "completed"
