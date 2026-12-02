import unittest
import numpy as np
from qcore_factors.orthogonal_fusion import OrthogonalDualTrackEngine


class TestCNMMIter3ZeroFloorQAR(unittest.TestCase):
    def test_zero_floor_shuts_off_negative_qar_regime_and_recovers_pure_tech(self):
        rng = np.random.default_rng(314)
        t, n = 140, 30
        fwd = rng.normal(0.0, 0.03, size=(t, n))
        # QAR is anti-predictive (simulating 2021-2025 valuation compression)
        qar = -fwd + rng.normal(0.0, 0.04, size=(t, n))
        # Tech is predictive
        tech = fwd + rng.normal(0.0, 0.04, size=(t, n))
        eng = OrthogonalDualTrackEngine(lag_days=5, fusion_ic_half_life=20.0, qar_weight_bounds=(0.0, 0.75))
        fused, rep = eng.fuse(qar, tech, tech, fwd)
        self.assertGreater(rep.qar_zero_days_ratio, 0.65)
        self.assertLess(rep.avg_qar_weight, 0.20)
        self.assertGreater(rep.mean_rank_ic, 0.45)


if __name__ == "__main__":
    unittest.main()
