"""Real historical XAUUSD / XAGUSD data from Dukascopy's free datafeed.

Downloads 1-minute BID and ASK candles per day (one small LZMA file each),
caches them under data/dukascopy/, and builds 5-minute bars that carry both
sides of the book, so the backtest can charge the spread that was really
quoted at the time.

Nothing here invents prices: a day that cannot be downloaded raises an error
instead of being filled with synthetic or interpolated candles.
"""
import lzma
import os
import struct
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import threading

import requests

from app.config import BASE_DIR

FEED_URL = "https://datafeed.dukascopy.com/datafeed/{symbol}/{y:04d}/{m0:02d}/{d:02d}/{side}_candles_min_1.bi5"
CACHE_DIR = BASE_DIR / "data" / "dukascopy"
# Dukascopy stores metals as integer points: price = value / 1000
POINT_DIVISOR = {"XAUUSD": 1000.0, "XAGUSD": 1000.0}
RECORD = struct.Struct(">5if")  # seconds-from-midnight, open, close, low, high, volume
REQUEST_PAUSE_S = 0.35  # the feed resets or 503s bursts of requests; stay polite
_local = threading.local()


def _session() -> requests.Session:
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers["User-Agent"] = "gold-monitor-backtest/1.0"
    return _local.session


class DataUnavailableError(RuntimeError):
    """Raised when real market data cannot be obtained. The backtest never falls back to fake data."""


def _cache_path(symbol: str, day: date, side: str) -> str:
    return str(CACHE_DIR / symbol / f"{day.isoformat()}_{side}.bi5")


def _download_day(symbol: str, day: date, side: str, retries: int = 8) -> bytes:
    path = _cache_path(symbol, day, side)
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()

    url = FEED_URL.format(symbol=symbol, y=day.year, m0=day.month - 1, d=day.day, side=side)
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            _time.sleep(REQUEST_PAUSE_S)
            r = _session().get(url, timeout=30)
            if r.status_code == 404:
                payload = b""  # no file published for this day (market closed)
                break
            r.raise_for_status()
            payload = r.content
            break
        except requests.RequestException as e:  # the feed resets bursts of connections; back off and retry
            last_err = e
            _local.__dict__.pop("session", None)  # drop a reset connection
            _time.sleep(min(60.0, 2.0 * 2 ** attempt))
    else:
        raise DataUnavailableError(f"Could not download {symbol} {side} {day}: {last_err}")

    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(payload)
    os.replace(tmp, path)
    return payload


def _decode_day(symbol: str, day: date, payload: bytes) -> pd.DataFrame:
    cols = ["datetime", "open", "high", "low", "close", "volume"]
    if not payload:
        return pd.DataFrame(columns=cols)
    raw = lzma.decompress(payload)
    n = len(raw) // RECORD.size
    arr = np.array([RECORD.unpack_from(raw, i * RECORD.size) for i in range(n)], dtype=float)
    div = POINT_DIVISOR[symbol]
    midnight = pd.Timestamp(day, tz="UTC")
    df = pd.DataFrame({
        "datetime": midnight + pd.to_timedelta(arr[:, 0].astype(int), unit="s"),
        "open": arr[:, 1] / div,
        "high": arr[:, 4] / div,
        "low": arr[:, 3] / div,
        "close": arr[:, 2] / div,
        "volume": arr[:, 5],
    })
    # Dukascopy pads closed-market minutes with flat zero-volume candles: drop them
    return df[df["volume"] > 0]


def load_minutes(symbol: str, start: date, end: date, side: str = "BID", workers: int = 2) -> pd.DataFrame:
    """1-minute candles for [start, end) for one side of the book."""
    days = [start + timedelta(days=i) for i in range((end - start).days)]
    days = [d for d in days if d.weekday() != 5]  # Saturday never trades

    def fetch(d: date) -> pd.DataFrame:
        return _decode_day(symbol, d, _download_day(symbol, d, side))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        frames = list(pool.map(fetch, days))
    frames = [f for f in frames if len(f)]
    if not frames:
        raise DataUnavailableError(f"No {symbol} {side} data between {start} and {end}")
    return pd.concat(frames, ignore_index=True).sort_values("datetime").reset_index(drop=True)


def _to_5m(df_1m: pd.DataFrame) -> pd.DataFrame:
    out = df_1m.set_index("datetime").resample("5min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna(subset=["open"])
    return out


def load_5m_bars(symbol: str, start: date, end: date, with_ask: bool = True) -> pd.DataFrame:
    """5-minute bars built from real 1-minute candles.

    Columns: datetime (ISO string, UTC bar open), open/high/low/close (BID),
    and when with_ask=True: ask_open/ask_high/ask_low/ask_close.
    """
    bid = _to_5m(load_minutes(symbol, start, end, "BID"))
    if with_ask:
        ask = _to_5m(load_minutes(symbol, start, end, "ASK"))
        ask = ask.rename(columns={c: f"ask_{c}" for c in ("open", "high", "low", "close")}).drop(columns="volume")
        bid = bid.join(ask, how="inner")
    bid = bid.reset_index()
    bid["datetime"] = bid["datetime"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    for c in bid.columns:
        if c not in ("datetime", "volume"):
            bid[c] = bid[c].round(3)
    return bid


def default_window(days: int = 365, today: Optional[date] = None) -> Dict[str, date]:
    """The last `days` complete UTC days, ending yesterday."""
    today = today or datetime.now(timezone.utc).date()
    return {"start": today - timedelta(days=days), "end": today}
