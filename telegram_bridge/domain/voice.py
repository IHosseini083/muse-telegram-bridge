"""End-to-end voice, audio, and video_note extraction, readiness check, and download."""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    DEFAULT_VOICE_LOCK,
    DEFAULT_VOICE_REPLY_MODE,
    VOICE_REPLY_MODES,
    BridgeConfig,
    is_voice_env_disabled,
    normalize_voice_reply_mode,
)
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.models import VoiceMeta
from telegram_bridge.state.locking import ensure_private_dir
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import TelegramTransport

_LOGGER = get_logger("telegram_bridge.voice")

VOICE_KINDS: tuple[str, ...] = ("voice", "audio", "video_note")

_DEFAULT_MIME_BY_KIND: dict[str, str] = {
    "voice": "audio/ogg",
    "audio": "audio/mpeg",
    "video_note": "video/mp4",
}

_EXT_BY_MIME: dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "video/mp4": ".mp4",
}

_EXT_BY_KIND: dict[str, str] = {
    "voice": ".ogg",
    "audio": ".mp3",
    "video_note": ".mp4",
}

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{2,5}$")


def is_forwarded_message(message: Mapping[str, Any]) -> bool:
    """Return True when a Telegram Message originated as a forwarded message."""
    return any(
        message.get(field) is not None
        for field in (
            "forward_origin",
            "forward_from",
            "forward_sender_name",
            "forward_from_chat",
            "forward_date",
        )
    )


def format_forward_origin(message: Mapping[str, Any]) -> str:
    """Extract a compact forward origin string covering modern and legacy fields."""
    if message.get("forward_origin"):
        return str(message["forward_origin"])[:200]
    if message.get("forward_sender_name"):
        return str(message["forward_sender_name"])[:200]
    ff = message.get("forward_from")
    if isinstance(ff, Mapping):
        name = str(ff.get("first_name") or ff.get("username") or ff.get("id") or "")
        if name:
            return name[:200]
    fc = message.get("forward_from_chat")
    if isinstance(fc, Mapping):
        title = str(fc.get("title") or fc.get("username") or fc.get("id") or "")
        if title:
            return title[:200]
    return ""


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _opt_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def extract_voice_media(
    message: Mapping[str, Any],
) -> tuple[str | None, VoiceMeta | None, bool]:
    """Extract normalized `voice` / `audio` / `video_note` metadata and forwarded flag."""
    forwarded = is_forwarded_message(message)
    for kind in VOICE_KINDS:
        raw = message.get(kind)
        if not isinstance(raw, Mapping):
            continue
        file_id = _opt_str(raw.get("file_id"))
        mime = _opt_str(raw.get("mime_type")) or _DEFAULT_MIME_BY_KIND.get(kind)
        meta: VoiceMeta = {
            "kind": kind,
            "mime_type": mime,
            "duration": _opt_int(raw.get("duration")),
            "file_size": _opt_int(raw.get("file_size")),
        }
        if file_id:
            meta["file_id"] = file_id
        uniq = _opt_str(raw.get("file_unique_id"))
        if uniq:
            meta["file_unique_id"] = uniq
        if kind == "audio":
            fname = _opt_str(raw.get("file_name"))
            if fname:
                meta["file_name"] = fname
            title = _opt_str(raw.get("title"))
            if title:
                meta["title"] = title
            performer = _opt_str(raw.get("performer"))
            if performer:
                meta["performer"] = performer
        if message.get("has_protected_content"):
            meta["download_error"] = "protected_content"
        elif not file_id:
            meta["download_error"] = "missing_file_id"
        return kind, meta, forwarded
    return None, None, forwarded


def choose_voice_extension(media: Mapping[str, Any]) -> str:
    """Pick a safe lowercase file extension from mime_type, file_name, or media kind."""
    kind = str(media.get("kind") or "voice")
    mime = str(media.get("mime_type") or "").split(";", 1)[0].strip().lower()
    if mime in _EXT_BY_MIME:
        return _EXT_BY_MIME[mime]
    fname = media.get("file_name")
    if isinstance(fname, str) and "." in fname:
        ext = os.path.splitext(fname)[1].lower()
        if _SAFE_EXT_RE.match(ext):
            return ext
    return _EXT_BY_KIND.get(kind, ".bin")


def check_voice_delivery_ready(
    config: BridgeConfig,
    store: StateStore,
    transport: TelegramTransport,
) -> tuple[bool, str]:
    """Verify whether voice delivery can actually download and store files right now."""
    _ = config
    if is_voice_env_disabled():
        return False, "env_disabled"
    if not callable(getattr(transport, "download_file", None)):
        return False, "transport_unavailable"
    voice_dir = store.paths.voice_dir
    probe_file = voice_dir / f".ready.{os.getpid()}.{uuid.uuid4().hex[:6]}"
    try:
        ensure_private_dir(voice_dir)
        probe_file.write_bytes(b"ok")
        probe_file.unlink(missing_ok=True)
    except OSError:
        with suppress(OSError):
            probe_file.unlink(missing_ok=True)
        return False, "storage_unwritable"
    return True, "ready"


def precheck_voice_media(config: BridgeConfig, media: VoiceMeta) -> str | None:
    """Run fast synchronous pre-checks before queueing or downloading voice media."""
    existing_err = media.get("download_error")
    if existing_err:
        return str(existing_err)
    file_id = media.get("file_id")
    if not isinstance(file_id, str) or not file_id:
        return "missing_file_id"
    file_size = media.get("file_size")
    if isinstance(file_size, int) and (
        file_size < 0 or file_size > config.limits.download_max_bytes
    ):
        return "file_too_large"
    duration = media.get("duration")
    if isinstance(duration, int) and duration > config.limits.voice_max_duration_s:
        return "duration_too_long"
    return None


def download_voice_media(
    config: BridgeConfig,
    store: StateStore,
    transport: TelegramTransport,
    chat_id: int | str,
    message_id: int | str | None,
    media: VoiceMeta,
    *,
    forwarded: bool = False,
) -> VoiceMeta:
    """Download an owner voice/audio/video_note file into `state/voice/` for transcription."""
    updated: VoiceMeta = dict(media)  # type: ignore[assignment]
    kind = str(updated.get("kind") or "voice")
    pre_err = precheck_voice_media(config, updated)
    if pre_err is not None:
        updated["download_error"] = pre_err
        log_event(
            _LOGGER,
            logging.WARNING,
            "voice_download_failed",
            kind=kind,
            forwarded=forwarded,
            reason=pre_err,
        )
        return updated

    file_id = str(updated["file_id"])
    ext = choose_voice_extension(updated)
    safe_chat = str(chat_id).replace(":", "_").replace("/", "_")
    safe_mid = str(message_id if message_id is not None else int(time.time()))
    out_path: Path = store.paths.voice_dir / f"{safe_chat}_{safe_mid}_{kind}{ext}"

    try:
        ensure_private_dir(store.paths.voice_dir)
        res = transport.download_file(file_id, out_path)
    except Exception as exc:
        err = scrub_secrets(f"{type(exc).__name__}: {exc}")[:120]
        updated["download_error"] = err
        log_event(
            _LOGGER,
            logging.WARNING,
            "voice_download_failed",
            kind=kind,
            forwarded=forwarded,
            error=err,
        )
        return updated

    if not res.get("ok"):
        err = scrub_secrets(str(res.get("description") or "download_failed"))[:120]
        updated["download_error"] = err
        log_event(
            _LOGGER,
            logging.WARNING,
            "voice_download_failed",
            kind=kind,
            forwarded=forwarded,
            error=err,
        )
        return updated

    final_path = str(res.get("path") or out_path)
    updated["local_path"] = final_path
    log_event(
        _LOGGER,
        logging.INFO,
        "voice_downloaded",
        kind=kind,
        forwarded=forwarded,
        bytes=res.get("bytes"),
    )
    return updated


def is_voice_locked(settings: Mapping[str, Any]) -> bool:
    """Return True when voice input/replies are locked by settings or TG_NO_VOICE=1."""
    return bool(settings.get("voice_lock", DEFAULT_VOICE_LOCK)) or is_voice_env_disabled()


def resolve_voice_reply_mode(
    settings: Mapping[str, Any],
    chat_id: int | str | None,
    *,
    owner_id: int | str,
) -> str:
    """Resolve effective voice reply mode (`off|auto|always`) honoring voice_lock."""
    if is_voice_locked(settings):
        return "off"
    raw_chats = settings.get("voice_reply_chats")
    if chat_id is not None and isinstance(raw_chats, Mapping):
        raw_override = raw_chats.get(str(chat_id))
        if isinstance(raw_override, str) and raw_override.strip().lower() in VOICE_REPLY_MODES:
            return normalize_voice_reply_mode(raw_override)
    if chat_id is None or str(chat_id) == str(owner_id):
        return normalize_voice_reply_mode(
            settings.get("voice_reply_mode", DEFAULT_VOICE_REPLY_MODE)
        )
    return "off"


def should_reply_with_voice(
    settings: Mapping[str, Any],
    chat_id: int | str | None,
    *,
    owner_id: int | str,
    inbound_is_voice: bool,
) -> bool:
    """Return True when the worker should synthesize and deliver a voice reply."""
    mode = resolve_voice_reply_mode(settings, chat_id, owner_id=owner_id)
    if mode == "always":
        return True
    if mode == "auto":
        return bool(inbound_is_voice)
    return False
