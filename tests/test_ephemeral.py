"""Tests for Bot API 10.5 Ephemeral Messages (callback/group scoped, SecretGuard, fallbacks)."""

from __future__ import annotations

import pytest
from tests.conftest import FAKE_STRANGER_ID, BridgeEnv


def test_callback_ephemeral_reply_and_replace_flag(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "sendMessage",
        {"ok": True, "result": {"message_id": 10, "ephemeral_message_id": 9001}},
    )
    res = bridge_env.gateway.ephemeral.send_callback_ephemeral(
        owner,
        "cbq_123",
        "<b>Done</b>",
        replace_callback_query_message=True,
    )
    assert res["ok"] is True
    assert res["ephemeral_message_id"] == 9001
    method, payload = bridge_env.transport.calls[-1]
    assert method == "sendMessage"
    assert payload["ephemeral_message_parameters"] == {
        "callback_query_id": "cbq_123",
        "replace_callback_query_message": True,
    }


def test_group_ephemeral_and_private_standalone_fallback(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    group_id = -100888
    bridge_env.store.allow_chat(group_id)

    # 1. Group owner-only ephemeral notice sends receiver_user_id = owner
    bridge_env.transport.clear()
    res_group = bridge_env.gateway.ephemeral.send_group_ephemeral(group_id, "Private group notice")
    assert res_group["ok"] is True
    _, p_group = bridge_env.transport.calls[-1]
    assert p_group["ephemeral_message_parameters"] == {"receiver_user_id": owner}

    # 2. Standalone private chat without callback_query_id does NOT assume ephemeral -> normal send
    bridge_env.transport.clear()
    res_priv = bridge_env.gateway.ephemeral.send_group_ephemeral(owner, "Private standalone notice")
    assert res_priv["ok"] is True
    _, p_priv = bridge_env.transport.calls[-1]
    assert "ephemeral_message_parameters" not in p_priv


def test_ephemeral_edit_delete_and_owner_only_firewall(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    group_id = -100888
    bridge_env.store.allow_chat(group_id)

    # Non-owner receiver_user_id MUST be refused with zero API calls
    bridge_env.transport.clear()
    denied = bridge_env.gateway.ephemeral.send_group_ephemeral(
        group_id, "Nope", receiver_user_id=FAKE_STRANGER_ID
    )
    assert denied["ok"] is False
    assert bridge_env.transport.calls == []

    # Edit & delete ephemeral messages use exact Bot API 10.5 method names and params
    res_edit = bridge_env.gateway.ephemeral.edit_ephemeral(group_id, 9001, "Updated text")
    assert res_edit["ok"] is True
    assert bridge_env.transport.calls[-1] == (
        "editEphemeralMessageText",
        {
            "chat_id": group_id,
            "receiver_user_id": owner,
            "ephemeral_message_id": 9001,
            "text": "Updated text",
            "parse_mode": "HTML",
        },
    )

    res_del = bridge_env.gateway.ephemeral.delete_ephemeral(group_id, 9001)
    assert res_del["ok"] is True
    assert bridge_env.transport.calls[-1] == (
        "deleteEphemeralMessage",
        {
            "chat_id": group_id,
            "receiver_user_id": owner,
            "ephemeral_message_id": 9001,
        },
    )


def test_ephemeral_secret_guard_rejection_fallback_and_feature_flags(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = bridge_env.config.owner_id
    group_id = -100888
    bridge_env.store.allow_chat(group_id)
    synthetic_token = "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"

    # SecretGuard runs before ephemeral send and edit -> zero API calls
    bridge_env.transport.clear()
    blocked_send = bridge_env.gateway.ephemeral.send_callback_ephemeral(
        owner, "cbq_1", f"secret {synthetic_token}"
    )
    blocked_edit = bridge_env.gateway.ephemeral.edit_ephemeral(
        group_id, 9001, f"secret {synthetic_token}"
    )
    assert blocked_send.get("secret_blocked") is True
    assert blocked_edit.get("secret_blocked") is True
    assert bridge_env.transport.calls == []

    # Telegram rejection falls back silently to normal sendMessage
    bridge_env.transport.queue_response(
        "sendMessage",
        {"ok": False, "error_code": 400, "description": "Bad Request: ephemeral not allowed"},
    )
    res_fb = bridge_env.gateway.ephemeral.send_callback_ephemeral(owner, "cbq_2", "Notice")
    assert res_fb["ok"] is True
    assert len(bridge_env.transport.calls) == 2
    assert "ephemeral_message_parameters" in bridge_env.transport.calls[0][1]
    assert "ephemeral_message_parameters" not in bridge_env.transport.calls[1][1]

    # settings.ephemeral=False and TG_NO_EPHEMERAL=1 -> zero ephemeral params
    bridge_env.store.update_settings({"ephemeral": False})
    bridge_env.transport.clear()
    bridge_env.gateway.ephemeral.send_callback_ephemeral(owner, "cbq_3", "Disabled setting")
    assert "ephemeral_message_parameters" not in bridge_env.transport.calls[-1][1]

    bridge_env.store.update_settings({"ephemeral": True})
    monkeypatch.setenv("TG_NO_EPHEMERAL", "1")
    bridge_env.transport.clear()
    bridge_env.gateway.ephemeral.send_group_ephemeral(group_id, "Disabled env")
    assert "ephemeral_message_parameters" not in bridge_env.transport.calls[-1][1]
