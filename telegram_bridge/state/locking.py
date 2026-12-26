"""Cross-platform exclusive file locking and private permission helpers.

On POSIX (production Linux VM), uses fcntl.flock(LOCK_EX) combined with an
in-process per-path threading.RLock so both multi-process (listener + tg CLI +
hook script) and multi-threaded (main + _health + _thinker) accesses serialize
strictly. On Windows (local development/tests), uses the per-path threading.RLock
plus msvcrt byte-range locking so the test suite runs natively without fcntl.
"""

from __future__ import annotations

import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

if sys.platform != "win32":
    import fcntl
else:
    import msvcrt

__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "ensure_private_dir",
    "evict_thread_lock",
    "file_lock",
    "set_private_mode",
    "try_file_lock",
]

DEFAULT_LOCK_TIMEOUT_S: float = 30.0
_LOCK_POLL_INITIAL_S: float = 0.005
_LOCK_POLL_MAX_S: float = 0.025

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()


def _lock_key(path: Path) -> str:
    try:
        return os.path.realpath(str(path))
    except OSError:
        return os.path.abspath(str(path))


def _thread_depths() -> dict[str, int]:
    depths: dict[str, int] | None = getattr(_THREAD_LOCK_STATE, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCK_STATE.depths = depths
    return depths


def _get_thread_lock_by_key(key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _get_thread_lock(path: Path) -> threading.RLock:
    return _get_thread_lock_by_key(_lock_key(path))


def evict_thread_lock(lock_path: Path) -> bool:
    """Evict an idle per-path RLock from the process-wide table to bound memory."""
    key = _lock_key(lock_path)
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            return False
        if not lock.acquire(blocking=False):
            return False
        try:
            if _thread_depths().get(key, 0) > 0:
                return False
            _THREAD_LOCKS.pop(key, None)
            return True
        finally:
            lock.release()


def set_private_mode(path: Path, mode: int) -> None:
    """Best-effort chmod to restrict permissions on POSIX systems."""
    if os.name != "posix":
        return
    with suppress(OSError):
        os.chmod(path, mode)


def ensure_private_dir(path: Path) -> None:
    """Create directory if missing and apply 0o700 permissions on POSIX."""
    try:
        st = os.stat(path)
        if stat.S_ISDIR(st.st_mode):
            if os.name == "posix" and (st.st_mode & 0o777) != 0o700:
                set_private_mode(path, 0o700)
            return
    except OSError:
        pass
    path.mkdir(parents=True, exist_ok=True)
    set_private_mode(path, 0o700)


@contextmanager
def file_lock(lock_path: Path, *, timeout: float = DEFAULT_LOCK_TIMEOUT_S) -> Iterator[None]:
    """Acquire a reentrant in-process RLock and bounded OS-level exclusive file lock."""
    key = _lock_key(lock_path)
    depths = _thread_depths()
    cur_depth = depths.get(key, 0)
    if cur_depth > 0:
        depths[key] = cur_depth + 1
        try:
            yield
        finally:
            depths[key] = cur_depth
        return

    ensure_private_dir(lock_path.parent)
    tlock = _get_thread_lock_by_key(key)
    deadline = time.monotonic() + max(0.0, float(timeout))
    if not tlock.acquire(timeout=max(0.0, float(timeout))):
        raise TimeoutError(
            f"Timed out after {timeout:.1f}s waiting for lock {lock_path} "
            f"(pid={os.getpid()}, tid={threading.get_ident()})"
        )
    try:
        with open(lock_path, "a+", encoding="utf-8") as handle:
            if os.name == "posix":
                with suppress(OSError):
                    if (os.fstat(handle.fileno()).st_mode & 0o777) != 0o600:
                        os.chmod(lock_path, 0o600)
            poll_s = _LOCK_POLL_INITIAL_S
            while True:
                try:
                    if sys.platform != "win32":
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except (BlockingIOError, OSError):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Timed out after {timeout:.1f}s waiting for lock {lock_path} "
                            f"(pid={os.getpid()}, tid={threading.get_ident()})"
                        ) from None
                    time.sleep(min(poll_s, remaining))
                    poll_s = min(poll_s * 1.5, _LOCK_POLL_MAX_S)
            depths[key] = 1
            try:
                yield
            finally:
                depths.pop(key, None)
                if sys.platform != "win32":
                    with suppress(OSError):
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                else:
                    handle.seek(0)
                    with suppress(OSError):
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        tlock.release()


@contextmanager
def try_file_lock(lock_path: Path) -> Iterator[bool]:
    """Non-blocking exclusive lock; yields True if acquired or False if already held."""
    key = _lock_key(lock_path)
    depths = _thread_depths()
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield True
        finally:
            depths[key] -= 1
        return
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
                depths[key] = 1
                try:
                    yield True
                finally:
                    depths.pop(key, None)
                    with suppress(OSError):
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    yield False
                    return
                depths[key] = 1
                try:
                    yield True
                finally:
                    depths.pop(key, None)
                    handle.seek(0)
                    with suppress(OSError):
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        tlock.release()
