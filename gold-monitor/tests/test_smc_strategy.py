"""Unit tests for Gold SMC Strategy Application."""
import unittest
import pandas as pd
from datetime import datetime, timezone
from app.smc.structure import find_swings, analyze_order_flow
from app.smc.fvg import find_fvgs, check_htf_fvg_mitigation
from app.smc.smt import detect_smt_divergence
from app.smc.strategy import check_three_candles_displacement, evaluate_strategy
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

    def test_pending_order_queue_and_two_tier_fill(self):
        """Tests that incoming signal creates pending order and fills on subsequent FVG boundary touch."""
        # Clean test tables
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")

        signal_result = {
            "signal": "BULLISH_ENTRY",
            "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {
                "side": "BUY",
                "entry_price": 2680.0,  # 50% CE
                "fvg_top": 2682.0,      # FVG boundary
                "fvg_bottom": 2678.0,
                "stop_loss": 2672.0,
                "take_profit": 2696.0,
                "rr_ratio": 2.0
            }
        }

        # Candle 1: Signal bar at 08:00 UTC (does not touch entry or boundary yet)
        candle1 = {
            "datetime": "2026-11-02T08:00:00Z",
            "open": 2683.0, "high": 2685.0, "low": 2682.5, "close": 2684.0
        }
        res1 = process_market_candle(candle1, signal_result)
        self.assertEqual(len(res1["pending"]), 1)
        self.assertEqual(len(res1["opened"]), 0)

        pending = get_pending_orders(status="PENDING")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["side"], "BUY")

        # Candle 2: Pullback bar wicks down to 2681.5 (touches FVG boundary 2682.0)
        candle2 = {
            "datetime": "2026-11-02T08:05:00Z",
            "open": 2684.0, "high": 2684.5, "low": 2681.5, "close": 2683.0
        }
        res2 = process_market_candle(candle2, signal_result={})
        self.assertEqual(len(res2["opened"]), 1)
        self.assertEqual(res2["opened"][0]["source"], "LIMIT_ORDER_FILL")

        # Pending order should now be marked FILLED
        pending_after = get_pending_orders(status="PENDING")
        self.assertEqual(len(pending_after), 0)

        open_trades = [t for t in get_paper_trades() if t["status"] == "OPEN"]
        self.assertEqual(len(open_trades), 1)

    def test_live_dynamic_trailing_ratchet(self):
        """Tests that open trade ratchets SL to lock profit when price reaches +1.4R and +2.0R."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")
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
        """Tests that identical signals on the same candle or entry price are not duplicated."""
        with connect() as conn:
            conn.execute("DELETE FROM gold_pending_orders")
            conn.execute("DELETE FROM gold_paper_trades")

        candle = {
            "datetime": "2026-11-02T10:00:00Z",
            "open": 2680.0, "high": 2682.0, "low": 2679.0, "close": 2681.0
        }
        signal_result = {
            "signal": "BULLISH_ENTRY",
            "session": "LONDON_OPEN_KILLZONE",
            "trade_plan": {
                "side": "BUY", "entry_price": 2680.0, "fvg_top": 2682.0,
                "stop_loss": 2675.0, "take_profit": 2690.0, "rr_ratio": 2.0
            }
        }
        res1 = process_market_candle(candle, signal_result)
        self.assertEqual(len(res1["opened"]), 1)

        # Call again with the exact same candle/signal (simulating consecutive polling cycles)
        res2 = process_market_candle(candle, signal_result)
        self.assertIn("DUPLICATE_SETUP_ALREADY_ACTIVE", res2.get("blocked_reason", ""))
        self.assertEqual(len(res2["pending"]), 0)
        self.assertEqual(len(res2["opened"]), 0)

if __name__ == "__main__":
    unittest.main()
