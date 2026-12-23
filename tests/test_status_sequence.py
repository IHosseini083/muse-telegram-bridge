"""Regression tests for accumulating status bubble sequence and verbosity-tier finalization."""

from __future__ import annotations

from pathlib import Path

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.thinking import sanitize_status_detail
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway, build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import LRI, PDI
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FakeTransport,
)


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _make_env(
    tmp_path: Path,
    *,
    lang: str = "fa",
    verbosity: str = "normal",
) -> tuple[BridgeConfig, StateStore, FakeTransport, _Clock, ListenerDaemon, TelegramGateway]:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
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


def test_specific_phase_survives_many_timer_ticks_and_only_updates_elapsed(
    tmp_path: Path,
) -> None:
    """Specific interim phase survives 10+ timer ticks; only elapsed MM:SS updates."""
    cfg, _store, transport, clock, daemon, _gw = _make_env(tmp_path, lang="fa", verbosity="normal")
    owner = cfg.owner_id
    phase_msg = "🔎 موتور تبدیل صدا روی VM نصب نیست؛ دارم مدل محلی راه می‌اندازم…"

    bid = daemon.thinking.start(owner, 10, daemon.commands.send_local, lang="fa", now=clock())
    assert bid is not None

    daemon.thinking.update_phase(owner, 10, phase_msg, now=clock())
    assert any("موتور تبدیل صدا" in p["text"] for m, p in transport.calls if m == "editMessageText")

    # Simulate 10+ timer ticks reaching 01:24 (84s)
    elapsed_targets = [5, 10, 15, 22, 30, 38, 45, 55, 65, 75, 84]
    base_t = clock.now
    for sec in elapsed_targets:
        clock.now = base_t + sec
        daemon.thinking.tick(now=clock())

    edits = [p["text"] for m, p in transport.calls if m == "editMessageText"]
    assert len(edits) >= 5
    final_bubble = edits[-1]
    assert "✅ پیام رسید و در صف قرار گرفت" in final_bubble
    assert "✅ Muse بیدار شد" in final_bubble
    assert "موتور تبدیل صدا روی VM نصب نیست؛ دارم مدل محلی راه می‌اندازم…" in final_bubble
    assert f"{LRI}01:24{PDI}" in final_bubble
    assert "Muse در حال انجام کار است" not in final_bubble
    assert "در حال فکر کردن" not in final_bubble
    assert "در حال بررسی" not in final_bubble


def test_phases_accumulate_in_order_and_deduplicate_same_phase(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, _gw = _make_env(tmp_path, lang="en", verbosity="normal")
    owner = cfg.owner_id
    store.append_inbox_locked([{"chat_id": owner, "message_id": 20, "text": "build"}])

    daemon.thinking.start(owner, 20, daemon.commands.send_local, lang="en", now=clock())
    clock.advance(2.0)
    daemon.thinking.update_phase(owner, 20, "Reading project files", progress=20, now=clock())
    clock.advance(2.0)
    # Same phase updates progress in place without duplicating line
    daemon.thinking.update_phase(owner, 20, "Reading project files", progress=60, now=clock())
    clock.advance(2.0)
    daemon.thinking.update_phase(owner, 20, "Running test suite", now=clock())
    clock.advance(2.0)
    daemon.thinking.update_phase(owner, 20, "Preparing summary", now=clock())

    text = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    lines = text.splitlines()
    assert lines[0] == "✅ Message received and queued"
    assert lines[1] == "✅ Muse woke up"
    assert lines[2] == "✅ Reading project files"
    assert lines[3] == "✅ Running test suite"
    assert lines[4].startswith("⏳ Preparing summary (")
    assert text.count("Reading project files") == 1


def test_elapsed_thinking_phases_apply_only_before_specific_phase(tmp_path: Path) -> None:
    cfg, store, transport, clock, daemon, _gw = _make_env(tmp_path, lang="en", verbosity="normal")
    owner = cfg.owner_id
    # Note: NOT in inbox -> drained/working without any specific phase yet
    daemon.thinking.start(owner, 30, daemon.commands.send_local, lang="en", now=clock())

    clock.advance(8.0)
    daemon.thinking.tick(now=clock())
    after_8 = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    assert "✅ Message received and queued" in after_8
    assert "✅ Muse woke up" in after_8
    assert "Working" in after_8
    assert "Checking" not in after_8

    clock.advance(15.0)  # 23s elapsed -> still honestly Working (never invented "Writing")
    daemon.thinking.tick(now=clock())
    after_23 = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    assert "Working" in after_23
    assert "Writing" not in after_23
    assert "Checking" not in after_23

    # Now worker reports a specific phase -> generic line is replaced and never returns
    clock.advance(2.0)
    daemon.thinking.update_phase(owner, 30, "Generating chart", now=clock())
    clock.advance(45.0)  # 70s elapsed
    daemon.thinking.tick(now=clock())
    final_bubble = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    assert "⏳ Generating chart (" in final_bubble
    assert "Writing" not in final_bubble
    assert "Still working" not in final_bubble
    _ = store


def test_visible_phases_capped_at_six_with_collapsed_earlier_steps_bilingual(
    tmp_path: Path,
) -> None:
    for lang, expected_collapse in (("fa", "مرحله‌ی قبلی"), ("en", "earlier steps")):
        sub = tmp_path / lang
        cfg, _store, transport, clock, daemon, _gw = _make_env(sub, lang=lang, verbosity="normal")
        owner = cfg.owner_id
        daemon.thinking.start(owner, 40, daemon.commands.send_local, lang=lang, now=clock())
        for idx in range(1, 9):
            clock.advance(1.0)
            daemon.thinking.update_phase(owner, 40, f"Step {idx}", now=clock())

        text = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
        assert expected_collapse in text
        # queued + woke + Step 1..8 = 10 total -> 4 collapsed + 6 visible (5 ✅ + 1 ⏳)
        assert "+4" in text
        lines = text.splitlines()
        assert len(lines) == 7
        assert sum(1 for ln in lines if ln.startswith("✅ ")) == 5
        assert sum(1 for ln in lines if ln.startswith("⏳ ")) == 1


def test_approval_line_priority_appears_and_clears_without_losing_phases(
    tmp_path: Path,
) -> None:
    cfg, _store, transport, clock, daemon, _gw = _make_env(tmp_path, lang="en", verbosity="normal")
    owner = cfg.owner_id
    daemon.thinking.start(owner, 50, daemon.commands.send_local, lang="en", now=clock())
    daemon.thinking.update_phase(owner, 50, "Preparing deployment", now=clock())

    appr = daemon.approvals.create(
        chat_id=owner,
        reply_to=50,
        title="Restart prod",
        details="restart",
        plan="restart",
        category="deploy",
        risk="medium",
        ttl=180,
        now=clock(),
    )
    transport.clear()
    daemon.thinking.refresh_task_status(owner, 50, now=clock() + 5)
    ringing = [p for m, p in transport.calls if m == "sendMessage"]
    assert len(ringing) == 1
    assert ringing[0]["disable_notification"] is False
    assert "Restart prod" in ringing[0]["text"]
    with_appr = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    assert "Preparing deployment" in with_appr
    assert "Restart prod" in with_appr
    assert "<b>🔐" in with_appr

    # Resolve approval -> approval line clears, Approved line added, zero extra ringing messages
    daemon.approvals.consume(appr["id"], "once", now=clock() + 10)
    transport.clear()
    daemon.thinking.refresh_task_status(owner, 50, now=clock() + 10)
    assert not any(m == "sendMessage" for m, _ in transport.calls)
    cleared = [p["text"] for m, p in transport.calls if m == "editMessageText"][-1]
    assert "Preparing deployment" in cleared
    assert "✅ Approved: Restart prod" in cleared
    assert "🔐" not in cleared


def test_verbosity_tiers_finalize_as_specified(tmp_path: Path) -> None:
    # 1. quiet: no status bubble, only final reply
    cfg, _s, tr, clk, d, gw = _make_env(tmp_path / "quiet", lang="en", verbosity="quiet")
    assert d.thinking.start(cfg.owner_id, 1, d.commands.send_local, lang="en", now=clk()) is None
    d.thinking.update_phase(cfg.owner_id, 1, "Working on it", tool="shell", now=clk())
    clk.advance(10.0)
    d.thinking.tick(now=clk())
    assert tr.calls == []
    gw.send_text(cfg.owner_id, "Final quiet answer", reply_to=1)
    assert [m for m, _ in tr.calls] == ["setMessageReaction", "sendMessage"]
    assert tr.calls[0][1]["reaction"][0]["emoji"] == "✅"

    # 2. normal: bubble has no tool suffix, deleted at turn end, final reply sent after
    cfg, _s, tr, clk, d, gw = _make_env(tmp_path / "normal", lang="en", verbosity="normal")
    bid = d.thinking.start(cfg.owner_id, 2, d.commands.send_local, lang="en", now=clk())
    assert bid is not None
    clk.advance(2.0)
    d.thinking.update_phase(cfg.owner_id, 2, "Checking config", tool="read_file", now=clk())
    assert "read_file" not in [p["text"] for m, p in tr.calls if m == "editMessageText"][-1]
    tr.clear()
    clk.advance(10.0)
    gw.send_text(cfg.owner_id, "Final normal answer", reply_to=2)
    methods = [m for m, _ in tr.calls]
    assert methods == ["deleteMessage", "sendMessage"]
    assert tr.calls[0][1]["message_id"] == bid

    # 3. verbose: tool name shown, bubble kept with all checked + total elapsed, reply after
    cfg, _s, tr, clk, d, gw = _make_env(tmp_path / "verbose", lang="en", verbosity="verbose")
    bid = d.thinking.start(cfg.owner_id, 3, d.commands.send_local, lang="en", now=clk())
    assert bid is not None
    clk.advance(2.0)
    d.thinking.update_phase(cfg.owner_id, 3, "Inspecting logs", tool="read_file", now=clk())
    assert (
        "<code>read_file</code>" in [p["text"] for m, p in tr.calls if m == "editMessageText"][-1]
    )
    tr.clear()
    clk.advance(63.0)
    gw.send_text(cfg.owner_id, "Final verbose answer", reply_to=3)
    methods = [m for m, _ in tr.calls]
    assert methods == ["editMessageText", "sendMessage"]
    final_trail = tr.calls[0][1]["text"]
    assert tr.calls[0][1]["reply_markup"] == {"inline_keyboard": []}
    assert "⏳" not in final_trail
    assert "✅ Inspecting logs" in final_trail
    assert "01:05" in final_trail

    # 4. log: zero chat bubbles; sequence & completion logged to tool_progress.jsonl
    cfg, store, tr, clk, d, gw = _make_env(tmp_path / "log", lang="en", verbosity="log")
    assert d.thinking.start(cfg.owner_id, 4, d.commands.send_local, lang="en", now=clk()) is None
    d.thinking.update_phase(cfg.owner_id, 4, "Analyzing --secret abc", tool="grep", now=clk())
    clk.advance(5.0)
    d.thinking.tick(now=clk())
    assert tr.calls == []
    gw.send_text(cfg.owner_id, "Final log answer", reply_to=4)
    assert [m for m, _ in tr.calls] == ["sendMessage"]
    rows = store.read_jsonl(store.paths.tool_progress)
    assert len(rows) == 3  # queued + phase + final outcome
    assert rows[-1]["outcome"] == "completed"
    assert all("--secret" not in str(r.get("phase") or "") for r in rows)


def test_delete_failure_fallback_edits_bubble_to_short_completed_line(tmp_path: Path) -> None:
    for lang, expected_word in (("en", "Done"), ("fa", "انجام شد")):
        cfg, _s, tr, clk, d, gw = _make_env(tmp_path / lang, lang=lang, verbosity="normal")
        bid = d.thinking.start(cfg.owner_id, 7, d.commands.send_local, lang=lang, now=clk())
        assert bid is not None
        d.thinking.update_phase(cfg.owner_id, 7, "Working", now=clk())
        tr.clear()
        tr.queue_response(
            "deleteMessage",
            {"ok": False, "error_code": 400, "description": "message can't be deleted"},
        )
        clk.advance(75.0)
        gw.send_text(cfg.owner_id, "Final answer", reply_to=7)
        assert [m for m, _ in tr.calls] == ["deleteMessage", "editMessageText", "sendMessage"]
        fallback_edit = tr.calls[1][1]
        assert fallback_edit["message_id"] == bid
        assert expected_word in fallback_edit["text"]
        assert "01:15" in fallback_edit["text"]
        assert fallback_edit["reply_markup"] == {"inline_keyboard": []}


def test_failure_and_cancellation_preserve_sequence_except_quiet(tmp_path: Path) -> None:
    # normal & verbose preserve sequence on failure and cancel
    for verb in ("normal", "verbose"):
        cfg, _s, tr, clk, d, gw = _make_env(tmp_path / f"fail_{verb}", lang="en", verbosity=verb)
        bid = d.thinking.start(cfg.owner_id, 8, d.commands.send_local, lang="en", now=clk())
        assert bid is not None
        clk.advance(3.0)
        d.thinking.update_phase(cfg.owner_id, 8, "Downloading model", now=clk())
        tr.clear()
        # Test via CLI --failed --fail-reason
        parser = build_arg_parser(cfg.owner_id)
        cli_args = parser.parse_args(
            [
                "send",
                "--chat",
                str(cfg.owner_id),
                "--reply-to",
                "8",
                "--failed",
                "--fail-reason",
                "disk full",
                "--text",
                "Could not finish download.",
            ]
        )
        dispatch_cli(gw, cli_args)
        assert not any(m == "deleteMessage" for m, _ in tr.calls)
        edits = [p for m, p in tr.calls if m == "editMessageText"]
        assert len(edits) == 1
        assert "❌ Downloading model" in edits[0]["text"]
        assert "disk full" in edits[0]["text"]
        assert edits[0]["reply_markup"] == {"inline_keyboard": []}

        # Cancel preserves sequence too
        bid2 = d.thinking.start(cfg.owner_id, 9, d.commands.send_local, lang="en", now=clk())
        assert bid2 is not None
        d.store.record_pending([f"{cfg.owner_id}:9"], now=clk())
        d.thinking.update_phase(cfg.owner_id, 9, "Building index", now=clk())
        tr.clear()
        d.commands.stop_flow(cfg.owner_id, f"{cfg.owner_id}:9")
        assert not any(m == "deleteMessage" for m, _ in tr.calls)
        c_edits = [p for m, p in tr.calls if m == "editMessageText"]
        assert len(c_edits) == 1
        assert "⏹ Building index" in c_edits[0]["text"]
        assert "cancelled" in c_edits[0]["text"].lower()
        assert c_edits[0]["reply_markup"] == {"inline_keyboard": []}

    # quiet: zero bubble created or edited on failure or cancel
    cfg, _s, tr, clk, d, gw = _make_env(tmp_path / "quiet_fc", lang="en", verbosity="quiet")
    assert d.thinking.start(cfg.owner_id, 10, d.commands.send_local, lang="en", now=clk()) is None
    tr.clear()
    gw.send_text(cfg.owner_id, "Failed msg", reply_to=10, failed=True, fail_reason="boom")
    assert [m for m, _ in tr.calls] == ["setMessageReaction", "sendMessage"]
    assert tr.calls[0][1]["reaction"][0]["emoji"] == "❌"

    assert d.thinking.start(cfg.owner_id, 11, d.commands.send_local, lang="en", now=clk()) is None
    d.store.record_pending([f"{cfg.owner_id}:11"], now=clk())
    tr.clear()
    d.commands.stop_flow(cfg.owner_id, f"{cfg.owner_id}:11")
    assert not any(m in ("editMessageText", "deleteMessage") for m, _ in tr.calls)


def test_interim_keep_typing_and_sanitize_preserves_contractions_strips_secrets(
    tmp_path: Path,
) -> None:
    cfg, _s, tr, clk, d, gw = _make_env(tmp_path, lang="en", verbosity="normal")
    d.thinking.start(cfg.owner_id, 12, d.commands.send_local, lang="en", now=clk())
    tr.clear()
    res = gw.send_text(
        cfg.owner_id,
        "Voice engine isn't installed, I'm setting up a local model now",
        reply_to=12,
        keep_typing=True,
    )
    assert res == {"ok": True, "phase_updated": True}
    assert not any(m == "sendMessage" for m, _ in tr.calls)
    edits = [p["text"] for m, p in tr.calls if m == "editMessageText"]
    assert edits
    assert "Voice engine isn&#x27;t installed, I&#x27;m setting up a local model now" in edits[-1]

    # Contractions preserved; flags, quoted shell args, shell tails, and secrets stripped
    assert (
        sanitize_status_detail("Voice engine isn't installed, I'm building it", max_len=120)
        == "Voice engine isn't installed, I'm building it"
    )
    assert sanitize_status_detail("git commit -m 'secret message' --amend") == "git commit"
    assert (
        sanitize_status_detail("Running --token supersecret --password hunter2 | cat /etc/passwd")
        == "Running"
    )
