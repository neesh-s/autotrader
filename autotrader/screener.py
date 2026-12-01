"""Golden-cross screener. Pure functions: bars in, candidates out (no network calls)."""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date

import pandas as pd


@dataclass
class Candidate:
    symbol: str
    close: float
    sma_fast: float
    sma_slow: float
    cross_date: date
    bars_since_cross: int      # 0 = crossed on the latest session
    avg_dollar_volume: float   # N-day average of close * volume

    def as_dict(self) -> dict:
        return asdict(self)


def find_golden_cross(close: pd.Series, fast: int, slow: int, window: int) -> int | None:
    """Return how many bars ago the fast SMA crossed above the slow SMA (0 = latest bar),
    if that happened within the last `window` bars AND fast is still above slow now. Else None.

    A cross on bar d means: (fast - slow) <= 0 on bar d-1 and > 0 on bar d.
    """
    if len(close) < slow + window:  # need a valid slow SMA on the bar before the window
        return None
    diff = (close.rolling(fast).mean() - close.rolling(slow).mean()).iloc[-(window + 1):]
    if diff.isna().any() or diff.iloc[-1] <= 0:
        return None
    for bars_ago in range(window):          # most recent cross first
        today, prev = diff.iloc[-1 - bars_ago], diff.iloc[-2 - bars_ago]
        if prev <= 0 < today:
            return bars_ago
    return None


def screen_symbol(symbol: str, bars: pd.DataFrame, cfg: dict) -> Candidate | None:
    close = bars["close"]
    if close.empty:
        return None
    last = float(close.iloc[-1])
    if not cfg["min_price"] <= last <= cfg["max_price"]:
        return None
    fast, slow, window = int(cfg["fast_sma"]), int(cfg["slow_sma"]), int(cfg["cross_window_days"])
    bars_ago = find_golden_cross(close, fast, slow, window)
    if bars_ago is None:
        return None
    dollar_vol = (close * bars["volume"]).tail(int(cfg["volume_avg_days"]))
    adv = float(dollar_vol.mean())
    if float(dollar_vol.median()) < cfg.get("min_median_dollar_volume", 0):
        return None
    return Candidate(
        symbol=symbol, close=last,
        sma_fast=float(close.tail(fast).mean()), sma_slow=float(close.tail(slow).mean()),
        cross_date=bars.index[-1 - bars_ago], bars_since_cross=bars_ago, avg_dollar_volume=adv,
    )


def screen(bars_by_symbol: dict[str, pd.DataFrame], cfg: dict) -> list[Candidate]:
    """Screen every symbol and rank by average dollar volume, biggest first."""
    hits = [c for s, b in bars_by_symbol.items() if (c := screen_symbol(s, b, cfg))]
    return sorted(hits, key=lambda c: c.avg_dollar_volume, reverse=True)
