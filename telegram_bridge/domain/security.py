"""Owner-only firewall, secret guard, and input validation primitives."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig, validate_https_url
from telegram_bridge.errors import SecurityError
from telegram_bridge.logging_utils import (
    NAMED_SECRET_PATTERNS,
    OUTBOUND_CONTENT_METHODS,
    SECRET_RE,
    contains_secret,
    contains_secret_in_outbound,
    contains_secret_in_value,
    scrub_secrets,
    scrub_value,
)

__all__ = [
    "NAMED_SECRET_PATTERNS",
    "OUTBOUND_CONTENT_METHODS",
    "SECRET_RE",
    "OwnerFirewall",
    "SecretGuard",
    "sanitize_code_lang",
    "sanitize_temp_filename",
    "validate_cli_path",
    "validate_https_url",
]

_LANG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_+-]")
_ASCII_RUN_RE = re.compile(rb"[\x20-\x7e]{6,}")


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
                if isinstance(cid, int) and not isinstance(cid, bool) and ctype == "private":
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


_INBOX_CONTENT_FIELDS: tuple[str, ...] = (
    "text",
    "reply_to_text",
    "quoted_part",
    "forwarded_from",
    "answer_text",
    "buttons_message_text",
    "document",
    "reply_document",
    "contact",
    "venue",
    "location",
    "poll",
    "inline_task",
    "audio",
    "voice_media",
    "reply_voice",
    "plan",
    "title",
    "documents",
    "topic_project",
    "handoff_source",
    "muse_action",
    "mode_options",
)


class SecretGuard:
    """Central secret policy covering ingress, inbox persistence, logs, and outbound sends."""

    def __init__(self, pattern: re.Pattern[str] = SECRET_RE) -> None:
        self._pattern = pattern

    def contains_secret(self, text: str | None) -> bool:
        """Return True if text (or HTML-stripped text) matches any secret/token/password pattern."""
        return contains_secret(text, self._pattern)

    def redact_text(self, text: str) -> str:
        """Redact all canonical secret patterns from text."""
        return scrub_secrets(text)

    def contains_secret_in_value(self, value: Any) -> bool:
        """Recursively scan strings inside nested dicts, lists, tuples, and sets."""
        return contains_secret_in_value(value, self._pattern)

    def _scan_message_fields(self, msg: Mapping[str, Any]) -> bool:
        for key in ("text", "caption", "forward_sender_name"):
            val = msg.get(key)
            if isinstance(val, str) and self.contains_secret(val):
                return True
        doc = msg.get("document")
        if isinstance(doc, Mapping) and self.contains_secret_in_value(doc.get("file_name")):
            return True
        audio = msg.get("audio")
        if isinstance(audio, Mapping):
            for akey in ("file_name", "title", "performer"):
                if self.contains_secret_in_value(audio.get(akey)):
                    return True
        quote = msg.get("quote")
        if isinstance(quote, Mapping) and self.contains_secret_in_value(quote.get("text")):
            return True
        for nested_key in (
            "forward_origin",
            "forward_from",
            "forward_from_chat",
            "location",
            "venue",
            "contact",
            "poll",
        ):
            nested = msg.get(nested_key)
            if nested and self.contains_secret_in_value(nested):
                return True
        return False

    def scan_message(self, message: Mapping[str, Any]) -> bool:
        """Scan every ingress field of a Telegram message (reply, quote, forward, media, poll)."""
        if self._scan_message_fields(message):
            return True
        reply_to = message.get("reply_to_message")
        return bool(isinstance(reply_to, Mapping) and self._scan_message_fields(reply_to))

    def sanitize_inbox_item(self, item: Mapping[str, Any]) -> dict[str, Any]:
        """Defense-in-depth scrub of content fields before persisting to inbox or history."""
        out: dict[str, Any] = dict(item)
        for field in _INBOX_CONTENT_FIELDS:
            if field in out:
                out[field] = scrub_value(out[field])
        return out

    def contains_secret_in_outbound(
        self,
        method: str,
        payload: Mapping[str, Any],
        *,
        filenames: Sequence[str] = (),
    ) -> bool:
        """Return True if an outbound Telegram API call or upload filename carries a secret."""
        return contains_secret_in_outbound(
            method, payload, filenames=filenames, pattern=self._pattern
        )

    def scan_text_patterns(self, text: str | None) -> list[tuple[str, int]]:
        """Scan text for named secret patterns and return `(pattern_name, count)` pairs only."""
        if not text:
            return []
        hits: list[tuple[str, int]] = []
        for pat_name, rx in NAMED_SECRET_PATTERNS:
            count = len(rx.findall(text))
            if count > 0:
                hits.append((pat_name, count))
        if not hits and self._pattern is not SECRET_RE and self._pattern.search(text):
            hits.append(("custom_secret", len(self._pattern.findall(text))))
        return hits

    def scan_bytes_patterns(self, data: bytes) -> list[tuple[str, int]]:
        """Scan raw bytes (including ASCII runs in binary files) for named secret patterns."""
        if not data:
            return []
        if b"\x00" not in data:
            return self.scan_text_patterns(data.decode("utf-8", errors="ignore"))
        runs = [m.group(0).decode("ascii", errors="ignore") for m in _ASCII_RUN_RE.finditer(data)]
        utf8_text = data.decode("utf-8", errors="ignore")
        counts: dict[str, int] = {}
        for txt in ("\n".join(runs), utf8_text):
            if not txt:
                continue
            for pat_name, count in self.scan_text_patterns(txt):
                prev = counts.get(pat_name, 0)
                if count > prev:
                    counts[pat_name] = count
        return sorted(counts.items())


_SENSITIVE_DIR_PREFIXES: tuple[Path, ...] = (
    Path("/etc"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/var/run/secrets"),
    Path("/root/.ssh"),
    Path("/root/.gnupg"),
    Path("/root/.aws"),
    Path("/root/.kube"),
)

_SENSITIVE_HOME_DIRS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".config/gcloud",
)

_SENSITIVE_NAME_PATTERNS: tuple[str, ...] = (
    "config.local.json",
    "local_config.json",
    "local_config.toml",
    "*.local.json",
    "*.local.toml",
    "*.local.yaml",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.secret",
    ".pii-denylist*",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
    "authorized_keys",
    "known_hosts",
    "credentials.json",
    "credentials*.json",
    ".netrc",
    "shadow",
    "gshadow",
    "sudoers",
)

_SAFE_STATE_SUBDIRS: tuple[str, ...] = ("exports", "voice", "downloads")


def _is_sensitive_basename(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in _SENSITIVE_NAME_PATTERNS)


def _is_under_any(path: Path, roots: Sequence[Path]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _sensitive_dirs() -> list[Path]:
    dirs = [p.resolve(strict=False) for p in _SENSITIVE_DIR_PREFIXES]
    home = Path.home()
    for rel in _SENSITIVE_HOME_DIRS:
        dirs.append((home / rel).resolve(strict=False))
    return dirs


def validate_cli_path(
    raw_path: str | Path,
    config: BridgeConfig,
    *,
    for_write: bool = False,
    allow_outside_workspace: bool = False,
    overwrite: bool = False,
    cwd: Path | None = None,
) -> Path:
    """Fence CLI file reads/writes to allowed roots while blocking sensitive paths and symlinks."""
    text = str(raw_path)
    if not text or not text.strip() or "\x00" in text:
        raise SecurityError("invalid CLI path: empty or contains NUL byte")

    expanded = Path(os.path.expanduser(text))
    base_dir = cwd if cwd is not None else Path.cwd()
    candidate = expanded if expanded.is_absolute() else (base_dir / expanded)
    if for_write and candidate.is_symlink():
        raise SecurityError("refusing to write through a symlink target")

    resolved = candidate.resolve(strict=False)
    state_root = config.state_dir.expanduser().resolve(strict=False)
    safe_state_dirs = [(state_root / name).resolve(strict=False) for name in _SAFE_STATE_SUBDIRS]

    # Unconditional sensitive-path denylist (never bypassed by allow_outside_workspace).
    if _is_sensitive_basename(expanded.name) or _is_sensitive_basename(resolved.name):
        raise SecurityError(f"access to sensitive file denied: {resolved.name}")
    sensitive_roots = _sensitive_dirs()
    if _is_under_any(resolved, sensitive_roots):
        raise SecurityError("access to sensitive system or credential directory denied")
    if resolved.is_relative_to(state_root) and not _is_under_any(resolved, safe_state_dirs):
        raise SecurityError("access to internal bridge state file denied")

    if not allow_outside_workspace:
        if config.allowed_cli_roots:
            allowed_roots = [
                *(
                    Path(os.path.expanduser(str(r))).resolve(strict=False)
                    for r in config.allowed_cli_roots
                ),
                *safe_state_dirs,
            ]
        else:
            allowed_roots = [base_dir.resolve(strict=False), *safe_state_dirs]
        if not _is_under_any(resolved, allowed_roots):
            raise SecurityError(
                "path is outside allowed workspace roots "
                "(pass --allow-outside-workspace to override)"
            )

    if for_write and resolved.exists() and not overwrite:
        raise SecurityError("refusing to overwrite existing file (pass --overwrite to allow)")

    return resolved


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
