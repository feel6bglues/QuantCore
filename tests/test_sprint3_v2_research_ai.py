"""Sprint 3 V2.0 Full-Market Vectorized Research & Multimodal AI Tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import time
import unittest

import numpy as np
import pandas as pd

from qcore_ai import MultimodalChartRenderer, export_tool_json_schemas
from qcore_analytics import calc_market_entropy
from qcore_contracts import (
    DeterministicGateVerdict,
    FundamentalFactorSnapshot,
    GateEvidencePacket,
    TechnicalGateSnapshot,
)
from qcore_data import FreshnessValidator, PITIntervalStore
from qcore_execution import run_pre_market_cli
from qcore_factors import (
    AlphaTier,
    AlphaTierDecision,
    CPCVPBOAnalyzer,
    CrossSectionNormalizer,
    FactorWhitelistPublisher,
    PITPanelBuilder,
    PlaceboAuditor,
)
from qcore_infra import PersistentKillSwitch


class TestSprint3V2ResearchAndAI(unittest.TestCase):
    def test_pit_interval_store_industry_st_and_dynamic_shares(self) -> None:
        store = PITIntervalStore()
        store.add_industry_interval("002216", date(2020, 1, 1), date(2025, 12, 31), "SW_801120")
        store.add_industry_interval("002216", date(2026, 1, 1), None, "SW_801121")
        store.add_st_interval("002216", date(2024, 5, 1), date(2025, 4, 30), True)
        store.add_shares_interval("002216", date(2024, 1, 1), date(2025, 6, 4), 800_000_000.0)
        store.add_shares_interval("002216", date(2025, 6, 5), None, 879_180_000.0)

        self.assertEqual(store.resolve_industry("002216.SZ", date(2025, 6, 1)), "SW_801120")
        self.assertEqual(store.resolve_industry("002216.SZ", date(2026, 12, 1)), "SW_801121")
        self.assertTrue(store.is_st_as_of("002216.SZ", date(2024, 8, 1)))
        self.assertFalse(store.is_st_as_of("002216.SZ", date(2026, 12, 1)))
        self.assertEqual(store.total_shares_as_of("002216.SZ", date(2025, 6, 4)), 800_000_000.0)
        self.assertEqual(store.total_shares_as_of("002216.SZ", date(2026, 12, 1)), 879_180_000.0)

    def test_o_t_entropy_fast_and_valid(self) -> None:
        rng = np.random.default_rng(7)
        c = 10.0 + np.cumsum(rng.normal(0.0, 0.2, size=2500))
        t0 = time.perf_counter()
        ent = calc_market_entropy(c, window=20, bins=10)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(np.all(np.isfinite(ent[20:])))
        self.assertLess(elapsed_ms, 50.0)  # Fast O(T) lookup table

    def test_fwl_panel_neutralization_and_cpcv_fast_and_panel_placebo(self) -> None:
        rng = np.random.default_rng(42)
        dates = pd.date_range("2025-01-02", periods=100, freq="B")
        syms = [f"{600000 + i:06d}.SH" for i in range(120)]
        f_panel = pd.DataFrame(rng.normal(size=(100, 120)), index=dates, columns=syms)
        mcap_panel = pd.DataFrame(rng.normal(10.0, 1.0, size=(100, 120)), index=dates, columns=syms)
        ind = pd.Series([f"IND_{i % 6}" for i in range(120)], index=syms)

        norm = CrossSectionNormalizer()
        fwl_out = norm.normalize_panel_fwl(f_panel, industry=ind, log_mcap=mcap_panel)
        # Check exact parity with 1D OLS normalize on row 0
        ols_row0 = norm.normalize(f_panel.iloc[0], industry=ind, log_mcap=mcap_panel.iloc[0])
        max_diff = float((fwl_out.iloc[0] - ols_row0).abs().max())
        self.assertLess(max_diff, 1e-6)

        # Sufficient-statistics CPCV benchmark (S=10 -> 252 splits, M=100)
        mat = rng.normal(0.0, 0.01, size=(300, 100))
        mat[:, 0] += 0.012
        t0 = time.perf_counter()
        res = CPCVPBOAnalyzer(n_blocks=10, purge_bars=3, embargo_bars=3).analyze(mat)
        self.assertEqual(res.n_combinations, 252)
        self.assertEqual(res.pbo, 0.0)
        self.assertLess(time.perf_counter() - t0, 1.5)

        # Panel Placebo catches cross-sectional lookahead (shift(-1)) and passes causal pct_change(3)
        close_p = pd.DataFrame(10.0 + np.cumsum(rng.normal(0.0, 0.1, size=(80, 10)), axis=0), index=dates[:80], columns=syms[:10])
        pa = PlaceboAuditor(n_permutations=200, seed=42)
        ok_clean, diff_clean = pa.audit_panel(close_p, lambda d: d.pct_change(3))
        self.assertTrue(ok_clean)
        self.assertAlmostEqual(diff_clean, 0.0, places=12)
        ok_leak, _ = pa.audit_panel(close_p, lambda d: d.pct_change(1).shift(-1))
        self.assertFalse(ok_leak)

    def test_whitelist_publisher_chart_renderer_tool_schemas_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            pub = FactorWhitelistPublisher()
            wl = pub.publish(
                [
                    AlphaTierDecision("f_good", 1, AlphaTier.PRODUCTION_WHITELIST, 0.04, 0.95, 0.10, True),
                    AlphaTierDecision("f_bad", 1, AlphaTier.REJECTED, 0.005, 0.20, 0.60, False),
                ],
                tp / "factors_whitelist.json",
            )
            self.assertEqual(wl["approved_count"], 1)

            pkt = GateEvidencePacket(
                symbol="002216.SZ",
                as_of_date="2026-12-01",
                technical_pre_gate=TechnicalGateSnapshot(close=11.45),
                deterministic_gate_verdict=DeterministicGateVerdict(final_action="HOLD", score=20.0, stop_loss_anchor=10.73),
                financial_and_factor_pit=FundamentalFactorSnapshot(),
            )
            chart = MultimodalChartRenderer().render_packet_chart(
                dates=list(range(30)),
                closes=[11.0 + 0.02 * i for i in range(30)],
                packet=pkt,
                output_png=tp / "002216.png",
                creek_t=12.28,
                ice_l=10.78,
            )
            self.assertTrue(chart.png_path.exists())
            self.assertGreater(chart.png_path.stat().st_size, 5000)

            schemas = export_tool_json_schemas()
            self.assertEqual(len(schemas), 3)
            self.assertEqual({s["name"] for s in schemas}, {"qcore_get_price_pit", "qcore_run_pre_gate", "qcore_get_factor_profile"})

            # CLI exit code 2 on missing/RED SLA or active KillSwitch, 0 on GREEN
            ks_p = tp / "ks.json"
            sla_p = tp / "sla.json"
            self.assertEqual(run_pre_market_cli(sla_p, ks_p), 2)
            hot = pd.DataFrame({"symbol": ["002216.SZ"], "date": [pd.Timestamp("2026-12-01")]})
            FreshnessValidator().validate_and_write_sla(hot, ["002216.SZ"], date(2026, 12, 1), sla_p)
            self.assertEqual(run_pre_market_cli(sla_p, ks_p), 0)
            PersistentKillSwitch(ks_p).trigger("DRILL")
            self.assertEqual(run_pre_market_cli(sla_p, ks_p), 2)


if __name__ == "__main__":
    unittest.main()
