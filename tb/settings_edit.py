"""Safe settings editor behind the dashboard's Settings page.

Only whitelisted settings can be changed. `allow_live` (real-money trading),
`magic` and the backtest costs are deliberately NOT editable from the
dashboard: whoever can open the dashboard must not be able to switch the bot
to a real account. Every change is validated by the same loader the bot uses,
saved atomically, and the previous file is kept as config.toml.bak.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .config import ConfigError, Settings, load_settings


@dataclass(frozen=True)
class Field:
    key: str                  # "section.name"
    kind: str                 # bool | int | float | choice | symbols
    label: str
    help: str = ""
    group: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    choices: tuple = ()
    scale: float = 1.0        # shown to the person as value * scale (e.g. 100 for percent)
    unit: str = ""

    @property
    def section(self) -> str:
        return self.key.split(".")[0]

    @property
    def name(self) -> str:
        return self.key.split(".")[1]


G_BOT = "How the bot works"
G_RISK = "Risk limits"
G_RULES = "Entry and exit rules"
G_AUTO = "Auto mode tuning"

FIELDS: tuple[Field, ...] = (
    Field("bot.mode", "choice", "Mode", group=G_BOT, choices=("auto", "manual"),
          help="Auto reads the market and skips choppy periods or cuts risk. "
               "Manual always uses exactly the numbers on this page."),
    Field("bot.dry_run", "bool", "Practice mode (no orders sent)", group=G_BOT,
          help="On: the bot only records what it would trade. Turn off to let it trade "
               "on the account logged in to MetaTrader 5."),
    Field("bot.symbols", "symbols", "Currency pairs", group=G_BOT,
          help="Separate with commas, e.g. EURUSD, USDJPY. Use the names your broker uses."),
    Field("bot.timeframe", "choice", "Chart timeframe", group=G_BOT,
          choices=("M15", "M30", "H1", "H4", "D1"),
          help="H4 or D1 recommended: fewer trades and costs matter less."),
    Field("bot.max_spread_atr", "float", "Widest spread allowed", group=G_BOT,
          min=0.01, max=1.0, unit="of normal movement",
          help="Entries are skipped when the spread is wider than this share of normal price movement."),
    Field("bot.flatten_on_halt", "bool", "Close all trades when the drawdown limit is hit",
          group=G_BOT),

    Field("risk.risk_per_trade", "float", "Risk per trade", group=G_RISK, min=0.05, max=2.0,
          scale=100, unit="% of account", help="The most one trade can lose if its stop is hit."),
    Field("risk.max_open_risk", "float", "Total risk across open trades", group=G_RISK,
          min=0.1, max=10.0, scale=100, unit="% of account"),
    Field("risk.max_positions", "int", "Most trades open at once", group=G_RISK, min=1, max=10),
    Field("risk.max_currency_exposure", "int", "Most trades leaning the same way on one currency",
          group=G_RISK, min=1, max=5,
          help="Stops you stacking several trades that are really one bet."),
    Field("risk.daily_loss_limit", "float", "Daily loss limit", group=G_RISK, min=0.5, max=10.0,
          scale=100, unit="% of account", help="No new trades for the rest of the day after this loss."),
    Field("risk.max_drawdown", "float", "Drawdown limit", group=G_RISK, min=2.0, max=30.0,
          scale=100, unit="% below peak",
          help="Everything stops after the account falls this far from its highest point. "
               "It stays stopped until you review it."),

    Field("strategy.ema_period", "int", "Trend filter length", group=G_RULES, min=20, max=400),
    Field("strategy.breakout_period", "int", "Breakout lookback", group=G_RULES, min=5, max=100,
          unit="bars"),
    Field("strategy.atr_period", "int", "Volatility averaging length", group=G_RULES, min=5, max=50),
    Field("strategy.stop_atr", "float", "Starting stop distance", group=G_RULES, min=0.5, max=6.0,
          unit="x normal movement"),
    Field("strategy.trail_atr", "float", "Trailing stop distance", group=G_RULES, min=1.0, max=10.0,
          unit="x normal movement"),
    Field("strategy.take_profit_r", "float", "Fixed profit target", group=G_RULES, min=0, max=10.0,
          unit="x the risk", help="0 means no target: the trailing stop decides when to exit."),
    Field("strategy.allow_short", "bool", "Allow selling (short trades)", group=G_RULES),

    Field("auto.adx_trend", "float", "Counts as trending at or above", group=G_AUTO,
          min=15, max=50, help="Trend strength reading (ADX)."),
    Field("auto.adx_range", "float", "Counts as choppy below", group=G_AUTO, min=5, max=40,
          help="No new trades below this reading."),
    Field("auto.vol_spike", "float", "Very volatile at", group=G_AUTO, min=1.5, max=6.0,
          unit="x normal"),
    Field("auto.transition_risk", "float", "Risk when the market is unclear", group=G_AUTO,
          min=0, max=100, scale=100, unit="% of normal"),
    Field("auto.volatile_risk", "float", "Risk when the market is very volatile", group=G_AUTO,
          min=0, max=100, scale=100, unit="% of normal"),
)
BY_KEY = {f.key: f for f in FIELDS}
SYMBOL_RE = re.compile(r"^[A-Z0-9._#-]{3,20}$")


def config_hash(path: str | Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def _effective(settings: Settings, f: Field) -> Any:
    if f.key == "bot.mode":
        return settings.mode
    return getattr(getattr(settings, f.section), f.name)


def _display(f: Field, value: Any) -> Any:
    if f.kind == "symbols":
        return ", ".join(value)
    if f.kind == "float":
        return round(value * f.scale, 4)
    return value


def get_view(path: str | Path) -> dict:
    """Everything the Settings page needs: fields with current values plus facts
    that are shown but cannot be edited here."""
    path = Path(path)
    if not path.exists():
        return {"error": "There is no config.toml yet. Run setup.bat (the setup wizard) first.",
                "fields": [], "locked": {}}
    try:
        settings = load_settings(path)
    except ConfigError as exc:
        return {"error": f"config.toml has a problem: {exc}", "fields": [], "locked": {}}
    fields = []
    for f in FIELDS:
        fields.append({
            "key": f.key, "kind": f.kind, "label": f.label, "help": f.help, "group": f.group,
            "min": f.min, "max": f.max, "choices": list(f.choices), "unit": f.unit,
            "value": _display(f, _effective(settings, f)),
        })
    return {"fields": fields, "locked": {"allow_live": settings.allow_live},
            "config_hash": config_hash(path), "error": None}


def _unit(f: Field) -> str:
    if not f.unit:
        return ""
    return f.unit if f.unit.startswith("%") else " " + f.unit


def _coerce(f: Field, raw: Any) -> Any:
    """Convert a submitted value to the file's units, or raise ValueError(message)."""
    if f.kind == "bool":
        if not isinstance(raw, bool):
            raise ValueError("Choose on or off.")
        return raw
    if f.kind == "choice":
        if raw not in f.choices:
            raise ValueError("Choose one of: " + ", ".join(f.choices) + ".")
        return raw
    if f.kind == "symbols":
        items = raw if isinstance(raw, list) else re.split(r"[,\s]+", str(raw))
        items = [str(i).strip().upper() for i in items if str(i).strip()]
        if not items:
            raise ValueError("List at least one currency pair.")
        if len(items) > 12:
            raise ValueError("At most 12 pairs.")
        if len(set(items)) != len(items):
            raise ValueError("Each pair can only be listed once.")
        for s in items:
            if not SYMBOL_RE.match(s):
                raise ValueError(f"'{s}' does not look like a pair name (letters and digits only).")
        return items
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("Enter a number.")
    try:
        num = float(raw)
    except ValueError:
        raise ValueError("Enter a number.") from None
    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError("Enter a number.")
    if f.min is not None and num < f.min:
        raise ValueError(f"Must be at least {f.min:g}{_unit(f)}.")
    if f.max is not None and num > f.max:
        raise ValueError(f"Must be at most {f.max:g}{_unit(f)}.")
    if f.kind == "int":
        if num != int(num):
            raise ValueError("Enter a whole number.")
        return int(num)
    return round(num / f.scale, 6)


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(round(v, 6))
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(i) for i in v) + "]"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def dump_toml(data: dict) -> str:
    lines = ["# Saved by the dashboard. Comments from earlier versions are not kept;",
             "# see config.example.toml for explanations of every setting.", ""]
    for name, section in data.items():
        if not isinstance(section, dict):
            raise TypeError("top-level values are not supported")
        lines.append(f"[{name}]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in section.items()]
        lines.append("")
    return "\n".join(lines)


def apply(path: str | Path, values: dict[str, Any]) -> dict:
    """Validate and save. Returns {"ok": bool, "errors": {key: message}, ...}."""
    path = Path(path)
    if not path.exists():
        return {"ok": False, "errors": {"_general": "There is no config.toml yet. "
                                                    "Run setup.bat (the setup wizard) first."}}
    if not isinstance(values, dict) or not values:
        return {"ok": False, "errors": {"_general": "Nothing to save."}}
    errors: dict[str, str] = {}
    updates: dict[str, Any] = {}
    for key, raw in values.items():
        f = BY_KEY.get(key)
        if f is None:
            errors[str(key)] = "This setting cannot be changed from the dashboard."
            continue
        try:
            updates[key] = _coerce(f, raw)
        except ValueError as exc:
            errors[key] = str(exc)
    if errors:
        return {"ok": False, "errors": errors}

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {"ok": False, "errors": {"_general": f"Could not read config.toml: {exc}"}}
    for key, value in updates.items():
        f = BY_KEY[key]
        data.setdefault(f.section, {})[f.name] = value

    candidate = path.with_name(path.name + ".new")
    try:
        candidate.write_text(dump_toml(data), encoding="utf-8")
        try:
            load_settings(candidate)
        except ConfigError as exc:
            return {"ok": False, "errors": {"_general": str(exc)}}
        bak = path.with_name(path.name + ".bak")
        bak.write_bytes(path.read_bytes())
        os.replace(candidate, path)
    except OSError as exc:
        return {"ok": False, "errors": {"_general": f"Could not save: {exc}"}}
    finally:
        candidate.unlink(missing_ok=True)
    return {"ok": True, "errors": {}, "config_hash": config_hash(path),
            "restart_needed": True}
