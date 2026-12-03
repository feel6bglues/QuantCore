"""Regression tests for v3.1.1 expert panel review fixes (7 P1 + 4 P2) and hardened edge cases."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
from types import MappingProxyType
import unittest

import pandas as pd

from qcore_ai import HallucinationGuard
from qcore_contracts import (
    DataStorageError,
    DeterministicGateVerdict,
    FundamentalFactorSnapshot,
    GateEvidencePacket,
    TechnicalGateSnapshot,
    TradingSignal,
    check_price_cage,
)
from qcore_data import DataCleaner, FreshnessValidator
from qcore_data.tdx_day_reader import _A_SHARE_PREFIXES
from qcore_execution import DynamicRiskController, OrderStatus, PaperBrokerGateway, PositionSizer, SQLiteOrderLedger
from qcore_factors import IndustryMADParams, ZCNMMCalculator
from qcore_infra import atomic_write_json


class TestV311ExpertReviewFixes(unittest.TestCase):
    def test_p1_03_paper_broker_enforces_st_5pct_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = SQLiteOrderLedger(Path(td) / "orders.sqlite")
            broker = PaperBrokerGateway(initial_cash=200_000.0, trade_date=date(2026, 12, 2), ledger=ledger)
            ord_st = broker.submit_order(
                "o1", "600001.SH", "BUY", 100, 109.0,
                ref_price=108.0, prev_close=100.0, name="ST测试",
            )
            self.assertEqual(ord_st.status, OrderStatus.REJECTED)
            self.assertEqual(ord_st.reason, "ABOVE_LIMIT_UP")

            # is_st=True must still enforce 5% limit even when a non-ST display name is provided
            ord_st_flag = broker.submit_order(
                "o2", "600002.SH", "BUY", 100, 109.0,
                ref_price=108.0, prev_close=100.0, name="某公司", is_st=True,
            )
            self.assertEqual(ord_st_flag.status, OrderStatus.REJECTED)
            self.assertEqual(ord_st_flag.reason, "ABOVE_LIMIT_UP")

    def test_p1_04_price_cage_main_2pct_and_bse_5pct(self) -> None:
        self.assertFalse(check_price_cage(103.0, 100.0, "600000.SH", "BUY"))
        self.assertTrue(check_price_cage(102.0, 100.0, "600000.SH", "BUY"))
        self.assertFalse(check_price_cage(106.0, 100.0, "920001.BJ", "BUY"))
        self.assertTrue(check_price_cage(105.0, 100.0, "920001.BJ", "BUY"))

    def test_p1_05_stale_sla_rejected_when_expected_date_given(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sla = Path(td) / "pre_market_sla.json"
            atomic_write_json(sla, {"status": "GREEN", "expected_trade_date": "2026-12-02"})
            with self.assertRaises(DataStorageError):
                FreshnessValidator.assert_sla_green(sla, expected_trade_date=date(2026, 12, 3))
            ok = FreshnessValidator.assert_sla_green(sla, expected_trade_date=date(2026, 12, 2))
            self.assertEqual(ok["status"], "GREEN")

    def test_p1_07_zcnmm_loss_making_firm_cannot_get_positive_ocf_bonus(self) -> None:
        calc = ZCNMMCalculator()
        mad = IndustryMADParams(
            industry_code="TEST",
            medians={"accrual_ratio": 0.0, "receivables_to_rev": 0.1, "ocf_to_net_profit": 1.0, "debt_to_assets": 0.5},
            mads={"accrual_ratio": 0.05, "receivables_to_rev": 0.05, "ocf_to_net_profit": 0.5, "debt_to_assets": 0.1},
        )
        filings_pos = pd.DataFrame([
            {"symbol": "000001.SZ", "report_period": date(2025, m, 28), "ann_date": date(2026, 4, 1),
             "revenue_q": 100.0, "net_profit_q": -25.0, "ocf_q": 25.0,
             "total_assets": 1000.0, "total_liabilities": 500.0, "accounts_receivable": 40.0}
            for m in (3, 6, 9, 12)
        ])
        res = calc.score_single(filings_pos, "000001.SZ", date(2026, 6, 1), mad)
        self.assertLess(res.components["ocf_to_net_profit"], 0.0)

    def test_p1_08_dynamic_risk_and_sizer_drawdown_sign_invariant(self) -> None:
        ctrl = DynamicRiskController(target_vol_ann=0.20, soft_dd_thresh=-0.10, hard_dd_thresh=-0.16)
        dec_neg = ctrl.evaluate_day(1100.0, 1080.0, 1050.0, 1020.0, 1000.0, 0.15, portfolio_dd=-0.11, bench_ret10=0.01)
        dec_pos = ctrl.evaluate_day(1100.0, 1080.0, 1050.0, 1020.0, 1000.0, 0.15, portfolio_dd=+0.11, bench_ret10=0.01)
        self.assertEqual(dec_neg.target_equity_exposure, dec_pos.target_equity_exposure)

        sizer = PositionSizer(max_single_weight=0.20, max_drawdown_break=0.10)
        sz_pos = sizer.size_position("600519.SH", 100_000.0, 100.0, 0.6, 2.0, current_drawdown=+0.12)
        sz_neg = sizer.size_position("600519.SH", 100_000.0, 100.0, 0.6, 2.0, current_drawdown=-0.12)
        self.assertTrue(sz_pos.circuit_broken)
        self.assertTrue(sz_neg.circuit_broken)
        self.assertEqual(sz_neg.suggested_weight, 0.0)

    def test_p1_16_cleaner_sorts_before_causal_ffill(self) -> None:
        df = pd.DataFrame([
            {"date": "2026-12-03", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 100.0, "amount": 1000.0},
            {"date": "2026-12-02", "open": None, "high": 9.5, "low": 8.5, "close": 9.0, "volume": 100.0, "amount": 900.0},
            {"date": "2026-12-01", "open": 8.0, "high": 8.5, "low": 7.8, "close": 8.2, "volume": 100.0, "amount": 800.0},
        ])
        cleaned = DataCleaner().clean(df)
        row_1202 = cleaned[cleaned["date"] == pd.Timestamp("2026-12-02")].iloc[0]
        self.assertAlmostEqual(float(row_1202["open"]), 8.0)

    def test_p2_04_deep_freeze_nested_dict_inside_mapping_proxy(self) -> None:
        sig = TradingSignal(action="HOLD", symbol="600519.SH", metadata=MappingProxyType({"nested": {"x": 1}}))
        with self.assertRaises(TypeError):
            sig.metadata["nested"]["x"] = 999  # type: ignore[index]

    def test_p2_05_hallucination_guard_blocks_unknown_without_prose_false_positives(self) -> None:
        pkt = GateEvidencePacket(
            symbol="600519.SH",
            as_of_date="2026-12-02",
            technical_pre_gate=TechnicalGateSnapshot(close=1500.0),
            deterministic_gate_verdict=DeterministicGateVerdict(final_action="HOLD"),
            financial_and_factor_pit=FundamentalFactorSnapshot(announce_date="2026-10-28", valuations={"pe_ttm": 22.78}),
            missing_fields=(),
        )
        guard = HallucinationGuard()
        res_cn = guard.audit(pkt, "公司毛利率 95.0%，建议观望。", "HOLD")
        self.assertFalse(res_cn.passed)
        self.assertTrue(any("UNVERIFIED_METRIC" in v for v in res_cn.violations))

        res_kv = guard.audit(pkt, "custom_alpha: 0.99", "HOLD")
        self.assertFalse(res_kv.passed)
        self.assertTrue(any("UNVERIFIED_METRIC_TEXT:custom_alpha" in v for v in res_kv.violations))

        # Must NOT false-positive on tickers, dates, or quarter references in prose/tables
        clean_prose = (
            "600519.SH 2026-12-02 研报（In Q3 2026）：close: 1500.0，pe_ttm = 22.78。\n"
            "| 股票 | 600519.SH | 日期 | 2026-12-02 | close | 1500.0 |"
        )
        res_clean = guard.audit(pkt, clean_prose, "HOLD")
        self.assertTrue(res_clean.passed, msg=f"Unexpected violations: {res_clean.violations}")

    def test_p2_17_tdx_day_reader_includes_302_prefix(self) -> None:
        self.assertIn("302", _A_SHARE_PREFIXES["SZ"])


if __name__ == "__main__":
    unittest.main()
