"""SMT (Smart Money Technique) Divergence Engine.
Compares correlated assets: Gold (XAU/USD / GC=F) vs Silver (XAG/USD / SI=F) and DXY (Dollar Index).
Strict institutional ICT SMT:
- Bullish SMT:
    * Gold sweeps liquidity to a Lower Low (LL) while Silver holds a Higher Low (HL)
    * Gold sweeps to a Lower Low while DXY fails to make a Higher High
- Bearish SMT:
    * Gold reaches a Higher High (HH) while Silver fails and forms a Lower High (LH)
    * Gold reaches a Higher High while DXY fails to make a Lower Low
No synthetic/fake fallbacks: if no divergence exists, SMT is reported as WAITING.
"""
import pandas as pd
from typing import Dict, Any, Optional
from app.smc.structure import find_swings

def detect_smt_divergence(
    gold_df: pd.DataFrame,
    silver_df: Optional[pd.DataFrame] = None,
    dxy_df: Optional[pd.DataFrame] = None
) -> Dict[str, Any]:
    """
    Detects institutional SMT divergence between Gold and Silver (or DXY) across correlated swing points.
    Matches swings based on synchronized bar index and time window (within +-2 bars).
    """
    if gold_df is None or len(gold_df) < 10:
        return {
            "has_smt": False,
            "type": "NONE",
            "reason": "Insufficient Gold candle data for SMT analysis",
            "detail": {}
        }

    if (silver_df is None or len(silver_df) < 10) and (dxy_df is None or len(dxy_df) < 10):
        return {
            "has_smt": False,
            "type": "NONE",
            "reason": "Silver/DXY benchmark data not available for SMT comparison",
            "detail": {}
        }

    # Find swing highs and swing lows on Gold
    gold_swings = find_swings(gold_df, window=2)
    gold_highs = [s for s in gold_swings if s["type"] == "HIGH"]
    gold_lows = [s for s in gold_swings if s["type"] == "LOW"]
    gold_len = len(gold_df)

    def get_benchmark_extreme_around(bench_df: pd.DataFrame, gold_idx: int, window: int = 2, is_high: bool = False) -> float:
        bench_len = len(bench_df)
        bench_has_dt = "datetime" in bench_df.columns and "datetime" in gold_df.columns
        if bench_has_dt and gold_idx < gold_len:
            target_dt = str(gold_df["datetime"].iloc[gold_idx])
            b_matches = bench_df.index[bench_df["datetime"] == target_dt].tolist()
            b_idx = b_matches[0] if b_matches else int(gold_idx * (bench_len / max(1, gold_len)))
        else:
            b_idx = int(gold_idx * (bench_len / max(1, gold_len)))

        start_i = max(0, b_idx - window)
        end_i = min(bench_len, b_idx + window + 1)
        sub_df = bench_df.iloc[start_i:end_i]
        if len(sub_df) == 0:
            return float(bench_df["close"].iloc[-1])
        return float(sub_df["high"].max()) if is_high else float(sub_df["low"].min())

    # 1. Check Bullish SMT
    if len(gold_lows) >= 2:
        n_lows = len(gold_lows)
        for i in range(n_lows - 1, max(0, n_lows - 4), -1):
            curr_low = gold_lows[i]
            for j in range(i - 1, max(-1, i - 4), -1):
                if j < 0:
                    break
                prev_low = gold_lows[j]
                if curr_low["index"] - prev_low["index"] < 4:
                    continue
                gl_curr = float(curr_low["price"])
                gl_prev = float(prev_low["price"])

                # Gold must form a Lower Low
                if gl_curr < gl_prev:
                    # Check Silver (Positively correlated: Silver must strictly hold a Higher Low)
                    if silver_df is not None and len(silver_df) >= 10:
                        sl_curr = get_benchmark_extreme_around(silver_df, curr_low["index"], window=2, is_high=False)
                        sl_prev = get_benchmark_extreme_around(silver_df, prev_low["index"], window=2, is_high=False)
                        if sl_curr > sl_prev:
                            return {
                                "has_smt": True,
                                "type": "BULLISH_SMT",
                                "asset": "SILVER (XAG/USD)",
                                "reason": f"BULLISH SMT CONFIRMED: Gold swept lower (${gl_curr:.2f} < ${gl_prev:.2f}) while Silver held strictly higher (${sl_curr:.2f} > ${sl_prev:.2f})",
                                "gold_swing": f"Lower Low (${gl_curr:.2f} vs ${gl_prev:.2f})",
                                "benchmark_swing": f"Higher Low (${sl_curr:.2f} vs ${sl_prev:.2f})",
                                "detail": {
                                    "gold_lows": [gl_prev, gl_curr],
                                    "silver_lows": [sl_prev, sl_curr],
                                    "gold_times": [prev_low.get("datetime"), curr_low.get("datetime")]
                                }
                            }

                    # Check DXY (Inversely correlated: DXY must strictly fail to make a Higher High)
                    if dxy_df is not None and len(dxy_df) >= 10:
                        dxy_curr = get_benchmark_extreme_around(dxy_df, curr_low["index"], window=2, is_high=True)
                        dxy_prev = get_benchmark_extreme_around(dxy_df, prev_low["index"], window=2, is_high=True)
                        if dxy_curr < dxy_prev:
                            return {
                                "has_smt": True,
                                "type": "BULLISH_SMT",
                                "asset": "DXY (US Dollar Index)",
                                "reason": f"BULLISH SMT CONFIRMED: Gold swept lower (${gl_curr:.2f} < ${gl_prev:.2f}) while DXY formed Lower High ({dxy_curr:.2f} < {dxy_prev:.2f})",
                                "gold_swing": f"Lower Low (${gl_curr:.2f} vs ${gl_prev:.2f})",
                                "benchmark_swing": f"Lower High on DXY ({dxy_curr:.2f} vs {dxy_prev:.2f})",
                                "detail": {
                                    "gold_lows": [gl_prev, gl_curr],
                                    "dxy_highs": [dxy_prev, dxy_curr],
                                    "gold_times": [prev_low.get("datetime"), curr_low.get("datetime")]
                                }
                            }

    # 2. Check Bearish SMT
    if len(gold_highs) >= 2:
        n_highs = len(gold_highs)
        for i in range(n_highs - 1, max(0, n_highs - 4), -1):
            curr_high = gold_highs[i]
            for j in range(i - 1, max(-1, i - 4), -1):
                if j < 0:
                    break
                prev_high = gold_highs[j]
                if curr_high["index"] - prev_high["index"] < 4:
                    continue
                gh_curr = float(curr_high["price"])
                gh_prev = float(prev_high["price"])

                # Gold pushed to a Higher High
                if gh_curr > gh_prev:
                    # Check Silver (Positively correlated: Silver must strictly form a Lower High)
                    if silver_df is not None and len(silver_df) >= 10:
                        sh_curr = get_benchmark_extreme_around(silver_df, curr_high["index"], window=2, is_high=True)
                        sh_prev = get_benchmark_extreme_around(silver_df, prev_high["index"], window=2, is_high=True)
                        if sh_curr < sh_prev:
                            return {
                                "has_smt": True,
                                "type": "BEARISH_SMT",
                                "asset": "SILVER (XAG/USD)",
                                "reason": f"BEARISH SMT CONFIRMED: Gold pushed higher (${gh_curr:.2f} > ${gh_prev:.2f}) while Silver formed Lower High (${sh_curr:.2f} < ${sh_prev:.2f})",
                                "gold_swing": f"Higher High (${gh_curr:.2f} vs ${gh_prev:.2f})",
                                "benchmark_swing": f"Lower High (${sh_curr:.2f} vs ${sh_prev:.2f})",
                                "detail": {
                                    "gold_highs": [gh_prev, gh_curr],
                                    "silver_highs": [sh_prev, sh_curr],
                                    "gold_times": [prev_high.get("datetime"), curr_high.get("datetime")]
                                }
                            }

                    # Check DXY (Inversely correlated: DXY must strictly make a Higher Low)
                    if dxy_df is not None and len(dxy_df) >= 10:
                        dxy_curr = get_benchmark_extreme_around(dxy_df, curr_high["index"], window=2, is_high=False)
                        dxy_prev = get_benchmark_extreme_around(dxy_df, prev_high["index"], window=2, is_high=False)
                        if dxy_curr > dxy_prev:
                            return {
                                "has_smt": True,
                                "type": "BEARISH_SMT",
                                "asset": "DXY (US Dollar Index)",
                                "reason": f"BEARISH SMT CONFIRMED: Gold pushed higher (${gh_curr:.2f} > ${gh_prev:.2f}) while DXY formed Higher Low ({dxy_curr:.2f} > {dxy_prev:.2f})",
                                "gold_swing": f"Higher High (${gh_curr:.2f} vs ${gh_prev:.2f})",
                                "benchmark_swing": f"Higher Low on DXY ({dxy_curr:.2f} vs {dxy_prev:.2f})",
                                "detail": {
                                    "gold_highs": [gh_prev, gh_curr],
                                    "dxy_lows": [dxy_prev, dxy_curr],
                                    "gold_times": [prev_high.get("datetime"), curr_high.get("datetime")]
                                }
                            }

    # No SMT divergence found
    return {
        "has_smt": False,
        "type": "NONE",
        "reason": "Waiting for SMT divergence: Gold, Silver and DXY are moving in sync without divergence",
        "detail": {}
    }
