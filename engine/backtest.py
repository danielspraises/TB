"""Simple event-driven backtester with spread and slippage.

It exercises the *deterministic* half of the system (indicators, sizing, SL/TP mechanics)
using a transparent baseline strategy. Claude's discretionary decisions cannot be
replayed deterministically, so this is a sanity check of the plumbing and risk maths,
not a proof of edge.

Conventions
* Signals use only the closed candle at index i; entries fill at the OPEN of bar i+1.
* Candles are mid prices. Longs enter at ask (mid + half spread + slippage) and exit on bid;
  shorts the reverse.
* If a bar could hit both stop and target, the stop is assumed to hit first (pessimistic).
* A bar that opens beyond the stop fills at the open (gap), not at the stop.
* Position size comes from the same `size_position` the live risk gate uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd

from engine.indicators import compute_indicators, drop_unclosed
from engine.risk_gate import PairSpec, quote_to_account_rate, size_position

SignalFn = Callable[[pd.DataFrame, int], str | None]  # returns "LONG", "SHORT" or None


def trend_pullback_signal(df: pd.DataFrame, i: int) -> str | None:
    """Baseline: with-trend entry when RSI recovers from a pullback in a trending market."""
    if i < 1:
        return None
    row, prev = df.iloc[i], df.iloc[i - 1]
    needed = (row["adx_14"], row["ema_20"], row["ema_50"], row["ema_200"], row["rsi_14"], prev["rsi_14"])
    if any(pd.isna(x) for x in needed):
        return None
    if row["adx_14"] >= 22 and row["ema_20"] > row["ema_50"] and row["close"] > row["ema_200"]:
        if prev["rsi_14"] < 40 <= row["rsi_14"]:
            return "LONG"
    if row["adx_14"] >= 22 and row["ema_20"] < row["ema_50"] and row["close"] < row["ema_200"]:
        if prev["rsi_14"] > 60 >= row["rsi_14"]:
            return "SHORT"
    return None


@dataclass
class BacktestConfig:
    pair: PairSpec
    initial_equity: float = 10_000.0
    risk_pct: float = 0.5
    sl_atr_mult: float = 1.5
    take_profit_rr: float = 2.0
    spread_pips: float = 1.0
    slippage_pips: float = 0.2
    account_currency: str = "USD"
    warmup_bars: int = 210


@dataclass
class BacktestResult:
    trades: list[dict] = field(default_factory=list)
    equity_curve: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    stats: dict = field(default_factory=dict)


def run_backtest(candles: pd.DataFrame, cfg: BacktestConfig, signal_fn: SignalFn = trend_pullback_signal) -> BacktestResult:
    df = compute_indicators(drop_unclosed(candles))
    pip = cfg.pair.pip_size
    half = cfg.spread_pips * pip / 2.0
    slip = cfg.slippage_pips * pip
    equity = cfg.initial_equity
    curve: list[float] = []
    trades: list[dict] = []
    pos: dict | None = None
    pending: str | None = None

    for i in range(len(df)):
        bar = df.iloc[i]
        o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])

        # 1) fill an entry scheduled by the previous bar's signal, at this bar's open
        if pending and pos is None:
            prev = df.iloc[i - 1]
            atr_prev = float(prev["atr_14"])
            direction = 1 if pending == "LONG" else -1
            entry = o + direction * (half + slip)
            stop_dist = atr_prev * cfg.sl_atr_mult
            rate = quote_to_account_rate(cfg.pair.instrument, cfg.account_currency, o)
            units, _ = size_position(equity, cfg.risk_pct, stop_dist, pip, rate)
            if units >= 1 and stop_dist > 0:
                pos = {
                    "dir": direction,
                    "entry": entry,
                    "sl": entry - direction * stop_dist,
                    "tp": entry + direction * stop_dist * cfg.take_profit_rr,
                    "units": units,
                    "rate": rate,
                    "risk": units * stop_dist * rate,
                    "entry_time": bar.get("time"),
                }
            pending = None

        # 2) manage the open position on this bar (stop checked before target)
        if pos is not None:
            d = pos["dir"]
            # exit prices are quoted on the opposite side: longs sell at bid, shorts buy at ask
            o_x, h_x, l_x = o - d * half, h - d * half, l - d * half
            exit_price = reason = None
            if d == 1:
                if o_x <= pos["sl"]:
                    exit_price, reason = o_x - slip, "SL_GAP"
                elif l_x <= pos["sl"]:
                    exit_price, reason = pos["sl"] - slip, "SL"
                elif o_x >= pos["tp"]:
                    exit_price, reason = o_x, "TP_GAP"
                elif h_x >= pos["tp"]:
                    exit_price, reason = pos["tp"], "TP"
            else:
                o_x, h_x, l_x = o + half, h + half, l + half
                if o_x >= pos["sl"]:
                    exit_price, reason = o_x + slip, "SL_GAP"
                elif h_x >= pos["sl"]:
                    exit_price, reason = pos["sl"] + slip, "SL"
                elif o_x <= pos["tp"]:
                    exit_price, reason = o_x, "TP_GAP"
                elif l_x <= pos["tp"]:
                    exit_price, reason = pos["tp"], "TP"
            if exit_price is not None:
                equity = _close(pos, exit_price, reason, bar, equity, trades)
                pos = None

        # 3) mark to market and look for the next signal (only on warmed-up data, flat book)
        mtm = equity
        if pos is not None:
            mtm += pos["dir"] * (c - pos["dir"] * half - pos["entry"]) * pos["units"] * pos["rate"]
        curve.append(mtm)
        if pos is None and pending is None and i >= cfg.warmup_bars and i < len(df) - 1:
            pending = signal_fn(df, i)

    if pos is not None:  # close at the last close
        last = df.iloc[-1]
        px = float(last["close"]) - pos["dir"] * half
        equity = _close(pos, px, "END", last, equity, trades)
        curve[-1] = equity

    idx = df["time"] if "time" in df.columns else pd.RangeIndex(len(df))
    result = BacktestResult(trades=trades, equity_curve=pd.Series(curve, index=idx))
    result.stats = _stats(trades, result.equity_curve, cfg.initial_equity)
    return result


def _close(pos: dict, exit_price: float, reason: str, bar: pd.Series, equity: float, trades: list[dict]) -> float:
    pnl = pos["dir"] * (exit_price - pos["entry"]) * pos["units"] * pos["rate"]
    trades.append(
        {
            "side": "LONG" if pos["dir"] == 1 else "SHORT",
            "entry_time": pos["entry_time"],
            "exit_time": bar.get("time"),
            "entry": pos["entry"],
            "exit": exit_price,
            "units": pos["units"],
            "pnl": pnl,
            "r_multiple": pnl / pos["risk"] if pos["risk"] else 0.0,
            "reason": reason,
        }
    )
    return equity + pnl


def _stats(trades: list[dict], curve: pd.Series, initial: float) -> dict:
    n = len(trades)
    pnls = np.array([t["pnl"] for t in trades], dtype=float)
    wins, losses = pnls[pnls > 0], pnls[pnls <= 0]
    gross_win, gross_loss = wins.sum(), -losses.sum()
    peak = curve.cummax() if len(curve) else curve
    dd = ((peak - curve) / peak).max() * 100 if len(curve) else 0.0
    final = float(curve.iloc[-1]) if len(curve) else initial
    return {
        "trades": n,
        "win_rate": float(len(wins) / n) if n else 0.0,
        "profit_factor": float(gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0),
        "expectancy_r": float(np.mean([t["r_multiple"] for t in trades])) if n else 0.0,
        "total_return_pct": (final / initial - 1.0) * 100.0,
        "max_drawdown_pct": float(dd),
        "final_equity": final,
    }
