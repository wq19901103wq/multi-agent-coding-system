"""P3.1 auto-delegation authority and dispatch tests."""

from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from mac_system.core.agent_work_items import (
    mark_running,
    propose_item,
    settle_item,
)
from mac_system.core.auto_delegation import (
    auto_confirm_and_delegate,
    auto_delegation_config,
    auto_spend_today,
    cost_guardrail_exceeded,
    count_auto_today,
    count_recent_auto_failures,
    should_auto_delegate,
)
from mac_system.core.project_service import ProjectService
from mac_system.models import AgentSession, AgentWorkItem, Project


@pytest.fixture
def store(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with Session(engine) as session:
        allowed = Project(
            id="proj-a",
            name="试点项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
        )
        other = Project(
            id="proj-b",
            name="未授权项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
        )
        session.add(allowed)
        session.add(other)
        session.commit()
        yield ProjectService(session), allowed, other, session


@pytest.fixture
def config():
    return auto_delegation_config(
        {
            "auto_delegation": {
                "enabled": True,
                "projects": ["proj-a"],
                "daily_limit": 5,
                "retry_limit": 3,
                "kinds": ["failed_round", "audit_finding", "research_signal"],
            }
        }
    )


def _proposed(store, *, project_id, kind="failed_round"):
    _, _, _, session = store
    return propose_item(
        session,
        dedupe_key=f"{kind}-{project_id}-{abs(hash((kind, project_id)))}",
        kind=kind,
        title=f"提案 {kind}",
        project_id=project_id,
    )


def test_config_defaults_when_block_missing():
    cfg = auto_delegation_config({})
    assert cfg["enabled"] is False
    assert cfg["projects"] == []
    assert cfg["daily_limit"] == 5
    assert cfg["retry_limit"] == 3
    assert "failed_round" in cfg["kinds"]


def test_config_applies_overrides():
    cfg = auto_delegation_config(
        {"auto_delegation": {"enabled": False, "daily_limit": 1, "kinds": ["x"]}}
    )
    assert cfg["enabled"] is False
    assert cfg["daily_limit"] == 1
    assert cfg["kinds"] == ["x"]


def test_should_auto_delegate_when_fully_authorized(store, config):
    service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    assert should_auto_delegate(session, config=config, item=item) is True


def test_disabled_config_never_delegates(store):
    service, allowed, _, session = store
    disabled = auto_delegation_config({"auto_delegation": {"enabled": False}})
    item = _proposed(store, project_id=allowed.id)
    assert should_auto_delegate(session, config=disabled, item=item) is False


def test_kind_outside_whitelist_is_kept_manual(store, config):
    service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id, kind="generic")
    assert should_auto_delegate(session, config=config, item=item) is False


def test_project_outside_whitelist_is_kept_manual(store, config):
    service, _, other, session = store
    item = _proposed(store, project_id=other.id)
    assert should_auto_delegate(session, config=config, item=item) is False


def test_daily_limit_blocks_further_auto_delegation(store, config):
    _, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    limit = int(config["daily_limit"])
    for i in range(limit):
        propose_item(
            session,
            dedupe_key=f"day-{i}", kind="failed_round", title="T",
            project_id=allowed.id, auto_triggered=True,
        )
    assert count_auto_today(session, allowed.id) == limit
    assert should_auto_delegate(session, config=config, item=item) is False


def test_retry_limit_blocks_after_repeated_failures(store, config):
    _, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    for i in range(3):
        failed = propose_item(
            session,
            dedupe_key=f"retry-{i}", kind="failed_round", title="T",
            project_id=allowed.id, auto_triggered=True,
        )
        assert (
            count_recent_auto_failures(session, allowed.id, "failed_round") == i
        )
        mark_running(session, failed.id, f"c-{i}")
        settle_item(
            session, failed.id, f"c-{i}", status="failed", outcome_json='{"why": "x"}'
        )
    assert count_recent_auto_failures(session, allowed.id, "failed_round") == 3
    assert should_auto_delegate(session, config=config, item=item) is False


def test_non_proposed_item_not_eligible(store, config):
    _, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    row = session.get(AgentWorkItem, item.id)
    row.status = "assigned"
    session.commit()
    assert should_auto_delegate(session, config=config, item=item) is False


def test_auto_confirm_and_delegate_claims_item(store, config):
    service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    assert should_auto_delegate(session, config=config, item=item) is True
    instruction = auto_confirm_and_delegate(service, item.id, "claim-token-z")
    assert instruction is not None
    assert item.id in instruction
    assert "claim-token-z" in instruction
    assert "自动接续" in instruction
    row = session.get(AgentWorkItem, item.id)
    assert row.status == "assigned"
    assert row.auto_triggered is True
    assert row.claim_token == "claim-token-z"


def test_auto_confirm_and_delegate_race_returns_none(store, config):
    service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    assert auto_confirm_and_delegate(service, item.id, "t1") is not None
    assert auto_confirm_and_delegate(service, item.id, "t2") is None


def test_auto_confirm_and_delegate_missing_item(store, config):
    service, _, _, _ = store
    assert auto_confirm_and_delegate(service, "no-such-id", "t") is None


def _add_agent_session(
    session,
    *,
    task_name,
    cost_usd,
    project_id,
    created_days_ago=0,
):
    item = propose_item(
        session,
        dedupe_key=f"session-item-{abs(hash(task_name))}",
        kind="failed_round",
        title=f"会话 {task_name}",
        project_id=project_id,
    )
    # Attribution convention: the agent session task_name equals the ledger
    # item id (build_delegation_instruction asks executors to use it).
    if item is not None:
        item.auto_triggered = True
        session.add(item)
        session.commit()
        resolved_task_name = item.id
    else:
        resolved_task_name = task_name
    row = AgentSession(
        id=f"agent-{abs(hash(resolved_task_name))}",
        project_id=project_id,
        root_agent_session_id="root-session-x",
        task_name=resolved_task_name,
        provider="codex",
        access="read_only",
        objective="auto test run",
        status="completed",
        result={"cost": {"estimated_cost_usd": cost_usd}},
        created_at=datetime.utcnow() - timedelta(days=created_days_ago),
    )
    session.add(row)
    session.commit()


def test_cost_guardrail_config_defaults_and_override():
    cfg = auto_delegation_config({})
    assert cfg["daily_cost_limit_usd"] == 5.0
    cfg = auto_delegation_config(
        {"auto_delegation": {"daily_cost_limit_usd": 2.5}}
    )
    assert cfg["daily_cost_limit_usd"] == 2.5
    cfg = auto_delegation_config(
        {"auto_delegation": {"daily_cost_limit_usd": 0}}
    )
    assert cfg["daily_cost_limit_usd"] == 0.0


def test_auto_spend_today_attribute_only_auto_items(store, config):
    _service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    item.auto_triggered = True
    session.add(item)
    session.commit()
    row = AgentSession(
        id="agent-1",
        project_id=allowed.id,
        root_agent_session_id="root-session-x",
        task_name=item.id,
        provider="codex",
        access="read_only",
        objective="auto test run",
        status="completed",
        result={"cost": {"estimated_cost_usd": 1.5}},
    )
    session.add(row)
    session.commit()
    assert auto_spend_today(session) == 1.5


def test_auto_spend_today_excludes_manual_and_yesterday(store, config):
    _service, allowed, _, session = store
    # A manual delegation session (task_name not matching any auto item id).
    session.add(
        AgentSession(
            id="agent-manual",
            project_id=allowed.id,
            root_agent_session_id="root-session-x",
            task_name="manual-task",
            provider="codex",
            access="read_only",
            objective="manual test run",
            status="completed",
            result={"cost": {"estimated_cost_usd": 9.9}},
        )
    )
    # An auto session from the previous UTC day.
    _add_agent_session(
        session,
        task_name="yesterday-auto",
        cost_usd=4.0,
        project_id=allowed.id,
        created_days_ago=1,
    )
    assert auto_spend_today(session) == 0.0


def test_cost_guardrail_blocks_auto_delegation(store, config):
    _service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    strict = dict(config, daily_cost_limit_usd=2.0)
    _add_agent_session(
        session, task_name="pricey-run", cost_usd=2.0, project_id=allowed.id
    )
    assert cost_guardrail_exceeded(session, strict) is True
    assert should_auto_delegate(session, config=strict, item=item) is False
    loose = dict(config, daily_cost_limit_usd=5.0)
    assert cost_guardrail_exceeded(session, loose) is False
    assert should_auto_delegate(session, config=loose, item=item) is True


def test_cost_guardrail_disabled_by_zero(store, config):
    _service, allowed, _, session = store
    item = _proposed(store, project_id=allowed.id)
    unlimited = dict(config, daily_cost_limit_usd=0)
    _add_agent_session(
        session, task_name="expensive-run", cost_usd=99.0, project_id=allowed.id
    )
    assert cost_guardrail_exceeded(session, unlimited) is False
    assert should_auto_delegate(session, config=unlimited, item=item) is True
