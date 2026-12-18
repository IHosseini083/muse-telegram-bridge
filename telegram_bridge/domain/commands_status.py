"""Status, panel, diagnostics, and live self-test command handlers."""

from __future__ import annotations

import html
import os
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.presentation.html_render import html_split, visible_len
from telegram_bridge.presentation.i18n import (
    bidi_ltr,
    format_language_mode_label,
    t,
)
from telegram_bridge.presentation.keyboards import build_keyboard, build_menu_buttons


class StatusCommands:
    """Handles `/start`, `/menu`, `/help`, `/status`, `/panel`, `/diag`, `/test`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/start", "/menu"), group="status", handler=self._cmd_menu)
        registry.register(("/help",), group="status", handler=self._cmd_help)
        registry.register(("/status", "/panel"), group="status", handler=self._cmd_status)
        registry.register(("/diag",), group="status", handler=self._cmd_diag)
        registry.register(("/test",), group="status", handler=self._cmd_test)

    def _cmd_menu(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[dict[str, Any]]:
        self.ctx.send_local(
            chat_id,
            t("menu.greeting", lang),
            buttons=build_menu_buttons(lang),
        )
        return []

    def _cmd_help(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[dict[str, Any]]:
        self.ctx.send_local(chat_id, t("help.body", lang))
        return []

    def _cmd_status(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[dict[str, Any]]:
        self.ctx.send_local(
            chat_id,
            self.status_text(),
            buttons=[
                [
                    {"text": t("status.btn.refresh", lang), "data": "cmd:status"},
                    {"text": t("status.btn.diag", lang), "data": "cmd:diag"},
                ]
            ],
        )
        return []

    def _cmd_diag(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[dict[str, Any]]:
        self.ctx.send_local(
            chat_id,
            self.diag_text(),
            buttons=[[{"text": t("diag.btn.refresh", lang), "data": "cmd:diag"}]],
        )
        return []

    def _cmd_test(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, _lang: str
    ) -> list[dict[str, Any]]:
        if self.ctx.config.sync_bg:
            self.run_self_test(chat_id)
        else:
            threading.Thread(target=self.run_self_test, args=(chat_id,), daemon=True).start()
        return []

    def status_text(self) -> str:
        """Render localized concise bridge status summary."""
        lang = self.ctx.language.resolve()
        pending = self.ctx.store.read_pending()
        lang_label = format_language_mode_label(
            self.ctx.language.mode(), lang, self.ctx.language.detected()
        )
        bot_handle = bidi_ltr(f"@{html.escape(self.ctx.config.bot_username)}")
        return t(
            "status.body",
            lang,
            bot=bot_handle,
            pending=len(pending),
            lang_label=html.escape(lang_label),
        )

    def diag_text(self) -> str:
        """Render localized operational diagnostics (no content or secrets)."""
        lang = self.ctx.language.resolve()
        now = time.time()
        loop_age = self.ctx.store.file_age(self.ctx.store.paths.loop_heartbeat, now)
        hb_age = self.ctx.store.file_age(self.ctx.store.paths.listener_heartbeat, now)
        dropped = self.ctx.store.read_jsonl(self.ctx.store.paths.dropped)
        recent_dropped = sum(1 for d in dropped if now - float(d.get("ts", 0)) < 86400)
        inbox_n = len(self.ctx.store.read_jsonl(self.ctx.store.paths.inbox))
        pending = self.ctx.store.read_pending()
        last_err = scrub_secrets(self.ctx.get_last_error() or "—")
        return t(
            "diag.body",
            lang,
            uptime=int(now - self.ctx.start_ts) // 60,
            pid=bidi_ltr(f"PID {os.getpid()}"),
            loop_age=int(loop_age) if loop_age is not None else -1,
            hb_age=int(hb_age) if hb_age is not None else -1,
            inbox_n=inbox_n,
            pending_n=len(pending),
            dropped_n=recent_dropped,
            last_error=bidi_ltr(html.escape(last_err)),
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

        passed = sum(1 for _, ok in results if ok)
        lines = "\n".join(f"{'✅' if ok else '❌'} {bidi_ltr(name)}" for name, ok in results)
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
