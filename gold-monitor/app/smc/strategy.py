"""Complete Gold SMC Strategy State Machine & Signal Generator.
Implements the exact 4H -> 1H -> 15M -> 5M institutional rule set with SMT & News Blackout.
"""
from datetime import datetime, timezone
import pandas as pd
from typing import Dict, Any, Optional, List
from app.smc.sessions import get_session_info
from app.smc.structure import analyze_order_flow, find_swings
from app.smc.fvg import find_fvgs, check_htf_fvg_mitigation
from app.smc.smt import detect_smt_divergence
from app.smc.news import check_economic_news_blackout
from app.config import GOLD_SPREAD_USD, SL_BUFFER_ATR_MULT, MIN_RR_RATIO

def check_three_candles_displacement(df_5m: pd.DataFrame, expected_direction: str = "BULLISH") -> Dict[str, Any]:
    """
    Checks for 3 consecutive green/red displacement candles forming a genuine 5M FVG.
    Scans the recent 6 bars (30 minutes) so stale pre-killzone impulses do not linger,
    and requires an actual price imbalance (fvg_formed) with meaningful expansion.
    """
    if df_5m is None or len(df_5m) < 3:
        return {"passed": False, "reason": "Insufficient 5M bars"}
    if expected_direction not in ("BULLISH", "BEARISH"):
        return {"passed": False, "reason": "Unknown direction"}

    n = len(df_5m)
    is_bull = expected_direction == "BULLISH"
    max_lookback = min(6, n)

    for end_idx in range(n - 1, max(1, n - max_lookback), -1):
        c1 = df_5m.iloc[end_idx - 2]
        c2 = df_5m.iloc[end_idx - 1]
        c3 = df_5m.iloc[end_idx]

        if is_bull:
            all_same_color = (c1["close"] > c1["open"]) and (c2["close"] > c2["open"]) and (c3["close"] > c3["open"])
            displacement = (c3["close"] - c1["open"]) > 0.40
            fvg_formed = float(c3["low"]) > float(c1["high"])
            top = float(c3["low"])
            bottom = float(c1["high"])
            gap_size = top - bottom
        else:
            all_same_color = (c1["close"] < c1["open"]) and (c2["close"] < c2["open"]) and (c3["close"] < c3["open"])
            displacement = (c1["open"] - c3["close"]) > 0.40
            fvg_formed = float(c3["high"]) < float(c1["low"])
            top = float(c1["low"])
            bottom = float(c3["high"])
            gap_size = top - bottom

        if not (all_same_color and fvg_formed and displacement):
            continue

        bars_since = df_5m.iloc[end_idx:]
        invalidated = (
            any(bars_since["close"] < bottom) if is_bull else any(bars_since["close"] > top)
        ) if len(bars_since) > 1 else False

        if not invalidated:
            ce_50 = (top + bottom) / 2.0
            bars_ago = (n - 1) - end_idx
            time_label = f" ({bars_ago} bars ago)" if bars_ago > 0 else " (latest closed candles)"
            dir_title = "Bullish" if is_bull else "Bearish"
            return {
                "passed": True,
                "all_same_color": True,
                "fvg_formed": True,
                "direction": expected_direction,
                "top": top,
                "bottom": bottom,
                "ce_50": ce_50,
                "gap_size": gap_size,
                "bars_ago": bars_ago,
                "reason": f"5M {dir_title} Displacement & FVG [{bottom:.2f} - {top:.2f}] (50% CE: ${ce_50:.2f}){time_label}"
            }

    color_word = "green" if is_bull else "red"
    dir_title = "Bullish" if is_bull else "Bearish"
    return {
        "passed": False,
        "all_same_color": False,
        "fvg_formed": False,
        "reason": f"Waiting for 3 straight {color_word} expansion candles & 5M {dir_title} FVG"
    }


def _select_structural_sl(
    side: str,
    entry_price: float,
    fvg_edge: float,
    swings_15m: List[Dict[str, Any]],
    swings_5m: List[Dict[str, Any]],
    curr_price: float,
) -> float:
    """Anchors SL to the most recent valid intraday structure swing rather than distant Asian extremes."""
    max_intraday_sl = max(20.0, curr_price * 0.006)
    is_buy = side == "BUY"

    if is_buy:
        valid_15m = [s["price"] for s in swings_15m if s["type"] == "LOW" and s["price"] < entry_price - 1.50]
        base_level = valid_15m[-1] if valid_15m else None
        if base_level is None or (entry_price - base_level) > max_intraday_sl:
            valid_5m = [s["price"] for s in swings_5m if s["type"] == "LOW" and s["price"] < fvg_edge and s["price"] < entry_price - 1.50]
            if valid_5m and (entry_price - valid_5m[-1]) <= max_intraday_sl:
                base_level = valid_5m[-1]
            elif base_level is None:
                base_level = min(fvg_edge - 1.50, entry_price - 3.50)
        return max(2.20, entry_price - base_level + GOLD_SPREAD_USD)

    valid_15m = [s["price"] for s in swings_15m if s["type"] == "HIGH" and s["price"] > entry_price + 1.50]
    base_level = valid_15m[-1] if valid_15m else None
    if base_level is None or (base_level - entry_price) > max_intraday_sl:
        valid_5m = [s["price"] for s in swings_5m if s["type"] == "HIGH" and s["price"] > fvg_edge and s["price"] > entry_price + 1.50]
        if valid_5m and (valid_5m[-1] - entry_price) <= max_intraday_sl:
            base_level = valid_5m[-1]
        elif base_level is None:
            base_level = max(fvg_edge + 1.50, entry_price + 3.50)
    return max(2.20, base_level - entry_price + GOLD_SPREAD_USD)


def _build_trade_plan(
    side: str,
    disp_check: Dict[str, Any],
    swings_15m: List[Dict[str, Any]],
    swings_5m: List[Dict[str, Any]],
    mitigation_check: Optional[Dict[str, Any]],
    curr_price: float,
) -> Optional[Dict[str, Any]]:
    """Constructs the entry, structural SL, and DOL take-profit plan if R:R meets MIN_RR_RATIO."""
    entry_price = disp_check["ce_50"]
    is_buy = side == "BUY"
    fvg_edge = disp_check["bottom"] if is_buy else disp_check["top"]
    risk_distance = _select_structural_sl(side, entry_price, fvg_edge, swings_15m, swings_5m, curr_price)
    sl_price = entry_price - risk_distance if is_buy else entry_price + risk_distance

    if is_buy:
        recent_highs = [s["price"] for s in swings_15m if s["type"] == "HIGH"]
        dol_target = max(recent_highs[-3:]) if recent_highs else (entry_price + risk_distance * 2.2)
        reward_distance = max(risk_distance * 2.0, dol_target - entry_price)
        dol_target = entry_price + reward_distance
    else:
        recent_lows = [s["price"] for s in swings_15m if s["type"] == "LOW"]
        dol_target = min(recent_lows[-3:]) if recent_lows else (entry_price - risk_distance * 2.2)
        reward_distance = max(risk_distance * 2.0, entry_price - dol_target)
        dol_target = entry_price - reward_distance

    rr_ratio = reward_distance / risk_distance
    if rr_ratio < MIN_RR_RATIO:
        return None

    return {
        "side": side,
        "entry_price": round(entry_price, 2),
        "stop_loss": round(sl_price, 2),
        "take_profit": round(dol_target, 2),
        "risk_usd_per_oz": round(risk_distance, 2),
        "reward_usd_per_oz": round(reward_distance, 2),
        "rr_ratio": round(rr_ratio, 2),
        "fvg_top": round(disp_check["top"], 2),
        "fvg_bottom": round(disp_check["bottom"], 2),
        "ce_50": round(disp_check["ce_50"], 2),
        "mitigated_htf_fvg": mitigation_check["fvg"]["id"] if mitigation_check else "HTF_ZONE",
    }

def evaluate_strategy(
    df_4h: pd.DataFrame,
    df_1h: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_5m: pd.DataFrame,
    silver_df: Optional[pd.DataFrame] = None,
    dxy_df: Optional[pd.DataFrame] = None,
    current_time: Optional[datetime] = None
) -> Dict[str, Any]:
    """
    Evaluates the full multi-timeframe institutional strategy:
    Step 1: 4H Macro Trend
    Step 2: 15M Intraday Alignment
    Step 3: 4H / 1H FVG Retracement & Mitigation (Internal Liquidity)
    Step 4: Reversal with SMT Divergence (Silver & DXY)
    Step 5: 5M 3 Consecutive Candles Displacement & 5M FVG
    Step 6: Session Killzone
    Step 7: Tier-1 USD Economic News Blackout Check
    """
    if current_time is None:
        if len(df_5m):
            last_dt = df_5m["datetime"].iloc[-1]
            current_time = pd.to_datetime(last_dt, utc=True).to_pydatetime()
        else:
            current_time = datetime.now(timezone.utc)

    session_info = get_session_info(current_time)
    news_info = check_economic_news_blackout(current_time)

    # 1. 4H Macro Trend & Order Flow
    flow_4h = analyze_order_flow(df_4h)
    trend_4h = flow_4h["trend"]

    # 2. 1H Order Flow
    flow_1h = analyze_order_flow(df_1h)
    trend_1h = flow_1h["trend"]

    # 3. 15M Intraday Alignment & Day Trend
    flow_15m = analyze_order_flow(df_15m)
    trend_15m = flow_15m["trend"]

    # Current Price
    curr_price = float(df_5m["close"].iloc[-1]) if len(df_5m) else float(df_15m["close"].iloc[-1])

    # 4. HTF (4H / 1H) FVG Mitigation Check (Internal Liquidity Retracement)
    fvgs_4h = find_fvgs(df_4h, min_gap_usd=0.50)
    fvgs_1h = find_fvgs(df_1h, min_gap_usd=0.35)
    htf_fvgs = fvgs_4h + fvgs_1h

    # 5. SMT Divergence Check against Silver and DXY
    smt_info = detect_smt_divergence(df_5m, silver_df, dxy_df)

    # Swing extremes on 5M and 15M for SL and DOL (Draw on Liquidity)
    swings_5m = find_swings(df_5m, window=2)
    swings_15m = find_swings(df_15m, window=2)

    # Gate diagnostics list
    gates = []

    # 4H, 1H, and 15M Order Flow alignment
    is_bullish_bias = (trend_4h == "BULLISH") and (trend_1h in ("BULLISH", "NEUTRAL")) and (trend_15m in ("BULLISH", "NEUTRAL"))
    is_bearish_bias = (trend_4h == "BEARISH") and (trend_1h in ("BEARISH", "NEUTRAL")) and (trend_15m in ("BEARISH", "NEUTRAL"))

    setup_signal = "NEUTRAL"
    trade_plan = None
    reasoning_chain = {}

    allowed_by_news = news_info["allowed_to_trade"]

    if is_bullish_bias or is_bearish_bias:
        bias_dir = "BULLISH" if is_bullish_bias else "BEARISH"
        side = "BUY" if is_bullish_bias else "SELL"
        ema_50 = flow_4h["ema_50"]

        mitigation_check = check_htf_fvg_mitigation(curr_price, htf_fvgs, expected_type=bias_dir)
        htf_mitigated = mitigation_check is not None and mitigation_check["is_mitigated"]
        smt_passed = smt_info["has_smt"] and smt_info["type"] == f"{bias_dir}_SMT"
        disp_check = check_three_candles_displacement(df_5m, expected_direction=bias_dir)

        gates.append({"gate": "1. 4H Macro Trend", "status": "PASS", "detail": f"4H {bias_dir.title()} (EMA50: {ema_50:.2f})"})
        gates.append({"gate": "2. 1H & 15M Order Flow", "status": "PASS", "detail": f"1H: {trend_1h} · 15M: {trend_15m} (Respected & Aligned with 4H)"})
        gates.append({"gate": "3. 4H/1H FVG Retracement (Internal Liquidity)", "status": "PASS" if htf_mitigated else "WAITING", "detail": mitigation_check["detail"] if htf_mitigated else f"Waiting for price to retrace into 4H/1H {bias_dir.title()} FVG"})
        gates.append({"gate": "4. SMT Divergence Reversal", "status": "PASS" if smt_passed else "WAITING", "detail": smt_info["reason"]})
        gates.append({"gate": "5. 5M 3-Candle Displacement & FVG", "status": "PASS" if disp_check["passed"] else "WAITING", "detail": disp_check["reason"]})
        gates.append({"gate": "6. Session Killzone", "status": "PASS" if session_info["allowed_to_trade"] else "FILTERED", "detail": session_info["reason"]})
        gates.append({"gate": "7. Tier-1 USD News Blackout", "status": "FILTERED" if news_info["in_blackout"] else "PASS", "detail": news_info["reason"]})

        if htf_mitigated and smt_passed and disp_check["passed"] and session_info["allowed_to_trade"] and allowed_by_news:
            trade_plan = _build_trade_plan(side, disp_check, swings_15m, swings_5m, mitigation_check, curr_price)
            if trade_plan:
                setup_signal = f"{bias_dir}_ENTRY"

    else:
        disp_bull = check_three_candles_displacement(df_5m, expected_direction="BULLISH")
        disp_bear = check_three_candles_displacement(df_5m, expected_direction="BEARISH")
        if disp_bull["passed"]:
            disp_status = "PASS"
            disp_detail = f"FORMED: {disp_bull['reason']}"
        elif disp_bear["passed"]:
            disp_status = "PASS"
            disp_detail = f"FORMED: {disp_bear['reason']}"
        else:
            disp_status = "WAITING"
            disp_detail = "Waiting for 3 straight expansion candles & 5M FVG"

        gates.append({"gate": "1. 4H Macro Trend", "status": "INFO", "detail": f"4H is {trend_4h}"})
        gates.append({"gate": "2. 1H & 15M Order Flow", "status": "INFO", "detail": f"1H: {trend_1h} · 15M: {trend_15m} (Must align with 4H)"})
        gates.append({"gate": "3. 4H/1H FVG Retracement (Internal Liquidity)", "status": "WAITING", "detail": "Waiting for multi-timeframe trend alignment"})
        gates.append({"gate": "4. SMT Divergence Reversal", "status": "PASS" if smt_info["has_smt"] else "WAITING", "detail": smt_info["reason"]})
        gates.append({"gate": "5. 5M 3-Candle Displacement & FVG", "status": disp_status, "detail": disp_detail})
        gates.append({"gate": "6. Session Killzone", "status": "PASS" if session_info["allowed_to_trade"] else "FILTERED", "detail": session_info["reason"]})
        gates.append({"gate": "7. Tier-1 USD News Blackout", "status": "FILTERED" if news_info["in_blackout"] else "PASS", "detail": news_info["reason"]})

    # Build the full, auditable reasoning chain
    reasoning_chain = {
        "timestamp": current_time.isoformat(),
        "htf_trend_4h": trend_4h,
        "intraday_trend_15m": trend_15m,
        "aligned": is_bullish_bias or is_bearish_bias,
        "session": session_info["session"],
        "killzone_active": session_info["is_killzone"],
        "news_status": news_info,
        "current_price": curr_price,
        "gates": gates,
        "signal": setup_signal,
        "trade_plan": trade_plan
    }

    return reasoning_chain
