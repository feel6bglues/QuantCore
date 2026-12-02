import unittest
import numpy as np
from qcore_factors.ml_alpha import PurgedMLAlphaEngine, cross_section_rank_zscore
from qcore_execution.rebalancer import HysteresisRebalancer


class TestIter2HysteresisAndML(unittest.TestCase):
    def test_vectorized_rank_zscore_zero_mean_unit_std(self):
        rng = np.random.default_rng(11)
        mat = rng.normal(5.0, 2.0, size=(50, 30))
        mat[0, :3] = np.nan
        mat[1, 0] = 1000.0  # outlier
        z = cross_section_rank_zscore(mat)
        self.assertTrue(np.allclose(np.nanmean(z, axis=1), 0.0, atol=1e-10))
        self.assertTrue(np.allclose(np.nanstd(z, axis=1), 1.0, atol=1e-10))
        self.assertLess(z[1, 0], 5.0)

    def test_hysteresis_rebalancer_slashes_turnover_and_respects_cap(self):
        reb = HysteresisRebalancer(buy_top_q=0.2, hold_top_q=0.5, max_weight=0.25, min_holdings=4)
        n = 20
        prev_w = np.zeros(n)
        prev_w[:4] = 0.25
        # Asset 0-3 drop slightly from rank 1-4 to rank 5-8 (still inside hold_top_q=50%)
        scores = np.linspace(1.0, 0.0, n)
        scores[:4] = 0.72
        scores[4:8] = 0.75
        vols = np.full(n, 0.02)
        buyable = np.ones(n, dtype=bool)
        dec = reb.rebalance(prev_w, scores, vols, buyable, buyable)
        self.assertLess(dec.one_way_turnover, 0.05)
        self.assertLessEqual(float(np.max(dec.target_weights)), 0.25 + 1e-9)

    def test_huber_with_causal_selection_and_meta_labeling(self):
        rng = np.random.default_rng(123)
        t, n = 220, 20
        f1 = rng.normal(size=(t, n))
        f2 = rng.normal(size=(t, n))
        noise = rng.normal(size=(t, n))
        fwd = 0.015 * f1 + rng.normal(0, 0.02, size=(t, n))
        eng = PurgedMLAlphaEngine(
            horizon_days=10, purge_days=10, embargo_days=2, min_train_days=80,
            retrain_every=20, top_k_features=2, use_meta_labeling=True
        )
        preds, rep = eng.fit_predict_wfo({"f1": f1, "f2": f2, "noise": noise}, fwd, model_type="huber")
        self.assertGreater(rep.mean_rank_ic, 0.15)
        self.assertTrue(np.all(np.isnan(preds[:92])))


if __name__ == "__main__":
    unittest.main()
