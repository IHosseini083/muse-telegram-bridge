"""Tests for marker-based fresh-environment updater restart and ensure-listener.sh contract."""

from __future__ import annotations

import ast
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import DEFAULT_UPDATE_REPO, PINNED_UPDATE_SIGNER, BridgeConfig
from telegram_bridge.domain.commands_update import format_update_outcome
from telegram_bridge.domain.updater import (
    DownloadedRelease,
    HealthCheckResult,
    LocalUpdateRuntimeOps,
    ReleaseInfo,
    UpdateApplyResult,
    UpdateService,
    VerificationResult,
)
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport

REPO_ROOT = Path(__file__).resolve().parents[1]
ENSURE_SCRIPT = REPO_ROOT / "bin" / "ensure-listener.sh"
UPDATER_PY = REPO_ROOT / "telegram_bridge" / "domain" / "updater.py"
TEST_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable


def _listener_match(listener_path: Path) -> str:
    """Build a pgrep -f regex scoped strictly to one temporary listener path."""
    return f"python3 -u {re.escape(str(listener_path))}"


def _make_config(tmp_path: Path) -> tuple[BridgeConfig, StateStore, FakeTransport]:
    install_dir = tmp_path / "install"
    install_dir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        state_dir=state_dir,
        install_dir=install_dir,
        sync_bg=True,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    return cfg, store, transport


def _write_fake_tree(root: Path, version: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "muse-telegram-bridge"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    pkg = root / "telegram_bridge"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")


def _write_fake_systemctl(bin_dir: Path, calls_log: Path) -> None:
    """Install a stub systemctl binary that logs calls without touching host systemd."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf 'systemctl %s\\n' "$*" >> {str(calls_log)!r}
exit 0
""",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)


def _write_fake_listener(dest_dir: Path) -> Path:
    """Write a minimal stdlib listener.py test double controlled via env vars."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    script = dest_dir / "listener.py"
    script.write_text(
        """import os
import pathlib
import signal
import sys
import time

state_dir = pathlib.Path(os.environ["TG_STATE"])
env_val = os.environ.get("TG_TEST_INHERITED_ENV", "")
if env_val:
    (state_dir / "spawned_env.txt").write_text(
        f"{os.getpid()}:{env_val}\\n", encoding="utf-8"
    )

if os.environ.get("FAKE_EXIT_IMMEDIATELY") == "1":
    sys.exit(1)

running = True


def _stop(_signum, _frame):
    global running
    running = False


signal.signal(signal.SIGTERM, _stop)
hb_path = state_dir / "listener.heartbeat"
while running:
    if os.environ.get("FAKE_WRITE_HB", "1") == "1":
        hb_path.write_text(str(int(time.time())), encoding="utf-8")
    time.sleep(0.2)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _kill_pid_wait(pid: int, timeout_s: float = 3.0) -> None:
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        return


def _read_pidfile(state_dir: Path) -> int:
    pidfile = state_dir / "listener.pid"
    if not pidfile.is_file():
        return 0
    raw = pidfile.read_text(encoding="utf-8").strip()
    return int(raw) if raw.isdigit() else 0


def _cleanup_processes(
    procs: list[subprocess.Popen[Any]],
    state_dir: Path | None = None,
) -> None:
    if state_dir is not None:
        pid = _read_pidfile(state_dir)
        if pid > 0:
            _kill_pid_wait(pid)
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


def test_restart_listener_writes_atomic_0600_marker_no_litter(tmp_path: Path) -> None:
    cfg, store, transport = _make_config(tmp_path)
    _write_fake_tree(cfg.install_dir, "2.1.2")
    ops = LocalUpdateRuntimeOps(cfg, store, transport, clock_fn=lambda: 1766840000.25)

    ok, detail = ops.restart_listener(cfg.install_dir)
    assert ok is True
    assert detail == "restart requested (external ensure, fresh environment)"

    marker = store.paths.restart_request
    assert marker.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(marker.lstat().st_mode) == 0o600
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload == {
        "requested_at": 1766840000.25,
        "install_dir": str(cfg.install_dir),
        "target_version": "2.1.2",
        "reason": "update",
    }
    tmp_leftovers = [p for p in store.paths.state_dir.iterdir() if ".tmp." in p.name]
    assert tmp_leftovers == []


def test_restart_listener_write_failure_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, store, transport = _make_config(tmp_path)
    _write_fake_tree(cfg.install_dir, "2.1.2")
    ops = LocalUpdateRuntimeOps(cfg, store, transport, clock_fn=lambda: 1766840000.0)

    def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise OSError("disk read-only")

    monkeypatch.setattr(os, "open", _boom)
    ok, detail = ops.restart_listener(cfg.install_dir)
    assert ok is False
    assert "restart marker write failed" in detail
    assert not store.paths.restart_request.exists()


def test_updater_source_has_no_user_bus_or_ensure_noop_fallback() -> None:
    src = UPDATER_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    method_src = ""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "LocalUpdateRuntimeOps":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "restart_listener":
                    segment = ast.get_source_segment(src, item)
                    assert segment is not None
                    method_src = segment
    assert method_src != ""
    assert "--user" not in method_src
    assert "systemctl" not in method_src
    assert "ensure-listener.sh" not in method_src


def test_apply_update_skips_health_check_when_restart_requested(tmp_path: Path) -> None:
    cfg, store, transport = _make_config(tmp_path)
    _write_fake_tree(cfg.install_dir, "2.1.1")
    sha = "a" * 40
    digest = "1" * 64
    rel = ReleaseInfo(
        tag="v2.1.2",
        version="2.1.2",
        commit_sha=sha,
        changelog="- fix restart",
        tarball_url=f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/tarball/{sha}",
        sha256_digest=digest,
        signed=True,
        signer=PINNED_UPDATE_SIGNER,
        attestation_kind="verified_tag",
    )

    class _Provider:
        def fetch_latest_release(self, _repo: str) -> ReleaseInfo:
            return rel

        def fetch_release_by_tag(self, _repo: str, _tag: str) -> ReleaseInfo:
            return rel

        def download_release(self, release: ReleaseInfo, dest_dir: Path) -> DownloadedRelease:
            staged = dest_dir / "src"
            _write_fake_tree(staged, release.version)
            return DownloadedRelease(
                release=release,
                staged_dir=staged,
                verified_commit_sha=sha,
                computed_sha256=digest,
                verified_signer=PINNED_UPDATE_SIGNER,
            )

    class _MarkerOps:
        def __init__(self) -> None:
            self.health_called = False

        def run_verification_suite(self, _staged_dir: Path) -> VerificationResult:
            return VerificationResult(True, "sandbox_import", "ok")

        def restart_listener(self, _install_dir: Path) -> tuple[bool, str]:
            return True, "restart requested (external ensure, fresh environment)"

        def run_health_check(self, _timeout_s: float) -> HealthCheckResult:
            self.health_called = True
            return HealthCheckResult(True, True, True, True, "ok")

    ops = _MarkerOps()
    svc = UpdateService(
        cfg,
        store,
        transport,
        provider=_Provider(),
        runtime_ops=ops,
        current_version_fn=lambda: "2.1.1",
        clock_fn=lambda: 1766840000.0,
    )
    res = svc.apply_update("v2.1.2", expected_sha=sha, expected_digest=digest)
    assert res.ok is True
    assert res.stage == "applied_restart_pending"
    assert ops.health_called is False

    state = svc.state_snapshot()
    last_upd = state["last_update"]
    assert last_upd["health_check_passed"] is False
    assert last_upd["restart_pending"] is True
    assert last_upd["to_version"] == "2.1.2"


def test_applied_restart_pending_localized_outcome() -> None:
    res = UpdateApplyResult(
        ok=True,
        stage="applied_restart_pending",
        from_version="2.1.1",
        to_version="2.1.2",
        verification_mode="sandbox_import",
        verification_detail="ast ok",
    )
    fa = format_update_outcome(res, "fa")
    en = format_update_outcome(res, "en")
    assert "/status" in fa
    assert "راه‌اندازی مجدد" in fa
    assert "/status" in en
    assert "restart" in en.lower()
    assert "2.1.1" in fa and "2.1.2" in fa
    assert "2.1.1" in en and "2.1.2" in en


def test_ensure_listener_unknown_arg_exits_2(tmp_path: Path) -> None:
    proc = subprocess.run(  # noqa: S603
        ["bash", str(ENSURE_SCRIPT), "--bogus"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={**os.environ, "TG_STATE": str(tmp_path / "state")},
    )
    assert proc.returncode == 2
    assert "usage:" in proc.stderr.lower()


def test_ensure_listener_static_supervisor_contract() -> None:
    text = ENSURE_SCRIPT.read_text(encoding="utf-8")
    assert "setsid nohup" in text
    assert "exec 9>&-" in text
    assert "listener.pid" in text
    assert "/proc/$pid/cmdline" in text
    assert "listener.py" in text
    assert "TG_LISTENER_MATCH" in text
    assert 'readlink "/proc/$stray/exe"' in text
    assert "*python*" in text
    assert "systemctl stop telegram-listener" in text
    assert "restart-request.json" in text
    assert ".restart-attempt" in text
    assert "restart verified pid=" in text
    assert "restart NOT verified" in text
    assert "systemd-run" not in text
    assert "EnvironmentFile" not in text
    assert "--setenv" not in text


def test_ensure_listener_restart_verifies_new_pid_inherits_env_and_closes_lock_fd(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    calls_log = tmp_path / "systemctl.log"
    _write_fake_systemctl(bin_dir, calls_log)
    fake_listener = _write_fake_listener(tmp_path / "app")

    procs: list[subprocess.Popen[Any]] = []
    try:
        base_env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_VERIFY_S": "5",
        }
        old_proc = subprocess.Popen([TEST_PYTHON, "-u", str(fake_listener)], env=base_env)  # noqa: S603
        procs.append(old_proc)
        old_pid = old_proc.pid
        (state_dir / "listener.pid").write_text(f"{old_pid}\n", encoding="utf-8")
        (state_dir / "listener.heartbeat").write_text(str(int(time.time())), encoding="utf-8")
        marker = state_dir / "restart-request.json"
        marker.write_text(json.dumps({"requested_at": int(time.time()) - 10}), encoding="utf-8")

        restart_env = {**base_env, "TG_TEST_INHERITED_ENV": "hook-tree-memory-only"}
        proc = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT), "--restart"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=restart_env,
        )
        assert proc.returncode == 0, proc.stderr
        new_pid = _read_pidfile(state_dir)
        assert new_pid > 0
        assert new_pid != old_pid
        assert f"restart verified pid={new_pid}" in proc.stdout
        with contextlib.suppress(subprocess.TimeoutExpired):
            old_proc.wait(timeout=2)
        assert old_proc.poll() is not None
        assert _pid_alive(new_pid)
        assert not marker.exists()
        assert not (state_dir / ".restart-attempt").exists()

        # Pidfile and stdout log are 0600, and env was inherited in memory only.
        assert stat.S_IMODE((state_dir / "listener.pid").lstat().st_mode) == 0o600
        assert stat.S_IMODE((state_dir / "listener-stdout.log").lstat().st_mode) == 0o600
        env_file = state_dir / "spawned_env.txt"
        deadline = time.monotonic() + 3.0
        while not env_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert env_file.read_text(encoding="utf-8").strip() == f"{new_pid}:hook-tree-memory-only"
        assert "systemctl stop telegram-listener" in calls_log.read_text(encoding="utf-8")

        # Lock-fd close guard: detached child must not hold ensure-listener.lock.
        lock_path = state_dir / "ensure-listener.lock"
        with lock_path.open("r+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        # Plain ensure while healthy is a strict no-op (keeps exact same PID).
        noop = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=base_env,
        )
        assert noop.returncode == 0
        assert noop.stdout == ""
        assert _read_pidfile(state_dir) == new_pid
        assert _pid_alive(new_pid)
    finally:
        _cleanup_processes(procs, state_dir)


def test_ensure_listener_pid_reuse_guard(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemctl(bin_dir, tmp_path / "systemctl.log")
    fake_listener = _write_fake_listener(tmp_path / "app")

    procs: list[subprocess.Popen[Any]] = []
    try:
        unrelated = subprocess.Popen(["sleep", "30"])  # noqa: S607
        procs.append(unrelated)
        (state_dir / "listener.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
        (state_dir / "listener.heartbeat").write_text(str(int(time.time())), encoding="utf-8")

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_VERIFY_S": "5",
        }
        proc = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        new_pid = _read_pidfile(state_dir)
        assert new_pid > 0
        assert new_pid != unrelated.pid
        assert f"restart verified pid={new_pid}" in proc.stdout
        assert unrelated.poll() is None  # Non-listener PID was never killed.
        assert _pid_alive(new_pid)
    finally:
        _cleanup_processes(procs, state_dir)


def test_ensure_listener_stray_kill_python_exe_guard(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemctl(bin_dir, tmp_path / "systemctl.log")
    fake_listener = _write_fake_listener(tmp_path / "app")

    procs: list[subprocess.Popen[Any]] = []
    try:
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_VERIFY_S": "5",
        }
        # Stray real python listener (not recorded in pidfile).
        stray_py = subprocess.Popen([TEST_PYTHON, "-u", str(fake_listener)], env=env)  # noqa: S603
        procs.append(stray_py)
        # Decoy shell matching the pgrep pattern in its cmdline (exe is bash, not python).
        decoy_sh = subprocess.Popen(  # noqa: S603
            ["bash", "-c", f"sleep 30 # python3 -u {fake_listener}"],  # noqa: S607
            env=env,
        )
        procs.append(decoy_sh)
        time.sleep(0.3)

        proc = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT), "--restart"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        new_pid = _read_pidfile(state_dir)
        assert new_pid > 0
        assert new_pid != stray_py.pid
        assert f"restart verified pid={new_pid}" in proc.stdout
        # Reap stray_py if it exited to avoid zombie appearing alive.
        with contextlib.suppress(subprocess.TimeoutExpired):
            stray_py.wait(timeout=2)
        assert stray_py.poll() is not None  # Real stray python listener was killed.
        assert decoy_sh.poll() is None  # Non-python shell was NOT killed.
        assert _pid_alive(new_pid)
    finally:
        _cleanup_processes(procs, state_dir)


def test_ensure_listener_adopts_healthy_manual_python_listener(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemctl(bin_dir, tmp_path / "systemctl.log")
    fake_listener = _write_fake_listener(tmp_path / "app")

    procs: list[subprocess.Popen[Any]] = []
    try:
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_VERIFY_S": "5",
        }
        # Decoy shell started first; adopt must skip it and adopt the real python listener.
        decoy_sh = subprocess.Popen(  # noqa: S603
            ["bash", "-c", f"sleep 30 # python3 -u {fake_listener}"],  # noqa: S607
            env=env,
        )
        procs.append(decoy_sh)
        manual_py = subprocess.Popen([TEST_PYTHON, "-u", str(fake_listener)], env=env)  # noqa: S603
        procs.append(manual_py)

        # Wait briefly for manual_py to write a fresh heartbeat.
        deadline = time.monotonic() + 3.0
        while not (state_dir / "listener.heartbeat").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (state_dir / "listener.heartbeat").exists()
        assert not (state_dir / "listener.pid").exists()

        proc = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == ""
        assert _read_pidfile(state_dir) == manual_py.pid
        assert stat.S_IMODE((state_dir / "listener.pid").lstat().st_mode) == 0o600
        assert manual_py.poll() is None
    finally:
        _cleanup_processes(procs, state_dir)


def test_ensure_listener_marker_grace_throttle_verify_and_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemctl(bin_dir, tmp_path / "systemctl.log")
    fake_listener = _write_fake_listener(tmp_path / "app")

    procs: list[subprocess.Popen[Any]] = []
    try:
        base_env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_GRACE_S": "5",
            "TG_RESTART_THROTTLE_S": "60",
            "TG_RESTART_VERIFY_S": "2",
        }
        initial = subprocess.Popen([TEST_PYTHON, "-u", str(fake_listener)], env=base_env)  # noqa: S603
        procs.append(initial)
        old_pid = initial.pid
        (state_dir / "listener.pid").write_text(f"{old_pid}\n", encoding="utf-8")
        now = int(time.time())
        (state_dir / "listener.heartbeat").write_text(str(now), encoding="utf-8")
        marker = state_dir / "restart-request.json"

        # 0. Symlink marker is refused (no restart).
        real_target = tmp_path / "external_marker.json"
        real_target.write_text(json.dumps({"requested_at": now - 30}), encoding="utf-8")
        marker.symlink_to(real_target)
        p_sym = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=base_env,
        )
        assert p_sym.returncode == 0
        assert _read_pidfile(state_dir) == old_pid
        assert initial.poll() is None
        marker.unlink()

        # 1. Within 5s grace window -> does NOT force restart yet.
        marker.write_text(json.dumps({"requested_at": int(time.time())}), encoding="utf-8")
        p_grace = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=base_env,
        )
        assert p_grace.returncode == 0
        assert marker.exists()
        assert _read_pidfile(state_dir) == old_pid

        # 2. Past grace, inside 60s throttle -> does NOT restart loop.
        marker.write_text(json.dumps({"requested_at": now - 10}), encoding="utf-8")
        (state_dir / ".restart-attempt").write_text(str(int(time.time()) - 5), encoding="utf-8")
        p_thr = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=base_env,
        )
        assert p_thr.returncode == 0
        assert marker.exists()
        assert _read_pidfile(state_dir) == old_pid

        # 3. Past grace & throttle, verify fails -> keeps marker, stamps attempt, exits 1.
        (state_dir / ".restart-attempt").unlink()
        fail_env = {
            **base_env,
            "TG_PYTHON": str(tmp_path / "missing-python3"),
            "TG_RESTART_VERIFY_S": "1",
        }
        p_fail = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=fail_env,
        )
        assert p_fail.returncode == 1
        assert "restart NOT verified" in p_fail.stderr
        assert marker.exists()
        assert (state_dir / ".restart-attempt").exists()
        with contextlib.suppress(subprocess.TimeoutExpired):
            initial.wait(timeout=2)

        # 4. After throttle expires, verify succeeds -> clears marker & stamp, exits 0.
        (state_dir / ".restart-attempt").write_text(str(now - 120), encoding="utf-8")
        p_ok = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=base_env,
        )
        assert p_ok.returncode == 0, p_ok.stderr
        new_pid = _read_pidfile(state_dir)
        assert new_pid > 0
        assert new_pid != old_pid
        assert f"restart verified pid={new_pid}" in p_ok.stdout
        assert not marker.exists()
        assert not (state_dir / ".restart-attempt").exists()
        assert _pid_alive(new_pid)
    finally:
        _cleanup_processes(procs, state_dir)


def test_ensure_listener_scoped_match_ignores_foreign_listener(tmp_path: Path) -> None:
    """Scoped TG_LISTENER_MATCH never sees, adopts, or kills a foreign listener.py process."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    foreign_state = tmp_path / "foreign_state"
    foreign_state.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemctl(bin_dir, tmp_path / "systemctl.log")
    fake_listener = _write_fake_listener(tmp_path / "app")
    foreign_listener = _write_fake_listener(tmp_path / "foreign_prod")

    procs: list[subprocess.Popen[Any]] = []
    try:
        foreign_env = {**os.environ, "TG_STATE": str(foreign_state)}
        foreign_py = subprocess.Popen(  # noqa: S603
            [TEST_PYTHON, "-u", str(foreign_listener)],
            env=foreign_env,
        )
        procs.append(foreign_py)
        time.sleep(0.3)
        assert foreign_py.poll() is None

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "TG_STATE": str(state_dir),
            "TG_LISTENER_BIN": str(fake_listener),
            "TG_LISTENER_MATCH": _listener_match(fake_listener),
            "TG_PYTHON": TEST_PYTHON,
            "TG_RESTART_VERIFY_S": "5",
        }

        # 1. --restart spawns our own listener and leaves the foreign listener untouched.
        proc = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT), "--restart"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        own_pid = _read_pidfile(state_dir)
        assert own_pid > 0
        assert own_pid != foreign_py.pid
        assert f"restart verified pid={own_pid}" in proc.stdout
        cmdline = Path(f"/proc/{own_pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
        assert str(fake_listener) in cmdline
        assert foreign_py.poll() is None

        # 2. Adopt path (empty pidfile + fresh heartbeat) must NOT adopt the foreign listener.
        _kill_pid_wait(own_pid)
        (state_dir / "listener.pid").unlink(missing_ok=True)
        (state_dir / "listener.heartbeat").write_text(str(int(time.time())), encoding="utf-8")
        proc_adopt = subprocess.run(  # noqa: S603
            ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        assert proc_adopt.returncode == 0, proc_adopt.stderr
        restarted_pid = _read_pidfile(state_dir)
        assert restarted_pid > 0
        assert restarted_pid != foreign_py.pid
        cmdline2 = (
            Path(f"/proc/{restarted_pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
        )
        assert str(fake_listener) in cmdline2
        assert foreign_py.poll() is None
    finally:
        _cleanup_processes(procs, state_dir)
