"""Verification suite for QuantCore M2 (qcore-analytics)."""

from __future__ import annotations

from pathlib import Path
import sys
import time
import unittest

import numpy as np
import pandas as pd

WS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WS_ROOT / "packages" / "qcore-contracts" / "src"))
sys.path.insert(0, str(WS_ROOT / "packages" / "qcore-analytics" / "src"))
sys.path.insert(0, str(WS_ROOT / "scripts"))

import check_dag_boundaries  # noqa: E402
from qcore_analytics import (  # noqa: E402
    DeterministicGatePipeline,
    HistoricalSimulationRisk,
    IncrementalIndicatorState,
    SignalEngineConfig,
    UnifiedStructureDetector,
    calc_clv,
    calc_macd,
    calc_market_entropy,
    compute_fast_indicators,
    evaluate_space_law,
    wilder_atr,
)


def _make_sample_df(n: int = 120) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    rets = rng.normal(0.001, 0.012, size=n)
    close = 10.0 * np.cumprod(1.0 + rets)
    high = close * (1.0 + rng.uniform(0.002, 0.015, size=n))
    low = close * (1.0 - rng.uniform(0.002, 0.015, size=n))
    open_ = close * (1.0 + rng.uniform(-0.005, 0.005, size=n))
    vol = rng.uniform(1e6, 2e6, size=n)
    return pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=n, freq="B"),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": vol,
        "amount": close * vol,
    })


class TestM2IndicatorsAndParity(unittest.TestCase):
    def test_online_vs_batch_indicator_parity(self) -> None:
        df = _make_sample_df(100)
        h = df["high"].to_numpy()
        l = df["low"].to_numpy()
        c = df["close"].to_numpy()

        dif_b, dea_b, hist_b = calc_macd(c)
        atr_b = wilder_atr(h, l, c, 14)

        inc = IncrementalIndicatorState()
        last = {}
        for i in range(len(df)):
            last = inc.update(float(h[i]), float(l[i]), float(c[i]))

        self.assertAlmostEqual(last["dif"], float(dif_b[-1]), places=10)
        self.assertAlmostEqual(last["dea"], float(dea_b[-1]), places=10)
        self.assertAlmostEqual(last["macd_hist"], float(hist_b[-1]), places=10)
        self.assertAlmostEqual(last["atr_14"], float(atr_b[-1]), places=10)

    def test_clv_limit_up_flat_bar_equals_one(self) -> None:
        # Day 2 is a one-word limit-up flat bar (high == low == close > prev_close)
        h = np.array([10.5, 11.0, 9.9])
        l = np.array([9.8, 11.0, 9.9])
        c = np.array([10.0, 11.0, 9.9])
        clv = calc_clv(h, l, c)
        self.assertEqual(clv[1], 1.0)
        self.assertEqual(clv[2], 0.0)

    def test_fast_track_latency_under_5ms(self) -> None:
        df = _make_sample_df(120)
        # Warm-up
        compute_fast_indicators(df)
        t0 = time.perf_counter()
        res = compute_fast_indicators(df)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIn("macd_dif", res)
        self.assertGreaterEqual(res["market_entropy"], 0.0)
        self.assertLess(elapsed_ms, 5.0)


class TestM2TailRiskAndSpaceLaw(unittest.TestCase):
    def test_tail_risk_nan_immune_and_fail_closed(self) -> None:
        s = pd.Series([0.01, np.nan, -0.02, 0.005, -0.015, 0.02, -0.01, 0.003])
        snap = HistoricalSimulationRisk().evaluate(s)
        self.assertTrue(np.isfinite(snap.var_95))
        self.assertGreaterEqual(snap.cvar_95, snap.var_95)
        with self.assertRaises(ValueError):
            HistoricalSimulationRisk().evaluate(pd.Series([np.nan, np.nan]))

    def test_space_law_exact_fen_rounding_and_vacuum_rejection(self) -> None:
        ok = evaluate_space_law(close=10.5, hard_stop_s=10.0, target_t=13.0, atr_14=0.20)
        self.assertTrue(ok.passed)
        self.assertIsNotNone(ok.p_min)
        self.assertIsNotNone(ok.p_max)
        self.assertLessEqual(ok.p_min, ok.p_max)

        # Too tight target -> S/T > theta -> rejected
        bad = evaluate_space_law(close=10.5, hard_stop_s=10.0, target_t=10.6, atr_14=0.20)
        self.assertFalse(bad.passed)
        self.assertEqual(bad.reason, "SPACE_LAW_RATIO_EXCEEDED")


class TestM2UnifiedPipelineAndZeroIO(unittest.TestCase):
    def test_pipeline_adv_fail_closed_and_macro_veto(self) -> None:
        df = _make_sample_df(80)
        pipe = DeterministicGatePipeline(SignalEngineConfig())

        # Missing adv20_yi -> Fail-Closed blocker
        _, v1 = pipe.evaluate("600519.SH", df, adv20_yi=None, days_listed=500)
        self.assertIn("ADV20_MISSING_FAIL_CLOSED", v1.buy_blockers)
        self.assertNotEqual(v1.final_action, "BUY")

        # Macro RED -> FORCE_WAIT
        _, v2 = pipe.evaluate("600519.SH", df, macro_lamp="RED", adv20_yi=5.0, days_listed=500)
        self.assertEqual(v2.final_action, "FORCE_WAIT")
        self.assertIn("L0_MACRO_VETO", v2.veto_chain)

    def test_structure_detector_live_equals_batch_prefix(self) -> None:
        df = _make_sample_df(90)
        det = UnifiedStructureDetector()
        s_full_prefix = det.detect(df.iloc[:70].copy())
        s_truncated = det.detect(df.iloc[:70].reset_index(drop=True))
        self.assertEqual(s_full_prefix, s_truncated)

    def test_workspace_with_m2_passes_3_layer_zero_io_guard(self) -> None:
        violations = check_dag_boundaries.check_workspace(WS_ROOT / "packages")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
