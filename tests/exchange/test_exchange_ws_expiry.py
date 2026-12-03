"""Expiry of websocket subscriptions, and its interplay with the worker's candle offset."""

from datetime import UTC, datetime
from threading import RLock

import pytest

from freqtrade import worker as worker_module
from freqtrade.enums import CandleType
from freqtrade.exchange import exchange_ws as ws_module
from freqtrade.exchange import timeframe_to_next_date
from freqtrade.exchange.exchange_ws import WATCH_EXPIRY_GRACE_S, ExchangeWS
from freqtrade.worker import Worker


KEY = ("BTC/USDC:USDC", "5m", CandleType.FUTURES)
TF_S = 300
T0 = 1_796_043_600  # a 5m boundary
# Worker: 1s + 5s + at most 120s of spread for a dry-run bot
MAX_DRY_OFFSET_S = 126.0


def _ws(mocker):
    ws = ExchangeWS.__new__(ExchangeWS)  # no thread, no event loop
    ws._state_lock = RLock()
    ws._klines_watching = set()
    ws._klines_last_request = {}
    ws._klines_last_refresh = {}
    ws._ccxt_object = mocker.MagicMock(ohlcvs={})
    return ws


@pytest.mark.parametrize(
    "age_s,kept",
    [
        (300, True),
        (376, True),  # seen live: requested right at a close, then 78.9s after the next
        (TF_S + MAX_DRY_OFFSET_S, True),
        (TF_S + WATCH_EXPIRY_GRACE_S, True),
        (TF_S + WATCH_EXPIRY_GRACE_S + 1, False),
    ],
)
def test_cleanup_expired_grace(mocker, age_s, kept):
    ws = _ws(mocker)
    ws._klines_watching.add(KEY)
    ws._klines_last_request[KEY] = T0 * 1000
    ws._klines_last_refresh[KEY] = T0 * 1000
    ws._ccxt_object.ohlcvs = {KEY[0]: {KEY[1]: [[T0 * 1000, 1, 1, 1, 1, 1]]}}
    mocker.patch.object(ws_module, "dt_ts", lambda *a: int((T0 + age_s) * 1000))

    ws.cleanup_expired()

    assert (KEY in ws._klines_watching) is kept
    assert (KEY[1] in ws._ccxt_object.ohlcvs[KEY[0]]) is kept
    assert (KEY in ws._klines_last_refresh) is kept


def _removals(mocker, offset_s: float, hours: int = 2) -> int:
    """Drive the real Worker._throttle() and cleanup_expired() on a fake clock.

    Minimal bot: one pair, freshly subscribed. The websocket is only usable once it also
    holds the previous candle. Until then the bot gets a stale answer, so the candle stays
    due and every cycle is long enough to run across the next boundary.
    """
    now = [T0 + offset_s]
    mocker.patch.object(worker_module.time, "time", lambda: now[0])
    mocker.patch.object(ws_module, "dt_ts", lambda *a: int(now[0] * 1000))
    mocker.patch.object(
        worker_module,
        "timeframe_to_next_date",
        lambda tf: timeframe_to_next_date(tf, datetime.fromtimestamp(now[0], UTC)),
    )
    ws = _ws(mocker)
    worker = Worker.__new__(Worker)
    worker._sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    state = {"have": 0, "subscribed_at": 0, "removed": 0}

    def cycle():
        candle = int(now[0] // TF_S * TF_S)
        if state["have"] >= candle:
            now[0] += 0.3
            return
        was_watching = KEY in ws._klines_watching
        ws.cleanup_expired()  # as triggered by the request for another pair
        if KEY not in ws._klines_watching:
            state["removed"] += was_watching
            state["subscribed_at"] = candle
        ws._klines_watching.add(KEY)
        ws._klines_last_request[KEY] = int(now[0] * 1000)
        if state["subscribed_at"] < candle:
            state["have"] = candle
            now[0] += 0.3
        else:
            now[0] += 1.6

    end = now[0] + hours * 3600
    while now[0] < end:
        worker._throttle(cycle, 5, timeframe="5m", timeframe_offset=offset_s)
    return state["removed"]


@pytest.mark.parametrize("offset_s", [1.0, 5.9, 15.0, 78.9, MAX_DRY_OFFSET_S])
def test_candle_offset_never_expires_an_active_subscription(mocker, offset_s):
    assert _removals(mocker, offset_s) == 0


def test_short_grace_reproduces_the_removal_loop(mocker):
    """Guards the simulation itself: the former 20s grace must fail it."""
    mocker.patch.object(ws_module, "WATCH_EXPIRY_GRACE_S", 20)
    assert _removals(mocker, 78.9) >= 10
