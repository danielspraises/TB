"""Step-by-step check that this computer is ready to run the bot with MetaTrader 5.
Each result is plain language: what was checked, whether it passed, what to do."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Check:
    ok: bool
    title: str
    fix: str = ""


def run_checks(config_path: str = "config.toml") -> list[Check]:
    out: list[Check] = []

    def add(ok: bool, title: str, fix: str = "") -> bool:
        out.append(Check(ok, title, fix))
        return ok

    if not add(sys.version_info >= (3, 11), f"Python {sys.version_info.major}.{sys.version_info.minor}",
               "Install Python 3.11 or newer from python.org (tick 'Add Python to PATH'), then run setup.bat again."):
        return out

    if not Path(config_path).exists():
        add(False, "Settings file (config.toml)", "Run setup.bat first; it asks a few questions and creates it.")
        return out
    from .config import ConfigError, load_settings
    try:
        st = load_settings(config_path)
    except ConfigError as exc:
        add(False, "Settings file is valid", f"{exc}. Fix it on the dashboard Settings page or re-run setup.bat.")
        return out
    add(True, f"Settings file is valid ({', '.join(st.bot.symbols)} on {st.bot.timeframe}, "
              f"{'practice mode' if st.bot.dry_run else 'orders enabled'})")

    from .broker.base import BrokerError
    from .broker.mt5 import MT5Broker
    broker = MT5Broker(magic=st.magic, allow_live=st.allow_live)
    try:
        broker.connect()
    except BrokerError as exc:
        msg = str(exc)
        if "not installed" in msg:
            fix = "This only works on Windows. Run setup.bat (it installs the MetaTrader5 package)."
        elif "initialize failed" in msg:
            fix = ("Open the MetaTrader 5 program first and wait until it shows prices. If it is open, "
                   "close it, open it again, and retry. If you have two MT5 installs, set MT5_PATH.")
        elif "no logged-in account" in msg:
            fix = "In MetaTrader 5 use File > Login to Trade Account and log in to your DEMO account."
        elif "allow_live" in msg:
            fix = "MetaTrader 5 is logged in to a REAL-money account. Log in to a demo account instead."
        else:
            fix = "Check the MetaTrader 5 window for errors."
        add(False, "Connect to MetaTrader 5", f"{msg}. {fix}")
        return out

    try:
        add(True, "Connected to MetaTrader 5")
        acc = broker.account()
        add(True, f"Logged in to a {'DEMO' if acc.is_demo else 'REAL-money'} account "
                  f"(balance {acc.balance:,.2f} {acc.currency})")
        term = broker.mt5.terminal_info()
        if term is not None:
            add(bool(term.connected), "MetaTrader 5 is connected to the broker's server",
                "The status at the bottom right of MT5 shows no connection. Check your internet and login.")
            add(bool(term.trade_allowed), "Algorithmic trading is switched on",
                "In MetaTrader 5 click the 'Algo Trading' button in the top toolbar so it turns green "
                "(also Tools > Options > Expert Advisors > Allow algorithmic trading). Without this "
                "orders are refused.")
        need = st.build_strategy().warmup + 50
        for sym in st.bot.symbols:
            try:
                broker.symbol_spec(sym)
            except BrokerError:
                names = [s.name for s in (broker.mt5.symbols_get() or []) if sym[:6] in s.name][:5]
                hint = (f" Your broker may spell it differently, for example: {', '.join(names)}. "
                        "Use that exact name in Settings." if names else
                        " Add it in MT5: View > Symbols (Market Watch), or pick a pair your broker offers.")
                add(False, f"Pair {sym} exists at your broker", "Not found." + hint)
                continue
            try:
                n = len(broker.get_candles(sym, st.bot.timeframe, need))
                add(n >= need, f"{sym}: price history ({n} of {need} bars needed)",
                    "Open a chart of this pair in MT5 and scroll left to download history, then retry.")
                t = broker.get_tick(sym)
                add(t.ask > 0, f"{sym}: live price ({t.bid} / {t.ask})",
                    "No live price. The market may be closed (weekends) or the pair is not in Market Watch.")
            except BrokerError as exc:
                add(False, f"{sym}: price data", str(exc))
    finally:
        broker.shutdown()
    return out


def render(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        lines.append(("  OK    " if c.ok else "  FIX   ") + c.title)
        if not c.ok and c.fix:
            lines.append("        -> " + c.fix)
    bad = [c for c in checks if not c.ok]
    lines.append("")
    lines.append("All checks passed. You can run start_bot.bat." if not bad else
                 f"{len(bad)} thing(s) to fix above. Fix the first one, then run this check again.")
    return "\n".join(lines)
