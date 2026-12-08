"""Plain-language setup wizard: asks a few questions and writes config.toml.

Kept separate from input() so the file-writing logic can be tested.
"""

from __future__ import annotations

from dataclasses import dataclass

RISK_LEVELS = {
    # name: (risk per trade, daily loss limit, max drawdown)
    "careful": (0.0025, 0.01, 0.06),
    "balanced": (0.005, 0.02, 0.10),
    "bold": (0.01, 0.03, 0.15),
}
TIMEFRAMES = ("H1", "H4", "D1")


@dataclass
class Answers:
    mode: str = "auto"
    symbols: tuple[str, ...] = ("EURUSD", "USDJPY", "AUDUSD")
    timeframe: str = "H4"
    risk_level: str = "balanced"
    dry_run: bool = True


def render_config(a: Answers) -> str:
    if a.mode not in ("auto", "manual"):
        raise ValueError("mode must be auto or manual")
    if a.risk_level not in RISK_LEVELS:
        raise ValueError(f"risk level must be one of {list(RISK_LEVELS)}")
    if a.timeframe not in TIMEFRAMES:
        raise ValueError(f"timeframe must be one of {TIMEFRAMES}")
    symbols = [s.strip().upper() for s in a.symbols if s.strip()]
    if not symbols:
        raise ValueError("choose at least one pair")
    risk, daily, dd = RISK_LEVELS[a.risk_level]
    sym_list = ", ".join(f'"{s}"' for s in symbols)
    return f"""# Written by the setup wizard. Edit by hand or run the wizard again.
# Broker login is NOT stored here (use MT5_LOGIN, MT5_PASSWORD, MT5_SERVER).

[bot]
mode = "{a.mode}"
symbols = [{sym_list}]
timeframe = "{a.timeframe}"
dry_run = {str(a.dry_run).lower()}
allow_live = false

[strategy]
ema_period = 200
breakout_period = 20
atr_period = 14
stop_atr = 2.0
trail_atr = 3.0
allow_short = true

[risk]
risk_per_trade = {risk}
max_open_risk = {round(risk * 6, 4)}
max_positions = 3
max_currency_exposure = 2
daily_loss_limit = {daily}
max_drawdown = {dd}

[auto]
adx_trend = 25.0
adx_range = 20.0
vol_spike = 2.5
transition_risk = 0.5
volatile_risk = 0.5
"""


def _ask(prompt: str, default: str, choices: tuple[str, ...] | None = None) -> str:
    while True:
        raw = input(f"{prompt} [{default}]: ").strip() or default
        if choices is None or raw.lower() in choices:
            return raw
        print(f"  Please type one of: {', '.join(choices)}")


def run_wizard() -> Answers:
    print("\nTB setup. Press Enter to accept the suggestion in [brackets].\n")
    print("AUTO   = the bot reads the market and adapts: it skips choppy markets and")
    print("         cuts risk when things are unclear. It can never raise your risk.")
    print("MANUAL = the bot always uses exactly your settings.")
    mode = _ask("Mode (auto/manual)", "auto", ("auto", "manual")).lower()

    print("\nWhich currency pairs? Separate with commas. Avoid piling into pairs that")
    print("share a currency (e.g. EURUSD and GBPUSD are mostly the same bet).")
    symbols = tuple(s.strip().upper() for s in _ask("Pairs", "EURUSD,USDJPY,AUDUSD").split(","))

    timeframe = _ask("Chart timeframe (H1/H4/D1, H4 recommended)", "H4", ("h1", "h4", "d1")).upper()

    print("\nRisk level:")
    print("  careful  risks 0.25% per trade, stops after -1%/day, halts at -6% drawdown")
    print("  balanced risks 0.5%  per trade, stops after -2%/day, halts at -10% drawdown")
    print("  bold     risks 1%    per trade, stops after -3%/day, halts at -15% drawdown")
    level = _ask("Risk level", "balanced", tuple(RISK_LEVELS)).lower()

    print("\nPractice mode only WRITES what the bot would do and sends no orders.")
    print("Strongly recommended first. You can switch it off later.")
    dry = _ask("Start in practice mode? (yes/no)", "yes", ("yes", "no")).lower() == "yes"

    return Answers(mode, symbols, timeframe, level, dry)
