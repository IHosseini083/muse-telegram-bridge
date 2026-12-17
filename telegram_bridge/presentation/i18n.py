"""Typed localization catalogs (fa/en), BiDi-safe helpers, and Telegram command metadata.

All user-facing bot strings live here so zero hardcoded UI strings remain in domain,
gateway, or daemon modules. Missing keys fall back to Persian (`fa`) and log once.
"""

from __future__ import annotations

import logging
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

_LOGGER = get_logger("telegram_bridge.i18n")
_MISSING_LOGGED: set[tuple[str, str]] = set()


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
    "help.body": (
        "<b>راهنما</b>\n"
        "پیام بفرست تا Muse با همه ابزارهایش جوابت را بدهد.\n\n"
        f"{LRI}/menu{PDI} منو · {LRI}/new{PDI} گفت‌وگوی تازه · "
        f"{LRI}/image /video /code /search{PDI} حالت‌های ویژه\n"
        f"{LRI}/later 10m{PDI} متن — یادآوری · {LRI}/reminders{PDI} یادآوری‌ها · "
        f"{LRI}/settings{PDI} تنظیمات · {LRI}/language{PDI} زبان\n"
        f"{LRI}/files{PDI} فایل‌های اخیر · {LRI}/saved{PDI} ذخیره‌شده‌ها · "
        f"{LRI}/find{PDI} متن — جستجو در تاریخچه\n"
        f"{LRI}/export{PDI} خروجی HTML · {LRI}/diag{PDI} عیب‌یابی · "
        f"{LRI}/test{PDI} خودآزمایی · {LRI}/cancel{PDI} توقف"
    ),
    "cmd.unknown": f"دستور ناشناخته است. {LRI}/help{PDI} را بزن.",
    "cmd.new.done": "🆕 گفت‌وگوی تازه شروع شد.",
    "cmd.retry.empty": "چیزی برای تلاش دوباره نیست.",
    # Status & diagnostics
    "status.body": (
        "📡 <b>وضعیت پل</b>\n"
        "ربات: {bot}\n"
        "کارهای فعال: {pending}\n"
        "زبان: {lang_label}\n"
        "شنونده: فعال ✅"
    ),
    "status.btn.refresh": "🔄 تازه‌سازی",
    "status.btn.diag": "🩺 عیب‌یابی",
    "status.grants": "🔐 مجوزهای نشست فعال: {grants}",
    "status.grants.none": "ندارد",
    "status.btn.revoke_grants": "🚫 لغو همه مجوزها",
    "grants.revoked": "🚫 همه مجوزهای نشست لغو شدند.",
    "diag.body": (
        "🩺 <b>عیب‌یابی</b>\n"
        "آپتایم شنونده: {uptime} دقیقه · {pid}\n"
        "ضربان حلقه: {loop_age} ثانیه پیش · ضربان شنونده: {hb_age} ثانیه پیش\n"
        "صف ورودی: {inbox_n} · کارهای فعال: {pending_n}\n"
        "غریبه‌های ردشده (۲۴ ساعت): {dropped_n}\n"
        "آخرین خطا: {last_error}"
    ),
    "diag.btn.refresh": "🔄 تازه‌سازی",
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
    "settings.actions": "{on} دکمه‌های پاسخ",
    "settings.suggest": "{on} پیشنهادها",
    "settings.effects": "{on} افکت پیام",
    "settings.timer": "{on} ⏱ تایمر",
    "settings.stream": "{on} ⌨️ تایپ‌نما (چت خصوصی)",
    "settings.stream_locked": f"🔒 ⌨️ تایپ‌نما (قفل با {LRI}TG_NO_STREAM=1{PDI})",
    "settings.rich": "{on} 📄 پیام پیشرفته (Rich)",
    "settings.rich_locked": f"🔒 📄 پیام پیشرفته (قفل با {LRI}TG_NO_RICH=1{PDI})",
    "settings.quiet": "{on} 🌙 سکوت شبانه",
    "settings.anim": "{on} ایموجی متحرک",
    "settings.auto_topic": "{on} 🗂 موضوع خودکار",
    "settings.close": "✔️ بستن",
    "language.title": "🌐 <b>انتخاب زبان رابط</b>\nحالت فعلی: <b>{current}</b>",
    "language.btn.auto": "🤖 خودکار (Auto)",
    "language.btn.fa": "🇮🇷 فارسی",
    "language.btn.en": "🇬🇧 English",
    "language.updated": "🌐 زبان به <b>{value}</b> تغییر کرد.",
    "language.usage": f"قالب: <code>{LRI}/language auto|fa|en{PDI}</code>",
    # Thinking phases & stop/continue
    "thinking.initial": "🧠 در حال فکر کردن…",
    "thinking.phase.0": "🧠 در حال فکر کردن",
    "thinking.phase.1": "🔎 در حال بررسی",
    "thinking.phase.2": "✍️ در حال نوشتن",
    "thinking.phase.3": "⚙️ هنوز در حال کار",
    "thinking.timeout": "⚙️ هنوز در حال کارم — نتیجه را وقتی آماده شد می‌فرستم.",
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
    "undo.confirm": "↩️ آخرین پاسخ حذف شود؟",
    "undo.btn.yes": "✅ بله",
    "undo.btn.no": "❌ نه",
    "undo.empty": "پاسخی برای حذف نیست.",
    "undo.deleted": "↩️ حذف شد.",
    "undo.cancelled": "❌ لغو شد.",
    # Photo quick menu
    "photo.menu.prompt": "📷 با این عکس چه کار کنم؟",
    "photo.menu.desc": "📝 توضیح بده",
    "photo.menu.ocr": "🔤 متن را بخوان",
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
    "reminder.btn.snooze": "⏰ ۱۰ دقیقه دیگر",
    "reminder.status.done": "✅ یادآوری انجام شد.",
    "reminder.status.close": "✅ یادآوری بسته شد.",
    "reminder.status.snz": "⏰ یادآوری ۱۰ دقیقه به تعویق افتاد.",
    "reminder.status.del": "🗑 یادآوری حذف شد.",
    # Approvals
    "approval.risk.low": "کم",
    "approval.risk.medium": "متوسط",
    "approval.risk.high": "بالا",
    "approval.card": "⚠️ <b>تأیید لازم است: {title}</b>\n{details}\n<i>سطح خطر: {risk}</i>",
    "approval.btn.once": "✅ یک بار",
    "approval.btn.session": "✅ این نشست",
    "approval.btn.deny": "❌ رد",
    "approval.expired": "این درخواست تأیید منقضی شده.",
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
    "reaction.btn.regen": "🔄 دوباره تلاش کن",
    "reaction.btn.long": "📖 بیشتر توضیح بده",
    "inline.ask": "🧠 بپرس",
    "inline.tr": "🌐 ترجمه",
    "inline.rw": "✍️ بازنویسی",
    "inline.srch": "🔎 جستجو",
    # Wake, nudge, callbacks, self-test
    "wake.notice": "🟢 بیدارم و آماده‌ام.",
    "nudge.allow": (
        "⚙️ هنوز در حال کارم — اگر Muse کارت «Allow» نشان داد، لطفاً در اپ Muse تأییدش کن."
    ),
    "callback.stale": "این دکمه دیگر فعال نیست.",
    "selftest.running": "🧪 در حال خودآزمایی…",
    "selftest.send": "🧪 تست ارسال",
    "selftest.edit": "🧪 تست ویرایش",
    "selftest.broken_html": "<b>خراب",
    "selftest.summary": ("🧪 <b>{ratio} قبول</b>\n<blockquote expandable>{lines}</blockquote>"),
    "selftest.btn.rerun": "🔄 اجرای دوباره",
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
    "help.body": (
        "<b>Help</b>\n"
        "Send any message and Muse will answer with all its tools.\n\n"
        "/menu Menu · /new Fresh chat · /image /video /code /search Special modes\n"
        "/later 10m text — Reminder · /reminders Reminders\n"
        "/settings Settings · /language Language\n"
        "/files Recent files · /saved Bookmarks · /find text — Search history\n"
        "/export HTML export · /diag Diagnostics · /test Self-test · /cancel Stop"
    ),
    "cmd.unknown": "Unknown command. Send /help to see available commands.",
    "cmd.new.done": "🆕 Started a new conversation.",
    "cmd.retry.empty": "Nothing to retry yet.",
    # Status & diagnostics
    "status.body": (
        "📡 <b>Bridge Status</b>\n"
        "Bot: {bot}\n"
        "Active tasks: {pending}\n"
        "Language: {lang_label}\n"
        "Listener: active ✅"
    ),
    "status.btn.refresh": "🔄 Refresh",
    "status.btn.diag": "🩺 Diagnostics",
    "status.grants": "🔐 Active session grants: {grants}",
    "status.grants.none": "none",
    "status.btn.revoke_grants": "🚫 Revoke all grants",
    "grants.revoked": "🚫 All session grants revoked.",
    "diag.body": (
        "🩺 <b>Diagnostics</b>\n"
        "Listener uptime: {uptime} min · {pid}\n"
        "Loop heartbeat: {loop_age}s ago · Listener heartbeat: {hb_age}s ago\n"
        "Inbox queue: {inbox_n} · Active tasks: {pending_n}\n"
        "Strangers dropped (24h): {dropped_n}\n"
        "Last error: {last_error}"
    ),
    "diag.btn.refresh": "🔄 Refresh",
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
    "settings.actions": "{on} Answer buttons",
    "settings.suggest": "{on} Suggestions",
    "settings.effects": "{on} Message effects",
    "settings.timer": "{on} ⏱ Timer",
    "settings.stream": "{on} ⌨️ Live streaming (private)",
    "settings.stream_locked": "🔒 ⌨️ Live streaming (TG_NO_STREAM=1)",
    "settings.rich": "{on} 📄 Rich messages",
    "settings.rich_locked": "🔒 📄 Rich messages (TG_NO_RICH=1)",
    "settings.quiet": "{on} 🌙 Quiet hours",
    "settings.anim": "{on} Animated emoji",
    "settings.auto_topic": "{on} 🗂 Auto topic",
    "settings.close": "✔️ Close",
    "language.title": "🌐 <b>Select Interface Language</b>\nCurrent mode: <b>{current}</b>",
    "language.btn.auto": "🤖 Auto",
    "language.btn.fa": "🇮🇷 فارسی",
    "language.btn.en": "🇬🇧 English",
    "language.updated": "🌐 Language switched to <b>{value}</b>.",
    "language.usage": "Usage: <code>/language auto|fa|en</code>",
    # Thinking phases & stop/continue
    "thinking.initial": "🧠 Thinking…",
    "thinking.phase.0": "🧠 Thinking",
    "thinking.phase.1": "🔎 Checking",
    "thinking.phase.2": "✍️ Writing",
    "thinking.phase.3": "⚙️ Still working",
    "thinking.timeout": "⚙️ Still working — I'll send the result as soon as it's ready.",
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
    "undo.confirm": "↩️ Delete the last assistant answer?",
    "undo.btn.yes": "✅ Yes",
    "undo.btn.no": "❌ No",
    "undo.empty": "No assistant answer to delete.",
    "undo.deleted": "↩️ Deleted.",
    "undo.cancelled": "❌ Cancelled.",
    # Photo quick menu
    "photo.menu.prompt": "📷 What should I do with this photo?",
    "photo.menu.desc": "📝 Describe",
    "photo.menu.ocr": "🔤 Read text (OCR)",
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
    "approval.btn.once": "✅ Once",
    "approval.btn.session": "✅ This session",
    "approval.btn.deny": "❌ Deny",
    "approval.expired": "This approval request has expired.",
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
    "reaction.btn.long": "📖 Explain more",
    "inline.ask": "🧠 Ask",
    "inline.tr": "🌐 Translate",
    "inline.rw": "✍️ Rewrite",
    "inline.srch": "🔎 Search",
    # Wake, nudge, callbacks, self-test
    "wake.notice": "🟢 I'm awake and ready.",
    "nudge.allow": (
        "⚙️ Still working — if Muse showed an “Allow” card, please approve it in the Muse app."
    ),
    "callback.stale": "This button is no longer active.",
    "selftest.running": "🧪 Running self-test…",
    "selftest.send": "🧪 Send test",
    "selftest.edit": "🧪 Edit test",
    "selftest.broken_html": "<b>broken",
    "selftest.summary": ("🧪 <b>{ratio} passed</b>\n<blockquote expandable>{lines}</blockquote>"),
    "selftest.btn.rerun": "🔄 Re-run",
}

CATALOGS: dict[Locale, dict[str, str]] = {
    "fa": FA_CATALOG,
    "en": EN_CATALOG,
}

COMMANDS_FA: tuple[tuple[str, str], ...] = (
    ("menu", "📋 منوی اصلی"),
    ("help", "❓ راهنما"),
    ("status", "📡 وضعیت پل"),
    ("new", "🆕 گفت‌وگوی تازه"),
    ("image", "🎨 ساخت عکس"),
    ("video", "🎬 ساخت ویدیو"),
    ("code", "💻 کدنویسی"),
    ("search", "🔎 جستجو"),
    ("cancel", "⏹ توقف کار جاری"),
    ("retry", "🔄 تلاش دوباره"),
    ("files", "📁 فایل‌های اخیر"),
    ("history", "🕘 تاریخچه"),
    ("settings", "⚙️ تنظیمات"),
    ("language", "🌐 تغییر زبان"),
    ("topic", "🗂 موضوع تازه"),
    ("export", "📤 خروجی گفت‌وگو"),
    ("find", "🔍 جستجو در تاریخچه"),
    ("saved", "⭐ ذخیره‌شده‌ها"),
    ("prompts", "📝 قالب‌های آماده"),
    ("undo", "↩️ حذف آخرین پاسخ"),
    ("later", "⏰ یادآوری"),
    ("reminders", "⏰ یادآوری‌ها"),
    ("summary", "📝 خلاصه"),
    ("panel", "🎛 پنل وضعیت"),
    ("diag", "🩺 عیب‌یابی"),
    ("test", "🧪 خودآزمایی"),
)

COMMANDS_EN: tuple[tuple[str, str], ...] = (
    ("menu", "📋 Main menu"),
    ("help", "❓ Help"),
    ("status", "📡 Bridge status"),
    ("new", "🆕 New conversation"),
    ("image", "🎨 Generate image"),
    ("video", "🎬 Generate video"),
    ("code", "💻 Coding mode"),
    ("search", "🔎 Web search"),
    ("cancel", "⏹ Stop active task"),
    ("retry", "🔄 Retry last request"),
    ("files", "📁 Recent files"),
    ("history", "🕘 Recent history"),
    ("settings", "⚙️ Settings"),
    ("language", "🌐 Switch language"),
    ("topic", "🗂 New topic"),
    ("export", "📤 Export conversation"),
    ("find", "🔍 Search history"),
    ("saved", "⭐ Saved bookmarks"),
    ("prompts", "📝 Prompt templates"),
    ("undo", "↩️ Undo last reply"),
    ("later", "⏰ Set reminder"),
    ("reminders", "⏰ List reminders"),
    ("summary", "📝 Summary"),
    ("panel", "🎛 Status panel"),
    ("diag", "🩺 Diagnostics"),
    ("test", "🧪 Self-test"),
)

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


def thinking_phases(lang: str = DEFAULT_LOCALE) -> tuple[tuple[int, str], ...]:
    """Return localized `(elapsed_seconds, label)` thinking phase thresholds."""
    return (
        (0, t("thinking.phase.0", lang)),
        (7, t("thinking.phase.1", lang)),
        (20, t("thinking.phase.2", lang)),
        (60, t("thinking.phase.3", lang)),
    )


def format_language_mode_label(mode: str, ui_lang: str, detected_lang: Locale | None = None) -> str:
    """Return human-readable label for a language mode (`auto` | `fa` | `en`)."""
    norm_mode = normalize_language_mode(mode)
    base = t(f"settings.language.{norm_mode}", ui_lang)
    if norm_mode == "auto" and detected_lang is not None:
        sub = t(f"settings.language.{detected_lang}", ui_lang)
        return f"{base} ({sub})"
    return base
