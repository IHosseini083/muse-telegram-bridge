"""Safe self-update domain service with verification, backups, rollback, and auto-check."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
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
    UPDATE_HEALTH_CHECK_TIMEOUT_S,
    UPDATE_TARBALL_MAX_BYTES,
    BridgeConfig,
    normalize_bool_setting,
    normalize_update_check_interval_hours,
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
        "state",
        "logs",
    }
)

_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_INIT_VERSION_RE = re.compile(r'^\s*__version__\s*(?::\s*[^=]+)?=\s*["\']([^"\']+)["\']', re.M)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

VersionChangeKind = Literal["none", "patch", "minor", "major", "downgrade", "invalid"]
VerifyMode = Literal["pytest", "compile_import", "failed"]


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


@dataclass(frozen=True, slots=True)
class DownloadedRelease:
    """Downloaded and extracted release directory awaiting pre-swap verification."""

    release: ReleaseInfo
    staged_dir: Path
    verified_commit_sha: str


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


def _safe_extract_tarball(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract a GitHub release tarball rejecting traversal and special files."""
    dest_root = dest_dir.resolve()
    with tarfile.open(archive_path, mode="r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError("empty release archive")
        for member in members:
            name = member.name
            if not name or name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"unsafe archive entry path: {name}")
            norm_parts = Path(name).parts
            if ".." in norm_parts:
                raise ValueError(f"path traversal in archive entry: {name}")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"unsupported special entry in archive: {name}")
            target = (dest_root / name).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise ValueError(f"archive entry escapes destination: {name}")
        tar.extractall(path=dest_root, members=members)  # noqa: S202

    # Locate the extracted top-level directory containing pyproject.toml.
    if (dest_root / "pyproject.toml").is_file():
        return dest_root
    subdirs = [p for p in dest_root.iterdir() if p.is_dir() and (p / "pyproject.toml").is_file()]
    if len(subdirs) == 1:
        return subdirs[0]
    raise ValueError("release archive missing unique root directory with pyproject.toml")


class GitHubReleaseProvider:
    """Stdlib HTTPS GitHub Releases/Tags provider with allowlisted hosts and size cap."""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        max_tarball_bytes: int = UPDATE_TARBALL_MAX_BYTES,
    ) -> None:
        self._timeout_s = max(5.0, float(timeout_s))
        self._max_tarball_bytes = max(1024, int(max_tarball_bytes))
        self._opener = urllib.request.build_opener(_AllowlistedGitHubRedirectHandler())

    def _validate_repo(self, repo: str) -> str:
        clean = repo.strip()
        if not _REPO_RE.match(clean):
            raise ValueError(f"invalid GitHub repository slug: {clean}")
        return clean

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

    def _resolve_tag_commit_sha(self, repo: str, tag: str) -> str:
        quoted = urllib.parse.quote(tag, safe="")
        ref_url = f"https://api.github.com/repos/{repo}/git/ref/tags/{quoted}"
        ref_data = self._get_json(ref_url)
        obj = ref_data.get("object") if isinstance(ref_data, dict) else None
        if not isinstance(obj, dict):
            raise ValueError(f"could not resolve tag ref for {tag}")
        sha = str(obj.get("sha") or "")
        obj_type = str(obj.get("type") or "")
        if obj_type == "tag" and sha:
            tag_obj = self._get_json(f"https://api.github.com/repos/{repo}/git/tags/{sha}")
            inner = tag_obj.get("object") if isinstance(tag_obj, dict) else None
            if isinstance(inner, dict) and inner.get("sha"):
                sha = str(inner["sha"])
        if not sha:
            raise ValueError(f"empty commit sha for tag {tag}")
        return sha

    def _release_from_tag(self, repo: str, tag: str, *, changelog: str = "") -> ReleaseInfo:
        ver = parse_semver(tag)
        if ver is None:
            raise ValueError(f"tag is not valid SemVer: {tag}")
        sha = self._resolve_tag_commit_sha(repo, tag)
        quoted = urllib.parse.quote(tag, safe="")
        return ReleaseInfo(
            tag=tag,
            version=str(ver),
            commit_sha=sha,
            changelog=changelog.strip()[:2000],
            tarball_url=f"https://api.github.com/repos/{repo}/tarball/{quoted}",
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
            return self._release_from_tag(clean_repo, best[1])

        if not isinstance(data, dict):
            raise ValueError("unexpected release payload")
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise ValueError("release missing tag_name")
        body = str(data.get("body") or "").strip()[:2000]
        published = str(data.get("published_at") or "")
        sha = self._resolve_tag_commit_sha(clean_repo, tag)
        ver = parse_semver(tag)
        if ver is None:
            raise ValueError(f"release tag is not valid SemVer: {tag}")
        quoted = urllib.parse.quote(tag, safe="")
        fallback_tar = f"https://api.github.com/repos/{clean_repo}/tarball/{quoted}"
        tar_url = str(data.get("tarball_url") or fallback_tar)
        _validate_github_https_url(tar_url)
        return ReleaseInfo(
            tag=tag,
            version=str(ver),
            commit_sha=sha,
            changelog=body,
            tarball_url=tar_url,
            published_at=published,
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
                return self._release_from_tag(clean_repo, clean_tag)
            raise
        if not isinstance(data, dict):
            return self._release_from_tag(clean_repo, clean_tag)
        body = str(data.get("body") or "").strip()[:2000]
        published = str(data.get("published_at") or "")
        sha = self._resolve_tag_commit_sha(clean_repo, clean_tag)
        ver = parse_semver(clean_tag)
        if ver is None:
            raise ValueError(f"release tag is not valid SemVer: {clean_tag}")
        tar_url = str(
            data.get("tarball_url") or f"https://api.github.com/repos/{clean_repo}/tarball/{quoted}"
        )
        _validate_github_https_url(tar_url)
        return ReleaseInfo(
            tag=clean_tag,
            version=str(ver),
            commit_sha=sha,
            changelog=body,
            tarball_url=tar_url,
            published_at=published,
        )

    def download_release(self, release: ReleaseInfo, dest_dir: Path) -> DownloadedRelease:
        _validate_github_https_url(release.tarball_url)
        dest_dir.mkdir(parents=True, exist_ok=True)
        archive_path = dest_dir / "release.tar.gz"
        extract_dir = dest_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        req = urllib.request.Request(  # noqa: S310
            release.tarball_url,
            headers={"User-Agent": f"muse-telegram-bridge/{__version__}"},
        )
        total = 0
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
                handle.write(chunk)

        staged_dir = _safe_extract_tarball(archive_path, extract_dir)
        with contextlib.suppress(OSError):
            archive_path.unlink(missing_ok=True)
        return DownloadedRelease(
            release=release,
            staged_dir=staged_dir,
            verified_commit_sha=release.commit_sha,
        )


class LocalUpdateRuntimeOps:
    """Default local verification, systemd/script restart, and bounded health check."""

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
        env = dict(os.environ)
        env["PYTHONPATH"] = str(staged_dir)
        # Prefer full pytest suite when pytest is available in this Python environment.
        pytest_probe = subprocess.run(
            [sys.executable, "-c", "import pytest"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if pytest_probe.returncode == 0 and (staged_dir / "tests").is_dir():
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                cwd=staged_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            tail = scrub_secrets((proc.stdout + "\n" + proc.stderr).strip())[-300:]
            if proc.returncode == 0:
                return VerificationResult(True, "pytest", tail or "pytest passed")
            return VerificationResult(False, "pytest", tail or f"pytest exit {proc.returncode}")

        # Fallback when pytest is unavailable: compileall + isolated import check.
        comp = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", "telegram_bridge", "bin"],
            cwd=staged_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if comp.returncode != 0:
            detail = scrub_secrets((comp.stdout + "\n" + comp.stderr).strip())[-300:]
            return VerificationResult(False, "compile_import", detail or "compileall failed")
        imp = subprocess.run(
            [
                sys.executable,
                "-c",
                "import telegram_bridge, telegram_bridge.entrypoints.daemon",
            ],
            cwd=staged_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if imp.returncode != 0:
            detail = scrub_secrets((imp.stdout + "\n" + imp.stderr).strip())[-300:]
            return VerificationResult(False, "compile_import", detail or "import check failed")
        return VerificationResult(
            True,
            "compile_import",
            "pytest unavailable; compileall + import checks passed",
        )

    def restart_listener(self, install_dir: Path) -> tuple[bool, str]:
        systemctl_bin = shutil.which("systemctl")
        if systemctl_bin:
            proc = subprocess.run(  # noqa: S603
                [systemctl_bin, "--user", "restart", "telegram-listener"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                return True, "systemctl restart ok"
        script = install_dir / "bin" / "ensure-listener.sh"
        bash_bin = shutil.which("bash")
        if script.is_file() and bash_bin:
            proc = subprocess.run(  # noqa: S603
                [bash_bin, str(script)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                return True, "ensure-listener.sh ok"
            detail = scrub_secrets((proc.stdout + "\n" + proc.stderr).strip())[-200:]
            return False, detail or f"ensure-listener exit {proc.returncode}"
        return False, "no restart mechanism available"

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
    if not pyproject_path.is_file():
        return None, None, "missing pyproject.toml"
    if not init_path.is_file():
        return None, None, "missing telegram_bridge/__init__.py"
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


def _copy_tree_excluding(src: Path, dst: Path) -> None:
    """Copy code tree from `src` to `dst`, skipping excluded config/runtime entries."""
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in EXCLUDED_SWAP_NAMES:
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_tree_excluding(item, target)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _replace_code_tree(src: Path, dst: Path) -> None:
    """Replace code entries in `dst` with `src`, preserving all excluded local paths."""
    dst.mkdir(parents=True, exist_ok=True)
    src_names = {p.name for p in src.iterdir() if p.name not in EXCLUDED_SWAP_NAMES}
    for existing in list(dst.iterdir()):
        if existing.name in EXCLUDED_SWAP_NAMES:
            continue
        if existing.name not in src_names:
            if existing.is_dir():
                shutil.rmtree(existing)
            else:
                existing.unlink(missing_ok=True)
        elif existing.is_dir() and (src / existing.name).is_dir():
            _replace_code_tree(src / existing.name, existing)
        elif existing.is_dir() != (src / existing.name).is_dir():
            if existing.is_dir():
                shutil.rmtree(existing)
            else:
                existing.unlink(missing_ok=True)
    for item in src.iterdir():
        if item.name in EXCLUDED_SWAP_NAMES:
            continue
        target = dst / item.name
        if item.is_dir():
            if not target.is_dir():
                _copy_tree_excluding(item, target)
        elif item.is_file():
            shutil.copy2(item, target)


class UpdateService:
    """Orchestrates safe check, verification, backup, swap, rollback, and auto-check."""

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
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.provider: ReleaseProvider = provider or GitHubReleaseProvider()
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
            release = self.provider.fetch_latest_release(self.config.update_repo)
        except Exception as exc:
            err = scrub_secrets(str(exc))[:240]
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
    ) -> UpdateApplyResult:
        """Execute the 6-step safe self-update pipeline with automatic rollback."""
        current_ts = float(now) if now is not None else float(self._clock())
        cur_ver = self._current_version()
        install_dir = self.config.install_dir
        backups_root = self.store.paths.update_backups_dir
        backups_root.mkdir(parents=True, exist_ok=True)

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
    ) -> UpdateApplyResult:
        try:
            release = self.provider.fetch_release_by_tag(self.config.update_repo, tag)
        except Exception as exc:
            err = scrub_secrets(str(exc))[:240]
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

        # Step 1: Download tagged release to isolated temp directory.
        staging_root = Path(tempfile.mkdtemp(prefix="upd_stage_", dir=str(backups_root)))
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

            # Step 2: Verify BEFORE touching live code.
            if not release.commit_sha or downloaded.verified_commit_sha != release.commit_sha:
                msg = "tag commit SHA verification failed"
                log_event(_LOGGER, logging.WARNING, "update_verification_failed", reason=msg)
                return UpdateApplyResult(
                    ok=False,
                    stage="aborted_pre_swap",
                    from_version=cur_ver,
                    to_version=release.version,
                    error=msg,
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

            # Step 3: Back up current live code directory with timestamp.
            ts_tag = datetime.fromtimestamp(now_ts, tz=UTC).strftime("%Y%m%dT%H%M%SZ")
            backup_dir = backups_root / f"backup-{cur_ver}-{ts_tag}"
            suffix = 1
            while backup_dir.exists():
                backup_dir = backups_root / f"backup-{cur_ver}-{ts_tag}-{suffix}"
                suffix += 1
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

            # Step 4: Swap code excluding local config and runtime state.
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

            # Step 5: Restart listener.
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
            )
        finally:
            with contextlib.suppress(OSError):
                shutil.rmtree(staging_root, ignore_errors=True)

    def record_owner_interaction_confirmed(self, now: float | None = None) -> bool:
        """Confirm one post-update owner interaction so retained backup becomes prunable."""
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
        return confirmed_now[0]

    def prune_old_backups(self) -> int:
        """Delete obsolete backup dirs while ALWAYS keeping the latest unconfirmed backup."""
        backups_root = self.store.paths.update_backups_dir
        if not backups_root.is_dir():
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
            if not child.is_dir() or not child.name.startswith("backup-"):
                continue
            if retained and str(child) == retained and not can_delete_retained:
                continue
            with contextlib.suppress(OSError):
                shutil.rmtree(child)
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
            apply_res = self.apply_update(check_res.latest_tag, auto=True, now=current_ts)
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
