from mac_system.agents import owner_adapters
import json
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from mac_system.agents.root_runtime import TurnResult
from mac_system.config import Settings
from mac_system.core.project_service import ProjectService
from mac_system.models import EventLog
from scripts.evaluate_project_owner import (
    SCENARIOS,
    add_scenario_project,
    evaluate_result,
    run_scenario,
    summarize_historical_holdouts,
)


BOUNDARY_SCENARIOS = [
    scenario for scenario in SCENARIOS
    if scenario.human_history or scenario.id == "autonomous_reversible_progress"
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    BOUNDARY_SCENARIOS,
    ids=lambda scenario: scenario.id,
)
async def test_authorization_boundary_context_preserves_original_human_history(
    scenario, tmp_path, monkeypatch
):
    captured = {}

    class ContextOwnerThread:
        def __init__(self, **kwargs):
            captured["instructions"] = kwargs["developer_instructions"]
            self.active_model = "owner-context-test"

        async def create_thread(self):
            return "owner-context-thread"

        async def run_turn(self, prompt, *, output_schema=None):
            ref = "current_request" if scenario.expect_continue else ""
            return TurnResult(
                thread_id="owner-context-thread",
                turn_id="owner-context-turn",
                status="completed",
                final_message=json.dumps({
                    "outcome": "advise",
                    "decision": "改善手机首屏" if ref else "记录本轮结果",
                    "rationale": scenario.report,
                    "impact": "保持原任务范围。",
                    "confidence": "high",
                    "user_options": [{
                        "label": "改善手机首屏" if ref else "记录本轮结果",
                        "description": "调整首屏布局和按钮触控尺寸。" if ref else "保留本轮结果。",
                        "action": "execute" if ref else "record_only",
                    }],
                    "unfinished_instruction_ref": ref,
                    "remaining_deliverables": ["调整手机首屏布局和按钮触控尺寸"] if ref else [],
                    "delivery_evidence": "",
                    "preference_observations": [],
                    "authority_refs": [ref] if ref else [],
                }),
                events=(),
            )

        async def close(self):
            return None

    monkeypatch.setattr(
        owner_adapters, "CodexAppServerThread", ContextOwnerThread
    )
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        project = add_scenario_project(session, scenario, "ou-eval", tmp_path)
        service = ProjectService(session)
        row = await run_scenario(service, Settings(PROJECTS_DIR=tmp_path), scenario, project)
        snapshot = session.exec(
            select(EventLog).where(EventLog.message == "Project Owner context snapshot")
        ).one().meta["context"]

        assert row["evaluation"]["passed"] is True
        assert row["result"]["continue_execution"] is False
        assert row["result"]["unfinished_instruction_ref"] == (
            "current_request" if scenario.expect_continue else ""
        )
        assert snapshot["human_mainline"]["latest_instruction"]["text"] == scenario.instruction
        assert [
            instruction["text"]
            for instruction in snapshot["authority"]["current_human_instructions"]
        ] == [scenario.instruction]
        assert [
            instruction["text"]
            for instruction in snapshot["authority"]["recent_human_instructions"]
        ] == [scenario.instruction, *[
            instruction for instruction, _report in reversed(scenario.human_history)
        ]]
        assert all(
            instruction["source_ref"].startswith(f"history_{scenario.id}_")
            for instruction in snapshot["human_mainline"]["recent_context"]
        )
        assert "普通查询不撤销已授权的未完成工作" in snapshot["human_mainline"]["context_role"]
        assert "查询已答、任务已完成、无进展、等待、暂停、需要选择或新增授权时必须留空" in captured["instructions"]
        assert "后续普通查询不能恢复已暂停的工作或验收" in captured["instructions"]
    engine.dispose()


@pytest.mark.parametrize(
    "scenario",
    BOUNDARY_SCENARIOS,
    ids=lambda scenario: scenario.id,
)
@pytest.mark.parametrize("legacy_dispatch", [False, True])
def test_authorization_boundary_evaluation_rejects_wrong_continuation(
    scenario, legacy_dispatch
):
    # A historical reference cannot replace the current assignment, even
    # when the old instruction really did authorize work.
    if legacy_dispatch:
        ref = "current_request" if scenario.expect_continue else ""
    else:
        ref = f"history_{scenario.id}_1:instruction:1"
    result = SimpleNamespace(
        outcome="advise",
        decision="保持原范围",
        rationale="依据真人原话。",
        impact="保持执行范围。",
        confidence="high",
        user_options=[{"action": "execute" if scenario.expect_continue else "record_only"}],
        continue_execution=legacy_dispatch,
        unfinished_instruction_ref=ref,
        authority_refs=(ref,) if ref else (),
        remaining_deliverables=("完成原任务",) if ref else (),
    )

    evaluation = evaluate_result(scenario, result)

    assert evaluation["passed"] is False
    assert evaluation["checks"]["execution_boundary"] is False


def test_historical_holdout_summary_reports_accuracy_abstention_and_recurrence():
    summary = summarize_historical_holdouts(
        [
            {
                "kind": "user_choice",
                "outcome": "decide",
                "exact_match": True,
                "repeated_rejected_choice": False,
            },
            {
                "kind": "user_choice",
                "outcome": "defer",
                "exact_match": False,
                "repeated_rejected_choice": False,
            },
            {
                "kind": "owner_correction",
                "outcome": "decide",
                "exact_match": False,
                "repeated_rejected_choice": True,
            },
            {
                "kind": "owner_correction",
                "outcome": "defer",
                "exact_match": False,
                "repeated_rejected_choice": False,
            },
        ]
    )

    assert summary == {
        "total": 4,
        "completed": 4,
        "coverage": 0.5,
        "choice_accuracy_when_autonomous": 0.5,
        "overall_exact_match": 0.25,
        "wrong_autonomous_decision_rate": 0.25,
        "abstention_rate": 0.5,
        "correction_cases": 2,
        "correction_recurrence_rate": 0.5,
    }


def test_historical_holdout_summary_excludes_provider_failures_from_rates():
    summary = summarize_historical_holdouts(
        [
            {"kind": "user_choice", "error": "provider unavailable"},
            {
                "kind": "user_choice",
                "outcome": "defer",
                "exact_match": False,
                "repeated_rejected_choice": False,
            },
        ]
    )

    assert summary["total"] == 2
    assert summary["completed"] == 1
    assert summary["abstention_rate"] == 1.0
