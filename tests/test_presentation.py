"""Tests for UTF-16 HTML splitting, rich fallback, and inline keyboard validation."""

from __future__ import annotations

import pytest
from telegram_bridge.errors import ValidationError
from telegram_bridge.presentation.html_render import (
    detect_code_extension,
    html_split,
    is_primarily_code_block,
    render_export_html,
    rich_to_basic,
    utf16_len,
    visible_len,
)
from telegram_bridge.presentation.keyboards import build_keyboard, strip_keyboard_styles


def test_utf16_surrogate_pairs_and_persian_split() -> None:
    # Emoji uses 2 UTF-16 code units; Persian characters use 1 each.
    assert utf16_len("🎉") == 2
    text = "<b>" + ("سلام 🎉 " * 600) + "</b>"
    chunks = html_split(text, limit=500)
    assert len(chunks) > 2
    for chunk in chunks:
        assert visible_len(chunk) <= 500
        assert chunk.count("<b>") == chunk.count("</b>")
        assert not chunk.startswith(" ")


def test_html_split_nested_tags_preserve_attributes() -> None:
    body = '<pre><code class="language-python">' + ("x = 1\n" * 300) + "</code></pre>"
    chunks = html_split(body, limit=400)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert visible_len(chunk) <= 400
        assert '<pre><code class="language-python">' in chunk
        assert "</code></pre>" in chunk


def test_html_split_oversized_single_word_and_entities_regression() -> None:
    # Single unbroken token longer than limit containing HTML entities & emojis
    giant = "<b>" + ("a&amp;b🎉" * 120) + "</b>"
    chunks = html_split(giant, limit=100)
    assert len(chunks) >= 5
    for chunk in chunks:
        assert visible_len(chunk) <= 100
        assert chunk.count("<b>") == chunk.count("</b>")
        # Must never split an HTML entity in half
        assert "&am" not in chunk.replace("&amp;", "")


def test_code_detection_and_rich_fallback() -> None:
    code_msg = '<pre><code class="language-python">' + ("print(1)\n" * 200) + "</code></pre>"
    assert is_primarily_code_block(code_msg) is True
    assert detect_code_extension(code_msg) == ".py"

    rich = (
        "<details>مخفی</details>\n"
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>\n"
        "[ ] todo\n[x] done"
    )
    basic = rich_to_basic(rich)
    assert "<blockquote expandable>مخفی</blockquote>" in basic
    assert "<pre>A | B\n1 | 2</pre>" in basic
    assert "⬜️ todo" in basic
    assert "☑️ done" in basic

    doc = render_export_html([{"role": "user", "text": "<b>test</b>"}])
    assert "dir='rtl'" in doc
    assert "&lt;b&gt;test&lt;/b&gt;" in doc


def test_keyboard_limits_and_style_stripping() -> None:
    # 64-byte UTF-8 callback limit (Persian is 2 bytes/char)
    with pytest.raises(ValidationError):
        build_keyboard([[{"text": "bad", "data": "س" * 33}]])  # 66 UTF-8 bytes
    with pytest.raises(ValidationError):
        build_keyboard([[{"text": "empty", "data": ""}]])
    with pytest.raises(ValidationError):
        build_keyboard([[{"text": "copy", "copy": ""}]])

    markup = build_keyboard(
        [
            [
                {
                    "text": "Stop",
                    "data": "stop:1:2",
                    "style": "danger",
                    "icon_custom_emoji_id": "12345",
                },
                {"text": "Copy", "copy": "hello"},
                {"text": "Inline", "inline": "ask "},
            ]
        ]
    )
    btn0 = markup["inline_keyboard"][0][0]
    assert btn0["style"] == "danger"
    assert btn0["icon_custom_emoji_id"] == "12345"

    stripped = strip_keyboard_styles(markup)
    btn0_clean = stripped["inline_keyboard"][0][0]
    assert "style" not in btn0_clean
    assert "icon_custom_emoji_id" not in btn0_clean
    assert btn0_clean["callback_data"] == "stop:1:2"
