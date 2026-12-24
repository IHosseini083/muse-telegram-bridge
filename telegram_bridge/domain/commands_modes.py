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
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import t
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
            item["text"] = args.strip()
            item["mode"] = mode
            return [item]
        return self.mode_prompt(chat_id, mode, t(f"mode.{mode}", lang))

    def _cmd_summary(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        raw_text = str(msg.get("text") or "")
        cmd = raw_text.split(None, 1)[0].split("@")[0].lower()
        if args.strip() or isinstance(msg.get("reply_to_message"), Mapping):
            item = message_to_item(msg)
            item["mode"] = "summary"
            item["text"] = args.strip() or cmd
            return [item]
        hist_rows = self.ctx.store.read_jsonl(self.ctx.store.paths.history, limit=40)
        has_recent = any(r.get("role") in ("user", "assistant") for r in hist_rows)
        rows = []
        if has_recent:
            rows.append([{"text": t("summary.btn.recent", lang), "data": "sum:recent"}])
        rows.append([{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}])
        res = self.ctx.send_local(chat_id, t("summary.prompt", lang), buttons=rows)
        result = res.get("result")
        prompt_id = result.get("message_id") if isinstance(result, dict) else None
        self._replace_active_mode(chat_id, "summary", prompt_id, lang)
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
        self, chat_id: int | str, mode: str, prompt_id: Any, lang: str
    ) -> None:
        prev: list[Any] = [None]

        def _store(cur: dict[str, Any]) -> dict[str, Any]:
            old = cur.get(str(chat_id))
            if isinstance(old, dict):
                prev[0] = old.get("prompt_id")
            return {
                **cur,
                str(chat_id): {"mode": mode, "prompt_id": prompt_id, "ts": time.time()},
            }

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

    def mode_prompt(self, chat_id: int | str, mode: str, label: str) -> list[InboxItem]:
        """Display a cancellable mode prompt (never ForceReply) with 10-minute expiry."""
        lang = self.ctx.language.resolve()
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
