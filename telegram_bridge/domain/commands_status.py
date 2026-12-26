"""Unified /panel hub, plain-language status/diagnostics, /doctor, and /test handlers."""

from __future__ import annotations

import hashlib
import html
import os
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from telegram_bridge.config import normalize_status_verbosity
from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.domain.diag_bundle import export_redacted_diag_bundle
from telegram_bridge.domain.heartbeat import (
    HeartbeatService,
    _format_duration_short,
    parse_awake_duration,
)
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.errors import ErrorClass, ValidationError
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.models import ButtonRows, InboxItem, InlineButton
from telegram_bridge.presentation.html_render import html_split, visible_len
from telegram_bridge.presentation.i18n import (
    COMMANDS_BY_LOCALE,
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    bidi_ltr,
    format_digits,
    render_help,
    t,
)
from telegram_bridge.presentation.keyboards import (
    build_heartbeat_buttons,
    build_keyboard,
    build_menu_buttons,
    build_onboarding_buttons,
    build_panel_buttons,
)
from telegram_bridge.tz import (
    format_local_time,
    is_in_clock_window,
    parse_hhmm,
    resolve_owner_timezone,
)


class StatusCommands:
    """Handles `/start`, `/menu`, `/help`, `/panel`, `/status`, `/queue`, `/dashboard`, `/diag`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/start",), group="status", handler=self._cmd_start)
        registry.register(("/menu",), group="status", handler=self._cmd_menu)
        registry.register(("/help",), group="status", handler=self._cmd_help)
        registry.register(("/panel",), group="status", handler=self._cmd_panel)
        registry.register(("/status",), group="status", handler=self._cmd_status)
        registry.register(("/queue",), group="status", handler=self._cmd_queue)
        registry.register(("/dashboard",), group="status", handler=self._cmd_dashboard)
        registry.register(("/diag",), group="status", handler=self._cmd_diag)
        registry.register(("/doctor",), group="status", handler=self._cmd_doctor)
        registry.register(("/heartbeat",), group="status", handler=self._cmd_heartbeat)
        registry.register(("/awake",), group="status", handler=self._cmd_awake)
        registry.register(("/test",), group="status", handler=self._cmd_test)

    def _cmd_start(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        chat = msg.get("chat")
        chat_type = chat.get("type") if isinstance(chat, Mapping) else None
        is_private_owner = chat_type == "private" and str(chat_id) == str(self.ctx.config.owner_id)
        if is_private_owner and not self.ctx.store.is_onboarding_shown():
            self.ctx.store.mark_onboarding_shown()
            self.ctx.send_local(
                chat_id,
                t("onboarding.welcome", lang),
                buttons=build_onboarding_buttons(lang),
            )
            return []
        return self._cmd_menu(msg, chat_id, args, lang)

    def _cmd_menu(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        reply_to = msg.get("message_id") if str(chat_id) != str(self.ctx.config.owner_id) else None
        self.ctx.send_local(
            chat_id,
            t("menu.greeting", lang),
            buttons=build_menu_buttons(lang),
            reply_to=reply_to,
        )
        return []

    def about_text(self, lang: str | None = None) -> str:
        """Render the honest About & limits card."""
        return t("about.body", lang or self.ctx.language.resolve())

    def _cmd_help(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        reply_to = msg.get("message_id") if str(chat_id) != str(self.ctx.config.owner_id) else None
        self.ctx.send_local(chat_id, render_help(lang), reply_to=reply_to)
        return []

    def _cmd_panel(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        self.ctx.send_local(
            chat_id,
            self.panel_text(),
            buttons=build_panel_buttons(lang),
        )
        return []

    def _cmd_status(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        rows: ButtonRows = [
            [
                {"text": t("status.btn.refresh", lang), "data": "cmd:status"},
                {"text": t("status.btn.panel", lang), "data": "panel:main"},
            ],
            [{"text": t("status.btn.tech", lang), "data": "panel:diag"}],
        ]
        self.ctx.send_local(chat_id, self.status_text(), buttons=rows)
        return []

    def _cmd_queue(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        body, rows = self.render_queue_view(lang)
        self.ctx.send_local(chat_id, body, buttons=rows)
        return []

    def render_queue_view(self, lang: str, *, now: float | None = None) -> tuple[str, ButtonRows]:
        """Render the localized `/queue` status view with per-item cancel buttons."""
        current_ts = now if now is not None else time.time()
        items, overflow_n = self.ctx.store.list_queued_items()
        pending = self.ctx.store.read_pending()
        active_n = sum(
            1
            for start_ts in pending.values()
            if (current_ts - start_ts) < self.ctx.config.timing.pending_fresh_s
        )
        pres = self._presence_svc().snapshot(current_ts)

        lines: list[str] = []
        rows: ButtonRows = []
        if not items:
            lines.append(t("queue.empty", lang))
            if active_n > 0:
                lines.append(t("queue.active_note", lang, count=format_digits(active_n, lang)))
            if not pres.muse_verified_online:
                lines.append(t("queue.asleep_hint", lang))
            rows.append([{"text": t("queue.btn.refresh", lang), "data": "q:refresh"}])
            return "\n".join(lines), rows

        lines.append(t("queue.title", lang, count=format_digits(len(items), lang)))
        if overflow_n > 0:
            lines.append(t("queue.overflow_note", lang, count=format_digits(overflow_n, lang)))
        if active_n > 0:
            lines.append(t("queue.active_note", lang, count=format_digits(active_n, lang)))
        if not pres.muse_verified_online:
            lines.append(t("queue.asleep_hint", lang))

        max_shown = 8
        cancel_btns: list[InlineButton] = []
        for idx, item in enumerate(items[:max_shown], start=1):
            raw_preview = str(
                item.get("text") or item.get("attached_forward_text") or item.get("title") or ""
            ).strip()
            preview = " ".join(raw_preview.split())
            if not preview:
                preview = t("queue.item_no_text", lang)
            elif len(preview) > 56:
                preview = preview[:55].rstrip() + "…"
            idx_str = format_digits(idx, lang)
            lines.append(f"{idx_str}. {html.escape(preview)}")
            tok = self.ctx.store.queued_item_token(item)
            cb_data = f"q:c:{tok}"
            if len(cb_data.encode("utf-8")) <= self.ctx.config.limits.callback_data_limit:
                cancel_btns.append(
                    {"text": t("queue.btn.cancel_item", lang, idx=idx_str), "data": cb_data}
                )

        if len(items) > max_shown:
            extra = len(items) - max_shown
            lines.append(t("queue.more_note", lang, count=format_digits(extra, lang)))

        for i in range(0, len(cancel_btns), 2):
            rows.append(cancel_btns[i : i + 2])
        rows.append(
            [
                {"text": t("queue.btn.refresh", lang), "data": "q:refresh"},
                {"text": t("queue.btn.clear_all", lang), "data": "q:clear_ask"},
            ]
        )
        return "\n".join(lines), rows

    def _cmd_dashboard(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        if args.strip().lower() in ("off", "unpin"):
            self.unpin_dashboard(chat_id, lang)
            return []
        self.pin_or_update_dashboard(chat_id, lang)
        return []

    def render_dashboard(
        self, lang: str, *, now: float | None = None
    ) -> tuple[str, ButtonRows, str]:
        """Render pinned dashboard returning `(html_body, buttons, semantic_hash)`."""
        current_ts = now if now is not None else time.time()
        settings = self.ctx.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)

        pres = self._presence_svc().snapshot(current_ts)
        listener_lbl = t(
            "status.listener_ok" if pres.listener_alive else "status.listener_stale", lang
        )
        if pres.muse_verified_online:
            muse_ago = _format_duration_short(pres.muse_age_s or 0.0, lang)
            muse_lbl = t(
                "status.muse_verified",
                lang,
                ago=muse_ago,
                source=bidi_ltr(html.escape(pres.last_verified_source)),
            )
            muse_bucket = "online"
        elif pres.last_verified_muse_ts is not None:
            muse_ago = _format_duration_short(pres.muse_age_s or 0.0, lang)
            muse_lbl = t(
                "status.muse_stale",
                lang,
                ago=muse_ago,
                source=bidi_ltr(html.escape(pres.last_verified_source)),
            )
            muse_bucket = "stale"
        else:
            muse_lbl = t("status.muse_unverified", lang)
            muse_bucket = "unverified"

        items, overflow_n = self.ctx.store.list_queued_items()
        pending = self.ctx.store.read_pending()
        active_n = sum(
            1
            for start_ts in pending.values()
            if (current_ts - start_ts) < self.ctx.config.timing.pending_fresh_s
        )
        if overflow_n > 0:
            q_line = t(
                "dash.line.queue_ovf",
                lang,
                queued=format_digits(len(items), lang),
                overflow=format_digits(overflow_n, lang),
                active=format_digits(active_n, lang),
            )
        else:
            q_line = t(
                "dash.line.queue",
                lang,
                queued=format_digits(len(items), lang),
                active=format_digits(active_n, lang),
            )

        next_rem = self.ctx.reminders.next_pending(now=current_ts)
        if next_rem is not None:
            rem_clock = bidi_ltr(format_local_time(float(next_rem["ts"]), zone, "%m/%d %H:%M"))
            rem_txt = html.escape(str(next_rem.get("text") or "")[:40])
            rem_summary = f"{rem_clock} — {rem_txt}"
            rem_basis = f"{next_rem.get('id')}:{next_rem.get('ts')}:{next_rem.get('text')}"
        else:
            rem_summary = t("dash.line.reminder_none", lang)
            rem_basis = "none"

        hb = self._heartbeat_svc()
        snap = hb.status_snapshot(current_ts)
        hb_enabled = bool(snap.get("enabled"))
        hb_state = str(snap.get("state") or "") if hb_enabled else t("dash.hb.off", lang)
        hb_display = bidi_ltr(html.escape(hb_state)) if hb_enabled else hb_state

        core_lines = [
            t("dash.title", lang),
            t("dash.line.presence", lang, listener=listener_lbl, muse=muse_lbl),
            q_line,
            t("dash.line.reminder", lang, summary=rem_summary),
            t("dash.line.heartbeat", lang, state=hb_display),
        ]
        # Hash discrete state only (exclude ticking muse_age_s and HH:MM clock).
        semantic_basis = "|".join(
            [
                lang,
                str(bool(pres.listener_alive)),
                muse_bucket,
                pres.last_verified_source,
                str(len(items)),
                str(overflow_n),
                str(active_n),
                rem_basis,
                str(hb_enabled),
                hb_state,
            ]
        )
        sem_hash = hashlib.sha256(semantic_basis.encode("utf-8")).hexdigest()[:16]

        clock = bidi_ltr(format_local_time(current_ts, zone, "%H:%M"))
        body = "\n".join([*core_lines, t("dash.updated", lang, clock=clock)])
        buttons: ButtonRows = [
            [
                {"text": t("dash.btn.refresh", lang), "data": "dash:refresh"},
                {"text": t("dash.btn.queue", lang), "data": "cmd:queue"},
            ],
            [
                {"text": t("dash.btn.reminders", lang), "data": "rem:list"},
                {"text": t("dash.btn.unpin", lang), "data": "dash:unpin"},
            ],
        ]
        return body, buttons, sem_hash

    def pin_or_update_dashboard(
        self, chat_id: int | str, lang: str, *, now: float | None = None
    ) -> dict[str, Any]:
        """Send (and pin) or edit the live dashboard message in place."""
        current_ts = now if now is not None else time.time()
        body, buttons, sem_hash = self.render_dashboard(lang, now=current_ts)
        state = self.ctx.store.read_dict(self.ctx.store.paths.dashboard)
        existing_mid = state.get("message_id")
        if (
            state.get("pinned")
            and str(state.get("chat_id")) == str(chat_id)
            and isinstance(existing_mid, int)
        ):
            edit_body = (
                body if state.get("pin_ok", True) else f"{body}\n{t('dash.pin_failed', lang)}"
            )
            edit_res = self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": existing_mid,
                    "text": edit_body,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(buttons),
                },
                no_log=True,
            )
            edit_desc = str(edit_res.get("description") or "").lower()
            if edit_res.get("ok") or "not modified" in edit_desc:
                updated_state = {
                    **state,
                    "last_hash": sem_hash,
                    "last_edit_ts": current_ts,
                }
                self.ctx.store.update_dict(self.ctx.store.paths.dashboard, lambda _c: updated_state)
                return updated_state

        res = self.ctx.send_local(chat_id, body, buttons=buttons)
        result = res.get("result")
        mid = result.get("message_id") if isinstance(result, Mapping) else None
        if not isinstance(mid, int):
            return {}

        pin_res = self.ctx.transport.call(
            "pinChatMessage",
            {"chat_id": chat_id, "message_id": mid, "disable_notification": True},
            no_log=True,
        )
        if not pin_res.get("ok"):
            body_warn = f"{body}\n{t('dash.pin_failed', lang)}"
            self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": mid,
                    "text": body_warn,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(buttons),
                },
                no_log=True,
            )
        new_state: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": mid,
            "pinned": True,
            "last_hash": sem_hash,
            "last_edit_ts": current_ts,
            "pin_ok": bool(pin_res.get("ok")),
        }
        self.ctx.store.update_dict(self.ctx.store.paths.dashboard, lambda _c: new_state)
        return new_state

    def unpin_dashboard(self, chat_id: int | str, lang: str) -> bool:
        """Unpin the active live dashboard and disable automatic refreshes."""
        state = self.ctx.store.read_dict(self.ctx.store.paths.dashboard)
        mid = state.get("message_id")
        if not state.get("pinned") or not isinstance(mid, int):
            self.ctx.send_local(chat_id, t("dash.not_pinned", lang))
            return False
        target_chat = state.get("chat_id", chat_id)
        self.ctx.transport.call(
            "unpinChatMessage",
            {"chat_id": target_chat, "message_id": mid},
            no_log=True,
        )
        self.ctx.transport.call(
            "editMessageReplyMarkup",
            {
                "chat_id": target_chat,
                "message_id": mid,
                "reply_markup": build_keyboard([]),
            },
            no_log=True,
        )
        self.ctx.store.update_dict(
            self.ctx.store.paths.dashboard,
            lambda cur: {**cur, "pinned": False},
        )
        self.ctx.send_local(chat_id, t("dash.unpinned", lang))
        return True

    def refresh_pinned_dashboard(
        self, now: float | None = None, *, timeout: int | None = None
    ) -> bool:
        """Edit pinned dashboard in place only when pinned, unthrottled, and content changed."""
        state = self.ctx.store.read_dict(self.ctx.store.paths.dashboard)
        if not state.get("pinned"):
            return False
        mid = state.get("message_id")
        chat_id = state.get("chat_id")
        if not isinstance(mid, int) or chat_id is None:
            return False
        current_ts = now if now is not None else time.time()
        last_edit = float(state.get("last_edit_ts") or 0.0)
        min_interval = max(1.0, float(self.ctx.config.timing.dashboard_refresh_interval_s))
        if (current_ts - last_edit) < min_interval:
            return False
        lang = self.ctx.language.resolve()
        body, buttons, sem_hash = self.render_dashboard(lang, now=current_ts)
        if sem_hash == str(state.get("last_hash") or ""):
            return False
        if not state.get("pin_ok", True):
            body = f"{body}\n{t('dash.pin_failed', lang)}"
        res = self.ctx.transport.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": mid,
                "text": body,
                "parse_mode": "HTML",
                "reply_markup": build_keyboard(buttons),
            },
            timeout=timeout,
            no_log=True,
        )
        if res.get("ok"):
            self.ctx.store.update_dict(
                self.ctx.store.paths.dashboard,
                lambda cur: {**cur, "last_hash": sem_hash, "last_edit_ts": current_ts},
            )
            return True
        desc = str(res.get("description") or "").lower()
        if any(
            tok in desc
            for tok in (
                "message to edit not found",
                "message_id_invalid",
                "message can't be edited",
            )
        ):
            self.ctx.store.update_dict(
                self.ctx.store.paths.dashboard,
                lambda cur: {**cur, "pinned": False},
            )
        elif "not modified" in desc:
            self.ctx.store.update_dict(
                self.ctx.store.paths.dashboard,
                lambda cur: {**cur, "last_hash": sem_hash, "last_edit_ts": current_ts},
            )
        return False

    def _cmd_diag(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        self.ctx.send_local(
            chat_id,
            self.diag_text(),
            buttons=[
                [
                    {"text": t("diag.btn.refresh", lang), "data": "cmd:diag"},
                    {"text": t("diag.btn.bundle", lang), "data": "diag:bundle"},
                ],
                [{"text": t("panel.btn.back", lang), "data": "panel:main"}],
            ],
        )
        return []

    def _cmd_doctor(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        self.ctx.send_local(
            chat_id,
            self.doctor_text(),
            buttons=[[{"text": t("panel.btn.back", lang), "data": "panel:main"}]],
        )
        return []

    def _heartbeat_svc(self) -> HeartbeatService:
        if isinstance(self.ctx.heartbeat, HeartbeatService):
            return self.ctx.heartbeat
        svc = HeartbeatService(
            self.ctx.config,
            self.ctx.store,
            reminders=self.ctx.reminders,
            approvals=self.ctx.approvals,
            metrics=self.ctx.metrics,
        )
        self.ctx.heartbeat = svc
        return svc

    def _presence_svc(self) -> PresenceService:
        if isinstance(self.ctx.presence, PresenceService):
            return self.ctx.presence
        svc = PresenceService(self.ctx.config, self.ctx.store)
        self.ctx.presence = svc
        return svc

    def _cmd_heartbeat(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        hb = self._heartbeat_svc()
        arg = args.strip().lower()
        if arg == "off":
            hb.set_enabled(False)
            self.ctx.send_local(chat_id, t("hb.disabled", lang))
            return []
        if arg == "on":
            hb.set_enabled(True)
            self.ctx.send_local(chat_id, t("hb.enabled", lang))
            return []
        settings = self.ctx.store.get_settings()
        self.ctx.send_local(
            chat_id,
            hb.render_report(lang),
            buttons=build_heartbeat_buttons(
                bool(settings.get("heartbeat_enabled", False)),
                bool(settings.get("learned_routine_enabled", False)),
                lang,
            ),
        )
        return []

    def _cmd_awake(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        hb = self._heartbeat_svc()
        raw = args.strip()
        if raw.lower() == "off":
            hb.clear_awake_lease()
            self.ctx.send_local(chat_id, t("hb.awake.off", lang))
            return []
        settings = self.ctx.store.get_settings()
        if not settings.get("heartbeat_enabled", False):
            self.ctx.send_local(chat_id, t("hb.awake.disabled", lang))
            return []
        duration_s = parse_awake_duration(raw or "2h")
        if duration_s is None:
            self.ctx.send_local(chat_id, t("hb.awake.usage", lang))
            return []
        expiry, clamped = hb.set_awake_lease(duration_s)
        zone, tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        until_str = bidi_ltr(format_local_time(expiry, zone, "%H:%M"))
        tz_str = bidi_ltr(html.escape(tz_name))
        msg_key = "hb.awake.clamped" if clamped else "hb.awake.set"
        self.ctx.send_local(chat_id, t(msg_key, lang, until=until_str, tz=tz_str))
        return []

    def heartbeat_text(self) -> str:
        """Render the localized `/heartbeat` report."""
        return self._heartbeat_svc().render_report(self.ctx.language.resolve())

    def _cmd_test(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, _lang: str
    ) -> list[InboxItem]:
        if self.ctx.config.sync_bg:
            self.run_self_test(chat_id)
        else:
            threading.Thread(target=self.run_self_test, args=(chat_id,), daemon=True).start()
        return []

    def _verdict_and_fault(self, now: float) -> tuple[str, str]:
        """Return `(verdict_i18n_key, fault_i18n_key)` using heartbeat + local signals."""
        settings = self.ctx.store.get_settings()
        _, _tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        if tz_err is not None:
            return "verdict.tz_invalid", "diag.fault.listener_crash"

        last_err = self.ctx.get_last_error()
        hb_svc = self.ctx.heartbeat
        if hb_svc is not None:
            diag = hb_svc.classify_health_fault(now, last_error=last_err)
            if (
                diag.fault == "healthy"
                and not self._presence_svc().snapshot(now).muse_verified_online
            ):
                return "verdict.listener_only", "diag.fault.muse_unverified"
            return diag.verdict_key, diag.fault_key

        loop_age = self.ctx.store.file_age(self.ctx.store.paths.loop_heartbeat, now)
        low_err = last_err.lower()
        if "407" in low_err or ErrorClass.PROXY_AUTH.value in low_err:
            return "verdict.proxy_auth_error", "diag.fault.telegram_outage"
        if "401" in low_err or "unauthorized" in low_err:
            return "verdict.auth_error", "diag.fault.telegram_outage"
        if "409" in low_err or "conflict" in low_err:
            return "verdict.conflict", "diag.fault.telegram_outage"
        if "429" in low_err or ErrorClass.RATE_LIMIT.value in low_err:
            return "verdict.rate_limited", "diag.fault.telegram_outage"
        if loop_age is not None and loop_age > self.ctx.config.timing.wake_sleep_gap_s:
            return "verdict.waiting_wake", "diag.fault.vm_sleep"
        if loop_age is not None and loop_age > self.ctx.config.timing.loop_hb_stale_s:
            return "verdict.degraded", "diag.fault.listener_crash"
        if last_err:
            return "verdict.degraded", "diag.fault.listener_crash"
        if not self._presence_svc().snapshot(now).muse_verified_online:
            return "verdict.listener_only", "diag.fault.muse_unverified"
        return "verdict.normal", "diag.fault.healthy"

    def panel_text(self) -> str:
        """Render the unified `/panel` hub overview."""
        lang = self.ctx.language.resolve()
        now = time.time()
        settings = self.ctx.store.get_settings()
        zone, tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        verdict_key, _ = self._verdict_and_fault(now)
        pending = self.ctx.store.read_pending()
        grants = self.ctx.approvals.list_grants(now)
        verb = normalize_status_verbosity(settings.get("status_verbosity", "normal"))
        verb_label = t(f"settings.verbosity.{verb}", lang)
        bot_handle = bidi_ltr(f"@{html.escape(self.ctx.config.bot_username)}")
        return t(
            "panel.title",
            lang,
            verdict=t(verdict_key, lang),
            bot=bot_handle,
            tz=bidi_ltr(html.escape(tz_name)),
            local_time=bidi_ltr(format_local_time(now, zone, "%H:%M")),
            pending=len(pending),
            grants_n=len(grants),
            verbosity=html.escape(verb_label),
        )

    def _presence_fields(self, lang: str, now: float) -> dict[str, str]:
        """Collect honest plain-language presence fields shared by /status and /doctor."""
        pres = self._presence_svc().snapshot(now)
        hb_svc = self._heartbeat_svc()
        hb_snap = hb_svc.status_snapshot(now)
        listener_state = t(
            "status.listener_ok" if pres.listener_alive else "status.listener_stale", lang
        )
        if pres.loop_age_s is not None:
            listener_state += f" ({_format_duration_short(pres.loop_age_s, lang)})"

        if pres.muse_age_s is not None:
            muse_ago = _format_duration_short(pres.muse_age_s, lang)
            src = bidi_ltr(html.escape(pres.last_verified_source))
            if pres.muse_verified_online:
                muse_state = t("status.muse_verified", lang, ago=muse_ago, source=src)
            else:
                muse_state = t("status.muse_stale", lang, ago=muse_ago, source=src)
        else:
            muse_state = t("status.muse_unverified", lang)

        hb_enabled = bool(hb_snap["enabled"])
        probe_raw = str(hb_snap.get("probe_schedule_state") or "inactive")
        skip_code = str(
            hb_snap.get("probe_skip_reason") or hb_snap.get("last_probe_skip_reason") or ""
        )
        if not hb_enabled:
            hb_mode_key = "hb.mode.off"
        elif probe_raw == "stale":
            hb_mode_key = "hb.mode.probe_broken"
        elif probe_raw == "pending_provision":
            hb_mode_key = "hb.mode.provisioning_pending"
        elif probe_raw == "skipped" and hb_snap["state"] not in (
            "dormant_manual_wake",
            "sleep_allowed",
        ):
            hb_mode_key = "hb.mode.probe_skipped"
        else:
            hb_mode_key = f"hb.mode.{hb_snap['state']}"
        hb_state = t(hb_mode_key, lang)
        probe_state_html = html.escape(t(f"probe.state.{probe_raw}", lang))
        if probe_raw == "skipped" and skip_code:
            probe_state_html += f" ({bidi_ltr(html.escape(skip_code))})"

        inbox_n = len(self.ctx.store.read_jsonl(self.ctx.store.paths.inbox))
        overflow_n = self.ctx.store.overflow_count()
        pending_n = len(self.ctx.store.read_pending())
        queue_str = t(
            "status.queue_summary",
            lang,
            inbox_n=inbox_n,
            overflow_n=overflow_n,
            pending_n=pending_n,
        )

        last_owner = float(hb_snap["last_owner_interaction_ts"])
        last_owner_str = _format_duration_short(now - last_owner, lang) if last_owner > 0.0 else "—"
        return {
            "listener_state": listener_state,
            "muse_state": muse_state,
            "hb_state": html.escape(hb_state),
            "probe_state": probe_state_html,
            "queue_state": queue_str,
            "last_owner_ago": last_owner_str,
            "live_verified": "1" if hb_snap.get("live_verified") else "0",
        }

    def status_text(self) -> str:
        """Render clean plain-language bridge status leading with verdict and next step."""
        lang = self.ctx.language.resolve()
        now = time.time()
        verdict_key, _ = self._verdict_and_fault(now)
        next_key = verdict_key.replace("verdict.", "status.next.", 1)
        fields = self._presence_fields(lang, now)
        bot_handle = bidi_ltr(f"@{html.escape(self.ctx.config.bot_username)}")
        grants = self.ctx.approvals.list_grants(now)
        if grants:
            parts: list[str] = []
            for digest, rec in sorted(
                grants.items(),
                key=lambda pair: (
                    str(pair[1].get("scope_label") or pair[1].get("category") or pair[0]),
                    pair[0],
                ),
            ):
                label = str(rec.get("scope_label") or rec.get("category") or digest)
                exp_ts = float(rec.get("expires_at") or now)
                mins = max(1, int((exp_ts - now) // 60))
                parts.append(f"{bidi_ltr(html.escape(label))} ({bidi_ltr(f'{mins}m')})")
            listing = ", ".join(parts)
        else:
            listing = t("status.grants.none", lang)
        body = t(
            "status.summary",
            lang,
            verdict=t(verdict_key, lang),
            next_step=t(next_key, lang),
            bot=bot_handle,
            queue_state=fields["queue_state"],
            grants=listing,
        )
        if fields["live_verified"] != "1":
            body += "\n" + t("hb.unproven_notice", lang)
        return body

    def diag_text(self) -> str:
        """Render plain-language verdict + detailed operational diagnostics (no secrets)."""
        lang = self.ctx.language.resolve()
        now = time.time()
        settings = self.ctx.store.get_settings()
        zone, tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        verdict_key, fault_key = self._verdict_and_fault(now)
        loop_age = self.ctx.store.file_age(self.ctx.store.paths.loop_heartbeat, now)
        hb_age = self.ctx.store.file_age(self.ctx.store.paths.listener_heartbeat, now)
        dropped = self.ctx.store.read_jsonl(self.ctx.store.paths.dropped)
        recent_dropped = sum(1 for d in dropped if now - float(d.get("ts", 0)) < 86400)
        inbox_n = len(self.ctx.store.read_jsonl(self.ctx.store.paths.inbox))
        overflow_n = self.ctx.store.overflow_count()
        pending = self.ctx.store.read_pending()
        quarantine_n = len(self.ctx.store.list_quarantined_files())
        dead_letter_n = self.ctx.store.dead_letter_count()
        last_err = scrub_secrets(self.ctx.get_last_error() or "—")

        metrics_summary = "—"
        if self.ctx.metrics is not None:
            snap = self.ctx.metrics.snapshot()
            counters = snap["counters"]
            errs = sum(snap["labeled"].get("api_errors", {}).values())
            metrics_summary = bidi_ltr(
                f"rx={counters.get('updates_received', 0)} "
                f"q={counters.get('queued_items', 0)} err={errs}"
            )

        return t(
            "diag.body",
            lang,
            verdict=t(verdict_key, lang),
            fault=t(fault_key, lang),
            tz=bidi_ltr(html.escape(tz_name)),
            local_time=bidi_ltr(format_local_time(now, zone, "%Y-%m-%d %H:%M")),
            uptime=int(now - self.ctx.start_ts) // 60,
            pid=bidi_ltr(f"PID {os.getpid()}"),
            loop_age=int(loop_age) if loop_age is not None else -1,
            hb_age=int(hb_age) if hb_age is not None else -1,
            inbox_n=inbox_n,
            overflow_n=overflow_n,
            pending_n=len(pending),
            quarantine_n=quarantine_n,
            dead_letter_n=dead_letter_n,
            dropped_n=recent_dropped,
            metrics_summary=metrics_summary,
            last_error=bidi_ltr(html.escape(last_err)),
        )

    def _check_telegram_commands(self) -> tuple[bool, str]:
        """Verify live Telegram `getMyCommands` matches `COMMANDS_BY_LOCALE` per locale."""
        targets: list[tuple[str, dict[str, Any], tuple[tuple[str, str], ...]]] = [
            *((loc, {"language_code": loc}, COMMANDS_BY_LOCALE[loc]) for loc in SUPPORTED_LOCALES),
            ("default", {}, COMMANDS_BY_LOCALE[DEFAULT_LOCALE]),
        ]
        all_ok = True
        parts: list[str] = []
        for label, payload, expected_cmds in targets:
            expected_names = {name for name, _ in expected_cmds}
            expected_count = len(expected_cmds)
            try:
                res = self.ctx.transport.call("getMyCommands", payload, no_log=True)
            except Exception:
                all_ok = False
                parts.append(f"{label}=err")
                continue
            live_list = res.get("result")
            if res.get("ok") and isinstance(live_list, list):
                live_names = {
                    str(item.get("command") or "")
                    for item in live_list
                    if isinstance(item, Mapping)
                }
                if len(live_list) != expected_count or live_names != expected_names:
                    all_ok = False
                parts.append(f"{label}={len(live_list)}/{expected_count}")
            else:
                all_ok = False
                parts.append(f"{label}=err")
        return all_ok, ", ".join(parts)

    def doctor_checks(self) -> list[tuple[bool, str, str]]:
        """Run non-invasive local health checks (zero Telegram test spam, zero worker wake)."""
        lang = self.ctx.language.resolve()
        now = time.time()
        settings = self.ctx.store.get_settings()
        checks: list[tuple[bool, str, str]] = []

        cfg_ok = self.ctx.config.is_owner_configured and self.ctx.config.is_bot_username_configured
        checks.append((cfg_ok, t("doctor.chk.config", lang), t("doctor.fix.config", lang)))

        _, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        tz_ok = tz_err is None and tz_name != "UNSET"
        try:
            raw_tz = settings.get("timezone")
            if isinstance(raw_tz, str) and raw_tz.strip():
                from telegram_bridge.tz import validate_timezone

                validate_timezone(raw_tz)
        except ValidationError:
            tz_ok = False
        checks.append(
            (
                tz_ok,
                t("doctor.chk.timezone", lang, tz=bidi_ltr(html.escape(tz_name))),
                t("doctor.fix.timezone", lang),
            )
        )

        fw_ok = self.ctx.config.is_owner_configured and self.ctx.store.is_chat_allowed(
            self.ctx.config.owner_id
        )
        checks.append((fw_ok, t("doctor.chk.firewall", lang), t("doctor.fix.firewall", lang)))

        loop_age = self.ctx.store.file_age(self.ctx.store.paths.loop_heartbeat, now)
        conflict_err = "409" in self.ctx.get_last_error()
        consumer_ok = (not conflict_err) and (
            loop_age is None or loop_age <= self.ctx.config.timing.loop_hb_stale_s
        )
        checks.append((consumer_ok, t("doctor.chk.consumer", lang), t("doctor.fix.consumer", lang)))

        q_from = str(settings.get("quiet_from") or "")
        q_to = str(settings.get("quiet_to") or "")
        sq_from = str(settings.get("sleep_quiet_from") or "00:00")
        sq_to = str(settings.get("sleep_quiet_to") or "07:00")
        settings_ok = (
            parse_hhmm(q_from) is not None
            and parse_hhmm(q_to) is not None
            and parse_hhmm(sq_from) is not None
            and parse_hhmm(sq_to) is not None
        )
        _ = is_in_clock_window
        checks.append((settings_ok, t("doctor.chk.settings", lang), t("doctor.fix.settings", lang)))

        quarantined = self.ctx.store.list_quarantined_files()
        overflow_n = self.ctx.store.overflow_count()
        dead_letter_n = self.ctx.store.dead_letter_count()
        orphan_tmp_n, stale_lock_n = self.ctx.store.list_stale_state_artifacts(now)
        state_ok = (
            len(quarantined) == 0
            and overflow_n == 0
            and dead_letter_n == 0
            and orphan_tmp_n == 0
            and stale_lock_n == 0
        )
        checks.append(
            (
                state_ok,
                t(
                    "doctor.chk.state",
                    lang,
                    quarantine_n=len(quarantined),
                    overflow_n=overflow_n,
                    dead_letter_n=dead_letter_n,
                    orphan_tmp_n=orphan_tmp_n,
                    stale_lock_n=stale_lock_n,
                ),
                t("doctor.fix.state", lang),
            )
        )

        hb_enabled = bool(settings.get("heartbeat_enabled", False))
        hb_snap = self._heartbeat_svc().status_snapshot(now)
        probe_state = str(hb_snap.get("probe_schedule_state") or "inactive")
        probe_label = t(f"probe.state.{probe_state}", lang)
        skip_code = str(
            hb_snap.get("probe_skip_reason") or hb_snap.get("last_probe_skip_reason") or ""
        )
        skip_reason_label = ""
        if skip_code:
            skip_reason_label = (
                f"{t(f'hb.reason.{skip_code}', lang, threshold=hb_snap['threshold_min'])}"
                f" ({bidi_ltr(html.escape(skip_code))})"
            )
        if hb_enabled and probe_state == "active":
            probe_ok = True
            probe_chk_key, probe_fix_key = "doctor.chk.probe", "doctor.fix.probe"
        elif hb_enabled and probe_state == "skipped":
            probe_ok = False
            probe_chk_key, probe_fix_key = "doctor.chk.probe_skipped", "doctor.fix.probe_skipped"
        elif hb_enabled and probe_state == "pending_provision":
            probe_ok = False
            probe_chk_key, probe_fix_key = "doctor.chk.probe_pending", "doctor.fix.probe_pending"
        elif hb_enabled and probe_state == "stale":
            probe_ok = False
            probe_chk_key, probe_fix_key = "doctor.chk.probe_stale", "doctor.fix.probe_stale"
        elif (not hb_enabled) and probe_state == "pending_removal":
            probe_ok = False
            probe_chk_key, probe_fix_key = "doctor.chk.probe_remove", "doctor.fix.probe_remove"
        else:
            probe_ok = not hb_enabled
            probe_chk_key, probe_fix_key = "doctor.chk.probe", "doctor.fix.probe"
        checks.append(
            (
                probe_ok,
                t(
                    probe_chk_key,
                    lang,
                    probe_state=probe_label,
                    skip_reason=skip_reason_label or t("hb.skip.none", lang),
                ),
                t(probe_fix_key, lang),
            )
        )

        cmds_ok, cmds_counts = self._check_telegram_commands()
        checks.append(
            (
                cmds_ok,
                t("doctor.chk.commands", lang, counts=bidi_ltr(html.escape(cmds_counts))),
                t("doctor.fix.commands", lang),
            )
        )
        return checks

    def doctor_text(self) -> str:
        """Format `/doctor` results with pass/fail checks, presence summary, and metrics."""
        lang = self.ctx.language.resolve()
        now = time.time()
        lines = [
            t("doctor.pass", lang, label=label)
            if ok
            else t("doctor.fail", lang, label=label, fix=fix)
            for ok, label, fix in self.doctor_checks()
        ]
        fields = self._presence_fields(lang, now)
        sleep_gaps_str = "0"
        wake_lat_str = "—"
        dropped_str = "—"
        api_err_str = "—"
        if self.ctx.metrics is not None:
            snap = self.ctx.metrics.snapshot()
            counters = snap["counters"]
            labeled = snap["labeled"]
            lats = snap["latencies"]
            sleep_gaps_n = counters.get("sleep_gaps_detected", 0)
            gap_stats = lats.get("sleep_gap_s")
            if gap_stats:
                sleep_gaps_str = (
                    f"{sleep_gaps_n} (max {_format_duration_short(gap_stats['max'], lang)})"
                )
            else:
                sleep_gaps_str = str(sleep_gaps_n)
            wlat = lats.get("wake_to_first_draft_ms")
            if wlat:
                wake_lat_str = bidi_ltr(
                    f"p50={wlat['p50'] / 1000:.1f}s p95={wlat['p95'] / 1000:.1f}s "
                    f"max={wlat['max'] / 1000:.1f}s"
                )
            dropped = labeled.get("dropped_reasons", {})
            if dropped:
                dropped_str = bidi_ltr(", ".join(f"{k}:{v}" for k, v in sorted(dropped.items())))
            api_errs = labeled.get("api_errors", {})
            if api_errs:
                api_err_str = bidi_ltr(", ".join(f"{k}:{v}" for k, v in sorted(api_errs.items())))

        summary = t(
            "doctor.summary",
            lang,
            listener_state=fields["listener_state"],
            muse_state=fields["muse_state"],
            hb_state=fields["hb_state"],
            probe_state=fields["probe_state"],
            queue_state=fields["queue_state"],
            last_owner_ago=fields["last_owner_ago"],
            sleep_gaps=sleep_gaps_str,
            wake_latency=wake_lat_str,
            dropped=dropped_str,
            api_errors=api_err_str,
        )
        hb_raw = self.ctx.store.read_dict(self.ctx.store.paths.heartbeat)
        if hb_raw.get("last_watchdog_restart_ts"):
            summary += "\n" + t(
                "doctor.watchdog_note",
                lang,
                reason=bidi_ltr(html.escape(str(hb_raw.get("last_watchdog_reason") or "wedged"))),
            )
        upd_summary = self._render_update_summary(lang)
        return (
            t("doctor.title", lang, lines="\n".join(lines))
            + "\n\n"
            + summary
            + "\n\n"
            + upd_summary
        )

    def _render_update_summary(self, lang: str) -> str:
        from telegram_bridge import __version__
        from telegram_bridge.config import (
            normalize_bool_setting,
            normalize_update_check_interval_hours,
        )

        settings = self.ctx.store.get_settings()
        upd_state = self.ctx.store.read_dict(self.ctx.store.paths.update_state)
        auto_upd = normalize_bool_setting(settings.get("auto_update"), False)
        auto_app = normalize_bool_setting(settings.get("auto_apply"), False)
        interval_h = normalize_update_check_interval_hours(
            settings.get("update_check_interval_hours")
        )
        if auto_upd and auto_app:
            auto_mode = t("doctor.update.mode.auto_apply", lang)
        elif auto_upd:
            auto_mode = t("doctor.update.mode.notify", lang)
        else:
            auto_mode = t("doctor.update.mode.off", lang)

        lc = upd_state.get("last_check") if isinstance(upd_state.get("last_check"), dict) else {}
        if lc:
            lc_status = str(lc.get("status") or "ok")
            lc_ver = str(lc.get("latest_version") or "—")
            lc_str = bidi_ltr(f"{lc_status} ({lc_ver})")
        else:
            lc_str = "—"

        lu = upd_state.get("last_update") if isinstance(upd_state.get("last_update"), dict) else {}
        if lu:
            lu_from = str(lu.get("from_version") or "?")
            lu_to = str(lu.get("to_version") or "?")
            lu_vm = str(lu.get("verification_mode") or "?")
            lu_str = bidi_ltr(f"{lu_from}->{lu_to} [{lu_vm}]")
        else:
            lu_str = "—"

        lr = (
            upd_state.get("last_rollback")
            if isinstance(upd_state.get("last_rollback"), dict)
            else {}
        )
        if lr:
            lr_from = str(lr.get("from_version") or "?")
            lr_to = str(lr.get("to_version") or "?")
            lr_reason = html.escape(str(lr.get("reason") or "")[:80])
            lr_str = bidi_ltr(f"{lr_from}->{lr_to} ({lr_reason})")
        else:
            lr_str = "—"

        retained = str(upd_state.get("retained_backup_path") or "")
        confirmed = bool(upd_state.get("backup_owner_confirmed", False))
        if retained:
            backup_name = bidi_ltr(html.escape(Path(retained).name))
            status_lbl = t(
                "doctor.update.backup.confirmed" if confirmed else "doctor.update.backup.held",
                lang,
            )
            backup_state = f"{backup_name} ({status_lbl})"
        else:
            backup_state = "—"

        return t(
            "doctor.update.summary",
            lang,
            current_version=bidi_ltr(html.escape(__version__)),
            auto_mode=auto_mode,
            interval_h=interval_h,
            last_check=lc_str,
            last_update=lu_str,
            last_rollback=lr_str,
            backup_state=backup_state,
        )

    def export_diag_bundle(self) -> Path:
        """Write a redacted diagnostic bundle JSON file and return its path."""
        from telegram_bridge.state.metrics import MetricsStore

        metrics = self.ctx.metrics or MetricsStore(self.ctx.store)
        return export_redacted_diag_bundle(
            self.ctx.config,
            self.ctx.store,
            metrics,
            self.ctx.heartbeat,
            last_error=self.ctx.get_last_error(),
        )

    def run_self_test(self, chat_id: int | str) -> list[tuple[str, bool]]:
        """Execute live self-test strictly on owner chat and delete all temporary messages."""
        lang = self.ctx.language.resolve()
        results: list[tuple[str, bool]] = []
        tmp_ids: list[int] = []

        def _check(name: str, fn: Callable[[], Any]) -> None:
            try:
                results.append((name, bool(fn())))
            except Exception:
                results.append((name, False))

        status = self.ctx.send_local(chat_id, t("selftest.running", lang))
        status_res = status.get("result")
        sid = status_res.get("message_id") if isinstance(status_res, dict) else None

        _check("getMe", lambda: self.ctx.transport.call("getMe", {}).get("ok"))

        def _test_send() -> bool:
            res = self.ctx.send_local(chat_id, t("selftest.send", lang))
            inner = res.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("message_id"), int):
                tmp_ids.append(int(inner["message_id"]))
            return bool(res.get("ok"))

        _check("send", _test_send)
        _check(
            "edit",
            lambda: (
                bool(tmp_ids)
                and self.ctx.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": tmp_ids[0],
                        "text": t("selftest.edit", lang),
                        "parse_mode": "HTML",
                    },
                    no_log=True,
                ).get("ok")
            ),
        )
        _check(
            "reaction",
            lambda: (
                bool(tmp_ids)
                and self.ctx.transport.call(
                    "setMessageReaction",
                    {
                        "chat_id": chat_id,
                        "message_id": tmp_ids[0],
                        "reaction": [{"type": "emoji", "emoji": "👌"}],
                    },
                ).get("ok")
            ),
        )
        _check(
            "typing",
            lambda: self.ctx.transport.call(
                "sendChatAction", {"chat_id": chat_id, "action": "typing"}
            ).get("ok"),
        )

        def _test_html_fallback() -> bool:
            res = self.ctx.send_local(chat_id, t("selftest.broken_html", lang))
            inner = res.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("message_id"), int):
                tmp_ids.append(int(inner["message_id"]))
            return bool(res.get("ok"))

        _check("html fallback", _test_html_fallback)
        _check(
            "html_split",
            lambda: all(
                visible_len(chunk) <= self.ctx.config.limits.text_limit
                for chunk in html_split(
                    "<b>" + "واژه " * 2000 + "</b>", limit=self.ctx.config.limits.text_limit
                )
            ),
        )
        _check(
            "heartbeat",
            lambda: (
                (age := self.ctx.store.file_age(self.ctx.store.paths.loop_heartbeat)) is not None
                and age < self.ctx.config.timing.loop_hb_stale_s
            ),
        )

        for mid in tmp_ids:
            self.ctx.transport.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})

        label_keys = {
            "getMe": "selftest.chk.getMe",
            "send": "selftest.chk.send",
            "edit": "selftest.chk.edit",
            "reaction": "selftest.chk.reaction",
            "typing": "selftest.chk.typing",
            "html fallback": "selftest.chk.html_fallback",
            "html_split": "selftest.chk.html_split",
            "heartbeat": "selftest.chk.heartbeat",
        }
        passed = sum(1 for _, ok in results if ok)
        lines = "\n".join(
            f"{'✅' if ok else '❌'} "
            f"{t(label_keys[name], lang) if name in label_keys else bidi_ltr(name)}"
            for name, ok in results
        )
        ratio = bidi_ltr(f"{passed} / {len(results)}")
        if isinstance(sid, int):
            self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": sid,
                    "text": t("selftest.summary", lang, ratio=ratio, lines=lines),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        [[{"text": t("selftest.btn.rerun", lang), "data": "cmd:test"}]]
                    ),
                },
                no_log=True,
            )
        return results
