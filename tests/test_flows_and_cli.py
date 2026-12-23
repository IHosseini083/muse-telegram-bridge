"""Integration tests for flows, clean finish, callbacks, daemon polling, and CLI."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
from tests.conftest import BridgeEnv


def _owner_msg(env: BridgeEnv, text: str, mid: int = 10, **extra: Any) -> dict[str, Any]:
    owner = env.config.owner_id
    m: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": owner},
        "chat": {"id": owner, "type": "private"},
        "text": text,
    }
    m.update(extra)
    return {"update_id": mid, "message": m}


def test_clean_finish_deletes_thinking_bubble_on_multichunk_and_media(
    bridge_env: BridgeEnv, tmp_path: Path
) -> None:
    owner = bridge_env.config.owner_id
    # Exercise bubble mode explicitly (draft streaming is ON by default in private chat).
    bridge_env.store.update_settings({"stream": False})
    # Start a thinking bubble for message 40
    bubble_id = bridge_env.daemon.thinking.start(owner, 40, bridge_env.daemon.commands.send_local)
    assert bubble_id is not None

    # Multi-chunk send MUST delete leftover thinking bubble (regression)
    bridge_env.transport.clear()
    long_text = "سلام " * 1500
    res = bridge_env.gateway.send_text(owner, long_text, reply_to=40, long_mode="split")
    assert res["ok"] is True
    assert any(
        m == "deleteMessage" and p.get("message_id") == bubble_id
        for m, p in bridge_env.transport.calls
    )

    # Media send MUST also delete leftover thinking bubble (regression)
    bubble2 = bridge_env.daemon.thinking.start(owner, 41, bridge_env.daemon.commands.send_local)
    sample = tmp_path / "photo.jpg"
    sample.write_bytes(b"\xff\xd8\xff")
    bridge_env.transport.clear()
    res2 = bridge_env.gateway.send_media(owner, "photo", sample, reply_to=41)
    assert res2["ok"] is True
    assert any(
        m == "deleteMessage" and p.get("message_id") == bubble2
        for m, p in bridge_env.transport.calls
    )


def test_stop_cancel_continue_and_clean_bubble_cleanup(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    # Exercise bubble cleanup path explicitly (draft stop/cancel is tested in test_streaming.py).
    bridge_env.store.update_settings({"stream": False})
    router = bridge_env.daemon.router
    items = router.dispatch(_owner_msg(bridge_env, "do heavy task", mid=60))
    router.queue_items(items)

    # Log progress step
    bridge_env.daemon.thinking.update_phase(owner, 60, "🔎 step 1", progress=50)

    # Stop active task -> preserves bubble sequence (edits with stopped status), records cancel,
    # offers Continue. Note: "do heavy task" auto-detected English so stop UI renders in English.
    bridge_env.transport.clear()
    bridge_env.daemon.commands.stop_flow(owner, f"{owner}:60")
    assert bridge_env.store.is_cancelled(owner, 60)
    assert not any(m == "deleteMessage" for m, _ in bridge_env.transport.calls)
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits
    assert "step 1" in edits[-1]["text"]
    assert edits[-1]["reply_markup"] == {"inline_keyboard": []}
    assert any("Continue" in str(p) for _, p in bridge_env.transport.calls)

    # Cancelled task refuses further sends
    blocked = bridge_env.gateway.send_text(owner, "late reply", reply_to=60)
    assert blocked == {"ok": False, "cancelled": True}

    # Tapping Continue queues action=cont carrying logged progress
    cb_items = router.dispatch(
        {
            "update_id": 61,
            "callback_query": {
                "id": "cb_cont",
                "from": {"id": owner},
                "data": "act:cont:60",
                "message": {
                    "message_id": 99,
                    "chat": {"id": owner, "type": "private"},
                    "text": "stopped",
                },
            },
        }
    )
    assert len(cb_items) == 1
    assert cb_items[0]["action"] == "cont"
    assert len(cb_items[0]["progress"]) == 1
    assert cb_items[0]["progress"][0]["phase"] == "🔎 step 1"


def test_saved_bookmarks_over_10_use_stable_ids(bridge_env: BridgeEnv) -> None:
    """Regression: with >10 bookmarks, tapping a shown bookmark must target the right item."""
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router

    for i in range(12):
        router.dispatch(
            {
                "update_id": 300 + i,
                "callback_query": {
                    "id": f"save_{i}",
                    "from": {"id": owner},
                    "data": "save:0",
                    "message": {
                        "message_id": 500 + i,
                        "chat": {"id": owner, "type": "private"},
                        "text": f"answer #{i}",
                    },
                },
            }
        )

    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/saved", mid=400)) == []
    send_calls = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    rows = send_calls[-1]["reply_markup"]["inline_keyboard"]
    # First shown row is answer #2 (since last 10 of 0..11 are 2..11)
    first_sv_data = rows[0][0]["callback_data"]
    assert first_sv_data.startswith("sv:")

    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 401,
            "callback_query": {
                "id": "open_saved",
                "from": {"id": owner},
                "data": first_sv_data,
                "message": {"message_id": 402, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    copy_calls = [p for m, p in bridge_env.transport.calls if m == "copyMessage"]
    assert len(copy_calls) == 1
    assert copy_calls[0]["message_id"] == 502  # answer #2, NOT answer #0!


def test_malformed_callbacks_and_non_callback_buttons_preserved(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router

    for bad_data in [
        "jump:abc",
        "svd:-1",
        "pr:abc",
        "file:999",
        "img:bad",
        "rem:bad",
        "appr:x",
        "stale:1",
    ]:
        bridge_env.transport.clear()
        items = router.dispatch(
            {
                "update_id": 500,
                "callback_query": {
                    "id": "cb_bad",
                    "from": {"id": owner},
                    "data": bad_data,
                    "message": {"message_id": 10, "chat": {"id": owner, "type": "private"}},
                },
            }
        )
        assert items == []
        assert any(m == "answerCallbackQuery" for m, _ in bridge_env.transport.calls)

    # One-shot menu mark preserves copy_text and url buttons (regression)
    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 501,
            "callback_query": {
                "id": "cb_mix",
                "from": {"id": owner},
                "data": "pick:1",
                "message": {
                    "message_id": 11,
                    "chat": {"id": owner, "type": "private"},
                    "reply_markup": {
                        "inline_keyboard": [
                            [
                                {"text": "Option 1", "callback_data": "pick:1"},
                                {"text": "Copy", "copy_text": {"text": "abc"}},
                            ]
                        ]
                    },
                },
            },
        }
    )
    edit_calls = [p for m, p in bridge_env.transport.calls if m == "editMessageReplyMarkup"]
    assert edit_calls
    second_btn = edit_calls[0]["reply_markup"]["inline_keyboard"][0][1]
    assert second_btn == {"text": "Copy", "copy_text": {"text": "abc"}}


def test_mode_prompt_auto_close_and_photo_menu_text_attach(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router

    # /image without args sets mode prompt
    assert router.dispatch(_owner_msg(bridge_env, "/image", mid=700)) == []
    # Expire after 11 minutes -> auto-closes prompt keyboard
    bridge_env.transport.clear()
    closed = bridge_env.daemon.commands.expire_mode_prompts(now=time.time() + 700)
    assert closed == 1
    assert any(m == "editMessageText" for m, _ in bridge_env.transport.calls)

    # Captionless photo opens quick menu; follow-up text attaches that photo
    photo_upd = {
        "update_id": 701,
        "message": {
            "message_id": 701,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "photo": [{"file_id": "photo_xyz"}],
        },
    }
    assert router.dispatch(photo_upd) == []
    follow_items = router.dispatch(_owner_msg(bridge_env, "make it warmer", mid=702))
    assert len(follow_items) == 1
    assert follow_items[0]["photo_file_id"] == "photo_xyz"
    assert follow_items[0]["photo_attached"] is True


def test_self_test_cleans_up_all_temporary_messages(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.touch_heartbeat(bridge_env.store.paths.loop_heartbeat)
    bridge_env.transport.clear()

    results = bridge_env.daemon.commands.run_self_test(owner)
    assert all(ok for _, ok in results)
    # Both "send" AND "html fallback" temp messages must be deleted!
    deletes = [p["message_id"] for m, p in bridge_env.transport.calls if m == "deleteMessage"]
    assert len(deletes) == 2


def test_wake_check_and_poll_once_error_handling(bridge_env: BridgeEnv) -> None:
    daemon = bridge_env.daemon
    hb = bridge_env.store.paths.loop_heartbeat
    bridge_env.store.touch_heartbeat(hb)

    # Recent restart -> silent
    assert daemon.wake_check() is False

    # Simulate 20-minute sleep gap with idle state -> silent by default (Phase 4)
    old = time.time() - 1200
    os.utime(hb, (old, old))
    assert daemon.wake_check() is False

    # Even if wake_notice=True, listener NEVER announces "I'm awake" without verified Muse check.
    bridge_env.store.update_settings({"wake_notice": True})
    assert daemon.wake_check() is False

    # Simulate 401 and 409 and 429 handling in poll_once
    bridge_env.transport.queue_response(
        "getUpdates", {"ok": False, "error_code": 401, "description": "Unauthorized"}
    )
    _, delay_401 = daemon.poll_once(notice_due=False)
    assert delay_401 == bridge_env.config.timing.auth_error_sleep_s

    bridge_env.transport.queue_response(
        "getUpdates", {"ok": False, "error_code": 409, "description": "Conflict"}
    )
    _, delay_409 = daemon.poll_once(notice_due=False)
    assert delay_409 == bridge_env.config.timing.conflict_error_sleep_s

    bridge_env.transport.queue_response(
        "getUpdates",
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 7},
        },
    )
    _, delay_429 = daemon.poll_once(notice_due=False)
    assert delay_429 == 7.0

    # Idle wake MUST remain silent (never send unsolicited "I'm awake" / "بیدارم").
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": []})
    next_due, err_delay = daemon.poll_once(notice_due=True)
    assert next_due is False
    assert err_delay == 0.0
    assert not any(
        "بیدارم" in str(p.get("text", "")) or "I'm awake" in str(p.get("text", ""))
        for m, p in bridge_env.transport.calls
        if m == "sendMessage"
    )


def test_cli_dispatch_core_commands(bridge_env: BridgeEnv, tmp_path: Path) -> None:
    parser = build_arg_parser(bridge_env.config.owner_id)
    gw = bridge_env.gateway

    # get-updates strictly forbidden
    res = dispatch_cli(gw, parser.parse_args(["get-updates"]))
    assert res["ok"] is False
    assert "FORBIDDEN" in res["description"]

    # secure-link rejects http, accepts https
    bad_sl = dispatch_cli(
        gw,
        parser.parse_args(
            [
                "secure-link",
                "--chat",
                str(bridge_env.config.owner_id),
                "--url",
                "http://bad",
                "--service",
                "X",
                "--provider",
                "x",
            ]
        ),
    )
    assert bad_sl["ok"] is False

    good_sl = dispatch_cli(
        gw,
        parser.parse_args(
            [
                "secure-link",
                "--chat",
                str(bridge_env.config.owner_id),
                "--url",
                "https://example.com/s",
                "--service",
                "X",
                "--provider",
                "x",
            ]
        ),
    )
    assert good_sl["ok"] is True

    # code sanitizes lang attribute
    exports_dir = bridge_env.store.paths.exports_dir
    exports_dir.mkdir(parents=True, exist_ok=True)
    code_file = exports_dir / "demo.py"
    code_file.write_text("print('hi')\n", encoding="utf-8")
    bridge_env.transport.clear()
    code_res = dispatch_cli(
        gw,
        parser.parse_args(
            [
                "code",
                "--chat",
                str(bridge_env.config.owner_id),
                "--path",
                str(code_file),
                "--lang",
                'py"x',
            ]
        ),
    )
    assert code_res["ok"] is True
    sent_text = [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert 'class="language-pyx"' in sent_text
