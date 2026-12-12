"""Stores live spot candles and migrates old futures-priced data to spot (no import side effects)."""
import pandas as pd

from app.api.market_data import resample_candles, fetch_live_yahoo_bars
from app.api.spot_feed import get_basis
from app.config import GOLD_SYMBOL
from app.database.db import connect, read_candles, save_candles, log_run, get_engine_state, set_engine_state

PRICE_BASIS = "SPOT"  # all stored candles and paper trades are in spot XAUUSD / XAGUSD prices


def save_gold_timeframes(df_5m: pd.DataFrame) -> None:
    """Stores 5M gold candles, then rebuilds 15M/1H/4H from everything stored so no HTF bar is built from a partial window."""
    save_candles(GOLD_SYMBOL, "5min", df_5m.to_dict(orient="records"))
    # the fetched window plus up to one 4H bar before it, so the first rebuilt 4H bar is complete
    stored = pd.DataFrame(read_candles(GOLD_SYMBOL, "5min", limit=len(df_5m) + 48))
    if not len(stored):
        return
    for rule in ("15min", "1h", "4h"):
        htf = resample_candles(stored[["datetime", "open", "high", "low", "close", "volume"]], rule)
        if len(htf):
            save_candles(GOLD_SYMBOL, rule, htf.to_dict(orient="records"))


def switch_to_spot_if_needed() -> bool:
    """One-time migration from the old futures (GC=F / SI=F) prices to spot.

    Stored futures candles are deleted (mixing them with spot would show a fake ~$20 gap),
    pending orders are cancelled, and open paper trades are shifted down by the measured
    futures-spot basis so their stop and target sit at the same distance from price.
    Returns False if the switch cannot be done safely yet.
    """
    if get_engine_state("price_basis") == PRICE_BASIS:
        return True
    with connect() as conn:
        open_trades = [dict(r) for r in conn.execute("SELECT * FROM gold_paper_trades WHERE status='OPEN'").fetchall()]

    basis = None
    if open_trades:
        fut = fetch_live_yahoo_bars("GC=F", interval="5m", range_period="5d")
        b = get_basis(fut, GOLD_SYMBOL) if fut is not None and len(fut) else None
        if not b:
            log_run(GOLD_SYMBOL, "ALL_TIMEFRAMES", 0, "ERROR",
                    "Spot switch postponed: open paper trades need the futures-spot basis, which could not be measured")
            return False
        basis = b["basis"]

    with connect() as conn:
        conn.execute("DELETE FROM gold_candles")
        cancelled = conn.execute(
            "UPDATE gold_pending_orders SET status='CANCELLED_FEED_SWITCH' WHERE status='PENDING'").rowcount
        for t in open_trades:
            conn.execute("""
                UPDATE gold_paper_trades
                SET entry_price=entry_price-?, stop_loss=stop_loss-?, take_profit=take_profit-?,
                    initial_stop_loss=initial_stop_loss-?
                WHERE id=?
            """, (basis, basis, basis, basis, t["id"]))
    set_engine_state("price_basis", PRICE_BASIS)
    log_run(GOLD_SYMBOL, "ALL_TIMEFRAMES", 0, "OK",
            f"Switched to spot prices: futures candles cleared, {cancelled} pending order(s) cancelled, "
            f"{len(open_trades)} open trade(s) shifted by basis {basis}")
    return True
