from mac_system.utils.formatting import (
    format_card_markdown,
    format_tool_preview,
    split_markdown_sections,
    split_text,
)


def test_split_text_keeps_short_text():
    assert split_text("hello") == ["hello"]


def test_split_text_splits_at_paragraphs():
    text = "\n\n".join([f"para {i}" for i in range(100)])
    chunks = split_text(text, max_chars=200)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)


def test_split_markdown_sections_keeps_short_text():
    assert split_markdown_sections("short") == ["short"]


def test_split_markdown_tables_keeps_headers_and_links_on_each_page():
    tables = [
        f"| 表{i} | 数值 |\n| :-- | --: |\n| [图](https://example.org/{i}) | {i} |"
        if i % 2 else f"表{i} | 数值\n--- | :---:\n结果 | {i}"
        for i in range(11)
    ]
    for count in (4, 5, 8, 9, 11):
        assert split_markdown_sections("\n\n".join(tables[:count])) == [
            "\n\n".join(tables[i:min(i + 4, count)]) for i in range(0, count, 4)
        ]


def test_split_markdown_tables_ignores_code_and_still_limits_size():
    table = "|a|b|\n|-|-|\n|1|2|"
    for fence in ("```", "~~~~"):
        text = "\n\n".join([f"{fence}md\n{table}\n{fence}"] + [table] * 4)
        assert split_markdown_sections(text) == [text]
    pages = split_markdown_sections("\n\n".join([table] * 7), max_chars=40)
    assert all(len(page) <= 40 for page in pages)
    assert "\n\n".join(pages) == "\n\n".join([table] * 7)


def test_split_markdown_sections_respects_headers():
    text = "\n\n".join([f"## Section {i}\n\ncontent {i}" for i in range(50)])
    chunks = split_markdown_sections(text, max_chars=500)
    assert len(chunks) > 1
    # Each chunk should start at a header boundary.
    for chunk in chunks[1:]:
        assert chunk.startswith("## Section")


def test_format_card_markdown_fixes_heading_without_space():
    assert "## title" in format_card_markdown("##title")


def test_format_card_markdown_preserves_bold():
    assert "**bold**" in format_card_markdown("**bold**")


def test_format_card_markdown_escapes_angle_brackets():
    text = "use <arg> here"
    formatted = format_card_markdown(text)
    assert "<arg>" not in formatted
    assert "&lt;arg&gt;" in formatted


def test_format_card_markdown_preserves_code_block():
    text = "```\nuse <arg>\n```"
    formatted = format_card_markdown(text)
    assert "<arg>" in formatted
    assert "&lt;arg&gt;" not in formatted


def test_format_tool_preview_known_tools():
    assert "更新项目文件" in format_tool_preview("Write", {"file_path": "a.py", "content": "x"})
    assert "修改项目文件" in format_tool_preview("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"})
    assert "读取项目资料" in format_tool_preview("Read", {"file_path": "a.py"})
    assert "执行项目内检查或构建" in format_tool_preview("Bash", {"command": "ls"})


def test_format_tool_preview_unknown_tool():
    preview = format_tool_preview("CustomTool", {"foo": "bar", "nested": {"x": 1}})
    assert preview == "执行内部工具"
    assert "bar" not in preview
