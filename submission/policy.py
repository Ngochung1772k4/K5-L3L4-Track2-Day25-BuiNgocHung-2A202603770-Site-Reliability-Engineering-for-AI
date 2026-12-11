"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Every decision here reacts only to the signals the
gateway passes in (status code, retry-after, attempt number, in-flight count,
recent p95 TTFT); nothing looks at which lab scenario is running.

Rules: standard library only; do not import from vlab/; keep hook signatures.

Capacity facts this file is tuned against (measured, see REPORT.md):
  * main-large: 6 decode slots, ~0.40 s per request (TTFT ~0.12 s + 31 x 8 ms)
    -> ~15 req/s.  fallback-small: 12 slots, ~0.17 s -> ~70 req/s.
  * TTFT SLO is 800 ms measured from gateway arrival, so queueing, backoff
    sleeps and retries all spend the same 800 ms budget.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; each value is justified in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # degrade instead of failing when main is down/open
    "max_attempts": 3,                   # per model: 1 try + 2 retries (20% 503 -> 0.8% left)
    # Deadline for one provider call to send its first byte. TTFT SLO is 0.8 s
    # end to end: give main-large 0.5 s (its normal TTFT is ~0.12-0.16 s, so
    # only a long queue trips this), leaving ~0.3 s for fallback-small
    # (TTFT ~0.05 s). A timed-out call is 504 -> not retried -> fallback.
    "request_timeout_s": 0.5,
    "max_inflight": 24,                  # gateway concurrency cap (main 6 slots + fallback 12 + margin)
    "tenant_rate_per_s": 10.0,           # normal tenant sends <= 8 req/s; noisy one is capped at 10
    "tenant_burst": 20,                  # ~2.5 s of a normal tenant's 8 req/s: absorbs Poisson bursts
    "breaker_failure_threshold": 5,      # consecutive failures before we stop calling a model
    "breaker_reset_s": 5.0,              # open time before one half-open probe
}

# Backoff constants (B1). Kept small: a retry spends the same 800 ms TTFT budget.
BACKOFF_BASE_S = 0.05      # first retry window U(0, 0.1 s)
BACKOFF_CAP_S = 0.4        # never sleep more than 0.4 s on a transient error
RETRY_AFTER_JITTER_S = 0.25  # spread clients that got the same retry-after

# Latency-based shedding (C2): shed only when the queue is clearly long AND
# recent requests already blow the SLO, so we never lock ourselves into
# shedding everything (recent_p95 only updates when requests complete).
SHED_LATENCY_MS = 800.0
SHED_LATENCY_MIN_INFLIGHT = 10


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    * With `retry-after` (provider 429): the provider has told us when tokens
      will be back; retrying sooner is a guaranteed second 429 and pure
      amplification. Wait retry-after plus a little jitter so every client that
      got the same header does not come back in the same millisecond.
    * Otherwise: exponential backoff with FULL jitter,
      U(0, min(cap, base * 2**attempt)), so retries after a burst of 503s are
      spread out instead of arriving as a synchronized retry storm.
    """
    if retry_after_s is not None and retry_after_s > 0:
        return float(retry_after_s) + rng.uniform(0.0, RETRY_AFTER_JITTER_S)
    window = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt))
    return rng.uniform(0.0, window)


# 429: rate limited, transient by definition (comes with retry-after).
# 502/503: provider overloaded / bad gateway, transient.
# Not retried:
#   4xx other than 429 (400 bad request, 401/403 auth, 404 unknown model, 413):
#     the same request will fail the same way; retrying only adds load.
#   504: the call already timed out, i.e. it spent the whole deadline; retrying
#     the same model doubles the wait. Fall through to the fallback model.
#   500: may be a deterministic bug for this input; not retried on the same model.
RETRYABLE_STATUSES = frozenset({429, 502, 503})


def is_retryable(status: int) -> bool:
    return status in RETRYABLE_STATUSES


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after `failure_threshold` consecutive failures ->
    half-open after `reset_s` (exactly one probe in flight) -> closed if the
    probe succeeds, open again (timer restarted) if it fails.

    While open, allow() is False so the gateway skips this model immediately
    and goes to the fallback model instead of hammering a dead one."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_s = float(reset_s)
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half_open"
                    self.probe_in_flight = True
                    return True          # this caller is the single probe
                return False
            # half_open: one probe already out, everyone else uses fallback
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                return
            if self.state == "half_open":
                self._open()
                return
            self.failures += 1
            if self.state == "closed" and self.failures >= self.failure_threshold:
                self._open()

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_in_flight = False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Refill `rate_per_s` tokens per second up to `burst`; each request takes
    one. Thread-safe: refill-and-take happens under one lock."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)       # start full: a new tenant may burst
        self.ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Answer 503 now instead of queueing a request that would miss the SLO.

    1. Concurrency cap: beyond `max_inflight` requests inside the gateway the
       provider queue is long enough that a new request waits > SLO.
    2. Latency guard: if the last ~50 requests already had p95 TTFT over the
       SLO AND the queue is still long, shed. Requiring a long queue too means
       we stop shedding as soon as the backlog drains, even before the
       recent-TTFT window refreshes."""
    if inflight >= int(CONFIG["max_inflight"]):
        return True
    if (recent_p95_ttft_ms is not None and recent_p95_ttft_ms > SHED_LATENCY_MS
            and inflight >= SHED_LATENCY_MIN_INFLIGHT):
        return True
    return False


def now() -> float:
    return time.monotonic()
