"""Comprehensive M3 unit tests for qcore-factors (all P0 statistical & PIT fixes)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from qcore_factors import (
    AlphaScorer,
    AlphaTier,
    AlphaTierEngine,
    CPCVPBOAnalyzer,
    CrossSectionNormalizer,
    IndustryMADParams,
    LORDPlusPlusLedger,
    NestedRegimeCalibrator,
    PITFinancialBridge,
    PlaceboAuditor,
    PurgedWalkForwardSplitter,
    RollingOhlsonModel,
    ZCNMMCalculator,
    compute_pit_pe_pb,
    deflated_sharpe_ratio,
    evaluate_mode_a_cross_section,
    evaluate_mode_b_within_event,
    nyholt_effective_trials,
)


class TestM3PITFundamentals(unittest.TestCase):
    def _sample_filings(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "symbol": "600519",
                    "report_period": date(2024, 3, 31),
                    "ann_date": date(2024, 4, 26),
                    "forecast_date": date(2024, 4, 10),
                    "is_restated": False,
                    "revenue_q": 400.0,
                    "net_profit_q": 100.0,
                    "ocf_q": 110.0,
                    "total_assets": 2000.0,
                    "total_liabilities": 400.0,
                    "book_equity": 1600.0,
                    "accounts_receivable": 50.0,
                },
                {
                    "symbol": "600519.SH",
                    "report_period": date(2024, 6, 30),
                    "ann_date": date(2024, 8, 8),
                    "forecast_date": date(2024, 7, 15),
                    "is_restated": False,
                    "revenue_q": 420.0,
                    "net_profit_q": 105.0,
                    "ocf_q": 115.0,
                    "total_assets": 2100.0,
                    "total_liabilities": 420.0,
                    "book_equity": 1680.0,
                    "accounts_receivable": 55.0,
                },
                {
                    "symbol": "600519.SH",
                    "report_period": date(2024, 9, 30),
                    "ann_date": date(2024, 10, 25),
                    "forecast_date": date(2024, 10, 12),
                    "is_restated": False,
                    "revenue_q": 430.0,
                    "net_profit_q": 110.0,
                    "ocf_q": 120.0,
                    "total_assets": 2200.0,
                    "total_liabilities": 440.0,
                    "book_equity": 1760.0,
                    "accounts_receivable": 60.0,
                },
                {
                    "symbol": "600519.SH",
                    "report_period": date(2024, 12, 31),
                    "ann_date": date(2025, 3, 28),  # Friday -> effective Monday 2025-03-31
                    "forecast_date": date(2025, 1, 20),
                    "is_restated": False,
                    "revenue_q": 450.0,
                    "net_profit_q": 120.0,
                    "ocf_q": 130.0,
                    "total_assets": 2300.0,
                    "total_liabilities": 460.0,
                    "book_equity": 1840.0,
                    "accounts_receivable": 65.0,
                },
                # Forecast-only row with missing formal ann_date must be ignored
                {
                    "symbol": "600519.SH",
                    "report_period": date(2025, 3, 31),
                    "ann_date": None,
                    "forecast_date": date(2025, 4, 10),
                    "is_restated": False,
                    "revenue_q": 999.0,
                    "net_profit_q": 999.0,
                    "ocf_q": 999.0,
                    "total_assets": 2400.0,
                    "total_liabilities": 480.0,
                    "book_equity": 1920.0,
                    "accounts_receivable": 70.0,
                },
            ]
        )

    def test_pit_ann_date_plus_1_and_real_mcap_pe_pb(self) -> None:
        df = self._sample_filings()
        bridge = PITFinancialBridge()
        # On 2025-03-28 (ann_date itself), Q4 2024 is NOT yet effective!
        valid_same_day = bridge.filter_as_of(df, as_of_date=date(2025, 3, 28), symbol="600519.SH")
        self.assertEqual(len(valid_same_day), 3)

        # On 2025-03-31 (next trading day after Fri 2025-03-28), Q4 2024 becomes effective;
        # forecast-only Q1 2025 is still dropped.
        snap = compute_pit_pe_pb(
            df,
            symbol="600519.SH",
            as_of_date=date(2025, 4, 15),
            raw_close=10.0,
            total_shares=870.0,  # real market cap = 8700
        )
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.report_period, date(2024, 12, 31))
        self.assertAlmostEqual(snap.market_cap_cny, 8700.0)
        # TTM net profit = 100 + 105 + 110 + 120 = 435 -> PE = 8700 / 435 = 20.0
        self.assertAlmostEqual(snap.pe_ttm or 0.0, 20.0, places=6)
        self.assertAlmostEqual(snap.pb_mrq or 0.0, 8700.0 / 1840.0, places=6)

    def test_z_cnmm_fail_closed_and_industry_mad(self) -> None:
        df = self._sample_filings()
        calc = ZCNMMCalculator(risk_threshold=1.5)
        # Missing industry MAD -> Fail-Closed high risk
        res_fc = calc.score_single(df, "600519.SH", date(2025, 4, 15), industry_mad=None)
        self.assertTrue(res_fc.is_high_risk)
        self.assertIn("FAIL_CLOSED", res_fc.reason)

        mad = IndustryMADParams(
            industry_code="SW_801120",
            medians={
                "accrual_ratio": 0.0,
                "receivables_to_rev": 0.10,
                "ocf_to_net_profit": 1.0,
                "debt_to_assets": 0.40,
            },
            mads={
                "accrual_ratio": 0.05,
                "receivables_to_rev": 0.05,
                "ocf_to_net_profit": 0.25,
                "debt_to_assets": 0.10,
            },
        )
        res_ok = calc.score_single(df, "600519.SH", date(2025, 4, 15), industry_mad=mad)
        self.assertEqual(res_ok.reason, "OK")
        self.assertFalse(res_ok.is_high_risk)

    def test_rolling_ohlson_strictly_causal(self) -> None:
        n = 14
        dates = [date(2021, 3, 31) + timedelta(days=90 * i) for i in range(n)]
        bv = [10.0 + 0.5 * i for i in range(n)]
        eps = [1.2 + 0.1 * (i % 3) for i in range(n)]
        px = [15.0 + 0.4 * i for i in range(n)]

        model = RollingOhlsonModel(cost_of_equity=0.09, window=6, min_periods=4)
        base = model.evaluate_series(bv, eps, px, dates, "600519.SH")

        # Perturb final 3 future quarters massively — earlier intrinsic values must be identical
        eps_pert = list(eps)
        for i in range(n - 3, n):
            eps_pert[i] = 999.0
        pert = model.evaluate_series(bv, eps_pert, px, dates, "600519.SH")

        for a, b in zip(base[:-3], pert[:-3], strict=False):
            self.assertAlmostEqual(a.intrinsic_value_per_share, b.intrinsic_value_per_share, places=12)


class TestM3CrossSectionAndEvaluators(unittest.TestCase):
    def test_normalizer_scorer_and_nested_oof_calibrator(self) -> None:
        rng = np.random.default_rng(7)
        dates = pd.date_range("2024-01-02", periods=40, freq="B")
        syms = [f"{600000 + i:06d}.SH" for i in range(25)]
        f_panel = pd.DataFrame(rng.normal(size=(40, 25)), index=dates, columns=syms)
        r_panel = 0.01 * f_panel + rng.normal(0.0, 0.02, size=(40, 25))

        norm = CrossSectionNormalizer()
        z0 = norm.normalize(f_panel.iloc[0], industry=pd.Series(["A", "B"] * 12 + ["A"], index=syms))
        self.assertAlmostEqual(float(z0.mean()), 0.0, places=6)

        scorer = AlphaScorer(one_way_buy_cost_bps=3.0, one_way_sell_cost_bps=8.0)
        res = scorer.score_panel(f_panel, r_panel, direction=1, top_quantile=0.2)
        self.assertGreater(res.mean_gross, res.mean_net)
        # Single-side friction check: gross - net == turnover * 11bps
        diff = (res.gross_return - res.net_return) - res.one_way_turnover * (11.0 / 10_000.0)
        self.assertAlmostEqual(float(diff.abs().max()), 0.0, places=12)

        # Nested OOF calibrator leaves fold 0 as NaN (strictly causal)
        cal = NestedRegimeCalibrator(n_splits=4)
        x = rng.normal(size=80)
        y = 0.5 * x + rng.normal(0, 0.1, size=80)
        reg = np.where(np.arange(80) % 2 == 0, "BULL", "BEAR")
        oof = cal.fit_predict_oof(x, y, reg)
        self.assertTrue(np.all(np.isnan(oof[:20])))
        self.assertTrue(np.all(np.isfinite(oof[20:])))

    def test_mode_a_and_within_event_mode_b(self) -> None:
        rng = np.random.default_rng(123)
        dates = pd.date_range("2024-01-02", periods=60, freq="B")
        syms = [f"{600000 + i:06d}.SH" for i in range(30)]
        f_panel = pd.DataFrame(rng.normal(size=(60, 30)), index=dates, columns=syms)
        r_panel = 0.02 * f_panel + rng.normal(0.0, 0.03, size=(60, 30))

        ma = evaluate_mode_a_cross_section(f_panel, r_panel, min_cross_section=10)
        self.assertEqual(ma.n_days, 60)
        self.assertGreater(ma.mean_rank_ic, 0.25)
        self.assertGreater(ma.nw_tstat, 5.0)

        # Mode B within-event cohort evaluation
        rows = []
        for d_idx in range(40):
            dt = date(2024, 1, 2) + timedelta(days=d_idx)
            for etype in ("SPRING", "SOS"):
                for _ in range(10):
                    fv = float(rng.normal())
                    ret = 0.02 * fv + float(rng.normal(0.0, 0.01))
                    rows.append({"trade_date": dt, "event_type": etype, "factor_value": fv, "forward_return": ret})
        mb = evaluate_mode_b_within_event(pd.DataFrame(rows), block_size=4, n_boot=300, seed=42)
        self.assertEqual(mb.n_event_days, 40)
        self.assertGreater(mb.mean_within_event_spread, 0.02)
        self.assertLess(mb.bootstrap_pvalue_two_sided, 0.01)


class TestM3ValidationAndMultipleTesting(unittest.TestCase):
    def test_purged_wfo_and_cpcv_pbo(self) -> None:
        entries = np.arange(200)
        exits = entries + 5  # 5-bar holding horizon
        splitter = PurgedWalkForwardSplitter(n_splits=4, embargo_bars=5, lookback_buffer=10, min_train_size=20)
        splits = splitter.split(entries, exits)
        self.assertGreaterEqual(len(splits), 3)
        for sp in splits:
            # No training sample's exit may overlap test_start_idx!
            self.assertTrue(np.all(exits[sp.train_indices] < sp.test_start_idx))
            self.assertGreater(sp.purged_count, 0)
            self.assertEqual(sp.recommended_hac_lag, 5)

        rng = np.random.default_rng(99)
        # Pure noise matrix -> high PBO (~0.5)
        noise_rets = rng.normal(0.0, 0.01, size=(240, 12))
        noise_rets -= noise_rets.mean(axis=0, keepdims=True)
        cpcv = CPCVPBOAnalyzer(n_blocks=6, purge_bars=3, embargo_bars=3)
        res_noise = cpcv.analyze(noise_rets)
        self.assertEqual(res_noise.n_combinations, 20)
        self.assertGreater(res_noise.pbo, 0.2)

        # True dominant strategy in col 0 -> PBO == 0.0
        sig_rets = rng.normal(0.0, 0.01, size=(240, 8))
        sig_rets[:, 0] += 0.015
        res_sig = cpcv.analyze(sig_rets)
        self.assertEqual(res_sig.pbo, 0.0)

    def test_placebo_auditor_catches_lookahead_and_passes_causal(self) -> None:
        rng = np.random.default_rng(55)
        n = 120
        dates = pd.date_range("2024-01-02", periods=n, freq="B")
        close = 10.0 + np.cumsum(rng.normal(0.0, 0.2, size=n))
        df = pd.DataFrame(
            {
                "open": close,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": rng.uniform(1e5, 2e5, size=n),
                "amount": rng.uniform(1e6, 2e6, size=n),
            },
            index=dates,
        )
        # Construct forward return correlated with causal 3-day momentum
        causal_mom = df["close"].pct_change(3)
        fwd_ret = 0.5 * causal_mom + pd.Series(rng.normal(0.0, 0.02, size=n), index=dates)

        auditor = PlaceboAuditor(n_permutations=200, block_size=4, seed=42)
        res_clean = auditor.audit(df, lambda d: d["close"].pct_change(3), fwd_ret)
        self.assertTrue(res_clean.lookahead_passed)
        self.assertTrue(res_clean.passed)

        # Leaky factor uses shift(-1) -> MUST fail lookahead audit
        res_leaky = auditor.audit(df, lambda d: d["close"].shift(-1) / d["close"] - 1.0, fwd_ret)
        self.assertFalse(res_leaky.lookahead_passed)
        self.assertFalse(res_leaky.passed)

    def test_dsr_nyholt_lord_and_alpha_tier_inverted_sign(self) -> None:
        # Nyholt M_eff: identical correlation matrix -> M_eff == 1.0; identity -> M_eff == M
        self.assertAlmostEqual(nyholt_effective_trials(np.ones((5, 5))), 1.0, places=6)
        self.assertAlmostEqual(nyholt_effective_trials(np.eye(5)), 5.0, places=6)

        rng = np.random.default_rng(11)
        rets = rng.normal(0.004, 0.01, size=250)
        dsr_res = deflated_sharpe_ratio(rets, m_eff=3.0)
        self.assertGreater(dsr_res.dsr, 0.95)
        self.assertLessEqual(dsr_res.t_eff, float(dsr_res.t_raw))

        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = Path(tmp) / "lord_ledger.json"
            ledger = LORDPlusPlusLedger(target_fdr=0.05, ledger_path=ledger_file)
            d1 = ledger.test_and_record("factor_rev_01", p_value=0.0001)
            self.assertTrue(d1.rejected_null)
            # Reload from disk and confirm persistence
            ledger2 = LORDPlusPlusLedger(target_fdr=0.05, ledger_path=ledger_file)
            self.assertEqual(ledger2.total_trials, 1)
            self.assertEqual(ledger2.total_discoveries, 1)

            # Inverted factor: raw_mean_ic = -0.05 with direction = -1 -> oriented_ic = +0.05 -> WHITELIST
            engine = AlphaTierEngine(min_ic=0.02, min_dsr=0.90, max_pbo=0.40)
            tier_dec = engine.evaluate(
                factor_id="factor_rev_01",
                raw_mean_ic=-0.05,
                direction=-1,
                dsr_result=dsr_res,
                pbo=0.05,
                placebo_passed=True,
                lord_decision=d1,
            )
            self.assertEqual(tier_dec.tier, AlphaTier.PRODUCTION_WHITELIST)
            self.assertAlmostEqual(tier_dec.oriented_mean_ic, 0.05, places=6)


if __name__ == "__main__":
    unittest.main()
