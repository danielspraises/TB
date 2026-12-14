"""Set up (or switch off) private remote access to the dashboard.

  python scripts/setup_remote.py          # set a password and allow your Tailscale address
  python scripts/setup_remote.py --off    # stop accepting remote addresses

Needs Tailscale on this computer and on your phone first. See docs/PHONE_AND_REMOTE.md.
"""

import argparse
import getpass
import sys
from pathlib import Path

from tb.dashboard import auth
from tb.dashboard.remote import disable_remote, enable_remote, read_dashboard_section

CONFIG = Path("config.toml")
PASSWORD_FILE = Path("dashboard_auth.json")


def ask_password() -> str:
    print("\nChoose a dashboard password (at least 10 characters). You will type it on your")
    print("phone, so pick something you can enter easily but others cannot guess.")
    print("It is stored only as a scrambled hash, never as plain text.\n")
    while True:
        first = getpass.getpass("New password: ")
        problem = auth.password_problem(first)
        if problem:
            print("  " + problem)
            continue
        if getpass.getpass("Type it again: ") != first:
            print("  The two entries did not match. Try again.")
            continue
        return first


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--off", action="store_true", help="stop accepting remote addresses")
    args = ap.parse_args()

    if not CONFIG.exists():
        sys.exit("There is no config.toml yet. Run setup.bat first.")
    if args.off:
        disable_remote(CONFIG)
        print("Remote access is off. The dashboard only opens on this computer again.")
        return

    password = None
    if auth.load_record(PASSWORD_FILE) is not None:
        keep = input("A dashboard password is already set. Keep it? (yes/no) [yes]: ").strip().lower()
        if keep == "no":
            password = ask_password()
    else:
        password = ask_password()

    print("\nNow paste the address Tailscale gave this computer, for example")
    print("  my-pc.tail1234.ts.net")
    print("(In the Tailscale app it is under this computer's name, or run: tailscale status)")
    while True:
        try:
            result = enable_remote(CONFIG, input("Address: "), PASSWORD_FILE, password)
            break
        except ValueError as exc:
            print("  " + str(exc))

    print(f"\nDone. Remote access is allowed for: {', '.join(result['hosts'])}")
    print("\nNext steps:")
    print("  1. Close the dashboard window and run start_dashboard.bat again.")
    print("  2. In a Command Prompt on this computer, run:   tailscale serve --bg 8765")
    print(f"  3. On your phone (with Tailscale on), open:     https://{result['host']}")
    print("     and sign in with any user name and the password you just chose.")
    print("\nNever run 'tailscale funnel': that would put the dashboard on the public internet.")
    print("\nNote: the bot only trades while this computer is on, awake and running the bot.")


if __name__ == "__main__":
    main()
