from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pandas as pd
import pytest

from autotrader import data as data_mod
from autotrader.config import load_config
from autotrader.screener import find_golden_cross, screen, screen_symbol
from autotrader.universe import is_eligible, name_filter

CFG = load_config()
# Pin values the tests rely on, independent of config.toml tuning.
S = dict(CFG["screen"], min_price=10.0, max_price=100.0, fast_sma=50, slow_sma=200,
         cross_window_days=3, volume_avg_days=20, min_median_dollar_volume=0)


def bars_from(closes, volume=1_000_000):
    idx = pd.bdate_range("2025-01-01", periods=len(closes)).date
    return pd.DataFrame({"close": closes, "volume": volume}, index=idx)


def flat_then_up(rise_bars, flat=250, price=50.0):
    """Flat prices make SMA50 == SMA200 exactly; the first up bar is a golden cross."""
    return [price] * flat + [price * (1 + 0.01 * (i + 1)) for i in range(rise_bars)]


# ---- cross detection ---------------------------------------------------------

@pytest.mark.parametrize("rise_bars,expected", [(1, 0), (2, 1), (3, 2), (4, None), (10, None)])
def test_cross_window_boundaries(rise_bars, expected):
    close = pd.Series(flat_then_up(rise_bars))
    assert find_golden_cross(close, 50, 200, 3) == expected


def test_cross_that_reversed_is_rejected():
    closes = flat_then_up(1) + [40.0]  # crossed up, then fast drops back below slow
    assert find_golden_cross(pd.Series(closes), 50, 200, 3) is None


def test_no_cross_when_already_above():
    closes = [50 + i * 0.1 for i in range(260)]  # fast above slow the whole time
    assert find_golden_cross(pd.Series(closes), 50, 200, 3) is None


def test_not_enough_history():
    assert find_golden_cross(pd.Series(flat_then_up(1, flat=150)), 50, 200, 3) is None


# ---- full symbol screen ------------------------------------------------------

def test_screen_symbol_reports_cross_date_and_volume():
    b = bars_from(flat_then_up(2))
    c = screen_symbol("ABC", b, S)
    assert c.bars_since_cross == 1
    assert c.cross_date == b.index[-2]
    assert c.avg_dollar_volume == pytest.approx((b["close"] * b["volume"]).tail(20).mean())


@pytest.mark.parametrize("price", [5.0, 150.0])
def test_price_range(price):
    assert screen_symbol("X", bars_from(flat_then_up(1, price=price)), S) is None


def test_ranking_by_dollar_volume():
    bars = {
        "LOW": bars_from(flat_then_up(1), volume=1_000),
        "HIGH": bars_from(flat_then_up(1), volume=9_000_000),
        "MID": bars_from(flat_then_up(1, price=90), volume=100_000),
        "NONE": bars_from([50.0] * 260),
    }
    assert [c.symbol for c in screen(bars, S)] == ["HIGH", "MID", "LOW"]


# ---- universe filter ---------------------------------------------------------

@pytest.mark.parametrize("symbol,name,exchange,ok", [
    ("UAL", "United Airlines Holdings, Inc. Common Stock", "NASDAQ", True),
    ("AAPL", "Apple Inc. Common Stock", "NASDAQ", True),
    ("SPY", "SPDR S&P 500 ETF Trust", "ARCA", False),
    ("TQQQ", "ProShares UltraPro QQQ", "NASDAQ", False),
    ("PFF", "iShares Preferred and Income Securities ETF", "NASDAQ", False),
    ("ABCDU", "Some Acquisition Corp Units", "NASDAQ", False),
    ("BRK.B", "Berkshire Hathaway Inc. Class B", "NYSE", False),
    ("OTCX", "Some Company Inc", "OTC", False),
    ("NTRS", "Northern Trust Corporation Common Stock", "NASDAQ", True),
    ("FRT", "Federal Realty Investment Trust", "NYSE", True),
    ("FBRT", "Franklin BSP Realty Trust, Inc.", "NYSE", True),
    ("BST", "BlackRock Science and Technology Trust", "NYSE", False),
    ("SCEC", "Sterling Capital Funds", "BATS", False),
    ("FNGS", "MicroSectors FANG+ ETNs due January 8, 2038", "ARCA", False),
    ("PHYS", "Sprott Physical Gold Trust", "ARCA", False),
    ("MSBT", "Morgan Stanley Bitcoin Trust", "ARCA", False),
    ("VKQ", "Invesco Municipal Trust", "NYSE", False),
    ("MLAA", "Mountain Lake Acquisition Corp. II Class A Ordinary Shares", "NASDAQ", False),
])
def test_universe_filter(symbol, name, exchange, ok):
    asset = NS(symbol=symbol, name=name, exchange=exchange, tradable=True)
    u = CFG["universe"]
    assert is_eligible(asset, set(u["exchanges"]), name_filter(u["exclude_name_keywords"], u["exclude_name_patterns"])) is ok


# ---- data layer --------------------------------------------------------------

def test_last_completed_session_waits_for_close_plus_delay():
    ny = data_mod.NY
    cal = [NS(date=date(2026, 11, 23), close=datetime(2026, 11, 23, 16, 0)),
           NS(date=date(2026, 11, 24), close=datetime(2026, 11, 24, 16, 0))]
    client = NS(get_calendar=lambda req: cal)
    during = datetime(2026, 11, 24, 15, 0, tzinfo=ny)
    just_after = datetime(2026, 11, 24, 16, 5, tzinfo=ny)
    evening = datetime(2026, 11, 24, 18, 0, tzinfo=ny)
    assert data_mod.last_completed_session(client, during) == date(2026, 11, 23)
    assert data_mod.last_completed_session(client, just_after) == date(2026, 11, 23)
    assert data_mod.last_completed_session(client, evening) == date(2026, 11, 24)


def test_fetch_converts_to_ny_dates_and_drops_incomplete_session():
    # Alpaca daily bars are stamped at midnight New York time (05:00 UTC in winter).
    ts = [datetime(2026, 11, d, 5, 0, tzinfo=timezone.utc) for d in (23, 24, 25)]
    idx = pd.MultiIndex.from_product([["AAA"], ts], names=["symbol", "timestamp"])
    raw = pd.DataFrame({"close": [1.0, 2.0, 3.0], "volume": [10, 20, 30]}, index=idx)
    client = NS(get_stock_bars=lambda req: NS(df=raw))
    out = data_mod.fetch_daily_bars(client, ["AAA"], date(2026, 11, 1), date(2026, 11, 24), CFG)
    assert list(out["AAA"].index) == [date(2026, 11, 23), date(2026, 11, 24)]


def test_median_dollar_volume_floor_ignores_one_spike_day():
    b = bars_from(flat_then_up(1), volume=10_000)          # ~$0.5M/day
    b.iloc[-1, b.columns.get_loc("volume")] = 50_000_000   # one huge day lifts the average, not the median
    cfg = dict(S, min_median_dollar_volume=5_000_000)
    assert screen_symbol("X", b, cfg) is None
    assert screen_symbol("X", b, dict(S, min_median_dollar_volume=0)) is not None
