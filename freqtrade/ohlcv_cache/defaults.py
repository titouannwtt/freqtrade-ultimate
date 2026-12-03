"""
Hardcoded defaults for the shared OHLCV cache daemon.

These values are shipped with the fork and used when no override is
provided via ~/.freqtrade/ftcache.yaml. Rate limits are intentionally
set below the exchange-documented thresholds to leave headroom for
order placement traffic.
"""

from pathlib import Path


def default_socket_path() -> str:
    import os

    return f"/tmp/ftcache-{os.getuid()}.sock"


def default_lock_path() -> str:
    import os

    return f"/tmp/ftcache-{os.getuid()}.lock"


def default_persistence_dir() -> Path:
    return Path.home() / ".freqtrade" / "ftcache"


def default_log_dir() -> Path:
    return Path.home() / ".freqtrade" / "ftcache" / "logs"


GLOBAL_DEFAULTS: dict = {
    "socket_path": None,  # resolved lazily via default_socket_path()
    "lock_path": None,
    "persistence_path": None,
    "log_path": None,
    "max_candles_per_series": 5000,
    "idle_series_ttl_hours": 48,
    # Keep the daemon alive comfortably longer than a typical bot cycle
    # (process_throttle_secs can be 30-60s) so it doesn't churn on warmup gaps
    # between pairlist refresh and the first trade cycle.
    "idle_daemon_shutdown_s": 600,
    "healthcheck_interval_s": 30,
    "fallback_on_error": True,
    # Single-request wall-clock budget on the client side. With N bots x
    # 40 pairs x multiple timeframes, the token bucket queue can be very
    # deep on cold start. A short timeout causes cascade failure: client
    # falls back to direct ccxt, adds API pressure, 429, daemon backs
    # off, more timeouts.
    # Lowered 900s -> 240s: at 900s a single "daemon busy" spike froze live
    # bots for a full 15 min (no heartbeat, no pricing, no exit evaluation).
    # 240s caps that stall at 4 min before falling back to direct ccxt, which
    # is a much better failure mode for live bots than a 15-min freeze. Trade-off:
    # on a *cold start* (all bots restarting at once, very deep queue) a lower
    # timeout can trigger fallback-to-ccxt cascade — stagger restarts to avoid it.
    "client_timeout_s": 240,
    "client_spawn_timeout_s": 15,
    # Maximum random startup delay (seconds) applied once per client
    # singleton to stagger initial connections and avoid thundering herd
    # when many bots restart simultaneously.  Set to 0 to disable.
    "client_stagger_s": 30,
    # Feather flush cadence (seconds). Only writes dirty series.
    "flush_interval_s": 30,
    # Shared positions cache TTL (seconds). All bots share one wallet, so the
    # daemon coalesces fetch_positions into one real API call per TTL window and
    # serves it to every bot. 15s (vs the old 3s) cuts positions API pressure
    # ~5x while staying well under the bot-side 45s staleness guard
    # (mixin _STALE_POSITIONS_MAX_AGE_S), which still forces a fresh CRITICAL
    # fetch whenever a bot actually holds an open position.
    "positions_cache_ttl_s": 15,
    # --- Mixin-side positions refresher (see docs/dev/positions_refresher_plan_v2.md) ---
    # A per-bot background thread that keeps the local positions cache fresh,
    # decoupled from the OHLCV backoff, so a "daemon busy" spike can't freeze a
    # live bot for the whole client_timeout window. Phase 1 ships the config +
    # the monotonic cache guard; the thread/circuit-breaker land in later phases.
    "positions_refresh_enabled": False,  # master flag — off until the refresher lands + is piloted
    "positions_refresh_interval_s": 10,  # nominal cadence
    "positions_refresh_jitter_pct": 0.3,  # +/-30% to desync the fleet
    "positions_refresh_backoff_max_s": 120,  # cap on the adaptive backoff after consecutive failures
    "positions_soft_stale_s": 45,  # cache older than this -> best-effort direct fetch
    "positions_hard_stale_s": 90,  # circuit breaker: older than this -> refuse risky actions
    # Seconds an ENTRY may wait, synchronously, for the positions view to become
    # trustworthy again before the circuit breaker decides (0 = current behaviour:
    # the entry is refused for this cycle). Only worth raising on a bot whose
    # signals are too rare to survive a lost candle; hard-capped at 10s bot-side.
    "positions_wait_on_entry_s": 0,
    "positions_equiv_check_interval_s": 3600,  # HL public-vs-signed field cross-check cadence
    "positions_report_to_daemon": True,  # push refreshed positions to the shared cache (non-blocking)
    # --- Phase 5: daemon-side central positions fetch ---
    # The daemon fetches clearinghouseState ONCE per wallet on a timer (public
    # /info, address-only — no private key) and serves it to every bot, instead
    # of each bot hitting /info itself. Collapses N identical /info calls into 1,
    # which is what saturates the endpoint once the refresher is fleet-wide. The
    # per-bot refresher stays as the fallback (fires only if the daemon cache is
    # stale), so there's no single point of failure. Opt-in; the daemon learns
    # the (exchange -> wallet) target from the first positions_get carrying it.
    # Enabled by default but DORMANT until an updated bot teaches it a wallet, so
    # it's a no-op on daemons that only serve old-code bots (and it sidesteps the
    # respawn race: the daemon runs whatever code is on disk regardless of which
    # bot respawns it, but the *config* comes from resolve_global_config here).
    "positions_daemon_fetch_enabled": True,
    "positions_daemon_fetch_interval_s": 10,
    # --- Stale-while-revalidate (SWR) for live OHLCV ---
    # Under fleet-scale load the token bucket queue goes hundreds deep and a
    # synchronous gap-fill waits past client_timeout_s (240s), freezing a live
    # bot's whole cycle (the "CacheTimedOut / slow cycle: 240s candles" storm).
    # When the daemon already holds a reasonably-fresh cached copy of a live
    # series and only the recent tail is missing, it serves the cache
    # IMMEDIATELY and fills the gap in the BACKGROUND instead of blocking the
    # client. A candle at most a few periods stale is far better than a 240s
    # frozen cycle; the bot re-requests next cycle and gets the refreshed copy.
    "swr_enabled": True,
    # Serve stale while the cached series is within this many timeframe periods
    # of now (e.g. 8 -> a 5m series may be served up to 40m stale before a
    # synchronous refetch). Bigger = more headroom against the client ever
    # blocking on a fetch (the slow-cycle cause), at the cost of staler data.
    "swr_max_stale_candles": 8,
    # Dry-run bots tolerate more staleness: they piggyback on the cache the live
    # bots keep warm. While a live bot is connected for the same exchange and
    # trading mode they never drive background refreshes, so they stop consuming
    # the scarce IP fetch budget; a series no live bot watches then drifts this
    # stale before a lazy LOW-priority refetch.
    "swr_dry_max_stale_candles": 20,
    # Without such a live bot nobody keeps the cache warm: dry-run bots then drive
    # LOW-priority refreshes, at most one per series per this many seconds. A bot
    # re-requests a late series every cycle, and an illiquid pair may have no new
    # candle for minutes: unthrottled, one such series costs ~250 weight/min.
    "swr_dry_refresh_interval_s": 60,
    # ...and only when the missing part is just the recent tail (cache still
    # covers all but this many trailing candles). Guards against SWR-serving a
    # series that is missing a large chunk of its requested range.
    "swr_max_missing_tail_candles": 4,
    # Floor on the stale-serve window so tiny timeframes still get useful slack.
    "swr_min_stale_ms": 60000,
    # --- Priority bots (`shared_ohlcv_cache.priority_bot`, per-BOT) ---
    # A live bot flagged `priority_bot: true` sends its trading calls (orders, stops,
    # books, order follow-up) in the PRIME band, above CRITICAL. Daemon side, only while
    # at least one such bot is registered:
    #   * the non-urgent bands (HIGH/NORMAL/LOW) stop at `1 - prime_reserve_pct` of the
    #     weight budget (80 % with the shipped 0.20 reserve, the historical gate: measured
    #     22-23/10, a 25 % reserve (75 % gate) saturated the queue for the whole fleet
    #     with the 6h download running, 350-450 queued against 60-90 at an 80 % gate;
    #     the priority bots only use a small part of the reserve), so the reserve is free
    #     for the orders of the bots that trade;
    #   * one bot's PRIME grants are capped at `prime_cap_weight_per_min`; over it the
    #     request is DEMOTED to CRITICAL, never refused;
    #   * all priority bots together are capped at `prime_global_cap_weight_per_min` (0 =
    #     `prime_reserve_pct` x the weight budget, i.e. inside the reserve); over it the
    #     request is demoted to CRITICAL too;
    #   * PRIME and CRITICAL are held at 100 % of the weight budget (never above), the
    #     wait being wakeable by any new urgent request;
    #   * a PRIME request is abandoned by the daemon after `prime_acquire_max_wait_s`
    #     (100 s, a margin under the client's 120 s timeout, so a request is never both
    #     given up by the bot and granted later by the daemon);
    #   * the hot series of a priority bot are served at most `prime_swr_max_stale_candles`
    #     closed candles late; at most one synchronous refill per `prime_sync_fill_window_s`
    #     and per bot, held at most `prime_sync_fill_max_s`, the rest is served stale.
    "prime_reserve_pct": 0.20,
    "prime_cap_weight_per_min": 150,
    "prime_swr_max_stale_candles": 1,
    "prime_global_cap_weight_per_min": 0,
    "prime_acquire_max_wait_s": 100,
    "prime_sync_fill_max_s": 5,
    "prime_sync_fill_window_s": 30,
    # --- Hot timeframes (per-BOT, not read here) ---
    # `shared_ohlcv_cache.hot_timeframes: ["5m"]` in a LIVE bot's config declares
    # the timeframe it trades on. It is consumed client-side
    # (OhlcvCacheClient.hot_timeframes) and travels per request as `hot`, so it is
    # deliberately absent from GLOBAL_DEFAULTS: it must be settable per bot, and
    # get_or_spawn() only forwards daemon-global keys to the daemon process.
    # Effect on the daemon (see _handle_fetch): the background refresh runs at
    # HIGH instead of LOW, and the refresh window is anchored on the candle
    # boundary instead of free-running. Costs no extra requests overall — the
    # drain loop caps total spend at 80% of weight_budget_per_min regardless —
    # it reallocates that fixed budget towards the series a live bot trades on.
}


# Hyperliquid API weight map.  The HL API charges a "weight" per request
# type.  Total budget is 1200 weight / minute / IP.  We convert to a
# weight-per-second TokenBucket so the daemon never exceeds the limit.
#
# Info requests cost 20 unless whitelisted at 2 (clearinghouseState, allMids,
# l2Book, ...).  candleSnapshot and fundingHistory additionally charge weight
# per items returned (1 per 60 candles / 1 per 20 funding entries) — the
# "*_per_items" entries below feed that surcharge (computed on the requested
# limit).  A 5000-candle warmup chunk therefore really costs ~104, not 4;
# underestimating this kept the daemon in permanent 429 backoff.
#
# Source: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits
HL_WEIGHT_MAP: dict[str, float] = {
    "fetch": 20.0,  # candleSnapshot (base)
    "fetch_per_items": 60.0,  # +1 weight per 60 candles returned
    "fetch_max_items": 5000.0,  # candleSnapshot returns at most 5000 candles
    "funding_history": 20.0,  # fundingHistory (base)
    "funding_history_per_items": 20.0,  # +1 weight per 20 items returned
    # fundingHistory returns at most 500 entries per call, no matter the
    # requested limit.  Without this cap a limit=5000 warmup request was
    # charged 270 weight — above burst (150), deadlocking the token bucket.
    "funding_history_max_items": 500.0,
    "tickers": 20.0,  # info (allMids + meta)
    "positions_get": 2.0,  # clearinghouseState
    "positions_put": 0.0,  # local cache write, no API call
    "balances_get": 2.0,  # clearinghouseState
    "balances_put": 0.0,  # local cache write, no API call
    "markets": 20.0,  # meta (load_markets)
    "funding_rates": 20.0,  # info
    "leverage_tiers": 20.0,  # meta
    "acquire": 1.0,  # default for bot-side REST (orders)
}

HL_WEIGHT_BUDGET_PER_MIN = 1200
# All order traffic now goes through the daemon (acquire tokens),
# so we can use 95% of the real budget.
HL_EFFECTIVE_BUDGET_PER_MIN = int(HL_WEIGHT_BUDGET_PER_MIN * 0.95)


# Per-exchange defaults. Rate limits are "per second" budgets.
# For Hyperliquid: weight-based (1 unit = 1 weight).
# For others: flat token-based (1 unit = 1 request).
EXCHANGE_DEFAULTS: dict[str, dict] = {
    "hyperliquid": {
        # 1140 weight/min ÷ 60 = 19 weight/sec steady.  Burst must exceed the
        # largest single request cost (5000-candle chunk ≈ 104 weight) or the
        # token bucket can never grant it (tokens are capped at burst).
        "rate_per_s": HL_EFFECTIVE_BUDGET_PER_MIN / 60.0,
        "burst": 150.0,
        "weight_mode": True,
        "weight_budget_per_min": HL_EFFECTIVE_BUDGET_PER_MIN,
        "weight_map": HL_WEIGHT_MAP,
        "refresh_overlap_candles": 5,
        "max_candles_per_call": 5000,
        "supports_mark": True,
        "supports_funding": True,
        "skip_cache_for_cdn": False,
    },
    "binance": {
        "rate_per_s": 15,
        "burst": 30,
        "refresh_overlap_candles": 3,
        "max_candles_per_call": 1000,
        "supports_mark": True,
        "supports_funding": True,
        "skip_cache_for_cdn": True,  # binance.vision bypass
    },
    "gate": {
        "rate_per_s": 8,
        "burst": 15,
        "refresh_overlap_candles": 3,
        "max_candles_per_call": 1000,
        "supports_mark": False,
        "supports_funding": True,
    },
    "kucoin": {
        "rate_per_s": 10,
        "burst": 20,
        "refresh_overlap_candles": 3,
        "max_candles_per_call": 1500,
        "supports_mark": False,
        "supports_funding": False,
    },
    "kraken": {
        "rate_per_s": 1,
        "burst": 2,
        "refresh_overlap_candles": 3,
        "max_candles_per_call": 720,
        "supports_mark": False,
        "supports_funding": False,
    },
}


def resolve_global_config(overrides: dict | None = None) -> dict:
    cfg = dict(GLOBAL_DEFAULTS)
    if overrides:
        cfg.update(overrides)
    if cfg["socket_path"] is None:
        cfg["socket_path"] = default_socket_path()
    if cfg["lock_path"] is None:
        cfg["lock_path"] = default_lock_path()
    if cfg["persistence_path"] is None:
        cfg["persistence_path"] = str(default_persistence_dir())
    if cfg["log_path"] is None:
        cfg["log_path"] = str(default_log_dir() / "daemon.log")
    return cfg


def resolve_exchange_config(exchange_id: str, overrides: dict | None = None) -> dict:
    base = dict(EXCHANGE_DEFAULTS.get(exchange_id, {}))
    if overrides:
        base.update(overrides)
    return base
