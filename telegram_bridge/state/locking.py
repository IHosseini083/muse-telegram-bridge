"""Cross-platform exclusive file locking and private permission helpers.

On POSIX (production Linux VM), uses fcntl.flock(LOCK_EX) combined with an
in-process per-path threading.RLock so both multi-process (listener + tg CLI +
hook script) and multi-threaded (main + _health + _thinker) accesses serialize
strictly. On Windows (local development/tests), uses the per-path threading.RLock
plus msvcrt byte-range locking so the test suite runs natively without fcntl.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

if sys.platform != "win32":
    import fcntl
else:
    import msvcrt

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def _get_thread_lock(path: Path) -> threading.RLock:
    key = os.path.abspath(str(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def set_private_mode(path: Path, mode: int) -> None:
    """Best-effort chmod to restrict permissions on POSIX systems."""
    if os.name != "posix":
        return
    with suppress(OSError):
        os.chmod(path, mode)


def ensure_private_dir(path: Path) -> None:
    """Create directory if missing and apply 0o700 permissions on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    set_private_mode(path, 0o700)


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire both an in-process RLock and an OS-level exclusive file lock."""
    ensure_private_dir(lock_path.parent)
    tlock = _get_thread_lock(lock_path)
    with tlock, open(lock_path, "a+", encoding="utf-8") as handle:
        set_private_mode(lock_path, 0o600)
        if sys.platform != "win32":
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                with suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def try_file_lock(lock_path: Path) -> Iterator[bool]:
    """Non-blocking exclusive lock; yields True if acquired or False if already held."""
    ensure_private_dir(lock_path.parent)
    tlock = _get_thread_lock(lock_path)
    if not tlock.acquire(blocking=False):
        yield False
        return
    try:
        with open(lock_path, "a+", encoding="utf-8") as handle:
            set_private_mode(lock_path, 0o600)
            if sys.platform != "win32":
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    yield False
                    return
                try:
                    yield True
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    yield False
                    return
                try:
                    yield True
                finally:
                    handle.seek(0)
                    with suppress(OSError):
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        tlock.release()
