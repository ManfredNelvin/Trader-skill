"""Unit tests for Gold SMC Strategy Application."""
import os
import tempfile
import unittest
import pandas as pd
from datetime import datetime, timezone, timedelta
import app.config as app_config
import app.database.db as app_db
from app.smc.structure import find_swings, analyze_order_flow
from app.smc.fvg import find_fvgs, check_htf_fvg_mitigation
from app.smc.smt import detect_smt_divergence
from app.smc.strategy import (
    check_three_candles_displacement, evaluate_strategy, _select_structural_sl
)
from app.smc.sessions import get_session_info
from app.smc.news import check_economic_news_blackout, is_first_friday
from app.paper_trading.engine import (
    process_market_candle, get_performance_summary,
    calculate_forex_order_ticket
)
from app.database.db import (
    init_db, connect, get_pending_orders, create_pending_order,
    get_daily_desk_stats, get_paper_trades
)

class TestGoldSMC(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._orig_config_db = app_config.DB_PATH
        cls._orig_db_path = app_db.DB_PATH
        test_db = os.path.join(cls._tmp_dir.name, "test_gold_smc.db")
        app_config.DB_PATH = test_db
        app_db.DB_PATH = test_db

    @classmethod
    def tearDownClass(cls):
        app_config.DB_PATH = cls._orig_config_db
        app_db.DB_PATH = cls._orig_db_path
        cls._tmp_dir.cleanup()

    def setUp(self):
        init_db()

    def test_fvg_detection_and_ce50(self):
        """Tests that a 3-candle bullish gap is detected and CE is exactly at 50% midpoint."""
        candles = [
            {"datetime": "2026-11-01T10:00:00Z", "open": 2600.0, "high": 2605.0, "low": 2598.0, "close": 2604.0},
            {"datetime": "2026-11-01T10:05:00Z", "open": 2604.0, "high": 2620.0, "low": 2603.0, "close": 2618.0},
            {"datetime": "2026-11-01T10:10:00Z", "open": 2618.0, "high": 2625.0, "low": 2612.0, "close": 2622.0},
        ]
        df = pd.DataFrame(candles)
        fvgs = find_fvgs(df, min_gap_usd=0.20)
        self.assertEqual(len(fvgs), 1)
        f = fvgs[0]
        self.assertEqual(f["type"], "BULLISH")
        self.assertEqual(f["bottom"], 2605.0)  # Bar 0 High
        self.assertEqual(f["top"], 2612.0)     # Bar 2 Low
        self.assertEqual(f["ce_50"], 2608.5)   # 50% midpoint

    def test_three_candles_displacement(self):
        """Tests 3 consecutive green candles displacement on 5M."""
        green_candles = pd.DataFrame([
            {"datetime": "2026-11-01T12:00:00Z", "open": 2610.0, "high": 2612.0, "low": 2609.5, "close": 2611.5},
            {"datetime": "2026-11-01T12:05:00Z", "open": 2611.5, "high": 2615.0, "low": 2611.0, "close": 2614.5},
            {"datetime": "2026-11-01T12:10:00Z", "open": 2614.5, "high": 2618.0, "low": 2613.5, "close": 2617.5},
        ])
        disp = check_three_candles_displacement(green_candles, expected_direction="BULLISH")
        self.assertTrue(disp["passed"])
        self.assertTrue(disp["all_same_color"])

    def test_smt_divergence(self):
        """Tests Bullish SMT: Gold makes Lower Low while Silver makes Higher Low."""
        gold_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i:02d}:00Z", "open": 2600 - i, "high": 2602 - i, "low": 2598 - i, "close": 2599 - i}
            for i in range(25)
        ])
        # Inject swing lows: low at index 5 and lower low at index 18
        gold_df.loc[5, "low"] = 2580.0
        gold_df.loc[18, "low"] = 2570.0  # Lower Low on Gold

        silver_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i:02d}:00Z", "open": 30.0, "high": 30.5, "low": 29.8, "close": 30.2}
            for i in range(25)
        ])
        silver_df.loc[5, "low"] = 29.0
        silver_df.loc[18, "low"] = 29.5  # Higher Low on Silver

        smt = detect_smt_divergence(gold_df, silver_df)
        self.assertTrue(smt["has_smt"])
        self.assertEqual(smt["type"], "BULLISH_SMT")

    def test_session_killzones(self):
        """Tests London and NY Killzone detection."""
        london_time = datetime(2026, 11, 2, 8, 30, tzinfo=timezone.utc)  # Monday 08:30 UTC
        info = get_session_info(london_time)
        self.assertTrue(info["is_killzone"])
        self.assertEqual(info["session"], "LONDON_OPEN_KILLZONE")

        weekend_time = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)  # Saturday
        info_we = get_session_info(weekend_time)
        self.assertTrue(info_we["is_weekend"])
        self.assertFalse(info_we["allowed_to_trade"])

    def test_fvg_persists_during_retracement(self):
        """Tests that a 5M Bullish FVG remains active and passed when a subsequent pullback candle forms."""
        candles = pd.DataFrame([
            {"datetime": "2026-11-01T12:00:00Z", "open": 2610.0, "high": 2612.0, "low": 2609.5, "close": 2611.5},
            {"datetime": "2026-11-01T12:05:00Z", "open": 2611.5, "high": 2615.0, "low": 2611.0, "close": 2614.5},
            {"datetime": "2026-11-01T12:10:00Z", "open": 2614.5, "high": 2620.0, "low": 2613.5, "close": 2619.5},
            # Pullback / entry candle (red candle testing into the FVG)
            {"datetime": "2026-11-01T12:15:00Z", "open": 2619.5, "high": 2619.8, "low": 2613.0, "close": 2614.0},
        ])
        disp = check_three_candles_displacement(candles, expected_direction="BULLISH")
        self.assertTrue(disp["passed"])
        self.assertTrue(disp["fvg_formed"])
        self.assertEqual(disp["bottom"], 2612.0)
        self.assertEqual(disp["top"], 2613.5)

    def test_smt_no_false_positive(self):
        """Tests that when Gold and Silver move in sync (no divergence), SMT is reported as False."""
        gold_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i*5:02d}:00Z", "open": 2600.0, "high": 2605.0, "low": 2595.0, "close": 2602.0}
            for i in range(12)
        ])
        silver_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i*5:02d}:00Z", "open": 30.0, "high": 30.5, "low": 29.5, "close": 30.2}
            for i in range(12)
        ])
        smt = detect_smt_divergence(gold_df, silver_df)
        self.assertFalse(smt["has_smt"])
        self.assertEqual(smt["type"], "NONE")

    def test_economic_news_blackout_nfp(self):
        """Tests that NFP first Friday at 08:30 ET triggers Tier-1 news blackout."""
        # Nov 6, 2026 is the first Friday of Nov 2026. 08:30 EST = 13:30 UTC
        nfp_time = datetime(2026, 11, 6, 13, 30, tzinfo=timezone.utc)
        news = check_economic_news_blackout(nfp_time)
        self.assertTrue(news["in_blackout"])
        self.assertEqual(news["impact"], "CRITICAL")
        self.assertIn("Non-Farm Payrolls", news["event_name"])
        self.assertFalse(news["allowed_to_trade"])

    def test_economic_news_blackout_fomc(self):
        """Tests that scheduled FOMC rate decision triggers critical blackout."""
        # Oct 28, 2026 is an FOMC decision date. 14:00 EDT = 18:00 UTC
        fomc_time = datetime(2026, 10, 28, 18, 0, tzinfo=timezone.utc)
        news = check_economic_news_blackout(fomc_time)
        self.assertTrue(news["in_blackout"])
        self.assertEqual(news["impact"], "CRITICAL")
        self.assertIn("FOMC", news["event_name"])
        self.assertFalse(news["allowed_to_trade"])

    def test_economic_news_clear_regular_time(self):
        """Tests regular non-news session reports clear and allowed to trade."""
        regular_time = datetime(2026, 11, 2, 8, 30, tzinfo=timezone.utc)
        news = check_economic_news_blackout(regular_time)
        self.assertFalse(news["in_blackout"])
        self.assertTrue(news["allowed_to_trade"])

    def test_dxy_smt_divergence(self):
        """Tests Bullish SMT against DXY: Gold sweeps Lower Low while DXY fails to make Higher High."""
        gold_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i:02d}:00Z", "open": 2600 - i, "high": 2602 - i, "low": 2598 - i, "close": 2599 - i}
            for i in range(25)
        ])
        gold_df.loc[5, "low"] = 2580.0
        gold_df.loc[18, "low"] = 2570.0  # Lower Low on Gold

        dxy_df = pd.DataFrame([
            {"datetime": f"2026-11-01T10:{i:02d}:00Z", "open": 104.0, "high": 104.5, "low": 103.8, "close": 104.2}
            for i in range(25)
        ])
        dxy_df.loc[5, "high"] = 105.0
        dxy_df.loc[18, "high"] = 104.8  # Lower High on DXY (Dollar failed to push higher)

        smt = detect_smt_divergence(gold_df, silver_df=None, dxy_df=dxy_df)
        self.assertTrue(smt["has_smt"])
        self.assertEqual(smt["type"], "BULLISH_SMT")
        self.assertIn("DXY", smt["reason"])

    def test_gate7_news_blackout_in_strategy_evaluation(self):
        """Tests that Gate 7 is included in evaluate_strategy and blocks trade when news blackout is active."""
        df_4h = pd.DataFrame([
            {"datetime": "2026-11-06T00:00:00Z", "open": 2600.0, "high": 2650.0, "low": 2590.0, "close": 2640.0, "volume": 1000}
            for _ in range(30)
        ])
        df_1h = df_4h.copy()
        df_15m = df_4h.copy()
        df_5m = df_4h.copy()

        nfp_time = datetime(2026, 11, 6, 13, 30, tzinfo=timezone.utc)
        res = evaluate_strategy(df_4h, df_1h, df_15m, df_5m, current_time=nfp_time)
        gates = res["gates"]
        self.assertEqual(len(gates), 7)
        gate7 = gates[6]
        self.assertIn("7. Tier-1 USD News Blackout", gate7["gate"])
        self.assertEqual(gate7["status"], "FILTERED")
        self.assertIn("Non-Farm Payrolls", gate7["detail"])

    def test_forex_lot_calculation(self):
        """Tests Forex Gold (XAU/USD) lot calculation: 100 oz = 1.00 Standard Lot."""
        ticket = calculate_forex_order_ticket(
            equity=10000.0,
            risk_pct=0.01,  # $100 risk
            entry=2685.0,
            sl=2680.0,      # $5.00 stop distance
            tp=2697.0,      # 2.4R target
            side="BUY"
        )
        self.assertEqual(ticket["side"], "BUY")
        self.assertEqual(ticket["risk_usd"], 100.0)
        self.assertEqual(ticket["risk_distance_usd"], 5.0)
        self.assertEqual(ticket["pips_risk"], 50.0)
        # 100 / 5 = 20 oz. 20 oz / 100 oz per lot = 0.20 Standard Lots
        self.assertEqual(ticket["standard_lots"], 0.20)
        self.assertEqual(ticket["rr_ratio"], 2.4)
        self.assertIn("MetaTrader 5", ticket["mt5_snippet"])
        self.assertEqual(ticket["webhook_payload"]["symbol"], "XAUUSD")

    def test_pending_order_queue_fills_at_ce_on_next_candle(self):
        """A signal queues a limit at the 50% CE; touching only the FVG edge does not fill it."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")

        signal_result = {
            "signal": "BULLISH_ENTRY",
            "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {
                "side": "BUY", "entry_price": 2680.0, "fvg_top": 2682.0, "fvg_bottom": 2678.0,
                "stop_loss": 2672.0, "take_profit": 2696.0, "rr_ratio": 2.0
            }
        }
        spread = app_config.EXECUTION_SPREAD_USD

        # Signal candle wicks right through the CE: still no fill, the order did not exist yet
        candle1 = {"datetime": "2026-11-02T08:20:00Z", "open": 2683.0, "high": 2685.0, "low": 2675.0, "close": 2684.0}
        res1 = process_market_candle(candle1, signal_result)
        self.assertEqual(len(res1["pending"]), 1)
        self.assertEqual(len(res1["opened"]), 0)

        # Next candle only reaches the FVG edge: no fill (one order, one price)
        candle2 = {"datetime": "2026-11-02T08:25:00Z", "open": 2684.0, "high": 2684.5, "low": 2681.5, "close": 2683.0}
        res2 = process_market_candle(candle2, signal_result={})
        self.assertEqual(len(res2["opened"]), 0)

        # BID reaches the CE but ASK (BID + spread) does not: still no buy fill
        candle3 = {"datetime": "2026-11-02T08:30:00Z", "open": 2683.0, "high": 2683.5,
                   "low": 2680.0 - spread / 2, "close": 2682.0}
        res3 = process_market_candle(candle3, signal_result={})
        self.assertEqual(len(res3["opened"]), 0)

        # ASK reaches the CE: filled at exactly the CE
        candle4 = {"datetime": "2026-11-02T08:35:00Z", "open": 2682.0, "high": 2682.5,
                   "low": 2680.0 - spread - 0.5, "close": 2681.0}
        res4 = process_market_candle(candle4, signal_result={})
        self.assertEqual(len(res4["opened"]), 1)
        self.assertEqual(res4["opened"][0]["source"], "LIMIT_ORDER_FILL")
        self.assertAlmostEqual(res4["opened"][0]["price"], 2680.0, places=2)
        self.assertEqual(len(get_pending_orders(status="PENDING")), 0)

    def test_stop_on_fill_candle_is_a_loss_not_a_cancel(self):
        """Price falling through the CE and on to the stop in one candle fills, then stops out."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
        signal_result = {
            "signal": "BULLISH_ENTRY", "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {"side": "BUY", "entry_price": 2680.0, "fvg_top": 2682.0,
                           "stop_loss": 2672.0, "take_profit": 2696.0, "rr_ratio": 2.0}
        }
        process_market_candle({"datetime": "2026-11-02T08:20:00Z", "open": 2684, "high": 2685, "low": 2683, "close": 2684}, signal_result)
        res = process_market_candle({"datetime": "2026-11-02T08:25:00Z", "open": 2684, "high": 2700, "low": 2670, "close": 2671}, {})
        self.assertEqual(len(res["opened"]), 1)
        self.assertEqual(len(res["closed"]), 1)
        self.assertEqual(res["closed"][0]["reason"], "STOP_LOSS (same candle as fill)")
        self.assertLess(res["closed"][0]["r"], -1.0)  # slippage and commission make it slightly worse than -1R

    def test_same_candle_is_processed_once(self):
        """Polling the same candle again must not tick the order clock or re-check fills."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
        signal_result = {
            "signal": "BULLISH_ENTRY", "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {"side": "BUY", "entry_price": 2680.0, "stop_loss": 2672.0,
                           "take_profit": 2696.0, "rr_ratio": 2.0}
        }
        candle = {"datetime": "2026-11-02T08:20:00Z", "open": 2684, "high": 2685, "low": 2683, "close": 2684}
        process_market_candle(candle, signal_result)
        for _ in range(5):
            res = process_market_candle(candle, signal_result)
            self.assertIn("CANDLE_ALREADY_PROCESSED", res["blocked_reason"])
        self.assertEqual(get_pending_orders(status="PENDING")[0]["bars_remaining"], app_config.PENDING_ORDER_TTL_BARS)

    def test_pending_order_expires_after_ttl_candles(self):
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
        signal_result = {
            "signal": "BULLISH_ENTRY", "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {"side": "BUY", "entry_price": 2680.0, "stop_loss": 2672.0,
                           "take_profit": 2696.0, "rr_ratio": 2.0}
        }
        base = datetime(2026, 11, 2, 8, 20, tzinfo=timezone.utc)
        def candle(k):
            t = (base + timedelta(minutes=5 * k)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return {"datetime": t, "open": 2684, "high": 2685, "low": 2683, "close": 2684}
        process_market_candle(candle(0), signal_result)
        for k in range(1, app_config.PENDING_ORDER_TTL_BARS + 1):
            process_market_candle(candle(k), {})
        self.assertEqual(len(get_pending_orders(status="PENDING")), 1)  # still live after 16 candles
        process_market_candle(candle(app_config.PENDING_ORDER_TTL_BARS + 1), {})
        self.assertEqual(len(get_pending_orders(status="PENDING")), 0)

    def test_closed_candle_feed_skips_forming_candle(self):
        """The collector only hands the engine candles that have closed, each one once."""
        from app.paper_trading.engine import process_closed_candles
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
        c5 = [{"datetime": f"2026-11-02T08:{m:02d}:00Z", "open": 2680, "high": 2681, "low": 2679, "close": 2680, "volume": 1}
              for m in range(0, 30, 5)]
        now = datetime(2026, 11, 2, 8, 27, tzinfo=timezone.utc)  # the 08:25 candle is still forming
        first = process_closed_candles(c5, [], [], [], None, now=now)
        self.assertEqual(first["processed"], 1)
        self.assertEqual(first["events"][0]["candle"], "2026-11-02T08:20:00Z")
        again = process_closed_candles(c5, [], [], [], None, now=now)
        self.assertEqual(again["processed"], 0)
        later = process_closed_candles(c5, [], [], [], None, now=datetime(2026, 11, 2, 8, 31, tzinfo=timezone.utc))
        self.assertEqual([e["candle"] for e in later["events"]], ["2026-11-02T08:25:00Z"])

    def test_live_dynamic_trailing_ratchet(self):
        """Tests that open trade ratchets SL to lock profit when price reaches +1.4R and +2.0R."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
            conn.execute("""
                INSERT INTO gold_paper_trades (
                    symbol, side, status, entry_time, entry_price, units,
                    stop_loss, take_profit, risk_usd, setup_details,
                    initial_stop_loss, highest_r_reached, created_at
                )
                VALUES ('XAU/USD', 'BUY', 'OPEN', '2026-11-02T08:00:00Z', 2680.0, 10.0,
                        2675.0, 2695.0, 50.0, '{}', 2675.0, 0.0, datetime('now'))
            """)

        # Candle reaches +1.5R: entry=2680, SL=2675 (risk=$5.00). +1.4R is +$7.00 = 2687.0
        candle_ratchet = {
            "datetime": "2026-11-02T08:15:00Z",
            "open": 2684.0, "high": 2688.0, "low": 2683.0, "close": 2687.5
        }
        res = process_market_candle(candle_ratchet, signal_result={})
        self.assertEqual(len(res["ratchets"]), 1)
        # At +1.4R reached, SL locks at +0.75R: 2680 + (0.75 * 5.0) = 2683.75
        self.assertAlmostEqual(res["ratchets"][0]["new_sl"], 2683.75, places=2)

        # Subsequent candle pulls back and hits ratcheted SL
        candle_exit = {
            "datetime": "2026-11-02T08:20:00Z",
            "open": 2686.0, "high": 2686.5, "low": 2682.0, "close": 2682.5
        }
        res_exit = process_market_candle(candle_exit, signal_result={})
        self.assertEqual(len(res_exit["closed"]), 1)
        closed = res_exit["closed"][0]
        self.assertEqual(closed["reason"], "TRAILING_STOP_LOCK")
        self.assertGreater(closed["pnl"], 0.0)  # Profit was locked, not a loss!

    def test_desk_circuit_breaker(self):
        """Tests that after 2 losses in a day, desk circuit breaker halts new incoming signals."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
            # Insert 2 losing trades today
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            conn.execute("""
                INSERT INTO gold_paper_trades (
                    symbol, side, status, entry_time, entry_price, units, stop_loss,
                    take_profit, risk_usd, exit_time, exit_price, exit_reason, pnl_usd, r_multiple, setup_details, created_at
                )
                VALUES ('XAU/USD', 'BUY', 'CLOSED', ?, 2680.0, 10.0, 2675.0, 2695.0, 50.0,
                        ?, 2675.0, 'STOP_LOSS', -50.0, -1.0, '{}', datetime('now'))
            """, (f"{today_str}T08:00:00Z", f"{today_str}T08:30:00Z"))
            conn.execute("""
                INSERT INTO gold_paper_trades (
                    symbol, side, status, entry_time, entry_price, units, stop_loss,
                    take_profit, risk_usd, exit_time, exit_price, exit_reason, pnl_usd, r_multiple, setup_details, created_at
                )
                VALUES ('XAU/USD', 'BUY', 'CLOSED', ?, 2680.0, 10.0, 2675.0, 2695.0, 50.0,
                        ?, 2675.0, 'STOP_LOSS', -50.0, -1.0, '{}', datetime('now'))
            """, (f"{today_str}T09:00:00Z", f"{today_str}T09:30:00Z"))

        stats = get_daily_desk_stats(today_str)
        self.assertTrue(stats["circuit_breaker_active"])
        self.assertIn("MAX_DAILY_LOSSES_REACHED", stats["breaker_reason"])

        # Try to process incoming signal
        candle = {
            "datetime": f"{today_str}T10:00:00Z",
            "open": 2680.0, "high": 2682.0, "low": 2679.0, "close": 2681.0
        }
        signal_result = {
            "signal": "BULLISH_ENTRY",
            "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {
                "side": "BUY", "entry_price": 2680.0, "stop_loss": 2675.0,
                "take_profit": 2690.0, "rr_ratio": 2.0
            }
        }
        res = process_market_candle(candle, signal_result)
        self.assertIn("CIRCUIT_BREAKER", res.get("blocked_reason", ""))
        self.assertEqual(len(res["pending"]), 0)
        self.assertEqual(len(res["opened"]), 0)

    def test_setup_deduplication(self):
        """A later candle repeating an already-queued setup (same CE) is not queued twice."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")

        signal_result = {
            "signal": "BULLISH_ENTRY",
            "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {
                "side": "BUY", "entry_price": 2680.0, "fvg_top": 2682.0,
                "stop_loss": 2675.0, "take_profit": 2690.0, "rr_ratio": 2.0
            }
        }
        res1 = process_market_candle({"datetime": "2026-11-02T10:00:00Z", "open": 2683.0, "high": 2684.0,
                                      "low": 2682.0, "close": 2683.0}, signal_result)
        self.assertEqual(len(res1["pending"]), 1)
        self.assertEqual(len(res1["opened"]), 0)

        res2 = process_market_candle({"datetime": "2026-11-02T10:05:00Z", "open": 2683.0, "high": 2684.0,
                                      "low": 2682.0, "close": 2683.0}, signal_result)
        self.assertIn("DUPLICATE_SETUP_ALREADY_ACTIVE", res2.get("blocked_reason", ""))
        self.assertEqual(len(res2["pending"]), 0)
        self.assertEqual(len(res2["opened"]), 0)

    def test_london_open_blackout_blocks_judas_window(self):
        """Tests that 07:00-08:15 UTC London Open manipulation trap is filtered."""
        judas_time = datetime(2026, 12, 1, 7, 10, tzinfo=timezone.utc)
        info = get_session_info(judas_time)
        self.assertFalse(info["allowed_to_trade"])
        self.assertTrue(info["in_london_blackout"])
        self.assertIn("AVOID_LONDON_OPEN", info["reason"])

        clean_london = datetime(2026, 12, 1, 8, 20, tzinfo=timezone.utc)
        info_ok = get_session_info(clean_london)
        self.assertTrue(info_ok["allowed_to_trade"])
        self.assertEqual(info_ok["session"], "LONDON_OPEN_KILLZONE")

    def test_breakeven_ratchet_at_one_r(self):
        """Tests that reaching +1.0R ratchets SL to Breakeven (+spread) instead of taking a -1R loss."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
            conn.execute("""
                INSERT INTO gold_paper_trades (
                    symbol, side, status, entry_time, entry_price, units,
                    stop_loss, take_profit, risk_usd, setup_details,
                    initial_stop_loss, highest_r_reached, created_at
                )
                VALUES ('XAU/USD', 'BUY', 'OPEN', '2026-12-01T08:20:00Z', 3670.0, 5.0,
                        3650.0, 3710.0, 100.0, '{}', 3650.0, 0.0, datetime('now'))
            """)

        # +1.05R move: entry=3670, risk=20 -> high=3691.0 (+21.0 = +1.05R)
        candle_be = {
            "datetime": "2026-12-01T12:30:00Z",
            "open": 3685.0, "high": 3691.0, "low": 3684.0, "close": 3689.0
        }
        res = process_market_candle(candle_be, signal_result={})
        self.assertEqual(len(res["ratchets"]), 1)
        self.assertAlmostEqual(res["ratchets"][0]["new_sl"], 3670.0 + app_config.GOLD_SPREAD_USD, places=2)

        # Pullback stops out at breakeven instead of -1R
        candle_pullback = {
            "datetime": "2026-12-01T15:15:00Z",
            "open": 3675.0, "high": 3676.0, "low": 3640.0, "close": 3645.0
        }
        res_exit = process_market_candle(candle_pullback, signal_result={})
        self.assertEqual(len(res_exit["closed"]), 1)
        self.assertEqual(res_exit["closed"][0]["reason"], "TRAILING_STOP_LOCK")
        self.assertGreaterEqual(res_exit["closed"][0]["pnl"], 0.0)

    def test_catch_up_replays_every_missed_candle(self):
        """After hours offline, every missed candle is processed, so a stop hit during the outage is recorded."""
        from app.paper_trading.engine import process_closed_candles
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
            conn.execute("""
                INSERT INTO gold_paper_trades (symbol, side, status, entry_time, entry_price, units, stop_loss,
                    take_profit, risk_usd, setup_details, initial_stop_loss, highest_r_reached, created_at)
                VALUES ('XAU/USD', 'BUY', 'OPEN', '2026-11-03T08:00:00Z', 2680.0, 10.0, 2670.0, 2700.0, 100.0, '{}', 2670.0, 0.0, datetime('now'))
            """)
            conn.execute("INSERT INTO gold_engine_state (key, value) VALUES ('last_processed_candle', '2026-11-03T08:00:00Z')")
        base = datetime(2026, 11, 3, 8, 5, tzinfo=timezone.utc)
        c5 = []
        for k in range(72):  # six hours offline
            low = 2665.0 if k == 3 else 2679.0  # the stop is hit early in the outage
            c5.append({"datetime": (base + timedelta(minutes=5 * k)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "open": 2680, "high": 2681, "low": low, "close": 2680, "volume": 1})
        res = process_closed_candles(c5, [], [], [], None, now=base + timedelta(hours=6, minutes=1))
        self.assertEqual(res["processed"], 72)
        self.assertIsNone(res["gap_unfilled"])
        closed = [t for t in get_paper_trades() if t["status"] == "CLOSED"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_time"], "2026-11-03T08:20:00Z")

    def test_catch_up_reports_unavailable_gap(self):
        from app.paper_trading.engine import process_closed_candles
        with connect() as conn:
            conn.execute("DELETE FROM gold_paper_trades")
            conn.execute("DELETE FROM gold_engine_state")
            conn.execute("INSERT INTO gold_engine_state (key, value) VALUES ('last_processed_candle', '2026-11-03T08:00:00Z')")
        c5 = [{"datetime": "2026-11-03T12:00:00Z", "open": 2680, "high": 2681, "low": 2679, "close": 2680, "volume": 1}]
        res = process_closed_candles(c5, [], [], [], None, now=datetime(2026, 11, 3, 12, 6, tzinfo=timezone.utc))
        self.assertEqual(res["gap_unfilled"], {"from": "2026-11-03T08:00:00Z", "to": "2026-11-03T12:00:00Z"})

    def test_position_size_rounds_down_to_min_lot(self):
        """Size never exceeds the risk budget; a stop too wide for one lot step means no trade."""
        from app.paper_trading.engine import _calculate_position_size
        units, risk = _calculate_position_size(10000.0, 3670.0, 3650.0)  # $100 / $20 = 5 oz
        self.assertEqual(units, 5.0)
        self.assertAlmostEqual(risk, 100.0, places=2)
        units, risk = _calculate_position_size(10000.0, 3670.0, 3655.5)  # $100 / $14.5 = 6.9 -> 6 oz
        self.assertEqual(units, 6.0)
        self.assertLessEqual(risk, 100.0)
        self.assertEqual(_calculate_position_size(500.0, 3670.0, 3655.0), (0.0, 0.0))  # $5 / $15 < 1 oz

    def test_displacement_requires_real_fvg(self):
        """Tests that 3 green candles without a real imbalance gap (c3.low <= c1.high) do not pass."""
        no_gap_candles = pd.DataFrame([
            {"datetime": "2026-12-01T06:35:00Z", "open": 3664.0, "high": 3669.9, "low": 3662.6, "close": 3667.4},
            {"datetime": "2026-12-01T06:40:00Z", "open": 3667.4, "high": 3667.8, "low": 3662.5, "close": 3667.8},
            {"datetime": "2026-12-01T06:45:00Z", "open": 3667.7, "high": 3673.1, "low": 3667.5, "close": 3670.7},
        ])
        disp = check_three_candles_displacement(no_gap_candles, expected_direction="BULLISH")
        self.assertFalse(disp["passed"])
        self.assertFalse(disp["fvg_formed"])

    def test_smt_rejects_equal_lows(self):
        """Tests that identical benchmark lows (Silver flat) do not pass as Bullish SMT."""
        gold_df = pd.DataFrame([
            {"datetime": f"2026-12-01T05:{i*5:02d}:00Z", "open": 3660.0, "high": 3662.0, "low": 3658.0, "close": 3661.0}
            for i in range(12)
        ] + [
            {"datetime": f"2026-12-01T06:{i*5:02d}:00Z", "open": 3660.0, "high": 3662.0, "low": 3658.0, "close": 3661.0}
            for i in range(12)
        ])
        gold_df.loc[4, "low"] = 3655.0
        gold_df.loc[18, "low"] = 3650.0  # Lower Low on Gold

        silver_df = pd.DataFrame([
            {"datetime": dt, "open": 43.60, "high": 43.70, "low": 43.58, "close": 43.65}
            for dt in gold_df["datetime"]
        ])
        silver_df.loc[4, "low"] = 43.53
        silver_df.loc[18, "low"] = 43.53  # Equal low -> NOT divergence

        smt = detect_smt_divergence(gold_df, silver_df)
        self.assertFalse(smt["has_smt"])

    def test_structural_sl_ignores_distant_asian_low(self):
        """Tests that SL anchors to recent setup swing low ($3650) rather than distant earlier low ($3637.9)."""
        swings_15m = [
            {"type": "LOW", "price": 3637.9, "datetime": "2026-12-01T03:15:00Z"},
            {"type": "LOW", "price": 3650.0, "datetime": "2026-12-01T06:00:00Z"},
        ]
        risk_dist = _select_structural_sl(
            side="BUY", entry_price=3667.35, fvg_edge=3664.0,
            swings_15m=swings_15m, swings_5m=[], curr_price=3670.0
        )
        # Should use 3650.0 (distance = 17.35 + spread 0.25 = 17.60), NOT 3637.9
        self.assertAlmostEqual(risk_dist, 17.60, places=2)

if __name__ == "__main__":
    unittest.main()
