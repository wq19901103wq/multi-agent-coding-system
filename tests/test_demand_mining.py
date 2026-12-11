"""P3.2 LLM demand mining: configuration, mining decisions, proposals."""

import json
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from mac_system.agents.runtime import FakeRuntime
from mac_system.config import Settings
from mac_system.core.demand_mining import (
    build_mining_instruction,
    demand_mining_config,
    mark_mined,
    propose_user_demand,
    recent_user_instructions,
    should_mine,
)
from mac_system.core.project_service import ProjectService
from mac_system.models import (
    AgentWorkItem,
    NotificationOutbox,
    Project,
    ProjectHistoryRound,
)

import mac_system.core.root_agent as root_agent_module
from mac_system.core.root_agent import RootAgentEngine

_DEFAULT_CFG = {
    "enabled": True,
    "cooldown_seconds": 6 * 3600,
    "min_new_instructions": 1,
    "max_instructions": 40,
    "max_per_scan": 5,
}


def _iso_when(offset_seconds: int) -> str:
    return (
        datetime.utcnow() - timedelta(seconds=offset_seconds)
    ).isoformat(timespec="seconds")


def _add_instruction(
    session: Session,
    project_id: str,
    text: str,
    offset_seconds: int,
) -> ProjectHistoryRound:
    row = ProjectHistoryRound(
        id=f"round-{project_id}-{abs(hash((project_id, text, offset_seconds)))}",
        project_id=project_id,
        sequence=len(
            session.exec(
                select(ProjectHistoryRound).where(
                    ProjectHistoryRound.project_id == project_id
                )
            ).all()
        )
        + 1,
        request_origin="human",
        user_instructions=[
            {
                "text": text,
                "origin": "human",
                "time": _iso_when(offset_seconds),
            }
        ],
        started_at=datetime.utcnow() - timedelta(seconds=offset_seconds),
    )
    session.add(row)
    session.commit()
    return row


@pytest.fixture
def store(tmp_path):
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with Session(engine) as session:
        chatty = Project(
            id="proj-a",
            name="试点项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
            feishu_chat_id="oc_chat_a",
        )
        silent = Project(
            id="proj-b",
            name="无对话项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
            feishu_chat_id="oc_chat_b",
        )
        session.add(chatty)
        session.add(silent)
        session.commit()
        yield ProjectService(session), chatty, silent, session


def test_config_defaults_when_block_missing():
    cfg = demand_mining_config({})
    assert cfg == _DEFAULT_CFG


def test_config_overrides():
    cfg = demand_mining_config(
        {
            "demand_mining": {
                "enabled": False,
                "cooldown_seconds": 111,
                "min_new_instructions": 3,
                "max_instructions": 9,
                "max_per_scan": 2,
            }
        }
    )
    assert cfg["enabled"] is False
    assert cfg["cooldown_seconds"] == 111
    assert cfg["min_new_instructions"] == 3
    assert cfg["max_instructions"] == 9
    assert cfg["max_per_scan"] == 2


def test_recent_instructions_filters_after_and_caps(store):
    _service, _, _, session = store
    _add_instruction(session, "proj-a", "老指令", offset_seconds=8 * 3600)
    _add_instruction(session, "proj-a", "新指令A", offset_seconds=3600)
    _add_instruction(session, "proj-a", "新指令B", offset_seconds=1800)
    after = datetime.utcnow() - timedelta(hours=3)
    recent = recent_user_instructions(session, "proj-a", after=after, limit=10)
    texts = [item["text"] for item in recent]
    assert texts == ["新指令A", "新指令B"]
    capped = recent_user_instructions(session, "proj-a", after=after, limit=1)
    assert [item["text"] for item in capped] == ["新指令B"]


def test_recent_instructions_never_mined_window_is_bounded(store):
    _service, _, _, session = store
    _add_instruction(session, "proj-a", "太旧", offset_seconds=20 * 24 * 3600)
    _add_instruction(session, "proj-a", "七天内的", offset_seconds=3 * 24 * 3600)
    recent = recent_user_instructions(session, "proj-a", after=None, limit=10)
    assert [item["text"] for item in recent] == ["七天内的"]


def test_should_mine_eligibility_matrix(store):
    _service, chatty, _silent, session = store
    cfg = demand_mining_config({})
    _add_instruction(session, "proj-a", "新对话", offset_seconds=600)
    assert should_mine(session, cfg, chatty) is True

    disabled = dict(cfg, enabled=False)
    assert should_mine(session, disabled, chatty) is False

    assert should_mine(session, cfg, None) is False

    no_chat = Project(
        id="proj-c",
        name="无飞书",
        task_type="feature",
        description="test",
        workspace_path=str(chatty.workspace_path),
    )
    session.add(no_chat)
    session.commit()
    assert should_mine(session, cfg, no_chat) is False

    inactive = Project(
        id="proj-d",
        name="已归档",
        task_type="feature",
        description="test",
        status="archived",
        workspace_path=str(chatty.workspace_path),
        feishu_chat_id="oc_chat_d",
    )
    session.add(inactive)
    session.commit()
    assert should_mine(session, cfg, inactive) is False

    # No new conversation since the last mining run.
    silent_old = Project(
        id="proj-e",
        name="已提炼过",
        task_type="feature",
        description="test",
        workspace_path=str(chatty.workspace_path),
        feishu_chat_id="oc_chat_e",
        demand_mined_at=datetime.utcnow() - timedelta(hours=1),
    )
    session.add(silent_old)
    session.commit()
    assert should_mine(session, cfg, silent_old) is False

    # Inside the cooldown after mining.
    chatty.demand_mined_at = datetime.utcnow() - timedelta(hours=1)
    session.add(chatty)
    session.commit()
    _add_instruction(session, "proj-a", "冷却期内新消息", offset_seconds=120)
    assert should_mine(session, cfg, chatty) is False

    # Cooldown elapsed with new input after the stamp.
    chatty.demand_mined_at = datetime.utcnow() - timedelta(hours=7)
    session.add(chatty)
    session.commit()
    _add_instruction(session, "proj-a", "冷却后的新消息", offset_seconds=60)
    assert should_mine(session, cfg, chatty) is True

    # Enforce the minimum-new-instruction threshold.
    strict = dict(cfg, min_new_instructions=5)
    assert should_mine(session, strict, chatty) is False


def test_propose_demand_creates_item_and_confirmation_card(store):
    service, chatty, _silent, session = store
    item = propose_user_demand(
        service,
        project_id="proj-a",
        title="支持批量导入历史对话",
        description="期望系统能批量导入旧对话并自动提炼需求。",
        evidence="用户说：『要是能把之前的对话都整理进去就好了』",
        category="能力增强",
        role_suggestion="需求分析师",
        priority="high",
    )
    assert item is not None
    assert item.kind == "user_demand"
    assert item.status == "proposed"
    assert item.priority == "high"
    assert item.dedupe_key.startswith("demand:user:proj-a:")
    signal = json.loads(item.signal_json)
    assert signal["category"] == "能力增强"
    assert "整理进去" in signal["evidence"]

    notice = session.exec(
        select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key == item.dedupe_key
        )
    ).first()
    assert notice is not None
    assert notice.intent_type == "work_item_proposal"
    card = notice.payload["card"]
    buttons = [
        element["text"]["content"]
        for element in card["body"]["elements"]
        if element.get("tag") == "button"
    ]
    assert buttons == ["确认派发", "忽略"]
    actions = {
        element["behaviors"][0]["value"]["action"]
        for element in card["body"]["elements"]
        if element.get("tag") == "button"
    }
    assert actions == {"work_item_confirm", "work_item_dismiss"}


def test_propose_demand_dedupes_repeated_emphasis(store):
    service, _chatty, _silent, _session = store
    first = propose_user_demand(
        service, project_id="proj-a", title="支持批量导入历史对话",
        description="期望系统能批量导入旧对话并自动提炼需求。",
        evidence="依据一",
    )
    second = propose_user_demand(
        service, project_id="proj-a", title="支持批量导入历史对话",
        description="期望系统能批量导入旧对话并自动提炼需求。",
        evidence="依据二",
    )
    assert first is not None
    assert second is None


def test_propose_demand_without_chat_persists_without_card(store):
    service, _chatty, _silent, session = store
    no_chat = Project(
        id="proj-nc",
        name="无飞书",
        task_type="feature",
        description="test",
        workspace_path=str(_chatty.workspace_path),
    )
    session.add(no_chat)
    session.commit()
    item = propose_user_demand(
        service, project_id="proj-nc", title="无飞书也能记录",
        description="仅台账记录",
        evidence="依据",
    )
    assert item is not None
    notice = session.exec(
        select(NotificationOutbox).where(
            NotificationOutbox.dedupe_key == item.dedupe_key
        )
    ).first()
    assert notice is None


def test_propose_demand_rejects_empty_title(store):
    service, _chatty, _silent, session = store
    assert propose_user_demand(service, project_id="proj-a", title="  ") is None
    before = len(session.exec(select(AgentWorkItem)).all())
    assert before == 0


def test_mark_mined_sets_timestamp(store):
    service, chatty, _silent, session = store
    result = mark_mined(service, "proj-a")
    assert result is not None
    session.expire_all()
    refreshed = session.get(Project, "proj-a")
    assert refreshed.demand_mined_at is not None
    assert refreshed.demand_mined_at == result


def test_build_mining_instruction_contains_transcript_and_guidance(store):
    _service, chatty, _silent, _session = store
    instructions = [
        {"text": "批量导入旧对话", "origin": "human", "time": _iso_when(300)},
        {"text": "导出汇总报表", "origin": "human", "time": _iso_when(60)},
    ]
    text = build_mining_instruction(chatty, instructions)
    assert "propose_demand" in text
    assert "批量导入旧对话" in text
    assert "3 条" in text


def test_build_mining_instruction_injects_existing_ledger_for_current_state(store):
    _service, chatty, _silent, session = store
    instructions = [{"text": "重启后要自动汇报", "origin": "human", "time": _iso_when(60)}]
    existing = (
        "- [completed] 重启后卡片持续更新与任务恢复\n"
        "- [running] 配额耗尽自动切换视觉执行体"
    )
    text = build_mining_instruction(chatty, instructions, existing_summary=existing)
    assert "已有台账" in text
    assert "核对现状" in text
    assert "重启后卡片持续更新与任务恢复" in text
    assert "配额耗尽自动切换视觉执行体" in text
    assert "不要重复提出" in text


def test_propose_demand_tool_registered_on_root(tmp_path):
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS.clear()
    db = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(db)
    workspace = tmp_path / "project"
    workspace.mkdir()
    with Session(db) as session:
        project = Project(
            id="proj-tool",
            name="工具项目",
            task_type="feature",
            description="test",
            workspace_path=str(workspace),
            feishu_chat_id="oc_tool",
        )
        session.add(project)
        session.commit()
        engine = RootAgentEngine(
            session, FakeRuntime({}), Settings(PROJECTS_DIR=tmp_path)
        )
        tools = {tool.name: tool for tool in engine._extension_tools(project)}
        assert "propose_demand" in tools
        schema = tools["propose_demand"].input_schema
        assert set(schema["required"]) == {"title", "description", "evidence"}
        assert schema["properties"]["priority"]["enum"] == [
            "low", "normal", "high",
        ]

        first = tools["propose_demand"].handler(
            {
                "title": "对话提炼演示需求",
                "description": "演示从对话提炼需求",
                "evidence": "用户：希望系统自己发现问题",
                "priority": "high",
            },
            None,
        )
        assert first["ok"] is True
        assert first["status"] == "proposed"

        duplicate = tools["propose_demand"].handler(
            {
                "title": "对话提炼演示需求",
                "description": "演示从对话提炼需求",
                "evidence": "用户再次强调",
            },
            None,
        )
        assert duplicate["ok"] is False
    with root_agent_module._ROOT_THREADS_GUARD:
        root_agent_module._ROOT_THREADS.clear()