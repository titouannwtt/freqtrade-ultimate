"""Background refreshes driven by dry-run bots when no live bot keeps the cache warm."""

import asyncio
import time

import pytest

from freqtrade.ohlcv_cache.daemon import Daemon, TokenBucket


TF = 300_000
PAIR = "BTC/USDC:USDC"
DRY, LIVE = 1, 2


@pytest.fixture
def clock(monkeypatch):
    """Controllable wall and monotonic clocks, starting mid-candle."""

    class _Clock:
        wall = (int(time.time() * 1000) // TF * TF + TF // 2) / 1000
        mono = 1000.0

        def advance(self, seconds):
            self.wall += seconds
            self.mono += seconds

    c = _Clock()
    monkeypatch.setattr(time, "time", lambda: c.wall)
    monkeypatch.setattr(time, "monotonic", lambda: c.mono)
    return c


def _daemon(tmp_path, *, behind=1, pairs=(PAIR,), **cfg):
    d = Daemon(str(tmp_path / "t.sock"), cfg)
    end = int(time.time() * 1000) // TF * TF - behind * TF
    for pair in pairs:
        series = d.store.get_or_create("hyperliquid", "futures", pair, "5m", "futures", TF)
        series.merge([[end - i * TF, 1, 1, 1, 1, 1.0] for i in range(39, -1, -1)])
    d.refreshes = []
    d._schedule_swr_refresh = lambda series, *a, **k: d.refreshes.append((series.pair, a[-1]))
    _register(d, DRY, "dry", dry_run=True)
    return d


def _register(d, conn_id, name, *, dry_run, exchange="hyperliquid", trading_mode="futures"):
    info = {"exchange": exchange, "trading_mode": trading_mode, "dry_run": dry_run}
    d.registry.register(name, info, conn_id)


def _fetch(d, *, conn_id=DRY, pair=PAIR, hot=False):
    req = {
        "op": "fetch",
        "req_id": "r",
        "exchange": "hyperliquid",
        "trading_mode": "futures",
        "pair": pair,
        "timeframe": "5m",
        "candle_type": "futures",
        "since_ms": None,
        "limit": 10,
        "hot": hot,
    }
    resp = asyncio.run(d._handle_fetch(req, conn_id=conn_id))
    assert resp["served_from"] == "stale"


def test_a_lone_dry_bot_drives_the_refresh(tmp_path, clock):
    d = _daemon(tmp_path)
    _fetch(d)
    assert d.refreshes == [(PAIR, TokenBucket.LOW)]


def test_a_dry_refresh_is_always_low_priority(tmp_path, clock):
    builder_dex = "XYZ-GOLD/USDC:USDC"
    d = _daemon(tmp_path, pairs=(PAIR, builder_dex))
    _fetch(d, hot=True)
    _fetch(d, pair=builder_dex)
    assert [prio for _, prio in d.refreshes] == [TokenBucket.LOW, TokenBucket.LOW]


def test_several_dry_bots_share_one_refresh(tmp_path, clock):
    d = _daemon(tmp_path)
    _register(d, 3, "dry-2", dry_run=True)
    _fetch(d)
    _fetch(d, conn_id=3)
    assert len(d.refreshes) == 1


@pytest.mark.parametrize("trading_mode", ["futures", ""])
def test_a_live_bot_on_the_same_market_silences_dry_refreshes(tmp_path, clock, trading_mode):
    d = _daemon(tmp_path)
    _register(d, LIVE, "live", dry_run=False, trading_mode=trading_mode)
    _fetch(d)
    assert not d.refreshes

    _fetch(d, conn_id=LIVE)
    assert len(d.refreshes) == 1


@pytest.mark.parametrize(
    "other", [{"exchange": "binance"}, {"trading_mode": "spot"}], ids=["exchange", "mode"]
)
def test_a_live_bot_on_another_market_does_not_count(tmp_path, clock, other):
    d = _daemon(tmp_path)
    _register(d, LIVE, "live", dry_run=False, **other)
    _fetch(d)
    assert len(d.refreshes) == 1


def test_dry_refreshes_resume_when_the_live_bot_disconnects(tmp_path, clock):
    d = _daemon(tmp_path)
    _register(d, LIVE, "live", dry_run=False)
    _fetch(d)
    assert not d.refreshes

    d.registry.unregister(LIVE)
    _fetch(d)
    assert len(d.refreshes) == 1


def test_dry_refreshes_are_throttled_per_series(tmp_path, clock):
    other = "ETH/USDC:USDC"
    d = _daemon(tmp_path, pairs=(PAIR, other))
    for _ in range(12):  # one request per 5s cycle, i.e. 60s
        _fetch(d)
        clock.advance(5)
    assert len(d.refreshes) == 1

    _fetch(d, pair=other)  # its own budget
    _fetch(d)  # 60s elapsed
    assert [pair for pair, _ in d.refreshes] == [PAIR, other, PAIR]


def test_the_throttle_does_not_apply_to_live_bots(tmp_path, clock):
    d = _daemon(tmp_path)
    _register(d, LIVE, "live", dry_run=False)
    _fetch(d, conn_id=LIVE)
    _fetch(d, conn_id=LIVE)
    assert len(d.refreshes) == 2


def test_the_interval_is_configurable(tmp_path, clock):
    d = _daemon(tmp_path, swr_dry_refresh_interval_s=10)
    _fetch(d)
    clock.advance(10)
    _fetch(d)
    assert len(d.refreshes) == 2


def test_the_refresh_brings_the_series_up_to_date(tmp_path):
    """End to end with the real background task and a fake exchange."""
    now_ms = int(time.time() * 1000)
    if TF - now_ms % TF < 5_000:
        pytest.skip("too close to a candle boundary")
    d = _daemon(tmp_path, behind=2)
    del d._schedule_swr_refresh  # back to the real method
    calls = []

    class _Fetcher:
        async def fetch_ohlcv(self, pair, timeframe, since_ms, limit, candle_type, **kw):
            calls.append(limit)
            return [[since_ms + i * TF, 1, 2, 0.5, 1.5, 9.0] for i in range(limit)]

    d._get_fetcher = lambda ex, mode: _Fetcher()
    req = {
        "op": "fetch", "req_id": "r", "exchange": "hyperliquid", "trading_mode": "futures",
        "pair": PAIR, "timeframe": "5m", "candle_type": "futures", "since_ms": None, "limit": 10,
    }  # fmt: skip

    async def scenario():
        first = await d._handle_fetch(req, conn_id=DRY)
        await asyncio.gather(*list(d._swr_tasks))
        return first, await d._handle_fetch(req, conn_id=DRY)

    first, second = asyncio.run(scenario())
    assert first["served_from"] == "stale"
    assert second["served_from"] == "cache"
    assert int(second["data"][-1][0]) == now_ms // TF * TF
    assert len(calls) == 1
