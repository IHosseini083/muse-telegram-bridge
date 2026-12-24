"""Tests for Phase 6B-1: voice replies, per-chat voice mode, and outbound rich media."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import SEND_METHODS, normalize_voice_reply_mode
from telegram_bridge.domain.voice import (
    is_voice_locked,
    resolve_voice_reply_mode,
    should_reply_with_voice,
)
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.entrypoints.gateway_media import probe_audio_duration
from telegram_bridge.errors import ErrorClass
from telegram_bridge.presentation.i18n import t
from telegram_bridge.presentation.keyboards import build_settings_buttons, build_voice_buttons
from telegram_bridge.transport.client import (
    ALLOWED_API_METHODS,
    TelegramClient,
    validate_api_method_payload,
)
from tests.conftest import FAKE_OWNER_ID, FAKE_STRANGER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "z" * 32


class _DummyCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "99999:FAKE_SURROGATE_VALUE"

    def read_json_response(self, _response: Any) -> dict[str, Any]:
        return {"ok": True}


def _set_lang(env: BridgeEnv, lang: str) -> None:
    env.gateway.language.set_mode(lang)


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


def _cmd_update(update_id: int, message_id: int, text: str) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    return _msg_update(
        update_id,
        message_id,
        text=text,
        entities=[{"type": "bot_command", "offset": 0, "length": cmd_len}],
    )


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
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
                "chat": {"id": chat_id, "type": "private"},
                "text": "card",
            },
        },
    }


def _make_file(env: BridgeEnv, name: str, data: bytes = b"fake-bytes") -> Path:
    path = env.store.paths.voice_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]


def test_voice_lock_blocks_all_reply_surfaces(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_lang(bridge_env, "en")
    ogg = _make_file(bridge_env, "reply.ogg")
    parser = build_arg_parser(FAKE_OWNER_ID)

    # Default state: voice_lock=True
    assert is_voice_locked(bridge_env.store.get_settings()) is True

    # Prime a thinking bubble to prove voice-lock failure finalizes it cleanly.
    bridge_env.gateway.thinking.start(
        FAKE_OWNER_ID,
        77,
        lambda cid, txt, **_kw: bridge_env.transport.call(
            "sendMessage", {"chat_id": cid, "text": txt}
        ),
        lang="en",
    )
    bridge_env.transport.clear()
    res = bridge_env.gateway.send_voice(FAKE_OWNER_ID, ogg, task=77)
    assert res["ok"] is False and res["voice_locked"] is True
    assert res["error_class"] == ErrorClass.FORBIDDEN.value
    assert not any(m == "sendVoice" for m, _ in bridge_env.transport.calls)
    th_after = bridge_env.store.read_dict(bridge_env.store.paths.thinking)
    assert th_after[f"{FAKE_OWNER_ID}:77"]["done"] is True

    # CLI voice, /voice reply auto, voice:reply:always, set:val:voice_reply_mode:auto
    bridge_env.transport.clear()
    cli_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["voice", "--chat", str(FAKE_OWNER_ID), "--path", str(ogg)]),
    )
    assert cli_res["ok"] is False and cli_res["voice_locked"] is True
    vm_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["voice-mode", "--chat", str(FAKE_OWNER_ID), "--mode", "auto"]),
    )
    assert vm_res["ok"] is False and vm_res["voice_locked"] is True
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/voice reply auto"))
    assert any(
        m == "sendMessage" and t("voice.reply_locked", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-vr", "voice:reply:always"))
    assert any(
        m == "sendMessage" and t("voice.reply_locked", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-sv", "set:val:voice_reply_mode:auto"))
    assert any(
        m == "sendMessage" and t("voice.reply_locked", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )
    assert bridge_env.store.get_settings()["voice_reply_mode"] == "off"

    # /files resend of a voice item must also be blocked while locked.
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.sent_files,
        [{"ts": 1.0, "file_id": "v_fid_1", "kind": "voice", "name": "voice"}],
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(4, "cb-fr", "file:0"))
    assert not any(m == "sendVoice" for m, _ in bridge_env.transport.calls)
    assert any(
        m == "sendMessage" and t("voice.locked", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # TG_NO_VOICE=1 overrides even when voice_lock=False in settings.
    bridge_env.store.update_settings({"voice_lock": False})
    monkeypatch.setenv("TG_NO_VOICE", "1")
    bridge_env.transport.clear()
    env_res = bridge_env.gateway.send_voice(FAKE_OWNER_ID, ogg, no_thinking=True)
    assert env_res["ok"] is False and env_res["voice_locked"] is True
    assert not any(m == "sendVoice" for m, _ in bridge_env.transport.calls)


def test_per_chat_voice_reply_mode_and_stranger_rejection(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"voice_lock": False})
    allowed_grp = -100777
    bridge_env.store.allow_chat(allowed_grp, title="Lab", message_id=10)
    parser = build_arg_parser(FAKE_OWNER_ID)

    # Group defaults to off even if owner default is always.
    bridge_env.store.set_voice_reply_mode("always")
    s = bridge_env.store.get_settings()
    assert resolve_voice_reply_mode(s, FAKE_OWNER_ID, owner_id=FAKE_OWNER_ID) == "always"
    assert resolve_voice_reply_mode(s, allowed_grp, owner_id=FAKE_OWNER_ID) == "off"

    # /voice reply sets per-chat override and clears it cleanly.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, f"/voice reply {allowed_grp} auto"))
    assert (
        resolve_voice_reply_mode(
            bridge_env.store.get_settings(), allowed_grp, owner_id=FAKE_OWNER_ID
        )
        == "auto"
    )
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, f"/voice reply {allowed_grp} clear"))
    assert (
        resolve_voice_reply_mode(
            bridge_env.store.get_settings(), allowed_grp, owner_id=FAKE_OWNER_ID
        )
        == "off"
    )

    # Stranger chat rejected on both /voice reply and CLI voice-mode.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(3, 3, f"/voice reply {FAKE_STRANGER_ID} always"))
    assert any(
        m == "sendMessage" and t("voice.reply_chat_invalid", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )
    cli_bad = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["voice-mode", "--chat", str(FAKE_STRANGER_ID), "--mode", "always"]),
    )
    assert cli_bad["ok"] is False and cli_bad["error_class"] == ErrorClass.FORBIDDEN.value

    # Allowed group works via CLI voice-mode.
    cli_set = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["voice-mode", "--chat", str(allowed_grp), "--mode", "auto"]),
    )
    assert cli_set["ok"] is True and cli_set["effective_mode"] == "auto"
    cli_get = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["voice-mode", "--chat", str(allowed_grp)])
    )
    assert cli_get["ok"] is True and cli_get["stored_mode"] == "auto"

    # Normalizer edge cases.
    assert normalize_voice_reply_mode("mirror") == "auto"
    assert normalize_voice_reply_mode("on") == "always"
    assert normalize_voice_reply_mode("unknown") == "off"


def test_router_prefs_reply_with_voice_matrix(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"voice_lock": True})
    s_locked = bridge_env.store.get_settings()
    assert not should_reply_with_voice(
        s_locked, FAKE_OWNER_ID, owner_id=FAKE_OWNER_ID, inbound_is_voice=True
    )

    bridge_env.store.update_settings({"voice_lock": False})
    bridge_env.store.set_voice_reply_mode("off")
    assert not should_reply_with_voice(
        bridge_env.store.get_settings(),
        FAKE_OWNER_ID,
        owner_id=FAKE_OWNER_ID,
        inbound_is_voice=True,
    )

    bridge_env.store.set_voice_reply_mode("auto")
    s_auto = bridge_env.store.get_settings()
    assert not should_reply_with_voice(
        s_auto, FAKE_OWNER_ID, owner_id=FAKE_OWNER_ID, inbound_is_voice=False
    )
    assert should_reply_with_voice(
        s_auto, FAKE_OWNER_ID, owner_id=FAKE_OWNER_ID, inbound_is_voice=True
    )

    # Dispatch text vs voice via router + queue_items and inspect prefs.
    text_items = bridge_env.daemon.router.dispatch(_msg_update(1, 1, text="hello"))
    bridge_env.daemon.router.queue_items(text_items)
    assert text_items and text_items[0]["prefs"]["voice_reply_mode"] == "auto"
    assert text_items[0]["prefs"]["reply_with_voice"] is False

    voice_items = bridge_env.daemon.router.dispatch(
        _msg_update(2, 2, voice={"file_id": "fv1", "duration": 3, "mime_type": "audio/ogg"})
    )
    bridge_env.daemon.router.queue_items(voice_items)
    assert voice_items and voice_items[0]["prefs"]["reply_with_voice"] is True

    bridge_env.store.set_voice_reply_mode("always")
    always_items = bridge_env.daemon.router.dispatch(_msg_update(3, 3, text="hi"))
    bridge_env.daemon.router.queue_items(always_items)
    assert always_items and always_items[0]["prefs"]["reply_with_voice"] is True


def test_outbound_rich_media_happy_paths_and_validations(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"voice_lock": False})
    parser = build_arg_parser(FAKE_OWNER_ID)

    ogg = _make_file(bridge_env, "out.ogg")
    mp3 = _make_file(bridge_env, "track.mp3")
    note = _make_file(bridge_env, "circle.mp4")
    webp = _make_file(bridge_env, "stk.webp")

    # Voice happy path
    bridge_env.transport.clear()
    v_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["voice", "--chat", str(FAKE_OWNER_ID), "--path", str(ogg), "--duration", "9"]
        ),
    )
    assert v_res["ok"] is True
    assert any(
        m == "sendChatAction" and p["action"] == "record_voice"
        for m, p in bridge_env.transport.calls
    )
    assert any(
        m == "sendVoice" and f == "voice" and fields.get("duration") == 9
        for m, _c, f, _p, fields in bridge_env.transport.uploads
    )

    # Audio happy path
    bridge_env.transport.clear()
    a_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "audio",
                "--chat",
                str(FAKE_OWNER_ID),
                "--path",
                str(mp3),
                "--title",
                "Brief",
                "--performer",
                "Buddy",
                "--duration",
                "42",
            ]
        ),
    )
    assert a_res["ok"] is True
    assert any(
        m == "sendChatAction" and p["action"] == "upload_voice"
        for m, p in bridge_env.transport.calls
    )
    assert any(
        m == "sendAudio"
        and f == "audio"
        and fields.get("title") == "Brief"
        and fields.get("performer") == "Buddy"
        for m, _c, f, _p, fields in bridge_env.transport.uploads
    )

    # Video note probes duration & square length when not provided.
    monkeypatch.setattr(
        "telegram_bridge.entrypoints.gateway_media.probe_video_metadata",
        lambda _p: {"width": 480, "height": 360, "duration": 15},
    )
    bridge_env.transport.clear()
    vn_res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["video-note", "--chat", str(FAKE_OWNER_ID), "--path", str(note)]),
    )
    assert vn_res["ok"] is True
    assert any(
        m == "sendChatAction" and p["action"] == "upload_video_note"
        for m, p in bridge_env.transport.calls
    )
    assert any(
        m == "sendVideoNote"
        and f == "video_note"
        and fields.get("duration") == 15
        and fields.get("length") == 360
        for m, _c, f, _p, fields in bridge_env.transport.uploads
    )

    # Sticker: mutually exclusive path / file_id, plus both valid modes.
    bad_both = bridge_env.gateway.send_sticker(FAKE_OWNER_ID, path=webp, file_id="fid_1")
    bad_none = bridge_env.gateway.send_sticker(FAKE_OWNER_ID)
    assert bad_both["ok"] is False and bad_both["error_class"] == ErrorClass.USER_INPUT.value
    assert bad_none["ok"] is False and bad_none["error_class"] == ErrorClass.USER_INPUT.value

    bridge_env.transport.clear()
    s_fid = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["sticker", "--chat", str(FAKE_OWNER_ID), "--file-id", "stk_fid_1", "--emoji", "👍"]
        ),
    )
    assert s_fid["ok"] is True
    assert any(
        m == "sendSticker" and p.get("sticker") == "stk_fid_1" and p.get("emoji") == "👍"
        for m, p in bridge_env.transport.calls
    )

    bridge_env.transport.clear()
    s_path = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["sticker", "--chat", str(FAKE_OWNER_ID), "--path", str(webp)]),
    )
    assert s_path["ok"] is True
    assert any(
        m == "sendSticker" and f == "sticker" for m, _c, f, _p, _fl in bridge_env.transport.uploads
    )

    # Location: happy path + strict bounds/NaN/bool rejection before API call.
    bridge_env.transport.clear()
    loc_ok = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "location",
                "--chat",
                str(FAKE_OWNER_ID),
                "--lat",
                "35.6892",
                "--lon",
                "51.3890",
                "--accuracy",
                "25.5",
                "--heading",
                "180",
            ]
        ),
    )
    assert loc_ok["ok"] is True
    assert any(
        m == "sendChatAction" and p["action"] == "find_location"
        for m, p in bridge_env.transport.calls
    )
    assert any(
        m == "sendLocation" and p.get("latitude") == pytest.approx(35.6892)
        for m, p in bridge_env.transport.calls
    )

    bridge_env.transport.clear()
    for lat, lon in ((91.0, 0.0), (0.0, 181.0), (math.nan, 0.0)):
        bad_loc = bridge_env.gateway.send_location(FAKE_OWNER_ID, lat, lon)
        assert bad_loc["ok"] is False and bad_loc["error_class"] == ErrorClass.USER_INPUT.value
    assert bridge_env.gateway.send_location(FAKE_OWNER_ID, True, 0.0)["ok"] is False  # type: ignore[arg-type]
    assert bridge_env.transport.calls == []


def test_probe_audio_duration_uses_double_dash_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dash_file = tmp_path / "-evil-option.ogg"
    dash_file.write_bytes(b"ogg")
    captured: list[str] = []

    def _fake_which(name: str) -> str | None:
        return "/usr/bin/ffprobe" if name == "ffprobe" else None

    def _fake_run(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured.extend(args)
        return subprocess.CompletedProcess(
            args, 0, stdout=json.dumps({"format": {"duration": "12.7"}}), stderr=""
        )

    monkeypatch.setattr("telegram_bridge.entrypoints.gateway_media.shutil.which", _fake_which)
    monkeypatch.setattr("telegram_bridge.entrypoints.gateway_media.subprocess.run", _fake_run)

    dur = probe_audio_duration(dash_file)
    assert dur == 12
    dd_idx = captured.index("--")
    assert captured[dd_idx + 1] == str(dash_file.resolve())


def test_security_fencing_secrets_and_transport_schemas(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"voice_lock": False})
    parser = build_arg_parser(FAKE_OWNER_ID)

    # CLI path fencing blocks sensitive targets and symlink escapes.
    evil_link = bridge_env.store.paths.voice_dir / "escape.ogg"
    evil_link.parent.mkdir(parents=True, exist_ok=True)
    evil_link.symlink_to("/etc/passwd")
    for cmd_args in (
        ["voice", "--chat", str(FAKE_OWNER_ID), "--path", "/etc/passwd"],
        ["audio", "--chat", str(FAKE_OWNER_ID), "--path", str(evil_link)],
        ["video-note", "--chat", str(FAKE_OWNER_ID), "--path", "/etc/passwd"],
        ["sticker", "--chat", str(FAKE_OWNER_ID), "--path", str(evil_link)],
    ):
        res = dispatch_cli(bridge_env.gateway, parser.parse_args(cmd_args))
        assert res["ok"] is False and res["error_class"] == ErrorClass.FORBIDDEN.value

    # Central secret guard blocks captions, audio metadata, sticker emoji/file_id, filenames.
    ogg = _make_file(bridge_env, "ok.ogg")
    secret_file = _make_file(bridge_env, f"{_FAKE_SECRET}.ogg")
    bridge_env.transport.clear()
    for resp in (
        bridge_env.gateway.send_voice(FAKE_OWNER_ID, ogg, caption=_FAKE_SECRET),
        bridge_env.gateway.send_voice(FAKE_OWNER_ID, secret_file),
        bridge_env.gateway.send_audio(FAKE_OWNER_ID, ogg, title=_FAKE_SECRET),
        bridge_env.gateway.send_audio(FAKE_OWNER_ID, ogg, performer=_FAKE_SECRET),
        bridge_env.gateway.send_sticker(FAKE_OWNER_ID, file_id=_FAKE_SECRET),
        bridge_env.gateway.send_sticker(FAKE_OWNER_ID, file_id="ok_fid", emoji=_FAKE_SECRET),
    ):
        assert resp["ok"] is False and resp.get("secret_blocked") is True
    assert bridge_env.transport.calls == []

    # All 5 new methods are in SEND_METHODS and ALLOWED_API_METHODS.
    for method in ("sendAudio", "sendVoice", "sendVideoNote", "sendSticker", "sendLocation"):
        assert method in SEND_METHODS
        assert method in ALLOWED_API_METHODS

    assert (
        validate_api_method_payload(
            "sendLocation", {"chat_id": FAKE_OWNER_ID, "latitude": 12.3, "longitude": 45.6}
        )
        is None
    )
    assert (
        validate_api_method_payload(
            "sendLocation", {"chat_id": FAKE_OWNER_ID, "latitude": True, "longitude": 0.0}
        )
        is not None
    )
    assert (
        validate_api_method_payload(
            "sendLocation", {"chat_id": FAKE_OWNER_ID, "latitude": math.nan, "longitude": 0.0}
        )
        is not None
    )


def test_sent_files_indexes_audio_voice_video_note_and_resends(bridge_env: BridgeEnv) -> None:
    client = TelegramClient(bridge_env.config, bridge_env.store, _DummyCreds())
    client._after(
        "sendAudio",
        {"chat_id": FAKE_OWNER_ID},
        {
            "ok": True,
            "result": {
                "message_id": 10,
                "audio": {"file_id": "a_fid", "title": "Track One", "file_size": 1234},
            },
        },
    )
    client._after(
        "sendVoice",
        {"chat_id": FAKE_OWNER_ID},
        {"ok": True, "result": {"message_id": 11, "voice": {"file_id": "v_fid", "file_size": 567}}},
    )
    client._after(
        "sendVideoNote",
        {"chat_id": FAKE_OWNER_ID},
        {"ok": True, "result": {"message_id": 12, "video_note": {"file_id": "vn_fid"}}},
    )
    indexed = bridge_env.store.read_jsonl(bridge_env.store.paths.sent_files)
    assert [(r["kind"], r["file_id"]) for r in indexed] == [
        ("audio", "a_fid"),
        ("voice", "v_fid"),
        ("video_note", "vn_fid"),
    ]
    assert indexed[0]["name"] == "Track One"

    # When unlocked, /files resends voice/audio/video_note via matching Bot API methods.
    bridge_env.store.update_settings({"voice_lock": False})
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(1, "cb-vn", "file:0"))
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-v", "file:1"))
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-a", "file:2"))
    methods = [m for m, _ in bridge_env.transport.calls]
    assert "sendVideoNote" in methods
    assert "sendVoice" in methods
    assert "sendAudio" in methods


def test_bilingual_fa_en_voice_and_settings_smoke(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"voice_lock": False})
    bridge_env.store.set_voice_reply_mode("auto")
    for lang in ("fa", "en"):
        _set_lang(bridge_env, lang)
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/voice"))
        msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
        assert t("voice.reply_mode.auto", lang) in msg["text"]
        assert "voice:reply:auto" in _cb_datas(msg)

        btns_unlocked = build_voice_buttons(False, lang, reply_mode="auto")
        assert len(btns_unlocked) == 2

        conv = build_settings_buttons(bridge_env.store.get_settings(), lang, section="conversation")
        assert any(b["data"] == "set:pick:voice_reply_mode" for row in conv for b in row)

    # Callback voice:reply:always updates mode and edits in place.
    _set_lang(bridge_env, "en")
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-va", "voice:reply:always", message_id=501))
    edited = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert t("voice.reply_mode.always", "en") in edited["text"]
    assert bridge_env.store.get_settings()["voice_reply_mode"] == "always"
