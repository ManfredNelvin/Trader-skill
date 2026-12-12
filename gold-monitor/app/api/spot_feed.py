"""Live spot XAUUSD / XAGUSD candles.

Brokers quote spot XAUUSD, so the paper engine and the MT5 tickets must use spot
prices, not COMEX futures (GC=F trades roughly $10-40 above spot because of the
cost of carry).

Sources, best first:
1. Twelve Data `XAU/USD` / `XAG/USD` (real spot) when TWELVE_DATA_API_KEY is set.
2. Yahoo GC=F / SI=F futures candles converted to spot: the futures-minus-spot gap
   (the basis) is measured against Dukascopy's real spot ticks from the most recent
   completed hours and subtracted. The basis moves slowly (cents per hour), so the
   candles keep their real shape and land within a few tens of cents of spot.

If neither works the feed returns None. It never passes raw futures off as spot.
"""
import logging
import lzma
import os
import struct
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from app.backtest.dukascopy import CACHE_DIR, POINT_DIVISOR, REQUEST_PAUSE_S, _session

logger = logging.getLogger(__name__)

TICK_URL = "https://datafeed.dukascopy.com/datafeed/{symbol}/{y:04d}/{m0:02d}/{d:02d}/{h:02d}h_ticks.bi5"
TICK = struct.Struct(">3i2f")  # ms-in-hour, ask, bid, ask volume, bid volume
DUKA_SYMBOL = {"XAU/USD": "XAUUSD", "XAG/USD": "XAGUSD"}
FUTURES_SYMBOL = {"XAU/USD": "GC=F", "XAG/USD": "SI=F"}
BASIS_TTL_S = 30 * 60
MAX_HOURS_BACK = 96  # long enough to reach Friday's close from Monday morning
MIN_OVERLAP_BARS = 6

_basis_cache: Dict[str, Dict[str, Any]] = {}
_basis_lock = threading.Lock()


def _fetch_tick_hour(symbol: str, hour: datetime) -> Optional[bytes]:
    """Raw tick file for one completed UTC hour, cached on disk. None if not published (yet)."""
    path = str(CACHE_DIR / symbol / "ticks" / f"{hour:%Y-%m-%dT%H}.bi5")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    url = TICK_URL.format(symbol=symbol, y=hour.year, m0=hour.month - 1, d=hour.day, h=hour.hour)
    for attempt in range(3):
        try:
            _time.sleep(REQUEST_PAUSE_S)
            r = _session().get(url, timeout=20)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            break
        except Exception as e:  # network trouble: try an older hour instead
            logger.debug("tick fetch %s %s failed: %s", symbol, hour, e)
            _time.sleep(1.5 * (attempt + 1))
    else:
        return None
    if not r.content:
        return None  # an empty file means the hour has not been published yet; do not cache it
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "wb") as f:
        f.write(r.content)
    os.replace(path + ".part", path)
    return r.content


def spot_5m_closes_from_ticks(symbol: str, hour: datetime, payload: bytes) -> pd.Series:
    """5-minute BID closes for one hour of Dukascopy ticks, indexed by bar open time (UTC)."""
    raw = lzma.decompress(payload)
    n = len(raw) // TICK.size
    if n == 0:
        return pd.Series(dtype=float)
    arr = np.array([TICK.unpack_from(raw, i * TICK.size) for i in range(n)], dtype=float)
    ts = pd.Timestamp(hour) + pd.to_timedelta(arr[:, 0].astype(np.int64), unit="ms")
    bids = pd.Series(arr[:, 2] / POINT_DIVISOR[symbol], index=ts)
    return bids.resample("5min", label="left", closed="left").last().dropna()


def measure_basis(futures_5m: pd.DataFrame, spot_symbol: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Median (futures close - spot BID close) over the latest hours both series cover."""
    duka = DUKA_SYMBOL[spot_symbol]
    now = now or datetime.now(timezone.utc)
    fut = futures_5m.copy()
    fut.index = pd.to_datetime(fut["datetime"], utc=True)
    fut_close = fut["close"].astype(float)
    if fut_close.empty:
        return None

    hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)  # last completed hour
    diffs = []
    used_hours = []
    for _ in range(MAX_HOURS_BACK):
        if hour < fut_close.index[0].to_pydatetime() - timedelta(hours=1):
            break
        if hour.weekday() != 5:  # nothing trades on Saturday
            payload = _fetch_tick_hour(duka, hour)
            if payload:
                spot = spot_5m_closes_from_ticks(duka, hour, payload)
                joined = pd.concat([fut_close, spot], axis=1, join="inner").dropna()
                if len(joined):
                    diffs.extend((joined.iloc[:, 0] - joined.iloc[:, 1]).tolist())
                    used_hours.append(hour)
        if len(diffs) >= 3 * MIN_OVERLAP_BARS:
            break
        hour -= timedelta(hours=1)

    if len(diffs) < MIN_OVERLAP_BARS:
        return None
    d = np.array(diffs)
    return {
        "basis": round(float(np.median(d)), 3),
        "spread_of_estimates": round(float(np.percentile(d, 75) - np.percentile(d, 25)), 3),
        "samples": len(d),
        "latest_hour": used_hours[0].strftime("%Y-%m-%dT%H:00Z"),
        "measured_at": now.isoformat(),
    }


def get_basis(futures_5m: pd.DataFrame, spot_symbol: str) -> Optional[Dict[str, Any]]:
    with _basis_lock:
        cached = _basis_cache.get(spot_symbol)
        if cached and _time.time() - cached["_t"] < BASIS_TTL_S:
            return cached
    b = measure_basis(futures_5m, spot_symbol)
    if b:
        b["_t"] = _time.time()
        with _basis_lock:
            _basis_cache[spot_symbol] = b
    return b


def futures_to_spot(futures_5m: pd.DataFrame, basis: float) -> pd.DataFrame:
    out = futures_5m.copy()
    for col in ("open", "high", "low", "close"):
        out[col] = (out[col].astype(float) - basis).round(3)
    return out


def fetch_spot_bars(spot_symbol: str, range_period: str = "1d") -> Optional[Dict[str, Any]]:
    """Latest 5M spot candles: {"df": DataFrame, "source": str, "basis": dict|None} or None."""
    from app.api.market_data import fetch_twelve_data, fetch_live_yahoo_bars

    outputsize = {"1d": 300, "5d": 1500}.get(range_period, 5000)  # Twelve Data's maximum is 5000
    df = fetch_twelve_data(spot_symbol, interval="5min", outputsize=outputsize)
    if df is not None and len(df):
        return {"df": df, "source": "TWELVE_DATA_SPOT", "basis": None}

    fut = fetch_live_yahoo_bars(FUTURES_SYMBOL[spot_symbol], interval="5m", range_period=range_period)
    if fut is None or not len(fut):
        return None
    basis = get_basis(fut, spot_symbol)
    if not basis:
        logger.warning("No spot reference for %s: refusing to use raw futures prices", spot_symbol)
        return None
    return {"df": futures_to_spot(fut, basis["basis"]), "source": "FUTURES_ADJUSTED_TO_SPOT", "basis": basis}
