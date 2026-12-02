"""Export historical candles from the local MT5 terminal to CSV (Windows).

Example:
  python scripts/export_mt5_history.py EURUSD H4 --bars 20000
"""

import argparse
from pathlib import Path

import pandas as pd

from tb.broker.mt5 import MT5Broker


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("timeframe", default="H4")
    ap.add_argument("--bars", type=int, default=20000)
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    broker = MT5Broker(magic=0)
    broker.connect()
    try:
        df: pd.DataFrame = broker.get_candles(args.symbol, args.timeframe, args.bars)
    finally:
        broker.shutdown()

    Path(args.out).mkdir(exist_ok=True)
    path = Path(args.out) / f"{args.symbol}_{args.timeframe}.csv"
    df.to_csv(path, index_label="time")
    print(f"wrote {len(df)} bars to {path}")


if __name__ == "__main__":
    main()
