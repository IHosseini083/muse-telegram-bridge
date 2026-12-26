"""Local-only batched counters and rolling latency/duration metrics in `metrics.json`."""

from __future__ import annotations

import contextlib
import math
import threading
import time
from collections.abc import Callable
from typing import Any

from telegram_bridge.models import LatencyStats, MetricsSnapshot
from telegram_bridge.state.store import StateStore

_MAX_SAMPLES = 50
_DEFAULT_FLUSH_BATCH_SIZE = 20
_DEFAULT_FLUSH_INTERVAL_S = 2.0


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return default
        return int(value)
    return default


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    return None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (len(sorted_vals) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


class MetricsStore:
    """Thread- and process-safe batched local metrics persisted in `state/metrics.json`."""

    def __init__(
        self,
        store: StateStore,
        *,
        flush_batch_size: int = _DEFAULT_FLUSH_BATCH_SIZE,
        flush_interval_s: float = _DEFAULT_FLUSH_INTERVAL_S,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self._flush_batch_size = max(1, int(flush_batch_size))
        self._flush_interval_s = max(0.0, float(flush_interval_s))
        self._mono = mono_fn
        self._lock = threading.Lock()
        self._pending_counters: dict[str, int] = {}
        self._pending_labeled: dict[str, dict[str, int]] = {}
        self._pending_samples: dict[str, list[float]] = {}
        self._pending_ops = 0
        self._last_flush = float(self._mono())

    def _should_auto_flush_locked(self) -> bool:
        return self._pending_ops >= self._flush_batch_size or (
            self._pending_ops > 0
            and (float(self._mono()) - self._last_flush) >= self._flush_interval_s
        )

    def inc(self, counter: str, amount: int = 1) -> None:
        """Buffer a scalar counter increment and flush periodically or at batch threshold."""
        if amount == 0 or not counter:
            return
        should_flush = False
        with self._lock:
            self._pending_counters[counter] = self._pending_counters.get(counter, 0) + int(amount)
            self._pending_ops += 1
            should_flush = self._should_auto_flush_locked()
        if should_flush:
            self.flush()

    def inc_labeled(self, group: str, label: str, amount: int = 1) -> None:
        """Buffer a labeled counter increment (`api_errors['rate_limit']`)."""
        if amount == 0 or not group or not label:
            return
        should_flush = False
        with self._lock:
            bucket = self._pending_labeled.setdefault(group, {})
            bucket[label] = bucket.get(label, 0) + int(amount)
            self._pending_ops += 1
            should_flush = self._should_auto_flush_locked()
        if should_flush:
            self.flush()

    def observe(self, metric: str, value: float) -> None:
        """Buffer a bounded rolling sample for latency/duration summary computation."""
        num = _safe_float(value)
        if num is None or not metric:
            return
        val = max(0.0, num)
        should_flush = False
        with self._lock:
            series = self._pending_samples.setdefault(metric, [])
            series.append(round(val, 2))
            if len(series) > _MAX_SAMPLES:
                del series[:-_MAX_SAMPLES]
            self._pending_ops += 1
            should_flush = self._should_auto_flush_locked()
        if should_flush:
            self.flush()

    def flush(self) -> bool:
        """Flush buffered increments/samples in a single atomic locked read-modify-write."""
        with self._lock:
            if not (self._pending_counters or self._pending_labeled or self._pending_samples):
                return False
            d_counters = self._pending_counters
            d_labeled = self._pending_labeled
            d_samples = self._pending_samples
            self._pending_counters = {}
            self._pending_labeled = {}
            self._pending_samples = {}
            self._pending_ops = 0
            self._last_flush = float(self._mono())

        now_ts = time.time()

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            since_ts = _safe_float(cur.get("since_ts"))
            if since_ts is None or since_ts <= 0.0:
                since_ts = now_ts

            raw_counters = cur.get("counters")
            counters: dict[str, int] = {}
            if isinstance(raw_counters, dict):
                for k, v in raw_counters.items():
                    if not isinstance(v, bool) and isinstance(v, (int, float)):
                        counters[str(k)] = _safe_int(v)
            for k, delta in d_counters.items():
                counters[k] = counters.get(k, 0) + delta

            raw_labeled = cur.get("labeled")
            labeled: dict[str, dict[str, int]] = {}
            if isinstance(raw_labeled, dict):
                for gk, gv in raw_labeled.items():
                    if isinstance(gv, dict):
                        labeled[str(gk)] = {
                            str(lk): _safe_int(lv)
                            for lk, lv in gv.items()
                            if not isinstance(lv, bool) and isinstance(lv, (int, float))
                        }
            for gk, bucket_delta in d_labeled.items():
                bucket = labeled.setdefault(gk, {})
                for lk, delta in bucket_delta.items():
                    bucket[lk] = bucket.get(lk, 0) + delta

            raw_samples = cur.get("samples")
            samples: dict[str, list[float]] = {}
            if isinstance(raw_samples, dict):
                for mk, mv in raw_samples.items():
                    if isinstance(mv, list):
                        cleaned = [x for item in mv if (x := _safe_float(item)) is not None]
                        if cleaned:
                            samples[str(mk)] = cleaned[-_MAX_SAMPLES:]
            for mk, new_vals in d_samples.items():
                series = samples.setdefault(mk, [])
                series.extend(new_vals)
                samples[mk] = series[-_MAX_SAMPLES:]

            return {
                "since_ts": since_ts,
                "counters": counters,
                "labeled": labeled,
                "samples": samples,
            }

        try:
            self.store.update_dict(self.store.paths.metrics, _update)
            return True
        except (OSError, ValueError, TypeError):
            with self._lock:
                for k, delta in d_counters.items():
                    self._pending_counters[k] = self._pending_counters.get(k, 0) + delta
                    self._pending_ops += 1
                for gk, bucket_delta in d_labeled.items():
                    bucket = self._pending_labeled.setdefault(gk, {})
                    for lk, delta in bucket_delta.items():
                        bucket[lk] = bucket.get(lk, 0) + delta
                        self._pending_ops += 1
                for mk, old_vals in d_samples.items():
                    cur_vals = self._pending_samples.get(mk, [])
                    combined = list(old_vals) + cur_vals
                    self._pending_samples[mk] = combined[-_MAX_SAMPLES:]
                    self._pending_ops += len(old_vals)
            return False

    def snapshot(self, *, flush: bool = True) -> MetricsSnapshot:
        """Return live counters, labeled counters, and latency stats (flushes disk by default)."""
        if flush:
            self.flush()
        raw: dict[str, Any] = {}
        with contextlib.suppress(OSError, ValueError, TypeError):
            raw = self.store.read_dict(self.store.paths.metrics)
        if not isinstance(raw, dict):
            raw = {}

        with self._lock:
            p_counters = dict(self._pending_counters)
            p_labeled = {gk: dict(gv) for gk, gv in self._pending_labeled.items()}
            p_samples = {mk: list(mv) for mk, mv in self._pending_samples.items()}

        since_ts = _safe_float(raw.get("since_ts")) or 0.0
        if since_ts <= 0.0 and (p_counters or p_labeled or p_samples):
            since_ts = time.time()

        counters = (
            {
                str(k): _safe_int(v)
                for k, v in raw["counters"].items()
                if not isinstance(v, bool) and isinstance(v, (int, float))
            }
            if isinstance(raw.get("counters"), dict)
            else {}
        )
        for k, delta in p_counters.items():
            counters[k] = counters.get(k, 0) + delta

        labeled: dict[str, dict[str, int]] = {}
        if isinstance(raw.get("labeled"), dict):
            for gk, gv in raw["labeled"].items():
                if isinstance(gv, dict):
                    labeled[str(gk)] = {
                        str(lk): _safe_int(lv)
                        for lk, lv in gv.items()
                        if not isinstance(lv, bool) and isinstance(lv, (int, float))
                    }
        for gk, bucket_delta in p_labeled.items():
            target = labeled.setdefault(gk, {})
            for lk, delta in bucket_delta.items():
                target[lk] = target.get(lk, 0) + delta

        samples_merged: dict[str, list[float]] = {}
        if isinstance(raw.get("samples"), dict):
            for mk, mv in raw["samples"].items():
                if isinstance(mv, list):
                    vals_list = [x for item in mv if (x := _safe_float(item)) is not None]
                    if vals_list:
                        samples_merged[str(mk)] = vals_list
        for mk, pending_vals in p_samples.items():
            combined = samples_merged.get(mk, []) + pending_vals
            samples_merged[mk] = combined[-_MAX_SAMPLES:]

        latencies: dict[str, LatencyStats] = {}
        for mk, mv_list in samples_merged.items():
            vals = sorted(mv_list)
            if vals:
                latencies[mk] = {
                    "count": len(vals),
                    "p50": _percentile(vals, 0.50),
                    "p95": _percentile(vals, 0.95),
                    "max": round(vals[-1], 2),
                }
        return {
            "since_ts": since_ts,
            "counters": counters,
            "labeled": labeled,
            "latencies": latencies,
        }
