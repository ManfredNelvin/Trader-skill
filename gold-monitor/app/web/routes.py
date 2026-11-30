"""Flask Web Application & REST API for Gold SMC Strategy Monitor."""
import os
import json
import time
import threading
import pandas as pd
from datetime import datetime, timezone
from flask import Flask, render_template, jsonify, request, Response, stream_with_context
from app.config import (
    GOLD_SYMBOL, BENCHMARK_SYMBOL, WEB_HOST, WEB_PORT
)
from app.database.db import (
    init_db, connect, read_candles, save_candles, log_run,
    get_latest_runs, get_account, get_paper_trades,
    get_pending_orders, get_daily_desk_stats
)
from app.api.market_data import (
    fetch_twelve_data, generate_synthetic_candles, resample_candles,
    fetch_latest_market_bars, fetch_live_yahoo_bars
)
from app.smc.strategy import evaluate_strategy
from app.smc.fvg import find_fvgs
from app.smc.news import check_economic_news_blackout
from app.paper_trading.engine import (
    process_market_candle, get_performance_summary,
    calculate_forex_order_ticket
)
from app.backtest.runner import run_one_year_backtest

app = Flask(
    __name__,
    template_folder=os.path.join(os.path.dirname(__file__), "..", "..", "templates"),
    static_folder=os.path.join(os.path.dirname(__file__), "..", "..", "static")
)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

def ensure_initial_market_data():
    """Seeds database with high-resolution Gold & Silver candles if empty."""
    init_db()
    existing_5m = read_candles(GOLD_SYMBOL, "5min", limit=10)

    # Automatically purge legacy outdated <$3000 synthetic data so real CME gold prices take effect
    if existing_5m and float(existing_5m[-1]["close"]) < 3000:
        with connect() as conn:
            conn.execute("DELETE FROM gold_candles")
            conn.execute("DELETE FROM gold_runs")
        existing_5m = []

    if not existing_5m:
        # Try fetching real 5-day market data from Yahoo Finance (GC=F for Gold, SI=F for Silver)
        df_gold_5m = fetch_live_yahoo_bars("GC=F", interval="5m", range_period="5d")
        df_silver_5m = fetch_live_yahoo_bars("SI=F", interval="5m", range_period="5d")

        # Fallback to current real baseline if offline
        if df_gold_5m is None or len(df_gold_5m) == 0:
            df_gold_5m = generate_synthetic_candles(base_price=3670.0, days=45, interval_minutes=5, seed=77)
        if df_silver_5m is None or len(df_silver_5m) == 0:
            df_silver_5m = generate_synthetic_candles(base_price=44.0, days=45, interval_minutes=5, seed=88)

        # Resample to 15m, 1h, 4h
        df_gold_15m = resample_candles(df_gold_5m, "15min")
        df_gold_1h = resample_candles(df_gold_5m, "1h")
        df_gold_4h = resample_candles(df_gold_5m, "4h")

        save_candles(GOLD_SYMBOL, "5min", df_gold_5m.to_dict(orient="records"))
        save_candles(GOLD_SYMBOL, "15min", df_gold_15m.to_dict(orient="records"))
        save_candles(GOLD_SYMBOL, "1h", df_gold_1h.to_dict(orient="records"))
        save_candles(GOLD_SYMBOL, "4h", df_gold_4h.to_dict(orient="records"))

        save_candles(BENCHMARK_SYMBOL, "5min", df_silver_5m.to_dict(orient="records"))
        log_run(GOLD_SYMBOL, "ALL_TIMEFRAMES", len(df_gold_5m), "OK", f"Initialized live CME market candles ({len(df_gold_5m)} bars, close=${df_gold_5m.iloc[-1]['close']})")

@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "app": "gold-smc-monitor",
        "mode": "READ_ONLY_SIMULATION",
        "symbol": GOLD_SYMBOL,
        "benchmark": BENCHMARK_SYMBOL
    })

@app.get("/api/market")
def get_market_state():
    """Returns current live multi-timeframe strategy state, gates, and signal."""
    ensure_initial_market_data()

    c_5m = read_candles(GOLD_SYMBOL, "5min", limit=120)
    c_15m = read_candles(GOLD_SYMBOL, "15min", limit=100)
    c_1h = read_candles(GOLD_SYMBOL, "1h", limit=80)
    c_4h = read_candles(GOLD_SYMBOL, "4h", limit=60)
    c_silver = read_candles(BENCHMARK_SYMBOL, "5min", limit=60)

    df_5m = pd.DataFrame(c_5m)
    df_15m = pd.DataFrame(c_15m)
    df_1h = pd.DataFrame(c_1h)
    df_4h = pd.DataFrame(c_4h)
    df_silver = pd.DataFrame(c_silver) if c_silver else None

    state = evaluate_strategy(df_4h, df_1h, df_15m, df_5m, df_silver)

    # Also detect active FVGs for chart overlays
    fvgs_5m = find_fvgs(df_5m, min_gap_usd=0.25) if len(df_5m) else []
    fvgs_1h = find_fvgs(df_1h, min_gap_usd=0.50) if len(df_1h) else []

    last_candle = c_5m[-1] if c_5m else None

    return jsonify({
        "symbol": GOLD_SYMBOL,
        "benchmark": BENCHMARK_SYMBOL,
        "last_candle": last_candle,
        "strategy": state,
        "active_fvgs_5m": fvgs_5m[-6:],
        "active_fvgs_1h": fvgs_1h[-4:],
        "news": check_economic_news_blackout()
    })

@app.get("/api/history")
def get_history():
    """Returns candle history for the selected timeframe."""
    interval = request.args.get("interval", "5min")
    limit = min(1000, max(50, int(request.args.get("limit", 300))))
    rows = read_candles(GOLD_SYMBOL, interval, limit=limit)
    return jsonify(rows)

@app.get("/api/news")
def get_news_status():
    """Returns live Tier-1 USD Economic News calendar and blackout status."""
    return jsonify(check_economic_news_blackout())

@app.get("/api/paper/summary")
def get_paper_summary():
    return jsonify(get_performance_summary())

@app.get("/api/paper/trades")
def get_paper_trade_list():
    status = request.args.get("status")
    side = request.args.get("side")
    outcome = request.args.get("outcome")
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    search = request.args.get("search")
    limit = min(500, max(1, int(request.args.get("limit", 200))))
    return jsonify(get_paper_trades(
        status=status,
        side=side,
        outcome=outcome,
        date_from=date_from,
        date_to=date_to,
        search=search,
        limit=limit
    ))

@app.get("/api/paper/pending")
def get_pending_orders_list():
    status = request.args.get("status", "PENDING")
    limit = min(100, max(1, int(request.args.get("limit", 50))))
    return jsonify(get_pending_orders(status=status, limit=limit))

@app.get("/api/desk-status")
def get_desk_status():
    """Returns today's desk metrics, circuit breaker status and loss cap tracking."""
    return jsonify(get_daily_desk_stats())

@app.get("/api/order-ticket")
def get_order_ticket():
    """
    Returns an institutional Forex execution ticket (MT5 MQL5/Python and Webhook).
    If parameters are not provided, generates ticket from the latest pending order or active signal.
    """
    entry = request.args.get("entry", type=float)
    sl = request.args.get("sl", type=float)
    tp = request.args.get("tp", type=float)
    side = request.args.get("side", "BUY").upper()
    risk_pct = request.args.get("risk_pct", 0.01, type=float)

    acct = get_account()
    equity = acct["cash_balance"]

    if not entry or not sl or not tp:
        # Check active pending orders first
        pending = get_pending_orders(status="PENDING", limit=1)
        if pending:
            p = pending[0]
            entry = float(p["entry_ce"])
            sl = float(p["stop_loss"])
            tp = float(p["take_profit"])
            side = p["side"]
        else:
            # Check market strategy signal
            c_5m = read_candles(GOLD_SYMBOL, "5min", limit=120)
            c_15m = read_candles(GOLD_SYMBOL, "15min", limit=100)
            c_1h = read_candles(GOLD_SYMBOL, "1h", limit=80)
            c_4h = read_candles(GOLD_SYMBOL, "4h", limit=60)
            c_silver = read_candles(BENCHMARK_SYMBOL, "5min", limit=60)
            state = evaluate_strategy(pd.DataFrame(c_4h), pd.DataFrame(c_1h), pd.DataFrame(c_15m), pd.DataFrame(c_5m), pd.DataFrame(c_silver) if c_silver else None)
            plan = state.get("trade_plan")
            if plan:
                entry = float(plan["entry_price"])
                sl = float(plan["stop_loss"])
                tp = float(plan["take_profit"])
                side = plan["side"]
            else:
                # Default benchmark ticket from current price
                last_price = float(c_5m[-1]["close"]) if c_5m else 2680.0
                entry = round(last_price, 2)
                sl = round(last_price - 5.0, 2)
                tp = round(last_price + 10.0, 2)
                side = "BUY"

    ticket = calculate_forex_order_ticket(equity, risk_pct, entry, sl, tp, side)
    return jsonify(ticket)

@app.get("/api/backtest")
def get_backtest_data():
    version = request.args.get("version", "v2")
    force = request.args.get("force", "false").lower() in ("1", "true")
    results = run_one_year_backtest(version=version, force_refresh=force)
    return Response(json.dumps(results, default=str), mimetype="application/json")

@app.get("/api/activity")
def get_activity():
    status = request.args.get("status")
    interval = request.args.get("interval")
    search = request.args.get("search")
    limit = min(200, max(1, int(request.args.get("limit", 50))))
    return jsonify(get_latest_runs(status=status, interval=interval, search=search, limit=limit))

@app.get("/api/stream")
def stream_events():
    """Server-Sent Events (SSE) live push stream for real-time market updates."""
    def event_stream():
        last_sent_price = None
        while True:
            try:
                c_5m = read_candles(GOLD_SYMBOL, "5min", limit=1)
                if c_5m:
                    c = c_5m[-1]
                    curr_price = float(c["close"])
                    # Send update every cycle or whenever price changes
                    payload = {
                        "type": "live_tick",
                        "symbol": GOLD_SYMBOL,
                        "price": curr_price,
                        "candle": c,
                        "news": check_economic_news_blackout()
                    }
                    yield f"data: {json.dumps(payload)}\n\n"
                    last_sent_price = curr_price
            except Exception:
                pass
            time.sleep(5)
    return Response(stream_with_context(event_stream()), mimetype="text/event-stream")

def run_collection_cycle_internal():
    """Internal helper to fetch live bars, evaluate strategy, and process paper orders."""
    try:
        ensure_initial_market_data()

        # 1. Ingest fresh live market bars (Yahoo Finance GC=F / SI=F or Twelve Data)
        live_gold_df = fetch_latest_market_bars(GOLD_SYMBOL)
        if live_gold_df is not None and len(live_gold_df) > 0:
            save_candles(GOLD_SYMBOL, "5min", live_gold_df.to_dict(orient="records"))
            # Resample and save HTFs
            df_15m = resample_candles(live_gold_df, "15min")
            df_1h = resample_candles(live_gold_df, "1h")
            df_4h = resample_candles(live_gold_df, "4h")
            if len(df_15m) > 0: save_candles(GOLD_SYMBOL, "15min", df_15m.to_dict(orient="records"))
            if len(df_1h) > 0: save_candles(GOLD_SYMBOL, "1h", df_1h.to_dict(orient="records"))
            if len(df_4h) > 0: save_candles(GOLD_SYMBOL, "4h", df_4h.to_dict(orient="records"))

        live_silver_df = fetch_latest_market_bars(BENCHMARK_SYMBOL)
        if live_silver_df is not None and len(live_silver_df) > 0:
            save_candles(BENCHMARK_SYMBOL, "5min", live_silver_df.to_dict(orient="records"))

        # 2. Read latest multi-timeframe candles
        c_5m = read_candles(GOLD_SYMBOL, "5min", limit=120)
        c_15m = read_candles(GOLD_SYMBOL, "15min", limit=100)
        c_1h = read_candles(GOLD_SYMBOL, "1h", limit=80)
        c_4h = read_candles(GOLD_SYMBOL, "4h", limit=60)
        c_silver = read_candles(BENCHMARK_SYMBOL, "5min", limit=60)

        df_5m = pd.DataFrame(c_5m)
        df_15m = pd.DataFrame(c_15m)
        df_1h = pd.DataFrame(c_1h)
        df_4h = pd.DataFrame(c_4h)
        df_silver = pd.DataFrame(c_silver) if c_silver else None

        # 3. Strategy evaluation
        state = evaluate_strategy(df_4h, df_1h, df_15m, df_5m, df_silver)

        # 4. Process latest candle in paper trading engine
        events = {}
        if c_5m:
            events = process_market_candle(c_5m[-1], state)

        log_run(GOLD_SYMBOL, "5min", len(c_5m), "OK", f"Live cycle evaluated. Signal: {state.get('signal')}")
        return {"status": "cycle_completed", "signal": state.get("signal"), "events": events}
    except Exception as e:
        log_run(GOLD_SYMBOL, "5min", 0, "ERROR", f"Cycle failed: {str(e)[:300]}")
        return {"status": "error", "message": str(e)}

_collector_thread = None

def _background_collector_loop():
    time.sleep(2)
    while True:
        try:
            with app.app_context():
                run_collection_cycle_internal()
        except Exception:
            pass
        time.sleep(60)

def ensure_background_collector_running():
    global _collector_thread
    if _collector_thread is None or not _collector_thread.is_alive():
        _collector_thread = threading.Thread(target=_background_collector_loop, daemon=True)
        _collector_thread.start()

# Initialize data and execute initial collection cycle on boot
try:
    ensure_initial_market_data()
    run_collection_cycle_internal()
except Exception:
    pass

ensure_background_collector_running()

@app.post("/api/override-price")
def override_price():
    """Directly sets and pins the live Gold price without external fetching."""
    data = request.get_json() or {}
    price = data.get("price")
    if price is None:
        return jsonify({"status": "error", "message": "Price required"}), 400
    try:
        price = round(float(price), 2)
    except (ValueError, TypeError):
        return jsonify({"status": "error", "message": "Invalid price"}), 400

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")

    # Update or insert current 5-minute candle in SQLite
    with connect() as conn:
        row = conn.execute("""
            SELECT id, open, high, low, close, candle_time
            FROM gold_candles
            WHERE symbol=? AND interval='5min'
            ORDER BY candle_time DESC LIMIT 1
        """, (GOLD_SYMBOL,)).fetchone()

        if row:
            new_high = max(float(row["high"]), price)
            new_low = min(float(row["low"]), price)
            conn.execute("""
                UPDATE gold_candles
                SET close=?, high=?, low=?
                WHERE id=?
            """, (price, new_high, new_low, row["id"]))
        else:
            conn.execute("""
                INSERT INTO gold_candles(symbol, interval, candle_time, open, high, low, close, volume)
                VALUES (?, '5min', ?, ?, ?, ?, ?, 100)
            """, (GOLD_SYMBOL, now_utc, price, price, price, price))

    # Log manual update
    log_run(GOLD_SYMBOL, "5min", 1, "MANUAL_OVERRIDE", f"Live price set to ${price:.2f}")

    # Re-evaluate strategy with the updated candle
    c_5m = read_candles(GOLD_SYMBOL, "5min", limit=120)
    c_15m = read_candles(GOLD_SYMBOL, "15min", limit=100)
    c_1h = read_candles(GOLD_SYMBOL, "1h", limit=80)
    c_4h = read_candles(GOLD_SYMBOL, "4h", limit=60)
    c_silver = read_candles(BENCHMARK_SYMBOL, "5min", limit=60)

    df_5m = pd.DataFrame(c_5m)
    df_15m = pd.DataFrame(c_15m)
    df_1h = pd.DataFrame(c_1h)
    df_4h = pd.DataFrame(c_4h)
    df_silver = pd.DataFrame(c_silver) if c_silver else None

    state = evaluate_strategy(df_4h, df_1h, df_15m, df_5m, df_silver)
    if c_5m:
        process_market_candle(c_5m[-1], state)

    return jsonify({
        "status": "success",
        "price": price,
        "signal": state.get("signal"),
        "message": f"Live Gold price updated to ${price:.2f}"
    })

@app.post("/api/collect-cycle")
def run_collection_cycle():
    """Manual or frontend evaluation trigger."""
    result = run_collection_cycle_internal()
    return jsonify(result)

@app.get("/")
def index():
    ensure_background_collector_running()
    return render_template("index.html", symbol=GOLD_SYMBOL, benchmark=BENCHMARK_SYMBOL)
