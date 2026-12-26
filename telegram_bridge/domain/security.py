"""Owner-only firewall, secret guard, and input validation primitives."""

from __future__ import annotations

import fnmatch
import io
import math
import os
import posixpath
import re
import tokenize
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
    "CODE_FILE_EXTENSIONS",
    "NAMED_SECRET_PATTERNS",
    "OUTBOUND_CONTENT_METHODS",
    "SECRET_RE",
    "OwnerFirewall",
    "SecretGuard",
    "is_code_file",
    "sanitize_code_lang",
    "sanitize_temp_filename",
    "validate_cli_path",
    "validate_https_url",
]

CODE_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyw",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".mts",
        ".cts",
        ".rb",
        ".pl",
        ".php",
        ".ps1",
        ".bat",
        ".cmd",
        ".lua",
        ".awk",
        ".sed",
    }
)
_NON_CODE_SHEBANG_EXTS: frozenset[str] = frozenset({".md", ".txt", ".yaml", ".yml", ".json"})

_LANG_SAFE_RE = re.compile(r"[^a-zA-Z0-9_+-]")
_ASCII_RUN_RE = re.compile(rb"[\x20-\x7e]{6,}")

_REGEX_ESCAPE_RE = re.compile(r"\\[dDwWsSbBAZ]")
_REGEX_GROUP_RE = re.compile(r"\(\?(?:[:imsx]|=|!|<=|<!|P<)")
_REGEX_CLASS_RE = re.compile(r"\[(?:\^|[A-Za-z0-9]-[A-Za-z0-9]|\\[dwsDWS])[^\]]*\]")
_REGEX_QUANT_RE = re.compile(r"\{\d+(?:,\d*)?\}|\\[dwsDWS][*+?]")
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")

# High-confidence concrete credentials that MUST NEVER be masked inside a code literal.
_CONCRETE_CREDENTIAL_RE = re.compile(
    r"(?<![A-Za-z0-9_-])\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
    r"|\b(?:sk|rk)-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{20,}"
    r"|\b(?:sk|rk)_live_[A-Za-z0-9]{16,}"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bhf_[A-Za-z0-9]{20,}"
    r"|(?i:\bv1\.0-[0-9a-f]{24}-[0-9a-f]{100,}\b)"
    r"|(?i:\bcf(?:at|ut|pt)_[A-Za-z0-9_-]{20,})"
    r"|-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?i:\b(?:vless|vmess|trojan|ss)://[A-Za-z0-9_+=-]{8,}@[A-Za-z0-9.-]+:\d+)"
)

_GENERIC_MASK_RE = re.compile(
    r"(?P<jsre>(?<=[:=,(;\s])/(?:\\.|[^/\\\r\n])+/[gimsuy]*)"
    r"|(?P<qstr>\"(?:\\.|[^\"\\\r\n])*\"|'(?:\\.|[^'\\\r\n])*')"
)

_ASSIGN_CANDIDATE_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_])(?:password|passwd|api[_-]?key|secret|token)"
    r"|(?<![\w\u200c])(?:رمز[\s\u200c]*عبور|کلمه[\s\u200c]*عبور|گذرواژه|رمز|پسورد|توکن))"
    r"['\"]?\s*[:=：]\s*(?P<prefix>[fFrRbBuU]{0,2})(?P<quote>['\"`])?"
    r"(?(quote)(?P<qval>(?:\\.|(?!(?P=quote))[^\r\n])*)(?P=quote)|(?P<uval>[^\s'\"`,;\)]+))"
)

_CODE_EXPR_CHARS: frozenset[str] = frozenset("()[]{}.$,;=: |&<>?*\\")
_PURE_IDENT_RE = re.compile(r"^[A-Za-z_]+$")
_SNAKE_IDENT_RE = re.compile(r"^(?:[a-z]+(?:_[a-z0-9]+)+|[A-Z]+(?:_[A-Z0-9]+)+)$")
_PLACEHOLDER_WORDS: frozenset[str] = frozenset(
    {
        "none",
        "null",
        "nil",
        "true",
        "false",
        "undefined",
        "changeme",
        "placeholder",
        "example",
        "dummy",
        "sample",
        "your_token",
        "your_password",
        "your_api_key",
        "your_secret",
        "todo",
        "replace_me",
        "redacted",
        "secret_here",
        "password_here",
        "token_here",
    }
)


def is_code_file(arcname: str, content: bytes = b"") -> bool:
    """Return True if a path or content represents executable script/code."""
    ext = posixpath.splitext(arcname)[1].lower()
    if ext in CODE_FILE_EXTENSIONS:
        return True
    return bool(content.startswith(b"#!") and ext not in _NON_CODE_SHEBANG_EXTS)


def _regex_construct_count(decoded: str) -> int:
    count = 0
    if _REGEX_ESCAPE_RE.search(decoded):
        count += 1
    if _REGEX_GROUP_RE.search(decoded):
        count += 1
    if _REGEX_CLASS_RE.search(decoded):
        count += 1
    if _REGEX_QUANT_RE.search(decoded):
        count += 1
    return count


def _looks_like_regex_pattern(
    decoded: str,
    *,
    in_compile_call: bool,
    is_raw_string: bool = False,
) -> bool:
    if not decoded or _CONCRETE_CREDENTIAL_RE.search(decoded):
        return False
    if in_compile_call and _PEM_HEADER_RE.search(decoded) and not _PEM_END_RE.search(decoded):
        return True
    count = _regex_construct_count(decoded)
    if in_compile_call:
        return count >= 1
    return count >= 2 or (is_raw_string and count >= 1)


def _split_string_token(token_text: str) -> tuple[bool, str]:
    idx = 0
    while idx < len(token_text) and token_text[idx] in "rRbBuUfF":
        idx += 1
    prefix = token_text[:idx].lower()
    body = token_text[idx:]
    is_raw = "r" in prefix
    for quote in ('"""', "'''", '"', "'"):
        if body.startswith(quote) and body.endswith(quote) and len(body) >= 2 * len(quote):
            return is_raw, body[len(quote) : -len(quote)]
    return is_raw, body


def _mask_lines_span(lines: list[str], start: tuple[int, int], end: tuple[int, int]) -> None:
    s_row, s_col = start[0] - 1, start[1]
    e_row, e_col = end[0] - 1, end[1]
    if s_row < 0 or e_row >= len(lines):
        return
    if s_row == e_row:
        line = lines[s_row]
        lines[s_row] = line[:s_col] + (" " * (e_col - s_col)) + line[e_col:]
        return
    first = lines[s_row]
    nl_first = "\n" if first.endswith("\n") else ""
    first_body = first[:-1] if nl_first else first
    lines[s_row] = first_body[:s_col] + (" " * max(0, len(first_body) - s_col)) + nl_first
    for row in range(s_row + 1, e_row):
        mid = lines[row]
        nl_mid = "\n" if mid.endswith("\n") else ""
        mid_body = mid[:-1] if nl_mid else mid
        lines[row] = (" " * len(mid_body)) + nl_mid
    last = lines[e_row]
    lines[e_row] = (" " * e_col) + last[e_col:]


def _mask_generic_regex_literals(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        raw = match.group(0)
        inner = raw[1 : raw.rfind("/")] if match.group("jsre") is not None else raw[1:-1]
        if _looks_like_regex_pattern(inner, in_compile_call=False, is_raw_string=False):
            return re.sub(r"[^\r\n]", " ", raw)
        return raw

    return _GENERIC_MASK_RE.sub(_repl, text)


def _mask_code_regex_literals(text: str, *, filename: str | None = None) -> str:
    ext = posixpath.splitext(filename or "")[1].lower()
    if ext and ext not in (".py", ".pyw"):
        return _mask_generic_regex_literals(text)
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    spans_to_mask: list[tuple[tuple[int, int], tuple[int, int]]] = []
    paren_stack: list[bool] = []
    prev_name = ""
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.NAME:
                prev_name = tok.string
            elif tok.type == tokenize.OP and tok.string == "(":
                paren_stack.append(prev_name == "compile")
                prev_name = ""
            elif tok.type == tokenize.OP and tok.string == ")":
                if paren_stack:
                    paren_stack.pop()
                prev_name = ""
            elif tok.type == tokenize.STRING:
                is_raw, decoded = _split_string_token(tok.string)
                in_compile = any(paren_stack)
                if _looks_like_regex_pattern(
                    decoded, in_compile_call=in_compile, is_raw_string=is_raw
                ):
                    spans_to_mask.append((tok.start, tok.end))
                prev_name = ""
            elif tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT):
                prev_name = ""
    except (tokenize.TokenError, IndentationError):
        return _mask_generic_regex_literals(text)

    if not spans_to_mask:
        return text
    for start, end in spans_to_mask:
        _mask_lines_span(lines, start, end)
    return "".join(lines)


def _shannon_entropy(val: str) -> float:
    if not val:
        return 0.0
    freq: dict[str, int] = {}
    for ch in val:
        freq[ch] = freq.get(ch, 0) + 1
    length = len(val)
    return -sum((cnt / length) * math.log2(cnt / length) for cnt in freq.values())


def _is_placeholder_value(val: str) -> bool:
    stripped = val.strip()
    if not stripped or len(stripped) < 8:
        return True
    low = stripped.lower()
    if low in _PLACEHOLDER_WORDS:
        return True
    if stripped.startswith("[REDACTED"):
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if stripped.startswith("$"):
        return True
    return bool(re.fullmatch(r"[.*xX_\-]+", stripped))


def _is_high_entropy_bare_token(val: str) -> bool:
    if len(val) < 12:
        return False
    if any(ch in _CODE_EXPR_CHARS for ch in val):
        return False
    if _PURE_IDENT_RE.match(val) or _SNAKE_IDENT_RE.match(val):
        return False
    has_letter = any(ch.isalpha() for ch in val)
    has_digit_or_sym = any(ch.isdigit() or (not ch.isalnum() and ch != "_") for ch in val)
    if not (has_letter and has_digit_or_sym):
        return False
    threshold = 3.4 if len(val) < 20 else 3.2
    return _shannon_entropy(val) >= threshold


def _count_password_token_assignments(text: str, *, is_code: bool) -> int:
    count = 0
    for match in _ASSIGN_CANDIDATE_RE.finditer(text):
        quote = match.group("quote")
        val = match.group("qval") if quote is not None else match.group("uval")
        if val is None:
            continue
        if _is_placeholder_value(val):
            continue
        if _looks_like_regex_pattern(val, in_compile_call=False, is_raw_string=False):
            continue
        if not is_code:
            count += 1
            continue
        if quote is not None:
            if any(ch.isspace() for ch in val):
                continue
            if "{" in val and "}" in val:
                continue
            if quote in ('"', "`") and ("${" in val or "$(" in val):
                continue
            count += 1
        elif _is_high_entropy_bare_token(val):
            count += 1
    return count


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

    def scan_text_patterns(
        self,
        text: str | None,
        *,
        is_code: bool = False,
        filename: str | None = None,
    ) -> list[tuple[str, int]]:
        """Scan text for named secret patterns and return `(pattern_name, count)` pairs only."""
        if not text:
            return []
        scan_text = _mask_code_regex_literals(text, filename=filename) if is_code else text
        hits: list[tuple[str, int]] = []
        for pat_name, rx in NAMED_SECRET_PATTERNS:
            if pat_name == "password_token_assignment":
                count = _count_password_token_assignments(scan_text, is_code=is_code)
            else:
                count = len(rx.findall(scan_text))
            if count > 0:
                hits.append((pat_name, count))
        if not hits and self._pattern is not SECRET_RE and self._pattern.search(scan_text):
            hits.append(("custom_secret", len(self._pattern.findall(scan_text))))
        return hits

    def scan_bytes_patterns(
        self,
        data: bytes,
        *,
        filename: str | None = None,
        is_code: bool | None = None,
    ) -> list[tuple[str, int]]:
        """Scan raw bytes (including ASCII runs in binary files) for named secret patterns."""
        if not data:
            return []
        code_flag = (
            is_code
            if is_code is not None
            else (is_code_file(filename, data) if filename else False)
        )
        if b"\x00" not in data:
            return self.scan_text_patterns(
                data.decode("utf-8", errors="ignore"),
                is_code=code_flag,
                filename=filename,
            )
        runs = [m.group(0).decode("ascii", errors="ignore") for m in _ASCII_RUN_RE.finditer(data)]
        utf8_text = data.decode("utf-8", errors="ignore")
        counts: dict[str, int] = {}
        for txt in ("\n".join(runs), utf8_text):
            if not txt:
                continue
            for pat_name, count in self.scan_text_patterns(
                txt, is_code=code_flag, filename=filename
            ):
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
