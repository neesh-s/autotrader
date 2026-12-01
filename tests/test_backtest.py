import copy
from datetime import date

import pandas as pd
import pytest

from autotrader.backtest import compute_signals, run_backtest
from autotrader.config import load_config
from autotrader.screener import screen_symbol

CFG = load_config()
# Pin values the tests rely on, independent of config.toml tuning.
CFG["screen"].update(min_median_dollar_volume=0, cross_window_days=3)
CFG["strategy"].update(floor_step_pct=5.0, limit_buffer_pct=3.0, reset_months=0, reset_clears_sold=False, market_filter_sma=0)
# Most tests below were written for "50% of remaining cash" sizing; pin it so they don't
# depend on whatever the config default is.
FRACTION_CFG = copy.deepcopy(CFG)
FRACTION_CFG["strategy"].update(sizing="fraction", cash_fraction=0.5)


def frames_for(prices: dict[str, list[tuple]], start="2026-01-05"):
    """prices[sym] = list of (open, low, close) per day; volume constant."""
    idx = pd.bdate_range(start, periods=len(next(iter(prices.values())))).date
    f = {k: pd.DataFrame({s: [r[j] for r in rows] for s, rows in prices.items()}, index=idx)
         for j, k in enumerate(("open", "low", "close"))}
    f["signal"] = pd.DataFrame(False, index=idx, columns=list(prices))
    f["adv"] = pd.DataFrame(1.0, index=idx, columns=list(prices))
    return f, list(idx)


def test_signals_match_screener():
    # flat then rising: a cross on bar 250; check every evening around it against screen_symbol
    closes = [50.0] * 250 + [50 * (1 + 0.01 * (i + 1)) for i in range(6)]
    idx = pd.bdate_range("2025-01-01", periods=len(closes)).date
    b = pd.DataFrame({"open": closes, "low": closes, "close": closes, "volume": 1e6}, index=idx)
    sig = compute_signals({"X": b}, CFG["screen"])["signal"]["X"]
    for n in range(240, len(closes) + 1):
        assert bool(sig.iloc[n - 1]) == (screen_symbol("X", b.iloc[:n], CFG["screen"]) is not None), n


def test_limit_fill_sizing_floor_and_stop():
    # day0 signal close 20 -> limit 20.60, shares = floor(500/20.6)=24; day1 opens 20 -> fill at 20.
    # day2 close 21.0 -> +5% -> floor 1 -> stop = entry (20.00); day3 low 19.9 -> stopped at 20.00.
    f, days = frames_for({"A": [(20, 20, 20), (20, 19.5, 20.5), (21, 20.5, 21.0), (20.5, 19.9, 20)]})
    f["signal"].iloc[0, 0] = True
    res = run_backtest(f, days, FRACTION_CFG, 1000)
    (t,) = res.trades
    assert (t.shares, t.entry_price, t.entry_date) == (24, 20, days[1])
    assert (t.exit_price, t.exit_date, t.exit_reason) == (20.0, days[3], "stop")
    assert res.equity.iloc[-1] == pytest.approx(1000)


def test_gap_down_sells_at_open_and_never_rebuys():
    f, days = frames_for({"A": [(20, 20, 20), (20, 20, 20), (18, 17, 18), (18, 18, 18), (18, 18, 18)]})
    f["signal"].iloc[:, 0] = True  # signal every day: must not re-buy after being sold
    res = run_backtest(f, days, FRACTION_CFG, 1000)
    assert len(res.trades) == 1
    assert res.trades[0].exit_reason == "stop (gap down)" and res.trades[0].exit_price == 18


def test_limit_not_reached_expires_and_retries():
    # limit 20.60; day1 opens 22 low 21 -> no fill; signal again day1 (close 21 -> limit 21.63); day2 opens 21.5 -> fill
    f, days = frames_for({"A": [(20, 20, 20), (22, 21, 21), (21.5, 21.5, 21.5)]})
    f["signal"].iloc[:2, 0] = True
    res = run_backtest(f, days, FRACTION_CFG, 1000)
    (t,) = res.trades
    assert t.entry_date == days[2] and t.entry_price == 21.5


def test_sizing_uses_half_of_remaining_cash_in_volume_order():
    f, days = frames_for({"A": [(10, 10, 10), (10, 10, 10)], "B": [(10, 10, 10), (10, 10, 10)]})
    f["signal"].iloc[0, :] = True
    f["adv"]["B"] = 5.0  # B ranks first
    res = run_backtest(f, days, FRACTION_CFG, 1000)
    shares = {t.symbol: t.shares for t in res.trades}
    assert shares == {"B": 48, "A": 24}  # floor(500/10.3)=48 ; remaining 1000-494.4 -> floor(252.8/10.3)=24


def test_slot_sizing_caps_positions_and_splits_equally():
    cfg = copy.deepcopy(CFG)
    cfg["strategy"].update(sizing="slots", max_positions=2)
    f, days = frames_for({s: [(10, 10, 10), (10, 10, 10)] for s in "ABC"})
    f["signal"].iloc[0, :] = True
    f["adv"].loc[:, :] = [[3.0, 2.0, 1.0]] * 2   # rank A, B, C
    res = run_backtest(f, days, cfg, 1000)
    assert {t.symbol: t.shares for t in res.trades} == {"A": 48, "B": 48}  # floor(500/10.3); C gets no slot
