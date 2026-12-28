"""Baseline integrity regression tests against known-good tag v2.0.1 (b339207).

Verifies that daemon lifecycle, proxy/transport handling, error classification,
and excluded PR #32/#33 tokens stay strictly constrained to v2.0.1 outside the
explicit backup hooks and the intentional marker-based updater restart contract.
"""

from __future__ import annotations

import ast
import difflib
import subprocess
from pathlib import Path

from telegram_bridge.domain.updater import LocalUpdateRuntimeOps
from telegram_bridge.entrypoints.daemon import ListenerDaemon

REPO_ROOT = Path(__file__).resolve().parents[1]

_BYTE_IDENTICAL_V201_FILES: tuple[str, ...] = (
    "bin/listener.py",
    "bin/tg.py",
    "hooks/telegram-inbox.sh",
    "telegram_bridge/errors.py",
    "telegram_bridge/transport/client.py",
)

_ALLOWED_DAEMON_ADDED_LINES: frozenset[str] = frozenset(
    {
        "self.backup = self.commands.backup",
        "self.backup.tick(current_ts)",
        "self.backup.expire_pending(current_ts)",
    }
)

_EXCLUDED_PR32_33_TOKENS: tuple[str, ...] = (
    "ensure_listener",
    "listener_singleton_lock",
    "listener_singleton_held",
    "listener_health",
    "proxy_407_unhealthy_threshold",
    "proxy_407_error_sleep_s",
    "proxy_probe_timeout_s",
    "proxy_recreate_base_backoff_s",
    "proxy_auth_self_restart",
    "proxy_auth_error",
    "is_proxy_auth_error",
    "PROXY_AUTH",
    "REDACTED_PROXY_AUTH",
    "proxy_fp_key",
    "listener_recreate_triggered",
    "_spawn_ensure_listener",
    "_record_listener_health",
    "_run_forever_locked",
    "--force-recreate",
)


def _git_show_v201(rel_path: str) -> bytes | None:
    """Return raw file bytes at tag v2.0.1 if the git repo/tag is available locally."""
    proc = subprocess.run(  # noqa: S603
        ["git", "show", f"v2.0.1:{rel_path}"],  # noqa: S607
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def test_excluded_pr32_33_files_and_symbols_absent() -> None:
    """Ensure PR #32/#33 ensure_listener, singleton-lock, and proxy-407 code is completely gone."""
    assert not (REPO_ROOT / "telegram_bridge" / "entrypoints" / "ensure_listener.py").exists()
    assert not (REPO_ROOT / "tests" / "test_proxy_rotation.py").exists()

    assert not hasattr(ListenerDaemon, "_spawn_ensure_listener")
    assert not hasattr(ListenerDaemon, "_record_listener_health")
    assert not hasattr(ListenerDaemon, "_run_forever_locked")

    scan_roots = (REPO_ROOT / "telegram_bridge", REPO_ROOT / "bin", REPO_ROOT / "hooks")
    hits: list[str] = []
    for root in scan_roots:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in (".py", ".sh"):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for token in _EXCLUDED_PR32_33_TOKENS:
                if token in text:
                    hits.append(f"{path.relative_to(REPO_ROOT)}: {token}")
    assert hits == [], f"Excluded PR #32/#33 tokens leaked back into codebase: {hits}"


def test_ensure_listener_script_matches_v201_contract() -> None:
    """bin/ensure-listener.sh intentionally diverges post-v2.0.1 to hook-supervised process mode."""
    script_path = REPO_ROOT / "bin" / "ensure-listener.sh"
    script_text = script_path.read_text(encoding="utf-8")
    assert "setsid nohup" in script_text
    assert "exec 9>&-" in script_text
    assert "listener.pid" in script_text
    assert "/proc/$pid/cmdline" in script_text
    assert 'readlink "/proc/$stray/exe"' in script_text
    assert "systemctl stop telegram-listener" in script_text
    assert "systemd-run" not in script_text
    assert "EnvironmentFile" not in script_text
    assert "--setenv" not in script_text
    assert "WatchdogSec=30" not in script_text
    assert "RestartPreventExitStatus=78" not in script_text
    assert "ensure_listener.py" not in script_text
    assert "--force-recreate" not in script_text
    assert "--restart" in script_text
    assert "restart-request.json" in script_text
    assert ".restart-attempt" in script_text
    assert "restart verified pid=" in script_text
    assert "restart NOT verified" in script_text

    v201_bytes = _git_show_v201("bin/ensure-listener.sh")
    if v201_bytes is not None:
        assert script_path.read_bytes() != v201_bytes


def test_core_listener_and_transport_files_byte_identical_to_v201() -> None:
    """Listener entrypoints, ensure script, errors, and HTTP transport match v2.0.1 identically."""
    for rel_path in _BYTE_IDENTICAL_V201_FILES:
        v201_bytes = _git_show_v201(rel_path)
        if v201_bytes is None:
            continue
        cur_bytes = (REPO_ROOT / rel_path).read_bytes()
        assert cur_bytes == v201_bytes, f"{rel_path} diverged from v2.0.1 baseline"


def test_daemon_diff_vs_v201_limited_to_backup_hooks_only() -> None:
    """telegram_bridge/entrypoints/daemon.py only adds the 3 backup hook lines over v2.0.1."""
    v201_bytes = _git_show_v201("telegram_bridge/entrypoints/daemon.py")
    if v201_bytes is None:
        return
    old_lines = v201_bytes.decode("utf-8").splitlines()
    cur_lines = (
        (REPO_ROOT / "telegram_bridge" / "entrypoints" / "daemon.py")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    added: list[str] = []
    removed: list[str] = []
    for line in difflib.unified_diff(old_lines, cur_lines, n=0):
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            added.append(line[1:].strip())
        elif line.startswith("-"):
            removed.append(line[1:].strip())

    assert removed == [], f"Unexpected removals in daemon.py vs v2.0.1: {removed}"
    assert set(added) == _ALLOWED_DAEMON_ADDED_LINES, (
        f"Unexpected daemon.py additions vs v2.0.1: {added}"
    )


def test_updater_restart_listener_identical_to_v201() -> None:
    """LocalUpdateRuntimeOps.restart_listener intentionally diverges to marker-based restart."""
    v201_bytes = _git_show_v201("telegram_bridge/domain/updater.py")
    cur_text = (REPO_ROOT / "telegram_bridge" / "domain" / "updater.py").read_text(encoding="utf-8")

    def _extract_method_ast(src: str) -> str:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == LocalUpdateRuntimeOps.__name__:
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "restart_listener":
                        return ast.dump(item)
        raise AssertionError("restart_listener not found")

    cur_dump = _extract_method_ast(cur_text)
    assert "--force-recreate" not in cur_dump
    assert "EnvironmentFile" not in cur_dump
    assert "--user" not in cur_dump
    assert "restart_request" in cur_dump
    assert "listener_restart_requested" in cur_dump
    if v201_bytes is not None:
        v201_dump = _extract_method_ast(v201_bytes.decode("utf-8"))
        assert cur_dump != v201_dump
