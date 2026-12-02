import unittest
import numpy as np
from qcore_execution.dynamic_risk import DynamicRiskController, compute_survival_mask


class TestV293StageAFixes(unittest.TestCase):
    def test_right_side_breakout_fast_unlock_lifts_bear_cap(self):
        ctrl = DynamicRiskController(enable_bear_hedge=False)
        # In deep bear without breakout -> capped at 0.20
        d_locked = ctrl.evaluate_day(2700, 2750, 2900, 3100, 3200, 0.14, -0.18, bench_ret10=0.01)
        self.assertLessEqual(d_locked.target_equity_exposure, 0.25)
        # Policy surge: ret10 >= +6% & close > ma60 -> fast unlock to 0.85!
        d_unlock = ctrl.evaluate_day(3050, 2900, 2950, 3100, 3200, 0.14, -0.18, bench_ret10=0.085)
        self.assertEqual(d_unlock.regime, "BREAKOUT_FAST_UNLOCK")
        self.assertGreaterEqual(d_unlock.target_equity_exposure, 0.80)

    def test_survival_mask_blocks_zombie_liquidity_and_crash_collapse(self):
        t, n = 60, 3
        close = np.full((t, n), 10.0)
        amount = np.full((t, n), 5.0e7)
        # Asset 1: zombie liquidity (< 20M CNY)
        amount[:, 1] = 5.0e6
        # Asset 2: 75% crash from peak (delisting collapse)
        close[40:, 2] = 2.5
        mask = compute_survival_mask(close, amount, min_adv20_cny=2.0e7, max_dd250=-0.65)
        self.assertTrue(mask[-1, 0])
        self.assertFalse(mask[-1, 1])
        self.assertFalse(mask[-1, 2])


if __name__ == "__main__":
    unittest.main()
