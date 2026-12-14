# Using the dashboard from your phone and other computers

This is for **you only**, on your own phone and laptop. It is not a multi-user
or public service: nobody else can have an account. The dashboard can pause the
bot and change its risk settings, so it must never be reachable from the open internet.

## How it works

The bot and dashboard run on your Windows PC (or Windows VPS). **Tailscale** is a free
private network that joins your devices together. Only devices signed in to *your*
Tailscale account can reach the dashboard, and a password protects it as well.

## One-time setup

1. **Install Tailscale** on the PC running the bot and on your phone (tailscale.com/download).
   Sign in to the **same account** on both. On the PC, in Tailscale settings, turn on HTTPS
   certificates (admin console, "DNS" page, "Enable HTTPS").
2. **Find your PC's Tailscale address.** It looks like `my-pc.tail1234.ts.net`
   (shown in the Tailscale app next to the PC's name).
3. **Double-click `set_remote.bat`.** It asks for:
   - a dashboard password (at least 10 characters). It is stored only as a salted hash
     in `dashboard_auth.json`, never in plain text;
   - the `.ts.net` address from step 2.
4. **Start the bot** with `start_bot.bat` (or `start_dashboard.bat` for the dashboard alone).
5. **Open a Windows command window** and run:
   `tailscale serve --bg 8765`
6. On your phone, open `https://my-pc.tail1234.ts.net` (your address). Sign in with
   any username and your password. Add it to your home screen for one-tap access.

**Never run `tailscale funnel`.** That makes the dashboard public on the internet.

## Things to know

- **The bot only trades while the PC is on, awake and online.** A laptop that sleeps or has
  its lid closed stops the bot. Stops already placed at the broker stay in place. For
  24-hour weekday operation use a Windows VPS (see DEPLOYMENT.md). Namecheap Stellar Plus
  shared hosting cannot run MetaTrader 5.
- **Lockout:** 5 wrong passwords lock sign-in for about a minute. Through the tunnel all
  devices count as one source, so a stranger's guesses could briefly lock you out too. Wait and retry.
- **Turning remote access off:** run `set_remote.bat --off` (or `python scripts\setup_remote.py --off`)
  and `tailscale serve reset`. The password file stays, so the local dashboard still asks for the password.
- **Real-money trading cannot be switched on from the dashboard**, on any device. That is
  a manual edit of `config.toml` on the PC.
- If the page says it can't connect, check: the dashboard is running on the PC, Tailscale is
  connected on both devices, and the address matches the one you entered in `set_remote.bat`.
