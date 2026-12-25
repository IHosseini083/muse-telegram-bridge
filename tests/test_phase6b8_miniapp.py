"""Tests for Phase 6B-8 (Item 15): owner-only Mini App panel and probe-gated 10.5 widget."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.miniapp import verify_telegram_init_data
from telegram_bridge.domain.probe105 import run_probe_105
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.errors import SecurityError
from telegram_bridge.presentation.keyboards import build_keyboard, strip_keyboard_styles
from tests.conftest import FAKE_OWNER_ID, BridgeEnv

_FAKE_BOT_TOK = "123456:FAKE_" + "t" * 24
_FAKE_SECRET = "sk-proj-" + "m" * 32


def _sign_init_data(user_id: int, auth_date: int, bot_token: str = _FAKE_BOT_TOK) -> str:
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAEAA123",
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 900,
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
                "text": "panel",
            },
        },
    }


def test_verify_init_data_and_web_app_button_validation() -> None:
    now = 1_800_000_000
    good = _sign_init_data(FAKE_OWNER_ID, now - 10)
    verified = verify_telegram_init_data(good, _FAKE_BOT_TOK, FAKE_OWNER_ID, now=now)
    assert verified["user_id"] == FAKE_OWNER_ID

    with pytest.raises(SecurityError):
        verify_telegram_init_data(good + "tamper", _FAKE_BOT_TOK, FAKE_OWNER_ID, now=now)
    with pytest.raises(SecurityError):
        verify_telegram_init_data(
            _sign_init_data(FAKE_OWNER_ID, now - 600), _FAKE_BOT_TOK, FAKE_OWNER_ID, now=now
        )
    with pytest.raises(SecurityError):
        verify_telegram_init_data(
            _sign_init_data(FAKE_OWNER_ID, now + 300), _FAKE_BOT_TOK, FAKE_OWNER_ID, now=now
        )
    with pytest.raises(SecurityError):
        verify_telegram_init_data(
            _sign_init_data(FAKE_OWNER_ID + 1, now - 5), _FAKE_BOT_TOK, FAKE_OWNER_ID, now=now
        )

    kb = build_keyboard([[{"text": "Panel", "web_app": "https://panel.example.com/app"}]])
    assert kb["inline_keyboard"][0][0]["web_app"] == {"url": "https://panel.example.com/app"}
    stripped = strip_keyboard_styles(kb)
    assert stripped["inline_keyboard"][0][0]["web_app"] == {"url": "https://panel.example.com/app"}
    for bad in (
        "http://panel.example.com",
        "https://" + "user:pass" + "@" + "panel.example.com",
        "https://a b/",
    ):
        with pytest.raises(SecurityError):
            build_keyboard([[{"text": "Bad", "web_app": bad}]])


def test_miniapp_tab_probe_gate_and_widget_after_probe(
    bridge_env: BridgeEnv, tmp_path: Path
) -> None:
    bridge_env.daemon.language.set_mode("en")

    # Unconfigured Mini App shows honest hosting hint & NO web_app/widget button.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(1, "cb-ma", "panel:miniapp"))
    edited = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "TG_MINIAPP_URL" in edited["text"]
    assert "probe-gated" in edited["text"].lower()
    raw_kb = str(edited["reply_markup"])
    assert "web_app" not in raw_kb
    assert "panel:widget" not in raw_kb

    # Direct panel:widget callback refused with ZERO sendWidget API calls before probe.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-wg", "panel:widget"))
    assert all(m != "sendWidget" for m, _p in bridge_env.transport.calls)

    # Blocked in groups.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(3, "cb-grp-ma", "panel:miniapp", chat_id=-100777, chat_type="supergroup")
    )
    assert any(
        m == "answerCallbackQuery" and "private chat" in str(p.get("text") or "").lower()
        for m, p in bridge_env.transport.calls
    )

    # After run_probe_105(..., store=store) records html_widget passed, sendWidget works.
    bridge_env.transport.queue_response("sendWidget", {"ok": True, "result": {"message_id": 77}})
    run_probe_105(bridge_env.config, bridge_env.transport, store=bridge_env.store)
    bridge_env.transport.clear()
    res = bridge_env.daemon.commands.miniapp.send_panel_widget("en")
    assert res["ok"] is True
    assert any(m == "sendWidget" for m, _p in bridge_env.transport.calls)

    # Configured HTTPS miniapp_url exposes web_app launch button.
    cfg2 = BridgeConfig(
        owner_id=bridge_env.config.owner_id,
        bot_username=bridge_env.config.bot_username,
        bot_id=bridge_env.config.bot_id,
        timezone=bridge_env.config.timezone,
        state_dir=bridge_env.config.state_dir,
        miniapp_url="https://panel.example.com/bridge",
    )
    bridge_env.daemon.commands.miniapp.config = cfg2
    body, rows = bridge_env.daemon.commands.miniapp.render_miniapp_tab("en")
    assert "panel.example.com" in body
    assert any(b.get("web_app") == "https://panel.example.com/bridge" for r in rows for b in r)
    assert any(b.get("data") == "panel:widget" for r in rows for b in r)
    _ = tmp_path


def test_web_app_data_and_miniapp_cli(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_env.daemon.language.set_mode("en")
    before_quiet = bool(bridge_env.store.get_settings().get("quiet", False))

    # Valid owner web_app_data mutates allowlisted setting.
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 10,
            "message": {
                "message_id": 10,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "web_app_data": {"data": json.dumps({"action": "toggle_setting", "key": "quiet"})},
            },
        }
    )
    assert bool(bridge_env.store.get_settings().get("quiet")) is (not before_quiet)

    # Secret or disallowed key rejected; group web_app_data ignored.
    ok_bad, _ = bridge_env.daemon.commands.miniapp.handle_web_app_data(
        json.dumps({"action": "toggle_setting", "key": "owner_id"}), lang="en"
    )
    assert ok_bad is False
    ok_sec, _ = bridge_env.daemon.commands.miniapp.handle_web_app_data(
        json.dumps({"action": "toggle_setting", "key": _FAKE_SECRET}), lang="en"
    )
    assert ok_sec is False
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 11,
            "message": {
                "message_id": 11,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": -100777, "type": "supergroup"},
                "web_app_data": {"data": json.dumps({"action": "set_length", "value": "short"})},
            },
        }
    )
    assert bridge_env.transport.calls == []

    # CLI miniapp-state, miniapp-action, miniapp-export (including path fence).
    parser = build_arg_parser(bridge_env.config.owner_id)
    st_res = dispatch_cli(bridge_env.gateway, parser.parse_args(["miniapp-state"]))
    assert st_res["ok"] is True
    assert "widget_probe" in st_res["snapshot"]

    act_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["miniapp-action", "--json", json.dumps({"action": "set_length", "value": "short"})]
        ),
    )
    assert act_res["ok"] is True
    assert bridge_env.store.get_settings()["length"] == "short"

    out_path = bridge_env.config.state_dir / "exports" / "miniapp.html"
    exp_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["miniapp-export", "--out", str(out_path), "--lang", "en"]),
    )
    assert exp_res["ok"] is True
    assert out_path.is_file()
    assert (out_path.stat().st_mode & 0o777) == 0o600

    with pytest.raises(SecurityError):
        dispatch_cli(
            bridge_env.gateway,
            parser.parse_args(["miniapp-export", "--out", str(tmp_path / "escape.html")]),
        )

    # CLI miniapp-verify-init refuses unset env var honestly and verifies when provided.
    monkeypatch.delenv("TG_MINIAPP_BOT_TOKEN", raising=False)
    signed = _sign_init_data(FAKE_OWNER_ID, int(time.time()))
    unset_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["miniapp-verify-init", "--init-data", signed]),
    )
    assert unset_res["ok"] is False
    assert "TG_MINIAPP_BOT_TOKEN" in str(unset_res.get("description") or "")

    monkeypatch.setenv("TG_MINIAPP_BOT_TOKEN", _FAKE_BOT_TOK)
    ok_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["miniapp-verify-init", "--init-data", signed]),
    )
    assert ok_res["ok"] is True
    assert ok_res["verified"]["user_id"] == FAKE_OWNER_ID
