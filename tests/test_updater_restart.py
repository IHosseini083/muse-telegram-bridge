"""Tests for marker-based fresh-environment updater restart and ensure-listener.sh contract."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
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


def _write_fake_systemd(bin_dir: Path, state_dir: Path) -> None:
    """Install fake systemctl and systemd-run binaries driven by files in state_dir."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
SF="${FAKE_SYSTEMD_DIR:?}"
if [ "${1:-}" = "--user" ]; then
  shift
fi
cmd="${1:-}"
shift || true
case "$cmd" in
  status)
    [ "${FAKE_SYSTEM_BUS_OK:-1}" = "1" ]
    ;;
  is-active)
    [ -f "$SF/active" ] && [ "$(cat "$SF/active")" = "1" ]
    ;;
  show)
    if [ -f "$SF/pid" ]; then cat "$SF/pid"; else echo 0; fi
    ;;
  stop)
    echo "stop" >> "$SF/calls.log"
    echo 0 > "$SF/active"
    ;;
  reset-failed)
    echo "reset-failed" >> "$SF/calls.log"
    ;;
  *)
    exit 0
    ;;
esac
""",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)

    systemd_run = bin_dir / "systemd-run"
    systemd_run.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
SF="${FAKE_SYSTEMD_DIR:?}"
echo "systemd-run" >> "$SF/calls.log"
if [ "${FAKE_START_FAIL_VERIFY:-0}" != "1" ]; then
  echo 1 > "$SF/active"
  next_pid="${FAKE_NEXT_PID:-2222}"
  echo "$next_pid" > "$SF/pid"
  if [ "${FAKE_WRITE_HB:-1}" = "1" ]; then
    date +%s > "${TG_STATE}/listener.heartbeat"
  fi
fi
""",
        encoding="utf-8",
    )
    systemd_run.chmod(0o755)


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


def test_ensure_listener_restart_verifies_new_pid_and_clears_marker(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    fake_sys = tmp_path / "fakesys"
    fake_sys.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemd(bin_dir, fake_sys)

    (fake_sys / "active").write_text("1", encoding="utf-8")
    (fake_sys / "pid").write_text("1111", encoding="utf-8")
    (state_dir / "listener.heartbeat").write_text(str(int(time.time())), encoding="utf-8")
    marker = state_dir / "restart-request.json"
    marker.write_text(json.dumps({"requested_at": int(time.time()) - 10}), encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "TG_STATE": str(state_dir),
        "FAKE_SYSTEMD_DIR": str(fake_sys),
        "FAKE_NEXT_PID": "2222",
        "TG_RESTART_VERIFY_S": "3",
    }
    proc = subprocess.run(  # noqa: S603
        ["bash", str(ENSURE_SCRIPT), "--restart"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env=env,
    )
    assert proc.returncode == 0
    assert "restart verified pid=2222" in proc.stdout
    assert not marker.exists()
    assert not (state_dir / ".restart-attempt").exists()
    calls = (fake_sys / "calls.log").read_text(encoding="utf-8")
    assert "stop" in calls
    assert "systemd-run" in calls


def test_ensure_listener_marker_grace_throttle_verify_and_failure(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    fake_sys = tmp_path / "fakesys"
    fake_sys.mkdir()
    bin_dir = tmp_path / "bin"
    _write_fake_systemd(bin_dir, fake_sys)

    now = int(time.time())
    (fake_sys / "active").write_text("1", encoding="utf-8")
    (fake_sys / "pid").write_text("1111", encoding="utf-8")
    (state_dir / "listener.heartbeat").write_text(str(now), encoding="utf-8")
    marker = state_dir / "restart-request.json"

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "TG_STATE": str(state_dir),
        "FAKE_SYSTEMD_DIR": str(fake_sys),
        "TG_RESTART_GRACE_S": "5",
        "TG_RESTART_THROTTLE_S": "60",
        "TG_RESTART_VERIFY_S": "1",
    }

    # 1. Within 5s grace window -> does NOT force restart yet.
    marker.write_text(json.dumps({"requested_at": now}), encoding="utf-8")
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
    assert not (fake_sys / "calls.log").exists()

    # 2. Past grace, inside 60s throttle -> does NOT restart loop.
    marker.write_text(json.dumps({"requested_at": now - 10}), encoding="utf-8")
    (state_dir / ".restart-attempt").write_text(str(now - 5), encoding="utf-8")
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
    assert not (fake_sys / "calls.log").exists()

    # 3. Past grace & throttle, verify fails -> keeps marker, stamps attempt, exits 1.
    (state_dir / ".restart-attempt").unlink()
    fail_env = {**base_env, "FAKE_START_FAIL_VERIFY": "1"}
    p_fail = subprocess.run(  # noqa: S603
        ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env=fail_env,
    )
    assert p_fail.returncode == 1
    assert "restart NOT verified" in p_fail.stderr
    assert marker.exists()
    assert (state_dir / ".restart-attempt").exists()

    # 4. After throttle expires, verify succeeds -> clears marker & stamp, exits 0.
    (state_dir / ".restart-attempt").write_text(str(now - 120), encoding="utf-8")
    ok_env = {**base_env, "FAKE_NEXT_PID": "3333"}
    p_ok = subprocess.run(  # noqa: S603
        ["bash", str(ENSURE_SCRIPT)],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env=ok_env,
    )
    assert p_ok.returncode == 0
    assert "restart verified pid=3333" in p_ok.stdout
    assert not marker.exists()
    assert not (state_dir / ".restart-attempt").exists()
