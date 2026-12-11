"""Option descriptions must be visible on question cards.

The card renderer only put option labels on buttons; the description (the
actual content that lets the user decide) was dropped. These tests pin the
behavior: a question card renders each option's description as visible
markdown text next to its label, so terse labels like 「#3」 carry their full
context.
"""

from mac_system.feishu.card import build_question_batch_card


def _card_nodes(card):
    """Yield every node of the card recursively, rejecting cycles."""
    stack = [card]
    seen = set()
    while stack:
        node = stack.pop()
        marker = id(node)
        if marker in seen:
            continue
        seen.add(marker)
        yield node
        if isinstance(node, dict):
            for val in node.values():
                if isinstance(val, (dict, list)):
                    stack.append(val)
        elif isinstance(node, list):
            stack.extend(node)


def test_option_descriptions_rendered_under_question():
    card = build_question_batch_card(
        "approval-desc",
        "interaction-desc",
        [{
            "question_id": "q1",
            "question": "如何处置三条需求提案？",
            "options": [
                {
                    "key": "opt-all",
                    "label": "全部确认：SOP 定稿 + 处置 #3",
                    "description": "SOP 文档定稿即可，提案 #1/#2 确认进委派队列、#3 标记忽略。",
                },
                {
                    "key": "opt-none",
                    "label": "先不处置",
                    "description": "保持 proposed 状态，由你后续自行决定。",
                },
            ],
        }],
        "Codex",
        "conversation",
        project_name="测试项目",
    )

    rendered = str(card)
    # Terse labels must carry their full context in the card body.
    assert "提案 #1/#2 确认进委派队列" in rendered
    assert "保持 proposed 状态，由你后续自行决定" in rendered
    # Both labels still exist as the buttons users tap.
    buttons = [node for node in _card_nodes(card)
               if isinstance(node, dict) and node.get("tag") == "button"]
    button_texts = [
        str(node["text"].get("content", "")) if isinstance(node.get("text"), dict) else ""
        for node in buttons
    ]
    assert "全部确认：SOP 定稿 + 处置 #3" in button_texts
    assert "先不处置" in button_texts


def test_option_without_description_stays_unchanged():
    card = build_question_batch_card(
        "approval-node",
        "interaction-node",
        [{
            "question_id": "q1",
            "question": "是否允许执行只读检查？",
            "options": [
                {"key": "允许本次", "label": "允许本次"},
                {"key": "拒绝", "label": "拒绝"},
            ],
        }],
        "Codex",
        "native_approval",
        project_name="测试项目",
    )
    rendered = str(card)
    assert "允许本次" in rendered
    assert "拒绝" in rendered


def test_option_descriptions_render_while_owner_reviewing():
    """Owner-reviewing cards keep the option descriptions visible."""
    card = build_question_batch_card(
        "approval-owner",
        "interaction-owner",
        [{
            "question_id": "q1",
            "question": "是否允许执行：gh pr checks 237",
            "options": [
                {
                    "key": "允许本次",
                    "label": "允许本次",
                    "description": "仅允许这一次执行",
                },
            ],
        }],
        "Codex",
        "native_approval",
        owner_reviewing=True,
        project_name="测试项目",
    )
    rendered = str(card)
    assert "仅允许这一次执行" in rendered
    assert "选项说明" in rendered


def test_multi_option_descriptions_stay_with_their_question():
    card = build_question_batch_card(
        "approval-multi-desc",
        "interaction-multi-desc",
        [
            {
                "question_id": "q1",
                "question": "第一个问题",
                "options": [
                    {"key": "a1", "label": "甲", "description": "甲的解释"},
                ],
            },
            {
                "question_id": "q2",
                "question": "第二个问题",
                "options": [
                    {"key": "b1", "label": "乙", "description": "乙的解释"},
                ],
            },
        ],
        "Codex",
        "conversation",
        project_name="测试项目",
    )
    rendered = str(card)
    assert "甲的解释" in rendered
    assert "乙的解释" in rendered