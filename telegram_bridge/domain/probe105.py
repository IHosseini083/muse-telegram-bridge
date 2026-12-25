"""Safe outbound-only Bot API 10.5 capability probe for the owner's private chat.

SAFETY GUARANTEES:
- Strictly outbound-only in `OWNER_ID` private chat (`chat_ok` enforced on every call).
- NEVER calls `getUpdates` (preserves single-consumer invariant).
- NEVER calls `setMySettings` (zero live bot setting mutations).
- NEVER restarts any daemon.
- Validates Bot API 10.5 Widget byte limits locally (<= 32,768 B raw UTF-8 HTML,
  <= 4,096 B zlib level-9 compressed, <= 1,024 UTF-8 B chat_data) before probing.
"""

from __future__ import annotations

import time
import zlib
from typing import Any

from telegram_bridge.config import MESSAGE_EFFECTS, BridgeConfig
from telegram_bridge.domain.bot_settings import BotFullInfo
from telegram_bridge.domain.streaming import derive_draft_id
from telegram_bridge.errors import ValidationError
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.presentation.rich_render import build_input_rich_message
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

WIDGET_MAX_RAW_BYTES: int = 32_768
WIDGET_MAX_ZLIB_BYTES: int = 4_096
WIDGET_MAX_DATA_BYTES: int = 1_024

_SAMPLE_RTL_RICH_HTML = (
    "<h2>آزمایش پیام پیشرفته Bot API 10.5</h2>\n\n"
    "<p>بررسی رندر <b>فارسی راست‌به‌چپ</b> همراه با کد <code>Python 3.11+</code> و فرمول:</p>\n\n"
    "<table>"
    "<tr><th>ویژگی</th><th>وضعیت</th></tr>"
    "<tr><td>جدول RTL</td><td><code>OK</code></td></tr>"
    "<tr><td>فرمول ریاضی</td><td><code>LaTeX</code></td></tr>"
    "</table>\n\n"
    "<ul><li>[x] بررسی ساختار بلوک</li><li>[ ] تایید بصری در کلاینت تلگرام</li></ul>\n\n"
    "<details><summary>جزئیات فرمول</summary><p>$$E = mc^2$$</p></details>"
)

_SAMPLE_WIDGET_HTML = (
    "<!doctype html><html><body style='font-family:sans-serif;padding:8px'>"
    "<b>Bot API 10.5 Widget Probe</b></body></html>"
)


def validate_widget_payload(
    html_code: str,
    *,
    chat_data: str = "",
    public_data: str = "",
) -> dict[str, Any]:
    """Validate Bot API 10.5 HTML Widget size caps locally before any API call."""
    raw_bytes = html_code.encode("utf-8")
    compressed_bytes = zlib.compress(raw_bytes, level=9)
    chat_data_bytes = chat_data.encode("utf-8")
    public_data_bytes = public_data.encode("utf-8")

    if len(raw_bytes) > WIDGET_MAX_RAW_BYTES:
        raise ValidationError(
            f"widget raw HTML exceeds {WIDGET_MAX_RAW_BYTES} bytes ({len(raw_bytes)})"
        )
    if len(compressed_bytes) > WIDGET_MAX_ZLIB_BYTES:
        raise ValidationError(
            f"widget zlib-9 HTML exceeds {WIDGET_MAX_ZLIB_BYTES} bytes ({len(compressed_bytes)})"
        )
    if len(chat_data_bytes) > WIDGET_MAX_DATA_BYTES:
        raise ValidationError(
            f"widget chat_data exceeds {WIDGET_MAX_DATA_BYTES} UTF-8 bytes ({len(chat_data_bytes)})"
        )
    if len(public_data_bytes) > WIDGET_MAX_DATA_BYTES:
        raise ValidationError(
            f"widget public_data exceeds {WIDGET_MAX_DATA_BYTES} UTF-8 bytes "
            f"({len(public_data_bytes)})"
        )
    return {
        "raw_bytes": len(raw_bytes),
        "zlib_bytes": len(compressed_bytes),
        "chat_data_bytes": len(chat_data_bytes),
        "public_data_bytes": len(public_data_bytes),
    }


def run_probe_105(
    config: BridgeConfig,
    transport: TelegramTransport,
    *,
    keep_messages: bool = False,
    store: StateStore | None = None,
) -> ApiResponse:
    """Execute safe outbound-only Bot API 10.5 feature probes in the owner's private chat."""
    config.validate_runtime()
    owner = config.owner_id
    probes: dict[str, dict[str, Any]] = {}
    created_msg_ids: list[int] = []

    def _track(res: ApiResponse) -> int | None:
        result = res.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            mid = int(result["message_id"])
            created_msg_ids.append(mid)
            return mid
        return None

    # 1. Read-only getMe -> BotFullInfo
    me = transport.call("getMe", {}, no_log=True)
    if me.get("ok"):
        try:
            info = BotFullInfo.from_get_me(me).to_dict()
            probes["get_me_bot_full_info"] = {"passed": True, "bot_full_info": info}
        except ValidationError as exc:
            probes["get_me_bot_full_info"] = {"passed": False, "error": str(exc)}
    else:
        probes["get_me_bot_full_info"] = {
            "passed": False,
            "error": str(me.get("description") or "getMe failed"),
        }

    # 2. Rich Message (Persian RTL + table + task list + details + LaTeX + mixed LTR code)
    rich_msg = build_input_rich_message(_SAMPLE_RTL_RICH_HTML, ui_lang="fa", limits=config.limits)
    rich_res = transport.call(
        "sendRichMessage",
        {"chat_id": owner, "rich_message": rich_msg, "disable_notification": True},
        no_log=True,
    )
    rich_mid = _track(rich_res)
    probes["rich_message_rtl"] = {
        "passed": bool(rich_res.get("ok")),
        "message_id": rich_mid,
        "error": None if rich_res.get("ok") else str(rich_res.get("description") or ""),
    }

    # 3. Rich editMessageText (only if rich message send succeeded)
    if rich_mid is not None:
        edit_rich = build_input_rich_message(
            _SAMPLE_RTL_RICH_HTML + "\n\n<p><i>ویرایش Rich موفق بود.</i></p>",
            ui_lang="fa",
            limits=config.limits,
        )
        edit_res = transport.call(
            "editMessageText",
            {"chat_id": owner, "message_id": rich_mid, "rich_message": edit_rich},
            no_log=True,
        )
        probes["rich_edit"] = {
            "passed": bool(edit_res.get("ok")),
            "error": None if edit_res.get("ok") else str(edit_res.get("description") or ""),
        }
    else:
        probes["rich_edit"] = {"passed": False, "skipped": True, "reason": "sendRichMessage failed"}

    # 4. Rich Draft Streaming (`sendRichMessageDraft` + final `sendRichMessage` replacement)
    draft_id = derive_draft_id(owner, int(time.time()))
    draft_rich = build_input_rich_message(
        "<h3>پیش‌نمایش زنده</h3><p>در حال آزمون sendRichMessageDraft… ▍</p>",
        ui_lang="fa",
        limits=config.limits,
    )
    draft_res = transport.call(
        "sendRichMessageDraft",
        {
            "chat_id": owner,
            "draft_id": draft_id,
            "rich_message": draft_rich,
            "can_stop": True,
        },
        no_log=True,
    )
    if draft_res.get("ok"):
        final_res = transport.call(
            "sendRichMessage",
            {
                "chat_id": owner,
                "rich_message": build_input_rich_message(
                    "<h3>آزمون استریم پیشرفته</h3><p>پاسخ نهایی جایگزین پیش‌نویس شد.</p>",
                    ui_lang="fa",
                    limits=config.limits,
                ),
                "disable_notification": True,
            },
            no_log=True,
        )
        _track(final_res)
    probes["rich_draft_streaming"] = {
        "passed": bool(draft_res.get("ok")),
        "error": None if draft_res.get("ok") else str(draft_res.get("description") or ""),
    }

    # 5. HTML Widget probe (local 32KB/4KB-zlib/1KB-data validation first)
    widget_stats = validate_widget_payload(_SAMPLE_WIDGET_HTML, chat_data='{"probe":true}')
    widget_res = transport.call(
        "sendWidget",
        {
            "chat_id": owner,
            "html": _SAMPLE_WIDGET_HTML,
            "chat_data": '{"probe":true}',
            "disable_notification": True,
        },
        no_log=True,
    )
    _track(widget_res)
    probes["html_widget"] = {
        "passed": bool(widget_res.get("ok")),
        "local_validation": widget_stats,
        "error": None if widget_res.get("ok") else str(widget_res.get("description") or ""),
    }

    # 6. Standalone private-chat Ephemeral probe (expected to reveal whether Telegram accepts it)
    eph_res = transport.call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": "Bot API 10.5 standalone private ephemeral probe",
            "disable_notification": True,
            "ephemeral_message_parameters": {"receiver_user_id": owner},
        },
        no_log=True,
    )
    _track(eph_res)
    probes["private_standalone_ephemeral"] = {
        "passed": bool(eph_res.get("ok")),
        "error": None if eph_res.get("ok") else str(eph_res.get("description") or ""),
    }

    # 7. UI Polish probe: CopyTextButton + DisabledButton + message_effect_id
    polish_kb = build_keyboard(
        [
            [
                {"text": "📋 Copy", "copy": "probe-ok"},
                {"text": "🔒 Disabled", "disabled": True},
            ]
        ],
        limits=config.limits,
    )
    polish_res = transport.call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": "Bot API 10.5 UI polish probe (CopyTextButton + DisabledButton + effect)",
            "reply_markup": polish_kb,
            "message_effect_id": MESSAGE_EFFECTS["like"],
            "disable_notification": True,
        },
        no_log=True,
    )
    _track(polish_res)
    probes["ui_polish_buttons_and_effect"] = {
        "passed": bool(polish_res.get("ok")),
        "error": None if polish_res.get("ok") else str(polish_res.get("description") or ""),
    }

    cleaned: list[int] = []
    if not keep_messages:
        for mid in created_msg_ids:
            del_res = transport.call(
                "deleteMessage", {"chat_id": owner, "message_id": mid}, no_log=True
            )
            if del_res.get("ok"):
                cleaned.append(mid)

    if store is not None:
        status_snapshot = {
            "checked_at": time.time(),
            "html_widget_passed": bool(probes.get("html_widget", {}).get("passed")),
            "rich_passed": bool(probes.get("rich_message_rtl", {}).get("passed")),
            "draft_passed": bool(probes.get("rich_draft_streaming", {}).get("passed")),
            "ephemeral_passed": bool(probes.get("private_standalone_ephemeral", {}).get("passed")),
        }
        store.update_dict(store.paths.probe105_status, lambda _cur: status_snapshot)

    return {
        "ok": True,
        "keep_messages": keep_messages,
        "probes": probes,
        "cleaned_up": cleaned,
    }
