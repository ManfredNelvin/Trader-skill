"""Automated Paper Trading Engine for Gold SMC Strategy.
Includes:
- Pending limit order queue at the 50% CE with a 16-candle TTL (fills from the next closed candle)
- Dynamic Step-Ladder Trailing Stop Ratchet (+0.75R at +1.4R, +1.25R at +2.0R, etc.)
- Desk Daily Loss Circuit Breaker (halts on 2 consecutive losses or -2% daily DD)
- NY AM Cash Open Volatility Filter (13:20-14:10 UTC)
- Institutional Forex Lot Sizing & MT5/Webhook Order Ticket Generator
"""
import bisect
import json
import logging
import math
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
from app.config import (
    INITIAL_CAPITAL, RISK_PER_TRADE_PCT, MAX_OPEN_POSITIONS,
    MAX_LEVERAGE, GOLD_SPREAD_USD, GOLD_SYMBOL,
    MAX_DAILY_LOSS_PCT, MAX_DAILY_LOSSES, PENDING_ORDER_TTL_BARS,
    FOREX_OUNCES_PER_LOT, MIN_LOT, COMMISSION_PER_LOT_RT, STOP_SLIPPAGE_USD,
    EXECUTION_SPREAD_USD
)
from app.database.db import (
    connect, init_db, get_account, update_account_balance,
    get_paper_trades, create_pending_order, get_pending_orders,
    update_pending_order, get_daily_desk_stats
)

logger = logging.getLogger(__name__)

def calculate_forex_order_ticket(
    equity: float,
    risk_pct: float,
    entry: float,
    sl: float,
    tp: float,
    side: str
) -> Dict[str, Any]:
    """
    Computes institutional Forex contract specs (lots, pip risk, dollar risk)
    and formats instant MT5 Python code and Webhook payloads.
    In Forex Gold (XAU/USD):
      - 1.00 Standard Lot = 100 troy ounces.
      - 0.10 Mini Lot     = 10 troy ounces.
      - 0.01 Micro Lot    = 1 troy ounce.
      - $1.00 move on 1.00 lot = $100.00.
    """
    risk_usd = equity * risk_pct
    dist_usd = abs(entry - sl)
    if dist_usd <= 0.01:
        return {}

    pips_risk = dist_usd * 10.0      # 1 pip = $0.10 in gold
    points_risk = dist_usd * 100.0   # 1 point = $0.01 in gold
    units_oz = risk_usd / dist_usd
    standard_lots = max(0.01, round(units_oz / FOREX_OUNCES_PER_LOT, 2))

    rr_ratio = abs(tp - entry) / dist_usd if dist_usd > 0 else 0.0
    projected_profit_usd = rr_ratio * risk_usd

    mt5_code = (
        f"# MetaTrader 5 Execution Ticket for XAUUSD ({side})\n"
        f"import MetaTrader5 as mt5\n\n"
        f"if not mt5.initialize():\n"
        f"    raise RuntimeError('MT5 initialization failed')\n\n"
        f"request = {{\n"
        f"    'action': mt5.TRADE_ACTION_PENDING,\n"
        f"    'symbol': 'XAUUSD',\n"
        f"    'volume': {standard_lots:.2f},\n"
        f"    'type': mt5.ORDER_TYPE_BUY_LIMIT if '{side}' == 'BUY' else mt5.ORDER_TYPE_SELL_LIMIT,\n"
        f"    'price': {entry:.2f},\n"
        f"    'sl': {sl:.2f},\n"
        f"    'tp': {tp:.2f},\n"
        f"    'deviation': 25,\n"
        f"    'magic': 777001,\n"
        f"    'comment': 'Gold_SMC_7Gate',\n"
        f"    'type_time': mt5.ORDER_TIME_GTC,\n"
        f"    'type_filling': mt5.ORDER_FILLING_RETURN,\n"
        f"}}\n"
        f"order_result = mt5.order_send(request)\n"
        f"print('MT5 Order Result:', order_result)\n"
    )

    webhook_payload = {
        "strategy": "Gold_SMC_Institutional_7Gate",
        "action": side,
        "symbol": "XAUUSD",
        "lots": standard_lots,
        "entry_price": round(entry, 2),
        "stop_loss": round(sl, 2),
        "take_profit": round(tp, 2),
        "risk_usd": round(risk_usd, 2),
        "rr_ratio": round(rr_ratio, 2),
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

    return {
        "side": side,
        "entry": round(entry, 2),
        "stop_loss": round(sl, 2),
        "take_profit": round(tp, 2),
        "risk_usd": round(risk_usd, 2),
        "risk_distance_usd": round(dist_usd, 2),
        "pips_risk": round(pips_risk, 1),
        "points_risk": round(points_risk, 0),
        "units_oz": round(units_oz, 2),
        "standard_lots": standard_lots,
        "rr_ratio": round(rr_ratio, 2),
        "projected_profit_usd": round(projected_profit_usd, 2),
        "mt5_snippet": mt5_code,
        "webhook_payload": webhook_payload
    }

def _calculate_position_size(equity: float, fill_price: float, sl: float) -> tuple[float, float]:
    """Ounces to trade at the actual fill and the dollar risk that implies.

    Rounds DOWN to the broker's lot step (MIN_LOT x 100 oz = 1 oz), so a trade never
    risks more than RISK_PER_TRADE_PCT. Returns (0, 0) when even one lot step is too big.
    """
    risk_dist = abs(fill_price - sl)
    if risk_dist <= 0.20 or fill_price <= 0:
        return 0.0, 0.0
    step_oz = FOREX_OUNCES_PER_LOT * MIN_LOT
    by_risk = (equity * RISK_PER_TRADE_PCT) / risk_dist
    by_leverage = (equity * MAX_LEVERAGE) / fill_price
    units = math.floor(min(by_risk, by_leverage) / step_oz + 1e-9) * step_oz
    units = round(units, 4)
    if units <= 0:
        return 0.0, 0.0
    return units, round(units * risk_dist, 2)


def _compute_trailing_sl(
    side: str,
    entry_price: float,
    current_sl: float,
    risk_dist: float,
    highest_r: float,
) -> float:
    """Progressive step-ladder trailing stop: +1.0R -> Breakeven, +1.4R -> +0.75R, +2.0R -> +1.25R, etc."""
    is_buy = side in ("BUY", "LONG")
    steps = (
        (3.0, 2.25),
        (2.5, 1.75),
        (2.0, 1.25),
        (1.4, 0.75),
    )
    target_sl = current_sl
    matched = False
    for r_thresh, lock_r in steps:
        if highest_r >= r_thresh:
            offset = lock_r * risk_dist
            target_sl = (entry_price + offset) if is_buy else (entry_price - offset)
            matched = True
            break
    if not matched and highest_r >= 1.0:
        target_sl = (entry_price + GOLD_SPREAD_USD) if is_buy else (entry_price - GOLD_SPREAD_USD)

    if is_buy:
        return target_sl if target_sl > current_sl else current_sl
    return target_sl if target_sl < current_sl else current_sl


def _get_last_processed_candle() -> Optional[str]:
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS gold_engine_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = conn.execute("SELECT value FROM gold_engine_state WHERE key='last_processed_candle'").fetchone()
    return row[0] if row else None


def _set_last_processed_candle(candle_time: str) -> None:
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS gold_engine_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("""
            INSERT INTO gold_engine_state (key, value) VALUES ('last_processed_candle', ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (candle_time,))


def _commission(units: float) -> float:
    return (units / FOREX_OUNCES_PER_LOT) * COMMISSION_PER_LOT_RT


def _close_trade(t: Dict[str, Any], c_time: str, exit_price: float, exit_reason: str,
                 closed_events: List[Dict[str, Any]]) -> None:
    is_buy = t["side"] in ("BUY", "LONG")
    units = float(t["units"])
    entry_price = float(t["entry_price"])
    commission = _commission(units)
    pnl = ((exit_price - entry_price) if is_buy else (entry_price - exit_price)) * units - commission
    risk = float(t["risk_usd"] or 0.0)
    r_mult = pnl / risk if risk > 0 else 0.0
    with connect() as conn:
        conn.execute("""
            UPDATE gold_paper_trades
            SET status='CLOSED', exit_time=?, exit_price=?, exit_reason=?, pnl_usd=?, r_multiple=?
            WHERE id=? AND status='OPEN'
        """, (c_time, round(exit_price, 3), exit_reason, pnl, r_mult, t["id"]))
    update_account_balance(pnl)
    closed_events.append({"id": t["id"], "reason": exit_reason, "pnl": round(pnl, 2), "r": round(r_mult, 2),
                          "commission": round(commission, 2)})


def _stop_exit_price(is_buy: bool, sl: float, bid_open: float, ask_open: float) -> float:
    """Stops fill at the stop or, when the candle gaps through it, at the open; plus slippage."""
    if is_buy:
        return min(bid_open, sl) - STOP_SLIPPAGE_USD
    return max(ask_open, sl) + STOP_SLIPPAGE_USD


def _open_trade_from_pending(
    p: Dict[str, Any],
    c_time: str,
    fill_price: float,
    opened_events: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Turns a pending limit order into an open paper trade, sized from the actual fill price."""
    p_id = p["id"]
    p_side = p["side"]
    sl = float(p["stop_loss"])
    tp = float(p["take_profit"])
    acct = get_account()
    units, risk_usd = _calculate_position_size(float(acct["cash_balance"]), fill_price, sl)
    if units <= 0:
        update_pending_order(p_id, status="CANCELLED_MIN_LOT", bars_remaining=p["bars_remaining"])
        return None

    update_pending_order(p_id, status="FILLED", fill_time=c_time, fill_price=fill_price,
                         bars_remaining=p["bars_remaining"])
    setup_json = json.dumps(p.get("setup_details") or {}, default=str)
    with connect() as conn:
        cur = conn.execute("""
            INSERT INTO gold_paper_trades (
                symbol, side, status, entry_time, entry_price, units,
                stop_loss, take_profit, risk_usd, setup_details,
                initial_stop_loss, highest_r_reached, created_at
            )
            VALUES (?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, 0.0, datetime('now'))
        """, (
            GOLD_SYMBOL, p_side, c_time, fill_price, units,
            sl, tp, risk_usd, setup_json, sl
        ))
        new_trade_id = cur.lastrowid
    opened_events.append({
        "id": new_trade_id, "side": p_side, "price": fill_price,
        "units": units, "source": "LIMIT_ORDER_FILL"
    })
    return {"id": new_trade_id, "side": p_side, "entry_price": fill_price, "units": units,
            "stop_loss": sl, "risk_usd": risk_usd}


def process_market_candle(candle: Dict[str, Any], signal_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Call once for each CLOSED 5M candle, in time order. Mirrors what a broker would do:
    1. Open trades: stop and target are checked with the stop in force when the candle opened.
       If the candle reaches both, the stop wins. Trailing-stop moves apply from the next candle.
    2. Pending limit orders (placed on an earlier candle) fill at their single price: buy limits
       on the ASK, sell limits on the BID. A stop reached on the fill candle closes the trade at a loss.
    3. A new signal only queues a limit order. It can fill from the next candle, never on the
       candle that produced it.
    Prices in `candle` are treated as BID; ASK = BID + EXECUTION_SPREAD_USD.
    A candle at or before the last processed one is ignored, so repeated polling is harmless.
    """
    init_db()
    c_time = candle["datetime"]
    closed_events: List[Dict[str, Any]] = []
    opened_events: List[Dict[str, Any]] = []
    ratchet_events: List[Dict[str, Any]] = []
    pending_events: List[Dict[str, Any]] = []

    def result(blocked_reason: Optional[str] = None) -> Dict[str, Any]:
        return {
            "closed": closed_events, "opened": opened_events,
            "ratchets": ratchet_events, "pending": pending_events,
            "blocked_reason": blocked_reason
        }

    last = _get_last_processed_candle()
    if last is not None and c_time <= last:
        return result(f"CANDLE_ALREADY_PROCESSED ({c_time})")
    _set_last_processed_candle(c_time)

    spread = EXECUTION_SPREAD_USD
    bid_o, bid_h, bid_l = float(candle["open"]), float(candle["high"]), float(candle["low"])
    ask_o, ask_h, ask_l = bid_o + spread, bid_h + spread, bid_l + spread

    # -------------------------------------------------------------
    # 1. Open positions (step-ladder trailing stop)
    # -------------------------------------------------------------
    with connect() as conn:
        open_trades = [dict(r) for r in conn.execute("SELECT * FROM gold_paper_trades WHERE status='OPEN'").fetchall()]

    for t in open_trades:
        side = t["side"]
        is_buy = side in ("BUY", "LONG")
        entry_price = float(t["entry_price"])
        sl = float(t["stop_loss"])
        tp = float(t["take_profit"])
        units = float(t["units"])
        initial_sl = float(t.get("initial_stop_loss") or sl)
        highest_r = float(t.get("highest_r_reached") or 0.0)
        risk_dist = abs(entry_price - initial_sl)
        if risk_dist <= 0.01:
            risk_dist = float(t.get("risk_usd") or 100.0) / units if units > 0 else 1.0

        # Longs close on the BID, shorts close on the ASK
        hit_sl = (bid_l <= sl) if is_buy else (ask_h >= sl)
        hit_tp = (bid_h >= tp) if is_buy else (ask_l <= tp)
        trailed = (sl > initial_sl) if is_buy else (sl < initial_sl)

        if hit_sl:
            reason = "TRAILING_STOP_LOCK" if trailed else "STOP_LOSS"
            if hit_tp:
                reason += " (Pessimistic tie-breaker)"
            _close_trade(t, c_time, _stop_exit_price(is_buy, sl, bid_o, ask_o), reason, closed_events)
            continue
        if hit_tp:
            _close_trade(t, c_time, tp, "TAKE_PROFIT", closed_events)
            continue

        candle_r = ((bid_h - entry_price) if is_buy else (entry_price - ask_l)) / risk_dist if risk_dist > 0 else 0.0
        new_highest_r = max(highest_r, candle_r)
        new_sl = _compute_trailing_sl(side, entry_price, sl, risk_dist, new_highest_r)
        sl_moved = (new_sl > sl) if is_buy else (new_sl < sl)
        if sl_moved or new_highest_r > highest_r:
            with connect() as conn:
                conn.execute("""
                    UPDATE gold_paper_trades
                    SET stop_loss=?, highest_r_reached=?
                    WHERE id=? AND status='OPEN'
                """, (new_sl, new_highest_r, t["id"]))
        if sl_moved:
            ratchet_events.append({
                "id": t["id"], "side": side, "new_sl": round(new_sl, 2), "highest_r": round(new_highest_r, 2)
            })

    # -------------------------------------------------------------
    # 2. Pending limit orders: one price (the 50% CE), filled like a real resting order
    # -------------------------------------------------------------
    for p in get_pending_orders(status="PENDING"):
        p_id = p["id"]
        is_buy = p["side"] in ("BUY", "LONG")
        entry_ce = float(p["entry_ce"])
        sl = float(p["stop_loss"])

        if p["bars_remaining"] <= 0:
            update_pending_order(p_id, status="EXPIRED", bars_remaining=0)
            continue

        touched = (ask_l <= entry_ce) if is_buy else (bid_h >= entry_ce)
        if not touched:
            update_pending_order(p_id, status="PENDING", bars_remaining=p["bars_remaining"] - 1)
            continue

        with connect() as conn:
            current_open = conn.execute("SELECT COUNT(*) FROM gold_paper_trades WHERE status='OPEN'").fetchone()[0]
        if current_open >= MAX_OPEN_POSITIONS:
            update_pending_order(p_id, status="PENDING", bars_remaining=p["bars_remaining"] - 1)
            continue

        # A candle that opens beyond the limit fills at the open, which is the better price
        fill_price = min(ask_o, entry_ce) if is_buy else max(bid_o, entry_ce)
        trade = _open_trade_from_pending(p, c_time, round(fill_price, 3), opened_events)
        if trade is None:
            continue

        # The limit sits between price and the stop, so a stop reached on this candle came after the fill.
        # No target is credited on the fill candle: we cannot know it came after the fill.
        stopped = (bid_l <= sl) if is_buy else (ask_h >= sl)
        if stopped:
            _close_trade(trade, c_time, _stop_exit_price(is_buy, sl, bid_o, ask_o),
                         "STOP_LOSS (same candle as fill)", closed_events)

    # -------------------------------------------------------------
    # 3. New signal: queue a limit order for the following candles
    # -------------------------------------------------------------
    plan = signal_result.get("trade_plan")
    sig = signal_result.get("signal")
    if not (plan and sig in ("BULLISH_ENTRY", "BEARISH_ENTRY")):
        return result()

    desk_stats = get_daily_desk_stats(c_time[:10] if c_time else None)
    if desk_stats["circuit_breaker_active"]:
        blocked_reason = f"CIRCUIT_BREAKER: {desk_stats['breaker_reason']}"
        logger.warning(f"Trade blocked: {blocked_reason}")
        return result(blocked_reason)

    try:
        hour, minute = int(c_time[11:13]), int(c_time[14:16])
        if (hour == 13 and minute >= 20) or (hour == 14 and minute <= 10):
            blocked_reason = "NY_EQUITY_OPEN_SHAKEOUT (13:20-14:10 UTC volatility spike)"
            logger.info(f"Trade skipped: {blocked_reason}")
            return result(blocked_reason)
    except (ValueError, IndexError):
        pass

    ce_50 = float(plan["entry_price"])
    sl = float(plan["stop_loss"])
    tp = float(plan["take_profit"])
    side = plan["side"]
    boundary = float(plan.get("fvg_top" if side == "BUY" else "fvg_bottom") or ce_50)

    with connect() as conn:
        existing_setup = conn.execute("""
            SELECT COUNT(*) FROM gold_pending_orders
            WHERE symbol=? AND side=? AND (created_time=? OR ABS(entry_ce - ?) < 0.05)
        """, (GOLD_SYMBOL, side, c_time, ce_50)).fetchone()[0]
        existing_trade = conn.execute("""
            SELECT COUNT(*) FROM gold_paper_trades
            WHERE symbol=? AND side=? AND (entry_time=? OR (status='OPEN' AND ABS(stop_loss - ?) < 0.05))
        """, (GOLD_SYMBOL, side, c_time, sl)).fetchone()[0]
        if existing_setup > 0 or existing_trade > 0:
            blocked_reason = f"DUPLICATE_SETUP_ALREADY_ACTIVE (Candle {c_time} @ ${ce_50:.2f})"
            logger.info(f"Signal deduplicated: {blocked_reason}")
            return result(blocked_reason)
        current_open = conn.execute("SELECT COUNT(*) FROM gold_paper_trades WHERE status='OPEN'").fetchone()[0]
        existing_pending = conn.execute("SELECT COUNT(*) FROM gold_pending_orders WHERE status='PENDING'").fetchone()[0]

    if current_open + existing_pending >= MAX_OPEN_POSITIONS:
        return result("MAX_OPEN_POSITIONS_REACHED")

    acct = get_account()
    units, risk_usd = _calculate_position_size(float(acct["cash_balance"]), ce_50, sl)
    if units <= 0:
        return result("BELOW_MIN_LOT (stop too wide for 1% risk at the smallest lot)")

    order_id = create_pending_order(
        symbol=GOLD_SYMBOL,
        side=side,
        created_time=c_time,
        entry_ce=ce_50,
        fvg_boundary=boundary,
        stop_loss=sl,
        take_profit=tp,
        units=units,
        risk_usd=risk_usd,
        bars_remaining=PENDING_ORDER_TTL_BARS,
        setup_details=signal_result
    )
    pending_events.append({"id": order_id, "side": side, "entry_ce": ce_50, "units": units,
                           "ttl_bars": PENDING_ORDER_TTL_BARS})
    return result()


def _parse_utc(ts: str) -> datetime:
    return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def _closed_by(candles: List[Dict[str, Any]], span: timedelta, close_time: datetime) -> List[Dict[str, Any]]:
    """Candles that had finished by `close_time` (the one still forming is excluded)."""
    return [c for c in candles if _parse_utc(c["datetime"]) + span <= close_time]


class _ClosedIndex:
    """Sorted candles with their close times, for fast 'what had closed by time T' lookups."""

    def __init__(self, candles: List[Dict[str, Any]], span: timedelta):
        self.candles = sorted(candles, key=lambda c: c["datetime"])
        self.closes = [_parse_utc(c["datetime"]) + span for c in self.candles]

    def upto(self, close_time: datetime, lookback: int) -> List[Dict[str, Any]]:
        k = bisect.bisect_right(self.closes, close_time)
        return self.candles[max(0, k - lookback):k]


def process_closed_candles(
    c_5m: List[Dict[str, Any]],
    c_15m: List[Dict[str, Any]],
    c_1h: List[Dict[str, Any]],
    c_4h: List[Dict[str, Any]],
    c_silver: Optional[List[Dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Feeds every newly CLOSED 5M candle to the engine once, in order.

    After downtime every missed candle is replayed, so stops and targets hit while the
    collector was offline are still recorded. For each candle the strategy only sees
    candles (5M, 15M, 1H, 4H, silver) that had closed by then, exactly like the backtest.
    On the very first start only the latest closed candle is processed so old history
    is not replayed as live trades. `gap_unfilled` reports when the stored candles do
    not reach back to the last processed candle (data the feed could not supply).
    """
    import pandas as pd
    from app.smc.strategy import evaluate_strategy

    now = now or datetime.now(timezone.utc)
    five = timedelta(minutes=5)
    idx_5m = _ClosedIndex(c_5m, five)
    closed_5m = idx_5m.upto(now, len(idx_5m.candles))
    last = _get_last_processed_candle()
    new = [c for c in closed_5m if last is None or c["datetime"] > last]
    if last is None:
        new = new[-1:]

    gap_unfilled = None
    if last is not None and new and _parse_utc(closed_5m[0]["datetime"]) > _parse_utc(last) + five:
        gap_unfilled = {"from": last, "to": closed_5m[0]["datetime"]}
        logger.warning("Candles between %s and %s were not available: stops/targets in that window were not checked",
                       last, closed_5m[0]["datetime"])

    idx_15m = _ClosedIndex(c_15m, timedelta(minutes=15))
    idx_1h = _ClosedIndex(c_1h, timedelta(hours=1))
    idx_4h = _ClosedIndex(c_4h, timedelta(hours=4))
    idx_silver = _ClosedIndex(c_silver or [], five)

    state: Dict[str, Any] = {}
    events: List[Dict[str, Any]] = []
    for c in new:
        close_t = _parse_utc(c["datetime"]) + five
        silver = idx_silver.upto(close_t, 60)
        state = evaluate_strategy(
            pd.DataFrame(idx_4h.upto(close_t, 60)),
            pd.DataFrame(idx_1h.upto(close_t, 80)),
            pd.DataFrame(idx_15m.upto(close_t, 100)),
            pd.DataFrame(idx_5m.upto(close_t, 120)),
            pd.DataFrame(silver) if silver else None,
            current_time=_parse_utc(c["datetime"]),
        )
        ev = process_market_candle(c, state)
        ev["candle"] = c["datetime"]
        ev["signal"] = state.get("signal")
        events.append(ev)
    return {"processed": len(new), "events": events, "state": state, "gap_unfilled": gap_unfilled}


def get_performance_summary() -> Dict[str, Any]:
    """Computes comprehensive paper trading performance stats."""
    acct = get_account()
    trades = get_paper_trades(limit=500)
    closed = [t for t in trades if t["status"] == "CLOSED"]
    open_trades = [t for t in trades if t["status"] == "OPEN"]
    pending_orders = get_pending_orders(status="PENDING")

    wins = [t for t in closed if (t["pnl_usd"] or 0) > 0]
    losses = [t for t in closed if (t["pnl_usd"] or 0) <= 0]

    gross_profit = sum(t["pnl_usd"] for t in wins)
    gross_loss = abs(sum(t["pnl_usd"] for t in losses))

    win_rate = (len(wins) / len(closed) * 100.0) if closed else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (gross_profit if gross_profit > 0 else 1.0)
    avg_r = (sum(t.get("r_multiple", 0) or 0 for t in closed) / len(closed)) if closed else 0.0

    return {
        "initial_capital": acct["initial_capital"],
        "cash_balance": round(acct["cash_balance"], 2),
        "total_trades": len(closed),
        "open_positions": len(open_trades),
        "pending_orders": len(pending_orders),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(win_rate, 1),
        "profit_factor": round(profit_factor, 2),
        "gross_profit_usd": round(gross_profit, 2),
        "gross_loss_usd": round(gross_loss, 2),
        "net_pnl_usd": round(acct["cash_balance"] - acct["initial_capital"], 2),
        "average_r": round(avg_r, 2),
        "desk_stats": get_daily_desk_stats()
    }
