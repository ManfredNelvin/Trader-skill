"""Tests that pin down the backtest's honesty rules: no lookahead, real fills, pessimistic bars."""
import unittest
from datetime import timedelta

import pandas as pd

from app.backtest.runner import BacktestConfig, simulate, size_position

START = pd.Timestamp("2026-11-10T14:15:00Z")  # Tuesday, inside the NY killzone, after the 13:20-14:10 filter


def make_bars(rows, spread=0.0, start=START):
    """rows: list of (open, high, low, close) BID prices. ASK = BID + spread."""
    out = []
    for k, (o, h, l, c) in enumerate(rows):
        out.append({
            "datetime": (start + timedelta(minutes=5 * k)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": o, "high": h, "low": l, "close": c, "volume": 1.0,
            "ask_open": o + spread, "ask_high": h + spread, "ask_low": l + spread, "ask_close": c + spread,
        })
    return pd.DataFrame(out)


def signal_at(bar_index, side, entry, sl, tp, start=START):
    """Stub strategy: fires one plan when the bar at `bar_index` closes."""
    when = (start + timedelta(minutes=5 * bar_index)).to_pydatetime()

    def evaluate(df_4h, df_1h, df_15m, df_5m, silver, current_time=None):
        if current_time == when:
            return {"signal": f"{'BULLISH' if side == 'BUY' else 'BEARISH'}_ENTRY", "session": "TEST", "gates": [],
                    "trade_plan": {"side": side, "entry_price": entry, "stop_loss": sl, "take_profit": tp, "rr_ratio": 2.0}}
        return {"signal": "NEUTRAL", "trade_plan": None, "gates": []}
    return evaluate


def cfg(**kw):
    base = dict(version="v1_baseline", trailing=False, capital=100000.0, risk_pct=0.01, warmup_bars=0,
                commission_per_lot_rt=0.0, stop_slippage_usd=0.0, ny_open_filter=False)
    base.update(kw)
    return BacktestConfig(**base)


FLAT = (2000.0, 2000.5, 1999.5, 2000.0)


class TestNoLookahead(unittest.TestCase):
    def test_strategy_only_sees_closed_higher_timeframe_bars(self):
        start = pd.Timestamp("2026-11-10T00:00:00Z")
        n = 16 * 12  # 00:00 -> 16:00
        rows = [(2000 + k * 0.1, 2000.5 + k * 0.1, 1999.5 + k * 0.1, 2000 + k * 0.1) for k in range(n)]
        seen = []

        def spy(df_4h, df_1h, df_15m, df_5m, silver, current_time=None):
            seen.append((pd.Timestamp(current_time), df_4h, df_1h, df_15m, df_5m))
            return {"signal": "NEUTRAL", "trade_plan": None, "gates": []}

        simulate(make_bars(rows, start=start), None, cfg(), evaluate=spy)
        self.assertTrue(seen)
        for now_open, d4, d1, d15, d5 in seen:
            now_close = now_open + timedelta(minutes=5)
            self.assertEqual(pd.Timestamp(d5["datetime"].iloc[-1]), now_open)
            for df, span in ((d4, timedelta(hours=4)), (d1, timedelta(hours=1)), (d15, timedelta(minutes=15))):
                last_close = pd.Timestamp(df["datetime"].iloc[-1]) + span
                self.assertLessEqual(last_close, now_close, "a higher-timeframe bar that had not closed was used")
                self.assertGreater(last_close, now_close - span, "the latest closed bar was skipped (stale data)")


class TestFills(unittest.TestCase):
    def test_limit_cannot_fill_on_the_signal_bar(self):
        rows = [FLAT] * 5 + [(2000, 2001, 1995, 2000)] + [(2000, 2002, 1999, 2001)] * 20
        res = simulate(make_bars(rows), None, cfg(pending_ttl_bars=10), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["metrics"]["orders"]["expired"], 1)

    def test_limit_fills_on_a_later_bar(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2011, 1997, 2010)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertEqual(len(res["trades"]), 1)
        t = res["trades"][0]
        self.assertEqual(t["entry_time"], (START + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(t["exit_reason"], "TAKE_PROFIT")

    def test_buy_limit_needs_the_ask_to_reach_it(self):
        # BID dips to 1995.9 but ASK (BID + 0.60) only reaches 1996.5: a buy limit at 1996 never fills
        rows = [FLAT] * 6 + [(2000, 2001, 1995.9, 1998)] + [FLAT] * 20
        res = simulate(make_bars(rows, spread=0.6), None, cfg(pending_ttl_bars=5),
                       evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertEqual(res["trades"], [])

    def test_long_exits_on_bid_so_spread_is_paid(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2010.2, 1997, 2010)] + [FLAT] * 3
        res = simulate(make_bars(rows, spread=0.5), None, cfg(), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        t = res["trades"][0]
        self.assertEqual(t["entry_price"], 1996.0)
        self.assertEqual(t["exit_price"], 2010.0)


class TestPessimisticBars(unittest.TestCase):
    def test_stop_wins_when_bar_hits_stop_and_target(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2011, 1989, 2000)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        t = res["trades"][0]
        self.assertTrue(t["exit_reason"].startswith("STOP_LOSS"))
        self.assertAlmostEqual(t["r_multiple"], -1.0, places=2)

    def test_stop_touched_on_fill_bar_is_a_loss(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1989, 1992)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertEqual(res["trades"][0]["exit_reason"], "STOP_LOSS (same bar as fill)")

    def test_no_target_credited_on_fill_bar(self):
        rows = [FLAT] * 6 + [(2000, 2015, 1995, 2005)] + [(2005, 2006, 1989, 1991)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertTrue(res["trades"][0]["exit_reason"].startswith("STOP_LOSS"))

    def test_gap_through_stop_fills_at_the_open(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1985, 1986, 1984, 1985)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(stop_slippage_usd=0.1), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertAlmostEqual(res["trades"][0]["exit_price"], 1984.9, places=3)

    def test_trailing_stop_does_not_move_within_the_same_bar(self):
        # Bar reaches +1R (breakeven trigger) and then the original stop in the same bar: full loss, not breakeven
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2003, 1989, 1990)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(trailing=True, version="v2_upgraded"),
                       evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2020.0))
        self.assertAlmostEqual(res["trades"][0]["r_multiple"], -1.0, places=2)

    def test_trailing_stop_applies_from_next_bar(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2003, 1997, 2002)] + [(2002, 2002, 1995, 1996)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(trailing=True, version="v2_upgraded"),
                       evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2020.0))
        t = res["trades"][0]
        self.assertEqual(t["exit_reason"], "TRAILING_STOP")
        self.assertAlmostEqual(t["r_multiple"], 0.04, places=2)  # breakeven + 0.25 lock


class TestSizingAndCosts(unittest.TestCase):
    def test_rounds_down_to_min_lot_and_skips_when_too_small(self):
        c = cfg(capital=500.0)
        self.assertEqual(size_position(500.0, 0.01, 2000.0, 1990.0, c), 0.0)  # $5 risk / $10 stop = 0.5 oz < 1 oz
        self.assertEqual(size_position(10000.0, 0.01, 2000.0, 1990.0, c), 10.0)
        self.assertEqual(size_position(10000.0, 0.01, 2000.0, 1987.0, c), 7.0)  # 7.69 oz -> 7 oz

    def test_min_lot_skip_is_counted(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(capital=500.0), evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["metrics"]["orders"]["skipped_min_lot"], 1)

    def test_commission_reduces_pnl(self):
        rows = [FLAT] * 6 + [(2000, 2001, 1995, 1998)] + [(1998, 2011, 1997, 2010)] + [FLAT] * 3
        res = simulate(make_bars(rows), None, cfg(commission_per_lot_rt=7.0),
                       evaluate=signal_at(5, "BUY", 1996.0, 1990.0, 2010.0))
        t = res["trades"][0]
        self.assertAlmostEqual(t["pnl_usd"], 14.0 * t["units"] - t["units"] / 100.0 * 7.0, places=1)


if __name__ == "__main__":
    unittest.main()
