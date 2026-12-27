"""Plain-language localized error explanations paired with cleaned technical details."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.presentation.i18n import bidi_ltr, normalize_locale, t

_RESET_EPOCH_RE = re.compile(r"\brate_limit_reset=(\d+)\b", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"\bretry_after=(\d+)\b", re.IGNORECASE)
_META_TOKEN_RE = re.compile(
    r"(?:\s*[;,·|]?\s*)?\b(?:rate_limit_reset|retry_after)=\d+\b",
    re.IGNORECASE,
)


def clean_error_detail(raw: str) -> str:
    """Strip internal metadata tokens and scrub secrets from displayed error details."""
    scrubbed = scrub_secrets(str(raw or ""))
    stripped = _META_TOKEN_RE.sub("", scrubbed)
    stripped = re.sub(r"\(\s*[;,·|]*\s*\)", "", stripped)
    stripped = re.sub(r"[;,·|]\s*$", "", stripped.strip())
    stripped = re.sub(r"^\s*[;,·|]\s*", "", stripped)
    stripped = re.sub(r"\s{2,}", " ", stripped)
    return stripped.strip()


def _format_reset_hhmm(epoch_s: int, tz_name: str | None) -> str:
    if tz_name:
        try:
            dt = datetime.fromtimestamp(epoch_s, tz=ZoneInfo(tz_name))
            return dt.strftime("%H:%M")
        except (OSError, OverflowError, ValueError, ZoneInfoNotFoundError):
            pass
    try:
        dt = datetime.fromtimestamp(epoch_s).astimezone()
        return dt.strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_int_match(pattern: re.Pattern[str], text: str) -> int | None:
    match = pattern.search(text)
    if not match:
        return None
    try:
        val = int(match.group(1))
    except ValueError:
        return None
    return val if val > 0 else None


def explain_error(
    raw: str,
    lang: str = "fa",
    service: str = "",
    *,
    tz_name: str | None = None,
) -> str:
    """Classify a raw technical error and return a plain-language localized explanation.

    Unknown errors are labelled unknown honestly instead of guessing a cause.
    """
    ui_lang = normalize_locale(lang)
    text = str(raw or "")
    low = text.lower()
    svc = (service or "").strip().lower()

    reset_epoch = _parse_int_match(_RESET_EPOCH_RE, text)

    # 1. Proxy 407 stale/invalid credential
    if re.search(r"\b407\b", low) or "proxy authentication" in low or "proxy_auth" in low:
        return t("err.explain.proxy_407", ui_lang)

    # 2. Telegram 409 getUpdates conflict
    if (
        re.search(r"\b409\b", low)
        or low.strip() == "conflict"
        or (
            "conflict" in low
            and any(
                tok in low for tok in ("getupdates", "terminated by other", "poller", "webhook")
            )
        )
    ):
        return t("err.explain.conflict_409", ui_lang)

    # 3. Rate limits (GitHub unauthenticated 60 req/h vs generic 429)
    is_rate_limit = bool(
        re.search(r"\b429\b", low)
        or "rate limit" in low
        or "rate_limit" in low
        or "ratelimit" in low
        or "too many requests" in low
        or "flood" in low
        or reset_epoch is not None
        or _parse_int_match(_RETRY_AFTER_RE, text) is not None
    )
    is_github_rate_limit = is_rate_limit and (svc == "github" or "github" in low)
    if (
        not is_github_rate_limit
        and svc == "github"
        and re.search(r"\b403\b", low)
        and ("rate limit" in low or reset_epoch is not None)
    ):
        is_github_rate_limit = True
    if is_github_rate_limit:
        if reset_epoch is not None:
            hhmm = _format_reset_hhmm(reset_epoch, tz_name)
            if hhmm:
                return t(
                    "err.explain.github_rate_limit_reset",
                    ui_lang,
                    reset_time=bidi_ltr(hhmm),
                )
        return t("err.explain.github_rate_limit", ui_lang)
    if is_rate_limit:
        return t("err.explain.rate_limit", ui_lang)

    # 4. Connection closed mid-flight by server or proxy
    if any(
        tok in low
        for tok in (
            "remote end closed connection",
            "remotedisconnected",
            "connection reset",
            "connection aborted",
            "broken pipe",
            "eof occurred",
            "incomplete read",
            "incompleteread",
            "connection closed",
        )
    ):
        return t("err.explain.conn_closed", ui_lang)

    # 5. Timeout
    if any(tok in low for tok in ("timed out", "timeout", "deadline exceeded")):
        return t("err.explain.timeout", ui_lang)

    # 6. DNS resolution failure
    if any(
        tok in low
        for tok in (
            "temporary failure in name resolution",
            "name or service not known",
            "nodename nor servname",
            "getaddrinfo failed",
            "dns",
        )
    ):
        return t("err.explain.dns", ui_lang)

    # 7. SSL / TLS errors
    if any(
        tok in low
        for tok in (
            "ssl",
            "tls",
            "certificate verify",
            "certificate_verify_failed",
            "handshake",
            "wrong version number",
        )
    ):
        return t("err.explain.ssl", ui_lang)

    # 8. Disk full
    if any(tok in low for tok in ("no space left on device", "enospc", "disk full")):
        return t("err.explain.disk_full", ui_lang)

    # 9. Permission denied / read-only filesystem
    if any(
        tok in low
        for tok in ("permission denied", "eacces", "eperm", "read-only file system", "erofs")
    ):
        return t("err.explain.permission_denied", ui_lang)

    # 10. File size limits (20 MB download / 50 MB upload)
    if "file is too big" in low or (
        "download" in low
        and any(tok in low for tok in ("too big", "too large", "exceeds", "20 mb", "20mb"))
    ):
        return t("err.explain.file_too_large_download", ui_lang)
    if any(
        tok in low
        for tok in ("413", "request entity too large", "too large", "too big", "50 mb", "50mb")
    ):
        return t("err.explain.file_too_large_upload", ui_lang)

    # 11. HTTP 404 not found
    if re.search(r"\b404\b", low) or "not found" in low:
        return t("err.explain.not_found_404", ui_lang)

    # 12. HTTP 401 / 403 refused
    if (
        re.search(r"\b(?:401|403)\b", low)
        or low.strip() == "auth"
        or "unauthorized" in low
        or "forbidden" in low
        or "bad credentials" in low
    ):
        return t("err.explain.auth_401_403", ui_lang)

    # 13. HTTP 5xx server error
    if re.search(r"\b5(?:0[0-9]|1[0-1])\b", low) or any(
        tok in low
        for tok in (
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "internal server error",
            "telegram_5xx",
        )
    ):
        return t("err.explain.server_5xx", ui_lang)

    # 14. Generic network failure
    if any(
        tok in low
        for tok in (
            "network",
            "unreachable",
            "urlopen error",
            "connection refused",
            "econnrefused",
            "ehostunreach",
            "socket",
            "httperror",
            "urlerror",
        )
    ):
        return t("err.explain.network", ui_lang)

    # 15. Honestly label unknown causes
    return t("err.explain.unknown", ui_lang)
