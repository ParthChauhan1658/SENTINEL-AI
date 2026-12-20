"""
In-process operational metrics, exposed at GET /metrics in Prometheus text format and as a
JSON summary for the System Health page.

What is recorded
  * HTTP request latency per route group (from the ASGI middleware)
  * the outcome of each escalation channel action (from the escalation engine)
  * escalations dispatched versus suppressed by the alert cooldown

Two kinds of series are produced:
  * *_total       cumulative counters since the process started
  * *_window      gauges over the last METRICS_WINDOW_SECONDS (default 900)

Limits: the data lives in this process's memory, so it resets on restart and is per
instance; with several backend instances each reports only its own traffic. Quantiles are
exact over the samples kept (at most MAX_SAMPLES per route group).
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import Counter, deque
from typing import Optional

WINDOW_ENV = "METRICS_WINDOW_SECONDS"
WINDOW_DEFAULT_SECONDS = 900
MAX_SAMPLES = 20_000

# action_type in ActionResult -> channel name. FALL and ESCALATION are bookkeeping rows.
CHANNELS = {
    "SMS": "sms",
    "CALL": "voice",
    "EMAIL": "email",
    "FCM": "fcm",
    "EMS": "ems",
    "APPOINTMENT": "calendly",
}
CHANNEL_ORDER = ["sms", "voice", "email", "fcm", "ems", "calendly"]
OUTCOMES = ["success", "failed", "skipped", "pending"]
QUANTILES = (0.5, 0.95)


def route_group(scope: dict) -> str:
    """Low-cardinality label from the matched route template, never the raw URL."""
    path = getattr(scope.get("route"), "path", None)
    if not path:
        return "unmatched"
    parts = [p for p in path.strip("/").split("/") if p]
    if parts[:2] == ["api", "v1"] and len(parts) > 2:
        return parts[2]
    return parts[0] if parts else "root"


def _quantile(sorted_values: list[float], q: float) -> float:
    """Nearest-rank quantile of an already sorted list."""
    rank = max(1, math.ceil(q * len(sorted_values)))
    return sorted_values[rank - 1]


def _ratio(numerator: int, denominator: int) -> Optional[float]:
    return round(numerator / denominator, 4) if denominator else None


class Metrics:
    def __init__(self, window_seconds: Optional[float] = None) -> None:
        self._explicit_window = window_seconds
        self._lock = threading.Lock()
        self.reset()

    @property
    def window_seconds(self) -> float:
        if self._explicit_window is not None:
            return self._explicit_window
        try:
            return float(os.getenv(WINDOW_ENV, WINDOW_DEFAULT_SECONDS))
        except ValueError:
            return float(WINDOW_DEFAULT_SECONDS)

    def reset(self) -> None:
        with self._lock:
            self._latency: dict[str, deque] = {}
            self._request_totals: Counter = Counter()          # (group, status_class)
            self._actions: deque = deque(maxlen=50_000)        # (ts, channel, outcome)
            self._action_totals: Counter = Counter()           # (channel, outcome)
            self._escalations: deque = deque(maxlen=50_000)    # (ts, path, kind)
            self._escalation_totals: Counter = Counter()       # (path, kind)

    # ── recording ─────────────────────────────────────────────────────────────

    def record_request(self, group: str, seconds: float, status: int, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            samples = self._latency.setdefault(group, deque(maxlen=MAX_SAMPLES))
            samples.append((now, seconds))
            self._request_totals[(group, f"{status // 100}xx")] += 1

    def record_escalation(self, result, now: Optional[float] = None) -> None:
        """
        Called once per EscalationResult. Follow-up rows (a late EMS outcome) update the
        channel counts but are not a second escalation.
        """
        now = time.time() if now is None else now
        with self._lock:
            if not result.follow_up and result.escalation_path.value != "NONE":
                suppressed = any(a.status.value == "SUPPRESSED_COOLDOWN" for a in result.actions)
                kind = "suppressed" if suppressed else "dispatched"
                self._escalations.append((now, result.escalation_path.value, kind))
                self._escalation_totals[(result.escalation_path.value, kind)] += 1
            for action in result.actions:
                channel = CHANNELS.get(action.action_type)
                outcome = action.status.value.lower()
                if channel is None or outcome not in OUTCOMES:
                    continue
                self._actions.append((now, channel, outcome))
                self._action_totals[(channel, outcome)] += 1

    # ── reading ───────────────────────────────────────────────────────────────

    def snapshot(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        cutoff = now - self.window_seconds
        with self._lock:
            latency = {}
            for group, samples in self._latency.items():
                values = sorted(s for ts, s in samples if ts >= cutoff)
                if values:
                    latency[group] = {
                        "count": len(values),
                        **{f"p{int(q * 100)}": _quantile(values, q) for q in QUANTILES},
                    }
            window_actions = Counter((c, o) for ts, c, o in self._actions if ts >= cutoff)
            window_escalations = Counter(k for ts, _p, k in self._escalations if ts >= cutoff)
            request_totals = dict(self._request_totals)
            action_totals = dict(self._action_totals)
            escalation_totals = dict(self._escalation_totals)

        channels = {}
        for channel in CHANNEL_ORDER:
            counts = {o: window_actions.get((channel, o), 0) for o in OUTCOMES}
            channels[channel] = {
                **counts,
                # Skipped means "not configured / disabled", so it is not a failure
                "success_rate": _ratio(counts["success"], counts["success"] + counts["failed"]),
            }
        dispatched = window_escalations.get("dispatched", 0)
        suppressed = window_escalations.get("suppressed", 0)
        return {
            "window_seconds": self.window_seconds,
            "latency": latency,
            "channels": channels,
            "escalations": {
                "dispatched": dispatched,
                "suppressed": suppressed,
                "suppression_rate": _ratio(suppressed, dispatched + suppressed),
            },
            "_request_totals": request_totals,
            "_action_totals": action_totals,
            "_escalation_totals": escalation_totals,
        }

    def summary(self, runtime: dict) -> dict:
        """JSON for the System Health page: the snapshot without internals, plus runtime."""
        snap = self.snapshot()
        public = {k: v for k, v in snap.items() if not k.startswith("_")}
        public["latency"] = {
            g: {"count": v["count"], "p50_ms": round(v["p50"] * 1000, 1), "p95_ms": round(v["p95"] * 1000, 1)}
            for g, v in snap["latency"].items()
        }
        public.update(runtime)
        return public


metrics = Metrics()


# ── runtime probes ────────────────────────────────────────────────────────────

async def probe_redis(redis_client) -> dict:
    """PING through the application's Redis client and time it."""
    started = time.perf_counter()
    try:
        client = await redis_client.get_client()
        await client.ping()
        return {"up": True, "ping_seconds": time.perf_counter() - started}
    except Exception:
        return {"up": False, "ping_seconds": None}


def probe_db_pool(engine) -> dict:
    """Connections checked out (active), idle in the pool, and open beyond pool_size."""
    pool = engine.pool
    try:
        return {
            "available": True,
            "size": pool.size(),
            "active": pool.checkedout(),
            "idle": pool.checkedin(),
            "overflow": max(0, pool.overflow()),
            "max_overflow": getattr(pool, "_max_overflow", None),
        }
    except Exception:          # SQLite and other pools without these counters
        return {"available": False}


# ── rendering ─────────────────────────────────────────────────────────────────

def _escape(value: str) -> str:
    return str(value).replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34)).replace(chr(10), chr(92) + "n")


def _labels(**labels) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items()) + "}"


def _num(value) -> str:
    return "NaN" if value is None else repr(float(value)) if isinstance(value, float) else str(value)


def render_prometheus(snapshot: dict, runtime: dict) -> str:
    out: list[str] = []

    def family(name: str, kind: str, help_text: str) -> None:
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {kind}")

    def sample(name: str, value, **labels) -> None:
        out.append(f"{name}{_labels(**labels)} {_num(value)}")

    window = snapshot["window_seconds"]

    family("sentinel_http_requests_total", "counter", "HTTP responses by route group and status class since start.")
    for (group, status_class), count in sorted(snapshot["_request_totals"].items()):
        sample("sentinel_http_requests_total", count, route_group=group, status_class=status_class)

    family("sentinel_http_request_duration_seconds_window", "gauge",
           f"Time to first response byte per route group, quantiles over the last {int(window)} s.")
    for group, stats in sorted(snapshot["latency"].items()):
        for q in QUANTILES:
            sample("sentinel_http_request_duration_seconds_window", stats[f"p{int(q * 100)}"],
                   route_group=group, quantile=str(q))
    family("sentinel_http_request_samples_window", "gauge", "Requests behind the quantiles above.")
    for group, stats in sorted(snapshot["latency"].items()):
        sample("sentinel_http_request_samples_window", stats["count"], route_group=group)

    pool = runtime["db_pool"]
    family("sentinel_db_pool_connections", "gauge", "Database pool connections by state.")
    family("sentinel_db_pool_size", "gauge", "Configured database pool size.")
    if pool.get("available"):
        for state in ("active", "idle", "overflow"):
            sample("sentinel_db_pool_connections", pool[state], state=state)
        sample("sentinel_db_pool_size", pool["size"])

    redis = runtime["redis"]
    family("sentinel_redis_up", "gauge", "1 if the application's Redis client answered PING.")
    sample("sentinel_redis_up", 1 if redis["up"] else 0)
    family("sentinel_redis_ping_seconds", "gauge", "Round trip of the PING made for this scrape (NaN when down).")
    sample("sentinel_redis_ping_seconds", redis["ping_seconds"])

    family("sentinel_channel_actions_total", "counter",
           "Escalation channel action outcomes since start (skipped = not configured or disabled).")
    totals = snapshot["_action_totals"]
    for channel in CHANNEL_ORDER:
        for outcome in OUTCOMES:
            sample("sentinel_channel_actions_total", totals.get((channel, outcome), 0),
                   channel=channel, outcome=outcome)
    family("sentinel_channel_actions_window", "gauge",
           f"Escalation channel action outcomes over the last {int(window)} s.")
    for channel in CHANNEL_ORDER:
        for outcome in OUTCOMES:
            sample("sentinel_channel_actions_window", snapshot["channels"][channel][outcome],
                   channel=channel, outcome=outcome)
    family("sentinel_channel_success_ratio_window", "gauge",
           "success / (success + failed) per channel over the window (NaN when no attempts).")
    for channel in CHANNEL_ORDER:
        sample("sentinel_channel_success_ratio_window", snapshot["channels"][channel]["success_rate"], channel=channel)

    family("sentinel_escalations_total", "counter", "Escalations dispatched or suppressed by the alert cooldown since start.")
    paths = sorted({p for p, _k in snapshot["_escalation_totals"]} | {"HIGH", "CRITICAL", "FALL"})
    for path in paths:
        for kind in ("dispatched", "suppressed"):
            sample("sentinel_escalations_total", snapshot["_escalation_totals"].get((path, kind), 0),
                   path=path, outcome=kind)
    family("sentinel_escalations_window", "gauge", f"Escalations over the last {int(window)} s.")
    for kind in ("dispatched", "suppressed"):
        sample("sentinel_escalations_window", snapshot["escalations"][kind], outcome=kind)
    family("sentinel_alert_suppression_ratio_window", "gauge",
           "suppressed / (dispatched + suppressed) over the window (NaN when no escalations).")
    sample("sentinel_alert_suppression_ratio_window", snapshot["escalations"]["suppression_rate"])

    return chr(10).join(out) + chr(10)


# ── ASGI middleware ───────────────────────────────────────────────────────────

class MetricsMiddleware:
    """Times each HTTP request up to the first response byte and records it."""

    IGNORED_GROUPS = {"metrics"}

    def __init__(self, app, registry: Optional[Metrics] = None) -> None:
        self.app = app
        self.registry = registry or metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        recorded = False

        def record(status: int) -> None:
            nonlocal recorded
            if recorded:
                return
            recorded = True
            group = route_group(scope)          # the router has set scope["route"] by now
            if group not in self.IGNORED_GROUPS:
                self.registry.record_request(group, time.perf_counter() - started, status)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                record(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            record(500)
            raise
