"""Honest 1-year backtest for the Gold SMC strategy.

What makes it honest:
- Real data only: 5M bars built from Dukascopy 1-minute BID and ASK candles for
  XAUUSD (and XAGUSD for SMT). If data cannot be loaded the run fails; it never
  invents or interpolates candles.
- No lookahead: every 5M bar is processed in order. The strategy is evaluated
  when a bar closes and only sees 15M/1H/4H bars that had already closed.
- Real execution: orders are placed after the signal bar closes and can only fill
  from the next bar. Buy limits fill on the ASK, sell limits on the BID; stops and
  targets trigger on the side you would close on, so the quoted spread is paid.
  Stops get slippage (and the bar open when price gaps through), commission is
  charged per lot, and size is rounded down to the broker's minimum lot.
- Pessimistic inside a bar: if a bar reaches both the stop and the target, the
  stop wins. No target is credited on the bar that filled the order, and a
  trailing-stop move only takes effect from the next bar.

Both versions share the live entry rules (evaluate_strategy, desk circuit
breaker, NY open filter, duplicate-setup filter). V1 holds a fixed stop and
target; V2 adds the live step-ladder trailing stop.
"""
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta, date
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from app.api.market_data import resample_candles
from app.backtest.dukascopy import load_5m_bars, default_window
from app.config import (
    INITIAL_CAPITAL, RISK_PER_TRADE_PCT, MAX_OPEN_POSITIONS, MAX_LEVERAGE,
    MAX_DAILY_LOSS_PCT, MAX_DAILY_LOSSES, PENDING_ORDER_TTL_BARS,
    FOREX_OUNCES_PER_LOT, COMMISSION_PER_LOT_RT, STOP_SLIPPAGE_USD, MIN_LOT, BACKTEST_DAYS,
)
from app.database.db import save_backtest_cache, get_backtest_cache
from app.paper_trading.engine import _compute_trailing_sl
from app.smc.sessions import get_session_info
from app.smc.strategy import evaluate_strategy

ENGINE_VERSION = "honest-v1"
BAR = timedelta(minutes=5)
HTF_SPECS = (("15min", timedelta(minutes=15), 60), ("1h", timedelta(hours=1), 50), ("4h", timedelta(hours=4), 40))
GOLD_5M_LOOKBACK = 100
BREAKEVEN_BAND_R = 0.05  # |R| below this counts as breakeven, not a win or loss

VERSION_TITLES = {
    "v1_baseline": "V1 Fixed SL/TP (live entry rules)",
    "v2_upgraded": "V2 Step-Ladder Trailing SL (live rules)",
}


@dataclass
class BacktestConfig:
    version: str = "v2_upgraded"
    trailing: bool = True
    capital: float = INITIAL_CAPITAL
    risk_pct: float = RISK_PER_TRADE_PCT
    max_open: int = MAX_OPEN_POSITIONS
    pending_ttl_bars: int = PENDING_ORDER_TTL_BARS
    commission_per_lot_rt: float = COMMISSION_PER_LOT_RT
    stop_slippage_usd: float = STOP_SLIPPAGE_USD
    oz_per_lot: float = FOREX_OUNCES_PER_LOT
    min_lot: float = MIN_LOT
    max_leverage: float = MAX_LEVERAGE
    max_daily_losses: int = MAX_DAILY_LOSSES
    max_daily_loss_pct: float = MAX_DAILY_LOSS_PCT
    ny_open_filter: bool = True
    fallback_spread_usd: float = 0.0  # only used when the data has no ask columns (tests)
    warmup_bars: int = 300  # bars before the first signal may be taken


def config_for(version_key: str, **overrides) -> BacktestConfig:
    cfg = BacktestConfig(version=version_key, trailing=(version_key == "v2_upgraded"))
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def size_position(equity: float, risk_pct: float, fill: float, sl: float, cfg: BacktestConfig) -> float:
    """Ounces to trade: risk budget / stop distance, rounded DOWN to whole lot steps. 0 means untradeable."""
    risk_dist = abs(fill - sl)
    if risk_dist <= 0 or fill <= 0:
        return 0.0
    step_oz = cfg.oz_per_lot * cfg.min_lot
    by_risk = (equity * risk_pct) / risk_dist
    by_leverage = (equity * cfg.max_leverage) / fill
    steps = math.floor(min(by_risk, by_leverage) / step_oz + 1e-9)
    return round(steps * step_oz, 4)


def _is_ny_open_shakeout(ts: pd.Timestamp) -> bool:
    """Same window the live engine blocks (13:20-14:10 UTC)."""
    return (ts.hour == 13 and ts.minute >= 20) or (ts.hour == 14 and ts.minute <= 10)


@dataclass
class _Data:
    gold: pd.DataFrame
    silver: Optional[pd.DataFrame]
    times: pd.DatetimeIndex
    bid_o: np.ndarray
    bid_h: np.ndarray
    bid_l: np.ndarray
    bid_c: np.ndarray
    ask_o: np.ndarray
    ask_h: np.ndarray
    ask_l: np.ndarray
    ask_c: np.ndarray
    htf: Dict[str, Any] = field(default_factory=dict)


def _prepare(gold_5m: pd.DataFrame, silver_5m: Optional[pd.DataFrame], cfg: BacktestConfig) -> _Data:
    gold = gold_5m.reset_index(drop=True)
    times = pd.DatetimeIndex(pd.to_datetime(gold["datetime"], utc=True))
    has_ask = all(c in gold.columns for c in ("ask_open", "ask_high", "ask_low", "ask_close"))
    bid = {k: gold[k].to_numpy(float) for k in ("open", "high", "low", "close")}
    if has_ask:
        ask = {k: gold[f"ask_{k}"].to_numpy(float) for k in ("open", "high", "low", "close")}
    else:
        ask = {k: v + cfg.fallback_spread_usd for k, v in bid.items()}

    silver = None
    if silver_5m is not None and len(silver_5m):
        # Same timestamps as gold so SMT compares bars that existed at the same moment
        silver = (silver_5m.drop_duplicates("datetime").set_index("datetime")
                  .reindex(gold["datetime"]).ffill().dropna().reset_index())

    ohlc = gold[["datetime", "open", "high", "low", "close"]].copy()
    ohlc["volume"] = gold["volume"] if "volume" in gold.columns else 0.0
    htf = {}
    for rule, span, lookback in HTF_SPECS:
        df = resample_candles(ohlc, rule)
        closes_at = (pd.to_datetime(df["datetime"], utc=True) + span).dt.tz_convert(None).to_numpy()
        htf[rule] = (df, closes_at, lookback)

    return _Data(gold, silver, times, bid["open"], bid["high"], bid["low"], bid["close"],
                 ask["open"], ask["high"], ask["low"], ask["close"], htf)


def closed_htf_slice(data: _Data, rule: str, now_close: pd.Timestamp) -> pd.DataFrame:
    """Higher-timeframe bars whose close time is at or before `now_close` (never the bar still forming)."""
    df, closes_at, lookback = data.htf[rule]
    k = int(np.searchsorted(closes_at, now_close.tz_convert(None).to_datetime64(), side="right"))
    return df.iloc[max(0, k - lookback):k]


def _evaluate_at(data: _Data, i: int, evaluate: Callable) -> Dict[str, Any]:
    bar_close = data.times[i] + BAR
    sub_5m = data.gold.iloc[max(0, i - GOLD_5M_LOOKBACK + 1):i + 1][["datetime", "open", "high", "low", "close"]]
    sub_silver = None
    if data.silver is not None:
        lo = data.gold["datetime"].iloc[max(0, i - GOLD_5M_LOOKBACK + 1)]
        hi = data.gold["datetime"].iloc[i]
        s = data.silver
        sub_silver = s[(s["datetime"] >= lo) & (s["datetime"] <= hi)].reset_index(drop=True)
    return evaluate(
        closed_htf_slice(data, "4h", bar_close),
        closed_htf_slice(data, "1h", bar_close),
        closed_htf_slice(data, "15min", bar_close),
        sub_5m.reset_index(drop=True),
        sub_silver,
        current_time=data.times[i].to_pydatetime(),
    )


def simulate(
    gold_5m: pd.DataFrame,
    silver_5m: Optional[pd.DataFrame],
    cfg: BacktestConfig,
    evaluate: Callable = evaluate_strategy,
    signal_cache: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Runs one bar-by-bar simulation and returns {metrics, trades, equity_curve}."""
    data = _prepare(gold_5m, silver_5m, cfg)
    n = len(data.times)
    if signal_cache is None:
        signal_cache = {}

    equity = cfg.capital
    step_oz = cfg.oz_per_lot * cfg.min_lot
    open_pos: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    trades: List[Dict[str, Any]] = []
    order_history: List[Dict[str, Any]] = []
    day_stats: Dict[str, Dict[str, float]] = {}
    counters = {"signals": 0, "orders": 0, "expired": 0, "skipped_min_lot": 0, "blocked_breaker": 0,
                "blocked_ny_open": 0, "blocked_duplicate": 0, "blocked_capacity": 0}
    equity_curve: List[Dict[str, Any]] = []
    daily_mtm: List[float] = []
    peak = equity
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    spread_samples: List[float] = []
    total_commission = 0.0
    next_id = 1

    def close_trade(pos: Dict[str, Any], i: int, exit_price: float, reason: str) -> None:
        nonlocal equity, total_commission
        is_buy = pos["side"] == "BUY"
        commission = (pos["units"] / cfg.oz_per_lot) * cfg.commission_per_lot_rt
        gross = ((exit_price - pos["entry_price"]) if is_buy else (pos["entry_price"] - exit_price)) * pos["units"]
        pnl = gross - commission
        equity += pnl
        total_commission += commission
        r_mult = pnl / pos["risk_usd"] if pos["risk_usd"] > 0 else 0.0
        day = data.times[i].strftime("%Y-%m-%d")
        st = day_stats.setdefault(day, {"pnl": 0.0, "losses": 0})
        st["pnl"] += pnl
        if pnl <= 0:  # live breaker counts any non-positive close as a loss
            st["losses"] += 1
        pos.update({
            "exit_time": data.gold["datetime"].iloc[i],
            "exit_price": round(exit_price, 3),
            "exit_reason": reason,
            "final_stop": round(pos["current_sl"], 3),
            "commission_usd": round(commission, 2),
            "pnl_usd": round(pnl, 2),
            "r_multiple": round(r_mult, 2),
            "mfe_r": round(pos["mfe_r"], 2),
            "equity_after": round(equity, 2),
        })
        for k in ("current_sl", "fill_idx", "created_idx", "sl_state"):
            pos.pop(k, None)
        trades.append(pos)

    for i in range(n):
        ts = data.times[i]
        bo, bh, bl = data.bid_o[i], data.bid_h[i], data.bid_l[i]
        ao, ah, al = data.ask_o[i], data.ask_h[i], data.ask_l[i]

        # 1. Open positions: exits are checked with the stop that was in force when the bar opened.
        still_open = []
        for pos in open_pos:
            is_buy = pos["side"] == "BUY"
            sl, tp = pos["current_sl"], pos["take_profit"]
            trailed = (sl > pos["stop_loss"]) if is_buy else (sl < pos["stop_loss"])
            if is_buy:
                hit_sl, hit_tp = bl <= sl, bh >= tp
                gap_fill = bo if bo < sl else sl
                sl_exit = gap_fill - cfg.stop_slippage_usd
            else:
                hit_sl, hit_tp = ah >= sl, al <= tp
                gap_fill = ao if ao > sl else sl
                sl_exit = gap_fill + cfg.stop_slippage_usd
            if hit_sl:
                reason = "TRAILING_STOP" if trailed else "STOP_LOSS"
                if hit_tp:
                    reason += " (bar also reached target; stop assumed first)"
                close_trade(pos, i, sl_exit, reason)
                continue
            if hit_tp:
                close_trade(pos, i, tp, "TAKE_PROFIT")
                continue
            favorable = (bh - pos["entry_price"]) if is_buy else (pos["entry_price"] - al)
            pos["mfe_r"] = max(pos["mfe_r"], favorable / pos["risk_dist"])
            if cfg.trailing:  # new stop applies from the next bar
                pos["current_sl"] = _compute_trailing_sl(pos["side"], pos["entry_price"], pos["current_sl"],
                                                         pos["risk_dist"], pos["mfe_r"])
            still_open.append(pos)
        open_pos = still_open

        # 2. Pending limit orders (placed after an earlier bar closed).
        still_pending = []
        for order in pending:
            if i - order["created_idx"] > cfg.pending_ttl_bars:
                counters["expired"] += 1
                continue
            is_buy = order["side"] == "BUY"
            ce = order["entry_price"]
            touched = (al <= ce) if is_buy else (bh >= ce)
            if not touched or len(open_pos) >= cfg.max_open:
                still_pending.append(order)
                continue
            # A bar that opens beyond the limit fills at the open (a better price)
            fill = min(ao, ce) if is_buy else max(bo, ce)
            units = size_position(equity, cfg.risk_pct, fill, order["stop_loss"], cfg)
            if units <= 0:
                counters["skipped_min_lot"] += 1
                continue
            risk_dist = abs(fill - order["stop_loss"])
            spread_samples.append(data.ask_c[i] - data.bid_c[i])
            pos = dict(order)
            pos.update({
                "entry_time": data.gold["datetime"].iloc[i],
                "entry_price": round(fill, 3),
                "units": units,
                "risk_dist": risk_dist,
                "risk_usd": round(units * risk_dist, 2),
                "current_sl": order["stop_loss"],
                "mfe_r": 0.0,
                "fill_idx": i,
            })
            # The limit sits between price and the stop, so a stop touched on the fill bar came after the fill.
            hit_sl = (bl <= pos["stop_loss"]) if is_buy else (ah >= pos["stop_loss"])
            if hit_sl:
                exit_px = (pos["stop_loss"] - cfg.stop_slippage_usd) if is_buy else (pos["stop_loss"] + cfg.stop_slippage_usd)
                close_trade(pos, i, exit_px, "STOP_LOSS (same bar as fill)")
            else:
                open_pos.append(pos)  # no target credited on the fill bar
        pending = still_pending

        # Mark-to-market equity for drawdown and Sharpe
        mtm = equity
        for pos in open_pos:
            px = data.bid_c[i] if pos["side"] == "BUY" else data.ask_c[i]
            mtm += ((px - pos["entry_price"]) if pos["side"] == "BUY" else (pos["entry_price"] - px)) * pos["units"]
        peak = max(peak, mtm)
        if peak - mtm > max_dd_usd:
            max_dd_usd = peak - mtm
        max_dd_pct = max(max_dd_pct, (peak - mtm) / peak * 100.0 if peak > 0 else 0.0)
        last_of_day = i == n - 1 or data.times[i + 1].date() != ts.date()
        if last_of_day:
            daily_mtm.append(mtm)
            equity_curve.append({"time": data.gold["datetime"].iloc[i], "equity": round(mtm, 2)})

        # 3. New signal at the close of this bar
        if i < cfg.warmup_bars or i == n - 1:
            continue
        if not get_session_info(ts.to_pydatetime())["allowed_to_trade"]:
            continue
        if len(open_pos) + len(pending) >= cfg.max_open:
            counters["blocked_capacity"] += 1
            continue
        if i not in signal_cache:
            signal_cache[i] = _evaluate_at(data, i, evaluate)
        res = signal_cache[i]
        plan = res.get("trade_plan")
        if not plan or res.get("signal") not in ("BULLISH_ENTRY", "BEARISH_ENTRY"):
            continue
        counters["signals"] += 1

        day = ts.strftime("%Y-%m-%d")
        st = day_stats.get(day, {"pnl": 0.0, "losses": 0})
        if st["losses"] >= cfg.max_daily_losses or st["pnl"] <= -cfg.capital * cfg.max_daily_loss_pct:
            counters["blocked_breaker"] += 1
            continue
        if cfg.ny_open_filter and _is_ny_open_shakeout(ts):
            counters["blocked_ny_open"] += 1
            continue
        side = plan["side"]
        ce, sl = float(plan["entry_price"]), float(plan["stop_loss"])
        duplicate = any(o["side"] == side and abs(o["entry_price_planned"] - ce) < 0.05 for o in order_history) or \
            any(p["side"] == side and abs(p["stop_loss"] - sl) < 0.05 for p in open_pos)
        if duplicate:
            counters["blocked_duplicate"] += 1
            continue

        order = {
            "id": next_id,
            "symbol": "XAU/USD",
            "side": side,
            "signal_time": data.gold["datetime"].iloc[i],
            "created_idx": i,
            "entry_price": ce,
            "entry_price_planned": ce,
            "stop_loss": sl,
            "take_profit": float(plan["take_profit"]),
            "rr_planned": float(plan["rr_ratio"]),
            "session": res.get("session"),
            "reason": " | ".join(f"{g['gate']}: {g['detail']}" for g in res.get("gates", []) if g.get("status") == "PASS"),
        }
        next_id += 1
        counters["orders"] += 1
        pending.append(order)
        order_history.append(order)

    for p in trades:
        p.pop("entry_price_planned", None)
        p.pop("risk_dist", None)

    metrics = _metrics(trades, cfg, equity, max_dd_usd, max_dd_pct, daily_mtm, counters, spread_samples,
                       total_commission, data, len(open_pos))
    return {"metrics": metrics, "trades": trades, "equity_curve": equity_curve}


def _r_stats(rs: List[float]) -> Dict[str, Any]:
    n = len(rs)
    if n == 0:
        return {"trades": 0, "win_rate_pct": 0.0, "average_r": 0.0, "ci95": [0.0, 0.0]}
    arr = np.array(rs)
    mean = float(arr.mean())
    sd = float(arr.std(ddof=1)) if n > 1 else 0.0
    half = 1.96 * sd / math.sqrt(n) if n > 1 else 0.0
    return {
        "trades": n,
        "win_rate_pct": round(float((arr >= BREAKEVEN_BAND_R).mean() * 100.0), 1),
        "average_r": round(mean, 3),
        "ci95": [round(mean - half, 3), round(mean + half, 3)],
    }


def _metrics(trades, cfg, equity, max_dd_usd, max_dd_pct, daily_mtm, counters, spread_samples,
             total_commission, data, still_open) -> Dict[str, Any]:
    rs = [t["r_multiple"] for t in trades]
    wins = [t for t in trades if t["r_multiple"] >= BREAKEVEN_BAND_R]
    losses = [t for t in trades if t["r_multiple"] <= -BREAKEVEN_BAND_R]
    be = len(trades) - len(wins) - len(losses)
    gross_profit = sum(t["pnl_usd"] for t in trades if t["pnl_usd"] > 0)
    gross_loss = -sum(t["pnl_usd"] for t in trades if t["pnl_usd"] < 0)
    stats = _r_stats(rs)

    sharpe = None
    if len(daily_mtm) > 2:
        eq = np.array([cfg.capital] + daily_mtm)
        rets = np.diff(eq) / eq[:-1]
        if rets.std(ddof=1) > 0:
            sharpe = round(float(rets.mean() / rets.std(ddof=1) * math.sqrt(252)), 2)

    half = len(trades) // 2
    risk_dists = [abs(t["entry_price"] - t["stop_loss"]) for t in trades]
    step_oz = cfg.oz_per_lot * cfg.min_lot
    median_risk = float(np.median(risk_dists)) if risk_dists else 0.0

    return {
        "engine": ENGINE_VERSION,
        "version": cfg.version,
        "title": VERSION_TITLES.get(cfg.version, cfg.version),
        "symbol": "XAU/USD (Gold)",
        "data_source": "Dukascopy XAUUSD 1-minute BID/ASK (real quotes), XAGUSD for SMT",
        "period_start": data.gold["datetime"].iloc[0],
        "period_end": data.gold["datetime"].iloc[-1],
        "initial_capital": cfg.capital,
        "risk_per_trade_pct": round(cfg.risk_pct * 100, 2),
        "final_equity": round(equity, 2),
        "net_profit_usd": round(equity - cfg.capital, 2),
        "return_pct": round((equity - cfg.capital) / cfg.capital * 100.0, 2),
        "total_trades": len(trades),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "breakeven_trades": be,
        "open_at_end": still_open,
        "win_rate_pct": stats["win_rate_pct"],
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else None,
        "average_r_multiple": round(stats["average_r"], 2),
        "average_r_ci95": stats["ci95"],
        "total_r": round(sum(rs), 2),
        "max_drawdown_usd": round(max_dd_usd, 2),
        "max_drawdown_pct": round(max_dd_pct, 1),
        "sharpe_ratio": sharpe,
        "trailing_sl_enabled": cfg.trailing,
        "sessions_traded": "London 08:15-10:00 & NY 12:30-15:30 UTC (13:20-14:10 blocked)",
        "costs": {
            "median_spread_at_fill_usd": round(float(np.median(spread_samples)), 3) if spread_samples else None,
            "commission_per_lot_rt": cfg.commission_per_lot_rt,
            "stop_slippage_usd": cfg.stop_slippage_usd,
            "total_commission_usd": round(total_commission, 2),
        },
        "orders": counters,
        "median_stop_distance_usd": round(median_risk, 2),
        "min_account_for_risk_pct_at_min_lot": round(median_risk * step_oz / cfg.risk_pct, 0) if median_risk else None,
        "first_half": _r_stats(rs[:half]),
        "second_half": _r_stats(rs[half:]),
    }


def load_backtest_data(days: int = BACKTEST_DAYS, today: Optional[date] = None) -> Dict[str, pd.DataFrame]:
    w = default_window(days, today)
    gold = load_5m_bars("XAUUSD", w["start"], w["end"], with_ask=True)
    silver = load_5m_bars("XAGUSD", w["start"], w["end"], with_ask=False)
    return {"gold": gold, "silver": silver}


def _comparison(m1: Dict[str, Any], m2: Dict[str, Any]) -> Dict[str, Any]:
    def delta(key, nd=2):
        a, b = m1.get(key), m2.get(key)
        return None if a is None or b is None else round(b - a, nd)
    return {
        "v1_win_rate": m1["win_rate_pct"], "v2_win_rate": m2["win_rate_pct"], "win_rate_delta": delta("win_rate_pct", 1),
        "v1_return_pct": m1["return_pct"], "v2_return_pct": m2["return_pct"], "return_pct_delta": delta("return_pct"),
        "v1_profit_factor": m1["profit_factor"], "v2_profit_factor": m2["profit_factor"], "profit_factor_delta": delta("profit_factor"),
        "v1_total_trades": m1["total_trades"], "v2_total_trades": m2["total_trades"], "trades_delta": delta("total_trades", 0),
        "v1_max_dd_pct": m1["max_drawdown_pct"], "v2_max_dd_pct": m2["max_drawdown_pct"], "max_dd_delta": delta("max_drawdown_pct", 1),
        "v1_avg_r": m1["average_r_multiple"], "v2_avg_r": m2["average_r_multiple"], "avg_r_delta": delta("average_r_multiple"),
    }


def run_one_year_backtest(version: str = "v2", force_refresh: bool = False) -> Dict[str, Any]:
    """Entry point for the CLI and /api/backtest. version: 'v1', 'v2' or 'compare'."""
    if version == "compare":
        cached = {k: get_backtest_cache(k) for k in ("v1_baseline", "v2_upgraded")}
        if force_refresh or not all(c and c["metrics"].get("engine") == ENGINE_VERSION for c in cached.values()):
            data = load_backtest_data()
            shared: Dict[int, Dict[str, Any]] = {}
            for key in cached:
                res = simulate(data["gold"], data["silver"], config_for(key), signal_cache=shared)
                save_backtest_cache(res["metrics"], res["trades"], version_key=key, equity_curve=res["equity_curve"])
                cached[key] = {**res, "version_key": key}
        v1, v2 = cached["v1_baseline"], cached["v2_upgraded"]
        return {"v1": v1, "v2": v2, "comparison": _comparison(v1["metrics"], v2["metrics"]), "active_version": "v2_upgraded"}

    key = "v1_baseline" if version in ("v1", "v1_baseline") else "v2_upgraded"
    if not force_refresh:
        cached = get_backtest_cache(key)
        if cached and cached["metrics"].get("engine") == ENGINE_VERSION:
            return cached

    data = load_backtest_data()
    res = simulate(data["gold"], data["silver"], config_for(key))
    save_backtest_cache(res["metrics"], res["trades"], version_key=key, equity_curve=res["equity_curve"])
    res["version_key"] = key
    res["generated_at"] = datetime.now(timezone.utc).isoformat()
    return res
