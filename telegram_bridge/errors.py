"""Typed exception hierarchy, unified error taxonomy, backoff, and circuit breaker."""

from __future__ import annotations

import json
import random
import socket
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class BridgeError(Exception):
    """Base exception for all Telegram bridge errors."""


class SecurityError(BridgeError):
    """Raised on security invariant violations (firewall, path traversal, invalid URL)."""


class ValidationError(BridgeError, ValueError):
    """Raised when input or protocol limits are violated (e.g. callback data > 64 bytes)."""


class TransportError(BridgeError):
    """Raised on Telegram API transport, credential, or HTTP failures."""


class StateError(BridgeError):
    """Raised when persistent state operations fail unrecoverably."""


class ErrorClass(StrEnum):
    """Canonical classification of all Telegram bridge failures."""

    AUTH = "auth"
    FORBIDDEN = "forbidden"
    CONFLICT = "conflict"
    RATE_LIMIT = "rate_limit"
    TELEGRAM_5XX = "telegram_5xx"
    NETWORK_TIMEOUT = "network_timeout"
    MALFORMED_UPDATE = "malformed_update"
    STATE_CORRUPTION = "state_corruption"
    USER_INPUT = "user_input"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ErrorPolicy:
    """Explicit handling policy for each `ErrorClass`."""

    error_class: ErrorClass
    retryable: bool
    max_retries: int
    backoff_base_s: float
    backoff_max_s: float
    circuit_break: bool
    quarantine: bool
    surface_to_user: bool


ERROR_POLICIES: dict[ErrorClass, ErrorPolicy] = {
    ErrorClass.AUTH: ErrorPolicy(ErrorClass.AUTH, False, 0, 30.0, 30.0, True, False, True),
    ErrorClass.FORBIDDEN: ErrorPolicy(ErrorClass.FORBIDDEN, False, 0, 0.0, 0.0, False, False, True),
    ErrorClass.CONFLICT: ErrorPolicy(ErrorClass.CONFLICT, False, 0, 5.0, 5.0, True, False, True),
    ErrorClass.RATE_LIMIT: ErrorPolicy(
        ErrorClass.RATE_LIMIT, True, 2, 1.0, 30.0, False, False, True
    ),
    ErrorClass.TELEGRAM_5XX: ErrorPolicy(
        ErrorClass.TELEGRAM_5XX, True, 2, 1.0, 30.0, True, False, True
    ),
    ErrorClass.NETWORK_TIMEOUT: ErrorPolicy(
        ErrorClass.NETWORK_TIMEOUT, True, 2, 1.0, 30.0, True, False, True
    ),
    ErrorClass.MALFORMED_UPDATE: ErrorPolicy(
        ErrorClass.MALFORMED_UPDATE, False, 0, 0.0, 0.0, False, True, False
    ),
    ErrorClass.STATE_CORRUPTION: ErrorPolicy(
        ErrorClass.STATE_CORRUPTION, False, 0, 0.0, 0.0, False, True, False
    ),
    ErrorClass.USER_INPUT: ErrorPolicy(
        ErrorClass.USER_INPUT, False, 0, 0.0, 0.0, False, False, True
    ),
    ErrorClass.CANCELLED: ErrorPolicy(
        ErrorClass.CANCELLED, False, 0, 0.0, 0.0, False, False, False
    ),
    ErrorClass.UNKNOWN: ErrorPolicy(ErrorClass.UNKNOWN, False, 0, 1.0, 30.0, False, False, True),
}


def classify_api_error(res: Mapping[str, Any]) -> ErrorClass:
    """Classify a non-ok Bot API response dictionary into an `ErrorClass`."""
    if res.get("cancelled"):
        return ErrorClass.CANCELLED
    raw_class = res.get("error_class")
    if isinstance(raw_class, str):
        try:
            return ErrorClass(raw_class)
        except ValueError:
            pass

    code = res.get("error_code")
    desc = str(res.get("description") or "").lower()
    if code == 401 or "unauthorized" in desc:
        return ErrorClass.AUTH
    if code == 403 or "forbidden" in desc or "not allowed" in desc or "chat not found" in desc:
        return ErrorClass.FORBIDDEN
    if code == 409 or "conflict" in desc:
        return ErrorClass.CONFLICT
    if code == 429 or "too many requests" in desc or "retry_after" in desc:
        return ErrorClass.RATE_LIMIT
    if isinstance(code, int) and code >= 500:
        return ErrorClass.TELEGRAM_5XX
    if code == 400 or "bad request" in desc or "can't parse entities" in desc:
        return ErrorClass.USER_INPUT
    if any(
        token in desc
        for token in (
            "timeout",
            "timed out",
            "urlerror",
            "connection",
            "temporary failure",
            "remote disconnected",
            "eof",
            "ssl",
            "oserror",
            "socket",
        )
    ):
        return ErrorClass.NETWORK_TIMEOUT
    if "json" in desc or "non-object" in desc:
        return ErrorClass.MALFORMED_UPDATE
    return ErrorClass.UNKNOWN


def classify_exception(exc: BaseException) -> ErrorClass:
    """Classify a Python exception into an `ErrorClass`."""
    if isinstance(exc, ValidationError):
        return ErrorClass.USER_INPUT
    if isinstance(exc, SecurityError):
        return ErrorClass.FORBIDDEN
    if isinstance(exc, StateError):
        return ErrorClass.STATE_CORRUPTION
    if isinstance(exc, urllib.error.HTTPError):
        return classify_api_error({"error_code": exc.code, "description": str(exc.reason)})
    if isinstance(exc, (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError)):
        return ErrorClass.NETWORK_TIMEOUT
    if isinstance(exc, json.JSONDecodeError):
        return ErrorClass.STATE_CORRUPTION
    if isinstance(exc, OSError):
        return ErrorClass.NETWORK_TIMEOUT
    if isinstance(exc, TransportError):
        return classify_api_error({"description": str(exc)})
    return ErrorClass.UNKNOWN


def compute_backoff_s(
    attempt: int,
    base_s: float = 1.0,
    max_s: float = 30.0,
    *,
    retry_after: float | None = None,
    jitter_ratio: float = 0.2,
    rand_fn: Callable[[], float] = random.random,
) -> float:
    """Compute bounded exponential backoff with jitter, honoring `retry_after` when present."""
    if retry_after is not None:
        clamped = max(1.0, min(float(retry_after), max_s))
        return clamped
    exp = min(max_s, base_s * (2 ** max(0, attempt)))
    spread = exp * max(0.0, min(jitter_ratio, 0.5))
    delta = (rand_fn() * 2.0 - 1.0) * spread
    return max(0.1, min(max_s, exp + delta))


class CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker for transient Telegram outages."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._cooldown_s = max(1.0, float(cooldown_s))
        self._mono = mono_fn
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def is_open(self, key: str = "telegram") -> bool:
        """Return True while the breaker is open and cooldown has not elapsed."""
        with self._lock:
            until = self._open_until.get(key, 0.0)
            return until > 0.0 and self._mono() < until

    def remaining_cooldown_s(self, key: str = "telegram") -> float:
        """Return remaining seconds until half-open probe is permitted."""
        with self._lock:
            until = self._open_until.get(key, 0.0)
            return max(0.0, until - self._mono())

    def record_success(self, key: str = "telegram") -> bool:
        """Reset failure count and close the breaker; returns True if it was previously open."""
        with self._lock:
            was_open = key in self._open_until
            self._failures.pop(key, None)
            self._open_until.pop(key, None)
            return was_open

    def record_failure(self, key: str = "telegram") -> bool:
        """Increment failure counter; returns True if this failure opened the circuit."""
        with self._lock:
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count >= self._failure_threshold:
                self._open_until[key] = self._mono() + self._cooldown_s
                return True
            return False
