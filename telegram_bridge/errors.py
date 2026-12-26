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


class FutureSchemaError(StateError):
    """Raised when state on disk uses a newer schema version than this code supports."""


class ErrorClass(StrEnum):
    """Canonical classification of all Telegram bridge failures."""

    AUTH = "auth"
    PROXY_AUTH = "proxy_auth"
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
    ErrorClass.PROXY_AUTH: ErrorPolicy(
        ErrorClass.PROXY_AUTH, False, 0, 15.0, 60.0, True, False, True
    ),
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


def is_proxy_auth_error(res: Mapping[str, Any]) -> bool:
    """Return True if a Bot API response dict represents HTTP 407 proxy authentication failure."""
    if res.get("error_class") == ErrorClass.PROXY_AUTH.value:
        return True
    if res.get("error_code") == 407:
        return True
    desc = str(res.get("description") or "").lower()
    return (
        "proxy authentication required" in desc
        or "tunnel connection failed: 407" in desc
        or " 407 " in desc
    )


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
    if (
        code == 407
        or "proxy authentication required" in desc
        or "tunnel connection failed: 407" in desc
    ):
        return ErrorClass.PROXY_AUTH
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
    if isinstance(
        exc, (TimeoutError, socket.timeout, urllib.error.URLError, ConnectionError, OSError)
    ):
        desc = str(exc).lower()
        if (
            "proxy authentication required" in desc
            or "tunnel connection failed: 407" in desc
            or " 407 " in desc
        ):
            return ErrorClass.PROXY_AUTH
        return ErrorClass.NETWORK_TIMEOUT
    if isinstance(exc, json.JSONDecodeError):
        return ErrorClass.STATE_CORRUPTION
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
    """Compute bounded exponential backoff with jitter, honoring `retry_after` in full."""
    if retry_after is not None:
        return max(1.0, float(retry_after))
    exp = min(max_s, base_s * float(1 << min(max(0, attempt), 30)))
    spread = exp * max(0.0, min(jitter_ratio, 0.5))
    delta = (rand_fn() * 2.0 - 1.0) * spread
    return max(0.1, min(max_s, exp + delta))


class CircuitBreaker:
    """Thread-safe 3-state (closed / open / half_open) circuit breaker for Telegram outages."""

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
        self._half_open_in_flight: dict[str, bool] = {}

    def state(self, key: str = "telegram") -> str:
        """Return current circuit state (`closed`, `open`, or `half_open`)."""
        with self._lock:
            if self._half_open_in_flight.get(key):
                return "half_open"
            until = self._open_until.get(key, 0.0)
            if until > 0.0:
                if self._mono() < until:
                    return "open"
                return "half_open"
            return "closed"

    def is_open(self, key: str = "telegram") -> bool:
        """Return True while requests should be short-circuited (open cooldown or active probe)."""
        with self._lock:
            if self._half_open_in_flight.get(key):
                return True
            until = self._open_until.get(key, 0.0)
            return until > 0.0 and self._mono() < until

    def allow_request(self, key: str = "telegram") -> bool:
        """Return True if a request (normal or single half-open probe) is allowed right now."""
        with self._lock:
            if self._half_open_in_flight.get(key):
                return False
            until = self._open_until.get(key, 0.0)
            if until > 0.0:
                if self._mono() < until:
                    return False
                self._half_open_in_flight[key] = True
                return True
            return True

    def release_probe(self, key: str = "telegram") -> None:
        """Release an in-flight half-open probe slot on unexpected abort."""
        with self._lock:
            self._half_open_in_flight.pop(key, None)

    def remaining_cooldown_s(self, key: str = "telegram") -> float:
        """Return remaining seconds until a half-open probe is permitted."""
        with self._lock:
            until = self._open_until.get(key, 0.0)
            return max(0.0, until - self._mono())

    def record_success(self, key: str = "telegram") -> bool:
        """Reset failure count and close the breaker; returns True if previously open/half-open."""
        with self._lock:
            was_probing = self._half_open_in_flight.pop(key, False)
            was_tripped = (key in self._open_until) or was_probing
            self._failures.pop(key, None)
            self._open_until.pop(key, None)
            return was_tripped

    def record_failure(self, key: str = "telegram") -> bool:
        """Increment failures or reopen from half-open; returns True if circuit opened/reopened."""
        with self._lock:
            was_probing = self._half_open_in_flight.pop(key, False)
            if was_probing or key in self._open_until:
                self._failures[key] = self._failure_threshold
                self._open_until[key] = self._mono() + self._cooldown_s
                return True
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count >= self._failure_threshold:
                self._open_until[key] = self._mono() + self._cooldown_s
                return True
            return False
