"""Thinking animation lifecycle supporting Telegram sendMessageDraft and bubble fallback."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig, task_key
from telegram_bridge.domain.streaming import DraftStreamer, derive_draft_id
from telegram_bridge.presentation.i18n import t, thinking_phases
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.locking import file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

ELAPSED_PHASES: tuple[tuple[int, str], ...] = thinking_phases("fa")


@dataclass(frozen=True, slots=True)
class ThinkingState:
    """Snapshot returned when consuming an active thinking entry."""

    bubble_id: int | None
    start_ts: float | None
    draft_id: int | None
    mode: str
    thread_id: int | None


class ThinkingManager:
    """Coordinates private-chat draft streaming and fallback thinking bubbles."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        streamer: DraftStreamer | None = None,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self._clock = clock_fn
        self.streamer = streamer or DraftStreamer(config, store, transport, clock_fn=clock_fn)

    def _bubble_lock_path(self, key: str) -> Path:
        safe = key.replace(":", "_").replace("/", "_")
        return self.store.paths.state_dir / f"bubble_{safe}.lock"

    def start(
        self,
        chat_id: int | str,
        message_id: int | str | None,
        send_fn: Callable[..., ApiResponse],
        *,
        lang: str | None = None,
        thread_id: int | None = None,
        now: float | None = None,
    ) -> int | None:
        """Start a private-chat draft (with silent fallback to thinking bubble)."""
        if message_id is None:
            return None
        ui_lang = lang or self.store.resolve_language()
        key = task_key(chat_id, message_id)
        current_ts = float(now) if now is not None else self._clock()

        if self.streamer.is_private_owner_chat(chat_id) and self.streamer.is_enabled():
            draft_id = derive_draft_id(chat_id, message_id)
            draft_initial = thinking_phases(ui_lang)[0][1]
            ok, res = self.streamer.send_draft(
                chat_id,
                draft_id,
                draft_initial,
                thread_id=thread_id,
                can_stop=True,
                now=current_ts,
            )
            if ok or res.get("rate_limited"):
                self.store.update_dict(
                    self.store.paths.thinking,
                    lambda cur: {
                        **cur,
                        key: {
                            "chat_id": chat_id,
                            "mode": "draft",
                            "draft_id": draft_id,
                            "bubble_id": None,
                            "thread_id": thread_id,
                            "start": current_ts,
                            "done": False,
                            "last_edit": current_ts if ok else 0.0,
                            "last_phase": draft_initial if ok else "",
                            "lang": ui_lang,
                        },
                    },
                )
                return None

        # Bubble path: groups, inline, streaming disabled, or sendMessageDraft rejected.
        return self._start_bubble(
            key=key,
            chat_id=chat_id,
            message_id=message_id,
            send_fn=send_fn,
            ui_lang=ui_lang,
            thread_id=thread_id,
            now=current_ts,
        )

    def _start_bubble(
        self,
        *,
        key: str,
        chat_id: int | str,
        message_id: int | str | None,
        send_fn: Callable[..., ApiResponse],
        ui_lang: str,
        thread_id: int | None,
        now: float,
        phase_text: str | None = None,
    ) -> int | None:
        label = phase_text or t("thinking.initial", ui_lang)
        res = send_fn(
            chat_id,
            label,
            reply_to=message_id,
            silent=True,
            buttons=[[{"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}]],
        )
        result = res.get("result")
        bubble_id = result.get("message_id") if isinstance(result, dict) else None
        self.store.update_dict(
            self.store.paths.thinking,
            lambda cur: {
                **cur,
                key: {
                    "chat_id": chat_id,
                    "mode": "bubble",
                    "draft_id": None,
                    "bubble_id": bubble_id,
                    "thread_id": thread_id,
                    "start": float(cur.get(key, {}).get("start", now))
                    if isinstance(cur.get(key), dict)
                    else now,
                    "done": False,
                    "last_edit": now,
                    "last_phase": label,
                    "lang": ui_lang,
                },
            },
        )
        return int(bubble_id) if isinstance(bubble_id, int) else None

    def update_phase(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        text: str,
        progress: int | None = None,
        *,
        now: float | None = None,
    ) -> None:
        """Override live thinking label, log progress, and push immediate draft update."""
        label = text
        if progress is not None:
            clamped = max(0, min(100, int(progress)))
            filled = round(clamped / 10)
            label += f"\n{'▰' * filled}{'▱' * (10 - filled)} {clamped}%"
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"
        current_ts = float(now) if now is not None else self._clock()
        matched_drafts: list[tuple[str, dict[str, Any]]] = []

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            for k, v in cur.items():
                if not isinstance(v, dict):
                    continue
                is_match = (
                    (k == target_key)
                    if target_key is not None
                    else (k.startswith(chat_prefix) and not v.get("done"))
                )
                if is_match:
                    updated = {**v, "phase": label}
                    out[k] = updated
                    if not updated.get("done") and updated.get("mode") == "draft":
                        matched_drafts.append((k, updated))
            return out

        self.store.update_dict(self.store.paths.thinking, _apply)
        self.store.append_jsonl_locked(
            self.store.paths.progress,
            [{"ts": current_ts, "task": task_id, "chat_id": chat_id, "phase": text}],
        )

        # Immediately push phase update to active draft (subject to per-chat rate limiter).
        for key, rec in matched_drafts:
            src = key.split(":")[-1]
            if self.store.is_cancelled(chat_id, src):
                continue
            draft_id = rec.get("draft_id")
            if not isinstance(draft_id, int) or draft_id <= 0:
                continue
            raw_thread = rec.get("thread_id")
            thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
            ok, res = self.streamer.send_draft(
                chat_id,
                draft_id,
                label,
                thread_id=thread_id,
                can_stop=True,
                now=current_ts,
            )
            if ok:
                self._record_draft_edit(key, current_ts, label)
            elif not res.get("rate_limited") and not res.get("skipped"):
                self._disable_draft_for_task(key)

    def consume_state(
        self,
        chat_id: int | str,
        task_id: int | str | None,
    ) -> ThinkingState:
        """Atomically mark thinking done, clear pending, and return full ThinkingState."""
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"
        found_bubble: list[int | None] = [None]
        found_start: list[float | None] = [None]
        found_draft: list[int | None] = [None]
        found_mode: list[str] = ["bubble"]
        found_thread: list[int | None] = [None]

        def _mark_done(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            matched_keys: list[str] = []
            for k, v in cur.items():
                if not isinstance(v, dict):
                    continue
                if target_key is not None:
                    if k == target_key:
                        matched_keys.append(k)
                elif k.startswith(chat_prefix) and not v.get("done"):
                    matched_keys.append(k)
            for k in matched_keys:
                rec = dict(cur[k])
                if not rec.get("done") and isinstance(rec.get("bubble_id"), int):
                    found_bubble[0] = int(rec["bubble_id"])
                if isinstance(rec.get("draft_id"), int) and rec["draft_id"] > 0:
                    found_draft[0] = int(rec["draft_id"])
                if isinstance(rec.get("mode"), str):
                    found_mode[0] = str(rec["mode"])
                if isinstance(rec.get("thread_id"), int):
                    found_thread[0] = int(rec["thread_id"])
                if isinstance(rec.get("start"), (int, float)):
                    found_start[0] = float(rec["start"])
                rec["done"] = True
                out[k] = rec
            return out

        if target_key is not None:
            with suppress(OSError), file_lock(self._bubble_lock_path(target_key)):
                self.store.update_dict(self.store.paths.thinking, _mark_done)
        else:
            with suppress(OSError):
                self.store.update_dict(self.store.paths.thinking, _mark_done)

        if task_id is not None:
            pending = self.store.read_pending()
            if target_key is not None and target_key in pending and found_start[0] is None:
                found_start[0] = pending[target_key]
            self.store.clear_pending(chat_id, task_id)

        return ThinkingState(
            bubble_id=found_bubble[0],
            start_ts=found_start[0],
            draft_id=found_draft[0],
            mode=found_mode[0],
            thread_id=found_thread[0],
        )

    def consume(
        self,
        chat_id: int | str,
        task_id: int | str | None,
    ) -> tuple[int | None, float | None]:
        """Backward-compatible wrapper returning `(bubble_id, start_ts)`."""
        state = self.consume_state(chat_id, task_id)
        return state.bubble_id, state.start_ts

    def resolve_active_key(
        self,
        chat_id: int | str,
        *,
        draft_id: int | None = None,
        message_id: int | None = None,
    ) -> str | None:
        """Match a `stopped_message_generation` update to the active task key in `chat_id`."""
        snapshot = self.store.read_dict(self.store.paths.thinking)
        prefix = f"{chat_id}:"
        active_items: list[tuple[str, dict[str, Any]]] = [
            (k, v)
            for k, v in snapshot.items()
            if k.startswith(prefix) and isinstance(v, dict) and not v.get("done")
        ]
        if not active_items:
            return None

        if draft_id is not None:
            for k, v in active_items:
                if v.get("draft_id") == draft_id:
                    return k

        if message_id is not None:
            exact = task_key(chat_id, message_id)
            for k, _v in active_items:
                if k == exact:
                    return k

        # Tie-breaker: most recently started active streaming draft in this chat.
        draft_items = [(k, v) for k, v in active_items if v.get("mode") == "draft"]
        pool = draft_items or active_items
        best_key, _ = max(pool, key=lambda pair: float(pair[1].get("start", 0.0)))
        return best_key

    def cleanup_bubble(self, chat_id: int | str, bubble_id: int | None) -> None:
        """Delete a leftover thinking bubble (or strip its Stop button if delete fails)."""
        if bubble_id is None:
            return
        res = self.transport.call(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": bubble_id},
            no_log=True,
        )
        if not res.get("ok"):
            self.transport.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": bubble_id,
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )

    def _default_fallback_send(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to: int | str | None = None,
        silent: bool = True,
        buttons: list[list[dict[str, Any]]] | None = None,
    ) -> ApiResponse:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_notification": silent,
        }
        if reply_to is not None:
            with suppress(TypeError, ValueError):
                payload["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
        if buttons:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        return self.transport.call("sendMessage", payload, no_log=True)

    def tick(
        self,
        now: float | None = None,
        *,
        fallback_send_fn: Callable[..., ApiResponse] | None = None,
    ) -> None:
        """Advance active drafts (keepalive/phase/fallback) and thinking bubbles."""
        current_ts = float(now) if now is not None else self._clock()
        snapshot = self.store.read_dict(self.store.paths.thinking)
        last_send = self.store.read_last_send()

        for key, rec in list(snapshot.items()):
            if not isinstance(rec, dict) or rec.get("done"):
                continue

            mode = str(rec.get("mode") or "bubble")
            chat_id = rec.get("chat_id")
            if chat_id is None:
                continue
            start = float(rec.get("start", current_ts))

            # Stop automatically if a CLI send occurred after this task started.
            if last_send > start and str(chat_id) == str(self.config.owner_id):
                self._mark_key_done(key)
                continue

            src = key.split(":")[-1]
            if self.store.is_cancelled(chat_id, src):
                self._mark_key_done(key)
                continue

            if mode == "draft":
                self._tick_draft(key, current_ts, fallback_send_fn or self._default_fallback_send)
            else:
                self._tick_bubble(key, rec, current_ts)

    def _tick_draft(
        self,
        key: str,
        current_ts: float,
        fallback_send_fn: Callable[..., ApiResponse],
    ) -> None:
        with file_lock(self._bubble_lock_path(key)):
            latest = self.store.read_dict(self.store.paths.thinking).get(key)
            if not isinstance(latest, dict) or latest.get("done") or latest.get("mode") != "draft":
                return

            chat_id = latest["chat_id"]
            start = float(latest.get("start", current_ts))
            elapsed = current_ts - start
            ui_lang = str(latest.get("lang") or self.store.resolve_language())
            draft_id = latest.get("draft_id")
            raw_thread = latest.get("thread_id")
            thread_id = int(raw_thread) if isinstance(raw_thread, int) else None

            if not isinstance(draft_id, int) or draft_id <= 0:
                self._mark_key_done(key)
                return

            # 10-min timeout: halt drafting and send neutral note replacing the draft cleanly.
            if elapsed > self.config.timing.thinking_timeout_s:
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": t("thinking.timeout", ui_lang),
                    "parse_mode": "HTML",
                }
                if thread_id is not None and thread_id > 0:
                    payload["message_thread_id"] = thread_id
                self.transport.call("sendMessage", payload, no_log=True)
                self._mark_key_done(key)
                return

            # If streaming was disabled while task is in flight, switch cleanly to bubble.
            if not self.streamer.is_enabled():
                src_mid = key.split(":")[-1]
                self._start_bubble(
                    key=key,
                    chat_id=chat_id,
                    message_id=int(src_mid) if src_mid.isdigit() else None,
                    send_fn=fallback_send_fn,
                    ui_lang=ui_lang,
                    thread_id=thread_id,
                    now=current_ts,
                    phase_text=str(latest.get("phase") or t("thinking.initial", ui_lang)),
                )
                return

            phase = latest.get("phase")
            phases = thinking_phases(ui_lang)
            label = (
                str(phase)
                if isinstance(phase, str) and phase
                else [p for threshold, p in phases if elapsed >= threshold][-1]
            )
            last_edit = float(latest.get("last_edit", 0.0))
            last_phase = str(latest.get("last_phase") or "")

            phase_changed = label != last_phase
            keepalive_due = (
                current_ts - last_edit
            ) >= self.config.timing.draft_keepalive_interval_s
            if not phase_changed and not keepalive_due:
                return

            ok, res = self.streamer.send_draft(
                chat_id,
                draft_id,
                label,
                thread_id=thread_id,
                can_stop=True,
                now=current_ts,
            )
            if ok:
                self._record_draft_edit(key, current_ts, label)
                return
            if res.get("rate_limited"):
                # Benign coalesced skip: wait for next tick without tearing down draft mode.
                return

            # On 429 or any Telegram rejection: stop drafting for this task and fall back to bubble.
            src_mid = key.split(":")[-1]
            self._start_bubble(
                key=key,
                chat_id=chat_id,
                message_id=int(src_mid) if src_mid.isdigit() else None,
                send_fn=fallback_send_fn,
                ui_lang=ui_lang,
                thread_id=thread_id,
                now=current_ts,
                phase_text=label,
            )

    def _tick_bubble(self, key: str, rec: dict[str, Any], current_ts: float) -> None:
        if not rec.get("bubble_id"):
            return
        retry_until = rec.get("retry_until", 0)
        if isinstance(retry_until, (int, float)) and current_ts < float(retry_until):
            return

        chat_id = rec["chat_id"]
        bubble_id = int(rec["bubble_id"])
        start = float(rec.get("start", current_ts))
        elapsed = current_ts - start

        with file_lock(self._bubble_lock_path(key)):
            latest = self.store.read_dict(self.store.paths.thinking).get(key)
            if not isinstance(latest, dict) or latest.get("done"):
                return

            ui_lang = str(latest.get("lang") or self.store.resolve_language())
            if elapsed > self.config.timing.thinking_timeout_s:
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": bubble_id,
                        "text": t("thinking.timeout", ui_lang),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
                self._mark_key_done(key)
                return

            last_edit = float(latest.get("last_edit", 0))
            if current_ts - last_edit < self.config.timing.thinking_edit_interval_s:
                return

            phase = latest.get("phase")
            phases = thinking_phases(ui_lang)
            label = (
                str(phase)
                if isinstance(phase, str) and phase
                else [p for threshold, p in phases if elapsed >= threshold][-1]
            )
            dots = "." * (1 + int(current_ts) % 3)
            res = self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": bubble_id,
                    "text": f"{label}{dots}",
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        [[{"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}]]
                    ),
                },
                no_log=True,
            )

            params = res.get("parameters")
            retry_after = params.get("retry_after") if isinstance(params, dict) else None
            next_retry = (
                current_ts + max(1, min(int(retry_after), self.config.timing.retry_429_cap_s))
                if retry_after is not None
                else 0.0
            )
            self._record_edit(key, current_ts, next_retry)

    def _mark_key_done(self, target_key: str) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            return {
                k: ({**v, "done": True} if k == target_key and isinstance(v, dict) else v)
                for k, v in cur.items()
            }

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _disable_draft_for_task(self, target_key: str) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            return {
                k: (
                    {**v, "mode": "bubble", "draft_id": None}
                    if k == target_key and isinstance(v, dict)
                    else v
                )
                for k, v in cur.items()
            }

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _record_draft_edit(self, target_key: str, edit_ts: float, phase_label: str) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            return {
                k: (
                    {**v, "last_edit": edit_ts, "last_phase": phase_label}
                    if k == target_key and isinstance(v, dict)
                    else v
                )
                for k, v in cur.items()
            }

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _record_edit(self, target_key: str, edit_ts: float, retry_until: float) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            return {
                k: (
                    {**v, "last_edit": edit_ts, "retry_until": retry_until}
                    if k == target_key and isinstance(v, dict)
                    else v
                )
                for k, v in cur.items()
            }

        self.store.update_dict(self.store.paths.thinking, _apply)
