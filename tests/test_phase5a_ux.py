"""Phase 5A tests: onboarding, settings, status, menu, suggestions, honest UX, and defaults."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    DEFAULT_EPHEMERAL,
    DEFAULT_RICH,
    DEFAULT_STREAM,
    is_ephemeral_enabled,
    is_rich_enabled,
    is_streaming_enabled,
)
from telegram_bridge.presentation.i18n import render_help, thinking_phases
from telegram_bridge.presentation.keyboards import build_menu_buttons, build_settings_buttons
from tests.conftest import BridgeEnv


def _owner_msg(owner: int, text: str, mid: int = 10) -> dict[str, Any]:
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": text,
        },
    }


def _owner_cb(owner: int, data: str, mid: int = 50, cid: str = "cb1") -> dict[str, Any]:
    return {
        "update_id": mid + 100,
        "callback_query": {
            "id": cid,
            "from": {"id": owner},
            "data": data,
            "message": {"message_id": mid, "chat": {"id": owner, "type": "private"}},
        },
    }


def test_item1_first_start_onboarding_and_about_limits(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # First /start shows honest welcome card with suggested first actions.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/start", mid=1))
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "unofficial" in sent["text"].lower()
    assert "asleep" in sent["text"].lower()
    assert "quota" in sent["text"].lower()
    assert "muse app" in sent["text"].lower()
    assert "voice" in sent["text"].lower()
    cb_datas = [b["callback_data"] for r in sent["reply_markup"]["inline_keyboard"] for b in r]
    assert {"onb:test", "onb:language", "cmd:status", "cmd:help"} == set(cb_datas)
    assert bridge_env.store.is_onboarding_shown() is True

    # Second /start shows regular main menu.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/start", mid=2))
    sent2 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Send your message or pick an option" in sent2["text"]

    # Onboarding test button gives zero-token confirmation.
    bridge_env.transport.clear()
    router.dispatch(_owner_cb(owner, "onb:test", mid=3, cid="cb_t"))
    assert any(
        m == "sendMessage" and "zero quota" in p["text"].lower()
        for m, p in bridge_env.transport.calls
    )

    # Menu About & limits button renders honest limits card.
    bridge_env.transport.clear()
    router.dispatch(_owner_cb(owner, "menu:about", mid=4, cid="cb_a"))
    about_edit = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert "About &amp; Limits" in about_edit["text"]
    assert "unofficial" in about_edit["text"].lower()


def test_item2_sectioned_settings_pickers_and_quiet_hours(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Hub opens with 4 sections + Advanced and visible quiet-hours range.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/settings", mid=1))
    hub = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "23:00–07:30" in hub["text"]
    hub_data = {b["callback_data"] for r in hub["reply_markup"]["inline_keyboard"] for b in r}
    assert {
        "set:sec:conversation",
        "set:sec:display",
        "set:sec:notifications",
        "set:sec:system",
        "set:sec:advanced",
        "set:close",
    } == hub_data

    # Open notifications -> edit quiet_from -> pick 22:00 -> persisted & shown.
    router.dispatch(_owner_cb(owner, "set:sec:notifications", mid=10, cid="c1"))
    router.dispatch(_owner_cb(owner, "set:pick:quiet_from", mid=10, cid="c2"))
    pick_msg = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert any(
        b["text"] == "✓ 23:00" for r in pick_msg["reply_markup"]["inline_keyboard"] for b in r
    )
    router.dispatch(_owner_cb(owner, "set:val:quiet_from:22:00", mid=10, cid="c3"))
    assert bridge_env.store.get_settings()["quiet_from"] == "22:00"
    notif_edit = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert any(
        "22:00–07:30" in b["text"] for r in notif_edit["reply_markup"]["inline_keyboard"] for b in r
    )

    # Length & interval pickers mark active item and persist.
    router.dispatch(_owner_cb(owner, "set:val:length:detailed", mid=10, cid="c4"))
    assert bridge_env.store.get_settings()["length"] == "detailed"
    router.dispatch(_owner_cb(owner, "set:val:interval:12", mid=10, cid="c5"))
    assert bridge_env.store.get_settings()["update_check_interval_hours"] == 12

    # Legacy set:anim button is a clean no-op without raising.
    before = bridge_env.store.get_settings()
    router.dispatch(_owner_cb(owner, "set:anim", mid=10, cid="c6"))
    assert bridge_env.store.get_settings() == before


def test_item3_and_4_clean_status_panel_help_and_menu(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # /status: plain-language verdict + next step + max 3 buttons (2+1), zero raw PID/rx/err dumps.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/status", mid=1))
    st = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "PID" not in st["text"]
    assert "rx=" not in st["text"]
    kb = st["reply_markup"]["inline_keyboard"]
    assert sum(len(r) for r in kb) == 3
    assert [len(r) for r in kb] == [2, 1]
    assert kb[1][0]["callback_data"] == "panel:diag"

    # /menu: row 1 has New chat & Reminders; zero cmd:diag anywhere.
    menu = build_menu_buttons("en")
    assert [b["data"] for b in menu[0]] == ["cmd:new", "cmd:reminders"]
    assert "cmd:diag" not in {b["data"] for r in menu for b in r}

    # /help clearly distinguishes status, panel, diag, doctor.
    help_en = render_help("en")
    assert "Plain-language status" in help_en
    assert "Hub for settings" in help_en
    assert "Technical details" in help_en
    assert "Automated bridge health check" in help_en


def test_item5_unknown_command_suggestions(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Typo suggests canonical command with button + Help.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/statuz", mid=1))
    msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "/status" in msg["text"]
    datas = [b["callback_data"] for r in msg["reply_markup"]["inline_keyboard"] for b in r]
    assert datas == ["cmd:status", "cmd:help"]

    # Alias typo (/recp -> alias /recap) suggests canonical /summary.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/recp", mid=2))
    msg2 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "/summary" in msg2["text"]

    # Unrelated command offers Help button without bogus suggestion.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/zzzzqqq", mid=3))
    msg3 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    datas3 = [b["callback_data"] for r in msg3["reply_markup"]["inline_keyboard"] for b in r]
    assert datas3 == ["cmd:help"]


def test_item6_and_7_single_feedback_channel_and_honest_phases(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    th = bridge_env.daemon.thinking

    # Item 7: thinking_phases never returns timer-invented Checking/Writing/Still working.
    for lang in ("fa", "en"):
        labels = [lbl for _sec, lbl in thinking_phases(lang)]
        assert len(labels) == 1
        assert all(bad not in labels[0] for bad in ("Checking", "Writing", "Still working"))

    # Item 6: quiet mode gets 👀 on start/queue, ✅ on completion, ❌ on failure w/ fallback.
    bridge_env.store.update_settings({"status_verbosity": "quiet", "stream": False})
    bridge_env.transport.clear()
    state = th.consume_state(owner, 70)
    assert state.source_message_id == 70
    # Simulate quiet task with no bubble.
    from telegram_bridge.domain.thinking import ThinkingState

    quiet_state = ThinkingState(
        bubble_id=None,
        start_ts=100.0,
        draft_id=None,
        mode="silent",
        thread_id=None,
        verbosity="quiet",
        lang="en",
        source_message_id=70,
    )
    th.finalize_bubble(owner, quiet_state, outcome="completed", now=105.0)
    reactions = [
        p["reaction"][0]["emoji"]
        for m, p in bridge_env.transport.calls
        if m == "setMessageReaction"
    ]
    assert reactions == ["✅"]

    # Fallback to 👎 on REACTION_INVALID for failed outcome.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "setMessageReaction", {"ok": False, "description": "Bad Request: REACTION_INVALID"}
    )
    th.finalize_bubble(owner, quiet_state, outcome="failed", now=106.0)
    reactions_fail = [
        p["reaction"][0]["emoji"]
        for m, p in bridge_env.transport.calls
        if m == "setMessageReaction"
    ]
    assert reactions_fail == ["❌", "👎"]

    # Log mode emits zero reactions.
    bridge_env.store.update_settings({"status_verbosity": "log"})
    bridge_env.transport.clear()
    log_state = ThinkingState(
        bubble_id=None,
        start_ts=100.0,
        draft_id=None,
        mode="silent",
        thread_id=None,
        verbosity="log",
        lang="en",
        source_message_id=71,
    )
    th.finalize_bubble(owner, log_state, outcome="completed", now=107.0)
    assert not any(m == "setMessageReaction" for m, _ in bridge_env.transport.calls)


def test_item8_every_setting_has_consumer_and_defaults_agree(bridge_env: BridgeEnv) -> None:
    defaults = bridge_env.config.default_user_settings()
    assert "anim" not in defaults

    # 1. Defaults agree across config, is_*_enabled(), and keyboard rendering.
    assert is_streaming_enabled({}) is DEFAULT_STREAM is bool(defaults["stream"])
    assert is_rich_enabled({}) is DEFAULT_RICH is bool(defaults["rich"])
    assert is_ephemeral_enabled({}) is DEFAULT_EPHEMERAL is bool(defaults["ephemeral"])

    # Legacy settings.json with "anim": true and missing new keys loads cleanly without quarantine.
    bridge_env.store.ensure_dir()
    bridge_env.store.paths.settings.write_text(
        json.dumps({"_schema_version": 1, "data": {"anim": True, "length": "short"}}),
        encoding="utf-8",
    )
    loaded = bridge_env.store.get_settings()
    assert loaded["length"] == "short"
    assert loaded["stream"] is DEFAULT_STREAM
    assert loaded["rich"] is DEFAULT_RICH
    assert loaded["ephemeral"] is DEFAULT_EPHEMERAL
    assert bridge_env.store.list_quarantined_files() == []

    # Check rendered display section reflects default stream=False ("⬜️") and rich=True ("✅").
    display_en = build_settings_buttons({}, "en", section="display")
    by_data = {b["data"]: b["text"] for r in display_en for b in r}
    assert "⬜️" in by_data["set:stream"]
    assert "✅" in by_data["set:rich"]

    # 2. Every key in default_user_settings() has a real consumer outside config/models/diag_bundle.
    pkg_root = Path(__file__).resolve().parents[1] / "telegram_bridge"
    excluded = {"config.py", "models.py", "diag_bundle.py"}
    corpus_parts: list[str] = []
    for py_file in pkg_root.rglob("*.py"):
        if py_file.name in excluded:
            continue
        corpus_parts.append(py_file.read_text(encoding="utf-8"))
    corpus = "\n".join(corpus_parts)

    # Also treat keys read inside config.py helper functions called outside config.py as consumed.
    cfg_src = (pkg_root / "config.py").read_text(encoding="utf-8")
    cfg_helpers: dict[str, set[str]] = {}
    cur_fn: str | None = None
    for line in cfg_src.splitlines():
        m_fn = re.match(r"^def (\w+)\(", line)
        if m_fn:
            cur_fn = m_fn.group(1)
            continue
        if cur_fn and not line.startswith((" ", "\t")) and line.strip():
            cur_fn = None
        if cur_fn and cur_fn != "default_user_settings":
            for m_key in re.finditer(r"""\.get\(["'](\w+)["']""", line):
                cfg_helpers.setdefault(m_key.group(1), set()).add(cur_fn)

    missing_consumers: list[str] = []
    for key in defaults:
        if re.search(rf"""["']{re.escape(key)}["']""", corpus):
            continue
        if any(re.search(rf"\b{re.escape(fn)}\(", corpus) for fn in cfg_helpers.get(key, set())):
            continue
        missing_consumers.append(key)
    assert missing_consumers == [], f"Settings without consumers: {missing_consumers}"
