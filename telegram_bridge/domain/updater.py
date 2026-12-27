"""Safe self-update domain service with verification, backups, rollback, and auto-check."""

from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from telegram_bridge import __version__
from telegram_bridge.config import (
    PINNED_UPDATE_SIGNER,
    PINNED_UPDATE_WORKFLOW_PREFIX,
    UPDATE_HEALTH_CHECK_TIMEOUT_S,
    UPDATE_MAX_FILE_BYTES,
    UPDATE_MAX_FILES,
    UPDATE_MAX_UNCOMPRESSED_BYTES,
    UPDATE_TARBALL_MAX_BYTES,
    BridgeConfig,
    normalize_bool_setting,
    normalize_update_check_interval_hours,
    validate_update_repo,
)
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.state.locking import file_lock
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import TelegramTransport
from telegram_bridge.tz import resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.updater")

ALLOWED_GITHUB_HOSTS: frozenset[str] = frozenset(
    {
        "api.github.com",
        "github.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

EXCLUDED_SWAP_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "config.local.json",
        ".env",
        ".env.local",
        ".ssh",
        ".gnupg",
        ".aws",
        "state",
        "logs",
    }
)

_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_INIT_VERSION_RE = re.compile(r'^\s*__version__\s*(?::\s*[^=]+)?=\s*["\']([^"\']+)["\']', re.M)
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(\S+)\s*$")


def _describe_fetch_error(exc: Exception) -> str:
    """Format a scrubbed fetch error preserving rate-limit HTTP header metadata."""
    meta: list[str] = []
    if isinstance(exc, urllib.error.HTTPError) and exc.headers is not None:
        raw_reset = str(exc.headers.get("X-RateLimit-Reset") or "").strip()
        if raw_reset.isdigit() and int(raw_reset) > 0:
            meta.append(f"rate_limit_reset={int(raw_reset)}")
        raw_retry = str(exc.headers.get("Retry-After") or "").strip()
        if raw_retry.isdigit() and int(raw_retry) > 0:
            meta.append(f"retry_after={int(raw_retry)}")
    suffix = f" ({', '.join(meta)})" if meta else ""
    max_base = max(40, 240 - len(suffix))
    base = scrub_secrets(str(exc))[:max_base]
    return f"{base}{suffix}"


VersionChangeKind = Literal["none", "patch", "minor", "major", "downgrade", "invalid"]
VerifyMode = Literal["pytest", "compile_import", "sandbox_import", "failed"]


def _is_full_commit_sha(sha: str) -> bool:
    return bool(_COMMIT_SHA_RE.match((sha or "").strip().lower()))


def _is_sha256_hex(digest: str) -> bool:
    return bool(_SHA256_RE.match((digest or "").strip().lower()))


def _is_excluded_name(name: str) -> bool:
    if name in EXCLUDED_SWAP_NAMES:
        return True
    low = name.lower()
    if low.startswith(".env."):
        return True
    if low.endswith((".local.json", ".pem", ".key")):
        return True
    return low.endswith(".json") and any(tok in low for tok in ("secret", "credentials", "token"))


def _is_trusted_signer(
    signer: str,
    *,
    pinned_signer: str = PINNED_UPDATE_SIGNER,
    pinned_workflow_prefix: str = PINNED_UPDATE_WORKFLOW_PREFIX,
) -> bool:
    clean = (signer or "").strip()
    if not clean:
        return False
    if pinned_signer and clean == pinned_signer:
        return True
    return bool(pinned_workflow_prefix and clean.startswith(pinned_workflow_prefix))


@dataclass(frozen=True, slots=True, order=True)
class SemVer:
    """Minimal semantic version value object for upgrade classification."""

    major: int
    minor: int
    patch: int
    is_release: int = 1  # 1 = final release, 0 = prerelease (sorts before final)
    prerelease: str = ""

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base


def parse_semver(raw: str) -> SemVer | None:
    """Parse a SemVer string with optional leading `v`/`V`."""
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        return None
    pre = match.group(4) or ""
    return SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        is_release=0 if pre else 1,
        prerelease=pre,
    )


def classify_version_change(current: str, target: str) -> VersionChangeKind:
    """Classify transition from `current` version to `target` version."""
    cur_v = parse_semver(current)
    tgt_v = parse_semver(target)
    if cur_v is None or tgt_v is None:
        return "invalid"
    if tgt_v == cur_v:
        return "none"
    if tgt_v < cur_v:
        return "downgrade"
    if tgt_v.major > cur_v.major:
        return "major"
    if tgt_v.minor > cur_v.minor:
        return "minor"
    return "patch"


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """Published release or tag metadata retrieved from a ReleaseProvider."""

    tag: str
    version: str
    commit_sha: str
    changelog: str
    tarball_url: str
    published_at: str = ""
    sha256_digest: str = ""
    signed: bool = False
    signer: str = ""
    attestation_kind: str = "unsigned"
    signature_error: str = ""


@dataclass(frozen=True, slots=True)
class DownloadedRelease:
    """Downloaded and extracted release directory awaiting pre-swap verification."""

    release: ReleaseInfo
    staged_dir: Path
    verified_commit_sha: str
    computed_sha256: str = ""
    verified_signer: str = ""
    verification_note: str = ""


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Result of pre-swap verification on a staged release directory."""

    ok: bool
    mode: VerifyMode
    detail: str


@dataclass(frozen=True, slots=True)
class HealthCheckResult:
    """Result of post-restart bounded health checks."""

    ok: bool
    heartbeat_fresh: bool
    doctor_ok: bool
    get_me_ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class UpdateCheckResult:
    """Outcome of checking for a newer published release."""

    ok: bool
    current_version: str
    latest_version: str = ""
    latest_tag: str = ""
    change_kind: VersionChangeKind = "none"
    update_available: bool = False
    major_gate: bool = False
    changelog: str = ""
    error: str = ""
    commit_sha: str = ""
    sha256_digest: str = ""
    signer: str = ""
    signed: bool = False
    attestation_kind: str = ""
    signature_error: str = ""
    confirm_token: str = ""


@dataclass(frozen=True, slots=True)
class UpdateApplyResult:
    """Outcome of applying (or aborting/rolling back) a tagged release."""

    ok: bool
    stage: str
    from_version: str
    to_version: str
    verification_mode: str = ""
    verification_detail: str = ""
    backup_path: str = ""
    error: str = ""
    rolled_back: bool = False
    commit_sha: str = ""
    sha256_digest: str = ""
    signer: str = ""


class ReleaseProvider(Protocol):
    """Abstract interface for fetching release metadata and downloading tarballs."""

    def fetch_latest_release(self, repo: str) -> ReleaseInfo: ...

    def fetch_release_by_tag(self, repo: str, tag: str) -> ReleaseInfo: ...

    def download_release(self, release: ReleaseInfo, dest_dir: Path) -> DownloadedRelease: ...


class UpdateRuntimeOps(Protocol):
    """Abstract interface for verification, listener restart, and post-swap health checks."""

    def run_verification_suite(self, staged_dir: Path) -> VerificationResult: ...

    def restart_listener(self, install_dir: Path) -> tuple[bool, str]: ...

    def run_health_check(self, timeout_s: float) -> HealthCheckResult: ...


def _validate_github_https_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_GITHUB_HOSTS:
        raise ValueError(f"disallowed update URL host: {host or 'invalid'}")
    if parsed.username or parsed.password:
        raise ValueError("embedded credentials forbidden in update URL")
    return url


def _require_sha_tarball_url(url: str, commit_sha: str) -> str:
    clean_sha = (commit_sha or "").strip().lower()
    if not _is_full_commit_sha(clean_sha):
        raise ValueError("release commit SHA must be a full 40-hex lowercase digest")
    _validate_github_https_url(url)
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() != "api.github.com":
        raise ValueError("immutable tarball download must use api.github.com")
    expected_suffix = f"/tarball/{clean_sha}"
    if not parsed.path.lower().endswith(expected_suffix):
        raise ValueError("tarball URL is not pinned to the immutable commit SHA")
    return url


class _AllowlistedGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permit HTTPS redirects strictly to allowlisted public GitHub release hosts.

    This opener carries zero credentials. TelegramClient keeps its own strict
    `_NoRedirectHandler` untouched so the bot token surrogate can never redirect.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_github_https_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _assert_within_root(path: Path, root: Path) -> Path:
    """Reject symlinks and paths resolving outside `root`."""
    if path.is_symlink():
        raise ValueError(f"refusing symlink path: {path}")
    root_res = root.resolve()
    target_res = path.resolve()
    if target_res != root_res and root_res not in target_res.parents:
        raise ValueError(f"path escapes root {root_res}: {target_res}")
    return target_res


def _safe_rmtree_within(target: Path, root: Path) -> None:
    """Delete a non-symlink directory strictly inside `root` without following symlinks."""
    if target.is_symlink():
        raise ValueError(f"refusing to remove symlink directory: {target}")
    if not target.exists():
        return
    root_res = root.resolve()
    target_res = target.resolve()
    if target_res == root_res or root_res not in target_res.parents:
        raise ValueError(f"refusing to remove path outside {root_res}: {target_res}")
    for cur_root, dirs, files in os.walk(target_res, topdown=False, followlinks=False):
        cur_path = Path(cur_root)
        for fname in files:
            fpath = cur_path / fname
            fpath.unlink(missing_ok=True)
        for dname in dirs:
            dpath = cur_path / dname
            if dpath.is_symlink():
                dpath.unlink(missing_ok=True)
            else:
                dpath.rmdir()
    target_res.rmdir()


def _safe_extract_tarball(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_uncompressed_bytes: int = UPDATE_MAX_UNCOMPRESSED_BYTES,
    max_file_bytes: int = UPDATE_MAX_FILE_BYTES,
    max_files: int = UPDATE_MAX_FILES,
) -> Path:
    """Safely extract a release tarball with quotas, mode sanitization, and cleanup."""
    if dest_dir.is_symlink():
        raise ValueError("extraction destination must not be a symlink")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    try:
        with tarfile.open(archive_path, mode="r:gz") as tar:
            members = tar.getmembers()
            if not members:
                raise ValueError("empty release archive")
            if len(members) > max_files:
                raise ValueError(f"release archive exceeds file count limit ({max_files})")
            total_declared = 0
            for member in members:
                name = member.name
                if not name or "\x00" in name or name.startswith("/") or name.startswith("\\"):
                    raise ValueError(f"unsafe archive entry path: {name}")
                norm_parts = name.replace("\\", "/").split("/")
                if ".." in norm_parts or ".." in Path(name).parts:
                    raise ValueError(f"path traversal in archive entry: {name}")
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise ValueError(f"unsupported special entry in archive: {name}")
                if not (member.isreg() or member.isdir()):
                    raise ValueError(f"unsupported entry type in archive: {name}")
                if (member.mode & 0o7002) != 0:
                    raise ValueError(
                        f"unsafe permission bits ({oct(member.mode)}) in archive entry: {name}"
                    )
                if member.isreg():
                    if member.size < 0 or member.size > max_file_bytes:
                        raise ValueError(f"archive file exceeds size limit: {name}")
                    total_declared += member.size
                    if total_declared > max_uncompressed_bytes:
                        raise ValueError("release archive exceeds uncompressed size quota")
                target = (dest_root / name).resolve()
                if target != dest_root and dest_root not in target.parents:
                    raise ValueError(f"archive entry escapes destination: {name}")
            tar.extractall(path=dest_root, members=members, filter="data")

        actual_total = 0
        for cur_root, dirs, files in os.walk(dest_root, followlinks=False):
            cur_path = Path(cur_root)
            for dname in dirs:
                if (cur_path / dname).is_symlink():
                    raise ValueError(f"symlink appeared after extraction: {dname}")
            for fname in files:
                fpath = cur_path / fname
                if fpath.is_symlink():
                    raise ValueError(f"symlink appeared after extraction: {fname}")
                fsize = fpath.lstat().st_size
                if fsize > max_file_bytes:
                    raise ValueError(f"extracted file exceeds size limit: {fname}")
                actual_total += fsize
                if actual_total > max_uncompressed_bytes:
                    raise ValueError("extracted release exceeds uncompressed size quota")

        if (dest_root / "pyproject.toml").is_file():
            return dest_root
        subdirs = [
            p
            for p in dest_root.iterdir()
            if not p.is_symlink() and p.is_dir() and (p / "pyproject.toml").is_file()
        ]
        if len(subdirs) == 1:
            return subdirs[0]
        raise ValueError("release archive missing unique root directory with pyproject.toml")
    except Exception:
        with contextlib.suppress(OSError, ValueError):
            _safe_rmtree_within(dest_root, dest_root.parent)
        raise


def _parse_checksum_manifest(text: str, preferred_names: tuple[str, ...]) -> str:
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        match = _CHECKSUM_LINE_RE.match(line.strip())
        if match:
            entries.append((match.group(1).lower(), Path(match.group(2)).name.lower()))
    pref_low = {name.lower() for name in preferred_names}
    for digest, fname in entries:
        if fname in pref_low:
            return digest
    if len(entries) == 1:
        return entries[0][0]
    return ""


class GitHubReleaseProvider:
    """Stdlib HTTPS GitHub Releases/Tags provider with SHA pinning and signature checks."""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        max_tarball_bytes: int = UPDATE_TARBALL_MAX_BYTES,
        allow_custom_repo: bool = False,
        pinned_signer: str = PINNED_UPDATE_SIGNER,
        pinned_workflow_prefix: str = PINNED_UPDATE_WORKFLOW_PREFIX,
    ) -> None:
        self._timeout_s = max(5.0, float(timeout_s))
        self._max_tarball_bytes = max(1024, int(max_tarball_bytes))
        self._allow_custom_repo = bool(allow_custom_repo)
        self._pinned_signer = pinned_signer.strip()
        self._pinned_workflow_prefix = pinned_workflow_prefix.strip()
        self._opener_cached: urllib.request.OpenerDirector | None = None

    @property
    def _opener(self) -> urllib.request.OpenerDirector:
        if self._opener_cached is None:
            self._opener_cached = urllib.request.build_opener(_AllowlistedGitHubRedirectHandler())
        return self._opener_cached

    @_opener.setter
    def _opener(self, value: urllib.request.OpenerDirector) -> None:
        self._opener_cached = value

    def _validate_repo(self, repo: str) -> str:
        return validate_update_repo(repo, allow_custom=self._allow_custom_repo)

    def _get_json(self, url: str) -> Any:
        _validate_github_https_url(url)
        req = urllib.request.Request(  # noqa: S310
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"muse-telegram-bridge/{__version__}",
            },
        )
        with self._opener.open(req, timeout=self._timeout_s) as resp:
            raw = resp.read(2 * 1024 * 1024)
        return json.loads(raw.decode("utf-8"))

    def _get_text_bounded(self, url: str, max_bytes: int = 128 * 1024) -> str:
        _validate_github_https_url(url)
        req = urllib.request.Request(  # noqa: S310
            url,
            headers={"User-Agent": f"muse-telegram-bridge/{__version__}"},
        )
        with self._opener.open(req, timeout=self._timeout_s) as resp:
            raw = resp.read(max_bytes)
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw)

    def _resolve_tag_and_signature(self, repo: str, tag: str) -> tuple[str, bool, str, str, str]:
        """Resolve `(commit_sha, signed, signer, attestation_kind, signature_error)`."""
        quoted = urllib.parse.quote(tag, safe="")
        ref_url = f"https://api.github.com/repos/{repo}/git/ref/tags/{quoted}"
        ref_data = self._get_json(ref_url)
        obj = ref_data.get("object") if isinstance(ref_data, dict) else None
        if not isinstance(obj, dict):
            raise ValueError(f"could not resolve tag ref for {tag}")
        sha = str(obj.get("sha") or "").strip().lower()
        obj_type = str(obj.get("type") or "")
        tag_verified = False
        if obj_type == "tag" and sha:
            tag_obj = self._get_json(f"https://api.github.com/repos/{repo}/git/tags/{sha}")
            if isinstance(tag_obj, dict):
                ver_obj = tag_obj.get("verification")
                if isinstance(ver_obj, dict) and ver_obj.get("verified") is True:
                    tag_verified = True
                inner = tag_obj.get("object")
                if isinstance(inner, dict) and inner.get("sha"):
                    sha = str(inner["sha"]).strip().lower()
        if not _is_full_commit_sha(sha):
            raise ValueError(f"invalid commit sha for tag {tag}")

        signed = False
        signer = ""
        att_kind = "unsigned"
        sig_err = "tag/commit signature not verified"
        with contextlib.suppress(Exception):
            commit_obj = self._get_json(f"https://api.github.com/repos/{repo}/commits/{sha}")
            if isinstance(commit_obj, dict):
                commit_meta = commit_obj.get("commit")
                ver = commit_meta.get("verification") if isinstance(commit_meta, dict) else None
                author = commit_obj.get("author")
                committer = commit_obj.get("committer")
                author_login = str(author.get("login") or "") if isinstance(author, dict) else ""
                committer_login = (
                    str(committer.get("login") or "") if isinstance(committer, dict) else ""
                )
                commit_verified = isinstance(ver, dict) and ver.get("verified") is True
                if commit_verified:
                    if _is_trusted_signer(
                        committer_login,
                        pinned_signer=self._pinned_signer,
                        pinned_workflow_prefix=self._pinned_workflow_prefix,
                    ):
                        signed = True
                        signer = committer_login
                        att_kind = "verified_tag"
                        sig_err = ""
                    else:
                        sig_err = f"signer '{committer_login or 'unknown'}' is not pinned"
                elif tag_verified:
                    if _is_trusted_signer(
                        committer_login,
                        pinned_signer=self._pinned_signer,
                        pinned_workflow_prefix=self._pinned_workflow_prefix,
                    ) and (not author_login or author_login == committer_login):
                        signed = True
                        signer = committer_login
                        att_kind = "verified_tag"
                        sig_err = ""
                    else:
                        sig_err = f"signer '{committer_login or 'unknown'}' is not pinned"
        return sha, signed, signer, att_kind, sig_err

    def _extract_release_digest(self, data: dict[str, Any], tag: str) -> str:
        assets = data.get("assets")
        if not isinstance(assets, list):
            return ""
        checksum_names = {"sha256sums", "sha256sums.txt", f"{tag.lower()}.sha256"}
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "").strip().lower()
            dl_url = str(asset.get("browser_download_url") or "").strip()
            if not dl_url or (aname not in checksum_names and not aname.endswith(".sha256")):
                continue
            with contextlib.suppress(Exception):
                body = self._get_text_bounded(dl_url)
                digest = _parse_checksum_manifest(
                    body, (f"{tag}.tar.gz", "release.tar.gz", "source.tar.gz")
                )
                if _is_sha256_hex(digest):
                    return digest
        return ""

    def _check_github_attestation(self, repo: str, digest: str) -> tuple[bool, str]:
        if not _is_sha256_hex(digest):
            return False, ""
        want_digest = digest.strip().lower()
        url = f"https://api.github.com/repos/{repo}/attestations/sha256:{want_digest}"
        try:
            payload = self._get_json(url)
        except Exception:
            return False, ""
        if not isinstance(payload, dict):
            return False, ""
        attestations = payload.get("attestations")
        if not isinstance(attestations, list):
            return False, ""
        for item in attestations:
            if not isinstance(item, dict):
                continue
            bundle = item.get("bundle")
            if not isinstance(bundle, dict):
                continue
            ver_mat = bundle.get("verificationMaterial")
            envelope = bundle.get("dsseEnvelope")
            if not isinstance(ver_mat, dict) or not ver_mat or not isinstance(envelope, dict):
                continue
            sigs = envelope.get("signatures")
            b64_payload = envelope.get("payload")
            if not isinstance(sigs, list) or not sigs or not isinstance(b64_payload, str):
                continue
            try:
                stmt_raw = base64.b64decode(b64_payload, validate=True).decode("utf-8")
                stmt = json.loads(stmt_raw)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(stmt, dict):
                continue
            subjects = stmt.get("subject")
            if not isinstance(subjects, list):
                continue
            digest_matched = False
            for subj in subjects:
                if not isinstance(subj, dict):
                    continue
                subj_digest = subj.get("digest")
                if not isinstance(subj_digest, dict):
                    continue
                sha_val = str(subj_digest.get("sha256") or "").strip().lower()
                if _is_sha256_hex(sha_val) and hmac.compare_digest(sha_val, want_digest):
                    digest_matched = True
                    break
            if not digest_matched:
                continue
            workflow_uri = _extract_slsa_workflow_uri(stmt.get("predicate"))
            if (
                workflow_uri
                and self._pinned_workflow_prefix
                and workflow_uri.startswith(self._pinned_workflow_prefix)
            ):
                return True, workflow_uri
        return False, ""

    def _build_release_info(
        self,
        repo: str,
        tag: str,
        *,
        changelog: str = "",
        published_at: str = "",
        release_data: dict[str, Any] | None = None,
    ) -> ReleaseInfo:
        ver = parse_semver(tag)
        if ver is None:
            raise ValueError(f"tag is not valid SemVer: {tag}")
        sha, signed, signer, att_kind, sig_err = self._resolve_tag_and_signature(repo, tag)
        digest = (
            self._extract_release_digest(release_data, tag)
            if isinstance(release_data, dict)
            else ""
        )
        if digest and not signed:
            att_ok, att_signer = self._check_github_attestation(repo, digest)
            if att_ok:
                signed = True
                signer = att_signer
                att_kind = "github_attestation"
                sig_err = ""
        if signed and not _is_sha256_hex(digest):
            signed = False
            sig_err = "missing SHA-256 checksum manifest asset"
        tarball_url = f"https://api.github.com/repos/{repo}/tarball/{sha}"
        _require_sha_tarball_url(tarball_url, sha)
        return ReleaseInfo(
            tag=tag,
            version=str(ver),
            commit_sha=sha,
            changelog=changelog.strip()[:2000],
            tarball_url=tarball_url,
            published_at=published_at,
            sha256_digest=digest,
            signed=signed,
            signer=signer,
            attestation_kind=att_kind,
            signature_error=sig_err,
        )

    def fetch_latest_release(self, repo: str) -> ReleaseInfo:
        clean_repo = self._validate_repo(repo)
        url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
        try:
            data = self._get_json(url)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            tags = self._get_json(f"https://api.github.com/repos/{clean_repo}/tags?per_page=30")
            if not isinstance(tags, list):
                raise ValueError("unexpected tags response") from exc
            best: tuple[SemVer, str] | None = None
            for item in tags:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                parsed = parse_semver(name)
                if parsed is not None and (best is None or parsed > best[0]):
                    best = (parsed, name)
            if best is None:
                raise ValueError("no valid SemVer tags found") from exc
            return self._build_release_info(clean_repo, best[1])

        if not isinstance(data, dict):
            raise ValueError("unexpected release payload")
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise ValueError("release missing tag_name")
        return self._build_release_info(
            clean_repo,
            tag,
            changelog=str(data.get("body") or ""),
            published_at=str(data.get("published_at") or ""),
            release_data=data,
        )

    def fetch_release_by_tag(self, repo: str, tag: str) -> ReleaseInfo:
        clean_repo = self._validate_repo(repo)
        clean_tag = tag.strip()
        quoted = urllib.parse.quote(clean_tag, safe="")
        url = f"https://api.github.com/repos/{clean_repo}/releases/tags/{quoted}"
        try:
            data = self._get_json(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return self._build_release_info(clean_repo, clean_tag)
            raise
        if not isinstance(data, dict):
            return self._build_release_info(clean_repo, clean_tag)
        return self._build_release_info(
            clean_repo,
            clean_tag,
            changelog=str(data.get("body") or ""),
            published_at=str(data.get("published_at") or ""),
            release_data=data,
        )

    def download_release(self, release: ReleaseInfo, dest_dir: Path) -> DownloadedRelease:
        if not _is_sha256_hex(release.sha256_digest):
            raise ValueError("release missing valid SHA-256 digest")
        sha_url = _require_sha_tarball_url(release.tarball_url, release.commit_sha)
        if dest_dir.is_symlink():
            raise ValueError("download destination must not be a symlink")
        dest_dir.mkdir(parents=True, exist_ok=True)
        archive_path = dest_dir / "release.tar.gz"
        extract_dir = dest_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        req = urllib.request.Request(  # noqa: S310
            sha_url,
            headers={"User-Agent": f"muse-telegram-bridge/{__version__}"},
        )
        hasher = hashlib.sha256()
        total = 0
        try:
            with (
                self._opener.open(req, timeout=max(60.0, self._timeout_s)) as resp,
                archive_path.open("wb") as handle,
            ):
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self._max_tarball_bytes:
                        raise ValueError("release tarball exceeds maximum allowed size")
                    hasher.update(chunk)
                    handle.write(chunk)
            computed = hasher.hexdigest().lower()
            if not hmac.compare_digest(computed, release.sha256_digest.strip().lower()):
                raise ValueError("release tarball SHA-256 digest mismatch")
            staged_dir = _safe_extract_tarball(archive_path, extract_dir)
        except Exception:
            with contextlib.suppress(OSError):
                archive_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError, ValueError):
                _safe_rmtree_within(extract_dir, dest_dir)
            raise
        with contextlib.suppress(OSError):
            archive_path.unlink(missing_ok=True)
        return DownloadedRelease(
            release=release,
            staged_dir=staged_dir,
            verified_commit_sha=release.commit_sha.strip().lower(),
            computed_sha256=computed,
            verified_signer=release.signer if release.signed else "",
        )


def _static_ast_check(staged_dir: Path) -> tuple[bool, str]:
    """Parse every Python file under telegram_bridge/ and bin/ without executing code."""
    for rel in ("telegram_bridge", "bin"):
        root = staged_dir / rel
        if not root.exists():
            continue
        if root.is_symlink():
            return False, f"symlink forbidden in {rel}"
        for cur_root, dirs, files in os.walk(root, followlinks=False):
            cur_path = Path(cur_root)
            for dname in dirs:
                if (cur_path / dname).is_symlink():
                    return False, f"symlink forbidden in {rel}/{dname}"
            for fname in files:
                fpath = cur_path / fname
                if fpath.is_symlink():
                    return False, f"symlink forbidden in {rel}/{fname}"
                if not fname.endswith(".py"):
                    continue
                try:
                    source = fpath.read_text(encoding="utf-8")
                    ast.parse(source, filename=str(fpath.relative_to(staged_dir)))
                except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as exc:
                    return False, f"ast check failed for {fname}: {exc}"
    return True, "ast ok"


def _set_tree_readonly(root: Path) -> list[tuple[Path, int]]:
    saved: list[tuple[Path, int]] = []
    for cur_root, dirs, files in os.walk(root, topdown=False, followlinks=False):
        cur_path = Path(cur_root)
        for fname in files:
            fpath = cur_path / fname
            if fpath.is_symlink():
                continue
            with contextlib.suppress(OSError):
                mode = stat.S_IMODE(fpath.lstat().st_mode)
                saved.append((fpath, mode))
                os.chmod(fpath, mode & ~0o222)
        for dname in dirs:
            dpath = cur_path / dname
            if dpath.is_symlink():
                continue
            with contextlib.suppress(OSError):
                mode = stat.S_IMODE(dpath.lstat().st_mode)
                saved.append((dpath, mode))
                os.chmod(dpath, mode & ~0o222)
    with contextlib.suppress(OSError):
        root_mode = stat.S_IMODE(root.lstat().st_mode)
        saved.append((root, root_mode))
        os.chmod(root, root_mode & ~0o222)
    return saved


def _restore_tree_modes(saved: list[tuple[Path, int]]) -> None:
    # Restore in reverse order so parent directory write bits return before children.
    for path, mode in reversed(saved):
        with contextlib.suppress(OSError):
            os.chmod(path, mode)


def _tree_snapshot(root: Path) -> dict[str, tuple[int, str]]:
    """Map relative path -> (size, sha256) for every regular file under root.

    Used to detect staged-tree mutation during sandboxed verification even
    when the process runs as root, where read-only permission bits do not
    block writes.
    """
    snap: dict[str, tuple[int, str]] = {}
    for cur_root, _dirs, files in os.walk(root, followlinks=False):
        for fname in files:
            fpath = Path(cur_root) / fname
            if fpath.is_symlink():
                continue
            try:
                data = fpath.read_bytes()
            except OSError:
                continue
            snap[str(fpath.relative_to(root))] = (len(data), hashlib.sha256(data).hexdigest())
    return snap


def _extract_slsa_workflow_uri(predicate: Any) -> str:
    """Extract normalized GitHub workflow URI from SLSA v1 or v0.2 in-toto predicate."""
    if not isinstance(predicate, dict):
        return ""
    build_def = predicate.get("buildDefinition")
    if isinstance(build_def, dict):
        ext = build_def.get("externalParameters")
        if isinstance(ext, dict):
            wf = ext.get("workflow")
            if isinstance(wf, dict):
                repo_url = str(wf.get("repository") or "").strip().rstrip("/")
                wf_path = str(wf.get("path") or "").strip().lstrip("/")
                if repo_url and wf_path:
                    return f"{repo_url}/{wf_path}"
    invocation = predicate.get("invocation")
    if isinstance(invocation, dict):
        cfg_src = invocation.get("configSource")
        if isinstance(cfg_src, dict):
            uri = str(cfg_src.get("uri") or "").strip()
            entry = str(cfg_src.get("entryPoint") or "").strip().lstrip("/")
            if uri.startswith("git+https://"):
                uri = uri[len("git+") :]
            uri = uri.split("@", 1)[0].rstrip("/")
            if uri.endswith(".git"):
                uri = uri[:-4]
            if uri and entry:
                return f"{uri}/{entry}"
    return ""


_SANDBOX_IMPORT_SCRIPT = r"""
import _socket, os, socket, sys, urllib.request
if os.name == "posix":
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
def _blocked(*_args, **_kwargs):
    raise PermissionError("network disabled in update verification sandbox")
socket.socket = _blocked  # type: ignore[assignment]
_socket.socket = _blocked  # type: ignore[assignment]
socket.create_connection = _blocked  # type: ignore[assignment]
urllib.request.urlopen = _blocked  # type: ignore[assignment]
staged = sys.argv[1]
sys.path.insert(0, staged)
import telegram_bridge  # noqa: F401
import telegram_bridge.entrypoints.daemon  # noqa: F401
"""


class LocalUpdateRuntimeOps:
    """Default sandboxed static verification, restart, and bounded health check."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self._sleep = sleep_fn
        self._clock = clock_fn

    def run_verification_suite(self, staged_dir: Path) -> VerificationResult:
        """Verify staged release via static AST parse and sandboxed isolated import."""
        if staged_dir.is_symlink() or not staged_dir.is_dir():
            return VerificationResult(False, "failed", "staged directory invalid or symlink")
        ast_ok, ast_detail = _static_ast_check(staged_dir)
        if not ast_ok:
            return VerificationResult(False, "failed", scrub_secrets(ast_detail)[:240])

        sandbox_tmp = Path(tempfile.mkdtemp(prefix="upd_sbx_"))
        saved_modes: list[tuple[Path, int]] = []
        before = _tree_snapshot(staged_dir)
        try:
            if os.name == "posix":
                os.chmod(sandbox_tmp, 0o700)
                saved_modes = _set_tree_readonly(staged_dir)
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(sandbox_tmp),
                "TMPDIR": str(sandbox_tmp),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
            }
            proc = subprocess.run(  # noqa: S603
                [sys.executable, "-I", "-B", "-c", _SANDBOX_IMPORT_SCRIPT, str(staged_dir)],
                cwd=sandbox_tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            after = _tree_snapshot(staged_dir)
            if after != before:
                # Remove files created during verification (root bypasses
                # read-only bits, so detection must also clean up).
                for rel in after.keys() - before.keys():
                    with contextlib.suppress(OSError):
                        (staged_dir / rel).unlink()
                return VerificationResult(
                    False,
                    "sandbox_import",
                    "staged tree mutated during sandboxed verification",
                )
            if proc.returncode != 0:
                detail = scrub_secrets((proc.stdout + "\n" + proc.stderr).strip())[-300:]
                return VerificationResult(
                    False,
                    "sandbox_import",
                    detail or f"sandbox import exit {proc.returncode}",
                )
            return VerificationResult(
                True,
                "sandbox_import",
                "static AST + isolated read-only import passed (no staged tests executed)",
            )
        except Exception as exc:
            return VerificationResult(
                False,
                "sandbox_import",
                scrub_secrets(f"sandbox error: {exc}")[:240],
            )
        finally:
            if saved_modes:
                _restore_tree_modes(saved_modes)
            with contextlib.suppress(OSError, ValueError):
                _safe_rmtree_within(sandbox_tmp, sandbox_tmp.parent)

    def restart_listener(self, install_dir: Path) -> tuple[bool, str]:
        """Request a fresh-environment restart via atomic 0600 restart-request marker.

        Restarting from inside the updater inherits stale systemd egress-proxy
        credentials. An external ensure-listener caller consumes this marker
        with a fresh environment and verifies the new MainPID.
        """
        marker_path = self.store.paths.restart_request
        pyproj_ver, init_ver, _ = _read_staged_versions(install_dir)
        target_version = pyproj_ver or init_ver or ""
        payload = {
            "requested_at": self._clock(),
            "install_dir": str(install_dir),
            "target_version": target_version,
            "reason": "update",
        }
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        tmp_path = marker_path.parent / (
            f".{marker_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            marker_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(
                str(tmp_path),
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, marker_path)
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    os.chmod(marker_path, 0o600)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            detail = scrub_secrets(f"restart marker write failed: {exc}")[:200]
            return False, detail
        log_event(
            _LOGGER,
            logging.INFO,
            "listener_restart_requested",
            target_version=target_version,
            reason="update",
        )
        return True, "restart requested (external ensure, fresh environment)"

    def run_health_check(self, timeout_s: float) -> HealthCheckResult:
        deadline = self._clock() + max(1.0, float(timeout_s))
        last_hb_ok = False
        last_doc_ok = False
        last_me_ok = False
        last_detail = ""
        while True:
            now = self._clock()
            hb_age = self.store.file_age(self.store.paths.loop_heartbeat, now)
            last_hb_ok = hb_age is not None and hb_age <= self.config.timing.loop_hb_stale_s

            settings = self.store.get_settings()
            _, _tz_name, tz_err = resolve_owner_timezone(settings, self.config.timezone)
            fw_ok = self.config.is_owner_configured and self.store.is_chat_allowed(
                self.config.owner_id
            )
            quarantined = self.store.list_quarantined_files()
            last_doc_ok = tz_err is None and fw_ok and len(quarantined) == 0

            me_res = self.transport.call("getMe", {})
            last_me_ok = bool(me_res.get("ok"))

            if last_hb_ok and last_doc_ok and last_me_ok:
                return HealthCheckResult(True, True, True, True, "all checks passed")

            reasons: list[str] = []
            if not last_hb_ok:
                reasons.append("heartbeat stale")
            if not last_doc_ok:
                reasons.append("doctor check failed")
            if not last_me_ok:
                reasons.append("getMe failed")
            last_detail = ", ".join(reasons)
            if now >= deadline:
                return HealthCheckResult(False, last_hb_ok, last_doc_ok, last_me_ok, last_detail)
            self._sleep(min(2.0, max(0.1, deadline - now)))


def _read_staged_versions(staged_dir: Path) -> tuple[str | None, str | None, str]:
    """Read `(pyproject_version, init_version, error)` from a staged release directory."""
    pyproject_path = staged_dir / "pyproject.toml"
    init_path = staged_dir / "telegram_bridge" / "__init__.py"
    if pyproject_path.is_symlink() or not pyproject_path.is_file():
        return None, None, "missing or symlinked pyproject.toml"
    if init_path.is_symlink() or not init_path.is_file():
        return None, None, "missing or symlinked telegram_bridge/__init__.py"
    try:
        parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        proj = parsed.get("project")
        pyproj_ver = str(proj.get("version") or "").strip() if isinstance(proj, dict) else ""
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        return None, None, f"invalid pyproject.toml: {exc}"
    try:
        init_text = init_path.read_text(encoding="utf-8")
    except OSError as exc:
        return pyproj_ver or None, None, f"could not read __init__.py: {exc}"
    match = _INIT_VERSION_RE.search(init_text)
    init_ver = match.group(1).strip() if match else ""
    return pyproj_ver or None, init_ver or None, ""


def _copy_tree_excluding(
    src: Path,
    dst: Path,
    *,
    root_src: Path | None = None,
    root_dst: Path | None = None,
) -> None:
    """Copy code tree safely, rejecting symlinks/escapes and excluding local secret files."""
    r_src = root_src if root_src is not None else src
    r_dst = root_dst if root_dst is not None else dst
    src_res = _assert_within_root(src, r_src)
    dst_res = _assert_within_root(dst, r_dst)
    dst_res.mkdir(parents=True, exist_ok=True)
    for item in src_res.iterdir():
        if _is_excluded_name(item.name) or item.is_symlink():
            continue
        target = dst_res / item.name
        _assert_within_root(item, r_src)
        _assert_within_root(target, r_dst)
        if item.is_dir():
            _copy_tree_excluding(item, target, root_src=r_src, root_dst=r_dst)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target, follow_symlinks=False)


def _replace_code_tree(
    src: Path,
    dst: Path,
    *,
    root_src: Path | None = None,
    root_dst: Path | None = None,
) -> None:
    """Replace code entries safely without following symlinks or touching excluded secrets."""
    r_src = root_src if root_src is not None else src
    r_dst = root_dst if root_dst is not None else dst
    src_res = _assert_within_root(src, r_src)
    dst_res = _assert_within_root(dst, r_dst)
    dst_res.mkdir(parents=True, exist_ok=True)
    src_items = [
        p for p in src_res.iterdir() if not _is_excluded_name(p.name) and not p.is_symlink()
    ]
    src_names = {p.name for p in src_items}
    for existing in list(dst_res.iterdir()):
        if _is_excluded_name(existing.name):
            continue
        if existing.is_symlink():
            raise ValueError(f"refusing symlink in install tree during swap: {existing}")
        _assert_within_root(existing, r_dst)
        if existing.name not in src_names:
            if existing.is_dir():
                _safe_rmtree_within(existing, r_dst)
            else:
                existing.unlink(missing_ok=True)
        elif existing.is_dir() and (src_res / existing.name).is_dir():
            _replace_code_tree(src_res / existing.name, existing, root_src=r_src, root_dst=r_dst)
        elif existing.is_dir() != (src_res / existing.name).is_dir():
            if existing.is_dir():
                _safe_rmtree_within(existing, r_dst)
            else:
                existing.unlink(missing_ok=True)
    for item in src_items:
        target = dst_res / item.name
        _assert_within_root(item, r_src)
        _assert_within_root(target, r_dst)
        if item.is_dir():
            if not target.is_dir():
                _copy_tree_excluding(item, target, root_src=r_src, root_dst=r_dst)
        elif item.is_file():
            shutil.copy2(item, target, follow_symlinks=False)


def _assert_tree_symlink_free(root: Path) -> None:
    """Reject any symlink at `root` or among non-excluded descendants."""
    if root.is_symlink():
        raise ValueError(f"refusing symlink root directory: {root}")
    for cur_root, dirs, files in os.walk(root, followlinks=False):
        cur_path = Path(cur_root)
        keep_dirs: list[str] = []
        for dname in dirs:
            if _is_excluded_name(dname):
                continue
            dpath = cur_path / dname
            if dpath.is_symlink():
                raise ValueError(f"refusing symlink directory in install tree: {dpath}")
            keep_dirs.append(dname)
        dirs[:] = keep_dirs
        for fname in files:
            if _is_excluded_name(fname):
                continue
            fpath = cur_path / fname
            if fpath.is_symlink():
                raise ValueError(f"refusing symlink file in install tree: {fpath}")


def _prune_confirmations_map(cur: Any, now_ts: float) -> dict[str, dict[str, Any]]:
    if not isinstance(cur, dict):
        return {}
    live: dict[str, dict[str, Any]] = {}
    for tok, rec in cur.items():
        if not isinstance(rec, dict):
            continue
        exp = rec.get("expires_at")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and float(exp) > now_ts:
            live[str(tok)] = dict(rec)
    if len(live) > 20:
        ordered = sorted(live.items(), key=lambda pair: float(pair[1].get("created_at") or 0.0))
        live = dict(ordered[-20:])
    return live


class UpdateService:
    """Orchestrates verified check, confirmation, backup, swap, rollback, and auto-check."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        provider: ReleaseProvider | None = None,
        runtime_ops: UpdateRuntimeOps | None = None,
        metrics: MetricsStore | None = None,
        clock_fn: Callable[[], float] = time.time,
        current_version_fn: Callable[[], str] | None = None,
        health_check_timeout_s: float = UPDATE_HEALTH_CHECK_TIMEOUT_S,
        pinned_signer: str = PINNED_UPDATE_SIGNER,
        pinned_workflow_prefix: str = PINNED_UPDATE_WORKFLOW_PREFIX,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self._pinned_signer = pinned_signer.strip()
        self._pinned_workflow_prefix = pinned_workflow_prefix.strip()
        self.provider: ReleaseProvider = provider or GitHubReleaseProvider(
            allow_custom_repo=config.allow_custom_update_repo,
            pinned_signer=self._pinned_signer,
            pinned_workflow_prefix=self._pinned_workflow_prefix,
        )
        self.runtime_ops: UpdateRuntimeOps = runtime_ops or LocalUpdateRuntimeOps(
            config, store, transport, clock_fn=clock_fn
        )
        self.metrics = metrics
        self._clock = clock_fn
        self._current_version = current_version_fn or (lambda: __version__)
        self._health_timeout_s = max(1.0, float(health_check_timeout_s))
        self._apply_lock = threading.Lock()

    def state_snapshot(self) -> dict[str, Any]:
        """Read persisted update state strictly from local Store (offline)."""
        return self.store.read_dict(self.store.paths.update_state)

    def _update_state(self, updater: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        return self.store.update_dict(self.store.paths.update_state, updater)

    def _verify_release_trust(
        self,
        release: ReleaseInfo,
        downloaded: DownloadedRelease | None = None,
    ) -> tuple[bool, str]:
        if not _is_full_commit_sha(release.commit_sha):
            return False, "release commit SHA is not a full 40-hex commit ID"
        if not _is_sha256_hex(release.sha256_digest):
            return False, "release missing valid SHA-256 digest"
        if not release.signed:
            return False, release.signature_error or "release is unsigned"
        if not _is_trusted_signer(
            release.signer,
            pinned_signer=self._pinned_signer,
            pinned_workflow_prefix=self._pinned_workflow_prefix,
        ):
            return False, f"untrusted release signer: {release.signer or 'unknown'}"
        if downloaded is not None:
            want_sha = release.commit_sha.strip().lower()
            got_sha = downloaded.verified_commit_sha.strip().lower()
            if not _is_full_commit_sha(got_sha) or not hmac.compare_digest(got_sha, want_sha):
                return False, "downloaded commit SHA does not match release metadata"
            want_digest = release.sha256_digest.strip().lower()
            got_digest = downloaded.computed_sha256.strip().lower()
            if not _is_sha256_hex(got_digest) or not hmac.compare_digest(got_digest, want_digest):
                return False, "downloaded archive SHA-256 digest mismatch"
            if not _is_trusted_signer(
                downloaded.verified_signer,
                pinned_signer=self._pinned_signer,
                pinned_workflow_prefix=self._pinned_workflow_prefix,
            ):
                return False, "downloaded artifact signer is not pinned"
        return True, ""

    def create_confirmation(
        self,
        check_res: UpdateCheckResult,
        *,
        chat_id: int | str,
        message_id: int | None = None,
        now: float | None = None,
    ) -> str:
        """Mint a single-use token binding update confirmation to chat, message, SHA, and digest."""
        if (
            not check_res.signed
            or not _is_full_commit_sha(check_res.commit_sha)
            or not _is_sha256_hex(check_res.sha256_digest)
        ):
            raise ValueError("cannot create confirmation token for unsigned or unpinned release")
        current_ts = float(now) if now is not None else float(self._clock())
        token = secrets.token_hex(8)
        ttl_s = max(60.0, float(self.config.timing.update_confirm_ttl_s))
        rec: dict[str, Any] = {
            "tag": check_res.latest_tag,
            "version": check_res.latest_version,
            "commit_sha": check_res.commit_sha.strip().lower(),
            "sha256_digest": check_res.sha256_digest.strip().lower(),
            "signer": check_res.signer,
            "chat_id": str(chat_id),
            "message_id": int(message_id) if isinstance(message_id, int) else None,
            "created_at": current_ts,
            "expires_at": current_ts + ttl_s,
        }

        def _store(cur: dict[str, Any]) -> dict[str, Any]:
            pending = _prune_confirmations_map(cur.get("pending_confirmations"), current_ts)
            pending[token] = rec
            return {**cur, "pending_confirmations": pending}

        self._update_state(_store)
        return token

    def bind_confirmation_message(self, token: str, message_id: int) -> None:
        """Attach the Telegram prompt message_id to an already-minted confirmation token."""
        clean_tok = token.strip()
        if not clean_tok or not isinstance(message_id, int) or isinstance(message_id, bool):
            return

        def _bind(cur: dict[str, Any]) -> dict[str, Any]:
            raw_pending = cur.get("pending_confirmations")
            if not isinstance(raw_pending, dict) or clean_tok not in raw_pending:
                return cur
            rec = raw_pending[clean_tok]
            if not isinstance(rec, dict) or rec.get("message_id") is not None:
                return cur
            updated_pending = {k: dict(v) for k, v in raw_pending.items() if isinstance(v, dict)}
            updated_pending[clean_tok]["message_id"] = int(message_id)
            return {**cur, "pending_confirmations": updated_pending}

        self._update_state(_bind)

    def discard_confirmation(self, token: str) -> None:
        """Atomically remove an unsent or aborted update confirmation token."""
        clean_tok = token.strip()
        if not clean_tok:
            return

        def _drop(cur: dict[str, Any]) -> dict[str, Any]:
            raw_pending = cur.get("pending_confirmations")
            if not isinstance(raw_pending, dict) or clean_tok not in raw_pending:
                return cur
            updated_pending = {
                k: dict(v) for k, v in raw_pending.items() if k != clean_tok and isinstance(v, dict)
            }
            return {**cur, "pending_confirmations": updated_pending}

        self._update_state(_drop)

    def consume_confirmation(
        self,
        token: str,
        *,
        chat_id: int | str,
        message_id: int | None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically validate and consume a single-use update confirmation token."""
        clean_tok = token.strip()
        if not clean_tok:
            return None
        current_ts = float(now) if now is not None else float(self._clock())
        result: list[dict[str, Any] | None] = [None]

        def _consume(cur: dict[str, Any]) -> dict[str, Any]:
            pending = _prune_confirmations_map(cur.get("pending_confirmations"), current_ts)
            rec = pending.get(clean_tok)
            if isinstance(rec, dict):
                bound_chat = str(rec.get("chat_id") or "")
                bound_mid = rec.get("message_id")
                chat_ok = bound_chat == str(chat_id)
                mid_ok = (
                    isinstance(bound_mid, int)
                    and not isinstance(bound_mid, bool)
                    and isinstance(message_id, int)
                    and not isinstance(message_id, bool)
                    and int(message_id) == int(bound_mid)
                )
                if chat_ok and mid_ok:
                    pending.pop(clean_tok, None)
                    result[0] = dict(rec)
            return {**cur, "pending_confirmations": pending}

        self._update_state(_consume)
        return result[0]

    def check_for_update(
        self,
        now: float | None = None,
        *,
        source: str = "manual",
    ) -> UpdateCheckResult:
        """Check latest published release/tag against running version and record state."""
        current_ts = float(now) if now is not None else float(self._clock())
        cur_ver = self._current_version()
        log_event(_LOGGER, logging.INFO, "update_check_started", source=source, current=cur_ver)
        try:
            clean_repo = validate_update_repo(
                self.config.update_repo,
                allow_custom=self.config.allow_custom_update_repo,
            )
            release = self.provider.fetch_latest_release(clean_repo)
        except Exception as exc:
            err = _describe_fetch_error(exc)
            self._update_state(
                lambda cur: {
                    **cur,
                    "last_check": {
                        "ts": current_ts,
                        "source": source,
                        "status": "error",
                        "current_version": cur_ver,
                        "error": err,
                    },
                }
            )
            if self.metrics is not None:
                self.metrics.inc("update_check_errors")
            log_event(_LOGGER, logging.WARNING, "update_check_failed", source=source, error=err)
            return UpdateCheckResult(ok=False, current_version=cur_ver, error=err)

        change = classify_version_change(cur_ver, release.version)
        available = change in ("patch", "minor", "major")
        major_gate = change == "major"
        trust_ok, trust_err = self._verify_release_trust(release)
        self._update_state(
            lambda cur: {
                **cur,
                "last_check": {
                    "ts": current_ts,
                    "source": source,
                    "status": "ok",
                    "current_version": cur_ver,
                    "latest_version": release.version,
                    "latest_tag": release.tag,
                    "change_kind": change,
                    "update_available": available,
                    "commit_sha": release.commit_sha,
                    "sha256_digest": release.sha256_digest,
                    "signed": trust_ok,
                    "signer": release.signer if trust_ok else "",
                },
            }
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "update_check_completed",
            source=source,
            current=cur_ver,
            latest=release.version,
            change_kind=change,
        )
        return UpdateCheckResult(
            ok=True,
            current_version=cur_ver,
            latest_version=release.version,
            latest_tag=release.tag,
            change_kind=change,
            update_available=available,
            major_gate=major_gate,
            changelog=release.changelog,
            commit_sha=release.commit_sha,
            sha256_digest=release.sha256_digest,
            signer=release.signer if trust_ok else "",
            signed=trust_ok,
            attestation_kind=release.attestation_kind,
            signature_error="" if trust_ok else trust_err,
        )

    def _rollback_from_backup(
        self,
        backup_dir: Path,
        install_dir: Path,
        *,
        from_version: str,
        to_version: str,
        reason: str,
        now_ts: float,
    ) -> UpdateApplyResult:
        try:
            _replace_code_tree(backup_dir, install_dir)
            restart_ok, restart_detail = self.runtime_ops.restart_listener(install_dir)
        except Exception as exc:
            err = scrub_secrets(f"{reason}; rollback error: {exc}")[:300]
            log_event(_LOGGER, logging.ERROR, "update_rollback_failed", error=err)
            return UpdateApplyResult(
                ok=False,
                stage="rollback_failed",
                from_version=from_version,
                to_version=to_version,
                backup_path=str(backup_dir),
                error=err,
                rolled_back=False,
            )

        if not restart_ok:
            err = scrub_secrets(f"{reason}; rollback restart failed: {restart_detail}")[:300]
            log_event(_LOGGER, logging.ERROR, "update_rollback_failed", error=err)
            return UpdateApplyResult(
                ok=False,
                stage="rollback_failed",
                from_version=from_version,
                to_version=to_version,
                backup_path=str(backup_dir),
                error=err,
                rolled_back=False,
            )

        clean_reason = scrub_secrets(reason)[:300]
        self._update_state(
            lambda cur: {
                **cur,
                "last_rollback": {
                    "ts": now_ts,
                    "from_version": to_version,
                    "to_version": from_version,
                    "reason": clean_reason,
                    "backup_path": str(backup_dir),
                },
            }
        )
        if self.metrics is not None:
            self.metrics.inc("updates_rolled_back")
        log_event(
            _LOGGER,
            logging.WARNING,
            "update_rolled_back",
            from_version=to_version,
            to_version=from_version,
            reason=clean_reason,
        )
        return UpdateApplyResult(
            ok=False,
            stage="rolled_back",
            from_version=from_version,
            to_version=to_version,
            backup_path=str(backup_dir),
            error=clean_reason,
            rolled_back=True,
        )

    def apply_update(
        self,
        tag: str,
        *,
        auto: bool = False,
        now: float | None = None,
        expected_sha: str = "",
        expected_digest: str = "",
    ) -> UpdateApplyResult:
        """Execute the verified 6-step safe self-update pipeline with automatic rollback."""
        current_ts = float(now) if now is not None else float(self._clock())
        cur_ver = self._current_version()
        install_dir = self.config.install_dir
        backups_root = self.store.paths.update_backups_dir
        if install_dir.is_symlink():
            return UpdateApplyResult(
                ok=False,
                stage="aborted_pre_swap",
                from_version=cur_ver,
                to_version=tag,
                error="install_dir must not be a symlink",
            )
        if backups_root.is_symlink():
            return UpdateApplyResult(
                ok=False,
                stage="aborted_pre_swap",
                from_version=cur_ver,
                to_version=tag,
                error="update_backups_dir must not be a symlink",
            )
        backups_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(backups_root, 0o700)

        if not self._apply_lock.acquire(blocking=False):
            return UpdateApplyResult(
                ok=False,
                stage="busy",
                from_version=cur_ver,
                to_version=tag,
                error="another update is already in progress",
            )
        try:
            with file_lock(self.store.paths.state_dir / "update_apply.lock"):
                return self._apply_locked(
                    tag,
                    auto=auto,
                    now_ts=current_ts,
                    cur_ver=cur_ver,
                    install_dir=install_dir,
                    backups_root=backups_root,
                    expected_sha=expected_sha,
                    expected_digest=expected_digest,
                )
        finally:
            self._apply_lock.release()

    def _apply_locked(
        self,
        tag: str,
        *,
        auto: bool,
        now_ts: float,
        cur_ver: str,
        install_dir: Path,
        backups_root: Path,
        expected_sha: str = "",
        expected_digest: str = "",
    ) -> UpdateApplyResult:
        try:
            clean_repo = validate_update_repo(
                self.config.update_repo,
                allow_custom=self.config.allow_custom_update_repo,
            )
            release = self.provider.fetch_release_by_tag(clean_repo, tag)
        except Exception as exc:
            err = _describe_fetch_error(exc)
            return UpdateApplyResult(
                ok=False, stage="fetch_failed", from_version=cur_ver, to_version=tag, error=err
            )

        change = classify_version_change(cur_ver, release.version)
        if change == "downgrade":
            return UpdateApplyResult(
                ok=False,
                stage="downgrade_refused",
                from_version=cur_ver,
                to_version=release.version,
                error="downgrades are never applied automatically",
            )
        if change in ("none", "invalid"):
            return UpdateApplyResult(
                ok=False,
                stage="not_newer",
                from_version=cur_ver,
                to_version=release.version,
                error=f"target version is {change}",
            )
        if auto and change == "major":
            return UpdateApplyResult(
                ok=False,
                stage="major_gate",
                from_version=cur_ver,
                to_version=release.version,
                error="major version upgrades require explicit owner confirmation",
            )

        if expected_sha and not hmac.compare_digest(
            expected_sha.strip().lower(), release.commit_sha.strip().lower()
        ):
            msg = "release commit SHA changed since confirmation"
            log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
            return UpdateApplyResult(
                ok=False,
                stage="aborted_pre_swap",
                from_version=cur_ver,
                to_version=release.version,
                error=msg,
            )
        if expected_digest and not hmac.compare_digest(
            expected_digest.strip().lower(), release.sha256_digest.strip().lower()
        ):
            msg = "release SHA-256 digest changed since confirmation"
            log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
            return UpdateApplyResult(
                ok=False,
                stage="aborted_pre_swap",
                from_version=cur_ver,
                to_version=release.version,
                error=msg,
            )

        trust_ok, trust_err = self._verify_release_trust(release)
        if not trust_ok:
            log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=trust_err)
            return UpdateApplyResult(
                ok=False,
                stage="unsigned_refused",
                from_version=cur_ver,
                to_version=release.version,
                commit_sha=release.commit_sha,
                sha256_digest=release.sha256_digest,
                signer=release.signer,
                error=trust_err,
            )

        try:
            _assert_tree_symlink_free(install_dir)
        except ValueError as exc:
            msg = scrub_secrets(str(exc))[:240]
            log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
            return UpdateApplyResult(
                ok=False,
                stage="aborted_pre_swap",
                from_version=cur_ver,
                to_version=release.version,
                error=msg,
            )

        # Step 1: Download SHA-addressed release to isolated temp directory.
        staging_root = Path(tempfile.mkdtemp(prefix="upd_stage_", dir=str(backups_root)))
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(staging_root, 0o700)
        try:
            try:
                downloaded = self.provider.download_release(release, staging_root)
            except Exception as exc:
                err = scrub_secrets(str(exc))[:240]
                log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=err)
                return UpdateApplyResult(
                    ok=False,
                    stage="aborted_pre_swap",
                    from_version=cur_ver,
                    to_version=release.version,
                    error=f"download failed: {err}",
                )

            # Step 2: Verify SHA, digest, signer, versions, and sandboxed static import.
            dl_ok, dl_err = self._verify_release_trust(release, downloaded)
            if not dl_ok:
                log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=dl_err)
                return UpdateApplyResult(
                    ok=False,
                    stage="aborted_pre_swap",
                    from_version=cur_ver,
                    to_version=release.version,
                    error=dl_err,
                )

            pyproj_ver, init_ver, read_err = _read_staged_versions(downloaded.staged_dir)
            if read_err or pyproj_ver != release.version or init_ver != release.version:
                msg = read_err or (
                    f"version mismatch: tag={release.version}, "
                    f"pyproject={pyproj_ver}, __init__={init_ver}"
                )
                log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
                return UpdateApplyResult(
                    ok=False,
                    stage="aborted_pre_swap",
                    from_version=cur_ver,
                    to_version=release.version,
                    error=msg,
                )

            ver_res = self.runtime_ops.run_verification_suite(downloaded.staged_dir)
            if not ver_res.ok:
                msg = f"verification ({ver_res.mode}) failed: {scrub_secrets(ver_res.detail)[:200]}"
                log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
                return UpdateApplyResult(
                    ok=False,
                    stage="aborted_pre_swap",
                    from_version=cur_ver,
                    to_version=release.version,
                    verification_mode=ver_res.mode,
                    verification_detail=ver_res.detail,
                    error=msg,
                )

            # Step 3: Back up current live code directory (0700, symlink-safe, secrets excluded).
            ts_tag = datetime.fromtimestamp(now_ts, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
            backup_dir = backups_root / f"backup-{cur_ver}-{ts_tag}"
            suffix = 1
            while backup_dir.exists():
                backup_dir = backups_root / f"backup-{cur_ver}-{ts_tag}-{suffix}"
                suffix += 1
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    os.chmod(backup_dir, 0o700)
            _copy_tree_excluding(install_dir, backup_dir)
            self._update_state(
                lambda cur: {
                    **cur,
                    "retained_backup_path": str(backup_dir),
                    "backup_owner_confirmed": False,
                }
            )
            log_event(
                _LOGGER,
                logging.INFO,
                "update_backup_created",
                backup_name=backup_dir.name,
                from_version=cur_ver,
            )

            # Step 4: Swap code excluding local config and secret/state files.
            try:
                _replace_code_tree(downloaded.staged_dir, install_dir)
            except Exception as exc:
                return self._rollback_from_backup(
                    backup_dir,
                    install_dir,
                    from_version=cur_ver,
                    to_version=release.version,
                    reason=f"code swap failed: {exc}",
                    now_ts=now_ts,
                )

            # Step 5: Restart listener (external fresh-environment marker or inline ops).
            restart_ok, restart_detail = self.runtime_ops.restart_listener(install_dir)
            if not restart_ok:
                return self._rollback_from_backup(
                    backup_dir,
                    install_dir,
                    from_version=cur_ver,
                    to_version=release.version,
                    reason=f"listener restart failed: {restart_detail}",
                    now_ts=now_ts,
                )

            restart_pending = restart_detail.startswith("restart requested")
            if restart_pending:
                # External ensure consumes the marker after a short grace period;
                # probing now would only inspect the old running process.
                self._update_state(
                    lambda cur: {
                        **cur,
                        "last_update": {
                            "ts": now_ts,
                            "from_version": cur_ver,
                            "to_version": release.version,
                            "tag": release.tag,
                            "commit_sha": release.commit_sha.strip().lower(),
                            "sha256_digest": downloaded.computed_sha256.strip().lower(),
                            "signer": downloaded.verified_signer,
                            "auto": auto,
                            "verification_mode": ver_res.mode,
                            "verification_detail": scrub_secrets(ver_res.detail)[:200],
                            "backup_path": str(backup_dir),
                            "health_check_passed": False,
                            "restart_pending": True,
                            "owner_interaction_confirmed": False,
                        },
                        "retained_backup_path": str(backup_dir),
                        "backup_owner_confirmed": False,
                    }
                )
                if self.metrics is not None:
                    self.metrics.inc("updates_applied")
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "update_applied",
                    from_version=cur_ver,
                    to_version=release.version,
                    verification_mode=ver_res.mode,
                    auto=auto,
                    restart_pending=True,
                )
                return UpdateApplyResult(
                    ok=True,
                    stage="applied_restart_pending",
                    from_version=cur_ver,
                    to_version=release.version,
                    verification_mode=ver_res.mode,
                    verification_detail=ver_res.detail,
                    backup_path=str(backup_dir),
                    commit_sha=release.commit_sha.strip().lower(),
                    sha256_digest=downloaded.computed_sha256.strip().lower(),
                    signer=downloaded.verified_signer,
                )

            # Step 6: Bounded health check.
            hc = self.runtime_ops.run_health_check(self._health_timeout_s)
            if not hc.ok:
                return self._rollback_from_backup(
                    backup_dir,
                    install_dir,
                    from_version=cur_ver,
                    to_version=release.version,
                    reason=f"health check failed: {hc.detail}",
                    now_ts=now_ts,
                )

            self._update_state(
                lambda cur: {
                    **cur,
                    "last_update": {
                        "ts": now_ts,
                        "from_version": cur_ver,
                        "to_version": release.version,
                        "tag": release.tag,
                        "commit_sha": release.commit_sha.strip().lower(),
                        "sha256_digest": downloaded.computed_sha256.strip().lower(),
                        "signer": downloaded.verified_signer,
                        "auto": auto,
                        "verification_mode": ver_res.mode,
                        "verification_detail": scrub_secrets(ver_res.detail)[:200],
                        "backup_path": str(backup_dir),
                        "health_check_passed": True,
                        "owner_interaction_confirmed": False,
                    },
                    "retained_backup_path": str(backup_dir),
                    "backup_owner_confirmed": False,
                }
            )
            with contextlib.suppress(OSError, ValueError):
                self.prune_old_backups()
            if self.metrics is not None:
                self.metrics.inc("updates_applied")
            log_event(
                _LOGGER,
                logging.INFO,
                "update_applied",
                from_version=cur_ver,
                to_version=release.version,
                verification_mode=ver_res.mode,
                auto=auto,
            )
            return UpdateApplyResult(
                ok=True,
                stage="applied",
                from_version=cur_ver,
                to_version=release.version,
                verification_mode=ver_res.mode,
                verification_detail=ver_res.detail,
                backup_path=str(backup_dir),
                commit_sha=release.commit_sha.strip().lower(),
                sha256_digest=downloaded.computed_sha256.strip().lower(),
                signer=downloaded.verified_signer,
            )
        finally:
            with contextlib.suppress(OSError, ValueError):
                _safe_rmtree_within(staging_root, backups_root)

    def record_owner_interaction_confirmed(self, now: float | None = None) -> bool:
        """Confirm one post-update owner interaction and prune now-obsolete backups."""
        current_ts = float(now) if now is not None else float(self._clock())
        confirmed_now = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            last_upd = cur.get("last_update")
            if (
                isinstance(last_upd, dict)
                and last_upd.get("health_check_passed")
                and not last_upd.get("owner_interaction_confirmed")
            ):
                updated_upd = dict(last_upd)
                updated_upd["owner_interaction_confirmed"] = True
                updated_upd["owner_confirmed_ts"] = current_ts
                confirmed_now[0] = True
                return {**cur, "last_update": updated_upd, "backup_owner_confirmed": True}
            return cur

        self._update_state(_apply)
        if confirmed_now[0]:
            log_event(_LOGGER, logging.INFO, "update_owner_confirmed")
            with contextlib.suppress(OSError, ValueError):
                self.prune_old_backups()
        return confirmed_now[0]

    def prune_old_backups(self) -> int:
        """Delete obsolete backups safely while keeping the latest unconfirmed backup."""
        backups_root = self.store.paths.update_backups_dir
        if backups_root.is_symlink() or not backups_root.is_dir():
            return 0
        if os.name == "posix":
            try:
                st = backups_root.lstat()
            except OSError:
                return 0
            if st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                return 0
        state = self.state_snapshot()
        retained = str(state.get("retained_backup_path") or "")
        raw_last_upd = state.get("last_update")
        last_upd: dict[str, Any] = raw_last_upd if isinstance(raw_last_upd, dict) else {}
        can_delete_retained = bool(
            last_upd.get("health_check_passed") and last_upd.get("owner_interaction_confirmed")
        )
        removed = 0
        for child in list(backups_root.iterdir()):
            if child.is_symlink() or not child.is_dir() or not child.name.startswith("backup-"):
                continue
            if retained and str(child) == retained and not can_delete_retained:
                continue
            with contextlib.suppress(OSError, ValueError):
                _safe_rmtree_within(child, backups_root)
                removed += 1
        return removed

    def maybe_auto_check_on_wake(
        self,
        now: float | None = None,
        *,
        notify_fn: Callable[[UpdateCheckResult, UpdateApplyResult | None], None] | None = None,
    ) -> dict[str, Any]:
        """Run interval-gated opt-in auto-update check on a verified wake."""
        current_ts = float(now) if now is not None else float(self._clock())
        settings = self.store.get_settings()
        if not normalize_bool_setting(settings.get("auto_update"), False):
            return {"checked": False, "reason": "disabled"}

        interval_s = (
            normalize_update_check_interval_hours(settings.get("update_check_interval_hours"))
            * 3600.0
        )
        state = self.state_snapshot()
        raw_last_check = state.get("last_check")
        last_check: dict[str, Any] = raw_last_check if isinstance(raw_last_check, dict) else {}
        last_ts = float(last_check.get("ts") or 0.0)
        if last_ts > 0.0 and (current_ts - last_ts) < interval_s:
            return {"checked": False, "reason": "interval_not_elapsed"}

        check_res = self.check_for_update(now=current_ts, source="auto_wake")
        if not check_res.ok:
            # Network failure during auto-check is quiet: logged, zero owner spam.
            return {"checked": True, "action": "error_quiet"}
        if not check_res.update_available:
            return {"checked": True, "action": "up_to_date"}

        auto_apply = normalize_bool_setting(settings.get("auto_apply"), False)
        if auto_apply and not check_res.major_gate and check_res.change_kind in ("patch", "minor"):
            if not check_res.signed:
                refused = UpdateApplyResult(
                    ok=False,
                    stage="unsigned_refused",
                    from_version=check_res.current_version,
                    to_version=check_res.latest_version,
                    commit_sha=check_res.commit_sha,
                    sha256_digest=check_res.sha256_digest,
                    error=check_res.signature_error or "unsigned release",
                )
                last_notified = str(state.get("last_notified_tag") or "")
                if last_notified != check_res.latest_tag:
                    self._update_state(
                        lambda cur: {**cur, "last_notified_tag": check_res.latest_tag}
                    )
                    if notify_fn is not None:
                        notify_fn(check_res, refused)
                return {
                    "checked": True,
                    "action": "auto_apply_unsigned_refused",
                    "tag": check_res.latest_tag,
                }
            apply_res = self.apply_update(
                check_res.latest_tag,
                auto=True,
                now=current_ts,
                expected_sha=check_res.commit_sha,
                expected_digest=check_res.sha256_digest,
            )
            if notify_fn is not None:
                notify_fn(check_res, apply_res)
            return {
                "checked": True,
                "action": "auto_applied" if apply_res.ok else "auto_apply_failed",
                "tag": check_res.latest_tag,
            }

        # Notify owner once per tag with confirmation buttons (default & major-version gate).
        last_notified = str(state.get("last_notified_tag") or "")
        if last_notified != check_res.latest_tag:
            self._update_state(lambda cur: {**cur, "last_notified_tag": check_res.latest_tag})
            if notify_fn is not None:
                notify_fn(check_res, None)
            return {"checked": True, "action": "notified", "tag": check_res.latest_tag}
        return {"checked": True, "action": "already_notified", "tag": check_res.latest_tag}
