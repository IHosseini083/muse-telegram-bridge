"""Local-only counters and rolling latency/duration metrics stored in `metrics.json`."""

from __future__ import annotations

import contextlib
import math
from typing import Any

from telegram_bridge.state.store import StateStore

_MAX_SAMPLES = 50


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
    """Thread- and process-safe local metrics persisted in `state/metrics.json`."""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    def inc(self, counter: str, amount: int = 1) -> None:
        """Increment a scalar counter atomically."""
        if amount == 0:
            return

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            counters = (
                dict(cur.get("counters") or {}) if isinstance(cur.get("counters"), dict) else {}
            )
            counters[counter] = int(counters.get(counter, 0)) + int(amount)
            return {**cur, "counters": counters}

        with contextlib.suppress(OSError):
            self.store.update_dict(self.store.paths.metrics, _update)

    def inc_labeled(self, group: str, label: str, amount: int = 1) -> None:
        """Increment a labeled counter (e.g. `api_errors["rate_limit"]`) atomically."""
        if amount == 0 or not label:
            return

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            raw_groups = cur.get("labeled")
            labeled: dict[str, dict[str, int]] = {}
            if isinstance(raw_groups, dict):
                for gk, gv in raw_groups.items():
                    if isinstance(gv, dict):
                        labeled[str(gk)] = {str(lk): int(lv) for lk, lv in gv.items()}
            bucket = dict(labeled.get(group, {}))
            bucket[label] = int(bucket.get(label, 0)) + int(amount)
            labeled[group] = bucket
            return {**cur, "labeled": labeled}

        with contextlib.suppress(OSError):
            self.store.update_dict(self.store.paths.metrics, _update)

    def observe(self, metric: str, value: float) -> None:
        """Record a bounded rolling sample for latency/duration summary computation."""
        val = max(0.0, float(value))

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            raw_obs = cur.get("samples")
            samples: dict[str, list[float]] = {}
            if isinstance(raw_obs, dict):
                for mk, mv in raw_obs.items():
                    if isinstance(mv, list):
                        samples[str(mk)] = [float(x) for x in mv if isinstance(x, (int, float))]
            series = list(samples.get(metric, []))
            series.append(round(val, 2))
            samples[metric] = series[-_MAX_SAMPLES:]
            return {**cur, "samples": samples}

        with contextlib.suppress(OSError):
            self.store.update_dict(self.store.paths.metrics, _update)

    def snapshot(self) -> dict[str, Any]:
        """Return counters, labeled counters, and p50/p95/max latency summaries."""
        raw = self.store.read_dict(self.store.paths.metrics)
        counters = (
            {str(k): int(v) for k, v in raw["counters"].items() if isinstance(v, (int, float))}
            if isinstance(raw.get("counters"), dict)
            else {}
        )
        labeled: dict[str, dict[str, int]] = {}
        if isinstance(raw.get("labeled"), dict):
            for gk, gv in raw["labeled"].items():
                if isinstance(gv, dict):
                    labeled[str(gk)] = {
                        str(lk): int(lv) for lk, lv in gv.items() if isinstance(lv, (int, float))
                    }
        latencies: dict[str, dict[str, float | int]] = {}
        if isinstance(raw.get("samples"), dict):
            for mk, mv in raw["samples"].items():
                if not isinstance(mv, list):
                    continue
                vals = sorted(float(x) for x in mv if isinstance(x, (int, float)))
                if vals:
                    latencies[str(mk)] = {
                        "count": len(vals),
                        "p50": _percentile(vals, 0.50),
                        "p95": _percentile(vals, 0.95),
                        "max": round(vals[-1], 2),
                    }
        return {"counters": counters, "labeled": labeled, "latencies": latencies}
