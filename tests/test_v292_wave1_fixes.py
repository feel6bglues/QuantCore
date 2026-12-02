import unittest
import numpy as np
import pandas as pd
from qcore_data.cleaner import DataCleaner
from qcore_factors.pit_cnmm_qar import build_pit_cnmm_qar_panel


class TestV292Wave1BugFixes(unittest.TestCase):
    def test_data_cleaner_strictly_drops_negative_and_inverted_prices(self):
        df = pd.DataFrame([
            {"date": pd.Timestamp("2026-01-02"), "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 1000.0, "amount": 10200.0, "symbol": "000001.SZ"},
            {"date": pd.Timestamp("2026-01-03"), "open": -5.0, "high": 10.5, "low": -6.0, "close": -5.0, "volume": 1000.0, "amount": 5000.0, "symbol": "000001.SZ"},
            {"date": pd.Timestamp("2026-01-04"), "open": 10.0, "high": 9.0, "low": 10.5, "close": 10.0, "volume": 1000.0, "amount": 10000.0, "symbol": "000001.SZ"},
        ])
        cleaned = DataCleaner().clean(df)
        self.assertEqual(len(cleaned), 2)
        self.assertTrue((cleaned["close"] > 0).all())

    def test_calibrated_cnmm_qar_flags_distress_firm_while_exempting_bank(self):
        rows = []
        # 8 healthy non-financials + 1 distressed non-financial + 1 bank
        for i in range(8):
            rows.append({
                "symbol": f"00010{i}.SZ", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
                "roe_deduct": 15.0 + i, "roe": 15.0 + i, "roa": 8.0, "gross_margin": 35.0, "ocf_to_rev": 15.0,
                "ocf_to_np": 1.1, "np_growth": 15.0, "rev_growth": 12.0, "debt_ratio": 35.0, "ar_days": 30.0,
                "goodwill": 0.0, "book_equity": 1e10, "asset_turnover": 0.7,
            })
        rows.append({
            "symbol": "000999.SZ", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
            "roe_deduct": -25.0, "roe": -25.0, "roa": -12.0, "gross_margin": 5.0, "ocf_to_rev": -20.0,
            "ocf_to_np": -2.5, "np_growth": -80.0, "rev_growth": -40.0, "debt_ratio": 88.0, "ar_days": 180.0,
            "goodwill": 5e9, "book_equity": 8e9, "asset_turnover": 0.2,
        })
        rows.append({
            "symbol": "600036.SH", "report_period": "2024-12-31", "pit_effective_date": "2025-05-01",
            "roe_deduct": 15.0, "roe": 15.0, "roa": 1.1, "gross_margin": 0.0, "ocf_to_rev": 20.0,
            "ocf_to_np": 1.0, "np_growth": 5.0, "rev_growth": 3.0, "debt_ratio": 91.0, "ar_days": 0.0,
            "goodwill": 0.0, "book_equity": 1e12, "asset_turnover": 0.03,
        })
        syms = [r["symbol"] for r in rows]
        res = build_pit_cnmm_qar_panel(pd.DataFrame(rows), ["2025-05-05"], syms)
        self.assertFalse(res.forensic_safe_mask[0, syms.index("000999.SZ")])
        self.assertTrue(res.forensic_safe_mask[0, syms.index("600036.SH")])


if __name__ == "__main__":
    unittest.main()
