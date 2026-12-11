import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from mac_system.api import admin_routes, workflow_view
from mac_system.api.dependencies import get_project_service
from mac_system.api.main import app
from mac_system.config import Settings
from mac_system.core.project_files import project_file_signature
from mac_system.core.project_service import ProjectService
from mac_system.core.workflow_links import build_mobile_workflow_url
from mac_system.models import EventLog, NotificationOutbox, Project, ProjectHistoryRound, ProjectOwnerReview, RootAgentSession


START = datetime(2026, 12, 4, 15, 27)
TOKEN = "example+admin&token"
BASE = "/admin/projects/mac/workflow"


def _round(project, number, *, started=0, finished=120):
    return ProjectHistoryRound(
        id=f"{project}-{number}", project_id=project, sequence=number,
        native_thread_id="root", native_turn_id=f"turn-{number}", report_title=f"回合 {number}",
        report_status="completed" if finished is not None else "pending",
        started_at=START + timedelta(seconds=started),
        completed_at=START + timedelta(seconds=finished) if finished is not None else None,
    )


def _event(project, seconds, thread, turn, kind, payload):
    return EventLog(
        project_id=project, level="INFO", message="Root agent event",
        created_at=START + timedelta(seconds=seconds),
        meta={"profile_type": "root_agent_event", "kind": kind, "thread_id": thread, "turn_id": turn, "payload": payload},
    )


def _boundary(project, seconds, thread, turn, *, finished=False):
    kind = "turn/completed" if finished else "turn/started"
    return _event(project, seconds, thread, turn, kind, {"turn": {"id": turn, "status": "completed" if finished else "inProgress"}})


def _assignment(project, seconds, receiver, name):
    return _event(project, seconds, "root", "turn-208", "item/started", {"item": {
        "type": "subAgentActivity", "kind": "started", "agentThreadId": receiver, "agentPath": f"/root/{name}",
    }})


def _report(identifier, key, status, message_id=None):
    return NotificationOutbox(
        id=identifier, project_id="mac", recipient_id="user", intent_type="report", dedupe_key=key,
        status=status, provider_message_id=message_id, updated_at=START + timedelta(seconds=119),
    )


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    settings = Settings(
        _env_file=None, ADMIN_TOKEN=TOKEN, CONTROL_API_TOKEN="test-control-token",
        MAC_PUBLIC_BASE_URL="https://mac.example.test",
    )
    monkeypatch.setattr(admin_routes, "get_settings", lambda: settings)
    monkeypatch.setattr(workflow_view, "NOTES_DIR", tmp_path)

    def service():
        with Session(engine) as session:
            project_service = ProjectService(session)
            project_service.settings = settings
            yield project_service

    monkeypatch.setitem(app.dependency_overrides, get_project_service, service)
    client = TestClient(app)
    try:
        with Session(engine) as session:
            session.add_all([Project(id="mac", name="MAC <project>", workspace_path=str(tmp_path)),
                             Project(id="other", name="另一个项目", workspace_path="/other")])
            session.commit()
            yield client, session, settings, tmp_path
    finally:
        client.close()
        engine.dispose()


def test_admin_workflow_requires_configured_admin_token(dashboard):
    client, _, settings, _ = dashboard
    assert client.get(BASE).status_code == 403
    assert client.get(BASE, params={"token": "mistyped"}).status_code == 403
    settings.admin_token = None
    assert client.get(BASE).status_code == 503


def test_latest_round_navigation_and_project_scope(dashboard):
    client, session, _, _ = dashboard
    session.add_all([_round("mac", 208), _round("mac", 210, started=140, finished=None), _round("other", 209)])
    session.add(RootAgentSession(id="session", project_id="mac", status="running", active_history_round_id="mac-210"))
    session.commit()
    result = client.get(BASE, params={"token": TOKEN})
    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "no-store"
    assert result.headers["Referrer-Policy"] == "no-referrer"
    assert "MAC &lt;project&gt;" in result.text
    assert "R210" in result.text and "进行中" in result.text
    assert "token=example%2Badmin%26token&amp;round=208" in result.text
    assert client.get(BASE, params={"token": TOKEN, "round": 209}).status_code == 404
    assert client.get(BASE, params={"token": TOKEN, "round": 2**63}).status_code == 422
    result = client.get(BASE, params={"token": TOKEN, "round": 208})
    assert "R208" in result.text and "下一轮" in result.text
    assert "进行中" not in result.text
    for path in ("/admin/projects", "/admin/projects/mac"):
        assert BASE in client.get(path, params={"token": TOKEN}).text


def test_history_uses_native_child_intervals_and_delivery_receipts(dashboard):
    client, session, _, _ = dashboard
    session.add(_round("mac", 208))
    session.add_all([
        _boundary("mac", 1, "root", "turn-208"),
        _assignment("mac", 2, "a", "policy<script>"),
        _boundary("mac", 3, "a", "child-a"),
        _assignment("mac", 4, "b", "owner_delivery_audit"),
        _boundary("mac", 5, "b", "child-b"),
        _boundary("mac", 7, "a", "second-a"),
        _boundary("mac", 9, "a", "child-a", finished=True),
        _boundary("mac", 12, "b", "child-b", finished=True),
        _boundary("mac", 14, "a", "second-a", finished=True),
        _assignment("mac", 15, "c", "only_observed"),
        _assignment("other", 18, "d", "cross_project"),
        _boundary("mac", 118, "root", "turn-208", finished=True),
        _report("delivered", "root-result:turn-208", "sent", "om_real_receipt"),
        _report("pending", "root-result:turn-208:2", "pending"),
        _report("other-turn", "root-result:turn-2088", "sent", "om_other"),
        ProjectOwnerReview(id="review-1", project_id="mac", request_item_id="report:turn-208", outcome="advise", native_turn_id="turn-208"),
    ])
    session.commit()
    result = client.get(BASE, params={"token": TOKEN, "round": 208})
    assert result.status_code == 200
    assert "<dd>7.0 秒</dd>" in result.text
    assert "<dd>3</dd>" in result.text
    assert "policy&lt;script&gt;" in result.text and "owner_delivery_audit" in result.text
    assert "无对应执行区间" in result.text and "cross_project" not in result.text
    assert "已回执 1 / 2 张" in result.text and "om_real_receipt" not in result.text
    assert "Project Owner</dt><dd>已完成" in result.text


def test_notes_show_sources_only_for_bound_project(dashboard):
    client, _, _, notes_dir = dashboard
    (notes_dir / "project.json").write_text(json.dumps({"project_id": "mac"}), encoding="utf-8")
    state_path = notes_dir / "project-notes-state.json"
    notes = {"requirements": [{"text": "保留已有要求 <script>", "refs": ["R208 <source>"]}]}
    state_path.write_text(json.dumps({"project_id": "other", "notes": notes}), encoding="utf-8")
    assert "保留已有要求" not in client.get(BASE, params={"token": TOKEN}).text
    state_path.write_text(json.dumps({"project_id": "mac", "notes": notes}), encoding="utf-8")
    result = client.get(BASE, params={"token": TOKEN})
    assert "保留已有要求 &lt;script&gt;" in result.text
    assert "查看来源（1）" in result.text and "R208 &lt;source&gt;" in result.text
    assert "保留已有要求" not in client.get("/admin/projects/other/workflow", params={"token": TOKEN}).text


def test_mobile_workflow_stays_project_scoped_and_expires(dashboard, monkeypatch):
    client, session, settings, tmp_path = dashboard
    monkeypatch.setattr("mac_system.core.workflow_links.time", lambda: 2_000_000_000)
    session.add_all([_round("mac", 208), _round("mac", 210), _round("other", 209)])
    session.commit()
    (tmp_path / "public.txt").write_text("project file", encoding="utf-8")
    parsed = urlsplit(build_mobile_workflow_url("mac", settings))
    assert parsed.path == "/files/.mac/workflow/mac" and not parsed.query
    ticket = parse_qs(parsed.fragment)["ticket"][0]

    entry = client.get(parsed.path, params={"ticket": ticket})
    assert entry.status_code == 200
    assert "发送 /info" in entry.text and "MAC &lt;project&gt;" not in entry.text
    assert ticket not in entry.text
    assert "script-src 'sha256-" in entry.headers["Content-Security-Policy"]
    assert client.post(parsed.path).status_code == 403
    file_sig = project_file_signature("mac", "public.txt", settings.control_api_token)
    assert client.post(parsed.path, data={"ticket": file_sig}).status_code == 403
    assert client.get("/files/mac/public.txt", params={"sig": ticket}).status_code == 403
    assert client.get(BASE, params={"token": ticket}).status_code == 403
    assert client.post("/files/.mac/workflow/other", data={"ticket": ticket}).status_code == 403
    assert client.post(parsed.path, data={"ticket": ticket, "round": 209}).status_code == 404
    assert client.post(parsed.path, data={"ticket": ticket, "round": 2**63}).status_code == 422

    page = client.post(parsed.path, data={"ticket": ticket})
    assert page.status_code == 200
    assert "R210" in page.text and "上一轮" in page.text
    assert f'method="post" action="{parsed.path}"' in page.text
    assert 'name="round" value="208"' in page.text
    assert "/admin/" not in page.text and "Set-Cookie" not in page.headers
    assert page.headers["Cache-Control"] == "private, no-store"
    assert page.headers["Referrer-Policy"] == "no-referrer"
    history = client.post(parsed.path, data={"ticket": ticket, "round": 208})
    assert history.status_code == 200
    assert "R208" in history.text and "下一轮" in history.text

    monkeypatch.setattr("mac_system.core.workflow_links.time", lambda: 2_000_003_600)
    expired = client.post(parsed.path, data={"ticket": ticket})
    assert expired.status_code == 403 and "发送 /info" in expired.text
