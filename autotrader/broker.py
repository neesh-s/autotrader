"""Thin wrapper around Alpaca so the trading logic can be tested against a fake broker."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, timedelta

from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import (GetCalendarRequest, LimitOrderRequest, MarketOrderRequest,
                                     ReplaceOrderRequest, StopOrderRequest)

from .data import fetch_daily_bars

log = logging.getLogger(__name__)

# Order states after which nothing more will fill.
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "stopped", "suspended"}


@dataclass
class OrderInfo:
    id: str
    status: str
    filled_qty: int
    filled_avg_price: float | None
    replaced_by: str | None = None


def _info(o) -> OrderInfo:
    status = getattr(o.status, "value", o.status)
    fq = int(float(o.filled_qty or 0))
    avg = float(o.filled_avg_price) if o.filled_avg_price else None
    return OrderInfo(str(o.id), str(status), fq, avg, str(o.replaced_by) if o.replaced_by else None)


class AlpacaBroker:
    def __init__(self, trading_client, data_client, cfg: dict):
        self.t, self.d, self.cfg = trading_client, data_client, cfg

    # ---- account / market info
    def account(self) -> tuple[float, float]:
        a = self.t.get_account()
        return float(a.equity), float(a.cash)

    def positions(self) -> dict[str, int]:
        return {p.symbol: int(float(p.qty)) for p in self.t.get_all_positions()}

    def is_open(self) -> bool:
        return bool(self.t.get_clock().is_open)

    def trading_day_on_or_after(self, d: date) -> date:
        cal = self.t.get_calendar(GetCalendarRequest(start=d, end=d + timedelta(days=14)))
        return cal[0].date

    def next_trading_day(self, d: date) -> date:
        return self.trading_day_on_or_after(d + timedelta(days=1))

    def closes(self, symbols: list[str], session: date) -> dict[str, float]:
        if not symbols:
            return {}
        bars = fetch_daily_bars(self.d, symbols, session - timedelta(days=10), session, self.cfg)
        return {s: float(b.loc[session, "close"]) for s, b in bars.items() if session in b.index}

    # ---- orders
    def get_order(self, order_id: str) -> OrderInfo:
        return _info(self.t.get_order_by_id(order_id))

    def buy_limit(self, symbol: str, qty: int, limit: float) -> str:
        o = self.t.submit_order(LimitOrderRequest(symbol=symbol, qty=qty, side=OrderSide.BUY,
                                                  time_in_force=TimeInForce.DAY, limit_price=limit))
        return str(o.id)

    def sell_stop(self, symbol: str, qty: int, stop: float) -> str:
        o = self.t.submit_order(StopOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL,
                                                 time_in_force=TimeInForce.GTC, stop_price=stop))
        return str(o.id)

    def sell_market(self, symbol: str, qty: int) -> str:
        o = self.t.submit_order(MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL,
                                                   time_in_force=TimeInForce.DAY))
        return str(o.id)

    def replace_stop(self, order_id: str, stop: float) -> str:
        return str(self.t.replace_order_by_id(order_id, ReplaceOrderRequest(stop_price=stop)).id)

    def cancel(self, order_id: str, wait: float = 15.0) -> OrderInfo:
        """Cancel and wait until the order is final. The result may show it filled first."""
        try:
            self.t.cancel_order_by_id(order_id)
        except Exception as e:  # already final, e.g. filled a moment ago
            log.warning("cancel %s: %s", order_id, e)
        deadline = time.monotonic() + wait
        while True:
            info = self.get_order(order_id)
            if info.status in TERMINAL or time.monotonic() > deadline:
                return info
            time.sleep(0.5)


class DryRunBroker:
    """Reads from the real broker but only logs what it would submit."""

    def __init__(self, real: AlpacaBroker):
        self.real, self._n = real, 0
        self.actions: list[str] = []

    def __getattr__(self, name):  # read-only calls pass through
        return getattr(self.real, name)

    def _fake(self, msg: str) -> str:
        self._n += 1
        self.actions.append(msg)
        log.info("[dry run] %s", msg)
        return f"dry-{self._n}"

    def buy_limit(self, symbol, qty, limit):
        return self._fake(f"BUY {qty} {symbol} limit {limit:.2f} (day)")

    def sell_stop(self, symbol, qty, stop):
        return self._fake(f"SELL {qty} {symbol} stop {stop:.2f} (GTC)")

    def sell_market(self, symbol, qty):
        return self._fake(f"SELL {qty} {symbol} market at next open (reset)")

    def replace_stop(self, order_id, stop):
        return self._fake(f"RAISE stop {order_id} -> {stop:.2f}")

    def cancel(self, order_id, wait=15.0):
        self._fake(f"CANCEL {order_id}")
        return OrderInfo(order_id, "canceled", 0, None)
