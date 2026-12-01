"""Fetches daily bars from Alpaca, keeps only completed sessions, and caches results on disk."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.requests import GetCalendarRequest

from .config import ROOT

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
CACHE_DIR = ROOT / "cache"
SIP_DELAY = timedelta(minutes=16)  # free plan: SIP data must be at least 15 minutes old


def last_completed_session(trading_client, now: datetime | None = None) -> date:
    """Date of the most recent trading session whose daily bar is final (closed + SIP delay)."""
    now = now or datetime.now(timezone.utc)
    cal = trading_client.get_calendar(GetCalendarRequest(start=now.date() - timedelta(days=10), end=now.date()))
    for day in reversed(cal):
        close = day.close if day.close.tzinfo else day.close.replace(tzinfo=NY)
        if close + SIP_DELAY <= now:
            return day.date
    raise RuntimeError("no completed trading session found in the last 10 days")


def fetch_daily_bars(data_client, symbols: list[str], start: date, end_session: date, cfg: dict) -> dict[str, pd.DataFrame]:
    """Returns {symbol: DataFrame[open, high, low, close, volume, ...]} indexed by session date."""
    d = cfg["data"]
    # Request through the end of `end_session`, but never closer to "now" than the SIP delay.
    end = min(datetime.combine(end_session + timedelta(days=1), datetime.min.time(), NY),
              datetime.now(timezone.utc) - SIP_DELAY)
    out: dict[str, pd.DataFrame] = {}
    batch = int(d.get("batch_size", 200))
    for i in range(0, len(symbols), batch):
        chunk = symbols[i : i + batch]
        req = StockBarsRequest(
            symbol_or_symbols=chunk, timeframe=TimeFrame.Day,
            start=datetime.combine(start, datetime.min.time(), NY), end=end,
            adjustment=Adjustment.ALL, feed=DataFeed(d.get("feed", "sip")),
        )
        df = data_client.get_stock_bars(req).df
        if not df.empty:
            for sym, g in df.groupby(level="symbol"):
                out[sym] = to_session_index(g.droplevel("symbol"), end_session)
        log.info("bars: %d/%d symbols requested", min(i + batch, len(symbols)), len(symbols))
    return out


def to_session_index(bars: pd.DataFrame, end_session: date) -> pd.DataFrame:
    """Index bars by New York session date and drop anything after the last completed session."""
    bars = bars.copy()
    bars.index = pd.DatetimeIndex(bars.index).tz_convert(NY).date
    bars.index.name = "date"
    return bars[bars.index <= end_session].sort_index()


def load_history(trading_client, data_client, symbols: list[str], cfg: dict, refresh: bool = False,
                 use_cache: bool = True):
    """Two-pass fetch: a few recent days for everyone (price pre-filter), then full history for survivors.

    Returns (bars_by_symbol, session_date). With use_cache, full history is cached per session date.
    """
    session = last_completed_session(trading_client)
    cache_file = CACHE_DIR / f"bars_{session.isoformat()}.parquet"
    if use_cache and cache_file.exists() and not refresh:
        log.info("using cached bars %s", cache_file.name)
        df = pd.read_parquet(cache_file)
        return {s: g.droplevel("symbol") for s, g in df.groupby(level="symbol")}, session

    s = cfg["screen"]
    log.info("pass 1: recent bars for %d symbols (price filter)", len(symbols))
    recent = fetch_daily_bars(data_client, symbols, session - timedelta(days=10), session, cfg)
    survivors = sorted(
        sym for sym, b in recent.items()
        if len(b) and b.index[-1] == session and s["min_price"] <= b["close"].iloc[-1] <= s["max_price"]
    )
    log.info("pass 1: %d symbols priced $%g-$%g on %s", len(survivors), s["min_price"], s["max_price"], session)

    log.info("pass 2: full history for %d symbols", len(survivors))
    start = session - timedelta(days=int(cfg["data"]["history_days"]))
    bars = fetch_daily_bars(data_client, survivors, start, session, cfg)

    if use_cache and bars:
        CACHE_DIR.mkdir(exist_ok=True)
        pd.concat(bars, names=["symbol", "date"]).to_parquet(cache_file)
    return bars, session
