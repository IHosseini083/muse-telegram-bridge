"""High-level Telegram gateway facade and CLI runner (`bin/tg.py`)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge import __version__
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.digest import DigestService
from telegram_bridge.domain.ephemeral import EphemeralMessenger
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.muse_continuity import MuseContinuityService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.topic_projects import TopicProjectService
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, cli_main, dispatch_cli
from telegram_bridge.entrypoints.gateway_media import GatewayMedia
from telegram_bridge.entrypoints.gateway_send import GatewaySender
from telegram_bridge.presentation.i18n import (
    BOT_PROFILE_BY_LOCALE,
    COMMANDS_BY_LOCALE,
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
)
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

__all__ = [
    "TelegramGateway",
    "build_arg_parser",
    "cli_main",
    "compute_profile_hash",
    "dispatch_cli",
]


def compute_profile_hash() -> str:
    """Return a deterministic SHA-256 hash of localized commands, profiles, and version."""
    canonical = {
        "version": __version__,
        "default_locale": DEFAULT_LOCALE,
        "commands": {loc: COMMANDS_BY_LOCALE[loc] for loc in SUPPORTED_LOCALES},
        "profiles": {loc: BOT_PROFILE_BY_LOCALE[loc] for loc in SUPPORTED_LOCALES},
        "menu_button": {"type": "commands"},
    }
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(blob).hexdigest()


class TelegramGateway:
    """High-level Telegram operations used by Muse workers and local utilities."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        thinking: ThinkingManager | None = None,
        approvals: ApprovalService | None = None,
        reminders: ReminderService | None = None,
        language: LanguageService | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
        metrics: MetricsStore | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.thinking = thinking or ThinkingManager(config, store, transport, clock_fn=clock_fn)
        self.approvals = approvals or ApprovalService(config, store)
        self.reminders = reminders or ReminderService(config, store)
        self.language = language or LanguageService(store)
        self.ephemeral = EphemeralMessenger(
            config, store, transport, secret_guard=self.thinking.streamer.secret_guard
        )
        self.digest = DigestService(
            config,
            store,
            self.reminders,
            secret_guard=self.thinking.streamer.secret_guard,
        )
        self.topic_projects = TopicProjectService(
            config,
            store,
            transport,
            secret_guard=self.thinking.streamer.secret_guard,
        )
        self.muse_continuity = MuseContinuityService(
            config,
            store,
            transport,
            secret_guard=self.thinking.streamer.secret_guard,
        )
        self.metrics = metrics or MetricsStore(store)
        self._sleep = sleep_fn
        self._clock = clock_fn

        self.sender = GatewaySender(
            config,
            store,
            transport,
            self.thinking,
            self.language,
            send_media_fn=self.send_media,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            metrics=self.metrics,
        )
        self.media = GatewayMedia(
            config,
            store,
            transport,
            self.thinking,
            resolve_thread_fn=self.sender.resolve_thread,
            send_text_fn=self.send_text,
            secret_guard=self.thinking.streamer.secret_guard,
            record_provenance_fn=self.muse_continuity.record_file_provenance,
        )

    def _resolve_thread(
        self,
        chat_id: int | str,
        explicit_thread: int | str | None,
        reply_to: int | str | None,
    ) -> int | None:
        return self.sender.resolve_thread(chat_id, explicit_thread, reply_to)

    def _maybe_typewriter_reveal(
        self,
        *,
        chat_id: int | str,
        task_id: int | str | None,
        chunk: str,
        draft_id: int | None,
        thread_id: int | None,
        silent: bool,
        user_settings: Mapping[str, Any],
    ) -> bool:
        return self.sender._maybe_typewriter_reveal(
            chat_id=chat_id,
            task_id=task_id,
            chunk=chunk,
            draft_id=draft_id,
            thread_id=thread_id,
            silent=silent,
            user_settings=user_settings,
        )

    def send_text(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to: int | str | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        quote: str | None = None,
        silent: bool = False,
        preview: Mapping[str, Any] | None = None,
        effect: str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_timer: bool = False,
        keep_typing: bool = False,
        no_log: bool = False,
        long_mode: str = "auto",
        title: str | None = None,
        file_name: str | None = None,
        summary: str | None = None,
        actions: bool = False,
        suggest: Sequence[str] | None = None,
        rich: bool = False,
        idempotency_key: str | None = None,
        failed: bool = False,
        fail_reason: str | None = None,
        force_ring: bool = False,
    ) -> ApiResponse:
        """Deliver an HTML message with auto-splitting, thinking cleanup, and clean finish."""
        return self.sender.send_text(
            chat_id,
            text,
            reply_to=reply_to,
            buttons=buttons,
            quote=quote,
            silent=silent,
            preview=preview,
            effect=effect,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_timer=no_timer,
            keep_typing=keep_typing,
            no_log=no_log,
            long_mode=long_mode,
            title=title,
            file_name=file_name,
            summary=summary,
            actions=actions,
            suggest=suggest,
            rich=rich,
            idempotency_key=idempotency_key,
            failed=failed,
            fail_reason=fail_reason,
            force_ring=force_ring,
        )

    def send_media(
        self,
        chat_id: int | str,
        kind: str,
        path: str | Path,
        *,
        caption: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        spoiler: bool = False,
        above: bool = False,
        no_log: bool = False,
        task: int | str | None = None,
        no_thinking: bool = False,
        duration: int | None = None,
        performer: str | None = None,
        title: str | None = None,
        length: int | None = None,
        emoji: str | None = None,
        silent: bool = False,
    ) -> ApiResponse:
        """Upload media (photo/video/animation/document/voice/audio/video_note/sticker)."""
        return self.media.send_media(
            chat_id,
            kind,
            path,
            caption=caption,
            reply_to=reply_to,
            thread=thread,
            spoiler=spoiler,
            above=above,
            no_log=no_log,
            task=task,
            no_thinking=no_thinking,
            duration=duration,
            performer=performer,
            title=title,
            length=length,
            emoji=emoji,
            silent=silent,
        )

    def send_voice(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str | None = None,
        duration: int | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload a voice message (blocked when voice_lock or TG_NO_VOICE=1 is active)."""
        return self.media.send_media(
            chat_id,
            "voice",
            path,
            caption=caption,
            duration=duration,
            reply_to=reply_to,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_log=no_log,
        )

    def send_audio(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str | None = None,
        duration: int | None = None,
        performer: str | None = None,
        title: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload an audio track with optional duration, performer, and title."""
        return self.media.send_media(
            chat_id,
            "audio",
            path,
            caption=caption,
            duration=duration,
            performer=performer,
            title=title,
            reply_to=reply_to,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_log=no_log,
        )

    def send_video_note(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        duration: int | None = None,
        length: int | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload a round video note with optional duration and square side length."""
        return self.media.send_media(
            chat_id,
            "video_note",
            path,
            duration=duration,
            length=length,
            reply_to=reply_to,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_log=no_log,
        )

    def send_sticker(
        self,
        chat_id: int | str,
        *,
        path: str | Path | None = None,
        file_id: str | None = None,
        emoji: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Send a sticker via local path or Telegram file_id."""
        return self.media.send_sticker(
            chat_id,
            path=path,
            file_id=file_id,
            emoji=emoji,
            reply_to=reply_to,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_log=no_log,
        )

    def send_location(
        self,
        chat_id: int | str,
        latitude: float,
        longitude: float,
        *,
        horizontal_accuracy: float | None = None,
        live_period: int | None = None,
        heading: int | None = None,
        proximity_alert_radius: int | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        task: int | str | None = None,
        no_thinking: bool = False,
        no_log: bool = False,
    ) -> ApiResponse:
        """Send a validated geographic location message."""
        return self.media.send_location(
            chat_id,
            latitude,
            longitude,
            horizontal_accuracy=horizontal_accuracy,
            live_period=live_period,
            heading=heading,
            proximity_alert_radius=proximity_alert_radius,
            reply_to=reply_to,
            thread=thread,
            task=task,
            no_thinking=no_thinking,
            no_log=no_log,
        )

    def send_bg_task_notification(
        self,
        chat_id: int | str,
        title: str,
        *,
        status: str = "ok",
        summary: str = "",
        duration_s: float | None = None,
        task_id: str | None = None,
        thread: int | str | None = None,
        force_ring: bool = False,
        now: float | None = None,
    ) -> ApiResponse:
        """Deliver a background-task completion notification honoring notify_bg_tasks."""
        return self.digest.send_bg_task_notification(
            self.transport,
            chat_id,
            title,
            status=status,
            summary=summary,
            duration_s=duration_s,
            task_id=task_id,
            thread=thread,
            force_ring=force_ring,
            now=now,
        )

    def send_album(
        self,
        chat_id: int | str,
        paths: Sequence[str | Path],
        *,
        caption: str | None = None,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload up to 10 photos/videos as a Telegram media group."""
        return self.media.send_album(
            chat_id,
            paths,
            caption=caption,
            reply_to=reply_to,
            thread=thread,
            no_log=no_log,
        )

    def edit_text(
        self,
        text: str,
        *,
        chat_id: int | str | None = None,
        message_id: int | str | None = None,
        inline_message_id: str | None = None,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        no_log: bool = False,
        task: int | str | None = None,
        rich: bool = False,
    ) -> ApiResponse:
        """Edit an existing message or inline message safely."""
        return self.sender.edit_text(
            text,
            chat_id=chat_id,
            message_id=message_id,
            inline_message_id=inline_message_id,
            buttons=buttons,
            no_log=no_log,
            task=task,
            rich=rich,
        )

    def send_transcript_echo(
        self,
        chat_id: int | str,
        text: str,
        *,
        reply_to: int | str | None = None,
        thread: int | str | None = None,
        duration: int | None = None,
        ring: bool = False,
    ) -> ApiResponse:
        """Deliver a voice transcript echo with quick-action buttons."""
        return self.sender.send_transcript_echo(
            chat_id,
            text,
            reply_to=reply_to,
            thread=thread,
            duration=duration,
            ring=ring,
        )

    def get_commands(self, language_code: str | None = None) -> ApiResponse:
        """Query Telegram `getMyCommands` for a specific `language_code` (or default)."""
        payload: dict[str, Any] = {}
        if language_code:
            payload["language_code"] = language_code
        return self.transport.call("getMyCommands", payload, no_log=True)

    def set_profile(self, *, verify: bool = False) -> ApiResponse:
        """Set Telegram-native commands & descriptions for fa, en, and default.

        When all setter calls return ok and `verify=False`, skips the redundant
        `getMyCommands` verification reads to avoid extra startup API calls.
        """
        results: dict[str, ApiResponse] = {}

        for locale in SUPPORTED_LOCALES:
            cmds = [{"command": c, "description": d} for c, d in COMMANDS_BY_LOCALE[locale]]
            profile = BOT_PROFILE_BY_LOCALE[locale]
            results[f"commands_{locale}"] = self.transport.call(
                "setMyCommands",
                {"commands": cmds, "language_code": locale},
            )
            results[f"description_{locale}"] = self.transport.call(
                "setMyDescription",
                {"description": profile["description"], "language_code": locale},
            )
            results[f"short_{locale}"] = self.transport.call(
                "setMyShortDescription",
                {"short_description": profile["short_description"], "language_code": locale},
            )

        default_cmds = [
            {"command": c, "description": d} for c, d in COMMANDS_BY_LOCALE[DEFAULT_LOCALE]
        ]
        default_profile = BOT_PROFILE_BY_LOCALE[DEFAULT_LOCALE]
        results["commands"] = self.transport.call("setMyCommands", {"commands": default_cmds})
        results["description"] = self.transport.call(
            "setMyDescription",
            {"description": default_profile["description"]},
        )
        results["short"] = self.transport.call(
            "setMyShortDescription",
            {"short_description": default_profile["short_description"]},
        )
        results["menu"] = self.transport.call(
            "setChatMenuButton",
            {"menu_button": {"type": "commands"}},
        )

        setters_ok = all(bool(v.get("ok")) for v in results.values())
        if setters_ok and not verify:
            return {"ok": True, "results": results, "verified": {}}

        verified: dict[str, ApiResponse] = {
            "default": self.get_commands(),
            **{locale: self.get_commands(language_code=locale) for locale in SUPPORTED_LOCALES},
        }
        all_ok = setters_ok and all(bool(v.get("ok")) for v in verified.values())
        return {"ok": all_ok, "results": results, "verified": verified}
