import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tb.doctor import render, run_checks


def fake_mt5(trade_allowed=True, symbols=("EURUSD",), init=True, logged_in=True):
    m = MagicMock()
    m.initialize.return_value = init
    m.last_error.return_value = (-10005, "IPC timeout")
    m.ACCOUNT_TRADE_MODE_DEMO = 0
    m.account_info.return_value = (SimpleNamespace(equity=1000.0, balance=1000.0, currency="USD",
                                                   trade_mode=0) if logged_in else None)
    m.terminal_info.return_value = SimpleNamespace(connected=True, trade_allowed=trade_allowed)
    known = set(symbols)

    def sinfo(s):
        if s not in known:
            return None
        return SimpleNamespace(visible=True, trade_tick_size=1e-5, trade_tick_value=1.0, volume_min=0.01,
                               volume_step=0.01, volume_max=100, digits=5)
    m.symbol_info.side_effect = sinfo
    m.symbols_get.return_value = [SimpleNamespace(name="EURUSD.m")]
    m.copy_rates_from_pos.side_effect = lambda s, tf, a, n: [
        {"time": 1_700_000_000 + 14400 * i, "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.1}
        for i in range(n)]
    m.symbol_info_tick.return_value = SimpleNamespace(bid=1.1, ask=1.10012, time=1_700_000_000)
    return m


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text()
    p = tmp_path / "config.toml"
    p.write_text(text.replace('symbols = ["EURUSD", "USDJPY", "AUDUSD"]', 'symbols = ["EURUSD"]')
                 if 'symbols = ["EURUSD", "USDJPY", "AUDUSD"]' in text else text)
    return str(p)


def test_missing_config(tmp_path):
    out = run_checks(str(tmp_path / "nope.toml"))
    assert not out[-1].ok and "setup.bat" in out[-1].fix


def test_all_good(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5())
    out = run_checks(cfg)
    assert all(c.ok for c in out), render(out)


def test_algo_trading_off_is_explained(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5(trade_allowed=False))
    bad = [c for c in run_checks(cfg) if not c.ok]
    assert len(bad) == 1 and "Algo Trading" in bad[0].fix


def test_terminal_not_open(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5(init=False))
    bad = [c for c in run_checks(cfg) if not c.ok]
    assert "Open the MetaTrader 5 program" in bad[-1].fix


def test_wrong_pair_name_suggests_broker_spelling(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5(symbols=()))
    bad = [c for c in run_checks(cfg) if not c.ok]
    assert any("EURUSD.m" in c.fix for c in bad)
