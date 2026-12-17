"""Bot API 10.5 Ephemeral Messages helper (callback replies & group owner-only notices).

Scope verified against Telegram Bot API 10.5:
- Callback-triggered ephemeral replies work in any chat (except channel DMs) using
  `ephemeral_message_parameters: {"callback_query_id": ...}` (with optional
  `replace_callback_query_message: true` and optional `receiver_user_id`).
- Group owner-only ephemeral notices use `ephemeral_message_parameters: {"receiver_user_id": owner}`
  so private warnings/diagnostics stay hidden from other group members.
- Standalone private-chat notices (wake notice, permission nudge) do NOT assume ephemeral
  delivery and remain on normal auto-cleaned messages.
- SecretGuard runs before every ephemeral send/edit, non-owner receivers are refused, and
  any Telegram rejection falls back silently to standard delivery.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from telegram_bridge.config import BridgeConfig, is_ephemeral_enabled
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.presentation.html_render import strip_html
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.presentation.rich_render import rich_to_plain_text
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport


class EphemeralMessenger:
    """Owner-only, feature-flagged Bot API 10.5 ephemeral message delivery & management."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.secret_guard = secret_guard or SecretGuard()

    def is_enabled(self) -> bool:
        """Return True when ephemeral messages are enabled by both env and settings."""
        return is_ephemeral_enabled(self.store.get_settings())

    def _resolve_owner_receiver(self, receiver_user_id: int | None) -> int | None:
        if not self.config.is_owner_configured:
            return None
        target = self.config.owner_id if receiver_user_id is None else receiver_user_id
        if isinstance(target, bool) or target != self.config.owner_id:
            return None
        return int(target)

    def _contains_secret(
        self, text: str | None, rich_message: Mapping[str, Any] | None = None
    ) -> bool:
        if text and self.secret_guard.contains_secret(strip_html(text)):
            return True
        if rich_message is not None:
            plain = rich_to_plain_text(rich_message)
            if plain and self.secret_guard.contains_secret(plain):
                return True
        return False

    def send_callback_ephemeral(
        self,
        chat_id: int | str,
        callback_query_id: str,
        text: str,
        *,
        receiver_user_id: int | None = None,
        replace_callback_query_message: bool = False,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        fallback_send_fn: Callable[..., ApiResponse] | None = None,
        no_log: bool = True,
    ) -> ApiResponse:
        """Send an ephemeral reply to a callback query; fall back cleanly if unsupported."""
        if self._contains_secret(text):
            return {"ok": False, "secret_blocked": True}

        if not callback_query_id or not self.is_enabled():
            return self._fallback_send(chat_id, text, buttons, fallback_send_fn, no_log=no_log)

        params: dict[str, Any] = {"callback_query_id": str(callback_query_id)}
        if receiver_user_id is not None:
            resolved = self._resolve_owner_receiver(receiver_user_id)
            if resolved is None:
                return {"ok": False, "description": "receiver_user_id not allowed (owner-only)"}
            params["receiver_user_id"] = resolved
        if replace_callback_query_message:
            params["replace_callback_query_message"] = True

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "ephemeral_message_parameters": params,
        }
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)

        res = self.transport.call("sendMessage", payload, no_log=no_log)
        if res.get("ok"):
            return self._attach_ephemeral_id(res)
        return self._fallback_send(chat_id, text, buttons, fallback_send_fn, no_log=no_log)

    def send_group_ephemeral(
        self,
        chat_id: int | str,
        text: str,
        *,
        receiver_user_id: int | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        fallback_send_fn: Callable[..., ApiResponse] | None = None,
        no_log: bool = True,
    ) -> ApiResponse:
        """Send an owner-only ephemeral notice in a group chat; fall back cleanly on rejection."""
        if self._contains_secret(text):
            return {"ok": False, "secret_blocked": True}

        resolved = self._resolve_owner_receiver(receiver_user_id)
        if resolved is None:
            return {"ok": False, "description": "receiver_user_id not allowed (owner-only)"}

        # Ephemeral receiver notices are scoped to group/supergroup chats (negative chat_id).
        is_group = False
        try:
            is_group = not isinstance(chat_id, bool) and int(chat_id) < 0
        except (TypeError, ValueError):
            is_group = False

        if not is_group or not self.is_enabled():
            return self._fallback_send(chat_id, text, buttons, fallback_send_fn, no_log=no_log)

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "ephemeral_message_parameters": {"receiver_user_id": resolved},
        }
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)

        res = self.transport.call("sendMessage", payload, no_log=no_log)
        if res.get("ok"):
            return self._attach_ephemeral_id(res)
        return self._fallback_send(chat_id, text, buttons, fallback_send_fn, no_log=no_log)

    def edit_ephemeral(
        self,
        chat_id: int | str,
        ephemeral_message_id: int,
        text: str,
        *,
        receiver_user_id: int | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        rich_message: Mapping[str, Any] | None = None,
        no_log: bool = True,
    ) -> ApiResponse:
        """Edit an existing ephemeral message via `editEphemeralMessageText`."""
        if self._contains_secret(text, rich_message):
            return {"ok": False, "secret_blocked": True}
        resolved = self._resolve_owner_receiver(receiver_user_id)
        if resolved is None:
            return {"ok": False, "description": "receiver_user_id not allowed (owner-only)"}

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "receiver_user_id": resolved,
            "ephemeral_message_id": int(ephemeral_message_id),
        }
        if rich_message is not None:
            payload["rich_message"] = dict(rich_message)
        else:
            payload["text"] = text
            payload["parse_mode"] = "HTML"
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        return self.transport.call("editEphemeralMessageText", payload, no_log=no_log)

    def delete_ephemeral(
        self,
        chat_id: int | str,
        ephemeral_message_id: int,
        *,
        receiver_user_id: int | None = None,
    ) -> ApiResponse:
        """Delete an existing ephemeral message via `deleteEphemeralMessage`."""
        resolved = self._resolve_owner_receiver(receiver_user_id)
        if resolved is None:
            return {"ok": False, "description": "receiver_user_id not allowed (owner-only)"}
        return self.transport.call(
            "deleteEphemeralMessage",
            {
                "chat_id": chat_id,
                "receiver_user_id": resolved,
                "ephemeral_message_id": int(ephemeral_message_id),
            },
            no_log=True,
        )

    def _fallback_send(
        self,
        chat_id: int | str,
        text: str,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None,
        fallback_send_fn: Callable[..., ApiResponse] | None,
        *,
        no_log: bool,
    ) -> ApiResponse:
        if fallback_send_fn is not None:
            return fallback_send_fn(chat_id, text, buttons=buttons)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        return self.transport.call("sendMessage", payload, no_log=no_log)

    @staticmethod
    def _attach_ephemeral_id(res: ApiResponse) -> ApiResponse:
        result = res.get("result")
        if isinstance(result, dict) and isinstance(result.get("ephemeral_message_id"), int):
            return {**res, "ephemeral_message_id": int(result["ephemeral_message_id"])}
        return res
