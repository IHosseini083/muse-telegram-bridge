"""Tests for Issue 1: proxy-credential rotation (407), 0600 tmpfs EnvironmentFile & self-heal."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.ensure_listener import (
    EnsureController,
    ProxyProbeResult,
    cleanup_tmpfs_envfile,
    compute_proxy_fingerprint,
    format_systemd_envfile,
    probe_proxy_connect,
    write_tmpfs_envfile,
)
from telegram_bridge.errors import ErrorClass, classify_api_error, classify_exception
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import ApiResponse
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FakeTransport,
)


class _StubCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "99999:SURROGATE_TOKEN_VALUE"

    def read_json_response(self, response: Any) -> ApiResponse:
        return json.loads(response.read().decode("utf-8"))  # type: ignore[no-any-return]


class _LoopbackConnectProxy:
    """Minimal loopback HTTP CONNECT proxy validating Basic auth on 127.0.0.1:0."""

    def __init__(
        self,
        expected_user: str,
        expected_pass: str,
        *,
        tls_ctx: ssl.SSLContext | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._expected_b64 = self._encode(expected_user, expected_pass)
        self._tls_ctx = tls_ctx
        self.seen_auth_headers: list[str] = []
        self.get_updates_ok_count = 0
        self.stop_event = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port: int = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @staticmethod
    def _encode(user: str, pw: str) -> str:
        return base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")

    def rotate_creds(self, user: str, pw: str) -> None:
        with self._lock:
            self._expected_b64 = self._encode(user, pw)

    def _serve(self) -> None:
        while not self.stop_event.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _serve_tls_api(self, conn: socket.socket) -> None:
        assert self._tls_ctx is not None
        try:
            with self._tls_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.settimeout(2.0)
                req = b""
                while b"\r\n\r\n" not in req and len(req) < 16384:
                    chunk = tls_conn.recv(2048)
                    if not chunk:
                        return
                    req += chunk
                hdr_blob, _, rest = req.partition(b"\r\n\r\n")
                hdr_text = hdr_blob.decode("latin-1", errors="replace")
                clen = 0
                for line in hdr_text.split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        val = line.split(":", 1)[1].strip()
                        if val.isdigit():
                            clen = int(val)
                while len(rest) < clen:
                    chunk = tls_conn.recv(2048)
                    if not chunk:
                        break
                    rest += chunk
                if "getUpdates" in hdr_text.split("\r\n", 1)[0]:
                    with self._lock:
                        self.get_updates_ok_count += 1
                body = b'{"ok":true,"result":[]}'
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("ascii")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                tls_conn.sendall(resp)
        except (OSError, ssl.SSLError):
            pass

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 8192:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                raw += chunk
            text = raw.decode("latin-1", errors="replace")
            auth_val = ""
            for line in text.split("\r\n")[1:]:
                if line.lower().startswith("proxy-authorization:"):
                    auth_val = line.split(":", 1)[1].strip()
            with self._lock:
                self.seen_auth_headers.append(auth_val)
                expected = f"Basic {self._expected_b64}"
            if auth_val == expected:
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if self._tls_ctx is not None:
                    self._serve_tls_api(conn)
            else:
                conn.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="loopback"\r\n'
                    b"Content-Length: 0\r\n\r\n"
                )
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self.stop_event.set()
        self._sock.close()
        self._thread.join(timeout=2.0)


def _make_cfg(tmp_path: Path, state_name: str = "state") -> tuple[BridgeConfig, StateStore]:
    home = tmp_path / "muse_home"
    home.mkdir(parents=True, exist_ok=True)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        install_dir=tmp_path / "no_install",
        state_dir=tmp_path / state_name,
        muse_home=home,
        sync_bg=True,
    )
    return cfg, StateStore(cfg)


def test_error_classification_and_proxy_scrubbing() -> None:
    exc = OSError("Tunnel connection failed: 407 Proxy Authentication Required")
    assert classify_exception(exc) == ErrorClass.PROXY_AUTH
    assert (
        classify_api_error({"error_code": 407, "description": "Proxy Authentication Required"})
        == ErrorClass.PROXY_AUTH
    )
    assert (
        classify_api_error({"description": "OSError: Tunnel connection failed: 407 Proxy Auth"})
        == ErrorClass.PROXY_AUTH
    )
    assert (
        classify_api_error({"description": "Tunnel connection failed: 407"})
        == ErrorClass.PROXY_AUTH
    )
    assert (
        classify_api_error({"description": "OSError: Tunnel connection failed: 503 Unavailable"})
        == ErrorClass.NETWORK_TIMEOUT
    )

    u = "alice_demo"
    p = "demo_" + "pass_42"
    raw_msg = f"failed via http://{u}:{p}@example.com:3128/test"
    scrubbed = scrub_secrets(raw_msg)
    assert u not in scrubbed
    assert p not in scrubbed
    assert "[REDACTED_PROXY_AUTH]" in scrubbed


def test_daemon_poll_407_marks_proxy_unhealthy_and_recovery_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cfg, store = _make_cfg(tmp_path)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    spawned: list[bool] = []
    monkeypatch.setattr(daemon, "_spawn_ensure_listener", lambda: (spawned.append(True), True)[1])
    store.touch_heartbeat(store.paths.listener_heartbeat)
    store.touch_heartbeat(store.paths.loop_heartbeat)

    # First 407 records consecutive=1 (below threshold=2) and MUST NOT self-restart.
    transport.queue_response(
        "getUpdates",
        {
            "ok": False,
            "error_class": ErrorClass.PROXY_AUTH.value,
            "description": "OSError: Tunnel connection failed: 407 Proxy Authentication Required",
        },
    )
    with caplog.at_level("WARNING", logger="telegram_bridge.daemon"):
        _n, delay1 = daemon.poll_once()
    assert delay1 == cfg.timing.proxy_407_error_sleep_s
    assert spawned == []
    assert not daemon._stop_event.is_set()
    h1 = store.read_dict(store.paths.listener_health)
    assert h1["consecutive_proxy_407"] == 1
    assert h1["proxy_unhealthy"] is False

    # Second 407 flips proxy_unhealthy=True, logs proxy_auth_self_restart, spawns ensure, stops.
    transport.queue_response(
        "getUpdates",
        {
            "ok": False,
            "error_class": ErrorClass.PROXY_AUTH.value,
            "description": "OSError: Tunnel connection failed: 407 Proxy Authentication Required",
        },
    )
    with caplog.at_level("WARNING", logger="telegram_bridge.daemon"):
        _n, delay2 = daemon.poll_once()
    assert delay2 == 0.0
    assert spawned == [True]
    assert daemon._stop_event.is_set()
    assert any(rec.getMessage() == "proxy_auth_self_restart" for rec in caplog.records)
    h2 = store.read_dict(store.paths.listener_health)
    assert h2["consecutive_proxy_407"] == 2
    assert h2["proxy_unhealthy"] is True
    assert h2["last_poll_error_class"] == ErrorClass.PROXY_AUTH.value

    # Simulate prior exhausted recreate metadata; successful poll resets all of it.
    store.update_dict(
        store.paths.listener_health,
        lambda cur: {
            **cur,
            "recreate_attempts": 2,
            "recreate_backoff_until": time.time() + 120.0,
            "recreate_notified_ts": time.time(),
        },
    )
    transport.queue_response("getUpdates", {"ok": True, "result": []})
    _n, delay_ok = daemon.poll_once()
    assert delay_ok == 0.0
    h3 = store.read_dict(store.paths.listener_health)
    assert h3["consecutive_proxy_407"] == 0
    assert h3["proxy_unhealthy"] is False
    assert h3["recreate_attempts"] == 0
    assert h3["recreate_backoff_until"] == 0.0
    assert h3["recreate_notified_ts"] == 0.0
    assert float(h3["last_poll_ok_ts"]) > 0.0
    assert daemon.last_error == ""


def test_ensure_controller_stale_vs_fresh_and_tmpfs_envfile_cleanup(tmp_path: Path) -> None:
    cfg, store = _make_cfg(tmp_path)
    tmpfs_root = tmp_path / "fake_tmpfs"
    tmpfs_root.mkdir(mode=0o700)
    now_box = [1_800_000_000.0]

    old_proxy = "http://" + "olduser:oldpass" + "@example.com:3128"
    fresh_proxy = "http://" + "newuser:newpass" + "@example.com:3128"
    old_env = {"HOME": str(tmp_path), "https_proxy": old_proxy}
    fresh_env = {"HOME": str(tmp_path), "https_proxy": fresh_proxy}

    # Seed healthy running unit with fresh credentials.
    store.touch_heartbeat(store.paths.listener_heartbeat, now=now_box[0])
    fresh_fp = compute_proxy_fingerprint(fresh_env, store.paths.proxy_fp_key)
    store.update_dict(
        store.paths.listener_health,
        lambda _cur: {
            "pid": 1234,
            "proxy_env_fp": fresh_fp,
            "proxy_unhealthy": False,
            "last_poll_ok_ts": now_box[0],
        },
    )

    cmds: list[list[str]] = []
    probes: list[str] = []
    captured_env_modes: list[int] = []
    captured_env_paths: list[Path] = []

    def _run_ok(argv: Sequence[str]) -> tuple[int, str, str]:
        cmds.append(list(argv))
        if "is-active" in argv:
            return 0, "", ""
        if "show" in argv and "MainPID" in argv:
            return 0, "1234\n", ""
        if argv[0] == "systemd-run":
            for i, tok in enumerate(argv):
                assert "newpass" not in tok and "oldpass" not in tok
                if tok == "-p" and i + 1 < len(argv):
                    prop = argv[i + 1]
                    if prop.startswith("EnvironmentFile=-"):
                        epath = Path(prop.split("=-", 1)[1])
                        captured_env_paths.append(epath)
                        captured_env_modes.append(stat.S_IMODE(epath.lstat().st_mode))
                        assert "newpass" in epath.read_text(encoding="utf-8")
            return 0, "", ""
        return 0, "", ""

    def _probe_ok(url: str, _host: str, _timeout: float) -> ProxyProbeResult:
        probes.append(url)
        return ProxyProbeResult(status="ok", http_status=200, detail="ok")

    # 1. Matching fresh credentials + healthy unit -> noop, zero probes, zero restarts.
    ctrl_fresh = EnsureController(
        cfg,
        store,
        env=fresh_env,
        tmpfs_root=tmpfs_root,
        run_cmd=_run_ok,
        probe_fn=_probe_ok,
        read_proc_env_fn=lambda _pid: dict(fresh_env),
        clock_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    dec_fresh = ctrl_fresh.ensure()
    assert dec_fresh.action == "noop"
    assert probes == []
    assert not any(c[0] == "systemd-run" for c in cmds)

    # 2. Caller has 407 while running unit is healthy -> keep healthy unit untouched!
    ctrl_bad_caller = EnsureController(
        cfg,
        store,
        env=old_env,
        tmpfs_root=tmpfs_root,
        run_cmd=_run_ok,
        probe_fn=lambda _u, _h, _t: ProxyProbeResult(
            status="proxy_auth_407", http_status=407, detail="proxy_auth_407"
        ),
        read_proc_env_fn=lambda _pid: dict(fresh_env),
        clock_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    dec_keep = ctrl_bad_caller.ensure()
    assert dec_keep.action == "noop"
    assert dec_keep.reason == "caller_proxy_407_keep_healthy"
    assert not any(c[0] == "systemd-run" for c in cmds)

    # 2b. Bare shell without https_proxy while running unit is healthy -> keep unit untouched!
    ctrl_bare = EnsureController(
        cfg,
        store,
        env={"HOME": str(tmp_path)},
        tmpfs_root=tmpfs_root,
        run_cmd=_run_ok,
        probe_fn=_probe_ok,
        read_proc_env_fn=lambda _pid: dict(fresh_env),
        clock_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    dec_bare = ctrl_bare.ensure()
    assert dec_bare.action == "noop"
    assert dec_bare.reason == "caller_no_proxy_keep_healthy"
    assert not any(c[0] == "systemd-run" for c in cmds)

    # 3. Running unit has stale proxy env -> recreates via 0600 tmpfs file and cleans it up.
    old_fp = compute_proxy_fingerprint(old_env, store.paths.proxy_fp_key)
    store.update_dict(
        store.paths.listener_health,
        lambda cur: {
            **cur,
            "proxy_env_fp": old_fp,
            "proxy_unhealthy": True,
            "last_proxy_407_ts": now_box[0],
        },
    )
    dec_rec = ctrl_fresh.ensure()
    assert dec_rec.action == "recreated"
    assert dec_rec.exit_code == 0
    assert captured_env_modes == [0o600]
    assert captured_env_paths and not captured_env_paths[0].exists()
    # Parent tmpfs per-UID dir is 0700.
    assert stat.S_IMODE(captured_env_paths[0].parent.lstat().st_mode) == 0o700
    # Persistent listener_health.json never contains raw proxy credentials.
    health_raw = store.paths.listener_health.read_text(encoding="utf-8")
    assert "newpass" not in health_raw and "oldpass" not in health_raw

    # 4. Cleanup still runs if systemd-run fails.
    fail_paths: list[Path] = []

    def _run_fail(argv: Sequence[str]) -> tuple[int, str, str]:
        if "is-active" in argv:
            return 0, "", ""
        if "show" in argv and "MainPID" in argv:
            return 0, "1234\n", ""
        if argv[0] == "systemd-run":
            for i, tok in enumerate(argv):
                if (
                    tok == "-p"
                    and i + 1 < len(argv)
                    and argv[i + 1].startswith("EnvironmentFile=-")
                ):
                    fail_paths.append(Path(argv[i + 1].split("=-", 1)[1]))
            return 1, "", f"boom via {fresh_proxy}"
        return 0, "", ""

    store.update_dict(
        store.paths.listener_health,
        lambda cur: {
            **cur,
            "proxy_unhealthy": True,
            "last_proxy_407_ts": now_box[0],
            "recreate_backoff_until": 0.0,
            "recreate_attempts": 0,
        },
    )
    ctrl_fail = EnsureController(
        cfg,
        store,
        env=fresh_env,
        tmpfs_root=tmpfs_root,
        run_cmd=_run_fail,
        probe_fn=_probe_ok,
        read_proc_env_fn=lambda _pid: dict(old_env),
        clock_fn=lambda: now_box[0],
        sleep_fn=lambda _s: None,
    )
    dec_fail = ctrl_fail.ensure()
    assert dec_fail.action == "failed"
    assert fail_paths and not fail_paths[0].exists()


def test_ensure_controller_backoff_cap_and_single_owner_notification(tmp_path: Path) -> None:
    cfg, store = _make_cfg(tmp_path)
    tmpfs_root = tmp_path / "fake_tmpfs"
    tmpfs_root.mkdir(mode=0o700)
    now_box = [1_800_000_000.0]

    proxy_v1 = "http://" + "u1:p1" + "_val@example.com:3128"
    proxy_v2 = "http://" + "u2:p2" + "_val@example.com:3128"
    env_v1 = {"HOME": str(tmp_path), "https_proxy": proxy_v1}
    env_v2 = {"HOME": str(tmp_path), "https_proxy": proxy_v2}

    notifications: list[tuple[int, str]] = []
    restarts: list[float] = []

    def _run_cmd(argv: Sequence[str]) -> tuple[int, str, str]:
        if "is-active" in argv:
            return 0, "", ""
        if "show" in argv and "MainPID" in argv:
            return 0, "777\n", ""
        if argv[0] == "systemd-run":
            restarts.append(now_box[0])
            return 0, "", ""
        return 0, "", ""

    def _mark_unhealthy() -> None:
        store.update_dict(
            store.paths.listener_health,
            lambda cur: {
                **cur,
                "pid": 777,
                "proxy_unhealthy": True,
                "last_proxy_407_ts": now_box[0],
            },
        )

    def _make_ctrl(env: dict[str, str]) -> EnsureController:
        return EnsureController(
            cfg,
            store,
            env=env,
            tmpfs_root=tmpfs_root,
            run_cmd=_run_cmd,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
            read_proc_env_fn=lambda _pid: dict(env),
            notify_fn=lambda attempts, reason: (notifications.append((attempts, reason)), True)[1],
            clock_fn=lambda: now_box[0],
            sleep_fn=lambda _s: None,
        )

    ctrl = _make_ctrl(env_v1)
    # Attempt 1 -> backoff 30s
    _mark_unhealthy()
    d1 = ctrl.ensure()
    assert d1.action == "recreated" and d1.attempts == 1 and d1.backoff_s == 30.0
    # Within backoff -> skipped
    _mark_unhealthy()
    now_box[0] += 10.0
    assert ctrl.ensure().action == "backoff"
    assert len(restarts) == 1

    # Attempt 2 -> backoff 60s
    now_box[0] += 25.0
    d2 = ctrl.ensure()
    assert d2.action == "recreated" and d2.attempts == 2 and d2.backoff_s == 60.0

    # Attempt 3 -> backoff 120s
    _mark_unhealthy()
    now_box[0] += 65.0
    d3 = ctrl.ensure()
    assert d3.action == "recreated" and d3.attempts == 3 and d3.backoff_s == 120.0
    assert notifications == []

    # After 3rd attempt cooldown expires and still unhealthy -> exhausted + SINGLE owner alert!
    _mark_unhealthy()
    now_box[0] += 125.0
    d4 = ctrl.ensure()
    assert d4.action == "exhausted" and d4.exit_code == 1
    assert len(notifications) == 1
    assert "p1_val" not in notifications[0][1]

    # Repeated ensure after exhaustion cooldown MUST NOT re-notify!
    now_box[0] += 400.0
    d5 = ctrl.ensure()
    assert d5.action == "exhausted" and d5.exit_code == 1
    assert len(notifications) == 1
    assert len(restarts) == 3

    # New rotated valid proxy credential resets backoff and recreates cleanly.
    d6 = _make_ctrl(env_v2).ensure()
    assert d6.action == "recreated" and d6.attempts == 1
    assert len(restarts) == 4


def test_format_systemd_envfile_injection_guard_and_tmpfs_cleanup(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="control characters"):
        format_systemd_envfile({"https_proxy": "http://a:b@example.com\nEVIL=1"})
    with pytest.raises(ValueError, match="control characters"):
        format_systemd_envfile({"https_proxy": "http://a:b@example.com\rEVIL=1"})
    with pytest.raises(ValueError, match="control characters"):
        format_systemd_envfile({"https_proxy": "http://a:b@example.com\x00EVIL=1"})

    rendered = format_systemd_envfile({"https_proxy": 'http://u:"p\\x"@example.com:3128'})
    assert rendered == 'https_proxy="http://u:\\"p\\\\x\\"@example.com:3128"\n'

    fake_tmpfs = tmp_path / "tmpfs"
    fake_tmpfs.mkdir(mode=0o700)
    ef = write_tmpfs_envfile({"https_proxy": "http://u:p@example.com:3128"}, tmpfs_root=fake_tmpfs)
    assert stat.S_IMODE(ef.lstat().st_mode) == 0o600
    assert stat.S_IMODE(ef.parent.lstat().st_mode) == 0o700
    cleanup_tmpfs_envfile(ef)
    assert not ef.exists()


def test_ensure_listener_sh_harness_and_real_connect_proxy_rotation_poll_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None, "openssl required for loopback TLS proxy test"
    cert_pem = tmp_path / "cert.pem"
    key_pem = tmp_path / "key.pem"
    subprocess.run(  # noqa: S603
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_pem),
            "-out",
            str(cert_pem),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=api.telegram.org",
            "-addext",
            "subjectAltName=DNS:api.telegram.org",
        ],
        capture_output=True,
        check=True,
        timeout=20,
    )
    tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))

    old_user, old_pw = "old_u", "old_pw_99"
    new_user, new_pw = "new_u", "new_pw_88"
    proxy = _LoopbackConnectProxy(new_user, new_pw, tls_ctx=tls_ctx)
    try:
        old_proxy_url = f"http://{old_user}:{old_pw}@127.0.0.1:{proxy.port}"
        fresh_proxy_url = f"http://{new_user}:{new_pw}@127.0.0.1:{proxy.port}"

        cfg, store = _make_cfg(tmp_path)
        store.touch_heartbeat(store.paths.listener_heartbeat)
        store.touch_heartbeat(store.paths.loop_heartbeat)

        # 1. Real TelegramClient hits real HTTP CONNECT 407 from loopback proxy with stale creds.
        monkeypatch.setenv("https_proxy", old_proxy_url)
        client = TelegramClient(cfg, store, credentials=_StubCreds())
        daemon_stale = ListenerDaemon(cfg, store=store, transport=client)
        try:
            for _ in range(2):
                daemon_stale.poll_once()
        finally:
            client.close()

        h_stale = store.read_dict(store.paths.listener_health)
        assert h_stale["proxy_unhealthy"] is True
        assert h_stale["consecutive_proxy_407"] == 2
        assert h_stale["last_poll_error_class"] == ErrorClass.PROXY_AUTH.value
        assert old_pw not in store.paths.listener_health.read_text(encoding="utf-8")

        # Confirm probe helper accurately distinguishes stale 407 vs fresh 200.
        assert probe_proxy_connect(old_proxy_url, "api.telegram.org").status == "proxy_auth_407"
        assert probe_proxy_connect(fresh_proxy_url, "api.telegram.org").status == "ok"

        # 2. Fake systemctl + systemd-run harness invoked by REAL `bin/ensure-listener.sh`.
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        fake_tmpfs = tmp_path / "tmpfs"
        fake_tmpfs.mkdir(mode=0o700)
        unit_state = tmp_path / "unit_active"
        unit_state.write_text("1", encoding="utf-8")
        unit_pid = tmp_path / "unit_pid"
        unit_pid.write_text(str(os.getpid()), encoding="utf-8")
        captured_meta = tmp_path / "captured.json"

        systemctl_sh = fake_bin / "systemctl"
        systemctl_sh.write_text(
            "#!/usr/bin/env bash\n"
            f'UNIT_STATE="{unit_state}"\n'
            f'UNIT_PID="{unit_pid}"\n'
            'if [[ "$1" == "status" ]]; then exit 0; fi\n'
            'if [[ "$1" == "is-active" ]]; then [ -f "$UNIT_STATE" ]; exit $?; fi\n'
            'if [[ "$1" == "show" && "$3" == "ActiveEnterTimestamp" ]]; then\n'
            '  date -u -d "-60 seconds" "+%a %Y-%m-%d %H:%M:%S UTC"\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "show" && "$3" == "MainPID" ]]; then\n'
            '  cat "$UNIT_PID" 2>/dev/null || echo 0\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "stop" ]]; then rm -f "$UNIT_STATE"; exit 0; fi\n'
            'if [[ "$1" == "reset-failed" ]]; then exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        systemctl_sh.chmod(0o755)

        systemd_run_sh = fake_bin / "systemd-run"
        systemd_run_sh.write_text(
            f"#!{os.sys.executable}\n"
            "import json, os, stat, sys\n"
            "from pathlib import Path\n"
            "argv = sys.argv[1:]\n"
            "envfile = ''\n"
            "for i, tok in enumerate(argv):\n"
            "    if tok == '-p' and i + 1 < len(argv):\n"
            "        prop = argv[i + 1]\n"
            "        if prop.startswith('EnvironmentFile=-'):\n"
            "            envfile = prop.split('=-', 1)[1]\n"
            "mode = oct(stat.S_IMODE(Path(envfile).lstat().st_mode)) if envfile else ''\n"
            "content = Path(envfile).read_text(encoding='utf-8') if envfile else ''\n"
            f"Path({str(captured_meta)!r}).write_text(json.dumps({{\n"
            "    'argv': argv, 'envfile': envfile, 'mode': mode, 'content': content\n"
            "}), encoding='utf-8')\n"
            f"Path({str(unit_state)!r}).write_text('1', encoding='utf-8')\n"
            f"Path({str(unit_pid)!r}).write_text('5353', encoding='utf-8')\n",
            encoding="utf-8",
        )
        systemd_run_sh.chmod(0o755)

        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / "bin" / "ensure-listener.sh"
        run_env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(cfg.state_dir),
            "TG_TMPFS_DIR": str(fake_tmpfs),
            "TG_PYTHON": os.sys.executable,
            "TG_LISTENER_BIN": str(repo_root / "bin" / "listener.py"),
            "https_proxy": fresh_proxy_url,
            "SSL_CERT_FILE": str(cert_pem),
            "TG_OWNER_ID": str(FAKE_OWNER_ID),
            "TG_BOT_USERNAME": FAKE_BOT_USERNAME,
            "TG_BOT_ID": str(FAKE_BOT_ID),
            "TG_TIMEZONE": "Asia/Tehran",
        }
        bash_bin = shutil.which("bash") or "/bin/bash"
        proc = subprocess.run(  # noqa: S603
            [bash_bin, str(script)],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
        assert proc.stdout.strip() == "recreated"
        assert new_pw not in proc.stdout and new_pw not in proc.stderr
        assert old_pw not in proc.stdout and old_pw not in proc.stderr

        meta = json.loads(captured_meta.read_text(encoding="utf-8"))
        assert meta["mode"] == "0o600"
        assert not Path(meta["envfile"]).exists()
        assert all(new_pw not in tok and old_pw not in tok for tok in meta["argv"])

        # Parse https_proxy and SSL_CERT_FILE delivered via the 0600 tmpfs EnvironmentFile.
        parsed_env: dict[str, str] = {}
        for line in meta["content"].splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                parsed_env[k] = v.strip('"')
        parsed_proxy = parsed_env["https_proxy"]
        parsed_ca = parsed_env["SSL_CERT_FILE"]
        assert parsed_proxy == fresh_proxy_url
        assert parsed_ca == str(cert_pem)
        assert probe_proxy_connect(parsed_proxy, "api.telegram.org").status == "ok"

        # Recreated unit polls getUpdates through the REAL loopback CONNECT+TLS proxy.
        monkeypatch.setenv("https_proxy", parsed_proxy)
        monkeypatch.setenv("SSL_CERT_FILE", parsed_ca)
        fresh_client = TelegramClient(cfg, store, credentials=_StubCreds())
        daemon_fresh = ListenerDaemon(cfg, store=store, transport=fresh_client)
        try:
            _n, err_delay = daemon_fresh.poll_once()
        finally:
            fresh_client.close()
        assert err_delay == 0.0
        assert proxy.get_updates_ok_count == 1
        h_recovered = store.read_dict(store.paths.listener_health)
        assert h_recovered["proxy_unhealthy"] is False
        assert h_recovered["consecutive_proxy_407"] == 0
        assert h_recovered["recreate_attempts"] == 0
        assert float(h_recovered["last_poll_ok_ts"]) > 0.0
    finally:
        proxy.close()


def _spawn_lock_holder(
    lock_path: Path, ready_file: Path, release_file: Path
) -> subprocess.Popen[str]:
    """Launch a child holding `lock_path` via `try_file_lock` until `release_file` exists."""
    code = (
        "import time\n"
        "from pathlib import Path\n"
        "from telegram_bridge.state.locking import try_file_lock\n"
        f"lp = Path({str(lock_path)!r})\n"
        f"rf = Path({str(ready_file)!r})\n"
        f"rel = Path({str(release_file)!r})\n"
        "with try_file_lock(lp) as acq:\n"
        "    assert acq, 'holder failed to acquire lock'\n"
        "    rf.write_text('held', encoding='utf-8')\n"
        "    while not rel.exists():\n"
        "        time.sleep(0.02)\n"
    )
    repo_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}
    return subprocess.Popen(  # noqa: S603
        [os.sys.executable, "-c", code],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for_file(path: Path, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.exists():
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.02)


def test_singleton_lock_across_processes(tmp_path: Path) -> None:
    from telegram_bridge.entrypoints.ensure_listener import singleton_lock_held

    lock_path = tmp_path / "state" / "listener.singleton.lock"
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    assert singleton_lock_held(lock_path) is False

    holder = _spawn_lock_holder(lock_path, ready, release)
    try:
        _wait_for_file(ready)
        assert singleton_lock_held(lock_path) is True
        release.write_text("go", encoding="utf-8")
        assert holder.wait(timeout=5.0) == 0
    finally:
        if holder.poll() is None:
            release.write_text("go", encoding="utf-8")
            holder.kill()
            holder.wait(timeout=2.0)

    assert singleton_lock_held(lock_path) is False


def test_second_daemon_exits_without_polling_when_singleton_held(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg, store = _make_cfg(tmp_path)
    store.ensure_dir()
    lock_path = store.paths.listener_singleton_lock
    ready = tmp_path / "ready_daemon"
    release = tmp_path / "release_daemon"

    holder = _spawn_lock_holder(lock_path, ready, release)
    try:
        _wait_for_file(ready)
        transport = FakeTransport()
        daemon2 = ListenerDaemon(cfg, store=store, transport=transport)
        with caplog.at_level("WARNING", logger="telegram_bridge.daemon"):
            daemon2.run_forever()
        assert transport.calls == []
        assert any(rec.getMessage() == "listener_singleton_held" for rec in caplog.records)
        rec = next(r for r in caplog.records if r.getMessage() == "listener_singleton_held")
        assert getattr(rec, "bridge_fields", {}).get("pid") == os.getpid()
    finally:
        release.write_text("go", encoding="utf-8")
        holder.wait(timeout=5.0)


def test_spawn_ensure_listener_behavior_and_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, store = _make_cfg(tmp_path)
    daemon = ListenerDaemon(cfg, store=store, transport=FakeTransport())
    # Missing script returns False cleanly.
    assert daemon._spawn_ensure_listener() is False

    # Present script spawns detached with DEVNULL and suppresses OSError.
    script = cfg.install_dir / "bin" / "ensure-listener.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    seen_kwargs: list[dict[str, Any]] = []

    def _fake_popen(argv: list[str], **kw: Any) -> Any:
        seen_kwargs.append({"argv": argv, **kw})
        return object()

    monkeypatch.setattr("telegram_bridge.entrypoints.daemon.subprocess.Popen", _fake_popen)
    assert daemon._spawn_ensure_listener() is True
    assert len(seen_kwargs) == 1
    assert seen_kwargs[0]["argv"] == ["bash", str(script)]
    assert seen_kwargs[0]["start_new_session"] is True
    assert seen_kwargs[0]["stdout"] == subprocess.DEVNULL
    assert seen_kwargs[0]["stderr"] == subprocess.DEVNULL

    def _boom_popen(*_a: Any, **_k: Any) -> Any:
        raise OSError("spawn blocked")

    monkeypatch.setattr("telegram_bridge.entrypoints.daemon.subprocess.Popen", _boom_popen)
    assert daemon._spawn_ensure_listener() is False


def test_ensure_external_listener_noop_and_unhealthy_lock_wait(tmp_path: Path) -> None:
    cfg, store = _make_cfg(tmp_path)
    store.ensure_dir()
    tmpfs_root = tmp_path / "fake_tmpfs"
    tmpfs_root.mkdir(mode=0o700)
    cmds: list[list[str]] = []

    def _run_inactive(argv: Sequence[str]) -> tuple[int, str, str]:
        cmds.append(list(argv))
        if "is-active" in argv:
            return 3, "", ""
        if argv[0] == "systemd-run":
            return 0, "", ""
        if "show" in argv and "MainPID" in argv:
            return 0, "4321\n", ""
        return 0, "", ""

    lock_path = store.paths.listener_singleton_lock
    ready = tmp_path / "ready_ext"
    release = tmp_path / "release_ext"
    holder = _spawn_lock_holder(lock_path, ready, release)
    try:
        _wait_for_file(ready)
        # (d) Healthy external listener -> noop/external_listener, zero spawns.
        ctrl = EnsureController(
            cfg,
            store,
            env={"HOME": str(tmp_path)},
            tmpfs_root=tmpfs_root,
            run_cmd=_run_inactive,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
            sleep_fn=lambda _s: None,
        )
        dec_ext = ctrl.ensure()
        assert dec_ext.action == "noop"
        assert dec_ext.exit_code == 0
        assert dec_ext.reason == "external_listener"
        assert not any(c[0] == "systemd-run" for c in cmds)

        # (e1) Unhealthy external listener that NEVER releases within 20s -> failed.
        now_box = [1_800_000_000.0]
        store.update_dict(
            store.paths.listener_health,
            lambda _cur: {"proxy_unhealthy": True, "last_proxy_407_ts": now_box[0]},
        )
        ctrl_timeout = EnsureController(
            cfg,
            store,
            env={"HOME": str(tmp_path)},
            tmpfs_root=tmpfs_root,
            run_cmd=_run_inactive,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
            clock_fn=lambda: now_box[0],
            sleep_fn=lambda s: now_box.__setitem__(0, now_box[0] + s),
        )
        dec_to = ctrl_timeout.ensure()
        assert dec_to.action == "failed"
        assert dec_to.exit_code == 1
        assert dec_to.reason == "singleton_lock_not_released"
        assert not any(c[0] == "systemd-run" for c in cmds)

        # (e2) Unhealthy external listener releases lock while waiting -> starts cleanly.
        cmds.clear()

        def _release_soon() -> None:
            time.sleep(0.15)
            release.write_text("go", encoding="utf-8")

        t_rel = threading.Thread(target=_release_soon, daemon=True)
        t_rel.start()
        dec_started = EnsureController(
            cfg,
            store,
            env={"HOME": str(tmp_path)},
            tmpfs_root=tmpfs_root,
            run_cmd=_run_inactive,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
        ).ensure()
        t_rel.join(timeout=3.0)
        holder.wait(timeout=5.0)
        assert dec_started.action == "started"
        assert dec_started.exit_code == 0
        assert any(c[0] == "systemd-run" for c in cmds)
    finally:
        if holder.poll() is None:
            release.write_text("go", encoding="utf-8")
            holder.kill()
            holder.wait(timeout=2.0)

    # (e3) Inactive + proxy_unhealthy + caller ALSO 407 -> backoff_blocked + single notify.
    notes: list[tuple[int, str]] = []
    cmds.clear()
    stale_env = {"HOME": str(tmp_path), "https_proxy": "http://u_stale:p_stale@example.com:3128"}
    store.update_dict(
        store.paths.listener_health,
        lambda _cur: {
            "proxy_unhealthy": True,
            "last_proxy_407_ts": 1_800_000_010.0,
            "recreate_attempts": 1,
            "recreate_notified_ts": 0.0,
        },
    )
    ctrl_407 = EnsureController(
        cfg,
        store,
        env=stale_env,
        tmpfs_root=tmpfs_root,
        run_cmd=_run_inactive,
        probe_fn=lambda _u, _h, _t: ProxyProbeResult("proxy_auth_407", 407, "proxy_auth_407"),
        notify_fn=lambda attempts, reason: (notes.append((attempts, reason)), True)[1],
        clock_fn=lambda: 1_800_000_020.0,
        sleep_fn=lambda _s: None,
    )
    d_blk1 = ctrl_407.ensure()
    d_blk2 = ctrl_407.ensure()
    assert d_blk1.action == "backoff_blocked" and d_blk1.reason == "caller_proxy_407"
    assert d_blk2.action == "backoff_blocked" and d_blk2.reason == "caller_proxy_407"
    assert len(notes) == 1
    assert "p_stale" not in notes[0][1]
    assert not any(c[0] == "systemd-run" for c in cmds)


def test_ensure_recreate_waits_for_singleton_release_after_stop(tmp_path: Path) -> None:
    cfg, store = _make_cfg(tmp_path)
    store.ensure_dir()
    tmpfs_root = tmp_path / "fake_tmpfs"
    tmpfs_root.mkdir(mode=0o700)
    fresh_env = {"HOME": str(tmp_path), "https_proxy": "http://u_ok:p_ok@example.com:3128"}
    old_env = {"HOME": str(tmp_path), "https_proxy": "http://u_old:p_old@example.com:3128"}
    store.update_dict(
        store.paths.listener_health,
        lambda _cur: {
            "pid": 1234,
            "proxy_env_fp": compute_proxy_fingerprint(old_env, store.paths.proxy_fp_key),
            "proxy_unhealthy": True,
            "last_proxy_407_ts": 1_800_000_000.0,
        },
    )

    lock_path = store.paths.listener_singleton_lock
    ready = tmp_path / "ready_rec"
    release = tmp_path / "release_rec"
    holder = _spawn_lock_holder(lock_path, ready, release)
    events: list[str] = []
    try:
        _wait_for_file(ready)

        def _run_rec(argv: Sequence[str]) -> tuple[int, str, str]:
            if "is-active" in argv:
                return 0, "", ""
            if "show" in argv and "MainPID" in argv:
                return 0, "1234\n", ""
            if "stop" in argv:
                events.append("stop")

                # Release asynchronously AFTER stop returns to prove ensure waits before reset/run.
                def _delayed_exit() -> None:
                    time.sleep(0.25)
                    events.append("lock_released")
                    release.write_text("go", encoding="utf-8")

                threading.Thread(target=_delayed_exit, daemon=True).start()
                return 0, "", ""
            if "reset-failed" in argv:
                events.append("reset-failed")
                return 0, "", ""
            if argv[0] == "systemd-run":
                events.append("systemd-run")
                return 0, "", ""
            return 0, "", ""

        dec = EnsureController(
            cfg,
            store,
            env=fresh_env,
            tmpfs_root=tmpfs_root,
            run_cmd=_run_rec,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
            read_proc_env_fn=lambda _pid: dict(old_env),
            clock_fn=time.time,
        ).ensure()
        holder.wait(timeout=5.0)
        assert dec.action == "recreated"
        assert events == ["stop", "lock_released", "reset-failed", "systemd-run"]
    finally:
        if holder.poll() is None:
            release.write_text("go", encoding="utf-8")
            holder.kill()
            holder.wait(timeout=2.0)

    # Also verify timeout after stop refuses to call reset-failed / systemd-run.
    ready2 = tmp_path / "ready_rec2"
    release2 = tmp_path / "release_rec2"
    holder2 = _spawn_lock_holder(lock_path, ready2, release2)
    cmds2: list[list[str]] = []
    now_box = [1_800_000_100.0]
    try:
        _wait_for_file(ready2)
        store.update_dict(
            store.paths.listener_health,
            lambda cur: {
                **cur,
                "proxy_unhealthy": True,
                "last_proxy_407_ts": now_box[0],
                "recreate_backoff_until": 0.0,
                "recreate_attempts": 0,
            },
        )

        def _run_stuck(argv: Sequence[str]) -> tuple[int, str, str]:
            cmds2.append(list(argv))
            if "is-active" in argv:
                return 0, "", ""
            if "show" in argv and "MainPID" in argv:
                return 0, "1234\n", ""
            return 0, "", ""

        dec_stuck = EnsureController(
            cfg,
            store,
            env=fresh_env,
            tmpfs_root=tmpfs_root,
            run_cmd=_run_stuck,
            probe_fn=lambda _u, _h, _t: ProxyProbeResult("ok", 200, "ok"),
            read_proc_env_fn=lambda _pid: dict(old_env),
            clock_fn=lambda: now_box[0],
            sleep_fn=lambda s: now_box.__setitem__(0, now_box[0] + s),
        ).ensure()
        assert dec_stuck.action == "failed"
        assert dec_stuck.reason == "singleton_lock_not_released"
        assert not any("reset-failed" in c for c in cmds2)
        assert not any(c[0] == "systemd-run" for c in cmds2)
    finally:
        release2.write_text("go", encoding="utf-8")
        holder2.wait(timeout=5.0)
