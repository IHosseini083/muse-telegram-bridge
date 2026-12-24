"""Media and album upload helpers for TelegramGateway."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.errors import ErrorClass
from telegram_bridge.logging_utils import correlation_scope, get_logger, log_event
from telegram_bridge.presentation.html_render import html_split, strip_html, visible_len
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.gateway.media")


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
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.thinking = thinking
        self._resolve_thread = resolve_thread_fn
        self._send_text = send_text_fn
        self.secret_guard = secret_guard or thinking.streamer.secret_guard

    def _has_media_secret(self, caption: str | None, filenames: Sequence[str]) -> bool:
        if caption and (
            self.secret_guard.contains_secret(caption)
            or self.secret_guard.contains_secret(strip_html(caption))
        ):
            return True
        return any(self.secret_guard.contains_secret(name) for name in filenames if name)

    def _secret_blocked(self, surface: str) -> ApiResponse:
        log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=surface)
        return {
            "ok": False,
            "secret_blocked": True,
            "error_class": ErrorClass.FORBIDDEN.value,
            "description": "outbound content blocked by secret policy",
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
    ) -> ApiResponse:
        """Upload a photo, video, animation, or document with clean thinking cleanup."""
        task_id = task if task is not None else reply_to
        with correlation_scope(chat_id, task_id):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}

            fpath = Path(path)
            if self._has_media_secret(caption, (fpath.name,)):
                if not no_thinking:
                    th_state = self.thinking.consume_state(chat_id, task_id)
                    self.thinking.finalize_bubble(
                        chat_id, th_state, outcome="failed", reason="secret blocked"
                    )
                return self._secret_blocked(f"send_media:{kind}")

            method_map = {
                "photo": "sendPhoto",
                "video": "sendVideo",
                "animation": "sendAnimation",
                "document": "sendDocument",
            }
            if kind not in method_map:
                return {"ok": False, "description": f"unsupported media kind: {kind}"}
            method = method_map[kind]

            action = {
                "photo": "upload_photo",
                "video": "upload_video",
            }.get(kind, "upload_document")
            self.transport.call("sendChatAction", {"chat_id": chat_id, "action": action})

            if not no_thinking:
                th_state = self.thinking.consume_state(chat_id, task_id)
                self.thinking.finalize_bubble(chat_id, th_state, outcome="completed")

            extra: dict[str, Any] = {}
            overflow_caption: str | None = None
            if caption:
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
            if not bool(self.store.get_settings().get("notify_answers", True)):
                extra["disable_notification"] = True

            res = self.transport.upload_file(method, chat_id, kind, fpath, extra, no_log=no_log)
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
