"""Persistent `/schedule` agent-job service with list, pause, snooze, and cancel UI."""

from __future__ import annotations

import html
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.reminders import (
    VALID_RECURRENCES,
    compute_next_occurrence,
    format_reminder_when,
)
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, InboxItem, ScheduledJobRecord
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse
from telegram_bridge.tz import resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.scheduler")

MAX_ACTIVE_SCHEDULES: int = 30
SNOOZE_PRESETS: tuple[str, ...] = ("15", "60", "tom")
_SNOOZE_DELTAS_S: dict[str, float] = {"15": 900.0, "60": 3600.0}


def _valid_thread_id(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _normalize_job(raw: Any) -> ScheduledJobRecord | None:
    if not isinstance(raw, Mapping):
        return None
    job_id = str(raw.get("id") or "").strip()
    prompt = str(raw.get("prompt") or "").strip()
    raw_ts = raw.get("next_ts")
    if (
        not job_id
        or not prompt
        or not isinstance(raw_ts, (int, float))
        or isinstance(raw_ts, bool)
    ):
        return None
    rec: ScheduledJobRecord = {
        "id": job_id,
        "prompt": prompt,
        "next_ts": float(raw_ts),
        "paused": bool(raw.get("paused", False)),
        "done": bool(raw.get("done", False)),
        "run_count": int(raw.get("run_count") or 0)
        if isinstance(raw.get("run_count"), (int, float))
        and not isinstance(raw.get("run_count"), bool)
        else 0,
    }
    if isinstance(raw.get("created_at"), (int, float)) and not isinstance(
        raw.get("created_at"), bool
    ):
        rec["created_at"] = float(raw["created_at"])
    if isinstance(raw.get("created_tz"), str) and raw["created_tz"].strip():
        rec["created_tz"] = raw["created_tz"].strip()
    recur = raw.get("recurrence")
    if isinstance(recur, str) and recur in VALID_RECURRENCES:
        rec["recurrence"] = recur
        if isinstance(raw.get("recur_hour"), int) and not isinstance(raw.get("recur_hour"), bool):
            rec["recur_hour"] = int(raw["recur_hour"])
        if isinstance(raw.get("recur_minute"), int) and not isinstance(
            raw.get("recur_minute"), bool
        ):
            rec["recur_minute"] = int(raw["recur_minute"])
        if isinstance(raw.get("recur_weekday"), int) and not isinstance(
            raw.get("recur_weekday"), bool
        ):
            rec["recur_weekday"] = int(raw["recur_weekday"])
    tid = _valid_thread_id(raw.get("thread_id"))
    if tid is not None:
        rec["thread_id"] = tid
    if isinstance(raw.get("last_run_ts"), (int, float)) and not isinstance(
        raw.get("last_run_ts"), bool
    ):
        rec["last_run_ts"] = float(raw["last_run_ts"])
    return rec


class ScheduleService:
    """Manages persistent agent-work schedules queued to `inbox.jsonl` when due."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        *,
        heartbeat: HeartbeatService | None = None,
        presence: PresenceService | None = None,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.heartbeat = heartbeat
        self.presence = presence
        self.secret_guard = secret_guard or SecretGuard()

    def _next_for_job(self, rec: Mapping[str, Any], after_ts: float) -> float | None:
        recur = rec.get("recurrence")
        if not isinstance(recur, str) or recur not in VALID_RECURRENCES:
            return None
        settings = self.store.get_settings()
        fallback_tz = str(rec.get("created_tz") or self.config.timezone or "UTC")
        zone, tz_name, _ = resolve_owner_timezone(settings, fallback_tz)
        raw_due = rec.get("next_ts")
        ref_dt = datetime.fromtimestamp(
            float(raw_due) if isinstance(raw_due, (int, float)) else after_ts,
            zone,
        )
        hour = int(rec["recur_hour"]) if isinstance(rec.get("recur_hour"), int) else ref_dt.hour
        minute = (
            int(rec["recur_minute"]) if isinstance(rec.get("recur_minute"), int) else ref_dt.minute
        )
        weekday = rec.get("recur_weekday") if isinstance(rec.get("recur_weekday"), int) else None
        if recur == "weekly" and weekday is None:
            weekday = ref_dt.weekday()
        return compute_next_occurrence(
            recur,
            tz=tz_name,
            after_ts=after_ts,
            hour=hour,
            minute=minute,
            weekday=weekday,
        )

    def add(
        self,
        next_ts: float,
        prompt: str,
        *,
        created_tz: str,
        recurrence: str | None = None,
        recur_hour: int | None = None,
        recur_minute: int | None = None,
        recur_weekday: int | None = None,
        thread_id: int | None = None,
        now: float | None = None,
    ) -> tuple[ScheduledJobRecord | None, str | None]:
        """Validate and persist a scheduled agent task atomically."""
        cleaned = (prompt or "").strip()[:800]
        if not cleaned:
            return None, "empty_prompt"
        if self.secret_guard.contains_secret(cleaned):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="schedule_add")
            return None, "secret_blocked"
        current_ts = now if now is not None else time.time()
        job_id = uuid.uuid4().hex[:8]
        entry: ScheduledJobRecord = {
            "id": job_id,
            "prompt": cleaned,
            "next_ts": float(next_ts),
            "created_at": current_ts,
            "created_tz": created_tz,
            "paused": False,
            "done": False,
            "run_count": 0,
        }
        if recurrence in VALID_RECURRENCES:
            entry["recurrence"] = recurrence
            if recur_hour is not None:
                entry["recur_hour"] = int(recur_hour)
            if recur_minute is not None:
                entry["recur_minute"] = int(recur_minute)
            if recur_weekday is not None:
                entry["recur_weekday"] = int(recur_weekday)
        valid_tid = _valid_thread_id(thread_id)
        if valid_tid is not None:
            entry["thread_id"] = valid_tid

        err_box: list[str | None] = [None]

        def _apply(cur: list[Any]) -> list[Any]:
            kept: list[dict[str, Any]] = []
            active_n = 0
            for raw in cur:
                norm = _normalize_job(raw)
                if norm is not None and not norm.get("done"):
                    kept.append(dict(norm))
                    active_n += 1
            if active_n >= MAX_ACTIVE_SCHEDULES:
                err_box[0] = "limit_reached"
                return cur
            kept.append(dict(entry))
            return kept

        self.store.update_list(self.store.paths.schedules, _apply)
        if err_box[0] is not None:
            return None, err_box[0]
        log_event(
            _LOGGER,
            logging.INFO,
            "schedule_created",
            job_id=job_id,
            recurrence=recurrence or "once",
            next_ts=round(float(next_ts), 1),
        )
        return entry, None

    def list_active(self) -> list[ScheduledJobRecord]:
        """Return all non-done scheduled jobs sorted with active upcoming jobs first."""
        raw_list = self.store.read_list(self.store.paths.schedules)
        items: list[ScheduledJobRecord] = []
        for raw in raw_list:
            norm = _normalize_job(raw)
            if norm is not None and not norm.get("done"):
                items.append(norm)
        items.sort(key=lambda r: (bool(r.get("paused")), float(r.get("next_ts") or 0.0)))
        return items

    def resolve_ref(self, ref: str) -> str | None:
        """Resolve a 1-based list index or exact job ID to an active job ID."""
        clean = (ref or "").strip()
        if not clean:
            return None
        active = self.list_active()
        if clean.isdigit():
            idx = int(clean)
            if 1 <= idx <= len(active):
                return str(active[idx - 1]["id"])
        for rec in active:
            if str(rec.get("id")) == clean:
                return clean
        return None

    def cancel(self, job_id: str) -> bool:
        """Remove an active scheduled job atomically."""
        removed = [False]

        def _apply(cur: list[Any]) -> list[Any]:
            out: list[Any] = []
            for raw in cur:
                norm = _normalize_job(raw)
                if norm is not None and norm.get("id") == job_id and not norm.get("done"):
                    removed[0] = True
                    continue
                if norm is not None and not norm.get("done"):
                    out.append(dict(norm))
            return out

        self.store.update_list(self.store.paths.schedules, _apply)
        if removed[0]:
            log_event(_LOGGER, logging.INFO, "schedule_cancelled", job_id=job_id)
        return removed[0]

    def toggle_pause(
        self, job_id: str, *, now: float | None = None
    ) -> ScheduledJobRecord | None:
        """Toggle paused state of an active job; advances past due time when resuming."""
        current_ts = now if now is not None else time.time()
        updated_box: list[ScheduledJobRecord | None] = [None]

        def _apply(cur: list[Any]) -> list[Any]:
            out: list[Any] = []
            for raw in cur:
                norm = _normalize_job(raw)
                if norm is None or norm.get("done"):
                    continue
                if norm.get("id") == job_id:
                    new_paused = not bool(norm.get("paused", False))
                    norm["paused"] = new_paused
                    if not new_paused and float(norm.get("next_ts") or 0.0) <= current_ts:
                        nxt = self._next_for_job(norm, current_ts)
                        norm["next_ts"] = nxt if nxt is not None else current_ts + 60.0
                    updated_box[0] = dict(norm)  # type: ignore[assignment]
                out.append(dict(norm))
            return out

        self.store.update_list(self.store.paths.schedules, _apply)
        result = updated_box[0]
        if result is not None:
            log_event(
                _LOGGER,
                logging.INFO,
                "schedule_toggled",
                job_id=job_id,
                paused=bool(result.get("paused")),
            )
        return result

    def snooze(
        self,
        job_id: str,
        preset: str,
        *,
        now: float | None = None,
    ) -> ScheduledJobRecord | None:
        """Snooze a scheduled job by preset (`15`, `60`, or `tom` = tomorrow 09:00 local)."""
        if preset not in SNOOZE_PRESETS:
            return None
        current_ts = now if now is not None else time.time()
        if preset in _SNOOZE_DELTAS_S:
            new_ts = current_ts + _SNOOZE_DELTAS_S[preset]
        else:
            settings = self.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone or "UTC")
            tomorrow = datetime.fromtimestamp(current_ts, zone).date() + timedelta(days=1)
            new_ts = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 9, 0, tzinfo=zone).timestamp()

        updated_box: list[ScheduledJobRecord | None] = [None]

        def _apply(cur: list[Any]) -> list[Any]:
            out: list[Any] = []
            for raw in cur:
                norm = _normalize_job(raw)
                if norm is None or norm.get("done"):
                    continue
                if norm.get("id") == job_id:
                    norm["next_ts"] = float(new_ts)
                    norm["paused"] = False
                    updated_box[0] = dict(norm)  # type: ignore[assignment]
                out.append(dict(norm))
            return out

        self.store.update_list(self.store.paths.schedules, _apply)
        result = updated_box[0]
        if result is not None:
            log_event(
                _LOGGER,
                logging.INFO,
                "schedule_snoozed",
                job_id=job_id,
                preset=preset,
                next_ts=round(float(new_ts), 1),
            )
        return result

    def wake_honesty_key(self, now: float | None = None) -> str:
        """Return i18n key honestly reflecting heartbeat/probe wake readiness."""
        settings = self.store.get_settings()
        if not bool(settings.get("heartbeat_enabled", False)):
            return "schedule.wake.hb_off"
        current_ts = now if now is not None else time.time()
        if self.heartbeat is not None:
            snap = self.heartbeat.status_snapshot(current_ts)
            if bool(snap.get("probe_cron_alive")) and float(snap.get("last_probe_ts") or 0.0) > 0:
                return "schedule.wake.probe_ok"
        return "schedule.wake.probe_unverified"

    def tick(self, now: float, send_fn: Callable[..., ApiResponse]) -> int:
        """Queue due non-paused scheduled jobs to `inbox.jsonl` (queue-first) and notify owner."""
        due_jobs: list[tuple[ScheduledJobRecord, float]] = []

        def _claim(cur: list[Any]) -> list[Any]:
            out: list[Any] = []
            for raw in cur:
                norm = _normalize_job(raw)
                if norm is None or norm.get("done"):
                    continue
                due_ts = float(norm.get("next_ts") or 0.0)
                if not norm.get("paused") and due_ts <= now:
                    norm["last_run_ts"] = float(now)
                    norm["run_count"] = int(norm.get("run_count") or 0) + 1
                    nxt = self._next_for_job(norm, now)
                    if nxt is not None:
                        norm["next_ts"] = nxt
                        out.append(dict(norm))
                    else:
                        norm["done"] = True
                    due_jobs.append((dict(norm), due_ts))  # type: ignore[arg-type]
                else:
                    out.append(dict(norm))
            return out

        self.store.update_list(self.store.paths.schedules, _claim)
        if not due_jobs:
            return 0

        lang = str(self.store.get_settings().get("language") or "fa")
        if lang not in ("fa", "en"):
            lang = "fa"
        pres_online = (
            self.presence.snapshot(now).muse_verified_online if self.presence is not None else False
        )
        queued_count = 0
        for rec, due_ts in due_jobs:
            job_id = str(rec["id"])
            prompt = str(rec.get("prompt") or "")
            if self.secret_guard.contains_secret(prompt):
                log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="schedule_tick")
                continue
            tid = _valid_thread_id(rec.get("thread_id"))
            item: InboxItem = {
                "type": "scheduled_task",
                "chat_id": self.config.owner_id,
                "message_id": None,
                "text": prompt,
                "thinking": "bubble",
                "queued_at": float(now),
                "idempotency_key": f"sch:{job_id}:{int(due_ts)}",
                "scheduled_job": {
                    "id": job_id,
                    "recurrence": rec.get("recurrence"),
                    "scheduled_for": due_ts,
                    "run_count": int(rec.get("run_count") or 1),
                },
            }
            if tid is not None:
                item["message_thread_id"] = tid
            if not pres_online:
                item["queued_while_asleep"] = True

            # Queue-first: persist to inbox.jsonl before notifying Telegram.
            self.store.append_inbox_locked([item])
            queued_count += 1
            log_event(
                _LOGGER,
                logging.INFO,
                "schedule_triggered",
                job_id=job_id,
                online=pres_online,
            )
            state_note = t(
                "schedule.triggered.online" if pres_online else "schedule.triggered.asleep",
                lang,
            )
            body = t(
                "schedule.triggered.body",
                lang,
                prompt=html.escape(prompt[:160]),
                state_note=state_note,
            )
            buttons: ButtonRows
            if rec.get("recurrence") in VALID_RECURRENCES:
                buttons = [
                    [
                        {"text": t("schedule.btn.snooze", lang), "data": f"sch:snz_menu:{job_id}"},
                        {"text": t("schedule.btn.cancel", lang), "data": f"sch:del:{job_id}"},
                    ]
                ]
            else:
                buttons = [[{"text": t("digest.btn.queue", lang), "data": "q:refresh"}]]
            send_fn(self.config.owner_id, body, buttons=buttons, thread_id=tid)
        return queued_count

    def render_list_view(
        self, lang: str, *, now: float | None = None
    ) -> tuple[str, ButtonRows | None]:
        """Render `/schedule` list with pause/resume, snooze, and cancel controls."""
        current_ts = now if now is not None else time.time()
        wake_note = t(self.wake_honesty_key(current_ts), lang)
        active = self.list_active()
        if not active:
            return f"{t('schedule.empty', lang)}\n\n{wake_note}", None
        settings = self.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone or "UTC")
        lines: list[str] = [t("schedule.title", lang)]
        rows: ButtonRows = []
        for idx, rec in enumerate(active, start=1):
            job_id = str(rec["id"])
            idx_s = format_digits(idx, lang)
            when = format_reminder_when(float(rec["next_ts"]), current_ts, zone, lang)
            recur = rec.get("recurrence")
            recur_badge = (
                f" 🔁 {t(f'reminder.recur.{recur}', lang)}" if recur in VALID_RECURRENCES else ""
            )
            paused = bool(rec.get("paused", False))
            paused_badge = f" · {t('schedule.paused_badge', lang)}" if paused else ""
            preview = html.escape(" ".join(str(rec.get("prompt") or "").split())[:72])
            lines.append(f"{idx_s}. 🗓 {when}{recur_badge}{paused_badge} — {preview}")
            toggle_icon = "▶️" if paused else "⏸"
            rows.append(
                [
                    {"text": f"{idx_s}. {bidi_ltr(job_id[:4])}", "data": "noop"},
                    {"text": toggle_icon, "data": f"sch:pause:{job_id}"},
                    {"text": "⏰", "data": f"sch:snz_menu:{job_id}"},
                    {"text": "❌", "data": f"sch:del:{job_id}"},
                ]
            )
        lines.append("")
        lines.append(wake_note)
        return "\n".join(lines), rows
