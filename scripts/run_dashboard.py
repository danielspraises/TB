"""Open the dashboard: bot status, activity, controls and settings.

  python scripts/run_dashboard.py

Opens http://127.0.0.1:8765 in your browser. It only listens on this computer.
Run it from the same folder as the bot (the bat files do this for you).
To reach it from elsewhere, set TB_DASH_PASSWORD and pass --host (see docs).
"""

import argparse
import os
import webbrowser

from tb.dashboard.server import DashboardApp, make_server


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    extra = () if args.host in ("127.0.0.1", "localhost", "::1") else (args.host,)
    app = DashboardApp(password=os.getenv("TB_DASH_PASSWORD"), extra_hosts=extra)
    server = make_server(app, args.host, args.port)
    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}"
    print(f"Dashboard running at {url}  (press Ctrl+C or close this window to stop it)")
    print("Stopping the dashboard does not stop the bot.")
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
