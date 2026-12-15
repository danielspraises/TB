from tb.broker.sim import SimBroker
from tb.models import Side
from tests.helpers import random_walk


def test_stop_hit_books_loss_and_updates_balance():
    df = random_walk(300)
    b = SimBroker({"EURUSD": df}, start_bars=200)
    pos = b.send_market_order("EURUSD", Side.LONG, 0.1, stop=0.5)  # stop far below: should not hit
    assert b.advance() and len(b.positions()) == 1
    b._positions[0].stop = 99.0  # now certainly above the next bar's low
    b.advance()
    assert b.positions() == [] and len(b.closed_trades) == 1
    assert b.balance < 10_000 and b.account().simulated


def test_equity_includes_floating_profit():
    df = random_walk(300)
    b = SimBroker({"EURUSD": df}, start_bars=200)
    b.send_market_order("EURUSD", Side.LONG, 1.0, stop=0.1)
    assert b.account().equity != b.account().balance


def test_stops_advancing_at_end():
    b = SimBroker({"EURUSD": random_walk(205)}, start_bars=200)
    assert [b.advance() for _ in range(7)].count(True) == 5
