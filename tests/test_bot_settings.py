"""Tests for Bot API 10.5 BotFullInfo parsing and safe dry-run/apply setMySettings sync."""

from __future__ import annotations

import pytest
from telegram_bridge.domain.bot_settings import (
    BotFullInfo,
    sync_bot_settings,
    validate_desired_bot_settings,
)
from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
from telegram_bridge.errors import ValidationError
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, BridgeEnv


def test_bot_full_info_parses_105_and_legacy_payloads() -> None:
    # Bot API 10.5 BotFullInfo payload
    res_105 = {
        "ok": True,
        "result": {
            "id": FAKE_BOT_ID,
            "is_bot": True,
            "first_name": "Muse",
            "username": FAKE_BOT_USERNAME,
            "can_join_groups": True,
            "can_read_all_group_messages": False,
            "supports_inline_queries": True,
            "inline_query_placeholder": "Ask Muse...",
            "has_topics_enabled": True,
            "has_topic_sidebar": True,
            "allows_users_to_create_topics": False,
            "callback_query_mode": "default",
            "active_usernames": [FAKE_BOT_USERNAME],
        },
    }
    info = BotFullInfo.from_get_me(res_105)
    assert info.id == FAKE_BOT_ID
    assert info.username == FAKE_BOT_USERNAME
    assert info.has_topics_enabled is True
    assert info.has_topic_sidebar is True
    assert info.allows_users_to_create_topics is False
    assert info.inline_query_placeholder == "Ask Muse..."
    assert info.active_usernames == (FAKE_BOT_USERNAME,)

    # Legacy User payload (missing all 10.5 fields) parses cleanly without breaking
    res_legacy = {
        "ok": True,
        "result": {
            "id": FAKE_BOT_ID,
            "is_bot": True,
            "first_name": "Muse",
            "username": FAKE_BOT_USERNAME,
        },
    }
    legacy = BotFullInfo.from_get_me(res_legacy)
    assert legacy.id == FAKE_BOT_ID
    assert legacy.has_topics_enabled is None
    assert legacy.has_topic_sidebar is None
    assert legacy.callback_query_mode is None


def test_sync_bot_settings_dry_run_has_zero_side_effects(bridge_env: BridgeEnv) -> None:
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "getMe",
        {
            "ok": True,
            "result": {
                "id": FAKE_BOT_ID,
                "username": FAKE_BOT_USERNAME,
                "first_name": "Muse",
                "supports_inline_queries": False,
                "has_topics_enabled": False,
                "has_topic_sidebar": False,
                "can_read_all_group_messages": False,
            },
        },
    )
    out = sync_bot_settings(
        bridge_env.transport,
        {
            "supports_inline_queries": True,
            "has_topics_enabled": True,
            "can_read_all_group_messages": False,  # already matches -> not in diff
        },
    )
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["applied"] is False
    assert set(out["diff"].keys()) == {"supports_inline_queries", "has_topics_enabled"}
    # STRICT SAFETY CHECK: zero setMySettings calls on default dry-run
    assert [m for m, _ in bridge_env.transport.calls] == ["getMe"]


def test_sync_bot_settings_apply_sends_only_changed_safe_fields(bridge_env: BridgeEnv) -> None:
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "getMe",
        {
            "ok": True,
            "result": {
                "id": FAKE_BOT_ID,
                "username": FAKE_BOT_USERNAME,
                "first_name": "Muse",
                "supports_inline_queries": False,
                "has_topics_enabled": True,
            },
        },
    )
    out = sync_bot_settings(
        bridge_env.transport,
        {"supports_inline_queries": True, "has_topics_enabled": True},
        apply=True,
    )
    assert out["ok"] is True
    assert out["applied"] is True
    assert out["patch"] == {"supports_inline_queries": True}
    assert bridge_env.transport.calls[-1] == ("setMySettings", {"supports_inline_queries": True})

    # No-op apply when already matching makes zero setMySettings calls
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "getMe",
        {
            "ok": True,
            "result": {
                "id": FAKE_BOT_ID,
                "username": FAKE_BOT_USERNAME,
                "first_name": "Muse",
                "supports_inline_queries": True,
            },
        },
    )
    noop = sync_bot_settings(bridge_env.transport, {"supports_inline_queries": True}, apply=True)
    assert noop["unchanged"] is True
    assert [m for m, _ in bridge_env.transport.calls] == ["getMe"]


def test_callback_query_mode_and_unknown_settings_rejected(bridge_env: BridgeEnv) -> None:
    bridge_env.transport.clear()
    with pytest.raises(ValidationError, match="callback_query_mode"):
        sync_bot_settings(bridge_env.transport, {"callback_query_mode": "inline"}, apply=True)
    assert bridge_env.transport.calls == []

    with pytest.raises(ValidationError, match="unsupported"):
        validate_desired_bot_settings({"unknown_setting": True})


def test_cli_bot_settings_dry_run_and_group_privacy_mapping(bridge_env: BridgeEnv) -> None:
    parser = build_arg_parser(bridge_env.config.owner_id)
    args = parser.parse_args(
        ["bot-settings", "--inline", "true", "--group-privacy", "on", "--topics", "true"]
    )
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "getMe",
        {
            "ok": True,
            "result": {
                "id": FAKE_BOT_ID,
                "username": FAKE_BOT_USERNAME,
                "first_name": "Muse",
                "supports_inline_queries": False,
                "can_read_all_group_messages": True,
                "has_topics_enabled": False,
            },
        },
    )
    res = dispatch_cli(bridge_env.gateway, args)
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["diff"]["can_read_all_group_messages"]["desired"] is False
    assert [m for m, _ in bridge_env.transport.calls] == ["getMe"]
