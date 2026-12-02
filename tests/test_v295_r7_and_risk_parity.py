"""Unit tests for v2.9.5: R7 Right-Side Breakout Elasticity & Strictly Causal Multi-Tier Risk Parity."""
from __future__ import annotations

import unittest

import numpy as np

from qcore_execution.dynamic_risk import DynamicRiskController, MultiTierRiskParityAllocator


class TestV295R7AndRiskParity(unittest.TestCase):
    def test_breakout_unlock_not_strangled_by_post_crash_downside_vol(self) -> None:
        ctrl = DynamicRiskController(
            target_vol_ann=0.20,
            soft_dd_thresh=-0.10,
            hard_dd_thresh=-0.16,
            bear_min_exposure=0.20,
            breakout_ret10_thresh=0.05,
            breakout_vol_floor=0.75,
        )
        # Simulated 9.24-style policy surge: bench_ret10 = +12%, close > MA20 & MA60,
        # but trailing downside_vol is still elevated (0.40) and portfolio_dd = -11%.
        dec = ctrl.evaluate_day(
            bench_close=1150.0,
            ma20=1050.0,
            ma60=1020.0,
            ma120=1160.0,
            ma200=1200.0,
            downside_vol_ann=0.40,
            portfolio_dd=-0.11,
            bench_ret10=0.12,
        )
        self.assertEqual(dec.regime, "BREAKOUT_FAST_UNLOCK")
        # Must NOT collapse to 0.36 (= 0.20*0.72/0.40); breakout_vol_floor protects >= 0.75
        self.assertGreaterEqual(dec.target_equity_exposure, 0.75)

    def test_deep_bear_still_enforces_strict_protection(self) -> None:
        ctrl = DynamicRiskController(bear_min_exposure=0.20)
        dec = ctrl.evaluate_day(
            bench_close=900.0,
            ma20=950.0,
            ma60=1000.0,
            ma120=1100.0,
            ma200=1200.0,
            downside_vol_ann=0.35,
            portfolio_dd=-0.18,
            bench_ret10=-0.06,
        )
        self.assertEqual(dec.regime, "DEEP_BEAR")
        self.assertLessEqual(dec.target_equity_exposure, 0.20)

    def test_bull_momentum_golden_cross_keeps_exposure_healthy(self) -> None:
        ctrl = DynamicRiskController(target_vol_ann=0.20, bull_vol_floor=0.70)
        dec = ctrl.evaluate_day(
            bench_close=1300.0,
            ma20=1260.0,
            ma60=1200.0,
            ma120=1150.0,
            ma200=1100.0,
            downside_vol_ann=0.35,
            portfolio_dd=-0.08,
            bench_ret10=0.02,
        )
        self.assertEqual(dec.regime, "BULL_MOMENTUM")
        self.assertGreaterEqual(dec.target_equity_exposure, 0.70)

    def test_multi_tier_risk_parity_strict_causality_and_bounds(self) -> None:
        rng = np.random.default_rng(42)
        t_len = 300
        # Tier 1: moderate vol, flat return; Tier 2: lower vol, higher Sharpe; Tier 3: starts at t=150, high vol
        r1 = rng.normal(0.0002, 0.012, size=t_len)
        r2 = rng.normal(0.0008, 0.009, size=t_len)
        r3 = rng.normal(0.0003, 0.022, size=t_len)
        r3[:150] = 0.0
        rets = np.column_stack([r1, r2, r3])

        alloc = MultiTierRiskParityAllocator(vol_window=60, sharpe_window=120, rebalance_every=10)
        bounds = {"T1": (0.25, 0.55), "T2": (0.35, 0.65), "T3": (0.05, 0.20)}
        res1 = alloc.allocate_series(["T1", "T2", "T3"], rets, [0, 0, 150], tier_bounds=bounds)

        # Before t=150, T3 weight must be strictly 0
        self.assertTrue(np.all(res1.weights_matrix[:150, 2] == 0.0))
        # After t=150, weights must sum to 1 and respect bounds on rebalance days
        self.assertTrue(np.allclose(res1.weights_matrix[150:].sum(axis=1), 1.0, atol=1e-6))
        self.assertGreater(res1.mean_weights_post2020["T2"], res1.mean_weights_post2020["T1"])
        self.assertLessEqual(res1.mean_weights_post2020["T3"], 0.205)

        # Strict causality: perturbing day 200+ must NOT alter weights at day <= 200
        rets_mod = rets.copy()
        rets_mod[200:, :] = -0.10
        res2 = alloc.allocate_series(["T1", "T2", "T3"], rets_mod, [0, 0, 150], tier_bounds=bounds)
        np.testing.assert_allclose(res1.weights_matrix[:201], res2.weights_matrix[:201], atol=1e-12)


if __name__ == "__main__":
    unittest.main()
