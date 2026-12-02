import unittest
import numpy as np
import pandas as pd
from qcore_factors.pit_cnmm_qar import build_pit_cnmm_qar_panel
from qcore_factors.dual_timescale_ml import DualTimescaleMLAlphaEngine


class TestCNMMQARAndDualTimescale(unittest.TestCase):
    def test_pit_cnmm_qar_strict_effective_date_and_bank_exemption(self):
        fin = pd.DataFrame([
            # Bank: gross_margin & ar_days are NaN -> must be exempted
            {"symbol": "000001.SZ", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
             "roe_deduct": 11.0, "roe": 11.5, "roa": 0.9, "gross_margin": np.nan, "ocf_to_rev": 20.0,
             "ocf_to_np": 1.2, "np_growth": 5.0, "rev_growth": 3.0, "debt_ratio": 92.0, "ar_days": np.nan,
             "goodwill": 0.0, "book_equity": 1e11, "asset_turnover": 0.03},
            # Non-bank with normal stats
            {"symbol": "600519.SH", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
             "roe_deduct": 30.0, "roe": 30.5, "roa": 25.0, "gross_margin": 91.0, "ocf_to_rev": 50.0,
             "ocf_to_np": 1.05, "np_growth": 15.0, "rev_growth": 14.0, "debt_ratio": 20.0, "ar_days": 1.0,
             "goodwill": 0.0, "book_equity": 2e11, "asset_turnover": 0.6},
        ])
        dates = ["2025-04-30", "2025-05-02"]
        res = build_pit_cnmm_qar_panel(fin, dates, ["000001.SZ", "600519.SH"])
        # Strict PIT: 2025-04-30 must be NaN (before May 1 effective date)
        self.assertTrue(np.isnan(res.features["pit_roe"][0, 1]))
        self.assertAlmostEqual(res.features["pit_roe"][1, 1], 30.0)
        # Bank must be exempted despite 92% debt_ratio
        self.assertTrue(res.financial_exempt_mask[0])
        self.assertFalse(res.financial_exempt_mask[1])
        self.assertTrue(res.forensic_safe_mask[1, 0])

    def test_dual_timescale_engine_runs_causally(self):
        rng = np.random.default_rng(77)
        t, n = 220, 20
        f1 = rng.normal(size=(t, n))
        f2 = rng.normal(size=(t, n))
        fwd = 0.015 * f1 + rng.normal(0, 0.025, size=(t, n))
        bench = 3000.0 * np.cumprod(1.0 + rng.normal(0, 0.01, size=t))
        eng = DualTimescaleMLAlphaEngine(
            horizon_days=5, purge_days=5, embargo_days=2,
            fast_train_days=60, slow_train_days=120, retrain_every=20, top_k_features=2
        )
        sc, rep = eng.fit_predict_adaptive({"f1": f1, "f2": f2}, fwd, benchmark_close=bench, model_type="ridge")
        self.assertGreater(rep.mean_rank_ic, 0.15)
        self.assertTrue(np.all(np.isnan(sc[:67])))


if __name__ == "__main__":
    unittest.main()
