"""In-memory cTrader: fake message facade + a scripted 'server' behind a fake connection."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from brokers.base import BrokerError

NOW = datetime(2025, 3, 5, 10, 0, 30, tzinfo=timezone.utc)
S = 100_000


class FakeMessages:
    """Same surface as ProtoMessages, with plain objects instead of protobuf."""

    def build(self, name, **fields):
        return NS(_name=name, **fields)

    def enum(self, enum_name, value):
        return value

    def enum_name(self, enum_name, number):
        return str(number)

    def has(self, msg, field):
        return getattr(msg, field, None) is not None

    # JSON framing for transport tests
    def wrap(self, msg, cid):
        return json.dumps({"n": msg._name, "f": {k: v for k, v in vars(msg).items() if k != "_name"}, "c": cid}).encode()

    def unwrap(self, data):
        d = json.loads(data.decode())
        return d["n"], NS(**d["f"]), d["c"]


def pos(pid, symbol_id=1, volume=10000, side="BUY", price=1.1003, sl=0.0, tp=0.0, label="", pnl_money=0):
    return NS(positionId=pid, tradeData=NS(symbolId=symbol_id, volume=volume, tradeSide=side, openTimestamp=int(NOW.timestamp() * 1000), label=label), price=price, stopLoss=sl, takeProfit=tp, usedMargin=5000, moneyDigits=2)


class FakeServer:
    def __init__(self, token="valid-token"):
        self.valid_token = token
        self.symbols = {1: "EURUSD", 2: "GBPUSD", 3: "USDJPY"}
        self.digits = {1: 5, 2: 5, 3: 3}
        self.quotes = {1: (1.10010, 1.10030), 2: (1.27000, 1.27020), 3: (150.100, 150.120)}
        self.balance_cents = 1_000_000
        self.positions: list = []
        self.next_pid = 100
        self.sent: list = []  # every request received
        self.conn = None
        # failure switches
        self.reject_orders = False
        self.drop_on_order = False  # connection dies after the order is accepted (fill never reported)
        self.fill_but_drop = False  # position is created, then the connection dies before the fill event
        self.amend_fails = False
        self.no_unrealized_api = False
        self.pnl_by_position: dict[int, int] = {}

    def names(self):
        return [m._name for m in self.sent]

    def emit(self, name, msg):
        for fn in self.conn._listeners:
            fn(name, msg)

    def spot(self, sid):
        bid, ask = self.quotes[sid]
        self.emit("SpotEvent", NS(symbolId=sid, bid=round(bid * S), ask=round(ask * S), timestamp=int(NOW.timestamp() * 1000)))

    def handle(self, m):
        self.sent.append(m)
        n = m._name
        if n == "ApplicationAuth":
            return "ApplicationAuthRes", NS()
        if n == "AccountAuth":
            if m.accessToken != self.valid_token:
                raise BrokerError("cTrader error CH_ACCESS_TOKEN_INVALID")
            return "AccountAuthRes", NS()
        if n == "SymbolsList":
            return "SymbolsListRes", NS(symbol=[NS(symbolId=i, symbolName=nm) for i, nm in self.symbols.items()])
        if n == "SymbolById":
            return "SymbolByIdRes", NS(symbol=[NS(symbolId=i, digits=self.digits[i], minVolume=100, maxVolume=10_000_000, stepVolume=100) for i in m.symbolId])
        if n == "Trader":
            return "TraderRes", NS(trader=NS(balance=self.balance_cents, moneyDigits=2, depositAssetId=7))
        if n == "AssetList":
            return "AssetListRes", NS(asset=[NS(assetId=7, name="USD")])
        if n == "Reconcile":
            return "ReconcileRes", NS(position=list(self.positions))
        if n == "GetPositionUnrealizedPnL":
            if self.no_unrealized_api:
                raise BrokerError("cTrader error UNSUPPORTED")
            return "Res", NS(moneyDigits=2, positionUnrealizedPnL=[NS(positionId=p.positionId, netUnrealizedPnL=self.pnl_by_position.get(p.positionId, 0)) for p in self.positions])
        if n == "SubscribeSpots":
            asyncio.get_running_loop().call_soon(lambda: [self.spot(s) for s in m.symbolId])
            return "SubscribeSpotsRes", NS()
        if n == "GetTrendbars":
            # three H1 bars ending with the current (incomplete) hour
            base = int(NOW.timestamp() // 60) - 120
            bars = [NS(low=round(1.1000 * S), deltaOpen=20, deltaHigh=50, deltaClose=30, volume=100, utcTimestampInMinutes=base + 60 * i - (0 if False else 0)) for i in range(3)]
            bars = [NS(low=round(1.1000 * S) + i, deltaOpen=20, deltaHigh=50, deltaClose=30, volume=100 + i, utcTimestampInMinutes=(int(NOW.timestamp()) // 3600) * 60 - 120 + 60 * i) for i in range(3)]
            return "GetTrendbarsRes", NS(trendbar=list(reversed(bars)))  # out of order on purpose
        if n == "NewOrder":
            if self.reject_orders:
                asyncio.get_running_loop().call_soon(lambda: self.emit("ExecutionEvent", NS(executionType="ORDER_REJECTED", errorCode="NOT_ENOUGH_MONEY", order=NS(tradeData=NS(label=m.label)))))
                return "ExecutionEvent", NS(executionType="ORDER_REJECTED", errorCode="NOT_ENOUGH_MONEY", order=NS(tradeData=NS(label=m.label)))
            bid, ask = self.quotes[m.symbolId]
            long = m.tradeSide == "BUY"
            price = ask if long else bid
            sl = price - m.relativeStopLoss / S if long else price + m.relativeStopLoss / S
            tp = price + m.relativeTakeProfit / S if long else price - m.relativeTakeProfit / S
            p = pos(self.next_pid, m.symbolId, m.volume, m.tradeSide, price, round(sl, 5), round(tp, 5), m.label)
            self.next_pid += 1
            self.positions.append(p)
            fill = NS(executionType="ORDER_FILLED", position=p, order=NS(tradeData=p.tradeData), deal=NS(executionPrice=price, filledVolume=m.volume))
            if self.drop_on_order:
                self.positions.remove(p)
                self.conn.closed = True
                raise ConnectionError("lost")
            if self.fill_but_drop:
                self.conn.closed = True
                raise ConnectionError("lost")
            asyncio.get_running_loop().call_soon(lambda: self.emit("ExecutionEvent", fill))
            return "ExecutionEvent", NS(executionType="ORDER_ACCEPTED", order=NS(tradeData=p.tradeData), position=p)
        if n == "AmendPositionSLTP":
            if self.amend_fails:
                raise BrokerError("cTrader error TRADING_BAD_STOPS")
            for p in self.positions:
                if p.positionId == m.positionId:
                    p.stopLoss = getattr(m, "stopLoss", 0.0) or 0.0
                    p.takeProfit = getattr(m, "takeProfit", 0.0) or 0.0
            return "ExecutionEvent", NS(executionType="ORDER_REPLACED")
        if n == "ClosePosition":
            p = next(x for x in self.positions if x.positionId == m.positionId)
            self.positions.remove(p)
            bid, ask = self.quotes[p.tradeData.symbolId]
            detail = NS(grossProfit=1250, swap=-10, commission=-40, moneyDigits=2)
            ev = NS(executionType="ORDER_FILLED", position=NS(positionId=p.positionId, tradeData=p.tradeData), order=NS(tradeData=p.tradeData), deal=NS(executionPrice=bid, closePositionDetail=detail))
            asyncio.get_running_loop().call_soon(lambda: self.emit("ExecutionEvent", ev))
            return "ExecutionEvent", NS(executionType="ORDER_ACCEPTED")
        raise AssertionError(f"unhandled request {n}")


class FakeConnection:
    def __init__(self, server: FakeServer):
        self.server = server
        self._listeners = []
        self.closed = True
        server.conn = self
        self.connects = 0

    def add_listener(self, fn):
        self._listeners.append(fn)

    async def connect(self):
        self.closed = False
        self.connects += 1

    async def request(self, msg, timeout=None):
        if self.closed:
            raise ConnectionError("closed")
        await asyncio.sleep(0)
        return self.server.handle(msg)

    async def close(self):
        self.closed = True
