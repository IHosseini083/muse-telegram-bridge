"""High-level Telegram gateway and CLI runner (`bin/tg.py`)."""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    MESSAGE_EFFECTS,
    BridgeConfig,
    is_rich_enabled,
    task_key,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.bot_settings import BotFullInfo, sync_bot_settings
from telegram_bridge.domain.ephemeral import EphemeralMessenger
from telegram_bridge.domain.language import LanguageService, detect_language
from telegram_bridge.domain.probe105 import run_probe_105
from telegram_bridge.domain.reminders import ReminderService, parse_when
from telegram_bridge.domain.security import (
    sanitize_code_lang,
    sanitize_temp_filename,
    validate_https_url,
)
from telegram_bridge.domain.streaming import derive_draft_id
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.errors import SecurityError, ValidationError
from telegram_bridge.presentation.html_render import (
    build_typewriter_frames,
    detect_code_extension,
    html_split,
    is_primarily_code_block,
    rich_to_basic,
    strip_html,
    visible_len,
)
from telegram_bridge.presentation.i18n import (
    BOT_PROFILE_BY_LOCALE,
    COMMANDS_BY_LOCALE,
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    bidi_ltr,
    t,
)
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.presentation.rich_render import (
    build_input_rich_message,
    build_rich_typewriter_frames,
    rich_to_plain_text,
    should_use_rich,
    split_rich_html,
)
from telegram_bridge.state.locking import set_private_mode
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient, is_quiet_time
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport


class TelegramGateway:
    """High-level Telegram operations used by Muse workers and local utilities."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        thinking: ThinkingManager | None = None,
        approvals: ApprovalService | None = None,
        reminders: ReminderService | None = None,
        language: LanguageService | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.thinking = thinking or ThinkingManager(config, store, transport, clock_fn=clock_fn)
        self.approvals = approvals or ApprovalService(config, store)
        self.reminders = reminders or ReminderService(config, store)
        self.language = language or LanguageService(store)
        self.ephemeral = EphemeralMessenger(
            config, store, transport, secret_guard=self.thinking.streamer.secret_guard
        )
        self._sleep = sleep_fn
        self._clock = clock_fn

    def _resolve_thread(
        self,
        chat_id: int | str,
        explicit_thread: int | str | None,
        reply_to: int | str | None,
    ) -> int | None:
        """Resolve private-chat topic thread; `--thread 0` forces main chat."""
        if str(chat_id) != str(self.config.owner_id):
            return None
        if explicit_thread is not None and str(explicit_thread) != "":
            try:
                val = int(explicit_thread)
                return None if val <= 0 else val
            except ValueError:
                return None
        env_thread = os.environ.get("TG_THREAD")
        if env_thread:
            try:
                val = int(env_thread)
                return None if val <= 0 else val
            except ValueError:
                pass
        return self.store.lookup_thread(reply_to)

    def send_text(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to: int | str | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        quote: str | None = None,
        silent: bool = False,
        preview: Mapping[str, Any] | None = None,
        effect: str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_timer: bool = False,
        keep_typing: bool = False,
        no_log: bool = False,
        long_mode: str = "auto",
        title: str | None = None,
        file_name: str | None = None,
        summary: str | None = None,
        actions: bool = False,
        suggest: Sequence[str] | None = None,
        rich: bool = False,
    ) -> ApiResponse:
        """Deliver an HTML message with auto-splitting, thinking cleanup, and clean finish."""
        task_id = task if task is not None else reply_to
        if self.store.is_cancelled(chat_id, task_id):
            return {"ok": False, "cancelled": True}

        user_settings = self.store.get_settings()
        raw_body = text

        bubble_id: int | None = None
        start_ts: float | None = None
        active_draft_id: int | None = None
        if not no_thinking:
            th_state = self.thinking.consume_state(chat_id, task_id)
            bubble_id = th_state.bubble_id
            start_ts = th_state.start_ts
            active_draft_id = th_state.draft_id
        elif task_id is not None:
            pending = self.store.read_pending()
            start_ts = pending.get(task_key(chat_id, task_id))

        ui_lang = self.language.resolve()
        if user_settings.get("timer") and not no_timer and start_ts is not None:
            elapsed = time.time() - start_ts
            if elapsed >= self.config.timing.timer_threshold_s:
                dur = int(elapsed)
                raw_body += t(
                    "timer.footer", ui_lang, duration=bidi_ltr(f"{dur // 60}:{dur % 60:02d}")
                )

        resolved_thread = self._resolve_thread(chat_id, thread, reply_to)

        extra_rows: list[list[dict[str, Any]]] = []
        if actions and reply_to is not None and user_settings.get("actions"):
            action_row: list[dict[str, Any]] = [
                {"text": t("action.regen", ui_lang), "data": f"act:regen:{reply_to}"},
                {"text": t("action.short", ui_lang), "data": f"act:short:{reply_to}"},
                {"text": t("action.long", ui_lang), "data": f"act:long:{reply_to}"},
                {"text": t("action.file", ui_lang), "data": f"act:file:{reply_to}"},
                {"text": t("action.save", ui_lang), "data": "save:0"},
            ]
            answer_lang = detect_language(strip_html(raw_body), ignore_commands=False)
            if answer_lang is not None and answer_lang != ui_lang:
                action_row.append(
                    {"text": t("action.translate", ui_lang), "data": f"act:tr:{reply_to}"}
                )
            extra_rows.append(action_row)
        if suggest and user_settings.get("suggest"):
            row: list[dict[str, Any]] = []
            new_entries: dict[str, dict[str, Any]] = {}
            now = time.time()
            for q in list(suggest)[:3]:
                sid = uuid.uuid4().hex[:8]
                new_entries[sid] = {"q": q, "ts": now}
                row.append({"text": q[:40], "data": f"sug:{sid}"})
            if new_entries:
                self.store.update_dict(
                    self.store.paths.suggestions,
                    lambda cur: {**cur, **new_entries},
                )
                extra_rows.append(row)

        # Bot API 10.5 Rich Messages: selectively used for structured/long rich answers.
        # Secret guard runs BEFORE any rich conversion; rejects/limit errors fall back cleanly.
        if (
            long_mode != "file"
            and is_rich_enabled(user_settings)
            and should_use_rich(raw_body, explicit=rich, limits=self.config.limits)
            and not self.thinking.streamer.secret_guard.contains_secret(
                rich_to_plain_text({"html": raw_body})
            )
        ):
            rich_res = self._try_send_rich(
                chat_id=chat_id,
                task_id=task_id,
                html_text=raw_body,
                ui_lang=ui_lang,
                reply_to=reply_to,
                quote=quote,
                buttons=buttons,
                extra_rows=extra_rows,
                silent=silent,
                effect=effect,
                resolved_thread=resolved_thread,
                bubble_id=bubble_id,
                active_draft_id=active_draft_id,
                user_settings=user_settings,
                no_log=no_log,
            )
            if rich_res is not None:
                if keep_typing and task_id is not None:
                    self.store.record_pending([task_key(chat_id, task_id)])
                return rich_res

        body = rich_to_basic(raw_body) if rich else raw_body

        chunks = html_split(body, limit=self.config.limits.text_limit)
        auto_file = long_mode == "auto" and (
            len(chunks) > self.config.limits.max_auto_chunks or is_primarily_code_block(body)
        )

        if long_mode == "file" or auto_file:
            self.thinking.cleanup_bubble(chat_id, bubble_id)
            return self._send_as_file(
                chat_id=chat_id,
                text=body,
                reply_to=reply_to,
                title=title,
                file_name=file_name,
                summary=summary,
                thread=resolved_thread,
                no_log=no_log,
            )

        # Multi-chunk answers cannot reuse the single thinking bubble; clean it up immediately.
        if bubble_id is not None and len(chunks) > 1:
            self.thinking.cleanup_bubble(chat_id, bubble_id)
            bubble_id = None

        # Single-part private-chat typewriter reveal (display-only; final sendMessage unchanged).
        if len(chunks) == 1 and bubble_id is None and not rich:
            cancelled = self._maybe_typewriter_reveal(
                chat_id=chat_id,
                task_id=task_id,
                chunk=chunks[0],
                draft_id=active_draft_id,
                thread_id=resolved_thread,
                silent=silent,
                user_settings=user_settings,
            )
            if cancelled:
                return {"ok": False, "cancelled": True}

        last: ApiResponse | None = None
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
            }
            if idx == 0 and reply_to is not None:
                rp: dict[str, Any] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
                if quote:
                    rp["quote"] = quote[: self.config.limits.quote_limit]
                payload["reply_parameters"] = rp
            if resolved_thread is not None:
                payload["message_thread_id"] = resolved_thread
            if silent:
                payload["disable_notification"] = True
            if preview is not None:
                payload["link_preview_options"] = dict(preview)
            if (
                effect
                and user_settings.get("effects")
                and str(chat_id) == str(self.config.owner_id)
                and idx == 0
            ):
                payload["message_effect_id"] = MESSAGE_EFFECTS.get(effect, effect)
            if idx == len(chunks) - 1:
                combined_rows = [list(r) for r in (buttons or [])] + extra_rows
                if combined_rows:
                    payload["reply_markup"] = build_keyboard(
                        combined_rows, limits=self.config.limits
                    )

            # Edit the fallback thinking bubble in place for single-chunk replies (clearing ⏹).
            if idx == 0 and bubble_id is not None and len(chunks) == 1:
                edit_payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "message_id": bubble_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "reply_markup": payload.get("reply_markup", build_keyboard([])),
                }
                res = self.transport.call("editMessageText", edit_payload, no_log=no_log)
                if res.get("ok"):
                    last = res
                    continue
                # If editing the bubble failed, clean up the bubble and send a normal message.
                self.thinking.cleanup_bubble(chat_id, bubble_id)

            res = self.transport.call("sendMessage", payload, no_log=no_log)
            if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
                payload.pop("parse_mode", None)
                payload["text"] = strip_html(chunk)
                res = self.transport.call("sendMessage", payload, no_log=no_log)
                res["fallback_plain"] = True
            if not res.get("ok") and "message_effect_id" in payload:
                payload.pop("message_effect_id", None)
                res = self.transport.call("sendMessage", payload, no_log=no_log)
            if (
                not res.get("ok")
                and "message_thread_id" in payload
                and "message thread not found" in str(res.get("description") or "").lower()
            ):
                payload.pop("message_thread_id", None)
                res = self.transport.call("sendMessage", payload, no_log=no_log)
            last = res
            if not res.get("ok"):
                break

        if keep_typing and task_id is not None:
            self.store.record_pending([task_key(chat_id, task_id)])

        return last or {"ok": False, "description": "no chunks"}

    def _try_send_rich(
        self,
        *,
        chat_id: int | str,
        task_id: int | str | None,
        html_text: str,
        ui_lang: str,
        reply_to: int | str | None,
        quote: str | None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None,
        extra_rows: list[list[dict[str, Any]]],
        silent: bool,
        effect: str | None,
        resolved_thread: int | None,
        bubble_id: int | None,
        active_draft_id: int | None,
        user_settings: Mapping[str, Any],
        no_log: bool,
    ) -> ApiResponse | None:
        """Attempt Bot API 10.5 `sendRichMessage` (with optional rich draft reveal)."""
        rich_chunks = split_rich_html(html_text, limits=self.config.limits)
        if not rich_chunks:
            return None

        rich_payloads: list[dict[str, Any]] = []
        for chunk in rich_chunks:
            try:
                rich_payloads.append(
                    build_input_rich_message(chunk, ui_lang=ui_lang, limits=self.config.limits)
                )
            except ValidationError:
                return None

        # Single-part private-chat rich draft streaming (reuses existing DraftRateLimiter).
        if len(rich_payloads) == 1 and bubble_id is None:
            cancelled = self._maybe_rich_typewriter_reveal(
                chat_id=chat_id,
                task_id=task_id,
                html_chunk=rich_chunks[0],
                ui_lang=ui_lang,
                draft_id=active_draft_id,
                thread_id=resolved_thread,
                silent=silent,
                user_settings=user_settings,
            )
            if cancelled:
                return {"ok": False, "cancelled": True}

        last: ApiResponse | None = None
        for idx, rich_msg in enumerate(rich_payloads):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "rich_message": rich_msg,
            }
            if idx == 0 and reply_to is not None:
                rp: dict[str, Any] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
                if quote:
                    rp["quote"] = quote[: self.config.limits.quote_limit]
                payload["reply_parameters"] = rp
            if resolved_thread is not None:
                payload["message_thread_id"] = resolved_thread
            if silent:
                payload["disable_notification"] = True
            if (
                effect
                and user_settings.get("effects")
                and str(chat_id) == str(self.config.owner_id)
                and idx == 0
            ):
                payload["message_effect_id"] = MESSAGE_EFFECTS.get(effect, effect)
            if idx == len(rich_payloads) - 1:
                combined_rows = [list(r) for r in (buttons or [])] + extra_rows
                if combined_rows:
                    payload["reply_markup"] = build_keyboard(
                        combined_rows, limits=self.config.limits
                    )

            res = self.transport.call("sendRichMessage", payload, no_log=no_log)
            if not res.get("ok") and "message_effect_id" in payload:
                payload.pop("message_effect_id", None)
                res = self.transport.call("sendRichMessage", payload, no_log=no_log)
            if (
                not res.get("ok")
                and "message_thread_id" in payload
                and "message thread not found" in str(res.get("description") or "").lower()
            ):
                payload.pop("message_thread_id", None)
                res = self.transport.call("sendRichMessage", payload, no_log=no_log)

            if not res.get("ok"):
                if idx == 0:
                    # First rich chunk rejected -> fall back silently to plain HTML delivery.
                    return None
                return res

            if idx == 0 and bubble_id is not None:
                self.thinking.cleanup_bubble(chat_id, bubble_id)
                bubble_id = None
            last = res

        return last

    def _maybe_rich_typewriter_reveal(
        self,
        *,
        chat_id: int | str,
        task_id: int | str | None,
        html_chunk: str,
        ui_lang: str,
        draft_id: int | None,
        thread_id: int | None,
        silent: bool,
        user_settings: Mapping[str, Any],
    ) -> bool:
        """Stream up to 3 rich draft frames via `sendRichMessageDraft` before `sendRichMessage`.

        Reuses the shared per-chat `DraftRateLimiter`, deterministic 32-bit `draft_id`,
        and cooperative cancel checks. Secret guard & quiet-hours run BEFORE framing.
        """
        streamer = self.thinking.streamer
        if not streamer.is_private_owner_chat(chat_id) or not streamer.is_rich_enabled():
            return False

        vis = visible_len(html_chunk)
        if not (
            self.config.limits.typewriter_min_chars <= vis <= self.config.limits.rich_max_chars
        ):
            return False

        # Secret guard and quiet-hours checks MUST run BEFORE rich framing or any draft call.
        if streamer.secret_guard.contains_secret(rich_to_plain_text({"html": html_chunk})):
            return False
        if silent or is_quiet_time(user_settings, default_tz=self.config.timezone):
            return False

        frames = build_rich_typewriter_frames(
            html_chunk,
            fractions=self.config.timing.typewriter_fractions,
            ui_lang=ui_lang,
            limits=self.config.limits,
        )
        if not frames:
            return False

        eff_draft_id = (
            draft_id
            if isinstance(draft_id, int) and draft_id > 0
            else derive_draft_id(
                chat_id,
                task_id if task_id is not None else int(self._clock()),
            )
        )
        reveal_start = self._clock()
        spacing = self.config.timing.typewriter_frame_interval_s
        max_total = self.config.timing.typewriter_max_total_s

        for idx, rich_frame in enumerate(frames):
            if self.store.is_cancelled(chat_id, task_id):
                return True
            if idx > 0:
                elapsed = self._clock() - reveal_start
                if elapsed + spacing > max_total:
                    break
                self._sleep(spacing)
                if self.store.is_cancelled(chat_id, task_id):
                    return True
            elif (self._clock() - reveal_start) >= max_total:
                break

            ok, res = streamer.send_rich_draft(
                chat_id,
                eff_draft_id,
                rich_frame,
                thread_id=thread_id,
                can_stop=True,
                now=self._clock(),
            )
            if not ok and not res.get("rate_limited"):
                # Rejection, 429, or transport error: stop rich drafting & deliver final reply now.
                break

        return self.store.is_cancelled(chat_id, task_id)

    def _maybe_typewriter_reveal(
        self,
        *,
        chat_id: int | str,
        task_id: int | str | None,
        chunk: str,
        draft_id: int | None,
        thread_id: int | None,
        silent: bool,
        user_settings: Mapping[str, Any],
    ) -> bool:
        """Stream 3 tag-balanced typewriter draft frames before the final sendMessage.

        Returns True ONLY if the task was cancelled mid-reveal (aborting final send).
        Any draft failure, rate limit, secret match, or quiet-hours gate aborts cleanly
        and returns False so the final sendMessage proceeds immediately without delay.
        """
        streamer = self.thinking.streamer
        if not streamer.is_private_owner_chat(chat_id) or not streamer.is_enabled():
            return False

        vis = visible_len(chunk)
        if not (
            self.config.limits.typewriter_min_chars
            <= vis
            <= self.config.limits.typewriter_max_chars
        ):
            return False

        # Secret guard and quiet-hours checks MUST run BEFORE frame slicing or any draft call.
        if streamer.secret_guard.contains_secret(strip_html(chunk)):
            return False
        if silent or is_quiet_time(user_settings, default_tz=self.config.timezone):
            return False

        frames = build_typewriter_frames(
            chunk,
            fractions=self.config.timing.typewriter_fractions,
        )
        if not frames:
            return False

        eff_draft_id = (
            draft_id
            if isinstance(draft_id, int) and draft_id > 0
            else derive_draft_id(
                chat_id,
                task_id if task_id is not None else int(self._clock()),
            )
        )
        reveal_start = self._clock()
        spacing = self.config.timing.typewriter_frame_interval_s
        max_total = self.config.timing.typewriter_max_total_s

        for idx, frame in enumerate(frames):
            if self.store.is_cancelled(chat_id, task_id):
                return True
            if idx > 0:
                elapsed = self._clock() - reveal_start
                if elapsed + spacing > max_total:
                    break
                self._sleep(spacing)
                if self.store.is_cancelled(chat_id, task_id):
                    return True
            elif (self._clock() - reveal_start) >= max_total:
                break

            ok, res = streamer.send_draft(
                chat_id,
                eff_draft_id,
                frame,
                thread_id=thread_id,
                can_stop=True,
                now=self._clock(),
            )
            if not ok and not res.get("rate_limited"):
                # Draft rejected / 429 / transport error: stop revealing and send final reply now.
                break

        return self.store.is_cancelled(chat_id, task_id)

    def _send_as_file(
        self,
        *,
        chat_id: int | str,
        text: str,
        reply_to: int | str | None,
        title: str | None,
        file_name: str | None,
        summary: str | None,
        thread: int | None,
        no_log: bool,
    ) -> ApiResponse:
        plain = strip_html(text)
        default_ext = detect_code_extension(text)
        safe_name = sanitize_temp_filename(
            file_name or (title or "answer"),
            default_stem="answer",
            default_ext=default_ext,
        )
        tmp_path = (
            Path(tempfile.gettempdir())
            / f"tg_{int(time.time())}_{uuid.uuid4().hex[:6]}_{safe_name}"
        )
        tmp_path.write_text(plain, encoding="utf-8")
        set_private_mode(tmp_path, 0o600)
        ui_lang = self.language.resolve()
        caption = summary or t(
            "file.summary_caption",
            ui_lang,
            title=html.escape(title or t("file.default_title", ui_lang)),
        )
        return self.send_media(
            chat_id,
            "document",
            tmp_path,
            caption=caption,
            reply_to=reply_to,
            thread=thread,
            no_log=no_log,
            no_thinking=True,
        )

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
        if self.store.is_cancelled(chat_id, task_id):
            return {"ok": False, "cancelled": True}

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
            bubble_id, _ = self.thinking.consume(chat_id, task_id)
            self.thinking.cleanup_bubble(chat_id, bubble_id)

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

        fpath = Path(path)
        if kind == "video":
            extra["supports_streaming"] = True
            extra.update(_probe_video_metadata(fpath))

        res = self.transport.upload_file(method, chat_id, kind, fpath, extra, no_log=no_log)
        if res.get("ok") and overflow_caption:
            self.send_text(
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
        if self.store.is_cancelled(chat_id, reply_to):
            return {"ok": False, "cancelled": True}

        bubble_id, _ = self.thinking.consume(chat_id, reply_to)
        self.thinking.cleanup_bubble(chat_id, bubble_id)

        capped_paths = [Path(p) for p in list(paths)[: self.config.limits.album_max_items]]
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

        res = self.transport.upload_album(chat_id, media, capped_paths, extra, no_log=no_log)
        if res.get("ok") and overflow_caption:
            self.send_text(
                chat_id,
                overflow_caption,
                reply_to=reply_to,
                thread=resolved_thread,
                no_log=no_log,
                no_thinking=True,
                no_timer=True,
            )
        return res

    def edit_text(
        self,
        text: str,
        *,
        chat_id: int | str | None = None,
        message_id: int | str | None = None,
        inline_message_id: str | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        no_log: bool = False,
        task: int | str | None = None,
        rich: bool = False,
    ) -> ApiResponse:
        """Edit an existing message or inline message safely (supports Bot API 10.5 rich edit)."""
        user_settings = self.store.get_settings()
        ui_lang = self.language.resolve()
        if not inline_message_id:
            if chat_id is None or message_id is None:
                return {"ok": False, "description": "edit requires --chat and --message-id"}
            if self.store.is_cancelled(chat_id, task):
                return {"ok": False, "cancelled": True}
            self.thinking.consume(chat_id, task)

        # Bot API 10.5 `editMessageText` with `rich_message` (falls back silently to plain HTML).
        if (
            is_rich_enabled(user_settings)
            and should_use_rich(text, explicit=rich, limits=self.config.limits)
            and not self.thinking.streamer.secret_guard.contains_secret(
                rich_to_plain_text({"html": text})
            )
        ):
            try:
                rich_msg = build_input_rich_message(
                    text, ui_lang=ui_lang, limits=self.config.limits
                )
            except ValidationError:
                rich_msg = None
            if rich_msg is not None:
                rich_payload: dict[str, Any] = {"rich_message": rich_msg}
                if inline_message_id:
                    rich_payload["inline_message_id"] = inline_message_id
                else:
                    rich_payload["chat_id"] = chat_id
                    rich_payload["message_id"] = int(message_id)  # type: ignore[arg-type]
                if buttons is not None:
                    rich_payload["reply_markup"] = build_keyboard(
                        buttons, limits=self.config.limits
                    )
                rich_res = self.transport.call("editMessageText", rich_payload, no_log=no_log)
                if rich_res.get("ok"):
                    return rich_res

        plain_body = rich_to_basic(text) if rich else text
        chunks = html_split(plain_body, limit=self.config.limits.text_limit)
        first_chunk = chunks[0] if chunks else ""
        if inline_message_id:
            payload: dict[str, Any] = {
                "inline_message_id": inline_message_id,
                "text": first_chunk,
                "parse_mode": "HTML",
            }
        else:
            payload = {
                "chat_id": chat_id,
                "message_id": int(message_id),  # type: ignore[arg-type]
                "text": first_chunk,
                "parse_mode": "HTML",
            }
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        res = self.transport.call("editMessageText", payload, no_log=no_log)
        if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
            payload.pop("parse_mode", None)
            payload["text"] = strip_html(first_chunk)
            res = self.transport.call("editMessageText", payload, no_log=no_log)
            res["fallback_plain"] = True
        return res

    def get_commands(self, language_code: str | None = None) -> ApiResponse:
        """Query Telegram `getMyCommands` for a specific `language_code` (or default)."""
        payload: dict[str, Any] = {}
        if language_code:
            payload["language_code"] = language_code
        return self.transport.call("getMyCommands", payload, no_log=True)

    def set_profile(self) -> ApiResponse:
        """Set Telegram-native commands & descriptions for fa, en, and default, then verify."""
        results: dict[str, ApiResponse] = {}

        # Per-locale Telegram-native metadata (fa, en)
        for locale in SUPPORTED_LOCALES:
            cmds = [{"command": c, "description": d} for c, d in COMMANDS_BY_LOCALE[locale]]
            profile = BOT_PROFILE_BY_LOCALE[locale]
            results[f"commands_{locale}"] = self.transport.call(
                "setMyCommands",
                {"commands": cmds, "language_code": locale},
            )
            results[f"description_{locale}"] = self.transport.call(
                "setMyDescription",
                {"description": profile["description"], "language_code": locale},
            )
            results[f"short_{locale}"] = self.transport.call(
                "setMyShortDescription",
                {"short_description": profile["short_description"], "language_code": locale},
            )

        # Default fallback (empty/omitted language_code for other Telegram app languages)
        default_cmds = [
            {"command": c, "description": d} for c, d in COMMANDS_BY_LOCALE[DEFAULT_LOCALE]
        ]
        default_profile = BOT_PROFILE_BY_LOCALE[DEFAULT_LOCALE]
        results["commands"] = self.transport.call("setMyCommands", {"commands": default_cmds})
        results["description"] = self.transport.call(
            "setMyDescription",
            {"description": default_profile["description"]},
        )
        results["short"] = self.transport.call(
            "setMyShortDescription",
            {"short_description": default_profile["short_description"]},
        )
        results["menu"] = self.transport.call(
            "setChatMenuButton",
            {"menu_button": {"type": "commands"}},
        )

        # Verify Telegram-native command registration via getMyCommands per language_code.
        verified: dict[str, ApiResponse] = {
            "default": self.get_commands(),
            **{locale: self.get_commands(language_code=locale) for locale in SUPPORTED_LOCALES},
        }
        all_ok = all(bool(v.get("ok")) for v in results.values()) and all(
            bool(v.get("ok")) for v in verified.values()
        )
        return {"ok": all_ok, "results": results, "verified": verified}


def _probe_video_metadata(path: Path) -> dict[str, int]:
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
                str(path),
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


def _read_text_arg(value: str | None) -> str:
    return sys.stdin.read() if value == "-" else (value or "")


def build_arg_parser(default_owner_id: int) -> argparse.ArgumentParser:
    """Build the backward-compatible tg.py CLI argument parser."""
    parser = argparse.ArgumentParser(prog="tg.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send")
    s.add_argument("--chat", required=True)
    s.add_argument("--text", default="-")
    s.add_argument("--html", action="store_true")
    s.add_argument("--reply-to")
    s.add_argument("--quote")
    s.add_argument("--buttons")
    s.add_argument("--silent", action="store_true")
    s.add_argument("--no-preview", action="store_true")
    s.add_argument("--preview-url")
    s.add_argument("--preview-small", action="store_true")
    s.add_argument("--preview-large", action="store_true")
    s.add_argument("--preview-above", action="store_true")
    s.add_argument("--effect")
    s.add_argument("--long", default="auto", choices=["auto", "split", "file"])
    s.add_argument("--title")
    s.add_argument("--file-name")
    s.add_argument("--summary")
    s.add_argument("--actions", action="store_true")
    s.add_argument("--suggest", nargs="*")
    s.add_argument("--rich", action="store_true")
    s.add_argument("--task")
    s.add_argument("--thread")
    s.add_argument("--no-thinking", action="store_true")
    s.add_argument("--no-timer", action="store_true")
    s.add_argument("--keep-typing", action="store_true")
    s.add_argument("--no-log", action="store_true")

    e = sub.add_parser("edit")
    e.add_argument("--chat")
    e.add_argument("--message-id")
    e.add_argument("--inline-message-id")
    e.add_argument("--text", default="-")
    e.add_argument("--html", action="store_true")
    e.add_argument("--buttons")
    e.add_argument("--rich", action="store_true")
    e.add_argument("--no-log", action="store_true")
    e.add_argument("--task")

    ph = sub.add_parser("phase")
    ph.add_argument("--text", required=True)
    ph.add_argument("--progress", type=int)
    ph.add_argument("--task")
    ph.add_argument("--chat", default=str(default_owner_id))

    r = sub.add_parser("react")
    r.add_argument("--chat", required=True)
    r.add_argument("--message-id", required=True)
    r.add_argument("--emoji", required=True)

    for kind in ("photo", "video", "animation", "document"):
        m = sub.add_parser(kind)
        m.add_argument("--chat", required=True)
        m.add_argument("--path", required=True)
        m.add_argument("--caption")
        m.add_argument("--spoiler", action="store_true")
        m.add_argument("--above", action="store_true")
        m.add_argument("--with-original", action="store_true")
        m.add_argument("--reply-to")
        m.add_argument("--thread")
        m.add_argument("--task")

    al = sub.add_parser("album")
    al.add_argument("--chat", required=True)
    al.add_argument("--paths", nargs="+", required=True)
    al.add_argument("--caption")
    al.add_argument("--reply-to")
    al.add_argument("--thread")

    co = sub.add_parser("code")
    co.add_argument("--chat", required=True)
    co.add_argument("--path", required=True)
    co.add_argument("--lang")
    co.add_argument("--title")
    co.add_argument("--reply-to")
    co.add_argument("--thread")

    po = sub.add_parser("poll")
    po.add_argument("--chat", required=True)
    po.add_argument("--question", required=True)
    po.add_argument("--option", action="append", required=True)
    po.add_argument("--quiz", type=int)
    po.add_argument("--explanation")
    po.add_argument("--multiple", action="store_true")

    ap = sub.add_parser("approve")
    ap.add_argument("--chat", required=True)
    ap.add_argument("--reply-to")
    ap.add_argument("--title", required=True)
    ap.add_argument("--details", required=True)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--category", required=True)
    ap.add_argument("--risk", default="medium")
    ap.add_argument("--ttl", type=int, default=300)

    cg = sub.add_parser("check-grant")
    cg.add_argument("--category", required=True)

    sl = sub.add_parser("secure-link")
    sl.add_argument("--chat", required=True)
    sl.add_argument("--url", required=True)
    sl.add_argument("--service", required=True)
    sl.add_argument("--provider", required=True)

    cc = sub.add_parser("check-cancel")
    cc.add_argument("--chat", required=True)
    cc.add_argument("--message-id", required=True)

    hi = sub.add_parser("history")
    hi.add_argument("--thread")
    hi.add_argument("--last", type=int, default=30)

    tc = sub.add_parser("topic-create")
    tc.add_argument("--name", required=True)
    tc.add_argument("--emoji")

    tr = sub.add_parser("topic-rename")
    tr.add_argument("--thread", required=True)
    tr.add_argument("--name", required=True)
    tr.add_argument("--emoji")

    rm = sub.add_parser("remind")
    rm.add_argument("--when", required=True)
    rm.add_argument("--text", required=True)
    rm.add_argument("--reply-to")

    sub.add_parser("reminders")
    sub.add_parser("settings")
    sub.add_parser("set-profile")
    gc = sub.add_parser("get-commands")
    gc.add_argument("--lang")
    sub.add_parser("thinking-status")

    ty = sub.add_parser("typing")
    ty.add_argument("--chat", required=True)
    ty.add_argument("--action", default="typing")

    dl = sub.add_parser("download")
    dl.add_argument("--file-id", required=True)
    dl.add_argument("--out", required=True)

    sub.add_parser("get-me")
    sub.add_parser("delete-webhook")
    sub.add_parser("get-updates")

    es = sub.add_parser("ephemeral-send")
    es.add_argument("--chat", required=True)
    es.add_argument("--text", default="-")
    es.add_argument("--callback-query-id")
    es.add_argument("--replace-callback", action="store_true")
    es.add_argument("--buttons")

    ee = sub.add_parser("ephemeral-edit")
    ee.add_argument("--chat", required=True)
    ee.add_argument("--ephemeral-message-id", type=int, required=True)
    ee.add_argument("--text", default="-")
    ee.add_argument("--buttons")

    ed = sub.add_parser("ephemeral-delete")
    ed.add_argument("--chat", required=True)
    ed.add_argument("--ephemeral-message-id", type=int, required=True)

    bs = sub.add_parser("bot-settings")
    bs.add_argument("--inline", choices=["true", "false"])
    bs.add_argument("--inline-placeholder")
    bs.add_argument("--join-groups", choices=["true", "false"])
    bs.add_argument("--group-privacy", choices=["on", "off"])
    bs.add_argument("--topics", choices=["true", "false"])
    bs.add_argument("--topic-sidebar", choices=["true", "false"])
    bs.add_argument("--user-topics", choices=["true", "false"])
    bs.add_argument("--apply", action="store_true")

    pr = sub.add_parser("probe-105")
    pr.add_argument("--keep", action="store_true")
    return parser


def dispatch_cli(gateway: TelegramGateway, args: argparse.Namespace) -> ApiResponse:
    """Execute a parsed CLI subcommand through the gateway."""
    cmd = str(args.cmd)

    if cmd == "send":
        preview: dict[str, Any] | None = None
        if args.no_preview:
            preview = {"is_disabled": True}
        elif args.preview_url or args.preview_small or args.preview_large or args.preview_above:
            raw_preview = {
                "url": args.preview_url,
                "prefer_small_media": args.preview_small,
                "prefer_large_media": args.preview_large,
                "show_above_text": args.preview_above,
            }
            preview = {k: v for k, v in raw_preview.items() if v}
        buttons = json.loads(args.buttons) if args.buttons else None
        return gateway.send_text(
            args.chat,
            _read_text_arg(args.text),
            reply_to=args.reply_to,
            quote=args.quote,
            buttons=buttons,
            silent=args.silent,
            preview=preview,
            effect=args.effect,
            thread=args.thread,
            task=args.task,
            no_thinking=args.no_thinking,
            no_timer=args.no_timer,
            keep_typing=args.keep_typing,
            no_log=args.no_log,
            long_mode=args.long,
            title=args.title,
            file_name=args.file_name,
            summary=args.summary,
            actions=args.actions,
            suggest=args.suggest,
            rich=args.rich,
        )

    if cmd == "edit":
        buttons = json.loads(args.buttons) if args.buttons is not None else None
        return gateway.edit_text(
            _read_text_arg(args.text),
            chat_id=args.chat,
            message_id=args.message_id,
            inline_message_id=args.inline_message_id,
            buttons=buttons,
            no_log=args.no_log,
            task=args.task,
            rich=args.rich,
        )

    if cmd == "phase":
        gateway.thinking.update_phase(args.chat, args.task, args.text, progress=args.progress)
        return {"ok": True}

    if cmd == "react":
        return gateway.transport.call(
            "setMessageReaction",
            {
                "chat_id": args.chat,
                "message_id": int(args.message_id),
                "reaction": [{"type": "emoji", "emoji": args.emoji}],
            },
        )

    if cmd in ("photo", "video", "animation", "document"):
        res = gateway.send_media(
            args.chat,
            cmd,
            args.path,
            caption=args.caption,
            reply_to=args.reply_to,
            thread=args.thread,
            spoiler=args.spoiler,
            above=args.above,
            task=args.task,
        )
        if args.with_original and res.get("ok") and cmd != "document":
            gateway.send_media(
                args.chat,
                "document",
                args.path,
                reply_to=args.reply_to,
                thread=args.thread,
                no_thinking=True,
            )
        return res

    if cmd == "album":
        return gateway.send_album(
            args.chat,
            args.paths,
            caption=args.caption,
            reply_to=args.reply_to,
            thread=args.thread,
        )

    if cmd == "code":
        fpath = Path(args.path)
        try:
            code = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "description": f"cannot read file: {exc}"}
        lang = sanitize_code_lang(args.lang or fpath.suffix.lstrip("."))
        if len(code) <= gateway.config.limits.code_inline_limit:
            heading = html.escape(args.title or fpath.name)
            escaped_code = html.escape(code)
            rendered = (
                f'<b>{heading}</b>\n<pre><code class="language-{lang}">{escaped_code}</code></pre>'
            )
            return gateway.send_text(
                args.chat,
                rendered,
                reply_to=args.reply_to,
                thread=args.thread,
            )
        ui_lang = gateway.language.resolve()
        return gateway.send_media(
            args.chat,
            "document",
            fpath,
            caption=f"<b>{html.escape(args.title or t('code.default_title', ui_lang))}</b>",
            reply_to=args.reply_to,
            thread=args.thread,
        )

    if cmd == "poll":
        payload: dict[str, Any] = {
            "chat_id": args.chat,
            "question": args.question,
            "options": [{"text": opt} for opt in args.option],
            "is_anonymous": False,
            "allows_multiple_answers": args.multiple,
        }
        if args.quiz is not None:
            payload["type"] = "quiz"
            payload["correct_option_id"] = args.quiz
            payload["explanation"] = args.explanation or ""
        return gateway.transport.call("sendPoll", payload)

    if cmd == "approve":
        if gateway.approvals.is_granted(args.category):
            return {"ok": True, "auto": True}
        rec = gateway.approvals.create(
            chat_id=args.chat,
            reply_to=args.reply_to,
            title=args.title,
            details=args.details,
            plan=args.plan,
            category=args.category,
            risk=args.risk,
            ttl=args.ttl,
        )
        aid = rec["id"]
        ui_lang = gateway.language.resolve()
        risk_label = (
            t(f"approval.risk.{args.risk}", ui_lang)
            if args.risk in ("low", "medium", "high")
            else str(args.risk)
        )
        body = t(
            "approval.card",
            ui_lang,
            title=html.escape(args.title),
            details=html.escape(args.details),
            risk=html.escape(risk_label),
        )
        return gateway.send_text(
            args.chat,
            body,
            reply_to=args.reply_to,
            no_thinking=True,
            buttons=[
                [
                    {"text": t("approval.btn.once", ui_lang), "data": f"appr:once:{aid}"},
                    {"text": t("approval.btn.session", ui_lang), "data": f"appr:session:{aid}"},
                    {"text": t("approval.btn.deny", ui_lang), "data": f"appr:deny:{aid}"},
                ]
            ],
        )

    if cmd == "check-grant":
        return {"ok": True, "granted": gateway.approvals.is_granted(args.category)}

    if cmd == "secure-link":
        try:
            safe_url = validate_https_url(args.url)
        except SecurityError as exc:
            return {"ok": False, "description": str(exc)}
        ui_lang = gateway.language.resolve()
        return gateway.send_text(
            args.chat,
            t("secure_link.body", ui_lang, service=html.escape(args.service)),
            no_thinking=True,
            buttons=[
                [{"text": t("secure_link.btn.open", ui_lang), "url": safe_url}],
                [
                    {
                        "text": t("secure_link.btn.done", ui_lang),
                        "data": f"cred_done:{args.provider}",
                    }
                ],
            ],
        )

    if cmd == "check-cancel":
        return {
            "ok": True,
            "cancelled": gateway.store.is_cancelled(args.chat, args.message_id),
        }

    if cmd == "history":
        rows = gateway.store.read_jsonl(gateway.store.paths.history)
        if args.thread is not None:
            rows = [r for r in rows if str(r.get("thread")) == str(args.thread)]
        limit = max(1, int(args.last))
        return {"ok": True, "history": rows[-limit:]}

    if cmd == "topic-create":
        return gateway.transport.call(
            "createForumTopic", {"chat_id": gateway.config.owner_id, "name": args.name}
        )

    if cmd == "topic-rename":
        return gateway.transport.call(
            "editForumTopic",
            {
                "chat_id": gateway.config.owner_id,
                "message_thread_id": int(args.thread),
                "name": args.name,
            },
        )

    if cmd == "remind":
        tz = str(gateway.store.get_settings().get("timezone") or gateway.config.timezone)
        ts, _rest = parse_when(args.when, tz=tz)
        if ts is None:
            return {"ok": False, "description": "could not parse --when"}
        reply_id = int(args.reply_to) if args.reply_to and str(args.reply_to).isdigit() else None
        rec = gateway.reminders.add(ts, args.text, reply_id)
        return {"ok": True, "id": rec["id"], "at": ts}

    if cmd == "reminders":
        return {"ok": True, "reminders": gateway.store.read_dict(gateway.store.paths.reminders)}

    if cmd == "settings":
        return {
            "ok": True,
            "settings": gateway.store.get_settings(),
            "detected_language": gateway.language.detected(),
            "resolved_language": gateway.language.resolve(),
        }

    if cmd == "set-profile":
        return gateway.set_profile()

    if cmd == "get-commands":
        return gateway.get_commands(language_code=args.lang)

    if cmd == "thinking-status":
        return {"ok": True, "thinking": gateway.store.read_dict(gateway.store.paths.thinking)}

    if cmd == "typing":
        return gateway.transport.call(
            "sendChatAction", {"chat_id": args.chat, "action": args.action}
        )

    if cmd == "download":
        return gateway.transport.download_file(args.file_id, Path(args.out))

    if cmd == "get-me":
        res = gateway.transport.call("getMe", {})
        if res.get("ok"):
            with suppress(ValidationError):
                res = {**res, "bot_full_info": BotFullInfo.from_get_me(res).to_dict()}
        return res

    if cmd == "delete-webhook":
        return gateway.transport.call("deleteWebhook", {"drop_pending_updates": False})

    if cmd == "get-updates":
        return {
            "ok": False,
            "description": "FORBIDDEN while listener runs (single getUpdates consumer)",
        }

    if cmd == "ephemeral-send":
        buttons = json.loads(args.buttons) if args.buttons else None
        text = _read_text_arg(args.text)
        if args.callback_query_id:
            return gateway.ephemeral.send_callback_ephemeral(
                args.chat,
                args.callback_query_id,
                text,
                replace_callback_query_message=args.replace_callback,
                buttons=buttons,
            )
        return gateway.ephemeral.send_group_ephemeral(args.chat, text, buttons=buttons)

    if cmd == "ephemeral-edit":
        buttons = json.loads(args.buttons) if args.buttons is not None else None
        return gateway.ephemeral.edit_ephemeral(
            args.chat,
            args.ephemeral_message_id,
            _read_text_arg(args.text),
            buttons=buttons,
        )

    if cmd == "ephemeral-delete":
        return gateway.ephemeral.delete_ephemeral(args.chat, args.ephemeral_message_id)

    if cmd == "bot-settings":
        desired: dict[str, Any] = {}
        if args.inline is not None:
            desired["supports_inline_queries"] = args.inline == "true"
        if args.inline_placeholder is not None:
            desired["inline_query_placeholder"] = args.inline_placeholder
        if args.join_groups is not None:
            desired["can_join_groups"] = args.join_groups == "true"
        if args.group_privacy is not None:
            # group privacy ON => bot CANNOT read all group messages (mentions/commands only)
            desired["can_read_all_group_messages"] = args.group_privacy == "off"
        if args.topics is not None:
            desired["has_topics_enabled"] = args.topics == "true"
        if args.topic_sidebar is not None:
            desired["has_topic_sidebar"] = args.topic_sidebar == "true"
        if args.user_topics is not None:
            desired["allows_users_to_create_topics"] = args.user_topics == "true"
        return sync_bot_settings(gateway.transport, desired, apply=bool(args.apply))

    if cmd == "probe-105":
        return run_probe_105(gateway.config, gateway.transport, keep_messages=bool(args.keep))

    return {"ok": False, "description": "unknown command"}


def cli_main(
    argv: Sequence[str] | None = None,
    *,
    config: BridgeConfig | None = None,
    transport: TelegramTransport | None = None,
) -> int:
    """Entrypoint for `bin/tg.py` CLI."""
    cfg = config or BridgeConfig.from_env(cli_mode=True)
    parser = build_arg_parser(cfg.owner_id)
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        cfg.validate_runtime()
        store = StateStore(cfg)
        client = transport or TelegramClient(cfg, store)
        gateway = TelegramGateway(cfg, store, client)
        out = dispatch_cli(gateway, parsed)
    except (ValidationError, SecurityError, json.JSONDecodeError, ValueError) as exc:
        out = {"ok": False, "description": str(exc)}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1
