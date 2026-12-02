import unittest
import numpy as np
import pandas as pd
from qcore_factors.pit_cnmm_qar import build_pit_cnmm_qar_panel
from qcore_factors.orthogonal_fusion import OrthogonalDualTrackEngine, orthogonalize_cross_section


class TestCNMMIter2OrthogonalFusion(unittest.TestCase):
    def test_bank_whitelist_exemption_even_with_zero_filled_gross_margin(self):
        fin = pd.DataFrame([
            {"symbol": "600036.SH", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
             "roe_deduct": 15.0, "roe": 15.2, "roa": 1.2, "gross_margin": 0.0, "ocf_to_rev": 25.0,
             "ocf_to_np": 1.1, "np_growth": 4.0, "rev_growth": 2.0, "debt_ratio": 91.0, "ar_days": 0.0,
             "goodwill": 0.0, "book_equity": 1e12, "asset_turnover": 0.03},
            {"symbol": "600519.SH", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
             "roe_deduct": 30.0, "roe": 30.5, "roa": 25.0, "gross_margin": 91.0, "ocf_to_rev": 50.0,
             "ocf_to_np": 1.05, "np_growth": 15.0, "rev_growth": 14.0, "debt_ratio": 20.0, "ar_days": 1.0,
             "goodwill": 0.0, "book_equity": 2e11, "asset_turnover": 0.6},
        ])
        res = build_pit_cnmm_qar_panel(fin, ["2025-05-05"], ["600036.SH", "600519.SH"])
        self.assertTrue(res.financial_exempt_mask[0])
        self.assertFalse(res.financial_exempt_mask[1])
        self.assertTrue(res.forensic_safe_mask[0, 0])

    def test_orthogonalization_zero_correlation_and_zero_floor_fast_weight(self):
        rng = np.random.default_rng(2025)
        t, n = 120, 30
        qar = rng.normal(size=(t, n))
        tech_slow = 0.6 * qar + rng.normal(size=(t, n))
        tech_fast = -tech_slow  # strictly worse fast branch
        orth = orthogonalize_cross_section(tech_slow, qar)
        corrs = [abs(np.corrcoef(orth[d], qar[d])[0, 1]) for d in range(t)]
        self.assertLess(max(corrs), 1e-10)

        fwd = 0.01 * qar + 0.01 * tech_slow + rng.normal(0, 0.02, size=(t, n))
        eng = OrthogonalDualTrackEngine(lag_days=5)
        fused, rep = eng.fuse(qar, tech_slow, tech_fast, fwd)
        self.assertEqual(fused.shape, (t, n))
        self.assertLess(rep.avg_fast_tech_weight, 0.15)
        self.assertGreater(rep.mean_rank_ic, 0.30)


if __name__ == "__main__":
    unittest.main()
