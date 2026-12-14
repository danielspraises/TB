"""Open the dashboard: bot status, activity, controls and settings.

  python scripts/run_dashboard.py

Opens http://127.0.0.1:8765 in your browser. It only listens on this computer.
To use it from a phone or another laptop, run set_remote.bat once (see
docs/PHONE_AND_REMOTE.md): a private Tailscale tunnel forwards your devices to it.
"""

import argparse
import os
import webbrowser

from tb.dashboard.remote import read_dashboard_section
from tb.dashboard.server import DashboardApp, make_server


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--allow-host", action="append", default=[],
                    help="extra host name the dashboard accepts (needs a password)")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    section = read_dashboard_section("config.toml")
    port = args.port or section["port"]
    hosts = tuple(dict.fromkeys([*section["allowed_hosts"], *args.allow_host]))
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        hosts = tuple(dict.fromkeys([*hosts, args.host]))

    app = DashboardApp(password=os.getenv("TB_DASH_PASSWORD"), extra_hosts=hosts)
    server = make_server(app, args.host, port)  # refuses to start remote without a password
    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{port}"
    print(f"Dashboard running at {url}  (close this window or press Ctrl+C to stop it)")
    print("Stopping the dashboard does not stop the bot.")
    if hosts:
        print(f"Remote access: ON for {', '.join(hosts)} (password required).")
        print(f"Share it privately with:  tailscale serve --bg {port}")
    else:
        print("Remote access: off. Run set_remote.bat to use it from your phone.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
