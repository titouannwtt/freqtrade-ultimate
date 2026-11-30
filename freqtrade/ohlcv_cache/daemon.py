"""
Shared OHLCV cache daemon (Phase 1).

Adds over Phase 0:
  - Partial-range merge: requests that partially overlap with cache only
    fetch the missing slices
  - Historic fetch routing: since_ms != None now goes through the cache,
    dramatically speeding up warmup across restarts / across bots
  - Range-aligned in-flight coalescing: concurrent bots asking for
    overlapping ranges dedup to one exchange call
  - Refresh overlap: live fetches re-request the last N candles to catch
    retroactive corrections
  - Feather persistence: series are flushed to disk periodically and
    restored at daemon startup
  - Per-exchange knobs (rate budget, max_candles_per_call, refresh
    overlap, history depth clamp) pulled from defaults + user overrides

Listens on a Unix socket and speaks newline-delimited JSON (see
protocol.py). Spawned on-demand by OhlcvCacheClient; shuts itself down
after idle_daemon_shutdown_s with no connections.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import heapq
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from freqtrade.ohlcv_cache.coordinator import RequestCoordinator
from freqtrade.ohlcv_cache.defaults import (
    resolve_exchange_config,
    resolve_global_config,
)
from freqtrade.ohlcv_cache.frozen import detect_frozen
from freqtrade.ohlcv_cache.gaps import Gap, chunk_gap, compute_gaps
from freqtrade.ohlcv_cache.logger_setup import setup_daemon_logger
from freqtrade.ohlcv_cache.persistence import FeatherPersistence
from freqtrade.ohlcv_cache.protocol import PROTOCOL_VERSION, dumps, loads_request
from freqtrade.ohlcv_cache.store import PARTIAL_GRACE_MS, CandleSeries, CandleStore


logger = logging.getLogger("ftcache.daemon")

# How long a fleet digest survives after its bot last pushed.
#
# Digests were kept forever, so a retired bot lingered in /fleet/snapshot indefinitely and
# showed up as a permanently "offline" row in the dashboard's comparator — observed with a
# bot retired three days earlier, plus two connectivity probes, still listed.
#
# The window is deliberately generous rather than tight: a bot that is merely restarting
# (~90s) or grinding through a slow cycle must NOT blink out of the fleet, and a bot that is
# genuinely down for a few minutes should stay listed — an outage is a signal worth showing,
# not one to hide. An hour is far past any restart yet short enough that a decommissioned bot
# disappears on its own. Clients wanting a stricter view pass `max_age_s` per request.
SUMMARY_RETENTION_S = float(os.environ.get("FTCACHE_SUMMARY_RETENTION_S", "3600"))

# How long graceful shutdown may take before it is abandoned and the process exits anyway.
#
# SIGTERM used to start an UNBOUNDED cleanup: `Server.wait_closed()` waits for every open
# connection to finish, and with a fleet of ~50 bots holding long-lived connections it may
# never return. Meanwhile asyncio had already dropped the listening socket. That leaves the
# worst possible state — a daemon alive and busy, holding its PID lock so no replacement can
# spawn, yet unreachable by every client. Observed in production: the fleet ran without its
# cache until the process was SIGKILLed by hand.
#
# A shutdown that cannot finish must still terminate. Cleanup is best-effort within this
# budget; past it, the process exits and the OS reclaims what is left.
SHUTDOWN_GRACE_S = float(os.environ.get("FTCACHE_SHUTDOWN_GRACE_S", "20"))


def tf_to_ms(tf: str) -> int:
    unit = tf[-1]
    n = int(tf[:-1])
    return n * {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}.get(
        unit, 60_000
    )


# -------------------------------------------------------------------- token bucket


class RateLimitShed(Exception):
    """Raised when a non-critical acquire is refused during backoff."""


class TokenBucket:
    """Async token-bucket rate limiter with priority queue and adaptive back-off.

    Priority levels (lower = higher priority):
       -1 = PRIME     (trading calls of a ``priority_bot``: orders, stops, books, order
                       follow-up. Above CRITICAL, never abandoned, outside the weight gate
                       and the post-grant spacing; capped per bot, over the cap the request
                       is DEMOTED to CRITICAL, never refused)
        0 = CRITICAL  (order placement, exits — NEVER shed)
        1 = HIGH      (fetch_order, fetch_positions for open trades)
        2 = NORMAL    (tickers, balances, markets)
        3 = LOW       (dry_run bots, leverage tiers, funding)

    During a 429 backoff:
      - CRITICAL/HIGH: still queued and served (slower rate)
      - NORMAL/LOW: immediately refused (circuit breaker)
    After backoff expires, rate ramps back up over 10s instead of
    dumping the entire queue at once.

    Priority is strict but NOT absolute: a band whose demand permanently
    saturates the budget would otherwise keep every lower band from ever
    reaching the head of the heap (see ``_select_next``).  One grant in
    ``starvation_grant_interval + 1`` is therefore reserved for the most
    starved lower band, which bounds the wait of a cold fetch instead of
    letting it depend on a gap in the higher band's arrivals.
    """

    PRIME = -1
    CRITICAL = 0
    HIGH = 1
    NORMAL = 2
    LOW = 3

    # Share of the weight budget the non-urgent bands (HIGH, NORMAL, LOW) must leave free
    # once a priority bot is connected. Before that the historical gate (80 %) stays.
    # 0.20 = the historical 80 % gate (a 25 % reserve saturated the whole fleet's queue,
    # measured 22-23/10), still 228 weight/min kept for the priority bots' orders.
    DEFAULT_PRIME_RESERVE_PCT = 0.20
    # Minimum gap between two PRIME grants while a 429 backoff is active.
    PRIME_BACKOFF_SPACING_S = 0.5
    LEGACY_GATE_RATIO = 0.80
    # Weight one bot may spend in the PRIME band per minute before it is demoted.
    DEFAULT_PRIME_CAP_WEIGHT_PER_MIN = 150.0

    # Graduated backoff levels: (duration_s, shed_threshold, rate_factor, label)
    # shed_threshold: requests at or above this priority are shed
    # rate_factor: divisor applied to refill rate (higher = slower)
    _BACKOFF_LEVELS: list[tuple[int, int, float, str]] = [
        # Level 1 — SOFT: shed only LOW, rate ÷2
        (15, 3, 2.0, "SOFT"),  # LOW=3 → only LOW shed
        # Level 2 — MEDIUM: shed NORMAL+LOW, rate ÷4
        (30, 2, 4.0, "MEDIUM"),  # NORMAL=2 → NORMAL+LOW shed
        # Level 3 — HARD: shed everything except CRITICAL, rate ÷10
        # 65s > HL's 60s rolling window so backoff outlasts the rate limit
        (65, 1, 10.0, "HARD"),  # HIGH=1 → HIGH+NORMAL+LOW shed
    ]

    _BACKOFF_COOLDOWN_S = 90  # reset escalation after 90s without 429

    def __init__(
        self,
        rate_per_s: float,
        burst: float,
        weight_mode: bool = False,
        weight_budget_per_min: int = 0,
        exchange: str = "",
        prime_reserve_pct: float = DEFAULT_PRIME_RESERVE_PCT,
        prime_cap_weight_per_min: float = DEFAULT_PRIME_CAP_WEIGHT_PER_MIN,
        prime_global_cap_weight_per_min: float = 0.0,
    ) -> None:
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.weight_mode = weight_mode
        self.weight_budget_per_min = weight_budget_per_min
        self.exchange = exchange
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()
        self._backoff_until = 0.0
        self._backoff_factor = 1.0
        self._rampup_until = 0.0
        self._consecutive_backoffs = 0
        self._last_backoff_trigger = 0.0
        self._current_shed_threshold = self.LOW + 1  # shed nothing by default
        self._current_backoff_label = ""
        # Priority queue: (priority, -capital, counter, cost, future)
        self._waiters: list[tuple[int, float, int, float, asyncio.Future]] = []
        self._counter = 0
        self._drain_task: asyncio.Task | None = None
        # Set whenever a PRIME or CRITICAL request is queued: the drain loop sleeps on it
        # (outside its lock) so an urgent arrival never waits out a pacing or gate sleep.
        self._urgent = asyncio.Event()
        # PRIME: reserve, per-bot cap, and the statistics that show whether they work.
        # ``prime_enabled`` is flipped by the daemon while at least one live priority bot
        # is registered; until then the bucket keeps its historical 80 % gate, so a fleet
        # without priority bots behaves exactly as before.
        self.prime_enabled = False
        self.prime_reserve_pct = float(prime_reserve_pct)
        self.prime_cap_weight_per_min = float(prime_cap_weight_per_min)
        # Ceiling for ALL priority bots together; 0 = ``prime_reserve_pct`` x the weight
        # budget, so what PRIME can take never exceeds the reserve it is entitled to.
        self.prime_global_cap_weight_per_min = float(prime_global_cap_weight_per_min)
        self._prime_global_window: deque[tuple[float, float]] = deque()
        self.prime_global_demotions = 0
        self._prime_windows: dict[str, deque[tuple[float, float]]] = {}
        self.prime_weight_by_bot: dict[str, float] = {}
        self.prime_demotions = 0
        self.prime_demotions_by_bot: dict[str, int] = {}
        self._prime_demotion_logged_at: dict[str, float] = {}
        self.grants_by_band: dict[int, int] = {}
        self.weight_by_band: dict[int, float] = {}
        self._wait_samples: dict[int, deque[tuple[float, float]]] = {}
        # Anti-starvation / heap hygiene (see _select_next, _reap_dead_waiters)
        self.starvation_grant_interval = self._STARVATION_GRANT_INTERVAL
        self._grants_since_yield = 0
        self._last_reap = time.monotonic()
        self.starvation_yields = 0
        self.reaped_count = 0
        # Stats
        self.shed_count = 0
        self.queued_during_backoff = 0
        self.backoff_count = 0
        # Weight tracking: sliding window of (monotonic_ts, weight) for last 60s
        self._weight_window: deque[tuple[float, float]] = deque()
        self._weight_used_last_min: float = 0.0
        if weight_mode:
            logger.info(
                "TokenBucket[%s] WEIGHT MODE: %.1f weight/sec, burst=%.0f, budget=%d weight/min",
                exchange,
                rate_per_s,
                burst,
                weight_budget_per_min,
            )
        else:
            logger.info(
                "TokenBucket[%s] FLAT MODE: %.1f req/sec, burst=%.0f",
                exchange,
                rate_per_s,
                burst,
            )

    @property
    def backoff_active(self) -> bool:
        return time.monotonic() < self._backoff_until

    @property
    def backoff_remaining_s(self) -> float:
        return max(0.0, self._backoff_until - time.monotonic())

    def _effective_rate(self) -> float:
        now = time.monotonic()
        rate = self.rate_per_s / self._backoff_factor
        # Ramp-up: after backoff expires, start at 25% and linearly
        # increase to 100% to avoid a burst triggering another 429.
        if self._rampup_until > now and self._backoff_until <= now:
            rampup_total = self._rampup_until - self._backoff_until
            if rampup_total > 0:
                rampup_progress = 1.0 - (self._rampup_until - now) / rampup_total
                ramp_factor = 0.25 + 0.75 * max(0.0, rampup_progress)
                rate *= ramp_factor
        return rate

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._last_refill = now
        self.tokens = min(self.burst, self.tokens + elapsed * self._effective_rate())

    @property
    def tokens_available(self) -> float:
        """Tokens available right now, for display only.

        `tokens` is only refilled when a request is granted, so on an idle bucket it
        stays at the level left by the last burst. Read-only on purpose: polling the
        status must not touch the limiter.
        """
        elapsed = time.monotonic() - self._last_refill
        return min(self.burst, self.tokens + elapsed * self._effective_rate())

    def _record_weight(self, cost: float) -> None:
        """Track weight consumed in a 60s sliding window."""
        now = time.monotonic()
        self._weight_window.append((now, cost))
        self._weight_used_last_min += cost
        cutoff = now - 60.0
        while self._weight_window and self._weight_window[0][0] < cutoff:
            _, old_cost = self._weight_window.popleft()
            self._weight_used_last_min -= old_cost
        self._weight_used_last_min = max(0.0, self._weight_used_last_min)

    def save_state(self) -> dict:
        """Serialize rate-limit state for persistence across restarts.

        Monotonic timestamps are converted to "seconds ago" so they can be
        restored relative to the new process's clock.
        """
        now = time.monotonic()
        # Weight window: convert to relative offsets
        weight_entries = []
        for ts, cost in self._weight_window:
            age = now - ts
            if age < 60.0:  # only save entries still in the 60s window
                weight_entries.append({"age_s": round(age, 2), "cost": cost})

        backoff_remaining = max(0.0, self._backoff_until - now)
        return {
            "tokens": round(self.tokens, 2),
            "weight_entries": weight_entries,
            "weight_used_last_min": round(self._weight_used_last_min, 1),
            "backoff_remaining_s": round(backoff_remaining, 1),
            "backoff_factor": self._backoff_factor,
            "consecutive_backoffs": self._consecutive_backoffs,
            "shed_threshold": self._current_shed_threshold,
            "backoff_label": self._current_backoff_label,
            "saved_at": time.time(),  # wall clock for debugging
        }

    def load_state(self, state: dict) -> None:
        """Restore rate-limit state from a previous daemon's save.

        Converts relative "seconds ago" offsets back to monotonic timestamps.
        Discards entries older than 60s.
        """
        now = time.monotonic()

        # Restore weight window
        self._weight_window.clear()
        self._weight_used_last_min = 0.0
        for entry in state.get("weight_entries", []):
            age = entry["age_s"]
            cost = entry["cost"]
            if age < 60.0:
                ts = now - age
                self._weight_window.append((ts, cost))
                self._weight_used_last_min += cost

        # Restore token level (cap at burst to be safe)
        self.tokens = min(self.burst, state.get("tokens", self.burst))

        # Restore backoff state
        backoff_remaining = state.get("backoff_remaining_s", 0.0)
        if backoff_remaining > 0:
            self._backoff_until = now + backoff_remaining
            self._backoff_factor = state.get("backoff_factor", 1.0)
            self._consecutive_backoffs = state.get("consecutive_backoffs", 0)
            self._current_shed_threshold = state.get("shed_threshold", self.LOW + 1)
            self._current_backoff_label = state.get("backoff_label", "")
            logger.info(
                "TokenBucket[%s] restored backoff: %s %.0fs remaining, weight_used=%.0f/%d",
                self.exchange,
                self._current_backoff_label,
                backoff_remaining,
                self._weight_used_last_min,
                self.weight_budget_per_min,
            )
        else:
            logger.info(
                "TokenBucket[%s] restored: tokens=%.0f, weight_used=%.0f/%d, no active backoff",
                self.exchange,
                self.tokens,
                self._weight_used_last_min,
                self.weight_budget_per_min,
            )

    @property
    def weight_used_last_min(self) -> float:
        now = time.monotonic()
        cutoff = now - 60.0
        while self._weight_window and self._weight_window[0][0] < cutoff:
            _, old_cost = self._weight_window.popleft()
            self._weight_used_last_min -= old_cost
        return max(0.0, self._weight_used_last_min)

    # ------------------------------------------------------------------ PRIME bookkeeping

    @property
    def gate_ratio(self) -> float:
        """Fraction of the weight budget the non-urgent bands may fill."""
        if self.prime_enabled:
            return max(0.0, 1.0 - self.prime_reserve_pct)
        return self.LEGACY_GATE_RATIO

    def _over_gate(self, priority: int) -> bool:
        """Whether a request of this band must wait for the weight window to decay."""
        if priority <= self.CRITICAL:
            return False
        if not (self.weight_mode and self.weight_budget_per_min > 0):
            return False
        return self.weight_used_last_min > self.weight_budget_per_min * self.gate_ratio

    @property
    def prime_global_cap(self) -> float:
        """Weight per minute all priority bots may take together in the PRIME band."""
        if self.prime_global_cap_weight_per_min > 0:
            return self.prime_global_cap_weight_per_min
        if self.weight_mode and self.weight_budget_per_min > 0:
            return self.weight_budget_per_min * self.prime_reserve_pct
        return 0.0  # flat mode: no weight, no global ceiling

    def resolve_prime(self, priority: int, cost: float, bot_id: str | None) -> int:
        """Apply the PRIME caps: over either of them the request is demoted, never refused.

        Two ceilings, both on the weight counted at request time over 60 s: the one of
        the requesting bot (``prime_cap_weight_per_min``) and the one of all priority bots
        together (``prime_global_cap``, inside the reserve). A demoted request is served
        as CRITICAL (still ahead of every other band, still outside the weight gate), so
        the caps bound what runaway bots can take from the top band without ever delaying
        an order.
        """
        if priority >= self.CRITICAL:
            return priority
        priority = self.PRIME  # no band above PRIME
        if not bot_id or self.prime_cap_weight_per_min <= 0:
            return priority
        now = time.monotonic()
        cutoff = now - 60.0
        window = self._prime_windows.setdefault(bot_id, deque())
        while window and window[0][0] < cutoff:
            window.popleft()
        used = sum(c for _, c in window)
        global_cap = self.prime_global_cap
        gwindow = self._prime_global_window
        while gwindow and gwindow[0][0] < cutoff:
            gwindow.popleft()
        global_used = sum(c for _, c in gwindow)
        if global_cap > 0 and global_used + cost > global_cap:
            self.prime_global_demotions += 1
            self._demote(bot_id, now, "all priority bots", global_used, global_cap)
            return self.CRITICAL
        if used + cost > self.prime_cap_weight_per_min:
            self._demote(bot_id, now, bot_id, used, self.prime_cap_weight_per_min)
            return self.CRITICAL
        window.append((now, cost))
        gwindow.append((now, cost))
        self.prime_weight_by_bot[bot_id] = self.prime_weight_by_bot.get(bot_id, 0.0) + cost
        return priority

    def _demote(self, bot_id: str, now: float, who: str, used: float, cap: float) -> None:
        self.prime_demotions += 1
        self.prime_demotions_by_bot[bot_id] = self.prime_demotions_by_bot.get(bot_id, 0) + 1
        last = self._prime_demotion_logged_at.get(bot_id, 0.0)
        if now - last >= 30.0:
            self._prime_demotion_logged_at[bot_id] = now
            logger.warning(
                "PRIME cap: %s spent %.0f weight in 60s (cap %.0f) — demoting %s to CRITICAL "
                "(%d demotions so far)",
                who,
                used,
                cap,
                bot_id,
                self.prime_demotions,
            )

    def _ceiling_wait(self, cost: float) -> float:
        """Seconds until ``cost`` fits under 100 % of the weight budget (0 = it fits now).

        The budget is the one the exchange enforces (here with its safety margin): a PRIME
        or CRITICAL grant that would push the sliding window past it waits for the oldest
        entries to leave the window instead of provoking the 429 it is meant to avoid.
        """
        if not (self.weight_mode and self.weight_budget_per_min > 0):
            return 0.0
        excess = self.weight_used_last_min + cost - self.weight_budget_per_min
        if excess <= 0:
            return 0.0
        now = time.monotonic()
        freed = 0.0
        for ts, entry_cost in self._weight_window:
            freed += entry_cost
            if freed >= excess:
                return max(0.0, ts + 60.0 - now)
        return 60.0

    def _note_grant(self, priority: int, cost: float, requested_at: float) -> None:
        now = time.monotonic()
        self.grants_by_band[priority] = self.grants_by_band.get(priority, 0) + 1
        self.weight_by_band[priority] = self.weight_by_band.get(priority, 0.0) + cost
        samples = self._wait_samples.setdefault(priority, deque(maxlen=4096))
        samples.append((now, now - requested_at))

    _BAND_NAMES = {-1: "prime", 0: "critical", 1: "high", 2: "normal", 3: "low"}

    def band_stats(self, window_s: float = 600.0) -> dict[str, dict[str, float]]:
        """Grants, weight and wait percentiles (ms) per band over the last ``window_s``."""
        cutoff = time.monotonic() - window_s
        out: dict[str, dict[str, float]] = {}
        for prio, name in self._BAND_NAMES.items():
            waits = sorted(w for ts, w in self._wait_samples.get(prio, ()) if ts >= cutoff)
            entry: dict[str, float] = {
                "grants_total": float(self.grants_by_band.get(prio, 0)),
                "weight_total": round(self.weight_by_band.get(prio, 0.0), 1),
                "window_grants": float(len(waits)),
            }
            if waits:
                entry["wait_p50_ms"] = round(waits[len(waits) // 2] * 1000, 1)
                p95 = waits[min(len(waits) - 1, int(len(waits) * 0.95))]
                entry["wait_p95_ms"] = round(p95 * 1000, 1)
                entry["wait_max_ms"] = round(waits[-1] * 1000, 1)
            out[name] = entry
        return out

    def record_external_weight(self, cost: float) -> None:
        """Book weight spent outside the bucket (the daemon's own positions fetch)."""
        if cost > 0:
            self._record_weight(cost)

    async def acquire(
        self,
        cost: float = 1.0,
        priority: int = 2,
        capital: float = 0.0,
        bot_id: str | None = None,
    ) -> None:
        # Invariant: a cost above burst can never be granted (tokens are
        # capped at burst), which deadlocks the whole queue behind it.
        if cost > self.burst:
            logger.warning(
                "acquire cost %.0f exceeds burst %.0f — clamping (check weight model)",
                cost,
                self.burst,
            )
            cost = self.burst
        requested_at = time.monotonic()
        priority = self.resolve_prime(priority, cost, bot_id)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "acquire request: cost=%.1f priority=%d capital=%.0f "
                "tokens=%.1f/%s backoff=%s weight_1m=%.0f%s",
                cost,
                priority,
                capital,
                self.tokens,
                self.burst,
                "ACTIVE" if self.backoff_active else "off",
                self.weight_used_last_min,
                f"/{self.weight_budget_per_min}" if self.weight_mode else "",
            )
        # Clear stale backoff state if backoff has expired
        if not self.backoff_active:
            self._clear_backoff_state()

        # During backoff: queue ALL requests (served by priority via drain loop)
        if self.backoff_active:
            self.queued_during_backoff += 1
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "backoff active — queuing request (priority=%d, cost=%.0f, "
                    "queue_depth=%d, %s %.0fs remaining)",
                    priority,
                    cost,
                    len(self._waiters) + 1,
                    self._current_backoff_label,
                    self.backoff_remaining_s,
                )
            await self._enqueue(priority, capital, cost)
            self._record_weight(cost)
            self._note_grant(priority, cost, requested_at)
            return

        async with self._lock:
            self._refill()
            # Fast path: grant immediately if tokens available AND weight
            # budget not exceeded.  Without the weight check, a fresh daemon
            # (full bucket, empty weight window) hands out all tokens at once
            # and causes a 429 burst.
            #
            # A PRIME request does not queue behind a waiting lower band: it outranks
            # every waiter, so when a token is there it is simply granted.
            head_priority = self._waiters[0][0] if self._waiters else None
            may_pass = head_priority is None or (
                priority < self.CRITICAL and priority < head_priority
            )
            if may_pass and self.tokens >= cost:
                if self.weight_mode and self.weight_budget_per_min > 0:
                    over_budget = self.weight_used_last_min + cost > self.weight_budget_per_min
                    # The reserve is held back from the non-urgent bands on the fast path
                    # too, otherwise an empty queue would let them spend it.
                    gated = self.prime_enabled and self._over_gate(priority)
                    if not over_budget and not gated:
                        self.tokens -= cost
                        self._record_weight(cost)
                        self._note_grant(priority, cost, requested_at)
                        return
                else:
                    self.tokens -= cost
                    self._record_weight(cost)
                    self._note_grant(priority, cost, requested_at)
                    return
        await self._enqueue(priority, capital, cost)
        self._record_weight(cost)
        self._note_grant(priority, cost, requested_at)

    async def _enqueue(self, priority: int, capital: float, cost: float) -> None:
        """Queue a request and wait for the drain loop to grant it."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        entry = (priority, -capital, self._counter, cost, future)
        self._counter += 1
        heapq.heappush(self._waiters, entry)
        self._ensure_drain()
        # The drain loop's pacing sleeps are cut short by PRIME, and by CRITICAL only once a
        # priority bot is registered: without one, a CRITICAL flood must keep being spaced
        # (2 s during and after a 429 backoff) exactly as before.
        if priority < self.CRITICAL or (priority == self.CRITICAL and self.prime_enabled):
            self._urgent.set()
        await future

    # Grants served from the head of the heap before one grant is handed to
    # the most starved lower band, when the higher band has enough standing
    # demand to spend the whole budget on its own (HIGH = open positions, hot
    # timeframes, builder-dex refreshes).
    #
    # 5 → one grant in six. Sized against the 12/09 production measurements
    # (912 usable weight/min, HIGH demand 18 refreshes/min at 21 weight, a
    # restarting bot needing 40 cold fetches at 104 weight): the lower bands
    # get 4.4 grants/min, which bounds that bot's warmup at ~9 min, while HIGH
    # keeps 21.8 grants/min and therefore still covers its own 18/min. A
    # shorter interval buys ~2 min on the warmup but pushes HIGH below its
    # demand, so the bands that carry open positions start falling behind —
    # the wrong side of the trade.
    _STARVATION_GRANT_INTERVAL = 5

    # A waiter whose client has already given up costs nothing to serve but
    # still hides the bands below it and inflates queue_depths.  Sweep them.
    _REAP_INTERVAL_S = 10.0

    def _reap_dead_waiters(self) -> int:
        """Drop waiters whose future is already done (client gave up).

        The drain loop only ever inspects the head, so abandoned waiters in a
        starved band are never reached and accumulate for as long as the band
        stays starved.  Caller must hold ``self._lock``.
        """
        self._last_reap = time.monotonic()
        if not self._waiters:
            return 0
        live = [w for w in self._waiters if not w[4].done()]
        dropped = len(self._waiters) - len(live)
        if dropped:
            self._waiters = live
            heapq.heapify(self._waiters)
            self.reaped_count += dropped
        return dropped

    def _select_next(
        self, over_gate: bool = False
    ) -> tuple[int, tuple[int, float, int, float, asyncio.Future]] | None:
        """Pick the next waiter to serve, as ``(heap_index, entry)``.

        Normally the head.  Every ``starvation_grant_interval`` head grants,
        the best live waiter of the most starved lower band is chosen instead
        so strict priority cannot translate into indefinite postponement.

        ``over_gate``: the weight window is above the gate, so a non-urgent waiter
        (HIGH, NORMAL, LOW) must not be picked, not even as the starvation share of a
        PRIME or CRITICAL head, or the reserve would leak one grant in six.
        """
        if not self._waiters:
            return None
        if self._grants_since_yield >= self.starvation_grant_interval:
            head_priority = self._waiters[0][0]
            best_i = -1
            for i, w in enumerate(self._waiters):
                if w[0] <= head_priority or w[4].done():
                    continue
                if over_gate and w[0] > self.CRITICAL:
                    continue
                if best_i < 0 or w[:3] < self._waiters[best_i][:3]:
                    best_i = i
            if best_i >= 0:
                return best_i, self._waiters[best_i]
        return 0, self._waiters[0]

    def _remove_at(self, index: int) -> None:
        """Remove ``self._waiters[index]``, keeping the heap invariant."""
        if index == 0:
            heapq.heappop(self._waiters)
            return
        self._waiters.pop(index)
        heapq.heapify(self._waiters)

    def _ensure_drain(self) -> None:
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(self._drain_loop())

    _POST_BACKOFF_MAX_BURST = 5

    async def _pause(self, seconds: float) -> None:
        """Sleep, but wake at once when an urgent request is queued (PRIME; CRITICAL once armed).

        Always called OUTSIDE ``self._lock``: the drain loop used to sleep while holding
        it (weight-gate waits of up to 15 s, 2 s of spacing after a grant), and the fast
        path of ``acquire`` and the positions cache miss need that same lock, so an order
        arriving meanwhile could neither be granted nor even enqueued until the sleep ended.
        """
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        try:
            await asyncio.wait_for(self._urgent.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _drain_loop(self) -> None:
        served_since_backoff = 0
        while self._waiters:
            pause = 0.0
            async with self._lock:
                # Decisions below see every waiter queued so far; one queued after this
                # point sets the event again and ends the pause.
                self._urgent.clear()
                now = time.monotonic()
                in_backoff = now < self._backoff_until
                gated = False

                if not in_backoff:
                    self._clear_backoff_state()
                    if self._backoff_factor > 1.0:
                        self._backoff_factor = max(1.0, self._backoff_factor / 2.0)
                        served_since_backoff = 0
                        if self._backoff_factor <= 1.0:
                            logger.info("back-off fully relaxed, resuming normal rate")
                        else:
                            logger.info(
                                "back-off relaxed to %.1fx",
                                self._backoff_factor,
                            )
                    next_priority = self._waiters[0][0] if self._waiters else 99
                    if self._over_gate(next_priority):
                        used = self.weight_used_last_min
                        headroom = self.weight_budget_per_min * self.gate_ratio
                        pause = min(
                            max(1.0, (used - headroom) / max(self._effective_rate(), 0.1)),
                            15.0,
                        )
                        if served_since_backoff == 0:
                            logger.info(
                                "post-backoff weight gate: %.0f/%.0f used "
                                "(headroom=%.0f%%), waiting %.1fs for decay",
                                used,
                                self.weight_budget_per_min,
                                headroom / self.weight_budget_per_min * 100,
                                pause,
                            )
                        gated = True

                if not gated:
                    self._refill()
                    if now - self._last_reap >= self._REAP_INTERVAL_S:
                        self._reap_dead_waiters()
                    # Disarmed (no priority bot registered): the historical selection, with
                    # the starvation share free to pick any lower band.
                    over_gate = (
                        self.prime_enabled and (not in_backoff) and self._over_gate(self.HIGH)
                    )
                    selected = self._select_next(over_gate=over_gate)
                    if selected is not None:
                        index, entry = selected
                        cost = entry[3]
                        # Drop waiters whose client already gave up (shed deadline reached):
                        # spending tokens on them starves the callers still waiting.
                        if entry[4].done():
                            self._remove_at(index)
                            continue
                        # PRIME (and, once a priority bot is registered, CRITICAL) are exempt
                        # from the gate but not from the exchange's own ceiling: wait for the
                        # window to decay (wakeable, like the fast path of ``acquire``).
                        ceiling_wait = (
                            self._ceiling_wait(cost)
                            if entry[0] < self.CRITICAL
                            or (entry[0] == self.CRITICAL and self.prime_enabled)
                            else 0.0
                        )
                        if ceiling_wait > 0:
                            pause = min(max(ceiling_wait, 0.05), 5.0)
                        elif self.tokens >= cost:
                            self._remove_at(index)
                            if index == 0:
                                self._grants_since_yield += 1
                            else:
                                self._grants_since_yield = 0
                                self.starvation_yields += 1
                            self.tokens -= cost
                            future = entry[4]
                            if not future.done():
                                future.set_result(None)
                            served_since_backoff += 1
                            effective_rate = self._effective_rate()
                            spacing = 1.0 / max(effective_rate, 0.1)
                            if in_backoff or served_since_backoff <= self._POST_BACKOFF_MAX_BURST:
                                spacing = max(spacing, 2.0)
                            # The spacing smooths the fleet's traffic. The token bucket still
                            # bounds a PRIME flow, so it is not made to wait for it, EXCEPT
                            # during a 429 backoff: the exchange is already refusing the IP,
                            # and unspaced PRIME retries (seen live 22/10 23:11: 36 order-book
                            # 429s in a minute from one bot) only extend the storm. PRIME stays
                            # first in line, at most one grant per PRIME_BACKOFF_SPACING_S.
                            # (``_pause(0)`` still yields to the event loop.)
                            if entry[0] < self.CRITICAL:
                                pause = self.PRIME_BACKOFF_SPACING_S if in_backoff else 0.0
                            else:
                                pause = spacing
                        else:
                            effective_rate = self._effective_rate()
                            needed = entry[3] - self.tokens
                            pause = needed / max(effective_rate, 0.001)
                    else:
                        continue
            # Sleeping happens here, outside the lock.
            await self._pause(pause)

    def trigger_backoff(
        self,
        factor: float = 2.0,
        event_log: EventLog | None = None,
        exchange: str = "",
    ) -> None:
        now = time.monotonic()
        if now < self._backoff_until:
            logger.debug(
                "trigger_backoff ignored — already in %s backoff (%.0fs remaining)",
                self._current_backoff_label,
                self.backoff_remaining_s,
            )
            return
        # Reset escalation if enough time passed since last 429
        if (now - self._last_backoff_trigger) > self._BACKOFF_COOLDOWN_S:
            if self._consecutive_backoffs > 0:
                logger.info(
                    "backoff escalation reset (%.0fs since last 429, cooldown=%.0fs)",
                    now - self._last_backoff_trigger,
                    self._BACKOFF_COOLDOWN_S,
                )
            self._consecutive_backoffs = 0

        idx = min(self._consecutive_backoffs, len(self._BACKOFF_LEVELS) - 1)
        duration_s, shed_threshold, rate_factor, label = self._BACKOFF_LEVELS[idx]
        self._consecutive_backoffs += 1
        self._last_backoff_trigger = now
        self._backoff_factor = rate_factor
        self._backoff_until = now + duration_s
        self._current_shed_threshold = shed_threshold
        self._current_backoff_label = label
        rampup_s = min(duration_s * 0.5, 15.0)
        self._rampup_until = now + duration_s + rampup_s
        self.backoff_count += 1

        queued_n = len(self._waiters)
        logger.warning(
            "429 backoff → %s: %.0fs, rate÷%.0f, queuing all requests by priority "
            "(level %d/%d, escalation=%d, %d already queued)",
            label,
            duration_s,
            rate_factor,
            idx + 1,
            len(self._BACKOFF_LEVELS),
            self._consecutive_backoffs,
            queued_n,
        )
        if event_log:
            event_log.emit(
                "backoff_start",
                exchange=exchange or self.exchange,
                duration_s=duration_s,
                level=idx + 1,
                label=label,
                factor=rate_factor,
                queued=queued_n,
            )

    def _clear_backoff_state(self) -> None:
        """Reset shed threshold and de-escalate when backoff expires.

        Each successful backoff completion (no new 429 during the period)
        steps escalation down by 1.  Combined with the post-backoff weight
        gate this breaks the HARD→burst→429→HARD permanent cycle.
        """
        if not self.backoff_active and self._current_shed_threshold <= self.LOW:
            old_label = self._current_backoff_label
            self._current_shed_threshold = self.LOW + 1
            if old_label:
                if self._consecutive_backoffs > 0:
                    self._consecutive_backoffs = max(0, self._consecutive_backoffs - 1)
                    logger.info(
                        "backoff %s expired — de-escalated to level %d/%d, resuming all priorities",
                        old_label,
                        self._consecutive_backoffs,
                        len(self._BACKOFF_LEVELS),
                    )
                else:
                    logger.info(
                        "backoff %s expired — shed threshold cleared, resuming all priorities",
                        old_label,
                    )
                self._current_backoff_label = ""

    def relax_backoff(self) -> None:
        if self._backoff_factor > 1.0:
            self._backoff_factor = max(1.0, self._backoff_factor / 2.0)


# -------------------------------------------------------------------- ccxt fetcher


class ExchangeFetcher:
    """One ccxt async client per (exchange, trading_mode)."""

    # Exchanges that need `defaultType: swap` for perpetuals. Same logic as
    # freqtrade's per-exchange `_ccxt_config`.
    _DEFAULT_TYPE_MAP = {
        "hyperliquid": "swap",
        "binance": "future",
        "binanceusdm": "future",
        "bybit": "swap",
        "gate": "swap",
        "okx": "swap",
        "kucoin": "swap",
    }

    def __init__(
        self,
        exchange: str,
        trading_mode: str,
        budget: TokenBucket,
        event_log: EventLog | None = None,
        weight_map: dict[str, float] | None = None,
    ) -> None:
        self.exchange = exchange
        self.trading_mode = trading_mode
        self.budget = budget
        self._event_log = event_log
        self._weight_map = weight_map or {}
        self._client: Any = None
        self._lock = asyncio.Lock()

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is not None:
                return self._client
            import ccxt.async_support as ccxt_async

            if not hasattr(ccxt_async, self.exchange):
                raise RuntimeError(f"ccxt has no exchange '{self.exchange}'")
            config: dict[str, Any] = {"enableRateLimit": False}
            if self.trading_mode == "futures":
                dt = self._DEFAULT_TYPE_MAP.get(self.exchange)
                if dt:
                    config["options"] = {"defaultType": dt}
            self._client = getattr(ccxt_async, self.exchange)(config)
            logger.info(
                "initialised ccxt async client for %s (trading_mode=%s)",
                self.exchange,
                self.trading_mode,
            )
            return self._client

    _FETCH_TIMEOUT_S = 60.0

    async def fetch_ohlcv(
        self,
        pair: str,
        timeframe: str,
        since_ms: int | None,
        limit: int | None,
        candle_type: str,
        priority: int = TokenBucket.NORMAL,
        capital: float = 0.0,
        until_ms: int | None = None,
        meta: dict | None = None,
    ) -> list[list]:
        """Fetch candles. `meta["sent_at_ms"]` is filled with the wall clock taken
        right AFTER the rate-limiter wait, i.e. when the request really leaves: only
        then is it known which candles had closed (see CandleSeries.merge)."""
        client = await self._ensure_client()
        is_funding = candle_type == "funding_rate"
        params: dict[str, Any] = {}
        if candle_type and not is_funding and candle_type not in ("spot", "futures"):
            params["price"] = candle_type
        if until_ms is not None and not is_funding and self.exchange == "hyperliquid":
            # ccxt-hyperliquid defaults endTime to now: a refetch of an old window
            # would be billed (and answered) as since..now.
            params["until"] = until_ms
        weight_key = "funding_history" if is_funding else "fetch"
        ohlcv_weight = self._weight_map.get(weight_key, self._weight_map.get("fetch", 1.0))
        # Response-size weight (Hyperliquid): candleSnapshot adds 1 weight per
        # 60 candles returned, fundingHistory 1 per 20 items.  Charge on the
        # requested limit (upper bound of items returned) before fetching.
        per_items = self._weight_map.get(
            "funding_history_per_items" if is_funding else "fetch_per_items", 0.0
        )
        if per_items and limit:
            # The exchange caps response size regardless of the requested
            # limit (HL: 500 funding entries / 5000 candles per call), so
            # charge on what can actually be returned.
            max_items = self._weight_map.get(
                "funding_history_max_items" if is_funding else "fetch_max_items", 0.0
            )
            effective_items = min(limit, max_items) if max_items else limit
            ohlcv_weight += math.ceil(effective_items / per_items)
        await self.budget.acquire(ohlcv_weight, priority=priority, capital=capital)
        if meta is not None:
            meta["sent_at_ms"] = int(time.time() * 1000)
        try:
            if is_funding:
                # ccxt has no funding-rate OHLCV; mirror
                # Exchange._fetch_funding_rate_history's candle conversion.
                raw = await asyncio.wait_for(
                    client.fetch_funding_rate_history(pair, since=since_ms, limit=limit),
                    timeout=self._FETCH_TIMEOUT_S,
                )
                return [[x["timestamp"], x["fundingRate"], 0, 0, 0, 0] for x in raw]
            data = await asyncio.wait_for(
                client.fetch_ohlcv(
                    pair,
                    timeframe=timeframe,
                    since=since_ms,
                    limit=limit,
                    params=params,
                ),
                timeout=self._FETCH_TIMEOUT_S,
            )
            return data
        except TimeoutError:
            logger.warning(
                "fetch_ohlcv timed out after %.0fs for %s %s",
                self._FETCH_TIMEOUT_S,
                pair,
                timeframe,
            )
            raise
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RateLimit" in e.__class__.__name__:
                if self._event_log:
                    self._event_log.emit(
                        "rate_limit_429",
                        exchange=self.exchange,
                        pair=pair,
                        timeframe=timeframe,
                    )
                self.budget.trigger_backoff(
                    2.0,
                    event_log=self._event_log,
                    exchange=self.exchange,
                )
            raise

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:  # noqa: S110 - best-effort close during shutdown
                pass


# -------------------------------------------------------------------- stats


@dataclass
class DaemonStats:
    started_monotonic: float = field(default_factory=time.monotonic)
    requests_total: int = 0
    cache_hits: int = 0  # served fully from cache, no fetch
    cache_partial: int = 0  # partial-range: some from cache, some fetched
    cache_misses: int = 0  # nothing in cache, full fetch
    cache_swr: int = 0  # stale-while-revalidate: served stale, refreshed in background
    fetch_errors: int = 0
    active_clients: int = 0
    last_client_disconnect_monotonic: float | None = None
    # Centralized rate limiter stats
    acquire_total: int = 0
    tickers_requests: int = 0
    tickers_cache_hits: int = 0
    tickers_fetches: int = 0
    positions_puts: int = 0
    positions_gets: int = 0
    positions_cache_hits: int = 0
    # PRIME requests from a connection not entitled to the band (served as CRITICAL)
    prime_ineligible: int = 0
    # Connection churn tracking
    total_connects: int = 0
    total_disconnects: int = 0
    peak_clients: int = 0
    short_lived_connections: int = 0

    def uptime_s(self) -> float:
        return time.monotonic() - self.started_monotonic


# -------------------------------------------------------------------- shared caches


@dataclass
class _TickersCacheEntry:
    """Cached tickers result with wall-clock expiry."""

    data: dict
    fetched_at: float  # time.monotonic()
    market_type: str


@dataclass
class _PositionsCacheEntry:
    """Cached positions result pushed by a bot."""

    data: list
    pushed_at: float  # time.monotonic()


def account_cache_key(exchange: str, wallet: str | None) -> tuple[str, str | None]:
    """Cache identity of any ACCOUNT-scoped view: an exchange AND an account address.

    Used by every daemon cache whose content depends on *whose* account is being
    read — positions and balances today. Market data (candles, markets, tickers,
    funding rates, leverage tiers) is identical for every account and is keyed on
    the exchange alone.

    Hyperliquid addresses are case-insensitive hex, so they are lowercased: a bot
    sending a checksummed address and one sending it lowercase are the same
    account and must share one cache entry. ``None`` (a client too old to send its
    address) is its own bucket: it is never mixed with a known address, so an
    unidentified push can never be served to an identified reader.
    """
    w = (wallet or "").strip().lower()
    return (exchange, w or None)


# Historical name, kept because the fleet tooling and tests import it directly.
positions_cache_key = account_cache_key


@dataclass
class _BalancesCacheEntry:
    """Cached balances result pushed by a bot."""

    data: dict
    pushed_at: float  # time.monotonic()


@dataclass
class _MarketsCacheEntry:
    """Cached markets result (one fetch shared by all bots)."""

    data: dict
    fetched_at: float  # time.monotonic()


@dataclass
class _FundingRatesCacheEntry:
    """Cached funding rates (bulk fetch, all pairs)."""

    data: dict
    fetched_at: float  # time.monotonic()


@dataclass
class _LeverageTiersCacheEntry:
    """Cached leverage tiers (bulk fetch, all pairs)."""

    data: dict
    fetched_at: float  # time.monotonic()


# -------------------------------------------------------------------- fleet registry


@dataclass
class BotEntry:
    bot_id: str
    config_file: str
    exchange: str
    trading_mode: str
    strategy: str
    timeframe: str
    pairs_count: int
    dry_run: bool
    api_port: int
    pid: int
    connected_at: float
    last_heartbeat: float
    state: str
    connection_id: int
    # Live bot that asked for the PRIME band (never True for a dry-run bot).
    priority_bot: bool = False


class BotRegistry:
    def __init__(self) -> None:
        self._bots: dict[str, BotEntry] = {}
        self._conn_to_bot: dict[int, str] = {}

    def register(self, bot_id: str, info: dict, conn_id: int) -> BotEntry:
        now = time.monotonic()
        dry_run = bool(info.get("dry_run", False))
        entry = BotEntry(
            bot_id=bot_id,
            config_file=info.get("config_file", ""),
            exchange=info.get("exchange", ""),
            trading_mode=info.get("trading_mode", ""),
            strategy=info.get("strategy", ""),
            timeframe=info.get("timeframe", ""),
            pairs_count=info.get("pairs_count", 0),
            dry_run=dry_run,
            api_port=info.get("api_port", 0),
            pid=info.get("pid", 0),
            connected_at=now,
            last_heartbeat=now,
            state=info.get("state", "initializing"),
            connection_id=conn_id,
            priority_bot=bool(info.get("priority_bot", False)) and not dry_run,
        )
        old = self._bots.get(bot_id)
        if old is not None:
            self._conn_to_bot.pop(old.connection_id, None)
        self._bots[bot_id] = entry
        self._conn_to_bot[conn_id] = bot_id
        return entry

    def is_dry(self, conn_id: int) -> bool:
        """Whether the bot on this connection runs in dry-run mode.
        Unknown connection -> False (treat as live = conservative)."""
        bot_id = self._conn_to_bot.get(conn_id)
        entry = self._bots.get(bot_id) if bot_id else None
        return bool(entry.dry_run) if entry else False

    def has_live_bot(self, exchange: str, trading_mode: str) -> bool:
        """Whether a live bot is connected that keeps this market's cache warm.
        A live bot that did not report its trading mode counts for all of them."""
        return any(
            not b.dry_run and b.exchange == exchange and b.trading_mode in ("", trading_mode)
            for b in self._bots.values()
        )

    def is_priority(self, conn_id: int) -> bool:
        """Whether the bot on this connection registered as a live priority bot."""
        bot_id = self._conn_to_bot.get(conn_id)
        entry = self._bots.get(bot_id) if bot_id else None
        return bool(entry.priority_bot) if entry else False

    def bot_id_of(self, conn_id: int) -> str | None:
        return self._conn_to_bot.get(conn_id)

    def priority_count(self, exchange: str | None = None) -> int:
        return sum(
            1
            for b in self._bots.values()
            if b.priority_bot and (exchange is None or b.exchange == exchange)
        )

    def heartbeat(self, conn_id: int) -> None:
        bot_id = self._conn_to_bot.get(conn_id)
        if bot_id is not None:
            entry = self._bots.get(bot_id)
            if entry is not None:
                entry.last_heartbeat = time.monotonic()

    def update_state(self, conn_id: int, state: str, pairs_count: int = 0) -> None:
        bot_id = self._conn_to_bot.get(conn_id)
        if bot_id is not None:
            entry = self._bots.get(bot_id)
            if entry is not None:
                entry.state = state
                if pairs_count > 0:
                    entry.pairs_count = pairs_count

    def unregister(self, conn_id: int, reason: str = "disconnect") -> BotEntry | None:
        bot_id = self._conn_to_bot.pop(conn_id, None)
        if bot_id is None:
            return None
        return self._bots.pop(bot_id, None)

    def api_port_of(self, bot_id: str) -> int:
        """API port a bot registered with, or 0 when unknown / no API server.

        Read from the REGISTRY, filled at connection time — not from the digest a bot
        pushes. That is the whole point: enriching the digest would force the fleet to
        restart to publish the new field, and grouped restarts trigger 429 bursts.
        """
        entry = self._bots.get(bot_id)
        return int(entry.api_port) if entry else 0

    def get_fleet_status(self) -> list[dict]:
        now = time.monotonic()
        result = []
        for entry in self._bots.values():
            state = entry.state
            uptime = now - entry.connected_at
            if state == "initializing" and uptime > 120:
                state = "running"
            result.append(
                {
                    "bot_id": entry.bot_id,
                    "config_file": entry.config_file,
                    "exchange": entry.exchange,
                    "trading_mode": entry.trading_mode,
                    "strategy": entry.strategy,
                    "timeframe": entry.timeframe,
                    "pairs_count": entry.pairs_count,
                    "dry_run": entry.dry_run,
                    "priority_bot": entry.priority_bot,
                    "api_port": entry.api_port,
                    "pid": entry.pid,
                    "state": state,
                    "uptime_s": round(uptime, 1),
                    "last_heartbeat_ago_s": round(now - entry.last_heartbeat, 1),
                }
            )
        return result

    def count_initializing(self, exchange: str) -> int:
        return sum(
            1 for b in self._bots.values() if b.exchange == exchange and b.state == "initializing"
        )

    @property
    def size(self) -> int:
        return len(self._bots)


# -------------------------------------------------------------------- event log


@dataclass
class FleetEvent:
    ts: float
    event_type: str
    bot_id: str | None
    details: dict


class EventLog:
    _MAX_EVENTS = 10_000

    def __init__(self, persist_path: Path | None = None) -> None:
        self._events: deque[FleetEvent] = deque(maxlen=self._MAX_EVENTS)
        self._persist_path = persist_path
        self._unsaved: list[FleetEvent] = []

    def emit(self, event_type: str, bot_id: str | None = None, **details: Any) -> None:
        event = FleetEvent(
            ts=time.time(),
            event_type=event_type,
            bot_id=bot_id,
            details=details,
        )
        self._events.append(event)
        self._unsaved.append(event)
        logger.info(
            "FLEET_EVENT %s bot=%s %s",
            event_type,
            bot_id or "-",
            details,
        )

    def query(
        self,
        since_ts: float = 0,
        event_types: list[str] | None = None,
        bot_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        result = []
        for evt in reversed(self._events):
            if evt.ts < since_ts:
                break
            if event_types and evt.event_type not in event_types:
                continue
            if bot_id and evt.bot_id != bot_id:
                continue
            result.append(
                {
                    "ts": evt.ts,
                    "event_type": evt.event_type,
                    "bot_id": evt.bot_id,
                    "details": evt.details,
                }
            )
            if len(result) >= limit:
                break
        return result

    def recent_counts(self, window_s: float = 3600) -> dict[str, int]:
        cutoff = time.time() - window_s
        counts: dict[str, int] = {}
        for evt in reversed(self._events):
            if evt.ts < cutoff:
                break
            counts[evt.event_type] = counts.get(evt.event_type, 0) + 1
        return counts

    def flush(self) -> int:
        if not self._persist_path or not self._unsaved:
            return 0
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        n = len(self._unsaved)
        with self._persist_path.open("a") as f:
            for evt in self._unsaved:
                line = json.dumps(
                    {
                        "ts": evt.ts,
                        "type": evt.event_type,
                        "bot": evt.bot_id,
                        "d": evt.details,
                    },
                    separators=(",", ":"),
                )
                f.write(line + "\n")
        self._unsaved.clear()
        return n


# -------------------------------------------------------------------- daemon


class Daemon:
    def __init__(
        self,
        socket_path: str,
        global_cfg: dict,
        exchange_overrides: dict[str, dict] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.global_cfg = global_cfg
        self.exchange_overrides = exchange_overrides or {}
        self.store = CandleStore()
        self.budgets: dict[str, TokenBucket] = {}
        self.fetchers: dict[tuple[str, str], ExchangeFetcher] = {}
        self.coordinator = RequestCoordinator()
        self.stats = DaemonStats()
        # Stale-while-revalidate (SWR) for live OHLCV — see defaults.py.
        self._swr_enabled = bool(global_cfg.get("swr_enabled", True))
        self._swr_max_stale_candles = int(global_cfg.get("swr_max_stale_candles", 8))
        self._swr_dry_max_stale_candles = int(global_cfg.get("swr_dry_max_stale_candles", 20))
        self._swr_dry_refresh_interval_s = float(global_cfg.get("swr_dry_refresh_interval_s", 60))
        self._swr_max_missing_tail_candles = int(global_cfg.get("swr_max_missing_tail_candles", 4))
        self._swr_min_stale_ms = int(global_cfg.get("swr_min_stale_ms", 60000))
        # Priority bots (``shared_ohlcv_cache.priority_bot``): see TokenBucket.PRIME.
        self._prime_reserve_pct = float(
            global_cfg.get("prime_reserve_pct", TokenBucket.DEFAULT_PRIME_RESERVE_PCT)
        )
        self._prime_cap_weight_per_min = float(
            global_cfg.get("prime_cap_weight_per_min", TokenBucket.DEFAULT_PRIME_CAP_WEIGHT_PER_MIN)
        )
        self._prime_global_cap_weight_per_min = float(
            global_cfg.get("prime_global_cap_weight_per_min", 0.0)
        )
        self._prime_swr_max_stale_candles = int(global_cfg.get("prime_swr_max_stale_candles", 1))
        self._prime_acquire_max_wait_s = float(global_cfg.get("prime_acquire_max_wait_s", 100.0))
        self._prime_sync_fill_max_s = float(global_cfg.get("prime_sync_fill_max_s", 5.0))
        self._prime_sync_fill_window_s = float(global_cfg.get("prime_sync_fill_window_s", 30.0))
        # bot id -> monotonic time of its last synchronous fill (see ``_handle_fetch``)
        self._prime_sync_fill_at: dict[str, float] = {}
        self._swr_inflight: set = set()  # series keys with a background refresh pending
        self._swr_tasks: set = set()  # strong refs so background tasks aren't GC'd
        self._open_pos_memo: dict[str, tuple[float, set]] = {}  # exchange -> (ts, symbols)
        self.persistence = (
            FeatherPersistence(
                root=Path(global_cfg.get("persistence_path", "")),
                store=self.store,
            )
            if global_cfg.get("persistence_path")
            else None
        )
        self.registry = BotRegistry()
        events_path = Path(global_cfg.get("persistence_path", "")) / "fleet_events.jsonl"
        # Per-bot digests, keyed by bot_id. Bounded by the fleet size, not by time: a
        # bot replaces its own entry on every push, so this cannot grow unbounded.
        self._summaries: dict[str, dict[str, Any]] = {}
        self.event_log = EventLog(
            persist_path=events_path if global_cfg.get("persistence_path") else None,
        )
        self._next_conn_id = 0
        self._server: asyncio.base_events.Server | None = None
        self._shutdown_event = asyncio.Event()
        self._idle_shutdown_s = float(global_cfg.get("idle_daemon_shutdown_s", 600))
        self._max_candles_per_series = int(global_cfg.get("max_candles_per_series", 5000))
        self._flush_interval_s = float(global_cfg.get("flush_interval_s", 30))
        self._pending_fetches = 0
        self._peak_pending = 0
        # La profondeur de file est journalisee au TEMPS, pas au compteur :
        # cf. `_maybe_log_queue_depth`.
        self._queue_depth_logged_at = 0.0
        self._queue_depth_high_water = 0
        # Shared caches for centralized rate limiting
        self._tickers_cache: dict[str, _TickersCacheEntry] = {}
        self._tickers_ttl_s = float(global_cfg.get("tickers_cache_ttl_s", 30.0))
        self._tickers_inflight: dict[str, asyncio.Event] = {}
        # Keyed by (exchange, wallet_address): the fleet is NOT guaranteed to be
        # one address. A bot on a Hyperliquid sub-account must never be served the
        # master wallet's positions (nor teach the fleet its own) — that fabricates
        # external_close on live positions in every direction.
        self._positions_cache: dict[tuple[str, str | None], _PositionsCacheEntry] = {}
        # Default raised 3.0 -> 15.0: all bots share one wallet, so coalescing
        # fetch_positions to ~1 real API call per TTL window across the whole
        # fleet cuts positions rate-limit pressure without risking staleness
        # (bot side still forces a fresh CRITICAL fetch past 45s when holding).
        self._positions_ttl_s = float(global_cfg.get("positions_cache_ttl_s", 15.0))
        self._positions_inflight: dict[tuple[str, str | None], asyncio.Event] = {}
        # Phase 5: central positions fetcher. Learn (exchange -> wallet address)
        # from positions_get requests; a background task fetches clearinghouseState
        # (public /info, address-only) per target and keeps _positions_cache warm.
        # Default True: the central fetcher is dormant until a bot teaches it a
        # (exchange -> wallet) target via positions_get, so enabling it by default
        # is a no-op until an updated bot connects — and it sidesteps the respawn
        # race (whichever bot respawns the daemon may still run old client code).
        self._positions_daemon_fetch_enabled = bool(
            global_cfg.get("positions_daemon_fetch_enabled", True)
        )
        self._positions_daemon_fetch_interval_s = float(
            global_cfg.get("positions_daemon_fetch_interval_s", 10.0)
        )
        # (exchange, wallet) -> wallet_address. One entry per distinct address in the
        # fleet, so the central fetcher refreshes every account, not just the last one
        # that spoke.
        self._positions_fetch_targets: dict[tuple[str, str], str] = {}
        self._positions_fetch_clients: dict[tuple[str, str], Any] = {}  # ccxt (address-only)
        # Keyed by (exchange, wallet_address) for the same reason as positions: a
        # balance is an ACCOUNT reading, not a market reading. Keyed on the exchange
        # alone, a bot moved to a Hyperliquid sub-account was served the master
        # wallet's equity (and its foreign currencies), so every sizing decision it
        # made was computed against money it does not control.
        self._balances_cache: dict[tuple[str, str | None], _BalancesCacheEntry] = {}
        self._balances_ttl_s = float(global_cfg.get("balances_cache_ttl_s", 5.0))
        self._balances_inflight: dict[tuple[str, str | None], asyncio.Event] = {}
        self._markets_cache: dict[str, _MarketsCacheEntry] = {}
        self._markets_ttl_s = float(global_cfg.get("markets_cache_ttl_s", 3600.0))
        self._markets_inflight: dict[str, asyncio.Event] = {}
        # Cooldown after a failed markets fetch. Without it every waiting bot starts
        # its own fetch as soon as one fails, and the fleet stampedes the exchange.
        # A bot gives up on `acquire` after 120s and then rate-limits ITSELF, assuming a
        # small fleet. That self-granted budget is what actually overshoots the exchange
        # limit. Shedding before the client's timeout keeps refusals on the safe path:
        # the bot raises DDosProtection instead of calling ccxt unmetered.
        self._acquire_max_wait_s = float(global_cfg.get("acquire_max_wait_s", 90.0))
        # Un rafraichissement de marches lent bloquait le bot pendant tout son delai
        # client (240 s). Sur un pas de 5 min, cela fait sauter ~4 bougies sur TOUTES
        # les paires d'un coup, a chaque expiration du TTL : mesure le 2026-09-09,
        # deux heures consecutives a 77 % de captation contre 92 % en regime normal.
        # Passe ce delai, on sert l'entree perimee et la recuperation continue en fond.
        self._markets_max_wait_s = float(global_cfg.get("markets_max_wait_s", 20.0))
        # Recuperations de marches passees en fond apres avoir servi du perime. Sans ce
        # registre, le bloc finally retire le marqueur "en cours" pendant que la tache
        # tourne encore : la requete suivante n'en voit aucune et en lance une NOUVELLE.
        # Avec 36 bots, cela declenche une tempete sur l'appel le plus lourd de la place.
        self._markets_bg: dict[str, asyncio.Task] = {}
        self._markets_failed_at: dict[str, float] = {}
        self._markets_retry_cooldown_s = float(global_cfg.get("markets_retry_cooldown_s", 60.0))
        self._funding_rates_cache: dict[str, _FundingRatesCacheEntry] = {}
        self._funding_rates_ttl_s = float(global_cfg.get("funding_rates_cache_ttl_s", 300.0))
        self._funding_rates_inflight: dict[str, asyncio.Event] = {}
        self._leverage_tiers_cache: dict[str, _LeverageTiersCacheEntry] = {}
        self._leverage_tiers_ttl_s = float(global_cfg.get("leverage_tiers_cache_ttl_s", 3600.0))
        self._leverage_tiers_inflight: dict[str, asyncio.Event] = {}

    # --------- helpers

    def _exchange_cfg(self, exchange: str) -> dict:
        return resolve_exchange_config(
            exchange,
            self.exchange_overrides.get(exchange),
        )

    def _get_budget(self, exchange: str) -> TokenBucket:
        b = self.budgets.get(exchange)
        if b is None:
            ex_cfg = self._exchange_cfg(exchange)
            b = TokenBucket(
                rate_per_s=ex_cfg.get("rate_per_s", 5),
                burst=ex_cfg.get("burst", 10),
                weight_mode=ex_cfg.get("weight_mode", False),
                weight_budget_per_min=int(ex_cfg.get("weight_budget_per_min", 0)),
                exchange=exchange,
                prime_reserve_pct=self._prime_reserve_pct,
                prime_cap_weight_per_min=self._prime_cap_weight_per_min,
                prime_global_cap_weight_per_min=self._prime_global_cap_weight_per_min,
            )
            b.prime_enabled = self.registry.priority_count(exchange) > 0
            self.budgets[exchange] = b
        return b

    def _sync_prime_state(self) -> None:
        """Arm (or disarm) the PRIME reserve of each bucket from the live priority bots.

        With no priority bot connected the buckets keep their historical 80 % gate, so the
        feature is inert until a bot asks for it and reverts when the last one leaves.
        """
        for exchange, bucket in self.budgets.items():
            enabled = self.registry.priority_count(exchange) > 0
            if enabled != bucket.prime_enabled:
                bucket.prime_enabled = enabled
                logger.info(
                    "PRIME reserve %s for %s (gate %.0f%% of the weight budget)",
                    "armed" if enabled else "disarmed",
                    exchange,
                    bucket.gate_ratio * 100,
                )

    def _bot_key(self, conn_id: int) -> str:
        return self.registry.bot_id_of(conn_id) or f"conn{conn_id}"

    def _is_prime_bot(self, req: dict, conn_id: int) -> bool:
        """Whether this request comes from a live bot entitled to the PRIME band."""
        if self.registry.is_dry(conn_id):
            return False
        return self.registry.is_priority(conn_id) or bool(req.get("prime"))

    def _resolve_priority(self, req: dict, conn_id: int, default: int) -> int:
        """Requested band, with PRIME granted only to a live priority bot.

        A dry-run bot, or a connection that never said it is a priority bot, is served as
        CRITICAL when it asks for PRIME: still ahead of the fleet, never refused.
        """
        priority = int(req.get("priority", default))
        if priority >= TokenBucket.CRITICAL:
            return priority
        if self._is_prime_bot(req, conn_id):
            return TokenBucket.PRIME
        self.stats.prime_ineligible += 1
        return TokenBucket.CRITICAL

    @property
    def _ratelimit_state_path(self) -> str:
        return self.socket_path + ".ratelimit.json"

    def _save_rate_limit_state(self) -> None:
        """Persist all TokenBucket states to disk."""
        if not self.budgets:
            return
        state = {}
        for exchange, bucket in self.budgets.items():
            state[exchange] = bucket.save_state()
        try:
            tmp = self._ratelimit_state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, self._ratelimit_state_path)
        except Exception as e:
            logger.warning("failed to save rate-limit state: %s", e)

    def _load_rate_limit_state(self) -> None:
        """Restore TokenBucket states from disk on startup."""
        path = self._ratelimit_state_path
        if not os.path.exists(path):
            return
        try:
            with open(path) as f:
                state = json.load(f)
            # Check staleness: if saved > 120s ago, discard
            for exchange, bucket_state in state.items():
                saved_at = bucket_state.get("saved_at", 0)
                age = time.time() - saved_at
                if age > 120.0:
                    logger.info(
                        "discarding stale rate-limit state for %s (%.0fs old)",
                        exchange,
                        age,
                    )
                    continue
                bucket = self._get_budget(exchange)
                bucket.load_state(bucket_state)
        except Exception as e:
            logger.warning("failed to load rate-limit state: %s", e)

    def _get_weight(self, exchange: str, op: str) -> float:
        """Resolve the API weight for a given operation on an exchange."""
        ex_cfg = self._exchange_cfg(exchange)
        wmap = ex_cfg.get("weight_map")
        if wmap:
            return float(wmap.get(op, 1.0))
        return 1.0

    def _collect_budget_stats(self) -> dict:
        """Aggregate token bucket state across all exchanges for stats op."""
        result: dict = {}
        for exchange, bucket in self.budgets.items():
            now = time.monotonic()
            backoff_remaining = max(0.0, bucket._backoff_until - now)
            q_depths = {"prime": 0, "critical": 0, "high": 0, "normal": 0, "low": 0}
            # Waiters abandoned by their client are swept on a timer, so the raw
            # depth over-reports what is really waiting between two sweeps.
            q_live = {"prime": 0, "critical": 0, "high": 0, "normal": 0, "low": 0}
            prio_names = {-1: "prime", 0: "critical", 1: "high", 2: "normal", 3: "low"}
            for waiter in bucket._waiters:
                prio_name = prio_names.get(waiter[0], "low")
                q_depths[prio_name] += 1
                if not waiter[4].done():
                    q_live[prio_name] += 1
            budget_entry: dict[str, Any] = {
                "tokens_available": round(bucket.tokens_available, 2),
                "tokens_max": bucket.burst,
                "refill_rate": round(bucket.rate_per_s, 2),
                "weight_mode": bucket.weight_mode,
                "backoff_active": bucket.backoff_active,
                "backoff_factor": round(bucket._backoff_factor, 2),
                "backoff_remaining_s": round(backoff_remaining, 1),
                "queue_depths": q_depths,
                "queue_live_depths": q_live,
                "bands": bucket.band_stats(),
                "prime": {
                    "armed": bucket.prime_enabled,
                    "gate_pct": round(bucket.gate_ratio * 100, 1),
                    "reserve_pct": round(bucket.prime_reserve_pct * 100, 1),
                    "cap_weight_per_min": bucket.prime_cap_weight_per_min,
                    "global_cap_weight_per_min": bucket.prime_global_cap,
                    "global_demotions": bucket.prime_global_demotions,
                    "demotions": bucket.prime_demotions,
                    "demotions_by_bot": dict(bucket.prime_demotions_by_bot),
                    "weight_by_bot": {
                        k: round(v, 1) for k, v in bucket.prime_weight_by_bot.items()
                    },
                },
                "starvation_yields": bucket.starvation_yields,
                "starvation_grant_interval": bucket.starvation_grant_interval,
                "reaped_count": bucket.reaped_count,
                "shed_count": bucket.shed_count,
                "queued_during_backoff": bucket.queued_during_backoff,
                "backoff_count": bucket.backoff_count,
                "consecutive_backoffs": bucket._consecutive_backoffs,
                "current_backoff_label": bucket._current_backoff_label or "none",
                "current_shed_threshold": bucket._current_shed_threshold,
                "current_backoff_duration_s": (
                    bucket._BACKOFF_LEVELS[
                        min(bucket._consecutive_backoffs - 1, len(bucket._BACKOFF_LEVELS) - 1)
                    ][0]
                    if bucket._consecutive_backoffs > 0
                    else 0
                ),
            }
            if bucket.weight_mode:
                budget_entry["weight_used_last_min"] = round(bucket.weight_used_last_min, 1)
                budget_entry["weight_budget_per_min"] = bucket.weight_budget_per_min
                budget_entry["weight_utilization_pct"] = (
                    round(bucket.weight_used_last_min / bucket.weight_budget_per_min * 100, 1)
                    if bucket.weight_budget_per_min > 0
                    else 0.0
                )
            result[f"budget_{exchange}"] = budget_entry
        if len(self.budgets) == 1:
            only_key = next(iter(result))
            for k, v in result[only_key].items():
                result[k] = v
        return result

    def _get_fetcher(self, exchange: str, trading_mode: str) -> ExchangeFetcher:
        k = (exchange, trading_mode)
        f = self.fetchers.get(k)
        if f is None:
            ex_cfg = self._exchange_cfg(exchange)
            f = ExchangeFetcher(
                exchange,
                trading_mode,
                self._get_budget(exchange),
                event_log=self.event_log,
                weight_map=ex_cfg.get("weight_map"),
            )
            self.fetchers[k] = f
        return f

    # --------- fetch handler

    @staticmethod
    def _is_server_error(exc: Exception) -> bool:
        """Return True if the exception looks like a transient 500/503."""
        msg = str(exc)
        return (
            "500" in msg
            or "Internal Server Error" in msg
            or "503" in msg
            or "Service Unavailable" in msg
        )

    @staticmethod
    def _is_rate_limit(exc: Exception) -> bool:
        """Return True if the exception is a 429 / rate-limit rejection."""
        msg = str(exc)
        return (
            "429" in msg
            or "Too Many Requests" in msg
            or "RateLimitExceeded" in msg
            or "DDoSProtection" in msg
        )

    @staticmethod
    def _log_missing_marked(
        series: CandleSeries, chunk: Gap, data: list, fetched_at_ms: int
    ) -> None:
        """Say so when a refetch did not return a candle that was marked partial.

        The marker is cleared anyway (merge's `covered`) so it cannot loop; this only
        makes the case visible, e.g. a delisted pair or a window the exchange trims.
        """
        if not series.partial_ts:
            return
        got = {int(r[0]) for r in data}
        grace = PARTIAL_GRACE_MS + series.tf_ms
        missing = [
            t
            for t in series.partial_ts
            if chunk.start_ms <= t < chunk.end_ms and t + grace <= fetched_at_ms and t not in got
        ]
        if missing:
            logger.info(
                "refetch of %s %s [%d..%d): %d marked candle(s) not returned (first %d)",
                series.pair,
                series.timeframe,
                chunk.start_ms,
                chunk.end_ms,
                len(missing),
                min(missing),
            )

    async def _fetch_chunk(
        self,
        series: CandleSeries,
        chunk: Gap,
        exchange_cfg: dict,
        priority: int = TokenBucket.NORMAL,
        capital: float = 0.0,
    ) -> None:
        """Execute one exchange fetch and merge the result into `series`."""
        fetcher = self._get_fetcher(series.exchange, series.trading_mode)
        limit = chunk.n_candles(series.tf_ms)
        # Ccxt generally returns <= limit candles; never go over the
        # exchange's documented max_candles_per_call.
        max_per_call = int(exchange_cfg.get("max_candles_per_call", 1000))
        limit = min(limit, max_per_call) if limit else max_per_call

        max_retries = 3
        last_exc: Exception | None = None
        # Which candles had closed is judged when the request leaves, i.e. after
        # the rate-limiter wait (fetch_ohlcv fills sent_at_ms); this is the
        # fallback should a fetcher not report it.
        meta: dict = {}
        fetched_at_ms = int(time.time() * 1000)
        # A refetch of a window that is entirely in the past must not be asked,
        # nor billed, as since..now.
        until_ms = chunk.end_ms if chunk.end_ms <= fetched_at_ms else None
        for attempt in range(max_retries + 1):
            try:
                data = await fetcher.fetch_ohlcv(
                    pair=series.pair,
                    timeframe=series.timeframe,
                    since_ms=chunk.start_ms,
                    limit=limit,
                    candle_type=series.candle_type,
                    priority=priority,
                    capital=capital,
                    until_ms=until_ms,
                    meta=meta,
                )
                fetched_at_ms = int(meta.get("sent_at_ms", fetched_at_ms))
                break  # success
            except Exception as e:
                last_exc = e
                # Only retry on transient server errors (500/503),
                # not on rate-limits (handled by TokenBucket) or other errors.
                if attempt < max_retries and self._is_server_error(e):
                    delay = 2 ** (attempt + 1)  # 2s, 4s, 8s
                    logger.warning(
                        "chunk fetch attempt %d/%d failed with server error "
                        "%s %s [%d..%d): %s — retrying in %ds",
                        attempt + 1,
                        max_retries + 1,
                        series.pair,
                        series.timeframe,
                        chunk.start_ms,
                        chunk.end_ms,
                        e,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                # A 429 here means the token bucket let through more weight
                # than the IP budget allows (the weight model can under-count).
                # Feed it back into the adaptive backoff so the whole fleet
                # throttles, otherwise these leaked 429s never slow anything.
                if self._is_rate_limit(e):
                    self._get_budget(series.exchange).trigger_backoff(
                        2.0,
                        event_log=self.event_log,
                        exchange=series.exchange,
                    )
                # Non-retryable error or last attempt exhausted
                self.stats.fetch_errors += 1
                logger.warning(
                    "chunk fetch failed %s %s [%d..%d): %s: %s",
                    series.pair,
                    series.timeframe,
                    chunk.start_ms,
                    chunk.end_ms,
                    e.__class__.__name__,
                    e,
                )
                raise
        else:
            # All retries exhausted (should not normally reach here since
            # the last iteration raises, but guard defensively)
            self.stats.fetch_errors += 1
            raise last_exc  # type: ignore[misc]

        # funding rates are never partial.
        track = series.candle_type != "funding_rate"
        covered = (chunk.start_ms, chunk.end_ms)
        if track:
            self._log_missing_marked(series, chunk, data, fetched_at_ms)

        if not data:
            if track:
                series.merge([], fetched_at_ms=fetched_at_ms, covered=covered)
            return

        # Detect historic boundary: first returned ts is well past what we
        # asked for AND we got fewer than requested → earliest available.
        first_ts = int(data[0][0])
        tolerance_ms = series.tf_ms  # allow 1 candle of slack
        if (
            series.earliest_available_ts is None
            and first_ts > chunk.start_ms + tolerance_ms
            and len(data) < limit
        ):
            series.earliest_available_ts = first_ts
            logger.info(
                "detected earliest_available_ts=%d for %s %s",
                first_ts,
                series.pair,
                series.timeframe,
            )

        series.merge(
            data,
            fetched_at_ms=fetched_at_ms if track else None,
            covered=covered if track else None,
        )

        # Trim if we've grown past the cap
        series.trim_to(self._max_candles_per_series)

    # Added to the capital of a priority bot's candle requests so that, inside a band, they
    # sort ahead of the fleet's (the heap key is ``(priority, -capital, counter)``).
    _PRIME_CAPITAL_BONUS = 1e9

    async def _handle_fetch(self, req: dict, conn_id: int = 0) -> dict:
        t0 = time.monotonic()
        self.stats.requests_total += 1
        exchange = req["exchange"]
        trading_mode = req.get("trading_mode", "spot")
        pair = req["pair"]
        timeframe = req["timeframe"]
        candle_type = req.get("candle_type") or trading_mode
        since_ms = req.get("since_ms")
        limit = int(req.get("limit") or 500)
        tf_ms = tf_to_ms(timeframe)
        priority = self._resolve_priority(req, conn_id, TokenBucket.NORMAL)
        capital = float(req.get("capital", 0.0))
        # The candles of a priority bot are not PRIME (the budget cannot afford a hundred
        # REST candle reads ahead of the fleet's orders) but they lead THEIR band: the
        # capital tie-break of the heap is made to rank them first. Not in CRITICAL or
        # above: there the bonus would put a candle read ahead of other bots' orders and
        # stops, which share that band and are ranked by capital.
        prime_bot = self._is_prime_bot(req, conn_id)
        if prime_bot and priority > TokenBucket.CRITICAL:
            capital += self._PRIME_CAPITAL_BONUS

        series = self.store.get_or_create(
            exchange,
            trading_mode,
            pair,
            timeframe,
            candle_type,
            tf_ms,
        )
        ex_cfg = self._exchange_cfg(exchange)
        refresh_overlap = int(ex_cfg.get("refresh_overlap_candles", 3))

        is_live = since_ms is None
        # Compute requested range (half-open end)
        if is_live:
            now_ms = int(time.time() * 1000)
            end_ms = ((now_ms // tf_ms) + 1) * tf_ms
            start_ms = end_ms - limit * tf_ms
        else:
            start_ms = (int(since_ms) // tf_ms) * tf_ms
            end_ms = start_ms + limit * tf_ms
            # Clamp to the current candle boundary: a large limit on a big
            # timeframe (e.g. 5000 x 1d) otherwise yields a far-future end,
            # and the exchange 500s on future ranges (retried every cycle).
            now_end_ms = ((int(time.time() * 1000) // tf_ms) + 1) * tf_ms
            end_ms = min(end_ms, now_end_ms)

        # A bot may declare the timeframe it actually trades on as "hot" (see
        # OhlcvCacheClient.hot_timeframes): its background refresh then runs in
        # the HIGH lane instead of LOW.
        is_hot = is_live and bool(req.get("hot"))

        # Fast-path for live: if we refreshed within the current tf window
        # AND the cache fully covers the requested range, just serve it.
        # Note the coverage test below already anchors this on the candle
        # boundary: `range_end_ms >= end_ms - tf_ms` demands the candle that is
        # currently forming, which only a refresh made INSIDE the current period
        # can have brought in. So a new candle always re-opens the gap path, and
        # the whole delay a live bot sees is how long the resulting refresh
        # waits in the rate-limit queue — which is what `hot` addresses below.
        now_wall_ms = int(time.time() * 1000)
        # Cached candles that were stored while forming and have closed since:
        # they must be refetched, wherever they sit in the series.
        if not series.partial_scanned:
            self._scan_legacy_partials(series, now_wall_ms)
        stale_ts = series.closed_partials(now_wall_ms, start_ms, end_ms)
        if is_live and stale_ts and refresh_overlap and series.range_end_ms is not None:
            # The last `refresh_overlap` candles of the cached tail are refetched
            # for free by the suffix gap of the next candle close: flagging them
            # here would cost one extra background fetch per series per candle.
            overlap_start = (series.range_end_ms // tf_ms + 1 - refresh_overlap) * tf_ms
            stale_ts = [t for t in stale_ts if t < overlap_start]
        if (
            is_live
            and not stale_ts
            and series.last_live_refresh_wall_ms > 0
            and (now_wall_ms - series.last_live_refresh_wall_ms) < tf_ms
            and series.range_start_ms is not None
            and series.range_end_ms is not None
            and series.range_start_ms <= start_ms
            and series.range_end_ms >= (end_ms - tf_ms)
        ):
            series.hits += 1
            self.stats.cache_hits += 1
            return self._ok(
                req["req_id"],
                series,
                start_ms,
                end_ms,
                t0,
                served_from="cache",
            )

        gaps = compute_gaps(
            requested_start_ms=start_ms,
            requested_end_ms=end_ms,
            cached_start_ms=series.range_start_ms,
            cached_end_ms=series.range_end_ms,
            tf_ms=tf_ms,
            refresh_overlap_candles=refresh_overlap if is_live else 0,
            earliest_available_ts=series.earliest_available_ts,
            stale_ts=stale_ts,
        )

        if not gaps:
            series.hits += 1
            self.stats.cache_hits += 1
            return self._ok(
                req["req_id"],
                series,
                start_ms,
                end_ms,
                t0,
                served_from="cache",
            )

        had_any_cache = series.n_candles > 0

        # Stale-while-revalidate: gaps exist, but if we already hold a
        # reasonably-fresh cached copy and only the recent tail is missing,
        # serve the cache NOW and fill the gap in the BACKGROUND instead of
        # blocking the client behind a deep token-bucket queue (which would
        # blow past client_timeout_s and freeze the bot's whole cycle — the
        # "CacheTimedOut / slow cycle: 240s candles" storm at fleet scale).
        is_dry = self.registry.is_dry(conn_id)
        # Dry bots tolerate more staleness: they piggyback on the cache the live
        # bots keep warm and should almost never spend fetch budget themselves.
        stale_candles = self._swr_dry_max_stale_candles if is_dry else self._swr_max_stale_candles
        fleet_serve_cap_ms = max(stale_candles * tf_ms, self._swr_min_stale_ms)
        # A priority bot's hot series is served at most one closed candle late.
        prime_hot = prime_bot and is_hot
        if prime_hot:
            stale_candles = min(stale_candles, self._prime_swr_max_stale_candles)
        serve_cap_ms = max(stale_candles * tf_ms, self._swr_min_stale_ms)

        def _within_swr(cap_ms: int) -> bool:
            return bool(
                is_live
                and self._swr_enabled
                # Loaded from disk: fill the downtime gap before serving stale again.
                and not series.needs_sync_refresh
                and had_any_cache
                and series.range_start_ms is not None
                and series.range_start_ms <= start_ms
                and series.range_end_ms is not None
                and series.range_end_ms >= end_ms - self._swr_max_missing_tail_candles * tf_ms
                # Freshness from the DATA itself (populated on disk-load too). Serve
                # stale up to the cap; beyond it fetch synchronously so we never
                # serve ancient candles.
                and series.range_end_ms >= now_wall_ms - cap_ms
            )

        if _within_swr(serve_cap_ms):
            # While a live bot is connected, only LIVE bots drive background
            # refreshes: the dry bots (majority of the fleet) piggyback on the cache
            # the live bots keep warm, so they stop consuming the scarce IP fetch
            # budget entirely (without one: see the elif below). Refreshes for pairs
            # the fleet holds an OPEN POSITION on get HIGH priority so the limited
            # budget keeps position-bearing series the freshest.
            if not is_dry:
                # Builder-dex (HIP-3) pairs are niche: each is the sole concern of
                # one dedicated live bot, they are few, and only live bots drive
                # these refreshes — so the extra budget is negligible. Served stale
                # here means that bot generates entry signals on hours-old candles
                # (it never holds an open position on the pair until it enters, so
                # the open-position rule below can never lift it out of LOW, where
                # it loses the rate budget to the fleet's flood). Keep them HIGH.
                is_builder_dex = exchange == "hyperliquid" and "-" in pair.split("/", 1)[0]
                # `is_hot`: the requesting live bot trades this timeframe. At LOW
                # these refreshes lose every arbitration to the fleet's constant
                # NORMAL-priority warmup traffic (each bot restart re-fetches its
                # whole history), which is what left crypto 5m series 2-4 candles
                # behind while HIP-3 series — already HIGH — stayed within one.
                refresh_prio = (
                    TokenBucket.HIGH
                    if (is_builder_dex or is_hot or pair in self._open_position_symbols(exchange))
                    else TokenBucket.LOW
                )
                self._schedule_swr_refresh(
                    series,
                    exchange,
                    trading_mode,
                    pair,
                    timeframe,
                    candle_type,
                    gaps,
                    ex_cfg,
                    tf_ms,
                    refresh_prio,
                )
            elif not self.registry.has_live_bot(exchange, trading_mode):
                # Nobody keeps this cache warm: the dry bot drives the refresh itself,
                # always LOW and throttled per series.
                now_mono = time.monotonic()
                if now_mono - series.last_dry_refresh >= self._swr_dry_refresh_interval_s:
                    series.last_dry_refresh = now_mono
                    self._schedule_swr_refresh(
                        series,
                        exchange,
                        trading_mode,
                        pair,
                        timeframe,
                        candle_type,
                        gaps,
                        ex_cfg,
                        tf_ms,
                        TokenBucket.LOW,
                    )
            series.hits += 1
            self.stats.cache_swr += 1
            return self._ok(req["req_id"], series, start_ms, end_ms, t0, served_from="stale")

        fill = self._fill_chunks(
            series,
            exchange,
            trading_mode,
            pair,
            timeframe,
            candle_type,
            gaps,
            ex_cfg,
            tf_ms,
            priority,
            capital,
        )
        if prime_hot and had_any_cache and _within_swr(fleet_serve_cap_ms):
            # Too stale for a priority bot, but still inside what ANY bot would be served
            # stale (the fleet's SWR envelope): only there can the bot be given the stale
            # series and a background fill. Outside it (older than the fleet cap, or
            # fewer candles cached than requested) it waits for its fill like every bot:
            # a priority bot must never get less data than a normal one.
            #
            # The client sends its requests one after the
            # other on one connection, so a synchronous wait stacks: twenty stale series at
            # a few seconds each would hold the bot's cycle for minutes. Hence a budget per
            # bot: ONE synchronous fill (at most ``prime_sync_fill_max_s``) per
            # ``prime_sync_fill_window_s``; the other stale series are served stale and
            # filled in the background, as for any bot.
            fill_task = asyncio.ensure_future(fill)
            bot_key = self._bot_key(conn_id)
            now_mono = time.monotonic()
            last_sync = self._prime_sync_fill_at.get(bot_key)
            if last_sync is not None and now_mono - last_sync < self._prime_sync_fill_window_s:
                done: set = set()
            else:
                self._prime_sync_fill_at[bot_key] = now_mono
                done, _ = await asyncio.wait({fill_task}, timeout=self._prime_sync_fill_max_s)
            if not done:
                self._swr_tasks.add(fill_task)
                fill_task.add_done_callback(self._swr_tasks.discard)
                series.hits += 1
                self.stats.cache_swr += 1
                logger.info(
                    "priority bot fill of %s %s not served synchronously (budget: one per "
                    "%.0fs, at most %.0fs) — serving stale, filling in the background",
                    pair,
                    timeframe,
                    self._prime_sync_fill_window_s,
                    self._prime_sync_fill_max_s,
                )
                return self._ok(req["req_id"], series, start_ms, end_ms, t0, served_from="stale")
            errors, shed_errors = fill_task.result()
        else:
            errors, shed_errors = await fill

        if is_live and errors == 0:
            series.last_live_refresh_wall_ms = int(time.time() * 1000)
            series.needs_sync_refresh = False

        served_from: str
        if had_any_cache and errors == 0:
            series.misses += 1  # partial counts as miss from the series' POV
            self.stats.cache_partial += 1
            served_from = "partial"
        else:
            series.misses += 1
            self.stats.cache_misses += 1
            served_from = "fetch"

        data_rows = series.slice_range(start_ms, end_ms)
        # `.size`, jamais `not data_rows` : slice_range rend un ndarray, dont la
        # valeur de verite leve ValueError des qu'il a plus d'un element.
        if data_rows.size == 0 and errors:
            if shed_errors > 0:
                err_type = "RateLimitShed"
                err_msg = f"{errors} chunk(s) shed during backoff, no cached data"
            else:
                err_type = "FetchFailed"
                err_msg = f"{errors} chunk(s) failed, no cached data"
            return {
                "req_id": req["req_id"],
                "ok": False,
                "pair": pair,
                "timeframe": timeframe,
                "candle_type": candle_type,
                "error_type": err_type,
                "error_message": err_msg,
                "latency_ms": (time.monotonic() - t0) * 1000,
            }

        return {
            "req_id": req["req_id"],
            "ok": True,
            "pair": pair,
            "timeframe": timeframe,
            "candle_type": candle_type,
            "data": data_rows,
            "drop_incomplete": True if candle_type != "funding_rate" else False,
            "served_from": served_from,
            "latency_ms": (time.monotonic() - t0) * 1000,
        }

    def _scan_legacy_partials(self, series: CandleSeries, now_ms: int) -> None:
        """One-off: flag the frozen candles of a series persisted before partial_ts.

        Done by the daemon itself, from the finer series in its own store, so no
        offline tool has to race the daemon (which relaunches on demand).
        """
        series.partial_scanned = True
        finer = self.store.finer_than(series)
        if series.candle_type == "funding_rate":
            return
        found = detect_frozen(series, finer, now_ms)
        if found:
            series.partial_ts |= found
            series.dirty = True  # persist the markers; nothing to write otherwise
            logger.info(
                "legacy partial scan: %s %s flagged %d frozen candle(s) for refetch",
                series.pair,
                series.timeframe,
                len(found),
            )

    def _ok(
        self,
        req_id: str,
        series: CandleSeries,
        start_ms: int,
        end_ms: int,
        t0: float,
        served_from: str,
    ) -> dict:
        return {
            "req_id": req_id,
            "ok": True,
            "pair": series.pair,
            "timeframe": series.timeframe,
            "candle_type": series.candle_type,
            "data": series.slice_range(start_ms, end_ms),
            "drop_incomplete": True if series.candle_type != "funding_rate" else False,
            "served_from": served_from,
            "latency_ms": (time.monotonic() - t0) * 1000,
        }

    async def _fill_chunks(
        self,
        series,
        exchange: str,
        trading_mode: str,
        pair: str,
        timeframe: str,
        candle_type: str,
        gaps,
        ex_cfg: dict,
        tf_ms: int,
        priority: int,
        capital: float,
    ) -> tuple[int, int]:
        """Fetch the missing `gaps` for a series through the coordinator +
        token bucket. Shared by the synchronous fetch path and the SWR
        background refresh. Returns (errors, shed_errors)."""
        max_chunk = int(ex_cfg.get("max_candles_per_call", 1000))
        chunks: list[Gap] = []
        for g in gaps:
            chunks.extend(chunk_gap(g, max_chunk, tf_ms))
        errors = 0
        shed_errors = 0
        for chunk in chunks:
            key = (
                exchange,
                trading_mode,
                pair,
                timeframe,
                candle_type,
                chunk.start_ms,
                chunk.end_ms,
            )

            async def _do_fetch(c=chunk):
                await self._fetch_chunk(
                    series,
                    c,
                    ex_cfg,
                    priority=priority,
                    capital=capital,
                )

            try:
                await self.coordinator.run(key, _do_fetch)
            except RateLimitShed:
                errors += 1
                shed_errors += 1
            except Exception:
                errors += 1
        return errors, shed_errors

    def _open_position_symbols(self, exchange: str) -> set:
        """Symbols the fleet currently holds an open position on, from the
        phase-5 central positions cache. Memoised for a few seconds so it's
        cheap to consult on every fetch. Empty set if positions unknown."""
        now = time.monotonic()
        cached = self._open_pos_memo.get(exchange)
        if cached is not None and (now - cached[0]) < 5.0:
            return cached[1]
        syms: set = set()
        # Union over every account known on this exchange: this drives OHLCV fetch
        # priority, where covering one address too many is harmless and missing one
        # would de-prioritise a pair a bot actually holds.
        for (ex_id, _wallet), entry in self._positions_cache.items():
            if ex_id != exchange:
                continue
            for p in entry.data:
                try:
                    if p.get("contracts") and float(p.get("contracts") or 0) != 0:
                        sym = p.get("symbol")
                        if sym:
                            syms.add(sym)
                except (TypeError, ValueError):
                    continue
        self._open_pos_memo[exchange] = (now, syms)
        return syms

    def _schedule_swr_refresh(
        self,
        series,
        exchange: str,
        trading_mode: str,
        pair: str,
        timeframe: str,
        candle_type: str,
        gaps,
        ex_cfg: dict,
        tf_ms: int,
        priority: int = TokenBucket.LOW,
    ) -> None:
        """Fire a background gap-fill for a series we just served stale.
        Deduplicated per series (one refresh in flight at a time). Runs at LOW
        priority by default so it yields to client-blocking cold fetches and is
        shed first under backoff — the client already has (slightly stale) data;
        HIGH is used for pairs the fleet holds an open position on."""
        skey = (exchange, trading_mode, pair, timeframe, candle_type)
        if skey in self._swr_inflight:
            return
        self._swr_inflight.add(skey)

        async def _bg() -> None:
            try:
                errors, _ = await self._fill_chunks(
                    series,
                    exchange,
                    trading_mode,
                    pair,
                    timeframe,
                    candle_type,
                    gaps,
                    ex_cfg,
                    tf_ms,
                    priority,
                    0.0,
                )
                if errors == 0:
                    series.last_live_refresh_wall_ms = int(time.time() * 1000)
            except Exception as e:  # never let a background task escape
                logger.debug("SWR refresh failed %s %s: %s", pair, timeframe, e)
            finally:
                self._swr_inflight.discard(skey)

        task = asyncio.create_task(_bg())
        self._swr_tasks.add(task)
        task.add_done_callback(self._swr_tasks.discard)

    # --------- centralized rate limiter: acquire

    async def _handle_acquire(self, req: dict, conn_id: int = 0) -> dict:
        """Acquire a rate token from the exchange's TokenBucket.

        Bots call this before any non-OHLCV REST call (create_order, etc.)
        so ALL API traffic shares one rate limit.

        During a 429 backoff, requests are queued and served by priority
        (CRITICAL first) at a reduced rate. The bot blocks until its token
        is granted.
        """
        exchange = req.get("exchange", "hyperliquid")
        priority = self._resolve_priority(req, conn_id, TokenBucket.NORMAL)
        capital = float(req.get("capital", 0.0))
        default_weight = self._get_weight(exchange, "acquire")
        cost = float(req.get("cost", default_weight))
        budget = self._get_budget(exchange)
        self.stats.acquire_total += 1
        # Weight a priority bot spent without a token (its loop lock was busy for too long
        # or the daemon was unreachable): booked now so the window the fleet is paced on
        # includes it. Bounded: a bot cannot book more than one burst per request.
        try:
            reported = float(req.get("reported_weight") or 0.0)
        except (TypeError, ValueError):
            reported = 0.0
        if reported > 0:
            budget.record_external_weight(min(reported, budget.burst))
        # A PRIME request is never abandoned by the daemon on the 90 s fleet deadline: the
        # bot that sent it is trading. (The client still gives up after its own timeout.)
        max_wait = (
            self._prime_acquire_max_wait_s
            if priority < TokenBucket.CRITICAL
            else self._acquire_max_wait_s
        )
        # The per-bot PRIME cap needs to know whose request this is; no other band does.
        extra = {"bot_id": self._bot_key(conn_id)} if priority < TokenBucket.CRITICAL else {}
        try:
            await asyncio.wait_for(
                budget.acquire(cost, priority=priority, capital=capital, **extra),
                timeout=max_wait,
            )
        except TimeoutError:
            logger.info(
                "acquire shed after %.0fs (priority=%d, cost=%.0f, exchange=%s)",
                max_wait,
                priority,
                cost,
                exchange,
            )
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "throttled": True,
                "error_type": "CacheRateLimited",
                "error_message": (f"acquire not granted within {max_wait:.0f}s"),
            }
        resp: dict[str, Any] = {"req_id": req.get("req_id", ""), "ok": True}
        if budget.backoff_active:
            resp["backoff_active"] = True
            resp["backoff_remaining_s"] = budget.backoff_remaining_s
        return resp

    async def _handle_report_429(self, req: dict) -> dict:
        """A bot reports a 429 received on a direct ccxt call.

        Triggers the same backoff as daemon-internal 429s so ALL bots
        queue their requests through the priority system.
        """
        exchange = req.get("exchange", "hyperliquid")
        method = req.get("method", "unknown")
        pair = req.get("pair", "")
        budget = self._get_budget(exchange)
        logger.warning(
            "bot reported 429 on direct ccxt call: %s %s — triggering backoff",
            method,
            pair or "(no pair)",
        )
        if self.event_log:
            self.event_log.emit(
                "rate_limit_429",
                exchange=exchange,
                method=method,
                pair=pair,
                source="bot_report",
            )
        budget.trigger_backoff(
            2.0,
            event_log=self.event_log,
            exchange=exchange,
        )
        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "backoff_active": budget.backoff_active,
            "backoff_remaining_s": budget.backoff_remaining_s,
        }

    async def _handle_iso_breach(self, req: dict) -> dict:
        """A bot reports that its book and the wallet disagree on a position.

        Logged at ERROR and emitted as a fleet event: on a shared netted wallet this
        is the earliest signal that a position is about to become an orphan (live on
        the exchange, owned by nobody) or a phantom (claimed by a book that has no
        counterpart). Both are silent until someone reconciles, which is why they are
        surfaced loudly here rather than left in a per-bot log.
        """
        pair = req.get("pair", "")
        bot = req.get("bot", "") or "?"
        delta = req.get("delta", 0.0)
        logger.error(
            "ISO BREACH %s [bot=%s] phase=%s expected=%s observed=%s delta=%s",
            pair,
            bot,
            req.get("phase", ""),
            req.get("expected"),
            req.get("observed"),
            delta,
        )
        if self.event_log:
            self.event_log.emit(
                "iso_breach",
                exchange=req.get("exchange", "hyperliquid"),
                pair=pair,
                bot=bot,
                phase=req.get("phase", ""),
                expected=req.get("expected"),
                observed=req.get("observed"),
                delta=delta,
            )
        return {"req_id": req.get("req_id", ""), "ok": True}

    async def _handle_order_report(self, req: dict) -> dict:
        """A bot reports an order create/cancel for fleet observability."""
        exchange = req.get("exchange", "hyperliquid")
        action = req.get("action", "create")
        pair = req.get("pair", "")
        side = req.get("side", "")
        order_type = req.get("order_type", "")
        amount = req.get("amount", 0.0)
        order_id = req.get("order_id", "")
        logger.info(
            "order report: %s %s %s %s amount=%.6g id=%s",
            action,
            side,
            order_type,
            pair,
            amount,
            order_id or "(none)",
        )
        if self.event_log:
            self.event_log.emit(
                "order_report",
                exchange=exchange,
                action=action,
                pair=pair,
                side=side,
                order_type=order_type,
                amount=amount,
                order_id=order_id,
            )
        return {"req_id": req.get("req_id", ""), "ok": True}

    # --------- centralized rate limiter: shared tickers

    async def _handle_tickers(self, req: dict, conn_id: int = 0) -> dict:
        """Return cached tickers or fetch them (one fetch coalesced for all bots)."""
        exchange = req.get("exchange", "hyperliquid")
        trading_mode = req.get("trading_mode", "futures")
        market_type = req.get("market_type", "")
        # Allow clients to escalate priority (e.g. HIGH when open positions exist)
        priority = self._resolve_priority(req, conn_id, TokenBucket.NORMAL)
        self.stats.tickers_requests += 1

        cache_key = f"{exchange}:{trading_mode}:{market_type}"
        now = time.monotonic()

        entry = self._tickers_cache.get(cache_key)
        if entry and (now - entry.fetched_at) < self._tickers_ttl_s:
            self.stats.tickers_cache_hits += 1
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": entry.data,
                "served_from": "cache",
            }

        # Coalesce concurrent requests: if a fetch is already in-flight,
        # wait for it instead of sending a duplicate.
        inflight = self._tickers_inflight.get(cache_key)
        if inflight is not None:
            await inflight.wait()
            entry = self._tickers_cache.get(cache_key)
            if entry:
                self.stats.tickers_cache_hits += 1
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": True,
                    "data": entry.data,
                    "served_from": "cache",
                }

        # We do the fetch — set inflight event
        evt = asyncio.Event()
        self._tickers_inflight[cache_key] = evt
        try:
            budget = self._get_budget(exchange)
            tickers_weight = self._get_weight(exchange, "tickers")
            # A HARD backoff sheds HIGH. A bot holding positions then gives up on the shared
            # tickers and fetches the whole set itself at CRITICAL once its copy is 45 s old:
            # twenty bots, twenty identical fetches, which keeps the exchange throttling us.
            # One coalesced CRITICAL fetch here serves all of them for the cache TTL instead.
            if priority <= TokenBucket.HIGH and budget.backoff_active:
                priority = min(priority, TokenBucket.CRITICAL)  # keeps PRIME as PRIME
            logger.debug(
                "tickers fetch starting for %s (weight=%.0f, priority=%d)",
                cache_key,
                tickers_weight,
                priority,
            )
            extra: dict[str, Any] = (
                {"bot_id": self._bot_key(conn_id)} if priority < TokenBucket.CRITICAL else {}
            )
            await budget.acquire(tickers_weight, priority=priority, **extra)
            fetcher = self._get_fetcher(exchange, trading_mode)
            client = await fetcher._ensure_client()
            params: dict[str, Any] = {}
            if market_type:
                market_types_map = {"futures": "swap"}
                params["type"] = market_types_map.get(market_type, market_type)
            data = await asyncio.wait_for(
                client.fetch_tickers(params=params),
                timeout=60.0,
            )
            self._tickers_cache[cache_key] = _TickersCacheEntry(
                data=data,
                fetched_at=time.monotonic(),
                market_type=market_type,
            )
            self.stats.tickers_fetches += 1
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": data,
                "served_from": "fetch",
            }
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RateLimit" in e.__class__.__name__:
                budget.trigger_backoff(2.0)
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_type": e.__class__.__name__,
                "error_message": str(e),
            }
        finally:
            evt.set()
            self._tickers_inflight.pop(cache_key, None)

    # --------- centralized rate limiter: shared positions cache

    async def _handle_positions_put(self, req: dict) -> dict:
        """Bot pushes its fetch_positions() result into the shared cache."""
        exchange = req.get("exchange", "hyperliquid")
        data = req.get("data", [])
        cache_key = positions_cache_key(exchange, req.get("wallet_address"))
        self.stats.positions_puts += 1
        self._positions_cache[cache_key] = _PositionsCacheEntry(
            data=data,
            pushed_at=time.monotonic(),
        )
        inflight = self._positions_inflight.pop(cache_key, None)
        if inflight is not None:
            inflight.set()
        return {"req_id": req.get("req_id", ""), "ok": True}

    async def _handle_positions_get(self, req: dict) -> dict:
        """Bot reads cached positions, coalescing concurrent fetches.

        If cache is stale and another bot is already fetching, wait for
        its push instead of returning a miss (which would cause a second
        redundant API call).

        On cache miss, auto-grants a rate token at CRITICAL priority so
        the bot can skip the separate acquire() round-trip.
        """
        exchange = req.get("exchange", "hyperliquid")
        wallet = req.get("wallet_address")
        cache_key = positions_cache_key(exchange, wallet)
        self.stats.positions_gets += 1
        # Phase 5: learn the wallet address so the central fetcher can serve this
        # account. Bots send it on every positions_get; recording is idempotent.
        # Targets ACCUMULATE per address — a second address never replaces the first,
        # or the fleet would be served another account's positions.
        if wallet and cache_key[1] is not None:
            target_key = (exchange, cache_key[1])
            if target_key not in self._positions_fetch_targets:
                self._positions_fetch_targets[target_key] = wallet
                logger.info(
                    "positions central fetch: learned %s wallet %s…%s (%d address(es))",
                    exchange,
                    str(wallet)[:6],
                    str(wallet)[-4:],
                    sum(1 for k in self._positions_fetch_targets if k[0] == exchange),
                )
        entry = self._positions_cache.get(cache_key)
        if entry and (time.monotonic() - entry.pushed_at) < self._positions_ttl_s:
            self.stats.positions_cache_hits += 1
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "hit": True,
                "data": entry.data,
                "age_s": time.monotonic() - entry.pushed_at,
            }

        inflight = self._positions_inflight.get(cache_key)
        if inflight is not None:
            try:
                await asyncio.wait_for(inflight.wait(), timeout=15.0)
                entry = self._positions_cache.get(cache_key)
                if entry:
                    self.stats.positions_cache_hits += 1
                    return {
                        "req_id": req.get("req_id", ""),
                        "ok": True,
                        "hit": True,
                        "data": entry.data,
                        "age_s": time.monotonic() - entry.pushed_at,
                    }
            except TimeoutError:
                self._positions_inflight.pop(cache_key, None)

        self._positions_inflight[cache_key] = asyncio.Event()

        budget = self._get_budget(exchange)
        cost = self._get_weight(exchange, "positions_get")
        async with budget._lock:
            budget._refill()
            budget.tokens = max(0.0, budget.tokens - cost)
        budget._record_weight(cost)
        logger.debug(
            "positions_get cache miss for %s — auto-granted %.1f weight",
            exchange,
            cost,
        )

        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "hit": False,
            "data": [],
            "auto_grant": True,
            "granted_cost": cost,
        }

    # --------- centralized rate limiter: shared balances cache

    async def _handle_balances_put(self, req: dict) -> dict:
        """Bot pushes its get_balances() result into the shared cache.

        ``wallet_address`` says WHOSE money this is. Without it the push lands in
        the anonymous bucket, which is never served to an address-aware reader.
        """
        exchange = req.get("exchange", "hyperliquid")
        data = req.get("data", {})
        cache_key = account_cache_key(exchange, req.get("wallet_address"))
        self._balances_cache[cache_key] = _BalancesCacheEntry(
            data=data,
            pushed_at=time.monotonic(),
        )
        inflight = self._balances_inflight.pop(cache_key, None)
        if inflight is not None:
            inflight.set()
        return {"req_id": req.get("req_id", ""), "ok": True}

    async def _handle_balances_get(self, req: dict) -> dict:
        """Bot reads cached balances, coalescing concurrent fetches.

        Scoped to (exchange, wallet_address): a bot on a sub-account must never be
        handed the master wallet's equity, and must never teach it to the fleet.
        """
        exchange = req.get("exchange", "hyperliquid")
        cache_key = account_cache_key(exchange, req.get("wallet_address"))
        entry = self._balances_cache.get(cache_key)
        if entry and (time.monotonic() - entry.pushed_at) < self._balances_ttl_s:
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "hit": True,
                "data": entry.data,
            }

        inflight = self._balances_inflight.get(cache_key)
        if inflight is not None:
            try:
                await asyncio.wait_for(inflight.wait(), timeout=15.0)
                entry = self._balances_cache.get(cache_key)
                if entry:
                    return {
                        "req_id": req.get("req_id", ""),
                        "ok": True,
                        "hit": True,
                        "data": entry.data,
                    }
            except TimeoutError:
                self._balances_inflight.pop(cache_key, None)

        self._balances_inflight[cache_key] = asyncio.Event()

        budget = self._get_budget(exchange)
        cost = self._get_weight(exchange, "balances")
        async with budget._lock:
            budget._refill()
            budget.tokens = max(0.0, budget.tokens - cost)
        budget._record_weight(cost)
        logger.debug(
            "balances_get cache miss for %s — auto-granted %.1f weight",
            exchange,
            cost,
        )

        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "hit": False,
            "data": {},
            "auto_grant": True,
            "granted_cost": cost,
        }

    # --------- centralized: shared markets cache

    async def _handle_markets(self, req: dict) -> dict:
        """Return cached markets or fetch them (one fetch for all bots)."""
        exchange = req.get("exchange", "hyperliquid")
        trading_mode = req.get("trading_mode", "futures")
        cache_key = f"{exchange}:{trading_mode}"
        now = time.monotonic()

        entry = self._markets_cache.get(cache_key)
        if entry and (now - entry.fetched_at) < self._markets_ttl_s:
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": entry.data,
                "served_from": "cache",
                "age_s": now - entry.fetched_at,
            }

        def _stale(reason: str) -> dict | None:
            # Expired markets are still overwhelmingly correct: symbols change rarely.
            # Serving them beats making every bot wait out the client timeout.
            stale_entry = self._markets_cache.get(cache_key)
            if stale_entry is None:
                return None
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": stale_entry.data,
                "served_from": reason,
                "age_s": time.monotonic() - stale_entry.fetched_at,
            }

        inflight = self._markets_inflight.get(cache_key)
        if inflight is not None:
            await inflight.wait()
            entry = self._markets_cache.get(cache_key)
            if entry:
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": True,
                    "data": entry.data,
                    "served_from": "cache",
                    "age_s": time.monotonic() - entry.fetched_at,
                }
            # The fetch we waited on failed. Do NOT start our own: that is the
            # stampede that turns one failure into one fetch per waiting bot.
            served = _stale("stale_after_failed_inflight")
            if served is not None:
                return served

        bg = self._markets_bg.get(cache_key)
        if bg is not None and not bg.done():
            served = _stale("stale_bg_fetch_running")
            if served is not None:
                return served

        failed_at = self._markets_failed_at.get(cache_key)
        if failed_at is not None and (now - failed_at) < self._markets_retry_cooldown_s:
            served = _stale("stale_during_cooldown")
            if served is not None:
                return served

        evt = asyncio.Event()
        self._markets_inflight[cache_key] = evt
        try:
            budget = self._get_budget(exchange)
            markets_weight = self._get_weight(exchange, "markets")
            logger.debug(
                "markets fetch starting for %s (weight=%.0f)",
                cache_key,
                markets_weight,
            )

            async def _do_fetch() -> dict:
                await budget.acquire(markets_weight, priority=TokenBucket.NORMAL)
                fetcher = self._get_fetcher(exchange, trading_mode)
                client = await fetcher._ensure_client()
                return await asyncio.wait_for(client.load_markets(), timeout=120.0)

            fetch_task = asyncio.create_task(_do_fetch())
            try:
                # shield : le depassement de delai ne DOIT pas annuler la recuperation,
                # sinon elle repart de zero au prochain appel et n'aboutit jamais.
                data = await asyncio.wait_for(
                    asyncio.shield(fetch_task), timeout=self._markets_max_wait_s
                )
            except TimeoutError:
                served = _stale("stale_slow_fetch")
                if served is not None:
                    logger.info(
                        "markets fetch trop lente (%.0fs) pour %s — entree perimee servie,"
                        " recuperation poursuivie en fond",
                        self._markets_max_wait_s,
                        cache_key,
                    )
                    self._markets_bg[cache_key] = fetch_task
                    fetch_task.add_done_callback(
                        lambda t: self._absorb_markets_result(cache_key, t)
                    )
                    return served
                data = await fetch_task
            if not isinstance(data, dict):
                logger.error(
                    "load_markets returned %s instead of dict — discarding (exchange=%s)",
                    type(data).__name__,
                    exchange,
                )
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": False,
                    "error_type": "TypeError",
                    "error_message": f"load_markets returned {type(data).__name__}",
                }
            self._markets_cache[cache_key] = _MarketsCacheEntry(
                data=data,
                fetched_at=time.monotonic(),
            )
            self._markets_failed_at.pop(cache_key, None)
            logger.info(
                "markets fetched for %s/%s: %d symbols",
                exchange,
                trading_mode,
                len(data),
            )
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": data,
                "served_from": "fetch",
            }
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RateLimit" in e.__class__.__name__:
                budget.trigger_backoff(2.0)
            self._markets_failed_at[cache_key] = time.monotonic()
            logger.warning("markets fetch failed for %s: %s", cache_key, msg)
            served = _stale("stale_after_error")
            if served is not None:
                return served
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_type": e.__class__.__name__,
                "error_message": str(e),
            }
        finally:
            evt.set()
            self._markets_inflight.pop(cache_key, None)

    def _absorb_markets_result(self, cache_key: str, task: asyncio.Task) -> None:
        """Enregistre une recuperation de marches terminee APRES qu'on ait servi du perime."""
        if self._markets_bg.get(cache_key) is task:
            self._markets_bg.pop(cache_key, None)
        try:
            data = task.result()
        except Exception as e:  # une panne de fond ne doit rien casser
            self._markets_failed_at[cache_key] = time.monotonic()
            logger.warning("markets fetch de fond echouee pour %s: %s", cache_key, e)
            return
        if isinstance(data, dict) and data:
            self._markets_cache[cache_key] = _MarketsCacheEntry(
                data=data, fetched_at=time.monotonic()
            )
            self._markets_failed_at.pop(cache_key, None)
            logger.info("markets fetch de fond terminee pour %s: %d symboles", cache_key, len(data))

    # --------- centralized: shared funding rates cache

    async def _handle_funding_rates(self, req: dict) -> dict:
        """Return cached funding rates or fetch them (one bulk fetch for all bots)."""
        exchange = req.get("exchange", "hyperliquid")
        trading_mode = req.get("trading_mode", "futures")
        cache_key = f"{exchange}:{trading_mode}"
        now = time.monotonic()

        entry = self._funding_rates_cache.get(cache_key)
        if entry and (now - entry.fetched_at) < self._funding_rates_ttl_s:
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": entry.data,
                "served_from": "cache",
                "age_s": now - entry.fetched_at,
            }

        inflight = self._funding_rates_inflight.get(cache_key)
        if inflight is not None:
            await inflight.wait()
            entry = self._funding_rates_cache.get(cache_key)
            if entry:
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": True,
                    "data": entry.data,
                    "served_from": "cache",
                    "age_s": time.monotonic() - entry.fetched_at,
                }

        evt = asyncio.Event()
        self._funding_rates_inflight[cache_key] = evt
        try:
            budget = self._get_budget(exchange)
            fr_weight = self._get_weight(exchange, "funding_rates")
            logger.debug(
                "funding_rates fetch starting for %s (weight=%.0f)",
                cache_key,
                fr_weight,
            )
            await budget.acquire(fr_weight, priority=TokenBucket.NORMAL)
            fetcher = self._get_fetcher(exchange, trading_mode)
            client = await fetcher._ensure_client()
            data = await asyncio.wait_for(
                client.fetch_funding_rates(),
                timeout=60.0,
            )
            self._funding_rates_cache[cache_key] = _FundingRatesCacheEntry(
                data=data,
                fetched_at=time.monotonic(),
            )
            logger.info(
                "funding rates fetched for %s/%s: %d pairs",
                exchange,
                trading_mode,
                len(data),
            )
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": data,
                "served_from": "fetch",
            }
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RateLimit" in e.__class__.__name__:
                budget.trigger_backoff(2.0)
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_type": e.__class__.__name__,
                "error_message": str(e),
            }
        finally:
            evt.set()
            self._funding_rates_inflight.pop(cache_key, None)

    # --------- centralized: shared leverage tiers cache

    async def _handle_leverage_tiers(self, req: dict) -> dict:
        """Return cached leverage tiers or fetch them (one bulk fetch for all bots)."""
        exchange = req.get("exchange", "hyperliquid")
        trading_mode = req.get("trading_mode", "futures")
        cache_key = f"{exchange}:{trading_mode}"
        now = time.monotonic()

        entry = self._leverage_tiers_cache.get(cache_key)
        if entry and (now - entry.fetched_at) < self._leverage_tiers_ttl_s:
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": entry.data,
                "served_from": "cache",
                "age_s": now - entry.fetched_at,
            }

        inflight = self._leverage_tiers_inflight.get(cache_key)
        if inflight is not None:
            await inflight.wait()
            entry = self._leverage_tiers_cache.get(cache_key)
            if entry:
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": True,
                    "data": entry.data,
                    "served_from": "cache",
                    "age_s": time.monotonic() - entry.fetched_at,
                }

        evt = asyncio.Event()
        self._leverage_tiers_inflight[cache_key] = evt
        try:
            budget = self._get_budget(exchange)
            lt_weight = self._get_weight(exchange, "leverage_tiers")
            logger.debug(
                "leverage_tiers fetch starting for %s (weight=%.0f)",
                cache_key,
                lt_weight,
            )
            await budget.acquire(lt_weight, priority=TokenBucket.LOW)
            fetcher = self._get_fetcher(exchange, trading_mode)
            client = await fetcher._ensure_client()
            data = await asyncio.wait_for(
                client.fetch_leverage_tiers(),
                timeout=120.0,
            )
            self._leverage_tiers_cache[cache_key] = _LeverageTiersCacheEntry(
                data=data,
                fetched_at=time.monotonic(),
            )
            logger.info(
                "leverage tiers fetched for %s/%s: %d pairs",
                exchange,
                trading_mode,
                len(data),
            )
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "data": data,
                "served_from": "fetch",
            }
        except Exception as e:
            msg = str(e)
            if "429" in msg or "RateLimit" in e.__class__.__name__:
                budget.trigger_backoff(2.0)
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_type": e.__class__.__name__,
                "error_message": str(e),
            }
        finally:
            evt.set()
            self._leverage_tiers_inflight.pop(cache_key, None)

    # --------- fleet handlers

    def _compute_hold_off(self, exchange: str, initializing_count: int) -> tuple[float, str]:
        """Compute how long a newly registering bot should wait before heavy init.

        Returns (hold_off_s, reason).
        """
        reasons: list[str] = []
        hold_off = 0.0

        # 1. Stagger based on how many bots are already initializing
        if initializing_count > 1:
            stagger = (initializing_count - 1) * 15.0
            hold_off += stagger
            reasons.append(f"{initializing_count} bots initializing (+{stagger:.0f}s)")

        # 2. If backoff is active, wait for it to expire + margin
        budget = self.budgets.get(exchange)
        if budget and budget.backoff_active:
            remaining = budget.backoff_remaining_s
            backoff_hold = remaining + 10.0
            hold_off += backoff_hold
            reasons.append(
                f"{budget._current_backoff_label} backoff active "
                f"({remaining:.0f}s remaining, +{backoff_hold:.0f}s)"
            )

        # 3. If weight utilization is high (>70%), add delay
        if budget and budget.weight_mode and budget.weight_budget_per_min > 0:
            util_pct = budget.weight_used_last_min / budget.weight_budget_per_min * 100
            if util_pct > 70:
                load_hold = 15.0
                hold_off += load_hold
                reasons.append(f"high load ({util_pct:.0f}% weight util, +{load_hold:.0f}s)")

        # Cap at 120s to prevent indefinite wait
        hold_off = min(hold_off, 120.0)
        reason = "; ".join(reasons) if reasons else "none"
        return hold_off, reason

    def _handle_register(self, req: dict, conn_id: int) -> dict:
        bot_id = req.get("bot_id", "")
        if not bot_id:
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_message": "bot_id required",
            }
        entry = self.registry.register(bot_id, req, conn_id)
        initializing_count = self.registry.count_initializing(entry.exchange)
        hold_off_s, hold_off_reason = self._compute_hold_off(
            entry.exchange,
            initializing_count,
        )
        if entry.priority_bot and hold_off_s > 0:
            # No admission hold-off for a bot that trades: it joins at once.
            hold_off_s, hold_off_reason = 0.0, "priority bot"
        self._sync_prime_state()

        self.event_log.emit(
            "bot_connect",
            bot_id=bot_id,
            exchange=entry.exchange,
            strategy=entry.strategy,
            pid=entry.pid,
            config_file=entry.config_file,
        )
        if hold_off_s > 0:
            self.event_log.emit(
                "admission_held",
                bot_id=bot_id,
                hold_off_s=round(hold_off_s, 1),
                reason=hold_off_reason,
                initializing_count=initializing_count,
            )
        logger.info(
            "bot registered: %s (exchange=%s strategy=%s pid=%d%s) "
            "fleet_size=%d hold_off=%.0fs reason=%s",
            bot_id,
            entry.exchange,
            entry.strategy,
            entry.pid,
            " PRIORITY" if entry.priority_bot else "",
            self.registry.size,
            hold_off_s,
            hold_off_reason,
        )
        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "stagger_s": hold_off_s,
            "hold_off_s": hold_off_s,
            "hold_off_reason": hold_off_reason,
            "fleet_size": self.registry.size,
        }

    def _handle_unregister(self, req: dict, conn_id: int) -> dict:
        entry = self.registry.unregister(conn_id, reason="clean_shutdown")
        self._sync_prime_state()
        if entry:
            self.event_log.emit(
                "bot_disconnect",
                bot_id=entry.bot_id,
                reason="clean_shutdown",
                uptime_s=round(time.monotonic() - entry.connected_at, 1),
            )
            logger.info("bot unregistered: %s (clean shutdown)", entry.bot_id)
        return {"req_id": req.get("req_id", ""), "ok": True}

    def _handle_state_update(self, req: dict, conn_id: int) -> dict:
        new_state = req.get("state", "")
        pairs_count = req.get("pairs_count", 0)
        self.registry.update_state(conn_id, new_state, pairs_count)
        return {"req_id": req.get("req_id", ""), "ok": True}

    def _handle_summary_put(self, req: dict, conn_id: int) -> dict:
        """A bot pushes its own digest. Cheap fields only — see FreqtradeBot._fleet_digest.

        Stored per bot_id rather than per connection, so a bot that restarts replaces its
        own entry instead of accumulating ghosts.
        """
        bot_id = str(req.get("bot_id") or "")
        if not bot_id:
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_message": "bot_id required",
            }
        data = req.get("data") or {}
        if not isinstance(data, dict):
            return {
                "req_id": req.get("req_id", ""),
                "ok": False,
                "error_message": "data must be an object",
            }
        now = time.time()
        self._summaries[bot_id] = {"ts": now, "data": data}
        self._evict_stale_summaries(now)
        return {"req_id": req.get("req_id", ""), "ok": True}

    def _evict_stale_summaries(self, now: float) -> None:
        """Drop digests whose bot stopped pushing — see SUMMARY_RETENTION_S.

        Called on write as well as on read: a fleet where every bot has been retired stops
        pushing entirely, and eviction that only ran on write would keep the corpses forever.
        """
        if SUMMARY_RETENTION_S <= 0:
            return
        dead = [b for b, e in self._summaries.items() if now - e["ts"] > SUMMARY_RETENTION_S]
        for bot_id in dead:
            del self._summaries[bot_id]
        if dead:
            logger.info(
                "evicted %d fleet digest(s) idle for more than %.0fs: %s",
                len(dead),
                SUMMARY_RETENTION_S,
                ", ".join(sorted(dead)),
            )

    def _handle_summary_get(self, req: dict) -> dict:
        """One response describing the whole fleet.

        Replaces the dashboard's per-bot fan-out: instead of N bots x M endpoints, a
        client reads this once. Each entry carries `age_s` — the digest is pushed on the
        bot's own cycle, so a client must be able to tell a fresh figure from one left by
        a bot that has since gone quiet, and a stale number presented as current is worse
        than a slow dashboard.
        """
        now = time.time()
        self._evict_stale_summaries(now)
        max_age = float(req.get("max_age_s") or 0) or None
        bots: dict[str, Any] = {}
        for bot_id, entry in self._summaries.items():
            age = now - entry["ts"]
            if max_age is not None and age > max_age:
                continue
            item = {**entry["data"], "age_s": round(age, 2)}
            # The digest is indexed by the name a bot reports, which a browser only learns
            # by calling that bot — a chicken-and-egg that defeats the decimation on a cold
            # load. The port it serves on is known client-side from the very first tick, so
            # publishing it here lets a client match without asking anyone.
            api_port = self.registry.api_port_of(bot_id)
            if api_port:
                # Absent beats wrong: a bot with no API server would otherwise publish a 0
                # that every portless client could match on.
                item["api_port"] = api_port
            bots[bot_id] = item
        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "ts": now,
            "bots": bots,
            "bot_count": len(bots),
        }

    def _handle_fleet_status(self, req: dict) -> dict:
        budget_stats: dict[str, dict] = {}
        for exchange, bucket in self.budgets.items():
            entry: dict[str, Any] = {
                "tokens_available": round(bucket.tokens_available, 1),
                "tokens_max": bucket.burst,
                "weight_mode": bucket.weight_mode,
                "backoff_active": bucket.backoff_active,
                "shed_count": bucket.shed_count,
                "queued_during_backoff": bucket.queued_during_backoff,
                "backoff_count": bucket.backoff_count,
            }
            if bucket.weight_mode:
                entry["weight_used_last_min"] = round(bucket.weight_used_last_min, 1)
                entry["weight_budget_per_min"] = bucket.weight_budget_per_min
            budget_stats[exchange] = entry
        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "daemon": {
                "uptime_s": round(self.stats.uptime_s(), 1),
                "socket_path": self.socket_path,
                "active_connections": self.stats.active_clients,
                "total_series": len(self.store.all()),
                "total_events": len(self.event_log._events),
            },
            "bots": self.registry.get_fleet_status(),
            "rate_limiters": budget_stats,
            "recent_events_count": self.event_log.recent_counts(),
        }

    def _handle_fleet_events(self, req: dict) -> dict:
        since_ts = req.get("since_ts", 0)
        event_types = req.get("event_types")
        bot_id = req.get("bot_id")
        limit = req.get("limit", 100)
        return {
            "req_id": req.get("req_id", ""),
            "ok": True,
            "events": self.event_log.query(since_ts, event_types, bot_id, limit),
        }

    # --------- dispatch

    async def _dispatch(self, req: dict, conn_id: int = 0) -> dict:
        op = req.get("op", "fetch")
        self.registry.heartbeat(conn_id)
        if op == "ping":
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "daemon_version": PROTOCOL_VERSION,
                "uptime_s": self.stats.uptime_s(),
            }
        if op == "register":
            return self._handle_register(req, conn_id)
        if op == "unregister":
            return self._handle_unregister(req, conn_id)
        if op == "state_update":
            return self._handle_state_update(req, conn_id)
        if op == "fleet_status":
            return self._handle_fleet_status(req)
        if op == "summary_put":
            return self._handle_summary_put(req, conn_id)
        if op == "summary_get":
            return self._handle_summary_get(req)
        if op == "fleet_events":
            return self._handle_fleet_events(req)
        if op == "stats":
            budget_stats = self._collect_budget_stats()
            return {
                "req_id": req.get("req_id", ""),
                "ok": True,
                "uptime_s": self.stats.uptime_s(),
                "active_clients": self.stats.active_clients,
                "requests_total": self.stats.requests_total,
                "cache_hits": self.stats.cache_hits,
                # ⚠️ Served from cache too, and by far the largest branch (~86% of
                # all requests). Omitting it made `hit_rate_pct` read 13% on a
                # cache that actually answers ~100% of requests without touching
                # the venue (106 misses out of 2 239 190). That gauge sent a whole
                # investigation down the wrong path on 2026-08-31, hunting a cache
                # problem that did not exist while the real wall was CPU-bound
                # serialization. A metric that is merely incomplete is worse than
                # one that is absent: it looks like an answer.
                "cache_swr": self.stats.cache_swr,
                "cache_partial": self.stats.cache_partial,
                "cache_misses": self.stats.cache_misses,
                "fetch_errors": self.stats.fetch_errors,
                "series_count": len(self.store.all()),
                "inflight_count": self.coordinator.active_count(),
                "pending_fetches": self._pending_fetches,
                "peak_pending": self._peak_pending,
                "acquire_total": self.stats.acquire_total,
                "tickers_requests": self.stats.tickers_requests,
                "tickers_cache_hits": self.stats.tickers_cache_hits,
                "tickers_fetches": self.stats.tickers_fetches,
                "positions_puts": self.stats.positions_puts,
                "positions_gets": self.stats.positions_gets,
                "positions_cache_hits": self.stats.positions_cache_hits,
                "total_connects": self.stats.total_connects,
                "total_disconnects": self.stats.total_disconnects,
                "peak_clients": self.stats.peak_clients,
                "short_lived_connections": self.stats.short_lived_connections,
                "prime_ineligible_requests": self.stats.prime_ineligible,
                **budget_stats,
            }
        if op == "acquire":
            return await self._handle_acquire(req, conn_id)
        if op == "report_429":
            return await self._handle_report_429(req)
        if op == "report_order":
            return await self._handle_order_report(req)
        if op == "report_iso_breach":
            return await self._handle_iso_breach(req)
        if op == "tickers":
            return await self._handle_tickers(req, conn_id)
        if op == "positions_put":
            return await self._handle_positions_put(req)
        if op == "positions_get":
            return await self._handle_positions_get(req)
        if op == "balances_put":
            return await self._handle_balances_put(req)
        if op == "balances_get":
            return await self._handle_balances_get(req)
        if op == "markets":
            return await self._handle_markets(req)
        if op == "funding_rates":
            return await self._handle_funding_rates(req)
        if op == "leverage_tiers":
            return await self._handle_leverage_tiers(req)
        if op == "fetch":
            self._pending_fetches += 1
            if self._pending_fetches > self._peak_pending:
                self._peak_pending = self._pending_fetches
            self._maybe_log_queue_depth()
            try:
                resp = await self._handle_fetch(req, conn_id)
                resp["pending_fetches"] = self._pending_fetches
                return resp
            except Exception as e:
                logger.exception("fetch failed: %s", e)
                return {
                    "req_id": req.get("req_id", ""),
                    "ok": False,
                    "pair": req.get("pair", ""),
                    "timeframe": req.get("timeframe", ""),
                    "candle_type": req.get("candle_type", ""),
                    "error_type": e.__class__.__name__,
                    "error_message": str(e),
                    "pending_fetches": self._pending_fetches,
                }
            finally:
                self._pending_fetches -= 1
        return {
            "req_id": req.get("req_id", ""),
            "ok": False,
            "error_type": "UnknownOp",
            "error_message": f"Unknown op: {op}",
        }

    # Au plus une ligne de profondeur de file a cette cadence (secondes).
    QUEUE_DEPTH_LOG_INTERVAL_S = 60
    # En dessous, une file n'est que du travail en vol : rien a signaler.
    QUEUE_DEPTH_LOG_FLOOR = 10

    def _maybe_log_queue_depth(self) -> None:
        """Signale l'arriere de fetch au plus une fois par minute, avec son pic.

        Le declencheur etait `pending > 10 and pending % 10 == 0`, c'est-a-dire a
        chaque franchissement d'un multiple de dix. Acceptable quand la file est
        occasionnellement chargee, pathologique quand elle est durablement
        profonde : mesure sur cette flotte, la file n'etait JAMAIS vide (mediane
        110 en attente) et cette seule ligne representait ~77 % de tout ce que le
        daemon ecrivait, soit environ 60 Mo par jour. Un signal de saturation qui
        noie son propre journal cesse d'etre un signal.

        Etrangle au TEMPS plutot qu'a la valeur du compteur, et il rapporte le PIC
        atteint depuis la ligne precedente, pas la profondeur instantanee. Un
        echantillon par minute d'une file en dents de scie sous-estimerait
        l'arriere, et sous-estimer la saturation est precisement la panne que ce
        journal existe pour eviter.
        """
        import time

        depth = self._pending_fetches
        if depth > self._queue_depth_high_water:
            self._queue_depth_high_water = depth
        if depth < self.QUEUE_DEPTH_LOG_FLOOR:
            return
        now = time.monotonic()
        if now - self._queue_depth_logged_at < self.QUEUE_DEPTH_LOG_INTERVAL_S:
            return
        logger.info(
            "fetch queue depth: %d pending now, %d peak over the last %ds "
            "(all-time peak=%d, inflight=%d)",
            depth,
            self._queue_depth_high_water,
            self.QUEUE_DEPTH_LOG_INTERVAL_S,
            self._peak_pending,
            self.coordinator.active_count(),
        )
        self._queue_depth_logged_at = now
        self._queue_depth_high_water = depth

    # --------- server loop

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.stats.active_clients += 1
        self.stats.total_connects += 1
        if self.stats.active_clients > self.stats.peak_clients:
            self.stats.peak_clients = self.stats.active_clients
        connect_time = time.monotonic()
        conn_id = self._next_conn_id
        self._next_conn_id += 1
        clean_disconnect = False
        peer = writer.get_extra_info("peername") or "unix"
        logger.info(
            "client connected (%s) conn=%d — active=%d total=%d",
            peer,
            conn_id,
            self.stats.active_clients,
            self.stats.total_connects,
        )
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    req = loads_request(line)
                except Exception as e:
                    logger.warning("bad json from client: %s", e)
                    continue
                if req.get("op") == "unregister":
                    clean_disconnect = True
                resp = await self._dispatch(req, conn_id)
                try:
                    writer.write(dumps(resp))
                    await writer.drain()
                except (ConnectionResetError, BrokenPipeError, ConnectionError):
                    break
        except (ConnectionResetError, BrokenPipeError, ConnectionError):
            pass
        finally:
            if not clean_disconnect:
                entry = self.registry.unregister(conn_id, reason="connection_lost")
                self._sync_prime_state()
                if entry:
                    self.event_log.emit(
                        "bot_crash",
                        bot_id=entry.bot_id,
                        reason="connection_lost",
                        uptime_s=round(time.monotonic() - entry.connected_at, 1),
                    )
                    logger.warning(
                        "bot crashed: %s (connection lost after %.0fs)",
                        entry.bot_id,
                        time.monotonic() - entry.connected_at,
                    )
            self.stats.active_clients -= 1
            self.stats.total_disconnects += 1
            self.stats.last_client_disconnect_monotonic = time.monotonic()
            session_s = time.monotonic() - connect_time
            if session_s < 1.0:
                self.stats.short_lived_connections += 1
            elif session_s < 3.0:
                logger.warning(
                    "short-lived connection (%.1fs) — active=%d"
                    " (possible churn: client reconnecting per-request)",
                    session_s,
                    self.stats.active_clients,
                )
            else:
                logger.info(
                    "client disconnected (%.0fs session) — active=%d",
                    session_s,
                    self.stats.active_clients,
                )
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: S110 - peer may already be gone
                pass

    async def _idle_watchdog(self) -> None:
        while not self._shutdown_event.is_set():
            await asyncio.sleep(5)
            if self.stats.active_clients > 0:
                continue
            if self.stats.last_client_disconnect_monotonic is None:
                idle_s = self.stats.uptime_s()
            else:
                idle_s = time.monotonic() - self.stats.last_client_disconnect_monotonic
            if idle_s >= self._idle_shutdown_s:
                logger.info(
                    "idle for %.0fs (threshold %.0fs) — shutting down",
                    idle_s,
                    self._idle_shutdown_s,
                )
                self._shutdown_event.set()
                return

    async def _positions_fetch_client(self, exchange: str, wallet: str) -> Any:
        """Lazily build an address-only async ccxt client for the central
        positions fetch. No private key — clearinghouseState/info is public."""
        key = (exchange, (wallet or "").strip().lower())
        client = self._positions_fetch_clients.get(key)
        if client is not None:
            return client
        import ccxt.async_support as ccxt_async

        cfg: dict[str, Any] = {"enableRateLimit": True, "walletAddress": wallet}
        dt = ExchangeFetcher._DEFAULT_TYPE_MAP.get(exchange)
        if dt:
            cfg["options"] = {"defaultType": dt}
        client = getattr(ccxt_async, exchange)(cfg)
        self._positions_fetch_clients[key] = client
        logger.info(
            "central positions client created for %s %s…%s (address-only)",
            exchange,
            str(wallet)[:6],
            str(wallet)[-4:],
        )
        return client

    async def _periodic_positions_fetch(self) -> None:
        """Phase 5: fetch positions ONCE per (exchange, wallet) on a timer and
        keep _positions_cache warm, so every bot's positions_get is a cache hit
        instead of an /info call. Runs independently of the OHLCV fetch queue."""
        if not self._positions_daemon_fetch_enabled:
            return
        interval = self._positions_daemon_fetch_interval_s
        logger.info("central positions fetcher started (interval=%.0fs)", interval)
        while not self._shutdown_event.is_set():
            for (exchange, _norm), wallet in list(self._positions_fetch_targets.items()):
                cache_key = positions_cache_key(exchange, wallet)
                try:
                    client = await self._positions_fetch_client(exchange, wallet)
                    # The fetch goes out on its own ccxt client, outside the bucket: book
                    # its weight so the window the gate reads is not blind to it.
                    self._get_budget(exchange).record_external_weight(
                        self._get_weight(exchange, "positions_get")
                    )
                    positions = await client.fetch_positions()
                    self._positions_cache[cache_key] = _PositionsCacheEntry(
                        data=positions, pushed_at=time.monotonic()
                    )
                    ev = self._positions_inflight.pop(cache_key, None)
                    if ev is not None:
                        ev.set()
                    self.stats.positions_puts += 1
                except Exception as e:  # keep the loop alive; bots fall back locally
                    logger.warning(
                        "central positions fetch failed for %s %s…%s: %s",
                        exchange,
                        str(wallet)[:6],
                        str(wallet)[-4:],
                        e,
                    )
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def _periodic_stats(self) -> None:
        stats_interval = float(self.global_cfg.get("stats_interval_s", 60))
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(stats_interval)
                if self._shutdown_event.is_set():
                    break
                self._log_stats_summary()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("periodic stats failed: %s", e)

    def _log_stats_summary(self) -> None:
        s = self.stats
        uptime = s.uptime_s()
        total = s.cache_hits + s.cache_partial + s.cache_misses
        hit_rate = (s.cache_hits / total * 100) if total > 0 else 0.0
        budget_lines = []
        for exchange, bucket in self.budgets.items():
            q_total = len(bucket._waiters)
            weight_info = ""
            if bucket.weight_mode:
                w_used = bucket.weight_used_last_min
                w_budget = bucket.weight_budget_per_min
                w_pct = (w_used / w_budget * 100) if w_budget > 0 else 0
                weight_info = f" w={w_used:.0f}/{w_budget}({w_pct:.0f}%)"
            bands = bucket.band_stats(window_s=self.global_cfg.get("stats_interval_s", 60) * 5)
            wait_info = " waitp95ms=" + "/".join(
                f"{n[0]}:{bands[n].get('wait_p95_ms', 0):.0f}"
                for n in ("prime", "critical", "high", "normal", "low")
            )
            prime_info = (
                f" prime={'on' if bucket.prime_enabled else 'off'}"
                f"/{int(bucket.grants_by_band.get(TokenBucket.PRIME, 0))}g"
                f"/{bucket.prime_demotions}dem"
            )
            budget_lines.append(
                f"{exchange}: tokens={bucket.tokens_available:.1f}/{bucket.burst} "
                f"backoff={'ACTIVE' if bucket.backoff_active else 'off'} "
                f"queue={q_total} queued_bo={bucket.queued_during_backoff} "
                f"429s={bucket.backoff_count} "
                f"escalation={bucket._consecutive_backoffs}"
                f"{weight_info}{prime_info}{wait_info}"
            )
        budget_str = " | ".join(budget_lines) if budget_lines else "none"
        conn_stats = f" conn={s.total_connects}/{s.total_disconnects} peak={s.peak_clients}"
        logger.info(
            "STATS uptime=%.0fs clients=%d ohlcv=%d(%.0f%% hit) swr=%d "
            "acquire=%d tickers=%d/%d pos=%d/%d pending=%d peak=%d "
            "errors=%d%s | %s",
            uptime,
            s.active_clients,
            total,
            hit_rate,
            s.cache_swr,
            s.acquire_total,
            s.tickers_cache_hits,
            s.tickers_requests,
            s.positions_cache_hits,
            s.positions_gets,
            self._pending_fetches,
            self._peak_pending,
            s.fetch_errors,
            conn_stats,
            budget_str,
        )

    async def _periodic_flush(self) -> None:
        while not self._shutdown_event.is_set():
            try:
                await asyncio.sleep(self._flush_interval_s)
                if self._shutdown_event.is_set():
                    break
                if self.persistence:
                    n = self.persistence.flush_dirty()
                    if n:
                        logger.debug("flushed %d dirty series", n)
                self.event_log.flush()
                self._save_rate_limit_state()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("periodic flush failed: %s", e)

    async def serve(self) -> None:
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=self.socket_path,
            limit=16 * 1024 * 1024,
        )
        os.chmod(self.socket_path, 0o600)
        self._socket_ino = os.stat(self.socket_path).st_ino
        logger.info(
            "daemon listening on %s (pid=%d, proto=%d)",
            self.socket_path,
            os.getpid(),
            PROTOCOL_VERSION,
        )
        self.event_log.emit("daemon_start", pid=os.getpid(), socket_path=self.socket_path)

        if self.persistence:
            try:
                loaded = self.persistence.load_all()
                if loaded:
                    logger.info("loaded %d series from persistence", loaded)
            except Exception as e:
                logger.warning("persistence load failed: %s", e)

        # Restore rate-limit state from previous daemon
        self._load_rate_limit_state()

        watchdog_task = asyncio.create_task(self._idle_watchdog())
        flush_task = asyncio.create_task(self._periodic_flush())
        stats_task = asyncio.create_task(self._periodic_stats())
        positions_task = asyncio.create_task(self._periodic_positions_fetch())

        try:
            await self._shutdown_event.wait()
        finally:
            tasks = (positions_task, watchdog_task, flush_task, stats_task)
            try:
                await asyncio.wait_for(self._cleanup(tasks), timeout=SHUTDOWN_GRACE_S)
                logger.info("daemon stopped cleanly")
            except TimeoutError:
                # Not fatal: everything below is cache and telemetry, and the OS reclaims
                # sockets and file handles on exit. Terminating beats staying unreachable.
                logger.warning(
                    "shutdown did not finish within %.0fs — exiting anyway "
                    "(clients reconnect to the replacement daemon)",
                    SHUTDOWN_GRACE_S,
                )
            except Exception as e:
                logger.warning("shutdown cleanup failed: %s — exiting anyway", e)
            # Outside the budget on purpose: a leftover socket file would keep clients
            # dialling a dead daemon. The inode check makes this safe against a successor
            # that has already bound its own socket at the same path.
            try:
                disk_ino = os.stat(self.socket_path).st_ino
                if disk_ino == getattr(self, "_socket_ino", None):
                    os.unlink(self.socket_path)
            except (FileNotFoundError, OSError):
                pass

    async def _cleanup(self, tasks) -> None:
        """Best-effort teardown, bounded by the caller. Never unlinks the socket."""
        for t in tasks:
            t.cancel()
        for _c in list(self._positions_fetch_clients.values()):
            try:
                await _c.close()
            except Exception:  # noqa: S110
                pass
        self._server.close()
        await self._server.wait_closed()
        for f in list(self.fetchers.values()):
            await f.close()
        if self.persistence:
            try:
                n = self.persistence.flush_dirty()
                logger.info("final flush: %d series written", n)
            except Exception as e:
                logger.warning("final flush failed: %s", e)
        self._save_rate_limit_state()
        self.event_log.emit("daemon_stop", uptime_s=round(self.stats.uptime_s(), 1))
        self.event_log.flush()

    def request_shutdown(self) -> None:
        self._shutdown_event.set()


# -------------------------------------------------------------------- main


def _acquire_pid_lock(socket_path: str) -> int | None:
    """Acquire an exclusive PID lock. Returns the fd if acquired, None if another
    daemon is already running (in which case this process should exit silently).

    Guards against the unlink-recreate race: if the PID file was deleted while a
    previous daemon still held a flock on the old inode, a new open() creates a
    different inode and flock() succeeds on both.  We detect this by comparing
    the fd's inode with the on-disk inode after acquiring the lock.
    """
    pid_path = socket_path + ".pid"
    for _attempt in range(5):
        fd = os.open(pid_path, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None

        try:
            fd_ino = os.fstat(fd).st_ino
            disk_ino = os.stat(pid_path).st_ino
        except FileNotFoundError:
            os.close(fd)
            continue
        if fd_ino != disk_ino:
            os.close(fd)
            continue

        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        os.fsync(fd)
        return fd
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=False)
    parser.add_argument(
        "--config", required=False, help="JSON string with global+exchanges overrides"
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    raw_cfg: dict = {}
    if args.config:
        try:
            raw_cfg = json.loads(args.config)
        except Exception as e:
            print(f"bad --config JSON: {e}", file=sys.stderr)
            return 2

    global_cfg = resolve_global_config(raw_cfg.get("global") if raw_cfg else None)
    if args.socket:
        global_cfg["socket_path"] = args.socket

    pid_lock_fd = _acquire_pid_lock(global_cfg["socket_path"])
    if pid_lock_fd is None:
        print("another ftcache daemon is already running — exiting", file=sys.stderr)
        return 0

    setup_daemon_logger(global_cfg.get("log_path"), level=args.log_level)
    logger.info(
        "starting ftcache daemon — socket=%s log=%s persistence=%s",
        global_cfg["socket_path"],
        global_cfg.get("log_path"),
        global_cfg.get("persistence_path"),
    )

    exchange_overrides = raw_cfg.get("exchanges") if raw_cfg else None
    daemon = Daemon(
        socket_path=global_cfg["socket_path"],
        global_cfg=global_cfg,
        exchange_overrides=exchange_overrides,
    )

    stopping = threading.Event()

    def _force_exit(why: str) -> None:
        logger.warning("%s — forcing exit", why)
        try:
            logging.shutdown()
        finally:
            os._exit(1)

    def _sig_handler(*_):
        if stopping.is_set():
            # A second signal is an operator saying the polite path is not working.
            _force_exit("second signal received")
        stopping.set()
        logger.info("signal received — requesting shutdown")
        daemon.request_shutdown()
        # The hard guarantee, and the reason it lives on a thread rather than in the event
        # loop: if the loop itself is wedged, no coroutine — not even the shutdown one —
        # will ever run again. A timer thread still fires, so SIGTERM always terminates
        # this process instead of leaving it alive, unreachable and holding its PID lock.
        killer = threading.Timer(
            SHUTDOWN_GRACE_S + 10,
            _force_exit,
            args=(f"shutdown still unfinished {SHUTDOWN_GRACE_S + 10:.0f}s after the signal",),
        )
        killer.daemon = True
        killer.start()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        asyncio.run(daemon.serve())
    except Exception as e:
        logger.exception("daemon crashed: %s", e)
        return 1
    finally:
        try:
            pid_path = global_cfg["socket_path"] + ".pid"
            try:
                fd_ino = os.fstat(pid_lock_fd).st_ino
                disk_ino = os.stat(pid_path).st_ino
                if fd_ino == disk_ino:
                    os.unlink(pid_path)
            except (FileNotFoundError, OSError):
                pass
            fcntl.flock(pid_lock_fd, fcntl.LOCK_UN)
            os.close(pid_lock_fd)
        except Exception:  # noqa: S110 - pid-lock release must never raise
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
