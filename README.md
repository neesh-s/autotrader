# AutoTrader

A golden-cross stock screener, backtester and automatic trader for Alpaca. It runs on paper trading by default.

**Status (Nov 25, 2026):**
- The strategy is final and saved in `config.toml`.
- The backtests are done.
- The live paper-trading bot is built and tested (51 tests pass), but **it has not been started yet**. No orders have been sent.

---

## 1. The strategy (current specs)

| Rule | Setting | Config key |
|---|---|---|
| Universe | Active, tradable US common stocks on NYSE, NASDAQ, AMEX and BATS. No ETFs, funds, SPACs, warrants, units, preferreds or notes; these are excluded by name filters. | `[universe]` |
| Price | Last close between $10 and $100 | `screen.min_price`, `screen.max_price` |
| Signal | The 50-day average crossed above the 200-day within the last **3** trading days, and is still above | `fast_sma`, `slow_sma`, `cross_window_days` |
| Liquidity | 20-day **median** dollar volume ≥ $5M | `min_median_dollar_volume` |
| Ranking | Highest 20-day average dollar volume first | `volume_avg_days` |
| Sizing | **10 equal slots**. Each buy gets min(account value ÷ 10, unreserved cash), in whole shares. Cash only, never margin. | `strategy.sizing = "slots"`, `max_positions` |
| Entry | Limit buy at **close × 1.03**, `day` order, placed the evening before for the next open. If it doesn't fill, it can retry the next evening while the stock still qualifies. A partial fill keeps the shares bought and cancels the rest. | `limit_buffer_pct` |
| Floors / stop | Floors are in 5% steps from the actual fill price. The stop sits one floor below the current floor and starts at entry × 0.95. Each day's close can raise the floor; it never goes down. The stop is a GTC stop (market) order resting on Alpaca. | `floor_step_pct` |
| Reset | **Every 6 months**, sell everything at the open and start fresh | `reset_months = 6` |
| Rebuy | A sold stock is **never bought again**, and the list survives resets | `reset_clears_sold = false` |
| Market filter | **Off.** Tested, and it hurt results (see below). | `market_filter_sma = 0` |

---

## 2. Backtest results (all start with $1,000)

The fill model uses daily prices:
- **Limit buy:** fills at the open if the open is at or below the limit. Otherwise it fills at the limit if the day's low reaches it.
- **Stop:** sells at the open if the stock gaps below the stop. Otherwise it sells at the stop price.

No commissions are included. "After costs" assumes about 0.15% per buy and per sell.

### Final specs (6-month reset, keep the never-rebuy list)

| Period | Strategy | After costs | Biggest drop | SPY |
|---|---|---|---|---|
| 3 years (Nov 2023 → Nov 2026) | **+87.9%** | +69.3% | −12.0% | +63.8% (biggest drop −18.8%) |
| 5 years (Nov 2021 → Nov 2026) | +33.4% | +12.9% | −23.3% | **+64.2%** (biggest drop −24.5%) |

The same rules without the reset made +20.4% over the last year (SPY +10.2%), +77.5% over 3 years and +23.6% over 5 years.

### How each setting was chosen

- **Cross window:** 3 days beat 7 days.
- **Sizing (2 years):**

  | Sizing | Return |
  |---|---|
  | 50% of remaining cash | +8.0% |
  | 3 slots | +2.9% |
  | 5 slots | +24.3% |
  | **10 slots** | **+41.2%** |
  | 13 slots | +32.5% |
  | 15 slots | +24.7% |
  | 17 slots | +29.9% |
  | SPY | +23.5% |

- **Liquidity floor (1 year):**

  | Minimum dollar volume | Return |
  |---|---|
  | $0 | +19.6% |
  | $1M | +20.1% |
  | **$5M** | **+20.4%** |
  | $10M | +17.2% |
  | $25M | +12.9% |

- **Floor size:**
  - 3-year results: **5% gave +77.5%**, 4% gave +40.7% and 3% gave +44.1%.
  - Over 1 year, 3% floors made +21.8%, but had 63 same-day stop-outs.
  - 1.5% floors lost money after costs.

- **Reset interval (3 years, keep list / clear list):**

  | Interval | Keep list | Clear list |
  |---|---|---|
  | 1 month | +48.9% | +56.1% |
  | 2 months | +36.8% | +50.2% |
  | 3 months | +86.1% | +80.5% |
  | **6 months** | **+87.9%** | +69.0% |
  | 12 months | +80.9% | +74.9% |

  Over 5 years, the 6-month reset made +33.4% keeping the list and +45.1% clearing it.

  Keeping the list was the only option that beat no reset in both the 3- and 5-year tests. Resets of 2 months or less cut winners off early and add too much trading.

- **SPY filter (buy only when SPY is above its 200-day average):**
  - 3 years: +86.9% vs +87.9% without it (no real difference).
  - 5 years: **−6.8%** vs +33.4% without it.
  - It let buys through during bear-market rallies and bunched all entries together after resets. **Rejected.**

### Caveats

- Over 5 years, the strategy still trails simply holding SPY.
- The settings were tuned on the same data they were tested on, one at a time.
- The tests include only stocks still listed today, which leaves out companies that failed.
- Fills are estimated from daily prices.
- Returns depend heavily on a handful of big winners.

**Treat paper trading as the real test.**

---

## 3. Setup

```bash
cd ~/Desktop/AutoTrader
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt   # already done
cp .env.example .env   # then fill in ALPACA_API_KEY / ALPACA_SECRET_KEY (already done)
.venv/bin/python -m pytest -q   # 51 tests should pass
```

`.env` holds your paper keys and `ALPACA_PAPER=true`. Never commit or share it.

**Real money is blocked** unless `.env` has `ALPACA_PAPER=false` **and** `config.toml` has `[live] allow_live = true`.

---

## 4. Commands

### Screener
```bash
.venv/bin/python screen.py                 # today's golden-cross candidates (saved to output/candidates_<date>.csv)
.venv/bin/python screen.py --refresh       # ignore the cache and re-download
.venv/bin/python screen.py --symbols AAPL  # check specific symbols
```

### Backtest
```bash
.venv/bin/python backtest.py --months 36                      # current config.toml specs
.venv/bin/python backtest.py --months 60 --reset-months 0     # no reset
.venv/bin/python backtest.py --months 36 --reset-months 6 --reset-clears-sold
.venv/bin/python backtest.py --months 36 --market-filter 200  # SPY above its 200-day average
.venv/bin/python backtest.py --months 12 --slots 5 --floor-step 3 --min-dollar-volume 1000000
```
Each run saves `output/backtest_trades_<start>_<end>_<label>.csv` and `output/backtest_equity_<...>.csv`. Downloaded prices are cached in `cache/`.

### Live (paper) trading bot
```bash
.venv/bin/python trade.py status              # holdings, floors, stops, pending buys, next reset
.venv/bin/python trade.py evening --dry-run   # preview tonight's orders; sends and saves nothing
.venv/bin/python trade.py evening             # run tonight's routine once (after 4:16 PM ET)
.venv/bin/python trade.py sync                # check fills and stop-outs once
caffeinate -i .venv/bin/python trade.py run   # start the bot and keep the Mac awake; Ctrl+C to stop
```

---

## 5. What the bot does

**Every minute during market hours (`sync`):**
- **Buy filled:** records the holding at the actual fill price and places a GTC stop at entry × 0.95.
- **Partial fill:** cancels the rest of the order, then puts a stop on the shares it got.
- **Buy expired unfilled:** drops it. It can be placed again that evening if the stock still qualifies.
- **Stop filled:** records the trade and adds the stock to the never-rebuy list.
- **Stop canceled or expired:** places a new one at the current stop price.
- **Reset sell filled:** records the trade.

**Once per session, after the close + 16 minutes (`evening`):**
1. Cancels any leftover day orders, then syncs.
2. **Floors:** raises them from today's close and moves the stop up. The stop never moves down.
3. **Old stops:** re-creates any stop older than 80 days, since Alpaca GTC orders expire after 90 days.
4. **Reset:** if the next trading day is a reset day, it cancels every stop, submits market sells for the next open, and places no buys that night. The first reset is the first trading day on or after **6 months from the bot's first evening run**.
5. **Buys:** otherwise it screens the full universe, removes stocks already held, pending or sold, and places day limit buys at close × 1.03 for open slots in ranking order.

**The `run` loop** syncs every minute while the market is open. After the close it runs the evening routine once for each completed session, and otherwise syncs every 5 minutes. Errors are logged and retried.

**Things to know:**
- **The Mac must stay awake.**
  - Stops already placed are safe on Alpaca while it sleeps.
  - A new fill won't get its stop until the bot wakes up.
  - A missed evening means no buys that night.
- **Paper account size:** it currently has $100,000, so each slot is about $10,000. To mirror the $1,000 backtest, reset the paper balance on the Alpaca dashboard first.
- **Thanksgiving:** Thursday Nov 26, 2026 is a market holiday. If the bot is started on an evening, its first buys go in for the next trading day's open.
- **Day-trade count:** Alpaca removed it from account data in July 2026, so the bot doesn't track same-day stop-outs. The backtests showed at most 3 in any 5 days.
- **Dry run on Nov 24, 2026:** it would have bought VFC, HTHT, PB, GLOB and REYN.

---

## 6. Files

| Path | What it is |
|---|---|
| `config.toml` | All strategy settings |
| `autotrader/config.py` | Loads the config and `.env` |
| `autotrader/universe.py` | Builds the tradable universe and the name filters for ETFs and funds |
| `autotrader/data.py` | Daily bars from Alpaca (SIP data, completed sessions only, 16-minute delay) and caching |
| `autotrader/screener.py` | Golden-cross screener |
| `autotrader/backtest.py` | Vectorized signals and the day-by-day backtest engine |
| `autotrader/state.py` | Bot state saved as JSON in `state/state.json` |
| `autotrader/broker.py` | Alpaca order wrapper, plus a dry-run broker |
| `autotrader/live.py` | Live trading logic: fills, stops, floors, reset and buys |
| `screen.py`, `backtest.py`, `trade.py` | Command-line tools |
| `tests/` | 51 tests: screener, backtest, and the live logic against a fake broker |
| `cache/`, `output/`, `state/`, `logs/` | Generated files, not committed |

---

## 7. Next steps when resuming

1. Optionally reset the paper account balance on the Alpaca dashboard.
2. `.venv/bin/python -m pytest -q` to confirm all 51 tests pass.
3. `.venv/bin/python trade.py evening --dry-run` after the close to preview the orders.
4. `caffeinate -i .venv/bin/python trade.py run` to start paper trading.
5. Check on it with `trade.py status` and `logs/trader.log`. Compare the live results with the backtest after a few months.
