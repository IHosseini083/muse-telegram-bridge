"""Dedicated regression tests for Phase 3 profiled optimizations.

Each test locks in functional equivalence and verifies the measured optimization
invariant without altering any user-facing behavior.
"""

from __future__ import annotations

import os
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.updater import GitHubReleaseProvider
from telegram_bridge.state.locking import ensure_private_dir, file_lock
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore, _clone_json
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID


def _make_cfg(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=tmp_path / "home",
        sync_bg=True,
    )


def test_clone_json_deep_isolation_and_fidelity() -> None:
    """_clone_json produces deep, independent copies for nested JSON values."""
    src: dict[str, Any] = {
        "a": 1,
        "b": True,
        "c": None,
        "d": 3.5,
        "e": "hello",
        "nested": {"k": [1, {"x": "y"}, [2, 3]]},
    }
    cloned = _clone_json(src)
    assert cloned == src
    assert cloned is not src
    assert cloned["nested"] is not src["nested"]
    assert cloned["nested"]["k"] is not src["nested"]["k"]
    assert cloned["nested"]["k"][1] is not src["nested"]["k"][1]

    cloned["nested"]["k"][1]["x"] = "mutated"
    cloned["nested"]["k"][2].append(99)
    assert src["nested"]["k"][1]["x"] == "y"
    assert src["nested"]["k"][2] == [2, 3]


def test_get_settings_merged_cache_hits_invalidation_and_external_edit(tmp_path: Path) -> None:
    """StateStore.get_settings caches merged settings and detects internal/external mutations."""
    cfg = _make_cfg(tmp_path)
    store = StateStore(cfg)
    store.update_settings({"language": "en", "stream": False})

    read_calls = 0
    orig_read_dict = store.read_dict

    def _counted_read(path: Path) -> dict[str, Any]:
        nonlocal read_calls
        if path == store.paths.settings:
            read_calls += 1
        return orig_read_dict(path)

    store.read_dict = _counted_read  # type: ignore[method-assign]

    # First read populates merged settings cache; subsequent reads serve from cache.
    s1 = store.get_settings()
    assert read_calls == 1
    assert s1["language"] == "en"
    assert s1["stream"] is False

    # Mutating returned copy MUST NOT pollute cache.
    s1["language"] = "MUTATED"
    s1["backup"]["keep_n"] = 999

    s2 = store.get_settings()
    assert read_calls == 1  # served directly from stat-validated merged cache
    assert s2["language"] == "en"
    assert s2["backup"]["keep_n"] != 999

    # Internal update invalidates cache immediately.
    store.update_settings({"language": "fa"})
    s3 = store.get_settings()
    assert s3["language"] == "fa"
    assert read_calls == 2

    # External out-of-process write via a second StateStore invalidates via (ino, mtime_ns, size).
    other_store = StateStore(cfg)
    other_store.update_settings({"length": "detailed"})
    s4 = store.get_settings()
    assert s4["length"] == "detailed"
    assert read_calls == 3


def test_locking_preserves_private_modes_and_reentrancy(tmp_path: Path) -> None:
    """Optimized locking preserves 0700/0600 repair and reentrant acquisition."""
    d = tmp_path / "priv_dir"
    ensure_private_dir(d)
    if os.name == "posix":
        assert (d.stat().st_mode & 0o777) == 0o700
        # Drift directory mode and confirm ensure_private_dir restores 0700.
        os.chmod(d, 0o755)  # noqa: S103
        ensure_private_dir(d)
        assert (d.stat().st_mode & 0o777) == 0o700

    lock_path = d / "sample.lock"
    with file_lock(lock_path), file_lock(lock_path):
        assert lock_path.exists()
    if os.name == "posix":
        assert (lock_path.stat().st_mode & 0o777) == 0o600
        os.chmod(lock_path, 0o644)
        with file_lock(lock_path):
            assert (lock_path.stat().st_mode & 0o777) == 0o600


def test_heartbeat_coalesces_live_active_burst_and_persists_transitions(
    tmp_path: Path,
) -> None:
    """Rapid live active-lease bursts coalesce disk writes while transitions persist immediately."""
    cfg = _make_cfg(tmp_path)
    store = StateStore(cfg)
    now_box = [1766746800.0]
    mono_box = [100.0]
    hb = HeartbeatService(
        cfg,
        store,
        clock_fn=lambda: now_box[0],
        mono_fn=lambda: mono_box[0],
    )

    writes = 0
    orig_write = store.atomic_write_text

    def _counted_write(path: Path, content: str, *, fsync: bool = True) -> None:
        nonlocal writes
        if path == store.paths.heartbeat:
            writes += 1
        orig_write(path, content, fsync=fsync)

    store.atomic_write_text = _counted_write  # type: ignore[method-assign]

    # 1. Initial owner interaction writes immediately.
    hb.record_owner_interaction()
    assert writes == 1

    # 2. Rapid burst within <5s coalesces (zero additional fsync writes).
    now_box[0] += 1.0
    mono_box[0] += 1.0
    hb.record_owner_interaction()
    now_box[0] += 1.0
    mono_box[0] += 1.0
    hb.record_owner_interaction()
    assert writes == 1

    # 3. After >=5s, interaction persists immediately.
    now_box[0] += 6.0
    mono_box[0] += 6.0
    hb.record_owner_interaction()
    assert writes == 2

    # 4. Explicit timestamp always persists deterministically (no coalescing).
    hb.record_owner_interaction(now_utc=now_box[0] + 0.5, now_mono=mono_box[0] + 0.5)
    assert writes == 3

    # 5. State transition (e.g. dormant -> active) persists immediately even within <1s.
    store.update_dict(store.paths.heartbeat, lambda cur: {**cur, "dormant": True})
    writes_before = writes
    now_box[0] += 0.6
    mono_box[0] += 0.6
    hb.record_owner_interaction()
    assert writes == writes_before + 1
    assert store.read_dict(store.paths.heartbeat).get("dormant") is False


def test_metrics_snapshot_non_flushing_merges_pending_and_default_flushes(
    tmp_path: Path,
) -> None:
    """snapshot(flush=False) merges buffered deltas with zero disk writes; default still flushes."""
    cfg = _make_cfg(tmp_path)
    store = StateStore(cfg)
    writes = 0
    orig_write = store.atomic_write_text

    def _counted_write(path: Path, content: str, *, fsync: bool = True) -> None:
        nonlocal writes
        if path == store.paths.metrics:
            writes += 1
        orig_write(path, content, fsync=fsync)

    store.atomic_write_text = _counted_write  # type: ignore[method-assign]

    metrics = MetricsStore(store, flush_batch_size=50, flush_interval_s=300.0, mono_fn=lambda: 10.0)
    metrics.inc("updates_received", 3)
    metrics.inc_labeled("api_errors", "rate_limit", 2)
    metrics.observe("wake_latency_s", 1.5)
    assert writes == 0

    live = metrics.snapshot(flush=False)
    assert writes == 0
    assert live["counters"]["updates_received"] == 3
    assert live["labeled"]["api_errors"]["rate_limit"] == 2
    assert live["latencies"]["wake_latency_s"]["count"] == 1

    flushed = metrics.snapshot()
    assert writes == 1
    assert flushed["counters"]["updates_received"] == 3
    assert flushed["labeled"]["api_errors"]["rate_limit"] == 2


def test_github_release_provider_lazy_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHubReleaseProvider defers SSL/opener construction until first access."""
    build_calls = 0
    real_build = urllib.request.build_opener

    def _counted_build(*handlers: Any) -> Any:
        nonlocal build_calls
        build_calls += 1
        return real_build(*handlers)

    monkeypatch.setattr(urllib.request, "build_opener", _counted_build)
    prov = GitHubReleaseProvider()
    assert build_calls == 0

    # Accessing _opener initializes it once and caches it.
    op1 = prov._opener
    op2 = prov._opener
    assert op1 is op2
    assert build_calls == 1
