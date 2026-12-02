import unittest
import numpy as np
from qcore_factors.ml_ensemble import OnlineICWeightedEnsemble
from qcore_execution.regime_gate import MarketRegimeVolatilityGate


class TestIter3EnsembleAndRegimeGate(unittest.TestCase):
    def test_online_ic_ensemble_downweights_negative_model_causally(self):
        rng = np.random.default_rng(99)
        t, n = 150, 25
        fwd = rng.normal(0.0, 0.03, size=(t, n))
        good = fwd + rng.normal(0.0, 0.05, size=(t, n))
        bad = -fwd + rng.normal(0.0, 0.05, size=(t, n))
        ens = OnlineICWeightedEnsemble(lag_days=10, ic_half_life=30.0, min_history=15)
        comb, rep = ens.combine({"good": good, "bad": bad}, fwd)
        self.assertGreater(rep.avg_model_weights["good"], 0.75)
        self.assertGreater(rep.mean_rank_ic, 0.30)
        self.assertEqual(comb.shape, (t, n))

    def test_regime_gate_reduces_exposure_in_bear_stress(self):
        gate = MarketRegimeVolatilityGate(vol_window=20, ma_window=40, vol_cap_ann=0.25, stress_vol_ann=0.18, min_exposure=0.50)
        # Calm uptrend
        calm = np.linspace(3000.0, 3400.0, 60)
        dec_calm = gate.evaluate(calm)
        self.assertEqual(dec_calm.exposure_scale, 1.0)
        # Volatile downtrend
        rng = np.random.default_rng(7)
        stress = np.concatenate([np.full(40, 3500.0), 3500.0 * np.cumprod(1.0 + rng.normal(-0.015, 0.03, size=25))])
        dec_stress = gate.evaluate(stress)
        self.assertLess(dec_stress.exposure_scale, 1.0)
        self.assertGreaterEqual(dec_stress.exposure_scale, 0.50)


if __name__ == "__main__":
    unittest.main()
