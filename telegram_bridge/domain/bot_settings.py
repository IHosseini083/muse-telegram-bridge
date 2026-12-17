"""Bot API 10.5 `BotFullInfo` parser and safe dry-run/apply `setMySettings` sync tool.

SAFETY GATE:
- NEVER invoked automatically during daemon startup, health loops, probing, or tests.
- Defaults strictly to read-only diff (`apply=False`) against `getMe`.
- Refuses mutating `callback_query_mode` because switching callback delivery to
  `inline_message_id` instead of `message` can break handlers expecting `message.chat.id`
  and `message.message_id`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from telegram_bridge.errors import ValidationError
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

SAFE_BOT_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "supports_inline_queries",
        "inline_query_placeholder",
        "can_join_groups",
        "can_read_all_group_messages",
        "has_topics_enabled",
        "has_topic_sidebar",
        "allows_users_to_create_topics",
    }
)

BLOCKED_BOT_SETTINGS_KEYS: dict[str, str] = {
    "callback_query_mode": (
        "callback_query_mode is intentionally blocked by default: changing it can deliver "
        "inline_message_id instead of message in CallbackQuery updates, risking breakage "
        "across callback handlers expecting message.chat.id/message.message_id."
    ),
}


def _opt_bool(raw: Mapping[str, Any], key: str) -> bool | None:
    val = raw.get(key)
    return val if isinstance(val, bool) else None


def _opt_str(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    return val if isinstance(val, str) else None


def _opt_int(raw: Mapping[str, Any], key: str) -> int | None:
    val = raw.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


@dataclass(frozen=True, slots=True)
class BotFullInfo:
    """Bot API 10.5 `BotFullInfo` parsed safely from `getMe` (backward compatible with `User`)."""

    id: int
    username: str
    first_name: str
    is_bot: bool = True
    # Legacy + 10.5 capability fields (None when omitted by older API responses)
    can_join_groups: bool | None = None
    can_read_all_group_messages: bool | None = None
    supports_inline_queries: bool | None = None
    can_connect_to_business: bool | None = None
    has_main_web_app: bool | None = None
    # Bot API 10.5 BotFullInfo additions
    inline_query_placeholder: str | None = None
    needs_inline_query_location: bool | None = None
    inline_feedback_share_denominator: int | None = None
    has_topics_enabled: bool | None = None
    has_topic_sidebar: bool | None = None
    allows_users_to_create_topics: bool | None = None
    can_manage_bots: bool | None = None
    supports_guest_queries: bool | None = None
    supports_join_request_queries: bool | None = None
    can_communicate_with_bots: bool | None = None
    callback_query_mode: str | None = None
    active_usernames: tuple[str, ...] = ()

    @classmethod
    def from_get_me(cls, response: Mapping[str, Any]) -> BotFullInfo:
        """Parse `BotFullInfo` from a `getMe` response dict or its inner `result` object."""
        raw = response.get("result") if "result" in response else response
        if not isinstance(raw, Mapping):
            raise ValidationError("getMe returned invalid payload")
        bot_id = _opt_int(raw, "id")
        if bot_id is None or bot_id <= 0:
            raise ValidationError("getMe payload missing positive numeric bot id")
        raw_usernames = raw.get("active_usernames")
        usernames = (
            tuple(str(u) for u in raw_usernames if isinstance(u, str))
            if isinstance(raw_usernames, list)
            else ()
        )
        return cls(
            id=bot_id,
            username=str(raw.get("username") or ""),
            first_name=str(raw.get("first_name") or ""),
            is_bot=bool(raw.get("is_bot", True)),
            can_join_groups=_opt_bool(raw, "can_join_groups"),
            can_read_all_group_messages=_opt_bool(raw, "can_read_all_group_messages"),
            supports_inline_queries=_opt_bool(raw, "supports_inline_queries"),
            can_connect_to_business=_opt_bool(raw, "can_connect_to_business"),
            has_main_web_app=_opt_bool(raw, "has_main_web_app"),
            inline_query_placeholder=_opt_str(raw, "inline_query_placeholder"),
            needs_inline_query_location=_opt_bool(raw, "needs_inline_query_location"),
            inline_feedback_share_denominator=_opt_int(raw, "inline_feedback_share_denominator"),
            has_topics_enabled=_opt_bool(raw, "has_topics_enabled"),
            has_topic_sidebar=_opt_bool(raw, "has_topic_sidebar"),
            allows_users_to_create_topics=_opt_bool(raw, "allows_users_to_create_topics"),
            can_manage_bots=_opt_bool(raw, "can_manage_bots"),
            supports_guest_queries=_opt_bool(raw, "supports_guest_queries"),
            supports_join_request_queries=_opt_bool(raw, "supports_join_request_queries"),
            can_communicate_with_bots=_opt_bool(raw, "can_communicate_with_bots"),
            callback_query_mode=_opt_str(raw, "callback_query_mode"),
            active_usernames=usernames,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize as JSON-friendly dict."""
        data = asdict(self)
        data["active_usernames"] = list(self.active_usernames)
        return data


def validate_desired_bot_settings(desired: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and sanitize desired `setMySettings` fields against the safe allowlist."""
    validated: dict[str, Any] = {}
    for key, val in desired.items():
        if val is None:
            continue
        if key in BLOCKED_BOT_SETTINGS_KEYS:
            raise ValidationError(BLOCKED_BOT_SETTINGS_KEYS[key])
        if key not in SAFE_BOT_SETTINGS_KEYS:
            raise ValidationError(f"unsupported or unsafe bot setting: {key}")
        if key == "inline_query_placeholder":
            if not isinstance(val, str):
                raise ValidationError("inline_query_placeholder must be a string")
            if len(val) > 64:
                raise ValidationError("inline_query_placeholder must be <= 64 chars")
            validated[key] = val
        else:
            if not isinstance(val, bool):
                raise ValidationError(f"{key} must be a boolean")
            validated[key] = val
    return validated


def diff_bot_settings(
    current: BotFullInfo,
    desired: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Compute a read-only diff between current `BotFullInfo` and desired settings."""
    clean = validate_desired_bot_settings(desired)
    cur_map = current.to_dict()
    changes: dict[str, dict[str, Any]] = {}
    for key, wanted in clean.items():
        cur_val = cur_map.get(key)
        if cur_val != wanted:
            changes[key] = {"current": cur_val, "desired": wanted}
    return changes


def sync_bot_settings(
    transport: TelegramTransport,
    desired: Mapping[str, Any],
    *,
    apply: bool = False,
) -> ApiResponse:
    """Inspect current `BotFullInfo` via `getMe`, diff desired settings, and optionally apply.

    Defaults strictly to `apply=False` (read-only dry-run; zero `setMySettings` calls).
    """
    clean = validate_desired_bot_settings(desired)
    me_res = transport.call("getMe", {}, no_log=True)
    if not me_res.get("ok"):
        return {
            "ok": False,
            "dry_run": not apply,
            "applied": False,
            "description": str(me_res.get("description") or "getMe failed"),
        }
    info = BotFullInfo.from_get_me(me_res)
    changes = diff_bot_settings(info, clean)

    if not apply:
        return {
            "ok": True,
            "dry_run": True,
            "applied": False,
            "current": info.to_dict(),
            "diff": changes,
        }

    if not changes:
        return {
            "ok": True,
            "dry_run": False,
            "applied": False,
            "unchanged": True,
            "current": info.to_dict(),
            "diff": {},
        }

    patch = {k: v["desired"] for k, v in changes.items()}
    set_res = transport.call("setMySettings", patch, no_log=True)
    return {
        "ok": bool(set_res.get("ok")),
        "dry_run": False,
        "applied": bool(set_res.get("ok")),
        "patch": patch,
        "diff": changes,
        "result": set_res,
    }
