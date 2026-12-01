"""Day-by-day simulation of the golden-cross + 5%-floor strategy on daily bars.

Each simulated day D:
  1. Market hours of D: resting stops are checked, then last evening's limit buys.
  2. Evening of D: floors are raised using D's close, then the screen runs on data through D
     and new limit buys are planned for D+1.

Fill model (daily bars only, no intraday data):
  - Stop:  open <= stop -> sell at open (gap down); else low <= stop -> sell at stop.
  - Limit: open <= limit -> buy at open; else low <= limit -> buy at limit; else the order expires.
  - Same-day stop: if a new position's low that day also reaches its stop, it is assumed
    stopped out that day (conservative: we can't know the intraday order).
  - Full fills only, no commissions (Alpaca is commission-free), no slippage beyond the above.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

import pandas as pd


@dataclass
class Trade:
    symbol: str
    entry_date: date
    entry_price: float
    shares: int
    exit_date: date | None = None
    exit_price: float | None = None
    exit_reason: str = ""

    @property
    def cost(self) -> float:
        return self.shares * self.entry_price

    def pnl(self, mark: float | None = None) -> float:
        px = self.exit_price if self.exit_price is not None else mark
        return self.shares * (px - self.entry_price)


@dataclass
class Position:
    trade: Trade
    floor_k: int = 0
    stop: float = 0.0


@dataclass
class Result:
    trades: list[Trade]
    equity: pd.Series                       # equity at each close
    final_marks: dict[str, float] = field(default_factory=dict)  # last close for open positions


def compute_signals(bars_by_symbol: dict[str, pd.DataFrame], screen_cfg: dict):
    """Vectorised version of screener.screen_symbol for every symbol and every day.

    Returns wide DataFrames (index = date, columns = symbol): open, low, close, signal, adv.
    signal[D, S] is True when S would pass the screen on the evening of D.
    """
    fast, slow = int(screen_cfg["fast_sma"]), int(screen_cfg["slow_sma"])
    window, vol_days = int(screen_cfg["cross_window_days"]), int(screen_cfg["volume_avg_days"])
    cols = {k: {} for k in ("open", "low", "close", "signal", "adv")}
    for sym, b in bars_by_symbol.items():
        c = b["close"]
        diff = c.rolling(fast).mean() - c.rolling(slow).mean()
        crossed = (diff.shift(1) <= 0) & (diff > 0)
        recent = crossed.astype(int).rolling(window, min_periods=1).max().astype(bool)
        dv = c * b["volume"]
        adv = dv.rolling(vol_days, min_periods=1).mean()
        mdv = dv.rolling(vol_days, min_periods=1).median()
        sig = (
            recent & (diff > 0) & diff.shift(window).notna()
            & c.between(screen_cfg["min_price"], screen_cfg["max_price"])
            & (mdv >= screen_cfg.get("min_median_dollar_volume", 0))
        )
        for k, v in (("open", b["open"]), ("low", b["low"]), ("close", c), ("signal", sig), ("adv", adv)):
            cols[k][sym] = v
    out = {k: pd.DataFrame(v).sort_index() for k, v in cols.items()}
    out["signal"] = out["signal"].fillna(False).astype(bool)
    return out


def _reset_days(days: list[date], months: int) -> set[date]:
    """First trading day on/after start + k*months, for k = 1, 2, ..."""
    if months <= 0 or not days:
        return set()
    out, k = set(), 1
    while True:
        target = (pd.Timestamp(days[0]) + pd.DateOffset(months=months * k)).date()
        nxt = next((d for d in days if d >= target), None)
        if nxt is None:
            return out
        out.add(nxt)
        k += 1


def run_backtest(frames: dict[str, pd.DataFrame], days: list[date], cfg: dict, initial_cash: float) -> Result:
    st = cfg["strategy"]
    frac, buffer, step = st["cash_fraction"], st["limit_buffer_pct"] / 100, st["floor_step_pct"] / 100
    sizing, max_pos = st.get("sizing", "fraction"), int(st.get("max_positions", 5))
    if sizing not in ("fraction", "slots"):
        raise ValueError(f"unknown sizing: {sizing}")
    o, lo, cl, sig, adv = (frames[k] for k in ("open", "low", "close", "signal", "adv"))
    reset_days = _reset_days(days, int(st.get("reset_months", 0)))
    reset_clears_sold = bool(st.get("reset_clears_sold", False))
    market_ok = frames.get("market_ok")  # optional bool Series by date; False = no new buys that evening

    cash = float(initial_cash)
    positions: dict[str, Position] = {}
    sold: set[str] = set()
    pending: list[tuple[str, int, float]] = []   # (symbol, shares, limit)
    trades: list[Trade] = []
    last_close: dict[str, float] = {}
    equity = {}

    def px(frame, d, s):
        v = frame.at[d, s] if d in frame.index and s in frame.columns else float("nan")
        return None if pd.isna(v) else float(v)

    def close_position(sym: str, d: date, price: float, reason: str):
        nonlocal cash
        pos = positions.pop(sym)
        pos.trade.exit_date, pos.trade.exit_price, pos.trade.exit_reason = d, price, reason
        cash += pos.trade.shares * price
        sold.add(sym)

    for i, d in enumerate(days):
        # ---- 0. reset day: sell every holding at the open and start fresh
        if d in reset_days:
            for sym in list(positions):
                op = px(o, d, sym)
                close_position(sym, d, op if op is not None else last_close[sym], "reset")
            if reset_clears_sold:
                sold.clear()

        # ---- 1a. market hours: resting stops on positions held coming into today
        for sym in list(positions):
            op, low = px(o, d, sym), px(lo, d, sym)
            if op is None:
                continue
            stop = positions[sym].stop
            if op <= stop:
                close_position(sym, d, op, "stop (gap down)")
            elif low <= stop:
                close_position(sym, d, stop, "stop")

        # ---- 1b. market hours: last evening's limit buys
        for sym, shares, limit in pending:
            op, low = px(o, d, sym), px(lo, d, sym)
            if op is None:
                continue
            fill = op if op <= limit else (limit if low <= limit else None)
            if fill is None:
                continue  # expired unfilled; may be re-tried tonight if still a candidate
            cash -= shares * fill
            t = Trade(sym, d, fill, shares)
            trades.append(t)
            positions[sym] = Position(t, 0, round(fill * (1 - step), 2))
            if low <= positions[sym].stop:
                close_position(sym, d, positions[sym].stop, "stop (same day)")
        pending = []

        # ---- 2a. evening: raise floors using today's close
        for sym, pos in positions.items():
            c = px(cl, d, sym)
            if c is None:
                continue
            entry = pos.trade.entry_price
            k = math.floor((c / entry - 1) / step + 1e-9)
            if k > pos.floor_k:
                pos.floor_k = k
                pos.stop = round(entry * (1 + step * (k - 1)), 2)

        for sym in set(positions) | set(last_close):
            c = px(cl, d, sym)
            if c is not None:
                last_close[sym] = c
        equity[d] = cash + sum(p.trade.shares * last_close[s] for s, p in positions.items())

        # ---- 2b. evening: screen and plan tomorrow's limit buys
        if i == len(days) - 1 or d not in sig.index or days[i + 1] in reset_days:
            continue  # no new buys the evening before a reset
        if market_ok is not None and not bool(market_ok.get(d, False)):
            continue  # market filter: SPY below its average, no new buys
        today = sig.loc[d]
        cands = [s for s in today.index[today.values] if s not in positions and s not in sold]
        cands.sort(key=lambda s: adv.at[d, s], reverse=True)
        available = cash
        open_slots = max_pos - len(positions)
        for sym in cands:
            limit = round(cl.at[d, sym] * (1 + buffer), 2)
            if sizing == "fraction":
                budget = available * frac
            else:  # equal slots: account value / max_positions, capped by unreserved cash
                if open_slots <= 0:
                    break
                budget = min(equity[d] / max_pos, available)
            shares = math.floor(budget / limit)
            if shares < 1:
                continue
            available -= shares * limit
            open_slots -= 1
            pending.append((sym, shares, limit))

    return Result(trades, pd.Series(equity, name="equity"),
                  {s: last_close[s] for s in positions})
