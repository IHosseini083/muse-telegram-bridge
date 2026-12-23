"""Phase 4A regression tests: skip unchanged writes, profile-sync gate, caching, batching,
log/metrics hygiene, in-process draft limiter, tail reads, HTTP keep-alive, deferred startup."""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.domain.streaming import DraftRateLimiter
from telegram_bridge.errors import CircuitBreaker, FutureSchemaError, SecurityError
from telegram_bridge.logging_utils import RepeatedEventAggregator
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.transport.client import (
    DynamicCredentialProvider,
    TelegramClient,
    _HTTPSConnectionPool,
)
from tests.conftest import BridgeEnv


class _FakeCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "99999:FAKE_SURROGATE_VALUE"

    def read_json_response(self, response: Any) -> dict[str, Any]:
        return dict(json.loads(response.read().decode("utf-8")))


class _FakeHTTPResponse:
    def __init__(
        self,
        status: int,
        body: bytes,
        reason: str = "OK",
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self._body = body
        self._headers = headers or []

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers)

    def read(self) -> bytes:
        return self._body


class _FakeHTTPSConn:
    def __init__(
        self,
        responses: list[_FakeHTTPResponse | BaseException],
        *,
        host: str = "api.telegram.org",
        port: int = 443,
        timeout: float = 40.0,
        context: Any = None,
    ) -> None:
        _ = (host, port, context)
        self._responses = responses
        self.timeout = timeout
        self.sock: Any = None
        self.closed = False
        self.requests: list[tuple[str, str]] = []

    def request(
        self, method: str, target: str, body: bytes | None = None, headers: Any = None
    ) -> None:
        _ = (body, headers)
        self.requests.append((method, target))
        if self._responses and isinstance(self._responses[0], BaseException):
            raise self._responses.pop(0)

    def getresponse(self) -> _FakeHTTPResponse:
        assert self._responses, "unexpected extra HTTP request"
        nxt = self._responses.pop(0)
        assert isinstance(nxt, _FakeHTTPResponse)
        return nxt

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Item 1: skip unchanged writes & zero-fsync heartbeats
# ---------------------------------------------------------------------------


def test_skip_unchanged_writes_and_zero_fsync_heartbeat(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    target = store.paths.settings
    store.update_dict(target, lambda _cur: {"length": "normal"})

    written_paths: list[str] = []
    writes = 0
    orig_write = store.atomic_write_text

    def _spy_write(path: Path, content: str, *, fsync: bool = True) -> None:
        nonlocal writes
        writes += 1
        written_paths.append(path.name)
        orig_write(path, content, fsync=fsync)

    monkeypatch.setattr(store, "atomic_write_text", _spy_write)

    # Identical update skips write completely.
    store.update_dict(target, lambda cur: dict(cur))
    assert writes == 0

    # First idle health_tick may record initial presence transition + heartbeat,
    # never approvals.json or modes.json.
    t0 = time.time()
    bridge_env.daemon.approvals.expire_and_list(now=t0)
    bridge_env.daemon.commands.expire_mode_prompts(now=t0)
    bridge_env.daemon.health_tick(now=t0)
    assert "approvals.json" not in written_paths
    assert "modes.json" not in written_paths

    # Steady-state second idle health_tick performs 0 JSON state writes.
    written_paths.clear()
    writes = 0
    bridge_env.daemon.health_tick(now=t0 + 1.0)
    assert [p for p in written_paths if p.endswith(".json")] == []

    # touch_heartbeat performs 0 os.fsync calls and uses os.utime on same-second touch.
    fsync_calls = 0
    orig_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    hb_path = store.paths.loop_heartbeat
    store.touch_heartbeat(hb_path)
    store.touch_heartbeat(hb_path)
    assert fsync_calls == 0


# ---------------------------------------------------------------------------
# Item 2: profile-sync hash + TTL gate
# ---------------------------------------------------------------------------


def test_profile_sync_hash_and_ttl_gate(bridge_env: BridgeEnv) -> None:
    daemon = bridge_env.daemon
    transport = bridge_env.transport
    t0 = 1_760_000_000.0

    transport.clear()
    assert daemon.sync_profile_on_startup(now=t0) is True
    assert any(m == "setMyCommands" for m, _ in transport.calls)
    assert not any(m == "getMyCommands" for m, _ in transport.calls)

    # Second startup within 24h with unchanged hash makes 0 API calls.
    transport.clear()
    assert daemon.sync_profile_on_startup(now=t0 + 60.0) is True
    assert transport.calls == []

    # After TTL expires (>24h), re-syncs once.
    transport.clear()
    assert (
        daemon.sync_profile_on_startup(now=t0 + bridge_env.config.timing.profile_sync_ttl_s + 1.0)
        is True
    )
    assert any(m == "setMyCommands" for m, _ in transport.calls)

    # Hash change triggers re-sync immediately.
    bridge_env.store.update_dict(
        bridge_env.store.paths.profile_sync,
        lambda cur: {**cur, "hash": "stale-hash"},
    )
    transport.clear()
    assert (
        daemon.sync_profile_on_startup(now=t0 + bridge_env.config.timing.profile_sync_ttl_s + 5.0)
        is True
    )
    assert any(m == "setMyCommands" for m, _ in transport.calls)

    # Explicit verify=True still performs getMyCommands reads.
    transport.clear()
    res = bridge_env.gateway.set_profile(verify=True)
    assert res["ok"] is True
    assert {p.get("language_code") for m, p in transport.calls if m == "getMyCommands"} == {
        "fa",
        "en",
        None,
    }


# ---------------------------------------------------------------------------
# Item 3: (ino, mtime_ns, size) read cache & idle thinker early exit
# ---------------------------------------------------------------------------


def test_store_mtime_cache_isolation_invalidation_and_idle_thinker(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    store.update_settings({"length": "short"})

    lock_hits = 0
    import telegram_bridge.state.store as store_mod

    orig_lock = store_mod.file_lock

    def _spy_lock(lock_path: Path) -> Any:
        nonlocal lock_hits
        lock_hits += 1
        return orig_lock(lock_path)

    monkeypatch.setattr(store_mod, "file_lock", _spy_lock)

    s1 = store.get_settings()
    assert s1["length"] == "short"
    # Mutating caller copy must NOT poison the cache.
    s1["length"] = "mutated"
    s2 = store.get_settings()
    assert s2["length"] == "short"
    assert lock_hits == 0

    # Own write invalidates cache immediately.
    store.update_settings({"length": "long"})
    assert store.get_settings()["length"] == "long"

    # External replacement (new inode via atomic replace) invalidates cache.
    raw = json.dumps({"_schema_version": 1, "data": {"length": "normal"}})
    tmp = store.paths.settings.with_suffix(".ext_tmp")
    tmp.write_text(raw, encoding="utf-8")
    os.replace(tmp, store.paths.settings)
    assert store.get_settings()["length"] == "normal"

    # Idle thinking.tick() exits early without calling read_last_send or inbox_key_set.
    store.update_dict(store.paths.thinking, lambda _cur: {})
    monkeypatch.setattr(
        store, "read_last_send", lambda: pytest.fail("idle tick must not read last_send")
    )
    monkeypatch.setattr(
        store, "inbox_key_set", lambda: pytest.fail("idle tick must not call inbox_key_set")
    )
    bridge_env.daemon.thinking.tick(now=time.time())


# ---------------------------------------------------------------------------
# Item 4: batched processed updates, feedback coalescing, typing gate
# ---------------------------------------------------------------------------


def test_batch_processed_updates_and_feedback_coalescing(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = bridge_env.daemon
    store = bridge_env.store
    owner = bridge_env.config.owner_id
    transport = bridge_env.transport

    # Multi-update batch calls mark_updates_processed once (not N separate writes).
    mark_calls: list[list[int]] = []
    orig_mark = store.mark_updates_processed

    def _spy_mark(uids: Any, now: float | None = None) -> int:
        mark_calls.append(list(uids))
        return orig_mark(uids, now=now)

    monkeypatch.setattr(store, "mark_updates_processed", _spy_mark)
    batch = [
        {
            "update_id": 500 + i,
            "message": {
                "message_id": 500 + i,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "text": f"batch msg {i}",
            },
        }
        for i in range(4)
    ]
    daemon._process_updates(batch, current_offset=0)
    assert len(mark_calls) == 1
    assert mark_calls[0] == [500, 501, 502, 503]

    # Normal verbosity: bubble is primary -> 0 setMessageReaction and 0 sendChatAction.
    store.update_settings({"status_verbosity": "normal"})
    transport.clear()
    daemon.router._send_feedback_item({"chat_id": owner, "message_id": 601}, "en")
    methods_normal = [m for m, _ in transport.calls]
    assert "sendMessage" in methods_normal
    assert "setMessageReaction" not in methods_normal
    assert "sendChatAction" not in methods_normal

    # health_tick skips sendChatAction('typing') while a visible bubble is active.
    store.record_pending([f"{owner}:601"], now=time.time())
    transport.clear()
    daemon.health_tick(now=time.time() + 1.0)
    assert not any(m == "sendChatAction" for m, _ in transport.calls)

    # Quiet verbosity: no bubble -> emits reaction receipt + typing.
    store.update_settings({"status_verbosity": "quiet"})
    transport.clear()
    daemon.router._send_feedback_item({"chat_id": owner, "message_id": 602}, "en")
    methods_quiet = [m for m, _ in transport.calls]
    assert "setMessageReaction" in methods_quiet
    assert "sendChatAction" in methods_quiet


# ---------------------------------------------------------------------------
# Item 5: api_error aggregation, circuit_rejected DEBUG, metrics since_ts/requeue
# ---------------------------------------------------------------------------


def test_error_aggregation_circuit_rejected_debug_and_metrics_requeue(
    bridge_env: BridgeEnv,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agg = RepeatedEventAggregator(window_s=60.0)
    emit1, sum1 = agg.record(
        ("sendMessage", "telegram_5xx", 500), fields={"method": "sendMessage"}, now=100.0
    )
    assert emit1 is True and sum1 is None
    for step in (105.0, 110.0, 120.0):
        emit_r, sum_r = agg.record(
            ("sendMessage", "telegram_5xx", 500), fields={"method": "sendMessage"}, now=step
        )
        assert emit_r is False and sum_r is None
    emit_w, sum_w = agg.record(
        ("sendMessage", "telegram_5xx", 500), fields={"method": "sendMessage"}, now=161.0
    )
    assert emit_w is False and sum_w is not None
    assert sum_w["suppressed_count"] == 4
    assert sum_w["first_ts"] == 105.0
    assert sum_w["last_ts"] == 161.0

    # Recovery flushes suppressed repeats.
    agg.record(("sendMessage", "telegram_5xx", 500), fields={"method": "sendMessage"}, now=170.0)
    recovered = agg.clear_prefix("sendMessage")
    assert len(recovered) == 1 and recovered[0]["suppressed_count"] == 1

    # Circuit breaker rejection logs circuit_rejected at DEBUG (not api_error at WARNING).
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=60.0)
    breaker.record_failure()
    client = TelegramClient(bridge_env.config, bridge_env.store, _FakeCreds(), breaker=breaker)
    with caplog.at_level(logging.DEBUG, logger="telegram_bridge.transport"):
        res = client.call("sendMessage", {"chat_id": bridge_env.config.owner_id, "text": "blocked"})
    assert res["ok"] is False
    assert any(r.msg == "circuit_rejected" and r.levelno == logging.DEBUG for r in caplog.records)
    assert not any(r.msg == "api_error" for r in caplog.records)

    # MetricsStore persists since_ts and requeues pending increments on flush failure.
    metrics = MetricsStore(bridge_env.store, flush_batch_size=100, flush_interval_s=9999.0)
    metrics.inc("updates_total", 3)
    metrics.inc_labeled("api_errors", "rate_limit", 2)
    metrics.observe("reply_ms", 42.5)

    orig_update = bridge_env.store.update_dict

    def _fail_once(*_a: Any, **_k: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(bridge_env.store, "update_dict", _fail_once)
    assert metrics.flush() is False

    monkeypatch.setattr(bridge_env.store, "update_dict", orig_update)
    assert metrics.flush() is True
    snap = metrics.snapshot()
    assert snap["since_ts"] > 0.0
    assert snap["counters"]["updates_total"] == 3
    assert snap["labeled"]["api_errors"]["rate_limit"] == 2
    assert snap["latencies"]["reply_ms"]["count"] == 1


# ---------------------------------------------------------------------------
# Item 6: DraftRateLimiter in-process + tighter typewriter cap
# ---------------------------------------------------------------------------


def test_draft_rate_limiter_in_process_and_429_persisted(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    limiter = DraftRateLimiter(store, min_interval_s=0.5)
    writes = 0
    orig_update = store.update_dict

    def _spy_update(path: Path, updater: Any) -> Any:
        nonlocal writes
        if path == store.paths.draft_rate:
            writes += 1
        return orig_update(path, updater)

    monkeypatch.setattr(store, "update_dict", _spy_update)

    owner = bridge_env.config.owner_id
    assert limiter.try_acquire(owner, now=100.0) is True
    assert limiter.try_acquire(owner, now=100.2) is False
    assert limiter.try_acquire(owner, now=100.6) is True
    assert writes == 0

    # 429 cooldown IS persisted and respected by a fresh instance.
    limiter.record_retry_after(owner, 10.0, now=100.6)
    assert writes == 1
    fresh_limiter = DraftRateLimiter(store, min_interval_s=0.5)
    assert fresh_limiter.try_acquire(owner, now=105.0) is False
    assert fresh_limiter.try_acquire(owner, now=111.0) is True
    assert bridge_env.config.timing.typewriter_max_total_s <= 1.1


# ---------------------------------------------------------------------------
# Item 7: EOF tail reads & single inbox_key_set per thinker tick
# ---------------------------------------------------------------------------


def test_tail_read_jsonl_and_single_inbox_key_set_per_tick(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = tmp_path / "big.jsonl"
    lines = [json.dumps({"i": i, "pad": "x" * 60}) for i in range(2000)]
    lines.insert(1998, "{corrupt json line")
    big.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Verify read_jsonl(limit=5) returns exact last 5 valid dicts without reading from byte 0.
    seeks: list[tuple[int, int]] = []
    orig_open = open

    class _TrackedFile:
        def __init__(self, fh: Any) -> None:
            self._fh = fh

        def __enter__(self) -> _TrackedFile:
            self._fh.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._fh.__exit__(*args)

        def seek(self, offset: int, whence: int = 0) -> int:
            seeks.append((offset, whence))
            return int(self._fh.seek(offset, whence))

        def __getattr__(self, name: str) -> Any:
            return getattr(self._fh, name)

    monkeypatch.setattr(
        "telegram_bridge.state.store.open",
        lambda p, mode="r", *a, **kw: (
            _TrackedFile(orig_open(p, mode, *a, **kw))
            if Path(p) == big and mode == "rb"
            else orig_open(p, mode, *a, **kw)
        ),
        raising=False,
    )
    tail = bridge_env.store.read_jsonl(big, limit=5)
    assert [row["i"] for row in tail] == [1995, 1996, 1997, 1998, 1999]
    assert any(whence == os.SEEK_END for _off, whence in seeks)
    assert not any(off == 0 and whence == os.SEEK_SET for off, whence in seeks)

    # thinking.tick() with 5 active tasks computes inbox_key_set() exactly once.
    owner = bridge_env.config.owner_id
    now = time.time()
    bridge_env.store.update_dict(
        bridge_env.store.paths.thinking,
        lambda _cur: {
            f"{owner}:{700 + i}": {
                "chat_id": owner,
                "mode": "bubble",
                "bubble_id": 800 + i,
                "start": now - 30.0,
                "last_edit": 0.0,
                "done": False,
                "lang": "en",
                "phases": [
                    {
                        "kind": "queued",
                        "text": "Queued",
                        "tool": "",
                        "progress": None,
                        "ts": now - 30.0,
                    }
                ],
            }
            for i in range(5)
        },
    )
    key_set_calls = 0
    orig_kset = bridge_env.store.inbox_key_set

    def _spy_kset() -> set[str]:
        nonlocal key_set_calls
        key_set_calls += 1
        return orig_kset()

    monkeypatch.setattr(bridge_env.store, "inbox_key_set", _spy_kset)
    bridge_env.daemon.thinking.tick(now=now)
    assert key_set_calls == 1


# ---------------------------------------------------------------------------
# Item 8: HTTPS keep-alive pool, redirect refusal, dedicated getUpdates, cred TTL
# ---------------------------------------------------------------------------


def test_http_keep_alive_pool_redirect_refusal_and_cred_ttl() -> None:
    created: list[_FakeHTTPSConn] = []
    scripted: list[list[_FakeHTTPResponse | BaseException]] = [
        [
            _FakeHTTPResponse(200, b'{"ok":true}'),
            http.client.RemoteDisconnected("stale"),
        ],
        [
            _FakeHTTPResponse(200, b'{"ok":true}'),
            _FakeHTTPResponse(
                302, b"", reason="Found", headers=[("Location", "https://evil.invalid")]
            ),
        ],
        [_FakeHTTPResponse(200, b'{"ok":true}')],
    ]

    def _factory(host: str, *, port: int, timeout: float, context: Any) -> Any:
        conn = _FakeHTTPSConn(
            scripted.pop(0), host=host, port=port, timeout=timeout, context=context
        )
        created.append(conn)
        return conn

    pool = _HTTPSConnectionPool(connection_factory=_factory)
    url = "https://api.telegram.org/bot99999:FAKE/sendMessage"

    # First call creates conn 0; stale disconnect on reuse retries on conn 1 cleanly.
    st1, _, _, _ = pool.request_raw(url, method="POST", body=b"{}", headers={}, timeout=5.0)
    assert st1 == 200 and len(created) == 1
    st2, _, _, _ = pool.request_raw(url, method="POST", body=b"{}", headers={}, timeout=5.0)
    assert st2 == 200 and len(created) == 2

    # Dedicated getUpdates connection does not steal pooled conn 1.
    st_poll, _, _, _ = pool.request_raw(
        "https://api.telegram.org/bot99999:FAKE/getUpdates",
        method="POST",
        body=b"{}",
        headers={},
        timeout=65.0,
        dedicated=True,
    )
    assert st_poll == 200 and len(created) == 3

    # 3xx redirect is strictly refused.
    with pytest.raises(SecurityError):
        pool.request_raw(url, method="POST", body=b"{}", headers={}, timeout=5.0)
    pool.close()
    assert all(c.closed for c in created)

    # DynamicCredentialProvider caches surrogate within TTL and refreshes after invalidate().
    mono_val = [10.0]
    fetch_count = [0]

    class _FakeMod:
        def dynamic_credential_entry(self, _cid: str) -> dict[str, str]:
            fetch_count[0] += 1
            return {"surrogate": f"99999:SURROGATE_{fetch_count[0]}"}

    prov = DynamicCredentialProvider(surrogate_ttl_s=30.0, mono_fn=lambda: mono_val[0])
    prov._module = _FakeMod()
    assert prov.get_surrogate("custom.telegram-bot") == "99999:SURROGATE_1"
    mono_val[0] = 20.0
    assert prov.get_surrogate("custom.telegram-bot") == "99999:SURROGATE_1"
    assert fetch_count[0] == 1
    prov.invalidate("custom.telegram-bot")
    assert prov.get_surrogate("custom.telegram-bot") == "99999:SURROGATE_2"
    assert fetch_count[0] == 2


# ---------------------------------------------------------------------------
# Item 9: deferred startup tasks after first poll_once & lazy FutureSchemaError
# ---------------------------------------------------------------------------


def test_startup_tasks_run_after_first_poll_and_future_schema_fails_lazily(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = bridge_env.daemon
    order: list[str] = []

    def _poll(**_kw: Any) -> tuple[bool, float | None]:
        order.append("poll_once")
        daemon.request_stop()
        return False, 0.0

    monkeypatch.setattr(daemon, "poll_once", _poll)
    monkeypatch.setattr(daemon, "_health_loop", lambda: None)
    monkeypatch.setattr(daemon, "_thinker_loop", lambda: None)
    monkeypatch.setattr(
        daemon.store,
        "cleanup_stale_state_files",
        lambda **_kw: (order.append("cleanup"), (0, 0))[1],
    )
    monkeypatch.setattr(
        daemon.thinking,
        "reconcile_on_startup",
        lambda **_kw: (order.append("reconcile"), 0)[1],
    )
    monkeypatch.setattr(
        daemon,
        "sync_profile_on_startup",
        lambda **_kw: (order.append("profile_sync"), True)[1],
    )

    daemon.run_forever()
    assert order[0] == "poll_once"
    assert "cleanup" in order and "reconcile" in order and "profile_sync" in order

    # Lazy FutureSchemaError still fails closed when the file is actually read.
    bridge_env.store.paths.settings.write_text(
        json.dumps({"_schema_version": 999, "data": {}}), encoding="utf-8"
    )
    bridge_env.store.invalidate_cache(bridge_env.store.paths.settings)
    with pytest.raises(FutureSchemaError):
        bridge_env.store.get_settings()
