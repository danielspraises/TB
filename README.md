# fx-ai-agent

A multi-user, autonomous Forex trading service. Brokers: **cTrader** (Open API, free, works from Nigeria) and **OANDA v20**; MetaTrader 4/5 (any MT broker) via **MetaApi**. Practice by default.
A deterministic quant engine builds the market picture, **Claude proposes** a trade, and a **hard, non-LLM risk gate**
decides — separately for every user's account — whether anything reaches the broker.

- **Superadmin** configures the system in a web console (risk caps, pairs, models, live permission) and invites users. No code edits.
- **Users** are invite-only. Each connects their own trading account (cTrader or OANDA), sees only their own dashboard, can pause/flatten, and sets their own risk limits **within the superadmin's caps**.
- **One shared Claude analysis per pair** (cost does not grow with users); every user's order is sized and gated against that user's own equity, limits, positions and loss locks.
- **Telegram**: each user links their own chat (`/status /pause /resume /flatten`, plain-language Q&A). The superadmin's chat also gets system alerts and the global `/kill`.

## Architecture

```
engine/      indicators, market snapshot, risk_gate (pure functions), backtest
agent/       Claude client (tool use, strict TradeProposal schema, HOLD on any failure), prompts, read-only tools
brokers/     BrokerInterface, OANDA adapter, reconciler (broker is the source of truth)
accounts/    users, invites, sessions, scrypt passwords, Fernet-encrypted broker tokens, system/user settings
core/        Orchestrator: shared analysis -> per-user gate -> per-user execution, locks, kill-switches
web/         Flask API + single-page console (login, dashboard, settings, admin)
comms/       Telegram gateway (multi-user)
storage/     SQLite (WAL): users, trades, audit, verdicts, equity, control state
```

Claude only ever sees anonymised, aggregate data (market snapshot, aggregate open positions, an anonymised journal). It has
no account tool and cannot see who holds what.

## AI mode: switch between free testing and paid Claude

The superadmin picks the AI mode in the console (**Overview** has a one-click switch; no restart needed):

| Mode | Cost | What happens |
|---|---|---|
| **Test AI: simple rules** (default) | free | no Claude calls; a plain trend rule proposes trades, so practice accounts show the whole flow |
| **Test AI: always hold** | free | no Claude calls and no new trades; for checking logins, accounts and screens |
| **Claude** | paid API usage | real analysis; needs `ANTHROPIC_API_KEY` in `.env` |

Every proposal, test or Claude, goes through the same risk gate, sizing and bracket orders. **Real-money accounts only trade in
Claude mode.** Users see a "Test mode" banner whenever Claude is off. In Claude mode you can pick cheaper models (for example
`claude-haiku-5-5` for analysis) under **System settings**; model changes also apply live.

## First run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python main.py --generate-key          # paste the output into APP_ENCRYPTION_KEY
# fill in the shared market-data OANDA_DATA_* (a practice account is fine); ANTHROPIC_API_KEY is optional while testing
python main.py --create-superadmin you@example.com
python main.py                         # then open http://127.0.0.1:8080
```

As superadmin: **Overview & users → Invite a user** gives you a one-time link (valid 72 h). The user opens it, picks a
password, then connects their trading account in **Settings** (cTrader: *Connect with cTrader* sign-in; OANDA: account ID + API token; the server verifies the connection before
saving). **System settings** edits the caps every user is held to.

## Free practice market (no accounts needed)

Set `DATA_BROKER=sim` in `.env`, run `python main.py`, and in Settings choose **Practice simulator**. You get simulated live prices and a
$10,000 pretend account, with no external service and no cost. Prices are a random walk, not real market data: it tests the app, not the strategy.
State resets when the server restarts.

## cTrader setup (superadmin, once)

1. Make a cTrader ID and a **demo** account with a cTrader broker that accepts your country (any cTrader broker's "open demo" page).
2. At the Spotware **Open API** site register an application: redirect URI = `PUBLIC_BASE_URL/api/ctrader/callback`
   (e.g. `http://127.0.0.1:8080/api/ctrader/callback`). Put the Client ID / Secret in `.env` (`CTRADER_CLIENT_ID`, `CTRADER_CLIENT_SECRET`). Keep the secret private.
3. Install Spotware's `ctrader-open-api` (we only use its message definitions). On Windows its normal install fails (it needs a C++ compiler for an
   optional Twisted add-on), so install it without its pinned dependencies:
   ```
   pip install ctrader-open-api --no-deps
   pip install twisted==24.3.0 --no-deps
   pip install automat constantly hyperlink incremental zope.interface inputimeout requests pyOpenSSL "protobuf==3.20.3"
   ```
   If the last line is refused, use `protobuf==4.25.5` instead.
4. Price feed: set `DATA_BROKER=ctrader`, run `python main.py --ctrader-token`, follow the prompts and paste the lines it prints into `.env`.
   (If you have an OANDA data account instead, leave `DATA_BROKER=oanda` and fill `OANDA_DATA_*`.)
5. Users then press **Connect with cTrader** in Settings, sign in on cTrader's page and choose a demo or live account.
   Their cTrader password is never seen by this server; the access/refresh tokens are stored encrypted and refreshed automatically.

Stop-loss and take-profit are stored at the broker, so open trades stay protected if this server is down. Run the server on an
always-on Linux machine for live use.

## MetaTrader 4/5 via MetaApi (optional, paid)

Lets users connect an MT4/MT5 account at almost any broker, with no desktop terminal; they keep following trades in the MetaTrader phone app.

1. Create a MetaApi account (it has a free trial), copy your API token into `.env` as `METAAPI_TOKEN`, and `pip install -e ".[metaapi]"`.
2. Users choose **MetaTrader 4/5** in Settings and log in with their *existing* account (e.g. an Exness MT4/MT5 login; the main trading password, not the investor one): MT login number, server name (exactly as shown in MetaTrader) and password.
   The password is sent once to MetaApi to create a cloud account and is **not stored here**; only MetaApi's account id is kept (encrypted).
3. **Price feed from MetaTrader:** set `DATA_BROKER=metaapi`, run `python main.py --metaapi-feed` with an existing demo MT login, and paste the lines it prints into `.env`. This lets the whole app run with no OANDA or cTrader at all (it uses one MetaApi account).
4. **Cost lands on the MetaApi owner**: each connected MT account is a billed MetaApi account. Disconnecting a user (or a failed login) removes it; check the MetaApi dashboard for leftovers.
5. Not verified against the real service. Check on a demo account first: candle timestamps (should be UTC), symbol names, and that stop-loss/take-profit appear on the position in the MetaTrader app.

## What lives where

| Where | What |
|---|---|
| `.env` (server) | secrets and infrastructure: Anthropic key (optional while testing), encryption key, market-data feed, Telegram bot token, web host/port, `LIVE_TRADING_ARMED` |
| Superadmin console (DB) | risk caps (per trade, daily, weekly, open positions, confidence floor), pairs, timeframe, data-age and news limits, AI mode, Claude models, "allow live" |
| User settings (DB) | the user's own, stricter limits; OANDA connection; Telegram link; password |

Limits are enforced twice: the API rejects a user value above a cap, and the orchestrator clamps again at trade time
(`effective_limits`), so lowering a cap takes effect immediately even for values stored earlier.

## Risk controls (defaults; the superadmin can only tighten or loosen within the allowed ranges)

- Confidence ≥ 0.70; risk 0.5 % of equity per trade; max 3 open positions, 1 per pair; spread, session (07:00–20:00 UTC), rollover, news blackout and data-freshness (≤ 120 s) checks.
- Every entry is a bracket order (stop-loss **and** take-profit) with a deterministic per-user client order id (no double orders on retry).
- Per user: daily loss 2 % → paused until the next UTC day; weekly 5 % → that user's kill-switch (flatten + lock until the superadmin resets it).
- System: superadmin **Emergency kill** (typed confirmation) flattens every account and locks everything; `python main.py --reset-kill` or the console clears it.
- Claude errors, timeouts or invalid output → **HOLD**. Claude can never place an order; only a gate-approved proposal can.

## Live (real-money) trading needs all of these

0. the AI mode is set to **Claude** (the test AI never trades real money),
1. `LIVE_TRADING_ARMED=YES_I_UNDERSTAND` in the server environment,
2. the superadmin ticks **Allow live accounts** (typed confirmation),
3. each user types `YES_I_UNDERSTAND` when connecting a live account.

Missing any one: live accounts are skipped (closing/flatten always still works). Run practice for weeks first.

## Security notes

- Invite-only; no self-signup. Passwords: scrypt, 12+ chars. Sessions: random token in an HttpOnly, SameSite=Strict cookie (SHA-256 stored), 12 h, CSRF header + Origin check on every change, login throttling.
- Broker tokens are encrypted at rest (Fernet) and are never returned by any endpoint or logged. Losing `APP_ENCRYPTION_KEY` means users must reconnect.
- Strict CSP (no inline scripts or styles), all dynamic text rendered as text.
- **Serve it behind HTTPS** (reverse proxy) and set `COOKIE_SECURE=true` and `PUBLIC_BASE_URL` before exposing it to the internet. The proxy must set the real client address, or login throttling will key on the proxy.
- An API token lets the agent trade the account (not withdraw). Users should create a token for this purpose only and revoke it in OANDA if they stop.

## Please read before running this for other people

Trading on behalf of other people's accounts can be a **regulated activity** (portfolio management / advice / signal
services) depending on where you and your users live, and it carries real financial risk. Get legal advice before
onboarding anyone, especially for live accounts. Nothing here guarantees profit; the agent can and will lose money.

## Tests

```bash
pytest -q        # indicators, risk gate, broker adapter, reconciler, storage, Claude schema, accounts, web API, orchestrator, Telegram
```

All broker, Claude and Telegram calls are faked in tests. **Not yet exercised against the real services**: the Anthropic
API, OANDA (practice), cTrader Open API (message field names and the OAuth URLs were written from documentation memory and are isolated in `brokers/ctrader_messages.py`, `ctrader_auth.py`; test on a demo account first), `python-telegram-bot`, APScheduler and `pydantic-settings` wiring in `main.py`. Do an end-to-end
practice run with one real user before inviting others.

## Known limits

- Single process, SQLite: fine for tens of users; move to Postgres and a task queue beyond that.
- Login throttling is in memory (resets on restart).
- No email delivery: invite links are copied from the console.
- Password reset is done by the superadmin (**Reset password link** on the user row, one-time link) or `--create-superadmin` for admins.
- Economic calendar is a stub unless `ECON_CALENDAR_URL` is set.
