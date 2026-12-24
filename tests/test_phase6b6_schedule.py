"""Tests for Phase 6B-6 (Item 13): /schedule agent jobs with list, pause, snooze, cancel UI."""

from __future__ import annotations

import time
from typing import Any

from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from tests.conftest import FAKE_OWNER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "s" * 32


def _msg_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": FAKE_OWNER_ID},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": update_id, "message": msg}


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 700,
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
                "text": "schedule",
            },
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [
        str(b.get("callback_data") or "")
        for row in markup.get("inline_keyboard", [])
        for b in row
    ]


def test_schedule_create_list_pause_snooze_cancel_and_secret_block(
    bridge_env: BridgeEnv,
) -> None:
    bridge_env.daemon.language.set_mode("en")

    # Secret blocked on creation.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(1, 1, f"/schedule 30m leak {_FAKE_SECRET}"))
    assert bridge_env.daemon.scheduler.list_active() == []

    # Empty list shows honest wake note.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(2, 2, "/schedule"))
    msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "No scheduled tasks" in msg["text"]
    assert "wake" in msg["text"].lower()

    # One-off + recurring creation.
    bridge_env.daemon.router.dispatch(_msg_update(3, 3, "/schedule 30m Summarize inbox"))
    bridge_env.daemon.router.dispatch(_msg_update(4, 4, "/schedule daily 09:00 Check metrics"))
    active = bridge_env.daemon.scheduler.list_active()
    assert len(active) == 2
    once_job = next(r for r in active if not r.get("recurrence"))
    recur_job = next(r for r in active if r.get("recurrence") == "daily")
    once_id = str(once_job["id"])
    recur_id = str(recur_job["id"])

    # List UI exposes pause, snooze menu, cancel buttons.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(5, 5, "/schedule list"))
    list_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    datas = _cb_datas(list_msg)
    assert f"sch:pause:{once_id}" in datas
    assert f"sch:snz_menu:{once_id}" in datas
    assert f"sch:del:{once_id}" in datas

    # Pause & resume via callback.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(6, "cb-pause", f"sch:pause:{once_id}"))
    assert any(r["id"] == once_id and r["paused"] for r in bridge_env.daemon.scheduler.list_active())
    bridge_env.daemon.router.dispatch(_cb_update(7, "cb-resume", f"sch:pause:{once_id}"))
    assert any(
        r["id"] == once_id and not r["paused"] for r in bridge_env.daemon.scheduler.list_active()
    )

    # Snooze menu + snooze 60m + snooze tomorrow 09:00.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(8, "cb-snz-m", f"sch:snz_menu:{once_id}"))
    snz_msg = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert f"sch:snz:15:{once_id}" in _cb_datas(snz_msg)
    assert f"sch:snz:60:{once_id}" in _cb_datas(snz_msg)
    assert f"sch:snz:tom:{once_id}" in _cb_datas(snz_msg)

    before_ts = float(once_job["next_ts"])
    bridge_env.daemon.router.dispatch(_cb_update(9, "cb-snz-60", f"sch:snz:60:{once_id}"))
    after_job = next(r for r in bridge_env.daemon.scheduler.list_active() if r["id"] == once_id)
    assert float(after_job["next_ts"]) >= before_ts + 1700

    bridge_env.daemon.router.dispatch(_cb_update(10, "cb-snz-tom", f"sch:snz:tom:{recur_id}"))
    recur_after = next(r for r in bridge_env.daemon.scheduler.list_active() if r["id"] == recur_id)
    assert float(recur_after["next_ts"]) > time.time()

    # Cancel via callback and malformed callback safety.
    bridge_env.daemon.router.dispatch(_cb_update(11, "cb-del", f"sch:del:{once_id}"))
    assert all(r["id"] != once_id for r in bridge_env.daemon.scheduler.list_active())
    bridge_env.daemon.router.dispatch(_cb_update(12, "cb-bad", "sch:bad"))
    bridge_env.daemon.router.dispatch(_cb_update(13, "cb-bad2", "sch:snz:99:nope"))


def test_schedule_tick_queues_first_honest_asleep_and_advances_recurring(
    bridge_env: BridgeEnv,
) -> None:
    bridge_env.daemon.language.set_mode("en")
    now = 1_800_000_000.0
    once_rec, err1 = bridge_env.daemon.scheduler.add(
        now - 10, "One-off report", created_tz="UTC", now=now - 100
    )
    recur_rec, err2 = bridge_env.daemon.scheduler.add(
        now - 5,
        "Daily digest check",
        created_tz="UTC",
        recurrence="daily",
        recur_hour=9,
        recur_minute=0,
        thread_id=42,
        now=now - 100,
    )
    paused_rec, err3 = bridge_env.daemon.scheduler.add(
        now - 5, "Paused job", created_tz="UTC", now=now - 100
    )
    assert err1 is None and err2 is None and err3 is None
    assert once_rec and recur_rec and paused_rec
    bridge_env.daemon.scheduler.toggle_pause(str(paused_rec["id"]), now=now)

    sent_notices: list[tuple[int | str, str, dict[str, Any]]] = []

    def _capture_send(cid: int | str, text: str, **kw: Any) -> dict[str, Any]:
        sent_notices.append((cid, text, kw))
        return {"ok": True}

    fired = bridge_env.daemon.scheduler.tick(now, _capture_send)
    assert fired == 2

    inbox = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert len(inbox) == 2
    assert {it["text"] for it in inbox} == {"One-off report", "Daily digest check"}
    assert all(it["type"] == "scheduled_task" for it in inbox)
    assert all(it.get("queued_while_asleep") is True for it in inbox)
    daily_item = next(it for it in inbox if it["text"] == "Daily digest check")
    assert daily_item["message_thread_id"] == 42

    # One-off marked done; recurring advanced strictly into future; paused untouched.
    active = bridge_env.daemon.scheduler.list_active()
    ids = {r["id"] for r in active}
    assert once_rec["id"] not in ids
    assert recur_rec["id"] in ids
    assert paused_rec["id"] in ids
    recur_next = next(r for r in active if r["id"] == recur_rec["id"])
    assert float(recur_next["next_ts"]) > now
    assert int(recur_next["run_count"]) == 1
    assert any("queued until muse wakes" in txt.lower() for _c, txt, _k in sent_notices)


def test_schedule_group_fence_and_cli(bridge_env: BridgeEnv) -> None:
    bridge_env.daemon.language.set_mode("en")
    group_id = -100777
    bot = bridge_env.config.bot_username

    # Private-only command and callback blocked in groups.
    bridge_env.transport.clear()
    cmd_text = f"/schedule@{bot}"
    grp_upd = _msg_update(20, 20, cmd_text, chat_id=group_id, chat_type="supergroup")
    grp_upd["message"]["entities"] = [
        {"type": "bot_command", "offset": 0, "length": len(cmd_text)}
    ]
    out = bridge_env.daemon.router.dispatch(grp_upd)
    assert out == []
    assert any(
        m == "sendMessage" and "private chat" in p["text"].lower()
        for m, p in bridge_env.transport.calls
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(21, "cb-grp-sch", "sch:list", chat_id=group_id, chat_type="supergroup")
    )
    assert any(
        m == "answerCallbackQuery" and "private chat" in str(p.get("text") or "").lower()
        for m, p in bridge_env.transport.calls
    )

    # CLI round-trip.
    parser = build_arg_parser(bridge_env.config.owner_id)
    add_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["schedule-add", "--when", "15m", "--prompt", "CLI job"]),
    )
    assert add_res["ok"] is True
    jid = str(add_res["schedule"]["id"])
    list_res = dispatch_cli(bridge_env.gateway, parser.parse_args(["schedule-list"]))
    assert any(r["id"] == jid for r in list_res["schedules"])
    snz_res = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["schedule-snooze", "--id", jid, "--preset", "60"])
    )
    assert snz_res["ok"] is True
    can_res = dispatch_cli(bridge_env.gateway, parser.parse_args(["schedule-cancel", "--id", jid]))
    assert can_res["ok"] is True
    assert can_res["cancelled"] is True
