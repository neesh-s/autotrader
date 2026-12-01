import copy
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

from autotrader.broker import OrderInfo
from autotrader.config import load_config
from autotrader.live import Trader
from autotrader.state import State

CFG = copy.deepcopy(load_config())
CFG["strategy"].update(max_positions=10, floor_step_pct=5.0, limit_buffer_pct=3.0,
                       reset_months=6, reset_clears_sold=False)
D0 = date(2026, 1, 5)  # a Monday


@dataclass
class Cand:
    symbol: str
    close: float


class FakeBroker:
    """In-memory broker. Weekdays are trading days. Tests set order fills by hand."""

    def __init__(self, equity=100_000.0, cash=100_000.0):
        self.equity, self.cash = equity, cash
        self.orders: dict[str, dict] = {}
        self.close_px: dict[str, float] = {}
        self.n = 0

    def _new(self, **kw):
        self.n += 1
        oid = f"o{self.n}"
        self.orders[oid] = dict(status="new", filled_qty=0, avg=None, replaced_by=None, **kw)
        return oid

    def fill(self, oid, qty=None, price=None, status="filled"):
        o = self.orders[oid]
        o.update(status=status, filled_qty=o["qty"] if qty is None else qty,
                 avg=price if price is not None else o.get("limit") or o.get("stop"))

    def open(self, kind=None, symbol=None):
        return {k: o for k, o in self.orders.items() if o["status"] in ("new", "partially_filled")
                and (kind is None or o["kind"] == kind) and (symbol is None or o["symbol"] == symbol)}

    # broker API
    def account(self): return self.equity, self.cash
    def is_open(self): return False
    def trading_day_on_or_after(self, d):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d
    def next_trading_day(self, d): return self.trading_day_on_or_after(d + timedelta(days=1))
    def closes(self, symbols, session): return {s: self.close_px[s] for s in symbols if s in self.close_px}
    def get_order(self, oid):
        o = self.orders[oid]
        return OrderInfo(oid, o["status"], o["filled_qty"], o["avg"], o["replaced_by"])
    def buy_limit(self, symbol, qty, limit): return self._new(kind="buy", symbol=symbol, qty=qty, limit=limit)
    def sell_stop(self, symbol, qty, stop): return self._new(kind="stop", symbol=symbol, qty=qty, stop=stop)
    def sell_market(self, symbol, qty): return self._new(kind="market", symbol=symbol, qty=qty)
    def replace_stop(self, oid, stop):
        old = self.orders[oid]
        new = self._new(kind="stop", symbol=old["symbol"], qty=old["qty"], stop=stop)
        old.update(status="replaced", replaced_by=new)
        return new
    def cancel(self, oid, wait=0):
        o = self.orders[oid]
        if o["status"] in ("new", "partially_filled"):
            o["status"] = "canceled"
        return self.get_order(oid)


def make(cands=(), state=None, day=D0, cfg=CFG):
    b = FakeBroker()
    clock = {"today": day}
    t = Trader(cfg, b, state or State(), lambda s: list(cands), save=False, today=lambda: clock["today"])
    return t, b, clock


def test_evening_places_ranked_limit_buys_sized_by_slot():
    cands = [Cand("AAA", 50.0), Cand("BBB", 20.0)]
    t, b, _ = make(cands)
    placed = t.evening(D0)
    assert [(p["symbol"], p["shares"], p["limit"]) for p in placed] == [("AAA", 194, 51.5), ("BBB", 485, 20.6)]
    assert set(t.state.pending) == {"AAA", "BBB"}
    assert t.state.started == "2026-01-05" and t.state.next_reset == "2026-07-06"  # Jul 5 2026 is a Sunday


def test_fill_places_stop_at_entry_minus_5pct():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    oid = t.state.pending["AAA"].order_id
    b.fill(oid, price=50.40)
    t.sync()
    h = t.state.holdings["AAA"]
    assert (h.shares, h.entry_price, h.stop) == (194, 50.40, 47.88)
    stop = b.orders[h.stop_order_id]
    assert (stop["kind"], stop["qty"], stop["stop"]) == ("stop", 194, 47.88)
    assert not t.state.pending


def test_partial_fill_cancels_rest_and_holds_filled_shares():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    oid = t.state.pending["AAA"].order_id
    b.fill(oid, qty=60, price=51.0, status="partially_filled")
    t.sync()
    assert b.orders[oid]["status"] == "canceled"
    assert t.state.holdings["AAA"].shares == 60
    assert b.orders[t.state.holdings["AAA"].stop_order_id]["qty"] == 60


def test_unfilled_buy_expires_and_can_retry_next_evening():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    first = t.state.pending["AAA"].order_id
    b.orders[first]["status"] = "expired"
    placed = t.evening(D0 + timedelta(days=1))
    assert [p["symbol"] for p in placed] == ["AAA"]
    assert t.state.pending["AAA"].order_id != first
    assert "AAA" not in t.state.sold


def test_floors_raise_stop_and_never_lower():
    t, b, clock = make([Cand("AAA", 50.0)])
    t.evening(D0)
    b.fill(t.state.pending["AAA"].order_id, price=50.0)
    t.sync()
    t.screen_fn = lambda s: []
    b.close_px["AAA"] = 55.2          # +10.4% -> floor 2 (55.00), stop one floor below = 52.50
    t.evening(D0 + timedelta(days=1))
    h = t.state.holdings["AAA"]
    assert (h.floor_k, h.stop) == (2, 52.5)
    assert b.orders[h.stop_order_id]["stop"] == 52.5
    b.close_px["AAA"] = 53.0          # pullback: floor stays, stop stays
    t.evening(D0 + timedelta(days=2))
    assert (h.floor_k, h.stop) == (2, 52.5)


def test_stop_out_is_recorded_and_never_rebought():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    b.fill(t.state.pending["AAA"].order_id, price=50.0)
    t.sync()
    b.fill(t.state.holdings["AAA"].stop_order_id, price=47.5)
    t.sync()
    assert "AAA" not in t.state.holdings and "AAA" in t.state.sold
    assert t.state.history[-1]["reason"] == "stop" and t.state.history[-1]["pnl"] == -2.5 * 194
    assert t.evening(D0 + timedelta(days=1)) == []   # still a candidate, but sold before


def test_expired_stop_is_replaced():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    b.fill(t.state.pending["AAA"].order_id, price=50.0)
    t.sync()
    old = t.state.holdings["AAA"].stop_order_id
    b.orders[old]["status"] = "expired"
    t.sync()
    new = t.state.holdings["AAA"].stop_order_id
    assert new != old and b.orders[new]["status"] == "new" and b.orders[new]["stop"] == 47.5


def test_slots_full_means_no_buys():
    cands = [Cand(f"S{i}", 20.0) for i in range(12)]
    t, b, _ = make(cands)
    placed = t.evening(D0)
    assert len(placed) == 10
    for p in list(t.state.pending.values()):
        b.fill(p.order_id, price=20.0)
    t.sync()
    assert len(t.state.holdings) == 10
    assert t.evening(D0 + timedelta(days=1)) == []


def test_reset_sells_everything_at_open_and_skips_buys():
    t, b, clock = make([Cand("AAA", 50.0)])
    t.evening(D0)
    b.fill(t.state.pending["AAA"].order_id, price=50.0)
    t.sync()
    stop_id = t.state.holdings["AAA"].stop_order_id
    t.screen_fn = lambda s: [Cand("BBB", 30.0)]
    eve = date(2026, 7, 3)            # Friday; next trading day Jul 6 is the reset day
    placed = t.evening(eve)
    assert placed == [] and not t.state.pending
    assert b.orders[stop_id]["status"] == "canceled"
    h = t.state.holdings["AAA"]
    assert h.exit_reason == "reset" and b.orders[h.exit_order_id]["kind"] == "market"
    assert t.state.next_reset == "2027-01-05"
    clock["today"] = date(2026, 7, 6)
    b.fill(h.exit_order_id, price=60.0)
    t.sync()
    assert not t.state.holdings and "AAA" in t.state.sold
    assert t.state.history[-1]["reason"] == "reset"
    assert [p["symbol"] for p in t.evening(date(2026, 7, 6))] == ["BBB"]


def test_reset_clears_sold_when_configured():
    cfg = copy.deepcopy(CFG)
    cfg["strategy"]["reset_clears_sold"] = True
    st = State(started="2026-01-05", next_reset="2026-07-06", sold=["OLD"])
    t, b, _ = make([Cand("OLD", 20.0)], state=st, cfg=cfg)
    t.evening(date(2026, 7, 3))
    assert t.state.sold == []
    assert [p["symbol"] for p in t.evening(date(2026, 7, 6))] == ["OLD"]


def test_budget_capped_by_cash():
    t, b, _ = make([Cand("AAA", 50.0), Cand("BBB", 50.0)])
    b.cash = 6_000.0
    placed = t.evening(D0)
    assert [(p["symbol"], p["shares"]) for p in placed] == [("AAA", 116)]   # 5974 reserved; 26 left < 1 share


def test_state_round_trip():
    t, b, _ = make([Cand("AAA", 50.0)])
    t.evening(D0)
    b.fill(t.state.pending["AAA"].order_id, price=50.0)
    t.sync()
    again = State.from_json(t.state.to_json())
    assert again == t.state
