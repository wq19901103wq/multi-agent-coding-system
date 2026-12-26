"""Direct checks for progress presentation without a runtime or database."""

from datetime import datetime
import re

from mac_system.core.root_progress import (
    _AgentExecution,
    _ProgressState,
    _progress_card_view,
    _progress_projection_key,
    _progress_usage_lines,
    _record_progress_small_step,
    _render_progress_card,
    _start_progress_big_step,
    _usage_delta,
)
from mac_system.utils.identifiers import generate_id


def progress_state():
    return _ProgressState(
        started_monotonic=100.0,
        last_event_monotonic=100.0,
        last_event_at=datetime(2026, 10, 12),
        label="正在执行",
    )


def test_progress_identity_is_opaque_and_unique():
    first = generate_id("progress")
    assert re.fullmatch(r"progress_\d{8}_\d{6}_[0-9a-f]{16}", first)
    assert generate_id("progress") != first


def test_retry_countdown_and_terminal_summary_are_visible():
    state = progress_state()
    state.continuation_retry = {
        "phase": "waiting", "attempt": 2, "maxAttempts": 3,
        "delaySeconds": 60, "scheduledWaitSeconds": 90, "waitBudgetSeconds": 210,
    }
    state.continuation_retry_due_monotonic = 160
    waiting = _progress_card_view(state, now_monotonic=130)
    assert "第 2/3 次" in waiting.current
    assert "还有 30 秒" in waiting.current
    assert "/stop" in waiting.current
    assert "90 秒 / 预算 210 秒" in waiting.current
    assert "暂未收到" not in waiting.current
    assert "还有 0 秒" in _progress_card_view(state, now_monotonic=180).current
    state.status = "failed"
    state.continuation_retry.update(phase="exhausted", stopReason="wait_budget")
    terminal = _progress_card_view(state, now_monotonic=180)
    assert "超出额外等待预算" in terminal.current
    assert "任务未完成" in terminal.current
    assert "还有" not in terminal.current
    state.status = "completed"
    state.continuation_retry.update(phase="recovered")
    assert "共追加 2 次" in _progress_card_view(state, now_monotonic=180).current


def test_progress_projection_rotates_without_mutating_previous_key():
    state = progress_state()
    original = _progress_projection_key("project", state)
    state.projection_segment += 1
    assert _progress_projection_key("project", state) != original
    assert original.endswith(":0")


def test_network_outage_progress_keeps_retry_countdown_visible():
    state = progress_state()
    state.continuation_retry = {
        "phase": "waiting", "attempt": 6, "maxAttempts": 8,
        "delaySeconds": 300, "providerReachable": False,
        "scheduledWaitSeconds": 530, "waitBudgetSeconds": 2030,
    }
    state.continuation_retry_due_monotonic = 400
    text = _progress_card_view(state, now_monotonic=130).current
    assert "第 6/8 次" in text
    assert "最近一次网络探测未连通" in text
    assert "按间隔自动重试" in text
    assert "还有 270 秒" in text and "/stop" in text
    assert "自动续跑已停止" not in text
    for reachable in (True, None):
        state.continuation_retry["providerReachable"] = reachable
        assert "网络探测未连通" not in _progress_card_view(state, now_monotonic=130).current


def test_proxy_switch_is_visible_without_claiming_task_completion():
    state = progress_state()
    state.continuation_retry = {"phase": "proxyRecovered", "nativeRetry": True}
    text = _progress_card_view(state, now_monotonic=130).current
    assert "已切换" in text and "原会话" in text
    assert "等待模型响应" in text and "任务尚未完成" in text
    assert "自动续跑已停止" not in text
    assert "恢复并完成本轮" not in text


def test_progress_view_does_not_mutate_the_state():
    state = progress_state()
    _start_progress_big_step(state, "核对边界")
    _record_progress_small_step(state, key="read", label="读取源码", status="completed")
    assert _progress_card_view(state, now_monotonic=120.0) == _progress_card_view(
        state, now_monotonic=120.0
    )
    assert len(state.big_steps) == 1
    assert len(state.big_steps[0].small_steps) == 1
    assert state.big_steps[0].status == "running"


def test_usage_delta_never_charges_preexisting_tokens():
    assert _usage_delta(
        {"totalTokens": 120, "inputTokens": 90},
        {"totalTokens": 150, "inputTokens": 80},
    ) == {"totalTokens": 30, "inputTokens": 0}


def test_progress_retains_unknown_usage_instead_of_inventing_zero():
    state = progress_state()
    state.external_usage["external"] = ("Kimi", None)
    lines = _progress_usage_lines(state)
    assert any("Kimi：后端未报告" in line for line in lines)
    assert not any("可核验合计" in line for line in lines)


def test_progress_card_shows_current_executor_model_and_root_fallback():
    state = progress_state()
    state.executor = "Codex Root"
    state.model = None
    state.root_model = "gpt-codex"
    card = _render_progress_card("项目", state)
    rendered = str(card)
    assert "当前执行：Codex · gpt-codex" in rendered


def test_progress_summary_keeps_lead_first_during_parallel_work():
    state = progress_state()
    state.root_model = "gpt-6.3-astra"
    state.executor = "Codex"
    state.model = "gpt-6-luna"
    for index in range(11):
        state.agent_executions[str(index)] = _AgentExecution(
            display="Codex", kind="external", model=state.model, activity="核对数据" * 30,
        )
    card = _render_progress_card("[项目] 项目进展", state)
    summary = card["config"]["summary"]["content"]
    assert summary.startswith("主助手：Codex · gpt-6.3-astra 项目 项目进展")
    assert len(summary) == 500
    assert "Codex · gpt-6-luna" in card["body"]["elements"][0]["content"]


def test_progress_summary_never_borrows_worker_model_and_tracks_lead_updates():
    state = progress_state()
    state.root_provider_name = "Claude Code"
    state.executor = "Codex"
    state.model = "gpt-6-luna"
    card = _render_progress_card("项目进展", state)
    assert card["config"]["summary"]["content"].startswith("主助手：Claude Code · 模型未报告")
    state.root_model = "vendor/model_v2"
    card = _render_progress_card("项目进展", state)
    assert card["config"]["summary"]["content"].startswith("主助手：Claude Code · vendor/model_v2")


def test_progress_card_shows_step_and_collaborator_models_without_fallbacks():
    state = progress_state()
    state.root_provider_name = "Codex"
    state.root_model = "gpt-root"
    _start_progress_big_step(state, "实现", executor="Codex Root", model="gpt-step")
    _start_progress_big_step(state, "独立检查", executor="Codex", model="gpt-review")
    state.agent_executions["review-1"] = _AgentExecution(
        display="Codex", kind="native", model="gpt-review"
    )
    state.agent_executions["review-2"] = _AgentExecution(
        display="Codex", kind="native"
    )
    card = _render_progress_card("项目", state)
    rendered = str(card)
    assert "独立检查 · Codex · gpt-review" in rendered
    assert "- Codex · gpt-review" in rendered
    assert "- Codex · 运行中" in rendered
    assert "Codex · gpt-root · 运行中" not in rendered


def test_progress_card_uses_existing_card_contract():
    card = _render_progress_card("项目", progress_state())
    assert card["header"]["title"]["content"] == "项目"
    assert card["header"]["template"] == "blue"
