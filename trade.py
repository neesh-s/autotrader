"""Run the strategy on your Alpaca account (paper by default).

  python trade.py status              # holdings, floors, stops, pending buys, next reset
  python trade.py evening --dry-run   # show tonight's floor raises / buys without sending anything
  python trade.py evening             # run tonight's routine once (after the close + 16 min)
  python trade.py sync                # check fills / stop-outs once
  python trade.py run                 # keep running: sync every minute while the market is open,
                                      # evening routine once after each close

State lives in state/state.json, logs in logs/trader.log.
Live money is refused unless ALPACA_PAPER=false AND [live] allow_live = true in config.toml.
"""
from __future__ import annotations

import argparse
import logging
import time
from datetime import date

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.trading.client import TradingClient

from autotrader.broker import AlpacaBroker, DryRunBroker
from autotrader.config import ROOT, load_config, load_credentials
from autotrader.data import last_completed_session, load_history
from autotrader.live import Trader
from autotrader.screener import screen
from autotrader.state import load_state

log = logging.getLogger("trade")


def setup_logging():
    (ROOT / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(), logging.FileHandler(ROOT / "logs" / "trader.log")):
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("autotrader.data").setLevel(logging.WARNING)


def print_status(trader: Trader, broker):
    s = trader.state
    equity, cash = broker.account()
    print(f"\nAccount equity ${equity:,.2f} | cash ${cash:,.2f}")
    print(f"Started {s.started or '-'} | last evening run {s.last_evening or '-'} | next reset {s.next_reset or 'off'}")
    print(f"\nHoldings ({len(s.holdings)}/{trader.max_pos}):")
    for h in s.holdings.values():
        floor = h.entry_price * (1 + trader.step * h.floor_k)
        note = " (selling at open: reset)" if h.exit_reason == "reset" else ("" if h.stop_order_id else " (NO STOP ORDER)")
        print(f"  {h.symbol:6} {h.shares:>5} sh  entry {h.entry_price:>8.2f} on {h.entry_date}  "
              f"floor {floor:>8.2f}  stop {h.stop:>8.2f}{note}")
    print(f"\nPending buys ({len(s.pending)}):")
    for p in s.pending.values():
        print(f"  {p.symbol:6} {p.shares:>5} sh  limit {p.limit:>8.2f}  (screened {p.placed})")
    print(f"\nSold (never rebuy): {len(s.sold)}   closed trades: {len(s.history)}   "
          f"realized P/L ${sum(t['pnl'] for t in s.history):+,.2f}")
    for t in s.history[-10:]:
        print(f"  {t['symbol']:6} {t['entry_date']} -> {t['exit_date']}  {t['entry']:.2f} -> {t['exit']:.2f}  "
              f"{t['reason']:6} {t['pnl']:+.2f}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["status", "sync", "evening", "run"])
    p.add_argument("--dry-run", action="store_true", help="evening: print orders, send nothing, save nothing")
    args = p.parse_args()
    setup_logging()

    cfg, creds = load_config(), load_credentials()
    if not creds.paper and not cfg.get("live", {}).get("allow_live", False):
        raise SystemExit("ALPACA_PAPER=false but [live] allow_live is not true in config.toml; refusing live trading.")
    trading = TradingClient(creds.api_key, creds.secret_key, paper=creds.paper)
    data = StockHistoricalDataClient(creds.api_key, creds.secret_key)
    broker = AlpacaBroker(trading, data, cfg)
    log.info("mode: %s", "PAPER" if creds.paper else "LIVE MONEY")

    def screen_fn(session: date):
        from autotrader.universe import get_universe
        bars, s = load_history(trading, data, get_universe(trading, cfg), cfg)
        if s != session:
            raise RuntimeError(f"bars are for {s}, expected {session}")
        return screen(bars, cfg["screen"])

    if args.command == "status":
        print_status(Trader(cfg, broker, load_state(), screen_fn, save=False), broker)
        return

    if args.command == "sync":
        Trader(cfg, broker, load_state(), screen_fn).sync()
        return

    if args.command == "evening":
        if broker.is_open() and not args.dry_run:
            raise SystemExit("market is open; the evening routine runs after the close")
        session = last_completed_session(trading)
        if args.dry_run:
            dry = DryRunBroker(broker)
            Trader(cfg, dry, load_state(), screen_fn, save=False).evening(session)
            print(f"\nDry run for session {session}: {len(dry.actions)} order action(s)")
            for a in dry.actions:
                print("  " + a)
            return
        state = load_state()
        if state.last_evening == session.isoformat():
            raise SystemExit(f"evening routine already ran for {session}")
        Trader(cfg, broker, state, screen_fn).evening(session)
        return

    # run: loop forever
    log.info("running; Ctrl+C to stop")
    while True:
        try:
            trader = Trader(cfg, broker, load_state(), screen_fn)
            if broker.is_open():
                trader.sync()
                time.sleep(60)
                continue
            session = last_completed_session(trading)
            if trader.state.last_evening != session.isoformat():
                log.info("evening routine for %s", session)
                trader.evening(session)
            else:
                trader.sync()
            time.sleep(300)
        except KeyboardInterrupt:
            log.info("stopped")
            return
        except Exception:
            log.exception("error; retrying in 60s")
            time.sleep(60)


if __name__ == "__main__":
    main()
