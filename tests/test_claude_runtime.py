import asyncio
from types import SimpleNamespace

import pytest
from claude_agent_sdk import (
    AssistantMessage, PermissionResultAllow, PermissionResultDeny, PermissionUpdate,
    ResultMessage, SystemMessage, TextBlock, ThinkingBlock,
    ToolResultBlock, ToolUseBlock, UserMessage,
)

from mac_system.agents import claude_runtime
from mac_system.agents.claude_runtime import ClaudeCodeThread
from mac_system.agents.approval_adapter import ApprovalRequest, UserInputRequest
from mac_system.agents.root_runtime import DynamicTool, ProjectLeadRuntimeError


class FakeClient:
    def __init__(self, options):
        self.options = options
        self.messages = asyncio.Queue()
        self.inputs = []
        self.disconnected = False

    @property
    def session_id(self):
        return self.options.session_id or self.options.resume

    async def connect(self):
        self.feed(SystemMessage('init', {'session_id': self.session_id, 'model': 'native-model'}))

    async def receive_messages(self):
        while True:
            yield await self.messages.get()

    async def query(self, prompt, session_id):
        assert session_id == self.session_id
        async for message in prompt:
            self.inputs.append(message)

    def feed(self, *messages):
        for message in messages:
            self.messages.put_nowait(message)

    def acknowledge(self, index=0):
        message = self.inputs[index]
        self.feed(UserMessage(message['message']['content'], uuid=message['uuid'],
                              origin={'kind': 'human'}))

    def result(self, text='done', **kwargs):
        self.feed(ResultMessage(
            subtype=kwargs.pop('subtype', 'success'), duration_ms=1, duration_api_ms=1,
            is_error=kwargs.pop('is_error', False), num_turns=1,
            session_id=self.session_id, result=text, **kwargs))

    def idle(self):
        self.feed(SystemMessage('session_state_changed', {'state': 'idle'}))

    async def interrupt(self):
        self.result('', terminal_reason='aborted_tools')
        self.idle()

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
async def runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_runtime, 'ClaudeSDKClient', FakeClient)
    monkeypatch.setattr(claude_runtime, '_IDLE_GRACE_SECONDS', 0.01)
    adapter = ClaudeCodeThread(claude_bin='claude', cwd=tmp_path, tools=[],
                               silence_timeout_seconds=0.1)
    await adapter.create_thread()
    yield adapter
    await adapter.close()


async def start(runtime):
    client = runtime._client
    before = len(client.inputs)
    task = asyncio.create_task(runtime.run_turn('hello'))
    async def wait_for_input():
        while len(client.inputs) == before:
            await asyncio.sleep(0)
    await asyncio.wait_for(wait_for_input(), 1)
    client.acknowledge(before)
    return task, client


async def test_native_session_options_resume_and_binding(runtime, tmp_path, monkeypatch):
    options = runtime._client.options
    assert options.session_id == runtime.thread_id and options.resume is None
    assert options.permission_mode == 'default'
    assert options.setting_sources == ['user', 'project', 'local']
    assert options.system_prompt == {'type': 'preset', 'preset': 'claude_code'}
    assert not options.fallback_model and not options.continue_conversation
    monkeypatch.setenv('VIRTUAL_ENV', '/host/venv')
    monkeypatch.setenv('PATH', '/host/venv/bin:/usr/bin')
    restored = ClaudeCodeThread(claude_bin='claude', cwd=tmp_path, tools=[])
    await restored.resume_thread(runtime.thread_id)
    try:
        assert restored._client.options.resume == runtime.thread_id
        assert restored._client.options.session_id is None
        assert restored._client.options.env['VIRTUAL_ENV'] == ''
        assert restored._client.options.env['PATH'] == '/usr/bin'
    finally:
        await restored.close()


async def test_owner_isolated_options_disable_builtins_and_append_instructions(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(claude_runtime, 'ClaudeSDKClient', FakeClient)
    adapter = ClaudeCodeThread(
        claude_bin='claude', cwd=tmp_path, tools=[],
        append_system_prompt='OWNER RULES', builtin_tools=[],
        strict_mcp_config=True, setting_sources=[],
    )
    await adapter.create_thread()
    try:
        options = adapter._client.options
        assert options.tools == []
        assert options.strict_mcp_config is True
        assert options.setting_sources == []
        assert options.system_prompt == {
            'type': 'preset', 'preset': 'claude_code', 'append': 'OWNER RULES'}
    finally:
        await adapter.close()


async def test_public_progress_tools_final_and_hidden_content(runtime):
    task, client = await start(runtime)
    client.feed(
        SystemMessage('compact_boundary', {'summary': 'PRIVATE'}),
        AssistantMessage([TextBlock('Checking files'),
                          ThinkingBlock('PRIVATE', 'signature'),
                          ToolUseBlock('read', 'Read', {'file_path': 'PRIVATE'})], 'model'),
        AssistantMessage([TextBlock('PRIVATE child')], 'model', parent_tool_use_id='child'),
        UserMessage([ToolResultBlock('read', 'PRIVATE file content')]),
        AssistantMessage([TextBlock('done')], 'model'),
    )
    client.result()
    client.idle()
    result = await task
    assert result.status == 'completed' and result.final_message == 'done'
    assert 'PRIVATE' not in repr(result)
    compact = [e for e in result.events if e.payload.get('item', {}).get('type') == 'contextCompaction']
    assert [e.kind for e in compact] == ['item/completed']
    assert set(compact[0].payload['item']) == {'id', 'type'}
    messages = [e.payload['item'] for e in result.events if e.kind == 'item/completed'
                and e.payload['item']['type'] == 'agentMessage']
    assert [(m['phase'], m['text']) for m in messages] == [
        ('commentary', 'Checking files'), ('final_answer', 'done')]
    # Next turn remains in the native session; it does not replay old input.
    task, client = await start(runtime)
    client.result('second')
    client.idle()
    assert (await task).final_message == 'second'
    assert len(client.inputs) == 2


async def test_native_result_finishes_without_idle_and_session_can_continue(runtime):
    task, client = await start(runtime)
    client.feed(
        SystemMessage('session_state_changed', {'state': 'running'}),
        AssistantMessage([TextBlock('done')], 'model'),
    )
    client.result(None, origin={'kind': 'human'}, terminal_reason='completed')
    result = await task
    assert result.status == 'completed' and result.final_message == 'done'
    assert sum(event.kind == 'turn/completed' for event in result.events) == 1
    assert not client.disconnected

    # Delayed idle from the previous result cannot complete the new input.
    client.idle()
    task, next_client = await start(runtime)
    assert next_client is client
    client.result('second')
    client.idle()
    assert (await task).final_message == 'second'


async def test_text_without_native_result_times_out_with_diagnostics(runtime, caplog):
    task, client = await start(runtime)
    client.feed(AssistantMessage([TextBlock('PRIVATE final text')], 'model',
                                 stop_reason='end_turn'))
    client.idle()
    with pytest.raises(ProjectLeadRuntimeError, match='stream stopped responding'):
        await task
    assert client.disconnected
    assert 'native_result=False last_session_state=idle pending_inputs=0' in caplog.text
    assert 'PRIVATE final text' not in caplog.text


async def test_steer_waits_for_latest_input_and_finishes_without_idle(runtime):
    task, client = await start(runtime)
    with pytest.raises(ProjectLeadRuntimeError, match='changed'):
        await runtime.steer('old-turn', 'must not send')
    await runtime.steer(runtime.active_turn_id, 'also do this')
    client.result('first response')
    client.idle()
    # A previous result and idle cannot complete an unacknowledged steer.
    await asyncio.sleep(0.03)
    assert not task.done()
    client.acknowledge(1)
    await asyncio.sleep(0.01)
    assert not task.done()
    client.feed(AssistantMessage([TextBlock('combined response')], 'model'))
    client.feed(SystemMessage('session_state_changed', {'state': 'running'}))
    client.result(None, origin={'kind': 'human'}, terminal_reason='completed')
    assert (await task).final_message == 'combined response'
    assert not client.disconnected
    assert client.inputs[1]['message']['content'] == 'also do this'


async def test_empty_steer_result_does_not_reuse_previous_text(runtime):
    task, client = await start(runtime)
    client.feed(AssistantMessage([TextBlock('previous answer')], 'model'))
    await runtime.steer(runtime.active_turn_id, 'also do this')
    client.acknowledge(1)
    client.result(None, origin={'kind': 'human'}, terminal_reason='completed')
    result = await task
    assert result.status == 'failed' and result.final_message is None


async def test_background_result_does_not_complete_human_turn(runtime):
    task, client = await start(runtime)
    client.result('PRIVATE background', origin={'kind': 'task-notification'})
    client.idle()
    await asyncio.sleep(0.01)
    assert not task.done()
    client.result('human answer')
    assert (await task).final_message == 'human answer'


async def test_human_result_waits_for_idle_when_background_work_continues(runtime):
    task, client = await start(runtime)
    client.feed(
        SystemMessage('task_started', {'task_type': 'local_agent', 'task_id': 'agent'}),
        AssistantMessage([TextBlock('human answer')], 'model'),
    )
    client.result(None, origin={'kind': 'human'})
    await asyncio.sleep(0.03)
    assert not task.done()

    client.feed(
        UserMessage('Task finished', origin={'kind': 'task-notification'}),
        AssistantMessage([TextBlock('Background update')], 'model'),
    )
    client.result('Background update', origin={'kind': 'task-notification'})
    client.idle()
    assert (await task).final_message == 'human answer'


@pytest.mark.parametrize('kwargs', [
    {'is_error': True, 'errors': ['provider unavailable']},
    {'subtype': 'error_max_turns'},
    {},
])
async def test_empty_or_error_is_not_success(runtime, kwargs):
    task, client = await start(runtime)
    client.result('', **kwargs)
    client.idle()
    result = await task
    assert result.status == 'failed' and result.final_message is None


async def test_interrupt_and_closed_transport(runtime):
    task, client = await start(runtime)
    await runtime.steer(runtime.active_turn_id, 'unacknowledged')
    assert await runtime.interrupt(runtime.active_turn_id)
    assert (await task).status == 'interrupted'
    task, client = await start(runtime)
    client.feed(ProjectLeadRuntimeError('transport dropped'))
    with pytest.raises(ProjectLeadRuntimeError, match='transport dropped'):
        await task
    assert client.disconnected


@pytest.mark.parametrize("reason", ["aborted_tools", "aborted_streaming"])
async def test_interrupt_without_idle_rejects_late_permissions(runtime, reason):
    task, client = await start(runtime)
    client.feed(AssistantMessage([ToolUseBlock("op", "Bash", {})], "model"))
    runtime.server_request_handler = lambda request: pytest.fail("late approval card")

    async def abort():
        denied = await runtime._permission("Bash", {}, SimpleNamespace(tool_use_id="op"))
        assert isinstance(denied, PermissionResultDeny) and denied.interrupt
        client.result("", terminal_reason=reason)

    client.interrupt = abort
    assert await asyncio.wait_for(runtime.interrupt(runtime.active_turn_id), 1)
    assert (await task).status == "interrupted"
    next_task, client = await start(runtime)
    client.result("next")
    client.idle()
    assert (await next_task).final_message == "next"


@pytest.mark.parametrize("cancel_via_permission", [False, True])
async def test_sdk_abort_ends_turn_even_with_unacknowledged_steer(runtime, cancel_via_permission):
    task, client = await start(runtime)
    await runtime.steer(runtime.active_turn_id, "pending")
    context = SimpleNamespace(tool_use_id="tool", description="operation")
    if cancel_via_permission:
        runtime.server_request_handler = lambda request: {"decision": "cancel"}
        denied = await runtime._permission("Bash", {"command": "pwd"}, context)
        assert isinstance(denied, PermissionResultDeny) and denied.interrupt
        runtime.server_request_handler = lambda request: pytest.fail("late approval")
        assert (await runtime._permission("Bash", {}, context)).interrupt
    client.result("", terminal_reason="aborted_tools")
    assert (await asyncio.wait_for(task, 1)).status == "interrupted"
    assert (await runtime._permission("Bash", {}, context)).interrupt


async def test_native_questions_permissions_and_live_tool_bindings(runtime):
    observed = []
    decision = 'accept'
    async def handler(request):
        observed.append(request)
        if isinstance(request, UserInputRequest):
            return {'answers': {'0': {'answers': ['A', 'B']}}}
        return {'decision': decision}
    runtime.server_request_handler = handler
    task, client = await start(runtime)
    context = SimpleNamespace(tool_use_id='native-tool-id', description='Native request')
    question = {'questions': [{'question': 'Features?', 'header': 'Features',
                              'options': [{'label': 'A', 'description': 'one'},
                                          {'label': 'B', 'description': 'two'}],
                              'multiSelect': True}]}
    answer = await runtime._permission('AskUserQuestion', question, context)
    assert isinstance(answer, PermissionResultAllow)
    assert answer.updated_input['answers'] == {'Features?': 'A, B'}
    assert observed[-1].questions[0]['options'] is None
    assert 'A：one' in observed[-1].questions[0]['question']
    assert isinstance(await runtime._permission('Bash', {'command': 'pwd'}, context),
                      PermissionResultAllow)
    assert isinstance(observed[-1], ApprovalRequest)
    questions, respond = observed[-1].describe(runtime.display_name, None)
    assert 'pwd' in questions[0]['question']
    assert observed[-1].request_key.endswith(':native-tool-id')
    decision = 'decline'
    assert isinstance(await runtime._permission('Write', {'content': 'x'}, context),
                      PermissionResultDeny)
    assert [respond({'approval_decision': o['key']})['decision']
            for o in questions[0]['options']] == ['accept', 'decline', 'cancel']

    calls = []
    def tool_handler(args, tool_context):
        calls.append(tool_context)
        return {'value': args['value']}
    definition = DynamicTool('status', 'status', {'type': 'object'}, tool_handler)
    tool = runtime._mcp_tool(definition)
    runtime.update_bindings(tools=[definition], event_handler=None, server_request_handler=handler)
    response = await tool.handler({'value': 1})
    assert response['content'][0]['text'] == '{"value": 1}'
    assert calls[0].turn_id == runtime.active_turn_id
    assert calls[0].thread_id == runtime.thread_id
    child = asyncio.create_task(asyncio.Event().wait())
    calls[0].track(child)
    client.result()
    client.idle()
    await task
    assert child.cancelled() and not runtime._delegations


@pytest.mark.parametrize("choice", ["允许本次", "本会话允许", "changed_turn"])
async def test_native_session_rule_requires_manual_selection(runtime, choice):
    task, client = await start(runtime)
    rule = {"toolName": "Bash", "ruleContent": "git status"}
    native = {"type": "addRules", "destination": "session", "behavior": "allow", "rules": [rule]}
    update = PermissionUpdate.from_dict(native)
    context = SimpleNamespace(tool_use_id="id", description="cmd", suggestions=[update])
    turn = runtime.active_turn_id

    async def handler(request):
        questions, build = request.describe("Claude Code", None)
        options = questions[0]["options"]
        assert options[1]["key"] == "本会话允许"
        assert "Bash(git status)" in options[1]["description"]
        assert request.automatic({"session": {"decision": "acceptForSession"},
                                  "once": {"decision": "accept"}}) == "once"
        assert not request.matches_grant({"decision": "acceptForSession"})
        update.destination = "userSettings"
        if choice == "changed_turn":
            runtime.active_turn_id = "another"
        return build({"approval_decision": "本会话允许" if choice == "changed_turn" else choice})

    runtime.server_request_handler = handler
    answer = await runtime._permission("Bash", {"command": "git status"}, context)
    runtime.active_turn_id = turn
    if choice == "changed_turn":
        assert isinstance(answer, PermissionResultDeny)
    elif choice == "本会话允许":
        assert [u.to_dict() for u in answer.updated_permissions] == [native]
    else:
        assert isinstance(answer, PermissionResultAllow) and answer.updated_permissions is None
    client.result()
    client.idle()
    await task


@pytest.mark.parametrize("override", [
    {"destination": "userSettings"}, {"destination": "projectSettings"}, {"destination": "localSettings"},
    {"type": "setMode"}, {"type": "replaceRules"}, {"behavior": "deny"},
    {"rules": [{"toolName": "Write"}]}, {"rules": [{"toolName": "Bash"}, {"toolName": "Edit"}]},
    {"rules": [{"toolName": "Bash", "ruleContent": "x" * 250}]},
])
async def test_unsafe_or_ambiguous_rules_do_not_offer_session(runtime, override):
    task, client = await start(runtime)
    native = {"type": "addRules", "destination": "session", "behavior": "allow",
              "rules": [{"toolName": "Bash", "ruleContent": "pwd"}], **override}
    context = SimpleNamespace(tool_use_id="id", description="cmd", suggestions=[PermissionUpdate.from_dict(native)])

    async def handler(request):
        questions, build = request.describe("Claude Code", None)
        assert "本会话允许" not in str(questions)
        with pytest.raises(ValueError):
            build({"approval_decision": "本会话允许"})
        return {"decision": "acceptForSession"}

    runtime.server_request_handler = handler
    assert isinstance(await runtime._permission("Bash", {"command": "pwd"}, context), PermissionResultDeny)
    client.result()
    client.idle()
    await task


async def test_foreign_session_result_fails_closed(runtime):
    task, client = await start(runtime)
    client.feed(ResultMessage('success', 1, 1, False, 1, 'other-session', result='foreign'))
    with pytest.raises(ProjectLeadRuntimeError, match='another session'):
        await task
    assert client.disconnected
