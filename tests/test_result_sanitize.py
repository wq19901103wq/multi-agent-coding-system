"""Result-card content sanitizer: strip process noise (GateGuard declarations).

The publish path sends the model's final message verbatim to the result card.
Host-side hooks (GateGuard) force declarations into the message text, so the
card can end up containing only an internal declaration. The sanitizer keeps
real report content and replaces all-noise content with a neutral closing
line.
"""

import pytest

from mac_system.core.result_sanitize import sanitize_result_content


def test_normal_content_unchanged():
    content = "需求发现 Agent 现状核对已完成，SOP 已定稿，三条提案已处置。"
    assert sanitize_result_content(content) == content


def test_empty_content_passthrough():
    assert sanitize_result_content("") == ""
    assert sanitize_result_content("   ") == ""


def test_gateguard_declaration_only_becomes_fallback():
    content = (
        "（GateGuard 声明：①文件被 memory 系统经 MEMORY.md 索引加载；"
        "②已确认无同用途文件；③该文件为纯 markdown 元数据，不读写数据文件；"
        "④用户指令原文为「不要只修这一次」。）重试写"
    )
    cleaned = sanitize_result_content(content)
    assert "GateGuard" not in cleaned
    assert "声明" not in cleaned
    assert "①" not in cleaned
    assert cleaned.strip() != ""


def test_fact_forcing_gate_english_variant():
    content = (
        "[Fact-Forcing Gate]\n\nBefore the first Bash command this session, "
        "present these facts:\n\n1. The current user request\n"
        "2. What this command verifies\n\nPresent the facts, then retry "
        "the same operation."
    )
    cleaned = sanitize_result_content(content)
    assert "Fact-Forcing" not in cleaned
    assert "retry" not in cleaned


def test_mixed_content_keeps_real_result():
    content = (
        "（GateGuard 声明：①文件被 memory 系统加载；②已确认无同用途文件。"
        "）重试写\n"
        "实际改动：结果卡净化函数已上线，13 个测试通过。"
    )
    cleaned = sanitize_result_content(content)
    assert "GateGuard" not in cleaned
    assert "重试写" not in cleaned
    assert "实际改动" in cleaned