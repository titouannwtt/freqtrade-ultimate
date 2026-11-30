"""A series loaded from disk is refreshed synchronously before it may be served stale."""

import asyncio
import time

import pytest

from freqtrade.ohlcv_cache.daemon import Daemon
from freqtrade.ohlcv_cache.persistence import FeatherPersistence
from freqtrade.ohlcv_cache.store import CandleStore


TF = 3_600_000
PAIR = "BTC/USDC:USDC"
KEY = ("hyperliquid", "futures", PAIR, "1h", "futures", TF)
BOTS = {
    "dry": {"dry_run": True},
    "live": {"dry_run": False},
    "prime": {"dry_run": False, "priority_bot": True},
}


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    """Mid-candle wall clock, so that no test straddles a candle boundary."""
    now_s = (int(time.time() * 1000) // TF * TF + TF // 2) / 1000
    monkeypatch.setattr(time, "time", lambda: now_s)


class _Fetcher:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def fetch_ohlcv(self, pair, timeframe, since_ms, limit, candle_type, **kw):
        self.calls.append((since_ms, limit))
        if self.fail:
            raise RuntimeError("exchange down")
        return [[since_ms + i * TF, 1, 2, 0.5, 1.5, 200.0] for i in range(limit)]


def _forming() -> int:
    return int(time.time() * 1000) // TF * TF


def _rows(behind: int, n: int = 40):
    end = _forming() - behind * TF
    return [[end - i * TF, 1, 1, 1, 1, 100.0] for i in range(n - 1, -1, -1)]


def _restarted(tmp_path, behind: int, bot: str = "dry"):
    """A daemon that has just loaded a series `behind` candles old from disk."""
    root = tmp_path / "cache"
    before = CandleStore()
    before.get_or_create(*KEY).merge(_rows(behind))
    assert FeatherPersistence(root, before).flush_dirty() == 1

    d = Daemon(str(tmp_path / "t.sock"), {"persistence_path": str(root)})
    assert d.persistence.load_all() == 1
    return _wire(d, bot)


def _wire(d, bot):
    fetcher = _Fetcher()
    d._get_fetcher = lambda ex, mode: fetcher
    d.background = []
    d._schedule_swr_refresh = lambda *a, **k: d.background.append(a)
    d.registry.register("bot", {"exchange": "hyperliquid", **BOTS[bot]}, 1)
    return d, d.store.get_or_create(*KEY), fetcher


def _fetch(d, *, since_ms=None, hot=False):
    req = {
        "op": "fetch",
        "req_id": "r",
        "exchange": "hyperliquid",
        "trading_mode": "futures",
        "pair": PAIR,
        "timeframe": "1h",
        "candle_type": "futures",
        "since_ms": since_ms,
        "limit": 10,
        "hot": hot,
    }
    return asyncio.run(d._handle_fetch(req, conn_id=1))


@pytest.mark.parametrize("behind", [1, 3])
@pytest.mark.parametrize("bot", list(BOTS))
def test_first_request_after_disk_load_fills_the_gap(tmp_path, bot, behind):
    d, series, fetcher = _restarted(tmp_path, behind, bot)
    assert series.needs_sync_refresh

    resp = _fetch(d, hot=bot == "prime")

    assert resp["served_from"] == "partial"
    assert len(fetcher.calls) == 1
    assert fetcher.calls[0][1] < 10  # only the tail, not the whole request
    ts = [int(row[0]) for row in resp["data"]]
    assert ts == [_forming() - i * TF for i in range(9, -1, -1)]  # fresh, no hole
    assert not series.needs_sync_refresh
    assert not d.background


def test_series_not_loaded_from_disk_keeps_stale_while_revalidate(tmp_path):
    for bot, refreshes in (("dry", 0), ("live", 1)):
        d, series, fetcher = _wire(Daemon(str(tmp_path / "t.sock"), {}), bot)
        series.merge(_rows(behind=1))
        assert not series.needs_sync_refresh
        assert _fetch(d)["served_from"] == "stale"
        assert not fetcher.calls
        assert len(d.background) == refreshes


def test_stale_serving_resumes_after_the_refresh(tmp_path, monkeypatch):
    d, _, fetcher = _restarted(tmp_path, behind=3)
    _fetch(d)
    later = time.time() + TF / 1000
    monkeypatch.setattr(time, "time", lambda: later)

    assert _fetch(d)["served_from"] == "stale"
    assert len(fetcher.calls) == 1


def test_failed_refresh_is_retried_on_the_next_request(tmp_path):
    d, series, fetcher = _restarted(tmp_path, behind=3)
    fetcher.fail = True
    resp = _fetch(d)
    assert resp["served_from"] == "fetch"
    assert series.needs_sync_refresh
    n_calls = len(fetcher.calls)
    assert n_calls >= 1

    fetcher.fail = False
    assert _fetch(d)["served_from"] == "partial"
    assert len(fetcher.calls) == n_calls + 1
    assert not series.needs_sync_refresh


def test_up_to_date_series_costs_no_fetch_until_the_next_candle(tmp_path, monkeypatch):
    d, series, fetcher = _restarted(tmp_path, behind=0)
    assert _fetch(d)["served_from"] == "cache"
    assert not fetcher.calls
    assert series.needs_sync_refresh

    later = time.time() + TF / 1000
    monkeypatch.setattr(time, "time", lambda: later)
    assert _fetch(d)["served_from"] == "partial"
    assert not series.needs_sync_refresh


def test_historic_request_does_not_clear_the_flag(tmp_path):
    d, series, fetcher = _restarted(tmp_path, behind=3)
    _fetch(d, since_ms=_forming() - 60 * TF)
    assert fetcher.calls
    assert series.needs_sync_refresh
