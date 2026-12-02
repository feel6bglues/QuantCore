import unittest
import numpy as np
from qcore_execution.dynamic_risk import DynamicRiskController, diversify_weights_by_correlation


class TestV29DynamicRiskAndDiversity(unittest.TestCase):
    def test_dynamic_risk_controller_modes_and_bear_hedge(self):
        ctrl_lo = DynamicRiskController(enable_bear_hedge=False)
        d_bull = ctrl_lo.evaluate_day(4000, 3950, 3900, 3800, 3700, 0.12, -0.02)
        self.assertEqual(d_bull.target_equity_exposure, 1.0)
        self.assertEqual(d_bull.target_hedge_ratio, 0.0)

        d_bear = ctrl_lo.evaluate_day(2800, 2900, 3100, 3300, 3400, 0.25, -0.18)
        self.assertLessEqual(d_bear.target_equity_exposure, 0.25)

        ctrl_h = DynamicRiskController(enable_bear_hedge=True, bear_hedge_ratio=0.50)
        d_hb = ctrl_h.evaluate_day(2800, 2900, 3100, 3300, 3400, 0.25, -0.12)
        self.assertEqual(d_hb.regime, "BEAR_HEDGED")
        self.assertEqual(d_hb.target_hedge_ratio, 0.50)

    def test_correlation_diversifier_penalizes_crowded_cluster(self):
        rng = np.random.default_rng(7)
        common = rng.normal(0, 0.02, size=(40, 1))
        # First 4 assets highly correlated cluster; last 4 independent
        rets = np.hstack([common + rng.normal(0, 0.002, size=(40, 4)), rng.normal(0, 0.02, size=(40, 4))])
        w0 = np.full(8, 0.125)
        w1 = diversify_weights_by_correlation(w0, rets, max_weight=0.25, penalty_strength=1.0)
        self.assertLess(np.mean(w1[:4]), np.mean(w1[4:]))
        self.assertAlmostEqual(float(np.sum(w1)), 1.0, places=8)


if __name__ == "__main__":
    unittest.main()
