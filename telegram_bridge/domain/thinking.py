"""Honest single-bubble status lifecycle with real stages, verbosity tiers, and draft opt-in.

Design invariants:
- Default transport is a single silent (`disable_notification=True`) status bubble edited in place
  via Hermes-style `send_or_update_status` with `(chat_id, status_key) -> message_id` cache.
- Permanent edit failures (deleted / too old / not found) drop the cache entry and repost fresh;
  benign `"message is not modified"` and transient `429` keep the cache entry intact.
- "Allow" / approval wording may appear ONLY when an unexpired approval card exists in
  `approvals.json` for that chat/task. Never guessed from a timer.
- Raw tool arguments, CLI flags, commands, and secrets are stripped before entering status text.
- Progress verbosity supports `quiet | normal | verbose | log` (unrecognized values fail quiet).
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    BridgeConfig,
    StatusVerbosity,
    normalize_status_verbosity,
    task_key,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.streaming import DraftStreamer, derive_draft_id
from telegram_bridge.errors import ErrorClass, classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.presentation.i18n import bidi_ltr, t, thinking_phases
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.locking import file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

ELAPSED_PHASES: tuple[tuple[int, str], ...] = thinking_phases("fa")

_LOGGER = get_logger("telegram_bridge.thinking")
_FLAG_ARGS_RE = re.compile(r"\s+--?[A-Za-z0-9_-]+(?:=[^\s\"']+|(?:\s+[^\s\"'-][^\s\"']*))?")
_SHELL_OPS_RE = re.compile(r"\s*(?:\|\||&&|[|;><]).*$")
_QUOTED_ARG_RE = re.compile(r"(['\"]).*?\1")
_MULTI_SPACE_RE = re.compile(r"\s+")
_MAX_STEPS = 6


def sanitize_status_detail(raw: str, *, max_len: int = 60) -> str:
    """Scrub secrets and strip raw CLI flags, quoted arguments, and shell tails."""
    if not raw:
        return ""
    scrubbed = scrub_secrets(str(raw))
    first_line = next((ln.strip() for ln in scrubbed.splitlines() if ln.strip()), "")
    if not first_line:
        return ""
    cleaned = _SHELL_OPS_RE.sub("", first_line)
    cleaned = _QUOTED_ARG_RE.sub("", cleaned)
    cleaned = _FLAG_ARGS_RE.sub("", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" \t—-:")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 1)].rstrip() + "…"
    return cleaned


def _format_remaining(seconds: float) -> str:
    secs = max(0, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins > 0:
        return f"{mins}:{rem:02d}"
    return f"{rem}s"


def _is_not_modified(res: Mapping[str, Any]) -> bool:
    return "message is not modified" in str(res.get("description") or "").lower()


def _is_transient_edit_error(res: Mapping[str, Any]) -> bool:
    err_cls = classify_api_error(res)
    return err_cls in (
        ErrorClass.RATE_LIMIT,
        ErrorClass.TELEGRAM_5XX,
        ErrorClass.NETWORK_TIMEOUT,
    )


@dataclass(frozen=True, slots=True)
class ThinkingState:
    """Snapshot returned when consuming an active thinking entry."""

    bubble_id: int | None
    start_ts: float | None
    draft_id: int | None
    mode: str
    thread_id: int | None


class ThinkingManager:
    """Coordinates single-bubble in-place status edits, quiet/log modes, and draft opt-in."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        streamer: DraftStreamer | None = None,
        approvals: ApprovalService | None = None,
        presence: PresenceService | None = None,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self._clock = clock_fn
        self.streamer = streamer or DraftStreamer(config, store, transport, clock_fn=clock_fn)
        self.approvals = approvals or ApprovalService(config, store)
        self.presence = presence or PresenceService(config, store, clock_fn=clock_fn)
        self._status_cache: dict[tuple[str, str], int] = {}

    def _bubble_lock_path(self, key: str) -> Path:
        safe = key.replace(":", "_").replace("/", "_")
        return self.store.paths.state_dir / f"bubble_{safe}.lock"

    def _effective_verbosity(self) -> StatusVerbosity:
        settings = self.store.get_settings()
        return normalize_status_verbosity(settings.get("status_verbosity", "normal"))

    def _heartbeat_is_asleep_or_dormant(self) -> bool:
        hb = self.store.read_dict(self.store.paths.heartbeat)
        if hb.get("dormant"):
            return True
        state = str(hb.get("state") or "")
        return state in ("dormant_manual_wake", "sleep_allowed", "asleep_unknown")

    def resolve_stage(
        self,
        key: str,
        rec: Mapping[str, Any],
        now: float,
    ) -> tuple[str, dict[str, Any]]:
        """Determine the honest real stage for an active task from persistent state."""
        chat_id = rec.get("chat_id", self.config.owner_id)
        src = key.split(":")[-1]
        start = float(rec.get("start", now))
        elapsed = max(0.0, now - start)

        # 1. Grounded approval check — ONLY source allowed to trigger Allow/approval wording.
        pending_appr = self.approvals.get_pending_for(chat_id, src, now=now)
        if pending_appr is not None:
            rem_s = max(0.0, float(pending_appr.get("expires") or now) - now)
            title = sanitize_status_detail(str(pending_appr.get("title") or ""), max_len=48)
            return "waiting_approval", {
                "title": title,
                "remaining": _format_remaining(rem_s),
                "remaining_s": rem_s,
            }

        # 2. Explicit tool reported by worker.
        tool = str(rec.get("tool") or "").strip()
        if tool:
            return "running_tool", {"tool": tool}

        # 3. Explicit phase reported by worker.
        phase = str(rec.get("phase") or "").strip()
        if phase:
            return "worker_running", {"phase": phase}

        # 4. Task still sitting in inbox/overflow queue.
        if self.store.is_task_in_inbox(chat_id, src):
            snap = self.presence.snapshot(now)
            if not snap.muse_verified_online and (
                elapsed >= self.config.timing.wake_grace_s or self._heartbeat_is_asleep_or_dormant()
            ):
                return "muse_asleep_queued", {}
            return "queued", {}

        # 5. Drained from inbox and running without explicit tool name yet.
        return "worker_running", {}

    def render_status_text(
        self,
        stage: str,
        info: Mapping[str, Any],
        ui_lang: str,
        *,
        verbosity: StatusVerbosity,
        steps: Sequence[str] = (),
        busy_ack: bool = False,
        busy_tip: bool = False,
    ) -> str:
        """Render localized status text for the single in-place bubble (no raw args)."""
        if stage == "waiting_approval":
            title = html.escape(str(info.get("title") or ""))
            rem = bidi_ltr(str(info.get("remaining") or "0s"))
            if title:
                base = t(
                    "status.stage.waiting_approval_titled",
                    ui_lang,
                    title=title,
                    remaining=rem,
                )
            else:
                base = t("status.stage.waiting_approval", ui_lang, remaining=rem)
        elif stage == "running_tool":
            tool_name = bidi_ltr(html.escape(str(info.get("tool") or "")))
            base = t("status.stage.running_tool", ui_lang, tool=tool_name)
        elif stage == "muse_asleep_queued":
            base = t("status.stage.muse_asleep_queued", ui_lang)
        elif stage == "queued":
            key_name = "status.stage.busy_queued" if busy_ack else "status.stage.queued"
            base = t(key_name, ui_lang)
            if busy_tip:
                base += "\n" + t("status.stage.busy_tip", ui_lang)
        else:
            phase = str(info.get("phase") or "").strip()
            base = phase if phase else t("status.stage.worker_running", ui_lang)

        if verbosity == "verbose" and steps:
            tail = [f"• {html.escape(s)}" for s in list(steps)[-5:] if s]
            if tail:
                base += "\n" + "\n".join(tail)
        return base

    def _render_timeout_text(self, key: str, rec: Mapping[str, Any], now: float) -> str:
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        stage, info = self.resolve_stage(key, rec, now)
        if stage == "waiting_approval":
            rem = bidi_ltr(str(info.get("remaining") or "0s"))
            return t("thinking.timeout.approval", ui_lang, remaining=rem)
        if stage == "muse_asleep_queued" or stage == "queued":
            return t("thinking.timeout.asleep", ui_lang)
        return t("thinking.timeout.working", ui_lang)

    def send_or_update_status(
        self,
        chat_id: int | str,
        status_key: str,
        text: str,
        *,
        reply_to: int | str | None = None,
        thread_id: int | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        send_fn: Callable[..., ApiResponse] | None = None,
        cached_message_id: int | None = None,
    ) -> tuple[int | None, float]:
        """Hermes-style single status bubble editor with cache drop-on-permanent-failure.

        Returns `(message_id, retry_after_s)`. Always silent (`disable_notification=True`).
        """
        cache_key = (str(chat_id), status_key)
        mid = self._status_cache.get(cache_key)
        if mid is None and isinstance(cached_message_id, int):
            mid = cached_message_id
            self._status_cache[cache_key] = mid

        markup = (
            build_keyboard(buttons, limits=self.config.limits) if buttons else build_keyboard([])
        )

        if mid is not None:
            res = self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": mid,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
                no_log=True,
            )
            if res.get("ok") or _is_not_modified(res):
                return mid, 0.0
            if _is_transient_edit_error(res):
                params = res.get("parameters")
                retry_after = params.get("retry_after") if isinstance(params, dict) else None
                delay = max(1.0, float(retry_after)) if retry_after is not None else 5.0
                return mid, delay
            # Permanent edit failure (deleted/too old/not found): drop cache and repost fresh.
            self._status_cache.pop(cache_key, None)

        sender = send_fn or self._default_fallback_send
        send_kwargs: dict[str, Any] = {
            "reply_to": reply_to,
            "silent": True,
            "buttons": buttons,
        }
        if thread_id is not None and thread_id > 0:
            send_kwargs["thread_id"] = thread_id
        try:
            res = sender(chat_id, text, **send_kwargs)
        except TypeError:
            send_kwargs.pop("thread_id", None)
            res = sender(chat_id, text, **send_kwargs)
        result = res.get("result")
        new_mid = (
            int(result["message_id"])
            if isinstance(result, dict) and isinstance(result.get("message_id"), int)
            else None
        )
        if new_mid is not None:
            self._status_cache[cache_key] = new_mid
        return new_mid, 0.0

    def start(
        self,
        chat_id: int | str,
        message_id: int | str | None,
        send_fn: Callable[..., ApiResponse],
        *,
        lang: str | None = None,
        thread_id: int | None = None,
        concurrent: bool = False,
        now: float | None = None,
    ) -> int | None:
        """Initialize status tracking respecting verbosity tier and opt-in draft streaming."""
        if message_id is None:
            return None
        ui_lang = lang or self.store.resolve_language()
        key = task_key(chat_id, message_id)
        current_ts = float(now) if now is not None else self._clock()
        settings = self.store.get_settings()
        verbosity = normalize_status_verbosity(settings.get("status_verbosity", "normal"))
        busy_ack = bool(concurrent and settings.get("busy_ack", True))
        busy_tip = bool(busy_ack and self.store.mark_busy_tip_shown())

        # Quiet & log modes emit zero chat bubbles and zero drafts.
        if verbosity in ("quiet", "log"):
            self.store.update_dict(
                self.store.paths.thinking,
                lambda cur: {
                    **cur,
                    key: {
                        "chat_id": chat_id,
                        "mode": "silent",
                        "draft_id": None,
                        "bubble_id": None,
                        "thread_id": thread_id,
                        "start": current_ts,
                        "done": False,
                        "last_edit": 0.0,
                        "last_phase": "",
                        "stage": "queued",
                        "verbosity": verbosity,
                        "steps": [],
                        "worker_active": False,
                        "busy_ack_shown": busy_ack,
                        "lang": ui_lang,
                    },
                },
            )
            return None

        initial_text = self.render_status_text(
            "queued",
            {},
            ui_lang,
            verbosity=verbosity,
            busy_ack=busy_ack,
            busy_tip=busy_tip,
        )

        # Opt-in private-chat draft streaming (default is single edited bubble).
        if self.streamer.is_private_owner_chat(chat_id) and self.streamer.is_enabled():
            draft_id = derive_draft_id(chat_id, message_id)
            ok, res = self.streamer.send_draft(
                chat_id,
                draft_id,
                initial_text,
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
                            "last_phase": initial_text if ok else "",
                            "stage": "queued",
                            "verbosity": verbosity,
                            "steps": [],
                            "worker_active": False,
                            "busy_ack_shown": busy_ack,
                            "lang": ui_lang,
                        },
                    },
                )
                return None

        return self._start_bubble(
            key=key,
            chat_id=chat_id,
            message_id=message_id,
            send_fn=send_fn,
            ui_lang=ui_lang,
            thread_id=thread_id,
            now=current_ts,
            phase_text=initial_text,
            verbosity=verbosity,
            busy_ack=busy_ack,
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
        verbosity: StatusVerbosity | None = None,
        busy_ack: bool = False,
    ) -> int | None:
        eff_verbosity = verbosity or self._effective_verbosity()
        label = phase_text or t("status.stage.queued", ui_lang)
        buttons = [[{"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}]]
        bubble_id, _retry = self.send_or_update_status(
            chat_id,
            key,
            label,
            reply_to=message_id,
            thread_id=thread_id,
            buttons=buttons,
            send_fn=send_fn,
        )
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
                    "stage": str(cur.get(key, {}).get("stage") or "queued")
                    if isinstance(cur.get(key), dict)
                    else "queued",
                    "tool": str(cur.get(key, {}).get("tool") or "")
                    if isinstance(cur.get(key), dict)
                    else "",
                    "steps": list(cur.get(key, {}).get("steps") or [])
                    if isinstance(cur.get(key), dict)
                    else [],
                    "verbosity": eff_verbosity,
                    "worker_active": bool(cur.get(key, {}).get("worker_active", False))
                    if isinstance(cur.get(key), dict)
                    else False,
                    "busy_ack_shown": busy_ack,
                    "lang": ui_lang,
                },
            },
        )
        return bubble_id

    def update_phase(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        text: str,
        progress: int | None = None,
        *,
        tool: str | None = None,
        now: float | None = None,
    ) -> None:
        """Record sanitized worker progress/tool, mark Muse verified online, & update status."""
        clean_text = sanitize_status_detail(text, max_len=80)
        clean_tool = sanitize_status_detail(tool, max_len=40) if tool else ""
        label = clean_text
        if progress is not None:
            clamped = max(0, min(100, int(progress)))
            filled = round(clamped / 10)
            bar = f"{'▰' * filled}{'▱' * (10 - filled)} {clamped}%"
            label = f"{clean_text}\n{bar}" if clean_text else bar
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"
        current_ts = float(now) if now is not None else self._clock()
        verbosity = self._effective_verbosity()

        # Worker reporting phase/tool is a verified Muse-side liveness signal.
        self.presence.record_verified_muse_activity(source="worker_phase", now=current_ts)

        matched_records: list[tuple[str, dict[str, Any]]] = []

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
                if not is_match:
                    continue
                steps = [str(s) for s in (v.get("steps") or []) if isinstance(s, str)]
                step_entry = (
                    f"{clean_tool}: {clean_text}"
                    if (clean_tool and clean_text)
                    else (clean_text or clean_tool)
                )
                if step_entry and (not steps or steps[-1] != step_entry):
                    steps = [*steps, step_entry][-_MAX_STEPS:]
                updated = {
                    **v,
                    "phase": label,
                    "tool": clean_tool or str(v.get("tool") or ""),
                    "stage": "running_tool" if clean_tool else "worker_running",
                    "steps": steps,
                    "worker_active": True,
                }
                out[k] = updated
                if not updated.get("done"):
                    matched_records.append((k, updated))
            return out

        self.store.update_dict(self.store.paths.thinking, _apply)
        self.store.append_jsonl_locked(
            self.store.paths.progress,
            [{"ts": current_ts, "task": task_id, "chat_id": chat_id, "phase": clean_text}],
        )
        self.store.append_jsonl_locked(
            self.store.paths.tool_progress,
            [
                {
                    "ts": current_ts,
                    "chat_id": chat_id,
                    "task": task_id,
                    "tool": clean_tool,
                    "phase": clean_text,
                    "progress": progress,
                }
            ],
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "tool_progress",
            task_key=target_key or chat_prefix,
            tool=clean_tool or None,
            verbosity=verbosity,
        )

        # quiet and log modes NEVER send/edit chat bubbles or drafts.
        if verbosity in ("quiet", "log"):
            return

        for key, rec in matched_records:
            src = key.split(":")[-1]
            if self.store.is_cancelled(chat_id, src):
                continue
            mode = str(rec.get("mode") or "bubble")
            if mode == "silent":
                continue
            ui_lang = str(rec.get("lang") or self.store.resolve_language())
            stage, info = self.resolve_stage(key, rec, current_ts)
            rendered = self.render_status_text(
                stage,
                info,
                ui_lang,
                verbosity=verbosity,
                steps=rec.get("steps") or (),
            )
            if mode == "draft":
                draft_id = rec.get("draft_id")
                if not isinstance(draft_id, int) or draft_id <= 0:
                    continue
                raw_thread = rec.get("thread_id")
                thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
                ok, res = self.streamer.send_draft(
                    chat_id,
                    draft_id,
                    rendered,
                    thread_id=thread_id,
                    can_stop=True,
                    now=current_ts,
                )
                if ok:
                    self._record_draft_edit(key, current_ts, rendered)
                elif not res.get("rate_limited") and not res.get("skipped"):
                    self._disable_draft_for_task(key)
            else:
                self._push_bubble_update(key, rec, rendered, current_ts, stage)

    def refresh_task_status(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        *,
        now: float | None = None,
    ) -> None:
        """Immediately refresh a task's status bubble (e.g. when an approval is created/expired)."""
        if task_id is None:
            return
        current_ts = float(now) if now is not None else self._clock()
        verbosity = self._effective_verbosity()
        if verbosity in ("quiet", "log"):
            return
        key = task_key(chat_id, task_id)
        rec = self.store.read_dict(self.store.paths.thinking).get(key)
        if not isinstance(rec, dict) or rec.get("done") or rec.get("mode") == "silent":
            return
        if self.store.is_cancelled(chat_id, task_id):
            return
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        stage, info = self.resolve_stage(key, rec, current_ts)
        rendered = self.render_status_text(
            stage,
            info,
            ui_lang,
            verbosity=verbosity,
            steps=rec.get("steps") or (),
        )
        if rec.get("mode") == "draft":
            draft_id = rec.get("draft_id")
            if isinstance(draft_id, int) and draft_id > 0:
                raw_thread = rec.get("thread_id")
                thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
                ok, _ = self.streamer.send_draft(
                    chat_id,
                    draft_id,
                    rendered,
                    thread_id=thread_id,
                    can_stop=True,
                    now=current_ts,
                )
                if ok:
                    self._record_draft_edit(key, current_ts, rendered)
        else:
            self._push_bubble_update(key, rec, rendered, current_ts, stage)

    def _push_bubble_update(
        self,
        key: str,
        rec: Mapping[str, Any],
        rendered: str,
        current_ts: float,
        stage: str,
    ) -> None:
        chat_id = rec.get("chat_id", self.config.owner_id)
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        raw_bid = rec.get("bubble_id")
        cached_bid = int(raw_bid) if isinstance(raw_bid, int) else None
        raw_thread = rec.get("thread_id")
        thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
        src_mid = key.split(":")[-1]
        reply_to = int(src_mid) if src_mid.isdigit() else None
        buttons = [[{"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}]]
        new_bid, retry_after = self.send_or_update_status(
            chat_id,
            key,
            rendered,
            reply_to=reply_to,
            thread_id=thread_id,
            buttons=buttons,
            cached_message_id=cached_bid,
        )
        next_retry = current_ts + retry_after if retry_after > 0 else 0.0

        def _record(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(key)
            if not isinstance(existing, dict):
                return cur
            return {
                **cur,
                key: {
                    **existing,
                    "bubble_id": new_bid,
                    "last_edit": current_ts,
                    "last_phase": rendered,
                    "stage": stage,
                    "retry_until": next_retry,
                },
            }

        self.store.update_dict(self.store.paths.thinking, _record)
        log_event(_LOGGER, logging.DEBUG, "status_updated", task_key=key, stage=stage)

    def reconcile_on_startup(self, now: float | None = None) -> int:
        """Reconcile in-flight thinking entries after listener restart/sleep.

        - Hydrates `_status_cache` for still-active bubbles so they are edited, not duplicated.
        - Cleans up cancelled, already-answered, or expired entries (stripping stale Stop buttons).
        """
        current_ts = float(now) if now is not None else self._clock()
        snapshot = self.store.read_dict(self.store.paths.thinking)
        last_send = self.store.read_last_send()
        cleaned = 0
        hydrated = 0

        for key, rec in list(snapshot.items()):
            if not isinstance(rec, dict) or rec.get("done"):
                continue
            chat_id = rec.get("chat_id")
            if chat_id is None:
                continue
            src = key.split(":")[-1]
            start = float(rec.get("start", current_ts))
            elapsed = current_ts - start
            raw_bid = rec.get("bubble_id")
            bubble_id = int(raw_bid) if isinstance(raw_bid, int) else None

            already_sent = last_send > start and str(chat_id) == str(self.config.owner_id)
            cancelled = self.store.is_cancelled(chat_id, src, now=current_ts)
            expired = elapsed > self.config.timing.thinking_timeout_s

            if already_sent or cancelled or expired:
                if bubble_id is not None:
                    if expired and not already_sent and not cancelled:
                        timeout_text = self._render_timeout_text(key, rec, current_ts)
                        self.transport.call(
                            "editMessageText",
                            {
                                "chat_id": chat_id,
                                "message_id": bubble_id,
                                "text": timeout_text,
                                "parse_mode": "HTML",
                                "reply_markup": build_keyboard([]),
                            },
                            no_log=True,
                        )
                    else:
                        self.transport.call(
                            "editMessageReplyMarkup",
                            {
                                "chat_id": chat_id,
                                "message_id": bubble_id,
                                "reply_markup": build_keyboard([]),
                            },
                            no_log=True,
                        )
                self._mark_key_done(key)
                self.store.clear_pending(chat_id, src)
                self._status_cache.pop((str(chat_id), key), None)
                cleaned += 1
            elif bubble_id is not None:
                self._status_cache[(str(chat_id), key)] = bubble_id
                hydrated += 1

        if cleaned or hydrated:
            log_event(
                _LOGGER,
                logging.INFO,
                "startup_reconciled",
                cleaned=cleaned,
                hydrated=hydrated,
            )
        return cleaned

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
        matched_out: list[str] = []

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
                matched_out.append(k)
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

        for k in matched_out:
            self._status_cache.pop((str(chat_id), k), None)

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
        thread_id: int | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
    ) -> ApiResponse:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_notification": silent,
        }
        if isinstance(thread_id, int) and thread_id > 0:
            payload["message_thread_id"] = thread_id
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
        """Advance active status bubbles/drafts honestly using real stages (zero dot spam)."""
        current_ts = float(now) if now is not None else self._clock()
        snapshot = self.store.read_dict(self.store.paths.thinking)
        last_send = self.store.read_last_send()
        verbosity = self._effective_verbosity()

        for key, rec in list(snapshot.items()):
            if not isinstance(rec, dict) or rec.get("done"):
                continue

            mode = str(rec.get("mode") or "bubble")
            chat_id = rec.get("chat_id")
            if chat_id is None:
                continue
            start = float(rec.get("start", current_ts))

            if last_send > start and str(chat_id) == str(self.config.owner_id):
                self._mark_key_done(key)
                self._status_cache.pop((str(chat_id), key), None)
                continue

            src = key.split(":")[-1]
            if self.store.is_cancelled(chat_id, src):
                self._mark_key_done(key)
                self._status_cache.pop((str(chat_id), key), None)
                continue

            if mode == "silent" or verbosity in ("quiet", "log"):
                if (current_ts - start) > self.config.timing.thinking_timeout_s:
                    self._mark_key_done(key)
                continue

            if mode == "draft":
                self._tick_draft(
                    key,
                    current_ts,
                    fallback_send_fn or self._default_fallback_send,
                    verbosity=verbosity,
                )
            else:
                self._tick_bubble(key, rec, current_ts, verbosity=verbosity)

    def _tick_draft(
        self,
        key: str,
        current_ts: float,
        fallback_send_fn: Callable[..., ApiResponse],
        *,
        verbosity: StatusVerbosity,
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

            if elapsed > self.config.timing.thinking_timeout_s:
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": self._render_timeout_text(key, latest, current_ts),
                    "parse_mode": "HTML",
                    "disable_notification": True,
                }
                if thread_id is not None and thread_id > 0:
                    payload["message_thread_id"] = thread_id
                self.transport.call("sendMessage", payload, no_log=True)
                self._mark_key_done(key)
                return

            if not self.streamer.is_enabled():
                src_mid = key.split(":")[-1]
                stage, info = self.resolve_stage(key, latest, current_ts)
                rendered = self.render_status_text(
                    stage,
                    info,
                    ui_lang,
                    verbosity=verbosity,
                    steps=latest.get("steps") or (),
                )
                self._start_bubble(
                    key=key,
                    chat_id=chat_id,
                    message_id=int(src_mid) if src_mid.isdigit() else None,
                    send_fn=fallback_send_fn,
                    ui_lang=ui_lang,
                    thread_id=thread_id,
                    now=current_ts,
                    phase_text=rendered,
                    verbosity=verbosity,
                )
                return

            stage, info = self.resolve_stage(key, latest, current_ts)
            label = self.render_status_text(
                stage,
                info,
                ui_lang,
                verbosity=verbosity,
                steps=latest.get("steps") or (),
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
                return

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
                verbosity=verbosity,
            )

    def _tick_bubble(
        self,
        key: str,
        rec: dict[str, Any],
        current_ts: float,
        *,
        verbosity: StatusVerbosity,
    ) -> None:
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
                        "text": self._render_timeout_text(key, latest, current_ts),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
                self._mark_key_done(key)
                self._status_cache.pop((str(chat_id), key), None)
                return

            last_edit = float(latest.get("last_edit", 0))
            if current_ts - last_edit < self.config.timing.thinking_edit_interval_s:
                return

            stage, info = self.resolve_stage(key, latest, current_ts)
            rendered = self.render_status_text(
                stage,
                info,
                ui_lang,
                verbosity=verbosity,
                steps=latest.get("steps") or (),
                busy_ack=bool(latest.get("busy_ack_shown", False)),
            )
            last_phase = str(latest.get("last_phase") or "")
            if rendered == last_phase:
                return

            self._push_bubble_update(key, latest, rendered, current_ts, stage)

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
