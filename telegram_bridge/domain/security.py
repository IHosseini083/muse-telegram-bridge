"""Owner-only firewall, secret guard, and input validation primitives."""

from __future__ import annotations

import os
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.errors import SecurityError

# Matches Telegram bot tokens (even when ending with '-'), API keys, PEM keys,
# and English/Persian password/token assignments.
SECRET_RE: re.Pattern[str] = re.compile(
    r"("
    r"(?<![A-Za-z0-9_-])\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
    r"|\b(?:sk|rk)-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{20,}"
    r"|\b(?:sk|rk)_live_[A-Za-z0-9]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{30,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"
    r"|\bhf_[A-Za-z0-9]{20,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[A-Za-z0-9_-]{30,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?i:(?:password|passwd|pass|api[_-]?key|secret|token|"
    r"رمز[\s\u200c]*عبور|کلمه[\s\u200c]*عبور|گذرواژه|رمز|پسورد|توکن)\s*[:=：]\s*\S{4,})"
    r")"
)

_LANG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_+-]")


class OwnerFirewall:
    """Enforces the non-negotiable owner-only security invariant on all updates."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        escaped = re.escape(config.bot_username)
        self._mention_re = re.compile(rf"(?i)(?:^|[\s(/])@{escaped}(?=$|[\s.,!?:;)])")

    def extract_sender(self, update: Mapping[str, Any]) -> tuple[int | None, str | None, Any]:
        """Extract `(sender_id, update_kind, chat_id)` for firewall enforcement.

        Returns `(None, None, chat_id)` for channel posts and unsupported update types.
        Never inspects or returns message content.
        """
        for kind in (
            "message",
            "callback_query",
            "inline_query",
            "chosen_inline_result",
            "edited_message",
        ):
            obj = update.get(kind)
            if isinstance(obj, Mapping):
                from_obj = obj.get("from")
                sid = from_obj.get("id") if isinstance(from_obj, Mapping) else None
                chat_id = _extract_chat_id(obj)
                valid_sid = sid if isinstance(sid, int) and not isinstance(sid, bool) else None
                return valid_sid, kind, chat_id

        reaction = update.get("message_reaction")
        if isinstance(reaction, Mapping):
            user_obj = reaction.get("user")
            sid = user_obj.get("id") if isinstance(user_obj, Mapping) else None
            chat_id = _extract_chat_id(reaction)
            valid_sid = sid if isinstance(sid, int) and not isinstance(sid, bool) else None
            return valid_sid, "message_reaction", chat_id

        stopped = update.get("stopped_message_generation")
        if isinstance(stopped, Mapping):
            chat = stopped.get("chat")
            if isinstance(chat, Mapping):
                cid = chat.get("id")
                ctype = chat.get("type")
                if (
                    isinstance(cid, int)
                    and not isinstance(cid, bool)
                    and ctype in (None, "private")
                ):
                    return cid, "stopped_message_generation", cid
                return None, "stopped_message_generation", cid
            return None, "stopped_message_generation", None

        # Unsupported types (channel_post, edited_channel_post, my_chat_member, etc.)
        fallback_chat_id = None
        for key in (
            "channel_post",
            "edited_channel_post",
            "business_message",
            "edited_business_message",
            "my_chat_member",
            "chat_member",
            "chat_join_request",
        ):
            obj = update.get(key)
            if isinstance(obj, Mapping):
                fallback_chat_id = _extract_chat_id(obj)
                break
        return None, None, fallback_chat_id

    def is_owner(self, sender_id: Any) -> bool:
        """Return True strictly when owner_id is configured (>0) and matches sender_id."""
        if not self.config.is_owner_configured:
            return False
        return (
            isinstance(sender_id, int)
            and not isinstance(sender_id, bool)
            and sender_id == self.config.owner_id
        )

    def is_group_invoked(self, message: Mapping[str, Any]) -> bool:
        """Return True ONLY if owner explicitly mentioned the bot or replied to the bot."""
        if not self.config.is_owner_configured:
            return False
        reply_to = message.get("reply_to_message")
        if isinstance(reply_to, Mapping) and self.config.bot_id > 0:
            rt_from = reply_to.get("from")
            if isinstance(rt_from, Mapping) and rt_from.get("id") == self.config.bot_id:
                return True
        if not self.config.is_bot_username_configured:
            return False

        target_at = f"@{self.config.bot_username}".lower()
        for text_key, ent_key in (("text", "entities"), ("caption", "caption_entities")):
            text = message.get(text_key)
            if not isinstance(text, str) or not text:
                continue
            entities = message.get(ent_key)
            if isinstance(entities, list):
                for ent in entities:
                    if not isinstance(ent, Mapping):
                        continue
                    etype = ent.get("type")
                    offset = ent.get("offset")
                    length = ent.get("length")
                    if (
                        etype in ("mention", "bot_command")
                        and isinstance(offset, int)
                        and isinstance(length, int)
                        and offset >= 0
                        and length > 0
                    ):
                        segment = _slice_utf16(text, offset, length).lower()
                        if etype == "mention" and segment == target_at:
                            return True
                        if etype == "bot_command" and segment.endswith(target_at):
                            return True
            if self._mention_re.search(text):
                return True
        return False


class SecretGuard:
    """Detects accidental secrets/tokens in owner messages before queueing or logging."""

    def __init__(self, pattern: re.Pattern[str] = SECRET_RE) -> None:
        self._pattern = pattern

    def contains_secret(self, text: str | None) -> bool:
        """Return True if text matches any known secret/token/password pattern."""
        if not text:
            return False
        return bool(self._pattern.search(text))


def validate_https_url(url: str) -> str:
    """Validate that a secure-link URL is strict HTTPS with a host and no control chars."""
    candidate = (url or "").strip()
    if not candidate or any(ord(ch) < 32 or ch.isspace() for ch in candidate):
        raise SecurityError("url must be a valid https URL without whitespace")
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SecurityError("url must be https with a valid hostname")
    if parsed.username or parsed.password:
        raise SecurityError("url must not embed credentials")
    return candidate


def sanitize_code_lang(lang: str | None) -> str:
    """Sanitize syntax-highlight language name for HTML `class="language-..."` attribute."""
    cleaned = _LANG_SAFE_RE.sub("", (lang or "").strip())
    return cleaned[:32] or "text"


def sanitize_temp_filename(
    raw_name: str, default_stem: str = "answer", default_ext: str = ".md"
) -> str:
    """Produce a traversal-free filename suitable for temporary exports/attachments."""
    base = os.path.basename((raw_name or "").replace("\\", "/"))
    cleaned = re.sub(r"[^a-zA-Z0-9._\-\u0600-\u06FF]+", "-", base).strip(".-")
    if not cleaned:
        cleaned = f"{default_stem}{default_ext}"
    if "." not in cleaned:
        cleaned = f"{cleaned[:40]}{default_ext}"
    return cleaned[:64]


def _extract_chat_id(obj: Mapping[str, Any]) -> Any:
    chat = obj.get("chat")
    if isinstance(chat, Mapping) and "id" in chat:
        return chat.get("id")
    msg = obj.get("message")
    if isinstance(msg, Mapping):
        inner_chat = msg.get("chat")
        if isinstance(inner_chat, Mapping) and "id" in inner_chat:
            return inner_chat.get("id")
    return None


def _slice_utf16(text: str, offset: int, length: int) -> str:
    """Slice a Python string by Telegram UTF-16 code unit offset and length."""
    raw = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    return raw[start:end].decode("utf-16-le", errors="ignore")
