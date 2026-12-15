"""Try the whole bot on this computer with a PRETEND market. No MetaTrader 5 needed.

  python scripts/run_demo.py            (or double-click try_demo.bat)

Everything runs for real - the bot, risk rules, dashboard, Pause and Emergency stop -
but prices are random and made up, one new bar every few seconds, and no broker is
connected. It proves the software works; it does NOT show the strategy is profitable.
Files go in the 'demo' folder so your real settings are never touched.
"""

import argparse
import os
import shutil
import threading
import time
import webbrowser
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent


def synthetic(n: int, seed: int, start: float, vol: float) -> pd.DataFrame:
    """Random prices that alternate between trending and choppy stretches."""
    rng = np.random.default_rng(seed)
    drift = np.zeros(n)
    i = 0
    while i < n:
        length = int(rng.integers(80, 250))
        drift[i:i + length] = rng.choice([-1, 0, 1]) * vol * 0.15
        i += length
    close = start + np.cumsum(rng.normal(drift, vol))
    open_ = np.concatenate([[start], close[:-1]])
    high = np.maximum(open_, close) + np.abs(rng.normal(0, vol / 2, n))
    low = np.minimum(open_, close) - np.abs(rng.normal(0, vol / 2, n))
    idx = pd.date_range(end=pd.Timestamp.now().floor("4h"), periods=n, freq="4h")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds-per-bar", type=float, default=4.0,
                    help="how often the pretend market adds a new bar")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    demo = ROOT / "demo"
    demo.mkdir(exist_ok=True)
    for f in ("runtime", "state.json", "PAUSE", "KILL"):
        p = demo / f
        shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    cfg = (ROOT / "config.example.toml").read_text()
    (demo / "config.toml").write_text(cfg)
    os.chdir(demo)  # every relative file (runtime, PAUSE, KILL, state.json, config.toml) stays here

    from tb.bot import Bot, BotConfig
    from tb.broker.sim import SimBroker
    from tb.config import load_settings
    from tb.dashboard.server import DashboardApp, make_server
    from tb.risk import RiskManager
    from tb.settings_edit import config_hash
    from tb.status import StatusWriter

    st = load_settings("config.toml")
    symbols = list(st.bot.symbols)
    series = {s: synthetic(3000, 11 + i, 150.0 if s.endswith("JPY") else 1.10,
                           0.08 if s.endswith("JPY") else 0.0012) for i, s in enumerate(symbols)}
    broker = SimBroker(series, start_bars=1500)
    cfg_bot = BotConfig(symbols=symbols, timeframe=st.bot.timeframe, poll_seconds=1,
                        dry_run=False, max_spread_atr=st.bot.max_spread_atr)
    bot = Bot(broker, st.build_strategy(), RiskManager(st.risk, broker.account().equity), cfg_bot,
              status=StatusWriter("runtime"), config_hash=config_hash("config.toml"))

    stop = threading.Event()

    def market() -> None:
        while not stop.is_set() and broker.advance():
            time.sleep(args.seconds_per_bar)

    threading.Thread(target=market, daemon=True).start()
    server = make_server(DashboardApp(), "127.0.0.1", args.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"SIMULATION. Dashboard: {url}  (a new pretend bar every {args.seconds_per_bar:g}s)")
    print("Try Pause, Emergency stop and Settings. Press Ctrl+C here to end the demo.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        bot.run_forever()
    finally:
        stop.set()
        server.shutdown()
        print(f"Demo finished. Closed trades: {len(broker.closed_trades)}, "
              f"balance {broker.balance:,.2f}. (Made-up prices; proves nothing about profit.)")


if __name__ == "__main__":
    main()
