"""Protocol interfaces for Telegram transport and credential injection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

ApiResponse = dict[str, Any]


class CredentialProvider(Protocol):
    """Provides egress-swapped credential surrogates without storing tokens on disk."""

    def get_surrogate(self, credential_id: str) -> str:
        """Return the unescaped credential surrogate for URL path interpolation."""
        ...

    def read_json_response(self, response: Any) -> ApiResponse:
        """Decode a JSON HTTP response from the Telegram API."""
        ...


class TelegramTransport(Protocol):
    """Abstract Telegram Bot API client protocol for isolated testing and DI."""

    def call(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: int | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        """Execute a JSON Bot API call with owner firewall and response tracking."""
        ...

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
        """Upload a single media/document file via multipart/form-data."""
        ...

    def upload_album(
        self,
        chat_id: int | str,
        media: Sequence[Mapping[str, Any]],
        file_paths: Sequence[Path],
        extra_fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        """Upload a media group album (<= 10 items) via multipart/form-data."""
        ...

    def download_file(self, file_id: str, out_path: Path) -> ApiResponse:
        """Download a Telegram file by file_id with 20 MB cap and safe path checks."""
        ...
