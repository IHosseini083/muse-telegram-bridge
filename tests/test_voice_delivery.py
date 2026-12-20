"""Tests for end-to-end voice/audio/video_note delivery, forwarded voice, and lock guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.domain.voice import extract_voice_media
from tests.conftest import FAKE_STRANGER_ID, BridgeEnv


def _owner_msg(env: BridgeEnv, mid: int = 10, **extra: Any) -> dict[str, Any]:
    owner = env.config.owner_id
    msg: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": owner},
        "chat": {"id": owner, "type": "private"},
        "text": "",
    }
    msg.update(extra)
    return {"update_id": mid, "message": msg}


def test_voice_audio_video_note_download_and_metadata_delivery(bridge_env: BridgeEnv) -> None:
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"voice_lock": False})

    # 1. voice message
    bridge_env.transport.clear()
    items = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=10,
            voice={
                "file_id": "voice_fid_1",
                "file_unique_id": "vuniq1",
                "mime_type": "audio/ogg",
                "duration": 7,
                "file_size": 12000,
            },
        )
    )
    assert len(items) == 1
    meta = items[0]["voice"]
    assert meta["file_id"] == "voice_fid_1"
    assert meta["mime_type"] == "audio/ogg"
    assert meta["duration"] == 7
    assert Path(meta["local_path"]).is_file()
    assert meta["local_path"].endswith(".ogg")
    assert items[0]["voice_media"]["local_path"] == meta["local_path"]
    assert len(bridge_env.transport.downloads) == 1

    # 2. audio message
    bridge_env.transport.clear()
    items_a = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=11,
            audio={
                "file_id": "audio_fid_1",
                "mime_type": "audio/mpeg",
                "duration": 42,
                "file_name": "memo.mp3",
                "title": "Note",
                "performer": "Owner",
            },
        )
    )
    assert len(items_a) == 1
    assert items_a[0]["audio"]["file_id"] == "audio_fid_1"
    assert items_a[0]["audio"]["duration"] == 42
    assert items_a[0]["audio"]["file_name"] == "memo.mp3"
    assert items_a[0]["audio"]["local_path"].endswith(".mp3")

    # 3. video_note message
    bridge_env.transport.clear()
    items_vn = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=12,
            video_note={"file_id": "vn_fid_1", "duration": 15, "file_size": 50000},
        )
    )
    assert len(items_vn) == 1
    assert items_vn[0]["video_note"]["file_id"] == "vn_fid_1"
    assert items_vn[0]["video_note"]["mime_type"] == "video/mp4"
    assert items_vn[0]["video_note"]["local_path"].endswith(".mp4")


def test_forwarded_voice_success_and_unavailable_cases(bridge_env: BridgeEnv) -> None:
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"voice_lock": False})

    # Forwarded voice (fetchable)
    bridge_env.transport.clear()
    items = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=20,
            voice={"file_id": "fwd_voice_1", "mime_type": "audio/ogg", "duration": 9},
            forward_origin={"type": "user", "sender_user": {"first_name": "Alice"}},
        )
    )
    assert len(items) == 1
    assert items[0]["forwarded_voice"] is True
    assert items[0]["voice"]["local_path"].endswith(".ogg")
    assert "Alice" in items[0]["forwarded_from"]

    # Forwarded protected voice (unfetchable) -> clear owner message, 0 downloads, 0 queued
    bridge_env.transport.clear()
    blocked = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=21,
            voice={"file_id": "fwd_prot_1", "mime_type": "audio/ogg", "duration": 5},
            forward_origin={"type": "channel", "title": "News"},
            has_protected_content=True,
        )
    )
    assert blocked == []
    assert bridge_env.transport.downloads == []
    msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["text"]
    assert "forwarded voice" in msg.lower()
    assert "protected_content" in msg

    # Oversized (>20 MB) voice -> clear owner failure, 0 downloads
    bridge_env.transport.clear()
    big = router.dispatch(
        _owner_msg(
            bridge_env,
            mid=22,
            voice={
                "file_id": "big_voice_1",
                "mime_type": "audio/ogg",
                "duration": 600,
                "file_size": 25 * 1024 * 1024,
            },
        )
    )
    assert big == []
    assert bridge_env.transport.downloads == []
    err_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["text"]
    assert "file_too_large" in err_msg

    # Download exception / failed transport -> clear owner failure
    orig_dl = bridge_env.transport.download_file

    def _fail_dl(_fid: str, _out: Path) -> dict[str, Any]:
        return {"ok": False, "description": "Bad Request: wrong file_id"}

    bridge_env.transport.download_file = _fail_dl  # type: ignore[method-assign]
    try:
        bridge_env.transport.clear()
        failed = router.dispatch(
            _owner_msg(
                bridge_env,
                mid=23,
                voice={"file_id": "bad_fid", "duration": 3},
                forward_sender_name="Legacy Sender",
            )
        )
        assert failed == []
        fail_txt = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["text"]
        assert "forwarded voice" in fail_txt.lower()
    finally:
        bridge_env.transport.download_file = orig_dl  # type: ignore[method-assign]


def test_voice_lock_toggle_checks_real_delivery_readiness(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")
    assert bridge_env.store.get_settings()["voice_lock"] is True

    # TG_NO_VOICE=1 -> refuses unlock and keeps voice_lock=True
    monkeypatch.setenv("TG_NO_VOICE", "1")
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(bridge_env, mid=30, text="/voice on"))
    assert bridge_env.store.get_settings()["voice_lock"] is True
    txt = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["text"]
    assert "could not unlock" in txt.lower()
    assert "env_disabled" in txt

    # Also refuses unlock via settings callback
    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 31,
            "callback_query": {
                "id": "cb_vl",
                "from": {"id": bridge_env.config.owner_id},
                "data": "set:voice_lock",
                "message": {
                    "message_id": 31,
                    "chat": {"id": bridge_env.config.owner_id, "type": "private"},
                },
            },
        }
    )
    assert bridge_env.store.get_settings()["voice_lock"] is True

    # Clear env override -> unlock succeeds
    monkeypatch.delenv("TG_NO_VOICE")
    bridge_env.transport.clear()
    router.dispatch(_owner_msg(bridge_env, mid=32, text="/voice on"))
    assert bridge_env.store.get_settings()["voice_lock"] is False
    ok_txt = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]["text"]
    assert "unlocked" in ok_txt.lower()

    # Reply voice metadata extraction sanity check
    kind, meta, fwd = extract_voice_media(
        {"voice": {"file_id": "v1", "duration": 2}, "forward_date": 1700000000}
    )
    assert kind == "voice" and meta is not None and fwd is True


def test_stranger_voice_dropped_even_when_voice_unlocked(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"voice_lock": False})
    router = bridge_env.daemon.router
    for idx, payload in enumerate(
        (
            {"voice": {"file_id": "sv1", "duration": 4}},
            {"audio": {"file_id": "sa1", "duration": 10}},
            {"video_note": {"file_id": "svn1", "duration": 5}},
            {
                "voice": {"file_id": "sfv1", "duration": 4},
                "forward_origin": {"type": "user", "date": 1700000000},
            },
        ),
        start=50,
    ):
        bridge_env.transport.clear()
        items = router.dispatch(
            {
                "update_id": idx,
                "message": {
                    "message_id": idx,
                    "from": {"id": FAKE_STRANGER_ID},
                    "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
                    **payload,
                },
            }
        )
        assert items == []
        assert bridge_env.transport.calls == []
        assert bridge_env.transport.downloads == []
