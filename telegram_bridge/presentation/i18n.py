"""Typed localization catalogs (fa/en), BiDi-safe helpers, and Telegram command metadata.

All user-facing bot strings live here so zero hardcoded UI strings remain in domain,
gateway, or daemon modules. Missing keys fall back to Persian (`fa`) and log once.

Digit convention: Persian prose counts and relative ages use Persian digits (`۰-۹`)
via `format_digits()`; LTR technical tokens wrapped in `bidi_ltr(...)` (ISO dates,
`HH:MM`, versions, slash commands, byte sizes, IDs) keep ASCII digits.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any, Literal

from telegram_bridge.logging_utils import get_logger, log_event

Locale = Literal["fa", "en"]
LanguageMode = Literal["auto", "fa", "en"]

SUPPORTED_LOCALES: tuple[Locale, ...] = ("fa", "en")
LANGUAGE_MODES: tuple[LanguageMode, ...] = ("auto", "fa", "en")
DEFAULT_LOCALE: Locale = "fa"

# Unicode directional isolate characters (UAX #9) keep LTR tokens (URLs, handles,
# code, timers) from garbling surrounding RTL Persian text in Telegram clients.
LRI = "\u2066"  # Left-to-Right Isolate
RLI = "\u2067"  # Right-to-Left Isolate
PDI = "\u2069"  # Pop Directional Isolate

_ASCII_TO_FA_DIGITS = {ord("0") + d: 0x06F0 + d for d in range(10)}

_LOGGER = get_logger("telegram_bridge.i18n")
_MISSING_LOGGED: set[tuple[str, str]] = set()


def to_persian_digits(text: str) -> str:
    """Convert ASCII digits (`0-9`) to Persian digits (`۰-۹`)."""
    return text.translate(_ASCII_TO_FA_DIGITS)


def format_digits(value: int | str, lang: str) -> str:
    """Format prose numbers/counts using Persian digits in `fa` and ASCII digits in `en`."""
    raw = str(value)
    return to_persian_digits(raw) if normalize_locale(lang) == "fa" else raw


def bidi_ltr(text: str) -> str:
    """Wrap an LTR span (handle, code, URL, timer, path) in LRI...PDI isolates."""
    if not text:
        return ""
    return f"{LRI}{text}{PDI}"


def bidi_rtl(text: str) -> str:
    """Wrap an RTL span in RLI...PDI isolates."""
    if not text:
        return ""
    return f"{RLI}{text}{PDI}"


def normalize_locale(value: Any, fallback: Locale = DEFAULT_LOCALE) -> Locale:
    """Coerce an arbitrary value into a supported Locale (`fa` or `en`)."""
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "fa":
            return "fa"
        if low == "en":
            return "en"
    return fallback


def normalize_language_mode(value: Any, fallback: LanguageMode = "auto") -> LanguageMode:
    """Coerce an arbitrary value into a supported LanguageMode (`auto`, `fa`, or `en`)."""
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "auto":
            return "auto"
        if low == "fa":
            return "fa"
        if low == "en":
            return "en"
    return fallback


FA_CATALOG: dict[str, str] = {
    # Menus & general
    "menu.greeting": "سلام! من <b>Buddy</b> هستم 🤝\nپیامت را بفرست یا از منو انتخاب کن:",
    "menu.btn.image": "🎨 عکس",
    "menu.btn.video": "🎬 ویدیو",
    "menu.btn.code": "💻 کد",
    "menu.btn.search": "🔎 جستجو",
    "menu.btn.files": "📁 فایل‌ها",
    "menu.btn.saved": "⭐ ذخیره‌شده‌ها",
    "menu.btn.settings": "⚙️ تنظیمات",
    "menu.btn.status": "📡 وضعیت",
    "menu.btn.diag": "🩺 عیب‌یابی",
    "menu.btn.help": "❓ راهنما",
    "help.header": "<b>راهنما</b>\nپیام بفرست تا Muse با همه ابزارهایش جوابت را بدهد.",
    "help.group.conversation": "💬 <b>گفت‌وگو و یادآوری</b>",
    "help.group.modes": "✨ <b>حالت‌های ویژه</b>",
    "help.group.files_history": "📁 <b>فایل‌ها و تاریخچه</b>",
    "help.group.settings": "⚙️ <b>تنظیمات</b>",
    "help.group.diagnostics": "🩺 <b>وضعیت و عیب‌یابی</b>",
    "cmd.unknown": f"دستور ناشناخته است. {LRI}/help{PDI} را بزن.",
    "cmd.new.done": "🆕 گفت‌وگوی تازه شروع شد.",
    "cmd.new.done_topic": "🆕 گفت‌وگوی تازه در موضوع «{name}» شروع شد.",
    "cmd.new.topic_failed": "⚠️ ساخت موضوع تازه انجام نشد؛ گفت‌وگو در همین چت ادامه می‌یابد.",
    "cmd.new.topic_rate_limited": (
        f"⚠️ تلگرام محدودیت سرعت اعمال کرد ({LRI}{{seconds}}s{PDI})؛ گفت‌وگو در همین چت ادامه می‌یابد."
    ),
    "dead_letter.alert": (
        "⚠️ <b>یک پیام کنار گذاشته شد</b>\n"
        "پردازش پیام (شناسه {update_id}) پس از {attempts} تلاش ناموفق بود "
        "و کنار گذاشته شد تا صف متوقف نشود.\n"
        "محل ذخیره: <code>{path}</code>\n"
        "بررسی و بازپخش پس از رفع خطا: <code>{cmd}</code>"
    ),
    "cmd.retry.empty": "چیزی برای تلاش دوباره نیست.",
    # Status, unified panel, diagnostics, doctor & heartbeat
    "verdict.normal": "🟢 شنونده فعال است و فعالیت تأییدشده Muse تازه است.",
    "verdict.listener_only": (
        "🟡 شنونده فعال است، اما فعالیت Muse تأیید نشده (ممکن است خواب باشد)."
    ),
    "verdict.waiting_wake": "🟡 منتظر بیدار شدن Muse — پیام‌ها در صف می‌مانند.",
    "verdict.rate_limited": "🟡 تلگرام موقتاً محدودیت سرعت اعمال کرده است.",
    "verdict.auth_error": "🔴 خطای احراز هویت ربات — اتصال توکن باید دوباره انجام شود.",
    "verdict.conflict": f"🔴 تداخل دریافت ({LRI}409{PDI}) — مصرف‌کننده تکراری یا وب‌هوک فعال است.",
    "verdict.degraded": "🟠 اختلال موقت در ارتباط با تلگرام یا اجرای کار.",
    "verdict.dormant": "⚪️ حالت خواب طولانی (بیش از ۱۲ ساعت بدون تعامل) — نیاز به بیدار کردن دستی.",
    "verdict.tz_invalid": "🔴 منطقه زمانی نامعتبر است — لطفاً منطقه زمانی معتبر تنظیم کن.",
    "status.body": (
        "📡 <b>وضعیت پل</b>\n"
        "{verdict}\n\n"
        "ربات: {bot}\n"
        "شنونده: {listener_state}\n"
        "آخرین فعالیت تأییدشده Muse: {muse_state}\n"
        "ضربان: {hb_state}\n"
        "زمان‌بندی پایش (Probe): {probe_state}\n"
        "عمق صف: {queue_state}\n"
        "آخرین تعامل مالک: {last_owner_ago}\n"
        "جزئیات وضعیت: {verbosity} · زبان: {lang_label} · منطقه زمانی: {tz}"
    ),
    "status.listener_ok": "فعال ✅",
    "status.listener_stale": "مکث / خواب ⏸",
    "status.muse_verified": "تأییدشده ({ago} پیش از {source})",
    "status.muse_stale": "قدیمی ({ago} پیش از {source}) — ممکن است خواب باشد",
    "status.muse_unverified": "تأیید نشده — ممکن است خواب باشد",
    "status.queue_summary": "ورودی {inbox_n} · سرریز {overflow_n} · فعال {pending_n}",
    "probe.state.active": "فعال ✅",
    "probe.state.skipped": "ردشده (پایش واقعی اجرا نشد) ⏭",
    "probe.state.pending_provision": "در انتظار راه‌اندازی توسط Muse ⏳",
    "probe.state.stale": "قدیمی / متوقف — خراب ⚠️",
    "probe.state.pending_removal": "در انتظار حذف توسط Muse ⏳",
    "probe.state.removed": "حذف‌شده (تأییدشده) ⏹",
    "probe.state.inactive": "غیرفعال (زمان‌بندی نشده) ⏸",
    "status.btn.refresh": "🔄 تازه‌سازی",
    "status.btn.diag": "🩺 عیب‌یابی",
    "status.grants": "🔐 مجوزهای نشست فعال: {grants}",
    "status.grants.none": "ندارد",
    "status.btn.revoke_grants": "🚫 لغو همه مجوزها",
    "grants.revoked": "🚫 همه مجوزهای نشست لغو شدند.",
    "status.btn.panel": "🎛 پنل",
    "panel.title": (
        "🎛 <b>پنل یکپارچه پل</b>\n"
        "{verdict}\n\n"
        "ربات: {bot} · منطقه زمانی: {tz} ({local_time})\n"
        "کارهای فعال: {pending} · مجوزهای نشست: {grants_n}\n"
        "جزئیات وضعیت: {verbosity}"
    ),
    "panel.btn.status": "📡 وضعیت",
    "panel.btn.settings": "⚙️ تنظیمات",
    "panel.btn.grants": "🔐 مجوزهای نشست",
    "panel.btn.heartbeat": "💓 ضربان و خواب",
    "panel.btn.diag": "🩺 عیب‌یابی",
    "panel.btn.doctor": "🩺 بررسی سلامت",
    "panel.btn.back": "⬅️ بازگشت به پنل",
    "panel.grants.title": "🔐 <b>مجوزهای نشست فعال (حداکثر ۲ ساعت)</b>\n{lines}",
    "panel.grants.empty": "هیچ مجوز نشست فعالی ثبت نشده است.",
    "panel.grants.btn.revoke": "🗑 لغو همه مجوزها",
    "panel.grants.confirm": "⚠️ همه مجوزهای موقت نشست لغو شوند؟",
    "panel.grants.btn.yes": "✅ بله، لغو کن",
    "panel.grants.btn.no": "❌ نه",
    "panel.grants.revoked": "✅ همه مجوزهای نشست لغو شدند.",
    "diag.body": (
        "🩺 <b>عیب‌یابی</b>\n"
        "{verdict}\n\n"
        "علت احتمالی: {fault}\n"
        "منطقه زمانی: {tz} ({local_time})\n"
        "آپتایم شنونده: {uptime} دقیقه · {pid}\n"
        "ضربان حلقه: {loop_age} ثانیه پیش · ضربان شنونده: {hb_age} ثانیه پیش\n"
        "صف ورودی: {inbox_n} · سرریز صف: {overflow_n}\n"
        "کارهای فعال: {pending_n} · قرنطینه: {quarantine_n} · کنارگذاشته: {dead_letter_n}\n"
        "غریبه‌های ردشده (۲۴ ساعت): {dropped_n}\n"
        "آمار محلی: {metrics_summary}\n"
        "آخرین خطا: {last_error}"
    ),
    "diag.btn.refresh": "🔄 تازه‌سازی",
    "diag.btn.bundle": "📦 بسته عیب‌یابی",
    "diag.bundle.sent": "📦 بسته عیب‌یابی بدون رمز و بدون متن پیام‌ها ارسال شد.",
    "diag.fault.healthy": "سالم (عملکرد عادی)",
    "diag.fault.muse_unverified": "شنونده فعال است؛ فعالیت اخیر سمت Muse تأیید نشده",
    "diag.fault.vm_sleep": "خواب ماشین مجازی Muse",
    "panel.fault.none": "—",
    "diag.fault.listener_crash": "توقف یا خطای پردازش شنونده",
    "diag.fault.telegram_outage": "خطا یا محدودیت سمت تلگرام/شبکه",
    "diag.fault.hook_stall": "تأخیر در تخلیه صف یا هوک",
    "doctor.title": "🩺 <b>بررسی سلامت پل (Doctor)</b>\n{lines}",
    "doctor.pass": "✅ {label}",
    "doctor.fail": "❌ {label} — <i>راهکار: {fix}</i>",
    "doctor.chk.config": "پیکربندی مالک و ربات",
    "doctor.fix.config": f"مقادیر معتبر در {LRI}config.local.json{PDI} یا متغیرهای محیطی تنظیم کن.",
    "doctor.chk.timezone": "منطقه زمانی مالک ({tz})",
    "doctor.fix.timezone": f"با {LRI}/timezone Asia/Tehran{PDI} یک منطقه معتبر تنظیم کن.",
    "doctor.chk.firewall": "فایروال اختصاصی مالک",
    "doctor.fix.firewall": f"مطمئن شو {LRI}owner_id > 0{PDI} و چت‌های مجاز فقط متعلق به مالک است.",
    "doctor.chk.consumer": "تک‌مصرف‌کننده و تازگی ضربان",
    "doctor.fix.consumer": f"یک پروسه {LRI}listener.py{PDI} فعال بدون خطای {LRI}409{PDI} اجرا کن.",
    "doctor.chk.settings": "تنظیمات و بازه ساعات",
    "doctor.fix.settings": "ساعات سکوت و آستانه‌های تنظیمات را بررسی کن.",
    "doctor.chk.state": (
        "سلامت فایل‌های وضعیت ({quarantine_n} قرنطینه، {overflow_n} سرریز صف، "
        "{dead_letter_n} کنارگذاشته، {orphan_tmp_n} فایل موقت، {stale_lock_n} قفل کهنه)"
    ),
    "doctor.fix.state": (
        f"فایل‌های خراب، موقت یا صف کنارگذاشته ({LRI}dead-letter-list{PDI}) را بررسی کن."
    ),
    "doctor.chk.probe": "زمان‌بندی پایش ضربان ({probe_state})",
    "doctor.fix.probe": (
        f"برای بیداری خودکار، کران زمان‌بندی‌شده {LRI}heartbeat-probe.sh{PDI} را فعال کن."
    ),
    "doctor.chk.probe_pending": "پایش ضربان ({probe_state})",
    "doctor.fix.probe_pending": ("منتظر بیداری بعدی Muse بمان تا زمان‌بندی پایش ساخته و تأیید شود."),
    "doctor.chk.probe_stale": "پایش ضربان متوقف است — پوشش بیداری فعال نیست ({probe_state})",
    "doctor.fix.probe_stale": (
        f"بیداری بعدی Muse باید زمان‌بندی را تعمیر و با {LRI}bin/tg.py probe-provisioned{PDI} "
        "ثبت کند."
    ),
    "doctor.chk.probe_skipped": "پایش ضربان رد شد ({probe_state} — {skip_reason})",
    "doctor.fix.probe_skipped": (
        f"دلیل ردشدن را در {LRI}/heartbeat{PDI} ببین (مثل سقف روزانه، خواب مجاز یا قطع ۱۲ ساعته)."
    ),
    "doctor.chk.probe_remove": "حذف پایش ضربان در انتظار تأیید ({probe_state})",
    "doctor.fix.probe_remove": (
        f"در بیداری بعدی Muse، پایش زمان‌بندی‌شده حذف و با {LRI}bin/tg.py probe-removed{PDI} "
        "ثبت می‌شود."
    ),
    "doctor.chk.commands": "منوی دستورات تلگرام ({counts})",
    "doctor.fix.commands": (
        f"با {LRI}bin/tg.py set-profile{PDI} یا ری‌استارت شنونده، منوی دستورات را به‌روزرسانی کن."
    ),
    "doctor.summary": (
        "📊 <b>خلاصه وضعیت و آمار واقعی</b>\n"
        "شنونده: {listener_state}\n"
        "آخرین فعالیت تأییدشده Muse: {muse_state}\n"
        "ضربان: {hb_state}\n"
        "زمان‌بندی پایش (Probe): {probe_state}\n"
        "عمق صف: {queue_state}\n"
        "آخرین تعامل مالک: {last_owner_ago}\n"
        "وقفه‌های خواب: {sleep_gaps}\n"
        "تأخیر بیداری تا پیش‌نویس: {wake_latency}\n"
        "دلایل ردشدن: {dropped}\n"
        "خطاهای API: {api_errors}"
    ),
    "doctor.watchdog_note": "⚠️ آخرین بازراه‌اندازی خودکار دیده‌بان حلقه: {reason}",
    "doctor.update.summary": (
        "⬆️ <b>وضعیت به‌روزرسانی خودکار</b>\n"
        "نسخه فعلی: {current_version}\n"
        "بررسی خودکار: {auto_mode} (هر {interval_h} ساعت)\n"
        "آخرین بررسی: {last_check}\n"
        "آخرین به‌روزرسانی: {last_update}\n"
        "آخرین بازگشت (Rollback): {last_rollback}\n"
        "نسخه پشتیبان محفوظ: {backup_state}"
    ),
    "tz.current": "🕒 منطقه زمانی فعلی: {tz}\nساعت محلی: {local_time}",
    "tz.updated": "✅ منطقه زمانی به {tz} تغییر کرد (ساعت محلی: {local_time}).",
    "tz.invalid": "❌ منطقه زمانی {tz} معتبر نیست. آخرین مقدار معتبر ({current}) حفظ شد.",
    "tz.usage": f"قالب: <code>{LRI}/timezone Asia/Tehran{PDI}</code>",
    # Error contract (what happened -> safety -> next action)
    "err.contract": "⚠️ <b>{what}</b>\n{safety}\n➡️ {next}",
    "err.safe.yes": "پیام و کار شما محفوظ است و از دست نرفته.",
    "err.safe.unknown": "لطفاً وضعیت آخرین کار را در پنل بررسی کن.",
    "err.auth.what": "احراز هویت ربات با تلگرام ناموفق بود.",
    "err.auth.next": "توکن ربات را فقط از طریق فرم امن Muse دوباره متصل کن.",
    "err.forbidden.what": "دسترسی به این چت یا عملیات مجاز نیست.",
    "err.forbidden.next": "در چت خصوصی خودت پیام بده یا ابتدا در ربات Start را بزن.",
    "err.conflict.what": "تداخل هم‌زمانی در دریافت پیام‌ها رخ داد.",
    "err.conflict.next": "بررسی کن فقط یک شنونده فعال باشد و وب‌هوک خاموش بماند.",
    "err.rate_limit.what": "تلگرام به دلیل تعداد درخواست زیاد محدودیت موقت اعمال کرد.",
    "err.rate_limit.next": "چند ثانیه صبر کن و در صورت نیاز دوباره امتحان کن.",
    "err.telegram_5xx.what": "سرورهای تلگرام خطای موقت برگرداندند.",
    "err.telegram_5xx.next": "لحظاتی دیگر دوباره تلاش کن.",
    "err.network_timeout.what": "ارتباط شبکه با تلگرام با وقفه یا خطا روبه‌رو شد.",
    "err.network_timeout.next": "اتصال شبکه ماشین Muse را بررسی کن و دوباره امتحان کن.",
    "err.state_corruption.what": "یک فایل وضعیت خراب شناسایی و قرنطینه شد.",
    "err.state_corruption.next": f"وضعیت به حالت امن بازنشانی شد؛ با {LRI}/doctor{PDI} بررسی کن.",
    "err.user_input.what": "فرمت یا پارامتر ورودی معتبر نبود.",
    "err.user_input.next": "ورودی را اصلاح کن و دوباره بفرست.",
    "err.unknown.what": "خطای غیرمنتظره‌ای هنگام انجام عملیات رخ داد.",
    "err.unknown.next": f"با {LRI}/diag{PDI} جزئیات را ببین یا دوباره تلاش کن.",
    "err.btn.retry": "🔄 تلاش دوباره",
    "err.explain.github_rate_limit": (
        "علت: سقف درخواست گیت‌هاب برای آی‌پی خروجی مشترک ما پر شده است "
        "(بدون لاگین فقط ۶۰ درخواست در ساعت). این خطا از ربات یا نسخه‌ی تو نیست. "
        "حدود یک ساعت صبر کن و تا آن موقع پشت سر هم تلاش نکن."
    ),
    "err.explain.github_rate_limit_reset": (
        "علت: سقف درخواست گیت‌هاب برای آی‌پی خروجی مشترک ما پر شده است "
        "(بدون لاگین فقط ۶۰ درخواست در ساعت). این خطا از ربات یا نسخه‌ی تو نیست. "
        "سقف حدود ساعت {reset_time} ریست می‌شود؛ تا آن موقع پشت سر هم تلاش نکن."
    ),
    "err.explain.rate_limit": (
        "علت: تعداد درخواست‌ها در زمان کوتاه زیاد بوده و سرویس موقتاً محدودیت گذاشته است. "
        "چند دقیقه صبر کن و پشت سر هم تلاش نکن."
    ),
    "err.explain.conn_closed": (
        "علت: سرور یا پروکسی وسط راه اتصال را بدون جواب بست. "
        "معمولاً موقتی است… چند دقیقه صبر کن و فقط یک بار دوباره امتحان کن."
    ),
    "err.explain.timeout": (
        "علت: پاسخ از سرور در زمان مجاز نرسید (کندی شبکه یا شلوغی موقتی سرور). "
        "چند لحظه صبر کن و یک بار دیگر امتحان کن."
    ),
    "err.explain.dns": (
        f"علت: نام دامنه سرور پیدا نشد ({LRI}DNS{PDI}). "
        f"این مشکل معمولاً از شبکه موقت ماشین {LRI}Muse{PDI} است؛ "
        f"چند دقیقه دیگر امتحان کن یا با {LRI}/doctor{PDI} بررسی کن."
    ),
    "err.explain.proxy_407": (
        f"علت: اعتبارنامه پروکسی خروجی ({LRI}HTTP 407{PDI}) منقضی یا قدیمی شده است. "
        f"معمولاً پس از راه‌اندازی مجدد شنونده با محیط تازه برطرف می‌شود؛ "
        f"اگر تکرار شد به {LRI}Muse{PDI} بگو سرویس شنونده را با محیط تازه ری‌استارت کند."
    ),
    "err.explain.ssl": (
        f"علت: برقراری اتصال امن ({LRI}SSL/TLS{PDI}) یا تأیید گواهی سرور ناموفق بود. "
        f"ممکن است اختلال موقت شبکه/پروکسی یا تنظیم گواهی باشد؛ "
        f"چند دقیقه بعد امتحان کن و اگر تکرار شد با {LRI}/doctor{PDI} بررسی کن."
    ),
    "err.explain.conflict_409": (
        f"علت: تداخل هم‌زمانی ({LRI}409 Conflict{PDI}) — "
        f"احتمالاً یک شنونده دوم هم هم‌زمان پیام‌ها را می‌خواند یا وب‌هوک فعال است. "
        f"مطمئن شو فقط یک سرویس {LRI}listener{PDI} در حال اجراست."
    ),
    "err.explain.not_found_404": (
        f"علت: فایل، نسخه یا آدرس موردنظر پیدا نشد ({LRI}404{PDI}). "
        "ممکن است حذف شده باشد یا آدرس/تگ هنوز منتشر نشده باشد؛ "
        "مورد را دوباره بررسی کن."
    ),
    "err.explain.auth_401_403": (
        f"علت: سرور اجازه دسترسی نداد ({LRI}401/403{PDI}) — "
        "توکن یا مجوز معتبر نیست یا دسترسی محدود شده است. "
        f"اتصال توکن را فقط از فرم امن {LRI}Muse{PDI} بررسی کن "
        "(اگر برای گیت‌هاب است ممکن است سقف درخواست پر شده باشد)."
    ),
    "err.explain.server_5xx": (
        f"علت: سرور مقابل دچار خطای داخلی موقت شد ({LRI}5xx{PDI}). "
        "این خطا از سمت تو یا تنظیمات ربات نیست؛ چند دقیقه صبر کن و دوباره امتحان کن."
    ),
    "err.explain.disk_full": (
        "علت: فضای دیسک ماشین پر شده است و فایل جدید قابل ذخیره نبود. "
        f"فایل‌های اضافی یا بکاپ‌های قدیمی را پاک کن و با {LRI}/doctor{PDI} وضعیت را ببین."
    ),
    "err.explain.permission_denied": (
        "علت: دسترسی خواندن یا نوشتن روی فایل یا پوشه مجاز نیست. "
        f"اگر تکرار شد، این پیام را برای {LRI}Muse{PDI} بفرست تا مجوز پوشه را بررسی کند."
    ),
    "err.explain.file_too_large_download": (
        f"علت: حجم فایل از سقف دانلود ربات تلگرام ({LRI}20 MB{PDI}) بیشتر است. "
        "فایل کوچک‌تر بفرست یا آن را به چند بخش تقسیم کن."
    ),
    "err.explain.file_too_large_upload": (
        f"علت: حجم فایل از سقف آپلود ربات تلگرام ({LRI}50 MB{PDI}) بیشتر است. "
        "نسخه کم‌حجم‌تر (مثلاً ضروری) بساز یا فایل را بخش‌بندی کن."
    ),
    "err.explain.network": (
        "علت: خطای ارتباط شبکه رخ داد و اتصال به سرور کامل نشد. "
        "معمولاً موقتی است؛ چند دقیقه صبر کن و یک بار دیگر امتحان کن."
    ),
    "err.explain.unknown": (
        "علت: دلیل دقیق این خطا مشخص نیست (خطای ناشناخته). "
        f"اگر دوباره تکرار شد، همین پیام را برای {LRI}Muse{PDI} بفرست یا دستور "
        f"{LRI}/doctor{PDI} را اجرا کن."
    ),
    # Heartbeat & adaptive sleep
    "hb.title": (
        "💓 <b>وضعیت ضربان و بیداری</b>\n"
        "حالت: <b>{mode}</b>\n"
        "دلیل سطح: {reason}\n"
        "زمان‌بندی پایش (Probe): {probe_state}\n"
        "وضعیت کران: {cron_status}\n"
        "آخرین بررسی واقعی: {last_real_probe} · امروز: {probes_today}\n"
        "دلیل ردشدن: {skip_reason}\n"
        "منطقه زمانی: {tz} · ساعت محلی: {local_time}\n"
        "انقضای اجاره فعال: {lease_expiry}\n"
        "آخرین تعامل مالک: {last_owner_ago} · تا قطع ۱۲ ساعته: {cutoff_remaining}\n"
        "آخرین ضربان حلقه: {last_hb}\n"
        "آخرین وقفه خواب: {last_gap}\n"
        "بیداری ۲۴ ساعت اخیر: {wakes_24h}\n"
        "صف پردازش‌شده در بیداری: {wake_processed} · سرریز صف: {overflow_n}\n"
        "آخرین خطا: {last_err_class}\n"
        "بررسی بعدی: {next_probe}"
    ),
    "hb.unproven_notice": (
        "⚠️ <b>یادداشت صداقت:</b> بیدارسازی خودکار از خواب هنوز در تست زنده اثبات نشده است. "
        "وقتی Muse خواب باشد، ربات تا بیدار شدن Muse پاسخ نمی‌دهد."
    ),
    "hb.mode.off": "خاموش (Kill Switch)",
    "hb.mode.awake": "بیدار (عادی)",
    "hb.mode.lease_active": "اجاره کامل فعال (پایش عادی)",
    "hb.mode.idle": "آماده‌باش کم‌مصرف (کاهش تدریجی نرخ)",
    "hb.mode.sleep_allowed": "خواب مجاز (بدون پایش)",
    "hb.mode.asleep_unknown": "خواب نامشخص",
    "hb.mode.probing": "در حال پایش",
    "hb.mode.degraded": "کار بدون پیشرفت (نیاز به بررسی)",
    "hb.mode.dormant_manual_wake": "غیرفعال ۱۲ ساعته (نیاز به بیداری دستی)",
    "hb.mode.provisioning_pending": "روشن — در انتظار راه‌اندازی پایش توسط Muse",
    "hb.mode.probe_broken": "روشن — پایش متوقف/خراب (پوشش بیداری کار نمی‌کند)",
    "hb.mode.probe_skipped": "روشن — کران فعال اما پایش واقعی رد شد",
    "hb.cron.running": "در حال اجرا (آخرین تیک {ago} پیش)",
    "hb.cron.stopped": "متوقف / قدیمی (آخرین تیک {ago} پیش)",
    "hb.cron.never": "هنوز اجرا نشده",
    "hb.probe.last_real": "{time} ({ago} پیش)",
    "hb.probe.last_real_never": "هرگز اجرا نشده",
    "hb.skip.none": "ندارد",
    "hb.probe.meta": "شناسه: {probe_id} · برنامه: {schedule}",
    "hb.probe.broken_fix": (
        "⚠️ <b>اقدام لازم:</b> پایش زمان‌بندی‌شده متوقف است؛ تا وقتی Muse دوباره بیدار نشود "
        f"و آن را تعمیر و با {LRI}probe-provisioned{PDI} ثبت نکند، پوشش بیداری فعال نیست."
    ),
    "hb.probe.stale_alert": (
        "⚠️ <b>پایش ضربان متوقف شد</b>\n"
        "ضربان روشن است، اما زمان‌بندی پایش کهنه/متوقف شده است و پوشش بیداری الان کار نمی‌کند.\n"
        "درخواست تعمیر خودکار ثبت شد؛ با بیداری بعدی Muse دوباره ساخته و تأیید می‌شود."
    ),
    "hb.reason.kill_switch": "ضربان با دستور خاموش شده است",
    "hb.reason.dormant_cutoff": "بیش از ۱۲ ساعت بدون تعامل مالک",
    "hb.reason.no_owner_interaction": "هنوز تعاملی از مالک ثبت نشده است",
    "hb.reason.explicit_awake": f"اجاره دستی {LRI}/awake{PDI} فعال است",
    "hb.reason.active_lease": "تعامل اخیر مالک در پنجره اجاره کامل",
    "hb.reason.active_task": "کار در حال اجرا یا یادآوری/تأیید پیش‌رو مانع خواب است",
    "hb.reason.idle_backoff": "اجاره کامل تمام شده؛ پایش با فاصله تدریجی تا آستانه خواب",
    "hb.reason.sleep_threshold": "سکوت از آستانه بیداری ({threshold} دقیقه) گذشت و کاری فعال نیست",
    "hb.reason.degraded_task": "کار فعال بیش از حد بدون پیشرفت مانده است",
    "hb.reason.timezone_unset": (
        f"منطقه زمانی مالک تنظیم نشده است ({LRI}TG_TIMEZONE{PDI} یا {LRI}/timezone{PDI})"
    ),
    "hb.reason.daily_wake_cap": "سقف روزانه بررسی‌های ضربان پر شده است",
    "hb.reason.interval_backoff": "در انتظار رسیدن فاصله بررسی بعدی",
    "hb.tz_warning": "⚠️ <b>هشدار منطقه زمانی:</b> {err}",
    "inbox.overflow_alert": (
        "⚠️ <b>ظرفیت صف ورودی پر شد:</b> {count} پیام اضافی با حفظ ترتیب به صف سرریز رفت "
        "(کل سرریز در انتظار: {total}). با عیب‌یابی بررسی کن."
    ),
    "inbox.overflow_dropped_alert": (
        "🚨 <b>سقف صف سرریز پر شد:</b> پس از رسیدن به حد {cap} پیام در صف، "
        "{dropped} پیام جدیدتر کنار گذاشته شد. وضعیت را با عیب‌یابی بررسی کن."
    ),
    "hb.awake.disabled": (
        f"🛑 ضربان غیرفعال است — ابتدا از {LRI}/heartbeat{PDI} روشنش کن تا اجاره بیداری فعال شود."
    ),
    "hb.btn.enable": "▶️ روشن کردن ضربان",
    "hb.btn.disable": "⏹ خاموش کردن ضربان",
    "hb.btn.refresh": "🔄 تازه‌سازی",
    "hb.btn.reset_routine": "🧹 بازنشانی الگوی یادگرفته‌شده",
    "hb.btn.reset_confirm": "✅ تأیید بازنشانی الگو",
    "hb.enabled": "💓 ضربان روشن شد.",
    "hb.disabled": "🛑 کلید اضطراری ضربان فعال شد — پایش بیداری متوقف شد.",
    "hb.awake.set": "🔋 اجاره بیداری تا {until} ({tz}) فعال شد.",
    "hb.awake.clamped": (
        "🔋 اجاره بیداری تا {until} ({tz}) تنظیم شد (محدود به سقف باقی‌مانده ۱۲ ساعته)."
    ),
    "hb.awake.off": "🌙 اجاره دستی بیداری لغو شد.",
    "hb.awake.usage": (
        f"قالب: <code>{LRI}/awake 2h{PDI}</code> یا <code>{LRI}/awake off{PDI}</code>"
    ),
    "hb.routine.reset": "🧹 الگوی محلی ساعات خواب بازنشانی شد.",
    # Settings & language
    "settings.title": "⚙️ <b>تنظیمات</b>",
    "settings.length": "📏 طول پاسخ: {value}",
    "settings.length.short": "کوتاه",
    "settings.length.normal": "عادی",
    "settings.length.detailed": "مفصل",
    "settings.language": "🌐 زبان: {value}",
    "settings.language.auto": "خودکار",
    "settings.language.fa": "فارسی",
    "settings.language.en": "English",
    "settings.actions": "{on} دکمه‌ها",
    "settings.suggest": "{on} پیشنهادها",
    "settings.effects": "{on} افکت",
    "settings.timer": "{on} ⏱ تایمر",
    "settings.stream": "{on} ⌨️ تایپ‌نما (چت خصوصی)",
    "settings.stream_locked": f"🔒 ⌨️ تایپ‌نما (قفل با {LRI}TG_NO_STREAM=1{PDI})",
    "settings.rich": "{on} 📄 پیام پیشرفته (Rich)",
    "settings.rich_locked": f"🔒 📄 پیام پیشرفته (قفل با {LRI}TG_NO_RICH=1{PDI})",
    "settings.quiet": "{on} 🌙 سکوت شب",
    "settings.auto_topic": "{on} 🗂 موضوع خودکار",
    "settings.auto_update": "{on} ⬆️ بررسی خودکار آپدیت",
    "settings.auto_apply": "{on} ⚡️ نصب خودکار آپدیت",
    "settings.update_interval": "⏱ فاصله بررسی آپدیت: {hours} ساعت",
    "settings.verbosity": "📢 جزئیات وضعیت: {value}",
    "settings.verbosity.quiet": "ساکت",
    "settings.verbosity.normal": "عادی",
    "settings.verbosity.verbose": "کامل",
    "settings.verbosity.log": "فقط لاگ",
    "settings.voice": "{on} 🎙 ورودی صوتی",
    "settings.voice_env_locked": f"🔒 🎙 ورودی صوتی (قفل با {LRI}TG_NO_VOICE=1{PDI})",
    "settings.close": "✔️ بستن",
    "verbose.title": "📢 <b>سطح جزئیات وضعیت</b>\nحالت فعلی: <b>{current}</b>",
    "verbose.updated": "📢 سطح جزئیات وضعیت به <b>{value}</b> تغییر کرد.",
    "verbose.usage": f"قالب: <code>{LRI}/verbose quiet|normal|verbose|log{PDI}</code>",
    "language.title": "🌐 <b>انتخاب زبان رابط</b>\nحالت فعلی: <b>{current}</b>",
    "language.btn.auto": "🤖 خودکار (Auto)",
    "language.btn.fa": "🇮🇷 فارسی",
    "language.btn.en": "🇬🇧 English",
    "language.updated": "🌐 زبان به <b>{value}</b> تغییر کرد.",
    "language.usage": f"قالب: <code>{LRI}/language auto|fa|en{PDI}</code>",
    # Thinking phases & real-stage status
    "thinking.initial": "📥 در صف برای Muse…",
    "thinking.phase.0": "🧠 در حال فکر کردن",
    "thinking.phase.1": "🔎 در حال بررسی",
    "thinking.phase.2": "✍️ در حال نوشتن",
    "thinking.phase.3": "⚙️ هنوز در حال کار",
    "thinking.timeout": "⚙️ کار هنوز ادامه دارد — نتیجه وقتی آماده شد ارسال می‌شود.",
    "thinking.timeout.working": "⚙️ کار هنوز در حال اجراست — نتیجه وقتی آماده شد ارسال می‌شود.",
    "thinking.timeout.asleep": (
        "💤 به نظر می‌رسد Muse خواب است — پیام در صف باقی می‌ماند تا Muse بیدار شود."
    ),
    "thinking.timeout.approval": ("🔐 هنوز منتظر تأیید درخواست باز است (باقی‌مانده: {remaining})."),
    "status.stage.queued": "📥 در صف برای Muse…",
    "status.stage.busy_queued": "📥 کار قبلی در حال انجام است — این پیام در صف قرار گرفت.",
    "status.stage.busy_tip": (f"💡 با {LRI}/verbose{PDI} می‌توانی سطح پیام‌های وضعیت را تنظیم کنی."),
    "status.stage.worker_running": "⚙️ Muse در حال انجام کار است…",
    "status.stage.running_tool": "🛠 در حال اجرای ابزار: {tool}",
    "status.stage.waiting_approval": ("🔐 منتظر تأیید شما در کارت Allow (باقی‌مانده: {remaining})."),
    "status.stage.waiting_approval_titled": (
        "🔐 منتظر تأیید شما برای «{title}» در کارت Allow (باقی‌مانده: {remaining})."
    ),
    "status.stage.muse_asleep_queued": (
        "💤 به نظر می‌رسد Muse خواب است — پیام در صف می‌ماند تا بیدار شود."
    ),
    "status.phase.queued": "پیام رسید و در صف قرار گرفت",
    "status.phase.busy_queued": "کار قبلی در حال انجام است — این پیام در صف قرار گرفت",
    "status.phase.asleep_queued": "پیام در صف ماند — Muse ممکن است خواب باشد",
    "status.phase.muse_woke": "Muse بیدار شد",
    "status.earlier_steps": f"<i>{LRI}+{{count}}{PDI} مرحله‌ی قبلی</i>",
    "status.final.completed_short": "✅ انجام شد ({duration})",
    "status.final.verbose_footer": "⏱ کل زمان: {duration}",
    "status.final.cancelled": "⏹ متوقف شد — {reason}",
    "status.final.failed": "❌ ناموفق — {reason}",
    "status.reason.cancelled_by_owner": "لغو توسط کاربر",
    "status.reason.timeout": "زمان انتظار به پایان رسید",
    "status.reason.failed_generic": "خطا در انجام کار",
    "thinking.btn.stop": "⏹ توقف",
    "stop.none": "✅ کار فعالی برای توقف نیست.",
    "stop.active": "⏹ متوقف شد — کار ناتمام ماند.",
    "stop.btn.continue": "▶️ ادامه بده",
    "stop.btn.restart": "🔄 از اول",
    "stop.already_done": "✅ آن کار قبلاً تمام شده بود.",
    # Modes
    "mode.image": "🎨 ساخت عکس",
    "mode.video": "🎬 ساخت ویدیو",
    "mode.code": "💻 کدنویسی",
    "mode.search": "🔎 جستجو",
    "mode.prompt": "{label} — توضیحت را بفرست:",
    "mode.btn.cancel": "❌ لغو",
    "mode.received": "✅ دریافت شد، در حال انجام…",
    "mode.cancelled": "❌ لغو شد.",
    "mode.expired": "⏰ زمان ارسال توضیح تمام شد.",
    # Files, history, find, export
    "files.empty": "📁 هنوز فایلی ارسال نشده.",
    "files.title": "📁 فایل‌های اخیر:",
    "files.default_name": "فایل",
    "files.missing": "این فایل دیگر در لیست اخیر نیست.",
    "history.title": "<b>🕘 تاریخچه اخیر</b>\n{lines}",
    "history.empty": "تاریخچه‌ای نیست.",
    "find.usage": f"قالب: <code>{LRI}/find{PDI} متن</code>",
    "find.empty": "🔍 چیزی پیدا نشد.",
    "find.title": "<b>🔍 نتایج</b>\n{lines}",
    "find.btn.jump": "↗️ پرش به پیام",
    "export.caption": "📤 <b>خروجی گفت‌وگو</b>",
    "export.title": "گفت‌وگو",
    "export.speaker.user": "شما",
    "export.speaker.assistant": "Muse",
    # Topics
    "topic.default_name": "موضوع تازه",
    "topic.auto_name": "گفت‌وگوی تازه · {stamp}",
    "topic.created": "🗂 موضوع «{name}» ساخته شد.",
    "topic.disabled": "🗂 موضوع‌ها برای این ربات فعال نیستند (از BotFather باید فعال شوند).",
    # Saved bookmarks & prompt templates
    "saved.empty": "⭐ چیزی ذخیره نشده.",
    "saved.title": "⭐ ذخیره‌شده‌ها:",
    "saved.added": "⭐ ذخیره شد.",
    "saved.deleted": "🗑 حذف شد.",
    "saved.missing": "این مورد دیگر موجود نیست.",
    "prompts.empty": f"📝 قالبی ذخیره نشده. با {LRI}/save{PDI} بساز.",
    "prompts.title": "📝 قالب‌های آماده:",
    "prompts.usage": f"قالب: <code>{LRI}/save{PDI} نام | متن</code>",
    "prompts.saved": "📝 قالب «{name}» ذخیره شد.",
    "prompts.deleted": "🗑 حذف شد.",
    "prompts.missing": "این قالب دیگر موجود نیست.",
    # Undo
    "undo.confirm": "↩️ آخرین پاسخ حذف شود؟\n<blockquote>{preview}</blockquote>",
    "undo.btn.yes": "✅ بله",
    "undo.btn.no": "❌ نه",
    "undo.empty": "پاسخی برای حذف نیست.",
    "undo.deleted": "↩️ حذف شد.",
    "undo.cancelled": "❌ لغو شد.",
    # Photo quick menu
    "photo.menu.prompt": "📷 با این عکس چه کار کنم؟",
    "photo.menu.desc": "📝 توضیح بده",
    "photo.menu.ocr": "🔤 خواندن متن",
    "photo.menu.edit": "🎨 ویرایش کن",
    "photo.menu.like": "✨ مشابه بساز",
    "photo.menu.no": "باشه، کاری انجام نمی‌دهم.",
    # Reminders
    "reminder.default_text": "یادآوری",
    "reminder.registered": "⏰ یادآوری ثبت شد.",
    "reminder.registered_at": "⏰ یادآوری برای ساعت {when} ثبت شد.",
    "reminder.usage": (
        f"قالب: <code>{LRI}/later 10m{PDI} متن</code> یا "
        f"<code>{LRI}/later{PDI} فردا ساعت ۹ متن</code>"
    ),
    "reminder.empty": "⏰ یادآوری فعالی نیست.",
    "reminder.title": "⏰ یادآوری‌ها:",
    "reminder.late_note": " (کمی دیر شد؛ Muse خواب بود)",
    "reminder.deliver": "⏰ <b>یادآوری:</b> {text}{late}",
    "reminder.btn.done": "✅ انجام شد",
    "reminder.btn.snooze": "⏰ +۱۰ دقیقه",
    "reminder.status.done": "✅ یادآوری انجام شد.",
    "reminder.status.close": "✅ یادآوری بسته شد.",
    "reminder.status.snz": "⏰ یادآوری ۱۰ دقیقه به تعویق افتاد.",
    "reminder.status.del": "🗑 یادآوری حذف شد.",
    # Approvals
    "approval.risk.low": "کم",
    "approval.risk.medium": "متوسط",
    "approval.risk.high": "بالا",
    "approval.card": "⚠️ <b>تأیید لازم است: {title}</b>\n{details}\n<i>سطح خطر: {risk}</i>",
    "approval.card_scoped": (
        "⚠️ <b>تأیید لازم است: {title}</b>\n"
        "{details}\n"
        "دامنه: <code>{scope}</code>\n"
        "{session_note}"
        "<i>سطح خطر: {risk} · اعتبار کارت تا {expires}</i>"
    ),
    "approval.session_scope": "اجازهٔ نشست فقط برای {scope} تا {until}\n",
    "approval.high_risk_note": "این کار پرخطر است و هر بار تأیید تازه لازم دارد.\n",
    "approval.btn.once": "✅ یک بار",
    "approval.btn.session": "✅ این نشست",
    "approval.btn.deny": "❌ رد",
    "approval.resolved.once": "✅ یک بار تأیید شد: {title}",
    "approval.resolved.session": "✅ برای همین کار تا {until} تأیید شد: {scope}",
    "approval.resolved.deny": "❌ رد شد: {title}",
    "approval.mismatch": "این دکمه با کارت تأیید فعال مطابقت ندارد.",
    "approval.expired": "این درخواست تأیید منقضی شده.",
    "approval.notify.with_reason": (
        "🔐 <b>نیاز به تأیید در اپ Muse: {site}</b>\n"
        "دلیل: {reason}\n"
        "برای تأیید یا رد، اپ Muse را باز کن — این کارت از داخل تلگرام قابل تأیید نیست."
    ),
    "approval.notify.simple": (
        "🔐 <b>نیاز به تأیید در اپ Muse: {site}</b>\n"
        "برای تأیید یا رد، اپ Muse را باز کن — این کارت از داخل تلگرام قابل تأیید نیست."
    ),
    "approval.notify.btn_open_app": "📲 باز کردن اپ Muse",
    "status.stage.waiting_approval_muse": (
        "🔐 منتظر تأیید در اپ Muse برای «{site}» (باقی‌مانده: {remaining})"
    ),
    "status.approval.approved": "تأیید شد: {site}",
    "status.approval.denied": "رد شد: {site}",
    "status.approval.expired": "درخواست «{site}» بدون پاسخ منقضی شد",
    # Secure link, secret guard, voice lock
    "secure_link.body": (
        "🔐 برای اتصال <b>{service}</b> روی دکمه زیر بزن و اطلاعات را فقط در فرم امن وارد کن. "
        "هرگز در چت نفرست."
    ),
    "secure_link.btn.open": "🔐 فرم امن",
    "secure_link.btn.done": "✅ وارد کردم",
    "secret.deleted": "🗑 حذف شد — اطلاعات محرمانه را فقط از فرم امن وارد کن، هرگز در چت نفرست.",
    "secret.manual_delete": (
        "⚠️ این پیام حاوی اطلاعات محرمانه است؛ خودت همین حالا حذفش کن و فقط از فرم امن واردش کن."
    ),
    "voice.locked": "🔒 ورودی صوتی خاموش است — لطفاً تایپ کن.",
    "voice.locked_set": "🔒 ورودی صوتی قفل شد.",
    "voice.unlocked": "🎙 ورودی صوتی فعال شد (فایل‌ها برای تبدیل به متن دانلود و تحویل می‌شوند).",
    "voice.unlock_failed": (
        "⚠️ ورودی صوتی باز نشد چون مسیر تحویل آماده نیست ({reason}). قفل فعال ماند."
    ),
    "voice.status": "🎙 وضعیت صوت: <b>{state}</b>\nآمادگی تحویل: {ready}",
    "voice.state.locked": "قفل 🔒",
    "voice.state.unlocked": "باز 🎙",
    "voice.ready.yes": "آماده ✅",
    "voice.ready.no": "ناموفق ⚠️ ({reason})",
    "voice.usage": f"قالب: <code>{LRI}/voice status|on|off|reply off|auto|always{PDI}</code>",
    "voice.download_failed": (
        "⚠️ <b>دانلود فایل صوتی انجام نشد</b>\n"
        "{explanation}\n"
        "فایل صوتی به صف پردازش اضافه نشد.\n"
        "جزئیات فنی: <code>{reason}</code>"
    ),
    "voice.forwarded_unavailable": (
        "⚠️ <b>دریافت این پیام صوتی فورواردشده ممکن نبود</b>\n"
        "{explanation}\n"
        "فایل صوتی به صف پردازش اضافه نشد.\n"
        "جزئیات فنی: <code>{reason}</code>"
    ),
    # Answer actions, suggestions, timer, file fallback, reactions, inline
    "action.regen": "🔄 دوباره",
    "action.short": "✂️ کوتاه‌تر",
    "action.long": "📖 بیشتر",
    "action.file": "📄 فایل",
    "action.save": "⭐ ذخیره",
    "action.translate": "🌐 ترجمه",
    "suggestion.expired": "این پیشنهاد منقضی شده.",
    "timer.footer": "\n\n✅ انجام شد · ⏱ {duration}",
    "file.default_title": "پاسخ کامل",
    "file.summary_caption": "<b>{title}</b>\n<i>متن کامل در فایل پیوست است.</i>",
    "code.default_title": "کد",
    "reaction.thumbs_down": "متأسفم که خوب نبود. چه کار کنم؟",
    "reaction.btn.regen": "🔄 تلاش دوباره",
    "reaction.btn.long": "📖 توضیح بیشتر",
    "inline.ask": "🧠 بپرس",
    "inline.tr": "🌐 ترجمه",
    "inline.rw": "✍️ بازنویسی",
    "inline.srch": "🔎 جستجو",
    # Wake, nudge, callbacks, self-test
    "wake.notice": "🟡 شنونده فعال شد (وضعیت Muse هنوز تأیید نشده است).",
    "nudge.allow": ("⚙️ کار در حال انجام است — هنوز هیچ کارت تأییدی در انتظار نیست."),
    "callback.stale": "این دکمه دیگر فعال نیست.",
    "selftest.running": "🧪 در حال خودآزمایی…",
    "selftest.send": "🧪 تست ارسال",
    "selftest.edit": "🧪 تست ویرایش",
    "selftest.broken_html": "<b>خراب",
    "selftest.summary": ("🧪 <b>{ratio} قبول</b>\n<blockquote expandable>{lines}</blockquote>"),
    "profile.short.online": "Muse خصوصی — آنلاین (تأییدشده، جهانی)",
    "profile.short.offline": "Muse خصوصی — آفلاین/نامشخص (جهانی)",
    "selftest.btn.rerun": "🔄 اجرای دوباره",
    # Safe self-update
    "update.up_to_date": "✅ پل به‌روز است (نسخه فعلی: {current} · آخرین نسخه: {latest}).",
    "update.already_latest": (
        "نسخه فعلی ({current}) جدیدتر یا برابر با نسخه منتشرشده ({latest}) است."
    ),
    "update.downgrade_refused": (
        "⛔️ بازگشت به نسخه قدیمی‌تر ({target} ← {current}) به‌صورت خودکار انجام نمی‌شود."
    ),
    "update.available": (
        "⬆️ <b>نسخه جدید در دسترس است</b>\n"
        "فعلی: {current}\n"
        "جدید: {latest} ({tag})\n\n"
        "<b>خلاصه تغییرات:</b>\n{changelog}"
    ),
    "update.major_warning": (
        "\n\n⚠️ <b>تغییر نسخه اصلی (Major):</b> این ارتقا هرگز خودکار نصب نمی‌شود "
        "و نیاز به تأیید مستقیم تو دارد."
    ),
    "update.confirm_prompt": (
        "❓ <b>تأیید نصب به‌روزرسانی</b>\n"
        "نسخه فعلی: {current}\n"
        "نسخه هدف: {latest} ({tag})\n"
        "شناسه کامیت: {sha}\n"
        "چکیده SHA-256: {digest}\n"
        "امضاکننده تأییدشده: {signer}\n\n"
        "<b>خلاصه تغییرات:</b>\n{changelog}{warning}\n\n"
        "مراحل امن: دانلود از کامیت ثابت ← بررسی امضا و هش ← بررسی ایستا در محیط محدود ← "
        "پشتیبان‌گیری ← جایگزینی ← راه‌اندازی مجدد ← بررسی سلامت (با بازگشت خودکار در صورت خطا)."
    ),
    "update.check_failed": (
        "⚠️ <b>بررسی به‌روزرسانی ناموفق بود</b>\n"
        "{explanation}\n"
        "نسخه فعلی دست‌نخورده ماند.\n"
        "جزئیات فنی: <code>{error}</code>"
    ),
    "update.confirm_expired": (
        "⚠️ این دکمه تأیید منقضی یا نامعتبر است. لطفاً دوباره دستور {cmd} را اجرا کن."
    ),
    "update.unsigned_refused": (
        "⛔️ نصب متوقف شد: امضا یا تأییدیه معتبر برای این نسخه پیدا نشد ({reason})."
    ),
    "update.auto_unsigned_refused": (
        "⛔️ به‌روزرسانی خودکار انجام نشد چون نسخه {tag} امضای معتبر ندارد ({reason})."
    ),
    "update.applying": "⏳ در حال دریافت، بررسی و نصب نسخه {tag}…",
    "update.applied": (
        "✅ <b>به‌روزرسانی انجام شد</b>\n"
        "از {from_ver} به {to_ver}\n"
        "راستی‌آزمایی: {verify_mode} ({verify_detail})\n"
        "نسخه پشتیبان تا اولین تعامل موفق بعد از بررسی سلامت نگه داشته می‌شود."
    ),
    "update.applied_restart_pending": (
        "✅ <b>فایل‌های نسخه جدید نصب شدند (در انتظار راه‌اندازی مجدد)</b>\n"
        "از {from_ver} به {to_ver}\n"
        "راستی‌آزمایی: {verify_mode} ({verify_detail})\n"
        f"سرویس شنونده تا چند لحظه دیگر با محیط تازه راه‌اندازی مجدد می‌شود؛ "
        f"برای اطمینان از نسخه فعال، چند ثانیه دیگر {LRI}/status{PDI} را بزن.\n"
        "نسخه پشتیبان تا تأیید سلامت نگه داشته می‌شود."
    ),
    "update.aborted": (
        "⚠️ <b>به‌روزرسانی پیش از تغییر کد متوقف شد</b>\n"
        "{explanation}\n"
        "نسخه فعلی ({from_ver}) دست‌نخورده ماند.\n"
        "جزئیات فنی: <code>{error}</code>"
    ),
    "update.rolled_back": (
        "↩️ <b>به‌روزرسانی ناموفق بود و خودکار به نسخه قبل بازگشت داده شد</b>\n"
        "{explanation}\n"
        "نسخه فعال: {from_ver} (هدف: {to_ver})\n"
        "جزئیات فنی: <code>{error}</code>"
    ),
    "update.rollback_failed": (
        "🔴 <b>خطای بحرانی در بازگشت خودکار</b>\n"
        "{explanation}\n"
        "نسخه قبلی: {from_ver} · هدف: {to_ver}\n"
        "جزئیات فنی: <code>{error}</code>"
    ),
    "update.auto_notify": (
        "⬆️ <b>به‌روزرسانی جدید پیدا شد</b>\n"
        "فعلی: {current}\n"
        "جدید: {latest} ({tag})\n\n"
        "<b>خلاصه تغییرات:</b>\n{changelog}{warning}"
    ),
    "update.auto_applied": (
        "✅ <b>به‌روزرسانی خودکار انجام شد</b>\n"
        "از {from_ver} به {to_ver}\n"
        "راستی‌آزمایی: {verify_mode}"
    ),
    "update.auto_rolled_back": (
        "↩️ <b>به‌روزرسانی خودکار شکست خورد و بازگشت داده شد</b>\n"
        "{explanation}\n"
        "نسخه فعال: {from_ver} (هدف: {to_ver})\n"
        "جزئیات فنی: <code>{error}</code>"
    ),
    "update.cancelled": "❌ به‌روزرسانی لغو شد.",
    "update.dismissed": "👌 باشه، فعلاً بررسی شد.",
    "update.btn.apply": "⬆️ نصب {tag}",
    "update.btn.confirm": "✅ تأیید و نصب {tag}",
    "update.btn.cancel": "❌ لغو",
    "update.btn.later": "🕒 فعلاً نه",
    # Security fences & expiring group allowances
    "security.private_only": "🔒 این دستور فقط در گفت‌وگوی خصوصی مالک در دسترس است.",
    "security.private_only_alert": "🔒 فقط در چت خصوصی مالک مجاز است.",
    "panel.btn.groups": "👥 گروه‌های مجاز",
    "panel.groups.title": "👥 <b>گروه‌های مجاز فعال (موقتی و محدود به فراخوانی)</b>\n{lines}",
    "panel.groups.empty": "هیچ گروهی در حال حاضر مجوز پاسخ‌گویی فعال ندارد.",
    "panel.groups.btn.revoke_one": "🗑 لغو {label}",
    "panel.groups.btn.revoke_all": "🗑 لغو همه گروه‌ها",
    "panel.groups.revoked_one": "✅ مجوز گروه {chat_id} لغو شد.",
    "panel.groups.revoked_all": "✅ مجوز {count} گروه فعال لغو شد.",
    # Privacy & retention
    "privacy.header": "🔒 <b>حریم خصوصی و نگهداری داده</b>\n{retention}\n\n{rows}",
    "privacy.retention_line": (
        f"نگهداری: تاریخچه {LRI}{{history_days}}d{PDI} · آرشیو {LRI}{{archive_days}}d{PDI} · "
        f"صف خطا {LRI}{{dlq_days}}d{PDI}"
    ),
    "privacy.row": "• {label}: {count} مورد · {size} · قدیمی‌ترین: {oldest}",
    "privacy.oldest_none": "—",
    "privacy.class.history": "تاریخچه",
    "privacy.class.archive": "آرشیو ورودی",
    "privacy.class.dead_letter": "صف خطا",
    "privacy.class.dropped": "گزارش ردشده‌ها",
    "privacy.class.all": "همه موارد بالا",
    "privacy.btn.purge_history": "🗑 پاک تاریخچه",
    "privacy.btn.purge_archive": "🗑 پاک آرشیو",
    "privacy.btn.purge_dlq": "🗑 پاک صف خطا",
    "privacy.btn.purge_dropped": "🗑 پاک ردشده‌ها",
    "privacy.btn.purge_all": "🧹 پاک‌سازی همه",
    "privacy.btn.cycle_ret": "⏱ تغییر مدت نگهداری",
    "privacy.btn.confirm": "✅ بله، پاک کن",
    "privacy.btn.cancel": "❌ لغو",
    "privacy.confirm_prompt": (
        "⚠️ <b>تأیید پاک‌سازی</b>\n"
        "مطمئنی می‌خواهی «{label}» را برای همیشه پاک کنی؟\n"
        "تنظیمات، یادآورها، ذخیره‌شده‌ها و آفست دست‌نخورده می‌مانند."
    ),
    "privacy.purged": "✅ پاک‌سازی «{label}» انجام شد ({count} مورد).",
    "privacy.cancelled": "↩️ پاک‌سازی لغو شد.",
    # Phase 5A: onboarding, about, redesigned menu, sectioned settings, honest status & suggestions
    "onboarding.welcome": (
        "سلام! من <b>Buddy</b> هستم 🤝\n\n"
        "<b>چیزهایی که بهتر است بدانی:</b>\n"
        "• این پل غیررسمی و فقط برای خودِ تو است (بقیه هیچ پاسخی نمی‌گیرند).\n"
        "• وقتی Muse خواب است، پیام‌ها در صف می‌مانند تا بیدار شود.\n"
        "• دستورهای داخلی رایگان‌اند، اما پیام‌های عادی از سهمیه Muse کم می‌کنند.\n"
        "• کارت‌های اجازه/ورود/پرداختِ اپ Muse فقط داخل اپ Muse تأیید می‌شوند.\n"
        "• ورودی صوتی به‌صورت پیش‌فرض قفل است.\n\n"
        "برای شروع یکی از این کارها را بزن:"
    ),
    "onboarding.btn.test": "🧪 آزمایش پیام",
    "onboarding.btn.language": "🌐 زبان",
    "onboarding.btn.status": "📡 وضعیت",
    "onboarding.btn.help": "❓ راهنما",
    "onboarding.test_ok": "✅ پیام آزمایشی درست کار کرد (بدون مصرف سهمیه).",
    "about.body": (
        "ℹ️ <b>درباره و محدودیت‌ها</b>\n"
        "• پل غیررسمی و خصوصی بین تلگرام و Muse (فقط مالک).\n"
        "• اگر Muse خواب باشد، پیام‌ها تا زمان بیدار شدن در صف می‌مانند.\n"
        "• دستورهای داخلی بدون مصرف سهمیه اجرا می‌شوند.\n"
        "• مجوزها، ورود و پرداختِ اپ Muse فقط داخل اپ Muse تأیید می‌شوند.\n"
        "• ورودی صوتی تا وقتی خودت باز نکنی قفل است."
    ),
    "menu.btn.new": "🆕 گفت‌وگوی تازه",
    "menu.btn.reminders": "⏰ یادآورها",
    "menu.btn.history": "📜 تاریخچه",
    "menu.btn.about": "ℹ️ درباره و محدودیت‌ها",
    "menu.btn.back": "↩️ بازگشت به منو",
    "settings.hub.body": (
        "⚙️ <b>تنظیمات</b>\n"
        "یک بخش را انتخاب کن:\n"
        "زبان: {lang_label} · نمایش: {verbosity} · سکوت: {quiet}"
    ),
    "settings.sec.conversation.btn": "💬 گفت‌وگو",
    "settings.sec.conversation.body": (
        "💬 <b>گفت‌وگو</b>\nزبان رابط، اندازه پاسخ و قفل ورودی صوتی را تنظیم کن."
    ),
    "settings.sec.display.btn": "🖥 نمایش وضعیت",
    "settings.sec.display.body": (
        "🖥 <b>نمایش وضعیت</b>\nروش نمایش پیشرفت کار، تایمر و پیام پیشرفته را مشخص کن."
    ),
    "settings.sec.notifications.btn": "🔔 اعلان‌ها",
    "settings.sec.notifications.body": ("🔔 <b>اعلان‌ها</b>\nساعات سکوت و افکت پیام‌ها را تنظیم کن."),
    "settings.sec.system.btn": "⚙️ سیستم",
    "settings.sec.system.body": (
        "⚙️ <b>سیستم</b>\nبه‌روزرسانی خودکار و ساخت خودکار موضوع را تنظیم کن."
    ),
    "settings.sec.advanced.btn": "🧰 پیشرفته",
    "settings.sec.advanced.body": (
        "🧰 <b>پیشرفته</b>\nدکمه‌های پایین پاسخ، پیشنهادها و گزینه‌های اختیاری."
    ),
    "settings.btn.back": "↩️ بازگشت به تنظیمات",
    "settings.pick.length.title": "📝 <b>اندازه پاسخ</b>\nگزینه دلخواه را انتخاب کن:",
    "settings.pick.interval.title": "⏱ <b>فاصله بررسی آپدیت</b>\nبازه را انتخاب کن:",
    "settings.pick.quiet_from.title": "🕘 <b>شروع ساعات سکوت</b>\nساعت را انتخاب کن:",
    "settings.pick.quiet_to.title": "🕖 <b>پایان ساعات سکوت</b>\nساعت را انتخاب کن:",
    "settings.quiet_range": f"🌙 سکوت شب: {{on}} ({LRI}{{start}}–{{end}}{PDI})",
    "settings.quiet_from.btn": f"🕘 شروع: {LRI}{{time}}{PDI}",
    "settings.quiet_to.btn": f"🕖 پایان: {LRI}{{time}}{PDI}",
    "settings.wake_notice": "{on} 🔔 اعلان بیداری",
    "settings.ephemeral": "{on} 💨 پیام موقت",
    "settings.ephemeral_locked": f"🔒 💨 پیام موقت (قفل با {LRI}TG_NO_EPHEMERAL=1{PDI})",
    "settings.interval_opt": "هر {hours} ساعت",
    "status.summary": (
        "📡 <b>وضعیت پل</b>\n"
        "{verdict}\n\n"
        "{next_step}\n\n"
        "ربات: {bot}\n"
        "صف: {queue_state}\n"
        "مجوزهای فعال: {grants}"
    ),
    "status.btn.tech": "🔧 جزئیات فنی",
    "panel.btn.tech": "🔧 جزئیات فنی",
    "status.next.normal": "همه‌چیز مرتب است؛ پیام بعدی را بفرست.",
    "status.next.listener_only": (
        "شنونده بیدار است ولی فعالیت تازه از Muse دیده نشده؛ پیام‌ها در صف می‌مانند تا بیدار شود."
    ),
    "status.next.waiting_wake": "پیام‌ها در صف می‌مانند و وقتی Muse بیدار شود بررسی می‌شوند.",
    "status.next.rate_limited": "چند لحظه صبر کن؛ تلگرام موقتاً محدودیت سرعت گذاشته است.",
    "status.next.auth_error": "اتصال توکن ربات مشکل دارد و باید دوباره تنظیم شود.",
    "status.next.conflict": f"تداخل دریافت ({LRI}409{PDI})؛ فقط یک شنونده باید فعال باشد.",
    "status.next.degraded": (
        "ارتباط موقتاً ناپایدار است؛ جزئیات فنی را ببین یا کمی بعد دوباره چک کن."
    ),
    "status.next.dormant": "پل در خواب طولانی است؛ برای بیدار کردن یک پیام تازه بفرست.",
    "status.next.tz_invalid": f"منطقه زمانی معتبر نیست؛ با {LRI}/timezone{PDI} تنظیمش کن.",
    "cmd.unknown_suggest": "دستور ناشناخته است. منظورت {suggestion} بود؟",
    "cmd.unknown.btn.try": "▶️ {cmd}",
    "cmd.unknown.btn.help": "❓ راهنما",
    "status.phase.working": "در حال انجام",
    # Phase 5B: timezone picker, voice buttons, reminder ergonomics
    "tz.picker_title": (
        "🌍 <b>منطقه زمانی</b>\n"
        f"الان: {LRI}{{tz}}{PDI} ({LRI}{{local_time}}{PDI})\n"
        f"یک شهر را انتخاب کن یا دستی بفرست: <code>{LRI}/timezone Area/City{PDI}</code>"
    ),
    "tz.city.asia_tehran": "تهران",
    "tz.city.europe_istanbul": "استانبول",
    "tz.city.asia_dubai": "دبی",
    "tz.city.europe_london": "لندن",
    "tz.city.europe_berlin": "برلین",
    "tz.city.america_new_york": "نیویورک",
    "tz.city.america_los_angeles": "لس‌آنجلس",
    "tz.city.asia_tokyo": "توکیو",
    "tz.city.australia_sydney": "سیدنی",
    "tz.city.utc": f"{LRI}UTC{PDI}",
    "settings.timezone": f"🌍 منطقه زمانی: {LRI}{{tz}}{PDI}",
    "voice.btn.enable": "🎙 فعال کردن صوت",
    "voice.btn.disable": "🔒 قفل کردن صوت",
    "reminder.parse_error": (
        "⏰ زمان «{bad}» را متوجه نشدم.\n"
        f"مثال‌های نزدیک: <code>{LRI}/later 10m{PDI} متن</code>، "
        f"<code>{LRI}/later 2h{PDI} تماس</code>، "
        f"<code>{LRI}/later{PDI} فردا ساعت ۹ جلسه</code>"
    ),
    "reminder.missing_text": (
        "⏰ زمان ({when}) را فهمیدم، ولی متن یادآوری را ننوشتی.\n"
        f"مثال: <code>{LRI}/later 10m{PDI} تماس با علی</code>"
    ),
    "reminder.registered_full": "⏰ یادآوری ثبت شد: {when} — {text}",
    "reminder.day.today": "امروز",
    "reminder.day.tomorrow": "فردا",
    # Phase 5B: relative time, pagination, delete confirmation
    "rel.just_now": "الان",
    "rel.min_ago": "{n} دقیقه پیش",
    "rel.hr_ago": "{n} ساعت پیش",
    "rel.day_ago": "{n} روز پیش",
    "pager.older": "⬅️ قدیمی‌تر",
    "pager.newer": "تازه‌تر ➡️",
    "pager.page": "صفحه {page} از {total}",
    "files.kind.document": "سند",
    "files.kind.photo": "عکس",
    "files.kind.video": "ویدیو",
    "files.kind.animation": "انیمیشن",
    "files.row": "{idx}. <b>{name}</b>\n<i>{meta}</i>",
    "files.title_paged": "📁 <b>فایل‌های اخیر</b> ({page})\n{lines}",
    "find.btn.jump_num": "↗️ {idx}. {label}",
    "find.title_paged": "<b>🔍 نتایج</b> ({page})\n{lines}",
    "history.title_paged": "<b>🕘 تاریخچه</b> ({page})\n{lines}",
    "saved.del_confirm": "🗑 این مورد ذخیره‌شده حذف شود؟\n<blockquote>{preview}</blockquote>",
    "saved.del_btn_yes": "✅ بله، حذف شود",
    "saved.del_btn_no": "↩️ انصراف",
    "saved.del_cancelled": "حذف لغو شد.",
    "prompts.del_confirm": "🗑 قالب «{name}» حذف شود؟",
    "prompts.del_btn_yes": "✅ بله، حذف شود",
    "prompts.del_btn_no": "↩️ انصراف",
    "prompts.del_cancelled": "حذف قالب لغو شد.",
    # Phase 5B: approval scope label, notification tiers
    "approval.btn.session_scoped": "✅ نشست: {scope}",
    "settings.notify_answers": "{on} زنگ پاسخ نهایی",
    "settings.notify_approvals": "{on} زنگ کارت تأیید",
    "settings.notify_reminders": "{on} زنگ یادآوری‌ها",
    "settings.reminder_quiet_hours": "{on} سکوت یادآوری در ساعات سکوت",
    # Phase 5B: modes, summary prompt, photo quick menu
    "mode.received_labeled": "✅ {label} — دریافت شد، در حال انجام…",
    "mode.summary": "📋 خلاصه‌سازی",
    "summary.prompt": "📋 چه چیزی را خلاصه کنم؟ متن را بفرست یا گفت‌وگوی اخیر را انتخاب کن:",
    "summary.btn.recent": "📄 گفت‌وگوی اخیر",
    "summary.recent_queued": "📋 در حال خلاصه‌سازی گفت‌وگوی اخیر…",
    "photo.menu.send": "📤 همین‌طوری بفرست",
    "photo.menu.cancel": "✖️ کاری نکن",
    "photo.menu.sent": "📤 عکس برای Muse فرستاده شد.",
    "photo.attached_note": "📷 به عکس اخیر پیوست شد",
    # Phase 5B: /new, /topic, inline, export, /test plain labels, doctor mode strings
    "cmd.new.grants_revoked_n": "🔐 {count} مجوز نشست قبلی لغو شد.",
    "cmd.new.grants_reset": "🔐 مجوزهای نشست قبلی پاک شدند.",
    "topic.no_permission": "🗂 ربات اجازه ساخت موضوع در این چت را ندارد.",
    "topic.failed_reason": (
        "🗂 <b>ساخت موضوع انجام نشد</b>\n{explanation}\nجزئیات فنی: <code>{reason}</code>"
    ),
    "inline.placeholder": "⏳ {mode} — در حال انجام…",
    "export.caption_detail": "📤 <b>خروجی گفت‌وگو</b> · {count} پیام ({date_range})",
    "export.date_empty": "بدون پیام",
    "selftest.chk.getMe": "اتصال به تلگرام",
    "selftest.chk.send": "ارسال پیام",
    "selftest.chk.edit": "ویرایش پیام",
    "selftest.chk.reaction": "ثبت واکنش",
    "selftest.chk.typing": "نمایش در حال نوشتن",
    "selftest.chk.html_fallback": f"پشتیبان متن ساده ({LRI}HTML{PDI})",
    "selftest.chk.html_split": "تقسیم پیام طولانی",
    "selftest.chk.heartbeat": "ضربان شنونده",
    "doctor.update.mode.auto_apply": "نصب خودکار",
    "doctor.update.mode.notify": "فقط اعلان",
    "doctor.update.mode.off": "خاموش",
    "doctor.update.backup.confirmed": "تأییدشده",
    "doctor.update.backup.held": "نگه‌داری‌شده",
    # Phase 6A-1: voice transcript echo, doc/forward quick menus, /queue, wake batching
    "transcript.echo": "🎙 <b>متن ویس:</b>\n{text}",
    "transcript.echo_dur": "🎙 <b>متن ویس ({duration}):</b>\n{text}",
    "transcript.btn.summarize": "📋 خلاصه",
    "transcript.btn.reply": "↩️ پاسخ",
    "transcript.btn.save": "🔖 ذخیره",
    "transcript.queued.sum": "📋 درخواست خلاصه‌سازی متن ویس در صف قرار گرفت.",
    "transcript.queued.reply": "↩️ درخواست پاسخ به متن ویس در صف قرار گرفت.",
    "doc.menu.prompt": "📄 با فایل {name} چه کار کنم؟",
    "fwd.menu.prompt": "↪️ با این پیام فورواردی از {origin} چه کار کنم؟",
    "fwd.menu.prompt_plain": "↪️ با این پیام فورواردی چه کار کنم؟",
    "qm.btn.sum": "📋 خلاصه",
    "qm.btn.ext": "🔎 استخراج",
    "qm.btn.tr": "🌐 ترجمه",
    "qm.btn.save": "🔖 ذخیره",
    "qm.btn.send": "📤 بفرست",
    "qm.btn.no": "✖️ بی‌خیال",
    "qm.no": "باشه، کاری انجام نمی‌دهم.",
    "qm.queued.sum": "📋 درخواست خلاصه‌سازی در صف قرار گرفت.",
    "qm.queued.ext": "🔎 درخواست استخراج نکات در صف قرار گرفت.",
    "qm.queued.tr": "🌐 درخواست ترجمه در صف قرار گرفت.",
    "qm.queued.send": "📤 برای Muse در صف قرار گرفت.",
    "qm.attached_note": "📎 به پیام اخیر پیوست شد",
    "queue.title": "📥 <b>صف انتظار ({count})</b>",
    "queue.overflow_note": "⚠️ {count} پیام در سرریز است.",
    "queue.asleep_hint": ("💤 Muse الان تأییدشده آنلاین نیست — پیام‌ها در صف می‌مانند تا بیدار شود."),
    "queue.empty": "📥 <b>صف خالی است.</b> پیام منتظری وجود ندارد.",
    "queue.active_note": "⚙️ {count} کار فعال در حال اجراست.",
    "queue.item_no_text": "(بدون متن)",
    "queue.more_note": "و {count} مورد دیگر…",
    "queue.btn.cancel_item": "✖ لغو {idx}",
    "queue.btn.refresh": "🔄 تازه‌سازی",
    "queue.btn.clear_all": "🗑 پاک‌سازی صف",
    "queue.clear_confirm": "⚠️ مطمئنی همه {count} پیام منتظر از صف حذف شوند؟",
    "queue.clear_btn_yes": "بله، پاک کن",
    "queue.clear_btn_no": "انصراف",
    "queue.cancelled_one": "✖ پیام از صف حذف شد.",
    "queue.cleared_all": "🗑 {count} پیام از صف پاک شد.",
    "queue.already_drained": "این پیام قبلاً به Muse تحویل داده شده است.",
    "queue.btn.view": "📥 صف انتظار",
    "queue.asleep_ack": (
        "💤 Muse ممکن است الان خواب باشد — پیام‌هایت در صف می‌مانند و وقتی بیدار شود بررسی می‌شوند."
    ),
    "queue.wake_batch": "🌅 Muse بیدار شد و {count} پیام در صف را هم‌زمان دریافت کرد.",
    # Phase 6A-2: recurring reminders, pinned dashboard, find/history filters, topic lifecycle
    "reminder.recur.daily": "روزانه",
    "reminder.recur.weekdays": "روزهای کاری",
    "reminder.recur.weekly": "هفتگی",
    "reminder.registered_recur": "⏰ یادآوری {recur} ثبت شد: {when} — {text}",
    "reminder.btn.snooze_10": "⏰ +۱۰د",
    "reminder.btn.snooze_60": "⏰ +۱س",
    "reminder.btn.snooze_tom": "🌅 فردا",
    "reminder.btn.edit": "✏️",
    "reminder.btn.back": "↩️ برگشت",
    "reminder.snooze.pick": "⏰ چقدر به تعویق بیفتد؟\n<i>{text}</i>",
    "reminder.status.snz_10": "⏰ یادآوری ۱۰ دقیقه به تعویق افتاد ({when}).",
    "reminder.status.snz_60": "⏰ یادآوری ۱ ساعت به تعویق افتاد ({when}).",
    "reminder.status.snz_tom": "⏰ یادآوری به فردا منتقل شد ({when}).",
    "reminder.status.done_next": "✅ این نوبت انجام شد · بعدی: {when}",
    "reminder.edit.prompt": (
        "✏️ زمان یا متن تازه برای این یادآوری را بفرست:\n<i>{text}</i>\n"
        f"مثال: <code>{LRI}هر روز ۹:۳۰ ورزش{PDI}</code> یا فقط متن تازه"
    ),
    "reminder.edit.updated": "✏️ یادآوری ویرایش شد: {when} — {text}",
    "reminder.edit.updated_recur": "✏️ یادآوری {recur} ویرایش شد: {when} — {text}",
    "reminder.edit.not_found": "⏰ این یادآوری پیدا نشد.",
    "dash.title": "📌 <b>داشبورد زنده Muse</b>",
    "dash.line.presence": "📡 پل: {listener} · Muse: {muse}",
    "dash.line.queue": "📥 صف: {queued} منتظر · {active} فعال",
    "dash.line.queue_ovf": "📥 صف: {queued} منتظر ({overflow} سرریز) · {active} فعال",
    "dash.line.reminder": "⏰ یادآوری بعدی: {summary}",
    "dash.line.reminder_none": "ندارد",
    "dash.line.heartbeat": "💓 ضربان: {state}",
    "dash.hb.off": "خاموش",
    "dash.updated": "<i>به‌روزرسانی: {clock}</i>",
    "dash.pin_failed": "<i>⚠️ سنجاق پیام انجام نشد — ولی همین پیام زنده به‌روز می‌شود.</i>",
    "dash.unpinned": "📌 داشبورد از سنجاق برداشته شد و به‌روزرسانی خودکارش متوقف شد.",
    "dash.not_pinned": "📌 داشبورد سنجاق‌شده‌ای فعال نیست.",
    "dash.btn.refresh": "🔄 تازه‌سازی",
    "dash.btn.queue": "📥 صف",
    "dash.btn.reminders": "⏰ یادآوری‌ها",
    "dash.btn.unpin": "📌 برداشتن",
    # Phase 6A-3: find/history filters, full-hit view, topic lifecycle
    "filter.role.all": "همه",
    "filter.role.user": "شما",
    "filter.role.assistant": "Muse",
    "filter.days.0": "همه زمان‌ها",
    "filter.days.1": "امروز",
    "filter.days.7": "۷ روز",
    "filter.days.30": "۳۰ روز",
    "filter.scope.here": "این موضوع",
    "filter.scope.all": "همه موضوع‌ها",
    "filter.summary": "<i>فیلتر: {parts}</i>",
    "find.btn.full": "📖 {idx}",
    "find.hit.title": "📖 <b>متن کامل پیام</b>\n{role} · {when} ({age}){topic}\n\n{text}",
    "find.hit.back": "↩️ بازگشت به نتایج",
    "find.hit.topic_tag": " · موضوع {topic}",
    "topic.list.title": "🗂 <b>موضوع‌ها ({count})</b>\n{lines}",
    "topic.list.empty": "🗂 هنوز موضوعی ثبت نشده است. با /topic یک موضوع بساز.",
    "topic.status.open": "🟢 باز",
    "topic.status.closed": "🔒 بسته",
    "topic.closed": "🔒 موضوع {label} بسته شد.",
    "topic.reopened": "🔓 موضوع {label} دوباره باز شد.",
    "topic.already_closed": "🔒 موضوع {label} از قبل بسته بود.",
    "topic.already_open": "🔓 موضوع {label} از قبل باز بود.",
    "topic.action_failed": (
        "🗂 <b>انجام تغییر روی موضوع ممکن نشد</b>\n{explanation}\nجزئیات فنی: <code>{reason}</code>"
    ),
    "topic.need_thread": (
        "🗂 این دستور را داخل یک موضوع بزن یا شناسه یا نام موضوع را بنویس "
        f"(مثلاً <code>{LRI}/topic close 42{PDI}</code>)."
    ),
    "topic.btn.close": "🔒 بستن {label}",
    "topic.btn.reopen": "🔓 باز کردن {label}",
    "topic.btn.refresh": "🔄 تازه‌سازی",
    # Phase 6B-3: topics as projects & continue in private
    "action.continue_private": "➡️ ادامه در خصوصی",
    "find.topic_badge": "[🗂 {topic}]",
    "topic.card.title": "📋 <b>{label}</b> (<code>{tid}</code>) · {status}",
    "topic.card.context": "📌 <b>زمینه:</b> {text}",
    "topic.card.context_empty": "📌 <b>زمینه:</b> هنوز ثبت نشده",
    "topic.card.summary": "📝 <b>خلاصه:</b> {text}",
    "topic.card.summary_empty": "📝 <b>خلاصه:</b> هنوز ثبت نشده",
    "topic.card.stats": "💬 پیام‌ها: {count} · آخرین فعالیت: {age}",
    "topic.pin_failed": "⚠️ پین کردن پیام ممکن نشد (احتمالاً دسترسی پین ندارد).",
    "topic.context_saved": "📌 زمینه موضوع ذخیره شد.",
    "topic.context_cleared": "📌 زمینه موضوع پاک شد.",
    "topic.summary_saved": "📝 خلاصه موضوع ذخیره شد.",
    "topic.summary_cleared": "📝 خلاصه موضوع پاک شد.",
    "topic.local_summary.title": "📝 <b>خلاصه محلی موضوع</b>\n{summary}",
    "topic.local_summary.empty": "هنوز محتوای کافی برای خلاصه این موضوع ثبت نشده است.",
    "topic.search.usage": f"🔎 بنویس: <code>{LRI}/topic search متن{PDI}</code>",
    "topic.search.title": "🔎 <b>جست‌وجو در موضوع‌ها برای «{query}» ({count})</b>\n{lines}",
    "topic.search.empty": "🔎 چیزی برای «{query}» در موضوع‌ها پیدا نشد.",
    "topic.search.hits": "{count} مورد",
    "topic.handoff.title": "📦 <b>موضوع {label} ({tid}) بسته شد</b>\n\n{summary}",
    "topic.handoff.summary_fallback": "خلاصه‌ای ثبت نشده بود.",
    "topic.private.from_group": "➡️ <b>ادامه در خصوصی از گروه {source}</b>\n\n{excerpt}",
    "topic.private.from_topic": "➡️ <b>ادامه در خصوصی از موضوع {source}</b>\n\n{excerpt}",
    "topic.private.group_ack": "➡️ در چت خصوصی ادامه می‌دهیم.",
    "topic.private.already_main": "الان هم داخل چت خصوصی اصلی هستی.",
    "topic.private.default_prompt": "ادامه این مورد در چت خصوصی:",
    "topic.wsumm.queued": "📝 درخواست خلاصه موضوع برای Muse ارسال شد.",
    "topic.btn.card": "📋 {label}",
    "topic.btn.pin": "📌 پین/به‌روز",
    "topic.btn.wsumm": "📝 خلاصه Muse",
    "topic.btn.pinsum": "📌 ذخیره و پین",
    "topic.btn.close_summary": "🔒 بستن با خلاصه",
    "topic.btn.continue_private": "➡️ چت اصلی",
    "topic.btn.all_topics": "🗂 همه موضوع‌ها",
    # Phase 6B-4: Muse app continuity & /files library
    "muse.home.title": "🌌 <b>اتصال به اپ Muse</b>",
    "muse.home.counts": "🗂 فضاها: {spaces} · 🎯 اهداف: {goals} · 📦 فایل‌ها: {artifacts}",
    "muse.home.synced": "🔄 آخرین همگام‌سازی: {age}",
    "muse.home.unsynced": "ℹ️ هنوز از اپ Muse همگام‌سازی نشده است.",
    "muse.home.note": "⚠️ کارت‌های Allow و ورود امن همچنان فقط داخل اپ Muse تایید می‌شوند.",
    "muse.tab.spaces.title": "🗂 <b>فضاهای Muse ({count})</b>\n{lines}",
    "muse.tab.goals.title": "🎯 <b>اهداف Muse ({count})</b>\n{lines}",
    "muse.tab.artifacts.title": "📦 <b>خروجی‌های Muse ({count})</b>\n{lines}",
    "muse.tab.empty": "ℹ️ هنوز موردی همگام‌سازی نشده است.",
    "muse.btn.spaces": "🗂 فضاها",
    "muse.btn.goals": "🎯 اهداف",
    "muse.btn.artifacts": "📦 خروجی‌ها",
    "muse.btn.thread": "📱 گفت‌وگو در اپ",
    "muse.btn.sync": "🔄 همگام‌سازی",
    "muse.btn.back": "↩️ بازگشت",
    "muse.btn.send": "📤 {label}",
    "muse.btn.open_url": "🔗 {label}",
    "muse.btn.handoff": "🔄 ادامه در اپ",
    "muse.btn.to_note": "📝 یادداشت Muse",
    "muse.btn.to_space": "🗂 فضای Muse",
    "muse.btn.new_space": "➕ فضای تازه",
    "muse.sync.queued": "🔄 درخواست همگام‌سازی Muse ثبت شد.",
    "muse.artifact.missing": "⚠️ این خروجی در لیست پیدا نشد.",
    "muse.artifact.path_denied": "🔒 دسترسی به مسیر این فایل مسدود شد.",
    "muse.artifact.send_failed": "⚠️ ارسال «{title}» انجام نشد.",
    "muse.artifact.queued": "📤 درخواست ارسال «{title}» ثبت شد.",
    "muse.thread.title": "📱 <b>پیوستگی گفت‌وگو: {label}</b>",
    "muse.thread.linked": "🔗 لینک اپ: <code>{url}</code>",
    "muse.thread.unlinked": "ℹ️ هنوز لینکی برای این موضوع به اپ Muse ثبت نشده است.",
    "muse.thread.handoff_queued": "🔄 درخواست ادامه در اپ Muse ثبت شد.",
    "muse.saved.prompt": "📝 <b>انتقال به Muse</b>\n<i>{preview}</i>",
    "muse.saved.pick_space": "🗂 یکی از فضاهای Muse را انتخاب کن:",
    "muse.saved.queued_note": "📝 درخواست ساخت یادداشت در Muse ثبت شد.",
    "muse.saved.queued_space": "🗂 درخواست ذخیره در فضای «{space}» ثبت شد.",
    "files.kind.all": "همه",
    "files.kind.audio": "صدا",
    "files.kind.voice": "ویس",
    "files.kind.video_note": "ویدیو‌مسیج",
    "files.filter_empty": "📁 فایلی با این فیلتر پیدا نشد.",
    "files.filter_summary": "فیلتر: {parts}",
    "files.detail.title": "📄 <b>{name}</b>",
    "files.detail.source": "منبع: {source}",
    "files.detail.topic": "موضوع: {topic}",
    "files.detail.space": "فضا: {space}",
    "files.detail.path": "مسیر: {path}",
    "files.detail.caption": "توضیح: {caption}",
    "files.btn.resend": "📤 ارسال دوباره",
    "files.btn.open": "🔗 باز کردن",
    "files.btn.back": "↩️ فایل‌ها",
    "files.source.worker": "Muse",
    "files.source.auto_file": "خروجی متنی",
    "files.source.export": "اکسپورت",
    "files.source.artifact": "آرتیفکت",
    "files.source.cli": f"{LRI}CLI{PDI}",
    # Phase 6B-5: modes as experiences & saved prompt library
    "mode.image.prompt": ("🎨 متن تصویرت را بنویس.\nسبک: <b>{style}</b> · اندازه: <b>{size}</b>"),
    "mode.image.opt_none": "پیش‌فرض",
    "mode.image.style.photo": "عکس",
    "mode.image.style.art": "هنری",
    "mode.image.style.minimal": "مینیمال",
    "search.sources_heading": "🔗 <b>منابع</b>",
    "summary.prompt_target": "📝 <b>خلاصه‌سازی</b>\nهدف فعلی: {target}\nیا یک متن/ریپلای بفرست:",
    "summary.target.recent": "{count} پیام اخیر",
    "summary.target.topic": "{count} پیام اخیر موضوع {topic}",
    "summary.recent_queued_target": "📝 در حال خلاصه‌سازی {count} پیام اخیر…",
    "prompts.filter_empty": "📝 پرامپتی با این فیلتر پیدا نشد.",
    "prompts.filter_summary": "فیلتر: {parts}",
    "prompts.folder_all": "همه",
    "prompts.updated": "📝 پرامپت «{name}» به‌روز شد.",
    "prompts.shortcut_reserved": "⚠️ میان‌بُر {name} جزو دستورهای اصلی ربات است.",
    "prompts.shortcut_used": "📝 پرامپت «{name}» در صف قرار گرفت.",
    "prompts.edit_prompt": (
        "✏️ متن جدید پرامپت «{name}» را بفرست (اختیاری: <code>[پوشه] #تگ @میانبر | متن</code>):"
    ),
    # Phase 6B-1: voice replies & per-chat voice mode
    "voice.status_reply_line": "پاسخ صوتی: <b>{mode}</b>",
    "voice.reply_mode.off": "خاموش",
    "voice.reply_mode.auto": "خودکار (روی ویس)",
    "voice.reply_mode.always": "همیشه",
    "voice.reply_mode.locked": "قفل 🔒",
    "voice.reply_set": "🎙 پاسخ صوتی: <b>{mode}</b>",
    "voice.reply_chat_set": "🎙 پاسخ صوتی چت <code>{chat}</code>: <b>{mode}</b>",
    "voice.reply_chat_cleared": "🎙 تنظیم اختصاصی پاسخ صوتی چت <code>{chat}</code> حذف شد.",
    "voice.reply_locked": "🔒 تا وقتی ورودی صوتی قفل است، پاسخ صوتی هم خاموش می‌ماند.",
    "voice.reply_chat_invalid": "⚠️ این چت مجاز نیست یا پیدا نشد.",
    "voice.btn.reply_off": "خاموش",
    "voice.btn.reply_auto": "خودکار",
    "voice.btn.reply_always": "همیشه",
    "settings.voice_reply": "🔊 پاسخ صوتی: {value}",
    "settings.pick.voice_reply.title": "🔊 <b>حالت پاسخ صوتی</b>",
    # Phase 6B-2: proactive digest, deadline nudges, bg-task notifications
    "settings.notify_bg_tasks": "🛠 کارهای پس‌زمینه: {on}",
    "settings.notify_digest": "🌅 گزارش روزانه: {on}",
    "digest.state.on": "روشن",
    "digest.state.off": "خاموش",
    "digest.nudge.off": "خاموش",
    "digest.nudge.min": "{n} دقیقه قبل",
    "digest.dur_sec": "{n} ثانیه",
    "digest.dur_min": "{m}د {s}ث",
    "digest.dur_hr": "{h}س {m}د",
    "digest.panel.body": (
        "🌅 <b>گزارش روزانه و هشدارها</b>\n"
        "وضعیت: <b>{state}</b>\n"
        "ساعت صبح: {time}\n"
        "هشدار نزدیک‌شدن: {nudge}\n"
        "صبر در ساعات سکوت: <b>{quiet}</b>\n"
        "ارسال امروز: {sent} از {cap}\n"
        "آیتم‌های امروز: {items}"
    ),
    "digest.panel.muted_today": "<i>🔕 گزارش و هشدارهای امروز بی‌صدا شده‌اند.</i>",
    "digest.wake_note.ok": "<i>✅ پروب ضربان زنده دیده شده است.</i>",
    "digest.wake_note.hb_off": (
        "<i>⚠️ ضربان خاموش است؛ تا وقتی سیستم بیدار نشود گزارش زمان‌بندی‌شده ارسال نمی‌شود.</i>"
    ),
    "digest.wake_note.probe_unverified": (
        "<i>⚠️ بیدار شدن خودکار هنوز تأیید زنده نشده؛ در صورت خواب، گزارش پس از بیداری می‌رسد.</i>"
    ),
    "digest.brief.title": "🌅 <b>گزارش امروز — {date}</b>",
    "digest.brief.title_preview": "🌅 <b>پیش‌نمایش گزارش امروز — {date}</b>",
    "digest.brief.section_items": "<b>برنامه و موارد ثبت‌شده:</b>",
    "digest.brief.section_reminders": "<b>یادآوری‌های امروز ({count}):</b>",
    "digest.brief.reminders_none": "⏰ یادآوری‌ای برای امروز ثبت نشده است.",
    "digest.brief.reminders_later": "<i>({count} یادآوری برای روزهای بعد)</i>",
    "digest.brief.queue_waiting": "📥 {count} پیام در صف انتظار است.",
    "digest.nudge.body": "⏳ {minutes} دقیقه مانده به یادآوری:\n<i>{text}</i>",
    "digest.muted_today": "🔕 گزارش و هشدارهای امروز بی‌صدا شدند.",
    "digest.usage": (
        f"قالب: <code>{LRI}/digest [status|on|off|now|time HH:MM|nudge min|cap n]{PDI}</code>"
    ),
    "digest.btn.enable": "✅ روشن کردن",
    "digest.btn.disable": "⏸ خاموش کردن",
    "digest.btn.now": "📤 ارسال الان",
    "digest.btn.time": "🕒 {time}",
    "digest.btn.nudge": "⏳ {value}",
    "digest.btn.cap": "🔢 سقف: {cap}",
    "digest.btn.quiet": "🌙 سکوت: {state}",
    "digest.btn.reminders": "⏰ یادآوری‌ها",
    "digest.btn.queue": "📥 صف",
    "digest.btn.mute_today": "🔕 امروز بس است",
    "digest.btn.settings": "⚙️ تنظیمات",
    "bg_task.title.ok": "✅ <b>کار پس‌زمینه تمام شد:</b> {title}",
    "bg_task.title.failed": "❌ <b>کار پس‌زمینه ناموفق بود:</b> {title}",
    "bg_task.title.cancelled": "⏹ <b>کار پس‌زمینه لغو شد:</b> {title}",
    # Item 13: /schedule agent jobs
    "schedule.title": "🗓 <b>کارهای زمان‌بندی‌شده:</b>",
    "schedule.empty": (
        f"هنوز کاری زمان‌بندی نشده.\nمثال: <code>{LRI}/schedule 30m خلاصه اخبار{PDI}</code>"
    ),
    "schedule.paused_badge": "متوقف",
    "schedule.created": "🗓 کار زمان‌بندی شد برای {when}:\n<i>{prompt}</i>",
    "schedule.created_recur": "🔁 کار {recur} زمان‌بندی شد — نوبت بعدی {when}:\n<i>{prompt}</i>",
    "schedule.cancelled": "🗑 کار زمان‌بندی‌شده لغو شد.",
    "schedule.paused": "⏸ کار زمان‌بندی‌شده موقتاً متوقف شد.",
    "schedule.resumed": "▶️ کار زمان‌بندی‌شده دوباره فعال شد.",
    "schedule.snoozed": "⏰ به تعویق افتاد تا {when}.",
    "schedule.snooze_pick": "⏰ این کار تا کی به تعویق بیفته؟",
    "schedule.not_found": "این کار زمان‌بندی‌شده پیدا نشد یا قبلاً تمام شده.",
    "schedule.limit_reached": f"سقف {LRI}30{PDI} کار زمان‌بندی‌شده فعاله؛ یکی را لغو کن.",
    "schedule.missing_prompt": "زمان ({when}) را فهمیدم، ولی متن کار خالی است.",
    "schedule.parse_error": (
        "زمان «{bad}» را متوجه نشدم.\n"
        f"مثال: <code>{LRI}/schedule 2h گزارش{PDI}</code> یا "
        f"<code>{LRI}/schedule daily 09:00 بررسی{PDI}</code>"
    ),
    "schedule.usage": (
        f"قالب: <code>{LRI}/schedule [زمان کار | list | pause # | "
        f"resume # | snooze # 15|60|tom | cancel #]{PDI}</code>"
    ),
    "schedule.wake.hb_off": (
        "<i>⚠️ ضربان خاموش است؛ تا وقتی Muse بیدار نشود، کار زمان‌بندی‌شده در صف می‌ماند.</i>"
    ),
    "schedule.wake.probe_ok": (
        "<i>ℹ️ پایش فعال است، ولی بیدار شدن خودکار از خواب عمیق هنوز تأیید زنده نشده.</i>"
    ),
    "schedule.wake.probe_unverified": (
        "<i>⚠️ بیدار شدن خودکار هنوز تأیید زنده نشده؛ در صورت خواب، کار پس از بیداری اجرا می‌شود.</i>"
    ),
    "schedule.triggered.body": (
        "🗓 <b>کار زمان‌بندی‌شده در صف قرار گرفت</b>\n<i>{prompt}</i>\n{state_note}"
    ),
    "schedule.triggered.online": "🟢 فعالیت Muse تازه است؛ به‌زودی برداشته می‌شود.",
    "schedule.triggered.asleep": "🟡 فعلاً در صف است تا Muse بیدار شود.",
    "schedule.btn.list": "🗓 فهرست",
    "schedule.btn.cancel": "🗑 لغو",
    "schedule.btn.snooze": "⏰ تعویق",
    "schedule.btn.snz_15": "+۱۵ دقیقه",
    "schedule.btn.snz_60": "+۱ ساعت",
    "schedule.btn.snz_tom": "فردا ۰۹:۰۰",
    # Item 14: local semantic search
    "find.semantic.title": "🧠 <b>جستجوی معنایی</b> ({page})\n{lines}",
    "find.semantic.fallback": "🧠 <i>تطابق دقیق پیدا نشد — نزدیک‌ترین موارد معنایی:</i>",
    "find.semantic.empty": "نتیجه معنایی مرتبطی در تاریخچه، ذخیره‌شده‌ها یا فایل‌ها پیدا نشد.",
    "find.semantic.btn": "🧠 معنایی",
    "find.scope.all": "همه",
    "find.scope.history": "تاریخچه",
    "find.scope.saved": "ذخیره‌شده",
    "find.scope.files": "فایل‌ها",
    # Schedules panel entry
    "panel.btn.schedules": "🗓 زمان‌بندی",
    # Memory backup & restore
    "panel.btn.backup": "💾 بکاپ حافظه",
    "settings.backup": "{on} 💾 بکاپ حافظه",
    "settings.backup_locked": f"🔒 💾 بکاپ حافظه (قفل با {LRI}TG_NO_BACKUP=1{PDI})",
    "backup.tier.vital": "ضروری",
    "backup.tier.full": "کامل",
    "backup.disabled": "⚠️ قابلیت بکاپ در حال حاضر خاموش است (تنظیمات یا متغیر محیطی).",
    "backup.already_running": (
        "⏳ بکاپ در حال انجام است.\n"
        "شروع: {started} · مرحله: {stage}\n"
        "درخواست جدید با همان اجرا یکی شد."
    ),
    "backup.rate_limited": "⏳ لطفاً چند لحظه صبر کن و دوباره درخواست بکاپ بده.",
    "backup.failed": (
        "❌ <b>ساخت بکاپ ناموفق بود</b>\n{explanation}\n{partial_note}\n"
        "جزئیات فنی: <code>{reason}</code>"
    ),
    "backup.failed.no_partial": "فایل ناقصی روی دیسک باقی نمانده است.",
    "backup.failed.partial_present": "⚠️ فایل ناقص روی دیسک باقی مانده است؛ لطفاً بررسی کن.",
    "backup.stage.starting": "آماده‌سازی",
    "backup.stage.scanning": "بررسی فایل‌ها و اسکن راز",
    "backup.stage.compressing": "فشرده‌سازی",
    "backup.stage.uploading": "ارسال به تلگرام",
    "backup.stage.running": "در حال اجرا",
    "backup.progress.ack": "⏳ در حال ساخت بکاپ…\nسطح: {tier}",
    "backup.progress.scanning": (
        "🔍 در حال بررسی فایل‌ها و اسکن راز…\nسطح: {tier} · زمان سپری‌شده: {elapsed}"
    ),
    "backup.progress.compressing": (
        "📦 در حال فشرده‌سازی {count} فایل…\nسطح: {tier} · زمان سپری‌شده: {elapsed}"
    ),
    "backup.progress.uploading": (
        "📤 در حال ارسال به تلگرام…\n"
        "سطح: {tier} · {count} فایل · حجم: {size} · زمان سپری‌شده: {elapsed}"
    ),
    "backup.progress.done": (
        "✅ بکاپ ارسال شد\nسطح: {tier} · {count} فایل · حجم: {size} · مدت: {elapsed}"
    ),
    "backup.status.title": (
        "📊 <b>وضعیت بکاپ حافظه</b>\n"
        "{state}\n"
        "آخرین بکاپ موفق: {last_backup}\n"
        "زمان‌بندی: {schedule}\n"
        "اجرای بعدی: {next_run}\n"
        "سرویس/اتصال تلگرام: {reachability}"
    ),
    "backup.status.state_idle": "وضعیت فعلی: آماده (بیکار){disabled_note}",
    "backup.status.state_running": (
        "وضعیت فعلی: ⏳ در حال اجرا — {stage}\nسطح: {tier} · شروع: {started} · سپری‌شده: {elapsed}"
    ),
    "backup.status.state_running_files": (
        "وضعیت فعلی: ⏳ در حال اجرا — {stage} ({count} فایل)\n"
        "سطح: {tier} · شروع: {started} · سپری‌شده: {elapsed}"
    ),
    "backup.status.disabled_note": " (غیرفعال)",
    "backup.status.last_none": "هنوز بکاپ موفقی ثبت نشده",
    "backup.status.btn.refresh": "🔄 به‌روزرسانی",
    "backup.status.reach.poll_ok": "🟢 فعال (آخرین ارتباط موفق: {ago} پیش)",
    "backup.status.reach.active_no_ts": "🟡 سرویس فعال است (زمان آخرین ارتباط موفق هنوز ثبت نشده)",
    "backup.status.reach.degraded": f"🟠 اختلال گزارش‌شده: <code>{LRI}{{reason}}{PDI}</code>",
    "backup.status.reach.stale": "🔴 ضربان سرویس کهنه یا نامشخص است",
    "backup.tz.fallback_suffix": "پیش‌فرض",
    "backup.send_failed": (
        "❌ <b>فایل بکاپ ساخته و ذخیره شد، اما ارسال آن به تلگرام ناموفق بود</b>\n"
        "{explanation}\n"
        "جزئیات فنی: <code>{reason}</code>"
    ),
    "backup.usage": (
        f"استفاده:\n• {LRI}/backup{PDI} — بکاپ ضروری فوری\n"
        f"• {LRI}/backup full{PDI} — بکاپ کامل\n"
        f"• {LRI}/backup status{PDI} — وضعیت لحظه‌ای بکاپ و اتصال\n"
        f"• {LRI}/backup schedule{PDI} — تنظیم زمان‌بندی\n"
        f"• {LRI}/backup list{PDI} — لیست بکاپ‌های ذخیره‌شده"
    ),
    "backup.caption.manual": (
        "💾 <b>بکاپ دستی حافظه</b> — {jalali}\n"
        "تاریخ میلادی: {greg}\n"
        "سطح: {tier} · {count} فایل · حجم: {size}\n"
        "🛡 اسکن راز (الگوهای شناخته‌شده): پاک"
    ),
    "backup.caption.auto": (
        "💾 <b>بکاپ خودکار</b> — {jalali}\n"
        "تاریخ میلادی: {greg}\n"
        "سطح: {tier} · {count} فایل · حجم: {size}\n"
        "🛡 اسکن راز (الگوهای شناخته‌شده): پاک"
    ),
    "backup.caption.late": "⚠️ این بکاپ به‌دلیل خواب بودن سیستم با تأخیر اجرا شد (فقط یک‌بار).",
    "backup.caption.resend": (
        "📤 <b>بازارسال بکاپ</b> — {jalali}\nتاریخ میلادی: {greg}\nسطح: {tier} · حجم: {size}"
    ),
    "backup.auto.notify_only": "{caption}\n\nفایل ذخیره شد: <code>{name}</code> (حالت فقط اعلان).",
    "backup.oversized": (
        "⚠️ حجم بکاپ ({size}) از سقف ارسال ربات تلگرام ({limit}) بیشتر است.\n"
        "فایل روی سیستم ذخیره شد؛ می‌توانی سطح ضروری را امتحان کنی یا چندبخشی بگیری:"
    ),
    "backup.btn.try_vital": "📦 بکاپ ضروری",
    "backup.btn.split_send": "✂️ ارسال چندبخشی",
    "backup.split.part_caption": "📦 بخش {idx} از {total} · حجم: {size}",
    "backup.secret_abort.export": (
        "⛔ <b>بکاپ لغو شد (الگوی راز پیدا شد — {total} مورد)</b>\n"
        "هیچ فایلی ساخته نشد. موارد شناسایی‌شده (فقط فایل و نام الگو):\n{hits}\n\n"
        "<i>اسکن راز فقط الگوهای شناخته‌شده را می‌بیند و تضمین مطلق نیست.</i>"
    ),
    "backup.secret_abort.import": (
        "⛔ <b>بازیابی لغو شد (الگوی راز داخل زیپ — {total} مورد)</b>\n"
        "هیچ فایلی نوشته نشد. موارد شناسایی‌شده (فقط فایل و نام الگو):\n{hits}\n\n"
        "<i>اسکن راز فقط الگوهای شناخته‌شده را می‌بیند و تضمین مطلق نیست.</i>"
    ),
    "backup.mode.off": "خاموش",
    "backup.mode.interval": "هر {hours} ساعت",
    "backup.mode.daily": "روزانه ساعت {time}",
    "backup.mode.weekly": "هفتگی ({day}) ساعت {time}",
    "backup.weekday.0": "دوشنبه",
    "backup.weekday.1": "سه‌شنبه",
    "backup.weekday.2": "چهارشنبه",
    "backup.weekday.3": "پنج‌شنبه",
    "backup.weekday.4": "جمعه",
    "backup.weekday.5": "شنبه",
    "backup.weekday.6": "یک‌شنبه",
    "backup.send_state.on": "روشن ✅",
    "backup.send_state.off": "فقط اعلان ⬜️",
    "backup.schedule.next_none": "—",
    "backup.schedule.title": (
        "🗓 <b>زمان‌بندی بکاپ حافظه</b>\n"
        "وضعیت: {mode}\n"
        "سطح: {tier} · نگهداری: {keep_n} نسخه\n"
        "ارسال فایل زیپ: {send_zip}\n"
        "منطقه زمانی: {tz}\n"
        "آخرین بکاپ موفق: {last_run}\n"
        "اجرای بعدی: {next_run}"
    ),
    "backup.schedule.btn.every": "هر {hours} ساعت",
    "backup.schedule.btn.custom": "✏️ ساعت دلخواه",
    "backup.schedule.btn.daily": "📅 روزانه",
    "backup.schedule.btn.weekly": "🗓 هفتگی",
    "backup.schedule.btn.keep": "📦 نگهداری: {n}",
    "backup.schedule.btn.send": "📎 ارسال فایل: {state}",
    "backup.schedule.btn.tier": "🏷 سطح: {tier}",
    "backup.schedule.btn.off": "⏹ خاموش کردن",
    "backup.schedule.btn.now": "⚡ بکاپ همین الان",
    "backup.schedule.btn.list": "📂 لیست بکاپ‌ها",
    "backup.schedule.btn.back": "⬅️ بازگشت",
    "backup.schedule.pick_daily": "📅 ساعت اجرای روزانه بکاپ را انتخاب کن ({tz}):",
    "backup.schedule.pick_weekly_day": "🗓 روز هفته برای بکاپ هفتگی را انتخاب کن:",
    "backup.schedule.pick_weekly_time": "🕒 ساعت بکاپ برای روز {day} را انتخاب کن ({tz}):",
    "backup.schedule.pick_keep": "📦 چند بکاپ اخیر نگه داشته شود؟ (جدیدترین همیشه حفظ می‌شود)",
    "backup.schedule.keep_opt": "{n} نسخه",
    "backup.schedule.custom_prompt": ("✏️ عدد ساعت را بفرست (بین {min_h} تا {max_h}، مثلاً ۱۲):"),
    "backup.schedule.custom_invalid": "عدد معتبر بین {min_h} تا {max_h} وارد کن.",
    "backup.schedule.updated": "✅ زمان‌بندی بکاپ به‌روزرسانی شد: {summary}",
    "backup.schedule.nl_confirm": "🗓 این زمان‌بندی بکاپ تنظیم شود؟\n<b>{summary}</b>",
    "backup.schedule.nl_btn.confirm": "✅ تأیید",
    "backup.schedule.nl_btn.cancel": "❌ انصراف",
    "backup.schedule.nl_cancelled": "تغییر زمان‌بندی بکاپ لغو شد.",
    "backup.list.empty": "📂 هنوز بکاپی روی سیستم ذخیره نشده است.",
    "backup.list.title": "📂 <b>بکاپ‌های ذخیره‌شده</b> (صفحه {page})\n{lines}",
    "backup.list.missing": "این فایل بکاپ دیگر موجود نیست.",
    "backup.list.btn.send": "📤 ارسال",
    "backup.list.btn.delete": "🗑 حذف",
    "backup.list.btn.prev": "◀️ قبلی",
    "backup.list.btn.next": "بعدی ▶️",
    "backup.list.del_confirm": "🗑 بکاپ <code>{name}</code> حذف شود؟",
    "backup.list.del_yes": "✅ بله، حذف کن",
    "backup.list.del_no": "❌ نه",
    "backup.list.deleted": "✅ بکاپ <code>{name}</code> حذف شد.",
    "backup.restore.too_big_download": (
        "⚠️ حجم فایل ({size}) از سقف دانلود ربات تلگرام ({limit}) بیشتر است "
        "و نمی‌توان آن را از تلگرام بازیابی کرد."
    ),
    "backup.restore.download_failed": (
        "❌ <b>دانلود فایل بکاپ ناموفق بود</b>\n{explanation}\nجزئیات فنی: <code>{reason}</code>"
    ),
    "backup.restore.verify_failed": (
        "⛔ <b>بررسی فایل بکاپ ناموفق بود</b>\nهیچ فایلی نوشته نشد:\n{problems}"
    ),
    "backup.restore.summary": (
        "📦 <b>فایل بکاپ تأیید شد</b>\n"
        "سطح: {tier} · فایل‌ها: {files} · بازنویسی: {overwrite} · حجم: {size}"
        "{code_note}{sched_note}\n\n"
        "قبل از نوشتن، از فایل‌های فعلی پشتیبان گرفته می‌شود. "
        "<i>مانیفست SHA-256 فقط خرابی را تشخیص می‌دهد نه دستکاری عمدی؛ "
        "فقط فایل‌های مورد اعتماد را بازیابی کن.</i>"
    ),
    "backup.restore.code_warning": (
        "⚠️ این زیپ شامل {count} فایل کد اجرایی است؛ "
        "بعد از این تأیید، جداگانه درباره آن‌ها سؤال می‌شود."
    ),
    "backup.restore.schedules_note": (
        f"📋 فایل {LRI}SCHEDULES.md{PDI} داخل بکاپ است "
        "(زمان‌بندی‌ها با کپی فایل برنمی‌گردند و باید دستی ساخته شوند)."
    ),
    "backup.restore.btn.confirm": "✅ تأیید بازیابی",
    "backup.restore.btn.cancel": "❌ انصراف",
    "backup.restore.cancelled": "بازیابی لغو شد و هیچ فایلی تغییر نکرد.",
    "backup.restore.code_prompt": (
        "⚠️ <b>تأیید دوم — فایل‌های کد اجرایی</b>\n"
        "این بکاپ شامل فایل‌های کد زیر است:\n{files}\n\n"
        "آیا فایل‌های کد هم نوشته شوند؟"
    ),
    "backup.restore.btn.include_code": "✅ بله، کدها هم نوشته شوند",
    "backup.restore.btn.skip_code": "🛡 فقط فایل‌های غیرکد",
    "backup.restore.done": (
        "✅ <b>بازیابی انجام شد</b>\n"
        "نوشته‌شده: {written} فایل{skipped_note}\n"
        "بکاپ قبلی (برای بازگشت): <code>{backup_dir}</code>"
    ),
    "backup.restore.skipped_code_note": " · ردشده (کد اجرایی): {count} فایل",
    "backup.restore.rolled_back": (
        "⚠️ <b>خطا هنگام نوشتن — بازگشت خودکار انجام شد</b>\n"
        "{explanation}\n"
        "تغییرات برگردانده شدند تا فایل‌های قبلی سالم بمانند.\n"
        "بکاپ قبلی: <code>{backup_dir}</code>\n"
        "جزئیات فنی: <code>{reason}</code>"
    ),
    "backup.restore.failed": (
        "⛔ <b>بازیابی انجام نشد</b>\n{explanation}\n{details}\nجزئیات فنی: <code>{reason}</code>"
    ),
    "secret.reason.definite_credential": "الگوی دقیق اعتبارنامه",
    "secret.reason.assignment_context": "انتساب رمز یا توکن",
    "secret.reason.assignment_in_document_text": "انتساب رمز یا توکن در متن سند",
    "secret.reason.credential_context": "همراه با برچسب یا زمینه اعتبارنامه",
    "secret.reason.credential_context_in_binary": "الگوی اعتبارنامه با زمینه معتبر داخل سند باینری",
    "secret.reason.valid_jwt_structure": "ساختار معتبر توکن JWT",
    "secret.reason.binary_shape_no_context": "الگوی مشابه در فایل باینری بدون زمینه اعتبارنامه",
    "secret.reason.binary_lone_header": "سرآیند تنهای کلید بدون بدنه در فایل باینری",
    "secret.reason.custom_pattern_match": "انطباق با الگوی سفارشی محافظ راز",
    "backup.excluded_caption_note": ("⚠️ {total} فایل مشکوک از بکاپ حذف شد (بدون مقدار):\n{hits}"),
    "backup.excluded_caption_short": ("⚠️ {total} فایل مشکوک از بکاپ حذف شد — جزئیات در پیام بعدی."),
    "backup.excluded_report": (
        "⚠️ <b>فایل‌های حذف‌شده از بکاپ ({total} مورد)</b>\n"
        "بکاپ بدون این فایل‌ها کامل شد (فقط نام فایل، الگو و دلیل):\n{hits}"
    ),
}

EN_CATALOG: dict[str, str] = {
    # Menus & general
    "menu.greeting": "Hi! I'm <b>Buddy</b> 🤝\nSend your message or pick an option below:",
    "menu.btn.image": "🎨 Image",
    "menu.btn.video": "🎬 Video",
    "menu.btn.code": "💻 Code",
    "menu.btn.search": "🔎 Search",
    "menu.btn.files": "📁 Files",
    "menu.btn.saved": "⭐ Saved",
    "menu.btn.settings": "⚙️ Settings",
    "menu.btn.status": "📡 Status",
    "menu.btn.diag": "🩺 Diagnostics",
    "menu.btn.help": "❓ Help",
    "help.header": "<b>Help</b>\nSend any message and Muse will answer with all its tools.",
    "help.group.conversation": "💬 <b>Conversation &amp; Reminders</b>",
    "help.group.modes": "✨ <b>Modes</b>",
    "help.group.files_history": "📁 <b>Files &amp; History</b>",
    "help.group.settings": "⚙️ <b>Settings</b>",
    "help.group.diagnostics": "🩺 <b>Status &amp; Diagnostics</b>",
    "cmd.unknown": "Unknown command. Send /help to see available commands.",
    "cmd.new.done": "🆕 Started a new conversation.",
    "cmd.new.done_topic": "🆕 Started a new conversation in topic “{name}”.",
    "cmd.new.topic_failed": "⚠️ Could not create a new topic; continuing in this chat.",
    "cmd.new.topic_rate_limited": (
        "⚠️ Telegram rate-limited topic creation ({seconds}s); continuing in this chat."
    ),
    "dead_letter.alert": (
        "⚠️ <b>Message set aside</b>\n"
        "Processing update {update_id} failed after {attempts} attempts "
        "and was set aside so the queue keeps moving.\n"
        "Stored in: <code>{path}</code>\n"
        "Inspect or replay after fixing the bug: <code>{cmd}</code>"
    ),
    "cmd.retry.empty": "Nothing to retry yet.",
    # Status, unified panel, diagnostics, doctor & heartbeat
    "verdict.normal": "🟢 Listener active and Muse activity verified recently.",
    "verdict.listener_only": (
        "🟡 Listener is active, but Muse activity is unverified (Muse may be asleep)."
    ),
    "verdict.waiting_wake": "🟡 Waiting for Muse to wake — messages stay queued.",
    "verdict.rate_limited": "🟡 Telegram is rate-limiting requests temporarily.",
    "verdict.auth_error": "🔴 Bot authentication failed — reconnect the token securely.",
    "verdict.conflict": "🔴 Update conflict (409) — duplicate consumer or active webhook.",
    "verdict.degraded": "🟠 Temporary transport or task degradation detected.",
    "verdict.dormant": "⚪️ Dormant (>12h without owner activity) — manual wake required.",
    "verdict.tz_invalid": "🔴 Owner timezone is invalid — please set a valid IANA timezone.",
    "status.body": (
        "📡 <b>Bridge Status</b>\n"
        "{verdict}\n\n"
        "Bot: {bot}\n"
        "Listener: {listener_state}\n"
        "Last verified Muse activity: {muse_state}\n"
        "Heartbeat: {hb_state}\n"
        "Probe schedule: {probe_state}\n"
        "Queue depth: {queue_state}\n"
        "Last owner interaction: {last_owner_ago}\n"
        "Status verbosity: {verbosity} · Language: {lang_label} · Timezone: {tz}"
    ),
    "status.listener_ok": "active ✅",
    "status.listener_stale": "paused / asleep ⏸",
    "status.muse_verified": "verified ({ago} ago via {source})",
    "status.muse_stale": "stale ({ago} ago via {source}) — may be asleep",
    "status.muse_unverified": "unverified — may be asleep",
    "status.queue_summary": "inbox {inbox_n} · overflow {overflow_n} · active {pending_n}",
    "probe.state.active": "active ✅",
    "probe.state.skipped": "skipped (real probe did not run) ⏭",
    "probe.state.pending_provision": "pending provisioning by Muse ⏳",
    "probe.state.stale": "stale / stopped — broken ⚠️",
    "probe.state.pending_removal": "pending removal by Muse ⏳",
    "probe.state.removed": "removed (verified) ⏹",
    "probe.state.inactive": "inactive (not scheduled) ⏸",
    "status.btn.refresh": "🔄 Refresh",
    "status.btn.diag": "🩺 Diagnostics",
    "status.grants": "🔐 Active session grants: {grants}",
    "status.grants.none": "none",
    "status.btn.revoke_grants": "🚫 Revoke all grants",
    "grants.revoked": "🚫 All session grants revoked.",
    "status.btn.panel": "🎛 Panel",
    "panel.title": (
        "🎛 <b>Unified Bridge Panel</b>\n"
        "{verdict}\n\n"
        "Bot: {bot} · Timezone: {tz} ({local_time})\n"
        "Active tasks: {pending} · Session grants: {grants_n}\n"
        "Status verbosity: {verbosity}"
    ),
    "panel.btn.status": "📡 Status",
    "panel.btn.settings": "⚙️ Settings",
    "panel.btn.grants": "🔐 Session grants",
    "panel.btn.heartbeat": "💓 Heartbeat",
    "panel.btn.diag": "🩺 Diagnostics",
    "panel.btn.doctor": "🩺 Health check",
    "panel.btn.back": "⬅️ Back to panel",
    "panel.grants.title": "🔐 <b>Active Session Grants (2h cap)</b>\n{lines}",
    "panel.grants.empty": "No active session grants.",
    "panel.grants.btn.revoke": "🗑 Revoke all grants",
    "panel.grants.confirm": "⚠️ Revoke all temporary session grants?",
    "panel.grants.btn.yes": "✅ Yes, revoke",
    "panel.grants.btn.no": "❌ No",
    "panel.grants.revoked": "✅ All session grants revoked.",
    "diag.body": (
        "🩺 <b>Diagnostics</b>\n"
        "{verdict}\n\n"
        "Likely cause: {fault}\n"
        "Timezone: {tz} ({local_time})\n"
        "Listener uptime: {uptime} min · {pid}\n"
        "Loop heartbeat: {loop_age}s ago · Listener heartbeat: {hb_age}s ago\n"
        "Inbox queue: {inbox_n} · Overflow: {overflow_n}\n"
        "Active tasks: {pending_n} · Quarantined: {quarantine_n} · Dead-letter: {dead_letter_n}\n"
        "Strangers dropped (24h): {dropped_n}\n"
        "Local metrics: {metrics_summary}\n"
        "Last error: {last_error}"
    ),
    "diag.btn.refresh": "🔄 Refresh",
    "diag.btn.bundle": "📦 Diag bundle",
    "diag.bundle.sent": "📦 Exported redacted diagnostics bundle (no secrets or message content).",
    "diag.fault.healthy": "Healthy (operating normally)",
    "diag.fault.muse_unverified": "Listener active; recent Muse-side activity is unverified",
    "diag.fault.vm_sleep": "Muse VM sleep",
    "panel.fault.none": "—",
    "diag.fault.listener_crash": "Listener process crash or stall",
    "diag.fault.telegram_outage": "Telegram API outage or rate limit",
    "diag.fault.hook_stall": "Inbox drain or hook stall",
    "doctor.title": "🩺 <b>Bridge Doctor</b>\n{lines}",
    "doctor.pass": "✅ {label}",
    "doctor.fail": "❌ {label} — <i>Fix: {fix}</i>",
    "doctor.chk.config": "Owner & bot configuration",
    "doctor.fix.config": "Set valid owner_id and bot_username in config.local.json or env vars.",
    "doctor.chk.timezone": "Owner timezone ({tz})",
    "doctor.fix.timezone": "Run /timezone Asia/Tehran (or your IANA zone).",
    "doctor.chk.firewall": "Owner-only firewall",
    "doctor.fix.firewall": "Ensure owner_id > 0 and allowed chats belong only to the owner.",
    "doctor.chk.consumer": "Single consumer & heartbeat freshness",
    "doctor.fix.consumer": "Ensure a single listener.py process is running with no 409 conflicts.",
    "doctor.chk.settings": "Settings & clock windows",
    "doctor.fix.settings": "Verify quiet hours and adaptive sleep thresholds.",
    "doctor.chk.state": (
        "State health ({quarantine_n} quarantined, {overflow_n} inbox overflow, "
        "{dead_letter_n} dead-letter, {orphan_tmp_n} orphan tmp, {stale_lock_n} stale locks)"
    ),
    "doctor.fix.state": (
        "Inspect quarantined, temp, or dead-letter files (dead-letter-list) and restart listener."
    ),
    "doctor.chk.probe": "Heartbeat probe schedule ({probe_state})",
    "doctor.fix.probe": (
        "Schedule hooks/heartbeat-probe.sh in Muse cron so wake probing actually runs."
    ),
    "doctor.chk.probe_pending": "Heartbeat probe ({probe_state})",
    "doctor.fix.probe_pending": (
        "Wait for Muse's next wake so the scheduled probe is created and verified."
    ),
    "doctor.chk.probe_stale": "Heartbeat probe broken — wake coverage NOT active ({probe_state})",
    "doctor.fix.probe_stale": (
        "Repair the scheduled probe on next Muse wake and record it with "
        "bin/tg.py probe-provisioned."
    ),
    "doctor.chk.probe_skipped": "Heartbeat probe skipped ({probe_state} — {skip_reason})",
    "doctor.fix.probe_skipped": (
        "Check /heartbeat for the active skip reason "
        "(e.g. daily cap, sleep-allowed, or 12h cutoff)."
    ),
    "doctor.chk.probe_remove": "Heartbeat probe removal pending ({probe_state})",
    "doctor.fix.probe_remove": (
        "On next Muse wake, remove/disable the scheduled probe and run bin/tg.py probe-removed."
    ),
    "doctor.chk.commands": "Telegram command menu ({counts})",
    "doctor.fix.commands": (
        "Run bin/tg.py set-profile or restart the listener to refresh setMyCommands."
    ),
    "doctor.summary": (
        "📊 <b>Presence &amp; Telemetry Summary</b>\n"
        "Listener: {listener_state}\n"
        "Last verified Muse activity: {muse_state}\n"
        "Heartbeat: {hb_state}\n"
        "Probe schedule: {probe_state}\n"
        "Queue depth: {queue_state}\n"
        "Last owner interaction: {last_owner_ago}\n"
        "Sleep gaps: {sleep_gaps}\n"
        "Wake-to-first-draft: {wake_latency}\n"
        "Dropped reasons: {dropped}\n"
        "API errors: {api_errors}"
    ),
    "doctor.watchdog_note": "⚠️ Last loop watchdog restart reason: {reason}",
    "doctor.update.summary": (
        "⬆️ <b>Self-Update Status</b>\n"
        "Current version: {current_version}\n"
        "Auto-update: {auto_mode} (every {interval_h}h)\n"
        "Last check: {last_check}\n"
        "Last update: {last_update}\n"
        "Last rollback: {last_rollback}\n"
        "Retained backup: {backup_state}"
    ),
    "tz.current": "🕒 Current timezone: {tz}\nLocal time: {local_time}",
    "tz.updated": "✅ Timezone updated to {tz} (local time: {local_time}).",
    "tz.invalid": "❌ Invalid timezone {tz}. Kept last valid value ({current}).",
    "tz.usage": "Usage: <code>/timezone Asia/Tehran</code>",
    # Error contract (what happened -> safety -> next action)
    "err.contract": "⚠️ <b>{what}</b>\n{safety}\n➡️ {next}",
    "err.safe.yes": "Your message and task are safe and were not lost.",
    "err.safe.unknown": "Check your latest task status in /panel.",
    "err.auth.what": "Bot authentication with Telegram failed.",
    "err.auth.next": "Reconnect the bot token via Muse's secure credential form.",
    "err.forbidden.what": "This chat or action is not permitted.",
    "err.forbidden.next": "Message the bot in your private chat and ensure Start was pressed.",
    "err.conflict.what": "A concurrent update-consumer conflict occurred.",
    "err.conflict.next": "Verify only one listener process is running and webhooks stay disabled.",
    "err.rate_limit.what": "Telegram temporarily rate-limited requests.",
    "err.rate_limit.next": "Wait a few seconds and retry if needed.",
    "err.telegram_5xx.what": "Telegram servers returned a temporary server error.",
    "err.telegram_5xx.next": "Try again shortly.",
    "err.network_timeout.what": "Network connection to Telegram timed out or failed.",
    "err.network_timeout.next": "Check the Muse VM network connection and retry.",
    "err.state_corruption.what": "A corrupted state file was detected and quarantined.",
    "err.state_corruption.next": "Safe defaults were restored; run /doctor to inspect.",
    "err.user_input.what": "The input format or parameter was invalid.",
    "err.user_input.next": "Adjust the input and try again.",
    "err.unknown.what": "An unexpected error occurred.",
    "err.unknown.next": "Check /diag for details or retry.",
    "err.btn.retry": "🔄 Retry",
    "err.explain.github_rate_limit": (
        "Cause: GitHub's rate limit for our shared egress IP has been reached "
        "(60 requests/hour unauthenticated). This is not caused by the bot or your version. "
        "Wait about an hour and do not retry repeatedly."
    ),
    "err.explain.github_rate_limit_reset": (
        "Cause: GitHub's rate limit for our shared egress IP has been reached "
        "(60 requests/hour unauthenticated). This is not caused by the bot or your version. "
        "It resets around {reset_time}; do not retry repeatedly until then."
    ),
    "err.explain.rate_limit": (
        "Cause: Too many requests were sent in a short time and the service temporarily "
        "rate-limited access. Wait a few minutes and avoid retrying repeatedly."
    ),
    "err.explain.conn_closed": (
        "Cause: The server or proxy closed the connection mid-flight without a response. "
        "This is usually temporary — wait a few minutes and try once more."
    ),
    "err.explain.timeout": (
        "Cause: The server did not respond within the allowed time "
        "(temporary slowness or congestion). Wait a moment and try once more."
    ),
    "err.explain.dns": (
        "Cause: The server hostname could not be resolved (DNS). "
        "This is usually a temporary Muse VM network issue — try again in a few minutes "
        "or run /doctor."
    ),
    "err.explain.proxy_407": (
        "Cause: The egress proxy credential (HTTP 407) is stale or expired. "
        "Restarting the listener with a fresh environment usually fixes this — "
        "if it repeats, ask Muse to restart the listener cleanly."
    ),
    "err.explain.ssl": (
        "Cause: Establishing a secure SSL/TLS connection or verifying the certificate failed. "
        "This may be a temporary network/proxy or certificate issue — try again shortly "
        "or run /doctor if it repeats."
    ),
    "err.explain.conflict_409": (
        "Cause: Update consumer conflict (409 Conflict) — another listener instance may be "
        "running or a webhook may be active. Verify only one listener process is running."
    ),
    "err.explain.not_found_404": (
        "Cause: The requested file, release, or endpoint was not found (404). "
        "It may have been removed or not published yet — double-check and try again later."
    ),
    "err.explain.auth_401_403": (
        "Cause: The server refused access (401/403) — credentials or permissions were rejected. "
        "Verify the bot token only through Muse's secure form "
        "(for GitHub, this can also mean the rate limit was hit)."
    ),
    "err.explain.server_5xx": (
        "Cause: The remote server returned a temporary internal error (5xx). "
        "This is not your fault or the bot's settings — wait a few minutes and try again."
    ),
    "err.explain.disk_full": (
        "Cause: Disk space on the machine is full, so the file could not be saved. "
        "Free up space or delete old backups and check /doctor."
    ),
    "err.explain.permission_denied": (
        "Cause: Read/write permission was denied on the target file or directory. "
        "If this repeats, send this message to Muse so folder permissions can be checked."
    ),
    "err.explain.file_too_large_download": (
        "Cause: The file exceeds Telegram's 20 MB bot download limit. "
        "Send a smaller file or split it into parts."
    ),
    "err.explain.file_too_large_upload": (
        "Cause: The file exceeds Telegram's 50 MB bot upload limit. "
        "Create a smaller archive (e.g. vital tier) or split it into parts."
    ),
    "err.explain.network": (
        "Cause: A network error interrupted the connection to the server. "
        "This is usually temporary — wait a few minutes and try once more."
    ),
    "err.explain.unknown": (
        "Cause: The exact cause of this error is unknown. "
        "If it repeats, send this message to Muse or run /doctor."
    ),
    # Heartbeat & adaptive sleep
    "hb.title": (
        "💓 <b>Heartbeat &amp; Wake Status</b>\n"
        "Mode: <b>{mode}</b>\n"
        "Tier reason: {reason}\n"
        "Probe schedule: {probe_state}\n"
        "Cron status: {cron_status}\n"
        "Last real probe: {last_real_probe} · Today: {probes_today}\n"
        "Skip reason: {skip_reason}\n"
        "Timezone: {tz} · Local time: {local_time}\n"
        "Active lease expiry: {lease_expiry}\n"
        "Last owner activity: {last_owner_ago} · Until 12h cutoff: {cutoff_remaining}\n"
        "Last loop heartbeat: {last_hb}\n"
        "Last detected sleep gap: {last_gap}\n"
        "Wakes in last 24h: {wakes_24h}\n"
        "Queued items processed on wake: {wake_processed} · Inbox overflow: {overflow_n}\n"
        "Last error class: {last_err_class}\n"
        "Next scheduled probe: {next_probe}"
    ),
    "hb.unproven_notice": (
        "⚠️ <b>Honest status:</b> Heartbeat wake-from-sleep is NOT yet proven in a live test. "
        "When Muse is asleep, the bot does not reply until Muse wakes."
    ),
    "hb.mode.off": "Off (Kill Switch)",
    "hb.mode.awake": "Awake (normal)",
    "hb.mode.lease_active": "Full-rate lease active",
    "hb.mode.idle": "Idle (progressive backoff)",
    "hb.mode.sleep_allowed": "Sleep-allowed (probing paused)",
    "hb.mode.asleep_unknown": "Asleep (unknown)",
    "hb.mode.probing": "Probing",
    "hb.mode.degraded": "Degraded (task stalled)",
    "hb.mode.dormant_manual_wake": "Dormant (12h cutoff — manual wake required)",
    "hb.mode.provisioning_pending": "On — probe provisioning pending (waiting for Muse)",
    "hb.mode.probe_broken": "On — probe stale/stopped (wake coverage NOT working)",
    "hb.mode.probe_skipped": "On — cron alive, but real probe skipped",
    "hb.cron.running": "running (last tick {ago} ago)",
    "hb.cron.stopped": "stopped / stale (last tick {ago} ago)",
    "hb.cron.never": "never ran",
    "hb.probe.last_real": "{time} ({ago} ago)",
    "hb.probe.last_real_never": "never ran",
    "hb.skip.none": "none",
    "hb.probe.meta": "id: {probe_id} · schedule: {schedule}",
    "hb.probe.broken_fix": (
        "⚠️ <b>Fix required:</b> The scheduled probe is stale/stopped, so wake coverage is NOT "
        "working. Repair will run on Muse's next wake via probe-provisioned."
    ),
    "hb.probe.stale_alert": (
        "⚠️ <b>Heartbeat probe stopped</b>\n"
        "Heartbeat is enabled, but the scheduled wake probe went stale/stopped, so wake coverage "
        "is NOT working right now.\n"
        "Re-provisioning has been requested and will run automatically on Muse's next wake."
    ),
    "hb.reason.kill_switch": "Heartbeat disabled via kill switch",
    "hb.reason.dormant_cutoff": "12+ hours with no owner interaction",
    "hb.reason.no_owner_interaction": "No owner interaction recorded yet",
    "hb.reason.explicit_awake": "Explicit /awake lease is active",
    "hb.reason.active_lease": "Recent owner activity within full-rate lease window",
    "hb.reason.active_task": (
        "Active task, queued item, approval, or imminent reminder prevents sleep"
    ),
    "hb.reason.idle_backoff": (
        "Full-rate lease expired; probing with progressive backoff until sleep threshold"
    ),
    "hb.reason.sleep_threshold": "Silence exceeded {threshold} min threshold with no active task",
    "hb.reason.degraded_task": "Active task exceeded no-progress threshold",
    "hb.reason.timezone_unset": (
        "Owner timezone is not configured (set TG_TIMEZONE or /timezone <IANA>)"
    ),
    "hb.reason.daily_wake_cap": "Daily heartbeat probe cap reached",
    "hb.reason.interval_backoff": "Waiting for next adaptive probe interval",
    "hb.tz_warning": "⚠️ <b>Timezone warning:</b> {err}",
    "inbox.overflow_alert": (
        "⚠️ <b>Inbox capacity reached:</b> {count} excess message(s) queued in overflow "
        "in FIFO order (total pending overflow: {total}). Check /diag."
    ),
    "inbox.overflow_dropped_alert": (
        "🚨 <b>Inbox overflow cap reached:</b> {dropped} newest message(s) dropped after "
        "reaching the {cap}-item backlog limit. Drain or check /diag."
    ),
    "hb.awake.disabled": (
        "🛑 Heartbeat is disabled — enable it via /heartbeat first before setting an /awake lease."
    ),
    "hb.btn.enable": "▶️ Enable heartbeat",
    "hb.btn.disable": "⏹ Disable heartbeat",
    "hb.btn.refresh": "🔄 Refresh",
    "hb.btn.reset_routine": "🧹 Reset learned routine",
    "hb.btn.reset_confirm": "✅ Confirm reset",
    "hb.enabled": "💓 Heartbeat enabled.",
    "hb.disabled": "🛑 Heartbeat kill switch activated — wake probing stopped.",
    "hb.awake.set": "🔋 Awake lease set until {until} ({tz}).",
    "hb.awake.clamped": (
        "🔋 Awake lease set until {until} ({tz}) (clamped to remaining 12h inactivity budget)."
    ),
    "hb.awake.off": "🌙 Explicit awake lease cleared.",
    "hb.awake.usage": "Usage: <code>/awake 2h</code> or <code>/awake off</code>",
    "hb.routine.reset": "🧹 Local learned sleep histogram reset.",
    # Settings & language
    "settings.title": "⚙️ <b>Settings</b>",
    "settings.length": "📏 Answer length: {value}",
    "settings.length.short": "short",
    "settings.length.normal": "normal",
    "settings.length.detailed": "detailed",
    "settings.language": "🌐 Language: {value}",
    "settings.language.auto": "Auto",
    "settings.language.fa": "فارسی",
    "settings.language.en": "English",
    "settings.actions": "{on} Buttons",
    "settings.suggest": "{on} Suggestions",
    "settings.effects": "{on} Effects",
    "settings.timer": "{on} ⏱ Timer",
    "settings.stream": "{on} ⌨️ Live streaming (private)",
    "settings.stream_locked": "🔒 ⌨️ Live streaming (TG_NO_STREAM=1)",
    "settings.rich": "{on} 📄 Rich messages",
    "settings.rich_locked": "🔒 📄 Rich messages (TG_NO_RICH=1)",
    "settings.quiet": "{on} 🌙 Quiet",
    "settings.auto_topic": "{on} 🗂 Auto topic",
    "settings.auto_update": "{on} ⬆️ Auto-update check",
    "settings.auto_apply": "{on} ⚡️ Auto-apply updates",
    "settings.update_interval": "⏱ Update check interval: {hours}h",
    "settings.verbosity": "📢 Status verbosity: {value}",
    "settings.verbosity.quiet": "quiet",
    "settings.verbosity.normal": "normal",
    "settings.verbosity.verbose": "verbose",
    "settings.verbosity.log": "log only",
    "settings.voice": "{on} 🎙 Voice input",
    "settings.voice_env_locked": "🔒 🎙 Voice input (TG_NO_VOICE=1)",
    "settings.close": "✔️ Close",
    "verbose.title": "📢 <b>Status Verbosity</b>\nCurrent level: <b>{current}</b>",
    "verbose.updated": "📢 Status verbosity changed to <b>{value}</b>.",
    "verbose.usage": "Usage: <code>/verbose quiet|normal|verbose|log</code>",
    "language.title": "🌐 <b>Select Interface Language</b>\nCurrent mode: <b>{current}</b>",
    "language.btn.auto": "🤖 Auto",
    "language.btn.fa": "🇮🇷 فارسی",
    "language.btn.en": "🇬🇧 English",
    "language.updated": "🌐 Language switched to <b>{value}</b>.",
    "language.usage": "Usage: <code>/language auto|fa|en</code>",
    # Thinking phases & real-stage status
    "thinking.initial": "📥 Queued for Muse…",
    "thinking.phase.0": "🧠 Thinking",
    "thinking.phase.1": "🔎 Checking",
    "thinking.phase.2": "✍️ Writing",
    "thinking.phase.3": "⚙️ Still working",
    "thinking.timeout": "⚙️ Work is still in progress — I'll send the result when it's ready.",
    "thinking.timeout.working": "⚙️ Work is still in progress — I'll send the result when ready.",
    "thinking.timeout.asleep": (
        "💤 Muse appears asleep — your message stays queued until Muse wakes."
    ),
    "thinking.timeout.approval": (
        "🔐 Still waiting for a pending approval request (remaining: {remaining})."
    ),
    "status.stage.queued": "📥 Queued for Muse…",
    "status.stage.busy_queued": "📥 Previous task is still running — this message is queued.",
    "status.stage.busy_tip": "💡 Tip: customize status updates anytime with /verbose.",
    "status.stage.worker_running": "⚙️ Muse is working on your request…",
    "status.stage.running_tool": "🛠 Running tool: {tool}",
    "status.stage.waiting_approval": (
        "🔐 Waiting for your approval on the Allow card (remaining: {remaining})."
    ),
    "status.stage.waiting_approval_titled": (
        "🔐 Waiting for your approval for “{title}” on the Allow card (remaining: {remaining})."
    ),
    "status.stage.muse_asleep_queued": (
        "💤 Muse appears asleep — your message is queued until it wakes."
    ),
    "status.phase.queued": "Message received and queued",
    "status.phase.busy_queued": "Previous task is still running — this message is queued",
    "status.phase.asleep_queued": "Message queued — Muse may be asleep",
    "status.phase.muse_woke": "Muse woke up",
    "status.earlier_steps": "<i>+{count} earlier steps</i>",
    "status.final.completed_short": "✅ Done ({duration})",
    "status.final.verbose_footer": "⏱ Total time: {duration}",
    "status.final.cancelled": "⏹ Stopped — {reason}",
    "status.final.failed": "❌ Failed — {reason}",
    "status.reason.cancelled_by_owner": "cancelled by owner",
    "status.reason.timeout": "timed out",
    "status.reason.failed_generic": "task failed",
    "thinking.btn.stop": "⏹ Stop",
    "stop.none": "✅ No active task to stop.",
    "stop.active": "⏹ Stopped — task was left unfinished.",
    "stop.btn.continue": "▶️ Continue",
    "stop.btn.restart": "🔄 From scratch",
    "stop.already_done": "✅ That task had already completed.",
    # Modes
    "mode.image": "🎨 Generate image",
    "mode.video": "🎬 Generate video",
    "mode.code": "💻 Coding",
    "mode.search": "🔎 Search",
    "mode.prompt": "{label} — send your prompt:",
    "mode.btn.cancel": "❌ Cancel",
    "mode.received": "✅ Received, working on it…",
    "mode.cancelled": "❌ Cancelled.",
    "mode.expired": "⏰ Mode prompt timed out.",
    # Files, history, find, export
    "files.empty": "📁 No files have been sent yet.",
    "files.title": "📁 Recent files:",
    "files.default_name": "File",
    "files.missing": "That file is no longer in the recent list.",
    "history.title": "<b>🕘 Recent History</b>\n{lines}",
    "history.empty": "No history yet.",
    "find.usage": "Usage: <code>/find query</code>",
    "find.empty": "🔍 No matches found.",
    "find.title": "<b>🔍 Results</b>\n{lines}",
    "find.btn.jump": "↗️ Jump to message",
    "export.caption": "📤 <b>Conversation Export</b>",
    "export.title": "Conversation",
    "export.speaker.user": "You",
    "export.speaker.assistant": "Muse",
    # Topics
    "topic.default_name": "New Topic",
    "topic.auto_name": "New conversation · {stamp}",
    "topic.created": "🗂 Topic “{name}” created.",
    "topic.disabled": "🗂 Topics are not enabled for this bot (enable via BotFather).",
    # Saved bookmarks & prompt templates
    "saved.empty": "⭐ Nothing saved yet.",
    "saved.title": "⭐ Saved bookmarks:",
    "saved.added": "⭐ Saved.",
    "saved.deleted": "🗑 Deleted.",
    "saved.missing": "That bookmark no longer exists.",
    "prompts.empty": "📝 No prompt templates saved. Create one with /save.",
    "prompts.title": "📝 Prompt templates:",
    "prompts.usage": "Usage: <code>/save name | prompt text</code>",
    "prompts.saved": "📝 Template “{name}” saved.",
    "prompts.deleted": "🗑 Deleted.",
    "prompts.missing": "That template no longer exists.",
    # Undo
    "undo.confirm": "↩️ Delete the last assistant answer?\n<blockquote>{preview}</blockquote>",
    "undo.btn.yes": "✅ Yes",
    "undo.btn.no": "❌ No",
    "undo.empty": "No assistant answer to delete.",
    "undo.deleted": "↩️ Deleted.",
    "undo.cancelled": "❌ Cancelled.",
    # Photo quick menu
    "photo.menu.prompt": "📷 What should I do with this photo?",
    "photo.menu.desc": "📝 Describe",
    "photo.menu.ocr": "🔤 Read text",
    "photo.menu.edit": "🎨 Edit",
    "photo.menu.like": "✨ Make similar",
    "photo.menu.no": "Okay, I won't touch it.",
    # Reminders
    "reminder.default_text": "Reminder",
    "reminder.registered": "⏰ Reminder saved.",
    "reminder.registered_at": "⏰ Reminder set for {when}.",
    "reminder.usage": "Usage: <code>/later 10m text</code> or <code>/later tomorrow 9 text</code>",
    "reminder.empty": "⏰ No active reminders.",
    "reminder.title": "⏰ Reminders:",
    "reminder.late_note": " (slightly late; Muse was asleep)",
    "reminder.deliver": "⏰ <b>Reminder:</b> {text}{late}",
    "reminder.btn.done": "✅ Done",
    "reminder.btn.snooze": "⏰ +10 min",
    "reminder.status.done": "✅ Reminder completed.",
    "reminder.status.close": "✅ Reminder dismissed.",
    "reminder.status.snz": "⏰ Reminder snoozed for 10 minutes.",
    "reminder.status.del": "🗑 Reminder deleted.",
    # Approvals
    "approval.risk.low": "low",
    "approval.risk.medium": "medium",
    "approval.risk.high": "high",
    "approval.card": "⚠️ <b>Approval required: {title}</b>\n{details}\n<i>Risk level: {risk}</i>",
    "approval.card_scoped": (
        "⚠️ <b>Approval required: {title}</b>\n"
        "{details}\n"
        "Scope: <code>{scope}</code>\n"
        "{session_note}"
        "<i>Risk level: {risk} · Card valid until {expires}</i>"
    ),
    "approval.session_scope": "Session grant allows only {scope} until {until}\n",
    "approval.high_risk_note": "High-risk action — requires fresh approval every time.\n",
    "approval.btn.once": "✅ Once",
    "approval.btn.session": "✅ This session",
    "approval.btn.deny": "❌ Deny",
    "approval.resolved.once": "✅ Approved once: {title}",
    "approval.resolved.session": "✅ Approved for this scope until {until}: {scope}",
    "approval.resolved.deny": "❌ Denied: {title}",
    "approval.mismatch": "This button does not match the active approval card.",
    "approval.expired": "This approval request has expired.",
    "approval.notify.with_reason": (
        "🔐 <b>Approval needed in the Muse app: {site}</b>\n"
        "Why: {reason}\n"
        "Open the Muse app to approve or deny — this card cannot be approved inside Telegram."
    ),
    "approval.notify.simple": (
        "🔐 <b>Approval needed in the Muse app: {site}</b>\n"
        "Open the Muse app to approve or deny — this card cannot be approved inside Telegram."
    ),
    "approval.notify.btn_open_app": "📲 Open Muse app",
    "status.stage.waiting_approval_muse": (
        "🔐 Waiting for Allow confirmation in the Muse app for “{site}” ({remaining} remaining)"
    ),
    "status.approval.approved": "Approved: {site}",
    "status.approval.denied": "Denied: {site}",
    "status.approval.expired": "Request for “{site}” expired unanswered",
    # Secure link, secret guard, voice lock
    "secure_link.body": (
        "🔐 To connect <b>{service}</b>, tap the button below and enter credentials ONLY in the "
        "secure form. Never send secrets in chat."
    ),
    "secure_link.btn.open": "🔐 Secure form",
    "secure_link.btn.done": "✅ I entered it",
    "secret.deleted": "🗑 Deleted — enter secrets ONLY via the secure form, never in chat.",
    "secret.manual_delete": (
        "⚠️ That message contains a secret — please delete it immediately and use the secure form."
    ),
    "voice.locked": "🔒 Voice input is locked — please type instead.",
    "voice.locked_set": "🔒 Voice input locked.",
    "voice.unlocked": "🎙 Voice input unlocked (files are downloaded for transcription).",
    "voice.unlock_failed": (
        "⚠️ Could not unlock voice input because delivery is not ready ({reason}). "
        "Voice stays locked."
    ),
    "voice.status": "🎙 Voice status: <b>{state}</b>\nDelivery ready: {ready}",
    "voice.state.locked": "locked 🔒",
    "voice.state.unlocked": "unlocked 🎙",
    "voice.ready.yes": "ready ✅",
    "voice.ready.no": "unavailable ⚠️ ({reason})",
    "voice.usage": "Usage: <code>/voice status|on|off|reply off|auto|always</code>",
    "voice.download_failed": (
        "⚠️ <b>Could not download the voice file</b>\n"
        "{explanation}\n"
        "The voice message was not queued.\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "voice.forwarded_unavailable": (
        "⚠️ <b>Could not fetch this forwarded voice message</b>\n"
        "{explanation}\n"
        "The voice message was not queued.\n"
        "Technical detail: <code>{reason}</code>"
    ),
    # Answer actions, suggestions, timer, file fallback, reactions, inline
    "action.regen": "🔄 Again",
    "action.short": "✂️ Shorter",
    "action.long": "📖 More",
    "action.file": "📄 File",
    "action.save": "⭐ Save",
    "action.translate": "🌐 Translate",
    "suggestion.expired": "This suggestion has expired.",
    "timer.footer": "\n\n✅ Done · ⏱ {duration}",
    "file.default_title": "Full Answer",
    "file.summary_caption": "<b>{title}</b>\n<i>Full text is attached as a file.</i>",
    "code.default_title": "Code",
    "reaction.thumbs_down": "Sorry that wasn't helpful. What should I do?",
    "reaction.btn.regen": "🔄 Try again",
    "reaction.btn.long": "📖 More detail",
    "inline.ask": "🧠 Ask",
    "inline.tr": "🌐 Translate",
    "inline.rw": "✍️ Rewrite",
    "inline.srch": "🔎 Search",
    # Wake, nudge, callbacks, self-test
    "wake.notice": "🟡 Listener active (Muse state is not yet verified).",
    "nudge.allow": "⚙️ Work is in progress — no approval card is currently pending.",
    "callback.stale": "This button is no longer active.",
    "selftest.running": "🧪 Running self-test…",
    "selftest.send": "🧪 Send test",
    "selftest.edit": "🧪 Edit test",
    "selftest.broken_html": "<b>broken",
    "selftest.summary": ("🧪 <b>{ratio} passed</b>\n<blockquote expandable>{lines}</blockquote>"),
    "profile.short.online": "Private Muse — online (verified, global)",
    "profile.short.offline": "Private Muse — offline/unverified (global)",
    "selftest.btn.rerun": "🔄 Re-run",
    # Safe self-update
    "update.up_to_date": "✅ Bridge is up to date (current: {current} · latest: {latest}).",
    "update.already_latest": "Current version ({current}) is already at or newer than {latest}.",
    "update.downgrade_refused": (
        "⛔️ Downgrades ({current} → {target}) are never applied automatically."
    ),
    "update.available": (
        "⬆️ <b>Update available</b>\n"
        "Current: {current}\n"
        "Latest: {latest} ({tag})\n\n"
        "<b>Changelog:</b>\n{changelog}"
    ),
    "update.major_warning": (
        "\n\n⚠️ <b>Major version jump:</b> This upgrade is never auto-applied and requires "
        "explicit owner confirmation."
    ),
    "update.confirm_prompt": (
        "❓ <b>Confirm update</b>\n"
        "Current version: {current}\n"
        "Target version: {latest} ({tag})\n"
        "Commit SHA: {sha}\n"
        "SHA-256 digest: {digest}\n"
        "Verified signer: {signer}\n\n"
        "<b>Changelog:</b>\n{changelog}{warning}\n\n"
        "Safe sequence: download from pinned SHA → verify signature &amp; digest → "
        "sandboxed static check → backup → swap → restart → health check "
        "(auto-rollback on any failure)."
    ),
    "update.check_failed": (
        "⚠️ <b>Update check failed</b>\n"
        "{explanation}\n"
        "Your current version was left untouched.\n"
        "Technical detail: <code>{error}</code>"
    ),
    "update.confirm_expired": (
        "⚠️ This confirmation button is expired or invalid. Please run {cmd} again."
    ),
    "update.unsigned_refused": (
        "⛔️ Update refused: no valid signature or attestation found ({reason})."
    ),
    "update.auto_unsigned_refused": (
        "⛔️ Auto-update skipped because {tag} lacks a valid signature ({reason})."
    ),
    "update.applying": "⏳ Downloading, verifying, and applying {tag}…",
    "update.applied": (
        "✅ <b>Update applied</b>\n"
        "From {from_ver} to {to_ver}\n"
        "Verification: {verify_mode} ({verify_detail})\n"
        "Backup is retained until one post-update owner interaction confirms stability."
    ),
    "update.applied_restart_pending": (
        "✅ <b>New version files installed (restart pending)</b>\n"
        "From {from_ver} to {to_ver}\n"
        "Verification: {verify_mode} ({verify_detail})\n"
        "The listener will restart with a fresh environment in a few moments; "
        "run /status shortly to verify the running version.\n"
        "Backup is retained until health is confirmed."
    ),
    "update.aborted": (
        "⚠️ <b>Update aborted before swap</b>\n"
        "{explanation}\n"
        "Running version ({from_ver}) was left untouched.\n"
        "Technical detail: <code>{error}</code>"
    ),
    "update.rolled_back": (
        "↩️ <b>Update failed and rolled back automatically</b>\n"
        "{explanation}\n"
        "Active version: {from_ver} (attempted: {to_ver})\n"
        "Technical detail: <code>{error}</code>"
    ),
    "update.rollback_failed": (
        "🔴 <b>Critical rollback failure</b>\n"
        "{explanation}\n"
        "Previous version: {from_ver} · Attempted: {to_ver}\n"
        "Technical detail: <code>{error}</code>"
    ),
    "update.auto_notify": (
        "⬆️ <b>New release found</b>\n"
        "Current: {current}\n"
        "Latest: {latest} ({tag})\n\n"
        "<b>Changelog:</b>\n{changelog}{warning}"
    ),
    "update.auto_applied": (
        "✅ <b>Auto-update applied</b>\nFrom {from_ver} to {to_ver}\nVerification: {verify_mode}"
    ),
    "update.auto_rolled_back": (
        "↩️ <b>Auto-update failed and rolled back</b>\n"
        "{explanation}\n"
        "Active version: {from_ver} (attempted: {to_ver})\n"
        "Technical detail: <code>{error}</code>"
    ),
    "update.cancelled": "❌ Update cancelled.",
    "update.dismissed": "👌 Dismissed for now.",
    "update.btn.apply": "⬆️ Install {tag}",
    "update.btn.confirm": "✅ Confirm install {tag}",
    "update.btn.cancel": "❌ Cancel",
    "update.btn.later": "🕒 Not now",
    # Security fences & expiring group allowances
    "security.private_only": "🔒 This command is only available in the owner's private chat.",
    "security.private_only_alert": "🔒 Only available in the owner's private chat.",
    "panel.btn.groups": "👥 Allowed groups",
    "panel.groups.title": (
        "👥 <b>Active Allowed Groups (expiring &amp; invocation-bound)</b>\n{lines}"
    ),
    "panel.groups.empty": "No groups currently have an active reply allowance.",
    "panel.groups.btn.revoke_one": "🗑 Revoke {label}",
    "panel.groups.btn.revoke_all": "🗑 Revoke all groups",
    "panel.groups.revoked_one": "✅ Revoked allowance for group {chat_id}.",
    "panel.groups.revoked_all": "✅ Revoked {count} active group allowance(s).",
    # Privacy & retention
    "privacy.header": "🔒 <b>Privacy &amp; Data Retention</b>\n{retention}\n\n{rows}",
    "privacy.retention_line": (
        "Retention: history {history_days}d · archive {archive_days}d · DLQ {dlq_days}d"
    ),
    "privacy.row": "• {label}: {count} item(s) · {size} · oldest: {oldest}",
    "privacy.oldest_none": "—",
    "privacy.class.history": "History",
    "privacy.class.archive": "Inbox archive",
    "privacy.class.dead_letter": "Dead-letter queue",
    "privacy.class.dropped": "Dropped-update log",
    "privacy.class.all": "All listed classes",
    "privacy.btn.purge_history": "🗑 History",
    "privacy.btn.purge_archive": "🗑 Archive",
    "privacy.btn.purge_dlq": "🗑 DLQ",
    "privacy.btn.purge_dropped": "🗑 Dropped",
    "privacy.btn.purge_all": "🧹 Purge all",
    "privacy.btn.cycle_ret": "⏱ Retention",
    "privacy.btn.confirm": "✅ Yes, purge",
    "privacy.btn.cancel": "❌ Cancel",
    "privacy.confirm_prompt": (
        "⚠️ <b>Confirm Purge</b>\n"
        "Permanently delete “{label}”?\n"
        "Settings, reminders, saved items, and offset are untouched."
    ),
    "privacy.purged": "✅ Purged “{label}” ({count} item(s)).",
    "privacy.cancelled": "↩️ Purge cancelled.",
    # Phase 5A: onboarding, about, redesigned menu, sectioned settings, honest status & suggestions
    "onboarding.welcome": (
        "Hi! I'm <b>Buddy</b> 🤝\n\n"
        "<b>A few honest things to know:</b>\n"
        "• Unofficial, owner-only bridge (everyone else gets zero replies).\n"
        "• When Muse is asleep, messages wait in the queue until it wakes.\n"
        "• Local commands are free; regular messages consume Muse quota.\n"
        "• Muse app Allow/login/payment cards can only be approved in the Muse app.\n"
        "• Voice input is locked by default.\n\n"
        "Pick a quick first step:"
    ),
    "onboarding.btn.test": "🧪 Send test",
    "onboarding.btn.language": "🌐 Language",
    "onboarding.btn.status": "📡 Status",
    "onboarding.btn.help": "❓ Help",
    "onboarding.test_ok": "✅ Test message worked (zero quota used).",
    "about.body": (
        "ℹ️ <b>About &amp; Limits</b>\n"
        "• Unofficial, private Telegram bridge to Muse (owner-only).\n"
        "• While Muse is asleep, messages stay queued until it wakes.\n"
        "• Local commands run with zero Muse quota.\n"
        "• Muse app Allow/login/payment cards work only inside the Muse app.\n"
        "• Voice input stays locked until you unlock it."
    ),
    "menu.btn.new": "🆕 New chat",
    "menu.btn.reminders": "⏰ Reminders",
    "menu.btn.history": "📜 History",
    "menu.btn.about": "ℹ️ About & limits",
    "menu.btn.back": "↩️ Back to menu",
    "settings.hub.body": (
        "⚙️ <b>Settings</b>\n"
        "Choose a section:\n"
        "Language: {lang_label} · Display: {verbosity} · Quiet: {quiet}"
    ),
    "settings.sec.conversation.btn": "💬 Conversation",
    "settings.sec.conversation.body": (
        "💬 <b>Conversation</b>\nConfigure language, response length, and voice input lock."
    ),
    "settings.sec.display.btn": "🖥 Status display",
    "settings.sec.display.body": (
        "🖥 <b>Status Display</b>\nChoose progress verbosity, timer, streaming, and Rich messages."
    ),
    "settings.sec.notifications.btn": "🔔 Notifications",
    "settings.sec.notifications.body": (
        "🔔 <b>Notifications</b>\nEdit quiet hours range and message effects."
    ),
    "settings.sec.system.btn": "⚙️ System",
    "settings.sec.system.body": (
        "⚙️ <b>System</b>\nControl update checks, interval, and auto-topics."
    ),
    "settings.sec.advanced.btn": "🧰 Advanced",
    "settings.sec.advanced.body": (
        "🧰 <b>Advanced</b>\nReply buttons, suggestions, and optional flags."
    ),
    "settings.btn.back": "↩️ Back to settings",
    "settings.pick.length.title": "📝 <b>Response Length</b>\nPick your default:",
    "settings.pick.interval.title": "⏱ <b>Update Check Interval</b>\nPick a schedule:",
    "settings.pick.quiet_from.title": "🕘 <b>Quiet Hours Start</b>\nPick a time:",
    "settings.pick.quiet_to.title": "🕖 <b>Quiet Hours End</b>\nPick a time:",
    "settings.quiet_range": "🌙 Quiet hours: {on} ({start}–{end})",
    "settings.quiet_from.btn": "🕘 Start: {time}",
    "settings.quiet_to.btn": "🕖 End: {time}",
    "settings.wake_notice": "{on} 🔔 Wake notice",
    "settings.ephemeral": "{on} 💨 Ephemeral msgs",
    "settings.ephemeral_locked": "🔒 💨 Ephemeral msgs (TG_NO_EPHEMERAL=1)",
    "settings.interval_opt": "Every {hours}h",
    "status.summary": (
        "📡 <b>Bridge Status</b>\n"
        "{verdict}\n\n"
        "{next_step}\n\n"
        "Bot: {bot}\n"
        "Queue: {queue_state}\n"
        "Active grants: {grants}"
    ),
    "status.btn.tech": "🔧 Technical details",
    "panel.btn.tech": "🔧 Technical details",
    "status.next.normal": "Everything looks good — send your next message.",
    "status.next.listener_only": (
        "The listener is up, but Muse activity isn't verified yet; messages queue until it wakes."
    ),
    "status.next.waiting_wake": "Messages are queued and will be processed when Muse wakes.",
    "status.next.rate_limited": "Wait a moment — Telegram temporarily rate-limited requests.",
    "status.next.auth_error": "Bot token authentication failed and needs to be reconnected.",
    "status.next.conflict": "Polling conflict (409) — only one listener may run.",
    "status.next.degraded": "Connection is temporarily degraded; check technical details.",
    "status.next.dormant": "Long sleep mode — send a fresh message to wake the bridge.",
    "status.next.tz_invalid": "Timezone is invalid — set it with /timezone.",
    "cmd.unknown_suggest": "Unknown command. Did you mean {suggestion}?",
    "cmd.unknown.btn.try": "▶️ {cmd}",
    "cmd.unknown.btn.help": "❓ Help",
    "status.phase.working": "Working",
    # Phase 5B: timezone picker, voice buttons, reminder ergonomics
    "tz.picker_title": (
        "🌍 <b>Timezone</b>\n"
        "Current: {tz} ({local_time})\n"
        "Pick a city or send manually: <code>/timezone Area/City</code>"
    ),
    "tz.city.asia_tehran": "Tehran",
    "tz.city.europe_istanbul": "Istanbul",
    "tz.city.asia_dubai": "Dubai",
    "tz.city.europe_london": "London",
    "tz.city.europe_berlin": "Berlin",
    "tz.city.america_new_york": "New York",
    "tz.city.america_los_angeles": "Los Angeles",
    "tz.city.asia_tokyo": "Tokyo",
    "tz.city.australia_sydney": "Sydney",
    "tz.city.utc": "UTC",
    "settings.timezone": "🌍 Timezone: {tz}",
    "voice.btn.enable": "🎙 Enable voice",
    "voice.btn.disable": "🔒 Lock voice",
    "reminder.parse_error": (
        "⏰ Couldn't parse time “{bad}”.\n"
        "Examples: <code>/later 10m text</code>, "
        "<code>/later 2h call</code>, "
        "<code>/later tomorrow 9 meeting</code>"
    ),
    "reminder.missing_text": (
        "⏰ Understood time ({when}), but the reminder text is missing.\n"
        "Example: <code>/later 10m call Ali</code>"
    ),
    "reminder.registered_full": "⏰ Reminder set: {when} — {text}",
    "reminder.day.today": "Today",
    "reminder.day.tomorrow": "Tomorrow",
    # Phase 5B: relative time, pagination, delete confirmation
    "rel.just_now": "now",
    "rel.min_ago": "{n}m ago",
    "rel.hr_ago": "{n}h ago",
    "rel.day_ago": "{n}d ago",
    "pager.older": "⬅️ Older",
    "pager.newer": "Newer ➡️",
    "pager.page": "page {page}/{total}",
    "files.kind.document": "Document",
    "files.kind.photo": "Photo",
    "files.kind.video": "Video",
    "files.kind.animation": "Animation",
    "files.row": "{idx}. <b>{name}</b>\n<i>{meta}</i>",
    "files.title_paged": "📁 <b>Recent files</b> ({page})\n{lines}",
    "find.btn.jump_num": "↗️ {idx}. {label}",
    "find.title_paged": "<b>🔍 Results</b> ({page})\n{lines}",
    "history.title_paged": "<b>🕘 History</b> ({page})\n{lines}",
    "saved.del_confirm": "🗑 Delete this saved bookmark?\n<blockquote>{preview}</blockquote>",
    "saved.del_btn_yes": "✅ Yes, delete",
    "saved.del_btn_no": "↩️ Cancel",
    "saved.del_cancelled": "Delete cancelled.",
    "prompts.del_confirm": "🗑 Delete prompt template “{name}”?",
    "prompts.del_btn_yes": "✅ Yes, delete",
    "prompts.del_btn_no": "↩️ Cancel",
    "prompts.del_cancelled": "Template delete cancelled.",
    # Phase 5B: approval scope label, notification tiers
    "approval.btn.session_scoped": "✅ Session: {scope}",
    "settings.notify_answers": "{on} Ring on final answers",
    "settings.notify_approvals": "{on} Ring on approvals",
    "settings.notify_reminders": "{on} Ring on reminders",
    "settings.reminder_quiet_hours": "{on} Respect quiet hours for reminders",
    # Phase 5B: modes, summary prompt, photo quick menu
    "mode.received_labeled": "✅ {label} — received, working on it…",
    "mode.summary": "📋 Summary",
    "summary.prompt": "📋 What should I summarize? Send text or pick recent conversation:",
    "summary.btn.recent": "📄 Recent conversation",
    "summary.recent_queued": "📋 Summarizing recent conversation…",
    "photo.menu.send": "📤 Just send",
    "photo.menu.cancel": "✖️ Do nothing",
    "photo.menu.sent": "📤 Photo sent to Muse.",
    "photo.attached_note": "📷 Attached to your photo",
    # Phase 5B: /new, /topic, inline, export, /test plain labels, doctor mode strings
    "cmd.new.grants_revoked_n": "🔐 Revoked {count} previous session grant(s).",
    "cmd.new.grants_reset": "🔐 Previous session grants cleared.",
    "topic.no_permission": "🗂 The bot doesn't have permission to create topics in this chat.",
    "topic.failed_reason": (
        "🗂 <b>Topic creation failed</b>\n{explanation}\nTechnical detail: <code>{reason}</code>"
    ),
    "inline.placeholder": "⏳ {mode} — working on it…",
    "export.caption_detail": "📤 <b>Conversation Export</b> · {count} messages ({date_range})",
    "export.date_empty": "no messages",
    "selftest.chk.getMe": "Telegram API connection",
    "selftest.chk.send": "Send message",
    "selftest.chk.edit": "Edit message",
    "selftest.chk.reaction": "Set reaction",
    "selftest.chk.typing": "Typing indicator",
    "selftest.chk.html_fallback": "Plain-text HTML fallback",
    "selftest.chk.html_split": "Long message splitting",
    "selftest.chk.heartbeat": "Listener heartbeat",
    "doctor.update.mode.auto_apply": "auto-apply",
    "doctor.update.mode.notify": "notify",
    "doctor.update.mode.off": "off",
    "doctor.update.backup.confirmed": "confirmed",
    "doctor.update.backup.held": "held",
    # Phase 6A-1: voice transcript echo, doc/forward quick menus, /queue, wake batching
    "transcript.echo": "🎙 <b>Voice transcript:</b>\n{text}",
    "transcript.echo_dur": "🎙 <b>Voice transcript ({duration}):</b>\n{text}",
    "transcript.btn.summarize": "📋 Summarize",
    "transcript.btn.reply": "↩️ Reply",
    "transcript.btn.save": "🔖 Save",
    "transcript.queued.sum": "📋 Transcript summary queued.",
    "transcript.queued.reply": "↩️ Reply request for transcript queued.",
    "doc.menu.prompt": "📄 What should I do with {name}?",
    "fwd.menu.prompt": "↪️ What should I do with this forwarded message from {origin}?",
    "fwd.menu.prompt_plain": "↪️ What should I do with this forwarded message?",
    "qm.btn.sum": "📋 Summarize",
    "qm.btn.ext": "🔎 Extract",
    "qm.btn.tr": "🌐 Translate",
    "qm.btn.save": "🔖 Save",
    "qm.btn.send": "📤 Send",
    "qm.btn.no": "✖️ Ignore",
    "qm.no": "Okay, I won't touch it.",
    "qm.queued.sum": "📋 Summary request queued.",
    "qm.queued.ext": "🔎 Extraction request queued.",
    "qm.queued.tr": "🌐 Translation request queued.",
    "qm.queued.send": "📤 Queued for Muse.",
    "qm.attached_note": "📎 Attached to your recent item",
    "queue.title": "📥 <b>Queue ({count})</b>",
    "queue.overflow_note": "⚠️ {count} message(s) in overflow.",
    "queue.asleep_hint": (
        "💤 Muse is not verified online right now — messages stay queued until it wakes."
    ),
    "queue.empty": "📥 <b>Queue is empty.</b> No waiting messages.",
    "queue.active_note": "⚙️ {count} active task(s) running.",
    "queue.item_no_text": "(no text)",
    "queue.more_note": "and {count} more…",
    "queue.btn.cancel_item": "✖ Cancel {idx}",
    "queue.btn.refresh": "🔄 Refresh",
    "queue.btn.clear_all": "🗑 Clear queue",
    "queue.clear_confirm": "⚠️ Remove all {count} waiting message(s) from the queue?",
    "queue.clear_btn_yes": "Yes, clear",
    "queue.clear_btn_no": "Cancel",
    "queue.cancelled_one": "✖ Removed from queue.",
    "queue.cleared_all": "🗑 Cleared {count} queued message(s).",
    "queue.already_drained": "Already picked up by Muse.",
    "queue.btn.view": "📥 View queue",
    "queue.asleep_ack": (
        "💤 Muse may be asleep right now — your messages stay queued until it wakes."
    ),
    "queue.wake_batch": "🌅 Muse woke up and picked up {count} queued messages together.",
    # Phase 6A-2: recurring reminders, pinned dashboard, find/history filters, topic lifecycle
    "reminder.recur.daily": "Daily",
    "reminder.recur.weekdays": "Weekdays",
    "reminder.recur.weekly": "Weekly",
    "reminder.registered_recur": "⏰ {recur} reminder set: {when} — {text}",
    "reminder.btn.snooze_10": "⏰ +10m",
    "reminder.btn.snooze_60": "⏰ +1h",
    "reminder.btn.snooze_tom": "🌅 Tomorrow",
    "reminder.btn.edit": "✏️",
    "reminder.btn.back": "↩️ Back",
    "reminder.snooze.pick": "⏰ Snooze for how long?\n<i>{text}</i>",
    "reminder.status.snz_10": "⏰ Reminder snoozed 10 min ({when}).",
    "reminder.status.snz_60": "⏰ Reminder snoozed 1 hour ({when}).",
    "reminder.status.snz_tom": "⏰ Reminder moved to tomorrow ({when}).",
    "reminder.status.done_next": "✅ Done for now · Next: {when}",
    "reminder.edit.prompt": (
        "✏️ Send a new time or text for this reminder:\n<i>{text}</i>\n"
        "Example: <code>daily 09:30 Workout</code> or just new text"
    ),
    "reminder.edit.updated": "✏️ Reminder updated: {when} — {text}",
    "reminder.edit.updated_recur": "✏️ {recur} reminder updated: {when} — {text}",
    "reminder.edit.not_found": "⏰ Reminder not found.",
    "dash.title": "📌 <b>Live Muse Dashboard</b>",
    "dash.line.presence": "📡 Bridge: {listener} · Muse: {muse}",
    "dash.line.queue": "📥 Queue: {queued} waiting · {active} active",
    "dash.line.queue_ovf": "📥 Queue: {queued} waiting ({overflow} overflow) · {active} active",
    "dash.line.reminder": "⏰ Next reminder: {summary}",
    "dash.line.reminder_none": "None",
    "dash.line.heartbeat": "💓 Heartbeat: {state}",
    "dash.hb.off": "Off",
    "dash.updated": "<i>Updated: {clock}</i>",
    "dash.pin_failed": "<i>⚠️ Could not pin message — live updates still work on this message.</i>",
    "dash.unpinned": "📌 Dashboard unpinned and auto-refresh stopped.",
    "dash.not_pinned": "📌 No pinned dashboard is active.",
    "dash.btn.refresh": "🔄 Refresh",
    "dash.btn.queue": "📥 Queue",
    "dash.btn.reminders": "⏰ Reminders",
    "dash.btn.unpin": "📌 Unpin",
    # Phase 6A-3: find/history filters, full-hit view, topic lifecycle
    "filter.role.all": "All",
    "filter.role.user": "You",
    "filter.role.assistant": "Muse",
    "filter.days.0": "All time",
    "filter.days.1": "Today",
    "filter.days.7": "7d",
    "filter.days.30": "30d",
    "filter.scope.here": "This topic",
    "filter.scope.all": "All topics",
    "filter.summary": "<i>Filter: {parts}</i>",
    "find.btn.full": "📖 {idx}",
    "find.hit.title": "📖 <b>Full Message</b>\n{role} · {when} ({age}){topic}\n\n{text}",
    "find.hit.back": "↩️ Back to results",
    "find.hit.topic_tag": " · Topic {topic}",
    "topic.list.title": "🗂 <b>Topics ({count})</b>\n{lines}",
    "topic.list.empty": "🗂 No topics recorded yet. Create one with /topic.",
    "topic.status.open": "🟢 Open",
    "topic.status.closed": "🔒 Closed",
    "topic.closed": "🔒 Topic {label} closed.",
    "topic.reopened": "🔓 Topic {label} reopened.",
    "topic.already_closed": "🔒 Topic {label} was already closed.",
    "topic.already_open": "🔓 Topic {label} was already open.",
    "topic.action_failed": (
        "🗂 <b>Could not update topic</b>\n{explanation}\nTechnical detail: <code>{reason}</code>"
    ),
    "topic.need_thread": (
        "🗂 Run this inside a topic or pass a topic ID or name (e.g. <code>/topic close 42</code>)."
    ),
    "topic.btn.close": "🔒 Close {label}",
    "topic.btn.reopen": "🔓 Reopen {label}",
    "topic.btn.refresh": "🔄 Refresh",
    # Phase 6B-3: topics as projects & continue in private
    "action.continue_private": "➡️ Private",
    "find.topic_badge": "[🗂 {topic}]",
    "topic.card.title": "📋 <b>{label}</b> (<code>{tid}</code>) · {status}",
    "topic.card.context": "📌 <b>Context:</b> {text}",
    "topic.card.context_empty": "📌 <b>Context:</b> not set yet",
    "topic.card.summary": "📝 <b>Summary:</b> {text}",
    "topic.card.summary_empty": "📝 <b>Summary:</b> not set yet",
    "topic.card.stats": "💬 Messages: {count} · Last activity: {age}",
    "topic.pin_failed": "⚠️ Could not pin the card (missing pin permission).",
    "topic.context_saved": "📌 Topic context saved.",
    "topic.context_cleared": "📌 Topic context cleared.",
    "topic.summary_saved": "📝 Topic summary saved.",
    "topic.summary_cleared": "📝 Topic summary cleared.",
    "topic.local_summary.title": "📝 <b>Local topic summary</b>\n{summary}",
    "topic.local_summary.empty": "Not enough messages in this topic yet for a summary.",
    "topic.search.usage": "🔎 Usage: <code>/topic search query</code>",
    "topic.search.title": "🔎 <b>Topic search for “{query}” ({count})</b>\n{lines}",
    "topic.search.empty": "🔎 Nothing found across topics for “{query}”.",
    "topic.search.hits": "{count} hit(s)",
    "topic.handoff.title": "📦 <b>Topic {label} ({tid}) closed</b>\n\n{summary}",
    "topic.handoff.summary_fallback": "No summary recorded.",
    "topic.private.from_group": "➡️ <b>Continuing in private from group {source}</b>\n\n{excerpt}",
    "topic.private.from_topic": "➡️ <b>Continuing in private from topic {source}</b>\n\n{excerpt}",
    "topic.private.group_ack": "➡️ Continuing in private chat.",
    "topic.private.already_main": "You are already in the main private chat.",
    "topic.private.default_prompt": "Continue this in private chat:",
    "topic.wsumm.queued": "📝 Asked Muse to summarize this topic.",
    "topic.btn.card": "📋 {label}",
    "topic.btn.pin": "📌 Pin/Sync",
    "topic.btn.wsumm": "📝 AI summary",
    "topic.btn.pinsum": "📌 Save & pin",
    "topic.btn.close_summary": "🔒 Close+sum",
    "topic.btn.continue_private": "➡️ Main chat",
    "topic.btn.all_topics": "🗂 All topics",
    # Phase 6B-4: Muse app continuity & /files library
    "muse.home.title": "🌌 <b>Muse app continuity</b>",
    "muse.home.counts": "🗂 Spaces: {spaces} · 🎯 Goals: {goals} · 📦 Artifacts: {artifacts}",
    "muse.home.synced": "🔄 Last synced: {age}",
    "muse.home.unsynced": "ℹ️ Not synced from the Muse app yet.",
    "muse.home.note": "⚠️ Allow/secure-entry cards can only be approved inside the Muse app.",
    "muse.tab.spaces.title": "🗂 <b>Muse spaces ({count})</b>\n{lines}",
    "muse.tab.goals.title": "🎯 <b>Muse goals ({count})</b>\n{lines}",
    "muse.tab.artifacts.title": "📦 <b>Muse artifacts ({count})</b>\n{lines}",
    "muse.tab.empty": "ℹ️ Nothing synced yet.",
    "muse.btn.spaces": "🗂 Spaces",
    "muse.btn.goals": "🎯 Goals",
    "muse.btn.artifacts": "📦 Artifacts",
    "muse.btn.thread": "📱 App thread",
    "muse.btn.sync": "🔄 Sync",
    "muse.btn.back": "↩️ Back",
    "muse.btn.send": "📤 {label}",
    "muse.btn.open_url": "🔗 {label}",
    "muse.btn.handoff": "🔄 Continue in app",
    "muse.btn.to_note": "📝 Muse note",
    "muse.btn.to_space": "🗂 Muse space",
    "muse.btn.new_space": "➕ New space",
    "muse.sync.queued": "🔄 Requested Muse continuity sync.",
    "muse.artifact.missing": "⚠️ Artifact not found in the synced list.",
    "muse.artifact.path_denied": "🔒 Access to that file path was denied.",
    "muse.artifact.send_failed": "⚠️ Could not send “{title}”.",
    "muse.artifact.queued": "📤 Queued request to send “{title}”.",
    "muse.thread.title": "📱 <b>Thread continuity: {label}</b>",
    "muse.thread.linked": "🔗 App link: <code>{url}</code>",
    "muse.thread.unlinked": "ℹ️ No Muse app link recorded for this thread yet.",
    "muse.thread.handoff_queued": "🔄 Queued request to continue in the Muse app.",
    "muse.saved.prompt": "📝 <b>Send to Muse</b>\n<i>{preview}</i>",
    "muse.saved.pick_space": "🗂 Pick a Muse space:",
    "muse.saved.queued_note": "📝 Queued request to create a Muse note.",
    "muse.saved.queued_space": "🗂 Queued request to save to space “{space}”.",
    "files.kind.all": "All",
    "files.kind.audio": "Audio",
    "files.kind.voice": "Voice",
    "files.kind.video_note": "Video note",
    "files.filter_empty": "📁 No files match that filter.",
    "files.filter_summary": "Filter: {parts}",
    "files.detail.title": "📄 <b>{name}</b>",
    "files.detail.source": "Source: {source}",
    "files.detail.topic": "Topic: {topic}",
    "files.detail.space": "Space: {space}",
    "files.detail.path": "Path: {path}",
    "files.detail.caption": "Caption: {caption}",
    "files.btn.resend": "📤 Resend",
    "files.btn.open": "🔗 Open",
    "files.btn.back": "↩️ Files",
    "files.source.worker": "Muse",
    "files.source.auto_file": "Auto-file",
    "files.source.export": "Export",
    "files.source.artifact": "Artifact",
    "files.source.cli": "CLI",
    # Phase 6B-5: modes as experiences & saved prompt library
    "mode.image.prompt": (
        "🎨 Send your image prompt.\nStyle: <b>{style}</b> · Size: <b>{size}</b>"
    ),
    "mode.image.opt_none": "Default",
    "mode.image.style.photo": "Photo",
    "mode.image.style.art": "Art",
    "mode.image.style.minimal": "Minimal",
    "search.sources_heading": "🔗 <b>Sources</b>",
    "summary.prompt_target": "📝 <b>Summarize</b>\nCurrent target: {target}\nOr send text/reply:",
    "summary.target.recent": "{count} recent message(s)",
    "summary.target.topic": "{count} recent message(s) in topic {topic}",
    "summary.recent_queued_target": "📝 Summarizing {count} recent message(s)…",
    "prompts.filter_empty": "📝 No saved prompts match that filter.",
    "prompts.filter_summary": "Filter: {parts}",
    "prompts.folder_all": "All",
    "prompts.updated": "📝 Updated prompt “{name}”.",
    "prompts.shortcut_reserved": "⚠️ Shortcut {name} is reserved by a built-in command.",
    "prompts.shortcut_used": "📝 Queued prompt “{name}”.",
    "prompts.edit_prompt": (
        "✏️ Send new text for “{name}” (optional: <code>[Folder] #tag @shortcut | text</code>):"
    ),
    # Phase 6B-1: voice replies & per-chat voice mode
    "voice.status_reply_line": "Voice replies: <b>{mode}</b>",
    "voice.reply_mode.off": "Off",
    "voice.reply_mode.auto": "Auto (on voice)",
    "voice.reply_mode.always": "Always",
    "voice.reply_mode.locked": "Locked 🔒",
    "voice.reply_set": "🎙 Voice replies: <b>{mode}</b>",
    "voice.reply_chat_set": "🎙 Voice replies for <code>{chat}</code>: <b>{mode}</b>",
    "voice.reply_chat_cleared": "🎙 Cleared voice reply override for <code>{chat}</code>.",
    "voice.reply_locked": "🔒 Voice replies stay off while voice input is locked.",
    "voice.reply_chat_invalid": "⚠️ That chat is not allowed or not found.",
    "voice.btn.reply_off": "Off",
    "voice.btn.reply_auto": "Auto",
    "voice.btn.reply_always": "Always",
    "settings.voice_reply": "🔊 Voice replies: {value}",
    "settings.pick.voice_reply.title": "🔊 <b>Voice Reply Mode</b>",
    # Phase 6B-2: proactive digest, deadline nudges, bg-task notifications
    "settings.notify_bg_tasks": "🛠 Background tasks: {on}",
    "settings.notify_digest": "🌅 Daily digest: {on}",
    "digest.state.on": "On",
    "digest.state.off": "Off",
    "digest.nudge.off": "Off",
    "digest.nudge.min": "{n}m before",
    "digest.dur_sec": "{n}s",
    "digest.dur_min": "{m}m {s}s",
    "digest.dur_hr": "{h}h {m}m",
    "digest.panel.body": (
        "🌅 <b>Daily Digest &amp; Nudges</b>\n"
        "Status: <b>{state}</b>\n"
        "Morning time: {time}\n"
        "Deadline nudge: {nudge}\n"
        "Defer in quiet hours: <b>{quiet}</b>\n"
        "Sent today: {sent} / {cap}\n"
        "Today's brief items: {items}"
    ),
    "digest.panel.muted_today": "<i>🔕 Today's digest and nudges are muted.</i>",
    "digest.wake_note.ok": "<i>✅ Live heartbeat probe has been observed.</i>",
    "digest.wake_note.hb_off": (
        "<i>⚠️ Heartbeat is off; scheduled digest waits until the system is awake.</i>"
    ),
    "digest.wake_note.probe_unverified": (
        "<i>⚠️ Automatic wake is still unproven live; if asleep, digest arrives after wake.</i>"
    ),
    "digest.brief.title": "🌅 <b>Daily Brief — {date}</b>",
    "digest.brief.title_preview": "🌅 <b>Daily Brief Preview — {date}</b>",
    "digest.brief.section_items": "<b>Schedule &amp; brief items:</b>",
    "digest.brief.section_reminders": "<b>Today's reminders ({count}):</b>",
    "digest.brief.reminders_none": "⏰ No reminders scheduled for today.",
    "digest.brief.reminders_later": "<i>({count} more scheduled for later days)</i>",
    "digest.brief.queue_waiting": "📥 {count} queued message(s) waiting.",
    "digest.nudge.body": "⏳ {minutes}m until reminder:\n<i>{text}</i>",
    "digest.muted_today": "🔕 Today's digest and nudges are muted.",
    "digest.usage": ("Usage: <code>/digest [status|on|off|now|time HH:MM|nudge min|cap n]</code>"),
    "digest.btn.enable": "✅ Enable",
    "digest.btn.disable": "⏸ Disable",
    "digest.btn.now": "📤 Send now",
    "digest.btn.time": "🕒 {time}",
    "digest.btn.nudge": "⏳ {value}",
    "digest.btn.cap": "🔢 Cap: {cap}",
    "digest.btn.quiet": "🌙 Quiet: {state}",
    "digest.btn.reminders": "⏰ Reminders",
    "digest.btn.queue": "📥 Queue",
    "digest.btn.mute_today": "🔕 Mute today",
    "digest.btn.settings": "⚙️ Settings",
    "bg_task.title.ok": "✅ <b>Background task finished:</b> {title}",
    "bg_task.title.failed": "❌ <b>Background task failed:</b> {title}",
    "bg_task.title.cancelled": "⏹ <b>Background task cancelled:</b> {title}",
    # Item 13: /schedule agent jobs
    "schedule.title": "🗓 <b>Scheduled agent tasks:</b>",
    "schedule.empty": (
        "No scheduled tasks yet.\nExample: <code>/schedule 30m summarize today's news</code>"
    ),
    "schedule.paused_badge": "paused",
    "schedule.created": "🗓 Scheduled for {when}:\n<i>{prompt}</i>",
    "schedule.created_recur": "🔁 Scheduled ({recur}) — next run {when}:\n<i>{prompt}</i>",
    "schedule.cancelled": "🗑 Scheduled task cancelled.",
    "schedule.paused": "⏸ Scheduled task paused.",
    "schedule.resumed": "▶️ Scheduled task resumed.",
    "schedule.snoozed": "⏰ Snoozed until {when}.",
    "schedule.snooze_pick": "⏰ Snooze this scheduled task until when?",
    "schedule.not_found": "That scheduled task was not found or already finished.",
    "schedule.limit_reached": "Limit of 30 active scheduled tasks reached; cancel one first.",
    "schedule.missing_prompt": "Got time ({when}), but the task prompt is missing.",
    "schedule.parse_error": (
        "Could not parse “{bad}”.\n"
        "Example: <code>/schedule 2h status report</code> or "
        "<code>/schedule daily 09:00 check</code>"
    ),
    "schedule.usage": (
        "Usage: <code>/schedule [when task | list | pause # | "
        "resume # | snooze # 15|60|tom | cancel #]</code>"
    ),
    "schedule.wake.hb_off": (
        "<i>⚠️ Heartbeat is off; due tasks wait in queue until Muse wakes.</i>"
    ),
    "schedule.wake.probe_ok": (
        "<i>ℹ️ Probe is active, though automatic wake from deep sleep is not yet proven live.</i>"
    ),
    "schedule.wake.probe_unverified": (
        "<i>⚠️ Automatic wake is not yet proven live; if asleep, due tasks run after Muse wakes.</i>"
    ),
    "schedule.triggered.body": "🗓 <b>Scheduled task queued</b>\n<i>{prompt}</i>\n{state_note}",
    "schedule.triggered.online": "🟢 Muse activity is fresh; it should be picked up shortly.",
    "schedule.triggered.asleep": "🟡 Queued until Muse wakes up.",
    "schedule.btn.list": "🗓 List",
    "schedule.btn.cancel": "🗑 Cancel",
    "schedule.btn.snooze": "⏰ Snooze",
    "schedule.btn.snz_15": "+15m",
    "schedule.btn.snz_60": "+1h",
    "schedule.btn.snz_tom": "Tomorrow 09:00",
    # Item 14: local semantic search
    "find.semantic.title": "🧠 <b>Semantic search</b> ({page})\n{lines}",
    "find.semantic.fallback": "🧠 <i>No exact match — closest semantic results:</i>",
    "find.semantic.empty": "No related semantic matches found in history, saved items, or files.",
    "find.semantic.btn": "🧠 Semantic",
    "find.scope.all": "All",
    "find.scope.history": "History",
    "find.scope.saved": "Saved",
    "find.scope.files": "Files",
    # Schedules panel entry
    "panel.btn.schedules": "🗓 Schedules",
    # Memory backup & restore
    "panel.btn.backup": "💾 Memory backup",
    "settings.backup": "{on} 💾 Memory backup",
    "settings.backup_locked": "🔒 💾 Memory backup (TG_NO_BACKUP=1)",
    "backup.tier.vital": "vital",
    "backup.tier.full": "full",
    "backup.disabled": "⚠️ Memory backup is currently disabled (settings or env kill-switch).",
    "backup.already_running": (
        "⏳ A backup is already in progress.\n"
        "Started: {started} · Stage: {stage}\n"
        "Your request was coalesced into it."
    ),
    "backup.rate_limited": "⏳ Please wait a moment before requesting another backup.",
    "backup.failed": (
        "❌ <b>Backup failed</b>\n{explanation}\n{partial_note}\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "backup.failed.no_partial": "No partial file remains on disk.",
    "backup.failed.partial_present": "⚠️ A partial file may remain on disk; please check.",
    "backup.stage.starting": "Starting",
    "backup.stage.scanning": "Scanning files & secrets",
    "backup.stage.compressing": "Compressing",
    "backup.stage.uploading": "Uploading to Telegram",
    "backup.stage.running": "Running",
    "backup.progress.ack": "⏳ Starting backup…\nTier: {tier}",
    "backup.progress.scanning": (
        "🔍 Scanning files and checking secret patterns…\nTier: {tier} · Elapsed: {elapsed}"
    ),
    "backup.progress.compressing": (
        "📦 Compressing {count} file(s)…\nTier: {tier} · Elapsed: {elapsed}"
    ),
    "backup.progress.uploading": (
        "📤 Uploading to Telegram…\n"
        "Tier: {tier} · {count} file(s) · Size: {size} · Elapsed: {elapsed}"
    ),
    "backup.progress.done": (
        "✅ Backup delivered\nTier: {tier} · {count} file(s) · Size: {size} · Duration: {elapsed}"
    ),
    "backup.status.title": (
        "📊 <b>Memory Backup Status</b>\n"
        "{state}\n"
        "Last successful backup: {last_backup}\n"
        "Schedule: {schedule}\n"
        "Next run: {next_run}\n"
        "Listener/API reachability: {reachability}"
    ),
    "backup.status.state_idle": "Current state: Idle{disabled_note}",
    "backup.status.state_running": (
        "Current state: ⏳ Running — {stage}\n"
        "Tier: {tier} · Started: {started} · Elapsed: {elapsed}"
    ),
    "backup.status.state_running_files": (
        "Current state: ⏳ Running — {stage} ({count} file(s))\n"
        "Tier: {tier} · Started: {started} · Elapsed: {elapsed}"
    ),
    "backup.status.disabled_note": " (disabled)",
    "backup.status.last_none": "No successful backup recorded yet",
    "backup.status.btn.refresh": "🔄 Refresh",
    "backup.status.reach.poll_ok": "🟢 Active (last successful poll: {ago} ago)",
    "backup.status.reach.active_no_ts": (
        "🟡 Listener active (no successful poll timestamp recorded yet)"
    ),
    "backup.status.reach.degraded": "🟠 Degraded: <code>{reason}</code>",
    "backup.status.reach.stale": "🔴 Listener heartbeat is stale or unknown",
    "backup.tz.fallback_suffix": "fallback",
    "backup.send_failed": (
        "❌ <b>Backup was created and saved locally, but Telegram upload failed</b>\n"
        "{explanation}\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "backup.usage": (
        "Usage:\n• /backup — instant vital backup\n"
        "• /backup full — instant full backup\n"
        "• /backup status — live backup & reachability status\n"
        "• /backup schedule — configure schedule\n"
        "• /backup list — list stored backups"
    ),
    "backup.caption.manual": (
        "💾 <b>Manual Memory Backup</b> — {jalali}\n"
        "Gregorian: {greg}\n"
        "Tier: {tier} · {count} files · Size: {size}\n"
        "🛡 Secret scan (known patterns): clean"
    ),
    "backup.caption.auto": (
        "💾 <b>Scheduled Backup</b> — {jalali}\n"
        "Gregorian: {greg}\n"
        "Tier: {tier} · {count} files · Size: {size}\n"
        "🛡 Secret scan (known patterns): clean"
    ),
    "backup.caption.late": "⚠️ This backup ran late after sleep (once only, not stacked).",
    "backup.caption.resend": (
        "📤 <b>Backup Re-send</b> — {jalali}\nGregorian: {greg}\nTier: {tier} · Size: {size}"
    ),
    "backup.auto.notify_only": (
        "{caption}\n\nSaved locally: <code>{name}</code> (notify-only mode)."
    ),
    "backup.oversized": (
        "⚠️ Backup size ({size}) exceeds the Telegram bot upload limit ({limit}).\n"
        "The zip was saved locally; try the vital tier or split delivery:"
    ),
    "backup.btn.try_vital": "📦 Vital backup",
    "backup.btn.split_send": "✂️ Split send",
    "backup.split.part_caption": "📦 Part {idx} of {total} · Size: {size}",
    "backup.secret_abort.export": (
        "⛔ <b>Backup aborted (secret pattern detected — {total} hit(s))</b>\n"
        "No zip was written. Matches (file and pattern name only):\n{hits}\n\n"
        "<i>Secret scanning checks known patterns only and is not a guarantee.</i>"
    ),
    "backup.secret_abort.import": (
        "⛔ <b>Restore aborted (secret pattern inside zip — {total} hit(s))</b>\n"
        "No files were written. Matches (file and pattern name only):\n{hits}\n\n"
        "<i>Secret scanning checks known patterns only and is not a guarantee.</i>"
    ),
    "backup.mode.off": "Off",
    "backup.mode.interval": "Every {hours}h",
    "backup.mode.daily": "Daily at {time}",
    "backup.mode.weekly": "Weekly ({day}) at {time}",
    "backup.weekday.0": "Monday",
    "backup.weekday.1": "Tuesday",
    "backup.weekday.2": "Wednesday",
    "backup.weekday.3": "Thursday",
    "backup.weekday.4": "Friday",
    "backup.weekday.5": "Saturday",
    "backup.weekday.6": "Sunday",
    "backup.send_state.on": "On ✅",
    "backup.send_state.off": "Notify only ⬜️",
    "backup.schedule.next_none": "—",
    "backup.schedule.title": (
        "🗓 <b>Memory Backup Schedule</b>\n"
        "Status: {mode}\n"
        "Tier: {tier} · Keep: {keep_n}\n"
        "Send zip attachment: {send_zip}\n"
        "Timezone: {tz}\n"
        "Last successful backup: {last_run}\n"
        "Next run: {next_run}"
    ),
    "backup.schedule.btn.every": "Every {hours}h",
    "backup.schedule.btn.custom": "✏️ Custom hours",
    "backup.schedule.btn.daily": "📅 Daily",
    "backup.schedule.btn.weekly": "🗓 Weekly",
    "backup.schedule.btn.keep": "📦 Keep: {n}",
    "backup.schedule.btn.send": "📎 Send zip: {state}",
    "backup.schedule.btn.tier": "🏷 Tier: {tier}",
    "backup.schedule.btn.off": "⏹ Turn off",
    "backup.schedule.btn.now": "⚡ Backup now",
    "backup.schedule.btn.list": "📂 List backups",
    "backup.schedule.btn.back": "⬅️ Back",
    "backup.schedule.pick_daily": "📅 Pick daily backup time ({tz}):",
    "backup.schedule.pick_weekly_day": "🗓 Pick weekday for weekly backup:",
    "backup.schedule.pick_weekly_time": "🕒 Pick time for {day} ({tz}):",
    "backup.schedule.pick_keep": "📦 How many recent backups to keep? (newest is never deleted)",
    "backup.schedule.keep_opt": "Keep {n}",
    "backup.schedule.custom_prompt": "✏️ Send interval in hours ({min_h}–{max_h}, e.g. 12):",
    "backup.schedule.custom_invalid": "Please send a valid number between {min_h} and {max_h}.",
    "backup.schedule.updated": "✅ Backup schedule updated: {summary}",
    "backup.schedule.nl_confirm": "🗓 Set this backup schedule?\n<b>{summary}</b>",
    "backup.schedule.nl_btn.confirm": "✅ Confirm",
    "backup.schedule.nl_btn.cancel": "❌ Cancel",
    "backup.schedule.nl_cancelled": "Backup schedule change cancelled.",
    "backup.list.empty": "📂 No stored backups yet.",
    "backup.list.title": "📂 <b>Stored Backups</b> (page {page})\n{lines}",
    "backup.list.missing": "That backup file no longer exists.",
    "backup.list.btn.send": "📤 Send",
    "backup.list.btn.delete": "🗑 Delete",
    "backup.list.btn.prev": "◀️ Prev",
    "backup.list.btn.next": "Next ▶️",
    "backup.list.del_confirm": "🗑 Delete backup <code>{name}</code>?",
    "backup.list.del_yes": "✅ Yes, delete",
    "backup.list.del_no": "❌ No",
    "backup.list.deleted": "✅ Deleted backup <code>{name}</code>.",
    "backup.restore.too_big_download": (
        "⚠️ File size ({size}) exceeds Telegram bot download limit ({limit}) "
        "and cannot be restored from Telegram."
    ),
    "backup.restore.download_failed": (
        "❌ <b>Failed to download backup zip</b>\n"
        "{explanation}\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "backup.restore.verify_failed": (
        "⛔ <b>Backup verification failed</b>\nNo files were written:\n{problems}"
    ),
    "backup.restore.summary": (
        "📦 <b>Backup verified</b>\n"
        "Tier: {tier} · Files: {files} · Overwrite: {overwrite} · Size: {size}"
        "{code_note}{sched_note}\n\n"
        "Existing files will be backed up first. "
        "<i>SHA-256 manifest detects corruption, not tampering; only restore zips you trust.</i>"
    ),
    "backup.restore.code_warning": (
        "⚠️ Contains {count} executable code file(s); "
        "you will get a separate second prompt after confirming."
    ),
    "backup.restore.schedules_note": (
        "📋 Includes SCHEDULES.md (live jobs cannot be restored by file copy; recreate manually)."
    ),
    "backup.restore.btn.confirm": "✅ Confirm restore",
    "backup.restore.btn.cancel": "❌ Cancel",
    "backup.restore.cancelled": "Restore cancelled; no files were modified.",
    "backup.restore.code_prompt": (
        "⚠️ <b>Second confirmation — executable code files</b>\n"
        "This backup contains these code files:\n{files}\n\n"
        "Include and write these code files too?"
    ),
    "backup.restore.btn.include_code": "✅ Yes, include code files",
    "backup.restore.btn.skip_code": "🛡 Non-code files only",
    "backup.restore.done": (
        "✅ <b>Restore complete</b>\n"
        "Written: {written} file(s){skipped_note}\n"
        "Pre-import backup: <code>{backup_dir}</code>"
    ),
    "backup.restore.skipped_code_note": " · Skipped code: {count} file(s)",
    "backup.restore.rolled_back": (
        "⚠️ <b>Write error — automatic rollback complete</b>\n"
        "{explanation}\n"
        "Changes were rolled back to keep previous files intact.\n"
        "Pre-import backup: <code>{backup_dir}</code>\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "backup.restore.failed": (
        "⛔ <b>Restore aborted</b>\n"
        "{explanation}\n{details}\n"
        "Technical detail: <code>{reason}</code>"
    ),
    "secret.reason.definite_credential": "exact credential shape",
    "secret.reason.assignment_context": "password/token assignment",
    "secret.reason.assignment_in_document_text": "password/token assignment in document text",
    "secret.reason.credential_context": "with credential label/context",
    "secret.reason.credential_context_in_binary": "credential shape with context inside binary doc",
    "secret.reason.valid_jwt_structure": "valid JWT structure",
    "secret.reason.binary_shape_no_context": (
        "shape-only match in binary file without credential context"
    ),
    "secret.reason.binary_lone_header": "lone key header without body in binary file",
    "secret.reason.custom_pattern_match": "custom secret-guard pattern match",
    "backup.excluded_caption_note": (
        "⚠️ {total} ambiguous file(s) excluded from backup (no values):\n{hits}"
    ),
    "backup.excluded_caption_short": (
        "⚠️ {total} ambiguous file(s) excluded — see details in next message."
    ),
    "backup.excluded_report": (
        "⚠️ <b>Files excluded from backup ({total} item(s))</b>\n"
        "Backup completed without these files (file, pattern, and reason only):\n{hits}"
    ),
}

CATALOGS: dict[Locale, dict[str, str]] = {
    "fa": FA_CATALOG,
    "en": EN_CATALOG,
}

CommandGroup = Literal["conversation", "modes", "files_history", "settings", "diagnostics"]
COMMAND_GROUPS: tuple[CommandGroup, ...] = (
    "conversation",
    "modes",
    "files_history",
    "settings",
    "diagnostics",
)


@dataclass(frozen=True, slots=True)
class CommandMeta:
    """Single canonical command entry driving both Telegram menu and `/help`."""

    name: str
    group: CommandGroup
    desc_fa: str
    desc_en: str
    args_fa: str = ""
    args_en: str = ""
    aliases: tuple[str, ...] = ()

    def description(self, lang: Locale) -> str:
        return self.desc_fa if lang == "fa" else self.desc_en

    def args_hint(self, lang: Locale) -> str:
        return self.args_fa if lang == "fa" else self.args_en


COMMAND_CATALOG: tuple[CommandMeta, ...] = (
    # conversation (10)
    CommandMeta(
        name="menu",
        group="conversation",
        desc_fa="📋 منوی اصلی",
        desc_en="📋 Main menu",
        aliases=("start",),
    ),
    CommandMeta(name="help", group="conversation", desc_fa="❓ راهنما", desc_en="❓ Help"),
    CommandMeta(
        name="new",
        group="conversation",
        desc_fa="🆕 گفت‌وگوی تازه",
        desc_en="🆕 New conversation",
    ),
    CommandMeta(
        name="topic",
        group="conversation",
        desc_fa="🗂 مدیریت موضوع‌ها",
        desc_en="🗂 Manage topics",
        args_fa="[نام | list | close | reopen]",
        args_en="[name | list | close | reopen]",
        aliases=("topics",),
    ),
    CommandMeta(
        name="retry",
        group="conversation",
        desc_fa="🔄 تلاش دوباره",
        desc_en="🔄 Retry last request",
    ),
    CommandMeta(
        name="undo",
        group="conversation",
        desc_fa="↩️ حذف آخرین پاسخ",
        desc_en="↩️ Undo last reply",
    ),
    CommandMeta(
        name="cancel",
        group="conversation",
        desc_fa="⏹ توقف کار جاری",
        desc_en="⏹ Stop active task",
    ),
    CommandMeta(
        name="digest",
        group="conversation",
        desc_fa="🌅 گزارش روزانه و هشدارها",
        desc_en="🌅 Daily digest & nudges",
        args_fa="[on|off|now]",
        args_en="[on|off|now]",
    ),
    CommandMeta(
        name="later",
        group="conversation",
        desc_fa="⏰ یادآوری",
        desc_en="⏰ Set reminder",
        args_fa="10m متن",
        args_en="10m text",
        aliases=("remind",),
    ),
    CommandMeta(
        name="schedule",
        group="conversation",
        desc_fa="🗓 کارهای زمان‌بندی‌شده",
        desc_en="🗓 Scheduled agent tasks",
        args_fa="[زمان کار]",
        args_en="[when task]",
        aliases=("schedules",),
    ),
    CommandMeta(
        name="reminders",
        group="conversation",
        desc_fa="⏰ یادآوری‌ها",
        desc_en="⏰ List reminders",
    ),
    CommandMeta(
        name="private",
        group="conversation",
        desc_fa="➡️ ادامه در چت خصوصی",
        desc_en="➡️ Continue in private",
        args_fa="[توضیح]",
        args_en="[note]",
    ),
    CommandMeta(
        name="muse",
        group="conversation",
        desc_fa="🌌 فضاها، اهداف و فایل‌های Muse",
        desc_en="🌌 Muse spaces, goals & artifacts",
        args_fa="[spaces|goals|artifacts|thread]",
        args_en="[spaces|goals|artifacts|thread]",
    ),
    # modes (5)
    CommandMeta(
        name="image",
        group="modes",
        desc_fa="🎨 ساخت عکس",
        desc_en="🎨 Generate image",
        args_fa="[متن]",
        args_en="[prompt]",
    ),
    CommandMeta(
        name="video",
        group="modes",
        desc_fa="🎬 ساخت ویدیو",
        desc_en="🎬 Generate video",
        args_fa="[متن]",
        args_en="[prompt]",
    ),
    CommandMeta(
        name="code",
        group="modes",
        desc_fa="💻 کدنویسی",
        desc_en="💻 Coding mode",
        args_fa="[متن]",
        args_en="[prompt]",
    ),
    CommandMeta(
        name="search",
        group="modes",
        desc_fa="🔎 جستجو",
        desc_en="🔎 Web search",
        args_fa="[متن]",
        args_en="[query]",
    ),
    CommandMeta(
        name="summary",
        group="modes",
        desc_fa="📝 خلاصه",
        desc_en="📝 Summary",
        args_fa="[متن]",
        args_en="[text]",
        aliases=("recap",),
    ),
    # files_history (7)
    CommandMeta(
        name="files",
        group="files_history",
        desc_fa="📁 فایل‌های اخیر",
        desc_en="📁 Recent files",
    ),
    CommandMeta(
        name="history",
        group="files_history",
        desc_fa="🕘 تاریخچه",
        desc_en="🕘 Recent history",
    ),
    CommandMeta(
        name="find",
        group="files_history",
        desc_fa="🔍 جستجو در تاریخچه",
        desc_en="🔍 Search history",
        args_fa="متن",
        args_en="text",
    ),
    CommandMeta(
        name="export",
        group="files_history",
        desc_fa="📤 خروجی گفت‌وگو",
        desc_en="📤 Export conversation",
    ),
    CommandMeta(
        name="backup",
        group="files_history",
        desc_fa="💾 بکاپ حافظه",
        desc_en="💾 Memory backup",
        args_fa="[full|schedule|list]",
        args_en="[full|schedule|list]",
    ),
    CommandMeta(
        name="saved",
        group="files_history",
        desc_fa="⭐ ذخیره‌شده‌ها",
        desc_en="⭐ Saved bookmarks",
        aliases=("bookmark",),
    ),
    CommandMeta(
        name="prompts",
        group="files_history",
        desc_fa="📝 قالب‌های آماده",
        desc_en="📝 Prompt templates",
    ),
    CommandMeta(
        name="save",
        group="files_history",
        desc_fa="💾 ذخیره قالب",
        desc_en="💾 Save prompt template",
        args_fa="نام | متن",
        args_en="name | text",
    ),
    # settings (5)
    CommandMeta(
        name="settings",
        group="settings",
        desc_fa="⚙️ تنظیمات",
        desc_en="⚙️ Settings",
    ),
    CommandMeta(
        name="language",
        group="settings",
        desc_fa="🌐 تغییر زبان",
        desc_en="🌐 Switch language",
        args_fa="auto|fa|en",
        args_en="auto|fa|en",
    ),
    CommandMeta(
        name="verbose",
        group="settings",
        desc_fa="📢 جزئیات وضعیت",
        desc_en="📢 Status verbosity",
        args_fa="quiet|normal|verbose|log",
        args_en="quiet|normal|verbose|log",
    ),
    CommandMeta(
        name="voice",
        group="settings",
        desc_fa="🎙 صوت و پاسخ صوتی",
        desc_en="🎙 Voice input & replies",
        args_fa="on|off|reply",
        args_en="on|off|reply",
    ),
    CommandMeta(
        name="timezone",
        group="settings",
        desc_fa="🕒 منطقه زمانی",
        desc_en="🕒 Owner timezone",
        args_fa="Asia/Tehran",
        args_en="Asia/Tehran",
    ),
    CommandMeta(
        name="privacy",
        group="settings",
        desc_fa="🔒 حریم خصوصی و نگهداری",
        desc_en="🔒 Privacy & data retention",
    ),
    # diagnostics (9)
    CommandMeta(
        name="status",
        group="diagnostics",
        desc_fa="📡 خلاصه وضعیت و قدم بعدی",
        desc_en="📡 Plain-language status & next step",
    ),
    CommandMeta(
        name="queue",
        group="diagnostics",
        desc_fa="📥 صف پیام‌ها و لغو",
        desc_en="📥 View & cancel queued messages",
    ),
    CommandMeta(
        name="dashboard",
        group="diagnostics",
        desc_fa="📌 داشبورد زنده سنجاق‌شده",
        desc_en="📌 Pinned live status dashboard",
        args_fa="[off]",
        args_en="[off]",
    ),
    CommandMeta(
        name="panel",
        group="diagnostics",
        desc_fa="🎛 هاب تنظیمات، مجوزها و گروه‌ها",
        desc_en="🎛 Hub for settings, grants & groups",
    ),
    CommandMeta(
        name="diag",
        group="diagnostics",
        desc_fa="🩺 جزئیات فنی و گزارش خطا",
        desc_en="🩺 Technical details & error bundle",
    ),
    CommandMeta(
        name="doctor",
        group="diagnostics",
        desc_fa="🩺 بررسی سریع سلامت پل",
        desc_en="🩺 Automated bridge health check",
    ),
    CommandMeta(
        name="heartbeat",
        group="diagnostics",
        desc_fa="💓 وضعیت ضربان",
        desc_en="💓 Heartbeat status",
        args_fa="[on|off]",
        args_en="[on|off]",
    ),
    CommandMeta(
        name="awake",
        group="diagnostics",
        desc_fa="🔋 اجاره بیداری",
        desc_en="🔋 Awake lease",
        args_fa="[2h|off]",
        args_en="[2h|off]",
    ),
    CommandMeta(
        name="test",
        group="diagnostics",
        desc_fa="🧪 خودآزمایی",
        desc_en="🧪 Self-test",
    ),
    CommandMeta(
        name="update",
        group="diagnostics",
        desc_fa="⬆️ بررسی و نصب نسخه جدید",
        desc_en="⬆️ Check/apply bridge updates",
        args_fa="[apply]",
        args_en="[apply]",
    ),
)

COMMANDS_FA: tuple[tuple[str, str], ...] = tuple((c.name, c.desc_fa) for c in COMMAND_CATALOG)
COMMANDS_EN: tuple[tuple[str, str], ...] = tuple((c.name, c.desc_en) for c in COMMAND_CATALOG)

COMMANDS_BY_LOCALE: dict[Locale, tuple[tuple[str, str], ...]] = {
    "fa": COMMANDS_FA,
    "en": COMMANDS_EN,
}

BOT_PROFILE_BY_LOCALE: dict[Locale, dict[str, str]] = {
    "fa": {
        "description": (
            "ربات خصوصی Muse. فقط به صاحبش پاسخ می‌دهد؛ پیام‌های دیگران نادیده گرفته می‌شوند."
        ),
        "short_description": "Muse خصوصی — فقط صاحب ربات",
    },
    "en": {
        "description": (
            "Private Muse bot. Responds only to its owner; messages from everyone else are ignored."
        ),
        "short_description": "Private Muse — owner only",
    },
}


def t(key: str, lang: str = DEFAULT_LOCALE, **kwargs: Any) -> str:
    """Translate `key` into `lang` (`fa` | `en`), falling back to `fa` and logging once."""
    locale = normalize_locale(lang)
    catalog = CATALOGS[locale]
    template = catalog.get(key)
    if template is None:
        if (locale, key) not in _MISSING_LOGGED:
            _MISSING_LOGGED.add((locale, key))
            log_event(_LOGGER, logging.WARNING, "i18n_missing_key", lang=locale, key=key)
        template = FA_CATALOG.get(key)
        if template is None:
            if ("fa", key) not in _MISSING_LOGGED:
                _MISSING_LOGGED.add(("fa", key))
                log_event(_LOGGER, logging.WARNING, "i18n_missing_key", lang="fa", key=key)
            return key
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError, IndexError):
        return template


def render_help(lang: str = DEFAULT_LOCALE) -> str:
    """Render grouped localized `/help` HTML directly from `COMMAND_CATALOG`."""
    locale = normalize_locale(lang)
    sections: list[str] = [t("help.header", locale)]
    for group in COMMAND_GROUPS:
        lines: list[str] = [t(f"help.group.{group}", locale)]
        for cmd in COMMAND_CATALOG:
            if cmd.group != group:
                continue
            desc = html.escape(cmd.description(locale))
            args = cmd.args_hint(locale)
            if locale == "fa":
                head = bidi_ltr(f"/{cmd.name}")
                if args:
                    escaped_args = html.escape(args)
                    arg_part = (
                        f" <code>{bidi_ltr(escaped_args)}</code>"
                        if args.isascii()
                        else f" <code>{escaped_args}</code>"
                    )
                else:
                    arg_part = ""
            else:
                head = f"/{cmd.name}"
                arg_part = f" <code>{html.escape(args)}</code>" if args else ""
            lines.append(f"{head}{arg_part} — {desc}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


# Derive backward-compatible help.body catalog entries directly from COMMAND_CATALOG.
FA_CATALOG["help.body"] = render_help("fa")
EN_CATALOG["help.body"] = render_help("en")


def thinking_phases(lang: str = DEFAULT_LOCALE) -> tuple[tuple[int, str], ...]:
    """Return honest elapsed-only status label (no timer-invented activity labels)."""
    return ((0, t("status.phase.working", lang)),)


def format_language_mode_label(mode: str, ui_lang: str, detected_lang: Locale | None = None) -> str:
    """Return human-readable label for a language mode (`auto` | `fa` | `en`)."""
    norm_mode = normalize_language_mode(mode)
    base = t(f"settings.language.{norm_mode}", ui_lang)
    if norm_mode == "auto" and detected_lang is not None:
        sub = t(f"settings.language.{detected_lang}", ui_lang)
        return f"{base} ({sub})"
    return base
