"""Typed exception hierarchy for the Telegram bridge."""

from __future__ import annotations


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
