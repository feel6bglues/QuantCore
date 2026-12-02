import unittest
import numpy as np
from qcore_analytics.indicators import calc_clv, wilder_atr
from qcore_analytics.panel_tensor import ContiguousPanelTensor, compute_panel_features_2d
from qcore_factors.ml_alpha import PurgedMLAlphaEngine


class TestIter1PanelAndML(unittest.TestCase):
    def test_panel_tensor_2d_parity_with_1d_indicators(self):
        rng = np.random.default_rng(7)
        t, n = 80, 12
        close = 10.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, size=(t, n)), axis=0))
        open_ = close * (1.0 + rng.normal(0, 0.005, size=(t, n)))
        high = np.maximum(open_, close) * (1.0 + rng.uniform(0.0, 0.015, size=(t, n)))
        low = np.minimum(open_, close) * (1.0 - rng.uniform(0.0, 0.015, size=(t, n)))
        vol = rng.uniform(1e6, 5e6, size=(t, n))
        amt = vol * close
        panel = ContiguousPanelTensor(
            dates=tuple(f"2025-01-{i:02d}" for i in range(t)),
            symbols=tuple(f"6000{j:02d}.SH" for j in range(n)),
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=vol,
            amount=amt,
            valid_mask=np.ones((t, n), dtype=bool),
        )
        feats = compute_panel_features_2d(panel)
        # Verify ATR% parity vs 1D wilder_atr on asset 0
        atr1d = wilder_atr(high[:, 0], low[:, 0], close[:, 0], period=14)
        atr2d_pct = -feats["atr_pct14"][:, 0]
        valid = np.isfinite(atr1d) & np.isfinite(atr2d_pct)
        self.assertTrue(np.allclose(atr1d[valid] / close[valid, 0], atr2d_pct[valid], atol=1e-10))

    def test_purged_ml_engine_runs_strictly_causal(self):
        rng = np.random.default_rng(42)
        t, n = 220, 20
        f1 = rng.normal(size=(t, n))
        f2 = rng.normal(size=(t, n))
        fwd = 0.01 * f1 - 0.005 * f2 + rng.normal(0, 0.03, size=(t, n))
        eng = PurgedMLAlphaEngine(horizon_days=5, purge_days=5, embargo_days=2, min_train_days=80, retrain_every=20)
        preds, rep = eng.fit_predict_wfo({"f1": f1, "f2": f2}, fwd, model_type="ridge")
        self.assertGreater(rep.oos_dates, 80)
        self.assertGreater(rep.mean_rank_ic, 0.15)
        # First min_train_days + purge + embargo rows must be strictly NaN (no in-sample leakage)
        self.assertTrue(np.all(np.isnan(preds[:87])))


if __name__ == "__main__":
    unittest.main()
