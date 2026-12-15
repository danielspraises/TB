# Running the bot on its own, away from your PC (Windows VPS)

The bot needs MetaTrader 5, which only runs on Windows. So it lives on a
**Windows VPS**: a small Windows computer you rent that is always on. Your PC
and phone then only *look at* it through the dashboard; you can switch them off.

**Do this only after you have tested locally** ([TEST_LOCALLY.md](TEST_LOCALLY.md)).
You do this once. Total: about 45 minutes, plus the monthly rent.

## 1. Rent the VPS
Namecheap sells Windows VPS plans (your Stellar Plus shared hosting cannot run
this). Choose Windows, at least 2 GB RAM and 2 CPU cores, with Remote Desktop.
Alternatively use the VPS your broker offers. Pick a location near your broker's server.

## 2. Connect with Remote Desktop
Use the address, username and password the host emailed you. On Windows open
"Remote Desktop Connection"; on a phone or Mac, install Microsoft Remote Desktop.

## 3. Install MetaTrader 5 on the VPS
Download it from your broker. Log in to a **demo** account. Turn on
*Tools > Options > Expert Advisors > Allow algorithmic trading*.

## 4. Install the bot
Install Python 3.11+ (tick "Add to PATH") and Git. Then in a command window:
```
git clone https://github.com/danielspraises/TB.git
cd TB
setup.bat
```
The wizard asks the questions and writes your settings. Keep practice mode on.

## 5. Test it by hand
Double-click `start_bot.bat`. Open `http://127.0.0.1:8765` inside the VPS and check
the lamp is green. Fix anything the page reports before continuing.

## 6. Make it start by itself
1. Close the test windows (and make sure no emergency-stop `KILL` file is left).
2. Double-click **`install_autostart.bat`**. From now on the bot and the dashboard start
   at sign-in, and the bot is restarted automatically if it crashes (30 seconds,
   then 1, 2, 4 minutes, up to 5).
3. Make MetaTrader 5 start at sign-in too: press Win+R, type `shell:startup`,
   and put a shortcut to MetaTrader 5 in that folder. In MT5, tick
   *Tools > Options > Server > Keep personal settings and data at login*.
4. Put your MT5 login in the MT5 window ("Save password") so it reconnects itself.

## 7. Survive a server restart
Windows only runs these after someone signs in. Set the VPS to sign in by itself:
Win+R, `netplwiz`, untick "Users must enter a user name and password", enter the
password. Then restart the VPS once and check the dashboard goes green on its own
within a few minutes. When you close Remote Desktop, use **Disconnect / close the
window**, not "Sign out", or the programs stop.

## 8. Open the dashboard from your phone or laptop
Follow [PHONE_AND_REMOTE.md](PHONE_AND_REMOTE.md), but do it **on the VPS** (install
Tailscale on the VPS and run `set_remote.bat` there). After that your PC does not matter.

## What can still stop it
- The host's VPS is down or unpaid. The dashboard will say "not responding".
- MetaTrader 5 lost its login (changed password, broker maintenance, expired demo).
  The dashboard explains the reason.
- Weekends: forex is closed. The bot simply waits.
- Stops are always placed at the broker, so open trades stay protected even if the VPS goes down.

## Before real money
Run on the demo account for weeks. Real-money trading is only enabled by editing
`allow_live` in `config.toml` on the VPS (the dashboard cannot do it).
