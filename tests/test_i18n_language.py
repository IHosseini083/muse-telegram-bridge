"""Tests for i18n catalogs, auto language detection, /settings & /language, BiDi, and profile."""

from __future__ import annotations

import logging
import string
import time
from typing import Any

import pytest
from telegram_bridge.domain.language import detect_language
from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.html_render import render_export_html
from telegram_bridge.presentation.i18n import (
    _MISSING_LOGGED,
    BOT_PROFILE_BY_LOCALE,
    COMMANDS_BY_LOCALE,
    EN_CATALOG,
    FA_CATALOG,
    LRI,
    PDI,
    t,
)
from telegram_bridge.presentation.keyboards import build_menu_buttons, build_settings_buttons
from tests.conftest import FAKE_STRANGER_ID, BridgeEnv

STRANGER = FAKE_STRANGER_ID


def _owner_msg(env: BridgeEnv, text: str, mid: int = 10) -> dict[str, Any]:
    owner = env.config.owner_id
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": text,
        },
    }


def _placeholders(template: str) -> set[str]:
    formatter = string.Formatter()
    return {field for _, field, _, _ in formatter.parse(template) if field is not None}


def test_catalog_completeness_and_placeholder_parity() -> None:
    """Every catalog key and format placeholder MUST exist in both fa and en."""
    fa_keys = set(FA_CATALOG.keys())
    en_keys = set(EN_CATALOG.keys())
    assert fa_keys == en_keys, (
        f"Catalog key mismatch! missing in en: {sorted(fa_keys - en_keys)}; "
        f"missing in fa: {sorted(en_keys - fa_keys)}"
    )
    for key in sorted(fa_keys):
        assert FA_CATALOG[key].strip(), f"Empty fa value for {key}"
        assert EN_CATALOG[key].strip(), f"Empty en value for {key}"
        assert _placeholders(FA_CATALOG[key]) == _placeholders(EN_CATALOG[key]), (
            f"Placeholder mismatch for {key}: "
            f"fa={_placeholders(FA_CATALOG[key])} vs en={_placeholders(EN_CATALOG[key])}"
        )

    fa_cmds = [name for name, _ in COMMANDS_BY_LOCALE["fa"]]
    en_cmds = [name for name, _ in COMMANDS_BY_LOCALE["en"]]
    assert fa_cmds == en_cmds
    assert "language" in fa_cmds
    for locale in ("fa", "en"):
        assert BOT_PROFILE_BY_LOCALE[locale]["description"].strip()
        assert BOT_PROFILE_BY_LOCALE[locale]["short_description"].strip()


def test_missing_key_falls_back_to_fa_and_logs_once() -> None:
    key = "test.only_in_fa_sentinel"
    FA_CATALOG[key] = "مقدار فارسی"
    _MISSING_LOGGED.discard(("en", key))
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("telegram_bridge.i18n")
    handler = _ListHandler(level=logging.WARNING)
    logger.addHandler(handler)
    try:
        first = t(key, "en")
        second = t(key, "en")
        assert first == "مقدار فارسی"
        assert second == "مقدار فارسی"
        missing_warnings = [r for r in records if r.getMessage() == "i18n_missing_key"]
        assert len(missing_warnings) == 1
    finally:
        logger.removeHandler(handler)
        FA_CATALOG.pop(key, None)
        _MISSING_LOGGED.discard(("en", key))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("سلام خوبی؟ لطفاً وضعیت سرور را بررسی کن.", "fa"),
        ("Hello there, please check the server deployment status.", "en"),
        ("لطفاً این API endpoint و Dockerfile را چک کن و خطا را بگو.", "fa"),
        ("Please explain the Persian word سلام in simple English.", "en"),
        ("/menu", None),
        ("/language en", None),
        ("/find something very long here", None),
        ("ok", None),
        ("سلام", None),
        ("123456789012345", None),
        ("😂😂😂🔥🔥🔥", None),
        ("https://example.com/some/very/long/path?query=value", None),
        ("```python\ndef hello_world():\n    return 'very long english code block'\n```", None),
        (
            "لطفاً این کد را بررسی کن:\n"
            "```python\ndef hello_world():\n    return 'long english code'\n```",
            "fa",
        ),
        (
            "Please review this snippet:\n"
            "```python\n# سلام این یک کامنت طولانی فارسی است\nx = 1\n```",
            "en",
        ),
    ],
)
def test_language_detection_heuristics(text: str, expected: str | None) -> None:
    assert detect_language(text) == expected


def test_settings_language_toggle_and_live_menu_switch(bridge_env: BridgeEnv) -> None:
    """Verify /settings toggles language and subsequent /menu renders in selected language."""
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    transport = bridge_env.transport

    # Default setting is "auto" (resolves to "fa" initially)
    assert bridge_env.store.get_settings()["language"] == "auto"
    assert bridge_env.daemon.language.resolve() == "fa"

    # Open /settings -> initial Persian sectioned hub summarizing current language
    transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/settings", mid=1)) == []
    settings_msg = [p for m, p in transport.calls if m == "sendMessage"][-1]
    assert "تنظیمات" in settings_msg["text"]
    assert "خودکار" in settings_msg["text"]
    first_btn = settings_msg["reply_markup"]["inline_keyboard"][0][0]
    assert first_btn["callback_data"] == "set:sec:conversation"

    # Legacy set:language button still cycles: auto -> fa -> en -> auto
    def _tap_set_language(update_id: int) -> dict[str, Any]:
        transport.clear()
        router.dispatch(
            {
                "update_id": update_id,
                "callback_query": {
                    "id": f"cb_{update_id}",
                    "from": {"id": owner},
                    "data": "set:language",
                    "message": {"message_id": 50, "chat": {"id": owner, "type": "private"}},
                },
            }
        )
        return [p for m, p in transport.calls if m == "editMessageText"][-1]

    edit1 = _tap_set_language(2)
    assert bridge_env.store.get_settings()["language"] == "fa"
    assert "تنظیمات" in edit1["text"]

    # Tap set:language again: fa -> en (hub immediately re-renders in English!)
    edit2 = _tap_set_language(3)
    assert bridge_env.store.get_settings()["language"] == "en"
    assert "Settings" in edit2["text"]
    assert "Language: English" in edit2["text"]

    # Now send /menu -> entire menu greeting & buttons render in English!
    transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/menu", mid=4)) == []
    menu_msg = [p for m, p in transport.calls if m == "sendMessage"][-1]
    assert "Send your message or pick an option" in menu_msg["text"]
    en_labels = [btn["text"] for row in menu_msg["reply_markup"]["inline_keyboard"] for btn in row]
    assert "🎨 Image" in en_labels
    assert "⚙️ Settings" in en_labels
    assert "❓ Help" in en_labels

    # Tap set:language third time: en -> auto
    _tap_set_language(5)
    assert bridge_env.store.get_settings()["language"] == "auto"


def test_language_command_picker_and_auto_manual_override(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    transport = bridge_env.transport

    # Auto mode: incoming English message updates detected_language and worker prefs
    items = router.dispatch(
        _owner_msg(bridge_env, "Please summarize the deployment checklist for me.", mid=10)
    )
    router.queue_items(items)
    assert bridge_env.store.get_detected_language() == "en"
    assert items[0]["prefs"]["language"] == "en"
    assert items[0]["prefs"]["language_mode"] == "auto"

    # Very short message in auto mode keeps previous detected language ("en")
    short_items = router.dispatch(_owner_msg(bridge_env, "ok 👍", mid=11))
    router.queue_items(short_items)
    assert bridge_env.store.get_detected_language() == "en"
    assert short_items[0]["prefs"]["language"] == "en"

    # /language command opens explicit picker in current resolved language (English)
    transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/language", mid=12)) == []
    picker_msg = [p for m, p in transport.calls if m == "sendMessage"][-1]
    assert "Select Interface Language" in picker_msg["text"]

    # Select manual Persian via callback lang:fa -> overrides English messages!
    transport.clear()
    router.dispatch(
        {
            "update_id": 13,
            "callback_query": {
                "id": "cb_lang_fa",
                "from": {"id": owner},
                "data": "lang:fa",
                "message": {"message_id": 80, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert bridge_env.store.get_settings()["language"] == "fa"
    edit_call = [p for m, p in transport.calls if m == "editMessageText"][-1]
    assert "انتخاب زبان رابط" in edit_call["text"]

    # Incoming English message must NOT override manual Persian selection
    en_items = router.dispatch(
        _owner_msg(bridge_env, "This is another long English sentence to test override.", mid=14)
    )
    router.queue_items(en_items)
    assert en_items[0]["prefs"]["language"] == "fa"
    assert en_items[0]["prefs"]["language_mode"] == "fa"

    # Switch back to auto via /language auto -> resumes auto-detection!
    assert router.dispatch(_owner_msg(bridge_env, "/language auto", mid=15)) == []
    assert bridge_env.store.get_settings()["language"] == "auto"
    fa_items = router.dispatch(
        _owner_msg(bridge_env, "سلام لطفاً فایل‌های پروژه را بررسی کن و گزارش بده.", mid=16)
    )
    router.queue_items(fa_items)
    assert bridge_env.store.get_detected_language() == "fa"
    assert fa_items[0]["prefs"]["language"] == "fa"


def test_stale_cross_language_buttons_and_stranger_firewall(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    transport = bridge_env.transport

    # Stranger trying /language or lang:en gets ZERO API calls and ZERO items
    for upd in [
        {
            "update_id": 900,
            "message": {
                "message_id": 1,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/language en",
            },
        },
        {
            "update_id": 901,
            "callback_query": {
                "id": "cb_stranger",
                "from": {"id": STRANGER},
                "data": "lang:en",
                "message": {"message_id": 1, "chat": {"id": STRANGER, "type": "private"}},
            },
        },
    ]:
        transport.clear()
        assert router.dispatch(upd) == []
        assert transport.calls == []

    # Switch owner UI to English, then tap an old Persian button (label in Persian, data cmd:status)
    bridge_env.daemon.language.set_mode("en")
    transport.clear()
    router.dispatch(
        {
            "update_id": 902,
            "callback_query": {
                "id": "cb_old_fa",
                "from": {"id": owner},
                "data": "cmd:status",
                "message": {
                    "message_id": 20,
                    "chat": {"id": owner, "type": "private"},
                    "reply_markup": {
                        "inline_keyboard": [[{"text": "📡 وضعیت", "callback_data": "cmd:status"}]]
                    },
                },
            },
        }
    )
    assert any(m == "answerCallbackQuery" for m, _ in transport.calls)
    status_calls = [p for m, p in transport.calls if m == "sendMessage"]
    assert status_calls and "Bridge Status" in status_calls[-1]["text"]


def test_answer_actions_and_translate_button_visibility(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    gw = bridge_env.gateway
    transport = bridge_env.transport

    # UI=fa, answer=en -> Translate button MUST appear in Persian
    bridge_env.daemon.language.set_mode("fa")
    transport.clear()
    gw.send_text(
        owner,
        "Here is a complete English explanation of how the architecture works.",
        reply_to=100,
        actions=True,
    )
    sent = [p for m, p in transport.calls if m == "sendMessage"][-1]
    action_rows = sent["reply_markup"]["inline_keyboard"]
    assert all(len(row) <= 2 for row in action_rows)
    action_btns = [b for row in action_rows for b in row]
    action_datas = [b["callback_data"] for b in action_btns]
    assert "act:tr:100" in action_datas
    assert any(b["text"] == "🌐 ترجمه" for b in action_btns)

    # UI=fa, answer=fa -> Translate button MUST NOT appear
    transport.clear()
    gw.send_text(
        owner,
        "این یک توضیح کامل به زبان فارسی درباره معماری پل تلگرام است.",
        reply_to=101,
        actions=True,
    )
    sent_fa = [p for m, p in transport.calls if m == "sendMessage"][-1]
    action_datas_fa = [
        b["callback_data"] for row in sent_fa["reply_markup"]["inline_keyboard"] for b in row
    ]
    assert "act:tr:101" not in action_datas_fa

    # UI=en, answer=fa -> Translate button MUST appear in English
    bridge_env.daemon.language.set_mode("en")
    transport.clear()
    gw.send_text(
        owner,
        "این یک توضیح کامل به زبان فارسی درباره معماری پل تلگرام است.",
        reply_to=102,
        actions=True,
    )
    sent_en = [p for m, p in transport.calls if m == "sendMessage"][-1]
    action_btns_en = [b for row in sent_en["reply_markup"]["inline_keyboard"] for b in row]
    assert any(
        b["callback_data"] == "act:tr:102" and b["text"] == "🌐 Translate" for b in action_btns_en
    )


def test_telegram_native_profile_localization_and_get_commands(bridge_env: BridgeEnv) -> None:
    transport = bridge_env.transport
    gw = bridge_env.gateway

    transport.clear()
    res = gw.set_profile(verify=True)
    assert res["ok"] is True
    assert set(res["verified"].keys()) == {"default", "fa", "en"}

    set_cmd_calls = [p for m, p in transport.calls if m == "setMyCommands"]
    lang_codes = [p.get("language_code") for p in set_cmd_calls]
    assert "fa" in lang_codes
    assert "en" in lang_codes
    assert None in lang_codes  # default fallback

    set_desc_calls = [p for m, p in transport.calls if m == "setMyDescription"]
    assert {p.get("language_code") for p in set_desc_calls} == {"fa", "en", None}

    get_cmd_calls = [p for m, p in transport.calls if m == "getMyCommands"]
    assert {p.get("language_code") for p in get_cmd_calls} == {"fa", "en", None}

    # CLI get-commands with --lang
    parser = build_arg_parser(bridge_env.config.owner_id)
    transport.clear()
    cli_res = dispatch_cli(gw, parser.parse_args(["get-commands", "--lang", "en"]))
    assert cli_res["ok"] is True
    assert transport.calls[-1] == ("getMyCommands", {"language_code": "en"})


def test_keyboards_and_bidi_rtl_safety(bridge_env: BridgeEnv) -> None:
    # Both languages render valid keyboards
    fa_menu = build_menu_buttons("fa")
    en_menu = build_menu_buttons("en")
    assert len(fa_menu) == len(en_menu)
    fa_settings = build_settings_buttons(bridge_env.store.get_settings(), "fa", detected_lang="fa")
    en_settings = build_settings_buttons(bridge_env.store.get_settings(), "en", detected_lang="en")
    assert len(fa_settings) == len(en_settings)

    # BiDi directional isolates protect mixed LTR tokens inside RTL Persian output
    bridge_env.daemon.language.set_mode("fa")
    status_fa = bridge_env.daemon.commands.status_text()
    assert f"{LRI}@{bridge_env.config.bot_username}{PDI}" in status_fa

    diag_fa = bridge_env.daemon.commands.diag_text()
    assert f"{LRI}PID " in diag_fa and PDI in diag_fa

    # Timer footer in Persian isolates M:SS duration
    bridge_env.store.record_pending([f"{bridge_env.config.owner_id}:200"], now=time.time() - 75)
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(
        bridge_env.config.owner_id,
        "پاسخ آزمایشی با کد <code>foo_bar()</code> و لینک https://example.com",
        reply_to=200,
    )
    sent_text = [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert f"{LRI}1:" in sent_text and PDI in sent_text

    # Export HTML respects RTL/LTR and unicode-bidi:plaintext for mixed content
    fa_html = render_export_html(
        [{"role": "user", "text": "سلام API https://example.com"}], lang="fa"
    )
    en_html = render_export_html([{"role": "user", "text": "Hello سلام"}], lang="en")
    assert "lang='fa' dir='rtl'" in fa_html
    assert "lang='en' dir='ltr'" in en_html
    assert "unicode-bidi:plaintext" in fa_html
    assert "dir='auto'" in fa_html
