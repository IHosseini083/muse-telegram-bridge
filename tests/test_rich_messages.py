"""Tests for Bot API 10.5 Rich Messages (sendRichMessage, rich edit, limits, RTL, fallbacks)."""

from __future__ import annotations

import pytest
from telegram_bridge.config import TelegramLimits
from telegram_bridge.presentation.keyboards import build_settings_buttons
from telegram_bridge.presentation.rich_render import (
    build_input_rich_message,
    detect_rich_rtl,
    rich_to_plain_text,
    should_use_rich,
    split_rich_html,
    validate_rich_blocks,
    validate_rich_html,
)
from tests.conftest import BridgeEnv


def test_should_use_rich_is_selective() -> None:
    assert should_use_rich("<b>Hello</b> world!") is False
    assert should_use_rich("Short Persian reply: سلام دنیا") is False
    assert should_use_rich("<table><tr><th>A</th></tr><tr><td>1</td></tr></table>") is True
    assert should_use_rich("<details><summary>More</summary><p>Info</p></details>") is True
    assert should_use_rich("<h2>Overview</h2><p>Body</p>") is True
    assert should_use_rich("<ul><li>[x] Done</li><li>[ ] Todo</li></ul>") is True
    assert should_use_rich("Formula: $$E = mc^2$$") is True
    assert should_use_rich("Plain text", explicit=True) is True


def test_validate_rich_html_enforces_all_bot_api_105_limits() -> None:
    lim = TelegramLimits()

    # 1. Valid RTL Persian + table + task list + details + LaTeX + code
    valid_fa = (
        "<h2>گزارش وضعیت</h2>"
        "<table><tr><th>سرویس</th><th>وضعیت</th></tr>"
        "<tr><td><b>Bridge</b></td><td><code>OK</code></td></tr></table>"
        "<ul><li>[x] تست اول</li><li>[ ] تست دوم</li></ul>"
        "<details><summary>جزئیات</summary><p>فرمول: $$\\sum_{i=1}^n x_i$$</p></details>"
    )
    res = validate_rich_html(valid_fa, limits=lim)
    assert res.ok is True
    assert detect_rich_rtl(valid_fa, "fa") is True

    # 2. Exceeds 32,768 UTF-8 chars (including formula source / alt text)
    too_long = "<p>" + ("a" * (lim.rich_max_chars + 10)) + "</p>"
    assert validate_rich_html(too_long, limits=lim).ok is False

    alt_overflow = f'<img src="tg://photo?id=1" alt="{"x" * (lim.rich_max_chars + 1)}">'
    assert validate_rich_html(alt_overflow, limits=lim).ok is False

    # 3. Exceeds 500 blocks
    many_blocks = "".join(f"<p>row {i}</p>" for i in range(lim.rich_max_blocks + 2))
    assert validate_rich_html(many_blocks, limits=lim).ok is False

    # 4. Exceeds 16 nesting levels
    nested = ("<blockquote>" * 17) + "deep" + ("</blockquote>" * 17)
    assert validate_rich_html(nested, limits=lim).ok is False

    # 5. Exceeds 50 media attachments
    many_media = "".join(f'<img src="tg://photo?id={i}">' for i in range(51))
    assert validate_rich_html(many_media, limits=lim).ok is False

    # 6. Table > 20 columns rejected
    wide_row = "<table><tr>" + ("<td>c</td>" * 21) + "</tr></table>"
    assert validate_rich_html(wide_row, limits=lim).ok is False

    # 7. Nested block tag inside table cell rejected (inline formatting only in cells)
    bad_cell = "<table><tr><td><ul><li>nope</li></ul></td></tr></table>"
    check_bad_cell = validate_rich_html(bad_cell, limits=lim)
    assert check_bad_cell.ok is False
    assert "inline formatting only" in check_bad_cell.reason


def test_validate_rich_blocks_enforces_105_breaking_changes() -> None:
    # Bot API 10.5: expandable_block_quotation must use `blocks`, NOT deprecated `text`
    deprecated_quote = [{"type": "expandable_block_quotation", "text": "old format"}]
    res_old = validate_rich_blocks(deprecated_quote)
    assert res_old.ok is False
    assert "blocks" in res_old.reason

    valid_quote = [
        {
            "type": "expandable_block_quotation",
            "blocks": [{"type": "paragraph", "text": "new 10.5 format"}],
        }
    ]
    assert validate_rich_blocks(valid_quote).ok is True

    # Formula nodes must hold raw unescaped LaTeX
    escaped_formula = [{"type": "mathematical_expression", "expression": "x &lt; y &amp; z"}]
    assert validate_rich_blocks(escaped_formula).ok is False
    raw_formula = [{"type": "mathematical_expression", "expression": r"\int_0^1 x^2\,dx < 1"}]
    assert validate_rich_blocks(raw_formula).ok is True

    # Table align/valign and inline-only cells
    valid_table = [
        {
            "type": "table",
            "align": "center",
            "valign": "middle",
            "rows": [[{"text": "Col A", "align": "left"}, {"text": "Col B", "valign": "top"}]],
        }
    ]
    assert validate_rich_blocks(valid_table).ok is True
    bad_align = [{"type": "table", "align": "diagonal", "rows": [[{"text": "x"}]]}]
    assert validate_rich_blocks(bad_align).ok is False
    nested_cell_block = [
        {"type": "table", "rows": [[{"blocks": [{"type": "paragraph", "text": "nested"}]}]]}
    ]
    assert validate_rich_blocks(nested_cell_block).ok is False

    # Plain-text extraction works for native blocks too
    extracted = rich_to_plain_text({"blocks": valid_quote + raw_formula})
    assert "new 10.5 format" in extracted
    assert r"\int_0^1" in extracted


def test_split_rich_html_chunks_and_signals_fallback_on_structural_error() -> None:
    lim = TelegramLimits(rich_max_chars=120, rich_max_blocks=4)
    html_text = "".join(f"<p>Paragraph number {i} with content.</p>" for i in range(6))
    chunks = split_rich_html(html_text, limits=lim)
    assert len(chunks) >= 2
    assert all(validate_rich_html(c, limits=lim).ok for c in chunks)

    # Unsplittable structural violation (nested block inside td) returns empty -> plain fallback
    invalid = "<table><tr><td><h2>illegal</h2></td></tr></table>"
    assert split_rich_html(invalid, limits=lim) == []


def test_gateway_send_rich_message_rtl_and_rejection_fallback(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    rich_fa = (
        "<h2>جدول مقایسه</h2>"
        "<table><tr><th>ویژگی</th><th>وضعیت</th></tr>"
        "<tr><td>فارسی</td><td><code>فعال</code></td></tr></table>"
    )
    bridge_env.transport.clear()
    res = bridge_env.gateway.send_text(owner, rich_fa, reply_to=10)
    assert res["ok"] is True

    rich_calls = [p for m, p in bridge_env.transport.calls if m == "sendRichMessage"]
    assert len(rich_calls) == 1
    assert rich_calls[0]["rich_message"]["is_rtl"] is True
    assert "<table>" in rich_calls[0]["rich_message"]["html"]

    # English rich message does NOT set is_rtl=True
    en_rich = build_input_rich_message("<h2>Metrics</h2><p>All green</p>", ui_lang="en")
    assert en_rich.get("is_rtl") is None

    # Rejection by Telegram -> silent automatic fallback to plain HTML sendMessage
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "sendRichMessage",
        {"ok": False, "error_code": 400, "description": "Bad Request: method not supported"},
    )
    res_fb = bridge_env.gateway.send_text(owner, rich_fa, reply_to=11, rich=True)
    assert res_fb["ok"] is True
    assert any(m == "sendRichMessage" for m, _ in bridge_env.transport.calls)
    assert any(m == "sendMessage" for m, _ in bridge_env.transport.calls)


def test_gateway_rich_edit_and_fallback(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    rich_html = "<h3>Updated</h3><ul><li>Item 1</li><li>Item 2</li></ul>"
    bridge_env.transport.clear()
    res = bridge_env.gateway.edit_text(rich_html, chat_id=owner, message_id=50, rich=True)
    assert res["ok"] is True
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert len(edits) == 1
    assert "rich_message" in edits[0]
    assert "text" not in edits[0]

    # When Telegram rejects rich edit -> falls back silently to plain HTML editMessageText
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "editMessageText",
        {"ok": False, "error_code": 400, "description": "Bad Request: invalid rich_message"},
    )
    res2 = bridge_env.gateway.edit_text(rich_html, chat_id=owner, message_id=51, rich=True)
    assert res2["ok"] is True
    edits2 = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert len(edits2) == 2
    assert "rich_message" in edits2[0]
    assert "text" in edits2[1]


def test_rich_secret_guard_and_feature_flags_disable_rich(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = bridge_env.config.owner_id
    synthetic_token = "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"
    secret_rich = f"<h2>Leak</h2><p>Token {synthetic_token}</p>"

    # Secret guard runs BEFORE rich conversion -> zero sendRichMessage calls
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(owner, secret_rich, reply_to=20, rich=True)
    assert not any(m == "sendRichMessage" for m, _ in bridge_env.transport.calls)

    # settings.rich = False -> exact legacy behavior (zero sendRichMessage calls)
    sample = "<table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
    bridge_env.store.update_settings({"rich": False})
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(owner, sample, reply_to=21, rich=True)
    assert not any(m == "sendRichMessage" for m, _ in bridge_env.transport.calls)
    assert any(m == "sendMessage" for m, _ in bridge_env.transport.calls)

    # TG_NO_RICH=1 hard overrides settings.rich=True and shows locked label in fa/en
    bridge_env.store.update_settings({"rich": True})
    monkeypatch.setenv("TG_NO_RICH", "1")
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(owner, sample, reply_to=22, rich=True)
    assert not any(m == "sendRichMessage" for m, _ in bridge_env.transport.calls)

    fa_rows = build_settings_buttons(bridge_env.store.get_settings(), "fa", section="display")
    en_rows = build_settings_buttons(bridge_env.store.get_settings(), "en", section="display")
    assert any("TG_NO_RICH=1" in b["text"] for row in fa_rows for b in row)
    assert any("TG_NO_RICH=1" in b["text"] for row in en_rows for b in row)
