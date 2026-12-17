"""Locked, atomic JSON and JSONL state store for the Telegram bridge.

Concurrency ownership:
- All JSON files use `<path>.lock` + atomic `<path>.tmp.<pid>.<tid>` + fsync + os.replace.
- `inbox.jsonl` uses `inbox.lock` (shared with `hooks/telegram-inbox.sh`).
- All other JSONL files use `<path>.lock` for both appends and log rotation.
- Corrupted JSON files are quarantined to `<path>.corrupt.<ts>` so the bridge recovers cleanly.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

from telegram_bridge.config import (
    GZIP_ARCHIVE_LOGS,
    ROTATION_CAPS,
    BridgeConfig,
    BridgePaths,
    task_key,
)
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.state.locking import ensure_private_dir, file_lock, set_private_mode

T = TypeVar("T")
_LOGGER = get_logger("telegram_bridge.state")


class StateStore:
    """Concurrency-safe persistent state store backed by atomic files."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.paths: BridgePaths = config.paths

    def ensure_dir(self) -> None:
        """Ensure the bridge state directory exists with private permissions."""
        ensure_private_dir(self.paths.state_dir)

    def _lock_for(self, path: Path, lock_path: Path | None = None) -> Path:
        return lock_path if lock_path is not None else Path(f"{path}.lock")

    def atomic_write_text(self, path: Path, content: str) -> None:
        """Atomically write UTF-8 text via temp file, fsync, and os.replace."""
        ensure_private_dir(path.parent)
        tmp = Path(f"{path}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            set_private_mode(tmp, 0o600)
            os.replace(tmp, path)
            set_private_mode(path, 0o600)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def _quarantine_corrupt(self, path: Path) -> None:
        """Move an unreadable/corrupted state file aside so recovery never loops."""
        try:
            if path.exists():
                dest = Path(f"{path}.corrupt.{int(time.time())}")
                os.replace(path, dest)
                log_event(_LOGGER, logging.WARNING, "state_corrupt_quarantined", path=path.name)
        except OSError:
            pass

    def _read_json_unlocked(self, path: Path, default_factory: Callable[[], T]) -> T:
        if not path.exists():
            return default_factory()
        try:
            with open(path, encoding="utf-8") as handle:
                data: Any = json.load(handle)
        except (OSError, json.JSONDecodeError, ValueError):
            self._quarantine_corrupt(path)
            return default_factory()
        expected = default_factory()
        if expected is not None and not isinstance(data, type(expected)):
            self._quarantine_corrupt(path)
            return expected
        return data  # type: ignore[no-any-return]

    def locked_json_read(self, path: Path, default_factory: Callable[[], T]) -> T:
        """Read a JSON state file under its exclusive lock with corruption recovery."""
        self.ensure_dir()
        try:
            with file_lock(self._lock_for(path)):
                return self._read_json_unlocked(path, default_factory)
        except OSError as exc:
            log_event(_LOGGER, logging.ERROR, "state_read_failed", path=path.name, error=str(exc))
            return default_factory()

    def locked_json_update(
        self,
        path: Path,
        updater: Callable[[T], T],
        default_factory: Callable[[], T],
    ) -> T:
        """Atomically read-modify-write a JSON state file under its exclusive lock."""
        self.ensure_dir()
        with file_lock(self._lock_for(path)):
            current = self._read_json_unlocked(path, default_factory)
            updated = updater(current)
            serialized = json.dumps(updated, ensure_ascii=False)
            self.atomic_write_text(path, serialized)
            return updated

    def read_dict(self, path: Path) -> dict[str, Any]:
        """Typed convenience wrapper to read a JSON object state file."""
        return self.locked_json_read(path, lambda: {})

    def read_list(self, path: Path) -> list[Any]:
        """Typed convenience wrapper to read a JSON array state file."""
        return self.locked_json_read(path, lambda: [])

    def update_dict(
        self,
        path: Path,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Typed convenience wrapper to atomically update a JSON object state file."""
        return self.locked_json_update(path, updater, lambda: {})

    def update_list(
        self,
        path: Path,
        updater: Callable[[list[Any]], list[Any]],
    ) -> list[Any]:
        """Typed convenience wrapper to atomically update a JSON array state file."""
        return self.locked_json_update(path, updater, lambda: [])

    def append_jsonl_locked(
        self,
        path: Path,
        records: Sequence[dict[str, Any]],
        lock_path: Path | None = None,
    ) -> None:
        """Append JSON records atomically under an exclusive lock and fsync."""
        if not records:
            return
        self.ensure_dir()
        with file_lock(self._lock_for(path, lock_path)):
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                for record in records:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            set_private_mode(path, 0o600)

    def read_jsonl(self, path: Path, limit: int | None = None) -> list[dict[str, Any]]:
        """Read valid JSON object lines from a JSONL file, skipping corrupted lines."""
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        rows.append(parsed)
        except OSError:
            return []
        if limit is not None and limit > 0:
            return rows[-limit:]
        return rows

    def rotate_jsonl(
        self,
        path: Path,
        cap: int,
        *,
        gzip_archive: bool = False,
        lock_path: Path | None = None,
    ) -> int:
        """Trim a JSONL file under its lock (1.2x hysteresis) without losing concurrent appends."""
        if not path.exists():
            return 0
        threshold = int(cap * self.config.timing.rotate_hysteresis)
        with file_lock(self._lock_for(path, lock_path)):
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    lines = handle.readlines()
            except OSError:
                return 0
            if len(lines) <= threshold:
                return 0
            trimmed = lines[:-cap]
            kept = lines[-cap:]
            if gzip_archive and trimmed:
                gz_path = Path(f"{path}.old.gz")
                with gzip.open(gz_path, "ab") as gz:
                    gz.writelines(line.encode("utf-8") for line in trimmed)
                set_private_mode(gz_path, 0o600)
            self.atomic_write_text(path, "".join(kept))
            return len(trimmed)

    # ---------- Typed domain state helpers ----------

    def get_settings(self) -> dict[str, Any]:
        """Return merged user settings (defaults overlaid by persisted settings)."""
        merged = self.config.default_settings()
        stored = self.read_dict(self.paths.settings)
        merged.update(stored)
        return merged

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Atomically apply a settings patch without lost updates."""

        def _apply(current: dict[str, Any]) -> dict[str, Any]:
            merged = self.config.default_settings()
            merged.update(current)
            merged.update(patch)
            return merged

        return self.update_dict(self.paths.settings, _apply)

    def get_detected_language(self, default: str = "fa") -> str:
        """Return the last auto-detected language persisted in language.json."""
        data = self.read_dict(self.paths.language_state)
        val = data.get("detected_language")
        if isinstance(val, str) and val in ("fa", "en"):
            return val
        return default

    def set_detected_language(self, lang: str) -> str:
        """Persist the latest auto-detected language (`fa` | `en`) atomically."""
        normalized = "en" if lang == "en" else "fa"
        self.update_dict(
            self.paths.language_state,
            lambda cur: {
                **cur,
                "detected_language": normalized,
                "updated_at": time.time(),
            },
        )
        return normalized

    def resolve_language(self, default: str = "fa") -> str:
        """Resolve effective UI language from manual setting or detected language."""
        mode = str(self.get_settings().get("language") or "auto").strip().lower()
        if mode in ("fa", "en"):
            return mode
        return self.get_detected_language(default=default)

    def is_chat_allowed(self, chat_id: int | str) -> bool:
        """Return True ONLY for a configured OWNER_ID (>0) or an owner-invoked group."""
        if not self.config.is_owner_configured:
            return False
        try:
            if not isinstance(chat_id, bool) and int(chat_id) == self.config.owner_id:
                return True
        except (TypeError, ValueError):
            pass
        allowed = self.read_list(self.paths.allowed_chats)
        target = str(chat_id)
        return any(str(item) == target for item in allowed)

    def allow_chat(self, chat_id: int | str) -> list[Any]:
        """Record a group chat ID as owner-invoked under lock."""
        target = str(chat_id)

        def _add(current: list[Any]) -> list[Any]:
            existing = [str(item) for item in current]
            if target not in existing:
                existing.append(target)
            return existing

        return self.update_list(self.paths.allowed_chats, _add)

    def read_offset(self) -> int:
        """Read the persisted getUpdates offset, returning 0 if missing or invalid."""
        try:
            raw = self.paths.offset.read_text(encoding="utf-8").strip()
            value = int(raw)
            return value if value >= 0 else 0
        except (OSError, ValueError):
            return 0

    def write_offset(self, value: int) -> None:
        """Atomically persist the next getUpdates offset."""
        with file_lock(self._lock_for(self.paths.offset)):
            self.atomic_write_text(self.paths.offset, str(int(value)))

    def touch_heartbeat(self, path: Path, now: float | None = None) -> None:
        """Atomically update a heartbeat timestamp file."""
        ts = int(now if now is not None else time.time())
        self.atomic_write_text(path, str(ts))

    def file_age(self, path: Path, now: float | None = None) -> float | None:
        """Return age in seconds of a file's mtime, or None if missing."""
        try:
            current = now if now is not None else time.time()
            return current - path.stat().st_mtime
        except OSError:
            return None

    def read_last_send(self) -> float:
        """Return timestamp of last CLI outbound send/edit, or 0.0 if absent."""
        try:
            return float(self.paths.last_send.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0

    def write_last_send(self, now: float | None = None) -> None:
        """Atomically update last_send timestamp (CLI mode only)."""
        ts = now if now is not None else time.time()
        self.atomic_write_text(self.paths.last_send, str(ts))

    def record_pending(self, keys: Sequence[str], now: float | None = None) -> dict[str, Any]:
        """Record active task keys in pending.json."""
        ts = now if now is not None else time.time()

        def _add(current: dict[str, Any]) -> dict[str, Any]:
            out: dict[str, Any] = {
                str(k): float(v) for k, v in current.items() if isinstance(v, (int, float))
            }
            for key in keys:
                out[key] = ts
            return out

        return self.update_dict(self.paths.pending, _add)

    def clear_pending(self, chat_id: int | str, message_id: int | str) -> None:
        """Remove a single task key from pending.json without clobbering concurrent tasks."""
        key = task_key(chat_id, message_id)
        with contextlib.suppress(OSError):
            self.update_dict(
                self.paths.pending,
                lambda cur: {k: v for k, v in cur.items() if k != key},
            )

    def read_pending(self) -> dict[str, float]:
        """Return currently tracked active task keys."""
        raw = self.read_dict(self.paths.pending)
        return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}

    def prune_pending(self, now: float | None = None) -> int:
        """Drop stale pending task keys older than pending_stale_prune_s."""
        current_ts = now if now is not None else time.time()
        max_age = self.config.timing.pending_stale_prune_s
        removed = 0

        def _prune(cur: dict[str, Any]) -> dict[str, Any]:
            nonlocal removed
            kept: dict[str, Any] = {}
            for k, v in cur.items():
                if isinstance(v, (int, float)) and current_ts - float(v) < max_age:
                    kept[str(k)] = float(v)
                else:
                    removed += 1
            return kept

        self.update_dict(self.paths.pending, _prune)
        return removed

    def is_cancelled(
        self,
        chat_id: int | str | None,
        task_id: int | str | None,
        now: float | None = None,
    ) -> bool:
        """Return True if chat_id:task_id has a live cancellation entry."""
        if chat_id is None or task_id is None or str(task_id) == "":
            return False
        current_ts = now if now is not None else time.time()
        cancels = self.read_dict(self.paths.cancel)
        ts = cancels.get(task_key(chat_id, task_id))
        return (
            isinstance(ts, (int, float))
            and (current_ts - float(ts)) < self.config.timing.cancel_ttl_s
        )

    def record_cancel(self, key: str, now: float | None = None) -> None:
        """Record a task cancellation and prune expired cancellation entries."""
        current_ts = now if now is not None else time.time()
        ttl = self.config.timing.cancel_ttl_s

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, Any] = {
                str(k): float(v)
                for k, v in cur.items()
                if isinstance(v, (int, float)) and (current_ts - float(v)) < ttl
            }
            live[key] = current_ts
            return live

        self.update_dict(self.paths.cancel, _update)

    def log_dropped(
        self,
        update_id: Any,
        reason: str,
        from_id: Any,
        chat_id: Any = None,
    ) -> None:
        """Record a dropped non-owner/unsupported update (IDs ONLY, never content)."""
        self.append_jsonl_locked(
            self.paths.dropped,
            [
                {
                    "ts": time.time(),
                    "update_id": update_id,
                    "reason": reason,
                    "from_id": from_id,
                    "chat_id": chat_id,
                }
            ],
        )

    def record_thread(self, message_id: int, thread_id: int) -> None:
        """Record owner private-chat message -> topic thread mapping."""
        self.append_jsonl_locked(
            self.paths.threads,
            [{"ts": time.time(), "message_id": int(message_id), "thread": int(thread_id)}],
        )

    def lookup_thread(self, message_id: int | str | None) -> int | None:
        """Look up the private-chat topic thread for a message_id, if known."""
        if message_id is None:
            return None
        try:
            target = int(message_id)
        except (TypeError, ValueError):
            return None
        rows = self.read_jsonl(self.paths.threads)
        for row in reversed(rows):
            if row.get("message_id") == target and isinstance(row.get("thread"), int):
                return int(row["thread"])
        return None

    def rotate_all(self, now: float | None = None) -> None:
        """Rotate all JSONL logs, prune expired state entries, exports, and temp files."""
        current_ts = now if now is not None else time.time()
        for name, cap in ROTATION_CAPS.items():
            path = self.paths.state_dir / name
            try:
                self.rotate_jsonl(path, cap, gzip_archive=(name in GZIP_ARCHIVE_LOGS))
            except OSError as exc:
                log_event(_LOGGER, logging.WARNING, "rotate_failed", file=name, error=str(exc))

        self._prune_ttl_map(self.paths.cancel, self.config.timing.cancel_ttl_s, current_ts)
        self._prune_ts_records(
            self.paths.suggestions, self.config.timing.suggestion_ttl_s, current_ts
        )
        self._prune_ts_records(
            self.paths.photo_menu, self.config.timing.photo_menu_ttl_s, current_ts
        )
        self._prune_done_thinking(current_ts)
        self.prune_pending(current_ts)
        self._prune_old_files(
            self.paths.exports_dir, self.config.timing.export_retention_s, current_ts
        )
        self._prune_temp_tg_files(current_ts)

    def _prune_ttl_map(self, path: Path, ttl: float, now: float) -> None:
        if not path.exists():
            return
        with contextlib.suppress(OSError):
            self.update_dict(
                path,
                lambda cur: {
                    k: v
                    for k, v in cur.items()
                    if isinstance(v, (int, float)) and now - float(v) < ttl
                },
            )

    def _prune_ts_records(self, path: Path, ttl: float, now: float) -> None:
        if not path.exists():
            return
        with contextlib.suppress(OSError):
            self.update_dict(
                path,
                lambda cur: {
                    k: v
                    for k, v in cur.items()
                    if isinstance(v, dict) and now - float(v.get("ts", 0)) < ttl
                },
            )

    def _prune_done_thinking(self, now: float) -> None:
        if not self.paths.thinking.exists():
            return
        retention = self.config.timing.thinking_done_retention_s
        with contextlib.suppress(OSError):
            self.update_dict(
                self.paths.thinking,
                lambda cur: {
                    k: v
                    for k, v in cur.items()
                    if isinstance(v, dict)
                    and (not v.get("done") or now - float(v.get("start", 0)) < retention)
                },
            )

    def _prune_old_files(self, directory: Path, max_age: float, now: float) -> None:
        if not directory.exists():
            return
        try:
            for child in directory.iterdir():
                if child.is_file() and now - child.stat().st_mtime > max_age:
                    child.unlink(missing_ok=True)
        except OSError:
            pass

    def _prune_temp_tg_files(self, now: float) -> None:
        tmp_dir = Path(tempfile.gettempdir())
        max_age = self.config.timing.tmp_file_retention_s
        try:
            for child in tmp_dir.iterdir():
                if child.name.startswith("tg_") and child.is_file():
                    try:
                        if now - child.stat().st_mtime > max_age:
                            child.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass
