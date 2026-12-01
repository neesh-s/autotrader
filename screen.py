"""Run the golden-cross screener.

  python screen.py                  # full universe (uses today's cache if present)
  python screen.py --refresh        # ignore cache and re-download
  python screen.py --symbols AAPL MSFT   # just these symbols (handy for checking against a chart)
"""
from __future__ import annotations

import argparse
import logging

import pandas as pd
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.trading.client import TradingClient

from autotrader.config import ROOT, load_config, load_credentials
from autotrader.data import load_history
from autotrader.screener import screen
from autotrader.universe import get_universe


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--refresh", action="store_true", help="re-download instead of using cache")
    p.add_argument("--symbols", nargs="+", help="screen only these symbols")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg, creds = load_config(), load_credentials()
    trading = TradingClient(creds.api_key, creds.secret_key, paper=creds.paper)
    data = StockHistoricalDataClient(creds.api_key, creds.secret_key)

    if args.symbols:
        symbols = [s.upper() for s in args.symbols]
        refresh = True
    else:
        symbols = get_universe(trading, cfg)
        refresh = args.refresh
        logging.info("universe: %d eligible common stocks", len(symbols))

    bars, session = load_history(trading, data, symbols, cfg, refresh=refresh, use_cache=not args.symbols)
    results = screen(bars, cfg["screen"])

    print(f"\nGolden crosses (SMA{cfg['screen']['fast_sma']} > SMA{cfg['screen']['slow_sma']}) "
          f"in the last {cfg['screen']['cross_window_days']} sessions, as of {session}: {len(results)}\n")
    if not results:
        return
    df = pd.DataFrame([c.as_dict() for c in results])
    df["avg_dollar_volume"] = (df["avg_dollar_volume"] / 1e6).round(1)
    df = df.rename(columns={"avg_dollar_volume": "avg_$vol_M"}).round(2)
    df.index = range(1, len(df) + 1)
    print(df.to_string())
    out = ROOT / "output" / f"candidates_{session.isoformat()}.csv"
    out.parent.mkdir(exist_ok=True)
    df.to_csv(out, index_label="rank")
    print(f"\nsaved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
