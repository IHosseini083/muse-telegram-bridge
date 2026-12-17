"""Tests for Bot API 10.5 UI polish (DisabledButton, CopyTextButton, fallback) and probe-105."""

from __future__ import annotations

import os
import zlib

import pytest
from telegram_bridge.domain.probe105 import (
    WIDGET_MAX_DATA_BYTES,
    WIDGET_MAX_RAW_BYTES,
    WIDGET_MAX_ZLIB_BYTES,
    run_probe_105,
    validate_widget_payload,
)
from telegram_bridge.errors import ValidationError
from telegram_bridge.presentation.keyboards import build_keyboard, strip_keyboard_styles
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, BridgeEnv


def test_disabled_button_and_copy_text_and_style_stripping() -> None:
    kb = build_keyboard(
        [
            [
                {"text": "📋 Copy", "copy": "hello-105"},
                {"text": "🔒 Locked", "disabled": True, "style": "primary"},
            ]
        ]
    )
    row = kb["inline_keyboard"][0]
    assert row[0] == {"text": "📋 Copy", "copy_text": {"text": "hello-105"}}
    assert row[1] == {"text": "🔒 Locked", "disabled": {}, "style": "primary"}

    # Stripping optional fields degrades DisabledButton cleanly to callback_data='noop'
    stripped = strip_keyboard_styles(kb)
    s_row = stripped["inline_keyboard"][0]
    assert s_row[0] == {"text": "📋 Copy", "copy_text": {"text": "hello-105"}}
    assert s_row[1] == {"text": "🔒 Locked", "callback_data": "noop"}


def test_widget_local_size_validation_enforces_32kb_4kb_zlib_1kb_utf8() -> None:
    ok_stats = validate_widget_payload("<b>ok</b>", chat_data='{"k":"مقدار"}')
    assert ok_stats["raw_bytes"] <= WIDGET_MAX_RAW_BYTES
    assert ok_stats["zlib_bytes"] <= WIDGET_MAX_ZLIB_BYTES
    assert ok_stats["chat_data_bytes"] <= WIDGET_MAX_DATA_BYTES

    # Raw HTML > 32,768 bytes rejected
    with pytest.raises(ValidationError, match="raw HTML"):
        validate_widget_payload("a" * (WIDGET_MAX_RAW_BYTES + 1))

    # High-entropy HTML <= 32,768 raw bytes but > 4,096 bytes after zlib level-9 rejected
    random_hex = os.urandom(5000).hex()  # 10000 raw bytes, poorly compressible (> 4096 zlib)
    assert len(random_hex.encode("utf-8")) < WIDGET_MAX_RAW_BYTES
    assert len(zlib.compress(random_hex.encode("utf-8"), 9)) > WIDGET_MAX_ZLIB_BYTES
    with pytest.raises(ValidationError, match="zlib-9"):
        validate_widget_payload(random_hex)

    # Persian UTF-8 (2 bytes/char): 520 Persian chars = 1,040 UTF-8 bytes > 1,024 limit
    persian_data = "س" * 520
    assert len(persian_data) < 1024
    assert len(persian_data.encode("utf-8")) > WIDGET_MAX_DATA_BYTES
    with pytest.raises(ValidationError, match="chat_data"):
        validate_widget_payload("<b>ok</b>", chat_data=persian_data)


def test_probe_105_is_outbound_only_never_polls_or_mutates_settings(
    bridge_env: BridgeEnv,
) -> None:
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "getMe",
        {
            "ok": True,
            "result": {
                "id": FAKE_BOT_ID,
                "username": FAKE_BOT_USERNAME,
                "first_name": "Muse",
                "has_topics_enabled": True,
            },
        },
    )
    out = run_probe_105(bridge_env.config, bridge_env.transport, keep_messages=False)
    assert out["ok"] is True
    called_methods = [m for m, _ in bridge_env.transport.calls]

    # Hard safety guarantees: NEVER calls getUpdates or setMySettings
    assert "getUpdates" not in called_methods
    assert "setMySettings" not in called_methods
    assert "sendRichMessage" in called_methods
    assert "sendRichMessageDraft" in called_methods
    assert "sendWidget" in called_methods
    # Cleans up probe messages by default
    assert "deleteMessage" in called_methods
    assert len(out["cleaned_up"]) > 0
