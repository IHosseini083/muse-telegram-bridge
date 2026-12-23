"""Tests for Persian/English reminder parsing, quiet hours, and atomic approvals."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from telegram_bridge.domain.reminders import parse_when
from telegram_bridge.transport.client import is_quiet_time
from tests.conftest import BridgeEnv


def test_parse_when_english_and_persian_variants() -> None:
    base = 1765980000.0  # Fixed reference timestamp

    ts, rest = parse_when("10m Call Ali", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 600
    assert rest == "Call Ali"  # Original casing preserved!

    ts, rest = parse_when("in 5 mins Check deploy", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 300
    assert rest == "Check deploy"

    # Regression: "1h 30 pushups" must NOT consume "30" as minutes!
    ts, rest = parse_when("1h 30 pushups", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 3600
    assert rest == "30 pushups"

    ts, rest = parse_when("1h30m meeting", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 5400
    assert rest == "meeting"

    ts, rest = parse_when("۱۰ دقیقه چای", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 600
    assert rest == "چای"

    ts, rest = parse_when("۲ ساعت و ۱۵ دقیقه تماس", tz="Asia/Tehran", now_ts=base)
    assert ts == base + 2 * 3600 + 15 * 60
    assert rest == "تماس"

    ts, rest = parse_when("فردا ساعت ۹ جلسه", tz="Asia/Tehran", now_ts=base)
    assert ts is not None and rest == "جلسه"
    dt = datetime.fromtimestamp(ts, ZoneInfo("Asia/Tehran"))
    assert dt.hour == 9 and dt.minute == 0

    ts, rest = parse_when("9:30pm Backup", tz="Asia/Tehran", now_ts=base)
    assert ts is not None and rest == "Backup"
    dt = datetime.fromtimestamp(ts, ZoneInfo("Asia/Tehran"))
    assert dt.hour == 21 and dt.minute == 30


def test_parse_when_invalid_times_do_not_crash() -> None:
    for bad in ["25:99 test", "99:00 test", "0m test", "13pm test", "0am test", ""]:
        ts, _rest = parse_when(bad, tz="Asia/Tehran")
        assert ts is None, f"expected None for invalid input: {bad}"

    # Bare single number rejected when allow_bare_hour=False (reply shortcut safety)
    ts_bare, _ = parse_when("5", tz="Asia/Tehran", allow_bare_hour=False)
    assert ts_bare is None
    ts_explicit, _ = parse_when("18:30", tz="Asia/Tehran", allow_bare_hour=False)
    assert ts_explicit is not None


def test_reminder_tick_overrides_quiet_hours_and_preserves_concurrent_adds(
    bridge_env: BridgeEnv,
) -> None:
    svc = bridge_env.daemon.reminders
    now = 1_700_000_000.0
    due = svc.add(now - 400, "تست یادآوری")

    sent_kwargs: list[dict[str, object]] = []

    def fake_send(chat_id: int | str, text: str, **kwargs: object) -> dict[str, object]:
        sent_kwargs.append({"chat_id": chat_id, "text": text, **kwargs})
        # Simulate another reminder being added concurrently while network call is in flight!
        svc.add(now + 3600, "یادآوری تازه")
        return {"ok": True, "result": {"message_id": 777}}

    delivered = svc.tick(now, fake_send)
    assert delivered == 1
    assert sent_kwargs[0]["disable_notification"] is False
    assert "خواب بود" in str(sent_kwargs[0]["text"])

    all_rems = bridge_env.store.read_dict(bridge_env.store.paths.reminders)
    assert len(all_rems) == 2  # Newly added reminder was NOT clobbered!
    assert all_rems[due["id"]].get("delivered") == now


def test_approval_atomic_single_use_and_ttl(bridge_env: BridgeEnv) -> None:
    svc = bridge_env.daemon.approvals
    owner = bridge_env.config.owner_id
    now = 1_700_000_000.0

    # High-risk fs_delete refuses session grant and remains pending.
    hi_rec = svc.create(
        chat_id=owner,
        reply_to=10,
        title="Delete file",
        details="rm foo.txt",
        plan="delete foo.txt",
        category="fs_delete",
        risk="high",
        ttl=60,
        now=now,
    )
    assert svc.consume(hi_rec["id"], "session", now=now + 5) is None
    assert (
        svc.is_granted(
            "fs_delete", target="Delete file", chat_id=owner, task_id=10, risk="high", now=now + 6
        )
        is False
    )

    # One-time approval succeeds once; second consume returns None (no double execution).
    consumed_hi = svc.consume(hi_rec["id"], "once", now=now + 10)
    assert consumed_hi is not None
    assert svc.consume(hi_rec["id"], "once", now=now + 11) is None

    # Medium-risk action grants session bound strictly to its action digest (2h cap).
    med_rec = svc.create(
        chat_id=owner,
        reply_to=12,
        title="Send mail",
        target="alice@example.com",
        details="status update",
        plan="send mail",
        category="email_send",
        risk="medium",
        ttl=60,
        now=now,
    )
    consumed = svc.consume(med_rec["id"], "session", now=now + 10)
    assert consumed is not None
    assert (
        svc.is_granted(
            "email_send", target="alice@example.com", chat_id=owner, task_id=12, now=now + 20
        )
        is True
    )
    assert (
        svc.is_granted(
            "email_send", target="bob@example.com", chat_id=owner, task_id=12, now=now + 20
        )
        is False
    )
    assert (
        svc.is_granted(
            "email_send", target="alice@example.com", chat_id=owner, task_id=12, now=now + 7200
        )
        is True
    )
    assert (
        svc.is_granted(
            "email_send", target="alice@example.com", chat_id=owner, task_id=12, now=now + 7215
        )
        is False
    )
    assert svc.consume(med_rec["id"], "once", now=now + 11) is None

    # Expired approval cannot be consumed
    exp_rec = svc.create(
        chat_id=owner,
        reply_to=11,
        title="Old",
        details="d",
        plan="p",
        category="other",
        risk="low",
        ttl=30,
        now=now,
    )
    assert svc.consume(exp_rec["id"], "once", now=now + 60) is None


def test_session_grant_short_ttl_list_and_revoke(bridge_env: BridgeEnv) -> None:
    svc = bridge_env.daemon.approvals
    owner = bridge_env.config.owner_id
    assert bridge_env.config.timing.session_grant_ttl_s <= 7200  # max 2h, never 24h
    now = 1_700_000_000.0
    rec = svc.create(
        chat_id=owner,
        reply_to=12,
        title="t",
        target="alice@example.com",
        details="d",
        plan="p",
        category="email_send",
        risk="medium",
        ttl=60,
        now=now,
    )
    assert svc.consume(rec["id"], "session", now=now) is not None
    grants = svc.list_grants(now=now + 1)
    digest = rec["action_digest"]
    assert grants[digest]["expires_at"] == now + bridge_env.config.timing.session_grant_ttl_s
    assert svc.list_grants(now=now + 7201) == {}
    assert svc.revoke_grant("email_send") == 1
    assert (
        svc.is_granted(
            "email_send", target="alice@example.com", chat_id=owner, task_id=12, now=now + 1
        )
        is False
    )
    assert svc.revoke_grant() == 0


def test_quiet_hours_overnight_daytime_and_equal_bounds() -> None:
    tz = ZoneInfo("Asia/Tehran")
    # Overnight 23:00..07:30
    s_night = {"quiet": True, "quiet_from": "23:00", "quiet_to": "07:30", "timezone": "Asia/Tehran"}
    assert is_quiet_time(
        s_night, default_tz="Asia/Tehran", now_dt=datetime(2026, 12, 17, 23, 30, tzinfo=tz)
    )
    assert is_quiet_time(
        s_night, default_tz="Asia/Tehran", now_dt=datetime(2026, 12, 17, 6, 0, tzinfo=tz)
    )
    assert not is_quiet_time(
        s_night, default_tz="Asia/Tehran", now_dt=datetime(2026, 12, 17, 12, 0, tzinfo=tz)
    )

    # Equal bounds regression: must NOT mute 24h
    s_eq = {"quiet": True, "quiet_from": "00:00", "quiet_to": "00:00", "timezone": "Asia/Tehran"}
    assert not is_quiet_time(
        s_eq, default_tz="Asia/Tehran", now_dt=datetime(2026, 12, 17, 12, 0, tzinfo=tz)
    )
