"""Bar-by-bar backtester that reuses the live strategy and risk code.

Conventions (chosen to be pessimistic rather than flattering):
- Signals use the *closed* bar; the order fills at the *next* bar's open.
- Candles are bid prices. Longs enter at ask (bid + spread) and exit at bid;
  shorts enter at bid and exit at ask.
- Slippage is applied against you on entries and stop exits.
- If a bar touches both stop and target, the stop is assumed to hit first.
- Gaps through a stop fill at the (worse) open, not the stop price.
Swap/financing is NOT modelled; check it separately for multi-day holds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from .models import Side, SymbolSpec
from .risk import RiskConfig, RiskManager, loss_at_stop
from .strategy import TrendBreakout


@dataclass
class BacktestConfig:
    initial_equity: float = 10_000.0
    spread: float = 0.00012
    slippage: float = 0.00002
    commission_per_lot: float = 0.0


@dataclass
class Trade:
    side: Side
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry: float
    exit: float
    volume: float
    pnl: float
    r_multiple: float
    reason: str


@dataclass
class BacktestResult:
    trades: list[Trade]
    equity: pd.Series
    initial_equity: float
    halted: bool = False

    def summary(self) -> dict:
        pnls = np.array([t.pnl for t in self.trades], dtype=float)
        rs = np.array([t.r_multiple for t in self.trades], dtype=float)
        wins, losses = pnls[pnls > 0], pnls[pnls < 0]
        eq = self.equity
        peak = eq.cummax()
        max_dd = float(((peak - eq) / peak).max()) if len(eq) else 0.0

        streak = longest = 0
        for p in pnls:
            streak = streak + 1 if p < 0 else 0
            longest = max(longest, streak)

        return {
            "trades": len(self.trades),
            "final_equity": float(eq.iloc[-1]) if len(eq) else self.initial_equity,
            "total_return": (float(eq.iloc[-1]) / self.initial_equity - 1) if len(eq) else 0.0,
            "max_drawdown": max_dd,
            "win_rate": float(len(wins) / len(pnls)) if len(pnls) else 0.0,
            "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) and losses.sum() < 0 else float("inf") if len(wins) else 0.0,
            "avg_r": float(rs.mean()) if len(rs) else 0.0,
            "longest_losing_streak": longest,
            "halted_by_risk_limit": self.halted,
        }


def load_csv(path: str | Path) -> pd.DataFrame:
    """CSV with columns: time,open,high,low,close (extra columns ignored)."""
    df = pd.read_csv(path, parse_dates=["time"]).set_index("time").sort_index()
    df = df[~df.index.duplicated(keep="first")]
    df = df[["open", "high", "low", "close"]].astype(float)
    if df.isna().any().any():
        raise ValueError("CSV contains missing values")
    if (df["high"] < df["low"]).any():
        raise ValueError("CSV contains bars with high < low")
    return df


@dataclass
class _Open:
    side: Side
    volume: float
    entry: float
    stop: float
    take_profit: Optional[float]
    entry_time: pd.Timestamp
    risk_amount: float


def run_backtest(
    df: pd.DataFrame,
    strategy: TrendBreakout,
    risk_cfg: RiskConfig,
    spec: SymbolSpec,
    cfg: Optional[BacktestConfig] = None,
) -> BacktestResult:
    cfg = cfg or BacktestConfig()
    prep = strategy.prepare(df)
    idx = prep.index
    o, h, l, c = (prep[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    sp, sl = cfg.spread, cfg.slippage

    balance = cfg.initial_equity
    rm = RiskManager(risk_cfg, balance)
    specs = {spec.symbol: spec}
    pos: Optional[_Open] = None
    pending = None
    trades: list[Trade] = []
    equity_curve: list[float] = []

    def pnl_of(p: _Open, exit_price: float) -> float:
        gross = p.side.sign * (exit_price - p.entry) / spec.tick_size * spec.tick_value * p.volume
        return gross - cfg.commission_per_lot * p.volume

    def close(p: _Open, exit_price: float, i: int, reason: str) -> None:
        nonlocal balance
        pnl = pnl_of(p, exit_price)
        balance += pnl
        trades.append(
            Trade(p.side, p.entry_time, idx[i], p.entry, exit_price, p.volume, pnl,
                  pnl / p.risk_amount if p.risk_amount else 0.0, reason)
        )

    for i in range(len(prep)):
        # Day roll-over / limits while flat.
        if pos is None:
            rm.update(balance, idx[i].to_pydatetime())

        # 1. Fill the entry queued from the previous bar's close.
        if pending is not None and pos is None:
            sig, pending = pending, None
            if not rm.halted and not rm.day_halted:
                entry = o[i] + (sp + sl if sig.side is Side.LONG else -sl)
                valid_stop = (sig.stop < entry) if sig.side is Side.LONG else (sig.stop > entry)
                if valid_stop:
                    volume = rm.size(spec, balance, entry, sig.stop, sig.risk_multiplier)
                    ok, _ = rm.can_open(spec, sig.side, volume, entry, sig.stop, balance, [], specs)
                    if ok:
                        pos = _Open(sig.side, volume, entry, sig.stop, sig.take_profit, idx[i],
                                    loss_at_stop(spec, volume, entry, sig.stop))

        # 2. Check stop / target inside this bar.
        if pos is not None:
            exit_price, reason = None, ""
            if pos.side is Side.LONG:
                if o[i] <= pos.stop:
                    exit_price, reason = o[i] - sl, "stop"
                elif l[i] <= pos.stop:
                    exit_price, reason = pos.stop - sl, "stop"
                elif pos.take_profit is not None and h[i] >= pos.take_profit:
                    exit_price, reason = pos.take_profit, "target"
            else:
                if o[i] + sp >= pos.stop:
                    exit_price, reason = o[i] + sp + sl, "stop"
                elif h[i] + sp >= pos.stop:
                    exit_price, reason = pos.stop + sl, "stop"
                elif pos.take_profit is not None and l[i] + sp <= pos.take_profit:
                    exit_price, reason = pos.take_profit, "target"
            if exit_price is not None:
                close(pos, exit_price, i, reason)
                pos = None

        # 3. Mark to market at the close and update risk state.
        if pos is not None:
            mark = c[i] if pos.side is Side.LONG else c[i] + sp
            equity = balance + pnl_of(pos, mark)
        else:
            equity = balance
        rm.update(equity, idx[i].to_pydatetime())
        equity_curve.append(equity)

        # 4. Max-drawdown halt flattens the position.
        if pos is not None and rm.halted:
            close(pos, c[i] if pos.side is Side.LONG else c[i] + sp, i, "risk halt")
            pos = None
            equity_curve[-1] = balance

        # 5. End-of-bar decisions (use only data up to and including bar i).
        if pos is not None:
            pos.stop = strategy.trail_stop(prep, i, pos.side, pos.stop)
        elif not rm.halted and i >= strategy.warmup and i < len(prep) - 1:
            pending = strategy.signal_at(prep, i)

    if pos is not None:  # close out at the last close so results are realised
        i = len(prep) - 1
        close(pos, c[i] if pos.side is Side.LONG else c[i] + sp, i, "end of data")
        equity_curve[-1] = balance

    return BacktestResult(
        trades=trades,
        equity=pd.Series(equity_curve, index=idx, name="equity"),
        initial_equity=cfg.initial_equity,
        halted=rm.halted,
    )
