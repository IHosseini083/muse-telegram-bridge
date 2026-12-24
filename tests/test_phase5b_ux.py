"""Phase 5B tests: argument ergonomics, pagination, approvals, notifications, modes, and polish."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from telegram_bridge.config import (
    DEFAULT_ACTIONS,
    DEFAULT_SUGGEST,
)
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import format_digits
from telegram_bridge.presentation.keyboards import build_settings_buttons
from tests.conftest import BridgeEnv


def _owner_msg(
    owner: int,
    text: str,
    mid: int = 10,
    *,
    reply_to_message: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": owner},
        "chat": {"id": owner, "type": "private"},
        "text": text,
    }
    if reply_to_message is not None:
        msg["reply_to_message"] = reply_to_message
    return {"update_id": mid, "message": msg}


def _owner_cb(
    owner: int,
    data: str,
    mid: int = 50,
    cid: str = "cb1",
    *,
    chat_id: int | None = None,
    chat_type: str = "private",
) -> dict[str, Any]:
    target_chat = owner if chat_id is None else chat_id
    return {
        "update_id": mid + 100,
        "callback_query": {
            "id": cid,
            "from": {"id": owner},
            "data": data,
            "message": {"message_id": mid, "chat": {"id": target_chat, "type": chat_type}},
        },
    }


def test_item9_timezone_picker_voice_buttons_and_reminder_ergonomics(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # /timezone shows common city buttons; tz: persists; group tz: is private-fenced.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/timezone", mid=1))
    tz_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    tz_datas = {b["callback_data"] for r in tz_msg["reply_markup"]["inline_keyboard"] for b in r}
    assert "tz:Europe/Istanbul" in tz_datas and "tz:Asia/Tehran" in tz_datas

    router.dispatch(_owner_cb(owner, "tz:Europe/Istanbul", mid=1, cid="tz1"))
    assert bridge_env.store.get_settings()["timezone"] == "Europe/Istanbul"

    bridge_env.transport.clear()
    router.dispatch(
        _owner_cb(owner, "tz:UTC", mid=2, cid="tz2", chat_id=-100777, chat_type="supergroup")
    )
    assert bridge_env.store.get_settings()["timezone"] == "Europe/Istanbul"
    assert any(
        m == "answerCallbackQuery" and p.get("show_alert") is True
        for m, p in bridge_env.transport.calls
    )

    # /voice includes Enable button when locked; locked voice reply includes Enable in private.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/voice", mid=3))
    voice_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert any(
        b["callback_data"] == "voice:on"
        for r in voice_msg["reply_markup"]["inline_keyboard"]
        for b in r
    )

    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 4,
            "message": {
                "message_id": 4,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "voice": {"file_id": "v1", "duration": 3},
            },
        }
    )
    locked_reply = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert any(
        b["callback_data"] == "voice:on"
        for r in locked_reply["reply_markup"]["inline_keyboard"]
        for b in r
    )

    # /heartbeat includes on/off toggle button.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/heartbeat", mid=5))
    hb_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    hb_datas = {b["callback_data"] for r in hb_msg["reply_markup"]["inline_keyboard"] for b in r}
    assert "hb:on" in hb_datas or "hb:off" in hb_datas

    # /later error hints name the unparsed part, detect missing text, and confirm day/date/text.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/later soonish call mom", mid=6))
    err_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "soonish" in err_msg["text"]
    assert "/later 10m" in err_msg["text"]

    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/later 15m", mid=7))
    miss_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "missing" in miss_msg["text"].lower()

    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/later tomorrow 9 Dental checkup", mid=8))
    ok_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Tomorrow" in ok_msg["text"]
    assert "09:00" in ok_msg["text"]
    assert "Dental checkup" in ok_msg["text"]

    # Reply-with-time quick reminder also confirms day/date/text.
    bridge_env.transport.clear()
    router.dispatch(
        _owner_msg(
            owner,
            "15m",
            mid=9,
            reply_to_message={"message_id": 8, "text": "Review PR notes"},
        )
    )
    qrem_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Review PR notes" in qrem_msg["text"]


def test_item10_pagination_relative_ages_files_meta_and_delete_confirm(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    store = bridge_env.store
    bridge_env.daemon.language.set_mode("en")
    now = time.time()

    # Seed 12 history rows for pagination and numbered /find jump buttons.
    hist_rows = [
        {
            "ts": now - (12 - i) * 3600,
            "role": "user" if i % 2 == 0 else "assistant",
            "text": f"Alpha topic message {i + 1}",
            "message_id": 200 + i,
            "chat_id": owner,
        }
        for i in range(12)
    ]
    store.append_jsonl_locked(store.paths.history, hist_rows)

    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/history", mid=20))
    h_page0 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "page 1/2" in h_page0["text"]
    assert "ago" in h_page0["text"]
    h_btns = [b["callback_data"] for r in h_page0["reply_markup"]["inline_keyboard"] for b in r]
    assert "hist:p:1" in h_btns

    bridge_env.transport.clear()
    router.dispatch(_owner_cb(owner, "hist:p:1", mid=20, cid="hp1"))
    h_page1 = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert "page 2/2" in h_page1["text"]
    assert "Alpha topic message 1" in h_page1["text"]

    # /find shows numbered jump buttons + Older pager.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/find Alpha topic", mid=21))
    f_page0 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    f_kb = f_page0["reply_markup"]["inline_keyboard"]
    assert f_kb[0][0]["text"].startswith("↗️ 1.")
    older_cb = f_kb[-1][0]["callback_data"]
    assert older_cb.startswith("find:p:")

    bridge_env.transport.clear()
    router.dispatch(_owner_cb(owner, older_cb, mid=21, cid="fp1"))
    f_page1 = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert "page 2/2" in f_page1["text"]

    # /files shows full name + type/size/date + short buttons + Older pager + resend.
    file_rows = [
        {
            "ts": now - (10 - i) * 86400,
            "file_id": f"fid_{i}",
            "kind": "document",
            "name": f"quarterly_financial_report_section_{i + 1}_final.pdf",
            "size": 2048 * (i + 1),
        }
        for i in range(10)
    ]
    store.append_jsonl_locked(store.paths.sent_files, file_rows)
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/files", mid=22))
    fl_page0 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "quarterly_financial_report_section_10_final.pdf" in fl_page0["text"]
    assert "Document" in fl_page0["text"]
    assert "KB" in fl_page0["text"]
    fl_btns = [b["callback_data"] for r in fl_page0["reply_markup"]["inline_keyboard"] for b in r]
    assert "files:p:1" in fl_btns
    router.dispatch(_owner_cb(owner, "file:0", mid=22, cid="fr1"))
    assert any(
        m == "sendDocument" and p.get("document") == "fid_9" for m, p in bridge_env.transport.calls
    )

    # /saved and /prompts require confirmation before deletion.
    store.update_list(store.paths.saved, lambda _c: [{"id": "s1", "text": "Keep me bookmark"}])
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/saved", mid=23))
    sv_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    sv_del_btn = sv_msg["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    assert sv_del_btn == "svd:ask:s1"
    router.dispatch(_owner_cb(owner, "svd:ask:s1", mid=23, cid="sva"))
    router.dispatch(_owner_cb(owner, "svd:no", mid=23, cid="svn"))
    assert len(store.read_list(store.paths.saved)) == 1
    router.dispatch(_owner_cb(owner, "svd:ask:s1", mid=23, cid="sva2"))
    router.dispatch(_owner_cb(owner, "svd:ok:s1", mid=23, cid="svy"))
    assert store.read_list(store.paths.saved) == []

    store.update_list(store.paths.prompts, lambda _c: [{"name": "Brief", "text": "Be brief"}])
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/prompts", mid=24))
    pr_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    pr_del_btn = pr_msg["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    assert pr_del_btn == "prd:ask:0"
    router.dispatch(_owner_cb(owner, "prd:ask:0", mid=24, cid="pra"))
    router.dispatch(_owner_cb(owner, "prd:no", mid=24, cid="prn"))
    assert len(store.read_list(store.paths.prompts)) == 1
    router.dispatch(_owner_cb(owner, "prd:ask:0", mid=24, cid="pra2"))
    router.dispatch(_owner_cb(owner, "prd:ok:0", mid=24, cid="pry"))
    assert store.read_list(store.paths.prompts) == []


def test_item11_and_12_approval_scope_label_and_notification_tiers(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")

    # Approval card session button names the scope and respects notify_approvals=False.
    parser = build_arg_parser(owner)
    bridge_env.store.update_settings({"notify_approvals": False, "notify_answers": False})
    bridge_env.transport.clear()
    dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "approve",
                "--chat",
                str(owner),
                "--title",
                "Email",
                "--details",
                "Send report",
                "--plan",
                "send",
                "--category",
                "email_send",
                "--target",
                "newsletter-draft",
            ]
        ),
    )
    appr = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert appr["disable_notification"] is True
    sess_btn_text = appr["reply_markup"]["inline_keyboard"][0][1]["text"]
    assert "Session:" in sess_btn_text
    assert "email_send" in sess_btn_text

    # Muse app approval notification respects notify_approvals=False.
    bridge_env.transport.clear()
    bridge_env.daemon.thinking._send_approval_notification(
        owner, site="example.test", reason="login", ui_lang="en"
    )
    alert = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert alert["disable_notification"] is True

    # Local command responses default silent.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg(owner, "/help", mid=30))
    help_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert help_msg["disable_notification"] is True

    # Final answer respects notify_answers=False.
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(owner, "Hello owner", no_thinking=True)
    ans = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert ans["disable_notification"] is True

    # Reminder quiet-hours respect & notify_reminders=False (controlled clock).
    bridge_env.store.update_settings(
        {
            "timezone": "UTC",
            "quiet": True,
            "quiet_from": "23:00",
            "quiet_to": "07:30",
            "notify_reminders": True,
            "reminder_quiet_hours": True,
        }
    )
    night_ts = datetime(2026, 12, 24, 2, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    day_ts = datetime(2026, 12, 24, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    captured: list[bool | None] = []

    def _cap(_cid: int | str, _text: str, **kw: Any) -> dict[str, Any]:
        captured.append(kw.get("disable_notification"))  # type: ignore[arg-type]
        return {"ok": True, "result": {"message_id": 1}}

    bridge_env.daemon.reminders.add(night_ts - 10, "Night ping")
    bridge_env.daemon.reminders.tick(night_ts, _cap)
    assert captured[-1] is True

    bridge_env.daemon.reminders.add(day_ts - 10, "Day ping")
    bridge_env.daemon.reminders.tick(day_ts, _cap)
    assert captured[-1] is False

    bridge_env.store.update_settings({"notify_reminders": False, "reminder_quiet_hours": False})
    bridge_env.daemon.reminders.add(day_ts - 5, "Muted ping")
    bridge_env.daemon.reminders.tick(day_ts + 1, _cap)
    assert captured[-1] is True


def test_item13_mode_summary_and_photo_ambiguity(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # /summary with no args prompts with sum:recent + cancel when history exists.
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.history,
        [{"ts": time.time(), "role": "user", "text": "Previous note", "chat_id": owner}],
    )
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/summary", mid=40))
    sum_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    sum_datas = [b["callback_data"] for r in sum_msg["reply_markup"]["inline_keyboard"] for b in r]
    assert sum_datas == ["sum:recent", "mode:cancel"]

    # Starting /image supersedes /summary prompt and labels continuation with mode name.
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/image", mid=41))
    assert any(
        m == "editMessageText" and "Cancelled" in p["text"] for m, p in bridge_env.transport.calls
    )
    bridge_env.transport.clear()
    items = router.dispatch(_owner_msg(owner, "A mountain sunrise", mid=42))
    assert items[0]["mode"] == "image"
    assert any(
        m == "editMessageText" and "Generate image" in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # Photo quick menu includes Just send (img:send) and Do nothing (img:no).
    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 50,
            "message": {
                "message_id": 50,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "photo": [{"file_id": "ph_1"}],
            },
        }
    )
    pm = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    pm_datas = {b["callback_data"] for r in pm["reply_markup"]["inline_keyboard"] for b in r}
    assert "img:send:50" in pm_datas and "img:no:50" in pm_datas

    # Implicit next-text does NOT attach after 121s; reply-to-photo DOES attach up to 600s.
    old_ts = time.time() - 121.0
    bridge_env.store.update_dict(
        bridge_env.store.paths.photo_menu,
        lambda cur: {**cur, "50": {**cur["50"], "ts": old_ts}},
    )
    plain_items = router.dispatch(_owner_msg(owner, "unrelated note", mid=51))
    assert not plain_items[0].get("photo_attached")

    reply_items = router.dispatch(
        _owner_msg(owner, "describe colors", mid=52, reply_to_message={"message_id": 50})
    )
    assert reply_items[0].get("photo_attached") is True
    assert reply_items[0].get("photo_file_id") == "ph_1"
    assert any(
        m == "editMessageText" and "Attached to your photo" in p["text"]
        for m, p in bridge_env.transport.calls
    )


def test_item14_polish_defaults_undo_new_topic_inline_export_selftest(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Persian digit convention helper.
    assert format_digits(42, "fa") == "۴۲"
    assert format_digits(42, "en") == "42"

    # Defaults: actions ON, suggest OFF, both visible in Display settings.
    assert DEFAULT_ACTIONS is True and DEFAULT_SUGGEST is False
    display_kb = build_settings_buttons({}, "en", section="display")
    disp_datas = {b["data"] for r in display_kb for b in r}
    assert "set:actions" in disp_datas and "set:suggest" in disp_datas

    # Short-answer suggestion cap <= 2, fuller 48-char label, 24h TTL.
    assert bridge_env.config.timing.suggestion_ttl_s == 86400.0
    bridge_env.store.update_settings({"suggest": True})
    bridge_env.transport.clear()
    bridge_env.gateway.send_text(
        owner,
        "Short!",
        reply_to=10,
        suggest=["One?", "Two?", "Three?"],
    )
    s_kb = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["reply_markup"][
        "inline_keyboard"
    ]
    sug_btns = [b for r in s_kb for b in r if b["callback_data"].startswith("sug:")]
    assert len(sug_btns) == 2

    # /undo shows preview of last assistant answer.
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.history,
        [
            {
                "ts": time.time(),
                "role": "assistant",
                "message_id": 777,
                "text": "Last reply <preview> text",
                "chat_id": owner,
            }
        ],
    )
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/undo", mid=60))
    undo_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Last reply &lt;preview&gt; text" in undo_msg["text"]

    # /new mentions session grant revocation count.
    appr = bridge_env.daemon.approvals.create(
        chat_id=owner,
        reply_to=1,
        title="Action",
        details="d",
        plan="p",
        category="files",
        risk="medium",
    )
    bridge_env.daemon.approvals.consume(appr["id"], "session", chat_id=owner)
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(owner, "/new", mid=61))
    new_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Revoked 1 previous session grant" in new_msg["text"]

    # /topic surfaces real API cause (rights vs generic error).
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": False, "error_code": 403, "description": "Bad Request: not enough rights"},
    )
    router.dispatch(_owner_msg(owner, "/topic Work", mid=62))
    tp_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "permission" in tp_msg["text"].lower()

    # Inline placeholder names mode and has zero fake noop stop button.
    bridge_env.transport.clear()
    router.dispatch(
        {"update_id": 63, "inline_query": {"id": "iq5", "from": {"id": owner}, "query": "hello"}}
    )
    iq_res = [p for m, p in bridge_env.transport.calls if m == "answerInlineQuery"][-1]["results"]
    assert iq_res
    assert all("reply_markup" not in r for r in iq_res)
    assert any("Ask" in r["input_message_content"]["message_text"] for r in iq_res)

    # /export filename and caption include date range and message count.
    out_path, count, date_range = bridge_env.daemon.commands.history_cmds.export_history_with_meta(
        None, lang="en"
    )
    assert count >= 1
    assert f"-{count}msgs.html" in out_path.name
    assert date_range

    # /test renders plain-language check labels in summary.
    bridge_env.store.touch_heartbeat(bridge_env.store.paths.loop_heartbeat)
    bridge_env.transport.clear()
    bridge_env.daemon.commands.run_self_test(owner)
    summary_edit = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert "Telegram API connection" in summary_edit["text"]
    assert "Listener heartbeat" in summary_edit["text"]
