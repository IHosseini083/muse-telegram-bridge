"""Tests for Telegram sendMessageDraft thinking, typewriter streaming, rate limits, and fallback."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.streaming import (
    MAX_DRAFT_ID,
    DraftRateLimiter,
    DraftStreamer,
    derive_draft_id,
)
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.presentation.html_render import build_typewriter_frames, visible_len
from telegram_bridge.presentation.keyboards import build_settings_buttons
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    BridgeEnv,
    FakeTransport,
)


class _FakeClock:
    """Deterministic monotonic clock + sleep helper for fast, exact timing tests."""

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


def _make_clocked_env(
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
    daemon.gateway = gateway
    return cfg, store, transport, clock, daemon, gateway


def test_typewriter_frames_tag_balance_entities_emoji_rtl() -> None:
    sample = (
        "<b>سلام <i>جهان</i> 🎉</b>\n"
        "این یک پاسخ طولانی با &amp; و &lt;کد&gt; است:\n"
        '<pre><code class="language-python">def greet(name):\n'
        '    return f"hi {name} 🚀"</code></pre>\n'
        "<blockquote expandable>جزئیات بیشتر درباره معماری و تست‌های کامل "
        "سیستم استریمینگ.</blockquote>"
    )
    frames = build_typewriter_frames(sample, fractions=(0.30, 0.65, 0.90))
    assert len(frames) == 3
    prev_len = 0
    for frame in frames:
        assert frame.endswith("▍")
        # Balanced tags in every single frame (use tag-boundary regex so <b> != <blockquote>)
        for tag in ("b", "i", "pre", "code", "blockquote"):
            opens = len(re.findall(rf"<{tag}(?:\s|>)", frame))
            closes = len(re.findall(rf"</{tag}>", frame))
            assert opens == closes, f"Unbalanced <{tag}> in frame: {frame}"
        # Never splits HTML entities in half
        cleaned = frame.replace("&amp;", "").replace("&lt;", "").replace("&gt;", "")
        assert "&" not in cleaned
        cur_len = visible_len(frame)
        assert cur_len > prev_len
        prev_len = cur_len


def test_draft_id_positive_32bit_and_task_isolation() -> None:
    d1 = derive_draft_id(FAKE_OWNER_ID, 10)
    d1_again = derive_draft_id(FAKE_OWNER_ID, 10)
    d2 = derive_draft_id(FAKE_OWNER_ID, 11)
    d3 = derive_draft_id(FAKE_OWNER_ID + 1, 10)

    assert d1 == d1_again
    for val in (d1, d2, d3):
        assert 1 <= val <= MAX_DRAFT_ID
    assert d1 != d2
    assert d1 != d3


def test_rate_limiter_enforces_2_per_sec_and_typewriter_cadence(tmp_path: Path) -> None:
    cfg, store, transport, clock, _daemon, gateway = _make_clocked_env(tmp_path)
    limiter = DraftRateLimiter(store, min_interval_s=0.5, clock_fn=clock)

    # First call allowed; calls within <0.5s are coalesced/skipped (no burst > 2/sec)
    assert limiter.try_acquire(cfg.owner_id, now=clock()) is True
    clock.advance(0.20)
    assert limiter.try_acquire(cfg.owner_id, now=clock()) is False
    clock.advance(0.29)
    assert limiter.try_acquire(cfg.owner_id, now=clock()) is False
    clock.advance(0.02)
    assert limiter.try_acquire(cfg.owner_id, now=clock()) is True

    # Typewriter reveal (~0.55s spacing) delivers all 3 frames under 1.7s budget + final sendMessage
    clock.advance(1.0)
    transport.clear()
    clock.sleeps.clear()
    body = "<b>Answer:</b> " + ("This is a clean streaming test sentence. " * 4)
    res = gateway.send_text(cfg.owner_id, body, reply_to=50)
    assert res["ok"] is True

    draft_calls = [p for m, p in transport.calls if m == "sendMessageDraft"]
    send_calls = [p for m, p in transport.calls if m == "sendMessage"]
    assert len(draft_calls) == 3
    assert len(send_calls) == 1
    assert all(p["can_stop"] is True for p in draft_calls)
    assert len({p["draft_id"] for p in draft_calls}) == 1
    assert sum(clock.sleeps) <= cfg.timing.typewriter_max_total_s
    assert all(s >= cfg.timing.draft_min_interval_s for s in clock.sleeps)


def test_429_retry_after_falls_back_to_bubble_and_cools_down(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    # Start thinking draft cleanly
    daemon.thinking.start(owner, 70, daemon.commands.send_local, lang="en", now=clock())
    assert transport.calls[-1][0] == "sendMessageDraft"

    # Next keepalive tick hits 429 retry_after -> stops drafting for task and falls back to bubble
    transport.clear()
    transport.queue_response(
        "sendMessageDraft",
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 8},
        },
    )
    clock.advance(11.0)
    daemon.thinking.tick(now=clock(), fallback_send_fn=daemon.commands.send_local)

    # Fallback bubble was sent with Stop button
    send_calls = [p for m, p in transport.calls if m == "sendMessage"]
    assert len(send_calls) == 1
    assert "⏹" in str(send_calls[0].get("reply_markup", ""))
    rec = store.read_dict(store.paths.thinking)[f"{owner}:70"]
    assert rec["mode"] == "bubble"
    assert isinstance(rec["bubble_id"], int)

    # Rate limiter honors retry_after cooldown (blocks drafts for 8s)
    assert daemon.thinking.streamer.rate_limiter.try_acquire(owner, now=clock() + 3.0) is False
    assert daemon.thinking.streamer.rate_limiter.try_acquire(owner, now=clock() + 9.0) is True

    # Typewriter 429 aborts reveal immediately and still delivers final sendMessage
    clock.advance(20.0)
    transport.clear()
    transport.queue_response(
        "sendMessageDraft",
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 5}},
    )
    res = gateway.send_text(owner, "A" * 120, reply_to=71)
    assert res["ok"] is True
    assert len([m for m, _ in transport.calls if m == "sendMessageDraft"]) == 1
    assert len([m for m, _ in transport.calls if m == "sendMessage"]) == 1


def test_draft_rejection_falls_back_silently_to_bubble(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    transport.queue_response(
        "sendMessageDraft",
        {"ok": False, "error_code": 400, "description": "Bad Request: method not supported"},
    )
    bubble_id = daemon.thinking.start(owner, 80, daemon.commands.send_local, lang="fa", now=clock())
    assert bubble_id is not None
    rec = store.read_dict(store.paths.thinking)[f"{owner}:80"]
    assert rec["mode"] == "bubble"

    # Normal tier deletes the fallback bubble and delivers the final reply (no draft calls)
    transport.clear()
    res = gateway.send_text(owner, "پاسخ نهایی برای کاربر بعد از بازگشت به حباب.", reply_to=80)
    assert res["ok"] is True
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)
    assert any(m == "deleteMessage" and p["message_id"] == bubble_id for m, p in transport.calls)
    assert any(m == "sendMessage" for m, _ in transport.calls)


def test_stopped_message_generation_matches_draft_id_and_tiebreaker(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    # Start two concurrent streaming tasks with distinct draft_ids
    daemon.router.queue_items(
        [{"type": None, "chat_id": owner, "message_id": 100, "text": "task one"}]
    )
    clock.advance(1.0)
    daemon.router.queue_items(
        [{"type": None, "chat_id": owner, "message_id": 101, "text": "task two"}]
    )

    th = store.read_dict(store.paths.thinking)
    draft_100 = th[f"{owner}:100"]["draft_id"]
    draft_101 = th[f"{owner}:101"]["draft_id"]
    assert draft_100 != draft_101

    # 1. Exact draft_id match cancels ONLY task 100 (task 101 remains active)
    transport.clear()
    daemon.router.dispatch(
        {
            "update_id": 500,
            "stopped_message_generation": {
                "chat": {"id": owner, "type": "private"},
                "draft_id": draft_100,
            },
        }
    )
    assert store.is_cancelled(owner, 100) is True
    assert store.is_cancelled(owner, 101) is False

    # Cancelled task emits zero further drafts and refuses final sendMessage
    transport.clear()
    clock.advance(12.0)
    daemon.thinking.update_phase(owner, 100, "should not stream", now=clock())
    blocked = gateway.send_text(owner, "A" * 120, reply_to=100)
    assert blocked == {"ok": False, "cancelled": True}
    assert not any(
        m == "sendMessageDraft" and p.get("draft_id") == draft_100 for m, p in transport.calls
    )
    assert not any(m == "sendMessage" for m, _ in transport.calls)

    # 2. Tie-breaker (no draft_id in payload) cancels the most recently active streaming task (101)
    transport.clear()
    daemon.router.dispatch(
        {
            "update_id": 501,
            "stopped_message_generation": {
                "chat": {"id": owner, "type": "private"},
            },
        }
    )
    assert store.is_cancelled(owner, 101) is True


def test_keepalive_10s_cadence_and_immediate_phase_updates(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, _gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    store.append_inbox_locked([{"chat_id": owner, "message_id": 90, "text": "task"}])
    daemon.thinking.start(owner, 90, daemon.commands.send_local, lang="en", now=clock())
    assert len([m for m, _ in transport.calls if m == "sendMessageDraft"]) == 1

    # +3s: same stage (still queued), <10s keepalive -> zero draft calls
    transport.clear()
    clock.advance(3.0)
    daemon.thinking.tick(now=clock())
    assert transport.calls == []

    # +8s (elapsed 11s): >=10s keepalive -> refreshes draft before 30s expiry
    clock.advance(8.0)
    daemon.thinking.tick(now=clock())
    drafts = [p for m, p in transport.calls if m == "sendMessageDraft"]
    assert len(drafts) == 1
    assert "working" in drafts[0]["text"].lower() or "queued" in drafts[0]["text"].lower()

    # +10.5s (elapsed 21.5s): same phase, >=10s keepalive -> refreshes draft before 30s expiry
    transport.clear()
    clock.advance(10.5)
    daemon.thinking.tick(now=clock())
    assert len([m for m, _ in transport.calls if m == "sendMessageDraft"]) == 1

    # Immediate tg.py phase update pushes draft right away (after >=0.5s)
    transport.clear()
    clock.advance(1.0)
    daemon.thinking.update_phase(owner, 90, "🔎 Searching docs", progress=60, now=clock())
    phase_drafts = [p for m, p in transport.calls if m == "sendMessageDraft"]
    assert len(phase_drafts) == 1
    assert "Searching docs" in phase_drafts[0]["text"]
    assert "60%" in phase_drafts[0]["text"]


def test_typewriter_skips_short_long_multipart_file_rich_and_media(tmp_path: Path) -> None:
    cfg, _store, transport, clock, _daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    # Short (<60 chars) -> no typewriter draft
    transport.clear()
    gateway.send_text(owner, "Short reply.", reply_to=1)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # Long (>3600 chars, still 1 chunk under 3900) -> no typewriter draft
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, "word " * 740, reply_to=2, long_mode="split")
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # Multi-part (>3900 chars) -> no typewriter draft
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, "word " * 1500, reply_to=3, long_mode="split")
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # --long file -> no typewriter draft
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, "A" * 200, reply_to=4, long_mode="file")
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # --rich -> no typewriter draft
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, "<details>" + ("detail " * 25) + "</details>", reply_to=5, rich=True)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # Media -> no typewriter draft
    sample = tmp_path / "img.png"
    sample.write_bytes(b"\x89PNG\r\n")
    clock.advance(2.0)
    transport.clear()
    gateway.send_media(owner, "photo", sample, reply_to=6)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)


def test_secret_guard_and_quiet_hours_block_draft_emission(tmp_path: Path) -> None:
    cfg, store, transport, clock, _daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    # Secret inside text MUST block draft emission before frame slicing
    synthetic_token = "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"
    secret_body = (
        f"Here is an accidental token {synthetic_token} "
        "inside a longer message that exceeds sixty characters."
    )
    transport.clear()
    gateway.send_text(owner, secret_body, reply_to=10)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # Quiet hours / silent flag blocks draft emission before frame slicing
    clock.advance(2.0)
    transport.clear()
    gateway.send_text(owner, "Quiet message " * 10, reply_to=11, silent=True)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # Direct DraftStreamer also blocks secrets
    streamer = DraftStreamer(cfg, store, transport, clock_fn=clock)
    ok, res = streamer.send_draft(owner, 42, secret_body, now=clock())
    assert ok is False
    assert res.get("secret_blocked") is True


def test_stream_setting_off_and_env_override_zero_draft_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, store, transport, clock, daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id
    body = "This answer is comfortably over sixty characters to test streaming toggle."

    # 1. settings.stream = False -> zero draft calls, bubble used
    store.update_settings({"stream": False})
    transport.clear()
    bubble_id = daemon.thinking.start(owner, 20, daemon.commands.send_local, lang="en", now=clock())
    assert bubble_id is not None
    gateway.send_text(owner, body, reply_to=20)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # 2. settings.stream = True + TG_NO_STREAM=1 -> hard override = zero draft calls + UI lock label
    store.update_settings({"stream": True})
    monkeypatch.setenv("TG_NO_STREAM", "1")
    clock.advance(2.0)
    transport.clear()
    bubble2 = daemon.thinking.start(owner, 21, daemon.commands.send_local, lang="en", now=clock())
    assert bubble2 is not None
    gateway.send_text(owner, body, reply_to=21)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    fa_rows = build_settings_buttons(store.get_settings(), "fa", section="display")
    en_rows = build_settings_buttons(store.get_settings(), "en", section="display")
    assert any("TG_NO_STREAM=1" in b["text"] for row in fa_rows for b in row)
    assert any("TG_NO_STREAM=1" in b["text"] for row in en_rows for b in row)


def test_group_and_inline_zero_draft_calls(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    group_id = -100555
    bridge_env.store.allow_chat(group_id)

    # Group message -> bubble only, zero draft calls
    bridge_env.transport.clear()
    items = bridge_env.daemon.router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 30,
                "from": {"id": owner},
                "chat": {"id": group_id, "type": "supergroup", "title": "Dev"},
                "text": (
                    f"@{bridge_env.config.bot_username} please explain this long topic in detail"
                ),
            },
        }
    )
    bridge_env.daemon.router.queue_items(items)
    assert not any(m == "sendMessageDraft" for m, _ in bridge_env.transport.calls)

    bridge_env.transport.clear()
    bridge_env.gateway.send_text(group_id, "Group reply " * 15, reply_to=30)
    assert not any(m == "sendMessageDraft" for m, _ in bridge_env.transport.calls)

    # Inline query & zero-token command -> zero draft calls
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {"update_id": 2, "inline_query": {"id": "iq9", "from": {"id": owner}, "query": "hello"}}
    )
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 3,
            "message": {
                "message_id": 31,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "text": "/menu",
            },
        }
    )
    assert not any(m == "sendMessageDraft" for m, _ in bridge_env.transport.calls)


def test_final_send_message_byte_identical_with_or_without_streaming(tmp_path: Path) -> None:
    """Non-interference: final sendMessage payload is byte-identical regardless of streaming."""
    cfg1, store1, tr1, _clk1, _d1, gw1 = _make_clocked_env(tmp_path / "on")
    cfg2, store2, tr2, _clk2, _d2, gw2 = _make_clocked_env(tmp_path / "off")
    store1.update_settings({"stream": True})
    store2.update_settings({"stream": False})

    body = "<b>Final Answer</b>\n" + ("Everything must match byte-for-byte with zero drift. " * 3)
    gw1.send_text(cfg1.owner_id, body, reply_to=12, actions=True)
    gw2.send_text(cfg2.owner_id, body, reply_to=12, actions=True)

    assert len([m for m, _ in tr1.calls if m == "sendMessageDraft"]) == 3
    assert len([m for m, _ in tr2.calls if m == "sendMessageDraft"]) == 0

    final_on: dict[str, Any] = [p for m, p in tr1.calls if m == "sendMessage"][-1]
    final_off: dict[str, Any] = [p for m, p in tr2.calls if m == "sendMessage"][-1]
    assert final_on == final_off


def test_draft_clean_finish_on_timeout_and_media_abandonment(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, gateway = _make_clocked_env(tmp_path)
    owner = cfg.owner_id

    # 1. Media delivery abandons active draft cleanly without sending nonexistent delete-draft calls
    daemon.thinking.start(owner, 200, daemon.commands.send_local, lang="en", now=clock())
    assert f"{owner}:200" in store.read_dict(store.paths.thinking)
    sample = tmp_path / "pic.png"
    sample.write_bytes(b"\x89PNG\r\n")
    transport.clear()
    clock.advance(1.0)
    res = gateway.send_media(owner, "photo", sample, reply_to=200)
    assert res["ok"] is True
    assert store.read_dict(store.paths.thinking)[f"{owner}:200"]["done"] is True
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)
    assert not any("Draft" in m for m, _ in transport.calls)
    # Subsequent tick emits zero drafts for the abandoned task
    transport.clear()
    clock.advance(15.0)
    daemon.thinking.tick(now=clock(), fallback_send_fn=daemon.commands.send_local)
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)

    # 2. 10-minute timeout replaces active draft with a neutral sendMessage and marks done
    clock.advance(2.0)
    daemon.thinking.start(owner, 201, daemon.commands.send_local, lang="en", now=clock())
    transport.clear()
    clock.advance(cfg.timing.thinking_timeout_s + 5.0)
    daemon.thinking.tick(now=clock(), fallback_send_fn=daemon.commands.send_local)
    assert store.read_dict(store.paths.thinking)[f"{owner}:201"]["done"] is True
    send_calls = [p for m, p in transport.calls if m == "sendMessage"]
    assert len(send_calls) == 1
    assert send_calls[0].get("disable_notification") is True
    assert "allow" not in str(send_calls[0].get("text", "")).lower()
    assert "reply_markup" not in send_calls[0]
    assert not any(m == "sendMessageDraft" for m, _ in transport.calls)
