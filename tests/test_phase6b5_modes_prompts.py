"""Tests for Phase 6B-5 (Item 12): modes as experiences and saved prompt library."""

from __future__ import annotations

import time
from typing import Any

from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import t
from tests.conftest import FAKE_OWNER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "d" * 32


def _set_lang(env: BridgeEnv, lang: str) -> None:
    env.gateway.language.set_mode(lang)


def _msg_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
    **extra: Any,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": FAKE_OWNER_ID},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
        **extra,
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
                "text": "prompt",
            },
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [
        b["callback_data"]
        for row in markup.get("inline_keyboard", [])
        for b in row
        if "callback_data" in b
    ]


def _btn_urls(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["url"] for row in markup.get("inline_keyboard", []) for b in row if "url" in b]


def test_image_mode_picker_and_inline_options(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")

    # /image with no args shows style + size + cancel buttons.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(1, 1, "/image"))
    sent = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    datas = _cb_datas(sent)
    assert "mode:img:style:art" in datas
    assert "mode:img:size:16:9" in datas
    assert "mode:cancel" in datas

    # Toggle style and size -> edits in place and persists on next text message.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-s1", "mode:img:style:art", message_id=501))
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-s2", "mode:img:size:16:9", message_id=501))
    items = bridge_env.daemon.router.dispatch(_msg_update(4, 2, "Neon city skyline"))
    assert items[0]["mode"] == "image"
    assert items[0]["mode_options"] == {"style": "art", "size": "16:9"}

    # Inline style:/size: tokens stripped into mode_options.
    inline_items = bridge_env.daemon.router.dispatch(
        _msg_update(5, 3, "/image style:photo size:9:16 sunset over sea")
    )
    assert inline_items[0]["text"] == "sunset over sea"
    assert inline_items[0]["mode_options"] == {"style": "photo", "size": "9:16"}


def test_search_source_cards_and_code_pin_cli(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    parser = build_arg_parser(FAKE_OWNER_ID)

    # /search and /code attach expected mode_options.
    s_items = bridge_env.daemon.router.dispatch(_msg_update(1, 1, "/search python asyncio"))
    assert s_items[0]["mode_options"] == {"format": "source_cards", "require_sources": True}
    c_items = bridge_env.daemon.router.dispatch(_msg_update(2, 2, "/code write parser"))
    assert c_items[0]["mode_options"] == {"pin_code_file": True}

    # search-result rejects http:// and secrets.
    bad_url = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "search-result",
                "--chat",
                str(FAKE_OWNER_ID),
                "--text",
                "Answer",
                "--source",
                "Insecure|http://example.com",
            ]
        ),
    )
    assert bad_url["ok"] is False

    bad_sec = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "search-result",
                "--chat",
                str(FAKE_OWNER_ID),
                "--text",
                _FAKE_SECRET,
            ]
        ),
    )
    assert bad_sec["ok"] is False and bad_sec.get("secret_blocked") is True

    # Valid search-result renders clickable HTML + validated HTTPS URL buttons.
    bridge_env.transport.clear()
    ok_sr = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "search-result",
                "--chat",
                str(FAKE_OWNER_ID),
                "--text",
                "Asyncio overview",
                "--source",
                "Python Docs|https://docs.python.org/3/library/asyncio.html",
            ]
        ),
    )
    assert ok_sr["ok"] is True
    sent_sr = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "docs.python.org" in sent_sr["text"]
    assert "https://docs.python.org/3/library/asyncio.html" in _btn_urls(sent_sr)

    # code --pin calls pinChatMessage in private owner chat and reports pinned honestly.
    code_dir = bridge_env.store.paths.exports_dir
    code_dir.mkdir(parents=True, exist_ok=True)
    snippet = code_dir / "demo.py"
    snippet.write_text("print('hi')\n", encoding="utf-8")
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("pinChatMessage", {"ok": True, "result": True})
    res_pin = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["code", "--chat", str(FAKE_OWNER_ID), "--path", str(snippet), "--pin"]),
    )
    assert res_pin["ok"] is True and res_pin["pinned"] is True
    assert any(m == "pinChatMessage" for m, _ in bridge_env.transport.calls)

    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "pinChatMessage", {"ok": False, "error_code": 400, "description": "no rights"}
    )
    res_nopin = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["code", "--chat", str(FAKE_OWNER_ID), "--path", str(snippet), "--pin"]),
    )
    assert res_nopin["ok"] is True and res_nopin["pinned"] is False


def test_summary_explicit_target(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    now = time.time()
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.history,
        [
            {"ts": now - 20, "role": "user", "text": "Topic msg 1", "thread": 42},
            {"ts": now - 10, "role": "assistant", "text": "Topic msg 2", "thread": 42},
        ],
    )

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(1, 1, "/summary", thread_id=42))
    sent = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "#42" in sent["text"]
    assert "2" in sent["text"]
    assert _cb_datas(sent) == ["sum:recent", "mode:cancel"]

    items = bridge_env.daemon.router.dispatch(_cb_update(2, "cb-sr", "sum:recent"))
    assert items[0]["mode"] == "summary"
    assert items[0]["mode_options"] == {"target": "recent", "thread_id": 42, "message_count": 2}

    rep_items = bridge_env.daemon.router.dispatch(
        _msg_update(3, 3, "/summary", reply_to_message={"message_id": 77, "text": "Long article"})
    )
    assert rep_items[0]["mode_options"] == {"target": "reply", "target_message_id": 77}


def test_prompts_folders_tags_search_edit_shortcuts_and_security(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")

    # Reserved shortcut and secrets rejected.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(1, 1, "/save Bad @status | Check status"))
    assert bridge_env.store.read_list(bridge_env.store.paths.prompts) == []
    assert any(
        m == "sendMessage" and "reserved" in p["text"].lower()
        for m, p in bridge_env.transport.calls
    )

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(2, 2, f"/save Leak | {_FAKE_SECRET}"))
    assert bridge_env.store.read_list(bridge_env.store.paths.prompts) == []

    # Save enriched prompt + legacy prompt.
    bridge_env.store.update_list(
        bridge_env.store.paths.prompts,
        lambda _c: [{"name": "Legacy", "text": "Plain legacy text"}],
    )
    bridge_env.daemon.router.dispatch(
        _msg_update(3, 3, "/save [Work] Brief #email @br | Write 3 bullets")
    )
    prompts = bridge_env.store.read_list(bridge_env.store.paths.prompts)
    assert len(prompts) == 2
    assert prompts[1]["folder"] == "Work"
    assert prompts[1]["tags"] == ["email"]
    assert prompts[1]["shortcut"] == "br"

    # Search, folder, tag, and inline folder chip filtering.
    for cmd, expect_in, expect_out in (
        ("/prompts folder:Work", "Brief", "Legacy"),
        ("/prompts #email", "Brief", "Legacy"),
        ("/prompts legacy", "Legacy", "Brief"),
    ):
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_msg_update(10, 10, cmd))
        msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
        btn_texts = [
            str(b.get("text") or "")
            for row in (msg.get("reply_markup") or {}).get("inline_keyboard", [])
            for b in row
        ]
        assert expect_in in msg["text"] or any(expect_in in t_lbl for t_lbl in btn_texts)
        assert expect_out not in msg["text"] and all(expect_out not in t_lbl for t_lbl in btn_texts)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(11, "cb-prf", "prf:f:Work"))
    edited = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "Brief" in edited["text"]
    assert "prd:ask:1" in _cb_datas(edited)
    assert "pre:1" in _cb_datas(edited)

    # Command edit + interactive pre: edit.
    bridge_env.daemon.router.dispatch(_msg_update(12, 12, "/save edit Brief | Write 5 bullets"))
    assert (
        bridge_env.store.read_list(bridge_env.store.paths.prompts)[1]["text"] == "Write 5 bullets"
    )

    bridge_env.daemon.router.dispatch(_cb_update(13, "cb-pre", "pre:1"))
    bridge_env.daemon.router.dispatch(_msg_update(14, 14, "Write 4 concise bullets"))
    assert (
        bridge_env.store.read_list(bridge_env.store.paths.prompts)[1]["text"]
        == "Write 4 concise bullets"
    )

    # Private shortcut command works in private owner chat, NEVER in groups.
    bridge_env.transport.clear()
    sc_items = bridge_env.daemon.router.dispatch(_msg_update(15, 15, "/br Quarterly update"))
    assert len(sc_items) == 1
    assert "Write 4 concise bullets" in sc_items[0]["text"]
    assert "Quarterly update" in sc_items[0]["text"]

    group_id = -100777
    bridge_env.transport.clear()
    grp_items = bridge_env.daemon.router.dispatch(
        _msg_update(
            16,
            16,
            "/br@test_demo_bot leak",
            chat_id=group_id,
            chat_type="supergroup",
        )
    )
    assert grp_items == []
    assert not any(
        "Write 4 concise bullets" in str(p.get("text") or "") for _, p in bridge_env.transport.calls
    )

    # Malformed callbacks answered cleanly in both languages.
    for lang in ("fa", "en"):
        _set_lang(bridge_env, lang)
        for bad in ("mode:img:bad", "pre:999", "prf:bogus"):
            bridge_env.transport.clear()
            bridge_env.daemon.router.dispatch(_cb_update(20, f"cb-{lang}", bad))
            assert any(
                m == "sendMessage"
                and (
                    t("callback.stale", lang) in p["text"]
                    or t("prompts.missing", lang) in p["text"]
                )
                for m, p in bridge_env.transport.calls
            )
