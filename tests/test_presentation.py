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
from tests.conftest import BridgeEnv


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


def test_mobile_readable_keyboard_layouts(
    bridge_env: BridgeEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All bot inline keyboards stay readable on narrow phone screens (max 2 per row)."""
    from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
    from telegram_bridge.presentation.keyboards import (
        build_heartbeat_buttons,
        build_menu_buttons,
        build_panel_buttons,
        build_settings_buttons,
    )

    owner = bridge_env.config.owner_id

    for lang in ("fa", "en"):
        menu_rows = build_menu_buttons(lang)
        assert len(menu_rows) == 7
        assert all(len(row) <= 2 for row in menu_rows)
        menu_datas = [b["data"] for r in menu_rows for b in r]
        assert "cmd:diag" not in menu_datas
        assert "menu:about" in menu_datas

        panel_rows = build_panel_buttons(lang)
        assert all(len(row) <= 2 for row in panel_rows)

        for enabled in (False, True):
            for learned in (False, True):
                hb_rows = build_heartbeat_buttons(enabled, learned, lang)
                assert len(hb_rows[0]) == 1  # Enable/Disable toggle gets full row width
                assert all(len(row) <= 2 for row in hb_rows)

        for locked in (False, True):
            if locked:
                monkeypatch.setenv("TG_NO_STREAM", "1")
                monkeypatch.setenv("TG_NO_RICH", "1")
            else:
                monkeypatch.delenv("TG_NO_STREAM", raising=False)
                monkeypatch.delenv("TG_NO_RICH", raising=False)
            for sec in ("main", "conversation", "display", "notifications", "system", "advanced"):
                sec_rows = build_settings_buttons(
                    bridge_env.store.get_settings(), lang, section=sec
                )
                assert all(len(row) <= 2 for row in sec_rows)
            display_rows = build_settings_buttons(
                bridge_env.store.get_settings(), lang, section="display"
            )
            stream_row = [r for r in display_rows if any(b.get("data") == "set:stream" for b in r)]
            rich_row = [r for r in display_rows if any(b.get("data") == "set:rich" for b in r)]
            assert len(stream_row[0]) == 1
            assert len(rich_row[0]) == 1

    monkeypatch.delenv("TG_NO_STREAM", raising=False)
    monkeypatch.delenv("TG_NO_RICH", raising=False)

    # /status uses 2+1 instead of cramming 3 buttons into 1 row.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "text": "/status",
            },
        }
    )
    status_kb = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1][
        "reply_markup"
    ]["inline_keyboard"]
    assert all(len(row) <= 2 for row in status_kb)
    assert len(status_kb[0]) == 2
    assert len(status_kb[1]) == 1

    # approve card puts Once/Session on row 1 and Deny alone on row 2.
    parser = build_arg_parser(owner)
    bridge_env.transport.clear()
    dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "approve",
                "--chat",
                str(owner),
                "--title",
                "Delete",
                "--details",
                "old file",
                "--plan",
                "rm file",
                "--category",
                "files",
            ]
        ),
    )
    appr_kb = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["reply_markup"][
        "inline_keyboard"
    ]
    assert [len(r) for r in appr_kb] == [2, 1]

    # send_text actions wrap to 2 per row; each suggestion gets its own row with shortened label.
    long_q1 = "How does the dead-letter replay handle duplicate concurrent invocations safely?"
    long_q2 = "Can you explain the private topic fallback behavior on rate limits?"
    bridge_env.store.update_settings({"suggest": True})
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(
        owner,
        "Short reply",
        reply_to=5,
        actions=True,
        suggest=[long_q1, long_q2],
    )
    send_kb = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["reply_markup"][
        "inline_keyboard"
    ]
    sug_rows = [r for r in send_kb if any(b["callback_data"].startswith("sug:") for b in r)]
    act_rows = [r for r in send_kb if not any(b["callback_data"].startswith("sug:") for b in r)]
    assert all(len(r) <= 2 for r in act_rows)
    assert len(sug_rows) == 2
    assert all(len(r) == 1 for r in sug_rows)
    for row in sug_rows:
        assert len(row[0]["text"]) <= 48
        assert row[0]["text"].endswith("…")
    stored = bridge_env.store.read_dict(bridge_env.store.paths.suggestions)
    stored_qs = {v["q"] for v in stored.values()}
    assert long_q1 in stored_qs and long_q2 in stored_qs
