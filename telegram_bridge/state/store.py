"""Locked, atomic JSON and JSONL state store for the Telegram bridge.

Concurrency ownership:
- All JSON files use `<path>.lock` + atomic `<path>.tmp.<pid>.<tid>` + fsync + os.replace.
- `inbox.jsonl` uses `inbox.lock` (shared with `hooks/telegram-inbox.sh`).
- All other JSONL files use `<path>.lock` for both appends and log rotation.
- JSON files carry `_schema_version` (v1) with transparent v0->v1 migration and
  corruption quarantine (`<path>.corrupt.<ts>.<pid>`) so recovery never crash-loops.
"""

from __future__ import annotations

import contextlib
import copy
import gzip
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from telegram_bridge.config import (
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    DEFAULT_DEAD_LETTER_RETENTION_DAYS,
    DEFAULT_HISTORY_RETENTION_DAYS,
    GZIP_ARCHIVE_LOGS,
    ROTATION_CAPS,
    BridgeConfig,
    BridgePaths,
    normalize_retention_days,
    task_key,
)
from telegram_bridge.errors import ErrorClass, FutureSchemaError, StateError
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets, scrub_value
from telegram_bridge.state.locking import (
    ensure_private_dir,
    evict_thread_lock,
    file_lock,
    set_private_mode,
    try_file_lock,
)
from telegram_bridge.tz import validate_timezone

T = TypeVar("T")
_LOGGER = get_logger("telegram_bridge.state")

STATE_SCHEMA_VERSION: int = 1
_SCHEMA_KEY = "_schema_version"
_DATA_KEY = "data"
_IDEMPOTENCY_TTL_S: float = 86400.0
_DRAINED_BATCHES_MAX: int = 500
_DRAINED_KEYS_MAX: int = 2000


class InboxAppendResult(NamedTuple):
    """Detailed outcome of appending items to the FIFO inbox/overflow queues."""

    written: int
    spilled: int
    dropped: int
    deduped: int
    overflow_total: int


def _read_jsonl_tail(
    path: Path,
    limit: int,
    *,
    chunk_size: int = 8192,
) -> list[dict[str, Any]]:
    """Read up to the last `limit` valid JSON object lines by seeking backwards from EOF."""
    if limit <= 0 or not path.exists():
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            pos = handle.tell()
            if pos == 0:
                return []
            buf = b""
            parsed_rev: list[dict[str, Any]] = []
            while pos > 0 and len(parsed_rev) < limit:
                read_len = min(chunk_size, pos)
                pos -= read_len
                handle.seek(pos)
                chunk = handle.read(read_len)
                buf = chunk + buf
                parts = buf.split(b"\n")
                # If not at BOF, keep parts[0] as incomplete prefix for the next chunk.
                if pos > 0:
                    buf = parts[0]
                    complete_lines = parts[1:]
                else:
                    buf = b""
                    complete_lines = parts
                for raw_line in reversed(complete_lines):
                    line_bytes = raw_line.strip()
                    if not line_bytes:
                        continue
                    try:
                        parsed = json.loads(line_bytes.decode("utf-8", errors="replace"))
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if isinstance(parsed, dict):
                        parsed_rev.append(parsed)
                        if len(parsed_rev) >= limit:
                            break
            parsed_rev.reverse()
            return parsed_rev
    except OSError:
        return []


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort fsync of a parent directory so atomic renames survive power loss."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(dir_path), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def _extract_row_ts(raw_line: str) -> float | None:
    """Extract numeric timestamp (`ts`, `archived_at`, or `created_at`) from a JSONL line."""
    try:
        parsed = json.loads(raw_line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    for field in ("ts", "archived_at", "created_at"):
        val = parsed.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _cap_gzip_archive(gz_path: Path, max_bytes: int) -> None:
    """Enforce a hard byte cap on a `.old.gz` archive by keeping only the newest tail."""
    if max_bytes <= 0:
        with contextlib.suppress(OSError):
            gz_path.unlink(missing_ok=True)
        return
    try:
        if gz_path.stat().st_size <= max_bytes:
            return
        with gzip.open(gz_path, "rb") as gz:
            lines = gz.readlines()
    except (OSError, EOFError):
        with contextlib.suppress(OSError):
            gz_path.unlink(missing_ok=True)
        return

    # Binary search the largest suffix of lines whose gzipped size fits within max_bytes.
    lo = 0
    hi = len(lines)
    best: bytes = b""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = gzip.compress(b"".join(lines[mid:])) if mid < len(lines) else b""
        if len(candidate) <= max_bytes:
            best = candidate
            hi = mid - 1
        else:
            lo = mid + 1
    tmp = Path(f"{gz_path}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        if best:
            tmp.write_bytes(best)
            set_private_mode(tmp, 0o600)
            os.replace(tmp, gz_path)
            set_private_mode(gz_path, 0o600)
            _fsync_dir(gz_path.parent)
        else:
            gz_path.unlink(missing_ok=True)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _clone_json(value: Any) -> Any:
    """Fast structural clone for JSON-compatible values (dict/list/primitives)."""
    val_type = type(value)
    if val_type is str or val_type is int or val_type is float or val_type is bool or value is None:
        return value
    if val_type is dict:
        return {k: _clone_json(v) for k, v in value.items()}
    if val_type is list:
        return [_clone_json(v) for v in value]
    return copy.deepcopy(value)


def migrate_state_payload(filename: str, from_version: int, data: Any) -> Any:
    """Migrate a decoded state payload from `from_version` to `STATE_SCHEMA_VERSION`."""
    _ = (filename, from_version)
    return data


class StateStore:
    """Concurrency-safe persistent state store backed by atomic files."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.paths: BridgePaths = config.paths
        self._cache_lock = threading.Lock()
        self._json_cache: dict[str, tuple[int, int, int, Any]] = {}
        self._jsonl_meta_cache: dict[
            str, tuple[int, int, int, int, frozenset[str], frozenset[str]]
        ] = {}
        self._last_hb_sec: dict[str, int] = {}
        self._settings_path_key: str = os.path.abspath(str(self.paths.settings))
        self._default_settings_template: dict[str, Any] = config.default_settings()
        self._settings_cache: tuple[tuple[int, int, int] | None, dict[str, Any]] | None = None

    def invalidate_cache(self, path: Path | None = None) -> None:
        """Invalidate cached JSON/JSONL metadata for one path or the entire store."""
        with self._cache_lock:
            if path is None:
                self._json_cache.clear()
                self._jsonl_meta_cache.clear()
                self._settings_cache = None
                return
            key = os.path.abspath(str(path))
            self._json_cache.pop(key, None)
            self._jsonl_meta_cache.pop(key, None)
            if key == self._settings_path_key:
                self._settings_cache = None

    def _cache_json_value(self, path: Path, value: Any) -> None:
        key = os.path.abspath(str(path))
        try:
            st = path.stat()
        except OSError:
            with self._cache_lock:
                self._json_cache.pop(key, None)
            return
        with self._cache_lock:
            self._json_cache[key] = (st.st_ino, st.st_mtime_ns, st.st_size, _clone_json(value))

    def ensure_dir(self) -> None:
        """Ensure the bridge state directory exists with private permissions."""
        ensure_private_dir(self.paths.state_dir)

    def _lock_for(self, path: Path, lock_path: Path | None = None) -> Path:
        return lock_path if lock_path is not None else Path(f"{path}.lock")

    def atomic_write_text(self, path: Path, content: str, *, fsync: bool = True) -> None:
        """Atomically write UTF-8 text via temp file, optional fsync, and os.replace."""
        ensure_private_dir(path.parent)
        tmp = Path(f"{path}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            set_private_mode(tmp, 0o600)
            os.replace(tmp, path)
            set_private_mode(path, 0o600)
            if fsync:
                _fsync_dir(path.parent)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
        self.invalidate_cache(path)

    def _quarantine_corrupt(self, path: Path, *, reason: str = "corrupt_json") -> None:
        """Move an unreadable/corrupted state file aside so recovery never loops."""
        self.invalidate_cache(path)
        try:
            if path.exists():
                dest = Path(f"{path}.corrupt.{int(time.time())}.{os.getpid()}")
                os.replace(path, dest)
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "state_quarantined",
                    path=path.name,
                    reason=reason,
                    error_class=ErrorClass.STATE_CORRUPTION.value,
                )
        except OSError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=path.name,
                error=str(exc),
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )

    def list_quarantined_files(self) -> list[str]:
        """Return sorted filenames of any quarantined `*.corrupt.*` state files."""
        if not self.paths.state_dir.exists():
            return []
        try:
            return sorted(
                p.name
                for p in self.paths.state_dir.iterdir()
                if p.is_file() and ".corrupt." in p.name
            )
        except OSError:
            return []

    def _unwrap_versioned_payload(
        self,
        path: Path,
        raw: Any,
        expected: T,
    ) -> tuple[bool, Any]:
        """Validate schema envelope or transparently migrate v0 state payloads."""
        if (
            isinstance(raw, dict)
            and set(raw.keys()) == {_SCHEMA_KEY, _DATA_KEY}
            and isinstance(raw[_SCHEMA_KEY], int)
            and not isinstance(raw[_SCHEMA_KEY], bool)
        ):
            version = int(raw[_SCHEMA_KEY])
            payload = raw[_DATA_KEY]
            if version > STATE_SCHEMA_VERSION:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "state_future_schema",
                    path=path.name,
                    schema_version=version,
                    supported_version=STATE_SCHEMA_VERSION,
                    error_class=ErrorClass.STATE_CORRUPTION.value,
                )
                raise FutureSchemaError(
                    f"State file {path.name} uses schema v{version} "
                    f"(supported <= v{STATE_SCHEMA_VERSION}); refusing to reset state."
                )
            if version < 0:
                return False, None
            if version < STATE_SCHEMA_VERSION:
                payload = migrate_state_payload(path.name, version, payload)
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "state_migrated",
                    path=path.name,
                    from_version=version,
                    to_version=STATE_SCHEMA_VERSION,
                )
            if expected is not None and not isinstance(payload, type(expected)):
                return False, None
            return True, payload

        # Legacy unversioned v0 payload
        if expected is not None and not isinstance(raw, type(expected)):
            return False, None
        migrated = migrate_state_payload(path.name, 0, raw)
        return True, migrated

    def validate_state_schemas(self) -> None:
        """Fail closed if any persisted JSON state file uses a newer schema version."""
        if not self.paths.state_dir.exists():
            return
        for path in sorted(self.paths.state_dir.glob("*.json")):
            if ".corrupt." in path.name:
                continue
            try:
                raw: Any = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if (
                isinstance(raw, dict)
                and set(raw.keys()) == {_SCHEMA_KEY, _DATA_KEY}
                and isinstance(raw[_SCHEMA_KEY], int)
                and not isinstance(raw[_SCHEMA_KEY], bool)
                and int(raw[_SCHEMA_KEY]) > STATE_SCHEMA_VERSION
            ):
                version = int(raw[_SCHEMA_KEY])
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "state_future_schema",
                    path=path.name,
                    schema_version=version,
                    supported_version=STATE_SCHEMA_VERSION,
                    error_class=ErrorClass.STATE_CORRUPTION.value,
                )
                raise FutureSchemaError(
                    f"State file {path.name} uses schema v{version} "
                    f"(supported <= v{STATE_SCHEMA_VERSION}); refusing to start or reset state."
                )

    def _read_json_unlocked(
        self, path: Path, default_factory: Callable[[], T]
    ) -> tuple[T, str | None, bool]:
        """Read and unwrap a JSON state file; returns `(value, prev_raw, cacheable)`."""
        if not path.exists():
            return default_factory(), None, False
        try:
            prev_raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=path.name,
                error=str(exc),
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            return default_factory(), None, False
        try:
            raw: Any = json.loads(prev_raw)
        except (json.JSONDecodeError, ValueError, TypeError):
            self._quarantine_corrupt(path, reason="decode_error")
            return default_factory(), None, False
        expected = default_factory()
        ok, payload = self._unwrap_versioned_payload(path, raw, expected)
        if not ok:
            self._quarantine_corrupt(path, reason="invalid_schema_or_type")
            return expected, None, False
        return payload, prev_raw, True

    def locked_json_read(self, path: Path, default_factory: Callable[[], T]) -> T:
        """Read a JSON state file using an (ino, mtime_ns, size) cache under exclusive lock."""
        key = os.path.abspath(str(path))
        try:
            st = path.stat()
        except FileNotFoundError:
            with self._cache_lock:
                self._json_cache.pop(key, None)
            return default_factory()
        except OSError:
            st = None

        if st is not None:
            with self._cache_lock:
                cached = self._json_cache.get(key)
                if (
                    cached is not None
                    and cached[0] == st.st_ino
                    and cached[1] == st.st_mtime_ns
                    and cached[2] == st.st_size
                ):
                    return _clone_json(cached[3])  # type: ignore[no-any-return]

        self.ensure_dir()
        try:
            with file_lock(self._lock_for(path)):
                value, _prev_raw, cacheable = self._read_json_unlocked(path, default_factory)
                if cacheable:
                    self._cache_json_value(path, value)
                return value
        except OSError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=path.name,
                error=str(exc),
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            return default_factory()

    def locked_json_update(
        self,
        path: Path,
        updater: Callable[[T], T],
        default_factory: Callable[[], T],
    ) -> T:
        """Atomically read-modify-write a versioned JSON state file, skipping no-op writes."""
        self.ensure_dir()
        with file_lock(self._lock_for(path)):
            current, prev_raw, _cacheable = self._read_json_unlocked(path, default_factory)
            updated = updater(current)
            envelope = {_SCHEMA_KEY: STATE_SCHEMA_VERSION, _DATA_KEY: updated}
            serialized = json.dumps(envelope, ensure_ascii=False)
            if prev_raw is not None and serialized == prev_raw:
                self._cache_json_value(path, updated)
                return updated
            self.atomic_write_text(path, serialized)
            self._cache_json_value(path, updated)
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
        records: Sequence[Mapping[str, Any]],
        lock_path: Path | None = None,
        *,
        fsync: bool = True,
    ) -> None:
        """Append JSON records atomically under an exclusive lock and optional fsync."""
        if not records:
            return
        self.ensure_dir()
        with file_lock(self._lock_for(path, lock_path)):
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                for record in records:
                    handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            set_private_mode(path, 0o600)
        self.invalidate_cache(path)

    def _jsonl_index_cached(self, path: Path) -> tuple[int, frozenset[str], frozenset[str]]:
        """Return `(line_count, idem_keys, task_keys)` cached by `(ino, mtime_ns, size)`."""
        key = os.path.abspath(str(path))
        try:
            st = path.stat()
        except FileNotFoundError:
            with self._cache_lock:
                self._jsonl_meta_cache.pop(key, None)
            return 0, frozenset(), frozenset()
        except OSError:
            return 0, frozenset(), frozenset()

        with self._cache_lock:
            cached = self._jsonl_meta_cache.get(key)
            if (
                cached is not None
                and cached[0] == st.st_ino
                and cached[1] == st.st_mtime_ns
                and cached[2] == st.st_size
            ):
                return cached[3], cached[4], cached[5]

        count = 0
        idem_keys: set[str] = set()
        task_keys: set[str] = set()
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    line = raw.strip()
                    if not line:
                        continue
                    count += 1
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    idem = self._extract_item_idem_key(parsed)
                    if idem is not None:
                        idem_keys.add(idem)
                    cid = parsed.get("chat_id")
                    mid = parsed.get("message_id")
                    if cid is not None and mid is not None:
                        task_keys.add(task_key(cid, mid))
        except OSError:
            return 0, frozenset(), frozenset()

        frozen_idem = frozenset(idem_keys)
        frozen_tasks = frozenset(task_keys)
        with self._cache_lock:
            self._jsonl_meta_cache[key] = (
                st.st_ino,
                st.st_mtime_ns,
                st.st_size,
                count,
                frozen_idem,
                frozen_tasks,
            )
        return count, frozen_idem, frozen_tasks

    def overflow_count(self) -> int:
        """Return number of queued owner items currently held in `inbox.overflow.jsonl`."""
        count, _idem, _tasks = self._jsonl_index_cached(self.paths.inbox_overflow)
        return count

    def _promote_overflow_unlocked(self, cap: int) -> int:
        """Caller MUST hold `inbox.lock`. Move overflow lines back into `inbox.jsonl`."""
        if not self.paths.inbox_overflow.exists():
            return 0
        try:
            overflow_lines = [
                line
                for line in self.paths.inbox_overflow.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if line.strip()
            ]
        except OSError:
            return 0
        if not overflow_lines:
            with contextlib.suppress(OSError):
                self.paths.inbox_overflow.unlink()
            return 0

        existing: list[str] = []
        if self.paths.inbox.exists():
            with contextlib.suppress(OSError):
                existing = [
                    line
                    for line in self.paths.inbox.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    if line.strip()
                ]
        room = max(0, cap - len(existing))
        if room <= 0:
            return 0

        take = overflow_lines[:room]
        rest = overflow_lines[room:]
        with open(self.paths.inbox, "a", encoding="utf-8", newline="\n") as handle:
            for line in take:
                handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        set_private_mode(self.paths.inbox, 0o600)
        if rest:
            self.atomic_write_text(self.paths.inbox_overflow, "\n".join(rest) + "\n")
        else:
            with contextlib.suppress(OSError):
                self.paths.inbox_overflow.unlink()
        log_event(
            _LOGGER,
            logging.INFO,
            "inbox_overflow_promoted",
            promoted=len(take),
            remaining=len(rest),
        )
        return len(take)

    @staticmethod
    def _extract_item_idem_key(item: Mapping[str, Any]) -> str | None:
        raw = item.get("idempotency_key")
        if isinstance(raw, str):
            norm = raw.strip()
            if norm:
                return norm
        return None

    @classmethod
    def _extract_jsonl_idem_keys(cls, lines: Sequence[str]) -> set[str]:
        keys: set[str] = set()
        for line in lines:
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, Mapping):
                idem = cls._extract_item_idem_key(parsed)
                if idem is not None:
                    keys.add(idem)
        return keys

    def _read_jsonl_lines_unlocked(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        try:
            return [
                line
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        except OSError:
            return []

    def _prune_drained_manifest(self, cur: Mapping[str, Any], now: float) -> dict[str, Any]:
        raw_batches = cur.get("batches")
        batches: dict[str, float] = {}
        if isinstance(raw_batches, Mapping):
            for k, v in raw_batches.items():
                if isinstance(v, (int, float)) and (now - float(v)) < _IDEMPOTENCY_TTL_S:
                    batches[str(k)] = float(v)
        if len(batches) > _DRAINED_BATCHES_MAX:
            ordered_b = sorted(batches.items(), key=lambda pair: pair[1])
            batches = dict(ordered_b[-_DRAINED_BATCHES_MAX:])

        raw_keys = cur.get("keys")
        keys: dict[str, float] = {}
        if isinstance(raw_keys, Mapping):
            for k, v in raw_keys.items():
                if isinstance(v, (int, float)) and (now - float(v)) < _IDEMPOTENCY_TTL_S:
                    keys[str(k)] = float(v)
        if len(keys) > _DRAINED_KEYS_MAX:
            ordered_k = sorted(keys.items(), key=lambda pair: pair[1])
            keys = dict(ordered_k[-_DRAINED_KEYS_MAX:])

        return {"batches": batches, "keys": keys}

    def _read_drained_manifest(self, now: float | None = None) -> tuple[set[str], set[str]]:
        current_ts = now if now is not None else time.time()
        raw = self.read_dict(self.paths.inbox_drained)
        pruned = self._prune_drained_manifest(raw, current_ts)
        return set(pruned["batches"].keys()), set(pruned["keys"].keys())

    def _record_drained_manifest(
        self, batch_id: str, new_keys: Sequence[str], now: float | None = None
    ) -> None:
        current_ts = now if now is not None else time.time()

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            pruned = self._prune_drained_manifest(cur, current_ts)
            batches: dict[str, float] = pruned["batches"]
            keys: dict[str, float] = pruned["keys"]
            batches[batch_id] = current_ts
            for idem in new_keys:
                keys[idem] = current_ts
            return self._prune_drained_manifest({"batches": batches, "keys": keys}, current_ts)

        self.update_dict(self.paths.inbox_drained, _apply)

    def _unlink_staged_batch(self, work: Path) -> None:
        """Remove staged `inbox.processing.<batch_id>` after archive + manifest ack."""
        work.unlink(missing_ok=True)

    def append_inbox_detailed(self, records: Sequence[Mapping[str, Any]]) -> InboxAppendResult:
        """Append inbox items under `inbox.lock` in strict FIFO order with overflow cap & dedupe.

        When total queued items exceed `inbox_max_items + inbox_overflow_max_items`, the newest
        tail items beyond the cap are dropped (FIFO preserved for oldest owner instructions).
        """
        if not records:
            return InboxAppendResult(0, 0, 0, 0, self.overflow_count())
        self.ensure_dir()
        inbox_cap = max(1, self.config.limits.inbox_max_items)
        overflow_cap = max(0, self.config.limits.inbox_overflow_max_items)
        max_total = inbox_cap + overflow_cap

        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            overflow_count, overflow_idem, _overflow_tasks = self._jsonl_index_cached(
                self.paths.inbox_overflow
            )
            _drained_batches, drained_keys = self._read_drained_manifest()

            if overflow_count == 0:
                inbox_count, inbox_idem, _inbox_tasks = self._jsonl_index_cached(self.paths.inbox)
                seen_fast = set(drained_keys) | set(inbox_idem)
                new_lines_fast: list[str] = []
                deduped_fast = 0
                for rec in records:
                    idem = self._extract_item_idem_key(rec)
                    if idem is not None:
                        if idem in seen_fast:
                            deduped_fast += 1
                            log_event(
                                _LOGGER,
                                logging.INFO,
                                "inbox_item_deduplicated",
                                stage="append",
                                idempotency_key=idem,
                            )
                            continue
                        seen_fast.add(idem)
                    new_lines_fast.append(json.dumps(dict(rec), ensure_ascii=False))

                if not new_lines_fast:
                    return InboxAppendResult(0, 0, 0, deduped_fast, 0)

                if inbox_count + len(new_lines_fast) <= inbox_cap:
                    with open(self.paths.inbox, "a", encoding="utf-8", newline="\n") as handle:
                        for line in new_lines_fast:
                            handle.write(line + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    set_private_mode(self.paths.inbox, 0o600)
                    self.invalidate_cache(self.paths.inbox)
                    return InboxAppendResult(len(new_lines_fast), 0, 0, deduped_fast, 0)

            existing_inbox = self._read_jsonl_lines_unlocked(self.paths.inbox)
            existing_overflow = self._read_jsonl_lines_unlocked(self.paths.inbox_overflow)
            seen_keys = (
                set(drained_keys)
                | set(overflow_idem)
                | self._extract_jsonl_idem_keys(existing_inbox)
                | self._extract_jsonl_idem_keys(existing_overflow)
            )

            new_lines: list[str] = []
            deduped = 0
            for rec in records:
                idem = self._extract_item_idem_key(rec)
                if idem is not None:
                    if idem in seen_keys:
                        deduped += 1
                        log_event(
                            _LOGGER,
                            logging.INFO,
                            "inbox_item_deduplicated",
                            stage="append",
                            idempotency_key=idem,
                        )
                        continue
                    seen_keys.add(idem)
                new_lines.append(json.dumps(dict(rec), ensure_ascii=False))

            if not new_lines:
                return InboxAppendResult(0, 0, 0, deduped, len(existing_overflow))

            # Fast-path append when overflow is empty and new lines fit within primary cap.
            if not existing_overflow and len(existing_inbox) + len(new_lines) <= inbox_cap:
                with open(self.paths.inbox, "a", encoding="utf-8", newline="\n") as handle:
                    for line in new_lines:
                        handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                set_private_mode(self.paths.inbox, 0o600)
                self.invalidate_cache(self.paths.inbox)
                return InboxAppendResult(len(new_lines), 0, 0, deduped, 0)

            combined = existing_inbox + existing_overflow + new_lines
            dropped = 0
            if len(combined) > max_total:
                dropped = len(combined) - max_total
                combined = combined[:max_total]
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "inbox_backpressure_drop",
                    dropped=dropped,
                    inbox_cap=inbox_cap,
                    overflow_cap=overflow_cap,
                    max_total=max_total,
                )

            primary = combined[:inbox_cap]
            overflow = combined[inbox_cap:]
            self.atomic_write_text(self.paths.inbox, "\n".join(primary) + "\n")
            if overflow:
                self.atomic_write_text(self.paths.inbox_overflow, "\n".join(overflow) + "\n")
            else:
                with contextlib.suppress(OSError):
                    self.paths.inbox_overflow.unlink()

            total_before = len(existing_inbox) + len(existing_overflow)
            accepted = len(new_lines) - dropped
            written = max(0, min(inbox_cap, total_before + accepted) - len(existing_inbox))
            spilled = max(0, accepted - written)
            if spilled > 0:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "inbox_overflow_spilled",
                    spilled=spilled,
                    cap=inbox_cap,
                    overflow_total=len(overflow),
                )
            return InboxAppendResult(written, spilled, dropped, deduped, len(overflow))

    def append_inbox_locked(self, records: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
        """Append inbox items under `inbox.lock` in strict FIFO order.

        Returns `(primary_written_count, spilled_to_overflow_count)`.
        """
        res = self.append_inbox_detailed(records)
        return res.written, res.spilled

    def _drain_inbox_under_drain_lock(self) -> tuple[str, list[dict[str, Any]]]:
        """Atomically drain `inbox.jsonl` into `inbox.archive.jsonl` while holding `drain.lock`."""
        self.ensure_dir()
        now = time.time()
        cap = max(1, self.config.limits.inbox_max_items)
        batch_id = f"{int(now * 1000)}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        work = self.paths.state_dir / f"inbox.processing.{batch_id}"

        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            drained_batches, _drained_keys = self._read_drained_manifest(now)
            orphan_candidates: list[tuple[int, str, Path]] = []
            for orphan in self.paths.state_dir.glob("inbox.processing.*"):
                if not orphan.is_file():
                    continue
                try:
                    mtime_ns = orphan.stat().st_mtime_ns
                except OSError:
                    continue
                orphan_candidates.append((mtime_ns, orphan.name, orphan))
            orphan_candidates.sort(key=lambda item: (item[0], item[1]))

            requeue_lines: list[str] = []
            requeued_orphans: list[Path] = []
            for _mtime_ns, orphan_name, orphan in orphan_candidates:
                orphan_batch_id = orphan_name.removeprefix("inbox.processing.")
                if orphan_batch_id in drained_batches:
                    with contextlib.suppress(OSError):
                        orphan.unlink(missing_ok=True)
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "inbox_orphan_already_drained",
                        batch_id=orphan_batch_id,
                    )
                    continue
                try:
                    orphan_lines = [
                        line
                        for line in orphan.read_text(
                            encoding="utf-8", errors="replace"
                        ).splitlines()
                        if line.strip()
                    ]
                except OSError:
                    continue
                requeue_lines.extend(orphan_lines)
                requeued_orphans.append(orphan)

            if requeued_orphans:
                if requeue_lines:
                    existing_inbox = self._read_jsonl_lines_unlocked(self.paths.inbox)
                    merged = requeue_lines + existing_inbox
                    self.atomic_write_text(self.paths.inbox, "\n".join(merged) + "\n")
                for orphan in requeued_orphans:
                    with contextlib.suppress(OSError):
                        orphan.unlink(missing_ok=True)

            has_primary = self.paths.inbox.exists() and self.paths.inbox.stat().st_size > 0
            if not has_primary:
                self._promote_overflow_unlocked(cap)
                has_primary = self.paths.inbox.exists() and self.paths.inbox.stat().st_size > 0
            if not has_primary:
                return "empty", []
            os.replace(self.paths.inbox, work)
            set_private_mode(work, 0o600)

        try:
            raw_lines = [
                line
                for line in work.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        except OSError:
            with contextlib.suppress(OSError):
                self._unlink_staged_batch(work)
            with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
                self._promote_overflow_unlocked(cap)
            return "empty", []

        if not raw_lines:
            with contextlib.suppress(OSError):
                self._unlink_staged_batch(work)
            with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
                self._promote_overflow_unlocked(cap)
            return "empty", []

        _batches, drained_keys = self._read_drained_manifest(now)
        seen_batch_keys: set[str] = set()
        new_keys: list[str] = []
        valid_lines: list[str] = []
        corrupt_lines: list[str] = []
        messages: list[dict[str, Any]] = []

        for raw_line in raw_lines:
            try:
                parsed = json.loads(raw_line)
            except json.JSONDecodeError:
                parsed = None
            if not isinstance(parsed, dict):
                corrupt_lines.append(raw_line)
                continue
            idem = self._extract_item_idem_key(parsed)
            if idem is not None:
                if idem in drained_keys or idem in seen_batch_keys:
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "inbox_item_deduplicated",
                        stage="drain",
                        idempotency_key=idem,
                    )
                    continue
                seen_batch_keys.add(idem)
                new_keys.append(idem)
            valid_lines.append(raw_line)
            messages.append(parsed)

        if corrupt_lines:
            corrupt_name = f"inbox.corrupt.{int(now)}.{os.getpid()}"
            corrupt_path = self.paths.state_dir / corrupt_name
            if corrupt_path.exists():
                corrupt_name = f"inbox.corrupt.{int(now)}.{os.getpid()}.{uuid.uuid4().hex[:6]}"
                corrupt_path = self.paths.state_dir / corrupt_name
            self.atomic_write_text(corrupt_path, "\n".join(corrupt_lines) + "\n")
            log_event(
                _LOGGER,
                logging.WARNING,
                "state_quarantined",
                path=corrupt_name,
                reason="corrupt_jsonl",
                corrupt_lines=len(corrupt_lines),
                valid_lines=len(messages),
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            log_event(
                _LOGGER,
                logging.WARNING,
                "inbox_corrupt_quarantined",
                file=corrupt_name,
                corrupt_lines=len(corrupt_lines),
                valid_lines=len(messages),
            )

        if not messages:
            self._record_drained_manifest(batch_id, new_keys, now)
            with contextlib.suppress(OSError):
                self._unlink_staged_batch(work)
            with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
                self._promote_overflow_unlocked(cap)
            return ("corrupt", []) if corrupt_lines else ("empty", [])

        with file_lock(self._lock_for(self.paths.inbox_archive)):
            fd = os.open(
                self.paths.inbox_archive,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as arch:
                for line in valid_lines:
                    arch.write(line + "\n")
                arch.flush()
                os.fsync(arch.fileno())
            set_private_mode(self.paths.inbox_archive, 0o600)

        self._record_drained_manifest(batch_id, new_keys, now)
        with contextlib.suppress(OSError):
            self._unlink_staged_batch(work)

        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            self._promote_overflow_unlocked(cap)
        return "drained", messages

    def drain_inbox_locked(
        self,
        *,
        non_blocking: bool = True,
        lock_already_held: bool = False,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Single inbox drain implementation coordinated via `drain.lock`."""
        self.ensure_dir()
        if lock_already_held:
            return self._drain_inbox_under_drain_lock()
        if non_blocking:
            with try_file_lock(self.paths.drain_lock) as acquired:
                if not acquired:
                    return "already_draining", []
                return self._drain_inbox_under_drain_lock()
        with file_lock(self.paths.drain_lock):
            return self._drain_inbox_under_drain_lock()

    def read_jsonl(self, path: Path, limit: int | None = None) -> list[dict[str, Any]]:
        """Read valid JSON object lines from a JSONL file, skipping corrupted lines."""
        if not path.exists():
            return []
        if limit is not None and limit > 0:
            return _read_jsonl_tail(path, limit)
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
        return rows

    def rotate_jsonl(
        self,
        path: Path,
        cap: int,
        *,
        gzip_archive: bool = False,
        lock_path: Path | None = None,
        max_age_s: float | None = None,
        gz_max_bytes: int | None = None,
        now: float | None = None,
    ) -> int:
        """Trim a JSONL file by age and/or count (1.2x hysteresis) under its lock."""
        if not path.exists():
            return 0
        threshold = int(cap * self.config.timing.rotate_hysteresis)
        cutoff = (
            (float(now) if now is not None else time.time()) - max(0.0, float(max_age_s))
            if max_age_s is not None
            else None
        )
        eff_gz_cap = (
            int(gz_max_bytes) if gz_max_bytes is not None else self.config.limits.old_gz_max_bytes
        )
        with file_lock(self._lock_for(path, lock_path)):
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    lines = handle.readlines()
            except OSError:
                return 0
            trimmed: list[str] = []
            kept = lines
            if cutoff is not None:
                age_kept: list[str] = []
                for line in kept:
                    row_ts = _extract_row_ts(line)
                    if row_ts is not None and row_ts < cutoff:
                        trimmed.append(line)
                    else:
                        age_kept.append(line)
                kept = age_kept
            if len(kept) > threshold or (trimmed and len(kept) > cap):
                trimmed.extend(kept[:-cap])
                kept = kept[-cap:]
            if not trimmed:
                if gzip_archive:
                    gz_path = Path(f"{path}.old.gz")
                    if gz_path.exists():
                        _cap_gzip_archive(gz_path, eff_gz_cap)
                return 0
            if gzip_archive and trimmed:
                gz_path = Path(f"{path}.old.gz")
                with gzip.open(gz_path, "ab") as gz:
                    gz.writelines(line.encode("utf-8") for line in trimmed)
                set_private_mode(gz_path, 0o600)
                _cap_gzip_archive(gz_path, eff_gz_cap)
            self.atomic_write_text(path, "".join(kept))
            return len(trimmed)

    # ---------- Typed domain state helpers ----------

    def get_settings(self) -> dict[str, Any]:
        """Return merged user settings (defaults overlaid by persisted settings).

        One-time migration: settings persisted by v1.5.0 carry the old seeded
        default ``max_wakes_per_day: 32``. That value was a default, not an
        owner choice, so it is migrated to ``None`` (interval-derived cap)
        unless a later explicit update marked it as chosen.
        """
        sig: tuple[int, int, int] | None
        try:
            st = self.paths.settings.stat()
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            sig = None
        except OSError:
            sig = (-1, -1, -1)

        if sig != (-1, -1, -1):
            with self._cache_lock:
                cached = self._settings_cache
                if cached is not None and cached[0] == sig:
                    return _clone_json(cached[1])  # type: ignore[no-any-return]

        merged: dict[str, Any] = _clone_json(self._default_settings_template)
        stored = self.read_dict(self.paths.settings)
        if stored.get("max_wakes_per_day") == 32 and not stored.get("max_wakes_per_day_explicit"):

            def _migrate(current: dict[str, Any]) -> dict[str, Any]:
                out = dict(current)
                if out.get("max_wakes_per_day") == 32 and not out.get("max_wakes_per_day_explicit"):
                    out["max_wakes_per_day"] = None
                    out["max_wakes_per_day_explicit"] = True
                return out

            stored = self.update_dict(self.paths.settings, _migrate)
        merged.update(stored)
        if "backup" in stored:
            from telegram_bridge.config import (
                DEFAULT_BACKUP_TIMEZONE,
                normalize_backup_settings,
            )

            fb_tz = str(
                merged.get("timezone")
                or merged.get("detected_timezone")
                or self.config.timezone
                or DEFAULT_BACKUP_TIMEZONE
            )
            fb_src = (
                "user_set"
                if stored.get("timezone")
                else (
                    "detected"
                    if (merged.get("detected_timezone") or self.config.timezone)
                    else "fallback"
                )
            )
            merged["backup"] = normalize_backup_settings(
                stored.get("backup"),
                fallback_tz=fb_tz,
                fallback_source=fb_src,
            )
        try:
            st_after = self.paths.settings.stat()
            sig_after: tuple[int, int, int] | None = (
                st_after.st_ino,
                st_after.st_mtime_ns,
                st_after.st_size,
            )
        except FileNotFoundError:
            sig_after = None
        except OSError:
            sig_after = (-1, -1, -1)
        if sig_after != (-1, -1, -1):
            with self._cache_lock:
                self._settings_cache = (sig_after, _clone_json(merged))
        return merged

    def update_settings(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically apply a settings patch without lost updates, validating timezone."""
        if "timezone" in patch:
            validate_timezone(str(patch["timezone"]))

        def _apply(current: dict[str, Any]) -> dict[str, Any]:
            merged = self.config.default_settings()
            merged.update(current)
            merged.update(patch)
            if "backup" in patch:
                from telegram_bridge.config import (
                    DEFAULT_BACKUP_TIMEZONE,
                    normalize_backup_settings,
                )

                raw_cur_backup = current.get("backup")
                cur_backup = dict(raw_cur_backup) if isinstance(raw_cur_backup, Mapping) else {}
                raw_patch_backup = patch.get("backup")
                patch_backup = (
                    dict(raw_patch_backup) if isinstance(raw_patch_backup, Mapping) else {}
                )
                if "timezone" in patch_backup and "timezone_source" not in patch_backup:
                    patch_backup["timezone_source"] = "user_set"
                fb_tz = str(
                    merged.get("timezone")
                    or merged.get("detected_timezone")
                    or self.config.timezone
                    or DEFAULT_BACKUP_TIMEZONE
                )
                fb_src = (
                    "user_set"
                    if (patch.get("timezone") or current.get("timezone"))
                    else (
                        "detected"
                        if (merged.get("detected_timezone") or self.config.timezone)
                        else "fallback"
                    )
                )
                merged["backup"] = normalize_backup_settings(
                    {**cur_backup, **patch_backup},
                    fallback_tz=fb_tz,
                    fallback_source=fb_src,
                )
            elif "timezone" in patch and isinstance(merged.get("backup"), Mapping):
                from telegram_bridge.config import normalize_backup_settings

                new_tz = str(patch["timezone"])
                merged["backup"] = normalize_backup_settings(
                    {**merged["backup"], "timezone": new_tz, "timezone_source": "user_set"},
                    fallback_tz=new_tz,
                    fallback_source="user_set",
                )
            if "max_wakes_per_day" in patch:
                merged["max_wakes_per_day_explicit"] = True
            return merged

        return self.update_dict(self.paths.settings, _apply)

    def update_backup_settings(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically merge and normalize a patch under `settings.backup`."""
        from telegram_bridge.config import (
            DEFAULT_BACKUP_TIMEZONE,
            normalize_backup_settings,
        )

        result_box: list[dict[str, Any]] = [{}]

        def _apply(current: dict[str, Any]) -> dict[str, Any]:
            merged = self.config.default_settings()
            merged.update(current)
            cur_raw = current.get("backup")
            cur_backup = dict(cur_raw) if isinstance(cur_raw, Mapping) else {}
            patch_dict = dict(patch)
            if "timezone" in patch_dict and "timezone_source" not in patch_dict:
                patch_dict["timezone_source"] = "user_set"
            fallback_tz = str(
                patch_dict.get("timezone")
                or cur_backup.get("timezone")
                or merged.get("timezone")
                or merged.get("detected_timezone")
                or self.config.timezone
                or DEFAULT_BACKUP_TIMEZONE
            )
            fallback_source = str(
                patch_dict.get("timezone_source")
                or cur_backup.get("timezone_source")
                or (
                    "user_set"
                    if current.get("timezone")
                    else (
                        "detected"
                        if (merged.get("detected_timezone") or self.config.timezone)
                        else "fallback"
                    )
                )
            )
            updated_backup = normalize_backup_settings(
                {**cur_backup, **patch_dict},
                fallback_tz=fallback_tz,
                fallback_source=fallback_source,
            )
            merged["backup"] = updated_backup
            result_box[0] = dict(updated_backup)
            return merged

        self.update_dict(self.paths.settings, _apply)
        return result_box[0]

    def set_voice_reply_mode(
        self, mode: str | None, *, chat_id: int | str | None = None
    ) -> dict[str, Any]:
        """Atomically update default or per-chat voice reply mode in settings.json."""
        from telegram_bridge.config import (
            DEFAULT_VOICE_REPLY_MODE,
            normalize_voice_reply_mode,
        )

        owner_key = str(self.config.owner_id)
        is_owner_default = chat_id is None or str(chat_id) == owner_key

        def _apply(current: dict[str, Any]) -> dict[str, Any]:
            merged = self.config.default_settings()
            merged.update(current)
            raw_chats = merged.get("voice_reply_chats")
            chats: dict[str, str] = (
                {str(k): str(v) for k, v in raw_chats.items()}
                if isinstance(raw_chats, dict)
                else {}
            )
            if is_owner_default:
                merged["voice_reply_mode"] = (
                    normalize_voice_reply_mode(mode)
                    if mode is not None
                    else DEFAULT_VOICE_REPLY_MODE
                )
                chats.pop(owner_key, None)
            else:
                target_key = str(chat_id)
                if mode is None:
                    chats.pop(target_key, None)
                else:
                    chats[target_key] = normalize_voice_reply_mode(mode)
            merged["voice_reply_chats"] = chats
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

    def _is_owner_chat_id(self, chat_id: int | str) -> bool:
        if not self.config.is_owner_configured:
            return False
        try:
            return not isinstance(chat_id, bool) and int(chat_id) == self.config.owner_id
        except (TypeError, ValueError):
            return False

    def _read_allowed_groups_unlocked(self) -> dict[str, dict[str, Any]]:
        path = self.paths.allowed_chats
        if not path.exists():
            return {}
        try:
            with open(path, encoding="utf-8") as handle:
                raw: Any = json.load(handle)
        except (OSError, json.JSONDecodeError, ValueError):
            self._quarantine_corrupt(path, reason="decode_error")
            return {}
        # Legacy v1.5.0 plain list or schema-wrapped list fails closed without quarantine.
        if isinstance(raw, list):
            return {}
        if isinstance(raw, dict) and isinstance(raw.get(_DATA_KEY), list):
            ver = raw.get(_SCHEMA_KEY)
            if isinstance(ver, int) and not isinstance(ver, bool) and ver > STATE_SCHEMA_VERSION:
                raise FutureSchemaError(
                    f"{path.name} uses schema v{ver} > supported v{STATE_SCHEMA_VERSION}"
                )
            return {}
        ok, payload = self._unwrap_versioned_payload(path, raw, {})
        if not ok or not isinstance(payload, dict):
            self._quarantine_corrupt(path, reason="invalid_schema_or_type")
            return {}
        return {str(k): dict(v) for k, v in payload.items() if isinstance(v, dict)}

    def _read_allowed_groups(self) -> dict[str, dict[str, Any]]:
        self.ensure_dir()
        try:
            with file_lock(self._lock_for(self.paths.allowed_chats)):
                return self._read_allowed_groups_unlocked()
        except OSError:
            return {}

    def _update_allowed_groups(
        self,
        updater: Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]:
        self.ensure_dir()
        path = self.paths.allowed_chats
        with file_lock(self._lock_for(path)):
            current = self._read_allowed_groups_unlocked()
            updated = updater(current)
            envelope = {_SCHEMA_KEY: STATE_SCHEMA_VERSION, _DATA_KEY: updated}
            self.atomic_write_text(path, json.dumps(envelope, ensure_ascii=False))
            return updated

    @staticmethod
    def _prune_allowed_groups_map(cur: Mapping[str, Any], now: float) -> dict[str, dict[str, Any]]:
        live: dict[str, dict[str, Any]] = {}
        for k, v in cur.items():
            if not isinstance(v, dict):
                continue
            exp = v.get("expires_at")
            if isinstance(exp, (int, float)) and not isinstance(exp, bool) and float(exp) > now:
                live[str(k)] = dict(v)
        return live

    def is_chat_allowed(self, chat_id: int | str, *, now: float | None = None) -> bool:
        """Return True ONLY for configured OWNER_ID (>0) or an unexpired owner-invoked group."""
        if self._is_owner_chat_id(chat_id):
            return True
        if not self.config.is_owner_configured:
            return False
        current_ts = float(now) if now is not None else time.time()
        groups = self._read_allowed_groups()
        rec = groups.get(str(chat_id))
        if not isinstance(rec, dict):
            return False
        exp = rec.get("expires_at")
        return (
            isinstance(exp, (int, float)) and not isinstance(exp, bool) and float(exp) > current_ts
        )

    @staticmethod
    def _group_record_allows_reply(
        rec: Mapping[str, Any], reply_to_message_id: int, current_ts: float
    ) -> bool:
        exp = rec.get("expires_at")
        if not (
            isinstance(exp, (int, float)) and not isinstance(exp, bool) and float(exp) > current_ts
        ):
            return False
        if str(rec.get("scope") or "group_reply") != "group_reply":
            return False
        id_expiries = rec.get("invoked_message_expiries")
        if isinstance(id_expiries, Mapping):
            mid_exp = id_expiries.get(str(reply_to_message_id))
            return (
                isinstance(mid_exp, (int, float))
                and not isinstance(mid_exp, bool)
                and float(mid_exp) > current_ts
            )
        invoked = rec.get("invoked_message_ids")
        if not isinstance(invoked, list):
            return False
        return any(
            isinstance(mid, int) and not isinstance(mid, bool) and mid == reply_to_message_id
            for mid in invoked
        )

    def is_group_reply_allowed(
        self,
        chat_id: int | str,
        reply_to_message_id: int | None,
        *,
        now: float | None = None,
    ) -> bool:
        """Return True for owner private chat or a group reply bound to an active invocation."""
        if self._is_owner_chat_id(chat_id):
            return True
        if not self.config.is_owner_configured:
            return False
        if (
            not isinstance(reply_to_message_id, int)
            or isinstance(reply_to_message_id, bool)
            or reply_to_message_id <= 0
        ):
            return False
        current_ts = float(now) if now is not None else time.time()
        groups = self._read_allowed_groups()
        rec = groups.get(str(chat_id))
        if not isinstance(rec, dict):
            return False
        return self._group_record_allows_reply(rec, reply_to_message_id, current_ts)

    def verify_outbound_chat(
        self,
        chat_id: int | str | None,
        *,
        from_chat_id: int | str | None = None,
        has_chat_id: bool = False,
        has_from_chat_id: bool = False,
        require_group_reply_to: int | None = None,
        check_group_reply: bool = False,
        owner_only_ephemeral: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Atomically validate chat_id, from_chat_id, expiry, revocation, and group reply binding.

        Returns `(True, "")` when permitted, or `(False, reason)` where `reason` is one of
        `"chat_id"`, `"from_chat_id"`, or `"group_reply_unbound"`.
        """
        if not self.config.is_owner_configured:
            if has_chat_id:
                return False, "chat_id"
            if has_from_chat_id:
                return False, "from_chat_id"
            return True, ""

        chat_is_owner = has_chat_id and chat_id is not None and self._is_owner_chat_id(chat_id)
        from_is_owner = (
            has_from_chat_id and from_chat_id is not None and self._is_owner_chat_id(from_chat_id)
        )
        need_lock = (
            (has_chat_id and not chat_is_owner)
            or (has_from_chat_id and not from_is_owner)
            or (
                check_group_reply and has_chat_id and not chat_is_owner and not owner_only_ephemeral
            )
        )
        if not need_lock:
            return True, ""

        self.ensure_dir()
        try:
            with file_lock(self._lock_for(self.paths.allowed_chats)):
                current_ts = float(now) if now is not None else time.time()
                groups = self._read_allowed_groups_unlocked()
                if has_chat_id and not chat_is_owner:
                    rec = groups.get(str(chat_id))
                    exp = rec.get("expires_at") if isinstance(rec, dict) else None
                    if not (
                        isinstance(exp, (int, float))
                        and not isinstance(exp, bool)
                        and float(exp) > current_ts
                    ):
                        return False, "chat_id"
                if has_from_chat_id and not from_is_owner:
                    frec = groups.get(str(from_chat_id))
                    fexp = frec.get("expires_at") if isinstance(frec, dict) else None
                    if not (
                        isinstance(fexp, (int, float))
                        and not isinstance(fexp, bool)
                        and float(fexp) > current_ts
                    ):
                        return False, "from_chat_id"
                if (
                    check_group_reply
                    and has_chat_id
                    and not chat_is_owner
                    and not owner_only_ephemeral
                ):
                    if (
                        not isinstance(require_group_reply_to, int)
                        or isinstance(require_group_reply_to, bool)
                        or require_group_reply_to <= 0
                    ):
                        return False, "group_reply_unbound"
                    grec = groups.get(str(chat_id))
                    if not isinstance(grec, dict) or not self._group_record_allows_reply(
                        grec, require_group_reply_to, current_ts
                    ):
                        return False, "group_reply_unbound"
                return True, ""
        except OSError:
            if has_chat_id and not chat_is_owner:
                return False, "chat_id"
            if has_from_chat_id and not from_is_owner:
                return False, "from_chat_id"
            return False, "group_reply_unbound"

    def allow_chat(
        self,
        chat_id: int | str,
        *,
        message_id: int | None = None,
        title: str = "",
        scope: str = "group_reply",
        ttl_s: float | None = None,
        refresh_expiry: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Grant or refresh an expiring, invocation-bound group allowance under lock."""
        if self._is_owner_chat_id(chat_id):
            return {}
        target = str(chat_id)
        raw_ttl = self.config.timing.group_allowance_ttl_s if ttl_s is None else ttl_s
        eff_ttl = max(60.0, min(3600.0, float(raw_ttl)))
        clean_title = "".join(ch for ch in str(title or "") if ch.isprintable()).strip()[:64]
        clean_scope = str(scope or "group_reply").strip()[:32] or "group_reply"
        valid_mid = (
            message_id
            if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0
            else None
        )
        entry_out: list[dict[str, Any]] = [{}]

        def _add(current: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            current_ts = float(now) if now is not None else time.time()
            live = self._prune_allowed_groups_map(current, current_ts)
            prev = live.get(target) or {}
            prev_exp = float(prev.get("expires_at") or 0.0) if prev else 0.0

            # Build per-ID expiry map, migrating legacy invoked_message_ids entries.
            id_expiries: dict[str, float] = {}
            prev_map = prev.get("invoked_message_expiries")
            if isinstance(prev_map, Mapping):
                for k, v in prev_map.items():
                    if (
                        str(k).isdigit()
                        and isinstance(v, (int, float))
                        and not isinstance(v, bool)
                        and float(v) > current_ts
                    ):
                        id_expiries[str(int(k))] = float(v)
            prev_ids = prev.get("invoked_message_ids")
            if isinstance(prev_ids, list) and prev_exp > current_ts:
                for mid in prev_ids:
                    if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
                        id_expiries.setdefault(str(mid), prev_exp)

            already_invoked = valid_mid is not None and str(valid_mid) in id_expiries
            if prev_exp > current_ts and (not refresh_expiry or already_invoked):
                expires_at = prev_exp
            else:
                expires_at = max(prev_exp, current_ts + eff_ttl)

            last_mid = prev.get("last_message_id")
            if valid_mid is not None:
                # Never extend an already-recorded message's expiry on replay/edit.
                if str(valid_mid) not in id_expiries or (refresh_expiry and prev_exp <= current_ts):
                    id_expiries[str(valid_mid)] = expires_at
                last_mid = valid_mid

            # Retain all active unexpired IDs (safety cap 500; prune oldest expiry if exceeded).
            if len(id_expiries) > 500:
                ordered = sorted(id_expiries.items(), key=lambda pair: (pair[1], int(pair[0])))
                id_expiries = dict(ordered[-500:])
            invoked = sorted(int(k) for k in id_expiries)
            rec: dict[str, Any] = {
                "granted_at": float(prev.get("granted_at") or current_ts)
                if prev_exp > current_ts and not refresh_expiry
                else current_ts,
                "expires_at": expires_at,
                "scope": clean_scope,
                "invoked_message_ids": invoked,
                "invoked_message_expiries": id_expiries,
                "last_message_id": last_mid,
                "title": clean_title or str(prev.get("title") or ""),
            }
            live[target] = rec
            entry_out[0] = dict(rec)
            return live

        self._update_allowed_groups(_add)
        log_event(
            _LOGGER,
            logging.INFO,
            "group_allowance_granted",
            chat_id=target,
            scope=clean_scope,
            expires_at=round(float(entry_out[0].get("expires_at") or 0.0), 1),
        )
        return entry_out[0]

    def list_allowed_groups(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Return all active (non-expired) group allowances."""
        current_ts = float(now) if now is not None else time.time()
        return self._prune_allowed_groups_map(self._read_allowed_groups(), current_ts)

    def revoke_chat(self, chat_id: int | str) -> bool:
        """Revoke one group's outbound allowance immediately."""
        target = str(chat_id)
        removed = [False]

        def _drop(current: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            if target not in current:
                return current
            removed[0] = True
            return {k: v for k, v in current.items() if k != target}

        self._update_allowed_groups(_drop)
        if removed[0]:
            log_event(_LOGGER, logging.INFO, "group_allowance_revoked", chat_id=target)
        return removed[0]

    def revoke_all_groups(self, now: float | None = None) -> int:
        """Revoke all active group outbound allowances immediately."""
        count = [0]

        def _clear(current: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            current_ts = float(now) if now is not None else time.time()
            count[0] = len(self._prune_allowed_groups_map(current, current_ts))
            return {}

        self._update_allowed_groups(_clear)
        if count[0]:
            log_event(_LOGGER, logging.INFO, "group_allowance_revoked", count=count[0])
        return count[0]

    def read_offset(self) -> int:
        """Read the persisted getUpdates offset; return 0 only if the file is missing."""
        try:
            raw = self.paths.offset.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        except OSError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=self.paths.offset.name,
                error=str(exc),
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            raise StateError(f"Failed to read offset file {self.paths.offset.name}: {exc}") from exc
        if not raw:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=self.paths.offset.name,
                reason="empty_offset",
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            raise StateError(f"Corrupt offset file {self.paths.offset.name}: empty")
        try:
            value = int(raw)
        except ValueError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=self.paths.offset.name,
                reason="invalid_int",
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            raise StateError(f"Corrupt offset file {self.paths.offset.name}: {raw[:32]!r}") from exc
        if value < 0:
            log_event(
                _LOGGER,
                logging.ERROR,
                "state_read_failed",
                path=self.paths.offset.name,
                reason="negative_offset",
                error_class=ErrorClass.STATE_CORRUPTION.value,
            )
            raise StateError(f"Corrupt offset file {self.paths.offset.name}: negative value")
        return value

    def write_offset(self, value: int) -> None:
        """Atomically persist the next getUpdates offset."""
        with file_lock(self._lock_for(self.paths.offset)):
            self.atomic_write_text(self.paths.offset, str(int(value)))

    def mark_updates_processed(self, update_ids: Sequence[int], now: float | None = None) -> int:
        """Record a batch of `update_id` values in one atomic update; returns new count."""
        unique_keys = list(dict.fromkeys(str(int(uid)) for uid in update_ids))
        if not unique_keys:
            return 0
        current_ts = now if now is not None else time.time()
        cap = max(10, self.config.limits.processed_updates_max)
        recorded = [0]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, float] = {
                str(k): float(v)
                for k, v in cur.items()
                if isinstance(v, (int, float)) and (current_ts - float(v)) < _IDEMPOTENCY_TTL_S
            }
            added = 0
            for key in unique_keys:
                if key not in live:
                    live[key] = current_ts
                    added += 1
            if added == 0 and len(live) == len(cur):
                return cur
            recorded[0] = added
            if len(live) > cap:
                ordered = sorted(live.items(), key=lambda pair: pair[1])
                live = dict(ordered[-cap:])
            return dict(live)

        self.update_dict(self.paths.processed_updates, _apply)
        return recorded[0]

    def mark_update_processed(self, update_id: int, now: float | None = None) -> bool:
        """Record `update_id` idempotently; returns False if already processed."""
        return self.mark_updates_processed([update_id], now=now) > 0

    def is_update_processed(self, update_id: int, now: float | None = None) -> bool:
        """Return True if `update_id` was already processed within the idempotency window."""
        current_ts = now if now is not None else time.time()
        data = self.read_dict(self.paths.processed_updates)
        ts = data.get(str(int(update_id)))
        return isinstance(ts, (int, float)) and (current_ts - float(ts)) < _IDEMPOTENCY_TTL_S

    def read_dispatch_attempts(self) -> dict[str, Any]:
        """Return persisted per-update dispatch failure counters."""
        return self.read_dict(self.paths.dispatch_attempts)

    def record_dispatch_failure(
        self,
        update_id: int,
        error_class: str,
        now: float | None = None,
    ) -> int:
        """Atomically increment the dispatch failure counter for `update_id` and return count."""
        current_ts = now if now is not None else time.time()
        key = str(int(update_id))
        cap = max(50, self.config.limits.processed_updates_max)
        new_count = [1]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, dict[str, Any]] = {}
            for k, v in cur.items():
                if not isinstance(v, dict):
                    continue
                last_ts = v.get("last_ts")
                if isinstance(last_ts, (int, float)) and (current_ts - float(last_ts)) < (
                    _IDEMPOTENCY_TTL_S
                ):
                    live[str(k)] = dict(v)
            existing = live.get(key)
            prev_raw = existing.get("count") if isinstance(existing, dict) else 0
            prev = prev_raw if isinstance(prev_raw, int) and not isinstance(prev_raw, bool) else 0
            first_ts = (
                float(existing["first_ts"])
                if isinstance(existing, dict) and isinstance(existing.get("first_ts"), (int, float))
                else current_ts
            )
            count = max(0, prev) + 1
            new_count[0] = count
            live[key] = {
                "count": count,
                "first_ts": first_ts,
                "last_ts": current_ts,
                "last_error_class": str(error_class or ErrorClass.UNKNOWN.value),
            }
            if len(live) > cap:
                ordered = sorted(live.items(), key=lambda pair: float(pair[1].get("last_ts", 0.0)))
                live = dict(ordered[-cap:])
            return dict(live)

        self.update_dict(self.paths.dispatch_attempts, _apply)
        return new_count[0]

    def clear_dispatch_attempts_batch(self, update_ids: Sequence[int]) -> None:
        """Clear dispatch failure counters for multiple `update_id` values in at most one write."""
        keys = {str(int(uid)) for uid in update_ids}
        if not keys:
            return
        cur = self.read_dict(self.paths.dispatch_attempts)
        if not any(k in cur for k in keys):
            return

        def _apply(current: dict[str, Any]) -> dict[str, Any]:
            if not any(k in current for k in keys):
                return current
            return {k: v for k, v in current.items() if k not in keys}

        self.update_dict(self.paths.dispatch_attempts, _apply)

    def clear_dispatch_attempts(self, update_id: int) -> None:
        """Atomically clear the dispatch failure counter for `update_id` if present."""
        self.clear_dispatch_attempts_batch([update_id])

    def _prune_dead_letter_map(
        self,
        cur: dict[str, Any],
        *,
        max_items: int,
        max_age_s: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Prune dead-letter records by age and count (dropping replayed entries first)."""
        items: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in cur.items() if isinstance(v, dict)
        }
        changed = len(items) != len(cur)
        if max_age_s is not None:
            current_ts = float(now) if now is not None else time.time()
            cutoff = current_ts - max(0.0, float(max_age_s))
            kept: dict[str, dict[str, Any]] = {}
            for k, rec in items.items():
                dl_ts = rec.get("dead_lettered_at")
                if isinstance(dl_ts, (int, float)) and float(dl_ts) < cutoff:
                    changed = True
                    continue
                kept[k] = rec
            items = kept
        if len(items) > max_items:
            # Prefer dropping replayed entries oldest-first, then remaining oldest-first.
            ordered = sorted(
                items.items(),
                key=lambda pair: (
                    0 if pair[1].get("replayed") else 1,
                    float(pair[1].get("dead_lettered_at") or 0.0),
                ),
            )
            drop_n = len(items) - max_items
            drop_keys = {k for k, _ in ordered[:drop_n]}
            items = {k: v for k, v in items.items() if k not in drop_keys}
            changed = True
        return items if changed else cur

    def record_dead_letter(
        self,
        update_id: int,
        update: Mapping[str, Any],
        *,
        attempts: int,
        error_class: str,
        error: str,
        now: float | None = None,
    ) -> bool:
        """Atomically persist a scrubbed poison update once. Returns True only on first insert."""
        current_ts = now if now is not None else time.time()
        key = str(int(update_id))
        inserted = [False]
        scrubbed_update = scrub_value(dict(update))
        scrubbed_error = scrub_secrets(error)[:300]
        max_items = max(1, int(self.config.limits.dead_letter_max_items))

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if key in cur and isinstance(cur[key], dict):
                return cur
            inserted[0] = True
            updated: dict[str, Any] = {
                **cur,
                key: {
                    "update_id": int(update_id),
                    "attempts": int(attempts),
                    "error_class": str(error_class or ErrorClass.UNKNOWN.value),
                    "error": scrubbed_error,
                    "dead_lettered_at": current_ts,
                    "alerted": True,
                    "replayed": False,
                    "replaying": False,
                    "update": scrubbed_update,
                },
            }
            return self._prune_dead_letter_map(updated, max_items=max_items)

        self.update_dict(self.paths.dead_letter, _apply)
        return inserted[0]

    def is_update_dead_lettered(self, update_id: int) -> bool:
        """Return True if `update_id` has been dead-lettered (replayed or not)."""
        data = self.read_dict(self.paths.dead_letter)
        return isinstance(data.get(str(int(update_id))), dict)

    def dead_letter_count(self, *, include_replayed: bool = False) -> int:
        """Return count of stored dead-lettered updates (unresolved only by default)."""
        data = self.read_dict(self.paths.dead_letter)
        count = 0
        for rec in data.values():
            if not isinstance(rec, dict):
                continue
            if include_replayed or not rec.get("replayed"):
                count += 1
        return count

    def list_dead_letters(self, *, include_replayed: bool = False) -> list[dict[str, Any]]:
        """Return content-free metadata summaries for dead-lettered updates."""
        data = self.read_dict(self.paths.dead_letter)
        items: list[dict[str, Any]] = []
        for k, rec in data.items():
            if not isinstance(rec, dict):
                continue
            if not include_replayed and rec.get("replayed"):
                continue
            raw_uid = rec.get("update_id")
            uid_val = (
                raw_uid
                if isinstance(raw_uid, int) and not isinstance(raw_uid, bool)
                else (int(k) if k.isdigit() else k)
            )
            items.append(
                {
                    "update_id": uid_val,
                    "attempts": rec.get("attempts"),
                    "error_class": rec.get("error_class"),
                    "error": scrub_secrets(str(rec.get("error") or ""))[:200],
                    "dead_lettered_at": rec.get("dead_lettered_at"),
                    "replayed": bool(rec.get("replayed")),
                    "replayed_at": rec.get("replayed_at"),
                    "last_replay_error_class": rec.get("last_replay_error_class"),
                }
            )
        return sorted(items, key=lambda r: float(r.get("dead_lettered_at") or 0.0))

    def _is_dlq_claim_stale(
        self, rec: Mapping[str, Any], *, now: float, lease_s: float, force_all: bool = False
    ) -> bool:
        if not rec.get("replaying"):
            return False
        if force_all:
            return True
        since = rec.get("replaying_since")
        if not isinstance(since, (int, float)):
            # Legacy v1.5.0 claim without lease timestamp: treat as stale so recovery isn't stuck.
            return True
        if (now - float(since)) >= lease_s:
            return True
        pid = rec.get("replaying_pid")
        return isinstance(pid, int) and pid > 0 and pid != os.getpid() and self._pid_is_dead(pid)

    def reclaim_stale_dead_letter_claims(
        self,
        *,
        now: float | None = None,
        lease_s: float | None = None,
        force_all: bool = False,
    ) -> int:
        """Reclaim stuck `replaying=True` dead-letter claims after crashes or lease expiry."""
        current_ts = now if now is not None else time.time()
        eff_lease = lease_s if lease_s is not None else self.config.timing.dlq_replay_lease_s
        reclaimed_ids: list[str] = []

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            changed = False
            out = dict(cur)
            for k, rec in cur.items():
                if not isinstance(rec, dict) or rec.get("replayed"):
                    continue
                if self._is_dlq_claim_stale(
                    rec, now=current_ts, lease_s=eff_lease, force_all=force_all
                ):
                    updated = {**rec, "replaying": False}
                    updated.pop("replaying_since", None)
                    updated.pop("replaying_pid", None)
                    out[k] = updated
                    reclaimed_ids.append(str(k))
                    changed = True
            return out if changed else cur

        if not self.paths.dead_letter.exists():
            return 0
        self.update_dict(self.paths.dead_letter, _apply)
        for uid_key in reclaimed_ids:
            log_event(_LOGGER, logging.WARNING, "dlq_claim_reclaimed", update_id=uid_key)
        return len(reclaimed_ids)

    def claim_dead_letter_replay(
        self,
        update_id: int,
        *,
        now: float | None = None,
        lease_s: float | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim a dead-letter entry for replay, reclaiming stale/dead claims."""
        current_ts = now if now is not None else time.time()
        eff_lease = lease_s if lease_s is not None else self.config.timing.dlq_replay_lease_s
        key = str(int(update_id))
        status: list[str] = ["missing"]
        claimed: list[dict[str, Any] | None] = [None]
        reclaimed = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(key)
            if not isinstance(rec, dict):
                status[0] = "missing"
                return cur
            if rec.get("replayed"):
                status[0] = "replayed"
                return cur
            if rec.get("replaying"):
                if not self._is_dlq_claim_stale(rec, now=current_ts, lease_s=eff_lease):
                    status[0] = "in_progress"
                    return cur
                reclaimed[0] = True
            status[0] = "claimed"
            updated = {
                **rec,
                "replaying": True,
                "replaying_since": current_ts,
                "replaying_pid": os.getpid(),
            }
            claimed[0] = dict(updated)
            return {**cur, key: updated}

        self.update_dict(self.paths.dead_letter, _apply)
        if reclaimed[0]:
            log_event(_LOGGER, logging.WARNING, "dlq_claim_reclaimed", update_id=update_id)
        return status[0], claimed[0]

    def finish_dead_letter_replay(
        self,
        update_id: int,
        *,
        ok: bool,
        error_class: str = "",
        error: str = "",
        now: float | None = None,
    ) -> None:
        """Atomically finalize a dead-letter replay attempt."""
        current_ts = now if now is not None else time.time()
        key = str(int(update_id))

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(key)
            if not isinstance(rec, dict):
                return cur
            updated = {**rec, "replaying": False}
            updated.pop("replaying_since", None)
            updated.pop("replaying_pid", None)
            if ok:
                updated["replayed"] = True
                updated["replayed_at"] = current_ts
                updated.pop("update", None)
                updated["payload_stripped"] = True
                updated.pop("last_replay_error_class", None)
                updated.pop("last_replay_error", None)
            else:
                updated["last_replay_error_class"] = str(error_class or ErrorClass.UNKNOWN.value)
                updated["last_replay_error"] = scrub_secrets(error)[:300]
            return {**cur, key: updated}

        self.update_dict(self.paths.dead_letter, _apply)

    def claim_sent_idempotency(
        self,
        key: str,
        *,
        text_hash: str,
        now: float | None = None,
        lease_s: float | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically claim `idempotency_key` before sending to prevent duplicate delivery."""
        if not key:
            return "claimed", None
        current_ts = now if now is not None else time.time()
        eff_lease = lease_s if lease_s is not None else self.config.timing.send_claim_lease_s
        cap = max(10, self.config.limits.sent_idempotency_max)
        status: list[str] = ["claimed"]
        prior: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, dict[str, Any]] = {
                str(k): dict(v)
                for k, v in cur.items()
                if isinstance(v, dict)
                and isinstance(v.get("ts"), (int, float))
                and (current_ts - float(v["ts"])) < _IDEMPOTENCY_TTL_S
            }
            existing = live.get(key)
            if isinstance(existing, dict):
                if existing.get("completed"):
                    status[0] = "completed"
                    prior[0] = dict(existing)
                    return dict(live)
                if existing.get("in_flight"):
                    since = existing.get("in_flight_since")
                    if isinstance(since, (int, float)) and (current_ts - float(since)) < eff_lease:
                        status[0] = "in_flight"
                        prior[0] = dict(existing)
                        return dict(live)
                # Preserve resumable chunk progress only when text_hash matches (or legacy unset).
                prev_hash = existing.get("text_hash")
                if prev_hash in (None, text_hash):
                    prior[0] = dict(existing)
                    prev_sent = int(existing.get("chunks_sent") or 0)
                    prev_total = int(existing.get("total_chunks") or 0)
                    prev_result = existing.get("last_result")
                else:
                    prior[0] = None
                    prev_sent = 0
                    prev_total = 0
                    prev_result = None
            else:
                prev_sent = 0
                prev_total = 0
                prev_result = None

            status[0] = "claimed"
            entry: dict[str, Any] = {
                "ts": current_ts,
                "chunks_sent": prev_sent,
                "total_chunks": prev_total,
                "completed": False,
                "in_flight": True,
                "in_flight_since": current_ts,
                "in_flight_pid": os.getpid(),
                "text_hash": text_hash,
            }
            if isinstance(prev_result, Mapping):
                entry["last_result"] = dict(prev_result)
            live[key] = entry
            if len(live) > cap:
                ordered = sorted(live.items(), key=lambda pair: float(pair[1].get("ts", 0.0)))
                live = dict(ordered[-cap:])
            return dict(live)

        self.update_dict(self.paths.sent_idempotency, _apply)
        return status[0], prior[0]

    def release_sent_idempotency(self, key: str) -> None:
        """Release an in-flight claim after an explicit non-delivered error or cancel."""
        if not key:
            return

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(key)
            if not isinstance(rec, dict) or rec.get("completed"):
                return cur
            out = dict(cur)
            if int(rec.get("chunks_sent") or 0) > 0:
                updated = {**rec, "in_flight": False}
                updated.pop("in_flight_since", None)
                updated.pop("in_flight_pid", None)
                out[key] = updated
            else:
                out.pop(key, None)
            return out

        self.update_dict(self.paths.sent_idempotency, _apply)

    def record_sent_idempotency(
        self,
        key: str,
        *,
        chunks_sent: int,
        total_chunks: int,
        last_result: Mapping[str, Any],
        text_hash: str | None = None,
        in_flight: bool = False,
        now: float | None = None,
    ) -> None:
        """Atomically record progress/completion of a send keyed by `idempotency_key`."""
        if not key:
            return
        current_ts = now if now is not None else time.time()
        cap = max(10, self.config.limits.sent_idempotency_max)
        completed = chunks_sent >= total_chunks

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, dict[str, Any]] = {
                str(k): dict(v)
                for k, v in cur.items()
                if isinstance(v, dict)
                and isinstance(v.get("ts"), (int, float))
                and (current_ts - float(v["ts"])) < _IDEMPOTENCY_TTL_S
            }
            existing: dict[str, Any] = live.get(key) or {}
            entry: dict[str, Any] = {
                "ts": current_ts,
                "chunks_sent": int(chunks_sent),
                "total_chunks": int(total_chunks),
                "completed": completed,
                "in_flight": False if completed else bool(in_flight),
                "last_result": dict(last_result),
            }
            resolved_hash = text_hash if text_hash is not None else existing.get("text_hash")
            if isinstance(resolved_hash, str) and resolved_hash:
                entry["text_hash"] = resolved_hash
            if entry["in_flight"]:
                entry["in_flight_since"] = current_ts
                entry["in_flight_pid"] = os.getpid()
            live[key] = entry
            if len(live) > cap:
                ordered = sorted(live.items(), key=lambda pair: float(pair[1].get("ts", 0.0)))
                live = dict(ordered[-cap:])
            return dict(live)

        self.update_dict(self.paths.sent_idempotency, _apply)

    def get_dispatch_journal_entry(
        self, update_id: int, now: float | None = None
    ) -> list[dict[str, Any]] | None:
        """Return journaled dispatched inbox items for `update_id` if unexpired."""
        current_ts = now if now is not None else time.time()
        data = self.read_dict(self.paths.dispatch_journal)
        rec = data.get(str(int(update_id)))
        if not isinstance(rec, dict):
            return None
        ts = rec.get("ts")
        if not isinstance(ts, (int, float)) or (current_ts - float(ts)) >= _IDEMPOTENCY_TTL_S:
            return None
        raw_items = rec.get("items")
        if not isinstance(raw_items, list):
            return None
        return [dict(item) for item in raw_items if isinstance(item, dict)]

    def record_dispatch_journal(
        self,
        update_id: int,
        items: Sequence[Mapping[str, Any]],
        now: float | None = None,
    ) -> None:
        """Durably persist dispatched items for `update_id` before queueing."""
        current_ts = now if now is not None else time.time()
        key = str(int(update_id))
        serialized_items = [dict(item) for item in items]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, Any] = {
                str(k): dict(v)
                for k, v in cur.items()
                if isinstance(v, dict)
                and isinstance(v.get("ts"), (int, float))
                and (current_ts - float(v["ts"])) < _IDEMPOTENCY_TTL_S
            }
            live[key] = {"ts": current_ts, "items": serialized_items}
            return live

        self.update_dict(self.paths.dispatch_journal, _apply)

    def clear_dispatch_journal(self, update_ids: Sequence[int]) -> None:
        """Remove journal entries for updates that have been queued and marked processed."""
        if not update_ids:
            return
        targets = {str(int(uid)) for uid in update_ids}

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if not targets.intersection(cur.keys()):
                return cur
            return {k: v for k, v in cur.items() if k not in targets}

        self.update_dict(self.paths.dispatch_journal, _apply)

    def spool_pending_updates(
        self, updates: Sequence[Mapping[str, Any]], now: float | None = None
    ) -> None:
        """Durably spool fetched Telegram updates before advancing getUpdates offset."""
        if not updates:
            return
        current_ts = now if now is not None else time.time()

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            for upd in updates:
                if not isinstance(upd, Mapping):
                    continue
                raw_uid = upd.get("update_id")
                if isinstance(raw_uid, int) and not isinstance(raw_uid, bool):
                    out[str(raw_uid)] = {"ts": current_ts, "update": dict(upd)}
            return out

        self.update_dict(self.paths.pending_updates, _apply)

    def load_pending_updates(self) -> list[dict[str, Any]]:
        """Return spooled un-dispatched Telegram updates sorted ascending by update_id."""
        data = self.read_dict(self.paths.pending_updates)
        rows: list[tuple[int, dict[str, Any]]] = []
        for k, rec in data.items():
            if not isinstance(rec, dict):
                continue
            upd = rec.get("update")
            if not isinstance(upd, dict):
                continue
            raw_uid = upd.get("update_id")
            if isinstance(raw_uid, int) and not isinstance(raw_uid, bool):
                uid = raw_uid
            elif str(k).isdigit():
                uid = int(k)
            else:
                continue
            rows.append((uid, dict(upd)))
        rows.sort(key=lambda pair: pair[0])
        return [upd for _uid, upd in rows]

    def remove_pending_updates(self, update_ids: Sequence[int]) -> None:
        """Remove finished update IDs from the durable dispatch spool."""
        if not update_ids:
            return
        targets = {str(int(uid)) for uid in update_ids}

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if not targets.intersection(cur.keys()):
                return cur
            return {k: v for k, v in cur.items() if k not in targets}

        self.update_dict(self.paths.pending_updates, _apply)

    def record_pending_voice(
        self, job_key: str, job: Mapping[str, Any], now: float | None = None
    ) -> bool:
        """Idempotently persist a pending async voice download job. Returns True if newly added."""
        if not job_key:
            return False
        current_ts = now if now is not None else time.time()
        inserted = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if job_key in cur and isinstance(cur[job_key], dict):
                return cur
            inserted[0] = True
            return {**cur, job_key: {**dict(job), "ts": current_ts}}

        self.update_dict(self.paths.voice_pending, _apply)
        return inserted[0]

    def list_pending_voices(self) -> dict[str, dict[str, Any]]:
        """Load persisted pending async voice download jobs."""
        raw = self.read_dict(self.paths.voice_pending)
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}

    def remove_pending_voice(self, job_key: str) -> None:
        """Remove a completed async voice download job from disk."""
        if not job_key:
            return

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if job_key not in cur:
                return cur
            return {k: v for k, v in cur.items() if k != job_key}

        self.update_dict(self.paths.voice_pending, _apply)

    def save_pending_albums(self, groups: Mapping[str, Any]) -> None:
        """Persist buffered incomplete albums for crash recovery."""
        payload = {str(k): dict(v) for k, v in groups.items() if isinstance(v, Mapping)}
        self.update_dict(self.paths.albums_pending, lambda _cur: payload)

    def load_pending_albums(self) -> dict[str, dict[str, Any]]:
        """Load persisted buffered albums from disk."""
        raw = self.read_dict(self.paths.albums_pending)
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}

    def touch_heartbeat(self, path: Path, now: float | None = None) -> None:
        """Update a heartbeat timestamp file without fsync (using os.utime when second matches)."""
        ts_int = int(now if now is not None else time.time())
        key = os.path.abspath(str(path))
        if now is None and path.is_file():
            with self._cache_lock:
                same_sec = self._last_hb_sec.get(key) == ts_int
            if same_sec:
                try:
                    os.utime(path, None)
                    return
                except OSError:
                    pass
        self.atomic_write_text(path, str(ts_int), fsync=False)
        with self._cache_lock:
            self._last_hb_sec[key] = ts_int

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
        """Record active task keys in pending.json with bounded cap."""
        ts = now if now is not None else time.time()
        cap = max(1, self.config.limits.pending_max_items)
        evicted = 0

        def _add(current: dict[str, Any]) -> dict[str, Any]:
            nonlocal evicted
            out: dict[str, float] = {
                str(k): float(v) for k, v in current.items() if isinstance(v, (int, float))
            }
            for key in keys:
                out[key] = ts
            if len(out) > cap:
                evicted = len(out) - cap
                ordered = sorted(out.items(), key=lambda pair: pair[1])
                out = dict(ordered[-cap:])
            return dict(out)

        res = self.update_dict(self.paths.pending, _add)
        if evicted > 0:
            log_event(_LOGGER, logging.WARNING, "pending_cap_evicted", evicted=evicted, cap=cap)
        return res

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
        *,
        suppressed_count: int | None = None,
    ) -> None:
        """Record a dropped non-owner/unsupported update (IDs ONLY, never content)."""
        rec: dict[str, Any] = {
            "ts": time.time(),
            "update_id": update_id,
            "reason": reason,
            "from_id": from_id,
            "chat_id": chat_id,
        }
        if suppressed_count is not None:
            rec["suppressed_count"] = int(suppressed_count)
        self.append_jsonl_locked(self.paths.dropped, [rec], fsync=False)

    def record_thread(self, message_id: int, thread_id: int) -> None:
        """Record owner private-chat message -> topic thread mapping."""
        self.append_jsonl_locked(
            self.paths.threads,
            [{"ts": time.time(), "message_id": int(message_id), "thread": int(thread_id)}],
        )

    def record_topic(
        self,
        thread_id: int,
        chat_id: int | str,
        *,
        name: str = "",
        source: str = "service",
        created_at: float | None = None,
        status: str | None = None,
    ) -> None:
        """Record a created/updated private-chat topic in `topics.jsonl` atomically."""
        ts = float(created_at) if created_at is not None else time.time()
        entry: dict[str, Any] = {
            "ts": ts,
            "created_at": ts,
            "thread": int(thread_id),
            "chat_id": chat_id,
            "source": source,
        }
        if name:
            entry["name"] = name
        if status in ("open", "closed"):
            entry["status"] = status
        self.append_jsonl_locked(self.paths.topics, [entry])

    def list_topics(self, chat_id: int | str | None = None) -> list[dict[str, Any]]:
        """Fold `topics.jsonl` into per-topic metadata sorted open-first, newest-first."""
        target_chat = str(chat_id) if chat_id is not None else None
        folded: dict[tuple[str, int], dict[str, Any]] = {}
        for row in self.read_jsonl(self.paths.topics):
            raw_tid = row.get("thread")
            if not isinstance(raw_tid, int) or isinstance(raw_tid, bool) or raw_tid <= 0:
                continue
            row_cid = row.get("chat_id", self.config.owner_id)
            row_cid_str = str(row_cid)
            if target_chat is not None and row_cid_str != target_chat:
                continue
            raw_ts = row.get("ts")
            row_ts = float(raw_ts) if isinstance(raw_ts, (int, float)) else 0.0
            raw_created = row.get("created_at")
            created_ts = float(raw_created) if isinstance(raw_created, (int, float)) else row_ts
            key = (row_cid_str, raw_tid)
            existing = folded.get(key)
            if existing is None:
                existing = {
                    "thread": raw_tid,
                    "chat_id": row_cid,
                    "name": "",
                    "status": "open",
                    "source": str(row.get("source") or "service"),
                    "created_at": created_ts,
                    "updated_at": row_ts,
                }
                folded[key] = existing
            else:
                if created_ts > 0 and (
                    existing["created_at"] <= 0 or created_ts < existing["created_at"]
                ):
                    existing["created_at"] = created_ts
                if row_ts >= existing["updated_at"]:
                    existing["updated_at"] = row_ts
            name_val = str(row.get("name") or "").strip()
            if name_val:
                existing["name"] = name_val
            status_val = row.get("status")
            if status_val in ("open", "closed"):
                existing["status"] = status_val
            src_val = str(row.get("source") or "").strip()
            if src_val:
                existing["source"] = src_val

        return sorted(
            folded.values(),
            key=lambda item: (
                0 if item["status"] == "open" else 1,
                -float(item["updated_at"]),
                -int(item["thread"]),
            ),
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
        settings = self.get_settings()
        hist_days = normalize_retention_days(
            settings.get("history_retention_days"), DEFAULT_HISTORY_RETENTION_DAYS
        )
        arch_days = normalize_retention_days(
            settings.get("archive_retention_days"), DEFAULT_ARCHIVE_RETENTION_DAYS
        )
        dlq_days = normalize_retention_days(
            settings.get("dead_letter_retention_days"), DEFAULT_DEAD_LETTER_RETENTION_DAYS
        )
        age_map: dict[str, float] = {
            "history.jsonl": hist_days * 86400.0,
            "sent_files.jsonl": hist_days * 86400.0,
            "inbox.archive.jsonl": arch_days * 86400.0,
            "dropped.log": arch_days * 86400.0,
            "sent_msgs.jsonl": hist_days * 86400.0,
            "progress.jsonl": arch_days * 86400.0,
            "tool_progress.jsonl": arch_days * 86400.0,
        }
        gz_cap = int(self.config.limits.old_gz_max_bytes)
        for name, cap in ROTATION_CAPS.items():
            path = self.paths.state_dir / name
            try:
                self.rotate_jsonl(
                    path,
                    cap,
                    gzip_archive=(name in GZIP_ARCHIVE_LOGS),
                    max_age_s=age_map.get(name),
                    gz_max_bytes=gz_cap,
                    now=current_ts,
                )
            except OSError as exc:
                log_event(_LOGGER, logging.WARNING, "rotate_failed", file=name, error=str(exc))

        if self.paths.dead_letter.exists():
            dlq_cap = max(1, int(self.config.limits.dead_letter_max_items))
            with contextlib.suppress(OSError):
                self.update_dict(
                    self.paths.dead_letter,
                    lambda cur: self._prune_dead_letter_map(
                        cur,
                        max_items=dlq_cap,
                        max_age_s=dlq_days * 86400.0,
                        now=current_ts,
                    ),
                )

        self._prune_ttl_map(self.paths.cancel, self.config.timing.cancel_ttl_s, current_ts)
        self._prune_ttl_map(self.paths.processed_updates, _IDEMPOTENCY_TTL_S, current_ts)
        self._prune_ts_records(self.paths.dispatch_journal, _IDEMPOTENCY_TTL_S, current_ts)
        if self.paths.inbox_drained.exists():
            with contextlib.suppress(OSError):
                self.update_dict(
                    self.paths.inbox_drained,
                    lambda cur: self._prune_drained_manifest(cur, current_ts),
                )
        self._prune_ts_records_by_key(
            self.paths.dispatch_attempts, "last_ts", _IDEMPOTENCY_TTL_S, current_ts
        )
        self._prune_ts_records(self.paths.sent_idempotency, _IDEMPOTENCY_TTL_S, current_ts)
        self._prune_ts_records(
            self.paths.suggestions, self.config.timing.suggestion_ttl_s, current_ts
        )
        self._prune_ts_records(
            self.paths.photo_menu, self.config.timing.photo_menu_ttl_s, current_ts
        )
        self._prune_done_thinking(current_ts)
        if self.paths.allowed_chats.exists():
            with contextlib.suppress(OSError):
                self._update_allowed_groups(
                    lambda cur: self._prune_allowed_groups_map(cur, current_ts)
                )
        self.prune_pending(current_ts)
        self._prune_old_files(
            self.paths.exports_dir, self.config.timing.export_retention_s, current_ts
        )
        self._prune_temp_tg_files(current_ts)
        self.cleanup_stale_state_files(current_ts)

    def _pid_is_dead(self, pid: int) -> bool:
        """Return True only when a POSIX PID is definitively not running."""
        if pid <= 0 or os.name != "posix":
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        except OSError:
            return False
        return False

    def _extract_tmp_pid(self, name: str) -> int | None:
        marker = ".tmp."
        idx = name.rfind(marker)
        if idx < 0:
            return None
        tail = name[idx + len(marker) :]
        pid_str = tail.split(".", 1)[0]
        return int(pid_str) if pid_str.isdigit() else None

    def _active_bubble_lock_names(self) -> set[str]:
        active: set[str] = set()
        if not self.paths.thinking.exists():
            return active
        with contextlib.suppress(OSError):
            thinking = self.read_dict(self.paths.thinking)
            for key, rec in thinking.items():
                if isinstance(rec, dict) and not rec.get("done"):
                    safe = str(key).replace(":", "_").replace("/", "_")
                    active.add(f"bubble_{safe}.lock")
        return active

    def cleanup_stale_state_files(
        self,
        now: float | None = None,
        *,
        startup: bool = False,
    ) -> dict[str, int]:
        """Remove orphaned `.tmp.*` files, stale `bubble_*.lock` files, and old voice files."""
        current_ts = now if now is not None else time.time()
        removed_tmp = 0
        removed_locks = 0
        removed_voice = 0
        if not self.paths.state_dir.exists():
            return {"tmp": 0, "locks": 0, "voice": 0}

        tmp_max_age = self.config.timing.stale_tmp_age_s
        lock_max_age = 10.0 if startup else self.config.timing.stale_lock_age_s
        active_locks = self._active_bubble_lock_names()

        try:
            children = list(self.paths.state_dir.iterdir())
        except OSError:
            children = []

        for child in children:
            if not child.is_file():
                continue
            name = child.name
            try:
                age = current_ts - child.stat().st_mtime
            except OSError:
                continue

            if ".tmp." in name:
                pid = self._extract_tmp_pid(name)
                dead_pid = pid is not None and pid != os.getpid() and self._pid_is_dead(pid)
                if age > tmp_max_age or (dead_pid and age >= 1.0):
                    with contextlib.suppress(OSError):
                        child.unlink(missing_ok=True)
                        removed_tmp += 1
                continue

            if name.startswith("bubble_") and name.endswith(".lock"):
                if name in active_locks or age <= lock_max_age:
                    continue
                try:
                    with try_file_lock(child) as acquired:
                        if acquired:
                            child.unlink(missing_ok=True)
                            removed_locks += 1
                    if not child.exists():
                        evict_thread_lock(child)
                except OSError:
                    pass

        if self.paths.voice_dir.exists():
            max_voice_age = self.config.timing.tmp_file_retention_s
            try:
                for child in self.paths.voice_dir.iterdir():
                    if child.is_file():
                        with contextlib.suppress(OSError):
                            if current_ts - child.stat().st_mtime > max_voice_age:
                                child.unlink(missing_ok=True)
                                removed_voice += 1
            except OSError:
                pass

        if removed_tmp or removed_locks or removed_voice:
            log_event(
                _LOGGER,
                logging.INFO,
                "state_cleanup",
                startup=startup,
                removed_tmp=removed_tmp,
                removed_locks=removed_locks,
                removed_voice=removed_voice,
            )
        return {"tmp": removed_tmp, "locks": removed_locks, "voice": removed_voice}

    def list_stale_state_artifacts(self, now: float | None = None) -> tuple[int, int]:
        """Return `(orphan_tmp_count, stale_lock_count)` without deleting anything."""
        current_ts = now if now is not None else time.time()
        if not self.paths.state_dir.exists():
            return 0, 0
        tmp_count = 0
        lock_count = 0
        tmp_max_age = self.config.timing.stale_tmp_age_s
        lock_max_age = self.config.timing.stale_lock_age_s
        active_locks = self._active_bubble_lock_names()
        try:
            for child in self.paths.state_dir.iterdir():
                if not child.is_file():
                    continue
                try:
                    age = current_ts - child.stat().st_mtime
                except OSError:
                    continue
                name = child.name
                if ".tmp." in name:
                    pid = self._extract_tmp_pid(name)
                    dead_pid = pid is not None and pid != os.getpid() and self._pid_is_dead(pid)
                    if age > tmp_max_age or (dead_pid and age >= 1.0):
                        tmp_count += 1
                elif (
                    name.startswith("bubble_")
                    and name.endswith(".lock")
                    and name not in active_locks
                    and age > lock_max_age
                ):
                    lock_count += 1
        except OSError:
            pass
        return tmp_count, lock_count

    def inbox_key_set(self) -> set[str]:
        """Return set of `chat_id:message_id` keys waiting in inbox or overflow queue."""
        keys: set[str] = set()
        for path in (self.paths.inbox, self.paths.inbox_overflow):
            _count, _idem, task_keys = self._jsonl_index_cached(path)
            keys.update(task_keys)
        return keys

    def is_task_in_inbox(self, chat_id: int | str, message_id: int | str) -> bool:
        """Return True if `chat_id:message_id` is still waiting in inbox or overflow queue."""
        return task_key(chat_id, message_id) in self.inbox_key_set()

    @staticmethod
    def queued_item_token(item: Mapping[str, Any]) -> str:
        """Return a deterministic short token (<= 48 ASCII bytes) identifying a queued item."""
        cid = item.get("chat_id")
        mid = item.get("message_id")
        if cid is not None and mid is not None:
            tk = task_key(cid, mid)
            if len(tk.encode("utf-8")) <= 48 and "\n" not in tk and " " not in tk:
                return tk
        raw_idem = item.get("idempotency_key")
        if isinstance(raw_idem, str) and raw_idem.strip():
            basis = raw_idem.strip()
        else:
            basis = json.dumps(dict(item), ensure_ascii=False, sort_keys=True)
        return "h_" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:16]

    def _read_queue_file_unlocked(self, path: Path) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for raw in self._read_jsonl_lines_unlocked(path):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                rows.append(parsed)
        return rows

    def list_queued_items(self) -> tuple[list[dict[str, Any]], int]:
        """Return `(fifo_items, overflow_count)` atomically under `inbox.lock`."""
        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            primary = self._read_queue_file_unlocked(self.paths.inbox)
            overflow = self._read_queue_file_unlocked(self.paths.inbox_overflow)
        return primary + overflow, len(overflow)

    def remove_queued_item(self, target_token: str) -> dict[str, Any] | None:
        """Atomically remove one queued item from inbox or overflow; promote overflow if needed."""
        token = str(target_token or "").strip()
        if not token:
            return None
        cap = max(1, self.config.limits.inbox_max_items)
        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            for is_primary, path in (
                (True, self.paths.inbox),
                (False, self.paths.inbox_overflow),
            ):
                lines = self._read_jsonl_lines_unlocked(path)
                if not lines:
                    continue
                kept: list[str] = []
                removed: dict[str, Any] | None = None
                for line in lines:
                    if removed is None:
                        try:
                            parsed = json.loads(line)
                        except json.JSONDecodeError:
                            kept.append(line)
                            continue
                        if isinstance(parsed, dict):
                            cid = parsed.get("chat_id")
                            mid = parsed.get("message_id")
                            tk = task_key(cid, mid) if cid is not None and mid is not None else ""
                            idem = self._extract_item_idem_key(parsed) or ""
                            if token in (self.queued_item_token(parsed), tk, idem):
                                removed = parsed
                                continue
                    kept.append(line)
                if removed is not None:
                    if kept:
                        self.atomic_write_text(path, "\n".join(kept) + "\n")
                    elif is_primary:
                        self.atomic_write_text(path, "")
                    else:
                        with contextlib.suppress(OSError):
                            path.unlink()
                    self.invalidate_cache(path)
                    if is_primary:
                        self._promote_overflow_unlocked(cap)
                        self.invalidate_cache(self.paths.inbox)
                        self.invalidate_cache(self.paths.inbox_overflow)
                    return removed
        return None

    def clear_queued_items(self) -> list[dict[str, Any]]:
        """Atomically clear all waiting items from `inbox.jsonl` and `inbox.overflow.jsonl`."""
        with file_lock(self._lock_for(self.paths.inbox, self.paths.inbox_lock)):
            removed = self._read_queue_file_unlocked(self.paths.inbox)
            removed.extend(self._read_queue_file_unlocked(self.paths.inbox_overflow))
            if self.paths.inbox.exists():
                self.atomic_write_text(self.paths.inbox, "")
            with contextlib.suppress(OSError):
                self.paths.inbox_overflow.unlink()
            self.invalidate_cache(self.paths.inbox)
            self.invalidate_cache(self.paths.inbox_overflow)
        return removed

    def read_muse_presence(self) -> dict[str, Any]:
        """Read verified Muse-side presence metadata from `muse_presence.json`."""
        return self.read_dict(self.paths.muse_presence)

    def record_muse_activity(self, *, source: str, now: float | None = None) -> dict[str, Any]:
        """Atomically record a verified Muse-side activity timestamp and source."""
        current_ts = float(now) if now is not None else time.time()

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            prev_ts = float(out.get("last_verified_muse_ts") or 0.0)
            if current_ts >= prev_ts:
                out["last_verified_muse_ts"] = current_ts
                out["last_verified_source"] = str(source or "unknown")[:64]
            return out

        return self.update_dict(self.paths.muse_presence, _apply)

    def mark_busy_tip_shown(self) -> bool:
        """Latch the one-time busy-ack tip; returns True only on the first call."""
        shown_now = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if cur.get("busy_tip_shown"):
                return cur
            shown_now[0] = True
            return {**cur, "busy_tip_shown": True}

        self.update_dict(self.paths.muse_presence, _apply)
        return shown_now[0]

    def record_wake_batch(
        self,
        count: int,
        *,
        asleep_count: int = 0,
        now: float | None = None,
        window_s: float = 600.0,
    ) -> dict[str, Any]:
        """Accumulate a wake batch notice in `muse_presence.json` within `window_s`."""
        current_ts = float(now) if now is not None else time.time()
        add_n = max(0, int(count))
        add_asleep = max(0, int(asleep_count))
        result_box: list[dict[str, Any]] = []

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            prev = cur.get("pending_wake_batch")
            if isinstance(prev, Mapping):
                last_ts = float(prev.get("last_ts") or 0.0)
                if (current_ts - last_ts) <= window_s:
                    batch = {
                        "first_ts": float(prev.get("first_ts") or current_ts),
                        "last_ts": current_ts,
                        "count": int(prev.get("count") or 0) + add_n,
                        "asleep_count": int(prev.get("asleep_count") or 0) + add_asleep,
                    }
                    result_box.append(batch)
                    return {**cur, "pending_wake_batch": batch}
            batch = {
                "first_ts": current_ts,
                "last_ts": current_ts,
                "count": add_n,
                "asleep_count": add_asleep,
            }
            result_box.append(batch)
            return {**cur, "pending_wake_batch": batch}

        self.update_dict(self.paths.muse_presence, _apply)
        return result_box[0] if result_box else {}

    def pop_wake_batch(
        self, *, now: float | None = None, max_age_s: float = 600.0
    ) -> dict[str, Any] | None:
        """Pop any pending wake batch notice; returns None with zero disk writes when absent."""
        cached = self.read_muse_presence()
        if not cached.get("pending_wake_batch"):
            return None
        current_ts = float(now) if now is not None else time.time()
        popped_box: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_wake_batch")
            if not raw:
                return cur
            out = dict(cur)
            out.pop("pending_wake_batch", None)
            if isinstance(raw, Mapping):
                last_ts = float(raw.get("last_ts") or 0.0)
                if (current_ts - last_ts) <= max_age_s:
                    popped_box[0] = dict(raw)
            return out

        self.update_dict(self.paths.muse_presence, _apply)
        return popped_box[0]

    def claim_asleep_ack(self, cooldown_s: float, *, now: float | None = None) -> bool:
        """Rate-limit quiet-mode asleep acks; returns True and stamps timestamp if allowed."""
        current_ts = float(now) if now is not None else time.time()
        allowed = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            prev_ts = float(cur.get("last_asleep_ack_ts") or 0.0)
            if prev_ts > 0.0 and (current_ts - prev_ts) < cooldown_s:
                return cur
            allowed[0] = True
            return {**cur, "last_asleep_ack_ts": current_ts}

        self.update_dict(self.paths.muse_presence, _apply)
        return allowed[0]

    def clear_asleep_ack(self) -> None:
        """Reset asleep-ack cooldown after verified Muse activity (no-op when absent)."""
        cached = self.read_muse_presence()
        if "last_asleep_ack_ts" not in cached:
            return

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            if "last_asleep_ack_ts" not in cur:
                return cur
            out = dict(cur)
            out.pop("last_asleep_ack_ts", None)
            return out

        self.update_dict(self.paths.muse_presence, _apply)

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
        self._prune_ts_records_by_key(path, "ts", ttl, now)

    def _prune_ts_records_by_key(self, path: Path, ts_key: str, ttl: float, now: float) -> None:
        if not path.exists():
            return
        with contextlib.suppress(OSError):
            self.update_dict(
                path,
                lambda cur: {
                    k: v
                    for k, v in cur.items()
                    if isinstance(v, dict)
                    and isinstance(v.get(ts_key), (int, float))
                    and now - float(v[ts_key]) < ttl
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

    def _jsonl_privacy_stats(self, path: Path) -> dict[str, Any]:
        count = 0
        total_bytes = 0
        oldest_ts: float | None = None
        gz_path = Path(f"{path}.old.gz")
        for candidate in (path, gz_path):
            with contextlib.suppress(OSError):
                total_bytes += candidate.stat().st_size
        if path.exists():
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        if not line.strip():
                            continue
                        count += 1
                        row_ts = _extract_row_ts(line)
                        if row_ts is not None and (oldest_ts is None or row_ts < oldest_ts):
                            oldest_ts = row_ts
            except OSError:
                pass
        return {"count": count, "bytes": total_bytes, "oldest_ts": oldest_ts}

    def privacy_summary(self, now: float | None = None) -> dict[str, Any]:
        """Return retention settings and per-class size/count/oldest timestamp summary."""
        _ = now
        settings = self.get_settings()
        hist_days = normalize_retention_days(
            settings.get("history_retention_days"), DEFAULT_HISTORY_RETENTION_DAYS
        )
        arch_days = normalize_retention_days(
            settings.get("archive_retention_days"), DEFAULT_ARCHIVE_RETENTION_DAYS
        )
        dlq_days = normalize_retention_days(
            settings.get("dead_letter_retention_days"), DEFAULT_DEAD_LETTER_RETENTION_DAYS
        )

        dlq_bytes = 0
        with contextlib.suppress(OSError):
            dlq_bytes = self.paths.dead_letter.stat().st_size
        dlq_data = self.read_dict(self.paths.dead_letter)
        dlq_count = 0
        dlq_oldest: float | None = None
        for rec in dlq_data.values():
            if not isinstance(rec, dict):
                continue
            dlq_count += 1
            dl_ts = rec.get("dead_lettered_at")
            if isinstance(dl_ts, (int, float)) and not isinstance(dl_ts, bool):
                fval = float(dl_ts)
                if dlq_oldest is None or fval < dlq_oldest:
                    dlq_oldest = fval

        return {
            "retention": {
                "history_days": hist_days,
                "archive_days": arch_days,
                "dead_letter_days": dlq_days,
            },
            "classes": {
                "history": self._jsonl_privacy_stats(self.paths.history),
                "archive": self._jsonl_privacy_stats(self.paths.inbox_archive),
                "dead_letter": {
                    "count": dlq_count,
                    "bytes": dlq_bytes,
                    "oldest_ts": dlq_oldest,
                },
                "dropped": self._jsonl_privacy_stats(self.paths.dropped),
            },
        }

    def purge_privacy_class(self, kind: str) -> dict[str, int]:
        """Purge retained records for one privacy class (`history|archive|dead_letter|dropped|all`).

        Never touches `offset`, `settings`, `allowed_chats`, `reminders`, `saved`, `prompts`,
        `bot_profile`, or credentials.
        """
        targets: tuple[str, ...]
        if kind == "all":
            targets = ("history", "archive", "dead_letter", "dropped")
        elif kind in ("history", "archive", "dead_letter", "dropped"):
            targets = (kind,)
        else:
            raise ValueError(f"Unknown privacy purge class: {kind}")

        removed: dict[str, int] = {}
        jsonl_map: dict[str, Path] = {
            "history": self.paths.history,
            "archive": self.paths.inbox_archive,
            "dropped": self.paths.dropped,
        }
        for cls_name in targets:
            if cls_name == "dead_letter":
                cur_n = len(self.read_dict(self.paths.dead_letter))
                self.update_dict(self.paths.dead_letter, lambda _cur: {})
                removed[cls_name] = cur_n
                continue
            path = jsonl_map[cls_name]
            gz_path = Path(f"{path}.old.gz")
            cleared = 0
            with file_lock(self._lock_for(path)):
                if path.exists():
                    try:
                        with open(path, encoding="utf-8", errors="replace") as handle:
                            cleared = sum(1 for ln in handle if ln.strip())
                    except OSError:
                        cleared = 0
                    self.atomic_write_text(path, "")
                if gz_path.exists():
                    with contextlib.suppress(OSError):
                        gz_path.unlink(missing_ok=True)
            self.invalidate_cache(path)
            removed[cls_name] = cleared
        return removed

    def is_onboarding_shown(self) -> bool:
        """Return True once the first-run honest welcome card has been shown."""
        data = self.read_dict(self.paths.onboarding)
        return bool(data.get("shown"))

    def mark_onboarding_shown(self, now: float | None = None) -> None:
        """Record that the first-run honest welcome card has been shown."""
        ts = float(now) if now is not None else time.time()
        self.update_dict(
            self.paths.onboarding,
            lambda cur: cur if cur.get("shown") else {"shown": True, "shown_at": ts},
        )
