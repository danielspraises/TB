# Getting started (no programming needed)

You never have to write or edit Python. Everything is controlled by one
settings file (`config.toml`), which the setup wizard creates for you.

## Auto vs manual mode

| | Auto | Manual |
|---|---|---|
| What it does | Reads the market every bar and adapts | Always uses your exact settings |
| Choppy/ranging market | **Skips new trades** | Trades anyway |
| Unclear market (between range and trend) | Trades at **half risk** | Full risk |
| Volatility spike (2.5x normal) | Trades at **half risk** | Full risk |
| Clear trend | Full risk | Full risk |
| Can it raise your risk? | **Never** | n/a |
| Drawdown halt, daily loss limit, stops | Always on | Always on |

**Auto is the default and the better starting point.** Trend-following loses
money in choppy markets, and auto avoids many of those trades. The cost is lag:
the indicator (ADX) confirms a trend a little late, so auto sometimes enters
after a move has begun or takes a smaller position early on. In synthetic tests
it cut losses a lot in a range and gave up some profit in a strong trend.

"Best way" has limits. Auto mode is a sensible filter, not a crystal ball. It
does not predict the market, and no setting guarantees profit. Use
`--compare` (below) to see how auto and manual behave on real data before
trusting either.

## Steps (Windows)

1. Install Python 3.11+ from python.org. Tick **Add Python to PATH**.
2. Install MetaTrader 5 from your broker. Log in to a **demo** account.
   In MT5: Tools > Options > Expert Advisors > tick *Allow algorithmic trading*.
3. Download this project (green Code button > Download ZIP, or `git clone`).
4. Double-click **`setup.bat`**. It installs everything and asks you a few
   questions (mode, pairs, risk level). Accept the suggestions if unsure.
5. Double-click **`start_bot.bat`**. It starts in *practice mode*: it writes
   what it would trade to `logs\bot.log` but sends no orders.
6. Read the log for a week. When it behaves sensibly, run `setup.bat` again
   and answer **no** to practice mode to let it trade on the **demo** account.
7. Stay on demo for 2-3 months and compare with the backtest before even
   considering real money. Real money also requires you to set
   `allow_live = true` by hand in `config.toml`; the bot refuses otherwise.

## Changing settings later

Open `config.toml` in Notepad. The important lines:

- `mode = "auto"` or `"manual"`
- `risk_per_trade = 0.005` means 0.5% of your account risked per trade
- `max_drawdown = 0.10` means the bot stops completely after a 10% loss from its peak
- `dry_run = true` means practice mode (no orders)

If you mistype something, the bot refuses to start and tells you which setting
is wrong instead of guessing.

## Emergency stop

Create an empty file named `KILL` in the bot's folder. On its next cycle the
bot closes every position it opened and stops.

## Checking whether auto mode helps on real data

```
python scripts\export_mt5_history.py EURUSD H4
python scripts\run_backtest.py data\EURUSD_H4.csv EURUSD --compare --oos-from 2024-01-01
```

This prints manual and auto side by side, split into an in-sample period and an
out-of-sample period. Trust the out-of-sample column, and look at it once.
