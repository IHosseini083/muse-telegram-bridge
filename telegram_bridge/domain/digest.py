"""Proactive morning digest, deadline nudges, and background-task notification tier."""

from __future__ import annotations

import html
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from telegram_bridge.config import (
    DEFAULT_DIGEST_ENABLED,
    DEFAULT_DIGEST_MAX_PER_DAY,
    DEFAULT_DIGEST_NUDGE_MIN,
    DEFAULT_DIGEST_QUIET_HOURS,
    DEFAULT_DIGEST_TIME,
    DEFAULT_NOTIFY_BG_TASKS,
    DEFAULT_NOTIFY_DIGEST,
    BridgeConfig,
    normalize_digest_max_per_day,
    normalize_digest_nudge_min,
    normalize_digest_time,
)
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.errors import ErrorClass
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, DigestItem
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import is_quiet_time
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport
from telegram_bridge.tz import format_local_time, resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.digest")

BRIEF_ITEM_KINDS: tuple[str, ...] = ("class", "review", "deadline", "note")
_BRIEF_KIND_ICONS: dict[str, str] = {
    "class": "📚",
    "review": "🔁",
    "deadline": "📌",
    "note": "📝",
}
_BRIEF_ITEMS_MAX = 50
_BRIEF_KEEP_DAYS = 7
_NUDGE_SENT_MAX = 200
_BG_TASK_STATUSES: tuple[str, ...] = ("ok", "failed", "cancelled")


def _format_duration_compact(seconds: float | None, lang: str) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    if total < 60:
        return t("digest.dur_sec", lang, n=format_digits(total, lang))
    mins, secs = divmod(total, 60)
    if mins < 60:
        return t(
            "digest.dur_min",
            lang,
            m=format_digits(mins, lang),
            s=format_digits(secs, lang),
        )
    hrs, mins = divmod(mins, 60)
    return t(
        "digest.dur_hr",
        lang,
        h=format_digits(hrs, lang),
        m=format_digits(mins, lang),
    )


class DigestService:
    """Manages morning briefs, deadline nudges, frequency caps, and bg-task notifications."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        reminders: ReminderService,
        *,
        heartbeat: HeartbeatService | None = None,
        presence: PresenceService | None = None,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.reminders = reminders
        self.heartbeat = heartbeat
        self.presence = presence
        self.secret_guard = secret_guard or SecretGuard()

    def get_state(self) -> dict[str, Any]:
        """Read `digest.json` tolerantly (missing or partial fields use safe defaults)."""
        raw = self.store.read_dict(self.store.paths.digest)
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _today_info(
        self, settings: Mapping[str, Any], now_ts: float
    ) -> tuple[str, str, datetime, Any]:
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
        now_dt = datetime.fromtimestamp(now_ts, zone)
        return now_dt.strftime("%Y-%m-%d"), now_dt.strftime("%H:%M"), now_dt, zone

    def _wake_honesty(self, settings: Mapping[str, Any], now_ts: float) -> tuple[bool, str]:
        """Return `(probe_ok, i18n_note_key)` honestly reflecting wake/probe verification."""
        if not bool(settings.get("heartbeat_enabled", False)):
            return False, "digest.wake_note.hb_off"
        if self.heartbeat is not None:
            snap = self.heartbeat.status_snapshot(now_ts)
            if bool(snap.get("probe_cron_alive")) and float(snap.get("last_probe_ts") or 0.0) > 0:
                return True, "digest.wake_note.ok"
            return False, "digest.wake_note.probe_unverified"
        return False, "digest.wake_note.probe_unverified"

    def add_brief_item(
        self,
        kind: str,
        title: str,
        *,
        date_str: str | None = None,
        detail: str = "",
        now: float | None = None,
    ) -> ApiResponse:
        """Append a worker-supplied brief item (`class|review|deadline|note`) atomically."""
        clean_kind = kind.strip().lower()
        if clean_kind not in BRIEF_ITEM_KINDS:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": f"invalid kind: {kind}",
            }
        clean_title = title.strip()[:160]
        clean_detail = detail.strip()[:300]
        if not clean_title:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "title is required",
            }
        if self.secret_guard.contains_secret(clean_title) or self.secret_guard.contains_secret(
            clean_detail
        ):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="digest_add")
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "brief item blocked by secret policy",
            }
        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        today_str, _hhmm, now_dt, _zone = self._today_info(settings, current_ts)
        target_date = (date_str or "").strip() or today_str
        try:
            datetime.strptime(target_date, "%Y-%m-%d")
        except ValueError:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "date must be YYYY-MM-DD",
            }
        cutoff_date = (now_dt - timedelta(days=_BRIEF_KEEP_DAYS)).strftime("%Y-%m-%d")
        item_id = uuid.uuid4().hex[:8]
        entry: DigestItem = {
            "id": item_id,
            "kind": clean_kind,
            "title": clean_title,
            "date": target_date,
            "created_at": current_ts,
        }
        if clean_detail:
            entry["detail"] = clean_detail

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            raw_items = out.get("brief_items")
            kept: list[dict[str, Any]] = []
            if isinstance(raw_items, list):
                for row in raw_items:
                    if not isinstance(row, Mapping):
                        continue
                    rdate = str(row.get("date") or "")
                    if rdate >= cutoff_date:
                        kept.append(dict(row))
            kept.append(dict(entry))
            if len(kept) > _BRIEF_ITEMS_MAX:
                kept = kept[-_BRIEF_ITEMS_MAX:]
            out["brief_items"] = kept
            return out

        self.store.update_dict(self.store.paths.digest, _apply)
        return {"ok": True, "item": dict(entry)}

    def clear_brief_items(self, *, date_str: str | None = None) -> int:
        """Remove brief items for a given `YYYY-MM-DD` date, or all items when omitted."""
        target = (date_str or "").strip() or None
        removed = [0]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw_items = cur.get("brief_items")
            if not isinstance(raw_items, list):
                return cur
            if target is None:
                removed[0] = len(raw_items)
                return {**cur, "brief_items": []}
            kept = [
                row
                for row in raw_items
                if isinstance(row, Mapping) and str(row.get("date") or "") != target
            ]
            removed[0] = len(raw_items) - len(kept)
            return {**cur, "brief_items": kept}

        self.store.update_dict(self.store.paths.digest, _apply)
        return removed[0]

    def mute_today(self, now: float | None = None) -> str:
        """Mute proactive morning brief & nudges for the rest of today in owner timezone."""
        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        today_str, _hhmm, _dt, _zone = self._today_info(settings, current_ts)
        self.store.update_dict(
            self.store.paths.digest,
            lambda cur: {**cur, "muted_date": today_str},
        )
        return today_str

    def status_snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return a structured status snapshot for `/digest` and `bin/tg.py digest-status`."""
        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        state = self.get_state()
        today_str, _hhmm, _dt, _zone = self._today_info(settings, current_ts)
        sent_today = (
            int(state.get("proactive_count") or 0) if state.get("proactive_day") == today_str else 0
        )
        raw_items = state.get("brief_items")
        items_today = (
            sum(
                1
                for row in raw_items
                if isinstance(row, Mapping) and str(row.get("date") or "") == today_str
            )
            if isinstance(raw_items, list)
            else 0
        )
        probe_ok, wake_note_key = self._wake_honesty(settings, current_ts)
        return {
            "enabled": bool(settings.get("digest_enabled", DEFAULT_DIGEST_ENABLED)),
            "time": normalize_digest_time(settings.get("digest_time", DEFAULT_DIGEST_TIME)),
            "nudge_min": normalize_digest_nudge_min(
                settings.get("digest_nudge_min", DEFAULT_DIGEST_NUDGE_MIN)
            ),
            "quiet_hours": bool(settings.get("digest_quiet_hours", DEFAULT_DIGEST_QUIET_HOURS)),
            "notify_digest": bool(settings.get("notify_digest", DEFAULT_NOTIFY_DIGEST)),
            "notify_bg_tasks": bool(settings.get("notify_bg_tasks", DEFAULT_NOTIFY_BG_TASKS)),
            "max_per_day": normalize_digest_max_per_day(
                settings.get("digest_max_per_day", DEFAULT_DIGEST_MAX_PER_DAY)
            ),
            "sent_today": sent_today,
            "muted_today": state.get("muted_date") == today_str,
            "brief_items_today": items_today,
            "last_morning_date": str(state.get("last_morning_date") or ""),
            "bg_notified_count": int(state.get("bg_notified_count") or 0),
            "probe_ok": probe_ok,
            "wake_note_key": wake_note_key,
            "today": today_str,
        }

    def render_morning_brief(
        self,
        lang: str,
        *,
        now: float | None = None,
        preview: bool = False,
    ) -> tuple[str, ButtonRows]:
        """Render the localized morning brief without fabricating missing items."""
        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        state = self.get_state()
        today_str, _hhmm, _now_dt, zone = self._today_info(settings, current_ts)
        lines: list[str] = [
            t(
                "digest.brief.title_preview" if preview else "digest.brief.title",
                lang,
                date=bidi_ltr(today_str),
            )
        ]

        # Worker-supplied brief items (classes / reviews / deadlines / notes) for today.
        raw_items = state.get("brief_items")
        today_items = [
            row
            for row in (raw_items if isinstance(raw_items, list) else [])
            if isinstance(row, Mapping) and str(row.get("date") or "") == today_str
        ]
        if today_items:
            lines.append("")
            lines.append(t("digest.brief.section_items", lang))
            for row in today_items[:12]:
                rkind = str(row.get("kind") or "note")
                icon = _BRIEF_KIND_ICONS.get(rkind, "📝")
                title_esc = html.escape(str(row.get("title") or "")[:120])
                detail = str(row.get("detail") or "").strip()
                suffix = f" — <i>{html.escape(detail[:80])}</i>" if detail else ""
                lines.append(f"{icon} {title_esc}{suffix}")

        # Pending reminders due today / overdue.
        pending = self.reminders.list_pending()
        due_today: list[Mapping[str, Any]] = []
        later_count = 0
        for rec in pending:
            raw_ts = rec.get("ts")
            if not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool):
                continue
            rem_date = datetime.fromtimestamp(float(raw_ts), zone).strftime("%Y-%m-%d")
            if rem_date <= today_str:
                due_today.append(rec)
            else:
                later_count += 1
        lines.append("")
        if due_today:
            lines.append(
                t(
                    "digest.brief.section_reminders",
                    lang,
                    count=format_digits(len(due_today), lang),
                )
            )
            for due_rec in due_today[:8]:
                clock = bidi_ltr(format_local_time(float(due_rec["ts"]), zone, "%H:%M"))
                text_esc = html.escape(str(due_rec.get("text") or "")[:100])
                lines.append(f"• {clock} — {text_esc}")
        else:
            lines.append(t("digest.brief.reminders_none", lang))
        if later_count > 0:
            lines.append(
                t("digest.brief.reminders_later", lang, count=format_digits(later_count, lang))
            )

        # Queued inbox count if anything is waiting.
        queued = self.store.list_queued_items()
        if queued:
            lines.append("")
            lines.append(
                t("digest.brief.queue_waiting", lang, count=format_digits(len(queued), lang))
            )

        # Honest wake/probe notice.
        probe_ok, wake_note_key = self._wake_honesty(settings, current_ts)
        if not probe_ok:
            lines.append("")
            lines.append(t(wake_note_key, lang))

        buttons: ButtonRows = [
            [
                {"text": t("digest.btn.reminders", lang), "data": "rem:list"},
                {"text": t("digest.btn.queue", lang), "data": "q:refresh"},
            ],
            [
                {"text": t("digest.btn.mute_today", lang), "data": "dig:mute_today"},
                {"text": t("digest.btn.settings", lang), "data": "dig:open"},
            ],
        ]
        return "\n".join(lines), buttons

    def render_settings_panel(
        self, lang: str, *, now: float | None = None
    ) -> tuple[str, ButtonRows]:
        """Render the localized `/digest` status and inline controls panel."""
        snap = self.status_snapshot(now=now)
        state_lbl = t("digest.state.on" if snap["enabled"] else "digest.state.off", lang)
        quiet_lbl = t("digest.state.on" if snap["quiet_hours"] else "digest.state.off", lang)
        nudge_val = int(snap["nudge_min"])
        nudge_lbl = (
            t("digest.nudge.off", lang)
            if nudge_val == 0
            else t("digest.nudge.min", lang, n=format_digits(nudge_val, lang))
        )
        muted_line = "\n" + t("digest.panel.muted_today", lang) if snap["muted_today"] else ""
        wake_line = t(str(snap["wake_note_key"]), lang)
        body = (
            t(
                "digest.panel.body",
                lang,
                state=state_lbl,
                time=bidi_ltr(str(snap["time"])),
                nudge=nudge_lbl,
                quiet=quiet_lbl,
                sent=format_digits(int(snap["sent_today"]), lang),
                cap=format_digits(int(snap["max_per_day"]), lang),
                items=format_digits(int(snap["brief_items_today"]), lang),
            )
            + muted_line
            + "\n\n"
            + wake_line
        )
        buttons: ButtonRows = [
            [
                {
                    "text": t(
                        "digest.btn.disable" if snap["enabled"] else "digest.btn.enable", lang
                    ),
                    "data": "dig:toggle",
                },
                {"text": t("digest.btn.now", lang), "data": "dig:now"},
            ],
            [
                {
                    "text": t("digest.btn.time", lang, time=str(snap["time"])),
                    "data": "dig:time",
                },
                {
                    "text": t("digest.btn.nudge", lang, value=nudge_lbl),
                    "data": "dig:nudge",
                },
            ],
            [
                {
                    "text": t(
                        "digest.btn.cap",
                        lang,
                        cap=format_digits(int(snap["max_per_day"]), lang),
                    ),
                    "data": "dig:cap",
                },
                {
                    "text": t("digest.btn.quiet", lang, state=quiet_lbl),
                    "data": "dig:quiet",
                },
            ],
        ]
        return body, buttons

    def tick(self, now: float, send_fn: Callable[..., Any]) -> int:
        """Send due morning brief and deadline nudges honoring quiet hours and daily cap."""
        settings = self.store.get_settings()
        if not bool(settings.get("digest_enabled", DEFAULT_DIGEST_ENABLED)):
            return 0
        today_str, local_hhmm, now_dt, _zone = self._today_info(settings, now)
        quiet_defer = bool(settings.get("digest_quiet_hours", DEFAULT_DIGEST_QUIET_HOURS))
        in_quiet = is_quiet_time(settings, default_tz=self.config.timezone, now_dt=now_dt)
        if quiet_defer and in_quiet:
            return 0

        state = self.get_state()
        if state.get("muted_date") == today_str:
            return 0

        max_per_day = normalize_digest_max_per_day(
            settings.get("digest_max_per_day", DEFAULT_DIGEST_MAX_PER_DAY)
        )
        sent_today = (
            int(state.get("proactive_count") or 0) if state.get("proactive_day") == today_str else 0
        )
        if sent_today >= max_per_day:
            return 0

        silent = (not bool(settings.get("notify_digest", DEFAULT_NOTIFY_DIGEST))) or in_quiet
        lang = self.store.resolve_language()
        sent_now = 0

        # 1. Morning brief (once per local day at/after digest_time).
        target_time = normalize_digest_time(settings.get("digest_time", DEFAULT_DIGEST_TIME))
        if state.get("last_morning_date") != today_str and local_hhmm >= target_time:
            body, buttons = self.render_morning_brief(lang, now=now, preview=False)
            res = send_fn(
                self.config.owner_id,
                body,
                buttons=buttons,
                disable_notification=silent,
            )
            if bool(res.get("ok")):

                def _mark_brief(cur: dict[str, Any]) -> dict[str, Any]:
                    out = dict(cur)
                    cnt = (
                        int(out.get("proactive_count") or 0)
                        if out.get("proactive_day") == today_str
                        else 0
                    )
                    out["last_morning_date"] = today_str
                    out["last_morning_ts"] = now
                    out["proactive_day"] = today_str
                    out["proactive_count"] = cnt + 1
                    out["last_proactive_ts"] = now
                    return out

                self.store.update_dict(self.store.paths.digest, _mark_brief)
                log_event(_LOGGER, logging.INFO, "digest_sent", silent=silent)
                sent_today += 1
                sent_now += 1

        # 2. Deadline nudges for upcoming reminders inside lead window.
        nudge_min = normalize_digest_nudge_min(
            settings.get("digest_nudge_min", DEFAULT_DIGEST_NUDGE_MIN)
        )
        if nudge_min > 0 and sent_today < max_per_day:
            raw_sent = state.get("nudge_sent")
            nudge_sent: dict[str, float] = (
                {str(k): float(v) for k, v in raw_sent.items() if isinstance(v, (int, float))}
                if isinstance(raw_sent, Mapping)
                else {}
            )
            window_s = nudge_min * 60.0
            for rec in self.reminders.list_pending():
                if sent_today >= max_per_day:
                    break
                rid = str(rec.get("id") or "")
                raw_ts = rec.get("ts")
                if not rid or not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool):
                    continue
                delta = float(raw_ts) - now
                if not (60.0 <= delta <= window_s):
                    continue
                occ_key = f"{rid}:{int(raw_ts)}"
                if occ_key in nudge_sent:
                    continue
                mins_left = max(1, round(delta / 60.0))
                body = t(
                    "digest.nudge.body",
                    lang,
                    minutes=format_digits(mins_left, lang),
                    text=html.escape(str(rec.get("text") or "")[:140]),
                )
                btns: ButtonRows = [
                    [
                        {"text": t("reminder.btn.done", lang), "data": f"rem:done:{rid}"},
                        {"text": t("reminder.btn.snooze_60", lang), "data": f"rem:snz:60:{rid}"},
                    ]
                ]
                res = send_fn(
                    self.config.owner_id,
                    body,
                    buttons=btns,
                    disable_notification=silent,
                )
                if bool(res.get("ok")):
                    nudge_sent[occ_key] = now

                    def _mark_nudge(cur: dict[str, Any], _key: str = occ_key) -> dict[str, Any]:
                        out = dict(cur)
                        cnt = (
                            int(out.get("proactive_count") or 0)
                            if out.get("proactive_day") == today_str
                            else 0
                        )
                        existing = out.get("nudge_sent")
                        updated_nudge: dict[str, float] = (
                            {
                                str(k): float(v)
                                for k, v in existing.items()
                                if isinstance(v, (int, float))
                            }
                            if isinstance(existing, Mapping)
                            else {}
                        )
                        updated_nudge[_key] = now
                        if len(updated_nudge) > _NUDGE_SENT_MAX:
                            newest = sorted(
                                updated_nudge.items(), key=lambda kv: kv[1], reverse=True
                            )[:_NUDGE_SENT_MAX]
                            updated_nudge = dict(newest)
                        out["nudge_sent"] = updated_nudge
                        out["proactive_day"] = today_str
                        out["proactive_count"] = cnt + 1
                        out["last_proactive_ts"] = now
                        return out

                    self.store.update_dict(self.store.paths.digest, _mark_nudge)
                    log_event(_LOGGER, logging.INFO, "deadline_nudge_sent", silent=silent)
                    sent_today += 1
                    sent_now += 1
        return sent_now

    def send_bg_task_notification(
        self,
        transport: TelegramTransport,
        chat_id: int | str,
        title: str,
        *,
        status: str = "ok",
        summary: str = "",
        duration_s: float | None = None,
        task_id: str | None = None,
        thread: int | str | None = None,
        force_ring: bool = False,
        now: float | None = None,
    ) -> ApiResponse:
        """Deliver a first-class background-task completion notification to the owner."""
        if str(chat_id) != str(self.config.owner_id):
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "background task notifications are owner-only",
            }
        clean_status = status.strip().lower()
        if clean_status not in _BG_TASK_STATUSES:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": f"invalid status: {status}",
            }
        clean_title = title.strip()[:160]
        clean_summary = summary.strip()[:600]
        clean_task_id = (task_id or "").strip()[:64]
        if not clean_title:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "title is required",
            }
        if (
            self.secret_guard.contains_secret(clean_title)
            or self.secret_guard.contains_secret(clean_summary)
            or self.secret_guard.contains_secret(clean_task_id)
        ):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="bg_notify")
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }

        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        _today, _hhmm, now_dt, _zone = self._today_info(settings, current_ts)
        in_quiet = is_quiet_time(settings, default_tz=self.config.timezone, now_dt=now_dt)
        notify_on = bool(settings.get("notify_bg_tasks", DEFAULT_NOTIFY_BG_TASKS))
        silent = False if force_ring else ((not notify_on) or in_quiet)

        lang = self.store.resolve_language()
        lines: list[str] = [
            t(f"bg_task.title.{clean_status}", lang, title=html.escape(clean_title))
        ]
        meta_parts: list[str] = []
        dur_str = _format_duration_compact(duration_s, lang)
        if dur_str:
            meta_parts.append(dur_str)
        if clean_task_id:
            meta_parts.append(bidi_ltr(f"#{html.escape(clean_task_id)}"))
        if meta_parts:
            lines.append(f"<i>{' · '.join(meta_parts)}</i>")
        if clean_summary:
            lines.append("")
            lines.append(html.escape(clean_summary))

        payload: dict[str, Any] = {
            "chat_id": self.config.owner_id,
            "text": "\n".join(lines),
            "parse_mode": "HTML",
            "disable_notification": silent,
        }
        if thread is not None and str(thread).isdigit() and int(thread) > 0:
            payload["message_thread_id"] = int(thread)

        res = transport.call("sendMessage", payload)
        if bool(res.get("ok")):
            self.store.update_dict(
                self.store.paths.digest,
                lambda cur: {
                    **cur,
                    "bg_notified_count": int(cur.get("bg_notified_count") or 0) + 1,
                },
            )
            log_event(
                _LOGGER,
                logging.INFO,
                "bg_task_notified",
                status=clean_status,
                silent=silent,
            )
        return res
