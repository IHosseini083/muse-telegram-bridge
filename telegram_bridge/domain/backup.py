"""Owner-only Muse memory backup engine, verifier, atomic importer, and scheduler.

Security & honesty boundaries:
- Standard library only; zero network calls beyond the bridge's Telegram transport.
- Secret scan matches known patterns only; it is NOT a guarantee against arbitrary secrets.
- MANIFEST.sha256 detects corruption/bit-rot (not tampering — there is no signature).
  Only restore backup archives from sources you trust.
- Executable code files (.py/.sh/.js/etc.) are NEVER written on import without an
  explicit second owner confirmation listing them.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import html
import io
import json
import logging
import os
import re
import secrets
import shutil
import stat
import threading
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from telegram_bridge.config import (
    BACKUP_LATE_THRESHOLD_S,
    BACKUP_TIERS,
    DEFAULT_BACKUP_KEEP_N,
    DEFAULT_BACKUP_TIMEZONE,
    BridgeConfig,
    is_backup_enabled,
    is_backup_env_disabled,
    normalize_backup_settings,
)
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.reminders import VALID_RECURRENCES, compute_next_occurrence
from telegram_bridge.domain.security import (
    NAMED_SECRET_PATTERNS,
    SecretGuard,
    is_code_file,
)
from telegram_bridge.errors import classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.models import ButtonRows
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t, to_persian_digits
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode, try_file_lock
from telegram_bridge.state.store import StateStore, _fsync_dir
from telegram_bridge.transport.client import is_quiet_time
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport
from telegram_bridge.tz import format_tz_label, format_utc_offset, validate_timezone

_LOGGER = get_logger("telegram_bridge.backup")

VITAL_ROOT_FILES: frozenset[str] = frozenset(
    {
        "MEMORY.md",
        "USER.md",
        "IDENTITY.md",
        "SOUL.md",
        "AGENTS.md",
        "TOOLS.md",
        "PROACTIVE_PREFERENCES.md",
    }
)
ARCHIVE_META_NAMES: frozenset[str] = frozenset(
    {"README.md", "MANIFEST.sha256", "EXPORT.json", "SCHEDULES.md"}
)
BACKUP_MAX_ENTRIES: int = 5000
BACKUP_MAX_FILE_BYTES: int = 10 * 1024 * 1024  # 10 MB
BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES: int = 200 * 1024 * 1024  # 200 MB
BACKUP_RATIO_CHECK_MIN_BYTES: int = 64 * 1024  # 64 KB
BACKUP_MAX_COMPRESSION_RATIO: float = 100.0
_READ_CHUNK_BYTES: int = 64 * 1024

_FORBIDDEN_DIRS: frozenset[str] = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "env",
        ".env",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".cache",
        "htmlcov",
        ".eggs",
        "vault",
        "secure-vault",
        "secure_vault",
        "secrets",
        "transcripts",
        "chat-transcripts",
        "media",
        "voice",
        "downloads",
    }
)

_FORBIDDEN_FILE_GLOBS: tuple[str, ...] = (
    "config.local.json",
    "*.local.json",
    "*.local.toml",
    "*.local.yaml",
    "*.local.yml",
    ".env",
    ".env.*",
    "*.env",
    "*secret*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_ecdsa.*",
    "id_dsa",
    "id_dsa.*",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".dockerconfigjson",
    "*credential*",
    "service-account*.json",
    "service_account*.json",
    "auth.json",
    "oauth*.json",
    "tokens.json",
    "token.json",
    "cookies.txt",
    "cookies.json",
    "vault.*",
    "*.vault",
    ".pii-denylist*",
    "state.json",
    # Build / compiled artifacts
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.so",
    "*.dll",
    "*.dylib",
    "*.o",
    "*.a",
    "*.exe",
    "*.whl",
    "*.egg",
    # Media & archives
    "*.mp4",
    "*.mov",
    "*.mkv",
    "*.avi",
    "*.webm",
    "*.mp3",
    "*.ogg",
    "*.oga",
    "*.opus",
    "*.wav",
    "*.flac",
    "*.m4a",
    "*.aac",
    "*.jpg",
    "*.jpeg",
    "*.png",
    "*.gif",
    "*.webp",
    "*.bmp",
    "*.tiff",
    "*.heic",
    "*.ico",
    "*.zip",
    "*.tar",
    "*.gz",
    "*.tgz",
    "*.bz2",
    "*.xz",
    "*.7z",
    "*.rar",
)

_MANIFEST_LINE_RE = re.compile(r"^([0-9a-f]{64})  (\d+)  (.+)$")

_FA_WEEKDAYS: tuple[str, ...] = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
    "شنبه",
    "یک‌شنبه",
)
_EN_WEEKDAYS: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_FA_MONTHS: tuple[str, ...] = (
    "",
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)
_EN_MONTHS: tuple[str, ...] = (
    "",
    "Farvardin",
    "Ordibehesht",
    "Khordad",
    "Tir",
    "Mordad",
    "Shahrivar",
    "Mehr",
    "Aban",
    "Azar",
    "Dey",
    "Bahman",
    "Esfand",
)

_BACKUP_NAME_RE = re.compile(r"^muse-backup-[A-Za-z0-9._-]+\.zip$")
_RESTORE_CAPTION_KEYWORDS: tuple[str, ...] = ("restore", "بازیابی", "ریستور", "بکاپ", "backup")

# Reuse SecretGuard's shared named-pattern registry (does NOT store matched secret text).
BACKUP_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = NAMED_SECRET_PATTERNS


@dataclass(frozen=True, slots=True)
class BackupTimestampInfo:
    """Jalali + Gregorian display and filename timestamp components."""

    filename_stamp: str
    jalali_iso: str
    gregorian_iso: str
    jalali_human_fa: str
    jalali_human_en: str
    tz_name: str
    utc_offset: str
    tz_label: str
    is_fallback: bool = False

    def human(self, lang: str) -> str:
        return self.jalali_human_fa if lang == "fa" else self.jalali_human_en

    def human_with_tz(self, lang: str) -> str:
        if self.is_fallback:
            fb = t("backup.tz.fallback_suffix", lang)
            return f"{self.human(lang)} ({bidi_ltr(self.tz_label)} — {fb})"
        return f"{self.human(lang)} ({bidi_ltr(self.tz_label)})"


@dataclass(frozen=True, slots=True)
class SecretHit:
    """Content-free secret scan hit (file + pattern + count + tier + plain reason)."""

    file: str
    pattern: str
    count: int
    action: Literal["abort", "exclude"] = "abort"
    reason: str = "definite_credential"


@dataclass(frozen=True, slots=True)
class StoredBackupInfo:
    """Metadata for a stored `muse-backup-*.zip` under `<muse_home>/workspace/backup/`."""

    id: str
    name: str
    path: Path
    size_bytes: int
    mtime_ts: float
    tier: str


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Outcome of building a backup zip archive."""

    ok: bool
    path: Path | None = None
    filename: str = ""
    tier: str = "vital"
    file_count: int = 0
    total_uncompressed_bytes: int = 0
    zip_bytes: int = 0
    code_files: tuple[str, ...] = ()
    secret_hits: tuple[SecretHit, ...] = ()
    excluded_files: tuple[SecretHit, ...] = ()
    error: str = ""
    created_at_ts: float = 0.0
    partial_file_exists: bool = False


def format_elapsed_duration(seconds: float, lang: str) -> str:
    """Format elapsed seconds compactly without inventing percentages."""
    secs = max(0, int(seconds))
    mins, rem_s = divmod(secs, 60)
    hrs, rem_m = divmod(mins, 60)
    if hrs > 0:
        raw = f"{hrs}h {rem_m:02d}m"
    elif mins > 0:
        raw = f"{mins}m {rem_s:02d}s"
    else:
        raw = f"{secs}s"
    return bidi_ltr(raw) if lang == "fa" else raw


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """Outcome of full archive verification (caps, manifest, paths, secrets)."""

    ok: bool
    problems: tuple[str, ...] = ()
    secret_hits: tuple[SecretHit, ...] = ()
    tier: str = "vital"
    export_meta: dict[str, Any] = field(default_factory=dict)
    data_files: dict[str, bytes] = field(default_factory=dict)
    code_files: tuple[str, ...] = ()
    has_schedules_md: bool = False
    total_uncompressed_bytes: int = 0


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Outcome of atomic restore import with pre-import backup and rollback."""

    ok: bool
    written_files: tuple[str, ...] = ()
    skipped_code_files: tuple[str, ...] = ()
    pre_import_dir: Path | None = None
    backed_up_count: int = 0
    rolled_back: bool = False
    problems: tuple[str, ...] = ()
    secret_hits: tuple[SecretHit, ...] = ()
    error: str = ""


@dataclass(frozen=True, slots=True)
class BackupRunResult:
    """Outcome of a single manual or scheduled `BackupService.run_backup()` invocation."""

    ok: bool
    coalesced: bool = False
    rate_limited: bool = False
    disabled: bool = False
    oversized: bool = False
    secret_aborted: bool = False
    export: ExportResult | None = None
    pruned: tuple[str, ...] = ()
    error: str = ""


# ---------- Jalali Calendar & Formatting ----------


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date `(gy, gm, gd)` to Solar Hijri `(jy, jm, jd)` (stdlib only)."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def _valid_tz_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        validate_timezone(cleaned)
        return cleaned
    except Exception:
        return None


def resolve_backup_timezone(
    settings: Mapping[str, Any],
    *,
    default_tz: str = "",
) -> tuple[str, Literal["user_set", "detected", "fallback"]]:
    """Resolve backup timezone with strict precedence: user-set -> detected -> UTC fallback."""
    raw_bkp = settings.get("backup")
    bkp_map = raw_bkp if isinstance(raw_bkp, Mapping) else {}
    bkp_src = str(bkp_map.get("timezone_source") or "").strip().lower()

    # 1. Explicit user-set timezone (settings.backup.timezone when user-set, or settings.timezone)
    if bkp_src == "user_set":
        tz = _valid_tz_or_none(bkp_map.get("timezone"))
        if tz is not None:
            return tz, "user_set"
    user_tz = _valid_tz_or_none(settings.get("timezone"))
    if user_tz is not None:
        # Distinguish config-seeded default_tz from an explicit user timezone setting.
        if bkp_src == "detected" and default_tz and user_tz == default_tz.strip():
            return user_tz, "detected"
        return user_tz, "user_set"

    # 2. Detected timezone (settings.detected_timezone, backup detected, or configured default_tz)
    detected_tz = _valid_tz_or_none(settings.get("detected_timezone"))
    if detected_tz is not None:
        return detected_tz, "detected"
    if bkp_src == "detected":
        tz = _valid_tz_or_none(bkp_map.get("timezone"))
        if tz is not None:
            return tz, "detected"
    env_tz = _valid_tz_or_none(default_tz)
    if env_tz is not None:
        return env_tz, "detected"

    # 3. Honest UTC fallback
    return "UTC", "fallback"


def format_backup_timestamps(
    ts: float,
    tz_name: str = DEFAULT_BACKUP_TIMEZONE,
    *,
    is_fallback: bool = False,
) -> BackupTimestampInfo:
    """Format a UTC epoch timestamp into Jalali + Gregorian labels and active TZ offset."""
    candidate = (tz_name or "").strip()
    fell_back = bool(is_fallback)
    if not candidate:
        zone = ZoneInfo("UTC")
        eff_tz = "UTC"
        fell_back = True
    else:
        try:
            zone = validate_timezone(candidate)
            eff_tz = candidate
        except Exception:
            zone = ZoneInfo("UTC")
            eff_tz = "UTC"
            fell_back = True
    dt = datetime.fromtimestamp(float(ts), zone)
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    wd = dt.weekday()
    hhmm = dt.strftime("%H:%M")
    filename_stamp = (
        f"{jy:04d}-{jm:02d}-{jd:02d}_{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"-{dt.hour:02d}{dt.minute:02d}"
    )
    jalali_iso = f"{jy:04d}-{jm:02d}-{jd:02d}"
    gregorian_iso = dt.strftime("%Y-%m-%d %H:%M")
    jalali_human_fa = (
        f"{_FA_WEEKDAYS[wd]} {to_persian_digits(str(jd))} {_FA_MONTHS[jm]} "
        f"{to_persian_digits(str(jy))}، ساعت {to_persian_digits(hhmm)}"
    )
    jalali_human_en = f"{_EN_WEEKDAYS[wd]} {jd} {_EN_MONTHS[jm]} {jy}, {hhmm}"
    utc_offset = format_utc_offset(dt)
    tz_label = format_tz_label(dt, eff_tz)
    return BackupTimestampInfo(
        filename_stamp=filename_stamp,
        jalali_iso=jalali_iso,
        gregorian_iso=gregorian_iso,
        jalali_human_fa=jalali_human_fa,
        jalali_human_en=jalali_human_en,
        tz_name=eff_tz,
        utc_offset=utc_offset,
        tz_label=tz_label,
        is_fallback=fell_back,
    )


def format_size_bytes(size: int) -> str:
    """Format a byte count cleanly in ASCII (`B`, `KB`, `MB`)."""
    val = max(0, int(size))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.1f} KB"
    return f"{val / (1024 * 1024):.1f} MB"


def backup_dir_for_home(muse_home: Path) -> Path:
    """Return `<muse_home>/workspace/backup`."""
    return muse_home / "workspace" / "backup"


def build_backup_filename(
    ts: float,
    tz_name: str,
    tier: str,
    backup_dir: Path,
) -> str:
    """Build dated Jalali+Gregorian backup filename, avoiding collisions within the same minute."""
    try:
        zone = validate_timezone(tz_name)
    except Exception:
        zone = ZoneInfo(DEFAULT_BACKUP_TIMEZONE)
    dt = datetime.fromtimestamp(float(ts), zone)
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    suffix = "-full" if tier == "full" else ""
    base = (
        f"muse-backup-{jy:04d}-{jm:02d}-{jd:02d}"
        f"_{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"-{dt.hour:02d}{dt.minute:02d}{suffix}"
    )
    candidate = f"{base}.zip"
    if not (backup_dir / candidate).exists():
        return candidate
    with_sec = f"{base}-{dt.second:02d}.zip"
    if not (backup_dir / with_sec).exists():
        return with_sec
    for idx in range(2, 1000):
        numbered = f"{base}-{dt.second:02d}-{idx}.zip"
        if not (backup_dir / numbered).exists():
            return numbered
    return f"{base}-{secrets.token_hex(3)}.zip"


# ---------- Allowlist, Denylist & Code Classification ----------


def _is_forbidden_segment(segment: str) -> bool:
    low = segment.lower()
    if low in _FORBIDDEN_DIRS:
        return True
    if low.startswith(".env"):
        return True
    if "secret" in low:
        return True
    return low.endswith(".egg-info")


def _is_forbidden_filename(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in _FORBIDDEN_FILE_GLOBS)


def is_allowed_archive_path(arcname: str, *, tier: str = "full") -> tuple[bool, str]:
    """Validate an archive member path strictly against path-safety, denylist, and allowlist."""
    if not arcname or "\x00" in arcname or any(ord(ch) < 32 or ord(ch) == 127 for ch in arcname):
        return False, "unsafe_control_chars"
    if "\\" in arcname:
        return False, "unsafe_backslash"
    if arcname.startswith("/") or arcname.endswith("/") or "//" in arcname:
        return False, "unsafe_slash"
    if len(arcname) >= 2 and arcname[1] == ":":
        return False, "unsafe_drive_prefix"

    parts = arcname.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False, "unsafe_traversal"

    # Unconditional denylist (never bypassed by any tier or flag).
    if any(_is_forbidden_segment(part) for part in parts[:-1]):
        return False, "denied_directory"
    if _is_forbidden_filename(parts[-1]):
        return False, "denied_file"

    # Exact allowlist checks.
    eff_tier = tier if tier in BACKUP_TIERS else "full"
    if len(parts) == 1:
        if parts[0] in VITAL_ROOT_FILES:
            return True, ""
        return False, "not_allowlisted"
    if parts[0] == "memory" and parts[-1].lower().endswith(".md"):
        return True, ""
    if parts == ["dreams", "alignment", "derived", "ALIGNMENT_SYNTHESIS.md"]:
        return True, ""
    if len(parts) >= 3 and parts[0] == "workspace" and parts[1] == "custom-skills":
        return True, ""
    if len(parts) >= 3 and parts[0] == "workspace" and parts[1] == "custom-connectors":
        return True, ""
    if (
        len(parts) == 4
        and parts[0] == "workspace"
        and parts[1] == "goals"
        and parts[3] == "GOAL.md"
    ):
        return True, ""
    if parts == ["config", "skills.yaml"]:
        return True, ""
    if eff_tier == "full":
        if (
            len(parts) >= 5
            and parts[0] == "workspace"
            and parts[1] == "goals"
            and parts[3] == "files"
        ):
            return True, ""
        if (
            len(parts) == 3
            and parts[0] == "workspace"
            and parts[1] == "notes"
            and parts[2].lower().endswith(".md")
        ):
            return True, ""
    return False, "not_allowlisted"


# ---------- Secret Scanner ----------


def scan_entries_smart(
    entries: Iterable[tuple[str, bytes]],
    *,
    secret_guard: SecretGuard | None = None,
) -> tuple[list[SecretHit], list[SecretHit]]:
    """Scan `(arcname, raw_bytes)` pairs returning `(abort_hits, exclude_hits)`."""
    guard = secret_guard if secret_guard is not None else SecretGuard()
    abort_hits: list[SecretHit] = []
    exclude_hits: list[SecretHit] = []
    for name, data in entries:
        for finding in guard.scan_bytes_smart(
            data, filename=name, is_code=is_code_file(name, data)
        ):
            hit = SecretHit(
                file=name,
                pattern=finding.pattern,
                count=finding.count,
                action=finding.action,
                reason=finding.reason,
            )
            if finding.action == "abort":
                abort_hits.append(hit)
            else:
                exclude_hits.append(hit)
    return abort_hits, exclude_hits


def scan_entries_for_secrets(
    entries: Iterable[tuple[str, bytes]],
    *,
    secret_guard: SecretGuard | None = None,
) -> list[SecretHit]:
    """Scan `(arcname, raw_bytes)` pairs via SecretGuard (file+pattern+reason only)."""
    abort_hits, exclude_hits = scan_entries_smart(entries, secret_guard=secret_guard)
    return abort_hits + exclude_hits


def _reason_label(reason: str, lang: str) -> str:
    key = f"secret.reason.{reason}"
    label = t(key, lang)
    return label if label != key else reason


def format_secret_hits(
    hits: Iterable[SecretHit], *, limit: int = 8, lang: str | None = None
) -> str:
    """Format secret hits strictly as file + pattern (+ optional reason), never values."""
    items = list(hits)
    lines: list[str] = []
    for hit in items[:limit]:
        base = (
            f"• <code>{bidi_ltr(html.escape(hit.file))}</code> — "
            f"<code>{bidi_ltr(html.escape(hit.pattern))}</code>"
        )
        if lang is not None:
            reason_txt = html.escape(_reason_label(hit.reason, lang))
            lines.append(f"{base} ({reason_txt})")
        else:
            lines.append(base)
    if len(items) > limit:
        lines.append(f"• … +{len(items) - limit} (total: {len(items)})")
    return "\n".join(lines)


# ---------- File Collection & SCHEDULES.md ----------


def _has_symlink_component(root: Path, rel_posix: str) -> bool:
    cur = root
    if cur.is_symlink():
        return True
    for part in rel_posix.split("/"):
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _walk_dir_safe(
    muse_home: Path,
    home_real: Path,
    base_dir: Path,
    *,
    tier: str,
    seen: set[str],
    out: list[tuple[str, Path]],
) -> None:
    if not base_dir.exists() or base_dir.is_symlink() or not base_dir.is_dir():
        return
    try:
        base_real = base_dir.resolve(strict=False)
    except OSError:
        return
    if not base_real.is_relative_to(home_real):
        return
    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        dp = Path(dirpath)
        # Prune forbidden dirs and symlinked dirs before descending.
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            child = dp / dname
            if child.is_symlink():
                continue
            if _is_forbidden_segment(dname):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            fpath = dp / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                rel_posix = fpath.relative_to(muse_home).as_posix()
                resolved = fpath.resolve(strict=False)
            except (OSError, ValueError):
                continue
            if not resolved.is_relative_to(home_real):
                continue
            if _has_symlink_component(muse_home, rel_posix):
                continue
            allowed, _reason = is_allowed_archive_path(rel_posix, tier=tier)
            if not allowed or rel_posix in seen:
                continue
            seen.add(rel_posix)
            out.append((rel_posix, fpath))


def collect_backup_files(muse_home: Path, tier: str = "vital") -> list[tuple[str, Path]]:
    """Collect deduplicated, symlink-safe, allowlisted `(rel_posix, abs_path)` entries."""
    eff_tier = tier if tier in BACKUP_TIERS else "vital"
    if not muse_home.exists() or muse_home.is_symlink() or not muse_home.is_dir():
        return []
    home_real = muse_home.resolve(strict=False)
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []

    def _add_single(rel_posix: str) -> None:
        if rel_posix in seen:
            return
        if _has_symlink_component(muse_home, rel_posix):
            return
        candidate = muse_home / rel_posix
        if candidate.is_symlink() or not candidate.is_file():
            return
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            return
        if not resolved.is_relative_to(home_real):
            return
        allowed, _reason = is_allowed_archive_path(rel_posix, tier=eff_tier)
        if not allowed:
            return
        seen.add(rel_posix)
        out.append((rel_posix, candidate))

    for root_name in sorted(VITAL_ROOT_FILES):
        _add_single(root_name)

    _add_single("dreams/alignment/derived/ALIGNMENT_SYNTHESIS.md")
    _add_single("config/skills.yaml")

    _walk_dir_safe(muse_home, home_real, muse_home / "memory", tier=eff_tier, seen=seen, out=out)
    _walk_dir_safe(
        muse_home,
        home_real,
        muse_home / "workspace" / "custom-skills",
        tier=eff_tier,
        seen=seen,
        out=out,
    )
    _walk_dir_safe(
        muse_home,
        home_real,
        muse_home / "workspace" / "custom-connectors",
        tier=eff_tier,
        seen=seen,
        out=out,
    )

    goals_dir = muse_home / "workspace" / "goals"
    if goals_dir.is_dir() and not goals_dir.is_symlink():
        for entry in sorted(goals_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            goal_rel = f"workspace/goals/{entry.name}/GOAL.md"
            _add_single(goal_rel)
            if eff_tier == "full":
                _walk_dir_safe(
                    muse_home,
                    home_real,
                    entry / "files",
                    tier=eff_tier,
                    seen=seen,
                    out=out,
                )

    if eff_tier == "full":
        notes_dir = muse_home / "workspace" / "notes"
        if notes_dir.is_dir() and not notes_dir.is_symlink():
            for entry in sorted(notes_dir.iterdir()):
                if entry.is_symlink() or not entry.is_file():
                    continue
                if entry.name.lower().endswith(".md"):
                    _add_single(f"workspace/notes/{entry.name}")

    out.sort(key=lambda pair: pair[0])
    return out


def render_schedules_manifest(
    store: StateStore,
    backup_cfg: Mapping[str, Any],
    tz_name: str,
    *,
    now_ts: float | None = None,
) -> str:
    """Render a readable `SCHEDULES.md` manifest with manual recreation instructions."""
    tz_info = format_backup_timestamps(time.time() if now_ts is None else now_ts, tz_name)
    lines: list[str] = [
        "# Muse Schedules Manifest",
        "",
        "Live scheduled jobs and daemon timers cannot be restored by raw file copy.",
        "Use the commands below in your private Telegram chat with the bridge to recreate them.",
        "",
        "## Bridge Backup Schedule",
        "",
    ]
    mode = str(backup_cfg.get("schedule_mode") or "off")
    tier = str(backup_cfg.get("tier") or "vital")
    keep_n = int(backup_cfg.get("keep_n") or DEFAULT_BACKUP_KEEP_N)
    send_zip = bool(backup_cfg.get("send_zip", True))
    lines.append(f"- Mode: `{mode}`")
    lines.append(f"- Timezone: `{tz_info.tz_label}`")
    lines.append(f"- Tier: `{tier}`")
    lines.append(f"- Retention keep-N: `{keep_n}`")
    lines.append(f"- Send zip attachment: `{'on' if send_zip else 'off'}`")
    if mode == "interval":
        hrs = int(backup_cfg.get("interval_hours") or 24)
        lines.append(f"- Interval hours: `{hrs}`")
        lines.append(f"- Recreate: `/backup schedule every {hrs}`")
    elif mode == "daily":
        dt_str = str(backup_cfg.get("daily_time") or "03:00")
        lines.append(f"- Daily time: `{dt_str}`")
        lines.append(f"- Recreate: `/backup schedule daily {dt_str}`")
    elif mode == "weekly":
        wd = int(backup_cfg.get("weekly_day") or 4)
        wt = str(backup_cfg.get("weekly_time") or "03:00")
        wd_name = _EN_WEEKDAYS[wd % 7].lower()
        lines.append(f"- Weekly: `{wd_name} {wt}`")
        lines.append(f"- Recreate: `/backup schedule weekly {wd_name} {wt}`")
    else:
        lines.append("- Recreate: `/backup schedule off`")

    lines.extend(["", "## Active `/schedule` Agent Jobs", ""])
    raw_jobs = store.read_list(store.paths.schedules)
    active_jobs = [r for r in raw_jobs if isinstance(r, Mapping) and not r.get("done")]
    if not active_jobs:
        lines.append("_No active scheduled agent jobs found._")
    else:
        for job in active_jobs:
            jid = str(job.get("id") or "")
            prompt = " ".join(str(job.get("prompt") or "").split())[:200]
            recur = str(job.get("recurrence") or "once")
            paused = bool(job.get("paused", False))
            hour = job.get("recur_hour")
            minute = job.get("recur_minute")
            clock = (
                f"{int(hour):02d}:{int(minute):02d}"
                if isinstance(hour, int) and isinstance(minute, int)
                else "n/a"
            )
            status = "paused" if paused else "active"
            lines.append(f"- **{jid}** (`{recur}`, clock `{clock}`, `{status}`): {prompt}")
            if recur == "daily" and clock != "n/a":
                lines.append(f"  - Recreate: `/schedule daily {clock} {prompt}`")
            elif recur == "weekdays" and clock != "n/a":
                lines.append(f"  - Recreate: `/schedule weekdays {clock} {prompt}`")
            elif recur == "weekly" and clock != "n/a":
                wd_raw = job.get("recur_weekday")
                wd_lbl = _EN_WEEKDAYS[int(wd_raw) % 7].lower() if isinstance(wd_raw, int) else "mon"
                lines.append(f"  - Recreate: `/schedule weekly {wd_lbl} {clock} {prompt}`")

    lines.append("")
    return "\n".join(lines)


def _render_archive_readme(ts_info: BackupTimestampInfo, tier: str) -> str:
    return (
        f"# Muse Memory Backup — {ts_info.jalali_iso} ({ts_info.gregorian_iso}, "
        f"{ts_info.tz_label})\n\n"
        f"- Tier: `{tier}`\n"
        f"- Created: {ts_info.jalali_human_en} ({ts_info.tz_label}, {ts_info.gregorian_iso})\n\n"
        "## Restore\n\n"
        "Send this zip document to your private Muse Telegram bot. "
        "The bot verifies the manifest, path allowlist, size caps, and secret scan, "
        "then asks for explicit confirmation before writing anything. "
        "Executable code files (`.py`, `.sh`, `.js`, etc.) require a second explicit "
        "confirmation listing them.\n\n"
        "## Security Limits (Read Honestly)\n\n"
        "- The secret scan checks **known patterns only**; it is not a guarantee against "
        "arbitrary or unrecognized secrets.\n"
        "- `MANIFEST.sha256` detects **corruption**, not tampering (there is no cryptographic "
        "signature). Only restore backup archives you trust.\n"
        "- Live scheduled jobs cannot be restored by raw file copy; see `SCHEDULES.md`.\n"
    )


def _build_manifest_bytes(entries: Mapping[str, bytes]) -> bytes:
    lines: list[str] = []
    for name in sorted(entries.keys()):
        if name == "MANIFEST.sha256":
            continue
        data = entries[name]
        digest = hashlib.sha256(data).hexdigest()
        lines.append(f"{digest}  {len(data)}  {name}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _write_zip_atomic(target_path: Path, entries: Mapping[str, bytes]) -> int:
    ensure_private_dir(target_path.parent)
    tmp_path = target_path.parent / f".{target_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in sorted(entries.keys()):
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                zf.writestr(info, entries[name])
        with open(tmp_path, "rb") as handle:
            os.fsync(handle.fileno())
        set_private_mode(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
        set_private_mode(target_path, 0o600)
        _fsync_dir(target_path.parent)
        return target_path.stat().st_size
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def export_backup_zip(
    muse_home: Path,
    *,
    output_dir: Path | None = None,
    tier: str = "vital",
    tz_name: str = DEFAULT_BACKUP_TIMEZONE,
    schedules_md: str = "",
    now_ts: float | None = None,
    secret_guard: SecretGuard | None = None,
    on_stage: Callable[[str, int | None], None] | None = None,
) -> ExportResult:
    """Build a verified, secret-scanned, atomic backup zip for `muse_home`."""
    eff_tier = tier if tier in BACKUP_TIERS else "vital"
    current_ts = time.time() if now_ts is None else float(now_ts)
    out_dir = output_dir if output_dir is not None else backup_dir_for_home(muse_home)

    if on_stage is not None:
        on_stage("scanning", None)

    collected = collect_backup_files(muse_home, tier=eff_tier)
    # Reserve slots for README.md, SCHEDULES.md, EXPORT.json, MANIFEST.sha256.
    meta_overhead = 4
    if len(collected) + meta_overhead > BACKUP_MAX_ENTRIES:
        return ExportResult(
            ok=False,
            tier=eff_tier,
            error="entry_limit_exceeded",
            created_at_ts=current_ts,
        )

    data_entries: dict[str, bytes] = {}
    total_bytes = 0
    for rel_posix, abs_path in collected:
        try:
            st = abs_path.lstat()
        except OSError as exc:
            return ExportResult(
                ok=False,
                tier=eff_tier,
                error=f"read_failed:{exc}",
                created_at_ts=current_ts,
            )
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > BACKUP_MAX_FILE_BYTES:
            return ExportResult(
                ok=False,
                tier=eff_tier,
                error=f"file_too_large:{rel_posix}",
                created_at_ts=current_ts,
            )
        total_bytes += st.st_size
        if total_bytes > BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES:
            return ExportResult(
                ok=False,
                tier=eff_tier,
                error="total_size_exceeded",
                created_at_ts=current_ts,
            )
        try:
            raw = abs_path.read_bytes()
        except OSError as exc:
            return ExportResult(
                ok=False,
                tier=eff_tier,
                error=f"read_failed:{exc}",
                created_at_ts=current_ts,
            )
        if len(raw) > BACKUP_MAX_FILE_BYTES:
            return ExportResult(
                ok=False,
                tier=eff_tier,
                error=f"file_too_large:{rel_posix}",
                created_at_ts=current_ts,
            )
        data_entries[rel_posix] = raw

    ts_info = format_backup_timestamps(current_ts, tz_name)
    sched_bytes = (
        schedules_md
        if schedules_md
        else (
            "# Muse Schedules Manifest\n\n_No schedule metadata supplied during direct export._\n"
        )
    ).encode("utf-8")

    # Smart context-aware secret scan runs across ALL files AND SCHEDULES.md before writing bytes.
    scan_targets: list[tuple[str, bytes]] = list(data_entries.items())
    scan_targets.append(("SCHEDULES.md", sched_bytes))
    abort_hits, exclude_hits = scan_entries_smart(scan_targets, secret_guard=secret_guard)
    # Never silently drop generated SCHEDULES.md; escalate any hit on it to abort.
    promoted_abort = [h for h in exclude_hits if h.file == "SCHEDULES.md"]
    if promoted_abort:
        abort_hits.extend(promoted_abort)
        exclude_hits = [h for h in exclude_hits if h.file != "SCHEDULES.md"]
    if abort_hits:
        return ExportResult(
            ok=False,
            tier=eff_tier,
            secret_hits=tuple(abort_hits),
            excluded_files=tuple(exclude_hits),
            error="secret_scan_aborted",
            created_at_ts=current_ts,
        )

    if exclude_hits:
        excluded_names = {h.file for h in exclude_hits}
        for ex_name in excluded_names:
            removed = data_entries.pop(ex_name, None)
            if removed is not None:
                total_bytes -= len(removed)
        total_bytes = max(0, total_bytes)

    if on_stage is not None:
        on_stage("compressing", len(data_entries))

    code_files = sorted(name for name, raw in data_entries.items() if is_code_file(name, raw))
    readme_bytes = _render_archive_readme(ts_info, eff_tier).encode("utf-8")
    export_meta: dict[str, Any] = {
        "schema_version": 1,
        "tool": "muse-telegram-bridge",
        "tier": eff_tier,
        "created_at_utc": round(current_ts, 3),
        "created_at_iso": ts_info.gregorian_iso,
        "created_at_jalali": ts_info.jalali_iso,
        "timezone": ts_info.tz_name,
        "utc_offset": ts_info.utc_offset,
        "data_files_count": len(data_entries),
        "code_files": code_files,
        "has_schedules_md": True,
    }
    if exclude_hits:
        export_meta["excluded_files"] = [
            {"file": h.file, "pattern": h.pattern, "reason": h.reason} for h in exclude_hits
        ]
    export_json_bytes = json.dumps(export_meta, ensure_ascii=False, indent=2).encode("utf-8")

    all_entries: dict[str, bytes] = dict(data_entries)
    all_entries["README.md"] = readme_bytes
    all_entries["SCHEDULES.md"] = sched_bytes
    all_entries["EXPORT.json"] = export_json_bytes
    manifest_bytes = _build_manifest_bytes(all_entries)
    all_entries["MANIFEST.sha256"] = manifest_bytes

    ensure_private_dir(out_dir)
    filename = build_backup_filename(current_ts, tz_name, eff_tier, out_dir)
    target_path = out_dir / filename
    try:
        zip_size = _write_zip_atomic(target_path, all_entries)
    except OSError as exc:
        partial_exists = target_path.exists() or any(out_dir.glob(f".{filename}.tmp.*"))
        return ExportResult(
            ok=False,
            tier=eff_tier,
            excluded_files=tuple(exclude_hits),
            error=f"write_failed:{exc}",
            created_at_ts=current_ts,
            partial_file_exists=partial_exists,
        )

    return ExportResult(
        ok=True,
        path=target_path,
        filename=filename,
        tier=eff_tier,
        file_count=len(data_entries),
        total_uncompressed_bytes=total_bytes,
        zip_bytes=zip_size,
        code_files=tuple(code_files),
        excluded_files=tuple(exclude_hits),
        created_at_ts=current_ts,
    )


def _measure_zip_bytes(entries: Mapping[str, bytes]) -> int:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(entries.keys()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, entries[name])
    return buf.tell()


def split_backup_zip(
    zip_path: Path,
    out_dir: Path,
    *,
    max_part_bytes: int,
    secret_guard: SecretGuard | None = None,
) -> list[Path]:
    """Split a verified backup zip into independently-verifiable sub-zips <= `max_part_bytes`."""
    ver = verify_backup_zip(zip_path, secret_guard=secret_guard)
    if not ver.ok:
        raise ValueError(f"cannot split invalid backup zip: {', '.join(ver.problems)}")
    limit = max(2048, int(max_part_bytes))
    ensure_private_dir(out_dir)

    sched_bytes: bytes | None = None
    with zipfile.ZipFile(zip_path, "r") as zf:
        if "SCHEDULES.md" in zf.namelist():
            sched_bytes = zf.read("SCHEDULES.md")

    items = sorted(ver.data_files.items(), key=lambda kv: kv[0])
    if not items:
        return [zip_path]

    batches: list[dict[str, bytes]] = []
    current_batch: dict[str, bytes] = {}
    base_meta = dict(ver.export_meta)
    dummy_readme = b"# Muse Memory Backup (Split Part)\n"

    def _estimate_batch_size(batch: Mapping[str, bytes], is_first: bool) -> int:
        sample: dict[str, bytes] = dict(batch)
        sample["README.md"] = dummy_readme
        if is_first and sched_bytes is not None:
            sample["SCHEDULES.md"] = sched_bytes
        meta = {**base_meta, "part": 1, "total_parts": 99, "data_files_count": len(batch)}
        sample["EXPORT.json"] = json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")
        sample["MANIFEST.sha256"] = _build_manifest_bytes(sample)
        return _measure_zip_bytes(sample)

    for name, raw in items:
        candidate = {**current_batch, name: raw}
        est = _estimate_batch_size(candidate, is_first=(len(batches) == 0))
        if est <= limit:
            current_batch = candidate
            continue
        if not current_batch:
            raise ValueError(f"single entry exceeds split limit: {name}")
        batches.append(current_batch)
        single = {name: raw}
        if _estimate_batch_size(single, is_first=False) > limit:
            raise ValueError(f"single entry exceeds split limit: {name}")
        current_batch = single
    if current_batch:
        batches.append(current_batch)

    total_parts = len(batches)
    stem = zip_path.stem
    out_paths: list[Path] = []
    for idx, batch in enumerate(batches, start=1):
        part_entries: dict[str, bytes] = dict(batch)
        part_entries["README.md"] = (
            f"# Muse Memory Backup — Part {idx} of {total_parts}\n\n"
            "Each part is independently verified with MANIFEST.sha256.\n"
        ).encode()
        if idx == 1 and sched_bytes is not None:
            part_entries["SCHEDULES.md"] = sched_bytes
        part_code = sorted(name for name, raw in batch.items() if is_code_file(name, raw))
        part_meta = {
            **base_meta,
            "data_files_count": len(batch),
            "code_files": part_code,
            "part": idx,
            "total_parts": total_parts,
            "has_schedules_md": (idx == 1 and sched_bytes is not None),
        }
        part_entries["EXPORT.json"] = json.dumps(part_meta, ensure_ascii=False, indent=2).encode(
            "utf-8"
        )
        part_entries["MANIFEST.sha256"] = _build_manifest_bytes(part_entries)
        part_path = out_dir / f"{stem}-part{idx}of{total_parts}.zip"
        _write_zip_atomic(part_path, part_entries)
        out_paths.append(part_path)
    return out_paths


# ---------- Storage Listing & Retention Pruning ----------


def _backup_id_for_name(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]


def list_stored_backups(muse_home: Path) -> list[StoredBackupInfo]:
    """List regular non-symlink `muse-backup-*.zip` files newest-first."""
    bdir = backup_dir_for_home(muse_home)
    if not bdir.is_dir() or bdir.is_symlink():
        return []
    found: list[StoredBackupInfo] = []
    for entry in bdir.iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _BACKUP_NAME_RE.match(entry.name):
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        tier = "full" if entry.name.endswith("-full.zip") else "vital"
        found.append(
            StoredBackupInfo(
                id=_backup_id_for_name(entry.name),
                name=entry.name,
                path=entry,
                size_bytes=st.st_size,
                mtime_ts=st.st_mtime,
                tier=tier,
            )
        )
    found.sort(key=lambda item: (item.mtime_ts, item.name), reverse=True)
    return found


def prune_backups(muse_home: Path, keep_n: int) -> list[str]:
    """Prune oldest `muse-backup-*.zip` files, keeping at least the newest (`max(1, keep_n)`)."""
    keep = max(1, int(keep_n))
    stored = list_stored_backups(muse_home)
    removed: list[str] = []
    for info in stored[keep:]:
        try:
            info.path.unlink()
            removed.append(info.name)
        except OSError:
            continue
    return removed


# ---------- Verification & Atomic Import with Rollback ----------


def _read_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    remaining_total: int,
) -> tuple[bytes | None, str]:
    actual_size = 0
    chunks: list[bytes] = []
    try:
        with zf.open(info, "r") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                actual_size += len(chunk)
                if actual_size > BACKUP_MAX_FILE_BYTES:
                    return None, f"file_too_large:{info.filename}"
                if actual_size > remaining_total:
                    return None, "total_size_exceeded"
                chunks.append(chunk)
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, ValueError):
        return None, f"corrupt_entry:{info.filename}"

    if actual_size >= BACKUP_RATIO_CHECK_MIN_BYTES and info.compress_type != zipfile.ZIP_STORED:
        if info.compress_size <= 0:
            return None, f"compression_ratio_exceeded:{info.filename}"
        if (actual_size / info.compress_size) > BACKUP_MAX_COMPRESSION_RATIO:
            return None, f"compression_ratio_exceeded:{info.filename}"

    return b"".join(chunks), ""


def verify_backup_zip(
    zip_path: Path,
    *,
    secret_guard: SecretGuard | None = None,
) -> VerifyResult:
    """Strictly verify archive limits, manifest hashes/sizes, allowlist paths, and secrets."""
    problems: list[str] = []
    if not zip_path.is_file() or zip_path.is_symlink():
        return VerifyResult(ok=False, problems=("missing_or_symlink_zip",))

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError, ValueError):
        return VerifyResult(ok=False, problems=("invalid_zip",))

    files: dict[str, bytes] = {}
    total_uncompressed = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > BACKUP_MAX_ENTRIES:
            return VerifyResult(ok=False, problems=(f"entry_limit_exceeded:{len(infos)}",))

        seen_names: set[str] = set()
        for info in infos:
            fname = info.filename
            if fname in seen_names:
                problems.append(f"duplicate_entry:{fname}")
                continue
            seen_names.add(fname)

            # Reject symlinks encoded inside zip external attributes.
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                problems.append(f"symlink_entry:{fname}")
                continue

            if info.is_dir():
                clean_dir = fname.rstrip("/")
                if (
                    "\\" in clean_dir
                    or clean_dir.startswith("/")
                    or any(p == ".." for p in clean_dir.split("/"))
                ):
                    problems.append(f"unsafe_path:{fname}")
                continue

            # Pre-check header-declared size before streaming.
            if info.file_size > BACKUP_MAX_FILE_BYTES:
                problems.append(f"file_too_large:{fname}")
                continue
            if total_uncompressed + info.file_size > BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES:
                problems.append("total_size_exceeded")
                break

            remaining = BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES - total_uncompressed
            raw, read_err = _read_member_bounded(zf, info, remaining_total=remaining)
            if read_err:
                problems.append(read_err)
                if read_err == "total_size_exceeded":
                    break
                continue
            assert raw is not None
            total_uncompressed += len(raw)
            files[fname] = raw

    if problems:
        return VerifyResult(ok=False, problems=tuple(problems))

    # Parse and strictly enforce MANIFEST.sha256 covering EVERY file including EXPORT.json.
    manifest_raw = files.get("MANIFEST.sha256")
    if manifest_raw is None:
        return VerifyResult(ok=False, problems=("missing_manifest",))
    manifest_text = manifest_raw.decode("utf-8", errors="replace")
    listed: dict[str, tuple[str, int]] = {}
    for raw_line in manifest_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        match = _MANIFEST_LINE_RE.match(raw_line)
        if not match:
            problems.append("malformed_manifest_line")
            continue
        sha_hex, size_str, entry_name = match.group(1), match.group(2), match.group(3)
        if entry_name in listed:
            problems.append(f"duplicate_manifest_entry:{entry_name}")
            continue
        listed[entry_name] = (sha_hex, int(size_str))

    export_raw = files.get("EXPORT.json")
    export_meta: dict[str, Any] = {}
    if export_raw is None:
        problems.append("missing_export_json")
    else:
        if "EXPORT.json" not in listed:
            problems.append("export_json_not_in_manifest")
        try:
            parsed_meta = json.loads(export_raw.decode("utf-8"))
            if isinstance(parsed_meta, dict):
                export_meta = parsed_meta
            else:
                problems.append("invalid_export_json")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            problems.append("invalid_export_json")

    for name, (expected_sha, expected_size) in listed.items():
        data = files.get(name)
        if data is None:
            problems.append(f"missing_file:{name}")
            continue
        if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha:
            problems.append(f"hash_mismatch:{name}")

    for name in sorted(files.keys()):
        if name == "MANIFEST.sha256":
            continue
        if name not in listed:
            problems.append(f"extra_file:{name}")

    declared_tier = str(export_meta.get("tier") or "vital").strip().lower()
    if declared_tier not in BACKUP_TIERS:
        declared_tier = "full"

    data_files: dict[str, bytes] = {}
    for name, data in files.items():
        if name in ARCHIVE_META_NAMES:
            continue
        allowed, reason = is_allowed_archive_path(name, tier=declared_tier)
        if not allowed:
            problems.append(f"{reason}:{name}")
            continue
        data_files[name] = data

    # Secret scan across ALL files in the zip (never reporting matched values).
    secret_hits = scan_entries_for_secrets(sorted(files.items()), secret_guard=secret_guard)
    if secret_hits:
        for hit in secret_hits:
            problems.append(f"secret_hit:{hit.file}:{hit.pattern}")

    if problems:
        return VerifyResult(
            ok=False,
            problems=tuple(problems),
            secret_hits=tuple(secret_hits),
            tier=declared_tier,
            export_meta=export_meta,
            total_uncompressed_bytes=total_uncompressed,
        )

    code_files = sorted(name for name, raw in data_files.items() if is_code_file(name, raw))
    return VerifyResult(
        ok=True,
        tier=declared_tier,
        export_meta=export_meta,
        data_files=data_files,
        code_files=tuple(code_files),
        has_schedules_md=("SCHEDULES.md" in files),
        total_uncompressed_bytes=total_uncompressed,
    )


def _check_dest_safe(muse_home: Path, home_real: Path, rel_posix: str, tier: str) -> str | None:
    cur = muse_home
    if cur.is_symlink():
        return f"symlink_escape:{rel_posix}"
    parts = rel_posix.split("/")
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return f"symlink_escape:{rel_posix}"
    if cur.exists() and cur.is_dir():
        return f"target_is_dir:{rel_posix}"
    try:
        resolved = cur.resolve(strict=False)
    except OSError:
        return f"resolve_failed:{rel_posix}"
    if not resolved.is_relative_to(home_real):
        return f"symlink_escape:{rel_posix}"
    try:
        resolved_rel = resolved.relative_to(home_real).as_posix()
    except ValueError:
        return f"symlink_escape:{rel_posix}"
    allowed, reason = is_allowed_archive_path(resolved_rel, tier=tier)
    if not allowed:
        return f"symlink_escape:{rel_posix}:{reason}"
    return None


def _default_atomic_write(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.bkp.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        set_private_mode(tmp, 0o600)
        os.replace(tmp, dest)
        set_private_mode(dest, 0o600)
        _fsync_dir(dest.parent)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()
        raise


def _allocate_pre_import_dir(muse_home: Path, now_ts: float) -> Path:
    stamp = datetime.fromtimestamp(now_ts).strftime("%Y%m%d-%H%M%S")
    base = backup_dir_for_home(muse_home) / f"pre-import-{stamp}"
    if not base.exists():
        return base
    for idx in range(2, 1000):
        candidate = backup_dir_for_home(muse_home) / f"pre-import-{stamp}-{idx}"
        if not candidate.exists():
            return candidate
    return backup_dir_for_home(muse_home) / f"pre-import-{stamp}-{secrets.token_hex(3)}"


def import_backup_zip(
    zip_path: Path,
    muse_home: Path,
    *,
    include_code: bool = False,
    now_ts: float | None = None,
    write_file_fn: Callable[[Path, bytes], None] | None = None,
    secret_guard: SecretGuard | None = None,
) -> ImportResult:
    """Atomically import a verified backup zip into `muse_home` with automatic rollback."""
    ver = verify_backup_zip(zip_path, secret_guard=secret_guard)
    if not ver.ok:
        return ImportResult(
            ok=False,
            problems=ver.problems,
            secret_hits=ver.secret_hits,
            error="verify_failed",
        )

    code_set = set(ver.code_files)
    skipped_code: list[str] = []
    targets: dict[str, bytes] = {}
    for name in sorted(ver.data_files.keys()):
        if not include_code and name in code_set:
            skipped_code.append(name)
            continue
        targets[name] = ver.data_files[name]

    if muse_home.is_symlink():
        return ImportResult(ok=False, problems=("symlink_escape:home",), error="symlink_escape")
    muse_home.mkdir(parents=True, exist_ok=True)
    home_real = muse_home.resolve(strict=False)

    # Pre-flight symlink & allowlist boundary check on backup dirs and EVERY target.
    for rel_dir in ("workspace", "workspace/backup"):
        cur = muse_home / rel_dir
        if cur.is_symlink():
            return ImportResult(
                ok=False,
                problems=(f"symlink_escape:{rel_dir}",),
                error="symlink_escape",
            )
        if cur.exists() and not cur.resolve(strict=False).is_relative_to(home_real):
            return ImportResult(
                ok=False,
                problems=(f"symlink_escape:{rel_dir}",),
                error="symlink_escape",
            )

    symlink_problems: list[str] = []
    for rel_posix in targets:
        err = _check_dest_safe(muse_home, home_real, rel_posix, ver.tier)
        if err is not None:
            symlink_problems.append(err)
    if symlink_problems:
        return ImportResult(
            ok=False,
            problems=tuple(symlink_problems),
            error="symlink_escape",
        )

    current_ts = time.time() if now_ts is None else float(now_ts)
    pre_import_dir = _allocate_pre_import_dir(muse_home, current_ts)
    ensure_private_dir(backup_dir_for_home(muse_home))
    ensure_private_dir(pre_import_dir)

    # Back up every existing file that will be overwritten BEFORE writing anything.
    existed_before: dict[str, bool] = {}
    backed_up = 0
    try:
        for rel_posix in targets:
            dest = muse_home / rel_posix
            exists = dest.is_file()
            existed_before[rel_posix] = exists
            if exists:
                saved = pre_import_dir / rel_posix
                ensure_private_dir(saved.parent)
                shutil.copy2(dest, saved)
                set_private_mode(saved, 0o600)
                backed_up += 1
    except OSError as exc:
        return ImportResult(
            ok=False,
            pre_import_dir=pre_import_dir,
            backed_up_count=backed_up,
            error=f"pre_import_backup_failed:{exc}",
        )

    writer = write_file_fn if write_file_fn is not None else _default_atomic_write
    written: list[str] = []
    created_dirs: list[Path] = []
    try:
        for rel_posix, data in targets.items():
            dest = muse_home / rel_posix
            # Track directories created so rollback cleans up cleanly.
            missing_parents: list[Path] = []
            parent = dest.parent
            while parent != muse_home and not parent.exists():
                missing_parents.append(parent)
                parent = parent.parent
            for mp in reversed(missing_parents):
                mp.mkdir(parents=True, exist_ok=True)
                created_dirs.append(mp)
            writer(dest, data)
            written.append(rel_posix)
    except Exception as exc:
        # Automatic rollback of every file touched in this import.
        for rel_posix in reversed(written):
            dest = muse_home / rel_posix
            if existed_before.get(rel_posix):
                saved = pre_import_dir / rel_posix
                if saved.is_file():
                    with contextlib.suppress(OSError):
                        _default_atomic_write(dest, saved.read_bytes())
            else:
                with contextlib.suppress(OSError):
                    dest.unlink(missing_ok=True)
        for cdir in reversed(created_dirs):
            with contextlib.suppress(OSError):
                cdir.rmdir()
        return ImportResult(
            ok=False,
            skipped_code_files=tuple(skipped_code),
            pre_import_dir=pre_import_dir,
            backed_up_count=backed_up,
            rolled_back=True,
            error=f"import_write_failed:{exc}",
        )

    return ImportResult(
        ok=True,
        written_files=tuple(written),
        skipped_code_files=tuple(skipped_code),
        pre_import_dir=pre_import_dir,
        backed_up_count=backed_up,
    )


# ---------- Schedule Evaluation ----------


def compute_next_due_ts(backup_cfg: Mapping[str, Any], *, now_ts: float) -> float | None:
    """Compute next due UTC epoch timestamp for backup schedule, or None if disabled/off."""
    if is_backup_env_disabled():
        return None
    cfg = normalize_backup_settings(backup_cfg)
    if not cfg["enabled"]:
        return None
    mode = str(cfg["schedule_mode"])
    if mode == "off":
        return None

    tz_name = str(cfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
    try:
        validate_timezone(tz_name)
    except Exception:
        tz_name = DEFAULT_BACKUP_TIMEZONE

    last_success = float(cfg["last_success_ts"])
    last_sched = float(cfg["last_scheduled_ts"])
    armed = float(cfg["schedule_armed_ts"])
    last_abort = float(cfg["last_abort_ts"])
    last_abort_due = float(cfg["last_abort_due_ts"])

    if mode == "interval":
        interval_s = int(cfg["interval_hours"]) * 3600.0
        base = max(last_success, armed) if (last_success > 0 or armed > 0) else now_ts
        due = base + interval_s
        if last_abort > 0 and last_abort_due >= due:
            return last_abort + interval_s
        return due

    if mode in VALID_RECURRENCES:
        anchor = max(last_sched, last_abort, last_abort_due, armed)
        if anchor <= 0:
            anchor = now_ts
        hhmm_key = "daily_time" if mode == "daily" else "weekly_time"
        parts = str(cfg[hhmm_key]).split(":", 1)
        hour, minute = int(parts[0]), int(parts[1])
        weekday = int(cfg["weekly_day"]) if mode == "weekly" else None
        return compute_next_occurrence(
            mode,
            tz=tz_name,
            after_ts=anchor,
            hour=hour,
            minute=minute,
            weekday=weekday,
        )

    return None


def _is_backup_candidate_doc(doc: Mapping[str, Any], caption: str) -> bool:
    fname = str(doc.get("file_name") or "").strip().lower()
    mime = str(doc.get("mime_type") or "").strip().lower()
    return fname.endswith(".zip") or mime == "application/zip"


def _is_explicit_backup_name_or_caption(file_name: str, caption: str) -> bool:
    low_name = file_name.strip().lower()
    if low_name.startswith(("muse-backup", "muse-memory")):
        return True
    low_cap = caption.strip().lower()
    return any(kw in low_cap for kw in _RESTORE_CAPTION_KEYWORDS)


def _zip_has_backup_markers(zip_path: Path) -> bool:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
        return "MANIFEST.sha256" in names or "EXPORT.json" in names
    except (zipfile.BadZipFile, OSError, ValueError):
        return False


# ---------- Service Layer ----------


class BackupService:
    """Orchestrates manual/scheduled backups, flood limiting, coalescing, and restore flow."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        language: LanguageService,
        send_local_fn: Callable[..., ApiResponse],
        *,
        send_media_fn: Callable[..., ApiResponse] | None = None,
        secret_guard: SecretGuard | None = None,
        clock_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.language = language
        self._send_local = send_local_fn
        self._send_media = send_media_fn
        self.secret_guard = secret_guard if secret_guard is not None else SecretGuard()
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._run_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._active_run: dict[str, Any] | None = None
        self._rate_lock = threading.Lock()
        self._last_chat_op_ts: dict[str, float] = {}
        self._blocked_until_by_chat: dict[str, float] = {}

    @property
    def muse_home(self) -> Path:
        return self.config.muse_home

    def get_config(self) -> dict[str, Any]:
        """Return normalized `settings.backup` merged with bridge defaults."""
        settings = self.store.get_settings()
        tz_name, tz_source = resolve_backup_timezone(settings, default_tz=self.config.timezone)
        bcfg = normalize_backup_settings(
            settings.get("backup"),
            fallback_tz=tz_name,
            fallback_source=tz_source,
        )
        bcfg["timezone"] = tz_name
        bcfg["timezone_source"] = tz_source
        return bcfg

    def is_enabled(self) -> bool:
        """Return True iff neither TG_NO_BACKUP=1 nor settings.backup.enabled=False."""
        return is_backup_enabled(self.store.get_settings())

    def _is_owner_private(self, chat_id: int | str) -> bool:
        return (
            self.config.is_owner_configured
            and not isinstance(chat_id, bool)
            and str(chat_id) == str(self.config.owner_id)
        )

    def _read_state(self) -> dict[str, Any]:
        return self.store.read_dict(self.store.paths.backup_state)

    def _is_quiet_now(self, now_ts: float) -> bool:
        now_dt = datetime.fromtimestamp(float(now_ts), ZoneInfo("UTC"))
        return is_quiet_time(
            self.store.get_settings(),
            default_tz=self.config.timezone,
            now_dt=now_dt,
        )

    def _set_active_run(self, info: dict[str, Any] | None) -> None:
        with self._status_lock:
            self._active_run = dict(info) if info is not None else None
        self.store.update_dict(
            self.store.paths.backup_state,
            lambda cur: {**cur, "active_run": dict(info) if info is not None else None},
        )

    def get_active_run(self) -> dict[str, Any] | None:
        """Return metadata for the currently active backup run, or None when idle."""
        with self._status_lock:
            if self._active_run is not None:
                return dict(self._active_run)
        if not self._run_lock.locked():
            with try_file_lock(self.store.paths.backup_run_lock) as acquired:
                if acquired:
                    return None
        raw = self._read_state().get("active_run")
        return dict(raw) if isinstance(raw, Mapping) and raw.get("running") else None

    def get_last_success_info(self) -> dict[str, Any] | None:
        """Return metadata for the most recent successful backup, if known."""
        raw = self._read_state().get("last_success")
        if isinstance(raw, Mapping) and float(raw.get("ts") or 0.0) > 0.0:
            return dict(raw)
        bcfg = self.get_config()
        last_ts = float(bcfg.get("last_success_ts") or 0.0)
        stored = list_stored_backups(self.muse_home)
        if stored:
            newest = stored[0]
            return {
                "ts": last_ts if last_ts > 0.0 else newest.mtime_ts,
                "size_bytes": newest.size_bytes,
                "tier": newest.tier,
                "filename": newest.name,
            }
        if last_ts > 0.0:
            return {"ts": last_ts, "size_bytes": None, "tier": str(bcfg["tier"]), "filename": ""}
        return None

    def _edit_or_send_status(
        self,
        chat_id: int | str,
        status_msg_id: int | None,
        text: str,
        *,
        buttons: ButtonRows | None = None,
        silent: bool = True,
    ) -> int | None:
        if isinstance(status_msg_id, int) and not isinstance(status_msg_id, bool):
            markup = build_keyboard(
                buttons if buttons is not None else [], limits=self.config.limits
            )
            res = self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_msg_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
                no_log=True,
            )
            if (
                res.get("ok")
                or "message is not modified" in str(res.get("description") or "").lower()
            ):
                return status_msg_id
        send_res = self._send_local(chat_id, text, buttons=buttons, silent=silent)
        raw_res = send_res.get("result")
        if isinstance(raw_res, Mapping):
            mid = raw_res.get("message_id")
            if isinstance(mid, int) and not isinstance(mid, bool):
                return mid
        return status_msg_id

    def _format_coalesced_message(self, ui_lang: str) -> str:
        active = self.get_active_run()
        bcfg = self.get_config()
        tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
        tz_fallback = bcfg.get("timezone_source") == "fallback"
        started_raw = active.get("started_at") if isinstance(active, Mapping) else None
        if isinstance(started_raw, (int, float)) and float(started_raw) > 0.0:
            started_str = format_backup_timestamps(
                float(started_raw), tz_name, is_fallback=tz_fallback
            ).human_with_tz(ui_lang)
        else:
            started_str = "—"
        stage_raw = str((active or {}).get("stage") or "running")
        if stage_raw not in ("starting", "scanning", "compressing", "uploading"):
            stage_raw = "running"
        stage_lbl = t(f"backup.stage.{stage_raw}", ui_lang)
        return t("backup.already_running", ui_lang, started=started_str, stage=stage_lbl)

    def _try_acquire_rate(self, chat_id: int | str, now_ts: float) -> bool:
        ckey = str(chat_id)
        raw_state = self._read_state()
        raw_cd = raw_state.get("rate_cooldowns")
        persisted_until = 0.0
        if isinstance(raw_cd, Mapping) and isinstance(raw_cd.get(ckey), (int, float)):
            persisted_until = float(raw_cd[ckey])
        with self._rate_lock:
            last_ts = self._last_chat_op_ts.get(ckey, 0.0)
            blocked = max(self._blocked_until_by_chat.get(ckey, 0.0), persisted_until)
            if now_ts < blocked or (now_ts - last_ts) < self.config.timing.backup_min_interval_s:
                return False
            self._last_chat_op_ts[ckey] = now_ts
            return True

    def _record_429(self, chat_id: int | str, retry_after_s: float, now_ts: float) -> None:
        ckey = str(chat_id)
        until = now_ts + max(1.0, float(retry_after_s))
        with self._rate_lock:
            effective = max(self._blocked_until_by_chat.get(ckey, 0.0), until)
            self._blocked_until_by_chat[ckey] = effective

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw_cd = cur.get("rate_cooldowns")
            cds = dict(raw_cd) if isinstance(raw_cd, Mapping) else {}
            prev = float(cds.get(ckey) or 0.0) if isinstance(cds.get(ckey), (int, float)) else 0.0
            cds[ckey] = max(prev, effective)
            return {**cur, "rate_cooldowns": cds}

        self.store.update_dict(self.store.paths.backup_state, _apply)

    def _upload_document(
        self,
        chat_id: int | str,
        file_path: Path,
        caption: str,
        *,
        silent: bool = False,
    ) -> ApiResponse:
        if self._send_media is not None:
            return self._send_media(
                chat_id,
                "document",
                str(file_path),
                caption=caption,
                no_log=True,
                no_thinking=True,
                silent=silent,
            )
        fields: dict[str, Any] = {"caption": caption, "parse_mode": "HTML"}
        if silent:
            fields["disable_notification"] = True
        return self.transport.upload_file(
            "sendDocument",
            chat_id,
            "document",
            file_path,
            fields,
            no_log=True,
        )

    def _handle_upload_429(self, chat_id: int | str, res: ApiResponse, now_ts: float) -> None:
        params = res.get("parameters")
        ra = params.get("retry_after") if isinstance(params, Mapping) else None
        if ra is not None or res.get("error_code") == 429:
            delay = float(ra) if isinstance(ra, (int, float)) else 5.0
            self._record_429(chat_id, delay, now_ts)
            log_event(_LOGGER, logging.WARNING, "backup_rate_limited", retry_after_s=delay)

    def _record_oversized(self, zip_path: Path, tier: str, now_ts: float) -> str:
        tok = secrets.token_hex(4)
        ttl = self.config.timing.backup_restore_ttl_s

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_oversized")
            kept = (
                {
                    k: v
                    for k, v in raw.items()
                    if isinstance(v, Mapping) and (now_ts - float(v.get("ts") or 0.0)) < ttl
                }
                if isinstance(raw, Mapping)
                else {}
            )
            kept[tok] = {"path": str(zip_path), "tier": tier, "ts": now_ts}
            return {**cur, "pending_oversized": kept}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return tok

    def pop_oversized(self, tok: str, now_ts: float | None = None) -> dict[str, Any] | None:
        """Pop a stored oversized-backup token if still within TTL."""
        current_ts = self._clock() if now_ts is None else float(now_ts)
        ttl = self.config.timing.backup_restore_ttl_s
        box: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_oversized")
            if not isinstance(raw, Mapping):
                return cur
            rec = raw.get(tok)
            if isinstance(rec, Mapping) and (current_ts - float(rec.get("ts") or 0.0)) < ttl:
                box[0] = dict(rec)
            return {**cur, "pending_oversized": {k: v for k, v in raw.items() if k != tok}}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return box[0]

    def _caption_for_backup(
        self,
        *,
        ts_info: BackupTimestampInfo,
        tier: str,
        file_count: int,
        zip_bytes: int,
        scheduled: bool,
        is_late: bool,
        lang: str,
    ) -> str:
        tier_lbl = t(f"backup.tier.{tier}", lang)
        key = "backup.caption.auto" if scheduled else "backup.caption.manual"
        cap = t(
            key,
            lang,
            jalali=ts_info.human_with_tz(lang),
            greg=bidi_ltr(ts_info.gregorian_iso),
            tier=tier_lbl,
            count=format_digits(file_count, lang),
            size=bidi_ltr(format_size_bytes(zip_bytes)),
        )
        if scheduled and is_late:
            cap += "\n" + t("backup.caption.late", lang)
        return cap

    def run_backup(
        self,
        chat_id: int | str,
        *,
        tier: str | None = None,
        scheduled: bool = False,
        is_late: bool = False,
        due_ts: float | None = None,
        lang: str | None = None,
        now_ts: float | None = None,
        reply_to: int | str | None = None,
    ) -> BackupRunResult:
        """Build, prune, and deliver a Muse memory backup zip with coalescing & rate safety."""
        ui_lang = lang or self.language.resolve()
        if not self._is_owner_private(chat_id):
            return BackupRunResult(ok=False, error="owner_only")

        if not self.is_enabled():
            if not scheduled:
                self._send_local(chat_id, t("backup.disabled", ui_lang), reply_to=reply_to)
            return BackupRunResult(ok=False, disabled=True, error="disabled")

        current_ts = self._clock() if now_ts is None else float(now_ts)
        if not self._run_lock.acquire(blocking=False):
            log_event(_LOGGER, logging.INFO, "backup_coalesced", scheduled=scheduled)
            if not scheduled:
                self._send_local(
                    chat_id,
                    self._format_coalesced_message(ui_lang),
                    reply_to=reply_to,
                    silent=True,
                )
            return BackupRunResult(ok=False, coalesced=True, error="already_running")

        try:
            with try_file_lock(self.store.paths.backup_run_lock) as locked:
                if not locked:
                    log_event(_LOGGER, logging.INFO, "backup_coalesced", scheduled=scheduled)
                    if not scheduled:
                        self._send_local(
                            chat_id,
                            self._format_coalesced_message(ui_lang),
                            reply_to=reply_to,
                            silent=True,
                        )
                    return BackupRunResult(ok=False, coalesced=True, error="already_running")
                if not scheduled and not self._try_acquire_rate(chat_id, current_ts):
                    log_event(_LOGGER, logging.INFO, "backup_rate_limited", source="local")
                    self._send_local(chat_id, t("backup.rate_limited", ui_lang), reply_to=reply_to)
                    return BackupRunResult(ok=False, rate_limited=True, error="rate_limited")
                return self._execute_backup_locked(
                    chat_id,
                    tier=tier,
                    scheduled=scheduled,
                    is_late=is_late,
                    due_ts=due_ts,
                    ui_lang=ui_lang,
                    current_ts=current_ts,
                    reply_to=reply_to,
                )
        finally:
            self._run_lock.release()

    def _execute_backup_locked(
        self,
        chat_id: int | str,
        *,
        tier: str | None,
        scheduled: bool,
        is_late: bool,
        due_ts: float | None,
        ui_lang: str,
        current_ts: float,
        reply_to: int | str | None = None,
    ) -> BackupRunResult:
        bcfg = self.get_config()
        eff_tier = tier if tier in BACKUP_TIERS else str(bcfg["tier"])
        tier_lbl = t(f"backup.tier.{eff_tier}", ui_lang)
        tz_name = str(bcfg["timezone"] or DEFAULT_BACKUP_TIMEZONE)
        quiet_now = self._is_quiet_now(current_ts)
        status_msg_id: int | None = None
        last_status_text: list[str] = [""]

        self._set_active_run(
            {
                "running": True,
                "stage": "starting",
                "tier": eff_tier,
                "scheduled": scheduled,
                "started_at": current_ts,
                "file_count": None,
            }
        )
        try:
            if not scheduled:
                with contextlib.suppress(Exception):
                    self.transport.call(
                        "sendChatAction",
                        {"chat_id": chat_id, "action": "typing"},
                        no_log=True,
                    )
                ack_text = t("backup.progress.ack", ui_lang, tier=tier_lbl)
                ack_res = self._send_local(
                    chat_id,
                    ack_text,
                    reply_to=reply_to,
                    silent=True,
                )
                last_status_text[0] = ack_text
                raw_res = ack_res.get("result")
                if isinstance(raw_res, Mapping):
                    mid = raw_res.get("message_id")
                    if isinstance(mid, int) and not isinstance(mid, bool):
                        status_msg_id = mid

            def _on_stage(stage: str, file_count: int | None) -> None:
                nonlocal status_msg_id
                self._set_active_run(
                    {
                        "running": True,
                        "stage": stage,
                        "tier": eff_tier,
                        "scheduled": scheduled,
                        "started_at": current_ts,
                        "file_count": file_count,
                    }
                )
                if scheduled:
                    return
                elapsed_str = format_elapsed_duration(max(0.0, self._clock() - current_ts), ui_lang)
                if stage == "scanning":
                    txt = t(
                        "backup.progress.scanning",
                        ui_lang,
                        tier=tier_lbl,
                        elapsed=elapsed_str,
                    )
                elif stage == "compressing":
                    txt = t(
                        "backup.progress.compressing",
                        ui_lang,
                        tier=tier_lbl,
                        count=format_digits(file_count or 0, ui_lang),
                        elapsed=elapsed_str,
                    )
                else:
                    return
                if txt != last_status_text[0]:
                    status_msg_id = self._edit_or_send_status(
                        chat_id, status_msg_id, txt, silent=True
                    )
                    last_status_text[0] = txt

            sched_md = render_schedules_manifest(self.store, bcfg, tz_name, now_ts=current_ts)
            exp = export_backup_zip(
                self.muse_home,
                tier=eff_tier,
                tz_name=tz_name,
                schedules_md=sched_md,
                now_ts=current_ts,
                secret_guard=self.secret_guard,
                on_stage=_on_stage,
            )
            if not exp.ok:
                if exp.secret_hits:
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "backup_secret_aborted",
                        scheduled=scheduled,
                        hits=len(exp.secret_hits),
                    )
                    if scheduled:
                        self.store.update_backup_settings(
                            {
                                "last_abort_ts": current_ts,
                                "last_abort_due_ts": due_ts if due_ts is not None else current_ts,
                            }
                        )
                    abort_txt = t(
                        "backup.secret_abort.export",
                        ui_lang,
                        total=format_digits(len(exp.secret_hits), ui_lang),
                        hits=format_secret_hits(exp.secret_hits, lang=ui_lang),
                    )
                    if scheduled:
                        self._send_local(chat_id, abort_txt, silent=True)
                    else:
                        self._edit_or_send_status(chat_id, status_msg_id, abort_txt, silent=True)
                    return BackupRunResult(
                        ok=False,
                        secret_aborted=True,
                        export=exp,
                        error=exp.error,
                    )
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "backup_failed",
                    scheduled=scheduled,
                    error=scrub_secrets(exp.error)[:160],
                )
                if scheduled:
                    self.store.update_backup_settings(
                        {
                            "last_abort_ts": current_ts,
                            "last_abort_due_ts": due_ts if due_ts is not None else current_ts,
                        }
                    )
                partial_note = t(
                    "backup.failed.partial_present"
                    if exp.partial_file_exists
                    else "backup.failed.no_partial",
                    ui_lang,
                )
                raw_err = exp.error or "error"
                fail_txt = t(
                    "backup.failed",
                    ui_lang,
                    explanation=explain_error(raw_err, ui_lang),
                    reason=bidi_ltr(html.escape((clean_error_detail(raw_err) or "error")[:120])),
                    partial_note=partial_note,
                )
                if scheduled:
                    self._send_local(chat_id, fail_txt, silent=True)
                else:
                    self._edit_or_send_status(chat_id, status_msg_id, fail_txt, silent=True)
                return BackupRunResult(ok=False, export=exp, error=exp.error)

            assert exp.path is not None
            pruned = tuple(prune_backups(self.muse_home, int(bcfg["keep_n"])))
            if pruned:
                log_event(_LOGGER, logging.INFO, "backup_pruned", count=len(pruned))
            patch: dict[str, Any] = {"last_success_ts": current_ts, "last_abort_due_ts": 0.0}
            if scheduled:
                patch["last_scheduled_ts"] = current_ts
            self.store.update_backup_settings(patch)
            self.store.update_dict(
                self.store.paths.backup_state,
                lambda cur: {
                    **cur,
                    "last_success": {
                        "ts": current_ts,
                        "size_bytes": exp.zip_bytes,
                        "file_count": exp.file_count,
                        "tier": eff_tier,
                        "filename": exp.filename,
                    },
                },
            )
            if exp.excluded_files:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "backup_secret_excluded",
                    scheduled=scheduled,
                    count=len(exp.excluded_files),
                )
            log_event(
                _LOGGER,
                logging.INFO,
                "backup_created",
                tier=eff_tier,
                files=exp.file_count,
                bytes=exp.zip_bytes,
                scheduled=scheduled,
                late=is_late,
            )

            ts_info = format_backup_timestamps(
                current_ts, tz_name, is_fallback=(bcfg.get("timezone_source") == "fallback")
            )
            caption = self._caption_for_backup(
                ts_info=ts_info,
                tier=eff_tier,
                file_count=exp.file_count,
                zip_bytes=exp.zip_bytes,
                scheduled=scheduled,
                is_late=is_late,
                lang=ui_lang,
            )
            excluded_followup = ""
            if exp.excluded_files:
                total_ex_s = format_digits(len(exp.excluded_files), ui_lang)
                ex_lines = format_secret_hits(exp.excluded_files, limit=5, lang=ui_lang)
                inline_note = "\n" + t(
                    "backup.excluded_caption_note",
                    ui_lang,
                    total=total_ex_s,
                    hits=ex_lines,
                )
                if len(caption) + len(inline_note) <= self.config.limits.caption_limit:
                    caption += inline_note
                else:
                    caption += "\n" + t(
                        "backup.excluded_caption_short",
                        ui_lang,
                        total=total_ex_s,
                    )
                    excluded_followup = t(
                        "backup.excluded_report",
                        ui_lang,
                        total=total_ex_s,
                        hits=format_secret_hits(exp.excluded_files, limit=8, lang=ui_lang),
                    )

            if scheduled and not bool(bcfg["send_zip"]):
                self._send_local(
                    chat_id,
                    t(
                        "backup.auto.notify_only",
                        ui_lang,
                        caption=caption,
                        name=bidi_ltr(html.escape(exp.filename)),
                    ),
                    silent=True,
                )
                if excluded_followup:
                    self._send_local(chat_id, excluded_followup, silent=True)
                return BackupRunResult(ok=True, export=exp, pruned=pruned)

            upload_limit = self.config.limits.upload_max_bytes
            if exp.zip_bytes > upload_limit:
                tok = self._record_oversized(exp.path, eff_tier, current_ts)
                btns: ButtonRows = []
                row: list[dict[str, str]] = [
                    {"text": t("backup.btn.split_send", ui_lang), "data": f"bkp:split:{tok}"}
                ]
                if eff_tier == "full":
                    row.insert(
                        0, {"text": t("backup.btn.try_vital", ui_lang), "data": "bkp:run:vital"}
                    )
                btns.append(row)  # type: ignore[arg-type]
                over_txt = t(
                    "backup.oversized",
                    ui_lang,
                    size=bidi_ltr(format_size_bytes(exp.zip_bytes)),
                    limit=bidi_ltr(format_size_bytes(upload_limit)),
                )
                if scheduled:
                    self._send_local(chat_id, over_txt, buttons=btns, silent=quiet_now or True)
                else:
                    self._edit_or_send_status(
                        chat_id, status_msg_id, over_txt, buttons=btns, silent=True
                    )
                if exp.excluded_files:
                    rep = excluded_followup or t(
                        "backup.excluded_report",
                        ui_lang,
                        total=format_digits(len(exp.excluded_files), ui_lang),
                        hits=format_secret_hits(exp.excluded_files, limit=8, lang=ui_lang),
                    )
                    self._send_local(chat_id, rep, silent=True)
                return BackupRunResult(ok=True, oversized=True, export=exp, pruned=pruned)

            self._set_active_run(
                {
                    "running": True,
                    "stage": "uploading",
                    "tier": eff_tier,
                    "scheduled": scheduled,
                    "started_at": current_ts,
                    "file_count": exp.file_count,
                    "zip_bytes": exp.zip_bytes,
                }
            )
            if not scheduled:
                elapsed_str = format_elapsed_duration(max(0.0, self._clock() - current_ts), ui_lang)
                up_txt = t(
                    "backup.progress.uploading",
                    ui_lang,
                    tier=tier_lbl,
                    count=format_digits(exp.file_count, ui_lang),
                    size=bidi_ltr(format_size_bytes(exp.zip_bytes)),
                    elapsed=elapsed_str,
                )
                status_msg_id = self._edit_or_send_status(
                    chat_id, status_msg_id, up_txt, silent=True
                )
                last_status_text[0] = up_txt

            res = self._upload_document(chat_id, exp.path, caption, silent=quiet_now)
            if not res.get("ok"):
                self._handle_upload_429(chat_id, res, current_ts)
                err_cls = str(res.get("error_class") or classify_api_error(res).value)
                log_event(_LOGGER, logging.WARNING, "backup_failed", error_class=err_cls)
                raw_err = str(res.get("description") or err_cls)
                sf_txt = t(
                    "backup.send_failed",
                    ui_lang,
                    explanation=explain_error(raw_err, ui_lang, service="telegram"),
                    reason=bidi_ltr(html.escape(clean_error_detail(err_cls) or "upload_error")),
                )
                if scheduled:
                    self._send_local(chat_id, sf_txt, silent=True)
                else:
                    self._edit_or_send_status(chat_id, status_msg_id, sf_txt, silent=True)
                return BackupRunResult(ok=False, export=exp, pruned=pruned, error=err_cls)

            if excluded_followup:
                self._send_local(chat_id, excluded_followup, silent=True)

            if not scheduled:
                elapsed_str = format_elapsed_duration(max(0.0, self._clock() - current_ts), ui_lang)
                done_txt = t(
                    "backup.progress.done",
                    ui_lang,
                    tier=tier_lbl,
                    count=format_digits(exp.file_count, ui_lang),
                    size=bidi_ltr(format_size_bytes(exp.zip_bytes)),
                    elapsed=elapsed_str,
                )
                if exp.excluded_files:
                    done_txt += "\n" + t(
                        "backup.excluded_caption_note",
                        ui_lang,
                        total=format_digits(len(exp.excluded_files), ui_lang),
                        hits=format_secret_hits(exp.excluded_files, limit=5, lang=ui_lang),
                    )
                self._edit_or_send_status(chat_id, status_msg_id, done_txt, silent=True)

            log_event(
                _LOGGER, logging.INFO, "backup_sent", bytes=exp.zip_bytes, scheduled=scheduled
            )
            return BackupRunResult(ok=True, export=exp, pruned=pruned)
        finally:
            self._set_active_run(None)

    def send_split_backup(
        self,
        chat_id: int | str,
        tok: str,
        lang: str,
        *,
        status_msg_id: int | None = None,
    ) -> bool:
        """Split an oversized stored backup and upload each verifiable part safely."""
        if not self._is_owner_private(chat_id):
            return False

        def _clear_split_markup() -> None:
            if isinstance(status_msg_id, int) and not isinstance(status_msg_id, bool):
                with contextlib.suppress(Exception):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )

        rec = self.pop_oversized(tok)
        if rec is None:
            if isinstance(status_msg_id, int) and not isinstance(status_msg_id, bool):
                self._edit_or_send_status(
                    chat_id, status_msg_id, t("callback.stale", lang), buttons=[]
                )
            else:
                self._send_local(chat_id, t("callback.stale", lang))
            return False
        src = Path(str(rec.get("path") or ""))
        if not src.is_file() or src.is_symlink():
            if isinstance(status_msg_id, int) and not isinstance(status_msg_id, bool):
                self._edit_or_send_status(
                    chat_id, status_msg_id, t("backup.list.missing", lang), buttons=[]
                )
            else:
                self._send_local(chat_id, t("backup.list.missing", lang))
            return False

        # Leave small multipart framing slack below the Telegram bot upload cap.
        part_cap = max(2048, int(self.config.limits.upload_max_bytes) - 256)
        split_dir = self.store.paths.backup_staging_dir / f"split-{secrets.token_hex(4)}"
        try:
            parts = split_backup_zip(
                src, split_dir, max_part_bytes=part_cap, secret_guard=self.secret_guard
            )
            total = len(parts)
            for idx, part_path in enumerate(parts, start=1):
                if idx > 1 and self.config.timing.backup_min_interval_s > 0:
                    self._sleep(self.config.timing.backup_min_interval_s)
                cap = t(
                    "backup.split.part_caption",
                    lang,
                    idx=format_digits(idx, lang),
                    total=format_digits(total, lang),
                    size=bidi_ltr(format_size_bytes(part_path.stat().st_size)),
                )
                res = self._upload_document(chat_id, part_path, cap)
                if not res.get("ok"):
                    self._handle_upload_429(chat_id, res, self._clock())
                    err_cls = str(res.get("error_class") or "upload_error")
                    raw_err = str(res.get("description") or err_cls)
                    self._send_local(
                        chat_id,
                        t(
                            "backup.send_failed",
                            lang,
                            explanation=explain_error(raw_err, lang, service="telegram"),
                            reason=bidi_ltr(
                                html.escape(clean_error_detail(err_cls) or "upload_error")
                            ),
                        ),
                    )
                    _clear_split_markup()
                    return False
            _clear_split_markup()
            return True
        except Exception as exc:
            raw_err = str(exc) or "error"
            self._send_local(
                chat_id,
                t(
                    "backup.failed",
                    lang,
                    explanation=explain_error(raw_err, lang),
                    reason=bidi_ltr(html.escape((clean_error_detail(raw_err) or "error")[:120])),
                    partial_note=t("backup.failed.no_partial", lang),
                ),
            )
            _clear_split_markup()
            return False
        finally:
            shutil.rmtree(split_dir, ignore_errors=True)

    def send_stored_backup(self, chat_id: int | str, backup_id: str, lang: str) -> bool:
        """Re-send a stored backup zip by ID to the owner's private chat."""
        if not self._is_owner_private(chat_id):
            return False
        now_ts = self._clock()
        if not self._try_acquire_rate(chat_id, now_ts):
            self._send_local(chat_id, t("backup.rate_limited", lang))
            return False
        target = next((b for b in list_stored_backups(self.muse_home) if b.id == backup_id), None)
        if target is None:
            self._send_local(chat_id, t("backup.list.missing", lang))
            return False
        if target.size_bytes > self.config.limits.upload_max_bytes:
            tok = self._record_oversized(target.path, target.tier, now_ts)
            self._send_local(
                chat_id,
                t(
                    "backup.oversized",
                    lang,
                    size=bidi_ltr(format_size_bytes(target.size_bytes)),
                    limit=bidi_ltr(format_size_bytes(self.config.limits.upload_max_bytes)),
                ),
                buttons=[[{"text": t("backup.btn.split_send", lang), "data": f"bkp:split:{tok}"}]],
            )
            return False
        bcfg = self.get_config()
        ts_info = format_backup_timestamps(
            target.mtime_ts,
            str(bcfg["timezone"]),
            is_fallback=(bcfg.get("timezone_source") == "fallback"),
        )
        cap = t(
            "backup.caption.resend",
            lang,
            jalali=ts_info.human_with_tz(lang),
            greg=bidi_ltr(ts_info.gregorian_iso),
            tier=t(f"backup.tier.{target.tier}", lang),
            size=bidi_ltr(format_size_bytes(target.size_bytes)),
        )
        res = self._upload_document(chat_id, target.path, cap)
        if not res.get("ok"):
            self._handle_upload_429(chat_id, res, now_ts)
            err_cls = str(res.get("error_class") or "upload_error")
            raw_err = str(res.get("description") or err_cls)
            self._send_local(
                chat_id,
                t(
                    "backup.send_failed",
                    lang,
                    explanation=explain_error(raw_err, lang, service="telegram"),
                    reason=bidi_ltr(html.escape(clean_error_detail(err_cls) or "upload_error")),
                ),
            )
            return False
        return True

    def delete_stored_backup(self, backup_id: str) -> StoredBackupInfo | None:
        """Delete a stored `muse-backup-*.zip` by ID (refuses symlinks)."""
        target = next((b for b in list_stored_backups(self.muse_home) if b.id == backup_id), None)
        if target is None or target.path.is_symlink():
            return None
        try:
            target.path.unlink()
            log_event(_LOGGER, logging.INFO, "backup_deleted", name=target.name)
            return target
        except OSError:
            return None

    # ---------- Scheduler Tick ----------

    def tick(self, now_ts: float) -> bool:
        """Run ONE due/overdue scheduled backup without stacking missed runs (0 writes if idle)."""
        if is_backup_env_disabled():
            return False
        settings = self.store.get_settings()
        if not is_backup_enabled(settings):
            return False
        tz_name, tz_source = resolve_backup_timezone(settings, default_tz=self.config.timezone)
        bcfg = normalize_backup_settings(
            settings.get("backup"),
            fallback_tz=tz_name,
            fallback_source=tz_source,
        )
        bcfg["timezone"] = tz_name
        bcfg["timezone_source"] = tz_source
        if str(bcfg["schedule_mode"]) == "off":
            return False
        due_ts = compute_next_due_ts(bcfg, now_ts=now_ts)
        if due_ts is None or now_ts < due_ts:
            return False
        if self._run_lock.locked():
            return False

        is_late = (now_ts - due_ts) >= BACKUP_LATE_THRESHOLD_S
        log_event(_LOGGER, logging.INFO, "backup_scheduled_run", late=is_late)
        if self.config.sync_bg:
            self.run_backup(
                self.config.owner_id,
                tier=str(bcfg["tier"]),
                scheduled=True,
                is_late=is_late,
                due_ts=due_ts,
                now_ts=now_ts,
            )
            return True

        def _worker() -> None:
            try:
                self.run_backup(
                    self.config.owner_id,
                    tier=str(bcfg["tier"]),
                    scheduled=True,
                    is_late=is_late,
                    due_ts=due_ts,
                    now_ts=now_ts,
                )
            except Exception as exc:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "backup_failed",
                    scheduled=True,
                    error=scrub_secrets(str(exc))[:160],
                )

        threading.Thread(target=_worker, name="tg-backup", daemon=True).start()
        return True

    # ---------- Pending State (Restore & NL Schedule Confirm) ----------

    def expire_pending(self, now_ts: float | None = None) -> int:
        """Expire stale restore staging files & NL schedule confirmations (0 writes when idle)."""
        if not self.store.paths.backup_state.exists():
            return 0
        current_ts = self._clock() if now_ts is None else float(now_ts)
        state = self._read_state()
        r_ttl = self.config.timing.backup_restore_ttl_s
        s_ttl = self.config.timing.backup_nl_confirm_ttl_s

        raw_r = state.get("pending_restores")
        raw_s = state.get("pending_schedules")
        raw_o = state.get("pending_oversized")

        def _has_expired(raw: Any, ttl: float) -> bool:
            if not isinstance(raw, Mapping) or not raw:
                return False
            return any(
                not isinstance(v, Mapping) or (current_ts - float(v.get("ts") or 0.0)) >= ttl
                for v in raw.values()
            )

        if not (
            _has_expired(raw_r, r_ttl) or _has_expired(raw_s, s_ttl) or _has_expired(raw_o, r_ttl)
        ):
            return 0

        removed_paths: list[str] = []
        removed_count = [0]

        def _prune(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            for key, ttl, track_path in (
                ("pending_restores", r_ttl, True),
                ("pending_schedules", s_ttl, False),
                ("pending_oversized", r_ttl, False),
            ):
                bucket = cur.get(key)
                if not isinstance(bucket, Mapping):
                    continue
                kept: dict[str, Any] = {}
                for tk, rec in bucket.items():
                    if (
                        isinstance(rec, Mapping)
                        and (current_ts - float(rec.get("ts") or 0.0)) < ttl
                    ):
                        kept[tk] = rec
                    else:
                        removed_count[0] += 1
                        if track_path and isinstance(rec, Mapping) and rec.get("zip_path"):
                            removed_paths.append(str(rec["zip_path"]))
                out[key] = kept
            return out

        self.store.update_dict(self.store.paths.backup_state, _prune)
        for pstr in removed_paths:
            with contextlib.suppress(OSError):
                p = Path(pstr)
                if p.exists() and not p.is_symlink():
                    p.unlink()
        return removed_count[0]

    def stage_pending_schedule(
        self,
        chat_id: int | str,
        patch: Mapping[str, Any],
        summary: str,
        now_ts: float | None = None,
    ) -> str:
        """Store a proposed natural-language schedule change awaiting owner confirmation."""
        current_ts = self._clock() if now_ts is None else float(now_ts)
        tok = secrets.token_hex(4)

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_schedules")
            bucket = dict(raw) if isinstance(raw, Mapping) else {}
            bucket[tok] = {
                "chat_id": chat_id,
                "patch": dict(patch),
                "summary": summary,
                "ts": current_ts,
            }
            return {**cur, "pending_schedules": bucket}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return tok

    def pop_pending_schedule(self, tok: str, chat_id: int | str) -> dict[str, Any] | None:
        """Atomically pop a valid pending NL schedule confirmation matching `chat_id`."""
        current_ts = self._clock()
        ttl = self.config.timing.backup_nl_confirm_ttl_s
        box: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_schedules")
            if not isinstance(raw, Mapping):
                return cur
            rec = raw.get(tok)
            if (
                isinstance(rec, Mapping)
                and str(rec.get("chat_id")) == str(chat_id)
                and (current_ts - float(rec.get("ts") or 0.0)) < ttl
            ):
                box[0] = dict(rec)
            return {**cur, "pending_schedules": {k: v for k, v in raw.items() if k != tok}}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return box[0]

    # ---------- Restore Flow ----------

    def stage_restore_document(
        self,
        chat_id: int | str,
        msg_id: int | str | None,
        doc: Mapping[str, Any],
        caption: str,
        lang: str,
    ) -> bool:
        """Inspect an incoming private owner document; if it is a Muse backup zip, verify & prompt.

        Returns True when the message was handled as a backup restore (or rejected as a
        bad/oversized backup), or False to fall through silently to normal document handling.
        """
        if not self._is_owner_private(chat_id) or not self.is_enabled():
            return False
        if not _is_backup_candidate_doc(doc, caption):
            return False

        file_id = str(doc.get("file_id") or "").strip()
        file_name = str(doc.get("file_name") or "backup.zip").strip()
        if not file_id:
            return False

        explicit_backup = _is_explicit_backup_name_or_caption(file_name, caption)
        raw_size = doc.get("file_size")
        dl_limit = self.config.limits.download_max_bytes
        if isinstance(raw_size, int) and raw_size > dl_limit:
            if explicit_backup:
                self._send_local(
                    chat_id,
                    t(
                        "backup.restore.too_big_download",
                        lang,
                        size=bidi_ltr(format_size_bytes(raw_size)),
                        limit=bidi_ltr(format_size_bytes(dl_limit)),
                    ),
                    reply_to=msg_id,
                )
                return True
            return False

        if explicit_backup and not self._try_acquire_rate(chat_id, self._clock()):
            log_event(_LOGGER, logging.INFO, "backup_rate_limited", source="restore")
            self._send_local(chat_id, t("backup.rate_limited", lang), reply_to=msg_id)
            return True

        staging_dir = self.store.paths.backup_staging_dir
        ensure_private_dir(staging_dir)
        tok = secrets.token_hex(4)
        staging_path = staging_dir / f"restore-{tok}.zip"

        dl_res = self.transport.download_file(file_id, staging_path)
        if not dl_res.get("ok"):
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)
            if explicit_backup:
                raw_err = str(dl_res.get("description") or "download_failed")
                err_txt = scrub_secrets(clean_error_detail(raw_err) or "download_failed")[:120]
                self._send_local(
                    chat_id,
                    t(
                        "backup.restore.download_failed",
                        lang,
                        explanation=explain_error(raw_err, lang, service="telegram"),
                        reason=bidi_ltr(html.escape(err_txt)),
                    ),
                    reply_to=msg_id,
                )
                return True
            return False

        # Non-backup arbitrary zip -> unlink staging and let normal document quick-menu handle it.
        if not explicit_backup and not _zip_has_backup_markers(staging_path):
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)
            return False

        if not explicit_backup and not self._try_acquire_rate(chat_id, self._clock()):
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)
            log_event(_LOGGER, logging.INFO, "backup_rate_limited", source="restore")
            self._send_local(chat_id, t("backup.rate_limited", lang), reply_to=msg_id)
            return True

        ver = verify_backup_zip(staging_path, secret_guard=self.secret_guard)
        if not ver.ok:
            with contextlib.suppress(OSError):
                staging_path.unlink(missing_ok=True)
            log_event(
                _LOGGER,
                logging.WARNING,
                "backup_restore_rejected",
                problems=len(ver.problems),
                secrets=len(ver.secret_hits),
            )
            if ver.secret_hits:
                self._send_local(
                    chat_id,
                    t(
                        "backup.secret_abort.import",
                        lang,
                        total=format_digits(len(ver.secret_hits), lang),
                        hits=format_secret_hits(ver.secret_hits, lang=lang),
                    ),
                    reply_to=msg_id,
                )
            else:
                prob_text = "\n".join(
                    f"• <code>{bidi_ltr(html.escape(p[:100]))}</code>" for p in ver.problems[:8]
                )
                if len(ver.problems) > 8:
                    prob_text += f"\n• +{len(ver.problems) - 8}"
                self._send_local(
                    chat_id,
                    t("backup.restore.verify_failed", lang, problems=prob_text),
                    reply_to=msg_id,
                )
            return True

        overwrite_n = sum(1 for name in ver.data_files if (self.muse_home / name).is_file())
        now_ts = self._clock()
        rec: dict[str, Any] = {
            "chat_id": chat_id,
            "zip_path": str(staging_path),
            "tier": ver.tier,
            "file_count": len(ver.data_files),
            "overwrite_count": overwrite_n,
            "code_files": list(ver.code_files),
            "size_bytes": staging_path.stat().st_size,
            "step": "confirm_initial",
            "ts": now_ts,
        }

        def _store(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_restores")
            bucket = dict(raw) if isinstance(raw, Mapping) else {}
            bucket[tok] = rec
            return {**cur, "pending_restores": bucket}

        self.store.update_dict(self.store.paths.backup_state, _store)
        log_event(
            _LOGGER,
            logging.INFO,
            "backup_restore_staged",
            files=len(ver.data_files),
            code_files=len(ver.code_files),
        )

        code_note = (
            "\n"
            + t(
                "backup.restore.code_warning",
                lang,
                count=format_digits(len(ver.code_files), lang),
            )
            if ver.code_files
            else ""
        )
        sched_note = "\n" + t("backup.restore.schedules_note", lang) if ver.has_schedules_md else ""
        body = t(
            "backup.restore.summary",
            lang,
            tier=t(f"backup.tier.{ver.tier}", lang),
            files=format_digits(len(ver.data_files), lang),
            overwrite=format_digits(overwrite_n, lang),
            size=bidi_ltr(format_size_bytes(ver.total_uncompressed_bytes)),
            code_note=code_note,
            sched_note=sched_note,
        )
        btns: ButtonRows = [
            [
                {"text": t("backup.restore.btn.confirm", lang), "data": f"bkp:rst_ok:{tok}"},
                {"text": t("backup.restore.btn.cancel", lang), "data": f"bkp:rst_no:{tok}"},
            ]
        ]
        self._send_local(chat_id, body, buttons=btns, reply_to=msg_id)
        return True

    def get_pending_restore(self, tok: str, chat_id: int | str) -> dict[str, Any] | None:
        """Read a valid non-expired pending restore entry belonging to `chat_id`."""
        current_ts = self._clock()
        ttl = self.config.timing.backup_restore_ttl_s
        raw = self._read_state().get("pending_restores")
        if not isinstance(raw, Mapping):
            return None
        rec = raw.get(tok)
        if not isinstance(rec, Mapping):
            return None
        if str(rec.get("chat_id")) != str(chat_id):
            return None
        if (current_ts - float(rec.get("ts") or 0.0)) >= ttl:
            return None
        return dict(rec)

    def advance_restore_to_code_confirm(
        self, tok: str, chat_id: int | str
    ) -> dict[str, Any] | None:
        """Atomically move a staged restore from `confirm_initial` to `confirm_code`."""
        current_ts = self._clock()
        ttl = self.config.timing.backup_restore_ttl_s
        box: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_restores")
            if not isinstance(raw, Mapping):
                return cur
            rec = raw.get(tok)
            if (
                not isinstance(rec, Mapping)
                or str(rec.get("chat_id")) != str(chat_id)
                or (current_ts - float(rec.get("ts") or 0.0)) >= ttl
                or rec.get("step") != "confirm_initial"
            ):
                return cur
            updated = {**rec, "step": "confirm_code", "ts": current_ts}
            box[0] = updated
            return {**cur, "pending_restores": {**raw, tok: updated}}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return box[0]

    def pop_pending_restore(
        self,
        tok: str,
        chat_id: int | str,
        *,
        expected_step: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically pop a pending restore matching `chat_id` and optional `expected_step`."""
        current_ts = self._clock()
        ttl = self.config.timing.backup_restore_ttl_s
        box: list[dict[str, Any] | None] = [None]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            raw = cur.get("pending_restores")
            if not isinstance(raw, Mapping):
                return cur
            rec = raw.get(tok)
            if (
                not isinstance(rec, Mapping)
                or str(rec.get("chat_id")) != str(chat_id)
                or (current_ts - float(rec.get("ts") or 0.0)) >= ttl
            ):
                return cur
            if expected_step is not None and rec.get("step") != expected_step:
                return cur
            box[0] = dict(rec)
            return {**cur, "pending_restores": {k: v for k, v in raw.items() if k != tok}}

        self.store.update_dict(self.store.paths.backup_state, _apply)
        return box[0]

    def run_staged_import(self, rec: Mapping[str, Any], *, include_code: bool) -> ImportResult:
        """Run `import_backup_zip` for a popped staging record and always delete staging zip."""
        zip_path = Path(str(rec.get("zip_path") or ""))
        try:
            res = import_backup_zip(
                zip_path,
                self.muse_home,
                include_code=include_code,
                now_ts=self._clock(),
                secret_guard=self.secret_guard,
            )
            if res.ok:
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "backup_restore_completed",
                    written=len(res.written_files),
                    skipped_code=len(res.skipped_code_files),
                    backed_up=res.backed_up_count,
                )
            elif res.rolled_back:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "backup_restore_rolled_back",
                    error=scrub_secrets(res.error)[:160],
                )
            else:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "backup_restore_rejected",
                    error=scrub_secrets(res.error)[:160],
                )
            return res
        finally:
            with contextlib.suppress(OSError):
                if zip_path.exists() and not zip_path.is_symlink():
                    zip_path.unlink()
