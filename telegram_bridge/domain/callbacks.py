"""Safe, localized callback_query router covering every Appendix B namespace."""

from __future__ import annotations

import html
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import (
    DEFAULT_DIGEST_ENABLED,
    DEFAULT_DIGEST_MAX_PER_DAY,
    DEFAULT_DIGEST_NUDGE_MIN,
    DEFAULT_DIGEST_QUIET_HOURS,
    DEFAULT_DIGEST_TIME,
    DEFAULT_QUIET_FROM,
    DEFAULT_QUIET_TO,
    DEFAULT_STATUS_VERBOSITY,
    DIGEST_MAX_PER_DAY_CHOICES,
    DIGEST_NUDGE_CHOICES,
    DIGEST_TIME_CHOICES,
    LENGTH_CHOICES,
    QUIET_HOUR_CHOICES,
    STATUS_VERBOSITY_LEVELS,
    UPDATE_CHECK_INTERVAL_CHOICES,
    VOICE_REPLY_MODES,
    BridgeConfig,
    is_backup_env_disabled,
    is_voice_env_disabled,
    normalize_bool_setting,
    normalize_digest_max_per_day,
    normalize_digest_nudge_min,
    normalize_digest_time,
    normalize_status_verbosity,
    normalize_update_check_interval_hours,
    task_key,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.commands import PRIVATE_ONLY_COMMANDS, CommandHandler
from telegram_bridge.domain.commands_history import _positive_thread_id, parse_days_token
from telegram_bridge.domain.commands_settings import next_retention_profile, render_privacy_view
from telegram_bridge.domain.commands_update import (
    format_update_available_text,
    format_update_outcome,
)
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.reminders import (
    VALID_RECURRENCES,
    ReminderService,
    format_reminder_when,
)
from telegram_bridge.domain.voice import (
    check_voice_delivery_ready,
    is_voice_locked,
    resolve_voice_reply_mode,
)
from telegram_bridge.errors import ValidationError, classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, CallbackContext, DocumentMeta, InboxItem
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.i18n import (
    LANGUAGE_MODES,
    bidi_ltr,
    format_digits,
    format_language_mode_label,
    t,
)
from telegram_bridge.presentation.keyboards import (
    SETTINGS_SECTIONS,
    build_heartbeat_buttons,
    build_interval_picker_buttons,
    build_keyboard,
    build_language_buttons,
    build_length_picker_buttons,
    build_panel_buttons,
    build_quiet_time_picker_buttons,
    build_settings_buttons,
    build_timezone_buttons,
    build_update_buttons,
    build_verbosity_buttons,
    build_voice_buttons,
    build_voice_reply_picker_buttons,
    render_settings_text,
)
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import TelegramTransport
from telegram_bridge.tz import format_local_time, resolve_owner_timezone, validate_timezone

_LOGGER = get_logger("telegram_bridge.callbacks")

_PERSISTENT_PREFIXES: tuple[str, ...] = (
    "act:",
    "file:",
    "files:",
    "hist:",
    "find:",
    "stop:",
    "sug:",
    "set:",
    "lang:",
    "tz:",
    "voice:",
    "sum:",
    "save:",
    "appr:",
    "rem:",
    "undo:",
    "img:",
    "trn:",
    "qm:",
    "q:",
    "mode:",
    "panel:",
    "hb:",
    "diag:",
    "verb:",
    "upd:",
    "grp:",
    "priv:",
    "menu:",
    "onb:",
    "dash:",
    "topic:",
    "dig:",
    "muse:",
    "pre:",
    "prf:",
    "sch:",
    "bkp:",
)

_PRIVATE_ONLY_CALLBACK_PREFIXES: tuple[str, ...] = (
    "panel:",
    "set:",
    "hb:",
    "upd:",
    "diag:",
    "appr:",
    "grant:",
    "grp:",
    "file:",
    "files:",
    "hist:",
    "find:",
    "svd:",
    "sv:",
    "prd:",
    "pr:",
    "pre:",
    "prf:",
    "rem:",
    "sch:",
    "bkp:",
    "undo:",
    "lang:",
    "tz:",
    "voice:",
    "verb:",
    "cred_done:",
    "save:",
    "priv:",
    "onb:",
    "qm:",
    "q:",
    "dash:",
    "topic:",
    "dig:",
    "muse:",
)


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _parse_non_negative_int(raw: str) -> int | None:
    if not raw.isdigit():
        return None
    val = int(raw)
    return val if val >= 0 else None


def _preserve_button_with_mark(button: Mapping[str, Any], selected_data: str) -> dict[str, Any]:
    """Copy a raw Telegram InlineKeyboardButton while adding ✓ only to the tapped button."""
    out = dict(button)
    if out.get("callback_data") == selected_data:
        text = str(out.get("text") or "")
        if not text.startswith("✓"):
            out["text"] = f"✓ {text}"
    return out


class CallbackHandler:
    """Routes owner callback_query updates safely in the resolved UI language."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        commands: CommandHandler,
        reminders: ReminderService,
        approvals: ApprovalService,
        language: LanguageService | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.commands = commands
        self.reminders = reminders
        self.approvals = approvals
        self.language = language or LanguageService(store)

    def _lang(self) -> str:
        return self.language.resolve()

    def _is_private_owner_chat(self, chat_id: int | str, chat_type: str | None) -> bool:
        if not self.config.is_owner_configured:
            return False
        if chat_type != "private":
            return False
        return not isinstance(chat_id, bool) and str(chat_id) == str(self.config.owner_id)

    def _is_private_only_callback(self, data: str) -> bool:
        if data.startswith(_PRIVATE_ONLY_CALLBACK_PREFIXES):
            return True
        if data.startswith("trn:save:"):
            return True
        if data.startswith("cmd:"):
            cmd = "/" + data[4:].split(None, 1)[0].split("@")[0].lower()
            return cmd in PRIVATE_ONLY_COMMANDS
        return False

    def _parse_context(self, cb: Mapping[str, Any]) -> CallbackContext:
        raw_msg = cb.get("message")
        has_message = isinstance(raw_msg, Mapping)
        msg: Mapping[str, Any] = _as_map(raw_msg) if has_message else {}
        chat = _as_map(msg.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        if not has_message:
            chat_type = "inline"
        else:
            raw_type = chat.get("type")
            chat_type = str(raw_type) if isinstance(raw_type, str) else ""
        msg_id = msg.get("message_id") if isinstance(msg.get("message_id"), int) else None
        raw_tid = msg.get("message_thread_id")
        thread_id = raw_tid if isinstance(raw_tid, int) else None
        data = str(cb.get("data") or "")
        markup = _as_map(msg.get("reply_markup"))
        raw_keyboard = markup.get("inline_keyboard")
        kb_rows = tuple(
            tuple(btn for btn in row if isinstance(btn, Mapping))
            for row in (raw_keyboard if isinstance(raw_keyboard, list) else [])
            if isinstance(row, list)
        )
        label = ""
        for row in kb_rows:
            for btn in row:
                if btn.get("callback_data") == data:
                    label = str(btn.get("text") or "")
        return CallbackContext(
            callback_id=cb.get("id"),
            data=data,
            chat_id=chat_id,
            chat_type=chat_type,
            message_id=msg_id,
            thread_id=thread_id,
            message_text=str(msg.get("text") or ""),
            label=label,
            keyboard_rows=kb_rows,
        )

    def handle(self, cb: Mapping[str, Any]) -> list[InboxItem]:
        """Answer callback_query immediately and execute or queue its action safely."""
        ctx = self._parse_context(cb)
        data = ctx.data
        msg = _as_map(cb.get("message"))
        chat_id = ctx.chat_id
        msg_id = msg.get("message_id")
        label = ctx.label
        lang = self._lang()

        # Hard private-chat fence BEFORE default ack, markup edit, or any state mutation.
        if self._is_private_only_callback(data) and not self._is_private_owner_chat(
            chat_id, ctx.chat_type
        ):
            log_event(
                _LOGGER,
                logging.WARNING,
                "private_surface_blocked",
                surface="callback",
                prefix=data.split(":", 1)[0][:24],
                chat_id=chat_id,
                chat_type=ctx.chat_type,
            )
            self.transport.call(
                "answerCallbackQuery",
                {
                    "callback_query_id": ctx.callback_id,
                    "text": t("security.private_only_alert", lang)[:180],
                    "show_alert": True,
                },
            )
            return []

        self.transport.call(
            "answerCallbackQuery",
            {
                "callback_query_id": ctx.callback_id,
                "text": f"✓ {label}"[:60] if label else "✓",
            },
        )

        # Mark selection on one-shot menus while preserving non-callback button fields intact.
        if (
            not data.startswith(_PERSISTENT_PREFIXES)
            and data != "noop"
            and isinstance(msg_id, int)
            and label
            and not label.startswith("✓")
            and ctx.keyboard_rows
        ):
            updated_rows = [
                [_preserve_button_with_mark(b, data) for b in row] for row in ctx.keyboard_rows
            ]
            self.transport.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": {"inline_keyboard": updated_rows},
                },
                no_log=True,
            )

        if data == "noop":
            return []
        if data == "grant:revoke_all":
            self.commands.approvals.revoke_grant()
            self.commands.send_local(chat_id, t("grants.revoked", lang))
            return []
        if data.startswith("grp:"):
            return self._handle_group_allowance(chat_id, msg_id, data[4:])
        if data.startswith("priv:"):
            return self._handle_privacy(chat_id, msg_id, data[5:])
        if data == "menu:about":
            self._edit_or_send(
                chat_id,
                msg_id,
                self.commands.status_cmds.about_text(lang),
                [[{"text": t("menu.btn.back", lang), "data": "cmd:menu"}]],
            )
            return []
        if data == "onb:test":
            self.commands.send_local(chat_id, t("onboarding.test_ok", lang))
            return []
        if data == "onb:language":
            cur_mode = self.language.mode()
            cur_label = format_language_mode_label(cur_mode, lang, self.language.detected())
            self._edit_or_send(
                chat_id,
                msg_id,
                t("language.title", lang, current=cur_label),
                build_language_buttons(cur_mode, lang, back_data="cmd:menu"),
            )
            return []
        if data.startswith("cmd:"):
            name = data[4:]
            fake_msg = {
                "chat": {"id": chat_id, "type": ctx.chat_type},
                "message_id": msg_id,
                "message_thread_id": ctx.thread_id,
                "text": "/" + name,
                "_from_callback": True,
            }
            return self.commands.handle(fake_msg, "/" + name)
        if data.startswith("mode:img:"):
            return self._handle_image_mode_option(chat_id, msg_id, data[9:])
        if data == "mode:cancel":
            self.store.update_dict(
                self.store.paths.modes,
                lambda cur: {k: v for k, v in cur.items() if k != str(chat_id)},
            )
            if isinstance(msg_id, int):
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": msg_id,
                        "text": t("mode.cancelled", lang),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
            return []
        if data.startswith("set:"):
            return self._handle_settings(chat_id, msg_id, data[4:])
        if data.startswith("panel:"):
            return self._handle_panel(chat_id, msg_id, data[6:])
        if data.startswith("hb:"):
            return self._handle_heartbeat(chat_id, msg_id, data[3:])
        if data.startswith("upd:"):
            return self._handle_update(chat_id, msg_id, data[4:])
        if data == "diag:bundle":
            return self._handle_diag_bundle(chat_id)
        if data.startswith("lang:"):
            return self._handle_language_pick(chat_id, msg_id, data[5:])
        if data.startswith("tz:"):
            return self._handle_timezone_pick(chat_id, msg_id, data[3:], ctx.keyboard_rows)
        if data.startswith("voice:"):
            return self._handle_voice_toggle(chat_id, msg_id, data[6:])
        if data.startswith("verb:"):
            return self._handle_verbosity_pick(chat_id, msg_id, data[5:])
        if data == "sum:recent":
            return self._handle_summary_recent(chat_id, msg_id)
        if data.startswith("stop:"):
            self.commands.stop_flow(chat_id, data[5:] or None)
            return []
        if data.startswith("act:"):
            return self._handle_action(chat_id, msg, data)
        if data.startswith("sug:"):
            return self._handle_suggestion(chat_id, msg_id, data[4:])
        if data == "save:0":
            return self._handle_save_bookmark(chat_id, msg)
        if data.startswith(("svd:", "sv:")):
            return self._handle_saved_action(chat_id, msg_id, data)
        if data.startswith("pre:"):
            return self._handle_prompt_edit_start(chat_id, msg_id, data[4:])
        if data.startswith("prf:"):
            return self._handle_prompt_filter(chat_id, msg_id, data[4:])
        if data.startswith(("prd:", "pr:")):
            return self._handle_prompt_action(chat_id, msg_id, data)
        if data.startswith("files:"):
            return self._handle_files_page(chat_id, msg_id, data[6:])
        if data.startswith("hist:"):
            return self._handle_history_page(chat_id, msg_id, data[5:], msg=msg)
        if data.startswith("find:"):
            return self._handle_find_page(chat_id, msg_id, data[5:])
        if data.startswith("file:"):
            return self._handle_file_resend(chat_id, data[5:], msg_id=msg_id)
        if data.startswith("jump:"):
            target = _parse_non_negative_int(data[5:])
            if target is not None:
                self.commands.send_local(chat_id, "↗️", reply_to=target)
            else:
                self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        if data.startswith("undo:"):
            return self._handle_undo(chat_id, msg_id, data[5:])
        if data.startswith("img:"):
            return self._handle_photo_menu(chat_id, msg_id, data)
        if data.startswith("trn:"):
            return self._handle_transcript_action(chat_id, msg_id, data)
        if data.startswith("qm:"):
            return self._handle_quick_menu(chat_id, msg_id, data)
        if data.startswith("q:"):
            return self._handle_queue_action(chat_id, msg_id, data)
        if data.startswith("dash:"):
            return self._handle_dashboard(chat_id, msg_id, data)
        if data.startswith("topic:"):
            return self._handle_topic_action(chat_id, msg_id, data)
        if data.startswith("dig:"):
            return self._handle_digest_action(chat_id, msg_id, data)
        if data.startswith("muse:"):
            return self._handle_muse_action(chat_id, msg_id, data, thread_id=ctx.thread_id)
        if data.startswith("rem:"):
            return self._handle_reminder(chat_id, msg_id, data, msg=msg)
        if data.startswith("sch:"):
            return self._handle_schedule(chat_id, msg_id, data)
        if data.startswith("bkp:"):
            return self.commands.backup_cmds.handle_callback(chat_id, msg_id, data, lang)
        if data.startswith("appr:"):
            return self._handle_approval(chat_id, msg_id, data)
        if data.startswith("cred_done:"):
            return [
                {
                    "type": "button",
                    "button_data": data,
                    "button_label": label,
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": "",
                }
            ]
        if data.startswith(("cron_cancel:", "pick:")):
            return [
                {
                    "type": "button",
                    "button_data": data,
                    "button_label": label,
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "buttons_message_text": str(msg.get("text") or ""),
                    "text": "",
                }
            ]

        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_diag_bundle(self, chat_id: int | str) -> list[InboxItem]:
        lang = self._lang()
        bundle_path = self.commands.status_cmds.export_diag_bundle()
        caption = t("diag.bundle.sent", lang)
        send_media = self.commands.ctx.send_media_fn
        if send_media is not None:
            res = send_media(chat_id, "document", str(bundle_path), caption=caption, no_log=True)
        else:
            res = self.transport.upload_file(
                "sendDocument",
                chat_id,
                "document",
                bundle_path,
                {"caption": caption, "parse_mode": "HTML"},
                no_log=True,
            )
        if not res.get("ok"):
            err_cls = str(res.get("error_class") or classify_api_error(res).value)
            body, btns = format_user_error(
                err_cls, lang, message_safe=True, retry_data="diag:bundle"
            )
            self.commands.send_local(chat_id, body, buttons=btns)
        return []

    def _edit_or_send(
        self,
        chat_id: int | str,
        msg_id: Any,
        text: str,
        buttons: ButtonRows | None = None,
    ) -> int | None:
        if isinstance(msg_id, int) and not isinstance(msg_id, bool):
            markup = build_keyboard(
                buttons if buttons is not None else [], limits=self.config.limits
            )
            res = self.transport.call(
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
            if res.get("ok"):
                return int(msg_id)
        sent = self.commands.send_local(chat_id, text, buttons=buttons)
        result = sent.get("result") if isinstance(sent, Mapping) else None
        if isinstance(result, Mapping):
            new_mid = result.get("message_id")
            if isinstance(new_mid, int) and not isinstance(new_mid, bool):
                return int(new_mid)
        return None

    def _handle_panel(self, chat_id: int | str, msg_id: Any, tab: str) -> list[InboxItem]:
        lang = self._lang()
        if tab == "main":
            self._edit_or_send(
                chat_id, msg_id, self.commands.panel_text(), build_panel_buttons(lang)
            )
            return []
        if tab == "status":
            self._edit_or_send(
                chat_id,
                msg_id,
                self.commands.status_text(),
                [
                    [
                        {"text": t("status.btn.refresh", lang), "data": "panel:status"},
                        {"text": t("panel.btn.back", lang), "data": "panel:main"},
                    ]
                ],
            )
            return []
        if tab == "settings":
            cur = self.store.get_settings()
            det = self.language.detected()
            self._edit_or_send(
                chat_id,
                msg_id,
                render_settings_text(cur, lang, section="main", detected_lang=det),
                build_settings_buttons(cur, lang, detected_lang=det, section="main"),
            )
            return []
        if tab == "grants":
            now = time.time()
            grants = self.approvals.list_grants(now)
            settings = self.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
            if not grants:
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("panel.grants.empty", lang),
                    [[{"text": t("panel.btn.back", lang), "data": "panel:main"}]],
                )
                return []
            grant_lines: list[str] = []
            for digest, rec in sorted(
                grants.items(),
                key=lambda pair: (
                    str(pair[1].get("scope_label") or pair[1].get("category") or pair[0]),
                    pair[0],
                ),
            ):
                label = str(rec.get("scope_label") or rec.get("category") or digest)
                exp_ts = float(rec.get("expires_at") or now)
                exp_hhmm = bidi_ltr(format_local_time(exp_ts, zone, "%H:%M"))
                grant_lines.append(f"• {bidi_ltr(html.escape(label))} → {exp_hhmm}")
            lines = "\n".join(grant_lines)
            self._edit_or_send(
                chat_id,
                msg_id,
                t("panel.grants.title", lang, lines=lines),
                [
                    [{"text": t("panel.grants.btn.revoke", lang), "data": "panel:grants_revoke"}],
                    [{"text": t("panel.btn.back", lang), "data": "panel:main"}],
                ],
            )
            return []
        if tab == "grants_revoke":
            self._edit_or_send(
                chat_id,
                msg_id,
                t("panel.grants.confirm", lang),
                [
                    [
                        {
                            "text": t("panel.grants.btn.yes", lang),
                            "data": "panel:grants_revoke_confirm",
                        },
                        {"text": t("panel.grants.btn.no", lang), "data": "panel:grants"},
                    ]
                ],
            )
            return []
        if tab == "grants_revoke_confirm":
            self.approvals.revoke_grant()
            self._edit_or_send(
                chat_id,
                msg_id,
                t("panel.grants.revoked", lang),
                [[{"text": t("panel.btn.back", lang), "data": "panel:main"}]],
            )
            return []
        if tab == "diag":
            self._edit_or_send(
                chat_id,
                msg_id,
                self.commands.diag_text(),
                [
                    [
                        {"text": t("diag.btn.refresh", lang), "data": "panel:diag"},
                        {"text": t("diag.btn.bundle", lang), "data": "diag:bundle"},
                    ],
                    [{"text": t("panel.btn.back", lang), "data": "panel:main"}],
                ],
            )
            return []
        if tab == "doctor":
            self._edit_or_send(
                chat_id,
                msg_id,
                self.commands.doctor_text(),
                [[{"text": t("panel.btn.back", lang), "data": "panel:main"}]],
            )
            return []
        if tab == "heartbeat":
            return self._handle_heartbeat(chat_id, msg_id, "refresh")
        if tab == "groups":
            return self._render_groups_tab(chat_id, msg_id)
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _render_groups_tab(self, chat_id: int | str, msg_id: Any) -> list[InboxItem]:
        lang = self._lang()
        now = time.time()
        groups = self.store.list_allowed_groups(now)
        settings = self.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
        if not groups:
            self._edit_or_send(
                chat_id,
                msg_id,
                t("panel.groups.empty", lang),
                [[{"text": t("panel.btn.back", lang), "data": "panel:main"}]],
            )
            return []
        lines: list[str] = []
        rows: ButtonRows = []
        for gid, rec in sorted(groups.items()):
            title = str(rec.get("title") or "").strip()
            gid_safe = html.escape(gid)
            display_line = (
                f"{html.escape(title[:20])} ({bidi_ltr(gid_safe)})" if title else bidi_ltr(gid_safe)
            )
            btn_label = f"{title[:18]} ({bidi_ltr(gid)})" if title else bidi_ltr(gid)
            exp = float(rec.get("expires_at") or now)
            inv_ids = rec.get("invoked_message_ids")
            inv_count = len(inv_ids) if isinstance(inv_ids, list) else 0
            lines.append(
                f"• {display_line} → "
                f"{bidi_ltr(format_local_time(exp, zone, '%H:%M'))} "
                f"({bidi_ltr(str(inv_count))})"
            )
            if len(f"grp:rev:{gid}".encode()) <= self.config.limits.callback_data_limit:
                rows.append(
                    [
                        {
                            "text": t("panel.groups.btn.revoke_one", lang, label=btn_label[:32]),
                            "data": f"grp:rev:{gid}",
                        }
                    ]
                )
        rows.append([{"text": t("panel.groups.btn.revoke_all", lang), "data": "grp:rev_all"}])
        rows.append([{"text": t("panel.btn.back", lang), "data": "panel:main"}])
        self._edit_or_send(
            chat_id,
            msg_id,
            t("panel.groups.title", lang, lines="\n".join(lines)),
            rows,
        )
        return []

    def _handle_group_allowance(
        self, chat_id: int | str, msg_id: Any, tail: str
    ) -> list[InboxItem]:
        lang = self._lang()
        if tail == "rev_all":
            count = self.store.revoke_all_groups()
            self.commands.send_local(
                chat_id, t("panel.groups.revoked_all", lang, count=bidi_ltr(str(count)))
            )
            return self._render_groups_tab(chat_id, msg_id)
        if tail.startswith("rev:"):
            gid = tail[4:].strip()
            if gid and gid.lstrip("-").isdigit() and len(gid) <= 32:
                self.store.revoke_chat(gid)
                self.commands.send_local(
                    chat_id,
                    t("panel.groups.revoked_one", lang, chat_id=bidi_ltr(html.escape(gid))),
                )
                return self._render_groups_tab(chat_id, msg_id)
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_heartbeat(self, chat_id: int | str, msg_id: Any, action: str) -> list[InboxItem]:
        lang = self._lang()
        hb = self.commands.status_cmds._heartbeat_svc()
        if action == "on":
            hb.set_enabled(True)
        elif action == "off":
            hb.set_enabled(False)
        elif action == "reset_routine":
            self._edit_or_send(
                chat_id,
                msg_id,
                t("hb.btn.reset_routine", lang),
                [
                    [
                        {
                            "text": t("hb.btn.reset_confirm", lang),
                            "data": "hb:reset_routine_confirm",
                        },
                        {"text": t("panel.grants.btn.no", lang), "data": "hb:refresh"},
                    ]
                ],
            )
            return []
        elif action == "reset_routine_confirm":
            hb.reset_learned_routine()
            self.commands.send_local(chat_id, t("hb.routine.reset", lang))
        elif action != "refresh":
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        settings = self.store.get_settings()
        self._edit_or_send(
            chat_id,
            msg_id,
            hb.render_report(lang),
            build_heartbeat_buttons(
                bool(settings.get("heartbeat_enabled", False)),
                bool(settings.get("learned_routine_enabled", False)),
                lang,
            ),
        )
        return []

    def _handle_update(self, chat_id: int | str, msg_id: Any, tail: str) -> list[InboxItem]:
        lang = self._lang()
        if tail == "cancel":
            self._edit_or_send(chat_id, msg_id, t("update.cancelled", lang), [])
            return []
        if tail.startswith("dismiss:"):
            self._edit_or_send(chat_id, msg_id, t("update.dismissed", lang), [])
            return []
        updater = self.commands.updater
        if updater is None:
            raw_err = "updater unavailable"
            self.commands.send_local(
                chat_id,
                t(
                    "update.check_failed",
                    lang,
                    explanation=explain_error(raw_err, lang, service="github"),
                    error=bidi_ltr(html.escape(clean_error_detail(raw_err))),
                ),
            )
            return []
        if tail.startswith("apply:"):
            tag = tail[6:].strip()
            if not tag:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            res = updater.check_for_update(source="manual")
            if not res.ok:
                raw_err = res.error or "error"
                _, owner_tz, _ = resolve_owner_timezone(
                    self.store.get_settings(), self.config.timezone
                )
                self.commands.send_local(
                    chat_id,
                    t(
                        "update.check_failed",
                        lang,
                        explanation=explain_error(
                            raw_err, lang, service="github", tz_name=owner_tz or None
                        ),
                        error=bidi_ltr(html.escape(clean_error_detail(raw_err) or "error")),
                    ),
                )
                return []
            if not res.update_available:
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t(
                        "update.up_to_date",
                        lang,
                        current=bidi_ltr(html.escape(res.current_version)),
                        latest=bidi_ltr(html.escape(res.latest_version or res.current_version)),
                    ),
                    [],
                )
                return []
            if not res.signed:
                reason = bidi_ltr(html.escape(res.signature_error or "unsigned release"))
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("update.unsigned_refused", lang, reason=reason),
                    [],
                )
                return []
            target_tag = res.latest_tag or tag
            token = updater.create_confirmation(res, chat_id=chat_id, message_id=None)
            delivered_mid = self._edit_or_send(
                chat_id,
                msg_id,
                format_update_available_text(res, lang, confirm_step=True),
                build_update_buttons(target_tag, lang, confirm_step=True, confirm_token=token),
            )
            if delivered_mid is not None:
                updater.bind_confirmation_message(token, delivered_mid)
            else:
                updater.discard_confirmation(token)
            return []
        if tail.startswith("c:"):
            token = tail[2:].strip()
            bound_mid = int(msg_id) if isinstance(msg_id, int) else None
            conf = updater.consume_confirmation(token, chat_id=chat_id, message_id=bound_mid)
            if conf is None:
                self.commands.send_local(
                    chat_id,
                    t("update.confirm_expired", lang, cmd=bidi_ltr("/update apply")),
                )
                return []
            tag = str(conf.get("tag") or "")
            expected_sha = str(conf.get("commit_sha") or "")
            expected_digest = str(conf.get("sha256_digest") or "")
            self._edit_or_send(
                chat_id,
                msg_id,
                t("update.applying", lang, tag=bidi_ltr(html.escape(tag))),
                [],
            )

            def _run_apply() -> None:
                outcome = updater.apply_update(
                    tag,
                    auto=False,
                    expected_sha=expected_sha,
                    expected_digest=expected_digest,
                )
                _, owner_tz, _ = resolve_owner_timezone(
                    self.store.get_settings(), self.config.timezone
                )
                self.commands.send_local(
                    chat_id,
                    format_update_outcome(outcome, lang, auto=False, tz_name=owner_tz or None),
                )

            if self.config.sync_bg:
                _run_apply()
            else:
                threading.Thread(target=_run_apply, name="tg-update-apply", daemon=True).start()
            return []
        if tail.startswith("confirm:"):
            self.commands.send_local(
                chat_id,
                t("update.confirm_expired", lang, cmd=bidi_ltr("/update apply")),
            )
            return []

        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_settings(self, chat_id: int | str, msg_id: Any, key: str) -> list[InboxItem]:
        if key == "close":
            if isinstance(msg_id, int):
                self.transport.call("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
            return []
        current = self.store.get_settings()
        lang = self._lang()
        section_for_key: dict[str, str] = {
            "voice_lock": "conversation",
            "timer": "display",
            "stream": "display",
            "rich": "display",
            "actions": "display",
            "suggest": "display",
            "quiet": "notifications",
            "notify_answers": "notifications",
            "notify_approvals": "notifications",
            "notify_reminders": "notifications",
            "reminder_quiet_hours": "notifications",
            "notify_bg_tasks": "notifications",
            "notify_digest": "notifications",
            "effects": "notifications",
            "auto_update": "system",
            "auto_apply": "system",
            "auto_topic": "system",
            "backup_enabled": "system",
            "wake_notice": "advanced",
            "ephemeral": "advanced",
        }

        if key.startswith("sec:"):
            target_sec = key[4:]
            if target_sec not in SETTINGS_SECTIONS:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            det = self.language.detected()
            self._edit_or_send(
                chat_id,
                msg_id,
                render_settings_text(current, lang, section=target_sec, detected_lang=det),
                build_settings_buttons(current, lang, detected_lang=det, section=target_sec),
            )
            return []

        if key.startswith("pick:"):
            pick_kind = key[5:]
            if pick_kind == "language":
                cur_mode = self.language.mode()
                cur_label = format_language_mode_label(cur_mode, lang, self.language.detected())
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("language.title", lang, current=cur_label),
                    build_language_buttons(cur_mode, lang, back_data="set:sec:conversation"),
                )
                return []
            if pick_kind == "length":
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("settings.pick.length.title", lang),
                    build_length_picker_buttons(str(current.get("length", "normal")), lang),
                )
                return []
            if pick_kind == "verbosity":
                cur_verb = normalize_status_verbosity(
                    current.get("status_verbosity", DEFAULT_STATUS_VERBOSITY)
                )
                cur_label = t(f"settings.verbosity.{cur_verb}", lang)
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("verbose.title", lang, current=cur_label),
                    build_verbosity_buttons(cur_verb, lang, back_data="set:sec:display"),
                )
                return []
            if pick_kind == "interval":
                cur_h = normalize_update_check_interval_hours(
                    current.get("update_check_interval_hours")
                )
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("settings.pick.interval.title", lang),
                    build_interval_picker_buttons(cur_h, lang),
                )
                return []
            if pick_kind == "timezone":
                now = time.time()
                zone, cur_tz, _ = resolve_owner_timezone(current, self.config.timezone)
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t(
                        "tz.picker_title",
                        lang,
                        tz=bidi_ltr(html.escape(cur_tz)),
                        local_time=bidi_ltr(format_local_time(now, zone, "%Y-%m-%d %H:%M")),
                    ),
                    build_timezone_buttons(cur_tz, lang, back_data="set:sec:system"),
                )
                return []
            if pick_kind == "voice_reply_mode":
                if is_voice_locked(current):
                    self.commands.send_local(chat_id, t("voice.reply_locked", lang))
                    return []
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t("settings.pick.voice_reply.title", lang),
                    build_voice_reply_picker_buttons(
                        resolve_voice_reply_mode(current, chat_id, owner_id=self.config.owner_id),
                        lang,
                    ),
                )
                return []
            if pick_kind in ("quiet_from", "quiet_to"):
                which = "from" if pick_kind == "quiet_from" else "to"
                default_t = DEFAULT_QUIET_FROM if which == "from" else DEFAULT_QUIET_TO
                cur_t = str(current.get(pick_kind) or default_t)
                self._edit_or_send(
                    chat_id,
                    msg_id,
                    t(f"settings.pick.{pick_kind}.title", lang),
                    build_quiet_time_picker_buttons(which, cur_t, lang),
                )
                return []
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        if key.startswith("val:"):
            parts = key.split(":", 2)
            if len(parts) != 3:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            _, field_name, raw_val = parts
            target_sec = "main"
            if field_name == "length" and raw_val in LENGTH_CHOICES:
                updated = self.store.update_settings({"length": raw_val})
                target_sec = "conversation"
            elif field_name == "voice_reply_mode" and raw_val in VOICE_REPLY_MODES:
                if raw_val != "off" and is_voice_locked(current):
                    self.commands.send_local(chat_id, t("voice.reply_locked", lang))
                    return []
                updated = self.store.set_voice_reply_mode(raw_val)
                target_sec = "conversation"
            elif field_name == "interval" and raw_val.isdigit():
                hrs = int(raw_val)
                if hrs not in UPDATE_CHECK_INTERVAL_CHOICES:
                    self.commands.send_local(chat_id, t("callback.stale", lang))
                    return []
                updated = self.store.update_settings({"update_check_interval_hours": hrs})
                target_sec = "system"
            elif field_name in ("quiet_from", "quiet_to") and raw_val in QUIET_HOUR_CHOICES:
                updated = self.store.update_settings({field_name: raw_val})
                target_sec = "notifications"
            else:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            new_lang = self._lang()
            det = self.language.detected()
            self._edit_or_send(
                chat_id,
                msg_id,
                render_settings_text(updated, new_lang, section=target_sec, detected_lang=det),
                build_settings_buttons(updated, new_lang, detected_lang=det, section=target_sec),
            )
            return []

        render_sec = section_for_key.get(key, "main")
        if key == "anim":
            # Legacy removed setting button: clean no-op re-rendering the hub.
            updated = current
        elif key == "language":
            self.language.cycle_mode()
            updated = self.store.get_settings()
        elif key == "status_verbosity":
            cur_verb = normalize_status_verbosity(
                current.get("status_verbosity", DEFAULT_STATUS_VERBOSITY)
            )
            idx = STATUS_VERBOSITY_LEVELS.index(cur_verb)
            next_verb = STATUS_VERBOSITY_LEVELS[(idx + 1) % len(STATUS_VERBOSITY_LEVELS)]
            updated = self.store.update_settings({"status_verbosity": next_verb})
        elif key == "voice_lock":
            if bool(current.get("voice_lock", True)):
                ready, reason = check_voice_delivery_ready(self.config, self.store, self.transport)
                if not ready:
                    updated = self.store.update_settings({"voice_lock": True})
                    self.commands.send_local(
                        chat_id,
                        t(
                            "voice.unlock_failed",
                            self._lang(),
                            reason=bidi_ltr(html.escape(reason)),
                        ),
                    )
                else:
                    updated = self.store.update_settings({"voice_lock": False})
            else:
                updated = self.store.update_settings({"voice_lock": True})
        elif key == "length":
            cur_val = str(current.get("length", "normal"))
            idx = LENGTH_CHOICES.index(cur_val) if cur_val in LENGTH_CHOICES else 1
            updated = self.store.update_settings(
                {"length": LENGTH_CHOICES[(idx + 1) % len(LENGTH_CHOICES)]}
            )
        elif key in ("auto_update", "auto_apply"):
            cur_bool = normalize_bool_setting(current.get(key), False)
            updated = self.store.update_settings({key: not cur_bool})
        elif key == "backup_enabled":
            if is_backup_env_disabled():
                updated = current
            else:
                cur_bkp = self.commands.backup.get_config()
                self.store.update_backup_settings({"enabled": not bool(cur_bkp["enabled"])})
                updated = self.store.get_settings()
        elif key == "update_check_interval_hours":
            cur_h = normalize_update_check_interval_hours(
                current.get("update_check_interval_hours")
            )
            if cur_h in UPDATE_CHECK_INTERVAL_CHOICES:
                idx = UPDATE_CHECK_INTERVAL_CHOICES.index(cur_h)
                next_h = UPDATE_CHECK_INTERVAL_CHOICES[
                    (idx + 1) % len(UPDATE_CHECK_INTERVAL_CHOICES)
                ]
            else:
                next_h = UPDATE_CHECK_INTERVAL_CHOICES[0]
            updated = self.store.update_settings({"update_check_interval_hours": next_h})
        elif key in current and isinstance(current[key], bool):
            updated = self.store.update_settings({key: not current[key]})
        else:
            updated = current

        new_lang = self._lang()
        det = self.language.detected()
        if isinstance(msg_id, int):
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": render_settings_text(
                        updated, new_lang, section=render_sec, detected_lang=det
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        build_settings_buttons(
                            updated,
                            new_lang,
                            detected_lang=det,
                            section=render_sec,
                        )
                    ),
                },
                no_log=True,
            )
        return []

    def _handle_language_pick(
        self, chat_id: int | str, msg_id: Any, choice: str
    ) -> list[InboxItem]:
        if choice not in LANGUAGE_MODES:
            self.commands.send_local(chat_id, t("callback.stale", self._lang()))
            return []
        new_mode, new_lang = self.language.set_mode(choice)
        cur_label = format_language_mode_label(new_mode, new_lang, self.language.detected())
        if isinstance(msg_id, int):
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": t("language.title", new_lang, current=cur_label),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(build_language_buttons(new_mode, new_lang)),
                },
                no_log=True,
            )
        else:
            self.commands.send_local(chat_id, t("language.updated", new_lang, value=cur_label))
        return []

    def _handle_verbosity_pick(
        self, chat_id: int | str, msg_id: Any, choice: str
    ) -> list[InboxItem]:
        lang = self._lang()
        if choice not in (*STATUS_VERBOSITY_LEVELS, "off"):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        chosen = normalize_status_verbosity(choice)
        self.store.update_settings({"status_verbosity": chosen})
        cur_label = t(f"settings.verbosity.{chosen}", lang)
        if isinstance(msg_id, int):
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": t("verbose.title", lang, current=cur_label),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(build_verbosity_buttons(chosen, lang)),
                },
                no_log=True,
            )
        else:
            self.commands.send_local(chat_id, t("verbose.updated", lang, value=cur_label))
        return []

    def _handle_timezone_pick(
        self,
        chat_id: int | str,
        msg_id: Any,
        candidate: str,
        keyboard_rows: tuple[tuple[Mapping[str, Any], ...], ...],
    ) -> list[InboxItem]:
        lang = self._lang()
        tz_clean = candidate.strip()
        try:
            validate_timezone(tz_clean)
        except ValidationError:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        self.store.update_settings({"timezone": tz_clean})
        now = time.time()
        back_data: str | None = None
        for row in keyboard_rows:
            for btn in row:
                if btn.get("callback_data") == "set:sec:system":
                    back_data = "set:sec:system"
        text = t(
            "tz.picker_title",
            lang,
            tz=bidi_ltr(html.escape(tz_clean)),
            local_time=bidi_ltr(format_local_time(now, tz_clean, "%Y-%m-%d %H:%M")),
        )
        self._edit_or_send(
            chat_id, msg_id, text, build_timezone_buttons(tz_clean, lang, back_data=back_data)
        )
        return []

    def _handle_voice_toggle(self, chat_id: int | str, msg_id: Any, action: str) -> list[InboxItem]:
        lang = self._lang()
        if action == "off":
            self.store.update_settings({"voice_lock": True})
            self._edit_or_send(
                chat_id, msg_id, t("voice.locked_set", lang), build_voice_buttons(True, lang)
            )
            return []
        if action == "on":
            if is_voice_env_disabled():
                self.commands.send_local(chat_id, t("voice.locked", lang))
                return []
            ready, reason = check_voice_delivery_ready(self.config, self.store, self.transport)
            if not ready:
                self.store.update_settings({"voice_lock": True})
                self.commands.send_local(
                    chat_id,
                    t("voice.unlock_failed", lang, reason=bidi_ltr(html.escape(reason))),
                )
                return []
            updated = self.store.update_settings({"voice_lock": False})
            eff = resolve_voice_reply_mode(updated, chat_id, owner_id=self.config.owner_id)
            self._edit_or_send(
                chat_id,
                msg_id,
                t("voice.unlocked", lang),
                build_voice_buttons(False, lang, reply_mode=eff),
            )
            return []
        if action.startswith("reply:"):
            target_mode = action[6:]
            if target_mode not in VOICE_REPLY_MODES:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            if target_mode != "off" and is_voice_locked(self.store.get_settings()):
                self.commands.send_local(chat_id, t("voice.reply_locked", lang))
                return []
            updated = self.store.set_voice_reply_mode(target_mode, chat_id=chat_id)
            eff = resolve_voice_reply_mode(updated, chat_id, owner_id=self.config.owner_id)
            self._edit_or_send(
                chat_id,
                msg_id,
                t("voice.reply_set", lang, mode=t(f"voice.reply_mode.{eff}", lang)),
                build_voice_buttons(is_voice_locked(updated), lang, reply_mode=eff),
            )
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_summary_recent(self, chat_id: int | str, msg_id: Any) -> list[InboxItem]:
        lang = self._lang()
        popped: list[dict[str, Any] | None] = [None]

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get(str(chat_id))
            if isinstance(raw, Mapping):
                popped[0] = dict(raw)
            return {k: v for k, v in cur.items() if k != str(chat_id)}

        self.store.update_dict(self.store.paths.modes, _extract)
        meta = popped[0] or {}
        tid = meta.get("thread_id")
        cnt = meta.get("target_count")
        opts: dict[str, Any] = {"target": "recent"}
        if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
            opts["thread_id"] = tid
        if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 0:
            opts["message_count"] = cnt
            ack = t("summary.recent_queued_target", lang, count=format_digits(cnt, lang))
        else:
            ack = t("summary.recent_queued", lang)
        self._edit_or_send(chat_id, msg_id, ack, [])
        return [
            {
                "type": None,
                "chat_id": chat_id,
                "message_id": msg_id if isinstance(msg_id, int) else None,
                "mode": "summary",
                "mode_options": opts,
                "text": "/summary",
                "thinking": "bubble",
            }
        ]

    def _handle_files_page(self, chat_id: int | str, msg_id: Any, tail: str) -> list[InboxItem]:
        lang = self._lang()
        if tail.startswith("p:"):
            page = _parse_non_negative_int(tail[2:])
            if page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            text, buttons = self.commands.history_cmds.render_files_page(lang, page=page)
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        if tail.startswith("f:"):
            parts = tail[2:].split(":")
            if len(parts) != 3:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            qid, kind, raw_page = parts
            page = _parse_non_negative_int(raw_page)
            if page is None or kind not in ("all", "document", "photo", "video", "audio", "voice"):
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            cached = self.commands.history_cmds.lookup_files_state(qid)
            query = cached.query if cached is not None else ""
            text, buttons = self.commands.history_cmds.render_files_page(
                lang, page=page, kind=kind, query=query, qid=qid
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_history_page(
        self,
        chat_id: int | str,
        msg_id: Any,
        tail: str,
        *,
        msg: Mapping[str, Any] | None = None,
    ) -> list[InboxItem]:
        lang = self._lang()
        origin_tid = _positive_thread_id(msg.get("message_thread_id")) if msg is not None else None
        zone, _tz_name, _ = resolve_owner_timezone(self.store.get_settings(), self.config.timezone)
        if tail.startswith("p:"):
            parts = tail[2:].split(":")
            if not parts or len(parts) not in (1, 2, 4):
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            page = _parse_non_negative_int(parts[0])
            if page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            tid: int | str | None = parts[1] if len(parts) >= 2 and parts[1] else None
            role = "all"
            days = 0
            since_ts: float | None = None
            if len(parts) == 4:
                raw_role, raw_days = parts[2], parts[3]
                parsed_tok = parse_days_token(raw_days, zone)
                if raw_role not in ("all", "user", "assistant") or parsed_tok is None:
                    self.commands.send_local(chat_id, t("callback.stale", lang))
                    return []
                role = raw_role
                days, since_ts = parsed_tok
            text, buttons = self.commands.history_cmds.render_history_page(
                tid,
                lang,
                page=page,
                role=role,
                days=days,
                since_ts=since_ts,
                origin_thread_id=origin_tid,
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        if tail.startswith("f:"):
            parts = tail[2:].split(":")
            if len(parts) != 3:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            raw_tid, raw_role, raw_days = parts
            parsed_tok = parse_days_token(raw_days, zone)
            if raw_role not in ("all", "user", "assistant") or parsed_tok is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            days, since_ts = parsed_tok
            tid = raw_tid if raw_tid else None
            text, buttons = self.commands.history_cmds.render_history_page(
                tid,
                lang,
                page=0,
                role=raw_role,
                days=days,
                since_ts=since_ts,
                origin_thread_id=origin_tid,
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_find_page(self, chat_id: int | str, msg_id: Any, tail: str) -> list[InboxItem]:
        lang = self._lang()
        if tail.startswith("p:"):
            parts = tail[2:].split(":", 1)
            if len(parts) != 2:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            qid, raw_page = parts
            page = _parse_non_negative_int(raw_page)
            state = self.commands.history_cmds.lookup_find_state(qid)
            if page is None or state is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            text, buttons = self.commands.history_cmds.render_find_page(
                state.query,
                lang,
                page=page,
                qid=qid,
                role=state.role,
                days=state.days,
                since_ts=state.since_ts,
                thread_id=state.thread_id,
                origin_thread_id=state.origin_thread_id,
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        if tail.startswith("f:"):
            parts = tail[2:].split(":")
            if len(parts) != 4:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            qid, raw_role, raw_days, raw_scope = parts
            parsed_days = _parse_non_negative_int(raw_days)
            parsed_scope = _parse_non_negative_int(raw_scope)
            state = self.commands.history_cmds.lookup_find_state(qid)
            if (
                state is None
                or raw_role not in ("all", "user", "assistant")
                or parsed_days is None
                or parsed_scope is None
            ):
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            new_tid: int | None = None if parsed_scope == 0 else parsed_scope
            new_since = state.since_ts if parsed_days == state.days else None
            text, buttons = self.commands.history_cmds.render_find_page(
                state.query,
                lang,
                page=0,
                qid=qid,
                role=raw_role,
                days=parsed_days,
                since_ts=new_since,
                thread_id=new_tid,
                origin_thread_id=state.origin_thread_id,
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        if tail.startswith("v:"):
            parts = tail[2:].split(":", 1)
            if len(parts) != 2:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            qid, raw_idx = parts
            hit_idx = _parse_non_negative_int(raw_idx)
            if hit_idx is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            detail = self.commands.history_cmds.render_find_hit_detail(qid, hit_idx, lang)
            if detail is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            body, rows = detail
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if tail.startswith("sem:"):
            parts = tail[4:].split(":", 2)
            if len(parts) != 3:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            qid, raw_scope, raw_page = parts
            page = _parse_non_negative_int(raw_page)
            state = self.commands.history_cmds.lookup_find_state(qid)
            if (
                page is None
                or state is None
                or raw_scope not in ("all", "history", "saved", "files")
            ):
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            text, buttons = self.commands.history_cmds.render_semantic_find_page(
                state.query,
                lang,
                scope=raw_scope,
                page=page,
                qid=qid,
                role=state.role,
                days=state.days,
                since_ts=state.since_ts,
                thread_id=state.thread_id,
                origin_thread_id=state.origin_thread_id,
            )
            self._edit_or_send(chat_id, msg_id, text, buttons)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_action(
        self, chat_id: int | str, msg: Mapping[str, Any], data: str
    ) -> list[InboxItem]:
        parts = data.split(":", 2)
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("callback.stale", self._lang()))
            return []
        _, action, src = parts
        if action not in ("regen", "short", "long", "file", "tr", "cont", "priv"):
            self.commands.send_local(chat_id, t("callback.stale", self._lang()))
            return []
        if action == "priv":
            chat = _as_map(msg.get("chat"))
            raw_ctype = chat.get("type")
            ctype = str(raw_ctype) if isinstance(raw_ctype, str) else ""
            if ctype not in ("private", "group", "supergroup"):
                self.commands.send_local(chat_id, t("callback.stale", self._lang()))
                return []
            raw_tid = msg.get("message_thread_id")
            src_tid = (
                raw_tid
                if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0
                else None
            )
            src_mid: int | None = int(src) if src.isdigit() else None
            if src_mid is None:
                raw_mid = msg.get("message_id")
                if isinstance(raw_mid, int) and not isinstance(raw_mid, bool):
                    src_mid = raw_mid
            excerpt = str(msg.get("text") or msg.get("caption") or "")
            ok, out_items = self.commands.topic_projects.continue_in_private(
                source_chat_id=chat_id,
                source_chat_type=ctype,
                source_title=str(chat.get("title") or ""),
                source_thread_id=src_tid,
                source_message_id=src_mid,
                excerpt=excerpt,
                lang=self._lang(),
            )
            if ok and ctype in ("group", "supergroup"):
                self.commands.send_local(chat_id, t("topic.private.group_ack", self._lang()))
            return out_items
        item: InboxItem = {
            "type": "action",
            "action": action,
            "chat_id": chat_id,
            "message_id": int(src) if src.isdigit() else None,
            "answer_text": str(msg.get("text") or ""),
            "text": "",
        }
        if action == "cont":
            progress_rows = self.store.read_jsonl(self.store.paths.progress)
            item["progress"] = [r for r in progress_rows if str(r.get("task")) == src][-20:]
        return [item]

    def _handle_suggestion(self, chat_id: int | str, msg_id: Any, sid: str) -> list[InboxItem]:
        sug = self.store.read_dict(self.store.paths.suggestions)
        rec = sug.get(sid)
        if (
            isinstance(rec, Mapping)
            and rec.get("q")
            and time.time() - float(rec.get("ts", 0)) < self.config.timing.suggestion_ttl_s
        ):
            return [
                {
                    "type": None,
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": str(rec["q"]),
                    "suggested": True,
                    "thinking": "bubble",
                }
            ]
        self.commands.send_local(chat_id, t("suggestion.expired", self._lang()))
        return []

    def _handle_save_bookmark(self, chat_id: int | str, msg: Mapping[str, Any]) -> list[InboxItem]:
        entry = {
            "id": uuid.uuid4().hex[:8],
            "text": str(msg.get("text") or msg.get("caption") or ""),
            "message_id": msg.get("message_id"),
            "chat_id": chat_id,
            "ts": time.time(),
        }
        cap = self.config.limits.saved_max_items
        self.store.update_list(
            self.store.paths.saved,
            lambda cur: [*cur, entry][-cap:],
        )
        self.commands.send_local(chat_id, t("saved.added", self._lang()))
        return []

    def _handle_saved_action(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        prefix, saved_id = data.split(":", 1)
        if prefix == "svd" and saved_id == "no":
            body, rows = self.commands.history_cmds.render_saved_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{t('saved.del_cancelled', lang)}\n\n{body}", rows)
            return []

        is_delete_confirm = False
        is_ask_delete = False
        if prefix == "svd":
            if saved_id.startswith("ok:"):
                saved_id = saved_id[3:]
                is_delete_confirm = True
            elif saved_id.startswith("ask:"):
                saved_id = saved_id[4:]
                is_ask_delete = True
            else:
                # Legacy unconfirmed svd:<id> routes through confirmation prompt.
                is_ask_delete = True

        found: list[dict[str, Any] | None] = [None]

        def _mutate(cur: list[Any], *, do_delete: bool = False) -> list[Any]:
            target_idx: int | None = None
            for i, item in enumerate(cur):
                if isinstance(item, Mapping) and str(item.get("id") or "") == saved_id:
                    target_idx = i
                    break
            if target_idx is None:
                parsed = _parse_non_negative_int(saved_id)
                if parsed is not None and parsed < len(cur):
                    target_idx = parsed
            if target_idx is None:
                return cur
            entry = cur[target_idx]
            if isinstance(entry, Mapping):
                found[0] = dict(entry)
            if do_delete:
                return [item for i, item in enumerate(cur) if i != target_idx]
            return cur

        if is_ask_delete:
            saved = self.store.read_list(self.store.paths.saved)
            _mutate(saved, do_delete=False)
            rec = found[0]
            if rec is None:
                self.commands.send_local(chat_id, t("saved.missing", lang))
                return []
            raw_prev = " ".join(str(rec.get("text") or "").split())[:100]
            ok_data = f"svd:ok:{saved_id}"
            if len(ok_data.encode("utf-8")) > self.config.limits.callback_data_limit:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            self._edit_or_send(
                chat_id,
                msg_id,
                t("saved.del_confirm", lang, preview=html.escape(raw_prev or "—")),
                [
                    [
                        {"text": t("saved.del_btn_yes", lang), "data": ok_data, "style": "danger"},
                        {"text": t("saved.del_btn_no", lang), "data": "svd:no"},
                    ]
                ],
            )
            return []

        if is_delete_confirm:
            self.store.update_list(self.store.paths.saved, lambda cur: _mutate(cur, do_delete=True))
            notice = t("saved.deleted" if found[0] is not None else "saved.missing", lang)
            body, rows = self.commands.history_cmds.render_saved_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{notice}\n\n{body}", rows)
            return []

        saved = self.store.read_list(self.store.paths.saved)
        _mutate(saved, do_delete=False)
        rec = found[0]
        if rec is None:
            self.commands.send_local(chat_id, t("saved.missing", lang))
            return []
        if rec.get("message_id"):
            self.transport.call(
                "copyMessage",
                {
                    "chat_id": chat_id,
                    "from_chat_id": rec.get("chat_id", chat_id),
                    "message_id": rec["message_id"],
                },
            )
        else:
            self.commands.send_local(
                chat_id,
                html.escape(str(rec.get("text") or "")),
                buttons=[
                    [
                        {"text": t("muse.btn.to_note", lang), "data": f"muse:svnote:{saved_id}"},
                        {"text": t("muse.btn.to_space", lang), "data": f"muse:svspace:{saved_id}"},
                    ]
                ],
            )
        return []

    def _handle_prompt_action(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        prefix, raw_tail = data.split(":", 1)
        if prefix == "prd" and raw_tail == "no":
            body, rows = self.commands.history_cmds.render_prompts_view(lang)
            self._edit_or_send(
                chat_id, msg_id, f"{t('prompts.del_cancelled', lang)}\n\n{body}", rows
            )
            return []

        is_ask_delete = False
        is_delete_confirm = False
        raw_idx = raw_tail
        if prefix == "prd":
            if raw_tail.startswith("ok:"):
                raw_idx = raw_tail[3:]
                is_delete_confirm = True
            elif raw_tail.startswith("ask:"):
                raw_idx = raw_tail[4:]
                is_ask_delete = True
            else:
                is_ask_delete = True

        idx = _parse_non_negative_int(raw_idx)
        if idx is None:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        if is_ask_delete:
            prompts = self.store.read_list(self.store.paths.prompts)
            if idx >= len(prompts) or not isinstance(prompts[idx], Mapping):
                self.commands.send_local(chat_id, t("prompts.missing", lang))
                return []
            name_safe = html.escape(str(prompts[idx].get("name") or ""))
            self._edit_or_send(
                chat_id,
                msg_id,
                t("prompts.del_confirm", lang, name=name_safe),
                [
                    [
                        {
                            "text": t("prompts.del_btn_yes", lang),
                            "data": f"prd:ok:{idx}",
                            "style": "danger",
                        },
                        {"text": t("prompts.del_btn_no", lang), "data": "prd:no"},
                    ]
                ],
            )
            return []

        if is_delete_confirm:
            deleted = [False]

            def _drop(cur: list[Any]) -> list[Any]:
                if idx < len(cur):
                    deleted[0] = True
                    return [item for i, item in enumerate(cur) if i != idx]
                return cur

            self.store.update_list(self.store.paths.prompts, _drop)
            notice = t("prompts.deleted" if deleted[0] else "prompts.missing", lang)
            body, rows = self.commands.history_cmds.render_prompts_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{notice}\n\n{body}", rows)
            return []

        prompts = self.store.read_list(self.store.paths.prompts)
        if idx < len(prompts) and isinstance(prompts[idx], Mapping):
            rec = prompts[idx]
            return [
                {
                    "type": None,
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": str(rec.get("text") or ""),
                    "template": str(rec.get("name") or ""),
                    "thinking": "bubble",
                }
            ]
        self.commands.send_local(chat_id, t("prompts.missing", lang))
        return []

    def _handle_file_resend(
        self, chat_id: int | str, raw_idx: str, *, msg_id: Any = None
    ) -> list[InboxItem]:
        lang = self._lang()
        if raw_idx.startswith("info:"):
            info_idx = _parse_non_negative_int(raw_idx[5:])
            if info_idx is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            detail = self.commands.history_cmds.render_file_detail(info_idx, lang)
            if detail is None:
                self.commands.send_local(chat_id, t("files.missing", lang))
                return []
            body, rows = detail
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        idx = _parse_non_negative_int(raw_idx)
        files = self.store.read_jsonl(self.store.paths.sent_files, limit=200)
        rev = list(reversed(files))
        if idx is None or idx >= len(rev):
            self.commands.send_local(chat_id, t("files.missing", lang))
            return []
        rec = rev[idx]
        kind = str(rec.get("kind") or "document")
        if kind == "voice" and is_voice_locked(self.store.get_settings()):
            self.commands.send_local(chat_id, t("voice.locked", lang))
            return []
        method = {
            "photo": "sendPhoto",
            "video": "sendVideo",
            "animation": "sendAnimation",
            "audio": "sendAudio",
            "voice": "sendVoice",
            "video_note": "sendVideoNote",
        }.get(kind, "sendDocument")
        key = {
            "sendPhoto": "photo",
            "sendVideo": "video",
            "sendAnimation": "animation",
            "sendAudio": "audio",
            "sendVoice": "voice",
            "sendVideoNote": "video_note",
        }.get(method, "document")
        res = self.transport.call(method, {"chat_id": chat_id, key: rec["file_id"]})
        if not res.get("ok"):
            err_cls = str(res.get("error_class") or classify_api_error(res).value)
            body, btns = format_user_error(
                err_cls, lang, message_safe=True, retry_data=f"file:{idx}"
            )
            self.commands.send_local(chat_id, body, buttons=btns)
        return []

    def _handle_undo(self, chat_id: int | str, msg_id: Any, raw_mid: str) -> list[InboxItem]:
        lang = self._lang()
        mid = _parse_non_negative_int(raw_mid)
        if isinstance(msg_id, int):
            self.transport.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
        if mid is None:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        if mid > 0:
            self.transport.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
            self.store.append_jsonl_locked(
                self.store.paths.history,
                [
                    {
                        "ts": time.time(),
                        "role": "marker",
                        "text": f"[undo {mid}]",
                        "chat_id": chat_id,
                    }
                ],
            )
            self.commands.send_local(chat_id, t("undo.deleted", lang))
        else:
            self.commands.send_local(chat_id, t("undo.cancelled", lang))
        return []

    def _handle_photo_menu(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        parts = data.split(":", 2)
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        _, action, raw_mid = parts
        target_mid = _parse_non_negative_int(raw_mid)
        if target_mid is None or action not in ("desc", "ocr", "edit", "like", "send", "no"):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        popped: list[dict[str, Any] | None] = [None]

        def _pop(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(raw_mid)
            if isinstance(rec, Mapping):
                popped[0] = dict(rec)
            return {k: v for k, v in cur.items() if k != raw_mid}

        self.store.update_dict(self.store.paths.photo_menu, _pop)
        if action == "no":
            self._edit_or_send(chat_id, msg_id, t("photo.menu.no", lang), [])
            return []
        if action == "send":
            self._edit_or_send(chat_id, msg_id, t("photo.menu.sent", lang), [])
        elif isinstance(msg_id, int):
            self.transport.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
        rec = popped[0] or {}
        return [
            {
                "type": None,
                "chat_id": chat_id,
                "message_id": target_mid,
                "photo_file_id": rec.get("file_id"),
                "image_action": action,
                "text": "",
                "thinking": "bubble",
            }
        ]

    def _handle_reminder(
        self,
        chat_id: int | str,
        msg_id: Any,
        data: str,
        *,
        msg: Mapping[str, Any] | None = None,
    ) -> list[InboxItem]:
        lang = self._lang()
        if data == "rem:list":
            body, rows = self.commands.reminder_cmds.render_reminders_view(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []

        parts = data.split(":", 3)
        if len(parts) < 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        act = parts[1]
        snooze_preset: str | None = None
        if act == "snz" and len(parts) == 4 and parts[2] in ("10", "60", "tom"):
            snooze_preset = parts[2]
            rid = parts[3]
        elif len(parts) == 3:
            rid = parts[2]
        else:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        if act == "edit":
            target = next(
                (r for r in self.reminders.list_pending() if str(r.get("id")) == rid),
                None,
            )
            if target is None:
                self.commands.send_local(chat_id, t("reminder.edit.not_found", lang))
                return []
            prompt_text = t(
                "reminder.edit.prompt",
                lang,
                text=html.escape(str(target.get("text") or "")[:120]),
            )
            prompt_res = self.transport.call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": prompt_text,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        [[{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}]]
                    ),
                },
                no_log=True,
            )
            raw_result = prompt_res.get("result")
            prompt_mid = (
                raw_result.get("message_id")
                if isinstance(raw_result, Mapping) and isinstance(raw_result.get("message_id"), int)
                else None
            )
            self.store.update_dict(
                self.store.paths.modes,
                lambda cur: {
                    **cur,
                    str(chat_id): {
                        "mode": "rem_edit",
                        "rid": rid,
                        "prompt_id": prompt_mid,
                        "ts": time.time(),
                    },
                },
            )
            return []

        if act == "snz_menu":
            target = next(
                (r for r in self.reminders.list_pending() if str(r.get("id")) == rid),
                None,
            )
            if target is None:
                self.commands.send_local(chat_id, t("reminder.edit.not_found", lang))
                return []
            pick_rows: ButtonRows = [
                [
                    {"text": t("reminder.btn.snooze_10", lang), "data": f"rem:snz:10:{rid}"},
                    {"text": t("reminder.btn.snooze_60", lang), "data": f"rem:snz:60:{rid}"},
                ],
                [
                    {"text": t("reminder.btn.snooze_tom", lang), "data": f"rem:snz:tom:{rid}"},
                    {"text": t("reminder.btn.back", lang), "data": "rem:list"},
                ],
            ]
            self._edit_or_send(
                chat_id,
                msg_id,
                t(
                    "reminder.snooze.pick",
                    lang,
                    text=html.escape(str(target.get("text") or "")[:120]),
                ),
                pick_rows,
            )
            return []

        if act not in ("done", "snz", "del", "close"):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        now_ts = time.time()
        affected = self.reminders.apply_action(act, rid, now=now_ts, snooze_preset=snooze_preset)
        if not isinstance(msg_id, int):
            return []
        if affected is None:
            self.transport.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )
            return []

        if act == "del" and msg is not None:
            markup = _as_map(msg.get("reply_markup"))
            if "rem:edit:" in str(markup.get("inline_keyboard") or ""):
                body, rows = self.commands.reminder_cmds.render_reminders_view(lang)
                self._edit_or_send(chat_id, msg_id, body, rows)
                return []

        rem_body = html.escape(str(affected.get("text") or ""))
        if act == "snz" and snooze_preset in ("10", "60", "tom"):
            settings = self.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
            when = format_reminder_when(float(affected["ts"]), now_ts, zone, lang)
            status_text = t(f"reminder.status.snz_{snooze_preset}", lang, when=when)
        elif act == "done" and affected.get("recurrence") in VALID_RECURRENCES:
            settings = self.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
            when = format_reminder_when(float(affected["ts"]), now_ts, zone, lang)
            status_text = t("reminder.status.done_next", lang, when=when)
        else:
            status_text = t(f"reminder.status.{act}", lang)
        self.transport.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "text": f"{status_text}\n<i>{rem_body}</i>",
                "parse_mode": "HTML",
                "reply_markup": build_keyboard([]),
            },
            no_log=True,
        )
        return []

    def _handle_schedule(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        scheduler = self.commands.scheduler
        if data == "sch:list":
            body, rows = scheduler.render_list_view(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        parts = data.split(":", 3)
        if len(parts) < 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        act = parts[1]
        if act == "snz" and len(parts) == 4 and parts[2] in ("15", "60", "tom"):
            preset, jid = parts[2], parts[3]
            updated = scheduler.snooze(jid, preset)
            if updated is None:
                self.commands.send_local(chat_id, t("schedule.not_found", lang))
                return []
            body, rows = scheduler.render_list_view(lang)
            settings = self.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
            when = format_reminder_when(float(updated["next_ts"]), time.time(), zone, lang)
            self._edit_or_send(
                chat_id, msg_id, f"{t('schedule.snoozed', lang, when=when)}\n\n{body}", rows
            )
            return []
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        jid = parts[2]
        if act == "pause":
            if scheduler.toggle_pause(jid) is None:
                self.commands.send_local(chat_id, t("schedule.not_found", lang))
                return []
            body, rows = scheduler.render_list_view(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if act == "del":
            if not scheduler.cancel(jid):
                self.commands.send_local(chat_id, t("schedule.not_found", lang))
                return []
            body, rows = scheduler.render_list_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{t('schedule.cancelled', lang)}\n\n{body}", rows)
            return []
        if act == "snz_menu":
            if not any(str(r.get("id")) == jid for r in scheduler.list_active()):
                self.commands.send_local(chat_id, t("schedule.not_found", lang))
                return []
            self._edit_or_send(
                chat_id,
                msg_id,
                t("schedule.snooze_pick", lang),
                [
                    [
                        {"text": t("schedule.btn.snz_15", lang), "data": f"sch:snz:15:{jid}"},
                        {"text": t("schedule.btn.snz_60", lang), "data": f"sch:snz:60:{jid}"},
                    ],
                    [
                        {"text": t("schedule.btn.snz_tom", lang), "data": f"sch:snz:tom:{jid}"},
                        {"text": t("schedule.btn.list", lang), "data": "sch:list"},
                    ],
                ],
            )
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_approval(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        parts = data.split(":", 2)
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("approval.expired", lang))
            return []
        _, decision, aid = parts
        if decision not in ("once", "session", "deny"):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        valid_mid = msg_id if isinstance(msg_id, int) and not isinstance(msg_id, bool) else None
        now = time.time()
        rec = self.approvals.consume(
            aid,
            decision,
            now=now,
            chat_id=chat_id,
            card_message_id=valid_mid,
        )
        if rec is None:
            # If the approval is still active and pending, this callback does not match the card.
            if self.approvals.get_pending_by_id(aid, now=now) is not None:
                self.commands.send_local(chat_id, t("approval.mismatch", lang))
                return []
            if valid_mid is not None:
                self.transport.call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": chat_id,
                        "message_id": valid_mid,
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
            self.commands.send_local(chat_id, t("approval.expired", lang))
            return []

        scope_label = html.escape(str(rec.get("scope_label") or rec.get("category") or ""))
        title_safe = html.escape(str(rec.get("title") or ""))
        if decision == "session":
            zone, _tz_name, _ = resolve_owner_timezone(
                self.store.get_settings(), self.config.timezone
            )
            until = bidi_ltr(
                format_local_time(now + self.config.timing.session_grant_ttl_s, zone, "%H:%M")
            )
            outcome_text = t(
                "approval.resolved.session",
                lang,
                until=until,
                scope=bidi_ltr(scope_label),
            )
        elif decision == "deny":
            outcome_text = t("approval.resolved.deny", lang, title=title_safe)
        else:
            outcome_text = t("approval.resolved.once", lang, title=title_safe)

        if valid_mid is not None:
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": valid_mid,
                    "text": outcome_text,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )

        self.commands.thinking.resolve_approval(
            chat_id,
            rec.get("reply_to"),
            status="denied" if decision == "deny" else "approved",
            site=str(rec.get("title") or ""),
        )
        item: InboxItem = {
            "type": "approval",
            "decision": decision,
            "title": rec["title"],
            "plan": rec["plan"],
            "category": rec["category"],
            "chat_id": chat_id,
            "message_id": rec.get("reply_to"),
            "text": "",
        }
        if rec.get("target"):
            item["target"] = str(rec["target"])
        if rec.get("action_digest"):
            item["action_digest"] = str(rec["action_digest"])
        if rec.get("amount") is not None:
            item["amount"] = rec["amount"]
        return [item]

    def _handle_privacy(self, chat_id: int | str, msg_id: Any, action: str) -> list[InboxItem]:
        """Handle `/privacy` retention cycling and confirmation-gated data purges."""
        lang = self._lang()
        valid_classes = ("history", "archive", "dead_letter", "dropped", "all")

        def _render_or_edit(text: str, buttons: ButtonRows | None = None) -> None:
            markup = build_keyboard(buttons or [], limits=self.config.limits)
            if isinstance(msg_id, int) and not isinstance(msg_id, bool):
                self.transport.call(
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
            else:
                self.commands.send_local(chat_id, text, buttons=buttons)

        if action == "refresh" or action == "cancel":
            text, buttons = render_privacy_view(self.store, self.config.timezone, lang)
            if action == "cancel":
                text = f"{t('privacy.cancelled', lang)}\n\n{text}"
            _render_or_edit(text, buttons)
            return []

        if action == "cycle":
            new_profile = next_retention_profile(self.store.get_settings())
            self.store.update_settings(new_profile)
            text, buttons = render_privacy_view(self.store, self.config.timezone, lang)
            _render_or_edit(text, buttons)
            return []

        if action.startswith("ask:"):
            cls_name = action[4:]
            if cls_name not in valid_classes:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            prompt = t("privacy.confirm_prompt", lang, label=t(f"privacy.class.{cls_name}", lang))
            confirm_buttons: ButtonRows = [
                [
                    {"text": t("privacy.btn.confirm", lang), "data": f"priv:confirm:{cls_name}"},
                    {"text": t("privacy.btn.cancel", lang), "data": "priv:cancel"},
                ]
            ]
            _render_or_edit(prompt, confirm_buttons)
            return []

        if action.startswith("confirm:"):
            cls_name = action[8:]
            if cls_name not in valid_classes:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            removed = self.store.purge_privacy_class(cls_name)
            total_removed = sum(removed.values())
            notice = t(
                "privacy.purged",
                lang,
                label=t(f"privacy.class.{cls_name}", lang),
                count=bidi_ltr(str(total_removed)),
            )
            text, buttons = render_privacy_view(self.store, self.config.timezone, lang)
            _render_or_edit(f"{notice}\n\n{text}", buttons)
            return []

        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_transcript_action(
        self, chat_id: int | str, msg_id: Any, data: str
    ) -> list[InboxItem]:
        lang = self._lang()
        parts = data.split(":", 2)
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        _, act, tid = parts
        if act not in ("sum", "reply", "save") or not tid:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        rec = self.store.read_dict(self.store.paths.transcripts).get(tid)
        now = time.time()
        if (
            not isinstance(rec, Mapping)
            or str(rec.get("chat_id", "")) != str(chat_id)
            or (now - float(rec.get("ts") or 0.0)) >= self.config.timing.transcript_ttl_s
        ):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        transcript_text = str(rec.get("text") or "").strip()
        if not transcript_text:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        if act == "save":
            entry = {
                "id": uuid.uuid4().hex[:8],
                "text": transcript_text,
                "message_id": rec.get("reply_to") or msg_id,
                "chat_id": chat_id,
                "ts": now,
            }
            cap = self.config.limits.saved_max_items
            self.store.update_list(
                self.store.paths.saved,
                lambda cur: [*cur, entry][-cap:],
            )
            self.commands.send_local(chat_id, t("saved.added", lang))
            return []

        action_name = "summarize" if act == "sum" else "reply"
        self.commands.send_local(chat_id, t(f"transcript.queued.{act}", lang), reply_to=msg_id)
        item: InboxItem = {
            "type": None if str(chat_id) == str(self.config.owner_id) else "group",
            "chat_id": chat_id,
            "message_id": msg_id if isinstance(msg_id, int) else rec.get("reply_to"),
            "text": transcript_text[:4000],
            "transcript_action": action_name,
            "thinking": "bubble",
        }
        reply_to_mid = rec.get("reply_to")
        if isinstance(reply_to_mid, int):
            item["reply_to_message_id"] = reply_to_mid
        thread_id = rec.get("thread_id")
        if isinstance(thread_id, int):
            item["message_thread_id"] = thread_id
        return [item]

    def _handle_quick_menu(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        parts = data.split(":", 2)
        if len(parts) != 3:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        _, act, raw_mid = parts
        target_mid = _parse_non_negative_int(raw_mid)
        if target_mid is None or act not in ("sum", "ext", "tr", "save", "send", "no"):
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []

        now = time.time()
        reply_ttl = self.config.timing.photo_menu_reply_ttl_s
        popped: list[dict[str, Any] | None] = [None]

        def _pop(cur: dict[str, Any]) -> dict[str, Any]:
            rec_raw = cur.get(raw_mid)
            if isinstance(rec_raw, Mapping):
                if (
                    str(rec_raw.get("chat_id", self.config.owner_id)) == str(chat_id)
                    and (now - float(rec_raw.get("ts") or 0.0)) < reply_ttl
                ):
                    popped[0] = dict(rec_raw)
                return {k: v for k, v in cur.items() if k != raw_mid}
            return cur

        self.store.update_dict(self.store.paths.quick_menu, _pop)
        if act == "no":
            self._edit_or_send(chat_id, msg_id, t("qm.no", lang), [])
            return []
        rec = popped[0]
        if rec is None:
            self._edit_or_send(chat_id, msg_id, t("callback.stale", lang), [])
            return []

        kind = str(rec.get("kind") or "")
        if act == "save":
            origin = str(rec.get("forwarded_from") or "").strip()
            if kind == "doc" and isinstance(rec.get("document"), Mapping):
                doc_name = str(rec["document"].get("file_name") or "file").strip()
                saved_text = f"📄 {doc_name}" + (f" ({origin})" if origin else "")
            else:
                fwd_body = str(rec.get("text") or "").strip()
                saved_text = fwd_body + (f"\n— {origin}" if origin and fwd_body else origin)
            entry: dict[str, Any] = {
                "id": uuid.uuid4().hex[:8],
                "text": saved_text,
                "message_id": target_mid,
                "chat_id": chat_id,
                "ts": now,
            }
            if kind == "doc" and isinstance(rec.get("document"), Mapping):
                entry["document"] = dict(rec["document"])
            cap = self.config.limits.saved_max_items
            self.store.update_list(
                self.store.paths.saved,
                lambda cur: [*cur, entry][-cap:],
            )
            self._edit_or_send(chat_id, msg_id, t("saved.added", lang), [])
            return []

        action_map = {
            "sum": "summarize",
            "ext": "extract",
            "tr": "translate",
            "send": "send",
        }
        self._edit_or_send(chat_id, msg_id, t(f"qm.queued.{act}", lang), [])
        item: InboxItem = {
            "type": None,
            "chat_id": chat_id,
            "message_id": target_mid,
            "quick_action": action_map[act],
            "text": str(rec.get("text") or "")[:4000] if kind == "fwd" else "",
            "thinking": "bubble",
        }
        if kind == "doc" and isinstance(rec.get("document"), Mapping):
            doc_raw = rec["document"]
            doc_meta: DocumentMeta = {
                "file_id": str(doc_raw.get("file_id") or ""),
                "file_name": doc_raw.get("file_name"),
                "mime_type": doc_raw.get("mime_type"),
            }
            item["document"] = doc_meta
        if rec.get("forwarded_from"):
            item["forwarded_from"] = str(rec["forwarded_from"])[:200]
        return [item]

    def _cancel_removed_queued_item(self, item: Mapping[str, Any], lang: str) -> None:
        rcid = item.get("chat_id")
        rmid = item.get("message_id")
        if rcid is None or rmid is None:
            return
        self.store.record_cancel(task_key(rcid, rmid))
        th_state = self.commands.thinking.consume_state(rcid, rmid)
        self.commands.thinking.finalize_bubble(
            rcid,
            th_state,
            outcome="cancelled",
            reason=t("status.reason.cancelled_by_owner", lang),
        )
        self.store.clear_pending(rcid, rmid)

    def _handle_queue_action(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        if data == "q:refresh":
            body, rows = self.commands.status_cmds.render_queue_view(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data.startswith("q:c:"):
            token = data[4:]
            removed = self.store.remove_queued_item(token)
            if removed is None:
                prefix = t("queue.already_drained", lang)
            else:
                self._cancel_removed_queued_item(removed, lang)
                prefix = t("queue.cancelled_one", lang)
            body, rows = self.commands.status_cmds.render_queue_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{prefix}\n\n{body}", rows)
            return []
        if data == "q:clear_ask":
            items, _overflow = self.store.list_queued_items()
            if not items:
                body, rows = self.commands.status_cmds.render_queue_view(lang)
                self._edit_or_send(chat_id, msg_id, body, rows)
                return []
            confirm_rows: ButtonRows = [
                [
                    {"text": t("queue.clear_btn_yes", lang), "data": "q:clear_ok"},
                    {"text": t("queue.clear_btn_no", lang), "data": "q:refresh"},
                ]
            ]
            self._edit_or_send(
                chat_id,
                msg_id,
                t("queue.clear_confirm", lang, count=format_digits(len(items), lang)),
                confirm_rows,
            )
            return []
        if data == "q:clear_ok":
            removed_items = self.store.clear_queued_items()
            for item in removed_items:
                self._cancel_removed_queued_item(item, lang)
            notice = t("queue.cleared_all", lang, count=format_digits(len(removed_items), lang))
            body, rows = self.commands.status_cmds.render_queue_view(lang)
            self._edit_or_send(chat_id, msg_id, f"{notice}\n\n{body}", rows)
            return []

        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_dashboard(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        if data == "dash:refresh":
            state = self.store.read_dict(self.store.paths.dashboard)
            if state.get("pinned"):
                self.commands.status_cmds.pin_or_update_dashboard(chat_id, lang)
            else:
                if isinstance(msg_id, int):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                self.commands.send_local(chat_id, t("dash.not_pinned", lang))
            return []
        if data == "dash:unpin":
            self.commands.status_cmds.unpin_dashboard(chat_id, lang)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_topic_action(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        if data == "topic:list":
            body, rows = self.commands.history_cmds.render_topics_view(chat_id, lang, page=0)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data.startswith("topic:p:"):
            page = _parse_non_negative_int(data[8:])
            if page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            body, rows = self.commands.history_cmds.render_topics_view(chat_id, lang, page=page)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        parts = data.split(":")
        if len(parts) == 3 and parts[1] == "card":
            tid = _parse_non_negative_int(parts[2])
            if tid is None or tid <= 0:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            body, rows = self.commands.topic_projects.render_project_card(chat_id, tid, lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "pin":
            tid = _parse_non_negative_int(parts[2])
            if tid is None or tid <= 0:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            self.commands.topic_projects.sync_pinned_card(chat_id, tid, lang, pin=True)
            body, rows = self.commands.topic_projects.render_project_card(chat_id, tid, lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "pinsum":
            tid = _parse_non_negative_int(parts[2])
            if tid is None or tid <= 0:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            local_sum = self.commands.topic_projects.build_local_summary(chat_id, tid, lang)
            self.commands.topic_projects.set_summary(chat_id, tid, local_sum, lang=lang, pin=True)
            body, rows = self.commands.topic_projects.render_project_card(chat_id, tid, lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "wsumm":
            tid = _parse_non_negative_int(parts[2])
            if tid is None or tid <= 0:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            self.commands.send_local(chat_id, t("topic.wsumm.queued", lang), thread_id=tid)
            return [
                {
                    "type": "topic_summary",
                    "chat_id": self.config.owner_id,
                    "message_id": None,
                    "message_thread_id": tid,
                    "text": f"Summarize topic #{tid} and save it with topic-summary",
                    "thinking": "bubble",
                }
            ]
        if len(parts) == 3 and parts[1] == "priv":
            tid = _parse_non_negative_int(parts[2])
            if tid is None or tid <= 0:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            _ok, out_items = self.commands.topic_projects.continue_in_private(
                source_chat_id=chat_id,
                source_chat_type="private",
                source_thread_id=tid,
                lang=lang,
            )
            return out_items
        if len(parts) in (3, 4) and parts[1] == "csum":
            tid = _parse_non_negative_int(parts[2])
            page = _parse_non_negative_int(parts[3]) if len(parts) == 4 else 0
            if tid is None or tid <= 0 or page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            res = self.commands.topic_projects.close_with_summary(
                chat_id, tid, lang=lang, post_handoff=True
            )
            if res.get("ok"):
                body, rows = self.commands.history_cmds.render_topics_view(chat_id, lang, page=page)
                self._edit_or_send(chat_id, msg_id, body, rows)
            else:
                self.commands.history_cmds.send_topic_api_error(chat_id, res, lang, is_create=False)
            return []
        if len(parts) in (3, 4) and parts[1] in ("close", "reopen"):
            tid = _parse_non_negative_int(parts[2])
            page = _parse_non_negative_int(parts[3]) if len(parts) == 4 else 0
            if tid is None or tid <= 0 or page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            ok = self.commands.history_cmds.close_or_reopen_topic(
                chat_id,
                tid,
                close=(parts[1] == "close"),
                lang=lang,
                notify=False,
            )
            if ok:
                body, rows = self.commands.history_cmds.render_topics_view(chat_id, lang, page=page)
                self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_digest_action(self, chat_id: int | str, msg_id: Any, data: str) -> list[InboxItem]:
        lang = self._lang()
        digest = self.commands.digest
        if data == "dig:open":
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:toggle":
            cur = bool(self.store.get_settings().get("digest_enabled", DEFAULT_DIGEST_ENABLED))
            self.store.update_settings({"digest_enabled": not cur})
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:quiet":
            cur_q = bool(
                self.store.get_settings().get("digest_quiet_hours", DEFAULT_DIGEST_QUIET_HOURS)
            )
            self.store.update_settings({"digest_quiet_hours": not cur_q})
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:time":
            cur_t = normalize_digest_time(
                self.store.get_settings().get("digest_time", DEFAULT_DIGEST_TIME)
            )
            idx = DIGEST_TIME_CHOICES.index(cur_t) if cur_t in DIGEST_TIME_CHOICES else 0
            nxt = DIGEST_TIME_CHOICES[(idx + 1) % len(DIGEST_TIME_CHOICES)]
            self.store.update_settings({"digest_time": nxt})
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:nudge":
            cur_n = normalize_digest_nudge_min(
                self.store.get_settings().get("digest_nudge_min", DEFAULT_DIGEST_NUDGE_MIN)
            )
            idx = DIGEST_NUDGE_CHOICES.index(cur_n) if cur_n in DIGEST_NUDGE_CHOICES else 0
            nxt_n = DIGEST_NUDGE_CHOICES[(idx + 1) % len(DIGEST_NUDGE_CHOICES)]
            self.store.update_settings({"digest_nudge_min": nxt_n})
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:cap":
            cur_c = normalize_digest_max_per_day(
                self.store.get_settings().get("digest_max_per_day", DEFAULT_DIGEST_MAX_PER_DAY)
            )
            idx = (
                DIGEST_MAX_PER_DAY_CHOICES.index(cur_c)
                if cur_c in DIGEST_MAX_PER_DAY_CHOICES
                else 0
            )
            nxt_c = DIGEST_MAX_PER_DAY_CHOICES[(idx + 1) % len(DIGEST_MAX_PER_DAY_CHOICES)]
            self.store.update_settings({"digest_max_per_day": nxt_c})
            body, rows = digest.render_settings_panel(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "dig:now":
            body, rows = digest.render_morning_brief(lang, preview=True)
            self.commands.send_local(chat_id, body, buttons=rows)
            return []
        if data == "dig:mute_today":
            digest.mute_today()
            self._edit_or_send(chat_id, msg_id, t("digest.muted_today", lang), [])
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _lookup_saved_record(self, saved_id: str) -> dict[str, Any] | None:
        saved = self.store.read_list(self.store.paths.saved)
        for item in saved:
            if isinstance(item, Mapping) and str(item.get("id") or "") == saved_id:
                return dict(item)
        parsed = _parse_non_negative_int(saved_id)
        if parsed is not None and parsed < len(saved) and isinstance(saved[parsed], Mapping):
            return dict(saved[parsed])
        return None

    def _handle_muse_action(
        self,
        chat_id: int | str,
        msg_id: Any,
        data: str,
        *,
        thread_id: int | None = None,
    ) -> list[InboxItem]:
        lang = self._lang()
        mc = self.commands.muse_continuity
        if data == "muse:home":
            body, rows = mc.render_home(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if data == "muse:sync":
            self.commands.send_local(chat_id, t("muse.sync.queued", lang))
            return [
                {
                    "type": "muse_sync",
                    "chat_id": self.config.owner_id,
                    "message_id": None,
                    "text": "Sync Muse spaces, goals, and artifacts using tg.py muse-sync",
                    "muse_action": {"action": "sync"},
                    "thinking": "bubble",
                }
            ]
        parts = data.split(":")
        if len(parts) == 4 and parts[1] == "tab" and parts[2] in ("spaces", "goals", "artifacts"):
            page = _parse_non_negative_int(parts[3])
            if page is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            body, rows = mc.render_tab(parts[2], lang, page=page)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "send" and parts[2]:
            notice, items = mc.send_artifact_to_telegram(
                chat_id,
                parts[2],
                lang,
                send_media_fn=self.commands.ctx.send_media_fn,
            )
            if notice:
                self.commands.send_local(chat_id, notice)
            return items
        if len(parts) == 3 and parts[1] == "thread":
            raw_tid = _parse_non_negative_int(parts[2])
            if raw_tid is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            eff_tid = raw_tid if raw_tid > 0 else thread_id
            t_name = self.commands.topic_projects.topic_name(chat_id, eff_tid) if eff_tid else ""
            body, rows = mc.render_thread_continuity(eff_tid, lang, topic_name=t_name)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "handoff":
            raw_tid = _parse_non_negative_int(parts[2])
            if raw_tid is None:
                self.commands.send_local(chat_id, t("callback.stale", lang))
                return []
            eff_tid = raw_tid if raw_tid > 0 else thread_id
            self.commands.send_local(chat_id, t("muse.thread.handoff_queued", lang))
            return [
                {
                    "type": "continue_in_app",
                    "chat_id": self.config.owner_id,
                    "message_id": None,
                    "message_thread_id": eff_tid,
                    "text": "Continue this Telegram thread in the Muse app and link it back",
                    "muse_action": {"action": "continue_in_app", "thread_id": eff_tid},
                    "thinking": "bubble",
                }
            ]
        if len(parts) == 3 and parts[1] == "sv" and parts[2]:
            rec = self._lookup_saved_record(parts[2])
            if rec is None:
                self.commands.send_local(chat_id, t("saved.missing", lang))
                return []
            preview = " ".join(str(rec.get("text") or "").split())[:100]
            body, rows = mc.build_saved_promote_prompt(parts[2], preview, lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 3 and parts[1] == "svnote" and parts[2]:
            rec = self._lookup_saved_record(parts[2])
            if rec is None:
                self.commands.send_local(chat_id, t("saved.missing", lang))
                return []
            notice, items = mc.promote_saved_to_muse(rec, parts[2], target_kind="note", lang=lang)
            self.commands.send_local(chat_id, notice)
            return items
        if len(parts) == 3 and parts[1] == "svspace" and parts[2]:
            rec = self._lookup_saved_record(parts[2])
            if rec is None:
                self.commands.send_local(chat_id, t("saved.missing", lang))
                return []
            body, rows = mc.build_saved_space_picker(parts[2], lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if len(parts) == 4 and parts[1] == "svsp" and parts[2] and parts[3]:
            rec = self._lookup_saved_record(parts[2])
            if rec is None:
                self.commands.send_local(chat_id, t("saved.missing", lang))
                return []
            notice, items = mc.promote_saved_to_muse(
                rec, parts[2], target_kind="space", space_id=parts[3], lang=lang
            )
            self.commands.send_local(chat_id, notice)
            return items
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_image_mode_option(
        self, chat_id: int | str, msg_id: Any, tail: str
    ) -> list[InboxItem]:
        lang = self._lang()
        parts = tail.split(":", 1)
        if len(parts) != 2:
            self.commands.send_local(chat_id, t("callback.stale", lang))
            return []
        ok = self.commands.mode_cmds.update_image_option(chat_id, parts[0], parts[1], msg_id, lang)
        if not ok:
            self.commands.send_local(chat_id, t("callback.stale", lang))
        return []

    def _handle_prompt_edit_start(
        self, chat_id: int | str, msg_id: Any, raw_idx: str
    ) -> list[InboxItem]:
        lang = self._lang()
        idx = _parse_non_negative_int(raw_idx)
        prompts = self.store.read_list(self.store.paths.prompts)
        if idx is None or idx >= len(prompts) or not isinstance(prompts[idx], Mapping):
            self.commands.send_local(chat_id, t("prompts.missing", lang))
            return []
        name_safe = html.escape(str(prompts[idx].get("name") or ""))
        res = self.commands.send_local(
            chat_id,
            t("prompts.edit_prompt", lang, name=name_safe),
            buttons=[[{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}]],
        )
        result = res.get("result")
        prompt_id = result.get("message_id") if isinstance(result, Mapping) else msg_id
        self.commands.mode_cmds._replace_active_mode(
            chat_id,
            "prompt_edit",
            prompt_id,
            lang,
            extra={"prompt_idx": idx},
        )
        return []

    def _handle_prompt_filter(self, chat_id: int | str, msg_id: Any, tail: str) -> list[InboxItem]:
        lang = self._lang()
        if tail == "all":
            body, rows = self.commands.history_cmds.render_prompts_view(lang)
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        if tail.startswith("f:") and tail[2:]:
            body, rows = self.commands.history_cmds.render_prompts_view(lang, folder=tail[2:])
            self._edit_or_send(chat_id, msg_id, body, rows)
            return []
        self.commands.send_local(chat_id, t("callback.stale", lang))
        return []
