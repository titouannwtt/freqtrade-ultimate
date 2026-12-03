"""Series that are not due for download must stay subscribed on the websocket.

Without it, a series restored from the klines cache (or one whose watch task was stopped
by reset_connections()) only got subscribed at its next close, which was then fetched over
REST for every pair at once: a rate-limited "slow cycle" per timeframe after each restart.
"""

from threading import RLock
from unittest.mock import MagicMock

from pandas import DataFrame

from freqtrade.enums import CandleType
from freqtrade.exchange import exchange_ws as ws_module
from freqtrade.exchange.exchange_ws import ExchangeWS
from tests.conftest import get_patched_exchange


H1 = ("BTC/USDC:USDC", "1h", CandleType.FUTURES)
H4 = ("BTC/USDC:USDC", "4h", CandleType.FUTURES)


def _ws(mocker):
    ws = ExchangeWS.__new__(ExchangeWS)  # no thread, no event loop
    ws._state_lock = RLock()
    ws._klines_watching = set()
    ws._klines_scheduled = set()
    ws._klines_last_request = {}
    ws._klines_last_refresh = {}
    ws._loop = MagicMock()
    ws._schedule_while_true = MagicMock(return_value="coro")
    return ws


def test_keep_watching_subscribes_unwatched_series(mocker):
    ws = _ws(mocker)
    run = mocker.patch.object(ws_module.asyncio, "run_coroutine_threadsafe")
    mocker.patch.object(ws_module, "dt_ts", return_value=1_000)

    ws.keep_watching([H1, H4])

    assert ws._klines_watching == {H1, H4}
    assert ws._klines_last_request == {H1: 1_000, H4: 1_000}
    run.assert_called_once_with("coro", loop=ws._loop)


def test_keep_watching_running_tasks_only_refreshes_request_time(mocker):
    ws = _ws(mocker)
    ws._klines_watching = {H1, H4}
    ws._klines_scheduled = {H1, H4}
    ws._klines_last_request = {H1: 1, H4: 1}
    run = mocker.patch.object(ws_module.asyncio, "run_coroutine_threadsafe")
    mocker.patch.object(ws_module, "dt_ts", return_value=2_000)

    ws.keep_watching([H1, H4])

    run.assert_not_called()
    assert ws._klines_last_request == {H1: 2_000, H4: 2_000}


def test_keep_watching_resubscribes_after_reset(mocker):
    """reset_connections() stops every task: they leave both sets."""
    ws = _ws(mocker)
    ws._klines_scheduled = {H4}
    run = mocker.patch.object(ws_module.asyncio, "run_coroutine_threadsafe")

    ws.keep_watching([H1, H4])

    assert ws._klines_watching == {H1, H4}
    run.assert_called_once()


def test_keep_watching_noop_without_pairs_or_loop(mocker):
    ws = _ws(mocker)
    run = mocker.patch.object(ws_module.asyncio, "run_coroutine_threadsafe")
    ws.keep_watching([])
    del ws._loop
    ws._loop_ready = MagicMock(wait=MagicMock(return_value=False))
    ws.keep_watching([H1])

    run.assert_not_called()
    assert ws._klines_watching == set()


def test_build_dl_jobs_keeps_cached_series_watched(mocker, default_conf_usdt):
    default_conf_usdt["trading_mode"] = "futures"
    default_conf_usdt["margin_mode"] = "isolated"
    exchange = get_patched_exchange(mocker, default_conf_usdt)
    exchange._exchange_ws = MagicMock()
    mocker.patch.object(type(exchange), "timeframes", ["1h", "4h", "8h"], create=True)
    mocker.patch.object(exchange, "_build_coroutine", return_value=MagicMock())
    due = ("ETH/USDC:USDC", "1h", CandleType.FUTURES)
    funding = ("BTC/USDC:USDC", "8h", CandleType.FUNDING_RATE)
    mocker.patch.object(exchange, "get_option", return_value="8h")
    for key in (H1, H4, due, funding):
        exchange._klines[key] = DataFrame({"date": [1]})
    mocker.patch.object(
        exchange, "_now_is_time_to_refresh", side_effect=lambda p, tf, ct: (p, tf, ct) == due
    )

    jobs, cached = exchange._build_ohlcv_dl_jobs([H1, H4, due, funding], None, True)

    assert len(jobs) == 1
    assert set(cached) == {H1, H4, funding}
    exchange._exchange_ws.keep_watching.assert_called_once()
    assert set(exchange._exchange_ws.keep_watching.call_args[0][0]) == {H1, H4}


def test_build_dl_jobs_no_keep_watching_without_cache(mocker, default_conf_usdt):
    exchange = get_patched_exchange(mocker, default_conf_usdt)
    exchange._exchange_ws = MagicMock()
    mocker.patch.object(exchange, "_build_coroutine", return_value=MagicMock())

    exchange._build_ohlcv_dl_jobs([("ETH/USDT", "5m", CandleType.SPOT)], None, False)

    exchange._exchange_ws.keep_watching.assert_not_called()
