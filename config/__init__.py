"""Static configuration helpers (no third-party settings dependency)."""

from __future__ import annotations

from pathlib import Path

import yaml

from engine.risk_gate import PairSpec

DEFAULT_PAIRS_FILE = Path(__file__).with_name("pairs.yaml")


def load_pairs(path: str | Path | None = None) -> dict[str, PairSpec]:
    """Parse pairs.yaml into PairSpec objects. Raises ValueError on anything malformed."""
    path = Path(path) if path else DEFAULT_PAIRS_FILE
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = data.get("defaults") or {}
    raw_pairs = data.get("pairs") or {}
    if not raw_pairs:
        raise ValueError(f"{path}: no pairs defined")

    out: dict[str, PairSpec] = {}
    for instrument, cfg in raw_pairs.items():
        cfg = {**defaults, **(cfg or {})}
        if "_" not in instrument or len(instrument.split("_")) != 2:
            raise ValueError(f"{path}: bad instrument name {instrument!r} (expected like EUR_USD)")
        missing = [k for k in ("pip_size", "max_spread_pips", "price_precision") if k not in cfg]
        if missing:
            raise ValueError(f"{path}: {instrument} missing {missing}")
        spec = PairSpec(
            instrument=instrument,
            pip_size=float(cfg["pip_size"]),
            max_spread_pips=float(cfg["max_spread_pips"]),
            price_precision=int(cfg["price_precision"]),
            session_start_utc=int(cfg.get("session_start_utc", 7)),
            session_end_utc=int(cfg.get("session_end_utc", 20)),
        )
        if spec.pip_size <= 0 or spec.max_spread_pips <= 0:
            raise ValueError(f"{path}: {instrument} pip_size and max_spread_pips must be > 0")
        if not (0 <= spec.session_start_utc < spec.session_end_utc <= 24):
            raise ValueError(f"{path}: {instrument} invalid session window")
        out[instrument] = spec
    return out
