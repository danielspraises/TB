# Deployment

## Hosting: why not Namecheap Stellar Plus

Stellar Plus is shared web hosting. It cannot run the MetaTrader 5 terminal
(Windows only, needs a desktop session) or a process that stays alive 24/7.
Use a **Windows VPS** instead. Namecheap sells them, or use the VPS offered by
your MT5 broker (often discounted or free above a funding threshold, and close
to the broker's servers). Minimum comfortable spec: 2 vCPU, 4 GB RAM, Windows
Server 2019/2022. Stellar Plus can still host a read-only status page later.

## Stages (do not skip any)

1. **Backtest + out-of-sample check** on 5-10 years of data including costs.
2. **Dry run on a demo account.** `dry_run = true`: the bot logs what it would
   do and sends nothing. Confirm signals match what you see on the chart.
3. **Demo trading, orders enabled.** `dry_run = false`, demo account, for at
   least 2-3 months. Compare fills, spreads, stop behaviour and results to the
   backtest. Differences are bugs or missing costs until proven otherwise.
4. **Live with minimum size.** Only with money you can afford to lose. Set
   `allow_live = true` deliberately; without it the bot refuses to run on a
   real-money account. Raise size only after a meaningful number of live trades
   match expectations.

## VPS setup

1. Install MetaTrader 5 from your broker and log in to the **demo** account.
   Enable *Tools > Options > Expert Advisors > Allow algorithmic trading*.
2. Install Python 3.11+ and Git. Then:
   ```
   git clone https://github.com/danielspraises/TB.git
   cd TB
   python -m venv .venv
   .venv\Scripts\activate
   pip install -e ".[mt5,dev]"
   pytest
   copy config.example.toml config.toml
   ```
3. Set credentials as environment variables (never in the repo):
   `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`, optionally `MT5_PATH`, and
   `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` for alerts.
4. Edit `config.toml`: check symbol names match your broker (some add a suffix
   such as `EURUSD.m`), keep `dry_run = true` first.
5. Export history and backtest: `python scripts/export_mt5_history.py EURUSD H4`
   then `python scripts/run_backtest.py data\EURUSD_H4.csv EURUSD --oos-from 2024-01-01`.
6. Run: `python scripts\run_bot.py`. Run it under Windows Task Scheduler
   ("at startup", restart on failure) so it survives reboots, with MT5 also
   set to start and auto-login.

## Dashboard and remote access

`start_bot.bat` also opens the dashboard at http://127.0.0.1:8765 on the VPS. To
view it from the VPS itself, use Remote Desktop. It listens on the VPS only, by design: it
can change settings and stop the bot.

To check on it from your own computer or phone, do not open the port to the
internet. Use a private tunnel instead (an SSH tunnel, or a private network such as
Tailscale), then browse to the tunnelled address. If you must bind another address,
set the `TB_DASH_PASSWORD` environment variable and start
`python scripts\run_dashboard.py --host <address>`; the dashboard refuses to start
on a non-local address without a password. That password travels over plain HTTP,
so treat it as a minimum, not a substitute for a tunnel and a firewall rule.
Real-money trading (`allow_live`) cannot be switched on from the dashboard.

## Operating rules

- **Kill switch:** the dashboard's Emergency stop button, or create a file named `KILL` in
  the bot's folder. It flattens every position and stops the bot on the next cycle.
- **After a drawdown halt:** the bot stays halted across restarts. Review what
  happened first; only then delete `state.json` (or reset the halt in code).
- Check the dashboard daily at first (and `logs/bot.log` for detail). Alerts go to Telegram if configured.
- Keep the VPS clock and MT5 connection healthy; the bot stops itself after
  repeated failed cycles and alerts you.
- Back up `config.toml` and `state.json`; never commit them.
