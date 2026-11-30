"""The token level shown by the status endpoints accounts for the time elapsed."""

import time

import pytest

from freqtrade.ohlcv_cache.daemon import Daemon, TokenBucket


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def _bucket(tokens: float) -> TokenBucket:
    bucket = TokenBucket(rate_per_s=19.0, burst=150)
    bucket._last_refill = time.monotonic()
    bucket.tokens = tokens
    return bucket


@pytest.mark.parametrize("elapsed,expected", [(0, 26.0), (2, 64.0), (3600, 150.0)])
def test_tokens_available_follows_the_clock(clock, elapsed, expected):
    bucket = _bucket(26.0)
    clock[0] += elapsed
    assert bucket.tokens_available == pytest.approx(expected)


def test_tokens_available_uses_the_reduced_backoff_rate(clock):
    bucket = _bucket(0.0)
    bucket._backoff_factor = 2.0
    clock[0] += 2
    assert bucket.tokens_available == pytest.approx(19.0)


def test_reading_the_level_does_not_touch_the_limiter(clock):
    bucket = _bucket(26.0)
    last_refill = bucket._last_refill
    clock[0] += 2
    for _ in range(5):
        assert bucket.tokens_available == pytest.approx(64.0)
    assert (bucket.tokens, bucket._last_refill) == (26.0, last_refill)

    bucket._refill()  # the real refill still grants the whole elapsed time, once
    assert bucket.tokens == pytest.approx(64.0)


def test_status_outputs_show_the_current_level(tmp_path, clock):
    d = Daemon(str(tmp_path / "t.sock"), {})
    d.budgets["hyperliquid"] = _bucket(26.21)
    clock[0] += 3600

    stats = d._collect_budget_stats()
    assert stats["budget_hyperliquid"]["tokens_available"] == 150.0
    fleet = d._handle_fleet_status({"req_id": "r"})
    assert fleet["rate_limiters"]["hyperliquid"]["tokens_available"] == 150.0
    assert d.budgets["hyperliquid"].tokens == 26.21
