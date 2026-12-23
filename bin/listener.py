#!/usr/bin/env python3
"""Always-on Telegram listener daemon entrypoint + backward-compatible facade.

Sole getUpdates consumer: enforces owner-only firewall, handles zero-token commands,
thinking bubbles, reminders, and health/rotation via `telegram_bridge`.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_BIN_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BIN_DIR.parent
for _p in (str(_REPO_ROOT), str(_BIN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telegram_bridge.config import ALLOWED_UPDATES, BridgeConfig
from telegram_bridge.domain.commands import message_to_item as msg_item
from telegram_bridge.domain.router import AlbumCollector
from telegram_bridge.domain.security import SECRET_RE
from telegram_bridge.entrypoints.daemon import EXIT_FUTURE_SCHEMA, ListenerDaemon, sd_notify
from telegram_bridge.errors import FutureSchemaError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import InboxItem
from telegram_bridge.state.store import StateStore

import tg

OWNER: int = tg.OWNER_ID
STATE: str = tg.STATE
INBOX: str = os.path.join(STATE, "inbox.jsonl")
INBOX_LOCK: str = os.path.join(STATE, "inbox.lock")
LOOP_HB: str = os.path.join(STATE, "loop.heartbeat")
HEARTBEAT: str = os.path.join(STATE, "listener.heartbeat")
SYNC_BG: bool = os.environ.get("TG_SYNC_BG", "") == "1"
START_TS: float = time.time()
ALBUMS: dict[str, dict[str, Any]] = {}
LAST_ERROR: list[str] = [""]


def _build_daemon() -> ListenerDaemon:
    """Build a ListenerDaemon synced with module STATE and monkeypatched `tg.call`."""
    state_path = Path(os.path.expanduser(STATE))
    cfg = BridgeConfig(
        owner_id=OWNER,
        bot_username=tg.BOT_USERNAME,
        bot_id=tg.BOT_ID,
        timezone=tg.TIMEZONE,
        api_host=tg.HOST,
        allowed_api_hosts=tg.ALLOWED_API_HOSTS,
        update_repo=tg.UPDATE_REPO,
        allow_custom_update_repo=tg.ALLOW_CUSTOM_UPDATE_REPO,
        credential_id=tg.CRED,
        state_dir=state_path,
        sync_bg=SYNC_BG or os.environ.get("TG_SYNC_BG", "") == "1",
        cli_mode=False,
    )
    store = StateStore(cfg)
    transport = tg._FacadeTransport(cfg, store)
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    daemon.start_ts = START_TS
    if LAST_ERROR[0]:
        daemon.set_last_error(LAST_ERROR[0])
    return daemon


def touch(path: str | Path) -> None:
    """Atomically write current unix timestamp to a heartbeat file."""
    StateStore(_build_daemon().config).touch_heartbeat(Path(path))


def dispatch(update: Mapping[str, Any]) -> list[InboxItem]:
    """Dispatch a single Telegram update behind the owner-only firewall."""
    return _build_daemon().router.dispatch(update)


def queue_items(items: list[InboxItem]) -> None:
    """Append work items to inbox.jsonl under lock before async feedback."""
    _build_daemon().router.queue_items(items)


def stop_flow(chat_id: int | str, key: str | None) -> None:
    """Execute cooperative stop/cancel flow."""
    _build_daemon().commands.stop_flow(chat_id, key)


def mark_concurrent(items: list[InboxItem]) -> list[InboxItem]:
    """Tag incoming items with active task metadata when another task is pending."""
    return _build_daemon().router.mark_concurrent(items)


def wake_check() -> bool:
    """Check whether VM woke from sleep and should send a wake notice."""
    return _build_daemon().wake_check()


def album_collect(items: Sequence[InboxItem], now: float) -> list[InboxItem]:
    """Buffer media_group_id items and emit combined albums after buffer window."""
    collector = AlbumCollector(_build_daemon().config.timing.album_buffer_s)
    collector._groups = ALBUMS
    return collector.collect(items, now)


def rotate_state(now: float | None = None) -> None:
    """Rotate logs and prune expired state entries."""
    _build_daemon().store.rotate_all(now)


def main() -> None:
    """Run the production listener daemon."""
    cfg = BridgeConfig.from_env(cli_mode=False)
    daemon = ListenerDaemon(cfg)
    try:
        daemon.run_forever()
    except FutureSchemaError as exc:
        log_event(
            get_logger("telegram_bridge.listener"),
            logging.CRITICAL,
            "state_future_schema",
            error=str(exc),
        )
        sys.exit(EXIT_FUTURE_SCHEMA)


__all__ = [
    "ALBUMS",
    "ALLOWED_UPDATES",
    "HEARTBEAT",
    "INBOX",
    "INBOX_LOCK",
    "LAST_ERROR",
    "LOOP_HB",
    "OWNER",
    "SECRET_RE",
    "START_TS",
    "STATE",
    "SYNC_BG",
    "album_collect",
    "dispatch",
    "main",
    "mark_concurrent",
    "msg_item",
    "queue_items",
    "rotate_state",
    "sd_notify",
    "stop_flow",
    "tg",
    "touch",
    "wake_check",
]

if __name__ == "__main__":
    main()
