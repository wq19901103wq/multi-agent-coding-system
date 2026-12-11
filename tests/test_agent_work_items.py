"""Ledger (AgentWorkItem) and demand discovery v1 tests."""

import json

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from mac_system.core.agent_work_items import (
    claim_item,
    confirm_item,
    dismiss_item,
    mark_running,
    propose_item,
    settle_item,
)
from mac_system.core.demand_discovery import propose_failed_round
from mac_system.core.project_service import ProjectService
from mac_system.models import (
    AgentWorkItem,
    NotificationOutbox,
    Project,
    ProjectHistoryRound,
)


@pytest.fixture
def ledger(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with Session(engine) as session:
        project = Project(
            id="proj-ledger",
            name="台账测试",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
            feishu_chat_id="oc-ledger-test",
        )
        nochat = Project(
            id="proj-nochat",
            name="无聊天",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
        )
        session.add(project)
        session.add(nochat)
        session.commit()
        yield ProjectService(session), project, nochat, session


def _history(project_id: str, round_id: str = "hist-1") -> ProjectHistoryRound:
    return ProjectHistoryRound(
        id=round_id, project_id=project_id, sequence=1, request_origin="human"
    )


def test_propose_records_row_with_status_proposed(ledger):
    service, _, _, session = ledger
    item = propose_item(
        session,
        dedupe_key="k1",
        kind="failed_round",
        title="提案",
        project_id="proj-ledger",
        role_suggestion="需求分析",
    )
    assert item is not None
    row = session.get(AgentWorkItem, item.id)
    assert row.status == "proposed"
    assert row.dedupe_key == "k1"
    assert row.role_suggestion == "需求分析"


def test_propose_dedupes_on_same_key(ledger):
    service, _, _, session = ledger
    first = propose_item(session, dedupe_key="k2", kind="generic", title="A")
    second = propose_item(session, dedupe_key="k2", kind="generic", title="B")
    assert first is not None
    assert second is None
    rows = session.exec(select(AgentWorkItem)).all()
    assert len(rows) == 1


def test_full_lifecycle_confirm_claim_running_complete(ledger):
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k3", kind="generic", title="T")
    confirmed = confirm_item(session, item.id)
    assert confirmed.status == "confirmed"
    claimed = claim_item(session, item.id, "claim-token-1", executor="codex")
    assert claimed.status == "assigned"
    assert claimed.claim_token == "claim-token-1"
    assert claimed.assigned_executor == "codex"
    assert mark_running(session, item.id, "claim-token-1") is True
    settled = settle_item(
        session, item.id, "claim-token-1", status="completed", outcome_json='{"ok": true}'
    )
    assert settled.status == "completed"
    assert settled.completed_at is not None
    assert json.loads(settled.outcome_json)["ok"] is True


def test_second_claim_is_rejected(ledger):
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k4", kind="generic", title="T")
    claim_item(session, item.id, "token-a", executor="codex")
    second = claim_item(session, item.id, "token-b", executor="kimi_code")
    assert second is None
    row = session.get(AgentWorkItem, item.id)
    assert row.claim_token == "token-a"
    assert row.assigned_executor == "codex"


def test_settle_requires_matching_claim_token(ledger):
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k5", kind="generic", title="T")
    claim_item(session, item.id, "token-a", executor="codex")
    assert settle_item(session, item.id, "token-b", status="completed") is None
    row = session.get(AgentWorkItem, item.id)
    assert row.status == "assigned"
    settled = settle_item(session, item.id, "token-a", status="failed", outcome_json='{"why": "x"}')
    assert settled.status == "failed"


def test_confirmed_item_can_be_settled_without_claim(ledger):
    """Root-driven settlement: confirmed items need no claim token."""
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k-confirmed", kind="generic", title="T")
    confirm_item(session, item.id)
    settled = settle_item(
        session,
        item.id,
        "",
        status="completed",
        outcome_json='{"outcome": "analysis done"}',
        executor="claude_code",
    )
    assert settled.status == "completed"
    assert settled.assigned_executor == "claude_code"


def test_completed_item_cannot_be_settled_again(ledger):
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k6", kind="generic", title="T")
    claim_item(session, item.id, "token-a")
    settle_item(session, item.id, "token-a", status="completed")
    assert settle_item(session, item.id, "token-a", status="failed") is None


def test_dismiss_closes_open_item(ledger):
    service, _, _, session = ledger
    item = propose_item(session, dedupe_key="k7", kind="generic", title="T")
    claim_item(session, item.id, "token-a")
    dismissed = dismiss_item(session, item.id)
    assert dismissed.status == "dismissed"
    assert settle_item(session, item.id, "token-a", status="completed") is None


def test_demand_proposes_failed_round_with_proposal_card(ledger):
    service, project, _, session = ledger
    history = _history(project.id, "hist-abc")
    item = propose_failed_round(
        service,
        project_id=project.id,
        history=history,
        error_text="API Error: 400 Model only support text input",
    )
    assert item is not None
    assert item.kind == "failed_round"
    assert item.role_suggestion == "需求分析"
    assert item.priority == "high"
    signal = json.loads(item.signal_json)
    assert signal["round_id"] == "hist-abc"
    assert "400" in signal["error"]
    notice = session.exec(
        select(NotificationOutbox).where(
            NotificationOutbox.intent_type == "work_item_proposal"
        )
    ).one()
    assert notice.dedupe_key == item.dedupe_key
    assert notice.payload["subject_id"] == item.id
    assert notice.payload["card"]["header"]["title"]["content"].startswith(
        f"[{project.name}] 需求发现"
    )
    buttons = [
        element
        for element in notice.payload["card"]["body"]["elements"]
        if element.get("tag") == "button"
    ]
    assert len(buttons) == 2
    actions = [
        element["behaviors"][0]["value"]["action"] for element in buttons
    ]
    assert actions == ["work_item_confirm", "work_item_dismiss"]
    assert {
        element["behaviors"][0]["value"]["item_id"] for element in buttons
    } == {item.id}


def test_demand_discovery_disabled_proposes_nothing(ledger):
    service, project, _, session = ledger
    history = _history(project.id, "hist-disabled")
    item = propose_failed_round(
        service,
        project_id=project.id,
        history=history,
        error_text="boom",
        enabled=False,
    )
    assert item is None
    assert len(session.exec(select(AgentWorkItem)).all()) == 0
    assert len(session.exec(select(NotificationOutbox)).all()) == 0


def test_demand_dedupes_same_round(ledger):
    service, project, _, session = ledger
    history = _history(project.id, "hist-dup")
    first = propose_failed_round(
        service, project_id=project.id, history=history, error_text="boom"
    )
    second = propose_failed_round(
        service, project_id=project.id, history=history, error_text="boom"
    )
    assert first is not None
    assert second is None
    assert len(session.exec(select(AgentWorkItem)).all()) == 1
    assert len(session.exec(select(NotificationOutbox)).all()) == 1


def test_demand_without_chat_skips_card_but_keeps_ledger_row(ledger):
    service, _, nochat, session = ledger
    item = propose_failed_round(
        service, project_id=nochat.id, history=_history(nochat.id), error_text="boom"
    )
    assert item is not None
    assert len(session.exec(select(NotificationOutbox)).all()) == 0