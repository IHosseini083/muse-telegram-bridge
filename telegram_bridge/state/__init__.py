"""Atomic state storage and file-locking primitives."""

from __future__ import annotations

from telegram_bridge.state.locking import file_lock, set_private_mode
from telegram_bridge.state.store import StateStore

__all__ = ["StateStore", "file_lock", "set_private_mode"]
