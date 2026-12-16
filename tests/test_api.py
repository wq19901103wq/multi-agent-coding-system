from contextlib import contextmanager
from datetime import datetime, timedelta
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from mac_system.api.dependencies import (
    get_orchestrator,
    get_project_service,
    require_control_api_token,
)
from mac_system.api.main import app
import mac_system.api.main as api_main
from mac_system.config import Settings
from mac_system.core.project_service import ProjectService
from mac_system.core.project_files import build_project_file_url
from mac_system.models import EventLog, ProjectOwnerReview
from mac_system.runtime_version import source_version


class Orchestrator:
    def __init__(self, service):
        self.project_service = service
        self.runtime = SimpleNamespace()
        self.feishu_bridge = None
        self.cancelled = []

    async def cancel_project(self, project_id, reason=""):
        self.cancelled.append(project_id)
        await self.project_service.cancel_project(project_id, reason)

    async def tick(self, project_id):
        return None


@pytest.fixture
def api(tmp_path):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    service = ProjectService(session)
    service.settings = Settings(
        PROJECTS_DIR=tmp_path / "projects",
        GIT_USER_NAME="MAC Test",
        GIT_USER_EMAIL="mac-test@example.com",
    )
    service.settings.projects_dir.mkdir()
    orchestrator = Orchestrator(service)
    app.dependency_overrides[get_project_service] = lambda: service
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    app.dependency_overrides[require_control_api_token] = lambda: None
    client = TestClient(app)
    yield client, service, orchestrator
    app.dependency_overrides.clear()
    session.close()


@pytest.mark.asyncio
async def test_restart_preserves_live_forms_and_repairs_only_matching_withdrawals(api, monkeypatch):
    from mac_system.core.root_sessions import RootSessionStore, recover_interrupted_native_turns
    from mac_system.models import ASYNC_USER_INPUT_STAGE, CardProjection, Project

    _, service, _ = api
    session = service.session
    project = Project(id="p", name="demo", workspace_path="/tmp/demo", feishu_chat_id="oc-chat")
    session.add(project)
    session.commit()
    store = RootSessionStore(session)
    store.set_native_thread("p", "thread")
    store.begin_turn("p", user_request="继续")
    store.set_turn("p", turn_id="turn", status="running")
    forms = {}
    for name in ("live", "withdrawn", "replaced", "obsolete", "answered"):
        form = await service.create_question_interaction(
            "p", None, 1, "ACTIVE", "root_agent", ASYNC_USER_INPUT_STAGE,
            "old-thread" if name == "obsolete" else "thread",
            [{"question_id": "1", "question": "继续吗？"}],
        )
        forms[name] = form
        form.card_message_id = "new" if name == "replaced" else name
        if name == "answered":
            form.status = "answered"
        # Seed historical rows directly, before the live recall hook existed.
        session.add(CardProjection(
            id=name, projection_key=f"question:{form.id}", project_id="p",
            subject_type="question_interaction", subject_id=form.id, card_kind="question",
            provider_message_id=name,
            lifecycle_status="pending" if name in ("live", "obsolete") else "recalled",
        ))
        session.commit()

    recovered = recover_interrupted_native_turns(session)
    assert service.expire_recalled_questions() == 1
    assert service.expire_recalled_questions() == 0
    session.commit()

    @contextmanager
    def scope():
        yield session

    bridge = AsyncMock()
    monkeypatch.setattr(api_main, "session_scope", scope)
    monkeypatch.setattr(api_main, "get_feishu_bot_accounts", lambda _: {"default": object()})
    monkeypatch.setattr(api_main, "create_feishu_bridge", lambda *_: bridge)
    await api_main._reconcile_interrupted_root_cards(recovered)
    bridge.delete_message.assert_awaited_once_with("obsolete")
    assert forms["live"].status == forms["replaced"].status == "pending"
    assert forms["answered"].status == "answered"
    withdrawn = forms["withdrawn"]
    assert withdrawn.status == "expired" and withdrawn.answered_at is None
    assert service.get_questions_for_interaction(withdrawn.id)[0].status == "expired"
    assert not service.claim_question_interaction(withdrawn.id, resolution_source="user:owner")
    assert service.claim_question_interaction(forms["live"].id, resolution_source="user:owner")
    assert await api_main._reconcile_closed_interaction_projections() == 0
    bridge.delete_message.assert_awaited_once_with("obsolete")


def test_health_reports_startup_version(api, monkeypatch):
    client, _, _ = api
    expected = source_version()

    def fail_if_recomputed():
        pytest.fail("/health recomputed the running version from disk")

    monkeypatch.setattr(api_main, "source_version", fail_if_recomputed)
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert isinstance(body["feishu_ws"], dict)
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", body["runtime_version"])
    assert body["runtime_version"] == expected


def test_source_version_covers_paths_and_contents(tmp_path):
    for name in ("checkout", "installed"):
        package = tmp_path / name
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "module.py").write_text("value = 1\n")
    checkout = tmp_path / "checkout"
    installed = tmp_path / "installed"
    expected = source_version(checkout)
    (installed / "module.pyc").write_bytes(b"cached bytecode")
    assert source_version(installed) == expected
    (installed / "module.py").write_text("value = 2\n")
    assert source_version(installed) != expected
    (installed / "module.py").write_text("value = 1\n")
    (installed / "module.py").rename(installed / "renamed.py")
    assert source_version(installed) != expected


def test_signed_project_file_link_opens_without_control_api_token(api):
    client, service, _ = api
    service.settings = Settings(
        _env_file=None,
        PROJECTS_DIR=service.settings.projects_dir,
        GIT_USER_NAME="MAC Test",
        GIT_USER_EMAIL="mac-test@example.com",
        MAC_PUBLIC_BASE_URL="https://mac.example.test",
        MAC_FILE_LINK_SECRET="test-file-secret",
    )
    response = client.post(
        "/projects",
        json={"name": "files", "task_type": "feature", "description": "files"},
    )
    project = service.require_project(response.json()["id"])
    artifact = service.settings.projects_dir / project.id / "README.md"
    artifact.write_text("手机可以打开", encoding="utf-8")
    public_url = build_project_file_url(project, artifact, service.settings)
    assert public_url is not None
    parsed = urlparse(public_url)

    file_response = client.get(f"{parsed.path}?{parsed.query}")

    assert file_response.status_code == 200
    assert file_response.text == "手机可以打开"
    assert file_response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert file_response.headers["content-disposition"].startswith("inline;")
    assert client.get(f"{parsed.path}?sig=wrong").status_code == 403


def test_owner_has_no_goal_driven_wakeup_scheduler():
    assert not hasattr(api_main, "_claim_due_project_owner_review_ids")
    assert not hasattr(api_main, "_drain_project_owner_wakeups")


@pytest.mark.asyncio
@pytest.mark.parametrize("account_available", [True, False])
async def test_restart_keeps_root_and_owner_in_account_process(api, monkeypatch, account_available):
    import asyncio
    import threading
    from unittest.mock import Mock
    import mac_system.core.root_agent as root_agent
    import mac_system.agents.runtime as runtime_module
    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.feishu.accounts import FeishuBotAccount
    from mac_system.models import Project

    _, service, _ = api
    bind = service.session.get_bind()
    project = Project(id="restart-owner", name="restart", task_type="feature",
                      description="resume", workspace_path="/tmp/restart-owner",
                      bot_account_id="bot-a")
    service.session.add(project)
    service.session.commit()
    store = RootSessionStore(service.session)
    store.set_native_thread(project.id, "thread-restart")
    store.begin_turn(project.id, user_request="继续当前工作")
    service.session.add(ProjectOwnerReview(
        id="restart-review", project_id=project.id, request_item_id="report:previous",
        status="running", outcome="pending",
    ))
    service.session.commit()

    @contextmanager
    def scope():
        with Session(bind) as session:
            yield session

    async def idle_drain(*args):
        await asyncio.Event().wait()

    account = FeishuBotAccount("bot-a", "app", "secret")
    other_account = FeishuBotAccount("bot-b", "other-app", "secret")
    stop_barrier = threading.Barrier(2)
    stopped = []
    clients = []
    def client_factory(account, **kwargs):
        def stop():
            # Independent account shutdown must overlap, not multiply the
            # native interrupt timeout by the number of bot accounts.
            stop_barrier.wait(timeout=5)
            stopped.append(account.id)
        client = SimpleNamespace(account=account, options=kwargs, start=Mock(), stop=Mock(side_effect=stop))
        clients.append(client)
        return client

    settings = service.settings.model_copy(update={"feishu_transport": "websocket"})
    monkeypatch.setattr(api_main, "init_db", lambda: None)
    monkeypatch.setattr(api_main, "session_scope", scope)
    monkeypatch.setattr(api_main, "get_settings", lambda: settings)
    monkeypatch.setattr(api_main, "get_agent_config", lambda: {})
    monkeypatch.setattr(api_main, "get_feishu_bot_accounts", lambda _: {"bot-a": account, "bot-b": other_account} if account_available else {})
    monkeypatch.setattr(api_main, "FeishuWebSocketClient", client_factory)
    monkeypatch.setattr(api_main, "_drain_notification_outbox", idle_drain)
    for name in ("_reconcile_interrupted_root_cards", "_reconcile_owner_assessment_cards", "_reconcile_closed_interaction_projections"):
        monkeypatch.setattr(api_main, name, AsyncMock(return_value=0))
    monkeypatch.setattr(runtime_module, "build_agent_runtime", lambda *args: object())
    monkeypatch.setattr(root_agent, "register_root_service_loop", Mock())
    shutdown = []
    async def pause():
        shutdown.append("pause")
        return {"unconfirmed"}

    monkeypatch.setattr(root_agent, "pause_root_progress_for_restart", pause)
    monkeypatch.setattr(api_main, "_send_shutdown_forecast_cards",
                        AsyncMock(side_effect=lambda skip: shutdown.append(("forecast", skip))))
    monkeypatch.setattr(root_agent, "close_root_threads", AsyncMock(side_effect=lambda: shutdown.append("close")))
    local_root, local_owner = Mock(), Mock()
    monkeypatch.setattr(root_agent, "schedule_root_turn", local_root)
    monkeypatch.setattr(root_agent, "schedule_project_owner_review", local_owner)
    async with api_main.lifespan(app):
        local_root.assert_not_called()
        local_owner.assert_not_called()
        if account_available:
            assert clients[0].options["startup_owner_reviews"] == ("restart-review",)
            assert clients[0].options["startup_root_turns"][0]["project_id"] == project.id
        else:
            assert not clients
            service.session.expire_all()
            assert store.get_restart_recovery(project.id) is not None
    assert shutdown == ["pause", ("forecast", {"unconfirmed"}), "close"]
    assert sorted(stopped) == (["bot-a", "bot-b"] if account_available else [])


@pytest.mark.asyncio
async def test_outbox_retries_owner_dispatch_without_resending_report(api, monkeypatch):
    import asyncio
    from unittest.mock import Mock
    import mac_system.core.root_agent as root_agent
    from mac_system.models import Project, NotificationOutbox

    _, service, _ = api
    bind = service.session.get_bind()
    service.session.add(Project(id="pending-owner", name="pending", task_type="feature",
                                description="report delivered", workspace_path="/tmp/pending-owner",
                                bot_account_id="bot-a"))
    service.session.commit()
    service.session.add(ProjectOwnerReview(
        id="pending-review", project_id="pending-owner", request_item_id="report:done", status="pending", outcome="pending",
    ))
    notification = service.enqueue_notification(
        dedupe_key="already-sent-report", recipient_id="chat", recipient_type="chat_id",
        intent_type="report", project_id="pending-owner", payload={},
    )
    service.finish_notification(notification.id, provider_message_id="message-done")
    service.session.commit()

    @contextmanager
    def scope():
        with Session(bind) as session:
            yield session

    iterations = 0
    async def tick(_delay):
        nonlocal iterations
        iterations += 1
        if iterations > 2:
            raise asyncio.CancelledError

    submissions = []
    async def dispatch(project_id, review_id):
        submissions.append((project_id, review_id))
        if len(submissions) == 1:
            raise TimeoutError("acknowledgement lost")
        with Session(bind) as session:
            ProjectService(session).mark_project_owner_review_running(review_id)

    bridge = SimpleNamespace(close=AsyncMock())
    retry_report, local_owner = AsyncMock(), Mock()
    monkeypatch.setattr(api_main.asyncio, "sleep", tick)
    monkeypatch.setattr(api_main, "session_scope", scope)
    monkeypatch.setattr(api_main, "get_feishu_bot_accounts", lambda _: {"bot-a": object()})
    monkeypatch.setattr(api_main, "create_feishu_bridge", lambda *args: bridge)
    monkeypatch.setattr(api_main, "retry_notification", retry_report)
    monkeypatch.setattr(root_agent, "schedule_project_owner_review", local_owner)
    with pytest.raises(asyncio.CancelledError):
        await api_main._drain_notification_outbox(
            bind, object(), SimpleNamespace(feishu_transport="websocket"),
            {"bot-a": SimpleNamespace(submit_owner_review=dispatch)},
        )
    assert submissions == [("pending-owner", "pending-review")] * 2
    retry_report.assert_not_awaited()
    local_owner.assert_not_called()
    service.session.expire_all()
    assert service.session.get(NotificationOutbox, notification.id).status == "sent"
    assert service.session.get(ProjectOwnerReview, "pending-review").status == "running"


def test_create_always_uses_native_root(api):
    client, service, _ = api
    response = client.post(
        "/projects",
        json={"name": "demo", "task_type": "bug_fix", "description": "fix it"},
    )
    assert response.status_code == 200, response.text
    project = service.require_project(response.json()["id"])
    assert "current_state" not in response.json()
    assert "task_type" not in response.json()
    assert project.context["orchestration_mode"] == "root_agent"


def test_project_status_is_execution_posture(api):
    client, service, _ = api
    response = client.post(
        "/projects",
        json={"name": "demo", "task_type": "feature", "description": "build"},
    )
    project_id = response.json()["id"]
    status = client.get(f"/projects/{project_id}/status")
    assert status.status_code == 200
    assert "current_state" not in status.json()
    assert status.json()["execution_status"] == "idle"


def test_admin_agent_activity_projects_readonly_timeline(api):
    from mac_system.models import (
        ProjectHistoryRound,
        Question,
        QuestionAnswer,
        QuestionInteraction,
    )

    client, service, _ = api
    project_id = client.post(
        "/projects",
        json={"name": "activity-demo", "task_type": "feature", "description": "build"},
    ).json()["id"]
    service.session.add(
        ProjectHistoryRound(
            id="round-1",
            project_id=project_id,
            sequence=1,
            request_origin="human",
            report_title="结果",
            report_content="完成",
            report_status="completed",
            source="root_agent",
            started_at=datetime(2026, 12, 9, 1, 0, 0),
        )
    )
    service.session.add(
        ProjectOwnerReview(
            id="review-1",
            project_id=project_id,
            request_item_id="report:1",
            outcome="decide",
            decision="继续",
            rationale="依据",
            impact="影响",
            confidence="high",
            status="completed",
            created_at=datetime(2026, 12, 9, 1, 5, 0),
        )
    )
    service.session.add(
        QuestionInteraction(id="qi-1", project_id=project_id, batch_key="b", status="answered")
    )
    service.session.add(
        Question(
            id="q-1",
            interaction_id="qi-1",
            question_id="approval_decision",
            question="是否允许执行？",
            status="answered",
        )
    )
    service.session.add(
        QuestionAnswer(
            id="qa-1",
            question_id="q-1",
            answer="允许本次",
            answer_label="允许本次",
            answer_source="project_owner",
            responded_at=datetime(2026, 12, 9, 1, 2, 0),
        )
    )
    service.session.commit()

    response = client.get("/admin/agent-activity")

    assert response.status_code == 200
    page = response.text
    assert "当前谁在处理" in page
    assert "活动时间线" in page
    assert "定时任务" in page
    assert "执行轮 #1" in page
    assert "轮次审阅" in page
    assert "代答：是否允许执行？" in page
    assert "completed · decide" in page
    assert page.index("轮次审阅") < page.index("代答：") < page.index("执行轮 #1")


def test_admin_agent_activity_scheduled_pool_only_status(api, monkeypatch, tmp_path):
    import json as jsonlib

    import mac_system.api.admin_routes as admin_routes

    client, service, _ = api
    state = tmp_path / "audit"
    state.mkdir()
    monkeypatch.setattr(admin_routes, "_DAILY_AUDIT_STATE", state)
    (state / "last_run.json").write_text(
        jsonlib.dumps(
            {
                "finished_at": "2026-12-09T18:23:22.990714+08:00",
                "status": "pool_updated",
                "open_ideas": 4,
            }
        )
    )
    response = client.get("/admin/agent-activity")
    assert response.status_code == 200
    page = response.text
    assert "每日梳理（需求池）" in page
    assert "pool_updated" in page


def test_admin_agent_activity_scheduled_full_mode_status(api, monkeypatch, tmp_path):
    import json as jsonlib

    import mac_system.api.admin_routes as admin_routes

    client, service, _ = api
    state = tmp_path / "audit"
    state.mkdir()
    monkeypatch.setattr(admin_routes, "_DAILY_AUDIT_STATE", state)
    (state / "last_run.json").write_text(
        jsonlib.dumps(
            {
                "finished_at": "2026-12-09T09:15:01+08:00",
                "status": "completed",
                "requirements_pool": {"status": "no_pool_change"},
            }
        )
    )
    response = client.get("/admin/agent-activity")
    assert response.status_code == 200
    page = response.text
    assert "no_pool_change" in page


def test_admin_profile_exposes_recent_turn_timing(api):
    client, service, _ = api
    project_id = client.post(
        "/projects",
        json={"name": "demo", "task_type": "feature", "description": "build"},
    ).json()["id"]
    timing = {
        "profile_type": "root_turn_timing",
        "turn_id": "turn-1",
        "status": "completed",
        "milestones_ms": {"total": 1200},
    }
    service.session.add(
        EventLog(
            project_id=project_id,
            level="INFO",
            message="Root turn performance",
            meta=timing,
        )
    )
    service.session.commit()

    response = client.get(f"/admin/projects/{project_id}/profile")

    assert response.status_code == 200
    assert response.json()["recent_turn_timings"] == [timing]


def test_pause_resume_cancel(api):
    client, _, orchestrator = api
    project_id = client.post(
        "/projects",
        json={"name": "demo", "task_type": "feature", "description": "build"},
    ).json()["id"]
    assert client.post(
        f"/projects/{project_id}/commands", json={"command": "pause"}
    ).json()["status"] == "paused"
    assert client.post(
        f"/projects/{project_id}/commands", json={"command": "resume"}
    ).json()["status"] == "active"
    assert client.post(
        f"/projects/{project_id}/commands", json={"command": "cancel"}
    ).json()["status"] == "cancelled"
    assert orchestrator.cancelled == [project_id]


def test_rollback_command_no_longer_exists(api):
    client, _, _ = api
    project_id = client.post(
        "/projects",
        json={"name": "demo", "task_type": "feature", "description": "build"},
    ).json()["id"]
    response = client.post(
        f"/projects/{project_id}/commands", json={"command": "rollback"}
    )
    assert response.status_code == 422


def test_missing_project_returns_404(api):
    client, _, _ = api
    assert client.get("/projects/missing").status_code == 404
    assert client.get("/projects/missing/status").status_code == 404


def test_message_ack_is_short_and_project_scoped(api, monkeypatch):
    client, service, _ = api
    service.settings.feishu_transport = "webhook"
    run = AsyncMock()
    monkeypatch.setattr("mac_system.api.main._run_project_message", run)
    project_id = client.post(
        "/projects",
        json={"name": "demo", "task_type": "feature", "description": "build"},
    ).json()["id"]
    response = client.post(
        f"/projects/{project_id}/messages", json={"content": "continue"}
    )
    assert response.status_code == 200
    assert response.json()["project_id"] == project_id
    assert response.json()["reply"] == "收到，正在处理。"
    run.assert_awaited_once_with(project_id, "continue")


@pytest.mark.parametrize("status", ["running", "waiting_user", "idle"])
def test_message_is_delivered_by_owning_account_without_local_resume(api, monkeypatch, status):
    client, service, _ = api
    local_run = AsyncMock()
    owner = SimpleNamespace(submit_project_message=AsyncMock())
    other = SimpleNamespace(submit_project_message=AsyncMock())
    monkeypatch.setattr(api_main, "_run_project_message", local_run)
    monkeypatch.setattr(app.state, "ws_clients", {"bot-a": owner, "bot-b": other}, raising=False)
    project_id = client.post("/projects", json={"name": "owned", "description": "test"}).json()["id"]
    project = service.require_project(project_id)
    project.bot_account_id = "bot-a"
    project.execution_status = status
    service.session.add(project)
    service.session.commit()

    response = client.post(f"/projects/{project_id}/messages", json={"content": "核对当前结果"})

    assert response.status_code == 200
    owner.submit_project_message.assert_awaited_once_with(project_id, "核对当前结果")
    other.submit_project_message.assert_not_awaited()
    local_run.assert_not_awaited()
    service.session.refresh(project)
    assert project.execution_status == status


@pytest.mark.parametrize("failure,code", [(RuntimeError("unavailable"), 503), (TimeoutError(), 504)])
def test_failed_account_handoff_never_starts_another_writer(api, monkeypatch, failure, code):
    client, service, _ = api
    local_run = AsyncMock()
    monkeypatch.setattr(api_main, "_run_project_message", local_run)
    project_id = client.post("/projects", json={"name": "owned", "description": "test"}).json()["id"]
    project = service.require_project(project_id)
    owner = SimpleNamespace(submit_project_message=AsyncMock(side_effect=failure))
    monkeypatch.setattr(app.state, "ws_clients", {project.bot_account_id: owner}, raising=False)
    response = client.post(f"/projects/{project_id}/messages", json={"content": "continue"})
    assert response.status_code == code
    local_run.assert_not_awaited()


def test_configured_account_missing_process_does_not_fall_back(api, monkeypatch):
    client, service, _ = api
    local_run = AsyncMock()
    monkeypatch.setattr(api_main, "_run_project_message", local_run)
    monkeypatch.setattr(app.state, "ws_clients", {}, raising=False)
    project_id = client.post("/projects", json={"name": "owned", "description": "test"}).json()["id"]
    project = service.require_project(project_id)
    service.settings.feishu_transport = "websocket"
    monkeypatch.setattr(api_main, "get_feishu_bot_accounts", lambda _settings: {project.bot_account_id: object()})
    response = client.post(f"/projects/{project_id}/messages", json={"content": "continue"})
    assert response.status_code == 503
    local_run.assert_not_awaited()


def test_test_endpoints_are_disabled_by_default(api):
    client, service, _ = api
    service.settings.feishu_test_mode = False
    response = client.post(
        "/test/inject_text_message",
        json={"open_id": "ou", "text": "hello", "chat_id": "oc"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_disconnected_recovery_drain_schedules_system_recovery_turn(
    api, monkeypatch
):
    import asyncio

    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.models import Project

    _, service, _ = api
    bind = service.session.get_bind()
    service.session.add(
        Project(
            id="recovery-demo",
            name="recovery",
            task_type="feature",
            description="stuck",
            status="active",
            execution_status="idle",
            workspace_path="/tmp/recovery-demo",
            context={"orchestration_mode": "root_agent"},
        )
    )
    service.session.commit()
    RootSessionStore(service.session).pend_queued_request(
        "recovery-demo", "继续量子计算任务"
    )
    service.session.expire_all()

    @contextmanager
    def scope():
        with Session(bind) as session:
            yield session

    iterations = 0

    async def tick(_delay):
        nonlocal iterations
        iterations += 1
        if iterations > 2:
            raise asyncio.CancelledError

    scheduled = []

    class FakeOrchestrator:
        def schedule_root_agent(
            self, project_id, trigger, *, visible_request=None, request_origin=None
        ):
            scheduled.append(
                {
                    "project_id": project_id,
                    "trigger": trigger,
                    "visible_request": visible_request,
                    "request_origin": request_origin,
                }
            )

    monkeypatch.setattr(api_main.asyncio, "sleep", tick)
    monkeypatch.setattr(api_main, "session_scope", scope)
    monkeypatch.setattr(
        api_main,
        "get_agent_config",
        lambda: {
            "auto_recovery": {
                "enabled": True,
                "interval_seconds": 5,
                "cooldown_seconds": 1800,
                "max_per_scan": 3,
                "failed_round_window_hours": 6,
            }
        },
    )
    monkeypatch.setattr(
        api_main, "_build_orchestrator", lambda _session: FakeOrchestrator()
    )

    with pytest.raises(asyncio.CancelledError):
        await api_main._drain_disconnected_recovery()

    assert len(scheduled) == 1
    assert scheduled[0]["project_id"] == "recovery-demo"
    assert scheduled[0]["request_origin"] == "system_recovery"
    assert scheduled[0]["visible_request"] == "[自动恢复] 上次执行中断，正在自动续接"
    assert "继续量子计算任务" in scheduled[0]["trigger"]


def test_recovery_drain_respects_cooldown(api):
    from mac_system.core import auto_recovery
    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.models import Project

    _, service, _ = api
    project = Project(
        id="cooldown-proj",
        name="cooldown",
        task_type="feature",
        description="cooldown",
        status="active",
        execution_status="idle",
        workspace_path="/tmp/cooldown-proj",
        context={
            "orchestration_mode": "root_agent",
            "queued_user_request_ts": datetime.utcnow().isoformat(),
        },
    )
    service.session.add(project)
    service.session.commit()
    RootSessionStore(service.session).ensure("cooldown-proj")
    service.session.commit()
    config = {"cooldown_seconds": 1800, "max_per_scan": 3, "failed_round_window_hours": 6}
    session = service.session

    project.context = {
        **(project.context or {}),
        auto_recovery.LAST_ATTEMPT_KEY: (
            datetime.utcnow() - timedelta(seconds=100)
        ).isoformat(),
    }
    session.add(project)
    session.commit()
    assert auto_recovery.list_disconnected_candidates(session, config) == []

    project.context = {
        **(project.context or {}),
        auto_recovery.LAST_ATTEMPT_KEY: (
            datetime.utcnow() - timedelta(hours=2)
        ).isoformat(),
    }
    session.add(project)
    session.commit()
    assert [
        p.id for p, _ in auto_recovery.list_disconnected_candidates(session, config)
    ] == ["cooldown-proj"]


def test_recovery_drain_skips_running_and_waiting_user(api):
    from mac_system.core import auto_recovery
    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.models import Project

    _, service, _ = api
    queued = {"queued_user_request_ts": datetime.utcnow().isoformat()}

    def add(project_id, status, execution_status, row_status, turn_id, project_context):
        service.session.add(
            Project(
                id=project_id,
                name=project_id,
                task_type="feature",
                description=project_id,
                status=status,
                execution_status=execution_status,
                workspace_path=f"/tmp/{project_id}",
                context=project_context,
            )
        )
        row = RootSessionStore(service.session).ensure(project_id)
        row.status = row_status
        row.active_turn_id = turn_id
        service.session.add(row)

    add("skip-running", "active", "idle", "running", "turn-1", queued)
    add("skip-waiting", "active", "waiting_user", "idle", None, queued)
    add("skip-reviewing", "active", "owner_reviewing", "idle", None, queued)
    add("skip-paused", "paused", "idle", "idle", None, queued)
    add("skip-failed-no-request", "active", "idle", "idle", None, {"orchestration_mode": "root_agent"})
    add("qualified", "active", "idle", "idle", None, queued)
    service.session.commit()
    config = {"cooldown_seconds": 1800, "max_per_scan": 3, "failed_round_window_hours": 6}

    ids = [
        p.id
        for p, _ in auto_recovery.list_disconnected_candidates(service.session, config)
    ]

    assert ids == ["qualified"]


def test_recovery_drain_rescues_stuck_running_sessions(api):
    """begin_turn-realistic stuck state: execution_status running, queued consumed,
    last_error cleared, no turn ever bound, row.updated_at frozen (no events)."""
    from mac_system.core import auto_recovery
    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.models import Project

    _, service, _ = api
    session = service.session

    def add(project_id, user_request="继续"):
        session.add(
            Project(
                id=project_id,
                name=project_id,
                task_type="feature",
                description=project_id,
                status="active",
                execution_status="idle",
                workspace_path=f"/tmp/{project_id}",
                context={"queued_user_request_ts": datetime.utcnow().isoformat()},
            )
        )
        session.commit()
        store = RootSessionStore(session)
        # Mirrors the real begin_turn: consumes the queued stamp, clears
        # last_error and projects execution_status="running" with no turn id.
        # TURN_STARTED never bound because the native thread no longer matches.
        store.begin_turn(project_id, user_request=user_request)
        return store

    stale = datetime.utcnow() - timedelta(minutes=30)
    fresh = datetime.utcnow()
    add("stuck-stale")
    row = RootSessionStore(session).ensure("stuck-stale")
    row.updated_at = stale
    session.add(row)
    add("stuck-fresh")
    row = RootSessionStore(session).ensure("stuck-fresh")
    row.updated_at = fresh
    session.add(row)
    add("bound")
    row = RootSessionStore(session).ensure("bound")
    row.active_turn_id = "turn-1"
    row.updated_at = stale
    session.add(row)
    session.commit()
    store = RootSessionStore(session).ensure("stuck-stale")
    assert store.status == "running" and store.active_turn_id is None
    project = session.get(Project, "stuck-stale")
    assert project.execution_status == "running"
    assert not (project.context or {}).get("queued_user_request_ts")
    assert not (project.context or {}).get("last_error")
    config = {
        "cooldown_seconds": 1800,
        "max_per_scan": 3,
        "failed_round_window_hours": 6,
        "stale_running_grace_seconds": 900,
    }
    ids = [
        p.id
        for p, _ in auto_recovery.list_disconnected_candidates(session, config)
    ]

    assert ids == ["stuck-stale"]

    # A turn that binds between scan and claim voids the recovery claim based
    # on the stale snapshot: the row EXISTS guard must reject it even though
    # Project.updated_at is unchanged.
    scanned = session.get(Project, "stuck-stale").updated_at
    row = RootSessionStore(session).ensure("stuck-stale")
    row.active_turn_id = "new-turn"
    session.add(row)
    session.commit()
    project = session.get(Project, "stuck-stale")
    assert auto_recovery.stamp_recovery_attempt(
        session, project, scanned, row=RootSessionStore(session).ensure("stuck-stale")
    ) is False


def test_create_project_cannot_enable_automatic_approval(api):
    client, service, _ = api
    response = client.post("/projects", json={
        "description": "A project with no operator authorization",
        "approval_mode": "auto",
    })
    assert response.status_code == 400
    assert service.list_projects() == []
    assert list(service.settings.projects_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_account_recovery_claims_once_only_in_idle_owning_process(api, monkeypatch):
    from contextlib import asynccontextmanager
    from mac_system.core import root_agent
    from mac_system.core.root_sessions import RootSessionStore
    from mac_system.feishu import ws_client
    from mac_system.models import Project
    from unittest.mock import Mock

    _, service, _ = api
    project = Project(id="recover", name="recover", status="active", workspace_path="/tmp/recover")
    service.session.add(project)
    service.session.commit()
    store = RootSessionStore(service.session)
    store.pend_queued_request(project.id, "continue once")
    snapshot = {"project_at": project.updated_at, "session_at": store.ensure(project.id).updated_at}
    target = Mock()

    @asynccontextmanager
    async def context(*args):
        yield SimpleNamespace(service=service, orchestrator=target)

    monkeypatch.setattr(ws_client, "_WsHandlerContext", context)
    account = SimpleNamespace(id=project.bot_account_id)
    async with root_agent._project_work(project.id):
        await ws_client._schedule_account_recovery(account, project.id, snapshot)
    target.schedule_root_agent.assert_not_called()
    await ws_client._schedule_account_recovery(account, project.id, snapshot)
    await ws_client._schedule_account_recovery(account, project.id, snapshot)
    target.schedule_root_agent.assert_called_once()
    call = target.schedule_root_agent.call_args
    assert call.kwargs["request_origin"] == "system_recovery"
    assert "continue once" in call.args[1]
