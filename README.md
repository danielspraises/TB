# fx-ai-agent

An autonomous Forex trading agent for OANDA v20. Claude reasons over indicator data and proposes
trades; a hard-coded risk gate decides whether anything reaches the broker.

> **Not a profit guarantee.** Most retail traders lose money and nothing here has been proven on real
> data. Run it on the practice account for weeks before even thinking about live money.

## How it works

```
OANDA candles ─► engine/  indicators, regime, snapshot (deterministic, closed candles only)
                    │
                    ▼
               agent/  Claude (Sonnet) + read-only tools ─► TradeProposal (strict schema)
                    │        any failure / timeout / bad JSON  ─► HOLD
                    ▼
        engine/risk_gate.py  pure Python: sizing, spread, freshness, session, news,
                    │        exposure, daily/weekly loss locks. Claude cannot override it.
                    ▼
               brokers/  OANDA adapter: bracket SL+TP on every entry, deterministic client ids
                    │
                    ▼
               comms/  Telegram: alerts, /status /pause /resume /flatten /kill, chat (read-only)
```

Claude never computes indicators, never sizes positions and never touches the broker. Chat messages
go to Claude with read-only tools only, so nothing typed in Telegram can open a trade.

Analysis runs once per closed candle (H1 by default, M15 optional), never in sub-minute loops.

## Run it (practice mode)

1. Python 3.12+. `pip install -e ".[dev]"`
2. `cp .env.example .env` and fill in:
   - `ANTHROPIC_API_KEY`
   - `OANDA_API_TOKEN`, `OANDA_ACCOUNT_ID` from an **fxTrade Practice** account
   - `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_ALLOWED_USER_ID` (your numeric id)
3. Leave `OANDA_ENV=practice`.
4. `python main.py`. You should get a "started" message in Telegram.

Clear a latched kill-switch (manual action only): `python main.py --reset-kill`

### Dashboard

While the agent runs, a read-only monitor is served at <http://127.0.0.1:8765>: bot state, equity, how close
you are to the daily/weekly loss limits, open trades, Claude's decisions with the risk gate's verdict, and
closed trades. It opens the database read-only, answers GET only and has no controls (those stay in Telegram).
It binds to localhost; to reach it from another machine set `DASHBOARD_HOST` **and** `DASHBOARD_TOKEN`
(the server refuses to start without a token on a non-local address) and open `/?token=...`. Prefer an SSH
tunnel or VPN over exposing it.

## Tests

```
pytest
```

Covers indicators (incl. no-lookahead), the risk gate (drawdown locks, spread, oversizing, stale data),
the OANDA adapter with mocked HTTP (backoff, duplicate-fill protection, never a naked order), the
reconciler, the backtester, the Claude schema/tool loop with a fake client, and the full pipeline.

## Risk controls (defaults, all in `.env`)

| Control | Default |
|---|---|
| Min confidence | 0.70 |
| Risk per trade | 0.5% of equity, sized from `ATR14 x stop multiple` |
| Open positions | 3 max, 1 per pair, max 2 trades in the same USD direction |
| Daily loss (realized + unrealized) | 2% → auto-pause until next UTC day |
| Weekly loss | 5% → kill-switch (closes everything, latches until `--reset-kill`) |
| Data freshness | quote ≤ 120 s old |
| Spread | per pair in `config/pairs.yaml` |
| Session | 07:00–20:00 UTC weekdays; rollover 21:00–23:00 always blocked |
| News | ±30 min around high-impact events for either currency (needs `ECON_CALENDAR_URL`) |

Open trades always carry broker-side SL/TP, so stopping or crashing the process does not leave them naked.

## Before you ever arm live mode

Live needs **both** `OANDA_ENV=live` and `LIVE_TRADING_ARMED=YES_I_UNDERSTAND`; otherwise startup fails.
Do not do that until all of this is true:

- [ ] At least 4 weeks on practice with no unexplained behaviour; you have read the journal and the Claude audit log (`claude_audit` table) and understand why each trade happened.
- [ ] Practice results are positive **after** spread, with enough trades (100+) that luck is unlikely to explain them. Run `engine/backtest.py` as a plumbing check, not as proof of edge.
- [ ] You have tested `/pause`, `/resume`, `/flatten` and `/kill` on practice and they behave as described.
- [ ] You have confirmed the daily-loss pause and weekly kill fire (temporarily lower the limits on practice).
- [ ] You have configured an economic calendar feed, or accept that news blackouts are off.
- [ ] You killed the process mid-trade and confirmed SL/TP stayed active and the reconciler restored state.
- [ ] You tested a stale-data scenario and a broker outage.
- [ ] You start live with the smallest possible size (lower `MAX_RISK_PCT`, e.g. 0.1) and only money you can afford to lose.
- [ ] The host has a stable connection, restarts the process on failure, and the API keys are kept out of git.

## Known limits

- Currency conversion in sizing supports pairs where the account currency is the base or quote
  (e.g. EUR_USD, USD_JPY on a USD account). Other crosses are rejected (fail closed).
- The day/week loss anchors are taken the first time the bot sees a new UTC day/ISO week, so a mid-day
  start measures loss from that point.
- The backtester runs a transparent baseline rule, not Claude (its decisions can't be replayed deterministically).
- The Telegram, APScheduler and live OANDA paths are exercised through fakes/mocks; they have not been run against the real services here.
