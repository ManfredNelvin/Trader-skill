"""Tests for the live spot feed: basis measurement, no raw futures, and the futures -> spot switch."""
import lzma
import os
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import pandas as pd

import app.config as app_config
import app.database.db as app_db
from app.api import spot_feed, live_store
from app.database.db import connect, init_db, read_candles, save_candles, get_engine_state, create_pending_order


def tick_payload(hour: datetime, bid_at_minute):
    """LZMA tick file with one tick per minute; bid_at_minute(m) -> spot bid price."""
    recs = b""
    for m in range(60):
        bid = bid_at_minute(m)
        recs += struct.pack(">3i2f", m * 60000 + 59000, int(round((bid + 0.5) * 1000)), int(round(bid * 1000)), 1.0, 1.0)
    return lzma.compress(recs, format=lzma.FORMAT_ALONE)


def futures_frame(start: datetime, hours: int, price_at):
    rows = []
    for k in range(hours * 12):
        t = start + timedelta(minutes=5 * k)
        p = price_at(t)
        rows.append({"datetime": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 10})
    return pd.DataFrame(rows)


START = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)  # Thursday


def spot_price(t: datetime) -> float:
    return 3700.0 + (t - START).total_seconds() / 3600.0  # drifts $1 an hour


class TestBasis(unittest.TestCase):
    def test_measures_futures_minus_spot(self):
        fut = futures_frame(START, 6, lambda t: spot_price(t) + 21.5)

        def fake_hour(symbol, hour):
            if not (START <= hour < START + timedelta(hours=6)):
                return None
            return tick_payload(hour, lambda m: spot_price(hour + timedelta(minutes=m)))

        with mock.patch.object(spot_feed, "_fetch_tick_hour", side_effect=fake_hour):
            b = spot_feed.measure_basis(fut, "XAU/USD", now=START + timedelta(hours=6, minutes=10))
        self.assertIsNotNone(b)
        self.assertAlmostEqual(b["basis"], 21.5, delta=0.1)
        self.assertEqual(b["latest_hour"], "2026-12-10T13:00Z")

    def test_no_spot_reference_gives_none(self):
        fut = futures_frame(START, 3, lambda t: 3720.0)
        with mock.patch.object(spot_feed, "_fetch_tick_hour", return_value=None):
            self.assertIsNone(spot_feed.measure_basis(fut, "XAU/USD", now=START + timedelta(hours=3)))

    def test_futures_to_spot_shifts_every_price(self):
        fut = futures_frame(START, 1, lambda t: 3720.0)
        spot = spot_feed.futures_to_spot(fut, 20.0)
        for col in ("open", "high", "low", "close"):
            self.assertTrue(((fut[col] - spot[col]).round(6) == 20.0).all())
        self.assertTrue((spot["volume"] == fut["volume"]).all())


class TestFetchSpotBars(unittest.TestCase):
    def test_refuses_raw_futures_without_basis(self):
        fut = futures_frame(START, 1, lambda t: 3720.0)
        with mock.patch("app.api.market_data.fetch_twelve_data", return_value=None), \
             mock.patch("app.api.market_data.fetch_live_yahoo_bars", return_value=fut), \
             mock.patch.object(spot_feed, "get_basis", return_value=None):
            self.assertIsNone(spot_feed.fetch_spot_bars("XAU/USD"))

    def test_prefers_twelve_data_spot(self):
        td = futures_frame(START, 1, lambda t: 3700.0)
        with mock.patch("app.api.market_data.fetch_twelve_data", return_value=td), \
             mock.patch("app.api.market_data.fetch_live_yahoo_bars") as yahoo:
            res = spot_feed.fetch_spot_bars("XAU/USD")
        self.assertEqual(res["source"], "TWELVE_DATA_SPOT")
        yahoo.assert_not_called()

    def test_adjusts_futures_with_basis(self):
        fut = futures_frame(START, 1, lambda t: 3720.0)
        with mock.patch("app.api.market_data.fetch_twelve_data", return_value=None), \
             mock.patch("app.api.market_data.fetch_live_yahoo_bars", return_value=fut), \
             mock.patch.object(spot_feed, "get_basis", return_value={"basis": 20.0}):
            res = spot_feed.fetch_spot_bars("XAU/USD")
        self.assertEqual(res["source"], "FUTURES_ADJUSTED_TO_SPOT")
        self.assertAlmostEqual(float(res["df"]["close"].iloc[-1]), 3700.0)


class TestSwitchToSpot(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (app_config.DB_PATH, app_db.DB_PATH)
        app_config.DB_PATH = app_db.DB_PATH = os.path.join(self._tmp.name, "t.db")
        init_db()
        fut = futures_frame(START, 2, lambda t: 3720.0)
        save_candles("XAU/USD", "5min", fut.to_dict(orient="records"))
        create_pending_order(symbol="XAU/USD", side="BUY", created_time="2026-12-10T09:00:00Z", entry_ce=3715.0,
                             fvg_boundary=3716.0, stop_loss=3705.0, take_profit=3740.0, units=5.0, risk_usd=50.0,
                             bars_remaining=16, setup_details={})
        with connect() as conn:
            conn.execute("""
                INSERT INTO gold_paper_trades (symbol, side, status, entry_time, entry_price, units, stop_loss,
                    take_profit, risk_usd, setup_details, initial_stop_loss, highest_r_reached, created_at)
                VALUES ('XAU/USD', 'BUY', 'OPEN', '2026-12-10T09:00:00Z', 3720.0, 5.0, 3710.0, 3740.0, 50.0, '{}', 3710.0, 0.0, datetime('now'))
            """)

    def tearDown(self):
        app_config.DB_PATH, app_db.DB_PATH = self._orig
        self._tmp.cleanup()

    def test_switch_clears_futures_candles_and_shifts_open_trades(self):
        with mock.patch.object(live_store, "fetch_live_yahoo_bars", return_value=futures_frame(START, 1, lambda t: 3720.0)), \
             mock.patch.object(live_store, "get_basis", return_value={"basis": 20.0}):
            self.assertTrue(live_store.switch_to_spot_if_needed())
        self.assertEqual(read_candles("XAU/USD", "5min"), [])
        self.assertEqual(get_engine_state("price_basis"), "SPOT")
        with connect() as conn:
            t = dict(conn.execute("SELECT * FROM gold_paper_trades").fetchone())
            p = dict(conn.execute("SELECT * FROM gold_pending_orders").fetchone())
        self.assertEqual((t["entry_price"], t["stop_loss"], t["take_profit"], t["initial_stop_loss"]), (3700.0, 3690.0, 3720.0, 3690.0))
        self.assertEqual(p["status"], "CANCELLED_FEED_SWITCH")
        # Second call is a no-op
        with mock.patch.object(live_store, "get_basis") as gb:
            self.assertTrue(live_store.switch_to_spot_if_needed())
            gb.assert_not_called()

    def test_switch_waits_when_open_trades_cannot_be_converted(self):
        with mock.patch.object(live_store, "fetch_live_yahoo_bars", return_value=futures_frame(START, 1, lambda t: 3720.0)), \
             mock.patch.object(live_store, "get_basis", return_value=None):
            self.assertFalse(live_store.switch_to_spot_if_needed())
        self.assertNotEqual(get_engine_state("price_basis"), "SPOT")
        self.assertEqual(len(read_candles("XAU/USD", "5min")), 24)

    def test_higher_timeframes_rebuilt_from_stored_candles(self):
        with connect() as conn:
            conn.execute("DELETE FROM gold_candles")
        first = futures_frame(START, 1, lambda t: 3700.0)
        second = futures_frame(START + timedelta(hours=1), 1, lambda t: 3710.0)
        live_store.save_gold_timeframes(first)
        live_store.save_gold_timeframes(second)  # a later fetch that only covers the second hour
        h1 = read_candles("XAU/USD", "1h")
        self.assertEqual([c["close"] for c in h1], [3700.0, 3710.0])
        h4 = read_candles("XAU/USD", "4h")
        self.assertEqual((h4[-1]["high"], h4[-1]["low"]), (3711.0, 3699.0))  # spans both hours, not just the latest fetch


if __name__ == "__main__":
    unittest.main()
