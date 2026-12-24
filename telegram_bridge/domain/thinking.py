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
import uuid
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
from telegram_bridge.domain.security import validate_https_url
from telegram_bridge.domain.streaming import DraftStreamer, derive_draft_id
from telegram_bridge.errors import ErrorClass, SecurityError, classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.presentation.i18n import bidi_ltr, t, thinking_phases
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.locking import evict_thread_lock, file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

ELAPSED_PHASES: tuple[tuple[int, str], ...] = thinking_phases("fa")

_LOGGER = get_logger("telegram_bridge.thinking")
_FLAG_ARGS_RE = re.compile(r"\s+--?[A-Za-z0-9_-]+(?:=[^\s\"']+|(?:\s+[^\s\"'-][^\s\"']*))?")
_SHELL_OPS_RE = re.compile(r"\s*(?:\|\||&&|[|;><]).*$")
_QUOTED_ARG_RE = re.compile(r"(?:^|(?<=[\s=]))(['\"]).*?\1")
_MULTI_SPACE_RE = re.compile(r"\s+")
_MAX_VISIBLE_PHASES = 6
_MAX_STORED_PHASES = 50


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


def _format_elapsed(seconds: float) -> str:
    secs = max(0, int(seconds))
    mins, rem = divmod(secs, 60)
    return f"{mins:02d}:{rem:02d}"


def _elapsed_thinking_label(elapsed_s: float, ui_lang: str) -> str:
    """Return honest elapsed-only label until a real worker phase arrives (zero guessing)."""
    _ = elapsed_s
    return t("status.phase.working", ui_lang)


def _format_progress_bar(progress: int | None) -> str:
    if progress is None:
        return ""
    clamped = max(0, min(100, int(progress)))
    filled = round(clamped / 10)
    return f"{'▰' * filled}{'▱' * (10 - filled)} {clamped}%"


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
    verbosity: StatusVerbosity = "normal"
    lang: str = "fa"
    phases: tuple[dict[str, Any], ...] = ()
    source_message_id: int | None = None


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

    def is_known_asleep(self) -> bool:
        """Return True when heartbeat state indicates sleep, dormancy, or unknown asleep."""
        return self._heartbeat_is_asleep_or_dormant()

    def _normalize_phases(self, rec: Mapping[str, Any], ui_lang: str) -> list[dict[str, Any]]:
        """Return validated phase sequence list, synthesizing entries for legacy records."""
        raw_phases = rec.get("phases")
        if isinstance(raw_phases, list) and raw_phases:
            out: list[dict[str, Any]] = []
            for entry in raw_phases:
                if not isinstance(entry, Mapping):
                    continue
                text = str(entry.get("text") or "").strip()
                if not text:
                    continue
                prog_raw = entry.get("progress")
                prog = (
                    int(prog_raw)
                    if isinstance(prog_raw, (int, float)) and not isinstance(prog_raw, bool)
                    else None
                )
                ts_raw = entry.get("ts")
                ts_val = (
                    float(ts_raw)
                    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool)
                    else float(rec.get("start") or 0.0)
                )
                out.append(
                    {
                        "kind": str(entry.get("kind") or "specific"),
                        "text": text,
                        "tool": str(entry.get("tool") or "").strip(),
                        "progress": prog,
                        "ts": ts_val,
                    }
                )
            if out:
                return out

        start_ts = float(rec.get("start") or 0.0)
        synthesized: list[dict[str, Any]] = []
        raw_steps = rec.get("steps")
        if isinstance(raw_steps, list):
            for s in raw_steps:
                s_str = str(s or "").strip()
                if s_str:
                    synthesized.append(
                        {
                            "kind": "specific",
                            "text": s_str,
                            "tool": "",
                            "progress": None,
                            "ts": start_ts,
                        }
                    )
        if not synthesized:
            phase_txt = str(rec.get("phase") or "").strip()
            tool_txt = str(rec.get("tool") or "").strip()
            if phase_txt or tool_txt:
                synthesized.append(
                    {
                        "kind": "specific",
                        "text": (
                            phase_txt.splitlines()[0]
                            if phase_txt
                            else t("status.stage.running_tool", ui_lang, tool=tool_txt)
                        ),
                        "tool": tool_txt,
                        "progress": None,
                        "ts": start_ts,
                    }
                )
            else:
                key_name = (
                    "status.phase.busy_queued"
                    if rec.get("busy_ack_shown")
                    else "status.phase.queued"
                )
                synthesized.append(
                    {
                        "kind": "queued",
                        "text": t(key_name, ui_lang),
                        "tool": "",
                        "progress": None,
                        "ts": start_ts,
                    }
                )
        return synthesized

    def _has_specific_phase(
        self, rec: Mapping[str, Any], phases: Sequence[Mapping[str, Any]]
    ) -> bool:
        return bool(rec.get("has_specific_phase")) or any(
            p.get("kind") == "specific" for p in phases
        )

    def has_active_approval(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True if an unexpired approval exists in approvals.json or worker state."""
        current_ts = float(now) if now is not None else self._clock()
        if self.approvals.get_pending_for(chat_id, task_id, now=current_ts) is not None:
            return True
        if task_id is None:
            return False
        rec = self.store.read_dict(self.store.paths.thinking).get(task_key(chat_id, task_id))
        if not isinstance(rec, dict):
            return False
        active = rec.get("active_approval")
        return isinstance(active, dict) and float(active.get("expires") or 0.0) > current_ts

    def _send_approval_notification(
        self,
        chat_id: int | str,
        *,
        site: str,
        reason: str,
        ui_lang: str,
        reply_to: int | str | None = None,
        thread_id: int | None = None,
        approval_id: str = "",
    ) -> bool:
        """Send one ringing Telegram alert pointing the owner to the Muse app."""
        clean_site = sanitize_status_detail(site, max_len=64) or "Muse"
        clean_reason = sanitize_status_detail(reason, max_len=120)
        site_disp = (
            bidi_ltr(html.escape(clean_site))
            if ui_lang == "fa" and clean_site.isascii()
            else html.escape(clean_site)
        )
        if clean_reason:
            text = t(
                "approval.notify.with_reason",
                ui_lang,
                site=site_disp,
                reason=html.escape(clean_reason),
            )
        else:
            text = t("approval.notify.simple", ui_lang, site=site_disp)

        notify_appr = bool(self.store.get_settings().get("notify_approvals", True))
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_notification": not notify_appr,
        }
        if isinstance(thread_id, int) and thread_id > 0:
            payload["message_thread_id"] = thread_id
        if reply_to is not None:
            with suppress(TypeError, ValueError):
                payload["reply_parameters"] = {
                    "message_id": int(reply_to),
                    "allow_sending_without_reply": True,
                }
        has_deep_link = False
        raw_url = (self.config.muse_app_url or "").strip()
        if raw_url:
            try:
                safe_url = validate_https_url(raw_url)
            except SecurityError:
                safe_url = ""
            if safe_url:
                payload["reply_markup"] = build_keyboard(
                    [[{"text": t("approval.notify.btn_open_app", ui_lang), "url": safe_url}]],
                    limits=self.config.limits,
                )
                has_deep_link = True

        res = self.transport.call("sendMessage", payload, no_log=True)
        log_event(
            _LOGGER,
            logging.INFO,
            "approval_notified",
            approval_id=approval_id or None,
            chat_id=chat_id,
            has_reason=bool(clean_reason),
            has_deep_link=has_deep_link,
            ok=bool(res.get("ok")),
        )
        return bool(res.get("ok"))

    def _approval_info(self, key: str, rec: Mapping[str, Any], now: float) -> dict[str, Any] | None:
        chat_id = rec.get("chat_id", self.config.owner_id)
        src = key.split(":")[-1]
        pending_appr = self.approvals.get_pending_for(chat_id, src, now=now)
        if pending_appr is not None:
            expires = float(pending_appr.get("expires") or now)
            rem_s = max(0.0, expires - now)
            title = sanitize_status_detail(str(pending_appr.get("title") or ""), max_len=64)
            details = sanitize_status_detail(str(pending_appr.get("details") or ""), max_len=120)
            return {
                "id": str(pending_appr.get("id") or ""),
                "title": title,
                "site": title or "Muse",
                "reason": details,
                "remaining": _format_remaining(rem_s),
                "remaining_s": rem_s,
                "expires": expires,
                "source": "approvals_json",
                "needs_notify": not bool(pending_appr.get("notified"))
                and not isinstance(pending_appr.get("card_message_id"), int),
            }

        active = rec.get("active_approval")
        if isinstance(active, Mapping):
            expires = float(active.get("expires") or 0.0)
            if expires > now:
                rem_s = max(0.0, expires - now)
                site = sanitize_status_detail(str(active.get("site") or ""), max_len=64) or "Muse"
                reason = sanitize_status_detail(str(active.get("reason") or ""), max_len=120)
                return {
                    "id": str(active.get("id") or ""),
                    "title": site,
                    "site": site,
                    "reason": reason,
                    "remaining": _format_remaining(rem_s),
                    "remaining_s": rem_s,
                    "expires": expires,
                    "source": "worker",
                    "needs_notify": not bool(active.get("notified")),
                }
        return None

    def _maybe_notify_approval(
        self,
        key: str,
        rec: Mapping[str, Any],
        approval_info: Mapping[str, Any] | None,
        ui_lang: str,
        now: float,
    ) -> bool:
        """Fire a single ringing notification if `approval_info` has not yet been notified."""
        if approval_info is None or not approval_info.get("needs_notify"):
            return False
        source = str(approval_info.get("source") or "")
        aid = str(approval_info.get("id") or "")
        should_send = False
        if source == "approvals_json" and aid:
            should_send = self.approvals.mark_notified(aid, now=now)
        elif source == "worker":
            flipped = [False]

            def _mark(cur: dict[str, Any]) -> dict[str, Any]:
                existing = cur.get(key)
                if not isinstance(existing, dict):
                    return cur
                active = existing.get("active_approval")
                if not isinstance(active, dict):
                    return cur
                if str(active.get("id") or "") != aid:
                    return cur
                if active.get("notified"):
                    return cur
                if float(active.get("expires") or 0.0) <= now:
                    return cur
                flipped[0] = True
                return {
                    **cur,
                    key: {
                        **existing,
                        "active_approval": {**active, "notified": True, "notified_at": now},
                    },
                }

            self.store.update_dict(self.store.paths.thinking, _mark)
            should_send = flipped[0]

        if not should_send:
            return False
        chat_id = rec.get("chat_id", self.config.owner_id)
        src_mid = key.split(":")[-1]
        reply_to: int | str | None = int(src_mid) if src_mid.isdigit() else None
        raw_thread = rec.get("thread_id")
        thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
        return self._send_approval_notification(
            chat_id,
            site=str(approval_info.get("site") or approval_info.get("title") or "Muse"),
            reason=str(approval_info.get("reason") or ""),
            ui_lang=ui_lang,
            reply_to=reply_to,
            thread_id=thread_id,
            approval_id=aid,
        )

    def _sync_phases_for_tick(
        self,
        key: str,
        rec: Mapping[str, Any],
        ui_lang: str,
        now: float,
        *,
        inbox_keys: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None, bool, bool]:
        """Advance queued/generic/approval phase entries without overwriting specific phases.

        Returns `(phases, stage, approval_info, has_specific, changed)`.
        """
        chat_id = rec.get("chat_id", self.config.owner_id)
        src = key.split(":")[-1]
        start = float(rec.get("start", now))
        elapsed = max(0.0, now - start)

        phases = [dict(p) for p in self._normalize_phases(rec, ui_lang)]
        has_specific = self._has_specific_phase(rec, phases)
        approval_info = self._approval_info(key, rec, now)
        changed = False

        # Fire single ringing notification on genuinely pending approval (even if quiet/log).
        if approval_info is not None:
            self._maybe_notify_approval(key, rec, approval_info, ui_lang, now)
            tracked = rec.get("tracked_approval")
            new_tracked = {
                "id": approval_info["id"],
                "site": approval_info["site"],
                "expires": approval_info["expires"],
                "source": approval_info["source"],
            }
            if not isinstance(tracked, dict) or tracked.get("id") != new_tracked["id"]:
                self._set_tracked_approval(key, new_tracked)
        else:
            prev_raw = rec.get("tracked_approval") or rec.get("active_approval")
            if isinstance(prev_raw, dict):
                prev_site = (
                    sanitize_status_detail(str(prev_raw.get("site") or ""), max_len=64) or "Muse"
                )
                prev_expires = float(prev_raw.get("expires") or 0.0)
                if now >= prev_expires:
                    phases.append(
                        {
                            "kind": "approval_expired",
                            "text": t("status.approval.expired", ui_lang, site=prev_site),
                            "tool": "",
                            "progress": None,
                            "ts": now,
                        }
                    )
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "approval_expired",
                        approval_id=prev_raw.get("id"),
                        source=prev_raw.get("source") or "worker",
                    )
                else:
                    phases.append(
                        {
                            "kind": "approval_approved",
                            "text": t("status.approval.approved", ui_lang, site=prev_site),
                            "tool": "",
                            "progress": None,
                            "ts": now,
                        }
                    )
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "approval_resolved",
                        approval_id=prev_raw.get("id"),
                        status="approved",
                    )
                if len(phases) > _MAX_STORED_PHASES:
                    phases = phases[-_MAX_STORED_PHASES:]
                self._clear_approval_state(key)
                changed = True

        if not has_specific and approval_info is None:
            in_inbox = (
                key in inbox_keys
                if inbox_keys is not None
                else self.store.is_task_in_inbox(chat_id, src)
            )
            if in_inbox:
                snap = self.presence.snapshot(now)
                asleep = not snap.muse_verified_online and (
                    elapsed >= self.config.timing.wake_grace_s
                    or self._heartbeat_is_asleep_or_dormant()
                )
                if asleep and phases and phases[-1].get("kind") == "queued":
                    phases[-1] = {
                        **phases[-1],
                        "kind": "asleep_queued",
                        "text": t("status.phase.asleep_queued", ui_lang),
                        "ts": now,
                    }
                    changed = True
                elif (
                    snap.muse_verified_online
                    and phases
                    and phases[-1].get("kind") == "asleep_queued"
                ):
                    q_key = (
                        "status.phase.busy_queued"
                        if rec.get("busy_ack_shown")
                        else "status.phase.queued"
                    )
                    phases[-1] = {
                        **phases[-1],
                        "kind": "queued",
                        "text": t(q_key, ui_lang),
                        "ts": now,
                    }
                    changed = True
            else:
                generic_label = _elapsed_thinking_label(elapsed, ui_lang)
                if phases and phases[-1].get("kind") in ("queued", "asleep_queued"):
                    if not any(p.get("kind") == "woke" for p in phases):
                        phases.append(
                            {
                                "kind": "woke",
                                "text": t("status.phase.muse_woke", ui_lang),
                                "tool": "",
                                "progress": None,
                                "ts": now,
                            }
                        )
                    phases.append(
                        {
                            "kind": "generic",
                            "text": generic_label,
                            "tool": "",
                            "progress": None,
                            "ts": now,
                        }
                    )
                    changed = True
                elif phases and phases[-1].get("kind") == "generic":
                    if phases[-1].get("text") != generic_label:
                        phases[-1] = {**phases[-1], "text": generic_label}
                        changed = True
                elif not phases:
                    phases.append(
                        {
                            "kind": "generic",
                            "text": generic_label,
                            "tool": "",
                            "progress": None,
                            "ts": now,
                        }
                    )
                    changed = True

        if approval_info is not None:
            stage = "waiting_approval"
        elif has_specific:
            stage = "running_tool" if str(rec.get("tool") or "").strip() else "specific_phase"
        elif phases and phases[-1].get("kind") == "asleep_queued":
            stage = "muse_asleep_queued"
        elif phases and phases[-1].get("kind") == "queued":
            stage = "queued"
        else:
            stage = "worker_running"

        return phases, stage, approval_info, has_specific, changed

    def _set_tracked_approval(self, target_key: str, tracked: dict[str, Any]) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(target_key)
            if not isinstance(existing, dict):
                return cur
            return {**cur, target_key: {**existing, "tracked_approval": tracked}}

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _clear_approval_state(self, target_key: str) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(target_key)
            if not isinstance(existing, dict):
                return cur
            updated = {
                k: v
                for k, v in existing.items()
                if k not in ("active_approval", "tracked_approval")
            }
            return {**cur, target_key: updated}

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _semantic_signature(
        self,
        stage: str,
        phases: Sequence[Mapping[str, Any]],
        approval_info: Mapping[str, Any] | None,
    ) -> str:
        """Clock-independent signature so drafts skip churn when only seconds tick."""
        phase_sig = "|".join(
            f"{p.get('kind')}:{p.get('text')}:{p.get('tool')}:{p.get('progress')}" for p in phases
        )
        appr_sig = (
            f"appr:{approval_info.get('title')}:{approval_info.get('remaining')}"
            if approval_info is not None
            else ""
        )
        return f"{stage}||{phase_sig}||{appr_sig}"

    def resolve_stage(
        self,
        key: str,
        rec: Mapping[str, Any],
        now: float,
        *,
        inbox_keys: set[str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Determine the honest real stage for an active task from persistent state."""
        chat_id = rec.get("chat_id", self.config.owner_id)
        src = key.split(":")[-1]
        start = float(rec.get("start", now))
        elapsed = max(0.0, now - start)

        # 1. Grounded approval check — ONLY source allowed to trigger Allow/approval wording.
        approval_info = self._approval_info(key, rec, now)
        if approval_info is not None:
            return "waiting_approval", approval_info

        # 2. Explicit tool reported by worker.
        tool = str(rec.get("tool") or "").strip()
        if tool:
            return "running_tool", {"tool": tool}

        # 3. Explicit phase reported by worker.
        phase = str(rec.get("phase") or "").strip()
        if phase:
            return "worker_running", {"phase": phase}

        # 4. Task still sitting in inbox/overflow queue.
        in_inbox = (
            key in inbox_keys
            if inbox_keys is not None
            else self.store.is_task_in_inbox(chat_id, src)
        )
        if in_inbox:
            snap = self.presence.snapshot(now)
            if not snap.muse_verified_online and (
                elapsed >= self.config.timing.wake_grace_s or self._heartbeat_is_asleep_or_dormant()
            ):
                return "muse_asleep_queued", {}
            return "queued", {}

        # 5. Drained from inbox and running without explicit tool name yet.
        return "worker_running", {}

    def render_sequence(
        self,
        phases: Sequence[Mapping[str, Any]],
        ui_lang: str,
        *,
        verbosity: StatusVerbosity,
        elapsed_s: float = 0.0,
        outcome: str = "active",
        approval_info: Mapping[str, Any] | None = None,
        reason: str = "",
        busy_tip: bool = False,
    ) -> str:
        """Render the accumulating status bubble sequence for the active or terminal state."""
        items = list(phases)
        lines: list[str] = []
        if len(items) > _MAX_VISIBLE_PHASES:
            hidden = len(items) - _MAX_VISIBLE_PHASES
            lines.append(t("status.earlier_steps", ui_lang, count=hidden))
            visible = items[-_MAX_VISIBLE_PHASES:]
        else:
            visible = items

        dur = _format_elapsed(elapsed_s)
        dur_disp = bidi_ltr(dur) if ui_lang == "fa" else dur

        for idx, entry in enumerate(visible):
            is_last = idx == len(visible) - 1
            raw_text = str(entry.get("text") or "").strip()
            text_html = html.escape(raw_text)
            tool_str = str(entry.get("tool") or "").strip()
            if verbosity == "verbose" and tool_str and tool_str not in raw_text:
                tool_disp = (
                    bidi_ltr(html.escape(tool_str)) if ui_lang == "fa" else html.escape(tool_str)
                )
                text_html = f"{text_html} · <code>{tool_disp}</code>"

            kind = str(entry.get("kind") or "specific")
            if kind == "approval_expired":
                lines.append(f"⌛ {text_html}")
                continue
            if kind == "approval_denied":
                lines.append(f"❌ {text_html}")
                continue
            if kind == "approval_approved":
                lines.append(f"✅ {text_html}")
                continue

            if outcome == "completed":
                lines.append(f"✅ {text_html}")
            elif outcome == "cancelled":
                if is_last:
                    lines.append(f"⏹ {text_html} ({dur_disp})")
                else:
                    lines.append(f"✅ {text_html}")
            elif outcome == "failed":
                if is_last:
                    lines.append(f"❌ {text_html} ({dur_disp})")
                else:
                    lines.append(f"✅ {text_html}")
            else:
                if is_last:
                    lines.append(f"⏳ {text_html} ({dur_disp})")
                    prog = entry.get("progress")
                    if isinstance(prog, (int, float)) and not isinstance(prog, bool):
                        bar = _format_progress_bar(int(prog))
                        if bar:
                            lines.append(bar)
                else:
                    lines.append(f"✅ {text_html}")

        if outcome == "active" and approval_info is not None:
            appr_site = str(approval_info.get("site") or approval_info.get("title") or "")
            appr_title = html.escape(appr_site)
            rem = bidi_ltr(str(approval_info.get("remaining") or "0s"))
            if approval_info.get("source") == "worker":
                site_disp = (
                    bidi_ltr(appr_title) if ui_lang == "fa" and appr_site.isascii() else appr_title
                )
                appr_text = t(
                    "status.stage.waiting_approval_muse",
                    ui_lang,
                    site=site_disp or "Muse",
                    remaining=rem,
                )
            elif appr_title:
                appr_text = t(
                    "status.stage.waiting_approval_titled",
                    ui_lang,
                    title=appr_title,
                    remaining=rem,
                )
            else:
                appr_text = t("status.stage.waiting_approval", ui_lang, remaining=rem)
            lines.append(f"<b>{appr_text}</b>")
        elif (
            outcome == "active"
            and busy_tip
            and len(items) == 1
            and items[0].get("kind") == "queued"
        ):
            lines.append(t("status.stage.busy_tip", ui_lang))
        elif outcome == "completed":
            lines.append(t("status.final.verbose_footer", ui_lang, duration=dur_disp))
        elif outcome == "cancelled":
            clean_reason = sanitize_status_detail(reason, max_len=100) or t(
                "status.reason.cancelled_by_owner", ui_lang
            )
            lines.append(t("status.final.cancelled", ui_lang, reason=html.escape(clean_reason)))
        elif outcome == "failed":
            clean_reason = sanitize_status_detail(reason, max_len=100) or t(
                "status.reason.failed_generic", ui_lang
            )
            lines.append(t("status.final.failed", ui_lang, reason=html.escape(clean_reason)))

        return "\n".join(lines)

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
        asleep_queued: bool = False,
        now: float | None = None,
        context_note: str = "",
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
        use_asleep = bool(asleep_queued and not busy_ack)
        if busy_ack:
            phase_key = "status.phase.busy_queued"
        elif use_asleep:
            phase_key = "status.phase.asleep_queued"
        else:
            phase_key = "status.phase.queued"
        initial_kind = "asleep_queued" if use_asleep else "queued"
        initial_stage = "muse_asleep_queued" if use_asleep else "queued"
        base_phase_text = t(phase_key, ui_lang)
        clean_note = context_note.strip()
        full_phase_text = f"{base_phase_text} · {clean_note}" if clean_note else base_phase_text

        initial_phase: dict[str, Any] = {
            "kind": initial_kind,
            "text": full_phase_text,
            "tool": "",
            "progress": None,
            "ts": current_ts,
        }
        initial_phases: list[dict[str, Any]] = [initial_phase]
        initial_sig = self._semantic_signature(initial_stage, initial_phases, None)

        # Quiet & log modes emit zero chat bubbles and zero drafts.
        if verbosity in ("quiet", "log"):
            if verbosity == "log":
                self.store.append_jsonl_locked(
                    self.store.paths.tool_progress,
                    [
                        {
                            "ts": current_ts,
                            "chat_id": chat_id,
                            "task": message_id,
                            "tool": "",
                            "phase": initial_phase["text"],
                            "progress": None,
                            "stage": initial_stage,
                        }
                    ],
                )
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
                        "last_semantic_sig": initial_sig,
                        "stage": initial_stage,
                        "verbosity": verbosity,
                        "steps": [],
                        "phases": initial_phases,
                        "has_specific_phase": False,
                        "worker_active": False,
                        "busy_ack_shown": busy_ack,
                        "busy_tip_shown": busy_tip,
                        "lang": ui_lang,
                        "context_note": clean_note,
                    },
                },
            )
            return None

        initial_text = self.render_sequence(
            initial_phases,
            ui_lang,
            verbosity=verbosity,
            elapsed_s=0.0,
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
                            "last_semantic_sig": initial_sig if ok else "",
                            "stage": initial_stage,
                            "verbosity": verbosity,
                            "steps": [],
                            "phases": initial_phases,
                            "has_specific_phase": False,
                            "worker_active": False,
                            "busy_ack_shown": busy_ack,
                            "busy_tip_shown": busy_tip,
                            "lang": ui_lang,
                            "context_note": clean_note,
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
            busy_tip=busy_tip,
            asleep_queued=use_asleep,
            initial_phases=initial_phases,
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
        busy_tip: bool = False,
        asleep_queued: bool = False,
        initial_phases: list[dict[str, Any]] | None = None,
    ) -> int | None:
        eff_verbosity = verbosity or self._effective_verbosity()
        use_asleep = bool(asleep_queued and not busy_ack)
        default_stage = "muse_asleep_queued" if use_asleep else "queued"
        if busy_ack:
            default_phase_key = "status.phase.busy_queued"
        elif use_asleep:
            default_phase_key = "status.phase.asleep_queued"
        else:
            default_phase_key = "status.phase.queued"
        seed_phases = list(
            initial_phases
            if initial_phases is not None
            else [
                {
                    "kind": "asleep_queued" if use_asleep else "queued",
                    "text": t(default_phase_key, ui_lang),
                    "tool": "",
                    "progress": None,
                    "ts": now,
                }
            ]
        )
        label = phase_text or self.render_sequence(
            seed_phases,
            ui_lang,
            verbosity=eff_verbosity,
            elapsed_s=0.0,
            busy_tip=busy_tip,
        )
        row: list[dict[str, Any]] = [
            {"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}
        ]
        if use_asleep and self.streamer.is_private_owner_chat(chat_id):
            row.append({"text": t("queue.btn.view", ui_lang), "data": "cmd:queue"})
        buttons = [row]
        bubble_id, _retry = self.send_or_update_status(
            chat_id,
            key,
            label,
            reply_to=message_id,
            thread_id=thread_id,
            buttons=buttons,
            send_fn=send_fn,
        )

        stale_done = [False]

        def _store_bubble(cur: dict[str, Any]) -> dict[str, Any]:
            existing_raw = cur.get(key)
            existing: dict[str, Any] = existing_raw if isinstance(existing_raw, dict) else {}
            if existing.get("done"):
                stale_done[0] = True
                return cur
            raw_existing_phases = existing.get("phases")
            existing_phases = (
                list(raw_existing_phases)
                if isinstance(raw_existing_phases, list) and raw_existing_phases
                else seed_phases
            )
            stage_val = str(existing.get("stage") or default_stage)
            return {
                **cur,
                key: {
                    "chat_id": chat_id,
                    "mode": "bubble",
                    "draft_id": None,
                    "bubble_id": bubble_id,
                    "thread_id": thread_id,
                    "start": float(existing.get("start", now)),
                    "done": False,
                    "last_edit": now,
                    "last_phase": label,
                    "last_semantic_sig": self._semantic_signature(stage_val, existing_phases, None),
                    "stage": stage_val,
                    "tool": str(existing.get("tool") or ""),
                    "steps": list(existing.get("steps") or []),
                    "phases": existing_phases,
                    "has_specific_phase": bool(existing.get("has_specific_phase", False)),
                    "verbosity": eff_verbosity,
                    "worker_active": bool(existing.get("worker_active", False)),
                    "busy_ack_shown": busy_ack or bool(existing.get("busy_ack_shown", False)),
                    "busy_tip_shown": busy_tip or bool(existing.get("busy_tip_shown", False)),
                    "lang": ui_lang,
                },
            }

        self.store.update_dict(self.store.paths.thinking, _store_bubble)
        if stale_done[0]:
            if bubble_id is not None:
                self.cleanup_bubble(chat_id, bubble_id)
            return None
        return bubble_id

    def update_phase(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        text: str = "",
        progress: int | None = None,
        *,
        tool: str | None = None,
        now: float | None = None,
        waiting_approval: bool = False,
        approval_site: str | None = None,
        approval_reason: str | None = None,
        approval_ttl: int | None = None,
    ) -> None:
        """Record sanitized worker progress/tool or waiting_approval, & update status."""
        clean_text = sanitize_status_detail(text, max_len=120)
        clean_tool = sanitize_status_detail(tool, max_len=40) if tool else ""
        clean_site = (
            sanitize_status_detail(approval_site or text, max_len=64) or "Muse"
            if waiting_approval
            else ""
        )
        clean_reason = (
            sanitize_status_detail(approval_reason or "", max_len=120) if waiting_approval else ""
        )
        ttl_s = (
            max(
                1,
                int(
                    approval_ttl
                    if approval_ttl is not None
                    else self.config.timing.approval_default_ttl_s
                ),
            )
            if waiting_approval
            else 0
        )
        clamped_progress = max(0, min(100, int(progress))) if progress is not None else None
        bar = _format_progress_bar(clamped_progress)
        label = f"{clean_text}\n{bar}" if (clean_text and bar) else (clean_text or bar)
        target_key = task_key(chat_id, task_id) if task_id is not None else None
        chat_prefix = f"{chat_id}:"
        current_ts = float(now) if now is not None else self._clock()
        verbosity = self._effective_verbosity()

        # Worker reporting phase/tool is a verified Muse-side liveness signal.
        self.presence.record_verified_muse_activity(source="worker_phase", now=current_ts)

        if not clean_text and not clean_tool and not waiting_approval:
            return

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
                ui_lang = str(v.get("lang") or self.store.resolve_language())
                phases = self._normalize_phases(v, ui_lang)
                updated: dict[str, Any] = dict(v)

                if waiting_approval:
                    prev_active = v.get("active_approval")
                    if (
                        isinstance(prev_active, dict)
                        and float(prev_active.get("expires") or 0.0) > current_ts
                        and str(prev_active.get("site") or "") == clean_site
                    ):
                        # Same pending approval already active — keep existing ID & notified flag.
                        appr_obj = dict(prev_active)
                    else:
                        aid = uuid.uuid4().hex[:10]
                        appr_obj = {
                            "id": aid,
                            "site": clean_site,
                            "reason": clean_reason,
                            "expires": current_ts + ttl_s,
                            "notified": False,
                            "source": "worker",
                        }
                    updated["active_approval"] = appr_obj
                    updated["tracked_approval"] = {
                        "id": appr_obj["id"],
                        "site": appr_obj["site"],
                        "expires": appr_obj["expires"],
                        "source": "worker",
                    }
                    updated["stage"] = "waiting_approval"
                    updated["worker_active"] = True
                    updated["phases"] = phases
                    out[k] = updated
                    if not updated.get("done"):
                        matched_records.append((k, updated))
                    continue

                # Normal phase after a worker-reported approval -> mark approval resolved!
                prev_active = v.get("active_approval") or v.get("tracked_approval")
                if isinstance(prev_active, dict) and prev_active.get("source") == "worker":
                    prev_site = (
                        sanitize_status_detail(str(prev_active.get("site") or ""), max_len=64)
                        or "Muse"
                    )
                    phases.append(
                        {
                            "kind": "approval_approved",
                            "text": t("status.approval.approved", ui_lang, site=prev_site),
                            "tool": "",
                            "progress": None,
                            "ts": current_ts,
                        }
                    )
                    updated.pop("active_approval", None)
                    updated.pop("tracked_approval", None)
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "approval_resolved",
                        approval_id=prev_active.get("id"),
                        status="approved",
                    )

                if phases and phases[-1].get("kind") in ("queued", "asleep_queued"):
                    if not any(p.get("kind") == "woke" for p in phases):
                        phases.append(
                            {
                                "kind": "woke",
                                "text": t("status.phase.muse_woke", ui_lang),
                                "tool": "",
                                "progress": None,
                                "ts": current_ts,
                            }
                        )
                elif phases and phases[-1].get("kind") == "generic":
                    phases.pop()

                phase_display = (
                    clean_text
                    if clean_text
                    else t("status.stage.running_tool", ui_lang, tool=clean_tool)
                )
                if (
                    phases
                    and phases[-1].get("kind") == "specific"
                    and phases[-1].get("text") == phase_display
                    and str(phases[-1].get("tool") or "") == clean_tool
                ):
                    if clamped_progress is not None:
                        phases[-1] = {**phases[-1], "progress": clamped_progress}
                else:
                    phases.append(
                        {
                            "kind": "specific",
                            "text": phase_display,
                            "tool": clean_tool,
                            "progress": clamped_progress,
                            "ts": current_ts,
                        }
                    )
                    if len(phases) > _MAX_STORED_PHASES:
                        phases = phases[-_MAX_STORED_PHASES:]

                steps = [str(s) for s in (v.get("steps") or []) if isinstance(s, str)]
                step_entry = (
                    f"{clean_tool}: {clean_text}"
                    if (clean_tool and clean_text)
                    else (clean_text or clean_tool)
                )
                if step_entry and (not steps or steps[-1] != step_entry):
                    steps = [*steps, step_entry][-_MAX_STORED_PHASES:]
                updated.update(
                    {
                        "phase": label or phase_display,
                        "tool": clean_tool or str(v.get("tool") or ""),
                        "stage": "running_tool" if clean_tool else "specific_phase",
                        "steps": steps,
                        "phases": phases,
                        "has_specific_phase": True,
                        "worker_active": True,
                    }
                )
                out[k] = updated
                if not updated.get("done"):
                    matched_records.append((k, updated))
            return out

        self.store.update_dict(self.store.paths.thinking, _apply)
        log_phase = clean_text or (f"waiting_approval:{clean_site}" if waiting_approval else "")
        self.store.append_jsonl_locked(
            self.store.paths.progress,
            [{"ts": current_ts, "task": task_id, "chat_id": chat_id, "phase": log_phase}],
        )
        self.store.append_jsonl_locked(
            self.store.paths.tool_progress,
            [
                {
                    "ts": current_ts,
                    "chat_id": chat_id,
                    "task": task_id,
                    "tool": clean_tool,
                    "phase": log_phase,
                    "progress": clamped_progress,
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

        # If waiting_approval was called when no active thinking entry existed, notify directly.
        if (
            waiting_approval
            and not matched_records
            and not self.store.is_cancelled(chat_id, task_id)
        ):
            ui_lang = self.store.resolve_language()
            self._send_approval_notification(
                chat_id,
                site=clean_site,
                reason=clean_reason,
                ui_lang=ui_lang,
                reply_to=task_id,
            )
            return

        for key, rec in matched_records:
            src = key.split(":")[-1]
            if self.store.is_cancelled(chat_id, src):
                continue
            ui_lang = str(rec.get("lang") or self.store.resolve_language())
            approval_info = self._approval_info(key, rec, current_ts)
            if approval_info is not None:
                # Ringing notification fires even in quiet/log tiers when genuinely blocked.
                self._maybe_notify_approval(key, rec, approval_info, ui_lang, current_ts)
            # quiet and log modes NEVER send/edit chat bubbles or drafts.
            if verbosity in ("quiet", "log"):
                continue
            mode = str(rec.get("mode") or "bubble")
            if mode == "silent":
                continue
            phases = self._normalize_phases(rec, ui_lang)
            stage = (
                "waiting_approval"
                if approval_info is not None
                else ("running_tool" if clean_tool else "specific_phase")
            )
            elapsed_s = max(0.0, current_ts - float(rec.get("start", current_ts)))
            rendered = self.render_sequence(
                phases,
                ui_lang,
                verbosity=verbosity,
                elapsed_s=elapsed_s,
                approval_info=approval_info,
            )
            sem_sig = self._semantic_signature(stage, phases, approval_info)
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
                    self._record_draft_edit(key, current_ts, rendered, sem_sig)
                elif not res.get("rate_limited") and not res.get("skipped"):
                    self._disable_draft_for_task(key)
            else:
                self._push_bubble_update(
                    key, rec, rendered, current_ts, stage, semantic_sig=sem_sig
                )

    def resolve_approval(
        self,
        chat_id: int | str,
        task_id: int | str | None,
        *,
        status: str = "approved",
        site: str = "",
        now: float | None = None,
    ) -> None:
        """Record approval resolution (approved/denied/expired) and update status bubble."""
        if task_id is None:
            return
        current_ts = float(now) if now is not None else self._clock()
        key = task_key(chat_id, task_id)
        updated_rec: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(key)
            if not isinstance(existing, dict):
                return cur
            ui_lang = str(existing.get("lang") or self.store.resolve_language())
            prev = existing.get("tracked_approval") or existing.get("active_approval") or {}
            raw_site = site or (str(prev.get("site") or "") if isinstance(prev, Mapping) else "")
            clean_site = sanitize_status_detail(raw_site, max_len=64) or "Muse"
            phases = self._normalize_phases(existing, ui_lang)
            if status == "denied":
                kind = "approval_denied"
                msg_text = t("status.approval.denied", ui_lang, site=clean_site)
            elif status == "expired":
                kind = "approval_expired"
                msg_text = t("status.approval.expired", ui_lang, site=clean_site)
            else:
                kind = "approval_approved"
                msg_text = t("status.approval.approved", ui_lang, site=clean_site)
            phases.append(
                {
                    "kind": kind,
                    "text": msg_text,
                    "tool": "",
                    "progress": None,
                    "ts": current_ts,
                }
            )
            if len(phases) > _MAX_STORED_PHASES:
                phases = phases[-_MAX_STORED_PHASES:]
            cleaned = {
                k: v
                for k, v in existing.items()
                if k not in ("active_approval", "tracked_approval")
            }
            cleaned["phases"] = phases
            updated_rec[0] = cleaned
            return {**cur, key: cleaned}

        self.store.update_dict(self.store.paths.thinking, _apply)
        log_event(
            _LOGGER,
            logging.INFO,
            "approval_expired" if status == "expired" else "approval_resolved",
            task_key=key,
            status=status,
        )
        rec = updated_rec[0]
        if rec is None or rec.get("done") or rec.get("mode") == "silent":
            return
        verbosity = self._effective_verbosity()
        if verbosity in ("quiet", "log"):
            return
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        phases = self._normalize_phases(rec, ui_lang)
        stage = "running_tool" if str(rec.get("tool") or "").strip() else "specific_phase"
        elapsed_s = max(0.0, current_ts - float(rec.get("start", current_ts)))
        rendered = self.render_sequence(
            phases,
            ui_lang,
            verbosity=verbosity,
            elapsed_s=elapsed_s,
            approval_info=None,
        )
        sem_sig = self._semantic_signature(stage, phases, None)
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
                    self._record_draft_edit(key, current_ts, rendered, sem_sig)
        else:
            self._push_bubble_update(key, rec, rendered, current_ts, stage, semantic_sig=sem_sig)

    def expire_worker_approvals(self, now: float | None = None) -> int:
        """Expire any timed-out worker-reported `active_approval` entries silently."""
        current_ts = float(now) if now is not None else self._clock()
        snapshot = self.store.read_dict(self.store.paths.thinking)
        expired_count = 0
        for key, rec in list(snapshot.items()):
            if not isinstance(rec, dict) or rec.get("done"):
                continue
            active = rec.get("active_approval")
            if not isinstance(active, dict):
                continue
            if float(active.get("expires") or 0.0) <= current_ts:
                chat_id = rec.get("chat_id", self.config.owner_id)
                src = key.split(":")[-1]
                self.resolve_approval(
                    chat_id,
                    src,
                    status="expired",
                    site=str(active.get("site") or ""),
                    now=current_ts,
                )
                expired_count += 1
        return expired_count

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
        key = task_key(chat_id, task_id)
        rec = self.store.read_dict(self.store.paths.thinking).get(key)
        if not isinstance(rec, dict) or rec.get("done"):
            return
        if self.store.is_cancelled(chat_id, task_id):
            return
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        approval_now = self._approval_info(key, rec, current_ts)
        if approval_now is not None:
            self._maybe_notify_approval(key, rec, approval_now, ui_lang, current_ts)
        verbosity = self._effective_verbosity()
        if verbosity in ("quiet", "log") or rec.get("mode") == "silent":
            return
        phases, stage, approval_info, has_specific, changed = self._sync_phases_for_tick(
            key, rec, ui_lang, current_ts
        )
        if changed:
            self._persist_phases(key, phases, has_specific)
        elapsed_s = max(0.0, current_ts - float(rec.get("start", current_ts)))
        rendered = self.render_sequence(
            phases,
            ui_lang,
            verbosity=verbosity,
            elapsed_s=elapsed_s,
            approval_info=approval_info,
        )
        sem_sig = self._semantic_signature(stage, phases, approval_info)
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
                    self._record_draft_edit(key, current_ts, rendered, sem_sig)
        else:
            self._push_bubble_update(key, rec, rendered, current_ts, stage, semantic_sig=sem_sig)

    def _push_bubble_update(
        self,
        key: str,
        rec: Mapping[str, Any],
        rendered: str,
        current_ts: float,
        stage: str,
        *,
        semantic_sig: str | None = None,
    ) -> None:
        chat_id = rec.get("chat_id", self.config.owner_id)
        ui_lang = str(rec.get("lang") or self.store.resolve_language())
        raw_bid = rec.get("bubble_id")
        cached_bid = int(raw_bid) if isinstance(raw_bid, int) else None
        raw_thread = rec.get("thread_id")
        thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
        src_mid = key.split(":")[-1]
        reply_to = int(src_mid) if src_mid.isdigit() else None
        row: list[dict[str, Any]] = [
            {"text": t("thinking.btn.stop", ui_lang), "data": f"stop:{key}"}
        ]
        if stage == "muse_asleep_queued" and self.streamer.is_private_owner_chat(chat_id):
            row.append({"text": t("queue.btn.view", ui_lang), "data": "cmd:queue"})
        buttons = [row]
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

        stale_done = [False]

        def _record(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(key)
            if not isinstance(existing, dict):
                return cur
            if existing.get("done"):
                stale_done[0] = True
                return cur
            updated: dict[str, Any] = {
                **existing,
                "bubble_id": new_bid,
                "last_edit": current_ts,
                "last_phase": rendered,
                "stage": stage,
                "retry_until": next_retry,
            }
            if semantic_sig is not None:
                updated["last_semantic_sig"] = semantic_sig
            return {**cur, key: updated}

        self.store.update_dict(self.store.paths.thinking, _record)
        if stale_done[0] and new_bid is not None and new_bid != cached_bid:
            self.cleanup_bubble(chat_id, new_bid)
            return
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
                        ui_lang = str(rec.get("lang") or self.store.resolve_language())
                        phases = self._normalize_phases(rec, ui_lang)
                        eff_verb = normalize_status_verbosity(
                            rec.get("verbosity") or self._effective_verbosity()
                        )
                        timeout_text = self.render_sequence(
                            phases,
                            ui_lang,
                            verbosity=eff_verb,
                            elapsed_s=max(0.0, elapsed),
                            outcome="failed",
                            reason=t("status.reason.timeout", ui_lang),
                        )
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
        found_verbosity: list[StatusVerbosity] = [self._effective_verbosity()]
        found_lang: list[str] = [self.store.resolve_language()]
        found_phases: list[tuple[dict[str, Any], ...]] = [()]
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
                if rec.get("verbosity") is not None:
                    found_verbosity[0] = normalize_status_verbosity(rec.get("verbosity"))
                if isinstance(rec.get("lang"), str) and rec["lang"]:
                    found_lang[0] = str(rec["lang"])
                norm_phases = self._normalize_phases(rec, found_lang[0])
                found_phases[0] = tuple(dict(p) for p in norm_phases)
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

        src_mid: int | None = None
        if isinstance(task_id, int) and not isinstance(task_id, bool):
            src_mid = task_id
        elif isinstance(task_id, str) and task_id.isdigit():
            src_mid = int(task_id)
        elif matched_out and ":" in matched_out[0]:
            tail = matched_out[0].rsplit(":", 1)[-1]
            if tail.isdigit():
                src_mid = int(tail)

        return ThinkingState(
            bubble_id=found_bubble[0],
            start_ts=found_start[0],
            draft_id=found_draft[0],
            mode=found_mode[0],
            thread_id=found_thread[0],
            verbosity=found_verbosity[0],
            lang=found_lang[0],
            phases=found_phases[0],
            source_message_id=src_mid,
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

    def cleanup_bubble(
        self,
        chat_id: int | str,
        bubble_id: int | None,
        *,
        lang: str | None = None,
        duration_s: float | None = None,
    ) -> None:
        """Delete a leftover status bubble, or edit it into a short completed line on failure."""
        if bubble_id is None:
            return
        res = self.transport.call(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": bubble_id},
            no_log=True,
        )
        if not res.get("ok"):
            ui_lang = lang or self.store.resolve_language()
            dur = _format_elapsed(duration_s if duration_s is not None else 0.0)
            dur_disp = bidi_ltr(dur) if ui_lang == "fa" else dur
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": bubble_id,
                    "text": t("status.final.completed_short", ui_lang, duration=dur_disp),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )

    def _set_quiet_completion_reaction(
        self, chat_id: int | str, message_id: int, outcome: str
    ) -> None:
        primary, fallback = ("❌", "👎") if outcome in ("failed", "cancelled") else ("✅", "👌")
        res = self.transport.call(
            "setMessageReaction",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": primary}],
            },
            no_log=True,
        )
        if not res.get("ok") and "reaction_invalid" in str(res.get("description") or "").lower():
            self.transport.call(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": fallback}],
                },
                no_log=True,
            )

    def finalize_bubble(
        self,
        chat_id: int | str,
        state: ThinkingState,
        *,
        outcome: str = "completed",
        reason: str = "",
        now: float | None = None,
    ) -> None:
        """Finalize a task's status bubble according to verbosity tier and outcome.

        - `quiet`: zero chat output (deletes any leftover bubble silently; updates reaction).
        - `normal`: deletes bubble on success (edits to short completed line if delete fails);
          keeps & edits sequence on failure/cancellation.
        - `verbose`: keeps completed sequence bubble with all lines checked and total elapsed
          time; keeps & edits sequence on failure/cancellation.
        - `log`: writes final scrubbed summary to `tool_progress.jsonl` only (deletes any
          leftover bubble on success; keeps on failure/cancellation).
        """
        current_ts = float(now) if now is not None else self._clock()
        elapsed_s = max(0.0, current_ts - state.start_ts) if state.start_ts is not None else 0.0
        ui_lang = state.lang or self.store.resolve_language()
        verbosity = self._effective_verbosity()

        if verbosity == "log" or state.verbosity == "log":
            self.store.append_jsonl_locked(
                self.store.paths.tool_progress,
                [
                    {
                        "ts": current_ts,
                        "chat_id": chat_id,
                        "outcome": outcome,
                        "reason": sanitize_status_detail(reason, max_len=100),
                        "elapsed_s": round(elapsed_s, 1),
                        "phases_count": len(state.phases),
                    }
                ],
            )

        if state.bubble_id is None:
            if (
                (verbosity == "quiet" or state.verbosity == "quiet")
                and verbosity != "log"
                and state.verbosity != "log"
                and state.source_message_id is not None
            ):
                self._set_quiet_completion_reaction(chat_id, state.source_message_id, outcome)
            return

        if verbosity == "quiet":
            self.cleanup_bubble(chat_id, state.bubble_id, lang=ui_lang, duration_s=elapsed_s)
            return

        fallback_phases = (
            state.phases
            if state.phases
            else (
                {
                    "kind": "queued",
                    "text": t("status.phase.queued", ui_lang),
                    "tool": "",
                    "progress": None,
                    "ts": state.start_ts or current_ts,
                },
            )
        )

        if outcome in ("failed", "cancelled"):
            text = self.render_sequence(
                fallback_phases,
                ui_lang,
                verbosity=verbosity,
                elapsed_s=elapsed_s,
                outcome=outcome,
                reason=reason,
            )
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": state.bubble_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
            return

        if verbosity == "verbose":
            text = self.render_sequence(
                fallback_phases,
                ui_lang,
                verbosity="verbose",
                elapsed_s=elapsed_s,
                outcome="completed",
            )
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": state.bubble_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
            return

        self.cleanup_bubble(chat_id, state.bubble_id, lang=ui_lang, duration_s=elapsed_s)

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

    def has_visible_indicator(self, chat_id: int | str, message_id: int | str | None) -> bool:
        """Return True when a live visible bubble or draft is active for this task."""
        if message_id is None:
            return False
        key = task_key(chat_id, message_id)
        rec = self.store.read_dict(self.store.paths.thinking).get(key)
        return bool(
            isinstance(rec, dict)
            and not rec.get("done")
            and rec.get("mode") in ("bubble", "draft")
            and (rec.get("bubble_id") or rec.get("draft_id"))
        )

    def tick(
        self,
        now: float | None = None,
        *,
        fallback_send_fn: Callable[..., ApiResponse] | None = None,
    ) -> None:
        """Advance active status bubbles/drafts honestly using real stages (zero dot spam)."""
        snapshot = self.store.read_dict(self.store.paths.thinking)
        active_keys = {
            str(k) for k, rec in snapshot.items() if isinstance(rec, dict) and not rec.get("done")
        }
        if not active_keys:
            if self._status_cache:
                self._status_cache.clear()
            return
        if self._status_cache:
            for cache_k in [ck for ck in self._status_cache if ck[1] not in active_keys]:
                self._status_cache.pop(cache_k, None)
        current_ts = float(now) if now is not None else self._clock()
        last_send = self.store.read_last_send()
        verbosity = self._effective_verbosity()
        inbox_keys = self.store.inbox_key_set()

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
                ui_lang = str(rec.get("lang") or self.store.resolve_language())
                appr_info = self._approval_info(key, rec, current_ts)
                if appr_info is not None:
                    self._maybe_notify_approval(key, rec, appr_info, ui_lang, current_ts)
                if (
                    verbosity == "quiet"
                    and key in inbox_keys
                    and (current_ts - start) >= self.config.timing.wake_grace_s
                    and not self.presence.snapshot(current_ts).muse_verified_online
                    and self.streamer.is_private_owner_chat(chat_id)
                    and self.store.claim_asleep_ack(
                        self.config.timing.asleep_ack_cooldown_s, now=current_ts
                    )
                ):
                    self.transport.call(
                        "sendMessage",
                        {
                            "chat_id": chat_id,
                            "text": t("queue.asleep_ack", ui_lang),
                            "parse_mode": "HTML",
                            "disable_notification": True,
                            "reply_markup": build_keyboard(
                                [[{"text": t("queue.btn.view", ui_lang), "data": "cmd:queue"}]]
                            ),
                        },
                    )
                if (current_ts - start) > self.config.timing.thinking_timeout_s:
                    self._mark_key_done(key)
                continue

            if mode == "draft":
                self._tick_draft(
                    key,
                    current_ts,
                    fallback_send_fn or self._default_fallback_send,
                    verbosity=verbosity,
                    inbox_keys=inbox_keys,
                )
            else:
                self._tick_bubble(
                    key,
                    rec,
                    current_ts,
                    verbosity=verbosity,
                    inbox_keys=inbox_keys,
                )

    def _tick_draft(
        self,
        key: str,
        current_ts: float,
        fallback_send_fn: Callable[..., ApiResponse],
        *,
        verbosity: StatusVerbosity,
        inbox_keys: set[str] | None = None,
    ) -> None:
        # Phase 1: snapshot state and decide action under short bubble lock (no network I/O).
        action = "noop"
        chat_id: int | str = self.config.owner_id
        draft_id = 0
        thread_id: int | None = None
        ui_lang = ""
        text_payload = ""
        sem_sig = ""
        phases: list[dict[str, Any]] = []
        src_mid = key.split(":")[-1]
        reply_mid = int(src_mid) if src_mid.isdigit() else None

        with file_lock(self._bubble_lock_path(key)):
            latest = self.store.read_dict(self.store.paths.thinking).get(key)
            if not isinstance(latest, dict) or latest.get("done") or latest.get("mode") != "draft":
                return

            chat_id = latest["chat_id"]
            start = float(latest.get("start", current_ts))
            elapsed = current_ts - start
            ui_lang = str(latest.get("lang") or self.store.resolve_language())
            raw_draft_id = latest.get("draft_id")
            raw_thread = latest.get("thread_id")
            thread_id = int(raw_thread) if isinstance(raw_thread, int) else None

            if not isinstance(raw_draft_id, int) or raw_draft_id <= 0:
                self._mark_key_done(key)
                return
            draft_id = raw_draft_id

            if elapsed > self.config.timing.thinking_timeout_s:
                action = "timeout_send"
                text_payload = self._render_timeout_text(key, latest, current_ts)
            else:
                phases, stage, approval_info, has_specific, changed = self._sync_phases_for_tick(
                    key, latest, ui_lang, current_ts, inbox_keys=inbox_keys
                )
                if changed:
                    self._persist_phases(key, phases, has_specific)
                text_payload = self.render_sequence(
                    phases,
                    ui_lang,
                    verbosity=verbosity,
                    elapsed_s=max(0.0, elapsed),
                    approval_info=approval_info,
                )
                if not self.streamer.is_enabled():
                    action = "start_bubble"
                else:
                    sem_sig = self._semantic_signature(stage, phases, approval_info)
                    last_edit = float(latest.get("last_edit", 0.0))
                    last_sem_sig = str(latest.get("last_semantic_sig") or "")
                    phase_changed = sem_sig != last_sem_sig
                    keepalive_due = (
                        current_ts - last_edit
                    ) >= self.config.timing.draft_keepalive_interval_s
                    if phase_changed or keepalive_due:
                        action = "send_draft"

        # Phase 2: lock-free network I/O + Phase 3: guarded commit.
        if action == "timeout_send":
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": text_payload,
                "parse_mode": "HTML",
                "disable_notification": True,
            }
            if thread_id is not None and thread_id > 0:
                payload["message_thread_id"] = thread_id
            self.transport.call("sendMessage", payload, no_log=True)
            self._mark_key_done(key)
            return

        if action == "start_bubble":
            self._start_bubble(
                key=key,
                chat_id=chat_id,
                message_id=reply_mid,
                send_fn=fallback_send_fn,
                ui_lang=ui_lang,
                thread_id=thread_id,
                now=current_ts,
                phase_text=text_payload,
                verbosity=verbosity,
                initial_phases=phases,
            )
            return

        if action == "send_draft":
            ok, res = self.streamer.send_draft(
                chat_id,
                draft_id,
                text_payload,
                thread_id=thread_id,
                can_stop=True,
                now=current_ts,
            )
            if ok:
                self._record_draft_edit(key, current_ts, text_payload, sem_sig)
                return
            if res.get("rate_limited"):
                return
            self._start_bubble(
                key=key,
                chat_id=chat_id,
                message_id=reply_mid,
                send_fn=fallback_send_fn,
                ui_lang=ui_lang,
                thread_id=thread_id,
                now=current_ts,
                phase_text=text_payload,
                verbosity=verbosity,
                initial_phases=phases,
            )

    def _tick_bubble(
        self,
        key: str,
        rec: dict[str, Any],
        current_ts: float,
        *,
        verbosity: StatusVerbosity,
        inbox_keys: set[str] | None = None,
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

        # Phase 1: snapshot state and decide action under short bubble lock (no network I/O).
        action = "noop"
        rendered = ""
        stage = ""
        sem_sig = ""
        latest_snap: dict[str, Any] = {}

        with file_lock(self._bubble_lock_path(key)):
            latest = self.store.read_dict(self.store.paths.thinking).get(key)
            if not isinstance(latest, dict) or latest.get("done"):
                return

            ui_lang = str(latest.get("lang") or self.store.resolve_language())
            if elapsed > self.config.timing.thinking_timeout_s:
                phases, _stage, approval_info, _has_specific, _changed = self._sync_phases_for_tick(
                    key, latest, ui_lang, current_ts, inbox_keys=inbox_keys
                )
                if approval_info is not None:
                    rendered = self.render_sequence(
                        phases,
                        ui_lang,
                        verbosity=verbosity,
                        elapsed_s=max(0.0, elapsed),
                        outcome="active",
                        approval_info=approval_info,
                    )
                else:
                    rendered = self.render_sequence(
                        phases,
                        ui_lang,
                        verbosity=verbosity,
                        elapsed_s=max(0.0, elapsed),
                        outcome="failed",
                        reason=t("status.reason.timeout", ui_lang),
                    )
                action = "timeout_edit"
            else:
                last_edit = float(latest.get("last_edit", 0))
                if current_ts - last_edit < self.config.timing.thinking_edit_interval_s:
                    return
                phases, stage, approval_info, has_specific, changed = self._sync_phases_for_tick(
                    key, latest, ui_lang, current_ts, inbox_keys=inbox_keys
                )
                if changed:
                    self._persist_phases(key, phases, has_specific)
                    latest = {**latest, "phases": phases, "has_specific_phase": has_specific}
                rendered = self.render_sequence(
                    phases,
                    ui_lang,
                    verbosity=verbosity,
                    elapsed_s=max(0.0, elapsed),
                    approval_info=approval_info,
                    busy_tip=bool(latest.get("busy_tip_shown", False)),
                )
                last_phase = str(latest.get("last_phase") or "")
                if rendered == last_phase:
                    return
                sem_sig = self._semantic_signature(stage, phases, approval_info)
                latest_snap = dict(latest)
                action = "push_bubble"

        # Phase 2: lock-free network I/O + Phase 3: guarded commit.
        if action == "timeout_edit":
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": bubble_id,
                    "text": rendered,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
            self._mark_key_done(key)
            self._status_cache.pop((str(chat_id), key), None)
            return

        if action == "push_bubble":
            self._push_bubble_update(
                key, latest_snap, rendered, current_ts, stage, semantic_sig=sem_sig
            )

    def _persist_phases(
        self, target_key: str, phases: list[dict[str, Any]], has_specific: bool
    ) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            existing = cur.get(target_key)
            if not isinstance(existing, dict) or existing.get("done"):
                return cur
            return {
                **cur,
                target_key: {
                    **existing,
                    "phases": phases,
                    "has_specific_phase": has_specific or bool(existing.get("has_specific_phase")),
                },
            }

        self.store.update_dict(self.store.paths.thinking, _apply)

    def _mark_key_done(self, target_key: str) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            return {
                k: ({**v, "done": True} if k == target_key and isinstance(v, dict) else v)
                for k, v in cur.items()
            }

        self.store.update_dict(self.store.paths.thinking, _apply)
        for cache_k in [ck for ck in self._status_cache if ck[1] == target_key]:
            self._status_cache.pop(cache_k, None)
        evict_thread_lock(self._bubble_lock_path(target_key))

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

    def _record_draft_edit(
        self,
        target_key: str,
        edit_ts: float,
        phase_label: str,
        semantic_sig: str | None = None,
    ) -> None:
        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            existing = out.get(target_key)
            if isinstance(existing, dict) and not existing.get("done"):
                updated = {**existing, "last_edit": edit_ts, "last_phase": phase_label}
                if semantic_sig is not None:
                    updated["last_semantic_sig"] = semantic_sig
                out[target_key] = updated
            return out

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
