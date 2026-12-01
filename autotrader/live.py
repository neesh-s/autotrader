"""Live (paper) trading logic. Mirrors autotrader/backtest.py:

  sync()      every minute in market hours: record buy fills (cancel the rest of a partial fill),
              put a GTC stop on every new holding, record stop-outs and reset sells.
  evening()   once per session, after the close + SIP delay:
                1. raise floors from today's close (stop = one floor below; never lowered)
                2. if tomorrow is a reset day: cancel stops, sell everything at the open, no buys
                3. otherwise screen and place limit buys (close * 1.03, day) for open slots
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime

import pandas as pd

from .broker import TERMINAL
from .data import NY
from .state import Holding, PendingBuy, State, save_state

log = logging.getLogger(__name__)
STOP_REFRESH_DAYS = 80   # GTC orders expire after 90 days; re-create stops before that


class Trader:
    def __init__(self, cfg: dict, broker, state: State, screen_fn, save: bool = True, today=None):
        st = cfg["strategy"]
        self.step = st["floor_step_pct"] / 100
        self.buffer = st["limit_buffer_pct"] / 100
        self.max_pos = int(st["max_positions"])
        self.reset_months = int(st.get("reset_months", 0))
        self.reset_clears_sold = bool(st.get("reset_clears_sold", False))
        self.broker, self.state, self.screen_fn = broker, state, screen_fn
        self.save_enabled = save
        self.today = today or (lambda: datetime.now(NY).date())

    def save(self):
        if self.save_enabled:
            save_state(self.state)

    # ------------------------------------------------------------------ sync
    def sync(self) -> None:
        self._sync_pending()
        self._sync_holdings()
        self.save()

    def _sync_pending(self):
        for sym, p in list(self.state.pending.items()):
            o = self.broker.get_order(p.order_id)
            if o.status == "partially_filled" and not p.canceling:
                log.info("%s: partial fill %d/%d, canceling the rest", sym, o.filled_qty, p.shares)
                p.canceling = True
                o = self.broker.cancel(p.order_id)
            if o.status == "filled" or (o.status in TERMINAL and o.filled_qty > 0):
                del self.state.pending[sym]
                self._open_holding(sym, o.filled_qty, o.filled_avg_price)
            elif o.status in TERMINAL:
                log.info("%s: buy %s without a fill (may retry tonight)", sym, o.status)
                del self.state.pending[sym]

    def _open_holding(self, sym: str, shares: int, price: float):
        h = Holding(sym, shares, price, self.today().isoformat(), 0, round(price * (1 - self.step), 2))
        self.state.holdings[sym] = h
        log.info("%s: bought %d @ %.2f, stop %.2f", sym, shares, price, h.stop)
        self._place_stop(h)

    def _place_stop(self, h: Holding):
        try:
            h.stop_order_id = self.broker.sell_stop(h.symbol, h.shares, h.stop)
            h.stop_placed = self.today().isoformat()
        except Exception as e:
            h.stop_order_id = None
            log.error("%s: could not place stop %.2f (will retry): %s", h.symbol, h.stop, e)

    def _sync_holdings(self):
        for sym, h in list(self.state.holdings.items()):
            if h.exit_reason == "reset":               # reset sell in flight
                o = self.broker.get_order(h.exit_order_id) if h.exit_order_id else None
                if o and o.status == "filled":
                    self._close(h, o.filled_avg_price, "reset")
                elif o is None or o.status in TERMINAL:
                    log.error("%s: reset sell %s, resubmitting", sym, o.status if o else "missing")
                    h.exit_order_id = self._try(lambda: self.broker.sell_market(sym, h.shares), sym)
                continue
            if not h.stop_order_id:
                self._place_stop(h)
                continue
            o = self.broker.get_order(h.stop_order_id)
            if o.status == "replaced" and o.replaced_by:
                h.stop_order_id = o.replaced_by
                o = self.broker.get_order(h.stop_order_id)
            if o.status == "filled":
                self._close(h, o.filled_avg_price, "stop")
            elif o.status in TERMINAL:
                log.warning("%s: stop order %s, placing a new one at %.2f", sym, o.status, h.stop)
                self._place_stop(h)

    def _close(self, h: Holding, price: float, reason: str):
        del self.state.holdings[h.symbol]
        if not (reason == "reset" and self.reset_clears_sold):
            self.state.sold.append(h.symbol)
        pnl = (price - h.entry_price) * h.shares
        self.state.history.append({
            "symbol": h.symbol, "entry_date": h.entry_date, "entry": h.entry_price, "shares": h.shares,
            "exit_date": self.today().isoformat(), "exit": price, "reason": reason, "pnl": round(pnl, 2),
        })
        log.info("%s: sold %d @ %.2f (%s), P/L %+.2f", h.symbol, h.shares, price, reason, pnl)

    def _try(self, fn, sym):
        try:
            return fn()
        except Exception as e:
            log.error("%s: order failed: %s", sym, e)
            return None

    # ------------------------------------------------------------------ evening
    def evening(self, session: date) -> list[dict]:
        """Run once after `session` closes. Returns the buy orders placed."""
        s = self.state
        # Day orders should already be expired; make sure nothing from today is still working.
        for p in list(s.pending.values()):
            if not p.canceling:
                self.broker.cancel(p.order_id)
        self.sync()

        if s.started is None:
            s.started = session.isoformat()
            s.next_reset = self._reset_after(session, 1)

        self._raise_floors(session)
        self._refresh_old_stops(session)

        tomorrow = self.broker.next_trading_day(session)
        if s.next_reset and tomorrow >= date.fromisoformat(s.next_reset):
            self._reset(session)
            s.last_evening = session.isoformat()
            self.save()
            return []

        orders = self._plan_buys(session)
        s.last_evening = session.isoformat()
        self.save()
        return orders

    def _reset_after(self, session: date, k: int) -> str | None:
        if self.reset_months <= 0:
            return None
        start = date.fromisoformat(self.state.started)
        target = (pd.Timestamp(start) + pd.DateOffset(months=self.reset_months * k)).date()
        return self.broker.trading_day_on_or_after(target).isoformat()

    def _raise_floors(self, session: date):
        hs = [h for h in self.state.holdings.values() if h.exit_reason != "reset"]
        closes = self.broker.closes([h.symbol for h in hs], session)
        for h in hs:
            c = closes.get(h.symbol)
            if c is None:
                log.warning("%s: no close for %s, floor unchanged", h.symbol, session)
                continue
            k = math.floor((c / h.entry_price - 1) / self.step + 1e-9)
            if k <= h.floor_k:
                continue
            new_stop = round(h.entry_price * (1 + self.step * (k - 1)), 2)
            log.info("%s: close %.2f, floor %d -> %d, stop %.2f -> %.2f", h.symbol, c, h.floor_k, k, h.stop, new_stop)
            h.floor_k, h.stop = k, new_stop
            if h.stop_order_id:
                try:
                    h.stop_order_id = self.broker.replace_stop(h.stop_order_id, new_stop)
                    h.stop_placed = self.today().isoformat()
                except Exception as e:
                    log.warning("%s: replace failed (%s); canceling and re-placing", h.symbol, e)
                    self._cancel_and_replace_stop(h)
            else:
                self._place_stop(h)

    def _refresh_old_stops(self, session: date):
        for h in list(self.state.holdings.values()):
            if h.stop_order_id and h.stop_placed and h.exit_reason != "reset":
                if (session - date.fromisoformat(h.stop_placed)).days >= STOP_REFRESH_DAYS:
                    log.info("%s: stop is %d+ days old, re-creating it", h.symbol, STOP_REFRESH_DAYS)
                    self._cancel_and_replace_stop(h)

    def _cancel_and_replace_stop(self, h: Holding):
        o = self.broker.cancel(h.stop_order_id)
        if o.status == "filled":
            self._close(h, o.filled_avg_price, "stop")
        else:
            self._place_stop(h)

    def _reset(self, session: date):
        s = self.state
        log.info("RESET: next session is a reset day, selling all %d holdings at the open", len(s.holdings))
        for h in list(s.holdings.values()):
            if h.exit_reason == "reset":
                continue
            if h.stop_order_id:
                o = self.broker.cancel(h.stop_order_id)
                if o.status == "filled":
                    self._close(h, o.filled_avg_price, "stop")
                    continue
            h.stop_order_id, h.exit_reason = None, "reset"
            h.exit_order_id = self._try(lambda: self.broker.sell_market(h.symbol, h.shares), h.symbol)
        if self.reset_clears_sold:
            s.sold.clear()
        k = 1
        while s.next_reset and date.fromisoformat(s.next_reset) <= self.broker.next_trading_day(session):
            k += 1
            s.next_reset = self._reset_after(session, k)

    def _plan_buys(self, session: date) -> list[dict]:
        s = self.state
        open_slots = self.max_pos - len(s.holdings) - len(s.pending)
        if open_slots <= 0:
            log.info("all %d slots full, no buys", self.max_pos)
            return []
        sold = set(s.sold)
        cands = [c for c in self.screen_fn(session)
                 if c.symbol not in s.holdings and c.symbol not in s.pending and c.symbol not in sold]
        equity, cash = self.broker.account()
        available = cash - sum(p.shares * p.limit for p in s.pending.values())
        placed = []
        for c in cands:
            if open_slots <= 0:
                break
            limit = round(c.close * (1 + self.buffer), 2)
            shares = math.floor(min(equity / self.max_pos, available) / limit)
            if shares < 1:
                continue
            oid = self._try(lambda: self.broker.buy_limit(c.symbol, shares, limit), c.symbol)
            if oid is None:
                continue
            s.pending[c.symbol] = PendingBuy(c.symbol, oid, shares, limit, session.isoformat())
            available -= shares * limit
            open_slots -= 1
            placed.append({"symbol": c.symbol, "shares": shares, "limit": limit, "close": c.close})
            log.info("%s: limit buy %d @ %.2f (close %.2f)", c.symbol, shares, limit, c.close)
        if not placed:
            log.info("no buys tonight (%d candidates after filters)", len(cands))
        return placed
