"""Backtest on a CSV (time,open,high,low,close).

Examples:
  python scripts/run_backtest.py data/EURUSD_H4.csv EURUSD
  python scripts/run_backtest.py data/EURUSD_H4.csv EURUSD --compare
  python scripts/run_backtest.py data/EURUSD_H4.csv EURUSD --oos-from 2023-01-01

--compare runs manual and auto side by side so you can see whether auto mode
actually helps on YOUR data instead of taking it on faith.

Judge the strategy on the OUT-OF-SAMPLE segment only. Tune on in-sample, look
at out-of-sample once, and do not iterate against it.
"""

import argparse
import sys
from pathlib import Path

from tb.backtest import load_csv, run_backtest
from tb.config import ConfigError, load_settings
from tb.models import fx_spec

COLUMNS = [
    ("trades", "Trades", "{:d}"),
    ("total_return", "Return", "{:+.1%}"),
    ("max_drawdown", "Max drawdown", "{:.1%}"),
    ("win_rate", "Win rate", "{:.0%}"),
    ("profit_factor", "Profit factor", "{:.2f}"),
    ("avg_r", "Avg R per trade", "{:+.2f}"),
    ("longest_losing_streak", "Worst losing streak", "{:d}"),
    ("halted_by_risk_limit", "Hit drawdown halt", "{}"),
]


def report(title: str, results: dict) -> None:
    print(f"\n== {title} ==")
    names = list(results)
    print(f"{'':24}" + "".join(f"{n:>12}" for n in names))
    for key, label, fmt in COLUMNS:
        cells = "".join(f"{fmt.format(r.summary()[key]):>12}" for r in results.values())
        print(f"{label:24}{cells}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("symbol")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--mode", choices=["auto", "manual"], help="override the config's mode")
    ap.add_argument("--compare", action="store_true", help="show manual and auto side by side")
    ap.add_argument("--oos-from", help="split date; reports in-sample and out-of-sample separately")
    args = ap.parse_args()

    cfg_path = args.config if Path(args.config).exists() else "config.example.toml"
    try:
        st = load_settings(cfg_path)
    except ConfigError as exc:
        sys.exit(f"Settings problem: {exc}")
    df = load_csv(args.csv)
    spec = fx_spec(args.symbol)

    modes = ["manual", "auto"] if args.compare else [args.mode or st.mode]
    segments = {"full period": df}
    if args.oos_from:
        segments = {"in-sample": df[: args.oos_from], "out-of-sample": df[args.oos_from :]}

    for name, part in segments.items():
        needed = st.build_strategy().warmup * 3
        if len(part) < needed:
            sys.exit(f"The {name} segment has only {len(part)} bars; need at least {needed} "
                     f"for a meaningful test. Pick a different --oos-from date or get more history.")
        results = {
            m: run_backtest(part, st.build_strategy(m), st.risk, spec, st.backtest) for m in modes
        }
        report(f"{args.symbol} {name} ({len(part)} bars)", results)


if __name__ == "__main__":
    main()
