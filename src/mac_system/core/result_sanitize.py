"""Clean model final messages before they become user-visible result cards.

Host-side enforced declarations (GateGuard fact-forcing) can occupy the whole
final message when a turn is interrupted mid-declaration. Publishing that
verbatim makes the result card contain only process noise. This module strips
known declaration/placeholder patterns and returns a neutral closing line when
nothing reportable remains.
"""

from __future__ import annotations

import re

_NEUTRAL_CLOSING = "本轮执行已完成，未产生新的可汇报内容。"

# Each snippet is (pattern, replacement): remove the exact noise segment.
_SNIPPETS = (
    # Chinese declaration block: （GateGuard 声明：…）[重试写…]
    (re.compile(r"(?s)\s*[（(]?\s*GateGuard\s*声明[：:]?\s*[^）)]*(?:[）)]|$)\s*"), ""),
    # English Fact-Forcing block: [Fact-Forcing Gate] …retry the same operation
    (re.compile(r"(?is)\s*\[\s*Fact-Forcing Gate\s*\].*?retry the same operation\s*"), ""),
    # Trailing "重试写" residue left after the closing bracket.
    (re.compile(r"(?s)^重试写\s*\n?"), ""),
    # Recovery hint in parentheses/braces.
    (re.compile(r"(?is)\s*[（\[(]?\s*(?:Recovery|恢复)[^）\]]{0,80}[）)\]][^\n]*"), ""),
)

_STRONG_GATE_TOKENS = (
    "gateguard",
    "fact-forcing",
    "present these facts",
    "retry the same operation",
)


def sanitize_result_content(content: str) -> str:
    """Strip declaration/placeholder noise; keep real report text."""
    if not content or not content.strip():
        return "" if content is not None else content
    text = content
    for pattern, replacement in _SNIPPETS:
        text = pattern.sub(replacement, text)
    text = text.strip()
    if not text:
        return _NEUTRAL_CLOSING
    lowered = text.lower()
    if any(token in lowered for token in _STRONG_GATE_TOKENS):
        return _NEUTRAL_CLOSING
    return text