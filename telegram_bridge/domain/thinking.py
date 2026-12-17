"""Thinking animation lifecycle with atomic cleanup and race-free bubble editing."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig, task_key
from telegram_bridge.presentation.i18n import t, thinking_phases
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.locking import file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

ELAPSED_PHASES: tuple[tuple[int, str], ...] = thinking_phases("fa")


class ThinkingManager:
    """Coordinates live thinking bubbles across listener threads and tg CLI invocations."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport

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
    ) -> int | None:
        """Start a silent thinking bubble with a Stop button and persist tracking state."""
        if message_id is None:
            return None
        ui_lang = lang or self.store.resolve_language()
        key = task_key(chat_id, message_id)
        res = send_fn(
            chat_id,
            t("thinking.initial", ui_lang),
            reply_to=message_id,
            silent=True,
            buttons=[[{"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}]],
        )
        result = res.get("result")
        bubble_id = result.get("message_id") if isinstance(result, dict) else None
        now = time.time()
        self.store.update_dict(
            self.store.paths.thinking,
            lambda cur: {
                **cur,
                key: {
                    "chat_id": chat_id,
                    "bubble_id": bubble_id,
                    "start": now,
                    "done": False,
                    "last_edit": now,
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
    ) -> None:
        """Override the live thinking indicator label and log milestone progress."""
        label = text
        if progress is not None:
            clamped = max(0, min(100, int(progress)))
            filled = round(clamped / 10)
            label += f"\n{'▰' * filled}{'▱' * (10 - filled)} {clamped}%"
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            for k, v in cur.items():
                if not isinstance(v, dict):
                    continue
                if target_key is not None:
                    if k == target_key:
                        out[k] = {**v, "phase": label}
                elif k.startswith(chat_prefix) and not v.get("done"):
                    out[k] = {**v, "phase": label}
            return out

        self.store.update_dict(self.store.paths.thinking, _apply)
        self.store.append_jsonl_locked(
            self.store.paths.progress,
            [{"ts": time.time(), "task": task_id, "chat_id": chat_id, "phase": text}],
        )

    def consume(
        self,
        chat_id: int | str,
        task_id: int | str | None,
    ) -> tuple[int | None, float | None]:
        """Atomically mark thinking done, clear pending, and return `(bubble_id, start_ts)`.

        When `task_id` is provided, only that exact `chat_id:task_id` is consumed.
        When `task_id` is None, only active entries belonging to `chat_id` are marked done,
        returning the bubble only if unambiguously matched.
        """
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"
        found_bubble: list[int | None] = [None]
        found_start: list[float | None] = [None]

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
                if isinstance(rec.get("start"), (int, float)):
                    found_start[0] = float(rec["start"])
                rec["done"] = True
                out[k] = rec
            return out

        # Acquire per-bubble lock when task_id is known so _thinker cannot race an edit.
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

        return found_bubble[0], found_start[0]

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

    def tick(self, now: float | None = None) -> None:
        """Advance active thinking bubbles (timeout, last_send stop, 429 backoff)."""
        current_ts = now if now is not None else time.time()
        snapshot = self.store.read_dict(self.store.paths.thinking)
        last_send = self.store.read_last_send()

        for key, rec in list(snapshot.items()):
            if not isinstance(rec, dict) or rec.get("done") or not rec.get("bubble_id"):
                continue
            retry_until = rec.get("retry_until", 0)
            if isinstance(retry_until, (int, float)) and current_ts < float(retry_until):
                continue

            start = float(rec.get("start", current_ts))
            chat_id = rec["chat_id"]
            bubble_id = int(rec["bubble_id"])

            # Stop automatically if a CLI send occurred after this task started.
            if last_send > start and str(chat_id) == str(self.config.owner_id):
                self._mark_key_done(key)
                continue

            elapsed = current_ts - start
            with file_lock(self._bubble_lock_path(key)):
                # Re-verify under lock that consume_thinking hasn't already completed this bubble.
                latest = self.store.read_dict(self.store.paths.thinking).get(key)
                if not isinstance(latest, dict) or latest.get("done"):
                    continue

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
                    continue

                last_edit = float(latest.get("last_edit", 0))
                if current_ts - last_edit < self.config.timing.thinking_edit_interval_s:
                    continue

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
