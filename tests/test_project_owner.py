from mac_system.agents import owner_adapters

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

import mac_system.core.project_owner as project_owner_module
from mac_system.agents import claude_runtime
from mac_system.agents.root_runtime import AgentEvent, TurnResult
from mac_system.config import Settings
from mac_system.core.project_owner import (
    OwnerOutputValidationError,
    ProjectOwner,
    ProjectOwnerRuntimeContext,
    ProjectOwnerRuntimeRegistry,
    _select_relevant_decision_cases,
    _owner_runtime_dir,
    _turn_failure_message,
    _visible_card_text,
    _submitted_links,
    _webpage_text,
    public_project_context,
)
from mac_system.core.project_service import ProjectService
from mac_system.core.root_sessions import RootSessionStore
from mac_system.models import EventLog, Project, ProjectOwnerReview, ProjectUser


@pytest.fixture
def owner_context(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with Session(engine) as session:
        project = Project(
            id="proj-owner",
            name="测试项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
        )
        session.add(project)
        session.commit()
        yield ProjectService(session), project, workspace


def _question(*, secret: bool = False):
    return {
        "question_id": "style",
        "question": "继续使用哪种风格？",
        "options": [
            {"label": "现代简洁", "description": "延续现有设计"},
            {"label": "未来科技", "description": "整体重做"},
        ],
        "sensitivity": "secret" if secret else "internal",
    }


def _submission(**overrides):
    value = {
        "outcome": "decide",
        "decision": "沿用现代简洁风格",
        "rationale": "用户可见的上一轮结果已经采用该风格。",
        "impact": "保持界面一致。",
        "importance": "routine",
        "wrong_choice_cost": "minor",
        "reversible": True,
        "confidence": "high",
        "answers": [{"question_id": "style", "answer": "现代简洁"}],
        "user_options": [],
    }
    value.update(overrides)
    return value


def test_owner_turn_failure_message_preserves_native_provider_error():
    result = TurnResult(
        thread_id="thread-owner",
        turn_id="turn-owner",
        status="failed",
        final_message=None,
        events=(
            AgentEvent(
                kind="turn/completed",
                thread_id="thread-owner",
                turn_id="turn-owner",
                payload={
                    "turn": {
                        "status": "failed",
                        "error": {"message": "model temporarily unavailable"},
                    }
                },
            ),
        ),
    )

    assert _turn_failure_message(result) == "model temporarily unavailable"


def test_owner_link_allowlist_extracts_only_submitted_http_links():
    links = _submitted_links([
        "参考 https://example.com/design。",
        "另一个 http://localhost:8000/path?x=1",
        "不是链接 example.com",
    ])

    assert links == {
        "https://example.com/design",
        "http://localhost:8000/path?x=1",
    }


def test_owner_retrieves_similar_decisions_and_marks_corrections_as_counterexamples():
    cases = [
        {
            "time": "2026-08-01T10:00:00",
            "project_id": "other",
            "question": "界面应该保持简洁还是增加更多装饰？",
            "options": [{"label": "保持简洁", "description": "减少视觉噪声"}],
            "user_choice": "保持简洁",
            "rejected_owner_decision": "增加复杂动画",
            "is_correction": True,
            "source_ref": "decision-corrected",
        },
        {
            "time": "2026-08-02T10:00:00",
            "project_id": "other",
            "question": "数据库选 SQLite 还是 Postgres？",
            "options": [{"label": "SQLite", "description": "本机使用"}],
            "user_choice": "SQLite",
            "rejected_owner_decision": "",
            "is_correction": False,
            "source_ref": "decision-unrelated",
        },
    ]

    selected = _select_relevant_decision_cases(
        cases,
        query="这次界面也要保持简洁，不要增加复杂动画",
        project_id="current",
    )

    assert [item["source_ref"] for item in selected] == ["decision-corrected"]
    assert selected[0]["evidence_role"] == "correction_counterexample"
    assert selected[0]["rejected_owner_decision"] == "增加复杂动画"


def test_owner_webpage_reader_strips_html_and_rejects_binary_content():
    import httpx

    response = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text="<html><style>hidden</style><body><h1>设计原则</h1><p>保持简单</p></body></html>",
    )
    assert _webpage_text(response) == "设计原则 保持简单"

    binary = httpx.Response(
        200,
        headers={"content-type": "image/png"},
        content=b"png",
    )
    with pytest.raises(ValueError, match="文本"):
        _webpage_text(binary)


def test_owner_retrieves_choices_by_their_original_context():
    case = {
        "project_id": "current", "question": "接下来做什么？",
        "options": [{"label": "A", "description": ""}],
        "user_choice": "A", "is_correction": False,
        "source_ref": "context-choice",
        "context": {"rationale": "先保证手机布局可读，不增加动画干扰。"},
    }

    selected = _select_relevant_decision_cases(
        [case], query="手机布局是否清楚可读", project_id="current",
    )

    assert selected[0]["source_ref"] == "context-choice"
    assert selected[0]["evidence_role"] == "historical_choice_example"
    assert selected[0]["context"] == case["context"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_project_id", ["", "some-other-project", "proj-owner"])
async def test_next_owner_review_reads_saved_choice_context(
    owner_context, monkeypatch, tmp_path, pilot_project_id
):
    service, project, _workspace = owner_context
    pilot_enabled = pilot_project_id == project.id
    service.session.add(ProjectUser(project_id=project.id, open_id="ou-choice", role="owner"))
    service.session.commit()
    decision = service.create_project_decision(
        project.id,
        request_item_id="report:layout",
        native_turn_id="turn-layout",
        question="下一步怎么推进？",
        options=[
            {"label": "改善手机布局", "description": "让手机阅读更清楚", "action": "execute"},
            {"label": "增加动画", "description": "增强表现力", "action": "execute"},
        ],
        decision="改善手机布局",
        rationale="用户主要用手机阅读",
        impact="不增加新功能",
        reversible=True,
        confidence="high",
        answer_payload={
            "human_context": [{"text": "先让我选择下一步", "source_ref": "human:1"}],
            "source_report": {"title": "已可用", "content": "手机阅读还不够清楚"},
        },
        context_refs=[],
        actor_model="owner-model",
        decision_type="advice",
    )
    service.update_project_decision(
        decision.id, status="resolved_by_user", user_override="改善手机布局",
        user_choice_actor="ou-choice",
    )
    captured = {}

    class ChoiceOwnerThread:
        def __init__(self, **kwargs):
            self.tools = {tool.name: tool for tool in kwargs["tools"]}
            self.active_model = "owner-model"

        async def create_thread(self):
            return "choice-owner-thread"

        async def run_turn(self, prompt, *, output_schema=None):
            captured["payload"] = project_owner_module.json.loads(prompt.split("数据：\n", 1)[1])
            captured["preferences"] = self.tools["read_user_preferences"].handler({"limit": 10})
            captured["has_evidence_tool"] = "read_owner_evidence" in self.tools
            if captured["has_evidence_tool"]:
                captured["choice_detail"] = self.tools["read_owner_evidence"].handler(
                    {"source_ref": decision.id}
                )
                captured["history_choices"] = self.tools["read_user_authority_history"].handler(
                    {"limit": 1}
                )["human_choices"]
            return TurnResult(
                thread_id="choice-owner-thread", turn_id="choice-owner-turn",
                status="completed", events=(),
                final_message=project_owner_module.json.dumps({
                    "outcome": "advise", "decision": "优先保持手机阅读清楚",
                    "rationale": "历史选择支持先改善阅读体验，而不是增加动画。",
                    "impact": "选择前不继续修改", "reversible": True,
                    "confidence": "medium", "answers": [], "continue_execution": False,
                    "preference_observations": [], "project_policy_observations": [],
                    "user_options": [
                        {"label": "继续改善阅读", "description": "进一步整理信息层级", "action": "execute"},
                        {"label": "保持现状", "description": "保留当前可用结果", "action": "record_only"},
                    ],
                }),
            )

        async def close(self):
            return None

    monkeypatch.setattr(owner_adapters, "CodexAppServerThread", ChoiceOwnerThread)
    settings = Settings(
        PROJECTS_DIR=tmp_path / "projects",
        PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=pilot_project_id,
    )
    result = await ProjectOwner(service, settings).review_report(
        project, title="手机阅读结果", content="手机布局已改善，阅读流程已通过。",
        user_request="手机阅读完成后让我选择下一步",
    )

    assert result.outcome == "advise"
    assert result.continue_execution is False
    case = captured["payload"]["authority"]["relevant_user_decision_cases"][0]
    assert case["evidence_role"] == "historical_choice_example"
    assert case["user_choice"] == "改善手机布局"
    assert case["rejected_owner_decision"] == ""
    assert captured["has_evidence_tool"] == pilot_enabled
    context = case["context"]
    if pilot_enabled:
        assert "source_report" not in context
        assert "human_context" not in context
        assert "rationale" not in context
        assert "impact" not in context
        assert captured["payload"]["authority"]["project_user_choices"] == []
        assert captured["payload"]["authority"]["project_user_choice_count"] == 1
        assert captured["history_choices"][0]["context"] == context
        context = captured["choice_detail"]["choice_context"]
    else:
        assert captured["payload"]["authority"]["project_user_choices"][0]["context"] == context
    assert context["source_report"]["content"] == "手机阅读还不够清楚"
    assert context["human_context"][0]["text"] == "先让我选择下一步"
    assert [option["label"] for option in case["options"]] == ["改善手机布局", "增加动画"]
    assert case["responded_by"] == "ou-choice"
    assert captured["preferences"]["choices"][0]["context"] == case["context"]
    snapshot = service.session.exec(
        select(EventLog).where(EventLog.message == "Project Owner context snapshot")
    ).one()
    assert snapshot.meta["context"] == captured["payload"]
    assert service.get_project_policies(project.id) == []


@pytest.mark.asyncio
async def test_owner_failed_turn_does_not_start_a_second_review(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    attempts = 0

    class FlakyOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner"

        async def run_turn(self, _prompt, *, output_schema=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return TurnResult(
                    thread_id="thread-owner-1",
                    turn_id="turn-owner-1",
                    status="failed",
                    final_message=None,
                    events=(
                        AgentEvent(
                            kind="error",
                            thread_id="thread-owner-1",
                            turn_id="turn-owner-1",
                            payload={"error": {"message": "temporary capacity"}},
                        ),
                    ),
                )
            pytest.fail("failed provider was retried")

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", FlakyOwnerThread
    )

    with pytest.raises(RuntimeError, match="temporary capacity"):
        await ProjectOwner(service, Settings(
            PROJECTS_DIR=tmp_path / "projects", PROJECT_LEAD_FAILOVER_PROVIDER="",
        )).decide(project, [_question()])
    assert attempts == 1


@pytest.mark.asyncio
async def test_owner_report_review_uses_full_execution_budget_not_180s_cap(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    deadlines = []
    original_wait_for = project_owner_module.asyncio.wait_for

    async def record_deadline(coro, *, timeout):
        deadlines.append(timeout)
        return await original_wait_for(coro, timeout=timeout)

    monkeypatch.setattr(project_owner_module.asyncio, "wait_for", record_deadline)

    class DeadlineOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-deadline"

        async def run_turn(self, _prompt, *, output_schema=None):
            return TurnResult(
                thread_id="thread-owner-deadline",
                turn_id="turn-owner-deadline",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "保持当前结论",
                    "rationale": "本轮结果已经满足用户要求。",
                    "impact": "无需继续执行。",
                    "answers": [],
                    "continue_execution": False,
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", DeadlineOwnerThread
    )
    await ProjectOwner(
        service,
        Settings(PROJECTS_DIR=tmp_path / "projects", AGENT_TIMEOUT_SECONDS=600,
                 PROJECT_LEAD_FAILOVER_PROVIDER=""),
    ).review_report(
        project,
        title="本轮结果",
        content="结果内容",
        user_request="完成结果",
    )

    # Report reviews used to be capped at 180s while approvals got 600s;
    # nearly every background review failure was exactly a ~180s timeout.
    assert deadlines
    assert all(599 < deadline <= 600 for deadline in deadlines)


@pytest.mark.asyncio
async def test_owner_review_accepts_prose_before_json_in_final_message(
    owner_context, monkeypatch, tmp_path
):
    # Claude Code can conclude a turn with a Chinese summary and then the
    # required owner JSON object in the same final message. The strict
    # json.loads used to fail on the leading prose ("Expecting value: line 1
    # column 1"), killing valid reviews. The same dict must be accepted.
    service, project, _workspace = owner_context

    class ProseThenJsonOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-prose"

        async def run_turn(self, _prompt, *, output_schema=None):
            payload = {
                **_submission(),
                "outcome": "decide",
                "decision": "保持当前结论",
                "rationale": "本轮结果已经满足用户要求。",
                "impact": "无需继续执行。",
                "answers": [],
                "continue_execution": False,
            }
            final_message = (
                "已核验关键上下文：本轮可以收尾。\n\n"
                + project_owner_module.json.dumps(payload)
            )
            return TurnResult(
                thread_id="thread-owner-prose",
                turn_id="turn-owner-prose",
                status="completed",
                final_message=final_message,
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ProseThenJsonOwnerThread
    )
    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project, title="本轮结果", content="结果内容", user_request="完成结果"
    )
    assert result.outcome == "advise"
    assert result.decision == "保持当前结论"


@pytest.mark.asyncio
async def test_owner_review_accepts_authority_refs_visible_in_history_snapshot(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    store = RootSessionStore(service.session)
    store.begin_turn(project.id, user_request="第一轮请求", request_origin="human")
    service.record_project_history_report(
        project.id,
        native_turn_id="turn-prior",
        title="上一轮结果",
        content="上一轮已经验证通过。",
        report_ref="report:turn-prior",
        request_origin="human",
    )
    store.begin_turn(project.id, user_request="第二轮请求", request_origin="human")
    service.record_project_history_report(
        project.id,
        native_turn_id="turn-current",
        title="本轮结果",
        content="本轮结果已交付。",
        report_ref="report:turn-current",
        request_origin="human",
    )
    submissions = []

    class QuotingOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-quote"

        async def run_turn(self, _prompt, *, output_schema=None):
            submissions.append(authority_refs := list(_visible_report_refs()))
            return TurnResult(
                thread_id="thread-owner-quote",
                turn_id="turn-owner-quote",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "沿用上一轮已验证结论",
                    "rationale": "上一轮结果已在输入中可见且支持本轮决定。",
                    "impact": "保持方向一致。",
                    "answers": [],
                    "continue_execution": False,
                    "authority_refs": authority_refs,
                }),
                events=(),
            )

        async def close(self):
            return None

    def _visible_report_refs():
        # The Owner faithfully quotes the prior report ref it sees in its
        # input instead of inventing one.
        return ["report:turn-prior"]

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", QuotingOwnerThread
    )
    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project,
        title="本轮结果",
        content="本轮结果已交付。",
        user_request="完成结果",
        native_turn_id="turn-current",
    )

    assert result.outcome == "advise"


@pytest.mark.asyncio
async def test_owner_review_still_rejects_hallucinated_authority_refs(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    store = RootSessionStore(service.session)
    store.begin_turn(project.id, user_request="第一轮请求", request_origin="human")
    service.record_project_history_report(
        project.id,
        native_turn_id="turn-current",
        title="本轮结果",
        content="本轮结果已交付。",
        report_ref="report:turn-current",
        request_origin="human",
    )

    class HallucinatingOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-hallucinate"

        async def run_turn(self, _prompt, *, output_schema=None):
            return TurnResult(
                thread_id="thread-owner-hallucinate",
                turn_id="turn-owner-hallucinate",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "凭空决定",
                    "rationale": "引用了一个输入里不存在的来源。",
                    "impact": "不应通过校验。",
                    "answers": [],
                    "continue_execution": False,
                    "authority_refs": ["report:forged-turn"],
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", HallucinatingOwnerThread
    )
    with pytest.raises(RuntimeError, match="不可回查"):
        await ProjectOwner(
            service, Settings(PROJECTS_DIR=tmp_path / "projects")
        ).review_report(
            project,
            title="本轮结果",
            content="本轮结果已交付。",
            user_request="完成结果",
            native_turn_id="turn-current",
        )


@pytest.mark.asyncio
async def test_owner_empty_structured_output_gets_feedback_and_retries(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    prompts = []
    attempts = 0

    class EmptyThenValidOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-empty"

        async def run_turn(self, prompt, *, output_schema=None):
            nonlocal attempts
            attempts += 1
            prompts.append(prompt)
            if attempts == 1:
                return TurnResult(
                    thread_id="thread-owner-empty-1",
                    turn_id="turn-owner-empty-1",
                    status="completed",
                    final_message="",
                    events=(),
                )
            return TurnResult(
                thread_id="thread-owner-empty-2",
                turn_id="turn-owner-empty-2",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "保持当前结论",
                    "rationale": "本轮结果已经满足用户要求。",
                    "impact": "无需继续执行。",
                    "answers": [],
                    "continue_execution": False,
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", EmptyThenValidOwnerThread
    )
    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project,
        title="本轮结果",
        content="结果内容",
        user_request="完成结果",
    )

    assert result.outcome == "advise"
    assert attempts == 2
    assert len(prompts) == 2
    assert "上次输出没有产生可用的结构化结果" in prompts[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["advise", "require_user"])
async def test_owner_retries_invalid_semantics_without_rewriting_the_outcome(
    owner_context, monkeypatch, tmp_path, outcome
):
    service, project, _workspace = owner_context
    prompts = []

    class CorrectingOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner"

        async def run_turn(self, prompt, *, output_schema=None):
            prompts.append(prompt)
            payload = {
                "outcome": outcome,
                "decision": "下一步核对真实用户体验",
                "rationale": "当前结果只覆盖了内部验证。",
                "impact": "用户可以选择是否继续核对。",
                "reversible": True,
                "confidence": "medium",
                "answers": [],
                "authority_refs": [],
                "continue_execution": False,
                "user_options": (
                    []
                    if len(prompts) == 1
                    else [{
                        "label": "继续核对",
                        "description": "验证真实用户可见的完整体验。",
                        "action": "execute",
                    }]
                ),
                "preference_observations": [],
                "project_policy_observations": [],
            }
            return TurnResult(
                thread_id="thread-owner",
                turn_id=f"turn-owner-{len(prompts)}",
                status="completed",
                final_message=project_owner_module.json.dumps(payload),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", CorrectingOwnerThread
    )

    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project,
        title="本轮结果",
        content="内部验证已经通过。",
        user_request="完成这一轮并给出下一步建议。",
    )

    assert result.outcome == outcome
    assert not result.continue_execution
    assert [option["label"] for option in result.user_options] == ["继续核对"]
    assert len(prompts) == 2
    assert "上次输出未通过确定性边界校验" in prompts[1]


def test_visible_card_text_excludes_callback_values_and_internal_fields():
    card = {
        "header": {"title": {"tag": "plain_text", "content": "用户可见标题"}},
        "body": {
            "elements": [
                {"tag": "markdown", "content": "用户可见结果"},
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "调整"},
                    "behaviors": [{
                        "type": "callback",
                        "value": {
                            "action": "internal_action",
                            "token": "hidden-secret",
                        },
                    }],
                },
            ]
        },
        "internal_trace": "must-not-leak",
    }

    rendered = _visible_card_text(card)

    assert "用户可见标题" in rendered
    assert "用户可见结果" in rendered
    assert "调整" in rendered
    assert "internal_action" not in rendered
    assert "hidden-secret" not in rendered
    assert "must-not-leak" not in rendered


def test_public_context_only_contains_delivered_report_and_decision_cards(
    owner_context,
):
    service, project, _workspace = owner_context
    rows = []
    for key, intent, status, text in [
        ("sent-report", "report", "sent", "可见结果"),
        ("sent-decision", "decision", "sent", "可见决定"),
        ("sent-progress", "progress", "sent", "内部进度"),
        ("pending-report", "report", "pending", "未发送结果"),
        ("sent-question", "question", "sent", "用户问题"),
    ]:
        row = service.enqueue_notification(
            dedupe_key=key,
            recipient_id="oc-chat",
            recipient_type="chat_id",
            intent_type=intent,
            payload={"card": {"body": {"elements": [{"tag": "markdown", "content": text}]}}},
            project_id=project.id,
        )
        if status == "sent":
            row = service.claim_notification(row.id)
            row = service.finish_notification(row.id, provider_message_id=f"om-{key}")
        rows.append(row)

    context, refs = public_project_context(service, project)
    rendered = str(context)

    assert "可见结果" in rendered
    assert "可见决定" in rendered
    assert "内部进度" not in rendered
    assert "未发送结果" not in rendered
    assert "用户问题" not in rendered
    assert set(refs) == {rows[0].id, rows[1].id}


@pytest.mark.parametrize(
    "submitted,questions",
    [
        (_submission(reversible=False), [_question()]),
        (_submission(confidence="low"), [_question()]),
        (
            _submission(answers=[{"question_id": "style", "answer": "不存在的选项"}]),
            [_question()],
        ),
        (_submission(answers=[]), [_question()]),
        (_submission(), [_question(secret=True)]),
    ],
)
def test_project_owner_validation_rejects_unsafe_or_invalid_decisions(
    submitted, questions
):
    with pytest.raises(OwnerOutputValidationError):
        ProjectOwner._validated_result(
            submitted,
            questions,
            context_refs=("visible-card",),
            model="test-model",
        )


@pytest.mark.parametrize("risk", [
    {"importance": "important"}, {"importance": "unknown"},
    {"wrong_choice_cost": "substantial"}, {"wrong_choice_cost": "unknown"},
    {"wrong_choice_cost": None},
])
def test_owner_leaves_consequential_or_uncertain_choices_to_user(risk):
    question = {**_question(), "recommended_option": "现代简洁"}
    result = ProjectOwner._validated_result(
        _submission(**risk), [question], context_refs=(), model="test",
    )
    assert result.outcome == "defer"
    assert not result.answers


def test_project_owner_validation_accepts_complete_reversible_option():
    result = ProjectOwner._validated_result(
        _submission(),
        [_question()],
        context_refs=("visible-card",),
        model="test-model",
    )

    assert result.outcome == "decide"
    assert result.answers == {"style": "现代简洁"}
    assert result.context_refs == ("visible-card",)


def test_project_owner_question_answer_accepts_traceable_owner_reasoning():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[{
                "question_id": "style",
                "answer": "现代简洁",
                "source_refs": ["current_request"],
                "evidence": "请帮我选一个",
            }]
        ),
        [_question()],
        context_refs=("visible-card",),
        model="test-model",
        authority_evidence={"current_request": "请帮我选一个"},
        decision_authority_evidence={"current_request": "请帮我选一个"},
        require_answer_authority=True,
    )

    assert result.outcome == "decide"
    assert result.answers == {"style": "现代简洁"}
    assert result.answer_source_refs == {"style": ("current_request",)}


def test_project_owner_question_answer_accepts_non_verbatim_evidence():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[{
                "question_id": "style",
                "answer": "现代简洁",
                "source_refs": ["current_request"],
                "evidence": "现代简洁",
            }]
        ),
        [_question()],
        context_refs=("visible-card",),
        model="test-model",
        authority_evidence={"current_request": "请帮我选一个"},
        decision_authority_evidence={"current_request": "请帮我选一个"},
        require_answer_authority=True,
    )

    assert result.outcome == "decide"
    assert result.answers == {"style": "现代简洁"}
    assert result.answer_source_refs == {"style": ("current_request",)}


def test_project_owner_question_answer_accepts_combined_multi_source_evidence():
    approval_question = {
        "question_id": "approval_decision",
        "question": "是否允许执行本轮检查？",
        "options": [
            {"label": "允许本次", "description": "仅允许这一次执行"},
            {
                "label": "本会话允许同类命令",
                "description": "后续同类命令不再重复询问",
            },
            {"label": "拒绝并停止", "description": "不执行并停止当前轮次"},
        ],
        "sensitivity": "internal",
    }
    result = ProjectOwner._validated_result(
        _submission(
            answers=[{
                "question_id": "approval_decision",
                "answer": "本会话允许同类命令",
                "source_refs": ["current_request", "previous_choice"],
                "evidence": (
                    "用户要求持续推进，并在此前同类问题中选择了会话级允许。"
                ),
            }]
        ),
        [approval_question],
        context_refs=("visible-card",),
        model="test-model",
        authority_evidence={
            "current_request": "持续推进，需要的权限都通过。",
            "previous_choice": "我选择：本会话允许同类命令",
        },
        decision_authority_evidence={
            "current_request": "持续推进，需要的权限都通过。",
            "previous_choice": "我选择：本会话允许同类命令",
        },
        require_answer_authority=True,
    )

    assert result.outcome == "decide"
    assert result.answers == {"approval_decision": "本会话允许同类命令"}
    assert result.answer_source_refs == {
        "approval_decision": ("current_request", "previous_choice")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reason_length", [300, 13_000])
@pytest.mark.parametrize("first_failure", [None, "startup_timeout", "turn_timeout", "transport"])
async def test_owner_evaluation_cannot_answer_an_ordinary_approval(
    owner_context, monkeypatch, tmp_path, reason_length, first_failure
):
    service, project, _workspace = owner_context
    store = RootSessionStore(service.session)
    store.begin_turn(
        project.id,
        user_request="修复登录故障并确认结果可用。",
        request_origin="human",
    )
    captured = {}
    runtimes = []
    deadlines = []
    original_wait_for = project_owner_module.asyncio.wait_for

    async def record_deadline(coro, *, timeout):
        deadlines.append(timeout)
        effective_timeout = (
            0.01 if first_failure == "turn_timeout" and len(deadlines) == 1 else timeout
        )
        return await original_wait_for(coro, timeout=effective_timeout)

    monkeypatch.setattr(project_owner_module.asyncio, "wait_for", record_deadline)

    class ApprovalOwnerThread:
        def __init__(self, **kwargs):
            assert "read_owner_evidence" not in {tool.name for tool in kwargs["tools"]}
            assert all(runtime.closed for runtime in runtimes)
            self.attempt = len(runtimes) + 1
            self.closed = False
            runtimes.append(self)
            self.active_model = "owner-model"

        async def create_thread(self):
            if self.attempt == 1 and first_failure == "startup_timeout":
                raise TimeoutError()
            return "thread-owner-approval"

        async def run_turn(self, prompt, *, output_schema=None):
            if self.attempt == 1:
                if first_failure == "turn_timeout":
                    await project_owner_module.asyncio.Event().wait()
                if first_failure == "transport":
                    raise OSError("temporary connection reset")
            instruction, data = prompt.split("数据：\n", 1)
            assert "不能替用户回答或审批" in instruction
            assert "使用 defer" in instruction
            assert "wait_for" not in instruction
            assert "advise" not in instruction
            payload = project_owner_module.json.loads(data)
            captured.update(payload)
            source_ref = payload["authority"]["current_human_instructions"][0][
                "source_ref"
            ]
            return TurnResult(
                thread_id="thread-owner-approval",
                turn_id="turn-owner-approval",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "decision": "允许运行当前项目的回归测试",
                    "rationale": "这是确认本轮修复可用的普通项目内步骤。",
                    "impact": "可以继续完成用户要求的结果确认。",
                    "answers": [{
                        "question_id": "question_1",
                        "answer": "允许本次",
                        "source_refs": [source_ref],
                        "evidence": "当前修复请求授权了确认结果所需的项目内测试。",
                    }],
                    "authority_refs": [source_ref],
                }),
                events=(),
            )

        async def close(self):
            self.closed = True

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ApprovalOwnerThread
    )
    question = {
        "question_id": "approval_decision",
        "question": "是否允许执行：python -m pytest -q",
        "options": [
            {"label": "允许本次", "description": "仅允许这一次执行"},
            {"label": "拒绝并停止", "description": "停止当前轮次"},
        ],
        "sensitivity": "internal",
        "request_kind": "approval",
        "reason": (
            "审批说明。" * (reason_length // 5)
            + '\n新增：/private/tmp/result.patch\n["report  draft.tsv"] token=private-value'
        ),
    }

    owner = ProjectOwner(service, Settings(
        PROJECTS_DIR=tmp_path / "projects", AGENT_TIMEOUT_SECONDS=600,
        PROJECT_LEAD_FAILOVER_PROVIDER="", PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=project.id,
    ))
    if first_failure:
        with pytest.raises(OSError if first_failure == "transport" else (TimeoutError, project_owner_module.asyncio.TimeoutError)):
            await owner.decide(project, [question])
        assert len(runtimes) == 1 and runtimes[0].closed
        return
    result = await owner.decide(project, [question])
    assert len(runtimes) == 1 and runtimes[0].closed
    assert len(deadlines) == len(runtimes)
    assert all(599 < remaining <= 600 for remaining in deadlines)
    assert captured["task"]["kind"] == "answer_approval"
    owner_question = captured["task"]["current_questions"][0]
    assert len(owner_question["header"]) == 120
    assert "private-value" not in owner_question["approval_context"]
    if reason_length < 12_000:
        assert (
            '\n新增：/private/tmp/result.patch\n["report  draft.tsv"] token=[REDACTED]'
            in owner_question["approval_context"]
        )
    else:
        assert owner_question["approval_context"].endswith("[审批上下文已截断，操作范围不完整]")
    assert captured["authority"]["current_human_instructions"][0]["text"] == (
        "修复登录故障并确认结果可用。"
    )
    assert result.outcome == "defer"
    assert result.answers == {} and not result.answer_source_refs


@pytest.mark.parametrize("can_decline_and_continue", [True, False])
def test_owner_only_uses_decline_and_continue_when_native_request_offers_it(
    can_decline_and_continue,
):
    label = "拒绝并继续"
    question = {
        "question_id": "approval_decision",
        "request_kind": "approval",
        "options": [{"label": "允许本次"}, {"label": "拒绝并停止"}],
    }
    if can_decline_and_continue:
        question["options"].append({"label": label})

    def validate():
        evidence = {"current_request": "修复服务并保留在途任务。"}
        return ProjectOwner._validated_result(
            _submission(
                answers=[{
                    "question_id": "approval_decision",
                    "answer": label,
                    "source_refs": ["current_request"],
                    "evidence": "先拒绝终止进程的请求，让 Root 核实在途任务。",
                }],
            ),
            [question],
            context_refs=(),
            model="test-model",
            authority_evidence=evidence,
            decision_authority_evidence=evidence,
            require_answer_authority=True,
        )

    if not can_decline_and_continue:
        with pytest.raises(OwnerOutputValidationError, match="原生 option label"):
            validate()
        return

    result = validate()
    assert result.outcome == "decide"
    assert result.answers == {"approval_decision": label}
    assert result.answer_source_refs == {"approval_decision": ("current_request",)}


@pytest.mark.asyncio
@pytest.mark.parametrize("result_kind", ["defer", "exhausted", "close_failure", "cancelled"])
async def test_owner_approval_failure_preserves_human_choice_and_stop_boundaries(
    owner_context, monkeypatch, tmp_path, result_kind
):
    service, project, _workspace = owner_context
    runtimes = []

    class FailingOwnerThread:
        def __init__(self, **_kwargs):
            assert all(runtime.closed for runtime in runtimes)
            self.closed = False
            self.active_model = "owner-model"
            runtimes.append(self)

        async def create_thread(self):
            return "thread-owner"

        async def run_turn(self, _prompt, *, output_schema=None):
            if result_kind == "cancelled":
                raise project_owner_module.asyncio.CancelledError()
            if result_kind in {"exhausted", "close_failure"}:
                raise project_owner_module.asyncio.TimeoutError()
            return TurnResult(
                thread_id="thread-owner",
                turn_id="turn-owner",
                status="completed",
                final_message=project_owner_module.json.dumps(_submission(
                    outcome="defer", decision="", confidence="low", answers=[],
                    rationale="缺少这项外部操作的授权，需要用户选择。",
                )),
                events=(),
            )

        async def close(self):
            if result_kind == "close_failure":
                raise OSError("previous runtime has not stopped")
            self.closed = True

    monkeypatch.setattr(owner_adapters, "CodexAppServerThread", FailingOwnerThread)
    owner = ProjectOwner(service, Settings(
        PROJECTS_DIR=tmp_path / "projects", PROJECT_LEAD_FAILOVER_PROVIDER="",
    ))
    question = {**_question(), "request_kind": "approval"}
    if result_kind == "defer":
        result = await owner.decide(project, [question])
        assert result.outcome == "defer"
        assert result.answers == {}
    else:
        error_type = {
            "exhausted": project_owner_module.asyncio.TimeoutError,
            "close_failure": OSError,
            "cancelled": project_owner_module.asyncio.CancelledError,
        }[result_kind]
        with pytest.raises(error_type):
            await owner.decide(project, [question])
    assert len(runtimes) == 1
    assert all(runtime.closed for runtime in runtimes) == (result_kind != "close_failure")


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_claude_owner_stops_after_wrapped_startup_timeout(
    owner_context, monkeypatch, tmp_path, cleanup_fails
):
    service, project, _workspace = owner_context
    RootSessionStore(service.session).begin_turn(
        project.id, user_request="修复登录并运行本项目的回归测试。", request_origin="human",
    )
    clients = []

    class StartupClient:
        def __init__(self, _options):
            assert all(client.closed for client in clients)
            self.attempt = len(clients) + 1
            self.closed = False
            clients.append(self)

        async def connect(self):
            if self.attempt == 1:
                raise Exception("Control request timeout: initialize") from TimeoutError()

        async def disconnect(self):
            if cleanup_fails:
                raise OSError("Claude process has not stopped")
            self.closed = True

    monkeypatch.setattr(claude_runtime, "ClaudeSDKClient", StartupClient)
    owner = ProjectOwner(service, Settings(
        PROJECTS_DIR=tmp_path / "projects", PROJECT_OWNER_PROVIDER="claude_code",
        PROJECT_LEAD_FAILOVER_PROVIDER="",
    ))
    question = {
        "question_id": "approval_decision",
        "question": "是否允许运行本项目的回归测试？",
        "options": [{"label": "允许本次"}, {"label": "拒绝并停止"}],
        "sensitivity": "internal",
        "request_kind": "approval",
    }
    if cleanup_fails:
        with pytest.raises(RuntimeError, match="startup cleanup failed"):
            await owner.decide(project, [question])
        assert len(clients) == 1
    else:
        with pytest.raises(RuntimeError, match="Control request timeout"):
            await owner.decide(project, [question])
        assert len(clients) == 1
        assert all(client.closed for client in clients)


@pytest.mark.asyncio
async def test_owner_continuation_keeps_parent_human_context_for_approval_scope(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    parent = service.create_project_decision(
        project.id,
        request_item_id="report:parent",
        native_turn_id="turn-parent",
        question="本轮汇报后的项目决定",
        options=[],
        decision="继续完成已经确认的数据评估",
        rationale="当前样本已经确认，可以继续形成结果。",
        impact="完成当前评估结果。",
        reversible=True,
        confidence="high",
        answer_payload={
            "continue_execution": True,
            "human_context": [{
                "text": "先完成已经确认的数据评估，不要换研究方向。",
                "origin": "human",
                "time": "2026-08-20T22:27:00",
                "source_ref": "human-source",
                "reply_to": {"request": "下一步研究哪个方向？"},
            }],
        },
        context_refs=[],
        authority_refs=[],
        actor_model="owner-model",
        decision_type="governance",
        execution_status="active",
    )
    store = RootSessionStore(service.session)
    store.begin_turn(
        project.id,
        user_request="继续 Owner 决定：完成已经确认的数据评估",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )
    captured = {}

    class ApprovalOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-approval-parent"

        async def run_turn(self, prompt, *, output_schema=None):
            payload = project_owner_module.json.loads(
                prompt.split("数据：\n", 1)[1]
            )
            captured.update(payload)
            parent_ref = payload["task"]["technical_continuation_context"][
                "source_ref"
            ]
            return TurnResult(
                thread_id="thread-owner-approval-parent",
                turn_id="turn-owner-approval-parent",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "decision": "允许运行当前评估所需的本机服务",
                    "rationale": "这是完成当前结果所需的低风险可撤销步骤。",
                    "impact": "评估可以继续，不需要用户处理技术审批。",
                    "answers": [{
                        "question_id": "question_1",
                        "answer": "允许本次",
                        "source_refs": [parent_ref],
                        "evidence": "父决定限定了当前评估范围，本步骤只服务于该结果。",
                    }],
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ApprovalOwnerThread
    )
    question = {
        "question_id": "approval_decision",
        "question": "是否允许重启当前项目的本机评估服务？",
        "options": [
            {"label": "允许本次", "description": "仅允许这一次执行"},
            {"label": "拒绝并停止", "description": "停止当前轮次"},
        ],
        "sensitivity": "internal",
        "request_kind": "approval",
    }

    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).decide(project, [question])

    assert captured["authority"]["current_human_instructions"] == [{
        "text": "先完成已经确认的数据评估，不要换研究方向。",
        "origin": "human",
        "time": "2026-08-20T22:27:00",
        "source_ref": "human-source",
        "reply_to": {"request": "下一步研究哪个方向？"},
    }]
    assert captured["task"]["technical_continuation_context"] == {
        "id": parent.id,
        "source_ref": parent.id,
        "decision": "继续完成已经确认的数据评估",
        "impact": "完成当前评估结果。",
        "acceptance_criteria": [],
        "execution_status": "active",
        "execution_rounds": 0,
        "human_authority_refs": [],
        "human_context": [{
            "text": "先完成已经确认的数据评估，不要换研究方向。",
            "origin": "human",
            "time": "2026-08-20T22:27:00",
            "source_ref": "human-source",
            "reply_to": {"request": "下一步研究哪个方向？"},
        }],
        "authority_rank": "project_owner_below_human",
    }
    assert result.outcome == "defer"
    assert result.answers == {} and not result.answer_source_refs


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["continued", "compact", "corrected", "different_claim"])
async def test_continued_review_checks_only_the_claimed_delivery_against_the_selected_scope(
    owner_context, monkeypatch, tmp_path, case
):
    from unittest.mock import AsyncMock

    service, project, _ = owner_context
    store = RootSessionStore(service.session)
    store.set_native_thread(project.id, "thread")
    scope = "选中项说明：直接展示两版对照和各自依据，仅供查看"
    store.begin_turn(
        project.id, user_request="我选择：看对照",
        reply_context={"kind": "decision", "subject_type": "project_decision",
                       "subject_ref": "choice", "summary": scope},
    )
    original = service.record_project_history_report(
        project.id, native_turn_id="first", title="对照", content="只列了新版依据",
        report_ref="report:first",
    )
    ref = f"{original.id}:instruction:1"
    observation = "两版均已展示，仍缺原版依据。"
    service.session.add(ProjectOwnerReview(
        id="check", project_id=project.id, request_item_id=original.report_ref,
        native_turn_id="first", outcome="advise", continue_execution=True,
        decision="补齐依据", rationale=observation,
        input_payload={"history_round_id": original.id, "claimed_task": {
            "source_ref": "other:instruction:1" if case == "different_claim" else ref,
            "remaining_deliverables": ["原版依据"],
        }},
    ))
    service.session.commit()
    store.begin_turn(
        project.id, user_request="续做原任务未完成的部分", request_origin="task_continuation",
        reply_context={"kind": "continuation", "subject_type": "human_instruction", "subject_ref": ref},
    )
    if case == "corrected":
        store.append_history_instruction(project.id, "不用补了", actor_open_id="ou-user")
    report = "之前已完成，见本机文件。"
    current = service.record_project_history_report(
        project.id, native_turn_id="second", title="结果", content=report, report_ref="report:second",
    )
    runtime = AsyncMock(active_model="owner-test")
    runtime.run_turn.return_value = TurnResult(
        thread_id="owner", turn_id="review", status="completed", events=(),
        final_message=project_owner_module.json.dumps(_submission(
            outcome="advise", answers=[], decision="本轮未补交", rationale="没有新增展示",
            user_options=[{"label": "记录", "description": "不继续执行", "action": "record_only"}],
        )),
    )
    monkeypatch.setattr(owner_adapters, "CodexAppServerThread", lambda **kwargs: runtime)
    result = await ProjectOwner(service, Settings(
        PROJECTS_DIR=tmp_path / "projects",
        PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=project.id if case == "compact" else "",
    )).review_report(
        project, title="结果", content=report, history_round_id=current.id,
        native_turn_id="second", request_origin="task_continuation",
    )
    payload = project_owner_module.json.loads(runtime.run_turn.await_args.args[0].split("数据：\n", 1)[1])
    latest = payload["human_mainline"]["latest_instruction"]
    if case == "corrected":
        assert latest["text"] == "不用补了"
    else:
        assert latest["source_ref"] == ref and latest["reply_to"]["summary"] == scope
    if case in {"continued", "compact"}:
        assert payload["evidence"]["previous_delivery_check"] == {
            "instruction_ref": ref, "report_ref": original.report_ref, "observation": observation,
            "remaining_deliverables": ["原版依据"],
        }
    else:
        assert "previous_delivery_check" not in payload["evidence"]
    assert observation not in str(payload["authority"]["current_human_instructions"])
    assert payload["evidence"]["current_project_outcome"]["result"]["content"] == report
    assert not result.unfinished_instruction_ref


@pytest.mark.asyncio
async def test_owner_review_treats_same_turn_human_steer_as_current_authority(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    parent = service.create_project_decision(
        project.id,
        request_item_id="report:old-direction",
        native_turn_id="turn-old-direction",
        question="本轮汇报后的项目决定",
        options=[],
        decision="继续扩大实验样本",
        rationale="原方向需要更多样本。",
        impact="继续原实验。",
        reversible=True,
        confidence="high",
        answer_payload={"continue_execution": True},
        context_refs=[],
        actor_model="owner-model",
        decision_type="governance",
        execution_status="active",
    )
    store = RootSessionStore(service.session)
    store.begin_turn(
        project.id,
        user_request="继续 Owner 决定：扩大实验样本",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )
    history = store.append_history_instruction(
        project.id,
        "先不要扩大样本，只总结现在的结论。",
        actor_open_id="ou-owner",
    )
    assert history is not None
    service.record_project_history_report(
        project.id,
        native_turn_id="turn-current",
        title="本轮结果",
        content="已停止扩大样本，并总结了当前结论。",
        report_ref="report:turn-current",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )
    captured = {}

    class ReviewOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-steer"

        async def run_turn(self, prompt, *, output_schema=None):
            instruction = prompt.split("数据：\n", 1)[0]
            assert "本轮完整汇报" in instruction
            assert "不发起执行" in instruction
            captured.update(project_owner_module.json.loads(
                prompt.split("数据：\n", 1)[1]
            ))
            return TurnResult(
                thread_id="thread-owner-steer",
                turn_id="turn-owner-steer",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "保持当前结论，不再扩大样本",
                    "rationale": "最新真人指令要求只总结，当前结果已经满足。",
                    "impact": "不会恢复旧的扩样方向。",
                    "answers": [],
                    "continue_execution": False,
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ReviewOwnerThread
    )
    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project,
        title="本轮结果",
        content="已停止扩大样本，并总结了当前结论。",
        user_request="继续 Owner 决定：扩大实验样本",
        native_turn_id="turn-current",
        history_round_id=history.id,
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    assert captured["authority"]["current_human_instructions"] == [{
        "text": "先不要扩大样本，只总结现在的结论。",
        "origin": "human_steer",
        "time": history.user_instructions[1]["time"],
        "source_ref": f"{history.id}:instruction:2",
    }]
    assert captured["human_mainline"]["latest_instruction"] == (
        captured["authority"]["current_human_instructions"][0]
    )
    assert "parent_decision" not in captured["task"]
    assert result.outcome == "advise"
    assert result.continue_execution is False


@pytest.mark.asyncio
async def test_owner_continuation_keeps_later_human_correction_ahead_of_parent(
    owner_context, monkeypatch, tmp_path
):
    service, project, _workspace = owner_context
    parent = service.create_project_decision(
        project.id,
        request_item_id="report:old-mainline",
        native_turn_id="turn-old-mainline",
        question="本轮汇报后的项目决定",
        options=[],
        decision="继续扩大实验样本",
        rationale="原方向需要更多样本。",
        impact="继续原实验。",
        reversible=True,
        confidence="high",
        answer_payload={
            "continue_execution": True,
            "human_context": [{
                "text": "继续扩大样本。",
                "origin": "human",
                "time": "2026-08-20T20:00:00",
                "source_ref": "human:old-mainline",
            }],
        },
        context_refs=[],
        actor_model="owner-model",
        decision_type="governance",
        execution_status="active",
    )
    correction = service.begin_project_history_round(
        project.id,
        user_request="不要再扩大样本，回到交付当前结论。",
        request_origin="human",
    )
    current = service.begin_project_history_round(
        project.id,
        user_request="Owner 决定：继续扩大实验样本",
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )
    current.native_turn_id = "turn-after-correction"
    current.report_title = "本轮结果"
    current.report_content = "仍在扩大样本。"
    current.report_status = "completed"
    current.report_ref = "report:after-correction"
    service.session.add(current)
    service.session.commit()
    captured = {}

    class ReviewOwnerThread:
        def __init__(self, **_kwargs):
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-later-correction"

        async def run_turn(self, prompt, *, output_schema=None):
            captured.update(project_owner_module.json.loads(
                prompt.split("数据：\n", 1)[1]
            ))
            return TurnResult(
                thread_id="thread-owner-later-correction",
                turn_id="turn-owner-later-correction",
                status="completed",
                final_message=project_owner_module.json.dumps({
                    **_submission(),
                    "outcome": "decide",
                    "decision": "停止扩大样本，回到交付当前结论",
                    "rationale": "最新真人纠正已经终止扩样主线。",
                    "impact": "不会继续旧方向。",
                    "answers": [],
                    "continue_execution": False,
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ReviewOwnerThread
    )
    await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).review_report(
        project,
        title="本轮结果",
        content="仍在扩大样本。",
        user_request="Owner 决定：继续扩大实验样本",
        native_turn_id="turn-after-correction",
        history_round_id=current.id,
        request_origin="project_owner",
        parent_decision_id=parent.id,
    )

    latest = captured["authority"]["current_human_instructions"]
    assert [item["text"] for item in latest] == [
        "不要再扩大样本，回到交付当前结论。"
    ]
    assert latest[0]["source_ref"] == f"{correction.id}:instruction:1"
    assert captured["authority"]["recent_human_instructions"][0] == latest[0]
    assert captured["human_mainline"]["latest_instruction"] == latest[0]
    assert "parent_decision" not in captured["task"]


@pytest.mark.parametrize(
    "source_refs,evidence",
    [
        ([], "用户选择了现代简洁"),
        (["missing_source"], "用户选择了现代简洁"),
        (["current_request"], ""),
    ],
)
def test_project_owner_question_answer_requires_traceable_evidence(
    source_refs, evidence
):
    with pytest.raises(OwnerOutputValidationError):
        ProjectOwner._validated_result(
            _submission(
                answers=[{
                    "question_id": "style",
                    "answer": "现代简洁",
                    "source_refs": source_refs,
                    "evidence": evidence,
                }]
            ),
            [_question()],
            context_refs=("visible-card",),
            model="test-model",
            authority_evidence={"current_request": "请帮我选一个"},
            decision_authority_evidence={"current_request": "请帮我选一个"},
            require_answer_authority=True,
        )


def test_project_owner_question_answer_keeps_exact_authority_lineage():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[{
                "question_id": "style",
                "answer": "现代简洁",
                "source_refs": ["current_request"],
                "evidence": "继续沿用现代简洁风格",
            }],
            authority_refs=["current_request"],
        ),
        [_question()],
        context_refs=("visible-card",),
        model="test-model",
        authority_evidence={
            "current_request": "继续沿用现代简洁风格，不要重新设计。"
        },
        decision_authority_evidence={
            "current_request": "继续沿用现代简洁风格，不要重新设计。"
        },
        require_answer_authority=True,
    )

    assert result.outcome == "decide"
    assert result.answers == {"style": "现代简洁"}
    assert result.answer_source_refs == {"style": ("current_request",)}
    assert result.authority_refs == ("current_request",)


def test_owner_question_answer_forgives_instruction_ref_hash_drift():
    """A model quoting the same instruction slot with a stray trailing hash
    is normalized onto the visible ref instead of being rejected."""

    shown = "history_round_20261101_094110_3354512cebd25d6d:instruction:1"
    quoted = "history_round_20261101_094110_3354512cebd25d6f:instruction:1"
    result = ProjectOwner._validated_result(
        _submission(
            answers=[{
                "question_id": "style",
                "answer": "现代简洁",
                "source_refs": [quoted],
                "evidence": "用户指示要求沿用现代简洁风格",
            }],
            authority_refs=[quoted],
        ),
        [_question()],
        context_refs=(),
        model="test-model",
        authority_evidence={shown: "指示一：继续保持现代简洁风格"},
        decision_authority_evidence={shown: "指示一：继续保持现代简洁风格"},
        require_answer_authority=True,
    )

    assert result.answer_source_refs == {"style": (shown,)}


def test_owner_question_answer_still_rejects_hallucinated_instruction_ref():
    """An instruction slot that never existed stays rejected."""

    quoted = "history_round_20261101_094110_3354512cebd25d99:instruction:9"
    with pytest.raises(OwnerOutputValidationError):
        ProjectOwner._validated_result(
            _submission(
                answers=[{
                    "question_id": "style",
                    "answer": "现代简洁",
                    "source_refs": [quoted],
                    "evidence": "用户指示要求沿用现代简洁风格",
                }],
            ),
            [_question()],
            context_refs=(),
            model="test-model",
            authority_evidence={
                "history_round_20261101_094110_3354512cebd25d6d:instruction:1":
                "指示一：继续保持现代简洁风格"
            },
            decision_authority_evidence={
                "history_round_20261101_094110_3354512cebd25d6d:instruction:1":
                "指示一：继续保持现代简洁风格"
            },
            require_answer_authority=True,
        )


def test_project_owner_validation_accepts_report_decision_without_answers():
    result = ProjectOwner._validated_result(
        _submission(answers=[], continue_execution=True),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "advise"
    assert result.answers == {}
    assert result.continue_execution is False


def test_project_owner_validation_preserves_human_turn_decision_without_followup():
    result = ProjectOwner._validated_result(
        _submission(answers=[], continue_execution=False),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "advise"
    assert result.answers == {}
    assert result.continue_execution is False


def test_project_owner_validation_prefers_waiting_to_continuation():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[],
            continue_execution=True,
            wait_for="日常审阅出现需要追溯旧决定的事项",
            followup_ref="decision-waiting",
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
        waiting_followup_refs=frozenset({"decision-waiting"}),
    )

    assert result.wait_for == "日常审阅出现需要追溯旧决定的事项"
    assert result.followup_ref == "decision-waiting"
    assert result.continue_execution is False


def test_project_owner_validation_rejects_unknown_followup_reference():
    with pytest.raises(OwnerOutputValidationError, match="followup_ref"):
        ProjectOwner._validated_result(
            _submission(answers=[], followup_ref="decision-outside-review"),
            [],
            context_refs=("visible-report",),
            model="test-model",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_waiting", [False, True])
@pytest.mark.parametrize("pilot_enabled", [False, True])
async def test_owner_review_constrains_followup_to_visible_waiting_commitments(
    owner_context, monkeypatch, tmp_path, has_waiting, pilot_enabled
):
    service, project, _workspace = owner_context
    commitments = {}
    statuses = ("active", "waiting") if has_waiting else ("active",)
    for status in statuses:
        commitments[status] = service.create_project_decision(
            project.id,
            request_item_id=None,
            native_turn_id=None,
            question="本轮汇报后的项目决定",
            options=[],
            decision="跟进项目进展",
            rationale="沿用已授权的工作",
            impact="完成当前目标",
            reversible=True,
            confidence="high",
            answer_payload={"wait_for": "等正式版本发布"} if status == "waiting" else {},
            context_refs=[],
            actor_model="owner-model",
            decision_type="governance",
            execution_status=status,
        ).id
    waiting_ref = commitments.get("waiting", "")
    prompts = []

    class FollowupOwnerThread:
        active_model = "owner-model"

        def __init__(self, **kwargs):
            self.tools = {tool.name: tool for tool in kwargs["tools"]}

        async def create_thread(self):
            return "thread-owner-followup"

        async def run_turn(self, prompt, *, output_schema=None):
            prompts.append(prompt)
            assert "followup_ref" not in output_schema["properties"]
            assert "continue_execution" not in output_schema["properties"]
            if pilot_enabled and has_waiting:
                detail = self.tools["read_owner_evidence"].handler({"source_ref": waiting_ref})
                assert detail["followup"]["rationale"] == "沿用已授权的工作"
            # Existing commitments are evidence only, even for an old provider.
            followup_ref = waiting_ref
            return TurnResult(
                thread_id="thread-owner-followup",
                turn_id="turn-owner-followup",
                status="completed",
                final_message=project_owner_module.json.dumps(
                    _submission(answers=[], followup_ref=followup_ref)
                ),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(owner_adapters, "CodexAppServerThread", FollowupOwnerThread)
    result = await ProjectOwner(
        service, Settings(
            PROJECTS_DIR=tmp_path / "projects",
            PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=project.id if pilot_enabled else "",
        )
    ).review_report(
        project,
        title="本轮结果",
        content="本轮结果已交付。",
        user_request="核对本轮结果",
        request_origin="project_owner",
    )

    evidence = result.context_snapshot["evidence"]
    assert [item["source_ref"] for item in evidence["open_owner_followups"]] == (
        [waiting_ref] if has_waiting else []
    )
    if has_waiting:
        waiting = evidence["open_owner_followups"][0]
        assert waiting["wait_for"] == "等正式版本发布"
        assert ("rationale" in waiting) != pilot_enabled
        if pilot_enabled:
            assert waiting_ref in result.context_refs
    assert [item["source_ref"] for item in evidence["other_open_commitments"]] == [
        commitments["active"]
    ]
    assert result.followup_ref == waiting_ref
    assert len(prompts) == 1
    assert result.outcome == "advise" and not result.continue_execution


def test_owner_output_does_not_duplicate_parent_decision_state():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[],
            continue_execution=True,
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
        request_origin="project_owner",
        has_parent_decision=False,
    )

    assert result.outcome == "advise"
    assert result.continue_execution is False
    assert "parent_decision_status" not in project_owner_module._owner_output_schema(
        report_review=True
    )["properties"]


def test_owner_generated_turn_cannot_continue_the_linked_commitment():
    result = ProjectOwner._validated_result(
        _submission(
            answers=[],
            continue_execution=True,
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
        request_origin="project_owner",
        has_parent_decision=True,
    )

    assert result.outcome == "advise"
    assert result.continue_execution is False


def test_project_owner_validation_rejects_no_action_for_report_review():
    with pytest.raises(OwnerOutputValidationError, match="outcome"):
        ProjectOwner._validated_result(
            _submission(outcome="no_action", answers=[]),
            [],
            context_refs=("visible-report",),
            model="test-model",
        )


def test_project_owner_native_approval_uses_answer_evidence_not_report_fields():
    question = {
        **_question(),
        "request_kind": "approval",
    }
    result = ProjectOwner._validated_result(
        _submission(
            reversible=False,
            authority_refs=["legacy-candidate-ref"],
            continue_execution=True,
            answers=[{
                "question_id": "style",
                "answer": "现代简洁",
                "source_refs": ["current_request"],
                "evidence": "当前用户请求需要完成这个项目内步骤。",
            }],
        ),
        [question],
        context_refs=("visible-card",),
        model="test-model",
        decision_authority_evidence={"current_request": "请完成当前任务"},
        require_answer_authority=True,
    )

    assert result.outcome == "decide"
    assert result.reversible is True
    assert result.authority_refs == ("current_request",)
    assert result.continue_execution is False


def test_project_owner_validation_preserves_report_that_requires_user():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="require_user",
            decision="是否将网站公开发布",
            answers=[],
            reversible=False,
            user_options=[{
                "label": "暂不发布",
                "description": "保持当前仅本地可用的状态。",
                "action": "record_only",
            }, {
                "label": "公开发布",
                "description": "授权将网站开放到公网。",
                "action": "execute",
            }],
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "require_user"
    assert result.decision == "是否将网站公开发布"
    assert result.answers == {}


@pytest.mark.parametrize("outcome", ["advise", "require_user"])
def test_project_owner_report_requires_actual_choices(outcome):
    with pytest.raises(OwnerOutputValidationError, match="user_options"):
        ProjectOwner._validated_result(
            _submission(
                outcome=outcome,
                decision="明早首轮运行后核对浏览器导航和新增职位数",
                rationale="修复尚未经过允许时段内的真实链路验证。",
                answers=[],
                confidence="medium",
            ),
            [],
            context_refs=("visible-report",),
            model="test-model",
        )


def test_project_owner_validation_keeps_uncertain_advice_as_actionable_advice():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="advise",
            decision="接下来优先稳定性还是视觉效果？",
            answers=[],
            confidence="low",
            user_options=[
                {"label": "优先稳定性", "description": "先修复已知故障", "action": "execute"},
                {"label": "优先视觉效果", "description": "先完善页面体验", "action": "execute"},
                {"label": "优先性能", "description": "先降低页面加载时间", "action": "execute"},
                {"label": "优先内容", "description": "先补齐对外信息", "action": "execute"},
            ],
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "advise"
    assert [item["label"] for item in result.user_options] == [
        "优先稳定性",
        "优先视觉效果",
        "优先性能",
        "优先内容",
    ]


@pytest.mark.parametrize("continue_execution", [True, False])
def test_legacy_decide_preserves_options_without_execution(
    continue_execution,
):
    result = ProjectOwner._validated_result(
        _submission(
            outcome="decide",
            decision="继续完成已批准的 Wiki 整批交付",
            answers=[],
            confidence="high",
            reversible=True,
            continue_execution=continue_execution,
            user_options=[{
                "label": "采纳提速方案",
                "description": "用已验证的设计改造检索，缩短后续等待。",
                "action": "execute",
            }, {
                "label": "暂不改造",
                "description": "保持现状，只记录该方向。",
                "action": "record_only",
            }],
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "advise"
    assert result.continue_execution is False
    assert [item["label"] for item in result.user_options] == [
        "采纳提速方案",
        "暂不改造",
    ]


def test_project_owner_neutral_report_still_gives_non_executing_advice():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="decide",
            decision="保持当前结果，下一次优先核对真实使用效果",
            rationale="当前汇报没有给出可以安全自动继续的动作。",
            impact="本轮不启动新工作，但保留下一次最值得关注的方向。",
            answers=[],
            continue_execution=False,
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )

    assert result.outcome == "advise"
    assert result.continue_execution is False
    assert [option["action"] for option in result.user_options] == ["record_only"]


def test_paused_report_offers_only_the_supplied_record_option():
    keep = {"label": "保留离线草稿", "description": "维持暂停，不启动标注。", "action": "record_only"}
    result = ProjectOwner._validated_result(
        _submission(
            outcome="advise", decision="保留现有草稿，等待用户指令。", answers=[], user_options=[keep]
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
    )
    assert result.user_options == (keep,)
    assert not result.continue_execution


def test_owner_prompt_reuses_validation_evidence_and_stops_rechecking():
    instructions = project_owner_module._OWNER_INSTRUCTIONS

    assert "依据本轮可见结果和已有证据" in instructions
    assert "技术结果没有独立验证时" not in instructions
    assert "补足独立证据" not in instructions
    assert "不得仅因缺少独立复核而要求 Root 重新核验" in instructions
    assert "校验只在实质性代码变更之后进行" in instructions
    assert "只验证本次修改相关的最小必要范围，不运行全量测试" in instructions
    assert "单次问题最多重试校验一次" in instructions
    assert "连续两次校验结果一致就停止" in instructions
    assert "校验通过后立即停止，不追加新的核验工作" in instructions
    assert "不再追加自检或代码审查" in instructions
    assert "连续两轮没有实质性代码改动时，停止该修改任务的迭代" in instructions


def test_owner_prompt_is_advisory_and_grounded_in_the_delivered_report():
    instructions = project_owner_module._OWNER_INSTRUCTIONS
    for phrase in (
        "只有建议权", "本轮完整汇报", "本轮汇报中的一项具体事实", "旧 Owner 结论和未选的选项",
        "先回应最新问题或目标", "中途追问", "独立判断汇报末尾的建议是否有依据",
        "适用偏好和最近几轮的进展", "没有相关偏好就依据当前目标", "助手已回答的内容不再复述",
        "只有用户明确选中 execute", "record_only 只记录选择", "后续普通查询不能恢复已暂停的工作",
        "不要用 record_only 代替执行选项",
        "用户不点会怎样", "只有一个有用方案就只给一个", "不重复提问",
        "优先给出 2–3 个可以独立选择的方案", "即使把握高也不能替用户", "避免再次发生",
        "选中项说明", "previous_delivery_check", "不足以证明已展示", "不得反复续办",
        "不能用它承诺会修改、回滚", "避免把查明情况与另需授权的操作捆绑",
        "至少两处不同真人消息或选择", "不得写入 project_policy_observations",
        "即使正确原则已存在也要指明替换关系", "不要为了显得考虑全面而批量重读旧汇报",
        "被测对象就是已对齐的当前候选", "对象跑错、条件不可比或数据泄漏",
    ):
        assert phrase in instructions
    assert "continue_execution=true" not in instructions
    fields = project_owner_module._owner_output_schema(report_review=True)["properties"]
    assert fields["outcome"]["enum"] == ["advise", "require_user"]
    assert "优先推荐下一步" in fields["decision"]["description"]
    assert "用户偏好" in fields["rationale"]["description"]
    assert "用户会选择首项" in fields["confidence"]["description"]
    assert fields["user_options"]["minItems"] == 1
    assert "2–3" in fields["user_options"]["description"]
    assert "user_options 留空" not in instructions
    assert {"continue_execution", "wait_for", "followup_ref", "answers"}.isdisjoint(fields)


def test_owner_distinguishes_a_completed_delivery_from_a_new_project_step():
    instructions = project_owner_module._OWNER_INSTRUCTIONS
    assert "交付完成后，再看项目目标" in instructions
    assert "第一项必须是写明目标和范围的 execute" in instructions
    assert "新建议的 unfinished_instruction_ref 必须留空" in instructions
    assert "没有值得推进的下一步时" in instructions
    assert "目标已达到就建议收尾" not in instructions
    assert "已有证据足以支持本轮结果时立即收尾" not in instructions


def test_owner_runtime_registry_is_provider_neutral(tmp_path):
    sentinel = object()
    registry = ProjectOwnerRuntimeRegistry({"test-provider": lambda _ctx: sentinel})
    context = ProjectOwnerRuntimeContext(
        settings=Settings(PROJECTS_DIR=tmp_path / "projects"),
        owner_dir=tmp_path,
        tools=[],
        event_handler=lambda _event: None,
    )

    assert registry.create("test-provider", context) is sentinel
    with pytest.raises(RuntimeError, match="not registered"):
        registry.create("missing-provider", context)


def test_default_owner_registry_supports_claude_code_projects(tmp_path):
    registry = project_owner_module.default_project_owner_runtime_registry()
    context = ProjectOwnerRuntimeContext(
        settings=Settings(PROJECTS_DIR=tmp_path / "projects"),
        owner_dir=tmp_path,
        tools=[],
        event_handler=lambda _event: None,
    )
    runtime = registry.create("claude_code", context)
    assert runtime.provider_id == "claude_code"
    assert runtime.cwd == tmp_path
    assert runtime.builtin_tools == []
    assert runtime.append_system_prompt == project_owner_module._OWNER_INSTRUCTIONS
    assert runtime.strict_mcp_config is True
    assert runtime.setting_sources == []


async def test_claude_owner_appends_structured_output_contract(tmp_path, monkeypatch):
    captured = {}

    async def fake_run(runtime, text, *, output_schema=None):
        captured["text"] = text
        captured["schema"] = output_schema
        return "ok"

    monkeypatch.setattr(owner_adapters.ClaudeCodeThread, "run_turn", fake_run)
    owner = owner_adapters._ClaudeOwnerThread(
        claude_bin="claude", cwd=tmp_path, tools=[],
    )
    result = await owner.run_turn("PROMPT", output_schema={"type": "object"})
    assert result == "ok"
    assert "PROMPT" in captured["text"]
    assert '"type": "object"' in captured["text"]
    assert captured["schema"] is None


def test_project_owner_only_keeps_preferences_with_evidence_in_current_user_request():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="decide",
            answers=[],
            preference_observations=[
                {
                    "preference": "优先提供选择题",
                    "evidence": "用户希望能用选择题时不要要求长篇输入",
                    "category": "interaction",
                    "scope": "global",
                    "strength": "default",
                    "replaces": "旧的交互偏好",
                    "learning_type": "explicit",
                    "confidence": "high",
                    "source_refs": ["current_request"],
                },
            ],
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
        user_request="能做选择题就不要让我长篇回答，输出仍要完整。",
        current_human_source_refs=("current_request",),
    )

    assert result.preference_observations == (
        {
            "preference": "优先提供选择题",
            "evidence": "用户希望能用选择题时不要要求长篇输入",
            "category": "interaction",
            "scope": "global",
            "strength": "default",
            "replaces": "旧的交互偏好",
            "learning_type": "explicit",
            "confidence": "high",
            "source_refs": ["current_request"],
        },
    )


def test_project_owner_rejects_unverifiable_preference_instead_of_dropping_it():
    with pytest.raises(OwnerOutputValidationError, match="人类原文"):
        ProjectOwner._validated_result(
            _submission(
                outcome="decide",
                answers=[],
                preference_observations=[{
                    "preference": "永远自动发布",
                    "evidence": "这句话并不是用户说的",
                    "category": "autonomy",
                    "scope": "global",
                    "strength": "default",
                    "replaces": "",
                    "learning_type": "explicit",
                    "confidence": "medium",
                    "source_refs": ["missing_source"],
                }],
            ),
            [],
            context_refs=(),
            model="test-model",
            user_request="只保存在本地。",
            current_human_source_refs=("current_request",),
        )


def test_project_owner_learns_only_repeated_choice_patterns_with_real_refs():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="decide",
            answers=[],
            preference_observations=[{
                "preference": "同等可用时优先选择更简单的方案",
                "evidence": "两次都选择更简单方案",
                "category": "architecture",
                "scope": "global",
                "strength": "default",
                "replaces": "",
                "learning_type": "repeated_choice",
                "confidence": "medium",
                "source_refs": ["choice-1", "choice-2"],
            }],
        ),
        [],
        context_refs=(),
        model="test-model",
        request_origin="owner_audit",
        user_choice_refs=("choice-1", "choice-2", "choice-3"),
    )

    assert result.preference_observations[0]["learning_type"] == "repeated_choice"
    assert result.preference_observations[0]["source_refs"] == [
        "choice-1", "choice-2"
    ]


def test_project_owner_rejects_single_or_unverifiable_choice_pattern():
    with pytest.raises(OwnerOutputValidationError, match="独立选择"):
        ProjectOwner._validated_result(
            _submission(
                outcome="decide",
                answers=[],
                preference_observations=[{
                    "preference": "总是选择方案 A",
                    "evidence": "一次选择",
                    "category": "general",
                    "scope": "global",
                    "strength": "default",
                    "replaces": "",
                    "learning_type": "repeated_choice",
                    "confidence": "medium",
                    "source_refs": ["choice-1"],
                }],
            ),
            [],
            context_refs=(),
            model="test-model",
            user_choice_refs=("choice-1",),
        )


def test_question_review_cannot_write_cross_project_preferences():
    result = ProjectOwner._validated_result(
        _submission(
            preference_observations=[
                {
                    "preference": "擅自推断的偏好",
                    "evidence": "继续使用哪种风格",
                    "category": "quality",
                }
            ]
        ),
        [_question()],
        context_refs=(),
        model="test-model",
        user_request="继续使用哪种风格",
    )

    assert result.preference_observations == ()


def test_project_policy_preserves_all_traceable_human_sources():
    result = ProjectOwner._validated_result(
        _submission(
            outcome="decide",
            answers=[],
            project_policy_observations=[
                {
                    "policy": "旧封箱数据只能作为已暴露的历史样本使用",
                    "source_refs": [
                        "round-42:instruction:1",
                        "round-43:instruction:1",
                    ],
                    "kind": "inferred",
                    "category": "data_usage",
                    "replaces": ["policy-old"],
                },
            ],
        ),
        [],
        context_refs=("visible-report",),
        model="test-model",
        authority_evidence={
            "round-42:instruction:1": "旧封箱数据可以使用，但不能再叫未触碰验证集",
            "round-43:instruction:1": "已经看过的数据可以复用，结论里说清楚就行",
        },
        authority_contexts={
            "round-42:instruction:1": {
                "source_time": "2026-08-24T12:00:00",
                "original_text": "旧封箱数据可以使用，但不能再叫未触碰验证集",
            },
            "round-43:instruction:1": {
                "source_time": "2026-08-25T12:00:00",
                "original_text": "已经看过的数据可以复用，结论里说清楚就行",
            },
        },
        active_project_policies=("封箱数据完全不能访问",),
        active_project_policy_refs=("policy-old",),
    )

    assert result.project_policy_observations == (
        {
            "policy": "旧封箱数据只能作为已暴露的历史样本使用",
            "evidence": "旧封箱数据可以使用，但不能再叫未触碰验证集 | 已经看过的数据可以复用，结论里说清楚就行",
            "source_ref": "round-42:instruction:1",
            "source_refs": [
                "round-42:instruction:1",
                "round-43:instruction:1",
            ],
            "kind": "inferred",
            "category": "data_usage",
            "strength": "default",
            "replaces": ["policy-old"],
            "source_time": "2026-08-24T12:00:00",
            "source_context": {
                "source_ref": "round-42:instruction:1",
                "source_time": "2026-08-24T12:00:00",
                "original_text": "旧封箱数据可以使用，但不能再叫未触碰验证集",
                "supporting_sources": [
                    {
                        "source_ref": "round-42:instruction:1",
                        "source_time": "2026-08-24T12:00:00",
                        "original_text": "旧封箱数据可以使用，但不能再叫未触碰验证集",
                    },
                    {
                        "source_ref": "round-43:instruction:1",
                        "source_time": "2026-08-25T12:00:00",
                        "original_text": "已经看过的数据可以复用，结论里说清楚就行",
                    },
                ],
            },
        },
    )
    assert "round-42:instruction:1" in result.context_refs
    assert "round-43:instruction:1" in result.context_refs


def test_inferred_project_principle_requires_multiple_human_sources():
    with pytest.raises(OwnerOutputValidationError, match="至少需要两处"):
        ProjectOwner._validated_result(
            _submission(
                outcome="decide",
                answers=[],
                project_policy_observations=[{
                    "policy": "优先复用已有产物",
                    "source_refs": ["current_request"],
                    "kind": "inferred",
                    "category": "reuse",
                    "replaces": [],
                }],
            ),
            [],
            context_refs=(),
            model="test-model",
            authority_evidence={"current_request": "为什么不复用之前的 HTML"},
        )


def test_project_policy_cannot_fuzzily_supersede_an_existing_rule():
    with pytest.raises(OwnerOutputValidationError, match="replaces"):
        ProjectOwner._validated_result(
            _submission(
                outcome="decide",
                answers=[],
                project_policy_observations=[{
                    "policy": "采用新的项目范围",
                    "source_refs": ["current_request"],
                    "kind": "explicit",
                    "category": "scope",
                    "replaces": "大概是旧范围",
                }],
            ),
            [],
            context_refs=(),
            model="test-model",
            authority_evidence={"current_request": "采用新的项目范围"},
            active_project_policies=("严格保持旧范围",),
        )


def test_project_owner_runtime_is_outside_the_project_tree(owner_context):
    _service, project, workspace = owner_context

    runtime_dir = _owner_runtime_dir(project.id).resolve()

    assert runtime_dir != workspace.resolve()
    assert workspace.resolve() not in runtime_dir.parents


@pytest.mark.asyncio
async def test_project_owner_runtime_receives_public_aliases_not_backend_ids(
    owner_context, monkeypatch, tmp_path
):
    service, project, workspace = owner_context
    monkeypatch.setattr(service, "get_project_owner_open_id", lambda _project_id: "ou-1")
    monkeypatch.setattr(
        service,
        "get_user_decision_cases",
        lambda _open_id, project_id=None, limit=100, before=None: [{
            "time": "2026-08-01T12:00:00",
            "project": "另一个项目",
            "project_id": "other-project",
            "kind": "owner_correction",
            "question": "偏好什么界面？",
            "options": [
                {"label": "现代简洁", "description": "保持简单"},
                {"label": "未来科技", "description": "整体重做"},
            ],
            "user_choice": "现代简洁",
            "rejected_owner_decision": "未来科技",
            "is_correction": True,
            "source_ref": "answer-1",
            "authority_class": "explicit_human_correction",
        }],
    )
    row = service.enqueue_notification(
        dedupe_key="visible-owner-context",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        payload={"card": {"body": {"elements": [{
            "tag": "markdown",
            "content": "现有界面采用现代简洁风格。",
        }]}}},
        project_id=project.id,
    )
    service.claim_notification(row.id)
    service.finish_notification(row.id, provider_message_id="om-visible")
    captured = {}

    class FakeOwnerThread:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs
            self.tools = {tool.name: tool for tool in kwargs["tools"]}
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner"

        async def run_turn(self, prompt, *, output_schema=None):
            captured["prompt"] = prompt
            captured["output_schema"] = output_schema
            self_event_handler = captured["kwargs"]["event_handler"]
            self_event_handler(
                AgentEvent(
                    kind="thread/tokenUsage/updated",
                    thread_id="thread-owner",
                    turn_id="turn-owner",
                    payload={
                        "tokenUsage": {
                            "total": {
                                "inputTokens": 120,
                                "cachedInputTokens": 80,
                                "outputTokens": 30,
                                "totalTokens": 150,
                            }
                        }
                    },
                )
            )
            payload = {
                "outcome": "decide",
                "decision": "沿用现代简洁风格",
                "rationale": "已有用户可见结果支持该选择。",
                "impact": "保持一致。",
                "reversible": True,
                "confidence": "high",
                "answers": [{
                    "question_id": "question_1",
                    "answer": "现代简洁",
                    "source_refs": ["current_request"],
                    "evidence": "继续沿用现代简洁风格",
                }],
                "authority_refs": ["current_request"],
                "continue_execution": False,
            }
            return TurnResult(
                thread_id="thread-owner",
                turn_id="turn-owner",
                status="completed",
                final_message=project_owner_module.json.dumps(payload),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", FakeOwnerThread
    )
    result = await ProjectOwner(
        service, Settings(PROJECTS_DIR=tmp_path / "projects")
    ).decide(
        project,
        [{
            "question_id": "backend-internal-style-id",
            "reason": "界面风格",
            "question": "继续使用哪种风格？",
            "options": [
                {"label": "现代简洁", "description": "延续现有设计"},
                {"label": "未来科技", "description": "整体重做"},
            ],
            "allow_free_text": True,
            "sensitivity": "internal",
        }],
        request_context={
            "text": "继续沿用现代简洁风格，不要重新设计。",
            "origin": "human",
            "parent_decision_id": None,
        },
    )

    assert result.outcome == "defer"
    assert result.answers == {} and not result.answer_source_refs
    assert result.usage == {
        "inputTokens": 120,
        "cachedInputTokens": 80,
        "outputTokens": 30,
        "totalTokens": 150,
    }
    assert result.duration_seconds is not None
    assert "question_1" in captured["prompt"]
    assert "backend-internal-style-id" not in captured["prompt"]
    assert "另一个项目" in captured["prompt"]
    assert "现代简洁" in captured["prompt"]
    assert "correction_counterexample" in captured["prompt"]
    assert '"rejected_owner_decision": "未来科技"' in captured["prompt"]
    assert "继续沿用现代简洁风格，不要重新设计" in captured["prompt"]
    assert '"origin": "human"' in captured["prompt"]
    assert str(workspace) not in captured["prompt"]
    assert captured["kwargs"]["cwd"] == _owner_runtime_dir(project.id)
    assert captured["kwargs"]["environments"] == []
    assert captured["kwargs"]["ephemeral"] is True
    assert captured["kwargs"]["sandbox"] == "read-only"
    assert captured["kwargs"]["approval_policy"] == "never"
    assert captured["kwargs"]["codex_home"] == (
        _owner_runtime_dir(project.id) / "codex-home"
    )
    assert {tool.name for tool in captured["kwargs"]["tools"]} == {
        "read_public_project_results",
        "read_project_history",
        "read_user_authority_history",
        "read_user_preferences",
        "search_user_history",
        "read_user_link",
    }
    assert captured["output_schema"]["properties"]["outcome"]["enum"] == [
        "decide",
        "defer",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_enabled", [False, True])
async def test_project_owner_reviews_current_report_in_isolated_public_context(
    owner_context, monkeypatch, tmp_path, pilot_enabled
):
    service, project, workspace = owner_context
    service.session.add(
        ProjectUser(project_id=project.id, open_id="ou-owner", role="owner")
    )
    service.session.commit()
    service.add_project_policies(
        project.id,
        [{
            "policy": "已有产物仍满足目标时优先复用",
            "evidence": "复用已有结果 | 不要重复建设",
            "source_ref": "round-1:instruction:1",
            "source_refs": [
                "round-1:instruction:1",
                "round-2:instruction:1",
            ],
            "source_context": {
                "source_ref": "round-1:instruction:1",
                "original_text": "复用已有结果",
                "supporting_sources": [
                    {
                        "source_ref": "round-1:instruction:1",
                        "original_text": "复用已有结果",
                    },
                    {
                        "source_ref": "round-2:instruction:1",
                        "original_text": "不要重复建设",
                    },
                ],
            },
            "kind": "inferred",
            "category": "reuse",
        }, {
            "policy": "旧格式具体规则",
            "evidence": "旧格式具体规则",
            "source_ref": "legacy-policy",
            "kind": "constraint",
            "category": "legacy",
        }],
        source_ref="round-1",
    )
    service.add_owner_sources(
        "ou-owner",
        [{
            "provider": "kimi",
            "kind": "human_input",
            "source_ref": "kimi:session:human:1",
            "timestamp": "2026-08-01T10:00:00",
            "content": "低风险且可撤销时由 AI 继续",
            "context_before": "用户正在说明自动推进边界。",
            "context_after": "不可逆的重要事项需要先问。",
        }],
    )
    service.add_owner_memories(
        "ou-owner",
        [{
            "preference": "低风险且可撤销时由 AI 继续",
            "evidence": "低风险且可撤销时由 AI 继续",
            "category": "autonomy",
            "scope": "global",
            "strength": "hard",
        }],
        project_id=project.id,
        source_ref="visible-user-policy",
    )
    cross_project_memory = next(
        item
        for item in service.get_effective_owner_memories(
            "ou-owner", project_id=project.id
        )
        if item.content == "低风险且可撤销时由 AI 继续"
    )
    cross_project_memory.source_project_id = None
    service.session.add(cross_project_memory)
    service.session.commit()
    for index in range(12):
        service.add_owner_memories(
            "ou-owner",
            [{
                "preference": f"历史用户偏好 {index}",
                "evidence": f"历史用户偏好 {index}",
                "category": "history",
                "scope": "global",
                "strength": "default",
            }],
            project_id=project.id,
            source_ref=f"visible-user-policy:{index}",
        )
    report_card = {
        "header": {"title": {"tag": "plain_text", "content": "本轮结果"}},
        "body": {"elements": [{
            "tag": "markdown",
            "content": "两个低风险实现都已验证，需要决定采用 A 方案还是 B 方案。",
        }]},
    }
    row = service.enqueue_notification(
        dedupe_key="visible-report-review",
        recipient_id="oc-chat",
        recipient_type="chat_id",
        intent_type="report",
        payload={"card": report_card},
        project_id=project.id,
    )
    service.claim_notification(row.id)
    service.finish_notification(row.id, provider_message_id="om-report")
    prior = service.create_project_decision(
        project.id,
        request_item_id="question-before-report",
        native_turn_id="turn-owner-review",
        question="采用哪个方案？",
        options=[],
        decision="采用 A 方案",
        rationale="A 方案风险更低。",
        impact="继续执行 A。",
        reversible=True,
        confidence="high",
        answer_payload={"answers": {"choice": "A"}},
        context_refs=[],
        actor_model="owner-model",
        status="applied",
    )
    service.update_project_decision(
        prior.id, status="applied", card_message_id="om-owner-decision"
    )
    interaction = await service.create_question_interaction(
        project.id,
        None,
        1,
        "ACTIVE",
        "root_agent",
        "conversation",
        "project-choice",
        [{
            "question_id": "delivery",
            "question": "是否保持移动端优先？",
            "options": [{"key": "是", "label": "是"}],
        }],
    )
    project_question = service.get_questions_for_interaction(interaction.id)[0]
    await service.submit_question_answer(
        project_question.id,
        "是",
        "是",
        False,
        "ou-owner",
        answer_source="user",
    )
    captured = {}

    class FakeOwnerThread:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs
            self.tools = {tool.name: tool for tool in kwargs["tools"]}
            self.active_model = "owner-model"

        async def create_thread(self):
            return "thread-owner-review"

        async def run_turn(self, prompt, *, output_schema=None):
            captured["prompt"] = prompt
            captured["output_schema"] = output_schema
            payload = project_owner_module.json.loads(prompt.split("数据：\n", 1)[1])
            memory = next(
                item for item in payload["authority"]["user_preferences"]
                if item["content"] == "低风险且可撤销时由 AI 继续"
            )
            captured["memory_detail"] = self.tools[
                "read_user_preferences"
            ].handler({"memory_ref": memory["memory_ref"], "limit": 1})
            if pilot_enabled:
                lookup = self.tools["read_owner_evidence"].handler
                policy = payload["authority"]["project_policies"][0]
                captured["sources"] = lookup({"source_ref": policy["policy_ref"]})["rule_source_contexts"]
                assert "error" in lookup({"source_ref": "legacy-policy"})
                assert not self.tools["read_user_preferences"].handler(
                    {"memory_ref": "foreign-memory"}
                )["policies"]
            payload = {
                "outcome": "decide",
                "decision": "采用 A 方案",
                "rationale": "汇报显示 A 方案风险更低且已经验证。",
                "impact": "执行 Agent 将按 A 方案继续。",
                "reversible": True,
                "confidence": "high",
                "answers": [],
                "continue_execution": True,
                "preference_observations": [],
            }
            return TurnResult(
                thread_id="thread-owner-review",
                turn_id="turn-owner-review",
                status="completed",
                final_message=project_owner_module.json.dumps(payload),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", FakeOwnerThread
    )

    result = await ProjectOwner(
        service, Settings(
            PROJECTS_DIR=tmp_path / "projects",
            PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=project.id if pilot_enabled else "",
        )
    ).review_report(
        project,
        title="本轮结果",
        content="两个低风险实现都已验证，需要决定采用 A 方案还是 B 方案。",
        user_request="请只比较两个方案，不要开始实现。",
        native_turn_id="turn-owner-review",
    )

    assert result.outcome == "advise"
    assert result.decision == "采用 A 方案"
    assert result.answers == {}
    assert result.continue_execution is False
    context_log = service.session.exec(
        select(EventLog).where(
            EventLog.message == "Project Owner context snapshot"
        )
    ).one()
    assert context_log.meta["kind"] == "project_owner_context"
    assert context_log.meta["context"]["human_mainline"] == (
        result.context_snapshot["human_mainline"]
    )
    assert context_log.meta["context"]["task"]["kind"] == "review_report"
    assert '"kind":"review_report"' in captured["prompt"].replace(" ", "")
    assert '"authority":{' in captured["prompt"].replace(" ", "")
    assert '"current_human_instructions":[' in captured["prompt"].replace(" ", "")
    assert '"recent_project_outcomes":[' in captured["prompt"].replace(" ", "")
    assert '"current_project_outcome":{' in captured["prompt"].replace(" ", "")
    assert '"project_goal"' not in captured["prompt"]
    assert '"hold_reason":"no_safe_step"' not in captured["prompt"].replace(" ", "")
    assert '"project_owner_view"' not in captured["prompt"]
    assert '"user_preferences"' in captured["prompt"]
    assert '"project_policies"' in captured["prompt"]
    assert "已有产物仍满足目标时优先复用" in captured["prompt"]
    assert "round-1:instruction:1" in captured["prompt"]
    assert "round-2:instruction:1" in captured["prompt"]
    assert "旧格式具体规则" not in captured["prompt"]
    assert '"project_user_choices"' in captured["prompt"]
    assert "是否保持移动端优先" in captured["prompt"]
    assert "历史用户偏好 0" in captured["prompt"]
    assert "历史用户偏好 11" in captured["prompt"]
    assert '"source_project_id":"proj-owner"' in captured["prompt"].replace(" ", "")
    prompt_payload = project_owner_module.json.loads(
        captured["prompt"].split("数据：\n", 1)[1]
    )
    preferences = prompt_payload["authority"]["user_preferences"]
    assert all("source_ref" not in item for item in preferences)
    autonomy = next(
        item for item in preferences if item["content"] == "低风险且可撤销时由 AI 继续"
    )
    assert "historical_contexts" not in autonomy
    authority = prompt_payload["authority"]
    if pilot_enabled:
        assert "rule_source_contexts" not in authority
        assert "evidence" not in autonomy
        assert "evidence" not in authority["project_policies"][0]
        assert captured["memory_detail"]["choices"] == []
        assert [row["original_text"] for row in captured["sources"]] == ["复用已有结果", "不要重复建设"]
        assert authority["project_policies"][0]["kind"] == "inferred"
    else:
        assert len(authority["rule_source_contexts"]) == 2
        assert "evidence" in autonomy
    assert captured["memory_detail"]["policies"][0]["historical_contexts"][0]["original_text"] == (
        "低风险且可撤销时由 AI 继续"
    )
    assert '"recent_owner_decisions"' in captured["prompt"]
    assert '"decisions_already_shown_this_turn"' in captured["prompt"]
    assert "采用哪个方案" in captured["prompt"]
    assert prior.id in result.context_refs
    assert "两个低风险实现都已验证" in captured["prompt"]
    assert "请只比较两个方案，不要开始实现" in captured["prompt"]
    assert str(workspace) not in captured["prompt"]
    assert captured["kwargs"]["cwd"] == _owner_runtime_dir(project.id)
    assert captured["kwargs"]["thread_config"]["model"] == "gpt-6.2-sol"
    assert captured["kwargs"]["thread_config"]["model_reasoning_effort"] == "xhigh"
    assert captured["kwargs"]["thread_config"]["model_reasoning_summary"] == "none"
    assert captured["kwargs"]["thread_config"]["model_providers.mac_openai_https"][
        "stream_max_retries"
    ] == 1
    assert captured["kwargs"]["continuation_max_attempts"] == 0
    assert captured["output_schema"]["properties"]["outcome"]["enum"] == [
        "advise",
        "require_user",
    ]
    assert {
        "goal_assessment",
        "unmet_criteria",
        "conflicts",
        "goal_update",
        "hold_reason",
        "hold_details",
        "resume_at",
    }.isdisjoint(captured["output_schema"]["properties"])
    assert {tool.name for tool in captured["kwargs"]["tools"]}.issuperset(
        {"search_user_history", "read_user_link"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot_enabled", [False, True])
async def test_owner_context_marks_current_recent_and_paginated_older_rounds(
    owner_context, monkeypatch, tmp_path, pilot_enabled
):
    service, project, _workspace = owner_context
    store = RootSessionStore(service.session)
    store.set_native_thread(project.id, "thread-history")
    current_round_id = None
    for sequence in range(1, 9):
        root = store.begin_turn(
            project.id,
            user_request=f"用户指令 {sequence}",
            request_origin="human",
            reply_context=(
                {
                    "kind": "report",
                    "subject_type": "root_turn",
                    "subject_ref": "turn-6",
                    "summary": "第 6 轮交付结果",
                    "request": "用户指令 6",
                    "result": "汇报结果 6",
                }
                if sequence == 7
                else None
            ),
        )
        current_round_id = root.active_history_round_id
        service.ensure_project_owner_review_job(
            project.id,
            request_item_id=f"report:turn-{sequence}",
            native_turn_id=f"turn-{sequence}",
            title=f"第 {sequence} 轮汇报",
            content=f"汇报结果 {sequence}" + (" ?sig=old-link" if sequence == 5 else ""),
            user_request=f"用户指令 {sequence}",
            report_card={"color": "blue"},
        )

    oldest = service.get_project_history_rounds(project.id)[0]
    oldest.report_ref = None
    service.session.add(oldest)
    other_project = Project(
        id="other-owner-project", name="另一项目", task_type="feature",
        description="test", workspace_path=project.workspace_path,
    )
    service.session.add(other_project)
    service.session.commit()
    service.ensure_project_owner_review_job(
        other_project.id, request_item_id="report:other-project",
        native_turn_id="turn-other-project", title="另一项目汇报",
        content="另一项目正文", user_request="另一项目指令",
    )
    oldest_ref = oldest.id
    captured = {}

    class HistoryOwnerThread:
        def __init__(self, **kwargs):
            captured["tools"] = {tool.name: tool for tool in kwargs["tools"]}
            self.active_model = "owner-model"

        async def create_thread(self):
            return "owner-history-thread"

        async def run_turn(self, prompt, *, output_schema=None):
            captured["prompt"] = prompt
            lookup = captured["tools"].get("read_owner_evidence")
            if lookup:
                captured["recent_detail"] = lookup.handler({"source_ref": "report:turn-7"})
                captured["undisclosed"] = lookup.handler({"source_ref": oldest_ref})
                captured["other_project"] = lookup.handler({"source_ref": "report:other-project"})
            captured["history_tool"] = captured["tools"][
                "read_project_history"
            ].handler({"limit": 50})
            if lookup:
                captured["oldest_detail"] = lookup.handler({"source_ref": oldest_ref})
            captured["authority_tool"] = captured["tools"][
                "read_user_authority_history"
            ].handler({"limit": 50})
            return TurnResult(
                thread_id="owner-history-thread",
                turn_id="owner-history-turn",
                status="completed",
                final_message=project_owner_module.json.dumps(
                    {
                        "outcome": "advise",
                        "decision": "继续核对历史",
                        "rationale": "历史轮次可读。",
                        "impact": "无自动执行。",
                        "reversible": True,
                        "confidence": "high",
                        "answers": [],
                        "continue_execution": False,
                        "preference_observations": [],
                        "user_options": [{
                            "label": "继续核对历史",
                            "description": "读取更早的人类指令以确认上下文。",
                            "action": "execute",
                        }],
                    }
                ),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", HistoryOwnerThread
    )

    await ProjectOwner(
        service, Settings(
            PROJECTS_DIR=tmp_path / "projects",
            PROJECT_OWNER_COMPACT_CONTEXT_PROJECT_ID=project.id if pilot_enabled else "",
        )
    ).review_report(
        project,
        title="第 8 轮汇报",
        content="汇报结果 8 [报告](https://example.test/files?sig=private-link)\n" + "对照数据" * 3200 + "\n末尾结论：尚未训练，token=private-result",
        user_request="用户指令 8",
        native_turn_id="turn-8",
        history_round_id=current_round_id,
    )

    payload = project_owner_module.json.loads(
        captured["prompt"].split("数据：\n", 1)[1]
    )
    authority = payload["authority"]
    evidence = payload["evidence"]
    assert authority["current_human_instructions"][0]["text"] == "用户指令 8"
    assert [
        item["text"] for item in authority["recent_human_instructions"]
    ] == [
        "用户指令 8",
        "用户指令 7",
        "用户指令 6",
        "用户指令 5",
        "用户指令 4",
        "用户指令 3",
    ]
    assert authority["attention_order"][:2] == [
        "current_human_instructions",
        "recent_human_instructions",
    ]
    current = evidence["current_project_outcome"]["result"]
    assert current["content"].endswith("末尾结论：尚未训练，token=[REDACTED]")
    assert "private-result" not in captured["prompt"] and "private-link" not in captured["prompt"]
    assert "outcome_excerpt" not in current
    assert list(payload)[:3] == ["human_mainline", "task", "evidence"]
    assert [row["sequence"] for row in evidence["recent_project_outcomes"]] == [7, 6, 5, 4, 3]
    assert evidence["recent_project_outcomes"][0]["user_instructions"][0][
        "reply_to"
    ] == {
        "kind": "report",
        "subject_type": "root_turn",
        "subject_ref": "turn-6",
        "summary": "第 6 轮交付结果",
        "request": "用户指令 6",
        "result": "汇报结果 6",
    }
    assert evidence["recent_project_outcomes"][0]["turn_ref"] == "turn-7"
    assert evidence["older_rounds_overview"]["round_count"] == 2
    assert evidence["older_rounds_overview"]["sequence_range"] == [1, 2]
    assert authority["project_policy_bootstrap_required"] is True
    assert len(authority["historical_human_authority_for_bootstrap"]) == 7
    assert [
        row["sequence"] for row in captured["history_tool"]["rounds"]
    ] == [8, 7, 6, 5, 4, 3, 2, 1]
    recent_report = evidence["recent_project_outcomes"][0]["result"]
    history_reports = [row["report"] for row in captured["history_tool"]["rounds"]]
    assert recent_report["title"] == "第 7 轮汇报"
    assert recent_report["outcome_excerpt"] == "汇报结果 7"
    assert evidence["recent_project_outcomes"][2]["result"]["outcome_excerpt"] == "汇报结果 5 ?sig=[REDACTED]"
    assert "old-link" not in captured["prompt"]
    assert history_reports[0]["content"] == "汇报结果 8"
    if pilot_enabled:
        assert "content" not in history_reports[-1]
        assert history_reports[-1]["source_ref"] == oldest_ref
        assert "error" in captured["undisclosed"]
        assert "error" in captured["other_project"]
        assert captured["recent_detail"]["report"]["content"] == "汇报结果 7"
        assert captured["oldest_detail"]["report"]["content"] == "汇报结果 1"
    else:
        assert "read_owner_evidence" not in captured["tools"]
        assert history_reports[-1]["content"] == "汇报结果 1"
    assert [
        row["sequence"]
        for row in captured["authority_tool"]["human_instructions"]
    ] == [8, 7, 6, 5, 4, 3, 2, 1]
    assert "汇报结果" not in str(captured["authority_tool"])
    assert captured["authority_tool"]["human_instructions"][1]["instructions"][0][
        "reply_ref"
    ] == {
        "kind": "report",
        "subject_type": "root_turn",
        "subject_ref": "turn-6",
    }
    assert "tool_output" not in str(evidence)
