import asyncio
from datetime import timedelta

import pytest

from brokers.base import BrokerError
from brokers.ctrader_adapter import CTraderAdapter, instrument_from_symbol
from brokers.ctrader_auth import TokenSet
from tests.ctrader_fakes import NOW, FakeConnection, FakeMessages, FakeServer, pos


def run(coro):
    return asyncio.run(coro)


def make(server=None, tokens=None, http_get=None, on_tokens=None, env="practice", live_armed=False):
    server = server or FakeServer()
    conns: list[FakeConnection] = []

    def factory(host, port, m):
        c = FakeConnection(server)
        conns.append(c)
        return c

    tokens = tokens or TokenSet("valid-token", "refresh-1", NOW + timedelta(days=20))
    ad = CTraderAdapter("cid", "secret", 4242, env, tokens, on_tokens=on_tokens, live_armed=live_armed, messages=FakeMessages(), connection_factory=factory,
                        http_get=http_get, clock=lambda: NOW, spot_wait_s=0.5, fill_wait_s=0.5)
    return ad, server, conns


def test_symbol_name_mapping():
    assert instrument_from_symbol("EURUSD") == "EUR_USD" and instrument_from_symbol("EURUSD.r") == "EUR_USD" and instrument_from_symbol("USDJPYm") == "USD_JPY"
    assert instrument_from_symbol("XAUUSD") == "XAU_USD" and instrument_from_symbol("US500") == "US500"


def test_live_needs_arming_and_account_id_must_be_numeric():
    with pytest.raises(BrokerError):
        make(env="live")
    with pytest.raises(BrokerError):
        CTraderAdapter("c", "s", "abc", "practice", TokenSet("a", "b", NOW), messages=FakeMessages())
    make(env="live", live_armed=True)


def test_candles_ordered_scaled_and_last_bar_incomplete():
    async def go():
        ad, srv, _ = make()
        df = await ad.get_candles("EUR_USD", "H1", count=400)
        assert list(df.columns) == ["time", "open", "high", "low", "close", "volume", "complete"]
        assert df["time"].is_monotonic_increasing and len(df) == 3
        first = df.iloc[0]
        assert first.low == pytest.approx(1.10000) and first.open == pytest.approx(1.10020) and first.high == pytest.approx(1.10050) and first.close == pytest.approx(1.10030)
        assert list(df["complete"]) == [True, True, False]  # the current hour is still forming
        with pytest.raises(BrokerError):
            await ad.get_candles("EUR_USD", "H2")
        with pytest.raises(BrokerError):
            await ad.get_candles("AUD_NZD", "H1")

    run(go())


def test_pricing_subscribes_once_and_scales():
    async def go():
        ad, srv, _ = make()
        q = await ad.get_pricing(["EUR_USD", "USD_JPY"])
        assert q["EUR_USD"].bid == pytest.approx(1.10010) and q["EUR_USD"].ask == pytest.approx(1.10030) and q["USD_JPY"].ask == pytest.approx(150.12)
        assert q["EUR_USD"].time == NOW and q["EUR_USD"].tradeable
        await ad.get_pricing(["EUR_USD"])
        assert srv.names().count("SubscribeSpots") == 1  # not re-subscribed

    run(go())


def test_partial_spot_updates_keep_the_other_side():
    async def go():
        ad, srv, _ = make()
        await ad.get_pricing(["EUR_USD"])
        from types import SimpleNamespace as NS
        srv.emit("SpotEvent", NS(symbolId=1, bid=round(1.10050 * 100000), ask=0, timestamp=0))  # only the bid changed
        q = (await ad.get_pricing(["EUR_USD"]))["EUR_USD"]
        assert q.bid == pytest.approx(1.10050) and q.ask == pytest.approx(1.10030)

    run(go())


def test_account_summary_uses_broker_pnl_and_falls_back():
    async def go():
        ad, srv, _ = make()
        srv.positions = [pos(7, 1, 10000, "BUY", 1.1000, 1.0950, 1.1100)]
        srv.pnl_by_position = {7: 1550}
        s = await ad.get_account_summary()
        assert s.balance == 10000 and s.unrealized_pnl == pytest.approx(15.5) and s.equity == pytest.approx(10015.5) and s.currency == "USD" and s.open_trade_count == 1
        srv.no_unrealized_api = True
        ad2, srv2, _ = make(srv)
        s2 = await ad2.get_account_summary()
        assert s2.unrealized_pnl == pytest.approx((1.10010 - 1.1000) * 100)  # 100 units, quote currency USD

    run(go())


def test_open_trades_mapping():
    async def go():
        ad, srv, _ = make()
        srv.positions = [pos(7, 1, 10000, "BUY", 1.1000, 1.0950, 1.1100, "fx-abc"), pos(8, 3, 5000, "SELL", 150.5, 151.0, 149.0)]
        trades = {t.trade_id: t for t in await ad.get_open_trades()}
        assert trades["7"].units == 100 and trades["7"].instrument == "EUR_USD" and trades["7"].stop_loss == 1.0950 and trades["7"].client_id == "fx-abc"
        assert trades["8"].units == -50 and trades["8"].side == "SHORT" and trades["8"].instrument == "USD_JPY"
        srv.positions = [pos(9, 1, 100, "BUY", 1.1, 0.0, 0.0)]
        t = (await ad.get_open_trades())[0]
        assert t.stop_loss is None and t.take_profit is None  # unset levels read as None, never 0.0

    run(go())


def test_entry_is_bracketed_idempotent_and_exact():
    async def go():
        ad, srv, _ = make()
        r = await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-1")
        order = next(m for m in srv.sent if m._name == "NewOrder")
        assert order.volume == 100_000 and order.tradeSide == "BUY" and order.label == "fx-1"
        assert order.relativeStopLoss == 130 and order.relativeTakeProfit == 570  # from the 1.10030 ask, in 1/100000
        amend = next(m for m in srv.sent if m._name == "AmendPositionSLTP")
        assert amend.stopLoss == 1.0990 and amend.takeProfit == 1.1060  # exact absolute levels afterwards
        assert r.units == 1000 and r.fill_price == pytest.approx(1.1003) and not r.duplicate
        again = await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-1")
        assert again.duplicate and again.trade_id == r.trade_id and srv.names().count("NewOrder") == 1  # same decision never fills twice

    run(go())


def test_short_and_jpy_precision():
    async def go():
        ad, srv, _ = make()
        await ad.place_market_order_with_sl_tp("USD_JPY", -2000, 150.600, 149.500, "fx-j")
        order = next(m for m in srv.sent if m._name == "NewOrder")
        assert order.tradeSide == "SELL" and order.volume == 200_000
        assert order.relativeStopLoss == 50_000 and order.relativeTakeProfit == 60_000  # from the 150.100 bid; multiples of 100 for 3 digits
        assert order.relativeStopLoss % 100 == 0 and order.relativeTakeProfit % 100 == 0

    run(go())


def test_never_a_naked_or_malformed_order():
    async def go():
        ad, srv, _ = make()
        bad = [("EUR_USD", 0, 1.09, 1.11), ("EUR_USD", 10.5, 1.09, 1.11), ("EUR_USD", 1000, None, 1.11), ("EUR_USD", 1000, 1.09, 0), ("EUR_USD", 1000, 1.12, 1.11), ("EUR_USD", -1000, 1.09, 1.11),
               ("EUR_USD", 1000, 1.1010, 1.12), ("EUR_USD", 1000, 1.09, 1.1001), ("AUD_NZD", 1000, 1.09, 1.12)]
        for inst, units, sl, tp in bad:
            with pytest.raises(BrokerError):
                await ad.place_market_order_with_sl_tp(inst, units, sl, tp, "fx-x")
        with pytest.raises(BrokerError):
            await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.09, 1.12, "")
        assert "NewOrder" not in srv.names()

    run(go())


def test_rejected_order_raises_and_leaves_nothing():
    async def go():
        ad, srv, _ = make()
        srv.reject_orders = True
        with pytest.raises(BrokerError, match="rejected"):
            await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-r")
        assert srv.positions == []

    run(go())


def test_lost_connection_recovers_by_label_or_says_unknown():
    async def go():
        ad, srv, _ = make()
        srv.fill_but_drop = True  # the order filled, then the line died before the fill event
        r = await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-d1")
        assert r.client_order_id == "fx-d1" and len(srv.positions) == 1  # found by its label after reconnecting
        ad2, srv2, _ = make()
        srv2.drop_on_order = True  # nothing filled
        with pytest.raises(BrokerError, match="unknown"):
            await ad2.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-d2")

    run(go())


def test_if_the_stop_cannot_be_attached_the_position_is_closed():
    async def go():
        ad, srv, _ = make()
        srv.amend_fails = True
        # the relative stop IS on the position, so the trade is kept
        r = await ad.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-a1")
        assert len(srv.positions) == 1 and srv.positions[0].stopLoss > 0 and r.trade_id
        # now a server that silently drops the relative stop: unprotected -> closed again
        ad2, srv2, _ = make()
        srv2.amend_fails = True
        orig = srv2.handle

        def strip(m):
            n, res = orig(m)
            if m._name == "NewOrder":
                srv2.positions[-1].stopLoss = 0.0
            return n, res

        srv2.handle = strip
        with pytest.raises(BrokerError, match="closed for safety"):
            await ad2.place_market_order_with_sl_tp("EUR_USD", 1000, 1.0990, 1.1060, "fx-a2")
        assert srv2.positions == []

    run(go())


def test_modify_sl_keeps_the_target_and_close_reports_pnl():
    async def go():
        ad, srv, _ = make()
        srv.positions = [pos(7, 1, 10000, "BUY", 1.1000, 1.0950, 1.1100)]
        await ad.modify_trade_sl("7", 1.0980)
        assert srv.positions[0].stopLoss == 1.0980 and srv.positions[0].takeProfit == 1.1100
        with pytest.raises(BrokerError):
            await ad.modify_trade_sl("999", 1.0)
        res = await ad.close_trade("7")
        assert res.close_price == pytest.approx(1.10010) and res.realized_pnl == pytest.approx((1250 - 10 - 40) / 100) and srv.positions == []

    run(go())


def test_close_all_collects_failures():
    async def go():
        ad, srv, _ = make()
        srv.positions = [pos(7, 1, 10000), pos(8, 2, 10000)]
        results = await ad.close_all_trades()
        assert len(results) == 2 and srv.positions == []
        srv.positions = [pos(9, 1, 10000)]
        orig = srv.handle
        srv.handle = lambda m: (_ for _ in ()).throw(BrokerError("cTrader error MARKET_CLOSED")) if m._name == "ClosePosition" else orig(m)
        with pytest.raises(BrokerError, match="could not close"):
            await ad.close_all_trades()

    run(go())


def test_expiring_token_is_refreshed_and_saved():
    async def go():
        saved = []

        async def on_tokens(t):
            saved.append(t)

        def http_get(url):
            assert "grant_type=refresh_token" in url and "refresh-1" in url
            return {"accessToken": "valid-token", "refreshToken": "refresh-2", "expiresIn": 2592000}

        ad, srv, _ = make(tokens=TokenSet("valid-token", "refresh-1", NOW + timedelta(hours=3)), http_get=http_get, on_tokens=on_tokens)
        await ad.get_account_summary()
        assert len(saved) == 1 and saved[0].refresh_token == "refresh-2" and ad.tokens.refresh_token == "refresh-2"

    run(go())


def test_revoked_token_refreshes_once_then_fails_cleanly():
    async def go():
        def good(url):
            return {"accessToken": "valid-token", "refreshToken": "r2", "expiresIn": 1000000}

        ad, srv, _ = make(tokens=TokenSet("stale-token", "r1", NOW + timedelta(days=20)), http_get=good)
        await ad.get_account_summary()  # stale -> CH_ACCESS_TOKEN_INVALID -> refreshed -> ok
        assert ad.tokens.access_token == "valid-token"

        def bad(url):
            return {"errorCode": "invalid_grant", "description": "revoked"}

        ad2, _, _ = make(tokens=TokenSet("stale-token", "r1", NOW + timedelta(days=20)), http_get=bad)
        with pytest.raises(BrokerError, match="token service refused"):
            await ad2.get_account_summary()

    run(go())


def test_reconnects_and_resubscribes_after_a_dropped_connection():
    async def go():
        ad, srv, conns = make()
        await ad.get_pricing(["EUR_USD"])
        conns[0].closed = True  # network blip
        q = await ad.get_pricing(["EUR_USD"])
        assert len(conns) == 2 and q["EUR_USD"].ask == pytest.approx(1.10030)
        assert srv.names().count("SubscribeSpots") >= 2  # price stream restored
        s = await ad.get_account_summary()
        assert s.balance == 10000

    run(go())


def test_suffixed_symbol_names_are_matched():
    async def go():
        srv = FakeServer()
        srv.symbols = {1: "EURUSD.r", 2: "EURUSD", 3: "USDJPYm"}
        ad, _, _ = make(srv)
        await ad.get_pricing(["EUR_USD"])
        sub = next(m for m in srv.sent if m._name == "SubscribeSpots")
        assert sub.symbolId == [2]  # the plain name beats the suffixed one

    run(go())
