import asyncio

import pytest

from brokers.base import BrokerError, deterministic_client_id
from brokers.oanda_adapter import OandaAdapter
from tests.fakes import FakeHttpClient, FakeHttpResponse

FILL_OK = {
    "orderFillTransaction": {
        "id": "55",
        "price": "1.10010",
        "tradeOpened": {"tradeID": "56", "units": "1000", "price": "1.10010"},
    }
}


def adapter(script, **kw):
    sleeps: list[float] = []

    async def fake_sleep(d):
        sleeps.append(d)

    client = FakeHttpClient(script)
    a = OandaAdapter("tok", "101-001", client=client, sleep=fake_sleep, base_delay=0.1, **kw)
    return a, client, sleeps


def run(coro):
    return asyncio.run(coro)


def test_live_requires_arming():
    with pytest.raises(BrokerError):
        OandaAdapter("t", "a", env="live", client=FakeHttpClient([]))
    assert OandaAdapter("t", "a", env="live", live_armed=True, client=FakeHttpClient([])).base_url.endswith("api-fxtrade.oanda.com")
    assert OandaAdapter("t", "a", client=FakeHttpClient([])).base_url.endswith("api-fxpractice.oanda.com")


def test_order_body_has_bracket_and_client_ids():
    a, client, _ = adapter([FakeHttpResponse(201, FILL_OK)])
    res = run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0986, 1.1031, "fx-abc"))
    body = client.requests[0]["json"]["order"]
    assert res.trade_id == "56" and not res.duplicate
    assert body["units"] == "1000"
    assert body["stopLossOnFill"]["price"] == "1.09860" and body["takeProfitOnFill"]["price"] == "1.10310"
    assert body["clientExtensions"]["id"] == "fx-abc" == body["tradeClientExtensions"]["id"]
    assert client.requests[0]["url"].endswith("/v3/accounts/101-001/orders")


def test_jpy_prices_use_three_decimals_and_short_units_negative():
    a, client, _ = adapter([FakeHttpResponse(201, FILL_OK)])
    run(a.place_market_order_with_sl_tp("USD_JPY", -500, 150.5, 149.0, "fx-j"))
    body = client.requests[0]["json"]["order"]
    assert body["units"] == "-500" and body["stopLossOnFill"]["price"] == "150.500"


@pytest.mark.parametrize(
    "units,sl,tp",
    [(1000, None, 1.2), (1000, 1.0, None), (1000, 0.0, 1.2), (0, 1.0, 1.2), (1000, 1.3, 1.2), (-1000, 1.0, 1.2)],
)
def test_never_sends_naked_or_inconsistent_orders(units, sl, tp):
    a, client, _ = adapter([])
    with pytest.raises(BrokerError):
        run(a.place_market_order_with_sl_tp("EUR_USD", units, sl, tp, "fx-1"))
    assert client.requests == []


def test_requires_client_id():
    a, client, _ = adapter([])
    with pytest.raises(BrokerError):
        run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0, 1.2, ""))


def test_backoff_on_429_and_5xx_then_success_for_reads():
    ok = FakeHttpResponse(200, {"account": {"balance": "1000", "NAV": "1010", "unrealizedPL": "10", "marginUsed": "5", "currency": "USD", "openTradeCount": 2}})
    a, client, sleeps = adapter([FakeHttpResponse(429, headers={"Retry-After": "2"}), FakeHttpResponse(503), ok])
    s = run(a.get_account_summary())
    assert s.equity == 1010 and s.currency == "USD" and s.open_trade_count == 2
    assert len(client.requests) == 3 and len(sleeps) == 2
    assert sleeps[0] >= 2.0  # honours Retry-After
    assert sleeps[1] > 0.1  # exponential growth


def test_gives_up_after_max_attempts():
    a, client, sleeps = adapter([FakeHttpResponse(500)] * 3, max_attempts=3)
    with pytest.raises(BrokerError):
        run(a.get_account_summary())
    assert len(client.requests) == 3 and len(sleeps) == 2


def test_4xx_is_not_retried():
    a, client, _ = adapter([FakeHttpResponse(400, {"errorMessage": "bad instrument"})])
    with pytest.raises(BrokerError, match="bad instrument"):
        run(a.get_candles("XXX_YYY", "H1"))
    assert len(client.requests) == 1


def test_retry_after_ambiguous_failure_never_double_fills():
    """POST hits a 502 (unknown whether it filled). The retry must first look for the client id."""
    open_trades = FakeHttpResponse(
        200,
        {"trades": [{"id": "77", "instrument": "EUR_USD", "price": "1.1001", "currentUnits": "1000", "openTime": "2025-03-05T10:00:00.000000000Z", "clientExtensions": {"id": "fx-dup"}, "stopLossOrder": {"price": "1.09"}}]},
    )
    a, client, _ = adapter([FakeHttpResponse(502), open_trades])
    res = run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-dup"))
    assert res.duplicate and res.trade_id == "77"
    posts = [r for r in client.requests if r["method"] == "POST"]
    assert len(posts) == 1  # the order was NOT re-sent


def test_retry_resends_when_first_attempt_really_failed():
    empty = FakeHttpResponse(200, {"trades": []})
    a, client, _ = adapter([FakeHttpResponse(503), empty, FakeHttpResponse(201, FILL_OK)])
    res = run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-new"))
    assert res.trade_id == "56" and not res.duplicate
    assert [r["method"] for r in client.requests] == ["POST", "GET", "POST"]
    ids = {r["json"]["order"]["clientExtensions"]["id"] for r in client.requests if r["method"] == "POST"}
    assert ids == {"fx-new"}  # same id on every attempt


def test_transport_timeout_is_retried():
    a, client, _ = adapter([asyncio.TimeoutError(), FakeHttpResponse(200, {"trades": []}), FakeHttpResponse(201, FILL_OK)])
    assert run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-t")).trade_id == "56"


def test_duplicate_error_response_resolves_to_existing_trade():
    dup = FakeHttpResponse(400, {"errorCode": "CLIENT_ORDER_ID_ALREADY_EXISTS", "errorMessage": "already exists"})
    open_trades = FakeHttpResponse(200, {"trades": [{"id": "9", "instrument": "EUR_USD", "price": "1.1", "currentUnits": "1000", "clientExtensions": {"id": "fx-x"}}]})
    a, _, _ = adapter([dup, open_trades])
    res = run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-x"))
    assert res.duplicate and res.trade_id == "9"


def test_rejected_and_cancelled_orders_raise():
    a, _, _ = adapter([FakeHttpResponse(400, {"errorMessage": "insufficient margin"})])
    with pytest.raises(BrokerError, match="insufficient margin"):
        run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-r"))
    a, _, _ = adapter([FakeHttpResponse(201, {"orderCancelTransaction": {"reason": "MARKET_HALTED"}})])
    with pytest.raises(BrokerError, match="MARKET_HALTED"):
        run(a.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "fx-c"))


def test_get_pricing_and_candles_parsing():
    pricing = FakeHttpResponse(200, {"prices": [{"instrument": "EUR_USD", "time": "2025-03-05T10:00:00.123456789Z", "tradeable": True, "bids": [{"price": "1.10000"}], "asks": [{"price": "1.10012"}]}]})
    candles = FakeHttpResponse(
        200,
        {"candles": [{"complete": True, "volume": 10, "time": "2025-03-05T08:00:00.000000000Z", "mid": {"o": "1.1", "h": "1.2", "l": "1.0", "c": "1.15"}},
                     {"complete": False, "volume": 1, "time": "2025-03-05T09:00:00.000000000Z", "mid": {"o": "1.15", "h": "1.16", "l": "1.14", "c": "1.15"}}]},
    )
    a, client, _ = adapter([pricing, candles])
    q = run(a.get_pricing(["EUR_USD"]))["EUR_USD"]
    assert q.spread_pips(0.0001) == pytest.approx(1.2) and q.tradeable and q.time.tzinfo is not None
    df = run(a.get_candles("EUR_USD", "H1", 2))
    assert list(df["complete"]) == [True, False] and df["close"].iloc[0] == 1.15
    assert client.requests[0]["params"]["instruments"] == "EUR_USD"


def test_get_pricing_missing_instrument_raises():
    a, _, _ = adapter([FakeHttpResponse(200, {"prices": []})])
    with pytest.raises(BrokerError):
        run(a.get_pricing(["EUR_USD"]))


def test_open_trades_parsing_including_missing_stop():
    resp = FakeHttpResponse(200, {"trades": [
        {"id": "1", "instrument": "EUR_USD", "price": "1.1", "currentUnits": "-500", "unrealizedPL": "-2.5", "openTime": "2025-03-05T10:00:00.000000000Z"},
        {"id": "2", "instrument": "GBP_USD", "price": "1.3", "currentUnits": "100", "stopLossOrder": {"price": "1.29"}, "takeProfitOrder": {"price": "1.32"}},
    ]})
    a, _, _ = adapter([resp])
    t1, t2 = run(a.get_open_trades())
    assert t1.stop_loss is None and t1.side == "SHORT" and t1.unrealized_pnl == -2.5
    assert t2.stop_loss == 1.29 and t2.take_profit == 1.32


def test_modify_stop_and_close_and_close_all():
    trades = FakeHttpResponse(200, {"trades": [{"id": "5", "instrument": "EUR_USD", "price": "1.1", "currentUnits": "100"}, {"id": "6", "instrument": "GBP_USD", "price": "1.3", "currentUnits": "100"}]})
    a, client, _ = adapter([trades, FakeHttpResponse(200, {})])
    run(a.modify_trade_sl("5", 1.095))
    put = client.requests[1]
    assert put["method"] == "PUT" and put["url"].endswith("/trades/5/orders")
    assert put["json"] == {"stopLoss": {"price": "1.09500", "timeInForce": "GTC"}}

    closed = FakeHttpResponse(200, {"orderFillTransaction": {"price": "1.1050", "pl": "12.34"}})
    a, client, _ = adapter([trades, closed, closed])
    results = run(a.close_all_trades())
    assert [r.trade_id for r in results] == ["5", "6"] and results[0].realized_pnl == 12.34
    assert client.requests[1]["json"] == {"units": "ALL"}


def test_close_all_attempts_every_trade_then_reports_failure():
    trades = FakeHttpResponse(200, {"trades": [{"id": "5", "instrument": "EUR_USD", "price": "1.1", "currentUnits": "100"}, {"id": "6", "instrument": "GBP_USD", "price": "1.3", "currentUnits": "100"}]})
    a, client, _ = adapter([trades, FakeHttpResponse(400, {"errorMessage": "nope"}), FakeHttpResponse(200, {"orderFillTransaction": {"price": "1.3", "pl": "1"}})])
    with pytest.raises(BrokerError, match="could not close trades"):
        run(a.close_all_trades())
    assert len(client.requests) == 3  # second close was still attempted


def test_modify_stop_on_unknown_trade_raises():
    a, _, _ = adapter([FakeHttpResponse(200, {"trades": []})])
    with pytest.raises(BrokerError):
        run(a.modify_trade_sl("404", 1.0))


def test_client_id_is_deterministic():
    a = deterministic_client_id("EUR_USD", "LONG", "2025-03-05T09:00:00+00:00", "OPEN_LONG|1.5|2.0")
    b = deterministic_client_id("EUR_USD", "LONG", "2025-03-05T09:00:00+00:00", "OPEN_LONG|1.5|2.0")
    c = deterministic_client_id("EUR_USD", "SHORT", "2025-03-05T09:00:00+00:00", "OPEN_SHORT|1.5|2.0")
    assert a == b != c and a.startswith("fx-") and len(a) < 128
