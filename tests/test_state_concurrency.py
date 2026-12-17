"""Tests for atomic locked state, concurrent thread safety, corruption recovery, and rotation."""

from __future__ import annotations

import gzip
import os
import threading
import time
from pathlib import Path

from telegram_bridge.config import BridgeConfig
from telegram_bridge.state.store import StateStore


def test_concurrent_locked_json_updates_zero_lost_updates(tmp_path: Path) -> None:
    store = StateStore(BridgeConfig(state_dir=tmp_path / "state"))
    target = store.paths.state_dir / "counter.json"
    errors: list[Exception] = []

    def worker() -> None:
        try:
            for _ in range(25):
                store.update_dict(target, lambda cur: {"n": int(cur.get("n", 0)) + 1})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert store.read_dict(target)["n"] == 200


def test_corrupted_json_and_jsonl_recovery(tmp_path: Path) -> None:
    store = StateStore(BridgeConfig(state_dir=tmp_path / "state"))
    store.ensure_dir()

    # Corrupted JSON file quarantined and recovered with default
    store.paths.settings.write_text("{truncated json", encoding="utf-8")
    merged = store.get_settings()
    assert merged["length"] == "normal"
    corrupt_files = list(store.paths.state_dir.glob("settings.json.corrupt.*"))
    assert len(corrupt_files) == 1

    # Corrupted JSONL line skipped cleanly
    store.paths.history.write_text(
        '{"role":"user","text":"ok1"}\n{broken\n{"role":"assistant","text":"ok2"}\n',
        encoding="utf-8",
    )
    rows = store.read_jsonl(store.paths.history)
    assert len(rows) == 2
    assert rows[0]["text"] == "ok1"
    assert rows[1]["text"] == "ok2"


def test_locked_log_rotation_with_gzip_and_expiry_pruning(tmp_path: Path) -> None:
    store = StateStore(BridgeConfig(state_dir=tmp_path / "state"))
    store.ensure_dir()

    # Write 150 lines and rotate with cap=100 (1.2x hysteresis = 120)
    records = [{"idx": i} for i in range(150)]
    store.append_jsonl_locked(store.paths.history, records)
    trimmed = store.rotate_jsonl(store.paths.history, cap=100, gzip_archive=True)
    assert trimmed == 50
    remaining = store.read_jsonl(store.paths.history)
    assert len(remaining) == 100
    assert remaining[0]["idx"] == 50

    gz_path = Path(f"{store.paths.history}.old.gz")
    assert gz_path.exists()
    with gzip.open(gz_path, "rt", encoding="utf-8") as gz:
        archived_lines = gz.readlines()
    assert len(archived_lines) == 50

    # Expired exports & stale pending pruned by rotate_all
    store.paths.exports_dir.mkdir(parents=True, exist_ok=True)
    old_export = store.paths.exports_dir / "chat-old.html"
    old_export.write_text("old", encoding="utf-8")
    old_ts = time.time() - 10 * 86400
    os.utime(old_export, (old_ts, old_ts))

    store.record_pending(["111111111:1"], now=time.time() - 7200)
    store.record_pending(["111111111:2"], now=time.time())
    store.rotate_all()

    assert not old_export.exists()
    pending = store.read_pending()
    assert "111111111:1" not in pending
    assert "111111111:2" in pending
