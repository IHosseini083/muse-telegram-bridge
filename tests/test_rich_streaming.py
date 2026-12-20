"""Tests for Bot API 10.5 Rich Draft Streaming (sendRichMessageDraft, shared limiter, fallbacks)."""

from __future__ import annotations

from pathlib import Path

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.streaming import DraftStreamer
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.presentation.rich_render import (
    build_rich_typewriter_frames,
    validate_rich_html,
)
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_env(
    tmp_path: Path,
) -> tuple[BridgeConfig, StateStore, FakeTransport, _FakeClock, ListenerDaemon, TelegramGateway]:
    clock = _FakeClock()
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        state_dir=tmp_path / "state",
        sync_bg=True,
        cli_mode=False,
    )
    store = StateStore(cfg)
    store.update_settings({"stream": True})
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    daemon.thinking = ThinkingManager(cfg, store, transport, clock_fn=clock)
    daemon.router.thinking = daemon.thinking
    daemon.commands.thinking = daemon.thinking
    gateway = TelegramGateway(
        cfg,
        store,
        transport,
        thinking=daemon.thinking,
        approvals=daemon.approvals,
        reminders=daemon.reminders,
        language=daemon.language,
        sleep_fn=clock.sleep,
        clock_fn=clock,
    )
    return cfg, store, transport, clock, daemon, gateway


_SAMPLE_RICH = (
    "<h2>گزارش تحلیل سیستم</h2>\n\n"
    "<p>این بخش اول گزارش است که توضیح کاملی درباره معماری و تست‌های سیستم ارائه می‌دهد.</p>\n\n"
    "<table><tr><th>بخش</th><th>وضعیت</th></tr>"
    "<tr><td>استریم</td><td><code>فعال</code></td></tr></table>\n\n"
    "<details><summary>فرمول ریاضی</summary><p>$$E = mc^2$$</p></details>"
)


def test_rich_typewriter_frames_are_structurally_valid_and_rtl() -> None:
    frames = build_rich_typewriter_frames(_SAMPLE_RICH, ui_lang="fa")
    assert 1 <= len(frames) <= 3
    for frame in frames:
        assert frame.get("is_rtl") is True
        assert validate_rich_html(frame["html"]).ok is True
        assert "▍" in frame["html"]


def test_rich_draft_streaming_reuses_rate_limiter_and_draft_id(tmp_path: Path) -> None:
    cfg, _store, transport, clock, daemon, gateway = _make_env(tmp_path)
    owner = cfg.owner_id

    # Start thinking draft (plain) to bind deterministic 32-bit draft_id
    daemon.thinking.start(owner, 40, daemon.commands.send_local, lang="fa", now=clock())
    initial_draft_id = [p for m, p in transport.calls if m == "sendMessageDraft"][-1]["draft_id"]

    # Immediately within < 0.5s, shared rate limiter blocks rich draft (no >2/sec burst)
    clock.advance(0.2)
    streamer = daemon.thinking.streamer
    ok_early, res_early = streamer.send_rich_draft(
        owner, initial_draft_id, {"html": "<h2>Early</h2>"}, now=clock()
    )
    assert ok_early is False
    assert res_early.get("rate_limited") is True

    # After 1s, send_text streams rich drafts with SAME draft_id + final sendRichMessage
    clock.advance(1.0)
    transport.clear()
    clock.sleeps.clear()
    res = gateway.send_text(owner, _SAMPLE_RICH, reply_to=40)
    assert res["ok"] is True

    rich_drafts = [p for m, p in transport.calls if m == "sendRichMessageDraft"]
    rich_sends = [p for m, p in transport.calls if m == "sendRichMessage"]
    assert len(rich_drafts) >= 2
    assert len(rich_sends) == 1
    assert all(p["draft_id"] == initial_draft_id for p in rich_drafts)
    assert all(p["can_stop"] is True for p in rich_drafts)
    assert sum(clock.sleeps) <= cfg.timing.typewriter_max_total_s


def test_rich_draft_429_and_rejection_fall_back_cleanly(tmp_path: Path) -> None:
    cfg, _store, transport, clock, daemon, gateway = _make_env(tmp_path)
    owner = cfg.owner_id

    # 1. 429 on sendRichMessageDraft cools down shared limiter & still delivers sendRichMessage
    transport.queue_response(
        "sendRichMessageDraft",
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 6}},
    )
    res = gateway.send_text(owner, _SAMPLE_RICH, reply_to=50)
    assert res["ok"] is True
    assert len([m for m, _ in transport.calls if m == "sendRichMessageDraft"]) == 1
    assert len([m for m, _ in transport.calls if m == "sendRichMessage"]) == 1
    assert daemon.thinking.streamer.rate_limiter.try_acquire(owner, now=clock() + 2.0) is False

    # 2. Both sendRichMessageDraft AND sendRichMessage rejected -> plain HTML sendMessage delivered
    clock.advance(10.0)
    transport.clear()
    transport.queue_response(
        "sendRichMessageDraft",
        {"ok": False, "error_code": 400, "description": "Bad Request: unsupported"},
    )
    transport.queue_response(
        "sendRichMessage",
        {"ok": False, "error_code": 400, "description": "Bad Request: unsupported"},
    )
    res2 = gateway.send_text(owner, _SAMPLE_RICH, reply_to=51)
    assert res2["ok"] is True
    assert any(m == "sendMessage" for m, _ in transport.calls)


def test_rich_draft_secret_guard_quiet_flags_and_group_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, store, transport, clock, _daemon, gateway = _make_env(tmp_path)
    owner = cfg.owner_id
    synthetic_token = "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"

    # Direct DraftStreamer blocks secrets before rate-limiting or API call
    streamer = DraftStreamer(cfg, store, transport, clock_fn=clock)
    ok, res = streamer.send_rich_draft(
        owner, 123, {"html": f"<h2>Key</h2><p>{synthetic_token}</p>"}, now=clock()
    )
    assert ok is False
    assert res.get("secret_blocked") is True
    assert transport.calls == []

    # Quiet / silent skips rich draft emission
    transport.clear()
    gateway.send_text(owner, _SAMPLE_RICH, reply_to=60, silent=True)
    assert not any(m == "sendRichMessageDraft" for m, _ in transport.calls)

    # Group chat never emits rich drafts
    group_id = -100777
    store.allow_chat(group_id)
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(group_id, _SAMPLE_RICH, reply_to=61)
    assert not any(m == "sendRichMessageDraft" for m, _ in transport.calls)

    # TG_NO_STREAM=1 or TG_NO_RICH=1 disables rich draft streaming
    monkeypatch.setenv("TG_NO_STREAM", "1")
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, _SAMPLE_RICH, reply_to=62)
    assert not any(m == "sendRichMessageDraft" for m, _ in transport.calls)
    monkeypatch.delenv("TG_NO_STREAM")

    monkeypatch.setenv("TG_NO_RICH", "1")
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, _SAMPLE_RICH, reply_to=63)
    assert not any(m == "sendRichMessageDraft" for m, _ in transport.calls)
    assert not any(m == "sendRichMessage" for m, _ in transport.calls)
