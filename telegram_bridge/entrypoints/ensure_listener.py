"""Proxy-rotation detection, 0600 tmpfs EnvironmentFile handoff, and bounded listener self-heal.

Credential-passing design:
- Proxy URLs (which may contain Basic-auth user:password) are NEVER passed via
  `systemd-run --setenv=NAME=VALUE` (which exposes values in argv / unit inspection),
  NEVER stored in persistent state files, and NEVER logged or printed.
- Instead, values are written into a freshly created `0600` EnvironmentFile under a
  `0700` per-UID subdirectory on tmpfs (`XDG_RUNTIME_DIR` or `/dev/shm`), passed via
  `-p EnvironmentFile=-<path>`, waited on until systemd reports `MainPID > 0`, and
  then zero-overwritten and unlinked in `finally`.
- Proxy-env comparison uses an HMAC-SHA256 fingerprint keyed by a local `0600` random
  32-byte key (`proxy_fp.key`) so `listener_health.json` never stores proxy text.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from telegram_bridge.config import BridgeConfig
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.presentation.i18n import format_digits, t
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode, try_file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient

_LOGGER = get_logger("telegram_bridge.ensure_listener")

PROXY_ENV_VARS: tuple[str, ...] = (
    "https_proxy",
    "HTTPS_PROXY",
    "http_proxy",
    "HTTP_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
)

PASSTHROUGH_ENV_VARS: tuple[str, ...] = (
    "HOME",
    *PROXY_ENV_VARS,
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    "GIT_SSL_CAINFO",
    "NODE_EXTRA_CA_CERTS",
    "JARVIS_AUTHD_SOCK",
    "JARVIS_DAEMON_EGRESS_APPROVAL_SOCK",
    "JARVIS_EGRESS_APPROVAL_ADMIN_SOCK",
    "JARVIS_EGRESS_APPROVAL_EVENTS_SOCK",
    "JARVIS_SENTINEL_HTTP_API_SOCKET",
    "HATCH_API_SOCKET",
    "TG_CONFIG",
    "TG_STATE",
    "TG_OWNER_ID",
    "TG_BOT_ID",
    "TG_BOT_USERNAME",
    "TG_TIMEZONE",
    "TG_HOST",
    "TG_CRED",
    "TG_NO_STREAM",
    "TG_NO_RICH",
    "TG_NO_EPHEMERAL",
    "TG_NO_VOICE",
    "TG_NO_BACKUP",
)

UNIT_PROPERTIES: tuple[str, ...] = (
    "Restart=always",
    "RestartSec=1",
    "RestartPreventExitStatus=78",
    "WatchdogSec=30",
    "NotifyAccess=main",
    "StartLimitIntervalSec=0",
    "KillMode=control-group",
    "TimeoutStopSec=10",
    "MemoryMax=200M",
)

_HEARTBEAT_STALE_S: float = 45.0
_STARTUP_GRACE_S: float = 15.0
_MAIN_PID_WAIT_S: float = 3.0
_MAIN_PID_POLL_S: float = 0.05
_EXTERNAL_UNHEALTHY_LOCK_WAIT_S: float = 20.0
_RECREATE_LOCK_WAIT_S: float = 12.0
_LOCK_POLL_S: float = 0.1
_O_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)


def singleton_lock_held(lock_path: Path) -> bool:
    """Return True if the listener singleton lock is currently held by another process/thread."""
    with try_file_lock(lock_path) as acquired:
        return not acquired


@dataclass(frozen=True, slots=True)
class ProxyProbeResult:
    """Result of a lightweight HTTP CONNECT egress check through a configured proxy."""

    status: Literal["ok", "proxy_auth_407", "unreachable", "no_proxy"]
    http_status: int | None
    detail: str


@dataclass(frozen=True, slots=True)
class EnsureDecision:
    """Outcome of a single `EnsureController.ensure()` run (never contains secrets)."""

    action: Literal[
        "noop",
        "started",
        "recreated",
        "backoff",
        "backoff_blocked",
        "exhausted",
        "failed",
    ]
    exit_code: int
    reason: str
    attempts: int = 0
    backoff_s: float = 0.0


CmdResult = tuple[int, str, str]
CmdRunner = Callable[[Sequence[str]], CmdResult]
ProbeFn = Callable[[str, str, float], ProxyProbeResult]
ProcEnvReader = Callable[[int], dict[str, str] | None]
NotifyFn = Callable[[int, str], bool]


def _default_run_cmd(argv: Sequence[str]) -> CmdResult:
    proc = subprocess.run(  # noqa: S603
        list(argv),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _load_or_create_fp_key(key_path: Path) -> bytes:
    """Load or atomically create a 32-byte `0600` HMAC key for proxy-env fingerprinting."""
    ensure_private_dir(key_path.parent)
    try:
        data = key_path.read_bytes()
        if len(data) >= 32:
            return data[:32]
    except OSError:
        pass

    candidate = secrets.token_bytes(32)
    try:
        fd = os.open(
            str(key_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
            0o600,
        )
    except FileExistsError:
        existing = key_path.read_bytes()
        if len(existing) >= 32:
            return existing[:32]
        # Corrupt/short key file: replace atomically.
        tmp = key_path.parent / f".{key_path.name}.tmp.{os.getpid()}"
        tmp.write_bytes(candidate)
        set_private_mode(tmp, 0o600)
        os.replace(tmp, key_path)
        set_private_mode(key_path, 0o600)
        return candidate
    try:
        os.write(fd, candidate)
    finally:
        os.close(fd)
    set_private_mode(key_path, 0o600)
    return candidate


def compute_proxy_fingerprint(env: Mapping[str, str], key_path: Path) -> str:
    """Return an HMAC-SHA256 hex fingerprint of proxy env vars without storing values."""
    key = _load_or_create_fp_key(key_path)
    payload = json.dumps(
        [(name, str(env.get(name) or "")) for name in sorted(PROXY_ENV_VARS)],
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def read_proc_proxy_env(pid: int) -> dict[str, str] | None:
    """Read ONLY proxy variables from `/proc/<pid>/environ` strictly in memory."""
    if pid <= 0:
        return None
    proc_path = Path(f"/proc/{pid}/environ")
    try:
        raw = proc_path.read_bytes()
    except OSError:
        return None
    allowed = set(PROXY_ENV_VARS)
    found: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        raw_k, raw_v = entry.split(b"=", 1)
        key = raw_k.decode("utf-8", errors="ignore")
        if key in allowed:
            found[key] = raw_v.decode("utf-8", errors="ignore")
    return found


def probe_proxy_connect(
    proxy_url: str,
    api_host: str,
    timeout_s: float = 5.0,
    *,
    port: int = 443,
) -> ProxyProbeResult:
    """Perform a lightweight HTTP CONNECT probe through `proxy_url` to `api_host:port`."""
    raw_proxy = (proxy_url or "").strip()
    if not raw_proxy:
        return ProxyProbeResult(status="no_proxy", http_status=None, detail="no_proxy")
    parsed = urllib.parse.urlparse(raw_proxy)
    if not parsed.hostname:
        return ProxyProbeResult(status="unreachable", http_status=None, detail="invalid_proxy_url")
    proxy_port = parsed.port or (443 if parsed.scheme == "https" else 3128)
    req_lines = [
        f"CONNECT {api_host}:{port} HTTP/1.1",
        f"Host: {api_host}:{port}",
    ]
    if parsed.username:
        user = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        req_lines.append(f"Proxy-Authorization: Basic {token}")
    req_bytes = ("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii")

    try:
        with socket.create_connection((parsed.hostname, proxy_port), timeout=timeout_s) as sock:
            sock.settimeout(timeout_s)
            sock.sendall(req_bytes)
            buf = b""
            while b"\r\n" not in buf and len(buf) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buf += chunk
    except OSError as exc:
        return ProxyProbeResult(
            status="unreachable",
            http_status=None,
            detail=scrub_secrets(f"{type(exc).__name__}: {exc}")[:120],
        )

    status_line = buf.split(b"\r\n", 1)[0].decode("latin-1", errors="replace").strip()
    parts = status_line.split(" ", 2)
    http_code: int | None = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
    if http_code == 200:
        return ProxyProbeResult(status="ok", http_status=200, detail="ok")
    if http_code == 407:
        return ProxyProbeResult(
            status="proxy_auth_407",
            http_status=407,
            detail="proxy_auth_407",
        )
    return ProxyProbeResult(
        status="unreachable",
        http_status=http_code,
        detail=scrub_secrets(f"http_{http_code}" if http_code is not None else "empty_response"),
    )


def format_systemd_envfile(
    env: Mapping[str, str],
    keys: Sequence[str] = PASSTHROUGH_ENV_VARS,
) -> str:
    """Format allowlisted environment variables as a systemd `EnvironmentFile` safely."""
    lines: list[str] = []
    for name in keys:
        val = env.get(name)
        if not val:
            continue
        if "\n" in val or "\r" in val or "\x00" in val:
            raise ValueError(f"environment variable {name} contains forbidden control characters")
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{name}="{escaped}"')
    return ("\n".join(lines) + "\n") if lines else ""


def resolve_tmpfs_dir(override: Path | None = None) -> Path:
    """Resolve a writable, non-symlink tmpfs directory (refuses persistent disk fallback)."""
    candidates: list[Path] = []
    if override is not None:
        candidates.append(override)
    env_tmpfs = os.environ.get("TG_TMPFS_DIR", "").strip()
    if env_tmpfs:
        candidates.append(Path(env_tmpfs))
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        candidates.append(Path(xdg))
    candidates.append(Path("/dev/shm"))

    for cand in candidates:
        if not cand.exists() or cand.is_symlink() or not cand.is_dir():
            continue
        if os.access(cand, os.W_OK | os.X_OK):
            return cand
    raise RuntimeError("no writable non-symlink tmpfs directory available for EnvironmentFile")


def write_tmpfs_envfile(
    env: Mapping[str, str],
    *,
    tmpfs_root: Path | None = None,
    keys: Sequence[str] = PASSTHROUGH_ENV_VARS,
) -> Path:
    """Create a `0600` tmpfs EnvironmentFile inside a `0700` per-UID directory."""
    root = resolve_tmpfs_dir(tmpfs_root)
    uid = os.geteuid()
    subdir = root / f"tg-listener-env-{uid}"
    if subdir.is_symlink():
        raise RuntimeError("refusing symlinked tmpfs env directory")
    subdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if subdir.is_symlink():
        raise RuntimeError("refusing symlinked tmpfs env directory")
    st = subdir.lstat()
    if st.st_uid != uid:
        raise RuntimeError("tmpfs env directory is not owned by current user")
    set_private_mode(subdir, 0o700)

    content = format_systemd_envfile(env, keys=keys).encode("utf-8")
    env_path = subdir / f"env-{os.getpid()}-{secrets.token_hex(8)}.env"
    fd = os.open(
        str(env_path),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
        0o600,
    )
    try:
        view = memoryview(content)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to tmpfs EnvironmentFile")
            written += n
    except Exception:
        os.close(fd)
        cleanup_tmpfs_envfile(env_path)
        raise
    os.close(fd)
    set_private_mode(env_path, 0o600)
    return env_path


def cleanup_tmpfs_envfile(path: Path) -> None:
    """Best-effort zero-overwrite and unlink of a temporary tmpfs EnvironmentFile."""
    try:
        if path.is_symlink():
            path.unlink(missing_ok=True)
            return
        if path.is_file():
            size = path.lstat().st_size
            if size > 0:
                with open(path, "r+b", buffering=0) as handle:
                    handle.seek(0)
                    handle.write(b"\x00" * size)
            path.unlink(missing_ok=True)
    except OSError:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def _default_owner_notify(
    config: BridgeConfig, store: StateStore, attempts: int, reason: str
) -> bool:
    try:
        if not config.is_owner_configured:
            return False
        raw_lang = str(store.get_settings().get("language") or "fa")
        lang = "en" if raw_lang == "en" else "fa"
        msg = t(
            "listener.proxy_recreate_failed",
            lang,
            attempts=format_digits(attempts, lang),
            reason=scrub_secrets(reason)[:120],
        )
        client = TelegramClient(config, store)
        try:
            res = client.call(
                "sendMessage",
                {
                    "chat_id": config.owner_id,
                    "text": msg,
                    "parse_mode": "HTML",
                    "disable_notification": False,
                },
                timeout=8,
                no_log=True,
            )
            return bool(res.get("ok"))
        finally:
            client.close()
    except Exception:
        return False


def _read_hb_ts(hb_path: Path) -> int:
    try:
        raw = hb_path.read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else 0
    except OSError:
        return 0


class EnsureController:
    """Coordinates stale-proxy detection, bounded recreation backoff, and safe env handoff."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        *,
        unit: str = "telegram-listener",
        listener_bin: Path | None = None,
        python_bin: str = "/usr/bin/python3",
        bus: Literal["system", "user"] = "system",
        active_since_ts: int = 0,
        env: Mapping[str, str] | None = None,
        tmpfs_root: Path | None = None,
        run_cmd: CmdRunner = _default_run_cmd,
        probe_fn: ProbeFn = probe_proxy_connect,
        read_proc_env_fn: ProcEnvReader = read_proc_proxy_env,
        notify_fn: NotifyFn | None = None,
        clock_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.store = store
        self.unit = unit
        self.listener_bin = listener_bin or (
            Path.home() / "workspace/custom-connectors/custom.telegram-bot/bin/listener.py"
        )
        self.python_bin = python_bin
        self.bus = bus
        self.active_since_ts = active_since_ts
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.tmpfs_root = tmpfs_root
        self._run = run_cmd
        self._probe = probe_fn
        self._read_proc_env = read_proc_env_fn
        self._notify: NotifyFn = notify_fn or (
            lambda attempts, reason: _default_owner_notify(config, store, attempts, reason)
        )
        self._clock = clock_fn
        self._sleep = sleep_fn

    def _systemctl(self, *args: str) -> CmdResult:
        prefix = ["systemctl", "--user"] if self.bus == "user" else ["systemctl"]
        return self._run([*prefix, *args])

    def _systemd_run(self, *args: str) -> CmdResult:
        prefix = ["systemd-run", "--user"] if self.bus == "user" else ["systemd-run"]
        return self._run([*prefix, *args])

    def _get_main_pid(self) -> int:
        rc, out, _err = self._systemctl("show", "-p", "MainPID", "--value", self.unit)
        if rc != 0:
            return 0
        raw = out.strip()
        return int(raw) if raw.isdigit() else 0

    def _compute_backoff_s(self, attempts: int) -> float:
        base = float(self.config.timing.proxy_recreate_base_backoff_s)
        cap = float(self.config.timing.proxy_recreate_max_backoff_s)
        exp = max(0, attempts - 1)
        return min(cap, base * float(1 << min(exp, 10)))

    def _caller_proxy_url(self) -> str:
        return (self.env.get("https_proxy") or self.env.get("HTTPS_PROXY") or "").strip()

    def _maybe_notify_once(self, attempts: int, reason: str, now: float) -> bool:
        notified = [False]
        already = [False]

        def _check(cur: dict[str, Any]) -> dict[str, Any]:
            if float(cur.get("recreate_notified_ts") or 0.0) > 0.0:
                already[0] = True
                return cur
            return {**cur, "recreate_notified_ts": now}

        self.store.update_dict(self.store.paths.listener_health, _check)
        if already[0]:
            return False
        notified[0] = bool(self._notify(attempts, reason))
        return notified[0]

    def _wait_for_main_pid(self) -> int:
        deadline = self._clock() + _MAIN_PID_WAIT_S
        while True:
            pid = self._get_main_pid()
            if pid > 0:
                return pid
            if self._clock() >= deadline:
                return 0
            self._sleep(_MAIN_PID_POLL_S)

    def _wait_for_singleton_release(self, timeout_s: float) -> bool:
        deadline = self._clock() + max(0.0, float(timeout_s))
        while True:
            if not singleton_lock_held(self.store.paths.listener_singleton_lock):
                return True
            remaining = deadline - self._clock()
            if remaining <= 0.0:
                return False
            self._sleep(min(_LOCK_POLL_S, remaining))

    def _evaluate_proxy_recreate_guard(
        self,
        *,
        health: Mapping[str, Any],
        caller_proxy: str,
        caller_fp: str,
        unit_is_407: bool,
        hb_stale: bool,
        reason: str,
        now: float,
    ) -> EnsureDecision | None:
        if not caller_proxy and not unit_is_407 and not hb_stale:
            return EnsureDecision(
                action="noop",
                exit_code=0,
                reason="caller_no_proxy_keep_healthy",
            )
        caller_probe = (
            self._probe(
                caller_proxy,
                self.config.api_host,
                float(self.config.timing.proxy_probe_timeout_s),
            )
            if caller_proxy
            else ProxyProbeResult(status="no_proxy", http_status=None, detail="no_proxy")
        )
        if caller_probe.status == "proxy_auth_407":
            if not unit_is_407:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "listener_recreate_backoff",
                    reason="caller_proxy_407_keep_healthy",
                )
                return EnsureDecision(
                    action="noop",
                    exit_code=0,
                    reason="caller_proxy_407_keep_healthy",
                )
            attempts = int(health.get("recreate_attempts") or 0)
            self._maybe_notify_once(max(1, attempts), "caller_proxy_407", now)
            log_event(
                _LOGGER,
                logging.WARNING,
                "listener_recreate_backoff",
                reason="caller_proxy_407",
                attempts=attempts,
            )
            return EnsureDecision(
                action="backoff_blocked",
                exit_code=1,
                reason="caller_proxy_407",
                attempts=attempts,
            )
        if caller_probe.status == "unreachable" and not unit_is_407 and not hb_stale:
            return EnsureDecision(
                action="noop",
                exit_code=0,
                reason="caller_proxy_unreachable_keep_healthy",
            )

        last_rec_fp = str(health.get("last_recreate_fp") or "")
        caller_valid = caller_probe.status in ("ok", "no_proxy")
        attempts = int(health.get("recreate_attempts") or 0)
        backoff_until = float(health.get("recreate_backoff_until") or 0.0)
        if caller_valid and last_rec_fp and caller_fp != last_rec_fp:
            self.store.update_dict(
                self.store.paths.listener_health,
                lambda cur: {
                    **cur,
                    "recreate_attempts": 0,
                    "recreate_backoff_until": 0.0,
                    "recreate_notified_ts": 0.0,
                    "recreate_exhausted": False,
                },
            )
            return None
        if now < backoff_until:
            log_event(
                _LOGGER,
                logging.INFO,
                "listener_recreate_backoff",
                reason=reason,
                attempts=attempts,
                remaining_s=round(backoff_until - now, 1),
            )
            return EnsureDecision(
                action="backoff",
                exit_code=1 if health.get("recreate_exhausted") else 0,
                reason=reason,
                attempts=attempts,
                backoff_s=backoff_until - now,
            )
        if attempts >= self.config.timing.proxy_recreate_max_attempts:
            cooldown = float(self.config.timing.proxy_recreate_max_backoff_s)
            self.store.update_dict(
                self.store.paths.listener_health,
                lambda cur: {
                    **cur,
                    "recreate_exhausted": True,
                    "recreate_backoff_until": now + cooldown,
                },
            )
            self._maybe_notify_once(attempts, reason, now)
            log_event(
                _LOGGER,
                logging.ERROR,
                "listener_recreate_failed",
                reason=reason,
                attempts=attempts,
            )
            return EnsureDecision(
                action="exhausted",
                exit_code=1,
                reason=reason,
                attempts=attempts,
                backoff_s=cooldown,
            )
        return None

    def ensure(self, *, force_recreate: bool = False) -> EnsureDecision:
        """Verify listener health & proxy freshness; recreate safely if stale or 407."""
        now = float(self._clock())
        self.store.ensure_dir()
        caller_fp = compute_proxy_fingerprint(self.env, self.store.paths.proxy_fp_key)
        caller_proxy = self._caller_proxy_url()
        health = self.store.read_dict(self.store.paths.listener_health)
        last_407_ts = float(health.get("last_proxy_407_ts") or 0.0)
        last_ok_ts = float(health.get("last_poll_ok_ts") or 0.0)
        health_proxy_unhealthy = bool(health.get("proxy_unhealthy")) and (last_407_ts >= last_ok_ts)

        is_active_rc, _out, _err = self._systemctl("is-active", "--quiet", self.unit)
        is_active = is_active_rc == 0
        reason = "inactive"

        if not is_active:
            if singleton_lock_held(self.store.paths.listener_singleton_lock):
                if not health_proxy_unhealthy:
                    return EnsureDecision(action="noop", exit_code=0, reason="external_listener")
                if not self._wait_for_singleton_release(_EXTERNAL_UNHEALTHY_LOCK_WAIT_S):
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "listener_recreate_failed",
                        reason="singleton_lock_not_released",
                        attempts=int(health.get("recreate_attempts") or 0),
                    )
                    return EnsureDecision(
                        action="failed",
                        exit_code=1,
                        reason="singleton_lock_not_released",
                    )
            if health_proxy_unhealthy:
                reason = "proxy_407"
                guard_dec = self._evaluate_proxy_recreate_guard(
                    health=health,
                    caller_proxy=caller_proxy,
                    caller_fp=caller_fp,
                    unit_is_407=True,
                    hb_stale=True,
                    reason=reason,
                    now=now,
                )
                if guard_dec is not None:
                    return guard_dec
        elif force_recreate:
            reason = "force_recreate"
        else:
            hb_ts = _read_hb_ts(self.store.paths.listener_heartbeat)
            hb_stale = (now - hb_ts) >= _HEARTBEAT_STALE_S
            main_pid = self._get_main_pid()
            health_pid_raw = health.get("pid")
            health_pid = int(health_pid_raw) if isinstance(health_pid_raw, (int, float)) else 0
            pid_matches = health_pid in (0, main_pid) or main_pid == 0
            unit_is_407 = health_proxy_unhealthy and pid_matches

            unit_proxy_env = self._read_proc_env(main_pid) if main_pid > 0 else None
            if unit_proxy_env is not None:
                unit_fp = compute_proxy_fingerprint(unit_proxy_env, self.store.paths.proxy_fp_key)
            elif pid_matches:
                unit_fp = str(health.get("proxy_env_fp") or "")
            else:
                unit_fp = ""
            fp_mismatch = bool(unit_fp) and (unit_fp != caller_fp)

            if not unit_is_407 and not fp_mismatch:
                if not hb_stale:
                    return EnsureDecision(action="noop", exit_code=0, reason="healthy")
                if self.active_since_ts > 0 and (now - self.active_since_ts) < _STARTUP_GRACE_S:
                    return EnsureDecision(action="noop", exit_code=0, reason="startup_grace")
                reason = "heartbeat_stale"
            else:
                reason = "proxy_407" if unit_is_407 else "proxy_env_stale"
                guard_dec = self._evaluate_proxy_recreate_guard(
                    health=health,
                    caller_proxy=caller_proxy,
                    caller_fp=caller_fp,
                    unit_is_407=unit_is_407,
                    hb_stale=hb_stale,
                    reason=reason,
                    now=now,
                )
                if guard_dec is not None:
                    return guard_dec

        is_proxy_recreate = reason in ("proxy_407", "proxy_env_stale")
        if is_active:
            self._systemctl("stop", self.unit)
            if not self._wait_for_singleton_release(_RECREATE_LOCK_WAIT_S):
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "listener_recreate_failed",
                    reason="singleton_lock_not_released",
                    attempts=int(health.get("recreate_attempts") or 0),
                )
                return EnsureDecision(
                    action="failed",
                    exit_code=1,
                    reason="singleton_lock_not_released",
                )
        self._systemctl("reset-failed", self.unit)

        envfile = write_tmpfs_envfile(self.env, tmpfs_root=self.tmpfs_root)
        new_pid = 0
        try:
            argv: list[str] = [
                "--quiet",
                f"--unit={self.unit}",
                "--collect",
            ]
            for prop in UNIT_PROPERTIES:
                argv.extend(["-p", prop])
            work_dir = str(self.env.get("HOME") or Path.home())
            argv.extend(["-p", f"WorkingDirectory={work_dir}"])
            argv.extend(["-p", f"EnvironmentFile=-{envfile}"])
            argv.extend([self.python_bin, "-u", str(self.listener_bin)])
            rc, _out, err = self._systemd_run(*argv)
            if rc == 0:
                new_pid = self._wait_for_main_pid()
        finally:
            cleanup_tmpfs_envfile(envfile)

        if rc != 0:
            attempts = int(health.get("recreate_attempts") or 0) + 1
            delay = self._compute_backoff_s(attempts)
            exhausted = attempts >= self.config.timing.proxy_recreate_max_attempts
            self.store.update_dict(
                self.store.paths.listener_health,
                lambda cur: {
                    **cur,
                    "recreate_attempts": attempts,
                    "recreate_backoff_until": now + delay,
                    "recreate_exhausted": exhausted,
                    "last_recreate_ts": now,
                    "last_recreate_reason": f"systemd_run_exit_{rc}",
                },
            )
            if exhausted:
                self._maybe_notify_once(attempts, f"systemd_run_exit_{rc}", now)
            log_event(
                _LOGGER,
                logging.ERROR,
                "listener_recreate_failed",
                reason=reason,
                attempts=attempts,
                detail=scrub_secrets(err)[:160],
            )
            return EnsureDecision(
                action="failed",
                exit_code=1,
                reason=reason,
                attempts=attempts,
                backoff_s=delay,
            )

        prev_attempts = (
            int(
                self.store.read_dict(self.store.paths.listener_health).get("recreate_attempts") or 0
            )
            if is_proxy_recreate
            else 0
        )
        new_attempts = (prev_attempts + 1) if is_proxy_recreate else 0
        delay = self._compute_backoff_s(new_attempts) if is_proxy_recreate else 0.0

        def _update_after(cur: dict[str, Any]) -> dict[str, Any]:
            nxt = dict(cur)
            nxt["last_recreate_ts"] = now
            nxt["last_recreate_fp"] = caller_fp
            nxt["last_recreate_reason"] = reason
            nxt["proxy_env_fp"] = caller_fp
            nxt["proxy_unhealthy"] = False
            nxt["consecutive_proxy_407"] = 0
            if new_pid > 0:
                nxt["pid"] = new_pid
            if is_proxy_recreate:
                nxt["recreate_attempts"] = new_attempts
                nxt["recreate_backoff_until"] = now + delay
                nxt["recreate_exhausted"] = False
            else:
                nxt["recreate_attempts"] = 0
                nxt["recreate_backoff_until"] = 0.0
                nxt["recreate_exhausted"] = False
            return nxt

        self.store.update_dict(self.store.paths.listener_health, _update_after)
        action: Literal["started", "recreated"] = "recreated" if is_active else "started"
        event_name = "listener_recreate_triggered" if is_active else "listener_recreate_succeeded"
        log_event(
            _LOGGER,
            logging.INFO,
            event_name,
            reason=reason,
            attempts=new_attempts,
        )
        return EnsureDecision(
            action=action,
            exit_code=0,
            reason=reason,
            attempts=new_attempts,
            backoff_s=delay,
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ensure_listener")
    parser.add_argument("--unit", default="telegram-listener")
    parser.add_argument("--state", required=True)
    parser.add_argument("--listener-bin", required=True)
    parser.add_argument("--python-bin", default="/usr/bin/python3")
    parser.add_argument("--bus", choices=("system", "user"), default="system")
    parser.add_argument("--active-since-ts", type=int, default=0)
    parser.add_argument("--force-recreate", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint invoked by `bin/ensure-listener.sh`."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    state_dir = Path(os.path.expanduser(args.state))
    cfg = BridgeConfig.from_env(cli_mode=True, state_dir=state_dir)
    store = StateStore(cfg)
    controller = EnsureController(
        cfg,
        store,
        unit=args.unit,
        listener_bin=Path(args.listener_bin),
        python_bin=args.python_bin,
        bus=args.bus,
        active_since_ts=int(args.active_since_ts or 0),
    )
    decision = controller.ensure(force_recreate=bool(args.force_recreate))
    if decision.action in ("started", "recreated"):
        print(decision.action)
    return decision.exit_code


if __name__ == "__main__":
    sys.exit(main())
