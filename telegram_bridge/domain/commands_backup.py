"""Zero-token `/backup` command handler, NL schedule parser, and `bkp:` callback router."""

from __future__ import annotations

import html
import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from telegram_bridge.config import (
    BACKUP_DAILY_TIME_CHOICES,
    BACKUP_INTERVAL_CHOICES,
    BACKUP_KEEP_N_CHOICES,
    DEFAULT_BACKUP_TIMEZONE,
    MAX_BACKUP_INTERVAL_HOURS,
    MAX_BACKUP_KEEP_N,
    MIN_BACKUP_INTERVAL_HOURS,
    MIN_BACKUP_KEEP_N,
    BridgeConfig,
)
from telegram_bridge.domain.backup import (
    BackupService,
    ImportResult,
    compute_next_due_ts,
    format_backup_timestamps,
    format_elapsed_duration,
    format_size_bytes,
    list_stored_backups,
)
from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    normalize_persian,
)
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, InboxItem
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.store import StateStore

_LOGGER = get_logger("telegram_bridge.backup.commands")

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PAGE_SIZE = 5

_WEEKDAY_TOKENS: tuple[tuple[str, int], ...] = (
    # Longest Persian variants first so یکشنبه/دوشنبه/... never match شنبه.
    ("یک‌شنبه", 6),
    ("یکشنبه", 6),
    ("یک شنبه", 6),
    ("دو‌شنبه", 0),
    ("دوشنبه", 0),
    ("دو شنبه", 0),
    ("سه‌شنبه", 1),
    ("سه شنبه", 1),
    ("سهشنبه", 1),
    ("چهار‌شنبه", 2),
    ("چهارشنبه", 2),
    ("چهار شنبه", 2),
    ("پنج‌شنبه", 3),
    ("پنج شنبه", 3),
    ("پنجشنبه", 3),
    ("جمعه", 4),
    ("شنبه", 5),
    ("wednesday", 2),
    ("thursday", 3),
    ("saturday", 5),
    ("tuesday", 1),
    ("monday", 0),
    ("friday", 4),
    ("sunday", 6),
    ("wed", 2),
    ("thu", 3),
    ("thur", 3),
    ("sat", 5),
    ("tue", 1),
    ("mon", 0),
    ("fri", 4),
    ("sun", 6),
)

_BACKUP_WORD_RE = re.compile(r"(?:بکاپ|بک‌آپ|پشتیبان|backup)", re.I)
_QUESTION_RE = re.compile(r"[؟?]|(?:چیست|چیه|چطور|چگونه|آیا|دیروز|پریروز|چرا)")
_OFF_RE = re.compile(
    r"(?:(?:بکاپ|بک‌آپ|پشتیبان)\s+(?:خودکار|اتوماتیک|زمان‌بندی(?:شده)?)\s+(?:رو|را)?\s*(?:خاموش|متوقف|لغو|غیرفعال)\s*کن)"
    r"|(?:زمان‌بندی\s+(?:بکاپ|بک‌آپ)\s+(?:رو|را)?\s*(?:خاموش|متوقف|لغو|غیرفعال)\s*کن)"
    r"|(?:turn\s+off|disable|stop)\s+(?:the\s+)?(?:auto(?:matic)?\s+)?backup(?:\s+schedule)?"
    r"|(?:disable|stop)\s+backup\s+schedule",
    re.I,
)
_INTERVAL_FA_RE = re.compile(r"هر\s*(\d{1,3})\s*(?:ساعت|ساعته)")
_INTERVAL_EN_RE = re.compile(r"every\s*(\d{1,3})\s*(?:h|hr|hrs|hour|hours)\b", re.I)
_DAILY_FA_RE = re.compile(
    r"(?:هر\s*روز|روزانه)\s*(?:ساعت\s*)?(\d{1,2})(?::(\d{2}))?",
)
_DAILY_EN_RE = re.compile(
    r"(?:every\s*day|everyday|daily)\s*(?:backup\s*)?(?:at\s*)?(\d{1,2})(?::(\d{2}))?",
    re.I,
)
_DAILY_EN_ALT_RE = re.compile(
    r"daily\s+backup\s+(?:at\s*)?(\d{1,2})(?::(\d{2}))?",
    re.I,
)
_WEEKLY_FA_RE = re.compile(
    r"(?:هر|هفتگی)\s+(?:روز\s+)?([^\s\d]+(?:\s+شنبه)?)\s+(?:ساعت\s*)?(\d{1,2})(?::(\d{2}))?",
)
_WEEKLY_EN_RE = re.compile(
    r"(?:every|weekly\s+backup\s+on|weekly\s+on)\s+([a-z]+)\s+(?:backup\s+)?(?:at\s*)?"
    r"(\d{1,2})(?::(\d{2}))?",
    re.I,
)
_WEEKLY_SHORT_DAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass(frozen=True, slots=True)
class ParsedBackupSchedule:
    """Normalized settings patch parsed from natural-language schedule text."""

    patch: dict[str, Any]
    kind: str  # "off" | "interval" | "daily" | "weekly"


def _norm_nl(text: str) -> str:
    return normalize_persian(text).translate(_DIGIT_TRANS).strip()


def _match_weekday(token: str) -> int | None:
    clean = _norm_nl(token).replace("\u200c", "").strip(" ,:؛،.")
    for name, wd in _WEEKDAY_TOKENS:
        if clean == name.replace("\u200c", ""):
            return wd
    return None


def _valid_clock(hour_s: str, min_s: str | None) -> str | None:
    if not hour_s.isdigit():
        return None
    hour = int(hour_s)
    minute = int(min_s) if (min_s and min_s.isdigit()) else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def parse_backup_schedule_intent(text: str) -> ParsedBackupSchedule | None:
    """Parse concise Persian or English backup-schedule requests with high precision."""
    if not text or len(text) > 160:
        return None
    norm = _norm_nl(text)
    if not _BACKUP_WORD_RE.search(norm):
        return None
    if _QUESTION_RE.search(norm):
        return None

    if _OFF_RE.search(norm):
        return ParsedBackupSchedule(patch={"schedule_mode": "off"}, kind="off")

    for rx in (_INTERVAL_FA_RE, _INTERVAL_EN_RE):
        match = rx.search(norm)
        if match:
            hrs = int(match.group(1))
            if MIN_BACKUP_INTERVAL_HOURS <= hrs <= MAX_BACKUP_INTERVAL_HOURS:
                return ParsedBackupSchedule(
                    patch={"schedule_mode": "interval", "interval_hours": hrs},
                    kind="interval",
                )
            return None

    for rx in (_WEEKLY_FA_RE, _WEEKLY_EN_RE):
        match = rx.search(norm)
        if match:
            wd = _match_weekday(match.group(1))
            clock = _valid_clock(match.group(2), match.group(3))
            if wd is not None and clock is not None:
                return ParsedBackupSchedule(
                    patch={
                        "schedule_mode": "weekly",
                        "weekly_day": wd,
                        "weekly_time": clock,
                    },
                    kind="weekly",
                )

    for rx in (_DAILY_FA_RE, _DAILY_EN_ALT_RE, _DAILY_EN_RE):
        match = rx.search(norm)
        if match:
            clock = _valid_clock(match.group(1), match.group(2))
            if clock is not None:
                return ParsedBackupSchedule(
                    patch={"schedule_mode": "daily", "daily_time": clock},
                    kind="daily",
                )

    return None


def format_schedule_summary(backup_cfg: Mapping[str, Any], lang: str) -> str:
    """Format the active backup schedule mode into a concise localized string."""
    mode = str(backup_cfg.get("schedule_mode") or "off")
    if mode == "interval":
        hrs = int(backup_cfg.get("interval_hours") or 24)
        return t("backup.mode.interval", lang, hours=format_digits(hrs, lang))
    if mode == "daily":
        clock = bidi_ltr(format_digits(str(backup_cfg.get("daily_time") or "03:00"), lang))
        return t("backup.mode.daily", lang, time=clock)
    if mode == "weekly":
        wd = int(backup_cfg.get("weekly_day") or 4) % 7
        clock = bidi_ltr(format_digits(str(backup_cfg.get("weekly_time") or "03:00"), lang))
        return t("backup.mode.weekly", lang, day=t(f"backup.weekday.{wd}", lang), time=clock)
    return t("backup.mode.off", lang)


def _format_last_success_line(service: BackupService, bcfg: Mapping[str, Any], lang: str) -> str:
    tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
    tz_fallback = bcfg.get("timezone_source") == "fallback"
    last_info = service.get_last_success_info()
    if last_info is not None and float(last_info.get("ts") or 0.0) > 0.0:
        last_ts = float(last_info["ts"])
        li_ts = format_backup_timestamps(last_ts, tz_name, is_fallback=tz_fallback)
        last_tier = str(last_info.get("tier") or bcfg["tier"])
        last_tier_lbl = t(
            f"backup.tier.{last_tier if last_tier in ('vital', 'full') else 'vital'}", lang
        )
        raw_size = last_info.get("size_bytes")
        size_part = (
            f" · {bidi_ltr(format_size_bytes(int(raw_size)))}"
            if isinstance(raw_size, (int, float))
            else ""
        )
        return (
            f"{li_ts.human_with_tz(lang)} ({bidi_ltr(li_ts.gregorian_iso)}) — "
            f"{last_tier_lbl}{size_part}"
        )
    return t("backup.status.last_none", lang)


def render_schedule_panel(
    service: BackupService,
    lang: str,
    *,
    now_ts: float | None = None,
) -> tuple[str, ButtonRows]:
    """Render `/backup schedule` status summary and inline controls (max 2 buttons/row)."""
    bcfg = service.get_config()
    tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
    tz_fallback = bcfg.get("timezone_source") == "fallback"
    current_ts = float(service._clock() if now_ts is None else now_ts)
    last_str = _format_last_success_line(service, bcfg, lang)

    due_ts = compute_next_due_ts(bcfg, now_ts=current_ts)
    if due_ts is not None:
        nxt_info = format_backup_timestamps(due_ts, tz_name, is_fallback=tz_fallback)
        next_str = f"{nxt_info.human_with_tz(lang)} ({bidi_ltr(nxt_info.gregorian_iso)})"
    else:
        next_str = t("backup.schedule.next_none", lang)

    now_info = format_backup_timestamps(current_ts, tz_name, is_fallback=tz_fallback)
    tz_disp = (
        f"{now_info.tz_label} — {t('backup.tz.fallback_suffix', lang)}"
        if tz_fallback
        else now_info.tz_label
    )
    tier = str(bcfg["tier"]) if str(bcfg["tier"]) in ("vital", "full") else "vital"
    keep_n = int(bcfg["keep_n"])
    send_zip = bool(bcfg["send_zip"])
    mode = str(bcfg["schedule_mode"])
    disabled_note = "" if service.is_enabled() else t("backup.status.disabled_note", lang)
    mode_lbl = format_schedule_summary(bcfg, lang) + disabled_note
    body = t(
        "backup.schedule.title",
        lang,
        mode=mode_lbl,
        tier=t(f"backup.tier.{tier}", lang),
        keep_n=format_digits(keep_n, lang),
        send_zip=t("backup.send_state.on" if send_zip else "backup.send_state.off", lang),
        tz=bidi_ltr(html.escape(tz_disp)),
        last_run=last_str,
        next_run=next_str,
    )
    active_int = int(bcfg["interval_hours"]) if mode == "interval" else -1
    custom_active = mode == "interval" and active_int not in BACKUP_INTERVAL_CHOICES

    def _int_btn(hrs: int) -> dict[str, str]:
        mark = "✓ " if active_int == hrs else ""
        return {
            "text": f"{mark}{t('backup.schedule.btn.every', lang, hours=format_digits(hrs, lang))}",
            "data": f"bkp:sch:int:{hrs}",
        }

    custom_mark = "✓ " if custom_active else ""
    daily_mark = "✓ " if mode == "daily" else ""
    weekly_mark = "✓ " if mode == "weekly" else ""
    off_mark = "✓ " if mode == "off" else ""

    buttons: ButtonRows = [
        [_int_btn(BACKUP_INTERVAL_CHOICES[0]), _int_btn(BACKUP_INTERVAL_CHOICES[1])],  # type: ignore[list-item]
        [_int_btn(BACKUP_INTERVAL_CHOICES[2]), _int_btn(BACKUP_INTERVAL_CHOICES[3])],  # type: ignore[list-item]
        [
            {
                "text": f"{custom_mark}{t('backup.schedule.btn.custom', lang)}",
                "data": "bkp:sch:custom",
            },
            {
                "text": f"{daily_mark}{t('backup.schedule.btn.daily', lang)}",
                "data": "bkp:sch:daily_pick",
            },
        ],
        [
            {
                "text": f"{weekly_mark}{t('backup.schedule.btn.weekly', lang)}",
                "data": "bkp:sch:wk_day",
            },
            {
                "text": t("backup.schedule.btn.keep", lang, n=format_digits(keep_n, lang)),
                "data": "bkp:sch:keep_pick",
            },
        ],
        [
            {
                "text": t(
                    "backup.schedule.btn.send",
                    lang,
                    state=t("backup.send_state.on" if send_zip else "backup.send_state.off", lang),
                ),
                "data": "bkp:sch:send",
            },
            {
                "text": t("backup.schedule.btn.tier", lang, tier=t(f"backup.tier.{tier}", lang)),
                "data": "bkp:sch:tier",
            },
        ],
        [
            {"text": f"{off_mark}{t('backup.schedule.btn.off', lang)}", "data": "bkp:sch:off"},
            {"text": t("backup.schedule.btn.now", lang), "data": f"bkp:run:{tier}"},
        ],
        [
            {"text": t("backup.schedule.btn.list", lang), "data": "bkp:list:0"},
            {"text": t("backup.schedule.btn.back", lang), "data": "panel:main"},
        ],
    ]
    return body, buttons


def render_backup_list(
    service: BackupService,
    lang: str,
    *,
    page: int = 0,
) -> tuple[str, ButtonRows]:
    """Render paginated `/backup list` with re-send and delete buttons."""
    bcfg = service.get_config()
    tier = str(bcfg["tier"]) if str(bcfg["tier"]) in ("vital", "full") else "vital"
    items = list_stored_backups(service.muse_home)
    if not items:
        return (
            t("backup.list.empty", lang),
            [
                [
                    {"text": t("backup.schedule.btn.now", lang), "data": f"bkp:run:{tier}"},
                    {"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:view"},
                ]
            ],
        )
    total_pages = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    cur_page = max(0, min(page, total_pages - 1))
    start = cur_page * _PAGE_SIZE
    slice_items = items[start : start + _PAGE_SIZE]
    tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
    tz_fallback = bcfg.get("timezone_source") == "fallback"

    lines: list[str] = []
    rows: ButtonRows = []
    for idx, info in enumerate(slice_items, start=start + 1):
        ts_info = format_backup_timestamps(info.mtime_ts, tz_name, is_fallback=tz_fallback)
        idx_s = format_digits(idx, lang)
        tier_lbl = t(f"backup.tier.{info.tier}", lang)
        size_lbl = bidi_ltr(format_size_bytes(info.size_bytes))
        lines.append(
            f"{idx_s}. {ts_info.human_with_tz(lang)} ({bidi_ltr(ts_info.gregorian_iso)}) — "
            f"{tier_lbl} · {size_lbl}"
        )
        rows.append(
            [
                {
                    "text": f"{t('backup.list.btn.send', lang)} #{idx_s}",
                    "data": f"bkp:send:{info.id}",
                },
                {
                    "text": f"{t('backup.list.btn.delete', lang)} #{idx_s}",
                    "data": f"bkp:del_ask:{info.id}:{cur_page}",
                },
            ]
        )

    nav_row: list[dict[str, str]] = []
    if cur_page > 0:
        nav_row.append(
            {"text": t("backup.list.btn.prev", lang), "data": f"bkp:list:{cur_page - 1}"}
        )
    if cur_page + 1 < total_pages:
        nav_row.append(
            {"text": t("backup.list.btn.next", lang), "data": f"bkp:list:{cur_page + 1}"}
        )
    if nav_row:
        rows.append(nav_row)  # type: ignore[arg-type]
    rows.append([{"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:view"}])

    page_lbl = bidi_ltr(f"{cur_page + 1}/{total_pages}")
    body = t("backup.list.title", lang, page=page_lbl, lines="\n".join(lines))
    return body, rows


def render_backup_status(
    service: BackupService,
    store: StateStore,
    config: BridgeConfig,
    lang: str,
    *,
    get_last_error: Callable[[], str] | None = None,
    now_ts: float | None = None,
) -> tuple[str, ButtonRows]:
    """Render honest live `/backup status` with run stage, last backup, schedule & reachability."""
    current_ts = float(service._clock() if now_ts is None else now_ts)
    bcfg = service.get_config()
    tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
    tz_fallback = bcfg.get("timezone_source") == "fallback"
    tier = str(bcfg["tier"]) if str(bcfg["tier"]) in ("vital", "full") else "vital"

    active = service.get_active_run()
    if active is not None:
        stage_raw = str(active.get("stage") or "running")
        if stage_raw not in ("starting", "scanning", "compressing", "uploading"):
            stage_raw = "running"
        stage_lbl = t(f"backup.stage.{stage_raw}", lang)
        tier_raw = str(active.get("tier") or tier)
        tier_lbl = t(f"backup.tier.{tier_raw if tier_raw in ('vital', 'full') else 'vital'}", lang)
        started_raw = active.get("started_at")
        started_ts = float(started_raw) if isinstance(started_raw, (int, float)) else current_ts
        started_str = format_backup_timestamps(
            started_ts, tz_name, is_fallback=tz_fallback
        ).human_with_tz(lang)
        elapsed_str = format_elapsed_duration(max(0.0, current_ts - started_ts), lang)
        file_count = active.get("file_count")
        if isinstance(file_count, int) and not isinstance(file_count, bool):
            state_str = t(
                "backup.status.state_running_files",
                lang,
                stage=stage_lbl,
                count=format_digits(file_count, lang),
                tier=tier_lbl,
                started=started_str,
                elapsed=elapsed_str,
            )
        else:
            state_str = t(
                "backup.status.state_running",
                lang,
                stage=stage_lbl,
                tier=tier_lbl,
                started=started_str,
                elapsed=elapsed_str,
            )
    else:
        disabled_note = "" if service.is_enabled() else t("backup.status.disabled_note", lang)
        state_str = t("backup.status.state_idle", lang, disabled_note=disabled_note)

    last_str = _format_last_success_line(service, bcfg, lang)

    sched_str = format_schedule_summary(bcfg, lang)
    due_ts = compute_next_due_ts(bcfg, now_ts=current_ts)
    if due_ts is not None:
        nxt_info = format_backup_timestamps(due_ts, tz_name, is_fallback=tz_fallback)
        next_str = f"{nxt_info.human_with_tz(lang)} ({bidi_ltr(nxt_info.gregorian_iso)})"
    else:
        next_str = t("backup.schedule.next_none", lang)

    loop_age = store.file_age(store.paths.loop_heartbeat, current_ts)
    hb_age = store.file_age(store.paths.listener_heartbeat, current_ts)
    last_err = (get_last_error() if get_last_error is not None else "") or ""

    if last_err:
        reach_str = t(
            "backup.status.reach.degraded",
            lang,
            reason=bidi_ltr(html.escape(last_err[:80])),
        )
    elif loop_age is not None and loop_age <= config.timing.loop_hb_stale_s:
        reach_str = t(
            "backup.status.reach.poll_ok",
            lang,
            ago=format_elapsed_duration(max(0.0, loop_age), lang),
        )
    elif hb_age is not None and hb_age <= config.timing.loop_hb_stale_s:
        reach_str = t("backup.status.reach.active_no_ts", lang)
    else:
        reach_str = t("backup.status.reach.stale", lang)

    body = t(
        "backup.status.title",
        lang,
        state=state_str,
        last_backup=last_str,
        schedule=sched_str,
        next_run=next_str,
        reachability=reach_str,
    )
    buttons: ButtonRows = [
        [
            {"text": t("backup.status.btn.refresh", lang), "data": "bkp:status"},
            {"text": t("backup.schedule.btn.now", lang), "data": f"bkp:run:{tier}"},
        ],
        [
            {"text": t("panel.btn.backup", lang), "data": "bkp:sch:view"},
            {"text": t("backup.schedule.btn.list", lang), "data": "bkp:list:0"},
        ],
    ]
    return body, buttons


class BackupCommands:
    """Handles `/backup`, NL schedule confirmation, custom hours input, and `bkp:` callbacks."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    @property
    def service(self) -> BackupService:
        assert self.ctx.backup is not None
        return self.ctx.backup

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/backup",), group="files_history", handler=self._cmd_backup)

    def _edit_or_send(
        self,
        chat_id: int | str,
        msg_id: Any,
        text: str,
        buttons: ButtonRows | None = None,
    ) -> None:
        if isinstance(msg_id, int) and not isinstance(msg_id, bool):
            markup = build_keyboard(
                buttons if buttons is not None else [], limits=self.ctx.config.limits
            )
            res = self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
                no_log=True,
            )
            if (
                res.get("ok")
                or "message is not modified" in str(res.get("description") or "").lower()
            ):
                return
        self.ctx.send_local(chat_id, text, buttons=buttons)

    def _apply_schedule_patch(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        eff = dict(patch)
        now_ts = float(self.service._clock())
        if "schedule_mode" in eff:
            eff["schedule_armed_ts"] = now_ts
            eff["last_abort_ts"] = 0.0
            eff["last_abort_due_ts"] = 0.0
        updated = self.ctx.store.update_backup_settings(eff)
        log_event(
            _LOGGER,
            logging.INFO,
            "backup_schedule_updated",
            mode=str(updated.get("schedule_mode")),
            keep_n=int(updated.get("keep_n") or 0),
        )
        return updated

    def _launch_manual_backup(
        self,
        chat_id: int | str,
        tier: str,
        lang: str,
        *,
        reply_to: int | str | None = None,
    ) -> None:
        svc = self.service
        if self.ctx.config.sync_bg:
            svc.run_backup(chat_id, tier=tier, scheduled=False, lang=lang, reply_to=reply_to)
            return

        def _worker() -> None:
            try:
                svc.run_backup(chat_id, tier=tier, scheduled=False, lang=lang, reply_to=reply_to)
            except Exception as exc:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "backup_failed",
                    scheduled=False,
                    error=str(exc)[:160],
                )

        threading.Thread(target=_worker, name="tg-backup-manual", daemon=True).start()

    def _cmd_backup(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        svc = self.service
        reply_to = msg.get("message_id")
        stripped = args.strip()
        if not stripped or stripped.lower() == "vital":
            self._launch_manual_backup(chat_id, "vital", lang, reply_to=reply_to)
            return []
        parts = stripped.split()
        sub = parts[0].lower()
        if sub == "full" and len(parts) == 1:
            self._launch_manual_backup(chat_id, "full", lang, reply_to=reply_to)
            return []
        if sub == "status" and len(parts) == 1:
            body, buttons = render_backup_status(
                svc,
                self.ctx.store,
                self.ctx.config,
                lang,
                get_last_error=self.ctx.get_last_error,
            )
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "list":
            page_idx = 0
            if len(parts) == 2:
                raw_page = parts[1].translate(_DIGIT_TRANS)
                if not raw_page.isdigit() or int(raw_page) < 1:
                    self.ctx.send_local(chat_id, t("backup.usage", lang))
                    return []
                page_idx = int(raw_page) - 1
            elif len(parts) > 2:
                self.ctx.send_local(chat_id, t("backup.usage", lang))
                return []
            body, buttons = render_backup_list(svc, lang, page=page_idx)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "schedule":
            if len(parts) > 1 and not self._apply_schedule_cli_args(parts[1:]):
                self.ctx.send_local(chat_id, t("backup.usage", lang))
                return []
            body, buttons = render_schedule_panel(svc, lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        self.ctx.send_local(chat_id, t("backup.usage", lang))
        return []

    def _apply_schedule_cli_args(self, tokens: list[str]) -> bool:
        action = tokens[0].lower()
        if action == "off" and len(tokens) == 1:
            self._apply_schedule_patch({"schedule_mode": "off"})
            return True
        if action == "every" and len(tokens) == 2:
            raw_h = tokens[1].translate(_DIGIT_TRANS).rstrip("hH")
            if raw_h.isdigit():
                hrs = int(raw_h)
                if MIN_BACKUP_INTERVAL_HOURS <= hrs <= MAX_BACKUP_INTERVAL_HOURS:
                    self._apply_schedule_patch({"schedule_mode": "interval", "interval_hours": hrs})
                    return True
            return False
        if action == "daily" and len(tokens) == 2:
            norm = tokens[1].translate(_DIGIT_TRANS)
            segs = norm.split(":", 1)
            clock = _valid_clock(segs[0], segs[1] if len(segs) == 2 else "00")
            if clock is not None:
                self._apply_schedule_patch({"schedule_mode": "daily", "daily_time": clock})
                return True
            return False
        if action == "weekly" and len(tokens) == 3:
            wd = _match_weekday(tokens[1])
            norm = tokens[2].translate(_DIGIT_TRANS)
            segs = norm.split(":", 1)
            clock = _valid_clock(segs[0], segs[1] if len(segs) == 2 else "00")
            if wd is not None and clock is not None:
                self._apply_schedule_patch(
                    {"schedule_mode": "weekly", "weekly_day": wd, "weekly_time": clock}
                )
                return True
            return False
        if action == "keep" and len(tokens) == 2:
            raw_n = tokens[1].translate(_DIGIT_TRANS)
            if raw_n.isdigit():
                kn = int(raw_n)
                if MIN_BACKUP_KEEP_N <= kn <= MAX_BACKUP_KEEP_N:
                    self._apply_schedule_patch({"keep_n": kn})
                    return True
            return False
        if action == "send" and len(tokens) == 2 and tokens[1].lower() in ("on", "off"):
            self._apply_schedule_patch({"send_zip": tokens[1].lower() == "on"})
            return True
        if action == "tier" and len(tokens) == 2 and tokens[1].lower() in ("vital", "full"):
            self._apply_schedule_patch({"tier": tokens[1].lower()})
            return True
        return False

    def propose_nl_schedule(
        self,
        chat_id: int | str,
        parsed: ParsedBackupSchedule,
        lang: str,
        *,
        reply_to: int | str | None = None,
    ) -> None:
        """Ask explicit inline confirmation before applying a natural-language schedule request."""
        merged = {**self.service.get_config(), **parsed.patch}
        summary = format_schedule_summary(merged, lang)
        tok = self.service.stage_pending_schedule(chat_id, parsed.patch, summary)
        btns: ButtonRows = [
            [
                {"text": t("backup.schedule.nl_btn.confirm", lang), "data": f"bkp:nl_ok:{tok}"},
                {"text": t("backup.schedule.nl_btn.cancel", lang), "data": f"bkp:nl_no:{tok}"},
            ]
        ]
        self.ctx.send_local(
            chat_id,
            t("backup.schedule.nl_confirm", lang, summary=summary),
            buttons=btns,
            reply_to=reply_to,
        )

    def apply_custom_hours_input(self, chat_id: int | str, raw_text: str, lang: str) -> None:
        """Parse custom N-hour interval typed by the owner after tapping Custom Hours."""
        cleaned = raw_text.strip().translate(_DIGIT_TRANS)
        match = re.match(r"^(\d{1,3})\s*(?:h|hr|hrs|hour|hours|ساعت)?$", cleaned, re.I)
        if not match:
            self.ctx.send_local(
                chat_id,
                t(
                    "backup.schedule.custom_invalid",
                    lang,
                    min_h=format_digits(MIN_BACKUP_INTERVAL_HOURS, lang),
                    max_h=format_digits(MAX_BACKUP_INTERVAL_HOURS, lang),
                ),
            )
            return
        hrs = int(match.group(1))
        if not (MIN_BACKUP_INTERVAL_HOURS <= hrs <= MAX_BACKUP_INTERVAL_HOURS):
            self.ctx.send_local(
                chat_id,
                t(
                    "backup.schedule.custom_invalid",
                    lang,
                    min_h=format_digits(MIN_BACKUP_INTERVAL_HOURS, lang),
                    max_h=format_digits(MAX_BACKUP_INTERVAL_HOURS, lang),
                ),
            )
            return
        updated = self._apply_schedule_patch({"schedule_mode": "interval", "interval_hours": hrs})
        self.ctx.send_local(
            chat_id,
            t("backup.schedule.updated", lang, summary=format_schedule_summary(updated, lang)),
        )
        body, buttons = render_schedule_panel(self.service, lang)
        self.ctx.send_local(chat_id, body, buttons=buttons)

    def _render_restore_outcome(
        self, chat_id: int | str, msg_id: Any, res: ImportResult, lang: str
    ) -> None:
        if res.ok:
            skipped_note = (
                t(
                    "backup.restore.skipped_code_note",
                    lang,
                    count=format_digits(len(res.skipped_code_files), lang),
                )
                if res.skipped_code_files
                else ""
            )
            bdir = bidi_ltr(html.escape(str(res.pre_import_dir or "—")))
            self._edit_or_send(
                chat_id,
                msg_id,
                t(
                    "backup.restore.done",
                    lang,
                    written=format_digits(len(res.written_files), lang),
                    skipped_note=skipped_note,
                    backup_dir=bdir,
                ),
                [],
            )
            return
        if res.rolled_back:
            raw_err = res.error or "error"
            self._edit_or_send(
                chat_id,
                msg_id,
                t(
                    "backup.restore.rolled_back",
                    lang,
                    explanation=explain_error(raw_err, lang),
                    reason=bidi_ltr(html.escape((clean_error_detail(raw_err) or "error")[:120])),
                    backup_dir=bidi_ltr(html.escape(str(res.pre_import_dir or "—"))),
                ),
                [],
            )
            return
        details = "\n".join(
            f"• <code>{bidi_ltr(html.escape(p[:100]))}</code>" for p in res.problems[:8]
        )
        raw_err = res.error or "error"
        self._edit_or_send(
            chat_id,
            msg_id,
            t(
                "backup.restore.failed",
                lang,
                explanation=explain_error(raw_err, lang),
                reason=bidi_ltr(html.escape((clean_error_detail(raw_err) or "error")[:120])),
                details=details,
            ),
            [],
        )

    def handle_callback(
        self, chat_id: int | str, msg_id: Any, data: str, lang: str
    ) -> list[InboxItem]:
        """Handle all `bkp:` inline button callbacks safely (never raises)."""
        svc = self.service
        tail = data[4:] if data.startswith("bkp:") else ""
        if not tail:
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []

        if tail == "run:vital":
            self._launch_manual_backup(chat_id, "vital", lang, reply_to=None)
            return []
        if tail == "run:full":
            self._launch_manual_backup(chat_id, "full", lang, reply_to=None)
            return []
        if tail == "status":
            body, buttons = render_backup_status(
                svc,
                self.ctx.store,
                self.ctx.config,
                lang,
                get_last_error=self.ctx.get_last_error,
            )
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail.startswith("split:"):
            tok = tail[6:]
            if not tok:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            status_mid = (
                msg_id if isinstance(msg_id, int) and not isinstance(msg_id, bool) else None
            )
            svc.send_split_backup(chat_id, tok, lang, status_msg_id=status_mid)
            return []

        if tail == "sch:view":
            body, buttons = render_schedule_panel(svc, lang)
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail == "sch:off":
            self._apply_schedule_patch({"schedule_mode": "off"})
            body, buttons = render_schedule_panel(svc, lang)
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail == "sch:send":
            cur = svc.get_config()
            self._apply_schedule_patch({"send_zip": not bool(cur["send_zip"])})
            body, buttons = render_schedule_panel(svc, lang)
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail == "sch:tier":
            cur = svc.get_config()
            nxt = "full" if str(cur["tier"]) == "vital" else "vital"
            self._apply_schedule_patch({"tier": nxt})
            body, buttons = render_schedule_panel(svc, lang)
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail.startswith("sch:int:"):
            raw_h = tail[8:]
            if raw_h.isdigit() and int(raw_h) in BACKUP_INTERVAL_CHOICES:
                self._apply_schedule_patch(
                    {"schedule_mode": "interval", "interval_hours": int(raw_h)}
                )
                body, buttons = render_schedule_panel(svc, lang)
                self._edit_or_send(chat_id, msg_id, body, buttons)
                return []
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []
        if tail == "sch:custom":
            prev_modes = self.ctx.store.read_dict(self.ctx.store.paths.modes)
            prev_rec = prev_modes.get(str(chat_id))
            prev_pid = prev_rec.get("prompt_id") if isinstance(prev_rec, Mapping) else None
            if isinstance(prev_pid, int) and not isinstance(prev_pid, bool):
                self.ctx.transport.call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": chat_id,
                        "message_id": prev_pid,
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
            res = self.ctx.send_local(
                chat_id,
                t(
                    "backup.schedule.custom_prompt",
                    lang,
                    min_h=format_digits(MIN_BACKUP_INTERVAL_HOURS, lang),
                    max_h=format_digits(MAX_BACKUP_INTERVAL_HOURS, lang),
                ),
                buttons=[[{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}]],
            )
            result = res.get("result")
            prompt_id = result.get("message_id") if isinstance(result, Mapping) else None
            now_ts = float(svc._clock())
            self.ctx.store.update_dict(
                self.ctx.store.paths.modes,
                lambda cur: {
                    **cur,
                    str(chat_id): {
                        "mode": "backup_custom_hours",
                        "prompt_id": prompt_id,
                        "lang": lang,
                        "ts": now_ts,
                    },
                },
            )
            return []
        if tail == "sch:daily_pick":
            bcfg = svc.get_config()
            tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
            tz_label = format_backup_timestamps(float(svc._clock()), tz_name).tz_label
            active_daily = str(bcfg["daily_time"]) if bcfg["schedule_mode"] == "daily" else ""
            rows: ButtonRows = []
            pair: list[dict[str, str]] = []
            for hhmm in BACKUP_DAILY_TIME_CHOICES:
                mark = "✓ " if hhmm == active_daily else ""
                disp = bidi_ltr(format_digits(hhmm, lang)) if lang == "fa" else hhmm
                pair.append(
                    {"text": f"{mark}{disp}", "data": f"bkp:sch:daily:{hhmm.replace(':', '')}"}
                )
                if len(pair) == 2:
                    rows.append(pair)  # type: ignore[arg-type]
                    pair = []
            if pair:
                rows.append(pair)  # type: ignore[arg-type]
            rows.append([{"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:view"}])
            self._edit_or_send(
                chat_id,
                msg_id,
                t("backup.schedule.pick_daily", lang, tz=bidi_ltr(html.escape(tz_label))),
                rows,
            )
            return []
        if tail.startswith("sch:daily:"):
            digits = tail[10:]
            if len(digits) == 4 and digits.isdigit():
                clock = _valid_clock(digits[:2], digits[2:])
                if clock is not None:
                    self._apply_schedule_patch({"schedule_mode": "daily", "daily_time": clock})
                    body, buttons = render_schedule_panel(svc, lang)
                    self._edit_or_send(chat_id, msg_id, body, buttons)
                    return []
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []
        if tail == "sch:wk_day":
            bcfg = svc.get_config()
            active_wd = int(bcfg["weekly_day"]) if bcfg["schedule_mode"] == "weekly" else -1
            # Persian week order: Sat(5), Sun(6), Mon(0), Tue(1), Wed(2), Thu(3), Fri(4)
            order = (5, 6, 0, 1, 2, 3, 4)
            rows = []
            pair = []
            for wd in order:
                mark = "✓ " if wd == active_wd else ""
                pair.append(
                    {
                        "text": f"{mark}{t(f'backup.weekday.{wd}', lang)}",
                        "data": f"bkp:sch:wk_d:{wd}",
                    }
                )
                if len(pair) == 2:
                    rows.append(pair)  # type: ignore[arg-type]
                    pair = []
            if pair:
                rows.append(pair)  # type: ignore[arg-type]
            rows.append([{"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:view"}])
            self._edit_or_send(chat_id, msg_id, t("backup.schedule.pick_weekly_day", lang), rows)
            return []
        if tail.startswith("sch:wk_d:"):
            raw_d = tail[9:]
            if raw_d.isdigit() and 0 <= int(raw_d) <= 6:
                wd = int(raw_d)
                bcfg = svc.get_config()
                tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
                tz_label = format_backup_timestamps(float(svc._clock()), tz_name).tz_label
                active_wt = (
                    str(bcfg["weekly_time"])
                    if bcfg["schedule_mode"] == "weekly" and int(bcfg["weekly_day"]) == wd
                    else ""
                )
                rows = []
                pair = []
                for hhmm in BACKUP_DAILY_TIME_CHOICES:
                    mark = "✓ " if hhmm == active_wt else ""
                    disp = bidi_ltr(format_digits(hhmm, lang)) if lang == "fa" else hhmm
                    pair.append(
                        {
                            "text": f"{mark}{disp}",
                            "data": f"bkp:sch:wk_t:{wd}:{hhmm.replace(':', '')}",
                        }
                    )
                    if len(pair) == 2:
                        rows.append(pair)  # type: ignore[arg-type]
                        pair = []
                if pair:
                    rows.append(pair)  # type: ignore[arg-type]
                rows.append(
                    [{"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:wk_day"}]
                )
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t(
                        "backup.schedule.pick_weekly_time",
                        lang,
                        day=t(f"backup.weekday.{wd}", lang),
                        tz=bidi_ltr(html.escape(tz_label)),
                    ),
                    rows,
                )
                return []
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []
        if tail.startswith("sch:wk_t:"):
            segs = tail[9:].split(":", 1)
            if (
                len(segs) == 2
                and segs[0].isdigit()
                and 0 <= int(segs[0]) <= 6
                and len(segs[1]) == 4
                and segs[1].isdigit()
            ):
                clock = _valid_clock(segs[1][:2], segs[1][2:])
                if clock is not None:
                    self._apply_schedule_patch(
                        {
                            "schedule_mode": "weekly",
                            "weekly_day": int(segs[0]),
                            "weekly_time": clock,
                        }
                    )
                    body, buttons = render_schedule_panel(svc, lang)
                    self._edit_or_send(chat_id, msg_id, body, buttons)
                    return []
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []
        if tail == "sch:keep_pick":
            active_keep = int(svc.get_config()["keep_n"])
            rows = []
            pair = []
            for kn in BACKUP_KEEP_N_CHOICES:
                mark = "✓ " if kn == active_keep else ""
                keep_txt = t("backup.schedule.keep_opt", lang, n=format_digits(kn, lang))
                pair.append(
                    {
                        "text": f"{mark}{keep_txt}",
                        "data": f"bkp:sch:keep:{kn}",
                    }
                )
                if len(pair) == 2:
                    rows.append(pair)  # type: ignore[arg-type]
                    pair = []
            if pair:
                rows.append(pair)  # type: ignore[arg-type]
            rows.append([{"text": t("backup.schedule.btn.back", lang), "data": "bkp:sch:view"}])
            self._edit_or_send(chat_id, msg_id, t("backup.schedule.pick_keep", lang), rows)
            return []
        if tail.startswith("sch:keep:"):
            raw_k = tail[9:]
            if raw_k.isdigit() and int(raw_k) in BACKUP_KEEP_N_CHOICES:
                self._apply_schedule_patch({"keep_n": int(raw_k)})
                body, buttons = render_schedule_panel(svc, lang)
                self._edit_or_send(chat_id, msg_id, body, buttons)
                return []
            self.ctx.send_local(chat_id, t("callback.stale", lang))
            return []

        if tail.startswith("nl_ok:"):
            tok = tail[6:]
            if not tok:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            rec = svc.pop_pending_schedule(tok, chat_id)
            if rec is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            patch = rec.get("patch")
            if isinstance(patch, Mapping) and patch:
                updated = self._apply_schedule_patch(patch)
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t(
                        "backup.schedule.updated",
                        lang,
                        summary=format_schedule_summary(updated, lang),
                    ),
                    [[{"text": t("panel.btn.backup", lang), "data": "bkp:sch:view"}]],
                )
                return []
            self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
            return []
        if tail.startswith("nl_no:"):
            tok = tail[6:]
            popped = svc.pop_pending_schedule(tok, chat_id) if tok else None
            if popped is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            self._edit_or_send(chat_id, msg_id, t("backup.schedule.nl_cancelled", lang), [])
            return []

        if tail.startswith("list:"):
            raw_p = tail[5:]
            if not raw_p.isdigit():
                self.ctx.send_local(chat_id, t("callback.stale", lang))
                return []
            body, buttons = render_backup_list(svc, lang, page=int(raw_p))
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []
        if tail.startswith("send:"):
            bid = tail[5:]
            if not bid:
                self.ctx.send_local(chat_id, t("callback.stale", lang))
                return []
            svc.send_stored_backup(chat_id, bid, lang)
            return []
        if tail.startswith("del_ask:"):
            parts = tail[8:].split(":", 1)
            bid = parts[0]
            page = int(parts[1]) if (len(parts) == 2 and parts[1].isdigit()) else 0
            if not bid:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            info = next((b for b in list_stored_backups(svc.muse_home) if b.id == bid), None)
            if info is None:
                self._edit_or_send(chat_id, msg_id, t("backup.list.missing", lang), [])
                return []
            self._edit_or_send(
                chat_id,
                msg_id,
                t("backup.list.del_confirm", lang, name=bidi_ltr(html.escape(info.name))),
                [
                    [
                        {
                            "text": t("backup.list.del_yes", lang),
                            "data": f"bkp:del_ok:{bid}:{page}",
                        },
                        {"text": t("backup.list.del_no", lang), "data": f"bkp:list:{page}"},
                    ]
                ],
            )
            return []
        if tail.startswith("del_ok:"):
            parts = tail[7:].split(":", 1)
            bid = parts[0]
            page = int(parts[1]) if (len(parts) == 2 and parts[1].isdigit()) else 0
            if not bid:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            deleted = svc.delete_stored_backup(bid)
            if deleted is None:
                self._edit_or_send(chat_id, msg_id, t("backup.list.missing", lang), [])
                return []
            self.ctx.send_local(
                chat_id,
                t("backup.list.deleted", lang, name=bidi_ltr(html.escape(deleted.name))),
            )
            body, buttons = render_backup_list(svc, lang, page=page)
            self._edit_or_send(chat_id, msg_id, body, buttons)
            return []

        # Restore two-step confirmation callbacks.
        if tail.startswith("rst_no:"):
            tok = tail[7:]
            popped = svc.pop_pending_restore(tok, chat_id) if tok else None
            if popped is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            zp = popped.get("zip_path")
            if zp:
                from pathlib import Path

                p = Path(str(zp))
                if p.exists() and not p.is_symlink():
                    p.unlink(missing_ok=True)
            self._edit_or_send(chat_id, msg_id, t("backup.restore.cancelled", lang), [])
            return []
        if tail.startswith("rst_ok:"):
            tok = tail[7:]
            pending = svc.get_pending_restore(tok, chat_id) if tok else None
            if pending is None or pending.get("step") != "confirm_initial":
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            code_files = [str(f) for f in (pending.get("code_files") or []) if f]
            if code_files:
                advanced = svc.advance_restore_to_code_confirm(tok, chat_id)
                if advanced is None:
                    self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                    return []
                file_lines = "\n".join(
                    f"• <code>{bidi_ltr(html.escape(cf))}</code>" for cf in code_files[:20]
                )
                if len(code_files) > 20:
                    file_lines += f"\n• +{len(code_files) - 20}"
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("backup.restore.code_prompt", lang, files=file_lines),
                    [
                        [
                            {
                                "text": t("backup.restore.btn.include_code", lang),
                                "data": f"bkp:rst_code_yes:{tok}",
                            },
                            {
                                "text": t("backup.restore.btn.skip_code", lang),
                                "data": f"bkp:rst_code_no:{tok}",
                            },
                        ],
                        [
                            {
                                "text": t("backup.restore.btn.cancel", lang),
                                "data": f"bkp:rst_no:{tok}",
                            }
                        ],
                    ],
                )
                return []
            popped = svc.pop_pending_restore(tok, chat_id, expected_step="confirm_initial")
            if popped is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            imp_res = svc.run_staged_import(popped, include_code=False)
            self._render_restore_outcome(chat_id, msg_id, imp_res, lang)
            return []
        if tail.startswith("rst_code_yes:"):
            tok = tail[13:]
            popped = (
                svc.pop_pending_restore(tok, chat_id, expected_step="confirm_code") if tok else None
            )
            if popped is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            imp_res = svc.run_staged_import(popped, include_code=True)
            self._render_restore_outcome(chat_id, msg_id, imp_res, lang)
            return []
        if tail.startswith("rst_code_no:"):
            tok = tail[12:]
            popped = (
                svc.pop_pending_restore(tok, chat_id, expected_step="confirm_code") if tok else None
            )
            if popped is None:
                self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
                return []
            imp_res = svc.run_staged_import(popped, include_code=False)
            self._render_restore_outcome(chat_id, msg_id, imp_res, lang)
            return []

        self.ctx.send_local(chat_id, t("callback.stale", lang))
        return []
