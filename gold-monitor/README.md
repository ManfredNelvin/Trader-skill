# Gold SMC Strategy Monitor & Paper Trading App

An institutional **Smart Money Concepts (SMC)** trading monitor and automated paper trading system dedicated to **Gold (`XAU/USD`)**.

---

## 1. Strategy Overview

This application implements the multi-timeframe ICT / Smart Money institutional rule set:

```
[4H Timeframe]  ──► 1. Macro Trend Confirmation (EMA 50/200 & Swing Highs/Lows Structure)
      │
[15M Timeframe] ──► 2. Intraday Trend Alignment (Must align with 4H bias)
      │
[1H / 4H Zone]  ──► 3. Internal Liquidity Retracement (Price enters & mitigates HTF Bullish/Bearish FVG)
      │
[Benchmark SMT] ──► 4. Reversal with SMT Divergence (Gold vs Silver XAG/USD or DXY)
      │
[5M Timeframe]  ──► 5. 3 Straight Consecutive Candles Displacement & 5M FVG Creation
      │
[EXECUTION]     ──► 6. Entry at 50% Consequent Encroachment (CE) of 5M FVG
                        - Stop Loss: Recent 5M/15M Swing Low/High (with spread buffer)
                        - Target: Recent 5M/15M Draw on Liquidity (DOL / Liquidity Pool)
                        - Minimum Reward:Risk: 1.8R
```

### Institutional Enhancements Added
1. **Session Killzones**: Institutional execution window restricted to **London Open (07:00 – 10:00 UTC)** and **New York AM (12:30 – 15:30 UTC)**. Outside killzones, signals are filtered to protect capital from low-liquidity whipsaws.
2. **SMT Divergence Engine**: Real-time cross-asset swing extrema comparison between Gold (`XAU/USD`) and Silver (`XAG/USD`) to identify institutional liquidity grabs.
3. **Pessimistic Single-Bar Execution**: If both Stop Loss and Take Profit levels fall inside the same 5M candle, the simulation pessimistically assumes the stop was hit first.
4. **Structured Rationale & Audit Trail**: Every trade stores an exact multi-point reasoning chain accessible in the web terminal and interactive charts.

---

## 2. Quick Start & Local Setup

### Installation

```bash
cd d:/TS/gold-monitor
pip install -r requirements.txt
```

### Configuration (`.env`)

Copy `.env.example` to `.env` (already created with default settings). Set `TWELVE_DATA_API_KEY` if you have one.

### Live prices are spot XAUUSD

Brokers quote spot gold, so every live candle, paper trade and MT5 ticket uses spot prices:

1. **With `TWELVE_DATA_API_KEY`:** real `XAU/USD` and `XAG/USD` spot candles. The collector only fetches when a new
   5M candle can have closed, about 576 requests a day, which fits the free plan.
2. **Without a key:** Yahoo `GC=F` / `SI=F` futures candles, shifted to spot. The futures-minus-spot gap is measured
   every 30 minutes against Dukascopy's real spot ticks from the latest completed hours.
3. **If neither works,** the dashboard stays empty. It never shows raw futures prices or generated candles.

The first start after upgrading clears the old futures-priced candles and cancels pending orders.
Open paper trades are shifted by the measured gap, so their stops and targets stay the same distance from price.

### Initialize Database & Seed Market Data

```bash
python -m app.main init-db
```

### Run 1-Year Historical Backtest Simulation

```bash
python -m app.main run-backtest
```

The first run downloads one year of real XAUUSD (BID and ASK) and XAGUSD 1-minute
candles from Dukascopy's free datafeed into `data/dukascopy/` (about 950 small files;
the feed throttles, so allow 20-40 minutes). Later runs read the cache.

How the backtest stays honest:

- **Real data only.** If a day cannot be downloaded the run stops. It never generates or interpolates candles.
- **No lookahead.** Every 5M bar is processed in order, and the strategy only sees 15M/1H/4H bars that had closed.
- **Real fills.** Orders are placed after the signal bar closes and can only fill from the next bar.
  Buy limits fill on the ASK and sell limits on the BID, so the historical spread is paid.
  Stops get `STOP_SLIPPAGE_USD` (or the bar open on a gap), and `COMMISSION_PER_LOT_RT` is charged.
- **Pessimistic bars.** Stop and target in one bar counts as the stop. No target on the fill bar.
  Trailing-stop moves apply from the next bar.
- **Broker lot sizes.** Size rounds down to `MIN_LOT` (0.01 lot = 1 oz); trades too small to size are skipped and counted.
- **Statistics, not just totals.** Average R comes with a 95% confidence interval, plus first-half vs second-half results.

### Start the Modern Web Dashboard

```bash
python -m app.main web --port 8060
```
Open your browser at **`http://127.0.0.1:8060`**.

---

## 3. Features & Pages

* **Market Overview**:
  - Live Gold Spot price & session clock.
  - 4H Macro Trend & 15M Intraday Alignment status.
  - 6-Gate algorithmic checklist with live PASS / WAITING / FILTERED badges.
  - Active execution ticket with 50% CE entry, SL, and Target DOL.
* **Live Chart & Institutional Rationale**:
  - Interactive multi-timeframe chart (5M, 15M, 1H, 4H).
  - Price, EMA 50, EMA 200, and active 5M & 1H Fair Value Gaps.
  - Trade Rationale & Audit Trail callout box detailing every step of the setup.
* **Paper Trading Terminal**:
  - Virtual account balance & equity ($10,000 initial, 1% risk per trade).
  - Realized/Unrealized P&L, Win Rate %, Profit Factor, and Average R-Multiple.
  - Open Positions and Closed Trades tables.
  - Click any trade to inspect on the chart!
* **1-Year Backtest Data Page**:
  - Full 365-day backtest simulation report.
  - Cumulative equity curve chart.
  - Complete trade log with every entry, exit, R-multiple, and the exact step-by-step reason why each trade was taken.
  - Filterable by side (BUY / SELL) and outcome (Wins / Losses).
* **Collector Activity**:
  - System logs of continuous polling cycles.

---

## 4. Running 24/7 on a VPS

Render's free plan wipes the database on every deploy and sleeps after 15 idle minutes.
To run on a free VPS with persistent data, daily backups and auto-deploy on push, follow
[deploy/README.md](deploy/README.md).
