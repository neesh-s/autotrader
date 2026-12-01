"""Backtest the strategy over the last N months.

  python backtest.py                    # uses [backtest] in config.toml (6 months, $1,000)
  python backtest.py --months 12 --cash 5000
  python backtest.py --refresh          # re-download bars instead of using the cache
"""
from __future__ import annotations

import argparse
import logging
from datetime import timedelta

import pandas as pd
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.trading.client import TradingClient

from autotrader.backtest import compute_signals, run_backtest
from autotrader.config import ROOT, load_config, load_credentials
from autotrader.data import CACHE_DIR, fetch_daily_bars, last_completed_session
from autotrader.universe import get_universe

log = logging.getLogger("backtest")


def load_bars(trading, data, symbols, start, end, cfg, refresh):
    f = CACHE_DIR / f"backtest_{start}_{end}.parquet"
    if f.exists() and not refresh:
        log.info("using cached bars %s", f.name)
        df = pd.read_parquet(f)
        return {s: g.droplevel("symbol") for s, g in df.groupby(level="symbol")}
    log.info("downloading %d symbols %s -> %s (a few minutes)", len(symbols), start, end)
    bars = fetch_daily_bars(data, symbols, start, end, cfg)
    CACHE_DIR.mkdir(exist_ok=True)
    pd.concat(bars, names=["symbol", "date"]).to_parquet(f)
    return bars


def max_drawdown(eq: pd.Series) -> float:
    return float((eq / eq.cummax() - 1).min() * 100)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cfg = load_config()
    p.add_argument("--months", type=int, default=cfg["backtest"]["months"])
    p.add_argument("--cash", type=float, default=cfg["backtest"]["initial_cash"])
    p.add_argument("--sizing", choices=["fraction", "slots"], help="override [strategy] sizing")
    p.add_argument("--slots", type=int, help="override [strategy] max_positions (slots sizing)")
    p.add_argument("--floor-step", type=float, help="override [strategy] floor_step_pct")
    p.add_argument("--min-dollar-volume", type=float, help="override [screen] min_median_dollar_volume")
    p.add_argument("--reset-months", type=int, help="sell everything every N months and start fresh")
    p.add_argument("--reset-clears-sold", action="store_true", help="on reset, allow previously sold stocks again")
    p.add_argument("--market-filter", type=int, help="only buy when SPY close > its N-day SMA (0 = off)")
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args()
    if args.floor_step is not None:
        cfg["strategy"]["floor_step_pct"] = args.floor_step
    if args.min_dollar_volume is not None:
        cfg["screen"]["min_median_dollar_volume"] = args.min_dollar_volume
    if args.sizing:
        cfg["strategy"]["sizing"] = args.sizing
    if args.slots:
        cfg["strategy"]["max_positions"] = args.slots
    if args.reset_months is not None:
        cfg["strategy"]["reset_months"] = args.reset_months
    if args.market_filter is not None:
        cfg["strategy"]["market_filter_sma"] = args.market_filter
    if args.reset_clears_sold:
        cfg["strategy"]["reset_clears_sold"] = True
    st = cfg["strategy"]
    label = (f"{st['max_positions']}slots" if st["sizing"] == "slots"
             else f"fraction{int(st['cash_fraction'] * 100)}")
    if cfg["screen"].get("min_median_dollar_volume"):
        label += f"_minvol{cfg['screen']['min_median_dollar_volume'] / 1e6:g}M"
    if st["floor_step_pct"] != 5.0:
        label += f"_floor{st['floor_step_pct']:g}pct"
    if st.get("reset_months"):
        label += f"_reset{st['reset_months']}m" + ("_clearsold" if st.get("reset_clears_sold") else "")
    if st.get("market_filter_sma"):
        label += f"_spy{st['market_filter_sma']}"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("autotrader.data").setLevel(logging.WARNING)

    creds = load_credentials()
    trading = TradingClient(creds.api_key, creds.secret_key, paper=creds.paper)
    data = StockHistoricalDataClient(creds.api_key, creds.secret_key)

    end = last_completed_session(trading)
    test_start = (pd.Timestamp(end) - pd.DateOffset(months=args.months)).date()
    hist_start = test_start - timedelta(days=int(cfg["data"]["history_days"]))

    symbols = get_universe(trading, cfg)
    bars = load_bars(trading, data, symbols, hist_start, end, cfg, args.refresh)
    spy_full = fetch_daily_bars(data, ["SPY"], hist_start, end, cfg)["SPY"]
    spy = spy_full[spy_full.index >= test_start - timedelta(days=7)]
    days = [d for d in spy.index if d >= test_start]

    frames = compute_signals(bars, cfg["screen"])
    if st.get("market_filter_sma"):
        n = int(st["market_filter_sma"])
        frames["market_ok"] = spy_full["close"] > spy_full["close"].rolling(n).mean()
        print(f"market filter: SPY above its {n}-day average on "
              f"{frames['market_ok'].reindex(days).mean() * 100:.0f}% of test days")
    res = run_backtest(frames, days, cfg, args.cash)

    # ---------------- report ----------------
    eq = res.equity
    final = float(eq.iloc[-1])
    spy_start = float(spy.loc[spy.index < days[0], "close"].iloc[-1])
    spy_ret = (float(spy["close"].iloc[-1]) / spy_start - 1) * 100
    closed = [t for t in res.trades if t.exit_date]
    open_ = [t for t in res.trades if not t.exit_date]
    wins = [t for t in closed if t.pnl() > 0]

    rows = []
    for t in res.trades:
        mark = res.final_marks.get(t.symbol) if not t.exit_date else None
        pnl = t.pnl(mark)
        rows.append({
            "symbol": t.symbol, "entry_date": t.entry_date, "entry": round(t.entry_price, 2), "shares": t.shares,
            "cost": round(t.cost, 2), "exit_date": t.exit_date or "(open)",
            "exit": round(t.exit_price if t.exit_date else mark, 2), "reason": t.exit_reason or "still held",
            "pnl_$": round(pnl, 2), "pnl_%": round(pnl / t.cost * 100, 1),
            "days_held": ((t.exit_date or end) - t.entry_date).days,
        })
    trades_df = pd.DataFrame(rows)

    print(f"\n=== Backtest {days[0]} -> {days[-1]} ({len(days)} trading days) ===")
    print(f"Universe: {len(symbols)} stocks | starting cash ${args.cash:,.2f} | sizing: {label}\n")
    print(f"Final equity     ${final:,.2f}")
    print(f"Total return     {(final / args.cash - 1) * 100:+.2f}%   (${final - args.cash:+,.2f})")
    print(f"SPY buy & hold   {spy_ret:+.2f}%   (${args.cash * spy_ret / 100:+,.2f} on ${args.cash:,.0f})")
    print(f"Max drawdown     {max_drawdown(eq):.2f}%")
    print(f"Trades           {len(res.trades)} bought, {len(closed)} closed, {len(open_)} still open")
    if closed:
        print(f"Win rate         {len(wins) / len(closed) * 100:.0f}% ({len(wins)}/{len(closed)} closed trades)")
        print(f"Realized P/L     ${sum(t.pnl() for t in closed):+,.2f}")
    if open_:
        print(f"Unrealized P/L   ${sum(t.pnl(res.final_marks[t.symbol]) for t in open_):+,.2f}")
    print(f"Cash at end      ${final - sum(t.shares * res.final_marks[t.symbol] for t in open_):,.2f}\n")
    if not trades_df.empty:
        trades_df.index = range(1, len(trades_df) + 1)
        print(trades_df.to_string())

    out = ROOT / "output"
    out.mkdir(exist_ok=True)
    tag = f"{days[0]}_{days[-1]}_{label}"
    trades_df.to_csv(out / f"backtest_trades_{tag}.csv", index=False)
    spy_eq = spy.loc[spy.index.isin(days), "close"] / spy_start * args.cash
    pd.DataFrame({"strategy": eq.round(2), "spy": spy_eq.round(2)}).to_csv(out / f"backtest_equity_{tag}.csv", index_label="date")
    print(f"\nsaved output/backtest_trades_{tag}.csv and output/backtest_equity_{tag}.csv")


if __name__ == "__main__":
    main()
