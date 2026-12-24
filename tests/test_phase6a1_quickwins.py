"""Tests for Phase 6A-1: PR #19 proxy pool, transcript echo, quick menus, /queue, wake batch."""

from __future__ import annotations

import base64
import dataclasses
import http.client
import json
import time
from typing import Any

import pytest
from telegram_bridge.entrypoints.gateway_cli import (
    _run_drain_inbox,
    build_arg_parser,
    dispatch_cli,
)
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.transport.client import _HTTPSConnectionPool
from tests.conftest import FAKE_OWNER_ID, BridgeEnv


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


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
    text: str = "menu",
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
                "text": text,
            },
        },
    }


def _buttons_data(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup")
    if not isinstance(markup, dict):
        return []
    rows = markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for row in rows:
        if isinstance(row, list):
            for btn in row:
                if isinstance(btn, dict) and isinstance(btn.get("callback_data"), str):
                    out.append(btn["callback_data"])
    return out


def _process(env: BridgeEnv, update: dict[str, Any]) -> None:
    items = env.daemon.router.dispatch(update)
    if items:
        env.daemon.router.queue_items(items)


# ---------------------------------------------------------------------------
# 1. PR #19 HTTPS proxy CONNECT tunnel regression tests
# ---------------------------------------------------------------------------


def test_pool_proxy_connect_no_auth_and_basic_auth_and_direct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, Any]] = []

    class _FakeHTTPSConn:
        def __init__(self, host: str, port: int = 443, timeout: float = 10.0, context: Any = None):
            rec: dict[str, Any] = {
                "host": host,
                "port": port,
                "timeout": timeout,
                "context": context,
                "tunnels": [],
            }
            self._rec = rec
            created.append(rec)

        def set_tunnel(
            self,
            host: str,
            port: int | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            self._rec["tunnels"].append((host, port, dict(headers or {})))

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeHTTPSConn)
    pool = _HTTPSConnectionPool()

    # Case A: https_proxy without credentials.
    monkeypatch.setenv("https_proxy", "http://proxy.example:8443")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    pool._new_conn("api.telegram.org", 443, 12.0)
    assert created[-1]["host"] == "proxy.example"
    assert created[-1]["port"] == 8443
    assert created[-1]["tunnels"] == [("api.telegram.org", 443, {})]

    # Case B: HTTPS_PROXY with percent-encoded user:pass and default port 3128.
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://user%2Bname:p%3Ass%21@proxy-host")
    pool._new_conn("api.telegram.org", 443, 15.0)
    assert created[-1]["host"] == "proxy-host"
    assert created[-1]["port"] == 3128
    expected_auth = "Basic " + base64.b64encode(b"user+name:p:ss!").decode()
    assert created[-1]["tunnels"] == [
        ("api.telegram.org", 443, {"Proxy-Authorization": expected_auth})
    ]

    # Case C: unset proxy connects directly with zero set_tunnel calls.
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    pool._new_conn("api.telegram.org", 443, 9.0)
    assert created[-1]["host"] == "api.telegram.org"
    assert created[-1]["port"] == 443
    assert created[-1]["tunnels"] == []


# ---------------------------------------------------------------------------
# 2. Quick Win 1: Voice transcript echo
# ---------------------------------------------------------------------------


def test_transcript_echo_and_cli_and_secret_block(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    env.gateway.language.set_mode("fa")

    # Empty text rejected.
    bad = env.gateway.send_transcript_echo(FAKE_OWNER_ID, "   ")
    assert bad["ok"] is False
    assert env.transport.calls == []

    # Secret blocked before any store write or API call.
    fake_secret = "sk-" + "a" * 24
    blocked = env.gateway.send_transcript_echo(FAKE_OWNER_ID, f"key is {fake_secret}")
    assert blocked["ok"] is False
    assert blocked.get("secret_blocked") is True
    assert env.transport.calls == []
    assert env.store.read_dict(env.store.paths.transcripts) == {}

    # Valid Persian echo with duration uses bidi_ltr("2:05") and 3 buttons.
    res = env.gateway.send_transcript_echo(FAKE_OWNER_ID, "سلام تست ویس", reply_to=44, duration=125)
    assert res["ok"] is True
    tid = str(res["transcript_id"])
    sent_method, sent_payload = env.transport.calls[-1]
    assert sent_method == "sendMessage"
    assert bidi_ltr("2:05") in sent_payload["text"]
    assert sent_payload["disable_notification"] is True
    assert _buttons_data(sent_payload) == [
        f"trn:sum:{tid}",
        f"trn:reply:{tid}",
        f"trn:save:{tid}",
    ]

    # CLI transcript subcommand works and records verified Muse activity.
    parser = build_arg_parser(FAKE_OWNER_ID)
    args = parser.parse_args(
        ["transcript", "--chat", str(FAKE_OWNER_ID), "--text", "CLI voice", "--duration", "42"]
    )
    cli_res = dispatch_cli(env.gateway, args)
    assert cli_res["ok"] is True
    assert env.store.read_muse_presence()["last_verified_source"] == "cli:transcript"
    assert env.transport.calls[-1][1]["disable_notification"] is True


def test_transcript_callbacks_group_fence_replay_and_expiry(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    group_id = -100777
    env.store.allow_chat(group_id, title="demo")

    # Group transcript omits Save button.
    grp_res = env.gateway.send_transcript_echo(group_id, "Group voice text", reply_to=10)
    assert grp_res["ok"] is True
    grp_tid = str(grp_res["transcript_id"])
    grp_btns = _buttons_data(env.transport.calls[-1][1])
    assert grp_btns == [f"trn:sum:{grp_tid}", f"trn:reply:{grp_tid}"]

    # Direct trn:save callback from group is blocked by private fence.
    env.transport.clear()
    _process(
        env, _cb_update(1, "cb1", f"trn:save:{grp_tid}", chat_id=group_id, chat_type="supergroup")
    )
    answers = [p for m, p in env.transport.calls if m == "answerCallbackQuery"]
    assert answers and answers[0].get("show_alert") is True
    assert env.store.read_list(env.store.paths.saved) == []

    # Cross-chat replay of private transcript is rejected as stale.
    priv_res = env.gateway.send_transcript_echo(FAKE_OWNER_ID, "Private voice text", reply_to=11)
    priv_tid = str(priv_res["transcript_id"])
    env.transport.clear()
    _process(
        env, _cb_update(2, "cb2", f"trn:sum:{priv_tid}", chat_id=group_id, chat_type="supergroup")
    )
    sent_texts = [p["text"] for m, p in env.transport.calls if m == "sendMessage"]
    assert any(t("callback.stale", env.gateway.language.resolve()) in s for s in sent_texts)
    assert not env.store.paths.inbox.exists() or env.store.paths.inbox.read_text() == ""

    # Private save, sum, and reply all work on the same transcript.
    env.transport.clear()
    _process(env, _cb_update(3, "cb3", f"trn:save:{priv_tid}"))
    saved = env.store.read_list(env.store.paths.saved)
    assert len(saved) == 1 and saved[0]["text"] == "Private voice text"

    _process(env, _cb_update(4, "cb4", f"trn:sum:{priv_tid}", message_id=601))
    _process(env, _cb_update(5, "cb5", f"trn:reply:{priv_tid}", message_id=602))
    queued, _ = env.store.list_queued_items()
    assert [q["transcript_action"] for q in queued] == ["summarize", "reply"]

    # Expired transcript returns callback.stale.
    def _expire(cur: dict[str, Any]) -> dict[str, Any]:
        return {
            **cur,
            priv_tid: {**cur[priv_tid], "ts": time.time() - env.config.timing.transcript_ttl_s - 5},
        }

    env.store.update_dict(env.store.paths.transcripts, _expire)
    env.transport.clear()
    _process(env, _cb_update(6, "cb6", f"trn:sum:{priv_tid}", message_id=603))
    sent_texts = [p["text"] for m, p in env.transport.calls if m == "sendMessage"]
    assert any(t("callback.stale", env.gateway.language.resolve()) in s for s in sent_texts)


# ---------------------------------------------------------------------------
# 3. Quick Win 2: Document and forwarded-message quick menus
# ---------------------------------------------------------------------------


def test_doc_and_forward_quick_menus_triggers_and_bypasses(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    # Captionless private document opens 6-button quick menu without queueing.
    _process(
        env,
        _msg_update(
            10,
            100,
            document={
                "file_id": "doc_1",
                "file_name": "report.pdf",
                "mime_type": "application/pdf",
            },
        ),
    )
    qm_sends = [p for m, p in env.transport.calls if m == "sendMessage"]
    assert len(qm_sends) == 1
    assert "report.pdf" in qm_sends[0]["text"]
    assert _buttons_data(qm_sends[0]) == [
        "qm:sum:100",
        "qm:ext:100",
        "qm:tr:100",
        "qm:save:100",
        "qm:send:100",
        "qm:no:100",
    ]
    assert env.store.list_queued_items()[0] == []

    # Captioned document bypasses menu and queues directly.
    env.transport.clear()
    _process(
        env,
        _msg_update(
            11,
            101,
            caption="Read this",
            document={"file_id": "doc_2", "file_name": "spec.pdf", "mime_type": "application/pdf"},
        ),
    )
    queued, _ = env.store.list_queued_items()
    assert len(queued) == 1 and queued[0]["message_id"] == 101

    # Standalone forwarded text opens 6-button menu with formatted sender origin.
    env.transport.clear()
    _process(
        env,
        _msg_update(
            12,
            102,
            text="Forwarded article text",
            forward_origin={"type": "user", "sender_user": {"first_name": "Alex"}},
        ),
    )
    qm_sends = [p for m, p in env.transport.calls if m == "sendMessage"]
    assert len(qm_sends) == 1
    assert "Alex" in qm_sends[0]["text"]
    assert _buttons_data(qm_sends[0]) == [
        "qm:sum:102",
        "qm:ext:102",
        "qm:tr:102",
        "qm:save:102",
        "qm:send:102",
        "qm:no:102",
    ]

    # Forwarded sticker (no text) bypasses quick menu and queues normally.
    env.store.clear_queued_items()
    env.transport.clear()
    _process(
        env,
        _msg_update(
            13,
            103,
            sticker={"emoji": "👍"},
            forward_origin={"type": "user", "sender_user": {"first_name": "Alex"}},
        ),
    )
    queued, _ = env.store.list_queued_items()
    assert len(queued) == 1 and queued[0]["message_id"] == 103

    # Group forwarded message bypasses quick menu.
    group_id = -100777
    env.store.allow_chat(group_id, title="demo")
    env.store.clear_queued_items()
    env.transport.clear()
    _process(
        env,
        _msg_update(
            14,
            104,
            chat_id=group_id,
            chat_type="supergroup",
            text=f"@{env.config.bot_username} note",
            forward_origin={"type": "user", "sender_user": {"first_name": "Alex"}},
        ),
    )
    queued, _ = env.store.list_queued_items()
    assert len(queued) == 1 and queued[0]["message_id"] == 104


def test_quick_menu_all_actions_replay_and_private_fence(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    group_id = -100777
    env.store.allow_chat(group_id, title="demo")

    # Group callback fenced.
    _process(env, _cb_update(20, "g1", "qm:sum:200", chat_id=group_id, chat_type="supergroup"))
    answers = [p for m, p in env.transport.calls if m == "answerCallbackQuery"]
    assert answers and answers[0].get("show_alert") is True

    # Test all 6 actions.
    cases = [
        ("sum", "summarize"),
        ("ext", "extract"),
        ("tr", "translate"),
        ("send", "send"),
        ("save", None),
        ("no", None),
    ]
    for idx, (act, expected_action) in enumerate(cases, start=1):
        mid = 200 + idx
        env.store.clear_queued_items()
        env.transport.clear()
        _process(
            env,
            _msg_update(
                30 + idx * 2,
                mid,
                text=f"Forwarded payload {idx}",
                forward_origin={"type": "user", "sender_user": {"first_name": "Sam"}},
            ),
        )
        _process(env, _cb_update(31 + idx * 2, f"c{idx}", f"qm:{act}:{mid}", message_id=900 + idx))
        queued, _ = env.store.list_queued_items()
        if expected_action is not None:
            assert len(queued) == 1
            assert queued[0]["quick_action"] == expected_action
            assert queued[0]["text"] == f"Forwarded payload {idx}"
            assert queued[0]["forwarded_from"] == "Sam"
        elif act == "save":
            assert queued == []
            assert any(
                "Forwarded payload" in s["text"] for s in env.store.read_list(env.store.paths.saved)
            )
        else:
            assert queued == []

        # Second tap on the same menu is stale (single-use pop).
        env.store.clear_queued_items()
        env.transport.clear()
        _process(env, _cb_update(100 + idx, f"dup{idx}", f"qm:sum:{mid}", message_id=900 + idx))
        assert env.store.list_queued_items()[0] == []
        edits = [p["text"] for m, p in env.transport.calls if m == "editMessageText"]
        assert any(t("callback.stale", env.gateway.language.resolve()) in e for e in edits)


def test_quick_menu_followup_attach_windows(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    # Implicit attach within 120s for document.
    _process(
        env,
        _msg_update(
            40,
            300,
            document={"file_id": "d_300", "file_name": "notes.txt", "mime_type": "text/plain"},
        ),
    )
    _process(env, _msg_update(41, 301, text="Summarize key points"))
    queued, _ = env.store.list_queued_items()
    assert len(queued) == 1
    assert queued[0]["quick_menu_attached"] is True
    assert queued[0]["reply_document"]["file_id"] == "d_300"

    # Past 120s: implicit does NOT attach, explicit reply at 300s (<600s) DOES attach.
    env.store.clear_queued_items()
    _process(
        env,
        _msg_update(
            42,
            302,
            text="Forwarded memo",
            forward_origin={"type": "user", "sender_user": {"first_name": "Dana"}},
        ),
    )
    env.store.update_dict(
        env.store.paths.quick_menu,
        lambda cur: {**cur, "302": {**cur["302"], "ts": time.time() - 300.0}},
    )
    _process(env, _msg_update(43, 303, text="Unrelated message"))
    q1, _ = env.store.list_queued_items()
    assert q1[0].get("quick_menu_attached") is not True

    env.store.clear_queued_items()
    _process(
        env,
        _msg_update(
            44,
            304,
            text="Translate this",
            reply_to_message={"message_id": 302},
        ),
    )
    q2, _ = env.store.list_queued_items()
    assert len(q2) == 1
    assert q2[0]["quick_menu_attached"] is True
    assert q2[0]["attached_forward_text"] == "Forwarded memo"
    assert q2[0]["forwarded_from"] == "Dana"

    # Past 600s: explicit reply does NOT attach.
    env.store.clear_queued_items()
    _process(
        env,
        _msg_update(
            45,
            305,
            text="Old forward",
            forward_origin={"type": "user", "sender_user": {"first_name": "Dana"}},
        ),
    )
    env.store.update_dict(
        env.store.paths.quick_menu,
        lambda cur: {**cur, "305": {**cur["305"], "ts": time.time() - 650.0}},
    )
    _process(env, _msg_update(46, 306, text="Too late", reply_to_message={"message_id": 305}))
    q3, _ = env.store.list_queued_items()
    assert q3[0].get("quick_menu_attached") is not True


# ---------------------------------------------------------------------------
# 4. Quick Win 3a: /queue, cancel, clear confirm, overflow promotion
# ---------------------------------------------------------------------------


def test_queue_command_cancel_overflow_promotion_and_clear(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    small_limits = dataclasses.replace(env.config.limits, inbox_max_items=2)
    env.store.config = dataclasses.replace(env.config, limits=small_limits)
    env.config = env.store.config
    env.daemon.commands.status_cmds.ctx.store = env.store

    # Enqueue 3 items (2 primary + 1 overflow).
    env.store.append_inbox_detailed(
        [
            {"chat_id": FAKE_OWNER_ID, "message_id": 1, "text": "first", "idempotency_key": "m:1"},
            {"chat_id": FAKE_OWNER_ID, "message_id": 2, "text": "second", "idempotency_key": "m:2"},
            {"chat_id": FAKE_OWNER_ID, "message_id": 3, "text": "third", "idempotency_key": "m:3"},
        ]
    )
    env.store.record_pending([f"{FAKE_OWNER_ID}:1", f"{FAKE_OWNER_ID}:2", f"{FAKE_OWNER_ID}:3"])
    env.daemon.thinking.start(FAKE_OWNER_ID, 1, env.daemon.commands.send_local, lang="en")

    # /queue is fenced in groups.
    group_id = -100777
    env.store.allow_chat(group_id, title="demo")
    env.transport.clear()
    cmd = f"/queue@{env.config.bot_username}"
    _process(
        env,
        _msg_update(
            50,
            400,
            chat_id=group_id,
            chat_type="supergroup",
            text=cmd,
            entities=[{"type": "bot_command", "offset": 0, "length": len(cmd)}],
        ),
    )
    assert any(
        t("security.private_only", env.gateway.language.resolve()) in p["text"]
        for m, p in env.transport.calls
        if m == "sendMessage"
    )
    env.transport.clear()
    _process(env, _cb_update(51, "qc_grp", "q:refresh", chat_id=group_id, chat_type="supergroup"))
    assert any(
        p.get("show_alert") is True for m, p in env.transport.calls if m == "answerCallbackQuery"
    )

    # Private /queue renders 3 items with short q:c:<token> buttons (<=64 bytes).
    env.transport.clear()
    _process(env, _msg_update(52, 401, text="/queue"))
    q_send = [p for m, p in env.transport.calls if m == "sendMessage"][-1]
    btns = _buttons_data(q_send)
    assert all(len(b.encode("utf-8")) <= 64 for b in btns)
    cancel_tok = f"q:c:{FAKE_OWNER_ID}:1"
    assert cancel_tok in btns

    # Long/missing message_id items also produce <=64-byte hash tokens.
    tok_hash = env.store.queued_item_token(
        {"chat_id": int("-100" + "9" * 12), "idempotency_key": "k" * 80}
    )
    assert tok_hash.startswith("h_") and len(f"q:c:{tok_hash}".encode()) <= 64

    # Cancel item 1 -> promotes overflow item 3, records cancel, finalizes bubble, clears pending.
    env.transport.clear()
    _process(env, _cb_update(53, "qc1", cancel_tok, message_id=700))
    items_after, ovf_after = env.store.list_queued_items()
    assert [i["message_id"] for i in items_after] == [2, 3]
    assert ovf_after == 0
    assert env.store.is_cancelled(FAKE_OWNER_ID, 1)
    assert f"{FAKE_OWNER_ID}:1" not in env.store.read_pending()

    # Second cancel on already-removed item shows already_drained cleanly.
    env.transport.clear()
    _process(env, _cb_update(54, "qc_dup", cancel_tok, message_id=700))
    edits = [p["text"] for m, p in env.transport.calls if m == "editMessageText"]
    assert any(t("queue.already_drained", env.gateway.language.resolve()) in e for e in edits)

    # Clear-all ask -> confirm -> clears all and pending.
    env.transport.clear()
    _process(env, _cb_update(55, "qa", "q:clear_ask", message_id=700))
    ask_payload = [p for m, p in env.transport.calls if m == "editMessageText"][-1]
    assert _buttons_data(ask_payload) == ["q:clear_ok", "q:refresh"]

    env.transport.clear()
    _process(env, _cb_update(56, "qok", "q:clear_ok", message_id=700))
    assert env.store.list_queued_items() == ([], 0)
    assert f"{FAKE_OWNER_ID}:2" not in env.store.read_pending()
    assert f"{FAKE_OWNER_ID}:3" not in env.store.read_pending()


# ---------------------------------------------------------------------------
# 5. Quick Win 3b: Honest asleep ack (normal, quiet, log, delayed tick)
# ---------------------------------------------------------------------------


def test_honest_asleep_ack_and_delayed_transition(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    env.gateway.language.set_mode("en")

    # Case 1: t=0 without asleep heartbeat -> no false asleep flicker or quiet ack.
    _process(env, _msg_update(60, 501, text="Hello 1"))
    sends = [p for m, p in env.transport.calls if m == "sendMessage"]
    assert len(sends) == 1
    assert t("status.phase.queued", "en") in sends[0]["text"]
    assert "cmd:queue" not in _buttons_data(sends[0])

    # Case 2: heartbeat in sleep_allowed -> immediate asleep bubble + [Stop, View queue].
    env.store.clear_queued_items()
    env.daemon.thinking.consume(FAKE_OWNER_ID, 501)
    env.store.clear_pending(FAKE_OWNER_ID, 501)
    env.store.update_dict(env.store.paths.heartbeat, lambda _c: {"state": "sleep_allowed"})
    env.transport.clear()
    _process(env, _msg_update(61, 502, text="Hello asleep"))
    sends = [p for m, p in env.transport.calls if m == "sendMessage"]
    assert len(sends) == 1
    assert t("status.phase.asleep_queued", "en") in sends[0]["text"]
    assert "cmd:queue" in _buttons_data(sends[0])

    # Subsequent tick while still unverified must NOT revert asleep_queued back to queued.
    env.transport.clear()
    env.daemon.thinking.tick(now=time.time() + 5.0)
    revert_edits = [
        p
        for m, p in env.transport.calls
        if m == "editMessageText" and t("status.phase.queued", "en") in p["text"]
    ]
    assert revert_edits == []

    # Quiet mode while known asleep emits ONE silent asleep ack (rate-limited).
    env.store.update_dict(env.store.paths.heartbeat, lambda _c: {"state": "sleep_allowed"})
    env.store.update_dict(env.store.paths.settings, lambda c: {**c, "status_verbosity": "quiet"})
    env.transport.clear()
    _process(env, _msg_update(62, 503, text="Quiet 1"))
    _process(env, _msg_update(63, 504, text="Quiet 2"))
    quiet_acks = [
        p
        for m, p in env.transport.calls
        if m == "sendMessage" and t("queue.asleep_ack", "en") in p["text"]
    ]
    assert len(quiet_acks) == 1
    assert quiet_acks[0]["disable_notification"] is True

    # drain-inbox --touch-muse-heartbeat clears asleep ack cooldown.
    _run_drain_inbox(
        env.store,
        non_blocking=False,
        lock_already_held=False,
        touch_muse_heartbeat=True,
    )
    assert "last_asleep_ack_ts" not in env.store.read_muse_presence()

    # Delayed asleep transition past wake_grace_s in thinking.tick() (quiet vs log).
    env.store.update_dict(env.store.paths.heartbeat, lambda _c: {"state": "awake"})
    env.store.update_dict(env.store.paths.muse_presence, lambda _c: {})
    env.store.paths.muse_heartbeat.unlink(missing_ok=True)
    env.store.append_inbox_detailed(
        [
            {
                "chat_id": FAKE_OWNER_ID,
                "message_id": 505,
                "text": "Delayed",
                "idempotency_key": "m:505",
            }
        ]
    )
    t0 = time.time() - 30.0
    env.transport.clear()
    env.daemon.thinking.start(FAKE_OWNER_ID, 505, env.daemon.commands.send_local, lang="en", now=t0)
    env.daemon.thinking.tick(now=t0 + env.config.timing.wake_grace_s + 5.0)
    delayed_acks = [
        p
        for m, p in env.transport.calls
        if m == "sendMessage" and t("queue.asleep_ack", "en") in p["text"]
    ]
    assert len(delayed_acks) == 1

    # Log verbosity stays completely silent.
    env.store.clear_asleep_ack()
    env.store.update_dict(env.store.paths.settings, lambda c: {**c, "status_verbosity": "log"})
    env.store.append_inbox_detailed(
        [
            {
                "chat_id": FAKE_OWNER_ID,
                "message_id": 506,
                "text": "Log only",
                "idempotency_key": "m:506",
            }
        ]
    )
    env.transport.clear()
    env.daemon.thinking.start(FAKE_OWNER_ID, 506, env.daemon.commands.send_local, lang="en", now=t0)
    env.daemon.thinking.tick(now=t0 + env.config.timing.wake_grace_s + 5.0)
    assert [p for m, p in env.transport.calls if m == "sendMessage"] == []


# ---------------------------------------------------------------------------
# 6. Quick Win 3c: Wake batching
# ---------------------------------------------------------------------------


def test_wake_batch_recording_and_silent_health_tick_flush(bridge_env: BridgeEnv) -> None:
    env = bridge_env
    env.gateway.language.set_mode("en")

    # 2 user messages + 1 resume while unverified -> wake_batch_count=2.
    env.store.append_inbox_detailed(
        [
            {"chat_id": FAKE_OWNER_ID, "message_id": 1, "text": "u1", "queued_while_asleep": True},
            {"chat_id": FAKE_OWNER_ID, "message_id": 2, "text": "u2", "queued_while_asleep": True},
            {"chat_id": FAKE_OWNER_ID, "type": "resume", "text": "internal"},
        ]
    )
    drain_res = _run_drain_inbox(
        env.store,
        non_blocking=False,
        lock_already_held=False,
        touch_muse_heartbeat=True,
    )
    assert drain_res["ok"] is True
    assert drain_res["wake_batch_count"] == 2
    assert env.store.read_muse_presence()["pending_wake_batch"]["count"] == 2

    # health_tick flushes ONE silent wake_batch notice; second tick sends zero duplicates.
    env.transport.clear()
    env.daemon.health_tick(now=time.time())
    batch_msgs = [
        p for m, p in env.transport.calls if m == "sendMessage" and "2 queued messages" in p["text"]
    ]
    assert len(batch_msgs) == 1
    assert batch_msgs[0]["disable_notification"] is True

    env.transport.clear()
    assert env.daemon.flush_wake_batch_notice(now=time.time()) is False
    assert env.transport.calls == []

    # 1 user message does NOT record wake batch.
    env.store.paths.muse_heartbeat.unlink(missing_ok=True)
    env.store.append_inbox_detailed([{"chat_id": FAKE_OWNER_ID, "message_id": 3, "text": "single"}])
    d_single = _run_drain_inbox(
        env.store, non_blocking=False, lock_already_held=False, touch_muse_heartbeat=False
    )
    assert "wake_batch_count" not in d_single
    assert "pending_wake_batch" not in env.store.read_muse_presence()

    # >=2 messages while already verified online (and not tagged asleep) do NOT record wake batch.
    env.store.record_muse_activity(source="cli:send", now=time.time())
    env.store.append_inbox_detailed(
        [
            {"chat_id": FAKE_OWNER_ID, "message_id": 4, "text": "online1"},
            {"chat_id": FAKE_OWNER_ID, "message_id": 5, "text": "online2"},
        ]
    )
    d_online = _run_drain_inbox(
        env.store, non_blocking=False, lock_already_held=False, touch_muse_heartbeat=False
    )
    assert "wake_batch_count" not in d_online
    assert "pending_wake_batch" not in env.store.read_muse_presence()
    # Sanity: JSON state stays readable.
    assert isinstance(json.loads(env.store.paths.muse_presence.read_text()), dict)
