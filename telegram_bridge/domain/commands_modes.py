"""Mode prompts, cooperative stop/cancel, and retry command handlers."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    message_to_item,
)
from telegram_bridge.domain.prompt_library import (
    IMAGE_SIZES,
    IMAGE_STYLES,
    build_image_mode_keyboard,
    parse_image_inline_options,
)
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.presentation.keyboards import build_keyboard


class ModeCommands:
    """Handles `/image`, `/video`, `/code`, `/search`, `/summary`, `/recap`, `/cancel`, `/retry`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(
            ("/image", "/video", "/code", "/search"),
            group="modes",
            handler=self._cmd_mode,
        )
        registry.register(("/summary", "/recap"), group="modes", handler=self._cmd_summary)
        registry.register(("/cancel",), group="modes", handler=self._cmd_cancel)
        registry.register(("/retry",), group="modes", handler=self._cmd_retry)

    def _cmd_mode(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        raw_text = str(msg.get("text") or "")
        cmd = raw_text.split(None, 1)[0].split("@")[0].lower()
        mode = cmd[1:]
        if args.strip():
            item = message_to_item(msg)
            item["mode"] = mode
            if mode == "image":
                clean_prompt, opts = parse_image_inline_options(args.strip())
                item["text"] = clean_prompt or args.strip()
                if opts:
                    item["mode_options"] = opts
            elif mode == "search":
                item["text"] = args.strip()
                item["mode_options"] = {"format": "source_cards", "require_sources": True}
            elif mode == "code":
                item["text"] = args.strip()
                item["mode_options"] = {"pin_code_file": True}
            else:
                item["text"] = args.strip()
            return [item]
        return self.mode_prompt(chat_id, mode, t(f"mode.{mode}", lang))

    def _render_image_prompt_text(self, lang: str, *, style: str = "", size: str = "") -> str:
        style_disp = (
            t(f"mode.image.style.{style}", lang)
            if style in IMAGE_STYLES
            else t("mode.image.opt_none", lang)
        )
        size_disp = bidi_ltr(size) if size in IMAGE_SIZES else t("mode.image.opt_none", lang)
        return t("mode.image.prompt", lang, style=style_disp, size=size_disp)

    def _cmd_summary(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        raw_text = str(msg.get("text") or "")
        cmd = raw_text.split(None, 1)[0].split("@")[0].lower()
        reply_msg = msg.get("reply_to_message")
        if isinstance(reply_msg, Mapping):
            item = message_to_item(msg)
            item["mode"] = "summary"
            item["text"] = args.strip() or cmd
            item["mode_options"] = {
                "target": "reply",
                "target_message_id": reply_msg.get("message_id"),
            }
            return [item]
        if args.strip():
            item = message_to_item(msg)
            item["mode"] = "summary"
            item["text"] = args.strip()
            item["mode_options"] = {"target": "text"}
            return [item]
        raw_tid = msg.get("message_thread_id")
        tid = (
            raw_tid
            if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0
            else None
        )
        hist_rows = self.ctx.store.read_jsonl(self.ctx.store.paths.history, limit=40)
        msg_rows = [
            r
            for r in hist_rows
            if r.get("role") in ("user", "assistant")
            and (tid is None or str(r.get("thread")) == str(tid))
        ]
        target_count = len(msg_rows)
        rows = []
        if target_count > 0:
            rows.append([{"text": t("summary.btn.recent", lang), "data": "sum:recent"}])
            if tid is not None:
                target_desc = t(
                    "summary.target.topic",
                    lang,
                    topic=bidi_ltr(f"#{tid}"),
                    count=format_digits(target_count, lang),
                )
            else:
                target_desc = t(
                    "summary.target.recent",
                    lang,
                    count=format_digits(target_count, lang),
                )
            prompt_body = t("summary.prompt_target", lang, target=target_desc)
        else:
            prompt_body = t("summary.prompt", lang)
        rows.append([{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}])
        res = self.ctx.send_local(chat_id, prompt_body, buttons=rows)
        result = res.get("result")
        prompt_id = result.get("message_id") if isinstance(result, dict) else None
        self._replace_active_mode(
            chat_id,
            "summary",
            prompt_id,
            lang,
            extra={"thread_id": tid, "target_count": target_count},
        )
        return []

    def _cmd_cancel(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, _lang: str
    ) -> list[InboxItem]:
        self.stop_flow(chat_id, None)
        return []

    def _cmd_retry(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        hist = self.ctx.store.read_jsonl(self.ctx.store.paths.history)
        last_user = next((r for r in reversed(hist) if r.get("role") == "user"), None)
        if last_user is not None:
            return [
                {
                    "type": "action",
                    "action": "regen",
                    "chat_id": chat_id,
                    "message_id": last_user.get("message_id"),
                    "text": str(last_user.get("text") or ""),
                }
            ]
        self.ctx.send_local(chat_id, t("cmd.retry.empty", lang))
        return []

    def _replace_active_mode(
        self,
        chat_id: int | str,
        mode: str,
        prompt_id: Any,
        lang: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        prev: list[Any] = [None]

        def _store(cur: dict[str, Any]) -> dict[str, Any]:
            old = cur.get(str(chat_id))
            if isinstance(old, dict):
                prev[0] = old.get("prompt_id")
            entry: dict[str, Any] = {"mode": mode, "prompt_id": prompt_id, "ts": time.time()}
            if extra:
                entry.update(extra)
            return {**cur, str(chat_id): entry}

        self.ctx.store.update_dict(self.ctx.store.paths.modes, _store)
        old_pid = prev[0]
        if isinstance(old_pid, int) and old_pid != prompt_id:
            self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": old_pid,
                    "text": t("mode.cancelled", lang),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard([]),
                },
                no_log=True,
            )

    def update_image_option(
        self,
        chat_id: int | str,
        opt_kind: str,
        opt_val: str,
        msg_id: Any,
        lang: str,
    ) -> bool:
        """Toggle an active `/image` style or size option in `modes.json` and refresh buttons."""
        if opt_kind == "style" and opt_val not in IMAGE_STYLES:
            return False
        if opt_kind == "size" and opt_val not in IMAGE_SIZES:
            return False
        if opt_kind not in ("style", "size"):
            return False
        field = "image_style" if opt_kind == "style" else "image_size"
        chat_str = str(chat_id)
        updated: list[dict[str, Any] | None] = [None]

        def _mutate(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(chat_str)
            if not isinstance(rec, Mapping) or rec.get("mode") != "image":
                return cur
            next_rec = dict(rec)
            next_rec[field] = "" if next_rec.get(field) == opt_val else opt_val
            updated[0] = next_rec
            return {**cur, chat_str: next_rec}

        self.ctx.store.update_dict(self.ctx.store.paths.modes, _mutate)
        rec_out = updated[0]
        if rec_out is None:
            return False
        style = str(rec_out.get("image_style") or "")
        size = str(rec_out.get("image_size") or "")
        if isinstance(msg_id, int):
            self.ctx.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": self._render_image_prompt_text(lang, style=style, size=size),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        build_image_mode_keyboard(lang, style=style, size=size),
                        limits=self.ctx.config.limits,
                    ),
                },
                no_log=True,
            )
        return True

    def mode_prompt(self, chat_id: int | str, mode: str, label: str) -> list[InboxItem]:
        """Display a cancellable mode prompt (never ForceReply) with 10-minute expiry."""
        lang = self.ctx.language.resolve()
        if mode == "image":
            res = self.ctx.send_local(
                chat_id,
                self._render_image_prompt_text(lang),
                buttons=build_image_mode_keyboard(lang),
            )
            result = res.get("result")
            prompt_id = result.get("message_id") if isinstance(result, dict) else None
            self._replace_active_mode(
                chat_id,
                mode,
                prompt_id,
                lang,
                extra={"image_style": "", "image_size": ""},
            )
            return []
        res = self.ctx.send_local(
            chat_id,
            t("mode.prompt", lang, label=label),
            buttons=[[{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}]],
        )
        result = res.get("result")
        prompt_id = result.get("message_id") if isinstance(result, dict) else None
        self._replace_active_mode(chat_id, mode, prompt_id, lang)
        return []

    def expire_mode_prompts(self, now: float | None = None) -> int:
        """Auto-close unanswered mode prompts after mode_prompt_ttl_s (clean finish)."""
        current_ts = now if now is not None else time.time()
        ttl = self.ctx.config.timing.mode_prompt_ttl_s
        snapshot = self.ctx.store.read_dict(self.ctx.store.paths.modes)
        if not snapshot or all(
            isinstance(v, dict) and current_ts - float(v.get("ts", 0)) < ttl
            for v in snapshot.values()
        ):
            return 0
        expired: list[tuple[str, dict[str, Any]]] = []

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, Any] = {}
            for k, v in cur.items():
                if isinstance(v, dict) and current_ts - float(v.get("ts", 0)) < ttl:
                    live[k] = v
                elif isinstance(v, dict):
                    expired.append((k, v))
            return live

        self.ctx.store.update_dict(self.ctx.store.paths.modes, _extract)
        lang = self.ctx.language.resolve()
        for chat_str, rec in expired:
            prompt_id = rec.get("prompt_id")
            if isinstance(prompt_id, int):
                chat_target: int | str = (
                    int(chat_str) if chat_str.lstrip("-").isdigit() else chat_str
                )
                self.ctx.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_target,
                        "message_id": prompt_id,
                        "text": t("mode.expired", lang),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
        return len(expired)

    def stop_flow(self, chat_id: int | str, key: str | None) -> None:
        """Cooperative stop/cancel with clean thinking-bubble removal and honest status."""
        lang = self.ctx.language.resolve()
        pending = self.ctx.store.read_pending()
        target_key = key
        if target_key is None:
            prefix = f"{chat_id}:"
            keys = [k for k in pending if k.startswith(prefix)]
            target_key = keys[-1] if keys else None

        if not target_key:
            self.ctx.send_local(chat_id, t("stop.none", lang))
            return

        src = target_key.split(":")[-1]
        was_active = target_key in pending
        self.ctx.store.record_cancel(target_key)
        th_state = self.ctx.thinking.consume_state(chat_id, src)
        self.ctx.thinking.finalize_bubble(
            chat_id,
            th_state,
            outcome="cancelled",
            reason=t("status.reason.cancelled_by_owner", lang),
        )
        self.ctx.store.clear_pending(chat_id, src)

        if was_active:
            self.ctx.send_local(
                chat_id,
                t("stop.active", lang),
                buttons=[
                    [
                        {"text": t("stop.btn.continue", lang), "data": f"act:cont:{src}"},
                        {"text": t("stop.btn.restart", lang), "data": f"act:regen:{src}"},
                    ]
                ],
            )
        else:
            self.ctx.send_local(chat_id, t("stop.already_done", lang))
