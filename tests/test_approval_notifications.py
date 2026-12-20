"""Tests for precise Muse app approval-card notifications and bubble transitions."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway, build_arg_parser, dispatch_cli
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport


class _Clock:
    def __init__(self, start: float | None = None) -> None:
        self.now = time.time() if start is None else start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _make_env(
    tmp_path: Path,
    *,
    lang: str = "en",
    verbosity: str = "normal",
    muse_app_url: str = "",
) -> tuple[BridgeConfig, StateStore, FakeTransport, _Clock, ListenerDaemon, TelegramGateway]:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        muse_app_url=muse_app_url,
        state_dir=tmp_path / "state",
        sync_bg=True,
        cli_mode=False,
    )
    store = StateStore(cfg)
    store.update_settings({"stream": False, "status_verbosity": verbosity, "language": lang})
    transport = FakeTransport()
    clock = _Clock()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    daemon.thinking._clock = clock
    gateway = TelegramGateway(
        cfg,
        store,
        transport,
        thinking=daemon.thinking,
        approvals=daemon.approvals,
        reminders=daemon.reminders,
        language=daemon.language,
        sleep_fn=lambda _s: None,
    )
    gateway.sender._clock = clock
    return cfg, store, transport, clock, daemon, gateway


def test_worker_waiting_approval_fires_single_ringing_notification_with_site_and_reason(
    tmp_path: Path,
) -> None:
    for lang, expected_phrase, expected_why in (
        ("en", "cannot be approved inside Telegram", "Why: Read pull requests"),
        ("fa", "از داخل تلگرام قابل تأیید نیست", "دلیل: Read pull requests"),
    ):
        cfg, _store, tr, clk, d, gw = _make_env(tmp_path / lang, lang=lang, verbosity="normal")
        owner = cfg.owner_id
        d.thinking.start(owner, 10, d.commands.send_local, lang=lang, now=clk())
        d.thinking.update_phase(owner, 10, "Checking repository", now=clk())
        tr.clear()

        parser = build_arg_parser(owner)
        args = parser.parse_args(
            [
                "phase",
                "--chat",
                str(owner),
                "--task",
                "10",
                "--waiting-approval",
                "--site",
                "github.com",
                "--reason",
                "Read pull requests",
                "--ttl",
                "180",
            ]
        )
        res = dispatch_cli(gw, args)
        assert res == {"ok": True}

        notifs = [p for m, p in tr.calls if m == "sendMessage"]
        assert len(notifs) == 1
        assert notifs[0]["disable_notification"] is False
        assert "github.com" in notifs[0]["text"]
        assert expected_why in notifs[0]["text"]
        assert expected_phrase in notifs[0]["text"]
        assert "reply_markup" not in notifs[0]  # never fabricates a deep link

        # Highlighted approval line with TTL appears inside status bubble
        edits = [p["text"] for m, p in tr.calls if m == "editMessageText"]
        assert edits
        assert "<b>🔐" in edits[-1]
        assert "github.com" in edits[-1]

        # Repeating same waiting_approval + multiple timer ticks -> ZERO extra ringing messages
        tr.clear()
        dispatch_cli(gw, args)
        for step in range(5):
            clk.advance(10.0)
            d.thinking.tick(now=clk())
            d.daemon_nop = step  # type: ignore[attr-defined]
        assert not any(m == "sendMessage" for m, _ in tr.calls)


def test_configured_https_muse_app_url_adds_open_app_button(tmp_path: Path) -> None:
    cfg, _s, tr, clk, d, _gw = _make_env(
        tmp_path / "valid",
        lang="en",
        muse_app_url="https://muse.example.com/open",
    )
    d.thinking.start(cfg.owner_id, 20, d.commands.send_local, lang="en", now=clk())
    tr.clear()
    d.thinking.update_phase(
        cfg.owner_id,
        20,
        waiting_approval=True,
        approval_site="linear.app",
        approval_reason="Create issue",
        now=clk(),
    )
    notif = next(p for m, p in tr.calls if m == "sendMessage")
    btn = notif["reply_markup"]["inline_keyboard"][0][0]
    assert btn["url"] == "https://muse.example.com/open"
    assert "Open Muse app" in btn["text"]

    # Non-HTTPS URL is safely ignored (no button attached)
    cfg2, _s2, tr2, clk2, d2, _gw2 = _make_env(
        tmp_path / "invalid",
        lang="en",
        muse_app_url="http://insecure.example.com",
    )
    d2.thinking.start(cfg2.owner_id, 21, d2.commands.send_local, lang="en", now=clk2())
    tr2.clear()
    d2.thinking.update_phase(
        cfg2.owner_id,
        21,
        waiting_approval=True,
        approval_site="linear.app",
        now=clk2(),
    )
    notif2 = next(p for m, p in tr2.calls if m == "sendMessage")
    assert "reply_markup" not in notif2


def test_approvals_json_record_fires_once_and_never_without_pending_approval(
    tmp_path: Path,
) -> None:
    cfg, _s, tr, clk, d, _gw = _make_env(tmp_path, lang="en", verbosity="normal")
    owner = cfg.owner_id
    d.thinking.start(owner, 30, d.commands.send_local, lang="en", now=clk())

    # Many ticks & health ticks with NO approval -> ZERO notifications, ZERO approval wording
    tr.clear()
    for _ in range(6):
        clk.advance(15.0)
        d.thinking.tick(now=clk())
        d.health_tick(now=clk())
    assert not any(m == "sendMessage" for m, _ in tr.calls)
    for m, p in tr.calls:
        if m == "editMessageText":
            assert "allow" not in p["text"].lower()
            assert "🔐" not in p["text"]

    # Genuine unexpired record in approvals.json (no card_message_id) -> fires EXACTLY ONCE
    d.approvals.create(
        chat_id=owner,
        reply_to=30,
        title="calendar.google.com",
        details="Check tomorrow's schedule",
        plan="read calendar",
        category="calendar",
        risk="low",
        ttl=180,
        now=clk(),
    )
    tr.clear()
    d.thinking.refresh_task_status(owner, 30, now=clk())
    for _ in range(4):
        clk.advance(10.0)
        d.thinking.tick(now=clk())
    notifs = [p for m, p in tr.calls if m == "sendMessage"]
    assert len(notifs) == 1
    assert notifs[0]["disable_notification"] is False
    assert "calendar.google.com" in notifs[0]["text"]
    assert "Check tomorrow&#x27;s schedule" in notifs[0]["text"]


def test_approval_bubble_line_updates_to_approved_and_continues_sequence(tmp_path: Path) -> None:
    # 1. Worker-reported approval cleared automatically on next phase (fa & en)
    for lang, expected_approved in (("en", "Approved: stripe.com"), ("fa", "تأیید شد:")):
        cfg, _s, tr, clk, d, _gw = _make_env(tmp_path / lang, lang=lang, verbosity="normal")
        owner = cfg.owner_id
        d.thinking.start(owner, 40, d.commands.send_local, lang=lang, now=clk())
        d.thinking.update_phase(
            owner,
            40,
            waiting_approval=True,
            approval_site="stripe.com",
            approval_reason="Read invoices",
            now=clk(),
        )
        tr.clear()
        clk.advance(20.0)
        d.thinking.update_phase(owner, 40, "Fetching invoice list", now=clk())
        assert not any(m == "sendMessage" for m, _ in tr.calls)
        latest = [p["text"] for m, p in tr.calls if m == "editMessageText"][-1]
        assert expected_approved in latest
        assert "stripe.com" in latest
        assert "⏳ Fetching invoice list" in latest
        assert "<b>🔐" not in latest

    # 2. Telegram callback resolution (appr:once & appr:deny) updates bubble immediately
    cfg, _s, tr, clk, d, _gw = _make_env(tmp_path / "cb", lang="en", verbosity="normal")
    owner = cfg.owner_id
    d.thinking.start(owner, 41, d.commands.send_local, lang="en", now=clk())
    rec = d.approvals.create(
        chat_id=owner,
        reply_to=41,
        title="Delete temp cache",
        details="clear cache",
        plan="rm cache",
        category="files",
        risk="medium",
        ttl=180,
        now=clk(),
    )
    d.approvals.set_card_message_id(rec["id"], 5555)
    d.thinking.refresh_task_status(owner, 41, now=clk())
    tr.clear()
    cb_update: dict[str, Any] = {
        "update_id": 100,
        "callback_query": {
            "id": "cb_deny",
            "from": {"id": owner},
            "data": f"appr:deny:{rec['id']}",
            "message": {"message_id": 5555, "chat": {"id": owner, "type": "private"}},
        },
    }
    d.router.dispatch(cb_update)
    edits = [p["text"] for m, p in tr.calls if m == "editMessageText"]
    assert edits
    assert "❌ Denied: Delete temp cache" in edits[-1]
    assert "<b>🔐" not in edits[-1]


def test_approval_expiry_adds_one_closing_line_with_zero_extra_ringing_message(
    tmp_path: Path,
) -> None:
    for lang, expected_exp in (
        ("en", "expired unanswered"),
        ("fa", "بدون پاسخ منقضی شد"),
    ):
        cfg, _s, tr, clk, d, _gw = _make_env(tmp_path / lang, lang=lang, verbosity="normal")
        owner = cfg.owner_id
        d.thinking.start(owner, 50, d.commands.send_local, lang=lang, now=clk())
        d.thinking.update_phase(
            owner,
            50,
            waiting_approval=True,
            approval_site="notion.so",
            approval_reason="Read notes",
            approval_ttl=60,
            now=clk(),
        )
        # Advance past TTL -> health_tick expires silently with ONE closing line
        tr.clear()
        clk.advance(65.0)
        d.health_tick(now=clk())
        assert not any(m == "sendMessage" for m, _ in tr.calls)
        edits = [p["text"] for m, p in tr.calls if m == "editMessageText"]
        assert len(edits) == 1
        assert "⌛" in edits[0]
        assert "notion.so" in edits[0]
        assert expected_exp in edits[0]
        assert "allow" not in edits[0].lower()
        assert "🔐" not in edits[0]

        # Subsequent ticks do NOT duplicate the closing line or send messages
        tr.clear()
        clk.advance(10.0)
        d.health_tick(now=clk())
        d.thinking.tick(now=clk())
        assert not any(m == "sendMessage" for m, _ in tr.calls)
        for m, p in tr.calls:
            if m == "editMessageText":
                assert p["text"].count(expected_exp) == 1


def test_quiet_and_log_tiers_still_ring_once_for_blocking_approval_with_no_bubble(
    tmp_path: Path,
) -> None:
    for verb in ("quiet", "log"):
        cfg, _s, tr, clk, d, _gw = _make_env(tmp_path / verb, lang="en", verbosity=verb)
        owner = cfg.owner_id
        assert d.thinking.start(owner, 60, d.commands.send_local, lang="en", now=clk()) is None
        d.thinking.update_phase(
            owner,
            60,
            waiting_approval=True,
            approval_site="slack.com",
            approval_reason="Post update",
            now=clk(),
        )
        assert [m for m, _ in tr.calls] == ["sendMessage"]
        assert tr.calls[0][1]["disable_notification"] is False
        assert "slack.com" in tr.calls[0][1]["text"]
        assert not any(m == "editMessageText" for m, _ in tr.calls)

        # Repeated ticks emit zero duplicate notifications and zero bubbles
        tr.clear()
        clk.advance(15.0)
        d.thinking.tick(now=clk())
        assert tr.calls == []
