"""Automated Paper Trading Engine for Gold SMC Strategy.
Includes:
- Active Pending Limit Order Queue with 16-bar TTL (Two-Tier FVG Retracement Fill)
- Dynamic Step-Ladder Trailing Stop Ratchet (+0.75R at +1.4R, +1.25R at +2.0R, etc.)
- Desk Daily Loss Circuit Breaker (halts on 2 consecutive losses or -2% daily DD)
- NY AM Cash Open Volatility Filter (13:20-14:10 UTC)
- Institutional Forex Lot Sizing & MT5/Webhook Order Ticket Generator
"""
import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from app.config import (
    INITIAL_CAPITAL, RISK_PER_TRADE_PCT, MAX_OPEN_POSITIONS,
    MAX_LEVERAGE, GOLD_SPREAD_USD, GOLD_SYMBOL,
    MAX_DAILY_LOSS_PCT, MAX_DAILY_LOSSES, PENDING_ORDER_TTL_BARS,
    FOREX_OUNCES_PER_LOT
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

def process_market_candle(candle: Dict[str, Any], signal_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Called whenever a new closed 5M candle arrives.
    1. Manages open trades with dynamic progressive trailing stop and evaluates SL/TP.
    2. Checks pending limit orders queue for fills or TTL expirations.
    3. If a new valid signal fired, checks desk circuit breakers & queues a new pending limit order.
    """
    init_db()
    c_time = candle["datetime"]
    c_open = float(candle["open"])
    c_high = float(candle["high"])
    c_low = float(candle["low"])
    c_close = float(candle["close"])

    closed_events = []
    opened_events = []
    ratchet_events = []
    pending_events = []

    # -------------------------------------------------------------
    # 1. Evaluate Open Positions (With Progressive Step-Ladder Trailing Stop)
    # -------------------------------------------------------------
    with connect() as conn:
        open_rows = conn.execute("SELECT * FROM gold_paper_trades WHERE status='OPEN'").fetchall()
        open_trades = [dict(r) for r in open_rows]

    for t in open_trades:
        side = t["side"]
        entry_price = float(t["entry_price"])
        sl = float(t["stop_loss"])
        tp = float(t["take_profit"])
        units = float(t["units"])
        trade_id = t["id"]
        initial_sl = float(t.get("initial_stop_loss") or sl)
        highest_r = float(t.get("highest_r_reached") or 0.0)
        risk_dist = abs(entry_price - initial_sl)
        if risk_dist <= 0.01:
            risk_dist = float(t.get("risk_usd") or 100.0) / units if units > 0 else 1.0

        # 1. Exit Check against existing stop loss (active at bar open)
        if side in ("BUY", "LONG"):
            hit_sl = c_low <= sl
            hit_tp = c_high >= tp

            if hit_sl and hit_tp:
                exit_price = sl
                exit_reason = "STOP_LOSS (Pessimistic tie-breaker)"
            elif hit_sl:
                exit_price = sl
                exit_reason = "TRAILING_STOP_LOCK" if sl > initial_sl else "STOP_LOSS"
            elif hit_tp:
                exit_price = tp
                exit_reason = "TAKE_PROFIT"
            else:
                # Position survives this bar: evaluate high-water mark & progressive ratchet for subsequent bars
                candle_r = (c_high - entry_price) / risk_dist if risk_dist > 0 else 0.0
                if candle_r > highest_r:
                    highest_r = candle_r

                target_sl = sl
                if highest_r >= 3.0:
                    target_sl = entry_price + 2.25 * risk_dist
                elif highest_r >= 2.5:
                    target_sl = entry_price + 1.75 * risk_dist
                elif highest_r >= 2.0:
                    target_sl = entry_price + 1.25 * risk_dist
                elif highest_r >= 1.4:
                    target_sl = entry_price + 0.75 * risk_dist

                if target_sl > sl:
                    sl = target_sl
                    with connect() as conn:
                        conn.execute("""
                            UPDATE gold_paper_trades
                            SET stop_loss=?, highest_r_reached=?
                            WHERE id=? AND status='OPEN'
                        """, (sl, highest_r, trade_id))
                    ratchet_events.append({"id": trade_id, "side": side, "new_sl": round(sl, 2), "highest_r": round(highest_r, 2)})
                continue

            pnl = (exit_price - entry_price) * units
            risk = float(t["risk_usd"])
            r_mult = pnl / risk if risk > 0 else 0.0

            with connect() as conn:
                conn.execute("""
                    UPDATE gold_paper_trades
                    SET status='CLOSED', exit_time=?, exit_price=?, exit_reason=?, pnl_usd=?, r_multiple=?
                    WHERE id=? AND status='OPEN'
                """, (c_time, exit_price, exit_reason, pnl, r_mult, trade_id))
            update_account_balance(pnl)
            closed_events.append({"id": trade_id, "reason": exit_reason, "pnl": round(pnl, 2), "r": round(r_mult, 2)})

        elif side in ("SELL", "SHORT"):
            hit_sl = c_high >= sl
            hit_tp = c_low <= tp

            if hit_sl and hit_tp:
                exit_price = sl
                exit_reason = "STOP_LOSS (Pessimistic tie-breaker)"
            elif hit_sl:
                exit_price = sl
                exit_reason = "TRAILING_STOP_LOCK" if sl < initial_sl else "STOP_LOSS"
            elif hit_tp:
                exit_price = tp
                exit_reason = "TAKE_PROFIT"
            else:
                # Position survives this bar: evaluate high-water mark & progressive ratchet for subsequent bars
                candle_r = (entry_price - c_low) / risk_dist if risk_dist > 0 else 0.0
                if candle_r > highest_r:
                    highest_r = candle_r

                target_sl = sl
                if highest_r >= 3.0:
                    target_sl = entry_price - 2.25 * risk_dist
                elif highest_r >= 2.5:
                    target_sl = entry_price - 1.75 * risk_dist
                elif highest_r >= 2.0:
                    target_sl = entry_price - 1.25 * risk_dist
                elif highest_r >= 1.4:
                    target_sl = entry_price - 0.75 * risk_dist

                if target_sl < sl:
                    sl = target_sl
                    with connect() as conn:
                        conn.execute("""
                            UPDATE gold_paper_trades
                            SET stop_loss=?, highest_r_reached=?
                            WHERE id=? AND status='OPEN'
                        """, (sl, highest_r, trade_id))
                    ratchet_events.append({"id": trade_id, "side": side, "new_sl": round(sl, 2), "highest_r": round(highest_r, 2)})
                continue

            pnl = (entry_price - exit_price) * units
            risk = float(t["risk_usd"])
            r_mult = pnl / risk if risk > 0 else 0.0

            with connect() as conn:
                conn.execute("""
                    UPDATE gold_paper_trades
                    SET status='CLOSED', exit_time=?, exit_price=?, exit_reason=?, pnl_usd=?, r_multiple=?
                    WHERE id=? AND status='OPEN'
                """, (c_time, exit_price, exit_reason, pnl, r_mult, trade_id))
            update_account_balance(pnl)
            closed_events.append({"id": trade_id, "reason": exit_reason, "pnl": round(pnl, 2), "r": round(r_mult, 2)})

    # -------------------------------------------------------------
    # 2. Evaluate Pending Limit Order Queue (Two-Tier FVG Retracement Fill)
    # -------------------------------------------------------------
    active_pending = get_pending_orders(status="PENDING")
    for p in active_pending:
        p_id = p["id"]
        p_side = p["side"]
        entry_ce = float(p["entry_ce"])
        fvg_boundary = float(p["fvg_boundary"])
        sl = float(p["stop_loss"])
        tp = float(p["take_profit"])
        units = float(p["units"])
        risk_usd = float(p["risk_usd"])
        bars_left = p["bars_remaining"] - 1

        if bars_left <= 0:
            update_pending_order(p_id, status="EXPIRED", bars_remaining=0)
            continue

        if p_side in ("BUY", "LONG"):
            # If price blows past stop loss before fill, invalidate order
            if c_low <= sl:
                update_pending_order(p_id, status="CANCELLED_INVALIDATED", bars_remaining=bars_left)
                continue

            can_fill = False
            fill_price = entry_ce
            if c_low <= entry_ce:
                can_fill = True
                fill_price = entry_ce
            elif c_low <= fvg_boundary:
                can_fill = True
                fill_price = fvg_boundary

            if can_fill:
                with connect() as conn:
                    current_open = conn.execute("SELECT COUNT(*) FROM gold_paper_trades WHERE status='OPEN'").fetchone()[0]

                if current_open < MAX_OPEN_POSITIONS:
                    update_pending_order(p_id, status="FILLED", fill_time=c_time, fill_price=fill_price, bars_remaining=bars_left)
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
                    opened_events.append({"id": new_trade_id, "side": p_side, "price": fill_price, "units": units, "source": "LIMIT_ORDER_FILL"})
                else:
                    update_pending_order(p_id, status="PENDING", bars_remaining=bars_left)
            else:
                update_pending_order(p_id, status="PENDING", bars_remaining=bars_left)

        elif p_side in ("SELL", "SHORT"):
            if c_high >= sl:
                update_pending_order(p_id, status="CANCELLED_INVALIDATED", bars_remaining=bars_left)
                continue

            can_fill = False
            fill_price = entry_ce
            if c_high >= entry_ce:
                can_fill = True
                fill_price = entry_ce
            elif c_high >= fvg_boundary:
                can_fill = True
                fill_price = fvg_boundary

            if can_fill:
                with connect() as conn:
                    current_open = conn.execute("SELECT COUNT(*) FROM gold_paper_trades WHERE status='OPEN'").fetchone()[0]

                if current_open < MAX_OPEN_POSITIONS:
                    update_pending_order(p_id, status="FILLED", fill_time=c_time, fill_price=fill_price, bars_remaining=bars_left)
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
                    opened_events.append({"id": new_trade_id, "side": p_side, "price": fill_price, "units": units, "source": "LIMIT_ORDER_FILL"})
                else:
                    update_pending_order(p_id, status="PENDING", bars_remaining=bars_left)
            else:
                update_pending_order(p_id, status="PENDING", bars_remaining=bars_left)

    # -------------------------------------------------------------
    # 3. Handle Incoming New Signal
    # -------------------------------------------------------------
    plan = signal_result.get("trade_plan")
    sig = signal_result.get("signal")
    blocked_reason = None

    if plan and sig in ("BULLISH_ENTRY", "BEARISH_ENTRY"):
        # Check Gate A: Desk Daily Loss Circuit Breaker
        candle_date = c_time[:10] if c_time else None
        desk_stats = get_daily_desk_stats(candle_date)
        if desk_stats["circuit_breaker_active"]:
            blocked_reason = f"CIRCUIT_BREAKER: {desk_stats['breaker_reason']}"
            logger.warning(f"Trade blocked: {blocked_reason}")
            return {
                "closed": closed_events, "opened": opened_events,
                "ratchets": ratchet_events, "pending": pending_events,
                "blocked_reason": blocked_reason
            }

        # Check Gate B: NY AM Cash Open Volatility Filter (13:20 - 14:10 UTC)
        try:
            hour = int(c_time[11:13])
            minute = int(c_time[14:16])
            if (hour == 13 and minute >= 20) or (hour == 14 and minute <= 10):
                blocked_reason = "NY_EQUITY_OPEN_SHAKEOUT (13:20-14:10 UTC volatility spike)"
                logger.info(f"Trade skipped: {blocked_reason}")
                return {
                    "closed": closed_events, "opened": opened_events,
                    "ratchets": ratchet_events, "pending": pending_events,
                    "blocked_reason": blocked_reason
                }
        except Exception:
            pass

        # Check Gate C: Setup Deduplication & Capacity
        ce_50 = float(plan["entry_price"])
        sl = float(plan["stop_loss"])
        tp = float(plan["take_profit"])
        side = plan["side"]
        boundary = float(plan.get("fvg_top" if side == "BUY" else "fvg_bottom") or ce_50)

        with connect() as conn:
            # 1. Prevent duplicate executions for the same candle or active setup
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
                return {
                    "closed": closed_events, "opened": opened_events,
                    "ratchets": ratchet_events, "pending": pending_events,
                    "blocked_reason": blocked_reason
                }

            current_open = conn.execute("SELECT COUNT(*) FROM gold_paper_trades WHERE status='OPEN'").fetchone()[0]
            existing_pending = conn.execute("SELECT COUNT(*) FROM gold_pending_orders WHERE status='PENDING'").fetchone()[0]

        if (current_open + existing_pending) < MAX_OPEN_POSITIONS:
            risk_dist = abs(ce_50 - sl)
            if risk_dist > 0.20:
                acct = get_account()
                equity = acct["cash_balance"]
                risk_usd = equity * RISK_PER_TRADE_PCT
                units = min(risk_usd / risk_dist, (equity * MAX_LEVERAGE) / ce_50)
                units = max(0.1, round(units, 2))

                # Queue Pending Limit Order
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

                # Check immediate fill on the current candle
                immediate_fill = False
                fill_price = ce_50
                if side in ("BUY", "LONG") and (c_low <= ce_50 or c_low <= boundary):
                    immediate_fill = True
                    fill_price = ce_50 if c_low <= ce_50 else boundary
                elif side in ("SELL", "SHORT") and (c_high >= ce_50 or c_high >= boundary):
                    immediate_fill = True
                    fill_price = ce_50 if c_high >= ce_50 else boundary

                if immediate_fill and current_open < MAX_OPEN_POSITIONS:
                    update_pending_order(order_id, status="FILLED", fill_time=c_time, fill_price=fill_price, bars_remaining=PENDING_ORDER_TTL_BARS)
                    with connect() as conn:
                        cur = conn.execute("""
                            INSERT INTO gold_paper_trades (
                                symbol, side, status, entry_time, entry_price, units,
                                stop_loss, take_profit, risk_usd, setup_details,
                                initial_stop_loss, highest_r_reached, created_at
                            )
                            VALUES (?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, 0.0, datetime('now'))
                        """, (
                            GOLD_SYMBOL, side, c_time, fill_price, units,
                            sl, tp, risk_usd, json.dumps(signal_result, default=str), sl
                        ))
                        new_trade_id = cur.lastrowid
                    opened_events.append({"id": new_trade_id, "side": side, "price": fill_price, "units": units, "source": "IMMEDIATE_SIGNAL_FILL"})
                else:
                    pending_events.append({"id": order_id, "side": side, "entry_ce": ce_50, "boundary": boundary, "units": units, "ttl_bars": PENDING_ORDER_TTL_BARS})

    return {
        "closed": closed_events,
        "opened": opened_events,
        "ratchets": ratchet_events,
        "pending": pending_events,
        "blocked_reason": blocked_reason
    }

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
