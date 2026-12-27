"""Tests for plain-language error explanations and transparent error surfaces."""

from __future__ import annotations

import email.message
import html
import io
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.domain.commands_update import format_update_outcome
from telegram_bridge.domain.updater import UpdateApplyResult, _describe_fetch_error
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
from telegram_bridge.presentation.i18n import EN_CATALOG, FA_CATALOG, bidi_ltr, t

_REQUIRED_EXPLAIN_KEYS: tuple[str, ...] = (
    "update.check_failed",
    "update.aborted",
    "update.rolled_back",
    "update.rollback_failed",
    "update.auto_rolled_back",
    "backup.failed",
    "backup.send_failed",
    "backup.restore.download_failed",
    "backup.restore.rolled_back",
    "backup.restore.failed",
    "voice.download_failed",
    "voice.forwarded_unavailable",
    "topic.failed_reason",
    "topic.action_failed",
)


def test_github_rate_limit_fa_and_en() -> None:
    raw = "HTTP Error 403: rate limit exceeded"
    fa = explain_error(raw, "fa", service="github")
    en = explain_error(raw, "en", service="github")
    assert "سقف درخواست گیت‌هاب" in fa
    assert "۶۰ درخواست در ساعت" in fa
    assert "پشت سر هم تلاش نکن" in fa
    assert "GitHub's rate limit" in en
    assert "60 requests/hour" in en
    assert "do not retry repeatedly" in en


def test_github_rate_limit_reset_time_named_without_leaking_token() -> None:
    # 2026-12-27 16:29 UTC == 19:29 Europe/Istanbul
    epoch = int(datetime(2026, 12, 27, 16, 29, tzinfo=ZoneInfo("UTC")).timestamp())
    raw = f"HTTP Error 403: rate limit exceeded (rate_limit_reset={epoch}, retry_after=1800)"
    cleaned = clean_error_detail(raw)
    assert "rate_limit_reset=" not in cleaned
    assert "retry_after=" not in cleaned
    assert "()" not in cleaned
    assert cleaned == "HTTP Error 403: rate limit exceeded"

    fa = explain_error(raw, "fa", service="github", tz_name="Europe/Istanbul")
    en = explain_error(raw, "en", service="github", tz_name="Europe/Istanbul")
    assert "19:29" in fa
    assert "rate_limit_reset=" not in fa
    assert "سقف حدود ساعت" in fa
    assert "19:29" in en
    assert "rate_limit_reset=" not in en

    rendered = t(
        "update.check_failed",
        "fa",
        explanation=fa,
        error=bidi_ltr(html.escape(cleaned)),
    )
    assert "19:29" in rendered
    assert "rate_limit_reset=" not in rendered
    assert "retry_after=" not in rendered
    assert "نسخه فعلی دست‌نخورده ماند." in rendered
    assert "HTTP Error 403: rate limit exceeded" in rendered


def test_describe_fetch_error_extracts_rate_limit_headers() -> None:
    hdrs = email.message.Message()
    hdrs["X-RateLimit-Reset"] = "1798388940"
    hdrs["Retry-After"] = "900"
    exc = urllib.error.HTTPError(
        url="https://api.github.com/repos/example/repo/releases/latest",
        code=403,
        msg="rate limit exceeded",
        hdrs=hdrs,
        fp=io.BytesIO(b""),
    )
    described = _describe_fetch_error(exc)
    assert "rate_limit_reset=1798388940" in described
    assert "retry_after=900" in described


def test_connection_closed_exact_acceptance_wording() -> None:
    raw = "Remote end closed connection without response"
    fa = explain_error(raw, "fa", service="github")
    en = explain_error(raw, "en", service="github")
    assert (
        fa == "علت: سرور یا پروکسی وسط راه اتصال را بدون جواب بست. "
        "معمولاً موقتی است… چند دقیقه صبر کن و فقط یک بار دوباره امتحان کن."
    )
    assert "closed the connection mid-flight" in en
    assert "temporary" in en


@pytest.mark.parametrize(
    ("raw", "expected_fa", "expected_en"),
    [
        ("HTTP Error 407: Proxy Authentication Required", "407", "407"),
        ("Conflict: terminated by other getUpdates request (409)", "409 Conflict", "409 Conflict"),
        ("timed out waiting for response", "در زمان مجاز نرسید", "within the allowed time"),
        ("Temporary failure in name resolution", "DNS", "DNS"),
        ("SSL: CERTIFICATE_VERIFY_FAILED", "SSL/TLS", "SSL/TLS"),
        ("HTTP Error 404: Not Found", "404", "404"),
        ("HTTP Error 401: Unauthorized", "401/403", "401/403"),
        ("HTTP Error 502: Bad Gateway", "5xx", "5xx"),
        ("OSError: [Errno 28] No space left on device", "دیسک", "Disk space"),
        ("PermissionError: [Errno 13] Permission denied", "مجاز نیست", "permission was denied"),
        ("Bad Request: file is too big", "20 MB", "20 MB"),
        ("HTTP 413 Request Entity Too Large", "50 MB", "50 MB"),
        ("urlopen error connection refused", "ارتباط شبکه", "network error"),
        ("Rate limit exceeded 429", "محدودیت گذاشته", "rate-limited"),
        ("something totally bizarre 0xDEADBEEF", "مشخص نیست", "unknown"),
    ],
)
def test_error_explain_categories(raw: str, expected_fa: str, expected_en: str) -> None:
    fa = explain_error(raw, "fa")
    en = explain_error(raw, "en")
    assert expected_fa in fa
    assert expected_en in en


def test_update_check_failed_and_aborted_outcome_include_explanation() -> None:
    raw = "Remote end closed connection without response"
    check_msg = t(
        "update.check_failed",
        "fa",
        explanation=explain_error(raw, "fa", service="github"),
        error=bidi_ltr(html.escape(clean_error_detail(raw))),
    )
    assert "سرور یا پروکسی" in check_msg
    assert "نسخه فعلی دست‌نخورده ماند." in check_msg
    assert "Remote end closed connection without response" in check_msg

    aborted = UpdateApplyResult(
        ok=False,
        stage="aborted_pre_swap",
        from_version="2.1.1",
        to_version="2.1.2",
        error="HTTP Error 403: rate limit exceeded (rate_limit_reset=1798388940)",
    )
    aborted_fa = format_update_outcome(aborted, "fa", tz_name="Europe/Istanbul")
    assert "سقف درخواست گیت‌هاب" in aborted_fa
    assert "19:29" in aborted_fa
    assert "rate_limit_reset=" not in aborted_fa
    assert "دست‌نخورده ماند" in aborted_fa
    assert "HTTP Error 403" in aborted_fa

    aborted_en = format_update_outcome(aborted, "en", tz_name="Europe/Istanbul")
    assert "GitHub's rate limit" in aborted_en
    assert "19:29" in aborted_en
    assert "rate_limit_reset=" not in aborted_en
    assert "untouched" in aborted_en


def test_all_wired_templates_contain_explanation_placeholder() -> None:
    for key in _REQUIRED_EXPLAIN_KEYS:
        assert "{explanation}" in FA_CATALOG[key], f"FA missing {{explanation}} in {key}"
        assert "{explanation}" in EN_CATALOG[key], f"EN missing {{explanation}} in {key}"
