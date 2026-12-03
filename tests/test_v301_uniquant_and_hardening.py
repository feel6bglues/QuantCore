"""Unit tests for v3.0.1 hardening & UniQuantImporter (GBBQ 0/1/2 + category==1, YTD->Q, ocf_to_np scaling, causal PIT)."""
from __future__ import annotations

from datetime import date
import unittest

import numpy as np
import pandas as pd

from qcore_contracts import DataContractError

from qcore_data import CorporateActionAdjuster, UniQuantImporter
from qcore_factors import PITFinancialBridge, build_pit_cnmm_qar_panel


class TestV301UniQuantAndHardening(unittest.TestCase):
    def test_gbbq_normalization_market_012_and_category1_filter(self) -> None:
        raw_gbbq = pd.DataFrame(
            [
                # SH cash dividend (category=1 -> keep)
                {"code": "600519", "market": 1, "date": 20250620, "category": 1, "cash_div": 25.0, "split_ratio": 0.0, "rights_ratio": 0.0, "rights_price": 0.0},
                # SZ share-structure change (category=5 -> MUST filter out!)
                {"code": "000001", "market": 0, "date": 20250620, "category": 5, "cash_div": 999999.0, "split_ratio": 500.0, "rights_ratio": 0.0, "rights_price": 0.0},
                # BJ North Exchange dividend (market=2, category=1 -> keep as .BJ)
                {"code": "920001", "market": 2, "date": 20250625, "category": 1, "cash_div": 0.5, "split_ratio": 0.2, "rights_ratio": 0.0, "rights_price": 0.0},
            ]
        )
        norm = UniQuantImporter.normalize_gbbq(raw_gbbq, require_category_1=True)
        self.assertEqual(list(norm["symbol"]), ["600519.SH", "920001.BJ"])
        self.assertEqual(norm.loc[0, "date"], date(2025, 6, 20))
        self.assertAlmostEqual(float(norm.loc[1, "cash"]), 0.5)
        self.assertAlmostEqual(float(norm.loc[1, "split"]), 0.2)

        # End-to-end CorporateActionAdjuster on BJ stock
        px_df = pd.DataFrame(
            [
                {"date": date(2025, 6, 24), "symbol": "920001.BJ", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.0, "volume": 12000.0, "amount": 120000.0},
                {"date": date(2025, 6, 25), "symbol": "920001.BJ", "open": 8.0, "high": 8.2, "low": 7.8, "close": 8.0, "volume": 15000.0, "amount": 120000.0},
            ]
        )
        adj = CorporateActionAdjuster(norm).adjust(px_df, "920001.BJ", adjust_type="qfq")
        self.assertTrue((adj["adj_factor"] > 0).all())
        # qfq invariant: adj_close * adj_volume == close * volume
        np.testing.assert_allclose(adj["close"] * adj["adj_volume"], px_df["close"] * px_df["volume"], rtol=1e-6)

    def test_merge_gbbq_lossless_preserves_all_categories(self) -> None:
        """Storage-path merge must keep share-capital (cat-5) rows the adjuster path drops."""
        existing = pd.DataFrame(
            [
                {"code": "000001", "market": 0, "date": 19910502, "category": 1, "cash_div": 2650.0, "split_ratio": 3949.07, "rights_ratio": 8975.16, "rights_price": 4850.02},
                {"code": "000001", "market": 0, "date": 19910403, "category": 5, "cash_div": 0.0, "split_ratio": 2650.0, "rights_ratio": 4850.02, "rights_price": 0.0},
            ]
        )
        incoming = pd.DataFrame(
            [
                # restates the cat-1 event (fresh value must win on the composite key)
                {"code": "000001", "market": 0, "date": 19910502, "category": 1, "cash_div": 3000.0, "split_ratio": 3949.07, "rights_ratio": 8975.16, "rights_price": 4850.02},
                # brand-new cat-5 share-capital row (must be appended, not dropped)
                {"code": "000001", "market": 0, "date": 20260101, "category": 5, "cash_div": 0.0, "split_ratio": 9999.0, "rights_ratio": 12345.0, "rights_price": 0.0},
            ]
        )
        merged = UniQuantImporter.merge_gbbq_lossless(existing, incoming)
        self.assertEqual(len(merged), 3)  # kept cat-5 + updated cat-1 + appended cat-5
        self.assertEqual(int((merged["category"] == 5).sum()), 2)  # BOTH share-capital rows survive
        # restated cat-1 wins
        restated = merged[(merged["date"] == 19910502) & (merged["category"] == 1)]
        self.assertAlmostEqual(float(restated["cash_div"].iloc[0]), 3000.0)

    def test_merge_gbbq_lossless_guards_block_data_loss(self) -> None:
        """min_rows guard must reject truncated incoming; union semantics keep existing cat-5 rows."""
        existing = pd.DataFrame(
            [
                {"code": "000001", "market": 0, "date": 19910502, "category": 1, "cash_div": 1.0, "split_ratio": 0.0, "rights_ratio": 0.0, "rights_price": 0.0},
                {"code": "000001", "market": 0, "date": 19910403, "category": 5, "cash_div": 0.0, "split_ratio": 1.0, "rights_ratio": 0.0, "rights_price": 0.0},
            ]
        )
        truncated = existing.head(1)  # cat-1 only; the cat-5 row is absent from incoming
        # min_rows guard: a truncated incoming (1 row < min_rows=2) is rejected outright.
        with self.assertRaises((DataContractError, ValueError)):
            UniQuantImporter.merge_gbbq_lossless(existing, truncated, min_rows=2)
        # Even WITHOUT min_rows, union semantics keep the existing cat-5 row (never dropped).
        merged = UniQuantImporter.merge_gbbq_lossless(existing, truncated)
        self.assertEqual(int((merged["category"] == 5).sum()), 1, "existing cat-5 must survive a partial incoming")

    def test_table_a_ytd_to_single_quarter_prevents_ttm_double_counting(self) -> None:
        # 4 quarters of cumulative YTD flows: each single quarter earns exactly 100M revenue & 20M net profit.
        # Cumulative YTD values are: Q1=100, Q2=200, Q3=300, Q4=400.
        raw_fin = pd.DataFrame(
            [
                {"code": "600519.SH", "report_date": 20250331, "财报公告日期": 20250425, "营业收入": 100.0, "归属于母公司所有者的净利润": 20.0, "净利润": 0.0, "经营活动产生的现金流量净额": 25.0},
                {"code": "600519.SH", "report_date": 20250630, "财报公告日期": 20250820, "营业收入": 200.0, "归属于母公司所有者的净利润": 40.0, "净利润": 0.0, "经营活动产生的现金流量净额": 50.0},
                {"code": "600519.SH", "report_date": 20250930, "财报公告日期": 20251025, "营业收入": 300.0, "归属于母公司所有者的净利润": 60.0, "净利润": 0.0, "经营活动产生的现金流量净额": 75.0},
                {"code": "600519.SH", "report_date": 20251231, "财报公告日期": 20260410, "营业收入": 400.0, "归属于母公司所有者的净利润": 80.0, "净利润": 0.0, "经营活动产生的现金流量净额": 100.0},
            ]
        )
        tbl_a = UniQuantImporter.build_table_a_pit_fundamentals(raw_fin, is_ytd_cumulative=True)
        np.testing.assert_allclose(tbl_a["revenue_q"].to_numpy(), [100.0, 100.0, 100.0, 100.0])
        np.testing.assert_allclose(tbl_a["net_profit_q"].to_numpy(), [20.0, 20.0, 20.0, 20.0])

        bridge = PITFinancialBridge()
        # True TTM revenue must be 400.0 (NOT 100+200+300+400 = 1000.0!)
        ttm_rev = bridge.compute_ttm_flow(tbl_a, "600519.SH", date(2026, 4, 20), "revenue_q")
        ttm_np = bridge.compute_ttm_flow(tbl_a, "600519.SH", date(2026, 4, 20), "net_profit_q")
        self.assertAlmostEqual(ttm_rev or 0.0, 400.0)
        self.assertAlmostEqual(ttm_np or 0.0, 80.0)

    def test_table_b_ocf_to_np_ratio_scaling_and_causal_pit_financial_exemption(self) -> None:
        raw_fin = pd.DataFrame(
            [
                # Non-financial company: ocf_to_np = 125.71% -> must scale to 1.2571 (NOT clipped to 5.0!)
                {
                    "code": "300123.SZ", "report_date": 20250930, "财报公告日期": 20251028,
                    "净资产收益率": 15.0, "总资产报酬率": 8.0, "销售毛利率(%)(非金融类指标)": 35.0,
                    "经营活动产生的现金流量净额/营业收入": 18.0, "经营活动现金净流量与净利润比率": 125.71,
                    "净利润增长率(%)": 20.0, "营业收入增长率(%)": 15.0, "资产负债率(%)": 40.0,
                    "应收帐款周转天数(非金融类指标)": 45.0, "商誉": 0.0, "归属于母公司股东权益(资产负债表)": 1e9,
                },
                # Non-whitelist regional bank with zero gross_margin & ar_days -> causal PIT exemption
                {
                    "code": "609999.SH", "report_date": 20250930, "财报公告日期": 20251028,
                    "净资产收益率": 11.0, "总资产报酬率": 1.0, "销售毛利率(%)(非金融类指标)": 0.0,
                    "经营活动产生的现金流量净额/营业收入": 25.0, "经营活动现金净流量与净利润比率": 110.0,
                    "净利润增长率(%)": 8.0, "营业收入增长率(%)": 6.0, "资产负债率(%)": 91.0,
                    "应收帐款周转天数(非金融类指标)": 0.0, "商誉": 0.0, "归属于母公司股东权益(资产负债表)": 5e10,
                },
            ]
        )
        tbl_b = UniQuantImporter.build_table_b_cnmm_qar(raw_fin, ocf_to_np_in_percent=True)
        self.assertAlmostEqual(float(tbl_b.loc[tbl_b["symbol"] == "300123.SZ", "ocf_to_np"].iloc[0]), 1.2571, places=4)

        dates = ["2025-10-28", "2025-10-29", "2025-10-30"]
        res = build_pit_cnmm_qar_panel(tbl_b, dates, ["300123.SZ", "609999.SH"])
        # On 2025-10-28 (announcement day itself), pit_effective_date is 2025-10-29 -> strictly NaN before effective date
        self.assertTrue(np.isnan(res.features["pit_cash_conv"][0, 0]))
        # On 2025-10-29, exact unclipped 1.2571 is visible!
        self.assertAlmostEqual(float(res.features["pit_cash_conv"][1, 0]), 1.2571, places=4)
        # Regional bank exempted cleanly on 2025-10-30
        self.assertTrue(bool(res.financial_exempt_mask[1]))
        self.assertFalse(bool(res.financial_exempt_mask[0]))


if __name__ == "__main__":
    unittest.main()
