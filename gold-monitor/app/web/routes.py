"""Flask Web Application & REST API for Gold SMC Strategy Monitor."""
import os
import json
import time
import threading
import pandas as pd
from datetime import datetime, timezone, timedelta
from flask import Flask, render_template, jsonify, request, Response, stream_with_context
from app.config import (
    GOLD_SYMBOL, BENCHMARK_SYMBOL, WEB_HOST, WEB_PORT
)
from app.database.db import (
    init_db, connect, read_candles, save_candles, log_run,
    get_latest_runs, get_account, get_paper_trades,
    get_pending_orders, get_daily_desk_stats, get_engine_state, set_engine_state
)
from app.api.market_data import resample_candles, fetch_live_yahoo_bars
from app.api.spot_feed import fetch_spot_bars
from app.api.live_store import PRICE_BASIS, save_gold_timeframes as _save_gold_timeframes, switch_to_spot_if_needed as _switch_to_spot_if_needed
from app.config import TWELVE_DATA_API_KEY, RUN_COLLECTOR_IN_WEB
from app.smc.strategy import evaluate_strategy
from app.smc.fvg import find_fvgs
from app.smc.news import check_economic_news_blackout
from app.paper_trading.engine import (
    process_market_candle, process_closed_candles, get_performance_summary,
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
    """Seeds the database with real spot Gold & Silver 5M candles if empty. Never seeds fake candles."""
    init_db()
    if not _switch_to_spot_if_needed():
        return
    if read_candles(GOLD_SYMBOL, "5min", limit=1):
        return

    gold = fetch_spot_bars(GOLD_SYMBOL, range_period="5d")
    if not gold:
        log_run(GOLD_SYMBOL, "ALL_TIMEFRAMES", 0, "ERROR", "No spot gold data available; dashboard stays empty until the feed responds")
        return
    _save_gold_timeframes(gold["df"])
    silver = fetch_spot_bars(BENCHMARK_SYMBOL, range_period="5d")
    if silver:
        save_candles(BENCHMARK_SYMBOL, "5min", silver["df"].to_dict(orient="records"))
    basis_note = f", basis {gold['basis']['basis']}" if gold.get("basis") else ""
    log_run(GOLD_SYMBOL, "ALL_TIMEFRAMES", len(gold["df"]), "OK",
            f"Initialized spot candles from {gold['source']}{basis_note} ({len(gold['df'])} bars, close=${gold['df'].iloc[-1]['close']})")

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
    if not c_5m or not c_15m:
        return jsonify({"symbol": GOLD_SYMBOL, "benchmark": BENCHMARK_SYMBOL, "last_candle": None,
                        "strategy": None, "active_fvgs_5m": [], "active_fvgs_1h": [],
                        "news": check_economic_news_blackout(), "status": "NO_SPOT_DATA"})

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

        if get_engine_state("price_basis") != PRICE_BASIS:
            return {"status": "waiting_for_spot_switch", "signal": None, "events": []}

        # 1. Ingest fresh spot bars. With a Twelve Data key, fetch only when a new 5M candle can have
        #    closed, so polling every minute stays inside the free plan (about 576 requests a day).
        latest = read_candles(GOLD_SYMBOL, "5min", limit=1)
        due = True
        if TWELVE_DATA_API_KEY and latest:
            last_open = datetime.strptime(latest[-1]["datetime"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            due = datetime.now(timezone.utc) >= last_open + timedelta(minutes=5)
        # After downtime, fetch far enough back to replay every missed candle
        last_done = get_engine_state("last_processed_candle")
        gap_hours = 0.0
        if last_done:
            gap_hours = (datetime.now(timezone.utc) - datetime.strptime(last_done[:19], "%Y-%m-%dT%H:%M:%S")
                         .replace(tzinfo=timezone.utc)).total_seconds() / 3600.0
        fetch_range = "1d" if gap_hours < 20 else ("5d" if gap_hours < 110 else "1mo")
        source = "SKIPPED_NOT_DUE"
        if due:
            gold = fetch_spot_bars(GOLD_SYMBOL, range_period=fetch_range)
            if gold:
                _save_gold_timeframes(gold["df"])
                source = gold["source"]
            else:
                source = "UNAVAILABLE"
            silver = fetch_spot_bars(BENCHMARK_SYMBOL, range_period=fetch_range)
            if silver:
                save_candles(BENCHMARK_SYMBOL, "5min", silver["df"].to_dict(orient="records"))

        # 2. Read enough candles to replay the whole gap plus each timeframe's lookback
        gap_bars = int(gap_hours * 12) + 1
        c_5m = read_candles(GOLD_SYMBOL, "5min", limit=min(12000, gap_bars + 120))
        c_15m = read_candles(GOLD_SYMBOL, "15min", limit=min(4000, gap_bars // 3 + 100))
        c_1h = read_candles(GOLD_SYMBOL, "1h", limit=min(1000, gap_bars // 12 + 80))
        c_4h = read_candles(GOLD_SYMBOL, "4h", limit=min(300, gap_bars // 48 + 60))
        c_silver = read_candles(BENCHMARK_SYMBOL, "5min", limit=min(12000, gap_bars + 60))

        # 3. Strategy + paper engine on each newly CLOSED 5M candle (never the forming one, never twice)
        cycle = process_closed_candles(c_5m, c_15m, c_1h, c_4h, c_silver)
        signal = cycle["state"].get("signal") if cycle["processed"] else "NO_NEW_CLOSED_CANDLE"

        if cycle.get("gap_unfilled"):
            g = cycle["gap_unfilled"]
            log_run(GOLD_SYMBOL, "5min", 0, "WARN",
                    f"Data gap {g['from']} -> {g['to']}: candles unavailable, stops/targets in that window not checked")
        log_run(GOLD_SYMBOL, "5min", len(c_5m), "OK",
                f"Live cycle ({source}): {cycle['processed']} closed candle(s) processed. Signal: {signal}")
        return {"status": "cycle_completed", "signal": signal, "events": cycle["events"]}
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
    if not RUN_COLLECTOR_IN_WEB:
        return  # the collector runs as its own service
    if _collector_thread is None or not _collector_thread.is_alive():
        _collector_thread = threading.Thread(target=_background_collector_loop, daemon=True)
        _collector_thread.start()

# Initialize data and execute initial collection cycle on boot (only when this process is the collector)
if RUN_COLLECTOR_IN_WEB:
    try:
        ensure_initial_market_data()
        run_collection_cycle_internal()
    except Exception:
        pass

ensure_background_collector_running()

@app.post("/api/collect-cycle")
def run_collection_cycle():
    """Manual or frontend evaluation trigger."""
    result = run_collection_cycle_internal()
    return jsonify(result)

@app.get("/")
def index():
    ensure_background_collector_running()
    return render_template("index.html", symbol=GOLD_SYMBOL, benchmark=BENCHMARK_SYMBOL)
