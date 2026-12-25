#!/usr/bin/env python3
"""Single gateway to Telegram Bot API + backward-compatible CLI facade.

Owner-only bridge: refuses any chat other than OWNER_ID or owner-invoked groups.
Token never touches disk: surrogate from dynamic_credentials, swapped at egress.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from telegram_bridge.config import (
    MESSAGE_EFFECTS,
    SEND_METHODS,
    BridgeConfig,
    task_key,
)
from telegram_bridge.domain.reminders import parse_when as _parse_when
from telegram_bridge.entrypoints.gateway import TelegramGateway, cli_main
from telegram_bridge.presentation.html_render import (
    html_split,
    rich_to_basic,
    strip_html,
    visible_len,
)
from telegram_bridge.presentation.i18n import COMMANDS_EN, COMMANDS_FA
from telegram_bridge.presentation.keyboards import build_keyboard as keyboard
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import ApiResponse

_T = TypeVar("_T")

_BASE_CFG = BridgeConfig.from_env(cli_mode=False)

OWNER_ID: int = _BASE_CFG.owner_id
BOT_USERNAME: str = _BASE_CFG.bot_username
BOT_ID: int = _BASE_CFG.bot_id
TIMEZONE: str = _BASE_CFG.timezone
HOST: str = _BASE_CFG.api_host
ALLOWED_API_HOSTS: tuple[str, ...] = _BASE_CFG.allowed_api_hosts
UPDATE_REPO: str = _BASE_CFG.update_repo
MUSE_APP_URL: str = _BASE_CFG.muse_app_url
ALLOW_CUSTOM_UPDATE_REPO: bool = _BASE_CFG.allow_custom_update_repo
CRED: str = _BASE_CFG.credential_id
STATE: str = str(_BASE_CFG.state_dir)
CLI_MODE: bool = False

TEXT_LIMIT: int = _BASE_CFG.limits.text_limit
CAPTION_LIMIT: int = _BASE_CFG.limits.caption_limit
CALLBACK_LIMIT: int = _BASE_CFG.limits.callback_data_limit
DEFAULT_SETTINGS: dict[str, Any] = _BASE_CFG.default_settings()
EFFECTS: dict[str, str] = dict(MESSAGE_EFFECTS)


def current_config() -> BridgeConfig:
    """Build a BridgeConfig reflecting current module-level settings (for CLI and tests)."""
    return BridgeConfig(
        owner_id=OWNER_ID,
        bot_username=BOT_USERNAME,
        bot_id=BOT_ID,
        timezone=TIMEZONE,
        api_host=HOST,
        allowed_api_hosts=ALLOWED_API_HOSTS,
        update_repo=UPDATE_REPO,
        allow_custom_update_repo=ALLOW_CUSTOM_UPDATE_REPO,
        credential_id=CRED,
        muse_app_url=MUSE_APP_URL,
        state_dir=Path(os.path.expanduser(STATE)),
        sync_bg=os.environ.get("TG_SYNC_BG", "") == "1",
        cli_mode=CLI_MODE,
    )


def current_store() -> StateStore:
    """Return a StateStore bound to current STATE."""
    return StateStore(current_config())


class _FacadeTransport:
    """Delegates transport.call to module-level `tg.call` so legacy monkeypatches work."""

    def __init__(self, config: BridgeConfig, store: StateStore) -> None:
        self._client = TelegramClient(config, store)

    def call(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: int | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        return call(
            method,
            dict(payload) if payload is not None else None,
            timeout=timeout if timeout is not None else self._client.config.timing.http_timeout_s,
            _no_log=no_log,
        )

    def upload_file(
        self,
        method: str,
        chat_id: int | str,
        field_name: str,
        file_path: Path,
        fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        return self._client.upload_file(
            method, chat_id, field_name, file_path, fields, no_log=no_log
        )

    def upload_album(
        self,
        chat_id: int | str,
        media: Sequence[Mapping[str, Any]],
        file_paths: Sequence[Path],
        extra_fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        return self._client.upload_album(chat_id, media, file_paths, extra_fields, no_log=no_log)

    def download_file(self, file_id: str, out_path: Path) -> ApiResponse:
        return self._client.download_file(file_id, out_path)


def locked_json_read(path: str | Path, default: Callable[[], _T] | _T) -> _T:
    """Read a JSON state file under exclusive lock."""
    factory: Callable[[], _T] = default if callable(default) else (lambda: default)
    return current_store().locked_json_read(Path(path), factory)


def locked_json_update(
    path: str | Path,
    fn: Callable[[_T], _T],
    default: Callable[[], _T] | _T,
) -> _T:
    """Atomically read-modify-write a JSON state file under exclusive lock."""
    factory: Callable[[], _T] = default if callable(default) else (lambda: default)
    return current_store().locked_json_update(Path(path), fn, factory)


def append_jsonl_locked(
    path: str | Path,
    records: Sequence[dict[str, Any]],
    lock_path: str | Path | None = None,
) -> None:
    """Append JSON records atomically under exclusive lock."""
    lp = Path(lock_path) if lock_path is not None else None
    current_store().append_jsonl_locked(Path(path), records, lock_path=lp)


def read_jsonl(path: str | Path, limit: int | None = None) -> list[dict[str, Any]]:
    """Read valid JSON object lines from a JSONL file."""
    return current_store().read_jsonl(Path(path), limit=limit)


def settings() -> dict[str, Any]:
    """Return merged user settings."""
    return current_store().get_settings()


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Atomically merge settings patch."""
    return current_store().update_settings(patch)


def chat_ok(chat: int | str) -> bool:
    """Return True only for OWNER_ID or an owner-invoked group."""
    return current_store().is_chat_allowed(chat)


def call(
    method: str,
    payload: Mapping[str, Any] | None = None,
    timeout: int = 40,
    _no_log: bool = False,
) -> ApiResponse:
    """Execute a Telegram Bot API call through TelegramClient."""
    cfg = current_config()
    store = StateStore(cfg)
    client = TelegramClient(cfg, store)
    return client.call(method, payload, timeout=timeout, no_log=_no_log)


def _plain(html_text: str) -> str:
    return strip_html(html_text)


def consume_thinking(chat_id: int | str, task_id: int | str | None) -> int | None:
    """Mark thinking done and return fallback bubble_id if present."""
    cfg = current_config()
    store = StateStore(cfg)
    gw = TelegramGateway(cfg, store, _FacadeTransport(cfg, store))
    bubble_id, _ = gw.thinking.consume(chat_id, task_id)
    return bubble_id


def clear_pending(chat_id: int | str, task_id: int | str) -> None:
    """Remove a single per-chat task entry from pending.json."""
    current_store().clear_pending(chat_id, task_id)


def is_cancelled(chat_id: int | str | None, task_id: int | str | None) -> bool:
    """Return True if chat_id:task_id has an active cancellation entry."""
    return current_store().is_cancelled(chat_id, task_id)


def parse_when(text: str, tz: str | None = None) -> tuple[float | None, str]:
    """Parse English or Persian relative/absolute reminder times."""
    return _parse_when(text, tz=TIMEZONE if tz is None else tz)


def send_text(chat_id: int | str, text: str, **kwargs: Any) -> ApiResponse:
    """Send an HTML message via TelegramGateway."""
    cfg = current_config()
    store = StateStore(cfg)
    gw = TelegramGateway(cfg, store, _FacadeTransport(cfg, store))
    return gw.send_text(chat_id, text, **kwargs)


def send_media(chat_id: int | str, kind: str, path: str | Path, **kwargs: Any) -> ApiResponse:
    """Send a media/document file via TelegramGateway."""
    cfg = current_config()
    store = StateStore(cfg)
    gw = TelegramGateway(cfg, store, _FacadeTransport(cfg, store))
    return gw.send_media(chat_id, kind, path, **kwargs)


def set_profile() -> ApiResponse:
    """Configure bot profile commands, descriptions, and menu button."""
    cfg = current_config()
    store = StateStore(cfg)
    gw = TelegramGateway(cfg, store, _FacadeTransport(cfg, store))
    return gw.set_profile()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    global CLI_MODE
    CLI_MODE = True
    cfg = current_config()
    return cli_main(argv, config=cfg)


__all__ = [
    "BOT_ID",
    "BOT_USERNAME",
    "CALLBACK_LIMIT",
    "CAPTION_LIMIT",
    "CLI_MODE",
    "COMMANDS_EN",
    "COMMANDS_FA",
    "CRED",
    "DEFAULT_SETTINGS",
    "EFFECTS",
    "HOST",
    "OWNER_ID",
    "SEND_METHODS",
    "STATE",
    "TEXT_LIMIT",
    "TIMEZONE",
    "append_jsonl_locked",
    "call",
    "chat_ok",
    "clear_pending",
    "consume_thinking",
    "html_split",
    "is_cancelled",
    "keyboard",
    "locked_json_read",
    "locked_json_update",
    "main",
    "parse_when",
    "read_jsonl",
    "rich_to_basic",
    "save_settings",
    "send_media",
    "send_text",
    "set_profile",
    "settings",
    "task_key",
    "visible_len",
]

if __name__ == "__main__":
    sys.exit(main())
