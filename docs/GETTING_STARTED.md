# Getting started (no programming needed)

You never have to write or edit Python. Everything is controlled by one
settings file (`config.toml`), which the setup wizard creates for you.

**New here? Start with [TEST_LOCALLY.md](TEST_LOCALLY.md):** `try_demo.bat` shows the whole
bot working on a pretend market, and `check_setup.bat` tells you what to fix for MetaTrader 5.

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

1. Install Python **3.11 or newer** from python.org (older versions do not work). Tick **Add Python to PATH**.
2. Install MetaTrader 5 from your broker. Log in to a **demo** account.
   In MT5: Tools > Options > Expert Advisors > tick *Allow algorithmic trading*.
3. Download this project (green Code button > Download ZIP, or `git clone`).
4. Double-click **`setup.bat`**. It installs everything and asks you a few
   questions (mode, pairs, risk level). Accept the suggestions if unsure.
5. Double-click **`start_bot.bat`**. It starts the bot and opens the
   **dashboard** in your browser (see below). It starts in *practice mode*: it
   records what it would trade but sends no orders.
6. Watch the dashboard for a week. When it behaves sensibly, open its **Settings**
   page, turn off practice mode, save, and restart the bot (close its window and
   run `start_bot.bat`) to let it trade on the **demo** account.
7. Stay on demo for 2-3 months and compare with the backtest before even
   considering real money. Real money also requires you to set
   `allow_live = true` by hand in `config.toml`; the bot refuses otherwise.

## The dashboard

`start_bot.bat` opens it automatically. To open it again later (it does not
need the bot to be running), double-click **`start_dashboard.bat`** or visit
http://127.0.0.1:8765 on the same computer.

**Is the bot running?** The big lamp at the top answers that, and it is based on
the bot checking in every ~30 seconds (a "heartbeat"), not on guesswork:

| Lamp | Meaning |
|---|---|
| Green: running | Checked in recently. The bar shows how long since its last check. |
| Amber: paused | Running, but not opening new trades (you pressed Pause). |
| Red: not responding | No check-in for 2+ minutes. The window was probably closed or MetaTrader 5 is stuck. Run `start_bot.bat`. Trades it opened may still be open at your broker with their stop-loss, so check MetaTrader 5. |
| Red: stopped | The bot stopped on purpose (emergency stop, or too many errors in a row). The reason is shown. |
| Red: could not start / crashed | The bot hit a problem. The page says what went wrong and what to do (for example: MetaTrader 5 not open or not logged in, wrong pair name, invalid setting). The same text appears in the bot's black window and in `logs\bot.log`. |
| Grey: not started | `start_bot.bat` has not been run yet. |
| Grey: lost connection | The dashboard itself was closed. Run `start_dashboard.bat`. |

Below the lamp: a plain-language activity feed (including why a signal was
skipped), your account and drawdown against its limit, an equity chart, what
each pair's market looks like right now, and any open trades.

**Buttons**
- **Pause new trades**: the bot keeps managing open trades (including trailing
  stops) but opens none. Press again to resume. Survives restarts.
- **Emergency stop**: asks you to confirm, then closes every trade the bot
  opened and stops it. Starting the bot again works normally.

**Settings page**: change mode, pairs, practice mode, risk limits and rules with
checks on every value (it explains what is wrong instead of saving it). Changes
apply the next time you start the bot, and the page tells you when new settings
are waiting. The old file is kept as `config.toml.bak`. Two things can only be
changed by hand in `config.toml`, on purpose: `allow_live` (real-money trading)
and `magic`, so nobody can switch the bot to a live account from a web page.

**From your phone or another computer:** see [PHONE_AND_REMOTE.md](PHONE_AND_REMOTE.md)
(`set_remote.bat` plus Tailscale). Only you can sign in, and the bot only trades while
your PC is on and awake.

## Changing settings by hand

You can also open `config.toml` in Notepad. The important lines:

- `mode = "auto"` or `"manual"`
- `risk_per_trade = 0.005` means 0.5% of your account risked per trade
- `max_drawdown = 0.10` means the bot stops completely after a 10% loss from its peak
- `dry_run = true` means practice mode (no orders)

If you mistype something, the bot refuses to start and tells you which setting
is wrong instead of guessing.

## Emergency stop without the dashboard

Create an empty file named `KILL` in the bot's folder. On its next cycle the
bot closes every position it opened and stops (the file is removed once handled).
A `KILL` file left over from before the bot started is ignored. An empty file
named `PAUSE` does the same as the Pause button.

## Checking whether auto mode helps on real data

```
python scripts\export_mt5_history.py EURUSD H4
python scripts\run_backtest.py data\EURUSD_H4.csv EURUSD --compare --oos-from 2024-01-01
```

This prints manual and auto side by side, split into an in-sample period and an
out-of-sample period. Trust the out-of-sample column, and look at it once.
