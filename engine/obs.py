"""Metrics (Prometheus text format), structured JSON logging, budget alerts. No prompt content is ever logged."""
from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict

LATENCY_BUCKETS = (50, 100, 250, 500, 1000, 2500, 5000, 10000)


class Metrics:
    def __init__(self):
        self._c: dict[tuple, float] = defaultdict(float)
        self._h: dict[tuple, list] = {}
        self._lat: list[float] = []
        self._lock = threading.Lock()

    def inc(self, name: str, value: float = 1.0, **labels) -> None:
        with self._lock:
            self._c[(name, tuple(sorted(labels.items())))] += value

    def get(self, name: str, **labels) -> float:
        with self._lock:
            return self._c.get((name, tuple(sorted(labels.items()))), 0.0)

    def total(self, name: str) -> float:
        with self._lock:
            return sum(v for (n, _), v in self._c.items() if n == name)

    def observe_latency(self, ms: float, route: str = "llm") -> None:
        with self._lock:
            h = self._h.setdefault((route,), [[0] * len(LATENCY_BUCKETS), 0, 0.0])
            for i, b in enumerate(LATENCY_BUCKETS):
                if ms <= b:
                    h[0][i] += 1
            h[1] += 1
            h[2] += ms
            if route == "llm":
                self._lat.append(ms)
                self._lat = self._lat[-1000:]

    def p95_latency(self) -> float:
        with self._lock:
            if not self._lat:
                return 0.0
            s = sorted(self._lat)
            return s[min(len(s) - 1, int(0.95 * len(s)))]

    def render(self) -> str:
        lines = []
        with self._lock:
            for (name, labels), v in sorted(self._c.items()):
                lab = ",".join(f'{k}="{val}"' for k, val in labels)
                lines.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")
            for (route,), (buckets, count, total) in self._h.items():
                for b, n in zip(LATENCY_BUCKETS, buckets):
                    lines.append(f'latency_ms_bucket{{route="{route}",le="{b}"}} {n}')
                lines.append(f'latency_ms_count{{route="{route}"}} {count}')
                lines.append(f'latency_ms_sum{{route="{route}"}} {total}')
        return "\n".join(lines) + "\n"


def budget_alerts(metrics: Metrics, settings) -> list[dict]:
    """Evaluate cost/latency/error budgets; each breach is an alert an operator can page on."""
    alerts = []
    total = metrics.total("llm_requests_total")
    errors = metrics.get("llm_requests_total", outcome="error") + metrics.get("llm_requests_total", outcome="fallback")
    if total >= 5 and errors / total > settings.error_rate_budget:
        alerts.append({"alert": "llm_error_rate", "value": round(errors / total, 3), "threshold": settings.error_rate_budget})
    p95 = metrics.p95_latency()
    if p95 > settings.latency_budget_ms:
        alerts.append({"alert": "llm_p95_latency_ms", "value": round(p95, 1), "threshold": settings.latency_budget_ms})
    cost = metrics.total("llm_tokens_total") / 1000 * settings.cost_per_1k_tokens
    if cost > settings.daily_cost_budget_usd:
        alerts.append({"alert": "llm_cost_usd", "value": round(cost, 4), "threshold": settings.daily_cost_budget_usd})
    return alerts


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"ts": self.formatTime(record), "level": record.levelname, "msg": record.getMessage()}
        for k in ("correlation_id", "tenant_id", "route", "status", "latency_ms", "tokens"):
            if hasattr(record, k):
                payload[k] = getattr(record, k)
        return json.dumps(payload)


def get_logger(name: str = "engine") -> logging.Logger:
    log = logging.getLogger(name)
    if not log.handlers:
        h = logging.StreamHandler()
        h.setFormatter(JsonFormatter())
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log
