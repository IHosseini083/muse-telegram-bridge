"""Owner-only Mini App panel, initData verification, and probe-gated 10.5 HTML widget."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import time
import urllib.parse
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import (
    LENGTH_CHOICES,
    STATUS_VERBOSITY_LEVELS,
    BridgeConfig,
    validate_https_url,
)
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.probe105 import validate_widget_payload
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.scheduler import SNOOZE_PRESETS as SCH_SNOOZE_PRESETS
from telegram_bridge.domain.scheduler import ScheduleService
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.errors import SecurityError, ValidationError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows
from telegram_bridge.presentation.i18n import LANGUAGE_MODES, bidi_ltr, format_digits, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.miniapp")
_MAX_WEBAPP_DATA_BYTES = 4096
_MAX_INIT_FUTURE_SKEW_S = 60

SAFE_MINIAPP_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "actions",
        "suggest",
        "timer",
        "stream",
        "rich",
        "quiet",
        "notify_answers",
        "notify_approvals",
        "notify_reminders",
        "reminder_quiet_hours",
        "notify_bg_tasks",
        "notify_digest",
        "digest_enabled",
        "digest_quiet_hours",
        "auto_topic",
        "voice_lock",
        "busy_ack",
        "wake_notice",
        "heartbeat_enabled",
        "auto_update",
        "auto_apply",
    }
)


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    owner_id: int,
    *,
    now: float | None = None,
    max_age_s: int = 300,
) -> dict[str, Any]:
    """Verify Telegram WebApp `initData` HMAC-SHA256 signature and bind to `owner_id`."""
    raw = (init_data or "").strip()
    if not raw or not bot_token:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="missing_input")
        raise SecurityError("missing initData or bot token")
    try:
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="malformed_qs")
        raise SecurityError("malformed initData query string") from exc
    data = dict(pairs)
    received_hash = data.pop("hash", "").strip().lower()
    if not received_hash:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="missing_hash")
        raise SecurityError("initData missing hash")

    raw_auth_date = data.get("auth_date", "").strip()
    if not raw_auth_date.isdigit():
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="bad_auth_date")
        raise SecurityError("initData invalid auth_date")
    auth_date = int(raw_auth_date)
    current_ts = int(now if now is not None else time.time())
    if current_ts - auth_date > max_age_s:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="expired")
        raise SecurityError("initData expired")
    if auth_date - current_ts > _MAX_INIT_FUTURE_SKEW_S:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="future_auth_date")
        raise SecurityError("initData auth_date in the future")

    check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="bad_signature")
        raise SecurityError("initData HMAC signature mismatch")

    try:
        user_obj = json.loads(data.get("user") or "{}")
    except (json.JSONDecodeError, ValueError) as exc:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="bad_user_json")
        raise SecurityError("initData invalid user JSON") from exc
    uid = user_obj.get("id") if isinstance(user_obj, Mapping) else None
    if not isinstance(uid, int) or isinstance(uid, bool) or uid != owner_id:
        log_event(_LOGGER, logging.WARNING, "miniapp_auth_rejected", reason="not_owner")
        raise SecurityError("initData user does not match owner_id")

    return {"user_id": uid, "auth_date": auth_date, "query_id": str(data.get("query_id") or "")}


class MiniAppService:
    """Builds snapshots/HTML for the owner-only Mini App and gates 10.5 HTML widgets."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        reminders: ReminderService,
        scheduler: ScheduleService,
        presence: PresenceService | None = None,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.reminders = reminders
        self.scheduler = scheduler
        self.presence = presence
        self.secret_guard = secret_guard or SecretGuard()

    def configured_url(self) -> str:
        raw = (self.config.miniapp_url or "").strip()
        if not raw:
            return ""
        try:
            return validate_https_url(raw)
        except (SecurityError, ValidationError):
            return ""

    def widget_probe_status(self) -> dict[str, Any]:
        raw = self.store.read_dict(self.store.paths.probe105_status)
        if not isinstance(raw, Mapping):
            return {"html_widget_proven": False, "checked_at": None}
        return {
            "html_widget_proven": raw.get("html_widget_passed") is True,
            "checked_at": raw.get("checked_at"),
        }

    def build_panel_snapshot(self, lang: str = "en", *, now: float | None = None) -> dict[str, Any]:
        current_ts = now if now is not None else time.time()
        settings = self.store.get_settings()
        safe_settings: dict[str, Any] = {
            k: bool(settings.get(k, False)) for k in sorted(SAFE_MINIAPP_BOOL_KEYS)
        }
        for key in ("length", "language", "status_verbosity", "timezone"):
            if key in settings:
                safe_settings[key] = settings[key]
        queue_items, overflow_n = self.store.list_queued_items()
        pres_online = (
            self.presence.snapshot(current_ts).muse_verified_online
            if self.presence is not None
            else False
        )
        url = self.configured_url()
        host = urllib.parse.urlsplit(url).netloc if url else ""
        return {
            "lang": lang,
            "generated_at": round(current_ts, 1),
            "presence": {"muse_verified_online": pres_online},
            "settings": safe_settings,
            "queue": {
                "count": len(queue_items),
                "overflow": overflow_n,
                "items": [
                    {"index": i, "preview": str(it.get("text") or "")[:80]}
                    for i, it in enumerate(queue_items[:10])
                ],
            },
            "reminders": [
                {"id": str(r.get("id")), "ts": r.get("ts"), "text": str(r.get("text") or "")[:80]}
                for r in self.reminders.list_pending()[:15]
            ],
            "schedules": [
                {
                    "id": str(s.get("id")),
                    "next_ts": s.get("next_ts"),
                    "paused": bool(s.get("paused", False)),
                    "recurrence": s.get("recurrence"),
                    "prompt": str(s.get("prompt") or "")[:80],
                }
                for s in self.scheduler.list_active()[:15]
            ],
            "miniapp": {"configured": bool(url), "url_host": host},
            "widget_probe": self.widget_probe_status(),
        }

    def render_miniapp_html(self, lang: str = "fa") -> str:
        """Render a self-contained RTL/LTR-aware HTML5 Mini App panel."""
        direction = "rtl" if lang == "fa" else "ltr"
        snap_json = json.dumps(self.build_panel_snapshot(lang), ensure_ascii=False).replace(
            "<", "\\u003c"
        )
        title = html.escape(t("miniapp.html.title", lang))
        return (
            f'<!doctype html><html lang="{html.escape(lang)}" dir="{direction}"><head>'
            '<meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{title}</title>"
            "<style>"
            "body{font-family:system-ui,sans-serif;margin:0;padding:12px;"
            "background:var(--tg-theme-bg-color,#111);color:var(--tg-theme-text-color,#eee)}"
            ".tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}"
            "button{padding:6px 10px;border:0;border-radius:8px;cursor:pointer;"
            "background:var(--tg-theme-button-color,#2b7fff);"
            "color:var(--tg-theme-button-text-color,#fff)}"
            ".card{background:var(--tg-theme-secondary-bg-color,#1f1f1f);"
            "padding:10px;border-radius:10px;margin:6px 0}"
            "</style></head><body>"
            f"<h3>{title}</h3>"
            '<div class="tabs">'
            "<button onclick=\"show('panel')\">Panel</button>"
            "<button onclick=\"show('settings')\">Settings</button>"
            "<button onclick=\"show('queue')\">Queue</button>"
            "<button onclick=\"show('reminders')\">Reminders</button>"
            "<button onclick=\"show('schedules')\">Schedules</button>"
            '</div><div id="root"></div>'
            "<script>"
            f"const S={snap_json};"
            "function send(p){if(window.Telegram&&Telegram.WebApp)"
            "{Telegram.WebApp.sendData(JSON.stringify(p));}}"
            "function el(t,txt){const e=document.createElement(t);"
            "if(txt)e.textContent=txt;return e;}"
            "function show(tab){const r=document.getElementById('root');r.textContent='';"
            "if(tab==='panel'){const c=el('div');c.className='card';"
            "c.textContent='Queue: '+S.queue.count+' | Reminders: '+S.reminders.length"
            "+' | Schedules: '+S.schedules.length;r.appendChild(c);}"
            "if(tab==='settings'){Object.entries(S.settings).forEach(([k,v])=>{"
            "if(typeof v!=='boolean')return;const c=el('div');c.className='card';"
            "const b=el('button',(v?'ON ':'OFF ')+k);"
            "b.onclick=()=>send({action:'toggle_setting',key:k});"
            "c.appendChild(b);r.appendChild(c);});}"
            "if(tab==='queue'){S.queue.items.forEach(it=>{"
            "const c=el('div',it.preview+' ');c.className='card';"
            "const b=el('button','Cancel');"
            "b.onclick=()=>send({action:'cancel_queue',index:it.index});"
            "c.appendChild(b);r.appendChild(c);});}"
            "if(tab==='reminders'){S.reminders.forEach(it=>{"
            "const c=el('div',it.text+' ');c.className='card';"
            "const b=el('button','Delete');"
            "b.onclick=()=>send({action:'delete_reminder',id:it.id});"
            "c.appendChild(b);r.appendChild(c);});}"
            "if(tab==='schedules'){S.schedules.forEach(it=>{"
            "const c=el('div',it.prompt+' ');c.className='card';"
            "const bp=el('button',it.paused?'Resume':'Pause');"
            "bp.onclick=()=>send({action:'toggle_schedule',id:it.id});"
            "const bd=el('button','Cancel');"
            "bd.onclick=()=>send({action:'cancel_schedule',id:it.id});"
            "c.appendChild(bp);c.appendChild(bd);r.appendChild(c);});}}"
            "show('panel');if(window.Telegram&&Telegram.WebApp)"
            "{Telegram.WebApp.ready();Telegram.WebApp.expand();}"
            "</script></body></html>"
        )

    def apply_action(
        self, payload: Mapping[str, Any], *, now: float | None = None
    ) -> dict[str, Any]:
        """Validate and execute one allowlisted owner-only Mini App action."""
        if self.secret_guard.contains_secret_in_value(dict(payload)):
            raise SecurityError("miniapp payload blocked by secret policy")
        action = str(payload.get("action") or "").strip()
        current_ts = now if now is not None else time.time()

        if action == "toggle_setting":
            key = str(payload.get("key") or "").strip()
            if key not in SAFE_MINIAPP_BOOL_KEYS:
                raise ValidationError(f"unsupported setting key: {key}")
            cur_val = bool(self.store.get_settings().get(key, False))
            self.store.update_settings({key: not cur_val})
            res: dict[str, Any] = {"ok": True, "action": action, "key": key, "value": not cur_val}
        elif action == "set_length":
            val = str(payload.get("value") or "").strip()
            if val not in LENGTH_CHOICES:
                raise ValidationError(f"invalid length: {val}")
            self.store.update_settings({"length": val})
            res = {"ok": True, "action": action, "value": val}
        elif action == "set_language":
            val = str(payload.get("value") or "").strip()
            if val not in LANGUAGE_MODES:
                raise ValidationError(f"invalid language: {val}")
            self.store.update_settings({"language": val})
            res = {"ok": True, "action": action, "value": val}
        elif action == "set_verbosity":
            val = str(payload.get("value") or "").strip()
            if val not in STATUS_VERBOSITY_LEVELS:
                raise ValidationError(f"invalid status_verbosity: {val}")
            self.store.update_settings({"status_verbosity": val})
            res = {"ok": True, "action": action, "value": val}
        elif action == "cancel_queue":
            idx = payload.get("index")
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
                raise ValidationError("invalid queue index")
            items, _overflow = self.store.list_queued_items()
            if idx >= len(items):
                removed = None
            else:
                token = self.store.queued_item_token(items[idx])
                removed = self.store.remove_queued_item(token)
            res = {"ok": bool(removed is not None), "action": action, "index": idx}
        elif action == "delete_reminder":
            rid = str(payload.get("id") or "").strip()
            if not rid:
                raise ValidationError("reminder id required")
            rec = self.reminders.apply_action("del", rid, now=current_ts)
            res = {"ok": rec is not None, "action": action, "id": rid}
        elif action == "snooze_reminder":
            rid = str(payload.get("id") or "").strip()
            preset = str(payload.get("preset") or "10").strip()
            if not rid or preset not in ("10", "60", "tom"):
                raise ValidationError("invalid snooze_reminder payload")
            rec = self.reminders.apply_action("snz", rid, now=current_ts, snooze_preset=preset)
            res = {"ok": rec is not None, "action": action, "id": rid, "preset": preset}
        elif action == "cancel_schedule":
            jid = str(payload.get("id") or "").strip()
            if not jid:
                raise ValidationError("schedule id required")
            res = {"ok": self.scheduler.cancel(jid), "action": action, "id": jid}
        elif action == "toggle_schedule":
            jid = str(payload.get("id") or "").strip()
            if not jid:
                raise ValidationError("schedule id required")
            updated = self.scheduler.toggle_pause(jid, now=current_ts)
            res = {"ok": updated is not None, "action": action, "id": jid}
        elif action == "snooze_schedule":
            jid = str(payload.get("id") or "").strip()
            preset = str(payload.get("preset") or "15").strip()
            if not jid or preset not in SCH_SNOOZE_PRESETS:
                raise ValidationError("invalid snooze_schedule payload")
            updated = self.scheduler.snooze(jid, preset, now=current_ts)
            res = {"ok": updated is not None, "action": action, "id": jid, "preset": preset}
        else:
            raise ValidationError(f"unsupported miniapp action: {action}")

        log_event(
            _LOGGER, logging.INFO, "miniapp_action_applied", action=action, ok=bool(res["ok"])
        )
        return res

    def handle_web_app_data(
        self, raw_data: str, *, lang: str, now: float | None = None
    ) -> tuple[bool, str]:
        """Parse and execute owner `web_app_data` payload bounded to 4 KB."""
        if not raw_data or len(raw_data.encode("utf-8")) > _MAX_WEBAPP_DATA_BYTES:
            return False, t("miniapp.action_invalid", lang)
        try:
            parsed = json.loads(raw_data)
        except (json.JSONDecodeError, ValueError):
            return False, t("miniapp.action_invalid", lang)
        if not isinstance(parsed, Mapping):
            return False, t("miniapp.action_invalid", lang)
        try:
            res = self.apply_action(parsed, now=now)
        except (SecurityError, ValidationError):
            return False, t("miniapp.action_invalid", lang)
        if not res.get("ok"):
            return False, t("miniapp.action_not_found", lang)
        return True, t("miniapp.action_ok", lang, action=bidi_ltr(str(res.get("action") or "")))

    def send_panel_widget(self, lang: str, *, now: float | None = None) -> ApiResponse:
        """Send Bot API 10.5 HTML status widget ONLY when probe-105 proved `html_widget` live."""
        probe = self.widget_probe_status()
        if not probe["html_widget_proven"]:
            log_event(_LOGGER, logging.WARNING, "widget_panel_blocked", reason="probe_unproven")
            return {
                "ok": False,
                "probe_gated": True,
                "description": "Bot API 10.5 HTML widget is probe-gated until probe-105 passes",
            }
        snap = self.build_panel_snapshot(lang, now=now)
        widget_html = (
            "<!doctype html><html><body style='font-family:sans-serif;padding:8px'>"
            f"<b>Muse Bridge</b><br>Q:{snap['queue']['count']} "
            f"R:{len(snap['reminders'])} S:{len(snap['schedules'])}</body></html>"
        )
        chat_data = json.dumps(
            {
                "q": snap["queue"]["count"],
                "r": len(snap["reminders"]),
                "s": len(snap["schedules"]),
            }
        )
        validate_widget_payload(widget_html, chat_data=chat_data)
        return self.transport.call(
            "sendWidget",
            {
                "chat_id": self.config.owner_id,
                "html": widget_html,
                "chat_data": chat_data,
                "disable_notification": True,
            },
            no_log=True,
        )

    def render_miniapp_tab(self, lang: str, *, now: float | None = None) -> tuple[str, ButtonRows]:
        """Render `/panel` Mini App tab with honest hosting and probe-gate status."""
        snap = self.build_panel_snapshot(lang, now=now)
        url = self.configured_url()
        probe = self.widget_probe_status()
        host_line = (
            t(
                "miniapp.status.configured",
                lang,
                host=bidi_ltr(html.escape(snap["miniapp"]["url_host"])),
            )
            if url
            else t("miniapp.status.unconfigured", lang)
        )
        widget_line = (
            t("miniapp.widget.proven", lang)
            if probe["html_widget_proven"]
            else t("miniapp.widget.gated", lang)
        )
        body = t(
            "miniapp.tab.body",
            lang,
            host_line=host_line,
            widget_line=widget_line,
            queue_n=format_digits(snap["queue"]["count"], lang),
            rem_n=format_digits(len(snap["reminders"]), lang),
            sch_n=format_digits(len(snap["schedules"]), lang),
        )
        rows: ButtonRows = []
        if url:
            rows.append([{"text": t("miniapp.btn.open", lang), "web_app": url}])
        if probe["html_widget_proven"]:
            rows.append([{"text": t("miniapp.btn.send_widget", lang), "data": "panel:widget"}])
        rows.append([{"text": t("panel.btn.back", lang), "data": "panel:main"}])
        return body, rows
