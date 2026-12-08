# TB: risk-first forex trading bot (MetaTrader 5)

A trend-following breakout bot with hard risk limits, a backtester that shares
the live code path, and a safety-first deployment flow. It is a foundation to
validate, **not a profit guarantee**. Most retail forex traders lose money, and
nothing here has been proven profitable on real data yet.

## Layout

```
tb/
  strategy.py     trend breakout signals + ATR trailing stop (pure, no broker calls)
  regime.py       auto mode: trending / transition / ranging / volatile detection
  wizard.py       plain-language setup questions -> config.toml
  risk.py         position sizing, daily loss / drawdown / exposure limits (sticky halt)
  backtest.py     bar-by-bar simulator: next-bar fills, spread, slippage, gap-aware stops
  bot.py          live loop: one decision per closed bar, state persistence, kill switch
  broker/
    base.py       Broker interface
    mt5.py        MetaTrader 5 adapter (Windows, NOT yet tested on a live terminal)
    mock.py       in-memory broker for tests
scripts/          setup_wizard.py, run_backtest.py, export_mt5_history.py, run_bot.py
setup.bat         Windows one-click install + wizard (not yet tested on Windows)
start_bot.bat     Windows one-click start (not yet tested on Windows)
tests/            34 tests: sizing, limits, no-lookahead, ADX vs reference, auto mode, wizard, bot loop
docs/DEPLOYMENT.md
```

## Strategy (defaults in `config.example.toml`)

- **Entry (H4):** close breaks the prior 20-bar high/low *and* price is on the
  right side of the 200 EMA. Signal on the closed bar, fill at the next open.
- **Stop:** 2 x ATR initial, then a 3 x ATR trailing stop that only tightens.
- **Risk:** 0.5% of equity per trade, 3% total open risk, max 3 positions,
  net currency exposure capped, -2% daily loss stops new entries, -10% from
  peak equity halts the bot and flattens (stays halted across restarts until a
  human resets it).
- A trade that cannot be sized within the risk budget is skipped, never rounded up.

## Auto and manual mode

`mode = "auto"` (default) adds a market-regime filter (ADX trend strength and a
volatility check): it skips ranging markets and halves risk in unclear or
volatile ones. It can only lower risk, never exceed `risk_per_trade`.
`mode = "manual"` uses your exact settings. Risk limits apply in both.
Non-programmers: start with [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md)
(`setup.bat` runs a question-and-answer wizard that writes the settings file).
`run_backtest.py --compare` shows both modes side by side on your own data.

## Quick start (any OS: tests and backtests)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

Backtest on a CSV with columns `time,open,high,low,close`:

```bash
python scripts/run_backtest.py data/EURUSD_H4.csv EURUSD --oos-from 2023-01-01
```

Tune only on the in-sample segment. Look at out-of-sample once. If you keep
adjusting until the out-of-sample curve looks good, it is no longer out-of-sample.

## Live (Windows + MT5 terminal)

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). Short version: demo account first,
`dry_run = true` first, at least 2-3 months of demo results compared against the
backtest before any real money, and smallest size when you do go live.

## Known limitations (read before trusting results)

- `tb/broker/mt5.py` has not been run against a real terminal. Expect to fix
  small things (symbol suffixes, filling modes, server-time offset) on demo.
- Backtests ignore swap/financing and use fixed spread and slippage. H4 trades
  held for days pay swap; model it before going live.
- `fx_spec` assumes a USD account; JPY pair tick value is approximate. Live
  sizing reads the true contract spec from the broker.
- The `.bat` launchers are untested on Windows (they are a few lines; report any error).
- Auto mode is a filter, not a predictor: ADX lags, so it can miss the start of a trend.
- One strategy, no news filter, no portfolio optimisation. Single-symbol backtests only.
- Candle times are broker server time, so the "daily" loss limit rolls over at
  server midnight, not UTC.
