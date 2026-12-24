"""Tests for Phase 6B-2: proactive digest, deadline nudges, and bg-task notifications."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.config import (
    DEFAULT_DIGEST_ENABLED,
    DEFAULT_DIGEST_MAX_PER_DAY,
    DEFAULT_DIGEST_NUDGE_MIN,
    DEFAULT_DIGEST_QUIET_HOURS,
    DEFAULT_DIGEST_TIME,
    DEFAULT_NOTIFY_BG_TASKS,
    DEFAULT_NOTIFY_DIGEST,
    normalize_digest_max_per_day,
    normalize_digest_nudge_min,
    normalize_digest_time,
)
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.errors import ErrorClass
from telegram_bridge.presentation.i18n import t
from telegram_bridge.presentation.keyboards import build_settings_buttons
from tests.conftest import FAKE_BOT_USERNAME, FAKE_OWNER_ID, FAKE_STRANGER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "d" * 32


def _set_lang(env: BridgeEnv, lang: str) -> None:
    env.gateway.language.set_mode(lang)


def _cmd_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": cmd_len}],
        },
    }


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": {
                "message_id": message_id,
                "chat": {"id": chat_id, "type": chat_type},
                "text": "card",
            },
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]


def _utc_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("UTC")).timestamp()


def test_digest_normalizers_and_legacy_settings_compat(bridge_env: BridgeEnv) -> None:
    assert normalize_digest_time("۹:۵") == "09:05"
    assert normalize_digest_time("25:00") == DEFAULT_DIGEST_TIME
    assert normalize_digest_time("bad") == DEFAULT_DIGEST_TIME
    assert normalize_digest_nudge_min("۰") == 0
    assert normalize_digest_nudge_min(2) == 5
    assert normalize_digest_nudge_min(999) == 720
    assert normalize_digest_nudge_min(True) == DEFAULT_DIGEST_NUDGE_MIN
    assert normalize_digest_max_per_day("۶") == 6
    assert normalize_digest_max_per_day(0) == 1
    assert normalize_digest_max_per_day(99) == 20
    assert normalize_digest_max_per_day(False) == DEFAULT_DIGEST_MAX_PER_DAY

    # Legacy settings.json without digest keys loads cleanly without quarantine.
    bridge_env.store.ensure_dir()
    bridge_env.store.paths.settings.write_text(
        json.dumps({"_schema_version": 1, "data": {"length": "short"}}),
        encoding="utf-8",
    )
    loaded = bridge_env.store.get_settings()
    assert loaded["digest_enabled"] is DEFAULT_DIGEST_ENABLED
    assert loaded["digest_time"] == DEFAULT_DIGEST_TIME
    assert loaded["digest_quiet_hours"] is DEFAULT_DIGEST_QUIET_HOURS
    assert loaded["digest_nudge_min"] == DEFAULT_DIGEST_NUDGE_MIN
    assert loaded["digest_max_per_day"] == DEFAULT_DIGEST_MAX_PER_DAY
    assert loaded["notify_bg_tasks"] is DEFAULT_NOTIFY_BG_TASKS
    assert loaded["notify_digest"] is DEFAULT_NOTIFY_DIGEST
    assert bridge_env.store.list_quarantined_files() == []


def test_morning_brief_schedule_quiet_defer_mute_and_honest_wake(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC", "heartbeat_enabled": False})
    now_morning = _utc_ts(2026, 6, 1, 8, 5)
    now_early = _utc_ts(2026, 6, 1, 7, 30)

    # Disabled by default -> 0 sends.
    sent: list[tuple[str, dict[str, Any]]] = []

    def _capture(_cid: int | str, text: str, **kw: Any) -> dict[str, Any]:
        sent.append((text, kw))
        return {"ok": True}

    assert bridge_env.daemon.digest.tick(now_morning, _capture) == 0
    assert sent == []

    # Enable digest + add today's reminder + worker-supplied class item.
    bridge_env.store.update_settings(
        {
            "digest_enabled": True,
            "digest_time": "08:00",
            "digest_quiet_hours": True,
            "notify_digest": True,
            "quiet": False,
        }
    )
    bridge_env.daemon.reminders.add(_utc_ts(2026, 6, 1, 14, 0), "Doctor visit", created_tz="UTC")
    add_res = bridge_env.daemon.digest.add_brief_item(
        "class", "Algorithms", date_str="2026-06-01", detail="Hall A", now=now_early
    )
    assert add_res["ok"] is True

    # Before digest_time -> 0 sends.
    assert bridge_env.daemon.digest.tick(now_early, _capture) == 0

    # Quiet hours deferral blocks send while digest_quiet_hours=True.
    bridge_env.store.update_settings(
        {"quiet": True, "quiet_from": "07:00", "quiet_to": "09:00", "digest_quiet_hours": True}
    )
    assert bridge_env.daemon.digest.tick(now_morning, _capture) == 0
    assert sent == []

    # Disabling quiet deferral sends silently inside quiet hours, once per day.
    bridge_env.store.update_settings({"digest_quiet_hours": False})
    assert bridge_env.daemon.digest.tick(now_morning, _capture) == 1
    assert len(sent) == 1
    brief_text, brief_kw = sent[0]
    assert brief_kw["disable_notification"] is True
    assert "Algorithms" in brief_text and "Hall A" in brief_text
    assert "Doctor visit" in brief_text
    assert "Heartbeat is off" in brief_text  # honest wake note

    # Same day second tick does not duplicate morning brief.
    assert bridge_env.daemon.digest.tick(now_morning + 300.0, _capture) == 0

    # Next day muted -> 0 sends.
    next_day = _utc_ts(2026, 6, 2, 8, 10)
    bridge_env.daemon.digest.mute_today(now=next_day)
    assert bridge_env.daemon.digest.tick(next_day, _capture) == 0


def test_deadline_nudges_respect_window_dedupe_and_daily_cap(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings(
        {
            "timezone": "UTC",
            "digest_enabled": True,
            "digest_time": "23:00",  # keep morning brief out of this tick
            "digest_nudge_min": 30,
            "digest_max_per_day": 2,
            "notify_digest": True,
            "quiet": False,
        }
    )
    base = _utc_ts(2026, 6, 1, 10, 0)
    bridge_env.daemon.reminders.add(base + 20 * 60, "Submit PR", created_tz="UTC")
    bridge_env.daemon.reminders.add(base + 25 * 60, "Standup call", created_tz="UTC")
    bridge_env.daemon.reminders.add(base + 28 * 60, "Third task capped", created_tz="UTC")
    bridge_env.daemon.reminders.add(base + 30, "Too soon (<60s)", created_tz="UTC")

    sent: list[tuple[str, dict[str, Any]]] = []

    def _capture(_cid: int | str, text: str, **kw: Any) -> dict[str, Any]:
        sent.append((text, kw))
        return {"ok": True}

    assert bridge_env.daemon.digest.tick(base, _capture) == 2
    joined = "\n".join(txt for txt, _ in sent)
    assert "Submit PR" in joined and "Standup call" in joined
    assert "Third task capped" not in joined
    assert "Too soon" not in joined
    assert all(kw["disable_notification"] is False for _, kw in sent)

    # Raising cap won't resend already-nudged occurrences; only the 3rd fires.
    bridge_env.store.update_settings({"digest_max_per_day": 5})
    assert bridge_env.daemon.digest.tick(base + 10.0, _capture) == 1
    assert "Third task capped" in sent[-1][0]

    # nudge_min=0 disables nudges completely.
    bridge_env.store.update_settings({"digest_nudge_min": 0})
    bridge_env.daemon.reminders.add(base + 15 * 60, "Ignored", created_tz="UTC")
    assert bridge_env.daemon.digest.tick(base + 20.0, _capture) == 0


def test_bg_task_notifications_tiers_security_and_i18n(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"timezone": "UTC", "notify_bg_tasks": True, "quiet": False})
    parser = build_arg_parser(FAKE_OWNER_ID)

    # Happy paths in EN and FA.
    for lang in ("en", "fa"):
        _set_lang(bridge_env, lang)
        bridge_env.transport.clear()
        res = dispatch_cli(
            bridge_env.gateway,
            parser.parse_args(
                [
                    "bg-notify",
                    "--chat",
                    str(FAKE_OWNER_ID),
                    "--title",
                    "Nightly build",
                    "--status",
                    "ok",
                    "--duration",
                    "95",
                    "--summary",
                    "All green",
                    "--task-id",
                    "b42",
                ]
            ),
        )
        assert res["ok"] is True
        msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
        assert msg["disable_notification"] is False
        assert "Nightly build" in msg["text"] and "b42" in msg["text"]

    # notify_bg_tasks=False silences normally, --force-ring overrides.
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"notify_bg_tasks": False})
    bridge_env.transport.clear()
    bridge_env.gateway.send_bg_task_notification(FAKE_OWNER_ID, "Quiet job", status="failed")
    assert bridge_env.transport.calls[-1][1]["disable_notification"] is True

    bridge_env.transport.clear()
    bridge_env.gateway.send_bg_task_notification(
        FAKE_OWNER_ID, "Urgent job", status="cancelled", force_ring=True
    )
    assert bridge_env.transport.calls[-1][1]["disable_notification"] is False

    # Non-owner / group chat refused; secrets blocked before any API call.
    bridge_env.transport.clear()
    bad_chat = bridge_env.gateway.send_bg_task_notification(FAKE_STRANGER_ID, "Nope")
    bad_grp = bridge_env.gateway.send_bg_task_notification(-100777, "Nope")
    bad_sec1 = bridge_env.gateway.send_bg_task_notification(FAKE_OWNER_ID, _FAKE_SECRET)
    bad_sec2 = bridge_env.gateway.send_bg_task_notification(
        FAKE_OWNER_ID, "Ok", summary=_FAKE_SECRET
    )
    assert bad_chat["ok"] is False and bad_chat["error_class"] == ErrorClass.FORBIDDEN.value
    assert bad_grp["ok"] is False and bad_grp["error_class"] == ErrorClass.FORBIDDEN.value
    assert bad_sec1["ok"] is False and bad_sec1.get("secret_blocked") is True
    assert bad_sec2["ok"] is False and bad_sec2.get("secret_blocked") is True
    assert bridge_env.transport.calls == []

    assert bridge_env.gateway.digest.status_snapshot()["bg_notified_count"] == 4


def test_digest_command_callbacks_fences_settings_and_cli(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    parser = build_arg_parser(FAKE_OWNER_ID)

    # /digest opens panel; Persian digits supported in /digest time.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/digest time ۰۹:۳۰"))
    assert bridge_env.store.get_settings()["digest_time"] == "09:30"
    panel = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "dig:toggle" in _cb_datas(panel)
    assert "dig:now" in _cb_datas(panel)

    # /digest on, /digest nudge, /digest cap, /digest now.
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/digest on"))
    bridge_env.daemon.router.dispatch(_cmd_update(3, 3, "/digest nudge 60"))
    bridge_env.daemon.router.dispatch(_cmd_update(4, 4, "/digest cap 6"))
    s = bridge_env.store.get_settings()
    assert (s["digest_enabled"], s["digest_nudge_min"], s["digest_max_per_day"]) == (True, 60, 6)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(5, 5, "/digest now"))
    preview = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "Preview" in preview["text"]

    # Callback cycling + mute + stale handling.
    for idx, cb_data in enumerate(("dig:toggle", "dig:quiet", "dig:time", "dig:nudge", "dig:cap")):
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(
            _cb_update(10 + idx, f"cb-dg-{idx}", cb_data, message_id=501)
        )
        assert any(m == "editMessageText" for m, _ in bridge_env.transport.calls)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(20, "cb-mute", "dig:mute_today", message_id=501))
    assert bridge_env.daemon.digest.status_snapshot()["muted_today"] is True

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(21, "cb-bad", "dig:bogus", message_id=501))
    assert any(
        m == "sendMessage" and t("callback.stale", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # Group fences block /digest and dig: callbacks.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(22, 22, f"/digest@{FAKE_BOT_USERNAME}", chat_id=-100777, chat_type="supergroup")
    )
    bridge_env.daemon.router.dispatch(
        _cb_update(
            23, "cb-dg-grp", "dig:toggle", chat_id=-100777, chat_type="supergroup", message_id=700
        )
    )
    assert not any(m == "editMessageText" for m, _ in bridge_env.transport.calls)

    # /settings Notifications toggles work and persist.
    notif_btns = build_settings_buttons(
        bridge_env.store.get_settings(), "en", section="notifications"
    )
    notif_datas = {b["data"] for row in notif_btns for b in row}
    assert "set:notify_bg_tasks" in notif_datas
    assert "set:notify_digest" in notif_datas
    bridge_env.daemon.router.dispatch(_cb_update(24, "cb-nb", "set:notify_bg_tasks"))
    bridge_env.daemon.router.dispatch(_cb_update(25, "cb-nd", "set:notify_digest"))
    s_after = bridge_env.store.get_settings()
    assert s_after["notify_bg_tasks"] is False
    assert s_after["notify_digest"] is False

    # CLI digest-add (incl. secret block), digest-status, digest-clear.
    bad_item = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["digest-add", "--kind", "note", "--title", _FAKE_SECRET]),
    )
    assert bad_item["ok"] is False and bad_item.get("secret_blocked") is True
    ok_item = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["digest-add", "--kind", "review", "--title", "Flashcards"]),
    )
    assert ok_item["ok"] is True
    st_res = dispatch_cli(bridge_env.gateway, parser.parse_args(["digest-status"]))
    assert st_res["ok"] is True and st_res["brief_items_today"] == 1
    clr_res = dispatch_cli(bridge_env.gateway, parser.parse_args(["digest-clear", "--all"]))
    assert clr_res["ok"] is True and clr_res["removed"] == 1


@pytest.mark.parametrize("lang", ["fa", "en"])
def test_digest_bilingual_smoke(bridge_env: BridgeEnv, lang: str) -> None:
    _set_lang(bridge_env, lang)
    bridge_env.store.update_settings({"timezone": "UTC"})
    p_text, p_btns = bridge_env.daemon.digest.render_settings_panel(lang)
    b_text, b_btns = bridge_env.daemon.digest.render_morning_brief(lang, preview=True)
    assert p_text and p_btns
    assert b_text and b_btns
    assert t("digest.wake_note.hb_off", lang) in p_text
