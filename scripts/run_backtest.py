"""Backtest on a CSV (time,open,high,low,close).

Example:
  python scripts/run_backtest.py data/EURUSD_H4.csv EURUSD --oos-from 2023-01-01

Judge the strategy on the OUT-OF-SAMPLE segment only. Tune on in-sample, look
at out-of-sample once, and do not iterate against it.
"""

import argparse
import json
from pathlib import Path

from tb.backtest import load_csv, run_backtest
from tb.config import load_settings
from tb.models import fx_spec
from tb.strategy import TrendBreakout


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("symbol")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--oos-from", help="split date; reports in-sample and out-of-sample separately")
    args = ap.parse_args()

    cfg_path = args.config if Path(args.config).exists() else "config.example.toml"
    st = load_settings(cfg_path)
    df = load_csv(args.csv)
    strat, spec = TrendBreakout(st.strategy), fx_spec(args.symbol)

    segments = {"full": df}
    if args.oos_from:
        segments = {"in-sample": df[: args.oos_from], "out-of-sample": df[args.oos_from :]}
    for name, part in segments.items():
        res = run_backtest(part, strat, st.risk, spec, st.backtest)
        print(f"\n== {args.symbol} {name} ({len(part)} bars) ==")
        print(json.dumps(res.summary(), indent=2))


if __name__ == "__main__":
    main()
