"""Media and album upload helpers for TelegramGateway."""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.muse_continuity import extract_file_id
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.voice import is_voice_locked
from telegram_bridge.errors import ErrorClass
from telegram_bridge.logging_utils import correlation_scope, get_logger, log_event
from telegram_bridge.presentation.html_render import html_split, strip_html, visible_len
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.gateway.media")


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def probe_audio_duration(path: Path) -> int | None:
    """Probe audio duration in seconds using ffprobe if installed (with `--` guard)."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 - resolved binary, list args, no shell
            [
                ffprobe_bin,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "--",
                str(path.resolve()),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        info = json.loads(proc.stdout)
        fmt = info.get("format") if isinstance(info, dict) else {}
        if isinstance(fmt, dict) and fmt.get("duration") is not None:
            dur = int(float(fmt["duration"]))
            return dur if dur > 0 else None
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        pass
    return None


def probe_video_metadata(path: Path) -> dict[str, int]:
    """Probe video dimensions and duration using ffprobe if installed."""
    meta: dict[str, int] = {}
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return meta
    try:
        proc = subprocess.run(  # noqa: S603 - resolved binary, list args, no shell
            [
                ffprobe_bin,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                "--",
                str(path.resolve()),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return meta
        info = json.loads(proc.stdout)
        raw_streams = info.get("streams") if isinstance(info, dict) else None
        streams: list[Any] = raw_streams if isinstance(raw_streams, list) else []
        vstream = next(
            (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
            {},
        )
        if isinstance(vstream.get("width"), int):
            meta["width"] = int(vstream["width"])
        if isinstance(vstream.get("height"), int):
            meta["height"] = int(vstream["height"])
        fmt = info.get("format") if isinstance(info, dict) else {}
        if isinstance(fmt, dict) and fmt.get("duration") is not None:
            meta["duration"] = int(float(fmt["duration"]))
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        pass
    return meta


class GatewayMedia:
    """Handles single media uploads and multi-item album uploads with clean finish."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        thinking: ThinkingManager,
        *,
        resolve_thread_fn: Callable[[int | str, int | str | None, int | str | None], int | None],
        send_text_fn: Callable[..., ApiResponse],
        secret_guard: SecretGuard | None = None,
        record_provenance_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.thinking = thinking
        self._resolve_thread = resolve_thread_fn
        self._send_text = send_text_fn
        self.secret_guard = secret_guard or thinking.streamer.secret_guard
        self._record_provenance = record_provenance_fn

    def _has_media_secret(
        self,
        caption: str | None,
        filenames: Sequence[str],
        *,
        extra_texts: Sequence[str | None] = (),
    ) -> bool:
        if caption and (
            self.secret_guard.contains_secret(caption)
            or self.secret_guard.contains_secret(strip_html(caption))
        ):
            return True
        if any(self.secret_guard.contains_secret(name) for name in filenames if name):
            return True
        return any(self.secret_guard.contains_secret(val) for val in extra_texts if val)

    def _secret_blocked(self, surface: str) -> ApiResponse:
        log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=surface)
        return {
            "ok": False,
            "secret_blocked": True,
            "error_class": ErrorClass.FORBIDDEN.value,
            "description": "outbound content blocked by secret policy",
        }

    def _voice_locked_blocked(
        self, chat_id: int | str, task_id: int | str | None, *, no_thinking: bool
    ) -> ApiResponse:
        if not no_thinking:
            th_state = self.thinking.consume_state(chat_id, task_id)
            self.thinking.finalize_bubble(
                chat_id, th_state, outcome="failed", reason="voice locked"
            )
        log_event(_LOGGER, logging.WARNING, "voice_reply_blocked", reason="voice_lock")
        return {
            "ok": False,
            "voice_locked": True,
            "error_class": ErrorClass.FORBIDDEN.value,
            "description": "voice replies blocked while voice_lock is enabled",
        }

    def send_media(
        self,
        chat_id: int | str,
        kind: str,
        path: str | Path,
        *,
        caption: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        spoiler: bool = False,
        above: bool = False,
        no_log: bool = False,
        task: int | str | None = None,
        no_thinking: bool = False,
        duration: int | None = None,
        performer: str | None = None,
        title: str | None = None,
        length: int | None = None,
        emoji: str | None = None,
        silent: bool = False,
    ) -> ApiResponse:
        """Upload media (photo/video/animation/document/voice/audio/video_note/sticker)."""
        task_id = task if task is not None else reply_to
        with correlation_scope(chat_id, task_id):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}

            method_map = {
                "photo": "sendPhoto",
                "video": "sendVideo",
                "animation": "sendAnimation",
                "document": "sendDocument",
                "voice": "sendVoice",
                "audio": "sendAudio",
                "video_note": "sendVideoNote",
                "sticker": "sendSticker",
            }
            if kind not in method_map:
                return {"ok": False, "description": f"unsupported media kind: {kind}"}

            settings = self.store.get_settings()
            if kind == "voice" and is_voice_locked(settings):
                return self._voice_locked_blocked(chat_id, task_id, no_thinking=no_thinking)

            fpath = Path(path)
            if self._has_media_secret(
                caption, (fpath.name,), extra_texts=(title, performer, emoji)
            ):
                if not no_thinking:
                    th_state = self.thinking.consume_state(chat_id, task_id)
                    self.thinking.finalize_bubble(
                        chat_id, th_state, outcome="failed", reason="secret blocked"
                    )
                return self._secret_blocked(f"send_media:{kind}")

            method = method_map[kind]
            action = {
                "photo": "upload_photo",
                "video": "upload_video",
                "voice": "record_voice",
                "audio": "upload_voice",
                "video_note": "upload_video_note",
                "sticker": "choose_sticker",
            }.get(kind, "upload_document")
            self.transport.call("sendChatAction", {"chat_id": chat_id, "action": action})

            if not no_thinking:
                th_state = self.thinking.consume_state(chat_id, task_id)
                self.thinking.finalize_bubble(chat_id, th_state, outcome="completed")

            extra: dict[str, Any] = {}
            if silent:
                extra["disable_notification"] = True
            overflow_caption: str | None = None
            supports_caption = kind in (
                "photo",
                "video",
                "animation",
                "document",
                "voice",
                "audio",
            )
            if caption and supports_caption:
                if visible_len(caption) > self.config.limits.caption_limit:
                    overflow_caption = caption
                    cap_chunks = html_split(caption, limit=self.config.limits.caption_limit)
                    extra["caption"] = cap_chunks[0] if cap_chunks else ""
                else:
                    extra["caption"] = caption
                extra["parse_mode"] = "HTML"

            if reply_to is not None:
                extra["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
            resolved_thread = self._resolve_thread(chat_id, thread, reply_to)
            if resolved_thread is not None:
                extra["message_thread_id"] = resolved_thread
            if spoiler and kind in ("photo", "video", "animation"):
                extra["has_spoiler"] = True
            if above and kind in ("photo", "video", "animation"):
                extra["show_caption_above_media"] = True

            if kind == "video":
                extra["supports_streaming"] = True
                extra.update(probe_video_metadata(fpath))
            elif kind == "voice":
                eff_dur = (
                    duration
                    if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0
                    else probe_audio_duration(fpath)
                )
                if eff_dur is not None:
                    extra["duration"] = eff_dur
            elif kind == "audio":
                eff_dur = (
                    duration
                    if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0
                    else probe_audio_duration(fpath)
                )
                if eff_dur is not None:
                    extra["duration"] = eff_dur
                if performer:
                    extra["performer"] = performer
                if title:
                    extra["title"] = title
            elif kind == "video_note":
                vmeta = probe_video_metadata(fpath)
                eff_dur = (
                    duration
                    if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0
                    else vmeta.get("duration")
                )
                if eff_dur is not None and eff_dur > 0:
                    extra["duration"] = eff_dur
                if isinstance(length, int) and not isinstance(length, bool) and length > 0:
                    extra["length"] = length
                elif vmeta.get("width") and vmeta.get("height"):
                    side = min(vmeta["width"], vmeta["height"])
                    if side > 0:
                        extra["length"] = side
            elif kind == "sticker" and emoji:
                extra["emoji"] = emoji

            if not bool(settings.get("notify_answers", True)):
                extra["disable_notification"] = True

            res = self.transport.upload_file(method, chat_id, kind, fpath, extra, no_log=no_log)
            if res.get("ok") and not no_log and self._record_provenance is not None:
                sent_fid = extract_file_id(res)
                if sent_fid:
                    self._record_provenance(
                        sent_fid,
                        source="worker",
                        workspace_path=fpath.name,
                        thread_id=resolved_thread,
                        name=title or fpath.name,
                    )
            log_event(
                _LOGGER,
                logging.INFO if res.get("ok") else logging.WARNING,
                "final_sent",
                mode=f"media:{kind}",
                ok=bool(res.get("ok")),
                error_class=res.get("error_class"),
            )
            if res.get("ok") and overflow_caption:
                self._send_text(
                    chat_id,
                    overflow_caption,
                    reply_to=reply_to,
                    thread=resolved_thread,
                    no_log=no_log,
                    no_thinking=True,
                    no_timer=True,
                )
            return res

    def send_sticker(
        self,
        chat_id: int | str,
        *,
        path: str | Path | None = None,
        file_id: str | None = None,
        emoji: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Send a sticker by local file path or Telegram file_id (mutually exclusive)."""
        has_path = path is not None and str(path).strip() != ""
        has_fid = file_id is not None and str(file_id).strip() != ""
        if has_path == has_fid:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "provide exactly one of path or file_id",
            }
        if has_path and path is not None:
            return self.send_media(
                chat_id,
                "sticker",
                path,
                emoji=emoji,
                reply_to=reply_to,
                thread=thread,
                task=task,
                no_thinking=no_thinking,
                no_log=no_log,
            )
        task_id = task if task is not None else reply_to
        with correlation_scope(chat_id, task_id):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}
            fid = str(file_id).strip()
            if self._has_media_secret(None, (), extra_texts=(fid, emoji)):
                if not no_thinking:
                    th_state = self.thinking.consume_state(chat_id, task_id)
                    self.thinking.finalize_bubble(
                        chat_id, th_state, outcome="failed", reason="secret blocked"
                    )
                return self._secret_blocked("send_sticker")
            self.transport.call("sendChatAction", {"chat_id": chat_id, "action": "choose_sticker"})
            if not no_thinking:
                th_state = self.thinking.consume_state(chat_id, task_id)
                self.thinking.finalize_bubble(chat_id, th_state, outcome="completed")
            payload: dict[str, Any] = {"chat_id": chat_id, "sticker": fid}
            if emoji:
                payload["emoji"] = emoji
            if reply_to is not None:
                payload["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
            resolved_thread = self._resolve_thread(chat_id, thread, reply_to)
            if resolved_thread is not None:
                payload["message_thread_id"] = resolved_thread
            if not bool(self.store.get_settings().get("notify_answers", True)):
                payload["disable_notification"] = True
            res = self.transport.call("sendSticker", payload, no_log=no_log)
            log_event(
                _LOGGER,
                logging.INFO if res.get("ok") else logging.WARNING,
                "final_sent",
                mode="sticker",
                ok=bool(res.get("ok")),
                error_class=res.get("error_class"),
            )
            return res

    def send_location(
        self,
        chat_id: int | str,
        latitude: float,
        longitude: float,
        *,
        horizontal_accuracy: float | None = None,
        live_period: int | None = None,
        heading: int | None = None,
        proximity_alert_radius: int | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Validate coordinates/options and send a Telegram location message."""
        if (
            not _is_finite_number(latitude)
            or not (-90.0 <= float(latitude) <= 90.0)
            or not _is_finite_number(longitude)
            or not (-180.0 <= float(longitude) <= 180.0)
        ):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "invalid latitude/longitude bounds",
            }
        if horizontal_accuracy is not None and (
            not _is_finite_number(horizontal_accuracy)
            or not (0.0 <= float(horizontal_accuracy) <= 1500.0)
        ):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "horizontal_accuracy must be between 0 and 1500",
            }
        if live_period is not None and (
            isinstance(live_period, bool)
            or not isinstance(live_period, int)
            or not (60 <= live_period <= 86400)
        ):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "live_period must be between 60 and 86400",
            }
        if heading is not None and (
            isinstance(heading, bool) or not isinstance(heading, int) or not (1 <= heading <= 360)
        ):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "heading must be between 1 and 360",
            }
        if proximity_alert_radius is not None and (
            isinstance(proximity_alert_radius, bool)
            or not isinstance(proximity_alert_radius, int)
            or not (1 <= proximity_alert_radius <= 100000)
        ):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "proximity_alert_radius must be between 1 and 100000",
            }

        task_id = task if task is not None else reply_to
        with correlation_scope(chat_id, task_id):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}
            self.transport.call("sendChatAction", {"chat_id": chat_id, "action": "find_location"})
            if not no_thinking:
                th_state = self.thinking.consume_state(chat_id, task_id)
                self.thinking.finalize_bubble(chat_id, th_state, outcome="completed")
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "latitude": float(latitude),
                "longitude": float(longitude),
            }
            if horizontal_accuracy is not None:
                payload["horizontal_accuracy"] = float(horizontal_accuracy)
            if live_period is not None:
                payload["live_period"] = live_period
            if heading is not None:
                payload["heading"] = heading
            if proximity_alert_radius is not None:
                payload["proximity_alert_radius"] = proximity_alert_radius
            if reply_to is not None:
                payload["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
            resolved_thread = self._resolve_thread(chat_id, thread, reply_to)
            if resolved_thread is not None:
                payload["message_thread_id"] = resolved_thread
            if not bool(self.store.get_settings().get("notify_answers", True)):
                payload["disable_notification"] = True
            res = self.transport.call("sendLocation", payload, no_log=no_log)
            log_event(
                _LOGGER,
                logging.INFO if res.get("ok") else logging.WARNING,
                "final_sent",
                mode="location",
                ok=bool(res.get("ok")),
                error_class=res.get("error_class"),
            )
            return res

    def send_album(
        self,
        chat_id: int | str,
        paths: Sequence[str | Path],
        *,
        caption: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload up to 10 photos/videos as a Telegram media group."""
        with correlation_scope(chat_id, reply_to):
            if self.store.is_cancelled(chat_id, reply_to):
                return {"ok": False, "cancelled": True}

            capped_paths = [Path(p) for p in list(paths)[: self.config.limits.album_max_items]]
            if self._has_media_secret(caption, [p.name for p in capped_paths]):
                th_state = self.thinking.consume_state(chat_id, reply_to)
                self.thinking.finalize_bubble(
                    chat_id, th_state, outcome="failed", reason="secret blocked"
                )
                return self._secret_blocked("send_album")

            th_state = self.thinking.consume_state(chat_id, reply_to)
            self.thinking.finalize_bubble(chat_id, th_state, outcome="completed")

            media: list[dict[str, Any]] = []
            overflow_caption: str | None = None
            for idx, fpath in enumerate(capped_paths):
                ext = fpath.suffix.lower()
                kind = "video" if ext in (".mp4", ".mov") else "photo"
                item: dict[str, Any] = {"type": kind, "media": f"attach://f{idx}"}
                if idx == 0 and caption:
                    if visible_len(caption) > self.config.limits.caption_limit:
                        overflow_caption = caption
                        cap_chunks = html_split(caption, limit=self.config.limits.caption_limit)
                        item["caption"] = cap_chunks[0] if cap_chunks else ""
                    else:
                        item["caption"] = caption
                    item["parse_mode"] = "HTML"
                media.append(item)

            extra: dict[str, Any] = {}
            if reply_to is not None:
                extra["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
            resolved_thread = self._resolve_thread(chat_id, thread, reply_to)
            if resolved_thread is not None:
                extra["message_thread_id"] = resolved_thread
            if not bool(self.store.get_settings().get("notify_answers", True)):
                extra["disable_notification"] = True

            res = self.transport.upload_album(chat_id, media, capped_paths, extra, no_log=no_log)
            log_event(
                _LOGGER,
                logging.INFO if res.get("ok") else logging.WARNING,
                "final_sent",
                mode="album",
                items=len(capped_paths),
                ok=bool(res.get("ok")),
                error_class=res.get("error_class"),
            )
            if res.get("ok") and overflow_caption:
                self._send_text(
                    chat_id,
                    overflow_caption,
                    reply_to=reply_to,
                    thread=resolved_thread,
                    no_log=no_log,
                    no_thinking=True,
                    no_timer=True,
                )
            return res
