"""Command registry, shared context, and message-to-inbox normalization."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.digest import DigestService
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.miniapp import MiniAppService
from telegram_bridge.domain.muse_continuity import MuseContinuityService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.scheduler import ScheduleService
from telegram_bridge.domain.semantic_search import LocalSemanticIndex
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.topic_projects import TopicProjectService
from telegram_bridge.domain.voice import extract_voice_media, format_forward_origin
from telegram_bridge.models import InboxItem
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport
from telegram_bridge.tz import format_local_time, resolve_owner_timezone


def normalize_persian(text: str | None) -> str:
    """Normalize Arabic/Persian letter variants (ي->ی, ك->ک) for history search."""
    return (text or "").replace("ي", "ی").replace("ك", "ک").lower()


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def format_clock(
    ts: float,
    settings: Mapping[str, Any],
    default_tz: str,
    fmt: str = "%H:%M",
) -> str:
    """Format a UTC timestamp in the owner's configured IANA timezone."""
    zone, _tz_name, _ = resolve_owner_timezone(settings, default_tz)
    return format_local_time(ts, zone, fmt)


def message_to_item(message: Mapping[str, Any], typ: str | None = None) -> InboxItem:
    """Convert a Telegram Message object into a normalized inbox work item."""
    chat = _as_map(message.get("chat"))
    item: InboxItem = {
        "type": typ,
        "message_id": message.get("message_id"),
        "chat_id": chat.get("id", 0),
        "text": str(message.get("text") or message.get("caption") or ""),
        "message_thread_id": message.get("message_thread_id"),
        "thinking": "bubble",
    }
    if chat.get("type") in ("group", "supergroup"):
        item["type"] = "group"
        item["group_title"] = chat.get("title")
    photos = message.get("photo")
    if isinstance(photos, list) and photos and isinstance(photos[-1], Mapping):
        item["photo_file_id"] = photos[-1].get("file_id")
    doc = message.get("document")
    if isinstance(doc, Mapping) and doc.get("file_id"):
        item["document"] = {
            "file_id": str(doc["file_id"]),
            "file_name": doc.get("file_name"),
            "mime_type": doc.get("mime_type"),
        }
    vid = message.get("video")
    if isinstance(vid, Mapping) and vid.get("file_id"):
        item["video"] = {"file_id": str(vid["file_id"])}
    voice_kind, voice_meta, voice_forwarded = extract_voice_media(message)
    if voice_kind is not None and voice_meta is not None:
        if voice_kind == "voice":
            item["voice"] = voice_meta
        elif voice_kind == "audio":
            item["audio"] = voice_meta
        elif voice_kind == "video_note":
            item["video_note"] = voice_meta
        item["voice_media"] = dict(voice_meta)  # type: ignore[typeddict-item]
        if voice_forwarded:
            item["forwarded_voice"] = True
    anim = message.get("animation")
    if isinstance(anim, Mapping) and anim.get("file_id"):
        item["animation_file_id"] = anim["file_id"]
    sticker = message.get("sticker")
    if isinstance(sticker, Mapping):
        item["sticker_emoji"] = sticker.get("emoji")
    for field in ("location", "venue", "contact", "poll"):
        if message.get(field):
            item[field] = message[field]
    reply_to = message.get("reply_to_message")
    if isinstance(reply_to, Mapping):
        item["reply_to_text"] = str(reply_to.get("text") or reply_to.get("caption") or "")
        item["reply_to_message_id"] = reply_to.get("message_id")
        rt_photos = reply_to.get("photo")
        if isinstance(rt_photos, list) and rt_photos and isinstance(rt_photos[-1], Mapping):
            item["reply_photo_file_id"] = rt_photos[-1].get("file_id")
        rt_doc = reply_to.get("document")
        if isinstance(rt_doc, Mapping) and rt_doc.get("file_id"):
            item["reply_document"] = {
                "file_id": str(rt_doc["file_id"]),
                "file_name": rt_doc.get("file_name"),
            }
        _rt_vkind, rt_vmeta, _rt_vfwd = extract_voice_media(reply_to)
        if rt_vmeta is not None:
            item["reply_voice"] = rt_vmeta
    quote = message.get("quote")
    if isinstance(quote, Mapping) and quote.get("text"):
        item["quoted_part"] = str(quote.get("text"))
    fwd_origin = format_forward_origin(message)
    if fwd_origin:
        item["forwarded_from"] = fwd_origin
    if message.get("media_group_id"):
        item["media_group_id"] = str(message["media_group_id"])
    return item


@dataclass(slots=True)
class CommandContext:
    """Shared dependencies passed to command-group handlers."""

    config: BridgeConfig
    store: StateStore
    transport: TelegramTransport
    reminders: ReminderService
    digest: DigestService
    topic_projects: TopicProjectService
    muse_continuity: MuseContinuityService
    approvals: ApprovalService
    thinking: ThinkingManager
    language: LanguageService
    start_ts: float
    get_last_error: Callable[[], str]
    send_media_fn: Callable[..., ApiResponse] | None
    send_local: Callable[..., ApiResponse]
    metrics: MetricsStore | None = None
    heartbeat: HeartbeatService | None = None
    presence: PresenceService | None = None
    updater: Any = None
    scheduler: ScheduleService | None = None
    semantic_index: LocalSemanticIndex | None = None
    miniapp: MiniAppService | None = None


CommandFn = Callable[[Mapping[str, Any], int | str, str, str], list[InboxItem]]


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """Single registered command route."""

    name: str
    group: str
    handler: CommandFn


class CommandRegistry:
    """Registry mapping slash command names (e.g. `/status`) to group handlers."""

    def __init__(self) -> None:
        self._routes: dict[str, CommandSpec] = {}

    def register(self, names: Sequence[str], *, group: str, handler: CommandFn) -> None:
        for name in names:
            self._routes[name.lower()] = CommandSpec(
                name=name.lower(), group=group, handler=handler
            )

    def get(self, cmd: str) -> CommandSpec | None:
        return self._routes.get(cmd.lower())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._routes))


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        cur = [i] + [0] * len(b)
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[-1]


def suggest_command(
    unknown_cmd: str,
    alias_to_canonical: Mapping[str, str],
) -> str | None:
    """Suggest the closest canonical command name for an unknown `/command` typo."""
    raw = unknown_cmd.strip().lstrip("/").split("@", 1)[0].lower()
    if not raw or not alias_to_canonical:
        return None
    if raw in alias_to_canonical:
        return alias_to_canonical[raw]

    max_dist = 2 if len(raw) <= 6 else 3
    best_dist = max_dist + 1
    best_canon: str | None = None
    for candidate, canonical in sorted(alias_to_canonical.items()):
        dist = _edit_distance(raw, candidate)
        if dist < best_dist:
            best_dist = dist
            best_canon = canonical
    if best_canon is not None:
        return best_canon

    prefix_hits = sorted(
        {canon for cand, canon in alias_to_canonical.items() if cand.startswith(raw)}
    )
    if len(prefix_hits) == 1:
        return prefix_hits[0]
    return None
