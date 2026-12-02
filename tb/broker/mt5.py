"""MetaTrader 5 broker adapter.

Requires Windows and the MetaTrader 5 terminal installed and logged in, plus
`pip install MetaTrader5`. NOTE: this module has not been exercised against a
live terminal yet. Test it on a DEMO account first (see docs/DEPLOYMENT.md).

Safety: refuses to trade on a real-money account unless allow_live=True.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Optional

import pandas as pd

from ..models import AccountInfo, Position, Side, SymbolSpec, Tick
from .base import Broker, BrokerError

_TIMEFRAMES = {"M1": "TIMEFRAME_M1", "M5": "TIMEFRAME_M5", "M15": "TIMEFRAME_M15",
               "M30": "TIMEFRAME_M30", "H1": "TIMEFRAME_H1", "H4": "TIMEFRAME_H4",
               "D1": "TIMEFRAME_D1"}


class MT5Broker(Broker):
    def __init__(self, magic: int, allow_live: bool = False, deviation: int = 20):
        self.magic = magic
        self.allow_live = allow_live
        self.deviation = deviation
        self.mt5 = None

    # ---- connection ------------------------------------------------------
    def connect(self) -> None:
        try:
            import MetaTrader5 as mt5  # type: ignore
        except ImportError as exc:
            raise BrokerError("MetaTrader5 package not installed (Windows only)") from exc
        self.mt5 = mt5

        kwargs = {}
        if os.getenv("MT5_PATH"):
            kwargs["path"] = os.environ["MT5_PATH"]
        if os.getenv("MT5_LOGIN"):
            kwargs.update(login=int(os.environ["MT5_LOGIN"]),
                          password=os.environ["MT5_PASSWORD"],
                          server=os.environ["MT5_SERVER"])
        if not mt5.initialize(**kwargs):
            raise BrokerError(f"MT5 initialize failed: {mt5.last_error()}")

        info = mt5.account_info()
        if info is None:
            raise BrokerError("MT5 has no logged-in account")
        is_demo = info.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO
        if not is_demo and not self.allow_live:
            mt5.shutdown()
            raise BrokerError("Real-money account detected and allow_live is false. Aborting.")

    def shutdown(self) -> None:
        if self.mt5:
            self.mt5.shutdown()

    # ---- market data -----------------------------------------------------
    def account(self) -> AccountInfo:
        info = self.mt5.account_info()
        if info is None:
            raise BrokerError(f"account_info failed: {self.mt5.last_error()}")
        return AccountInfo(info.equity, info.balance, info.currency,
                           info.trade_mode == self.mt5.ACCOUNT_TRADE_MODE_DEMO)

    def _info(self, symbol: str):
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"unknown symbol {symbol}")
        if not info.visible and not self.mt5.symbol_select(symbol, True):
            raise BrokerError(f"cannot select {symbol}")
        return info

    def symbol_spec(self, symbol: str) -> SymbolSpec:
        i = self._info(symbol)
        return SymbolSpec(symbol, i.trade_tick_size, i.trade_tick_value,
                          i.volume_min, i.volume_step, i.volume_max, i.digits)

    def get_candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        self._info(symbol)
        tf = getattr(self.mt5, _TIMEFRAMES[timeframe])
        rates = self.mt5.copy_rates_from_pos(symbol, tf, 0, count + 1)
        if rates is None or len(rates) == 0:
            raise BrokerError(f"no candles for {symbol}: {self.mt5.last_error()}")
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")  # broker server time
        df = df.set_index("time")[["open", "high", "low", "close"]]
        return df.iloc[:-1]  # drop the still-forming bar

    def get_tick(self, symbol: str) -> Tick:
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            raise BrokerError(f"no tick for {symbol}")
        return Tick(t.bid, t.ask, datetime.fromtimestamp(t.time, tz=timezone.utc))

    # ---- positions -------------------------------------------------------
    def positions(self) -> list[Position]:
        raw = self.mt5.positions_get()
        if raw is None:
            raise BrokerError(f"positions_get failed: {self.mt5.last_error()}")
        out = []
        for p in raw:
            if p.magic != self.magic:
                continue
            side = Side.LONG if p.type == self.mt5.POSITION_TYPE_BUY else Side.SHORT
            out.append(Position(p.ticket, p.symbol, side, p.volume, p.price_open,
                                p.sl, p.tp or None,
                                datetime.fromtimestamp(p.time, tz=timezone.utc)))
        return out

    # ---- orders ----------------------------------------------------------
    def _filling(self, info) -> int:
        mode = info.filling_mode
        if mode & 1:
            return self.mt5.ORDER_FILLING_FOK
        if mode & 2:
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, request: dict) -> object:
        result = self.mt5.order_send(request)
        if result is None:
            raise BrokerError(f"order_send returned None: {self.mt5.last_error()}")
        if result.retcode != self.mt5.TRADE_RETCODE_DONE:
            raise BrokerError(f"order rejected: retcode={result.retcode} {result.comment}")
        return result

    def send_market_order(self, symbol: str, side: Side, volume: float, stop: float,
                          take_profit: Optional[float] = None, comment: str = "tb") -> Position:
        info = self._info(symbol)
        tick = self.get_tick(symbol)
        buy = side is Side.LONG
        request = {
            "action": self.mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(volume),
            "type": self.mt5.ORDER_TYPE_BUY if buy else self.mt5.ORDER_TYPE_SELL,
            "price": tick.ask if buy else tick.bid,
            "sl": round(stop, info.digits),
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": comment[:31],
            "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(info),
        }
        if take_profit:
            request["tp"] = round(take_profit, info.digits)
        result = self._send(request)
        return Position(result.order, symbol, side, volume, result.price, stop, take_profit)

    def modify_stop(self, position: Position, stop: float) -> None:
        info = self._info(position.symbol)
        self._send({
            "action": self.mt5.TRADE_ACTION_SLTP,
            "position": position.ticket,
            "symbol": position.symbol,
            "sl": round(stop, info.digits),
            "tp": position.take_profit or 0.0,
            "magic": self.magic,
        })

    def close_position(self, position: Position) -> None:
        info = self._info(position.symbol)
        tick = self.get_tick(position.symbol)
        long = position.side is Side.LONG
        self._send({
            "action": self.mt5.TRADE_ACTION_DEAL,
            "position": position.ticket,
            "symbol": position.symbol,
            "volume": float(position.volume),
            "type": self.mt5.ORDER_TYPE_SELL if long else self.mt5.ORDER_TYPE_BUY,
            "price": tick.bid if long else tick.ask,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": "tb close",
            "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(info),
        })
