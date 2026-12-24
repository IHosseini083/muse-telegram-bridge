"""High-level HTML/rich text send, edit, typewriter streaming, and idempotent chunk delivery."""

from __future__ import annotations

import hashlib
import html
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    DEFAULT_ACTIONS,
    DEFAULT_NOTIFY_ANSWERS,
    DEFAULT_SUGGEST,
    MESSAGE_EFFECTS,
    BridgeConfig,
    is_rich_enabled,
    task_key,
)
from telegram_bridge.domain.language import LanguageService, detect_language
from telegram_bridge.domain.security import sanitize_temp_filename
from telegram_bridge.domain.streaming import derive_draft_id
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.errors import ErrorClass, ValidationError, classify_api_error
from telegram_bridge.logging_utils import correlation_scope, get_logger, log_event
from telegram_bridge.presentation.html_render import (
    build_typewriter_frames,
    detect_code_extension,
    html_split,
    is_primarily_code_block,
    rich_to_basic,
    strip_html,
    visible_len,
)
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.presentation.rich_render import (
    build_input_rich_message,
    build_rich_typewriter_frames,
    rich_to_plain_text,
    should_use_rich,
    split_rich_html,
)
from telegram_bridge.state.locking import set_private_mode
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import is_quiet_time
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.gateway")


def _shorten_button_label(text: str, max_chars: int = 32) -> str:
    """Shorten a button label cleanly at a word boundary without truncating mid-word."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    clipped = cleaned[: max(1, max_chars - 1)]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" ,;:—-") + "…"


class GatewaySender:
    """Delivers text, rich messages, typewriter drafts, file fallbacks, and edits."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        thinking: ThinkingManager,
        language: LanguageService,
        *,
        send_media_fn: Callable[..., ApiResponse],
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
        metrics: MetricsStore | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.thinking = thinking
        self.language = language
        self._send_media_fn = send_media_fn
        self._sleep = sleep_fn
        self._clock = clock_fn
        self.metrics = metrics
        self._rich_latched_off = False
        self.secret_guard = self.thinking.streamer.secret_guard

    def _secret_blocked_response(self, surface: str) -> ApiResponse:
        log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=surface)
        return {
            "ok": False,
            "secret_blocked": True,
            "error_class": ErrorClass.FORBIDDEN.value,
            "description": "outbound content blocked by secret policy",
        }

    def resolve_thread(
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
        idempotency_key: str | None = None,
        failed: bool = False,
        fail_reason: str | None = None,
        force_ring: bool = False,
    ) -> ApiResponse:
        """Deliver an HTML message with auto-splitting, thinking cleanup, and idempotency."""
        task_id = task if task is not None else reply_to
        with correlation_scope(chat_id, task_id):
            if self.store.is_cancelled(chat_id, task_id):
                return {"ok": False, "cancelled": True}

            if (
                self.secret_guard.contains_secret(text)
                or self.secret_guard.contains_secret(strip_html(text))
                or self.secret_guard.contains_secret(quote)
                or self.secret_guard.contains_secret(title)
                or self.secret_guard.contains_secret(file_name)
                or self.secret_guard.contains_secret(summary)
                or self.secret_guard.contains_secret_in_value(buttons)
                or self.secret_guard.contains_secret_in_value(suggest)
            ):
                if not no_thinking:
                    th_state = self.thinking.consume_state(chat_id, task_id)
                    self.thinking.finalize_bubble(
                        chat_id,
                        th_state,
                        outcome="failed",
                        reason="secret blocked",
                        now=self._clock(),
                    )
                if idempotency_key:
                    self.store.release_sent_idempotency(idempotency_key)
                return self._secret_blocked_response("send_text")

            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            idem_state: dict[str, Any] | None = None
            if idempotency_key:
                claim_status, idem_state = self.store.claim_sent_idempotency(
                    idempotency_key,
                    text_hash=text_hash,
                    now=self._clock(),
                )
                if claim_status == "completed":
                    cached = dict((idem_state or {}).get("last_result") or {"ok": True})
                    cached["deduplicated"] = True
                    return cached
                if claim_status == "in_flight":
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "send_in_flight_deduplicated",
                        idempotency_key=idempotency_key,
                    )
                    return {
                        "ok": False,
                        "deduplicated": True,
                        "in_flight": True,
                        "description": "send already in flight for idempotency_key",
                    }

            user_settings = self.store.get_settings()
            raw_body = text

            bubble_id: int | None = None
            start_ts: float | None = None
            active_draft_id: int | None = None
            had_bubble = False
            if not no_thinking:
                if (
                    keep_typing
                    and task_id is not None
                    and not buttons
                    and not actions
                    and not suggest
                ):
                    tk = task_key(chat_id, task_id)
                    existing_th = self.store.read_dict(self.store.paths.thinking).get(tk)
                    if (
                        isinstance(existing_th, dict)
                        and not existing_th.get("done")
                        and existing_th.get("mode") != "silent"
                    ):
                        self.thinking.update_phase(chat_id, task_id, strip_html(raw_body))
                        self.store.record_pending([tk])
                        if idempotency_key:
                            self.store.release_sent_idempotency(idempotency_key)
                        return {"ok": True, "phase_updated": True}
                th_state = self.thinking.consume_state(chat_id, task_id)
                had_bubble = th_state.bubble_id is not None
                start_ts = th_state.start_ts
                active_draft_id = th_state.draft_id
                outcome = "failed" if failed else "completed"
                reason = (fail_reason or strip_html(raw_body)) if failed else ""
                self.thinking.finalize_bubble(
                    chat_id,
                    th_state,
                    outcome=outcome,
                    reason=reason,
                    now=self._clock(),
                )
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

            resolved_thread = self.resolve_thread(chat_id, thread, reply_to)

            extra_rows: list[list[dict[str, Any]]] = []
            if actions and reply_to is not None and user_settings.get("actions", DEFAULT_ACTIONS):
                is_private_owner = str(chat_id) == str(self.config.owner_id)
                action_buttons: list[dict[str, Any]] = [
                    {"text": t("action.regen", ui_lang), "data": f"act:regen:{reply_to}"},
                    {"text": t("action.short", ui_lang), "data": f"act:short:{reply_to}"},
                    {"text": t("action.long", ui_lang), "data": f"act:long:{reply_to}"},
                    {"text": t("action.file", ui_lang), "data": f"act:file:{reply_to}"},
                    (
                        {"text": t("action.save", ui_lang), "data": "save:0"}
                        if is_private_owner
                        else {
                            "text": t("action.continue_private", ui_lang),
                            "data": f"act:priv:{reply_to}",
                        }
                    ),
                ]
                answer_lang = detect_language(strip_html(raw_body), ignore_commands=False)
                if answer_lang is not None and answer_lang != ui_lang:
                    action_buttons.append(
                        {"text": t("action.translate", ui_lang), "data": f"act:tr:{reply_to}"}
                    )
                for idx in range(0, len(action_buttons), 2):
                    extra_rows.append(action_buttons[idx : idx + 2])
            if suggest and user_settings.get("suggest", DEFAULT_SUGGEST):
                max_sug = 2 if visible_len(strip_html(raw_body)) < 200 else 3
                new_entries: dict[str, dict[str, Any]] = {}
                now = self._clock()
                for q in list(suggest)[:max_sug]:
                    sid = uuid.uuid4().hex[:8]
                    new_entries[sid] = {"q": q, "ts": now}
                    extra_rows.append(
                        [{"text": _shorten_button_label(q, 48), "data": f"sug:{sid}"}]
                    )
                if new_entries:
                    self.store.update_dict(
                        self.store.paths.suggestions,
                        lambda cur: {**cur, **new_entries},
                    )

            # Bot API 10.5 Rich Messages: selectively used for structured/long rich answers.
            if (
                long_mode != "file"
                and is_rich_enabled(user_settings)
                and should_use_rich(raw_body, explicit=rich, limits=self.config.limits)
                and not self.thinking.streamer.secret_guard.contains_secret(
                    rich_to_plain_text({"html": raw_body})
                )
            ):
                rich_silent = silent or (
                    not force_ring
                    and not bool(user_settings.get("notify_answers", DEFAULT_NOTIFY_ANSWERS))
                )
                rich_res = self._try_send_rich(
                    chat_id=chat_id,
                    task_id=task_id,
                    html_text=raw_body,
                    ui_lang=ui_lang,
                    reply_to=reply_to,
                    quote=quote,
                    buttons=buttons,
                    extra_rows=extra_rows,
                    silent=rich_silent,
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
                    if idempotency_key:
                        if rich_res.get("ok"):
                            self.store.record_sent_idempotency(
                                idempotency_key,
                                chunks_sent=1,
                                total_chunks=1,
                                last_result=rich_res,
                                text_hash=text_hash,
                                in_flight=False,
                                now=self._clock(),
                            )
                        else:
                            self.store.release_sent_idempotency(idempotency_key)
                    self._record_final_sent("rich", 1, rich_res, start_ts)
                    return rich_res

            body = rich_to_basic(raw_body) if rich else raw_body

            chunks = html_split(body, limit=self.config.limits.text_limit)
            auto_file = long_mode == "auto" and (
                len(chunks) > self.config.limits.max_auto_chunks or is_primarily_code_block(body)
            )

            if long_mode == "file" or auto_file:
                file_res = self._send_as_file(
                    chat_id=chat_id,
                    text=body,
                    reply_to=reply_to,
                    title=title,
                    file_name=file_name,
                    summary=summary,
                    thread=resolved_thread,
                    no_log=no_log,
                )
                if idempotency_key:
                    if file_res.get("ok"):
                        self.store.record_sent_idempotency(
                            idempotency_key,
                            chunks_sent=1,
                            total_chunks=1,
                            last_result=file_res,
                            text_hash=text_hash,
                            in_flight=False,
                            now=self._clock(),
                        )
                    else:
                        self.store.release_sent_idempotency(idempotency_key)
                self._record_final_sent("file", 1, file_res, start_ts)
                return file_res

            # Multi-chunk answers cannot reuse the single thinking bubble; clean it up immediately.
            if bubble_id is not None and len(chunks) > 1:
                self.thinking.cleanup_bubble(chat_id, bubble_id)
                bubble_id = None

            skip_chunks = 0
            if idem_state is not None and idem_state.get("text_hash") in (None, text_hash):
                prev_sent = int(idem_state.get("chunks_sent") or 0)
                if 0 < prev_sent < len(chunks):
                    skip_chunks = prev_sent

            # Private-chat typewriter reveal (display-only; final sendMessage unchanged).
            if len(chunks) == 1 and not had_bubble and not rich and not failed and skip_chunks == 0:
                cancelled = self._maybe_typewriter_reveal(
                    chat_id=chat_id,
                    task_id=task_id,
                    chunk=chunks[0],
                    draft_id=active_draft_id,
                    thread_id=resolved_thread,
                    silent=silent,
                    user_settings=user_settings,
                    start_ts=start_ts,
                )
                if cancelled:
                    if idempotency_key:
                        self.store.release_sent_idempotency(idempotency_key)
                    return {"ok": False, "cancelled": True}

            last: ApiResponse | None = None
            for idx, chunk in enumerate(chunks):
                if idx < skip_chunks:
                    continue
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
                eff_silent = silent or (
                    not force_ring
                    and not bool(user_settings.get("notify_answers", DEFAULT_NOTIFY_ANSWERS))
                )
                if eff_silent:
                    payload["disable_notification"] = True
                elif force_ring:
                    payload["disable_notification"] = False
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

                # Edit the fallback thinking bubble in place for single-chunk replies.
                if idx == 0 and bubble_id is not None and len(chunks) == 1:
                    edit_payload: dict[str, Any] = {
                        "chat_id": chat_id,
                        "message_id": bubble_id,
                        "text": chunk,
                        "parse_mode": "HTML",
                        "reply_markup": payload.get("reply_markup", build_keyboard([])),
                    }
                    res = self.transport.call("editMessageText", edit_payload, no_log=no_log)
                    err_desc = str(res.get("description") or "").lower()
                    if res.get("ok") or "message is not modified" in err_desc:
                        last = res if res.get("ok") else {**res, "ok": True}
                        if idempotency_key:
                            self.store.record_sent_idempotency(
                                idempotency_key,
                                chunks_sent=idx + 1,
                                total_chunks=len(chunks),
                                last_result=last,
                                text_hash=text_hash,
                                in_flight=(idx + 1 < len(chunks)),
                                now=self._clock(),
                            )
                        continue
                    if classify_api_error(res) in (
                        ErrorClass.NETWORK_TIMEOUT,
                        ErrorClass.TELEGRAM_5XX,
                        ErrorClass.RATE_LIMIT,
                    ):
                        # Transient failure: do NOT risk duplicate delivery with sendMessage.
                        last = res
                        break
                    self.thinking.cleanup_bubble(chat_id, bubble_id)

                res = self.transport.call("sendMessage", payload, no_log=no_log)
                if not res.get("ok") and "can't parse entities" in str(
                    res.get("description") or ""
                ):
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
                if idempotency_key:
                    self.store.record_sent_idempotency(
                        idempotency_key,
                        chunks_sent=idx + 1,
                        total_chunks=len(chunks),
                        last_result=res,
                        text_hash=text_hash,
                        in_flight=(idx + 1 < len(chunks)),
                        now=self._clock(),
                    )

            if keep_typing and task_id is not None:
                self.store.record_pending([task_key(chat_id, task_id)])

            final = last or {"ok": False, "description": "no chunks"}
            if idempotency_key and not final.get("ok"):
                self.store.release_sent_idempotency(idempotency_key)
            self._record_final_sent("text", len(chunks), final, start_ts)
            return final

    def _record_final_sent(
        self,
        mode: str,
        chunks: int,
        res: ApiResponse,
        start_ts: float | None,
    ) -> None:
        log_event(
            _LOGGER,
            logging.INFO if res.get("ok") else logging.WARNING,
            "final_sent",
            mode=mode,
            chunks=chunks,
            ok=bool(res.get("ok")),
            error_class=res.get("error_class"),
        )
        if res.get("ok") and start_ts is not None and self.metrics is not None:
            self.metrics.observe("total_task_ms", max(0.0, (self._clock() - start_ts) * 1000.0))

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
        """Attempt Bot API 10.5 `sendRichMessage` (with capability latch and safe fallback)."""
        if self._rich_latched_off:
            return None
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
                err_cls = classify_api_error(res)
                if err_cls in (
                    ErrorClass.NETWORK_TIMEOUT,
                    ErrorClass.TELEGRAM_5XX,
                    ErrorClass.RATE_LIMIT,
                ):
                    # Transient failure: do NOT fall back to plain sendMessage (duplicate risk).
                    return res
                desc_low = str(res.get("description") or "").lower()
                if res.get("error_code") == 404 or any(
                    tok in desc_low
                    for tok in (
                        "method not found",
                        "not supported",
                        "not implemented",
                        "unknown method",
                    )
                ):
                    self._rich_latched_off = True
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "rich_capability_latched_off",
                        error_code=res.get("error_code"),
                        description=desc_low[:120],
                    )
                if idx == 0:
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
        """Stream up to 3 rich draft frames via `sendRichMessageDraft` before `sendRichMessage`."""
        streamer = self.thinking.streamer
        if not streamer.is_private_owner_chat(chat_id) or not streamer.is_rich_enabled():
            return False

        vis = visible_len(html_chunk)
        if not (
            self.config.limits.typewriter_min_chars <= vis <= self.config.limits.rich_max_chars
        ):
            return False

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
            if ok and idx == 0:
                log_event(_LOGGER, logging.INFO, "first_draft", mode="rich", draft_id=eff_draft_id)
            if not ok and not res.get("rate_limited"):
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
        start_ts: float | None = None,
    ) -> bool:
        """Stream 3 tag-balanced typewriter draft frames before the final sendMessage."""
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
            if ok and idx == 0:
                log_event(_LOGGER, logging.INFO, "first_draft", mode="text", draft_id=eff_draft_id)
                if start_ts is not None and self.metrics is not None:
                    self.metrics.observe(
                        "wake_to_first_draft_ms", max(0.0, (self._clock() - start_ts) * 1000.0)
                    )
            if not ok and not res.get("rate_limited"):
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
        if (
            self.secret_guard.contains_secret(plain)
            or self.secret_guard.contains_secret(title)
            or self.secret_guard.contains_secret(file_name)
            or self.secret_guard.contains_secret(summary)
        ):
            return self._secret_blocked_response("send_as_file")
        default_ext = detect_code_extension(text)
        safe_name = sanitize_temp_filename(
            file_name or (title or "answer"),
            default_stem="answer",
            default_ext=default_ext,
        )
        tmp_path = (
            Path(tempfile.gettempdir())
            / f"tg_{int(self._clock())}_{uuid.uuid4().hex[:6]}_{safe_name}"
        )
        tmp_path.write_text(plain, encoding="utf-8")
        set_private_mode(tmp_path, 0o600)
        ui_lang = self.language.resolve()
        caption = summary or t(
            "file.summary_caption",
            ui_lang,
            title=html.escape(title or t("file.default_title", ui_lang)),
        )
        return self._send_media_fn(
            chat_id,
            "document",
            tmp_path,
            caption=caption,
            reply_to=reply_to,
            thread=thread,
            no_log=no_log,
            no_thinking=True,
        )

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
        with correlation_scope(chat_id, task or message_id):
            if not inline_message_id:
                if chat_id is None or message_id is None:
                    return {"ok": False, "description": "edit requires --chat and --message-id"}
                if self.store.is_cancelled(chat_id, task):
                    return {"ok": False, "cancelled": True}
                self.thinking.consume(chat_id, task)

            if (
                self.secret_guard.contains_secret(text)
                or self.secret_guard.contains_secret(strip_html(text))
                or self.secret_guard.contains_secret_in_value(buttons)
            ):
                return self._secret_blocked_response("edit_text")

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
                        rich_payload["message_id"] = int(message_id)  # type: ignore[arg-type]  # checked non-None above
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
                    "message_id": int(message_id),  # type: ignore[arg-type]  # checked non-None above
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

    def send_transcript_echo(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        duration: int | None = None,
        ring: bool = False,
    ) -> ApiResponse:
        """Send a voice transcript echo with Summarize / Reply / Save action buttons."""
        cleaned = str(text or "").strip()
        if not cleaned:
            return {"ok": False, "description": "transcript text is empty"}

        if self.secret_guard.contains_secret(cleaned) or self.secret_guard.contains_secret(
            strip_html(cleaned)
        ):
            return self._secret_blocked_response("transcript_echo")

        ui_lang = self.language.resolve()
        resolved_thread = self.resolve_thread(chat_id, thread, reply_to)
        max_body = max(200, self.config.limits.text_limit - 300)
        display_raw = cleaned if len(cleaned) <= max_body else cleaned[: max_body - 1] + "…"
        escaped_body = html.escape(display_raw)

        dur_val: int | None = None
        if duration is not None:
            try:
                parsed_dur = int(duration)
                if parsed_dur > 0:
                    dur_val = parsed_dur
            except (TypeError, ValueError):
                dur_val = None

        if dur_val is not None:
            mins, secs = divmod(dur_val, 60)
            dur_str = f"{mins}:{secs:02d}"
            rendered_dur = bidi_ltr(dur_str) if ui_lang == "fa" else dur_str
            body = t("transcript.echo_dur", ui_lang, duration=rendered_dur, text=escaped_body)
        else:
            body = t("transcript.echo", ui_lang, text=escaped_body)

        # Guard against rare HTML entity expansion pushing message past Telegram limit.
        if len(body) > self.config.limits.text_limit:
            overflow = len(body) - self.config.limits.text_limit + 16
            clipped = display_raw[: max(80, len(display_raw) - overflow)].rstrip() + "…"
            escaped_body = html.escape(clipped)
            if dur_val is not None:
                mins, secs = divmod(dur_val, 60)
                dur_str = f"{mins}:{secs:02d}"
                rendered_dur = bidi_ltr(dur_str) if ui_lang == "fa" else dur_str
                body = t("transcript.echo_dur", ui_lang, duration=rendered_dur, text=escaped_body)
            else:
                body = t("transcript.echo", ui_lang, text=escaped_body)

        reply_to_int: int | None = None
        if reply_to is not None and str(reply_to).strip():
            try:
                reply_to_int = int(reply_to)
            except (TypeError, ValueError):
                reply_to_int = None

        now = self._clock()
        ttl_s = max(60.0, float(self.config.timing.transcript_ttl_s))
        tid = uuid.uuid4().hex[:10]
        rec: dict[str, Any] = {
            "text": cleaned[:4000],
            "chat_id": chat_id,
            "reply_to": reply_to_int,
            "thread_id": resolved_thread,
            "duration": dur_val,
            "ts": now,
        }

        def _save(cur: dict[str, Any]) -> dict[str, Any]:
            kept: dict[str, Any] = {
                k: v
                for k, v in cur.items()
                if isinstance(v, Mapping) and (now - float(v.get("ts") or 0.0)) < ttl_s
            }
            kept[tid] = rec
            if len(kept) > 100:
                ordered = sorted(
                    kept.items(),
                    key=lambda pair: (
                        float(pair[1].get("ts") or 0.0) if isinstance(pair[1], Mapping) else 0.0
                    ),
                )
                kept = dict(ordered[-100:])
            return kept

        self.store.update_dict(self.store.paths.transcripts, _save)

        row: list[dict[str, Any]] = [
            {"text": t("transcript.btn.summarize", ui_lang), "data": f"trn:sum:{tid}"},
            {"text": t("transcript.btn.reply", ui_lang), "data": f"trn:reply:{tid}"},
        ]
        if str(chat_id) == str(self.config.owner_id):
            row.append({"text": t("transcript.btn.save", ui_lang), "data": f"trn:save:{tid}"})

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": body,
            "parse_mode": "HTML",
            "reply_markup": build_keyboard([row], limits=self.config.limits),
            "disable_notification": not bool(ring),
        }
        if reply_to_int is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to_int,
                "allow_sending_without_reply": True,
            }
        if resolved_thread is not None:
            payload["message_thread_id"] = resolved_thread

        res = self.transport.call("sendMessage", payload)
        if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
            payload.pop("parse_mode", None)
            payload["text"] = strip_html(body)
            res = self.transport.call("sendMessage", payload)
            res["fallback_plain"] = True
        if (
            not res.get("ok")
            and "message thread not found" in str(res.get("description") or "").lower()
            and "message_thread_id" in payload
        ):
            payload.pop("message_thread_id", None)
            res = self.transport.call("sendMessage", payload)
            res["thread_fallback"] = True
        if not res.get("ok"):

            def _remove(cur: dict[str, Any]) -> dict[str, Any]:
                if tid not in cur:
                    return cur
                out = dict(cur)
                out.pop(tid, None)
                return out

            self.store.update_dict(self.store.paths.transcripts, _remove)
            return res
        return {**res, "transcript_id": tid}
