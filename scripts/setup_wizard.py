"""Create config.toml by answering a few questions.

  python scripts/setup_wizard.py
"""

import sys
from pathlib import Path

from tb.config import ConfigError, load_settings
from tb.wizard import render_config, run_wizard


def main() -> None:
    target = Path("config.toml")
    if target.exists():
        keep = input("config.toml already exists. Replace it? (yes/no) [no]: ").strip().lower()
        if keep != "yes":
            sys.exit("Left your existing config.toml untouched.")

    text = render_config(run_wizard())
    target.write_text(text)
    try:
        st = load_settings(target)
    except ConfigError as exc:  # should not happen; fail loudly if it does
        target.unlink()
        sys.exit(f"Wizard produced invalid settings: {exc}")

    print(f"\nSaved config.toml: mode={st.mode}, pairs={', '.join(st.bot.symbols)}, "
          f"timeframe={st.bot.timeframe}, practice mode={'ON' if st.bot.dry_run else 'OFF'}.")
    print("Next: log in to a DEMO account in MetaTrader 5, then run start_bot.bat")


if __name__ == "__main__":
    main()
