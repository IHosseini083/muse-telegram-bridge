"""Tests for Phase 6A-2: recurring reminders, snooze/edit UX, and pinned live dashboard."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.domain.reminders import (
    compute_next_occurrence,
    parse_when_with_recurrence,
)
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import t
from tests.conftest import FAKE_BOT_USERNAME, FAKE_OWNER_ID, BridgeEnv


def _msg_update(
    update_id: int,
    message_id: int,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    **fields: Any,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": FAKE_OWNER_ID},
        "chat": {"id": chat_id, "type": chat_type},
    }
    msg.update(fields)
    return {"update_id": update_id, "message": msg}


def _cmd_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    return _msg_update(
        update_id,
        message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        text=text,
        entities=[{"type": "bot_command", "offset": 0, "length": cmd_len}],
    )


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
    text: str = "card",
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    if reply_markup is not None:
        msg["reply_markup"] = reply_markup
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": msg,
        },
    }


def _buttons_data(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup")
    if not isinstance(markup, dict):
        return []
    rows = markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return []
    return [
        str(btn.get("callback_data") or "")
        for row in rows
        if isinstance(row, list)
        for btn in row
        if isinstance(btn, dict)
    ]


def _set_lang(env: BridgeEnv, mode: str) -> None:
    env.gateway.language.set_mode(mode)


# ---------------------------------------------------------------------------
# Quick Win 4: Recurring reminders, snooze presets, and edit flow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected_rec", "expected_h", "expected_m", "expected_wd", "expected_rest"),
    [
        ("daily 09:30 Standup", "daily", 9, 30, None, "Standup"),
        ("weekdays 8am Check mail", "weekdays", 8, 0, None, "Check mail"),
        ("every Monday 09:00 Weekly sync", "weekly", 9, 0, 0, "Weekly sync"),
        ("weekly Monday 09:00 Team sync", "weekly", 9, 0, 0, "Team sync"),
        ("weekly 18:00 Review", "weekly", 18, 0, 2, "Review"),
        ("هر روز ۹:۳۰ ورزش", "daily", 9, 30, None, "ورزش"),
        ("هر روز کاری ۸:۰۰ ایمیل‌ها", "weekdays", 8, 0, None, "ایمیل‌ها"),
        ("هر یکشنبه ۱۰:۰۰ گزارش", "weekly", 10, 0, 6, "گزارش"),
        ("هر شنبه ۱۰:۰۰ برنامه", "weekly", 10, 0, 5, "برنامه"),
        ("هر هفته دوشنبه ۹:۰۰ جلسه", "weekly", 9, 0, 0, "جلسه"),
    ],
)
def test_parse_when_with_recurrence_en_and_fa(
    raw: str,
    expected_rec: str,
    expected_h: int,
    expected_m: int,
    expected_wd: int | None,
    expected_rest: str,
) -> None:
    # Wednesday 2026-01-07 12:00 UTC
    base_ts = datetime(2026, 1, 7, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    parsed = parse_when_with_recurrence(raw, tz="UTC", now_ts=base_ts)
    assert parsed.ts is not None and parsed.ts > base_ts
    assert parsed.recurrence == expected_rec
    assert parsed.hour == expected_h
    assert parsed.minute == expected_m
    assert parsed.weekday == expected_wd
    assert parsed.rest == expected_rest


def test_parse_when_with_recurrence_missing_clock_fails() -> None:
    base_ts = datetime(2026, 1, 7, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    parsed = parse_when_with_recurrence("daily workout", tz="UTC", now_ts=base_ts)
    assert parsed.ts is None
    assert parsed.recurrence is None


def test_compute_next_occurrence_dst_safe() -> None:
    ny = ZoneInfo("America/New_York")
    # Spring forward: 2026-03-08 02:00 -> 03:00
    before_spring = datetime(2026, 3, 7, 10, 0, tzinfo=ny).timestamp()
    nxt_spring = compute_next_occurrence(
        "daily", tz="America/New_York", after_ts=before_spring, hour=9, minute=30
    )
    dt_spring = datetime.fromtimestamp(nxt_spring, ny)
    assert (dt_spring.month, dt_spring.day, dt_spring.hour, dt_spring.minute) == (3, 8, 9, 30)

    # Fall back: 2026-11-01 02:00 -> 01:00
    before_fall = datetime(2026, 10, 31, 10, 0, tzinfo=ny).timestamp()
    nxt_fall = compute_next_occurrence(
        "daily", tz="America/New_York", after_ts=before_fall, hour=9, minute=30
    )
    dt_fall = datetime.fromtimestamp(nxt_fall, ny)
    assert (dt_fall.month, dt_fall.day, dt_fall.hour, dt_fall.minute) == (11, 1, 9, 30)


def test_recurring_tick_advances_sends_two_row_snooze_and_respects_quiet(
    bridge_env: BridgeEnv,
) -> None:
    _set_lang(bridge_env, "en")
    utc = ZoneInfo("UTC")
    due_ts = datetime(2026, 1, 7, 9, 0, tzinfo=utc).timestamp()
    bridge_env.store.update_settings({"timezone": "UTC"})
    rec = bridge_env.daemon.reminders.add(
        due_ts,
        "Morning standup",
        created_tz="UTC",
        recurrence="daily",
        recur_hour=9,
        recur_minute=0,
    )
    rid = rec["id"]

    bridge_env.transport.clear()
    sent = bridge_env.daemon.reminders.tick(
        due_ts + 5.0,
        lambda cid, txt, **kw: bridge_env.transport.call(
            "sendMessage",
            {
                "chat_id": cid,
                "text": txt,
                "disable_notification": kw.get("silent", False),
                "reply_markup": {
                    "inline_keyboard": [
                        [{"text": b["text"], "callback_data": b["data"]} for b in row]
                        for row in (kw.get("buttons") or [])
                    ]
                },
            },
        ),
    )
    assert sent == 1
    msg_calls = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(msg_calls) == 1
    rows = msg_calls[0]["reply_markup"]["inline_keyboard"]
    assert len(rows) == 2
    assert _buttons_data(msg_calls[0]) == [
        f"rem:done:{rid}",
        f"rem:snz:10:{rid}",
        f"rem:snz:60:{rid}",
        f"rem:snz:tom:{rid}",
    ]

    stored = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid]
    assert stored["done"] is False
    assert "delivered" not in stored
    assert stored["last_delivered"] == due_ts + 5.0
    nxt_dt = datetime.fromtimestamp(float(stored["ts"]), utc)
    assert (nxt_dt.day, nxt_dt.hour, nxt_dt.minute) == (8, 9, 0)

    # Quiet-hours notification respect check when notify_reminders + quiet enabled.
    bridge_env.store.update_settings(
        {
            "notify_reminders": True,
            "reminder_quiet_hours": True,
            "quiet": True,
            "quiet_from": "00:00",
            "quiet_to": "23:59",
        }
    )
    bridge_env.daemon.reminders.add(
        due_ts, "Quiet test", created_tz="UTC", recurrence="daily", recur_hour=9, recur_minute=0
    )
    bridge_env.transport.clear()
    captured_silent: list[bool] = []
    bridge_env.daemon.reminders.tick(
        due_ts + 1.0,
        lambda _cid, _txt, **kw: (
            captured_silent.append(bool(kw.get("disable_notification"))),
            {"ok": True},
        )[1],
    )
    assert captured_silent == [True]


def test_reminder_snooze_presets_and_done_behavior(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    now_ts = datetime(2026, 1, 7, 10, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    rec_r = bridge_env.daemon.reminders.add(
        now_ts - 60.0,
        "Take pills",
        created_tz="UTC",
        recurrence="daily",
        recur_hour=9,
        recur_minute=0,
    )
    one_off = bridge_env.daemon.reminders.add(now_ts - 60.0, "Call bank", created_tz="UTC")
    rid_r, rid_o = rec_r["id"], one_off["id"]

    # Preset snoozes preserve recurrence metadata.
    for preset in ("10", "60", "tom"):
        affected = bridge_env.daemon.reminders.apply_action(
            "snz", rid_r, now=now_ts, snooze_preset=preset
        )
        assert affected is not None
        assert affected["recurrence"] == "daily"
        if preset == "10":
            assert affected["ts"] == now_ts + 600.0
        elif preset == "60":
            assert affected["ts"] == now_ts + 3600.0
        else:
            dt = datetime.fromtimestamp(float(affected["ts"]), ZoneInfo("UTC"))
            assert (dt.day, dt.hour, dt.minute) == (8, 9, 0)

    # Legacy rem:snz:<rid> callback still works.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(10, "cb-snz", f"rem:snz:{rid_o}", message_id=501))
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and edits[-1]["reply_markup"]["inline_keyboard"] == []

    # Preset callback updates card text with localized status.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(11, "cb-snz60", f"rem:snz:60:{rid_r}", message_id=502)
    )
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and "1 hour" in edits[-1]["text"]

    # rem:done advances recurring reminder instead of finishing it; finishes one-off.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(12, "cb-done-r", f"rem:done:{rid_r}", message_id=503)
    )
    stored_r = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid_r]
    assert stored_r["done"] is False
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and "Next:" in edits[-1]["text"]

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(13, "cb-done-o", f"rem:done:{rid_o}", message_id=504)
    )
    stored_o = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid_o]
    assert stored_o["done"] is True


def test_reminder_edit_mode_secret_guard_and_list_ux(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    base_ts = datetime(2026, 1, 7, 10, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    r1 = bridge_env.daemon.reminders.add(
        base_ts + 3600.0,
        "Stretch",
        created_tz="UTC",
        recurrence="daily",
        recur_hour=11,
        recur_minute=0,
    )
    r2 = bridge_env.daemon.reminders.add(base_ts + 7200.0, "Submit report", created_tz="UTC")
    rid1, rid2 = r1["id"], r2["id"]

    # /reminders shows recurrence badge + [edit, snz_menu, del].
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(20, 20, "/reminders"))
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert sent and "🔁 Daily" in sent[0]["text"]
    cb_data = _buttons_data(sent[0])
    assert f"rem:edit:{rid1}" in cb_data
    assert f"rem:snz_menu:{rid1}" in cb_data
    assert f"rem:del:{rid2}" in cb_data

    # rem:snz_menu opens picker, rem:list returns to list.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(21, "cb-sm", f"rem:snz_menu:{rid1}", message_id=510)
    )
    edit_data = _buttons_data(
        next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    )
    assert f"rem:snz:tom:{rid1}" in edit_data and "rem:list" in edit_data
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(22, "cb-rl", "rem:list", message_id=510))
    assert any(m == "editMessageText" for m, _ in bridge_env.transport.calls)

    # rem:edit enters zero-token rem_edit mode; secret is blocked before edit runs.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(23, "cb-ed", f"rem:edit:{rid1}", message_id=511))
    modes = bridge_env.store.read_dict(bridge_env.store.paths.modes)
    assert modes[str(FAKE_OWNER_ID)]["mode"] == "rem_edit"
    fake_secret = "sk-proj-" + "a" * 32
    bridge_env.transport.clear()
    items = bridge_env.daemon.router.dispatch(_msg_update(24, 24, text=fake_secret))
    assert [i.get("text") for i in items] == ["[REDACTED-SECRET]"]
    assert fake_secret not in str(bridge_env.transport.calls)
    assert bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid1]["text"] == "Stretch"

    # Text-only edit starting with a digit stays text (allow_bare_hour=False).
    bridge_env.transport.clear()
    items = bridge_env.daemon.router.dispatch(_msg_update(25, 25, text="3 tasks to review"))
    assert items == []
    updated1 = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid1]
    assert updated1["text"] == "3 tasks to review"
    assert updated1["recurrence"] == "daily"

    # /remind edit command updates schedule + text.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(26, 26, "/remind edit 2 daily 10:00 Walk"))
    updated2 = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid2]
    assert updated2["text"] == "Walk"
    assert updated2["recurrence"] == "daily"

    # Deleting from /reminders list refreshes list view in place.
    bridge_env.transport.clear()
    list_markup = {"inline_keyboard": [[{"text": "x", "callback_data": f"rem:edit:{rid1}"}]]}
    bridge_env.daemon.router.dispatch(
        _cb_update(27, "cb-dl", f"rem:del:{rid2}", message_id=512, reply_markup=list_markup)
    )
    assert rid2 not in bridge_env.store.read_dict(bridge_env.store.paths.reminders)
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and "3 tasks to review" in edits[-1]["text"]


def test_cli_remind_supports_recurrence(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"timezone": "UTC"})
    parser = build_arg_parser(FAKE_OWNER_ID)
    args = parser.parse_args(["remind", "--when", "daily 09:00", "--text", "Standup"])
    res = dispatch_cli(bridge_env.gateway, args)
    assert res["ok"] is True
    assert res["recurrence"] == "daily"
    rid = str(res["id"])
    stored = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid]
    assert stored["recurrence"] == "daily"
    assert stored["recur_hour"] == 9
    assert stored["recur_minute"] == 0


# ---------------------------------------------------------------------------
# Quick Win 5: Pinned live dashboard
# ---------------------------------------------------------------------------


def test_dashboard_pin_and_pin_failure_fallback(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(30, 30, "/dashboard"))
    methods = [m for m, _ in bridge_env.transport.calls]
    assert "sendMessage" in methods and "pinChatMessage" in methods
    pin_payload = next(p for m, p in bridge_env.transport.calls if m == "pinChatMessage")
    assert pin_payload["disable_notification"] is True
    state = bridge_env.store.read_dict(bridge_env.store.paths.dashboard)
    assert state["pinned"] is True and state["pin_ok"] is True

    # Reset and simulate pin failure -> honest fallback warning persisted across manual refresh.
    bridge_env.store.update_dict(bridge_env.store.paths.dashboard, lambda _c: {})
    orig_call = bridge_env.transport.call

    def _fail_pin(method: str, payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        if method == "pinChatMessage":
            return {"ok": False, "error_code": 400, "description": "Bad Request: not enough rights"}
        return orig_call(method, payload, **kw)

    monkeypatch.setattr(bridge_env.transport, "call", _fail_pin)
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(31, 31, "/dashboard"))
    state = bridge_env.store.read_dict(bridge_env.store.paths.dashboard)
    assert state["pinned"] is True and state["pin_ok"] is False
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and t("dash.pin_failed", "en") in edits[-1]["text"]

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(32, "cb-dr", "dash:refresh", message_id=520))
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and t("dash.pin_failed", "en") in edits[-1]["text"]


def test_dashboard_throttle_semantic_hash_and_permanent_error(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    t0 = 1_767_780_000.0
    status_cmds = bridge_env.daemon.commands.status_cmds

    # Unpinned -> zero API calls.
    bridge_env.transport.clear()
    assert status_cmds.refresh_pinned_dashboard(now=t0) is False
    assert bridge_env.transport.calls == []

    # Pin dashboard with a verified online Muse timestamp.
    bridge_env.store.record_muse_activity(source="drain", now=t0 - 10.0)
    status_cmds.pin_or_update_dashboard(FAKE_OWNER_ID, "en", now=t0)

    # Within throttle interval -> zero API calls even if state changes.
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.inbox, [{"chat_id": FAKE_OWNER_ID, "text": "hello"}]
    )
    bridge_env.transport.clear()
    assert status_cmds.refresh_pinned_dashboard(now=t0 + 5.0) is False
    assert bridge_env.transport.calls == []

    # Past interval with real discrete state change -> edits in place once.
    bridge_env.transport.clear()
    assert status_cmds.refresh_pinned_dashboard(now=t0 + 40.0) is True
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert len(edits) == 1

    # Idle ticks well past interval (clock + muse_age_s advance, same discrete state) -> 0 edits.
    bridge_env.transport.clear()
    assert status_cmds.refresh_pinned_dashboard(now=t0 + 100.0) is False
    assert status_cmds.refresh_pinned_dashboard(now=t0 + 220.0) is False
    assert bridge_env.transport.calls == []

    # Muse online -> stale bucket transition triggers an edit.
    stale_ts = t0 + 5000.0
    bridge_env.transport.clear()
    assert status_cmds.refresh_pinned_dashboard(now=stale_ts) is True
    assert len([p for m, p in bridge_env.transport.calls if m == "editMessageText"]) == 1

    # Reminder change + permanent edit error disables pinned=False.
    bridge_env.daemon.reminders.add(stale_ts + 3600.0, "Water plants", created_tz="UTC")
    orig_call = bridge_env.transport.call

    def _gone(method: str, payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        if method == "editMessageText":
            return {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message to edit not found",
            }
        return orig_call(method, payload, **kw)

    monkeypatch.setattr(bridge_env.transport, "call", _gone)
    assert status_cmds.refresh_pinned_dashboard(now=stale_ts + 60.0) is False
    assert bridge_env.store.read_dict(bridge_env.store.paths.dashboard)["pinned"] is False


def test_dashboard_unpin_stale_refresh_and_private_fence(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    bridge_env.daemon.router.dispatch(_cmd_update(40, 40, "/dashboard"))
    assert bridge_env.store.read_dict(bridge_env.store.paths.dashboard)["pinned"] is True

    # Group command & group callbacks are hard-fenced to private chat.
    group_id = -100777
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(41, 41, f"/dashboard@{FAKE_BOT_USERNAME}", chat_id=group_id, chat_type="group")
    )
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert sent and t("security.private_only", "en") in sent[0]["text"]

    for cb_data in ("dash:refresh", "dash:unpin"):
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(
            _cb_update(42, "cb-grp", cb_data, chat_id=group_id, chat_type="supergroup")
        )
        assert bridge_env.transport.calls[0][1].get("show_alert") is True
    assert bridge_env.store.read_dict(bridge_env.store.paths.dashboard)["pinned"] is True

    # Unpin via /dashboard off clears keyboard and stops refreshes.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(43, 43, "/dashboard off"))
    assert bridge_env.store.read_dict(bridge_env.store.paths.dashboard)["pinned"] is False
    assert any(m == "unpinChatMessage" for m, _ in bridge_env.transport.calls)
    assert any(m == "editMessageReplyMarkup" for m, _ in bridge_env.transport.calls)

    # Stale dash:refresh clears old buttons and reports not pinned.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(44, "cb-stale", "dash:refresh", message_id=530))
    assert any(m == "editMessageReplyMarkup" for m, _ in bridge_env.transport.calls)
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert sent and t("dash.not_pinned", "en") in sent[0]["text"]

    # Bilingual FA/EN smoke render check.
    for lang in ("fa", "en"):
        body, btns, sem_hash = bridge_env.daemon.commands.status_cmds.render_dashboard(lang)
        assert body and btns and sem_hash
