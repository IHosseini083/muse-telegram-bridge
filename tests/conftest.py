"""Shared pytest fixtures and deterministic FakeTransport for offline bridge tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse

# Obviously fake fixture identities (never real Telegram IDs or bot handles).
FAKE_OWNER_ID: int = 111111111
FAKE_STRANGER_ID: int = 222222222
FAKE_BOT_ID: int = 999999999
FAKE_BOT_USERNAME: str = "test_demo_bot"


class FakeTransport:
    """In-memory TelegramTransport recording every API call without network I/O."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploads: list[tuple[str, int | str, str, Path, dict[str, Any]]] = []
        self.albums: list[tuple[int | str, list[dict[str, Any]], list[Path], dict[str, Any]]] = []
        self.downloads: list[tuple[str, Path]] = []
        self.file_blobs: dict[str, bytes] = {}
        self.responses: dict[str, list[ApiResponse]] = {}
        self.bot_commands: dict[str, list[dict[str, Any]]] = {}
        self._msg_seq = 9000

    def queue_response(self, method: str, response: ApiResponse) -> None:
        self.responses.setdefault(method, []).append(response)

    def clear(self) -> None:
        self.calls.clear()
        self.uploads.clear()
        self.albums.clear()
        self.downloads.clear()

    def call(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: int | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        body = dict(payload or {})
        self.calls.append((method, body))
        queued = self.responses.get(method)
        if queued:
            return queued.pop(0)
        if method == "sendMessage":
            self._msg_seq += 1
            return {
                "ok": True,
                "result": {
                    "message_id": self._msg_seq,
                    "chat": {"id": body.get("chat_id")},
                    "text": body.get("text", ""),
                },
            }
        if method == "setMyCommands":
            key = str(body.get("language_code") or "default")
            raw_cmds = body.get("commands")
            if isinstance(raw_cmds, list):
                self.bot_commands[key] = [dict(c) for c in raw_cmds if isinstance(c, Mapping)]
            return {"ok": True, "result": True}
        if method == "getMyCommands":
            key = str(body.get("language_code") or "default")
            return {"ok": True, "result": list(self.bot_commands.get(key, []))}
        return {"ok": True, "result": True}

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
        self.uploads.append((method, chat_id, field_name, file_path, dict(fields or {})))
        self._msg_seq += 1
        return {
            "ok": True,
            "result": {
                "message_id": self._msg_seq,
                "chat": {"id": chat_id},
                "document": {"file_id": f"fid_{self._msg_seq}", "file_name": file_path.name},
            },
        }

    def upload_album(
        self,
        chat_id: int | str,
        media: Sequence[Mapping[str, Any]],
        file_paths: Sequence[Path],
        extra_fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        self.albums.append(
            (chat_id, [dict(m) for m in media], list(file_paths), dict(extra_fields or {}))
        )
        self._msg_seq += 1
        return {"ok": True, "result": [{"message_id": self._msg_seq, "chat": {"id": chat_id}}]}

    def download_file(self, file_id: str, out_path: Path) -> ApiResponse:
        self.downloads.append((file_id, out_path))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        blob = self.file_blobs.get(file_id, b"fake-bytes")
        out_path.write_bytes(blob)
        return {"ok": True, "path": str(out_path), "bytes": len(blob)}


@dataclass
class BridgeEnv:
    config: BridgeConfig
    store: StateStore
    transport: FakeTransport
    daemon: ListenerDaemon
    gateway: TelegramGateway


@pytest.fixture
def bridge_env(tmp_path: Path) -> BridgeEnv:
    fake_home = tmp_path / "muse_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=fake_home,
        sync_bg=True,
        cli_mode=False,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    gateway = TelegramGateway(
        cfg,
        store,
        transport,
        thinking=daemon.thinking,
        approvals=daemon.approvals,
        reminders=daemon.reminders,
        sleep_fn=lambda _s: None,
    )
    return BridgeEnv(config=cfg, store=store, transport=transport, daemon=daemon, gateway=gateway)
