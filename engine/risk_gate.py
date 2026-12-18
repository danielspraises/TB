"""Hard risk & policy gate. Pure Python, no I/O, no LLM.

Every proposal Claude makes (and nothing else) passes through `evaluate()` before
anything can reach the broker. Claude cannot override or influence this module:
it only supplies a `TradeProposal`; all numbers used for sizing come from here.

Percent convention: `max_risk_pct=0.5` means 0.5 %.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

from agent.schemas import RiskCheck, RiskVerdict, TradeProposal
from brokers.base import OpenTrade, Quote

ROLLOVER_HOURS_UTC = (21, 22, 23)
OPEN_ACTIONS = ("OPEN_LONG", "OPEN_SHORT")


# --------------------------------------------------------------------------- config types
@dataclass(frozen=True)
class PairSpec:
    instrument: str
    pip_size: float
    max_spread_pips: float
    price_precision: int
    session_start_utc: int = 7
    session_end_utc: int = 20  # exclusive

    @property
    def base(self) -> str:
        return self.instrument.split("_")[0]

    @property
    def quote(self) -> str:
        return self.instrument.split("_")[1]


@dataclass(frozen=True)
class RiskLimits:
    min_confidence: float = 0.70
    max_risk_pct: float = 0.5
    max_open_positions: int = 3
    max_daily_loss_pct: float = 2.0
    max_weekly_loss_pct: float = 5.0
    max_data_age_seconds: float = 120.0
    min_sl_atr_mult: float = 0.5
    max_sl_atr_mult: float = 4.0
    min_take_profit_rr: float = 1.0
    max_take_profit_rr: float = 5.0
    news_blackout_minutes: float = 30.0
    max_same_usd_direction: int = 2  # crude correlation cap


@dataclass(frozen=True)
class AccountState:
    equity: float  # NAV, includes unrealized PnL
    day_start_equity: float
    week_start_equity: float
    currency: str = "USD"


@dataclass(frozen=True)
class EconomicEvent:
    currency: str
    title: str
    impact: str  # "high" | "medium" | "low"
    time: datetime  # UTC


@dataclass
class GateContext:
    now: datetime
    pair: PairSpec
    account: AccountState
    quote: Quote
    atr: float  # ATR_14 on the primary timeframe, in price units
    open_trades: list[OpenTrade]
    paused: bool
    killed: bool
    quote_to_account_rate: float  # value of 1 unit of quote currency in account currency
    limits: RiskLimits = field(default_factory=RiskLimits)
    events: list[EconomicEvent] = field(default_factory=list)


@dataclass(frozen=True)
class LockAction:
    trigger: str  # "PAUSE_DAY" | "KILL"
    detail: str


# --------------------------------------------------------------------------- pure helpers
def quote_to_account_rate(instrument: str, account_currency: str, mid: float) -> float:
    """Value of one unit of the pair's quote currency in account currency.

    Supports pairs where the account currency is the quote (EUR_USD on a USD account -> 1)
    or the base (USD_JPY on a USD account -> 1/mid). Anything else needs a cross rate
    and raises, which makes the gate fail closed.
    """
    base, quote = instrument.split("_")
    if quote == account_currency:
        return 1.0
    if base == account_currency:
        if mid <= 0:
            raise ValueError("invalid mid price")
        return 1.0 / mid
    raise ValueError(f"no conversion available from {quote} to {account_currency} for {instrument}")


def pip_value_per_unit(pip_size: float, rate: float) -> float:
    """Account-currency value of one pip move for one unit of the instrument."""
    return pip_size * rate


def size_position(
    equity: float,
    risk_pct: float,
    stop_distance_price: float,
    pip_size: float,
    rate: float,
) -> tuple[int, float]:
    """Return (units, risk_amount_budget). Units are floored so risk never exceeds the budget."""
    budget = equity * risk_pct / 100.0
    if equity <= 0 or stop_distance_price <= 0 or pip_size <= 0 or rate <= 0:
        return 0, budget
    stop_pips = stop_distance_price / pip_size
    per_unit_risk = stop_pips * pip_value_per_unit(pip_size, rate)
    units = math.floor(budget / per_unit_risk + 1e-9)
    return max(units, 0), budget


def loss_pct(start_equity: float, equity: float) -> float:
    if start_equity <= 0:
        return 0.0
    return max(0.0, (start_equity - equity) / start_equity * 100.0)


def session_open(pair: PairSpec, now: datetime) -> bool:
    now = now.astimezone(timezone.utc)
    if now.weekday() >= 5:
        return False
    if now.hour in ROLLOVER_HOURS_UTC:
        return False
    return pair.session_start_utc <= now.hour < pair.session_end_utc


def usd_direction(instrument: str, side: str) -> int:
    """+1 = net long USD, -1 = net short USD, 0 = no USD leg."""
    base, quote = instrument.split("_")
    sign = 1 if side == "LONG" else -1
    if base == "USD":
        return sign
    if quote == "USD":
        return -sign
    return 0


def evaluate_loss_locks(account: AccountState, limits: RiskLimits) -> LockAction | None:
    """Independent of any proposal: call this on a timer so locks fire even when Claude says HOLD."""
    weekly = loss_pct(account.week_start_equity, account.equity)
    if weekly >= limits.max_weekly_loss_pct:
        return LockAction("KILL", f"weekly loss {weekly:.2f}% >= {limits.max_weekly_loss_pct:.2f}%")
    daily = loss_pct(account.day_start_equity, account.equity)
    if daily >= limits.max_daily_loss_pct:
        return LockAction("PAUSE_DAY", f"daily loss {daily:.2f}% >= {limits.max_daily_loss_pct:.2f}%")
    return None


# --------------------------------------------------------------------------- the gate
class _Checks:
    def __init__(self) -> None:
        self.items: list[RiskCheck] = []

    def add(self, name: str, passed: bool, detail: str = "") -> bool:
        self.items.append(RiskCheck(name=name, passed=bool(passed), detail=detail))
        return bool(passed)

    @property
    def failures(self) -> list[RiskCheck]:
        return [c for c in self.items if not c.passed]


def evaluate(proposal: TradeProposal, ctx: GateContext) -> RiskVerdict:
    """Return a verdict. Only an `approved` verdict may ever lead to a broker call."""
    if proposal.action == "HOLD":
        return RiskVerdict(approved=True, action="HOLD", instrument=proposal.instrument)
    if proposal.action in OPEN_ACTIONS:
        return _evaluate_entry(proposal, ctx)
    if proposal.action == "ADJUST_STOP":
        return _evaluate_adjust_stop(proposal, ctx)
    if proposal.action == "CLOSE":
        return _evaluate_close(proposal, ctx)
    return RiskVerdict(  # unknown action: fail closed
        approved=False,
        action="HOLD",
        instrument=proposal.instrument,
        reasons=[f"unknown action {proposal.action!r}"],
    )


def _finish(proposal: TradeProposal, checks: _Checks, **fields) -> RiskVerdict:
    return RiskVerdict(
        approved=not checks.failures,
        action=proposal.action,
        instrument=proposal.instrument,
        reasons=[f"{c.name}: {c.detail}" for c in checks.failures],
        checks=checks.items,
        **fields,
    )


def _evaluate_entry(p: TradeProposal, ctx: GateContext) -> RiskVerdict:
    lim, pair, q = ctx.limits, ctx.pair, ctx.quote
    c = _Checks()
    side = "LONG" if p.action == "OPEN_LONG" else "SHORT"
    trigger = None

    c.add("instrument_allowed", p.instrument == pair.instrument, f"{p.instrument} vs {pair.instrument}")
    c.add("not_killed", not ctx.killed, "kill-switch is latched" if ctx.killed else "")
    c.add("not_paused", not ctx.paused, "trading is paused" if ctx.paused else "")

    age = (ctx.now - q.time).total_seconds()
    c.add("data_fresh", -5.0 <= age <= lim.max_data_age_seconds, f"quote age {age:.0f}s, max {lim.max_data_age_seconds:.0f}s")
    c.add("market_tradeable", q.tradeable, "broker reports instrument not tradeable" if not q.tradeable else "")
    c.add("session_open", session_open(pair, ctx.now), f"{ctx.now.astimezone(timezone.utc):%a %H:%M} UTC")

    spread = q.spread_pips(pair.pip_size)
    c.add("spread", 0 <= spread <= pair.max_spread_pips, f"{spread:.2f} pips, max {pair.max_spread_pips:.2f}")
    c.add("confidence", p.confidence >= lim.min_confidence, f"{p.confidence:.2f}, min {lim.min_confidence:.2f}")
    c.add(
        "stop_mult_in_range",
        lim.min_sl_atr_mult <= p.stop_loss_atr_mult <= lim.max_sl_atr_mult,
        f"{p.stop_loss_atr_mult:.2f}x ATR, allowed {lim.min_sl_atr_mult}-{lim.max_sl_atr_mult}",
    )
    c.add(
        "rr_in_range",
        lim.min_take_profit_rr <= p.take_profit_rr <= lim.max_take_profit_rr,
        f"RR {p.take_profit_rr:.2f}, allowed {lim.min_take_profit_rr}-{lim.max_take_profit_rr}",
    )

    same_pair = [t for t in ctx.open_trades if t.instrument == p.instrument]
    c.add("one_trade_per_pair", not same_pair, f"{len(same_pair)} already open on {p.instrument}")
    c.add(
        "max_open_positions",
        len(ctx.open_trades) < lim.max_open_positions,
        f"{len(ctx.open_trades)} open, max {lim.max_open_positions}",
    )

    new_dir = usd_direction(p.instrument, side)
    if new_dir != 0:
        same_dir = sum(1 for t in ctx.open_trades if usd_direction(t.instrument, t.side) == new_dir)
        c.add("usd_correlation", same_dir < lim.max_same_usd_direction, f"{same_dir} open trades already {'long' if new_dir > 0 else 'short'} USD")

    window = lim.news_blackout_minutes
    blocking = [
        e
        for e in ctx.events
        if e.impact.lower() == "high"
        and e.currency in (pair.base, pair.quote)
        and -window <= (e.time - ctx.now).total_seconds() / 60.0 <= window
    ]
    c.add("news_blackout", not blocking, "; ".join(f"{e.currency} {e.title}" for e in blocking))

    daily = loss_pct(ctx.account.day_start_equity, ctx.account.equity)
    weekly = loss_pct(ctx.account.week_start_equity, ctx.account.equity)
    if not c.add("weekly_loss", weekly < lim.max_weekly_loss_pct, f"{weekly:.2f}%, max {lim.max_weekly_loss_pct:.2f}%"):
        trigger = "KILL"
    if not c.add("daily_loss", daily < lim.max_daily_loss_pct, f"{daily:.2f}%, max {lim.max_daily_loss_pct:.2f}%"):
        trigger = trigger or "PAUSE_DAY"

    # --- sizing: the ONLY source of order size in the whole system
    units = 0
    risk_amount = risk_pct = stop_pips = None
    entry = sl = tp = None
    stop_distance = ctx.atr * p.stop_loss_atr_mult
    sizing_inputs_ok = ctx.atr > 0 and math.isfinite(ctx.atr) and stop_distance > 0 and ctx.quote_to_account_rate > 0
    c.add("sizing_inputs", sizing_inputs_ok, f"ATR={ctx.atr}, rate={ctx.quote_to_account_rate}")
    if sizing_inputs_ok:
        units, budget = size_position(
            ctx.account.equity, lim.max_risk_pct, stop_distance, pair.pip_size, ctx.quote_to_account_rate
        )
        stop_pips = stop_distance / pair.pip_size
        risk_amount = units * stop_pips * pip_value_per_unit(pair.pip_size, ctx.quote_to_account_rate)
        risk_pct = risk_amount / ctx.account.equity * 100.0 if ctx.account.equity > 0 else None
        c.add("size_at_least_one_unit", units >= 1, f"risk budget {budget:.2f} {ctx.account.currency}")
        c.add(
            "risk_per_trade",
            risk_pct is not None and risk_pct <= lim.max_risk_pct * (1 + 1e-9),
            f"{risk_pct if risk_pct is not None else float('nan'):.4f}%, max {lim.max_risk_pct:.2f}%",
        )
        entry = q.ask if side == "LONG" else q.bid
        sign = 1 if side == "LONG" else -1
        sl = round(entry - sign * stop_distance, pair.price_precision)
        tp = round(entry + sign * stop_distance * p.take_profit_rr, pair.price_precision)
        c.add("bracket_prices_valid", sl > 0 and tp > 0 and (sl < entry < tp if side == "LONG" else tp < entry < sl), f"entry={entry} sl={sl} tp={tp}")

    return _finish(
        p,
        c,
        side=side,
        units=units,
        entry_reference_price=entry,
        stop_loss_price=sl,
        take_profit_price=tp,
        risk_amount=risk_amount,
        risk_pct=risk_pct,
        stop_distance_pips=stop_pips,
        spread_pips=spread,
        trigger=trigger,
    )


def _find_trade(ctx: GateContext, instrument: str) -> OpenTrade | None:
    return next((t for t in ctx.open_trades if t.instrument == instrument), None)


def _evaluate_adjust_stop(p: TradeProposal, ctx: GateContext) -> RiskVerdict:
    """A stop may only be tightened (moved towards price), never loosened or removed."""
    c = _Checks()
    lim, q = ctx.limits, ctx.quote
    trade = _find_trade(ctx, p.instrument)
    c.add("instrument_allowed", p.instrument == ctx.pair.instrument, f"{p.instrument} vs {ctx.pair.instrument}")
    c.add("not_killed", not ctx.killed, "kill-switch is latched" if ctx.killed else "")
    c.add("position_exists", trade is not None, f"no open trade on {p.instrument}")
    age = (ctx.now - q.time).total_seconds()
    c.add("data_fresh", -5.0 <= age <= lim.max_data_age_seconds, f"quote age {age:.0f}s")
    c.add(
        "stop_mult_in_range",
        lim.min_sl_atr_mult <= p.stop_loss_atr_mult <= lim.max_sl_atr_mult,
        f"{p.stop_loss_atr_mult:.2f}x ATR",
    )
    new_sl = None
    if trade is not None and ctx.atr > 0:
        dist = ctx.atr * p.stop_loss_atr_mult
        if trade.units > 0:
            new_sl = round(q.bid - dist, ctx.pair.price_precision)
            valid = new_sl < q.bid and (trade.stop_loss is None or new_sl > trade.stop_loss)
        else:
            new_sl = round(q.ask + dist, ctx.pair.price_precision)
            valid = new_sl > q.ask and (trade.stop_loss is None or new_sl < trade.stop_loss)
        c.add("tightens_only", valid, f"new stop {new_sl} vs current {trade.stop_loss}")
    elif trade is not None:
        c.add("tightens_only", False, "ATR unavailable")
    return _finish(p, c, new_stop_price=new_sl, trade_id=trade.trade_id if trade else None, spread_pips=q.spread_pips(ctx.pair.pip_size))


def _evaluate_close(p: TradeProposal, ctx: GateContext) -> RiskVerdict:
    """Closing only reduces risk, so it stays allowed while paused or killed."""
    c = _Checks()
    trade = _find_trade(ctx, p.instrument)
    c.add("instrument_allowed", p.instrument == ctx.pair.instrument, f"{p.instrument} vs {ctx.pair.instrument}")
    c.add("position_exists", trade is not None, f"no open trade on {p.instrument}")
    return _finish(p, c, trade_id=trade.trade_id if trade else None)
