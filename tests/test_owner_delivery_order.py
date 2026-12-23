import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlmodel import Session, select

from mac_system.agents.codex_runtime import CodexAppServerThread
from mac_system.api import main
from mac_system.core import root_agent as root
from mac_system.core.notification_service import deliver_card, retry_notification
from mac_system.core.project_service import ProjectService
from mac_system.core.root_sessions import recover_interrupted_native_turns
from mac_system.feishu.bridge import FeishuBridge
from mac_system.models import NotificationOutbox, Project, ProjectDecision, ProjectOwnerReview
from tests.test_root_agent import root_context as root_context


def test_unfinished_task_requires_current_assignment_and_no_user_decision():
    history = SimpleNamespace(
        id="round", request_origin="human", report_status="completed",
        user_instructions=[{"text": "完成报告", "origin": "human"},
                           {"text": "也补齐附表", "origin": "human_steer"}],
    )
    ref = "round:instruction:2"
    option = {"label": "补齐附表", "description": "仅补缺项", "action": "execute"}
    result = root.ProjectOwner._validated_result(
        dict(outcome="advise", decision="补齐附表", rationale="报告已写完，附表还缺一页",
             impact="补齐后收尾", confidence="high", authority_refs=[ref],
             unfinished_instruction_ref=ref, user_options=[option]),
        [], context_refs=(), model="test", current_human_source_refs=(ref,),
    )
    assert root._unfinished_task_ref(result, history) == ref
    for change in (
        dict(unfinished_instruction_ref=""), dict(authority_refs=("old-policy",)),
        dict(unfinished_instruction_ref="round:instruction:1", authority_refs=("round:instruction:1",)),
        dict(confidence="medium"), dict(outcome="require_user"),
        dict(user_options=({**option, "action": "record_only"},)),
        dict(user_options=(option, {**option, "label": "改方案"})),
    ):
        assert not root._unfinished_task_ref(replace(result, **change), history)
    history.report_status = "failed"
    assert not root._unfinished_task_ref(result, history)
    history.report_status, history.request_origin = "completed", "project_owner"
    assert not root._unfinished_task_ref(result, history)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "same_gap", "repeat", "renamed", "old_quote", "invented", "legacy", "progress", "steer",
])
async def test_same_assignment_needs_fewer_missing_items_and_new_delivery(root_context, monkeypatch, case):
    session, engine = root_context
    service = engine.service
    project = service.require_project("proj-root")
    project.feishu_chat_id = "chat"
    engine.store.set_native_thread(project.id, "thread")
    engine.feishu_bridge = SimpleNamespace(update_card=AsyncMock(return_value="report"))
    schedule = Mock()
    monkeypatch.setattr(root, "schedule_root_turn", schedule)
    reviewer = AsyncMock()
    monkeypatch.setattr(root.ProjectOwner, "review_report", reviewer)
    scope = "增加手动选项，试用一次并给出耗时记录"
    choice = service.create_project_decision(
        project.id, request_item_id="report:choose", native_turn_id="choose", question="怎么试用？",
        options=[{"label": "添加选项", "description": scope, "action": "execute"},
                 {"label": "另一个", "description": "直接发布", "action": "execute"}],
        decision="手动选择", rationale="", impact="", reversible=True, confidence="high",
        answer_payload={}, context_refs=[], actor_model="owner", status="requires_user", decision_type="advice",
    )
    service.claim_owner_choice(choice.id, "添加选项", "user", "feishu", execution_request="添加选项")
    row = engine.store.begin_turn(
        project.id, user_request="我选择：添加选项", parent_decision_id=choice.id,
        reply_context={"kind": "decision", "subject_type": "project_decision",
                       "subject_ref": choice.id, "summary": "用户选择：添加选项"},
    )
    ref = f"{row.active_history_round_id}:instruction:1"

    async def review(turn, content, remaining, quote=""):
        job = service.ensure_project_owner_review_job(
            project.id, request_item_id=f"report:{turn}", native_turn_id=turn,
            title="进展", content=content, user_request=row.last_user_request,
            report_card={"projection_key": turn, "message_id": f"original-{turn}"},
        )
        engine.store.set_turn(project.id, turn_id=None, status="idle")
        service.mark_project_owner_review_running(job.id)
        reviewer.return_value = root.ProjectOwner._validated_result(
            dict(outcome="advise", decision="继续", rationale="仍缺交付", impact="补齐结果",
                 confidence="high", authority_refs=[ref], unfinished_instruction_ref=ref,
                 user_options=[{"label": "补齐", "description": "额外建议", "action": "execute"}],
                 remaining_deliverables=remaining, delivery_evidence=quote),
            [], context_refs=(), model="test", current_human_source_refs=(ref,),
        )
        await engine._review_delivered_report(
            project, turn_id=turn, title="进展", content=content, request_origin=job.request_origin,
            history_round_id=job.input_payload["history_round_id"], review_id=job.id,
        )
        return job

    gaps = ["试用一次"] if case == "same_gap" else ["试用一次", "耗时记录"]
    first = await review("first", "已添加选项，11 项测试通过", [] if case == "legacy" else gaps)
    schedule.assert_called_once()
    trigger, reply, *_ = engine._claim_unfinished_task(project, first.id)
    assert trigger.count(scope) == 1 and "直接发布" not in trigger and "额外建议" not in trigger
    engine.store.begin_turn(project.id, user_request="续做原任务未完成的部分",
                            request_origin="task_continuation", reply_context=reply)
    if case == "steer":
        engine.store.append_history_instruction(project.id, "另外给出日志")
        ref = f"{row.active_history_round_id}:instruction:2"
    schedule.reset_mock()
    quote = {"old_quote": "11 项测试通过", "invented": "已经部署"}.get(case, "试用结果为 42")
    remaining = {"repeat": gaps, "renamed": ["记录耗时"], "steer": ["日志"]}.get(case, ["耗时记录"])
    if case == "same_gap":
        second = await review("second", "本地测试已完成，未重复执行。", gaps)
    else:
        second = await review("second", "11 项测试通过。试用结果为 42。", remaining, quote)
    assert not service.get_project_decision_by_request_item_id(project.id, "report:second")
    if case in {"progress", "steer"}:
        schedule.assert_called_once()
        assert second.input_payload["pending_task"]["source_ref"] == ref
        assert engine._claim_unfinished_task(project, second.id)
        assert not engine._claim_unfinished_task(project, second.id)
    else:
        schedule.assert_not_called()
        assert not second.continue_execution and "pending_task" not in second.input_payload
        assert not service.list_recoverable_project_owner_reviews()
        card = str(engine.feishu_bridge.update_card.await_args.args[1])
        assert "已停止自动续做" in card and "已安排续做" not in card
        # An older service could have persisted this repeat just before restart.
        pending = {"source_ref": ref, "binding": service.task_binding(project, row)}
        second.continue_execution = True
        second.input_payload = {**second.input_payload, "pending_task": pending}
        session.commit()
        with Session(session.get_bind()) as recovered:
            saved = recovered.get(ProjectOwnerReview, second.id)
            assert not root._pending_task_session(
                ProjectService(recovered), recovered.get(Project, project.id), saved, pending,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [
    "restart", "before_card", "enqueue_failure", "after_claim", "pause", "disabled",
    "new_input", "switch", "writer", "claude", "failed_delivery", "steer_after_claim",
    "switch_after_claim", "pause_after_claim", "new_input_after_claim",
    "pause_during_review", "pause_resume_after_claim", "new_task_after_resume",
    "pause_in_resume", "pause_before_restart", "input_in_resume",
])
async def test_unfinished_task_resumes_only_original_input_once(root_context, monkeypatch, interruption):
    session, engine = root_context
    service = engine.service
    project = service.require_project("proj-root")
    project.feishu_chat_id = "chat"
    if interruption == "claude":
        engine.store.ensure(project.id, provider="claude_code")
    engine.store.set_native_thread(project.id, "thread")
    if interruption == "new_task_after_resume":
        await service.pause_project(project.id)
        await service.resume_project(project.id)
    request = "整理主表和附表，仅本地交付"
    job = service.ensure_project_owner_review_job(
        project.id, request_item_id="report:tables", native_turn_id="tables",
        title="表格", content="已完成主表，附表尚未整理", user_request=request,
        report_card={"projection_key": "tables", "message_id": "original-report"},
    )
    round_id = job.input_payload["history_round_id"]
    ref = f"{round_id}:instruction:1"
    service.mark_project_owner_review_running(job.id)
    reviewer = AsyncMock(return_value=root.ProjectOwnerResult(
        outcome="advise", decision="补齐附表", rationale="主表已完成", impact="便于交付",
        confidence="high", reversible=False, answers={}, context_refs=(),
        authority_refs=(ref,), unfinished_instruction_ref=ref,
        user_options=({"label": "补齐附表", "description": "建议额外生成图表", "action": "execute"},),
    ))
    monkeypatch.setattr(root.ProjectOwner, "review_report", reviewer)
    schedule = Mock()
    monkeypatch.setattr(root, "schedule_root_turn", schedule)
    if interruption == "pause_during_review":
        async def late_result(_project, **kwargs):
            with Session(session.get_bind()) as other:
                commands = ProjectService(other)
                await commands.pause_project(project.id)
                await commands.resume_project(project.id)
            return reviewer.return_value
        reviewer.side_effect = late_result
    report = engine._review_delivered_report(
        project, turn_id="tables", title="表格", content="已完成主表，附表尚未整理",
        user_request=request, history_round_id=round_id, review_id=job.id,
    )
    if interruption == "pause_during_review":
        await report
        reviewer.assert_awaited_once()
        schedule.assert_not_called()
        assert job.status == "completed" and not job.continue_execution
        assert not service.list_recoverable_project_owner_reviews()
        assert session.exec(select(ProjectDecision)).one().status == "requires_user"
        return
    if interruption == "before_card":
        monkeypatch.setattr(engine, "_sync_report_owner_review_card", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await report
        schedule.assert_not_called()
    elif interruption == "enqueue_failure":
        with monkeypatch.context() as outage:
            outage.setattr(service, "enqueue_notification", Mock(side_effect=OSError("outbox unavailable")))
            await report
        schedule.assert_not_called()
        assert engine._claim_unfinished_task(project, job.id) is None
    elif interruption == "failed_delivery":
        bridge = SimpleNamespace(update_card=AsyncMock(side_effect=httpx.ReadTimeout("offline")))
        with monkeypatch.context() as offline:
            offline.setattr(engine, "feishu_bridge", bridge)
            await report
        bridge.update_card.assert_awaited_once()
        schedule.assert_called_once()
    else:
        await report
        schedule.assert_called_once()
    assert not session.exec(select(ProjectDecision)).all()
    assert job.continue_execution and job.status == "completed"
    assert service.list_recoverable_project_owner_reviews() == [job]
    if interruption == "pause":
        await service.pause_project(project.id)
        await service.resume_project(project.id)
    elif interruption == "disabled":
        service.set_project_owner_enabled(project.id, False)
        service.set_project_owner_enabled(project.id, True)
    elif interruption == "switch":
        engine.store.set_native_thread(project.id, "different")
    elif interruption == "new_input":
        service.begin_project_history_round(project.id, user_request="先停一下")
    elif interruption in {"restart", "before_card", "enqueue_failure"}:
        schedule_job = Mock()
        monkeypatch.setattr(root, "_schedule_owner_job", schedule_job)
        with Session(session.get_bind()) as new_session:
            recovered = ProjectService(new_session)
            recovered.cancel_pending_owner_turns()
            new_session.commit()
            [pending] = recovered.list_recoverable_project_owner_reviews()
            root.schedule_project_owner_review(session.get_bind(), engine.runtime, engine.settings, pending.id)
        def check_card(*args, **kwargs):
            notice = session.exec(select(NotificationOutbox).where(
                NotificationOutbox.dedupe_key == root._owner_card_key(job),
            )).one()
            assert notice.payload["update_message_id"] == "original-report"
            assert "已安排续做" in str(notice.payload["card"])
        schedule.side_effect = check_card
        if interruption == "enqueue_failure":
            with monkeypatch.context() as outage:
                outage.setattr(ProjectService, "enqueue_notification", Mock(side_effect=OSError("still down")))
                await schedule_job.call_args.args[1]()
            schedule.assert_not_called()
            assert service.list_recoverable_project_owner_reviews() == [job]
        await schedule_job.call_args.args[1]()
        assert schedule.call_count == (2 if interruption == "restart" else 1)
    runtime = SimpleNamespace(thread_id=None, create_thread=AsyncMock(), close=AsyncMock())
    async def resume(thread_id):
        if interruption == "input_in_resume":
            assert not await engine.steer(project.id, "只做新任务")
            root._persist_queued_request(session.get_bind(), project.id, "只做新任务", "human", datetime.utcnow())
            with Session(session.get_bind()) as other:
                recover_interrupted_native_turns(other)
                assert other.get(Project, project.id).context["queued_user_request_ts"]
                saved = root.RootSessionStore(other).ensure(project.id)
                assert (saved.last_request_origin, saved.last_user_request) == ("human", "只做新任务")
                assert not saved.restart_recovery_pending
        if interruption == "pause_in_resume":
            with Session(session.get_bind()) as other:
                commands = ProjectService(other)
                await commands.pause_project(project.id)
                await commands.resume_project(project.id)
        if interruption in {"writer", "after_claim"}:
            raise root.ProjectLeadRuntimeError("already has an active writer")
        runtime.thread_id = thread_id
    runtime.resume_thread = AsyncMock(side_effect=resume)
    run = runtime.run_turn = AsyncMock(return_value=root.TurnResult("thread", "continued", "completed", None, ()))
    monkeypatch.setattr(engine.lead_runtime_registry, "create", Mock(return_value=runtime))
    settings = AsyncMock()
    monkeypatch.setattr(engine, "_apply_turn_settings", settings)
    for args, kwargs in schedule.call_args_list:
        assert kwargs["request_origin"] == "task_continuation"
        if interruption == "pause_before_restart":
            begin = engine.store.begin_turn
            def crash_before_resume(*pos, **kw):
                begin(*pos, **kw)
                raise asyncio.CancelledError
            monkeypatch.setattr(engine.store, "begin_turn", crash_before_resume)
            with pytest.raises(asyncio.CancelledError):
                await engine.run(*args[3:], **kwargs)
            with Session(session.get_bind()) as other:
                commands = ProjectService(other)
                await commands.pause_project(project.id)
                await commands.resume_project(project.id)
                recover_interrupted_native_turns(other)
                store = root.RootSessionStore(other)
                assert store.get_restart_recovery(project.id) is None
                assert not store.ensure(project.id).active_history_round_id
                assert not store.ensure(project.id).restart_recovery_pending
            run.assert_not_awaited()
            return
        if interruption in {"writer", "after_claim"}:
            transfer = AsyncMock(return_value=False)
            monkeypatch.setattr(engine, "_switch_interrupted", transfer)
            if interruption == "after_claim":
                begin = engine.store.begin_turn
                def crash(*pos, **kw):
                    begin(*pos, **kw)
                    raise asyncio.CancelledError
                with monkeypatch.context() as restart:
                    restart.setattr(engine.store, "begin_turn", crash)
                    for _ in range(2):
                        with pytest.raises(asyncio.CancelledError):
                            await engine.run(*args[3:], **kwargs)
                        assert recover_interrupted_native_turns(session) == [project.id]
                        thread, saved, origin, _ = engine.store.get_restart_recovery(project.id)
                        assert (thread, origin) == ("thread", "task_continuation")
                        assert request in saved and "额外生成图表" not in saved
                        args = (*args[:3], project.id, saved)
                        kwargs = dict(request_origin="system_recovery", recovery_thread_id=thread)
            with pytest.raises(root.ProjectLeadRuntimeError, match="active writer"):
                await engine.run(*args[3:], **kwargs)
            transfer.assert_not_awaited()
            runtime.resume_thread.assert_awaited_once_with("thread")
            assert engine.store.ensure(project.id).native_thread_id == "thread"
        else:
            await engine.run(*args[3:], **kwargs)
    settings.assert_not_awaited()
    runtime.create_thread.assert_not_awaited()
    reviewer.assert_awaited_once()
    assert not service.list_recoverable_project_owner_reviews()
    if interruption == "input_in_resume":
        runtime.resume_thread.assert_awaited_once_with("thread")
        run.assert_not_awaited()
        assert engine.store.ensure(project.id).last_user_request == "只做新任务"
        assert service.require_project(project.id).context["queued_user_request_ts"]
        return
    if interruption not in {"pause", "disabled", "switch", "new_input", "writer", "after_claim", "pause_in_resume"}:
        run.assert_awaited_once()
        runtime.resume_thread.assert_awaited_once_with("thread")
        trigger = run.await_args.args[0]
        assert request in trigger and "额外生成图表" not in trigger and "用户已" not in trigger
        latest = service.get_project_history_rounds(project.id, newest_first=True, limit=1)[0]
        assert latest.request_origin == "task_continuation"
        assert latest.user_instructions[0]["reply_to"]["subject_ref"] == ref
        if interruption == "steer_after_claim":
            service.append_project_history_instruction(latest.id, "先停下")
        elif interruption == "switch_after_claim":
            engine.store.set_native_thread(project.id, "replacement")
        elif interruption in {"pause_after_claim", "pause_resume_after_claim"}:
            await service.pause_project(project.id)
            if interruption == "pause_resume_after_claim":
                await service.resume_project(project.id)
        elif interruption == "new_input_after_claim":
            service.begin_project_history_round(project.id, user_request="先做别的")
    else:
        run.assert_not_awaited()
        if interruption == "pause_in_resume":
            runtime.resume_thread.assert_awaited_once_with("thread")

    # The drain may run in a different process after the turn has started.
    with Session(session.get_bind()) as drain:
        notice = drain.exec(root._task_notice(job)).one()
        item = drain.get(NotificationOutbox, notice)
        if interruption == "failed_delivery":
            assert item.status == "failed"
        bridge = SimpleNamespace(update_card=AsyncMock())
        if interruption in {"pause", "disabled", "switch", "new_input", "steer_after_claim",
                            "switch_after_claim", "pause_after_claim", "pause_resume_after_claim",
                            "new_input_after_claim", "pause_in_resume"}:
            assert await retry_notification(ProjectService(drain), bridge, item) is None
            bridge.update_card.assert_not_awaited()
        else:
            for _ in range(2):
                assert await retry_notification(ProjectService(drain), bridge, item) == "original-report"
            bridge.update_card.assert_awaited_once()
            assert "已安排续做" in str(bridge.update_card.await_args.args[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [False, True])
async def test_claude_automatic_input_checks_inside_sdk_write_lock(root_context, tmp_path, pause):
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    from mac_system.agents.claude_runtime import ClaudeCodeThread

    session, engine = root_context
    project = engine.service.require_project("proj-root")
    since = datetime.utcnow()
    runtime = ClaudeCodeThread(claude_bin="claude", cwd=tmp_path, tools=[])
    runtime.thread_id = "thread"
    client = runtime._client = ClaudeSDKClient()
    client._query = object()
    transport = client._transport = SubprocessCLITransport("", ClaudeAgentOptions())
    stdin = transport._stdin_stream = SimpleNamespace(send=AsyncMock())
    transport._ready = True
    entered = asyncio.Event()
    write = transport.write
    async def waiting(data):
        entered.set()
        await write(data)
    transport.write = waiting
    def authorize():
        assert transport._write_lock.locked()
        session.refresh(project)
        if not engine.service.owner_task_active(project, since):
            raise root.TurnSuperseded()
    runtime.before_turn_start = authorize
    async with transport._write_lock:
        turn = asyncio.create_task(runtime._start_input("原任务"))
        await asyncio.wait_for(entered.wait(), 3)
        assert runtime.before_turn_start is authorize
        if pause:
            with Session(session.get_bind()) as other:
                service = ProjectService(other)
                await service.pause_project(project.id)
                await service.resume_project(project.id)
    if pause:
        with pytest.raises(root.TurnSuperseded):
            await asyncio.wait_for(turn, 3)
        stdin.send.assert_not_awaited()
        assert not runtime._pending_inputs
    else:
        await asyncio.wait_for(turn, 3)
        stdin.send.assert_awaited_once()
    assert runtime.before_turn_start is None and transport._stdin_stream is stdin


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pause", "message"])
async def test_automatic_request_cancelled_at_native_write_lock(root_context, monkeypatch, tmp_path, change):
    session, engine = root_context
    project = engine.service.require_project("proj-root")
    row = engine.store.set_native_thread(project.id, "thread")
    session.add(ProjectOwnerReview(
        id="source", project_id=project.id, request_item_id="source",
        status="completed", outcome="advise", continue_execution=True,
        input_payload={"claimed_task": {"source_ref": "source:instruction:1",
                                        "binding": engine.service.task_binding(project, row)}},
    ))
    engine.store.begin_turn(project.id, user_request="旧续办", request_origin="task_continuation")
    recover_interrupted_native_turns(session)
    runtime = CodexAppServerThread(codex_bin="codex", cwd=tmp_path, tools=[])
    runtime.thread_id = "thread"
    runtime.close = AsyncMock()
    stdin = SimpleNamespace(write=Mock(side_effect=AssertionError("old prompt written")), drain=AsyncMock())
    runtime._process = SimpleNamespace(stdin=stdin)
    monkeypatch.setattr(engine.lead_runtime_registry, "create", Mock(return_value=runtime))
    entered = asyncio.Event()
    send = runtime._send
    async def waiting(message):
        assert message["method"] == "turn/start"
        entered.set()
        await send(message)
    monkeypatch.setattr(runtime, "_send", waiting)
    async with runtime._write_lock:
        turn = asyncio.create_task(engine.run(project.id, "旧续办", request_origin="system_recovery",
                                              recovery_thread_id="thread"))
        await asyncio.wait_for(entered.wait(), 3)
        if change == "message":
            assert not await engine.steer(project.id, "先做新任务")
            root._persist_queued_request(session.get_bind(), project.id, "先做新任务", "human", datetime.utcnow())
        else:
            with Session(session.get_bind()) as other:
                service = ProjectService(other)
                await service.pause_project(project.id)
                await service.resume_project(project.id)
    assert (await asyncio.wait_for(turn, 3)).status == "interrupted"
    stdin.write.assert_not_called()
    assert not runtime._pending
    if change == "message":
        assert engine.store.ensure(project.id).last_user_request == "先做新任务"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["direct", "queued", "choice"])
async def test_human_input_replaces_automatic_recovery_without_inheriting_it(root_context, monkeypatch, kind):
    session, engine = root_context
    project = engine.service.require_project("proj-root")
    row = engine.store.set_native_thread(project.id, "thread")
    session.add(ProjectOwnerReview(
        id="source", project_id=project.id, request_item_id="source",
        status="completed", outcome="advise", continue_execution=True,
        input_payload={"claimed_task": {"source_ref": "source:instruction:1",
                                        "binding": engine.service.task_binding(project, row)}},
    ))
    engine.store.begin_turn(project.id, user_request="旧续办", request_origin="task_continuation")
    recover_interrupted_native_turns(session)
    assert engine.store.get_restart_recovery(project.id)[1] == "旧续办"
    if kind == "choice":
        choice = engine.service.create_project_decision(
            project.id, request_item_id="report:new", native_turn_id="new", question="做什么？",
            options=[{"label": "新指令", "action": "execute"}], decision="新指令", rationale="", impact="",
            reversible=True, confidence="high", answer_payload={}, context_refs=[], actor_model="owner",
            status="requires_user", decision_type="advice",
        )
        engine.service.claim_owner_choice(choice.id, "新指令", "user", "feishu", execution_request="新指令")
        recover_interrupted_native_turns(session)
        assert engine.store.get_restart_recovery(project.id) == ("thread", "新指令", "human", choice.id)
        return
    if kind == "queued":
        assert engine.store.pend_queued_request(project.id, "新指令")
        assert not engine.store.get_restart_recovery(project.id)
    run = AsyncMock(return_value=(SimpleNamespace(thread_id="thread"),
                                  root.TurnResult("thread", "new", "completed", None, ())))
    monkeypatch.setattr(engine, "_run_with_failover", run)
    await engine.run(project.id, "新指令")
    assert run.await_args.args[1] == "新指令"
    assert engine.store.ensure(project.id).last_request_origin == "human"
    assert engine.store.ensure(project.id).last_user_request == "新指令"


@pytest.mark.asyncio
async def test_stale_unqueued_remainders_cannot_hide_ordinary_reviews(root_context, monkeypatch):
    session, engine = root_context
    project = engine.service.require_project("proj-root")
    engine.store.set_native_thread(project.id, "changed")
    for n in range(100):
        session.add(ProjectOwnerReview(
            id=f"old-{n}", project_id=project.id, request_item_id=f"report:{n}",
            outcome="advise", status="completed", continue_execution=True,
            input_payload={"pending_task": {"source_ref": "old:instruction:1", "binding": ["old"]}},
        ))
    session.commit()
    current = engine.service.ensure_project_owner_review_job(
        project.id, request_item_id="report:new", native_turn_id="new", title="进度",
        content="已整理", user_request="整理",
    )
    jobs = engine.service.list_recoverable_project_owner_reviews()
    assert len(jobs) == 101 and jobs[-1].id == current.id
    scheduled = Mock()
    monkeypatch.setattr(root, "_schedule_owner_job", scheduled)
    monkeypatch.setattr(root, "schedule_root_turn", Mock(side_effect=AssertionError))
    for job in jobs[:-1]:
        root.schedule_project_owner_review(session.get_bind(), engine.runtime, engine.settings, job.id)
        await scheduled.call_args.args[1]()
    assert engine.service.list_recoverable_project_owner_reviews() == [current]
    assert not session.exec(select(NotificationOutbox)).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_enqueue,outcome", [(False, "decide"), (True, "decide"), (True, "advise")])
async def test_review_and_choice_are_atomic_without_dispatch(root_context, monkeypatch, after_enqueue, outcome):
    session, engine = root_context
    service = engine.service
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "chat"
    engine.store.ensure(project.id)
    review_id = service.ensure_project_owner_review_job(
        project.id, request_item_id="report:turn", native_turn_id="turn", title="结果",
        content="10 份草稿已完成", user_request="检查现有结果",
    ).id
    service.mark_project_owner_review_running(review_id)
    model = AsyncMock(return_value=root.ProjectOwnerResult(
        outcome=outcome, decision="建议校准标准", rationale="已有 10 份草稿", impact="统一口径",
        reversible=True, confidence="high", answers={}, context_refs=(), continue_execution=outcome == "decide",
        user_options=({"label": "开始校准", "description": "仅校准现有样本", "action": "execute"},),
    ))
    monkeypatch.setattr(root.ProjectOwner, "review_report", model)
    schedule = Mock()
    monkeypatch.setattr(root, "schedule_root_turn", schedule)
    if after_enqueue:
        monkeypatch.setattr(engine, "_send_owner_choice", AsyncMock(side_effect=asyncio.CancelledError))
    else:
        monkeypatch.setattr(service, "enqueue_notification", Mock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await engine._review_delivered_report(
            project, turn_id="turn", title="结果", content="10 份草稿已完成", review_id=review_id,
        )
    session.rollback()
    review = session.get(ProjectOwnerReview, review_id)
    advice = session.exec(select(ProjectDecision)).one_or_none()
    choice = session.exec(select(NotificationOutbox)).one_or_none()
    assert bool(advice) == bool(choice) == after_enqueue
    if not after_enqueue:
        assert review.status == "running"
        assert service.list_recoverable_project_owner_reviews() == [review]
        return
    assert review.status == "completed" and not review.continue_execution
    assert advice.status == "requires_user" and advice.decision_type == "advice"
    assert "pending_owner_turn" not in advice.answer_payload
    assert choice.intent_type == "advice" and choice.status == "pending"
    delivered = {}

    async def accept(recipient, card, *, receive_id_type, delivery_uuid):
        assert delivery_uuid
        return delivered.setdefault(delivery_uuid, "options")

    bridge = Mock(spec=FeishuBridge)
    bridge._send_interactive = AsyncMock(side_effect=accept)
    with Session(session.get_bind()) as restarted:
        recovered = ProjectService(restarted)
        options = restarted.get(NotificationOutbox, choice.id)
        with monkeypatch.context() as crash:
            crash.setattr(recovered, "upsert_card_projection", Mock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await retry_notification(recovered, bridge, options)
        restarted.rollback()
        assert options.status == "sending" and not options.provider_message_id
        assert not restarted.get(ProjectDecision, advice.id).card_message_id
    with Session(session.get_bind()) as restarted:
        recovered = ProjectService(restarted)
        assert recovered.recover_inflight_notifications()["retryable_updates"] == 1
        options = restarted.get(NotificationOutbox, choice.id)
        assert await retry_notification(recovered, bridge, options) == "options"
        assert await retry_notification(recovered, bridge, options) == "options"
        assert "执行 · 开始校准" in str(bridge._send_interactive.await_args.args[1])
        assert bridge._send_interactive.await_count == 2
        assert list(delivered.values()) == ["options"]
        assert restarted.get(ProjectDecision, advice.id).card_message_id == "options"
        assert recovered.claim_owner_choice(advice.id, "开始校准", "user", "feishu", message_id="options")
        assert not recovered.claim_owner_choice(advice.id, "开始校准", "user", "feishu", message_id="options")
    model.assert_awaited_once()
    schedule.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["retry", "terminal", "new_card"])
async def test_legacy_decision_delivery_never_releases_a_turn(root_context, monkeypatch, outcome):
    session, engine = root_context
    bind = session.get_bind()
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "chat"
    engine.store.ensure(project.id)
    review = ProjectOwnerReview(
        id="review", project_id=project.id, request_item_id="report:turn",
        native_turn_id="turn", decision="继续原任务", outcome="decide",
        rationale="核对剩余的交付项", impact="只做剩余部分", authority_refs=["human:current"],
        actor_model="owner-fixture", actor_usage={"input_tokens": 237, "output_tokens": 10},
        status="completed", continue_execution=True,
        input_payload={"report_card": {
            "message_id": "old-report", "projection_key": "report:turn",
            "title": "[demo] 本轮结果", "content": "本轮报告正文", "page": 2, "total": 2,
            "plain_report": True,
        }},
    )
    session.add(review)
    session.commit()
    decision = engine.service.create_project_decision(
        project.id, request_item_id=review.request_item_id, native_turn_id="turn",
        question="本轮决定", options=[], decision=review.decision, rationale="", impact="",
        reversible=True, confidence="high", answer_payload={}, context_refs=[], actor_model=None,
        decision_type="governance", execution_status="active", status="pending_delivery",
    )
    decision.answer_payload = {"pending_owner_turn": {
        "review_id": review.id, "receipt_key": root._owner_card_key(review), "trigger": "继续",
    }}
    session.commit()
    bridge = SimpleNamespace(update_card=AsyncMock(side_effect=httpx.ReadTimeout("lost reply")))
    engine.feishu_bridge = bridge
    schedule = Mock()
    monkeypatch.setattr(root, "schedule_root_turn", schedule)
    await engine._sync_report_owner_review_card(project, review, decision=decision)
    schedule.assert_not_called()
    session.expire_all()
    assert decision.status == "pending_delivery"
    notice = session.exec(select(NotificationOutbox)).one()
    assert notice.status == "failed" and not notice.provider_message_id
    if outcome == "terminal":
        engine.service.finish_notification(notice.id, error="denied", retryable=False)
        engine.service.settle_undeliverable_root_reports()
        assert decision.status == "delivery_failed"
        schedule.assert_not_called()
        return
    bridge.update_card.side_effect = None
    expected_receipt = "old-report"
    if outcome == "new_card":
        bridge._send_interactive = AsyncMock(side_effect=["later", "new-decision"])
        await deliver_card(
            engine.service, bridge, project_id=project.id, dedupe_key="later-event",
            recipient_id="chat", recipient_type="chat_id", intent_type="report", card={"body": {}},
        )
        expected_receipt = "new-decision"
    with Session(bind) as other:
        service = ProjectService(other)
        retry = other.get(NotificationOutbox, notice.id)
        assert await retry_notification(service, bridge, retry) == expected_receipt
        assert await retry_notification(service, bridge, retry) == expected_receipt
        if outcome == "new_card":
            assert bridge._send_interactive.await_count == 2
            assert bridge.update_card.await_count == 1
            card = bridge._send_interactive.await_args.args[1]
            assert card["header"]["title"]["content"] == "[demo] 本轮结果（2/2）"
            first = card["body"]["elements"][0]
            assert first["tag"] == "div" and first["text"]["content"] == "本轮报告正文"
            sent_card = str(card)
            for field in ("继续原任务", "核对剩余的交付项", "只做剩余部分", "human:current",
                          "owner-fixture", "237", "Owner 判断依据", "Agent 与用量详情"):
                assert field in sent_card
        else:
            assert bridge.update_card.await_count == 2
        assert not main._outbox_accounts(other).get(project.bot_account_id)
        assert service.cancel_pending_owner_turns() == 1
        other.commit()
    session.expire_all()
    assert decision.status == "superseded"
    root.schedule_project_owner_review(bind, engine.runtime, engine.settings, review.id)
    schedule.assert_not_called()
    assert session.get(ProjectOwnerReview, review.id).status == "completed"


@pytest.mark.asyncio
async def test_context_hint_stays_on_original_when_schema_requires_repost(root_context):
    _, engine = root_context
    req = httpx.Request("PATCH", "https://example.invalid")
    conflict = httpx.HTTPStatusError(
        "schema", request=req, response=httpx.Response(400, json={"code": 200830}, request=req),
    )
    bridge = SimpleNamespace(
        _send_interactive=AsyncMock(return_value="replacement"),
        update_card=AsyncMock(side_effect=conflict),
    )
    await deliver_card(
        engine.service, bridge, project_id="proj-root", dedupe_key="review-with-hint",
        recipient_id="chat", recipient_type="chat_id", intent_type="report",
        card=root.build_content_card("结果", "保留正文"), update_message_id="original",
        update_hint="当前会话约 61K tokens",
    )
    assert "61K" in str(bridge.update_card.await_args.args[1])
    replacement = str(bridge._send_interactive.await_args.args[1])
    assert "保留正文" in replacement and "61K" not in replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["hint", "retry", "failed_review", "new_request"])
async def test_owner_conclusion_stays_on_report_after_context_hint(root_context, case):
    session, engine = root_context
    project = session.get(Project, "proj-root")
    project.feishu_chat_id = "chat"
    engine.store.ensure(project.id)
    bridge = SimpleNamespace(
        _send_interactive=AsyncMock(side_effect=["report", "hint", "combined"]),
        update_card=AsyncMock(side_effect=httpx.ReadTimeout("lost reply")),
    )
    service = engine.service
    await deliver_card(
        service, bridge, project_id=project.id, dedupe_key="report:turn",
        recipient_id="chat", recipient_type="chat_id", intent_type="report", card={"body": {}},
    )
    review = ProjectOwnerReview(
        id="review", project_id=project.id, request_item_id="report:turn", native_turn_id="turn",
        status="failed" if case == "failed_review" else "completed", last_error="审阅超时",
        outcome="decide", decision="保留本轮成果", continue_execution=False,
        input_payload={"report_card": {
            "message_id": "report", "projection_key": "report:turn",
            "title": "本轮结果", "content": "原汇报正文", "context_hint": "当前会话约 61K tokens",
        }},
    )
    session.add(review)
    session.commit()
    if case != "hint":
        await engine._deliver_owner_review_status(service, bridge, project, review)
        bridge.update_card.assert_awaited_once()
        assert "61K" in str(bridge.update_card.await_args.args[1])
    await deliver_card(
        service, bridge, project_id=project.id, dedupe_key="hint",
        recipient_id="chat", recipient_type="chat_id", intent_type="progress",
        subject_type="context_hint", card={"body": {}},
    )
    if case == "hint":
        await engine._deliver_owner_review_status(service, bridge, project, review)
        bridge.update_card.assert_not_awaited()
    notice = session.exec(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == root._owner_card_key(review),
    )).one()
    if case == "new_request":
        service.begin_project_history_round(project.id, user_request="先暂停")
        assert await retry_notification(service, bridge, notice) is None
        assert bridge._send_interactive.await_count == 2
        assert notice.status == "terminal_failed"
        return
    assert await retry_notification(service, bridge, notice) == "combined"
    assert await retry_notification(service, bridge, notice) == "combined"
    assert bridge._send_interactive.await_count == 3
    assert service.get_card_projection("report:turn").provider_message_id == "report"
    card = bridge._send_interactive.await_args.args[1]
    assert card["header"]["title"]["content"] == "本轮结果"
    assert "61K" not in str(card)
    first, *rest = card["body"]["elements"]
    assert first["content"] == "原汇报正文"
    assert ("审阅超时" if case == "failed_review" else "保留本轮成果") in str(rest)


@pytest.mark.asyncio
async def test_busy_account_does_not_hide_or_block_another_account(root_context, monkeypatch):
    session, engine = root_context
    bind = session.get_bind()
    for i in range(22):
        row = engine.service.enqueue_notification(
            dedupe_key=f"card-{i}", recipient_id="room", recipient_type="chat_id", intent_type="report",
            bot_account_id="slow" if i < 21 else "fast", payload={"card": {"id": i}},
        )
        row.updated_at = datetime.utcnow() - timedelta(minutes=3, seconds=22-i)
        session.add(row)
    session.commit()
    @contextmanager
    def scope():
        with Session(bind) as other:
            yield other

    started, done = asyncio.Event(), asyncio.Event()
    calls = []
    async def retry(service, bridge, notice):
        calls.append((notice.bot_account_id, service.session))
        if notice.bot_account_id == "slow":
            started.set()
            await asyncio.Event().wait()
        await started.wait()
        service.finish_notification(notice.id, provider_message_id="receipt")
        done.set()

    sleep = asyncio.sleep
    async def tick(_):
        await sleep(0.001)
    monkeypatch.setattr(main.asyncio, "sleep", tick)
    monkeypatch.setattr(main, "session_scope", scope)
    monkeypatch.setattr(main, "get_feishu_bot_accounts", lambda _: {"slow": 1, "fast": 2})
    monkeypatch.setattr(main, "create_feishu_bridge", lambda *_: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(main, "retry_notification", retry)
    drain = asyncio.create_task(main._drain_notification_outbox(bind, engine.runtime, engine.settings))
    try:
        await asyncio.wait_for(done.wait(), 2)
        await sleep(0.03)
        assert sorted(k for k, _ in calls) == ["fast", "slow"]
        assert calls[0][1] is not calls[1][1]
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
