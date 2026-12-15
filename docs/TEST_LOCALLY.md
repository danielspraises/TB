# Test everything on your own computer first

Do these in order. Do not rent a server (see VPS_SETUP.md) until step 5 is done.

## 1. Try the whole thing with a pretend market (no MetaTrader needed)
Double-click **`try_demo.bat`**. A dashboard opens showing a bot trading a made-up
market: a new bar every few seconds, trades opening and closing, equity moving.
Press **Pause**, **Emergency stop** and open **Settings** to see how they behave.
Everything is labelled "Simulation". It proves the software works; the prices are
random, so the profit or loss means nothing. Files go in the `demo` folder and your
real settings are never touched.

## 2. Check your MetaTrader 5 setup
Open MetaTrader 5 and log in to a **demo** account, then double-click **`check_setup.bat`**.
It tests, in plain language: Python, your settings, the MT5 connection, demo vs real
account, the Algo Trading button, and each pair (spelling, price history, live price).
Anything wrong says what to click. Run it again until everything says OK.

## 3. Run in practice mode
Double-click `start_bot.bat` (practice mode is on by default). The dashboard shows
"The bot is running" and, as new bars close, what it *would* have done. No orders are sent.
Leave it a few days. Check the activity feed makes sense.

## 4. Run on the demo account
In Settings turn practice mode off, restart the bot. It now places orders on the
**demo** account (fake money at your broker). Watch it for several weeks.

## 5. Only then
Decide about real money (a manual edit of `allow_live` in `config.toml`) and, if you want
it running without your PC, follow VPS_SETUP.md.

If something fails, send me the text from `check_setup.bat` or `logs\bot.log`.
