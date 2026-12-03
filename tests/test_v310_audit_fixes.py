"""Regression tests for all E2E & Algorithm Audit findings (v3.1.0)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

import numpy as np

from qcore_analytics.panel_tensor import ContiguousPanelTensor, compute_panel_features_2d
from qcore_contracts import round_buy_shares, round_sell_shares, validate_order_shares
from qcore_data import AShareTradeCalendar
from qcore_execution import HysteresisRebalancer, ShadowTradingSession, compute_survival_mask
from qcore_factors import PurgedMLAlphaEngine
from qcore_infra import atomic_write_json


class TestV310AuditFixes(unittest.TestCase):
    def test_p0_1_ml_alpha_predicts_latest_horizon_days(self) -> None:
        rng = np.random.default_rng(7)
        t_len, n_a = 180, 20
        f1 = rng.normal(0.0, 1.0, size=(t_len, n_a))
        f2 = rng.normal(0.0, 1.0, size=(t_len, n_a))
        fwd = 0.02 * f1 + rng.normal(0.0, 0.01, size=(t_len, n_a))
        fwd[-10:, :] = np.nan

        eng = PurgedMLAlphaEngine(
            horizon_days=10, purge_days=10, embargo_days=2,
            min_train_days=80, retrain_every=20, max_train_days=120,
            use_meta_labeling=True,
        )
        preds, _ = eng.fit_predict_wfo({"f1": f1, "f2": f2}, fwd, model_type="ridge")
        self.assertGreater(int(np.isfinite(preds[-1]).sum()), 10)

    def test_p1_3_star_and_bse_1share_step_partial_sell_reconciled(self) -> None:
        self.assertTrue(validate_order_shares("688981.SH", 235, "SELL", holding_shares=298))
        self.assertTrue(validate_order_shares("689009.SH", 201, "SELL", holding_shares=250))
        self.assertTrue(validate_order_shares("920001.BJ", 137, "SELL", holding_shares=200))
        self.assertFalse(validate_order_shares("600519.SH", 135, "SELL", holding_shares=300))
        self.assertEqual(round_buy_shares("689009.SH", 237.9), 237)
        self.assertEqual(round_buy_shares("920001.BJ", 137.9), 137)
        self.assertEqual(round_sell_shares("688981.SH", 235.4, 298), 235)

        with tempfile.TemporaryDirectory() as td:
            sla = Path(td) / "pre_market_sla.json"
            atomic_write_json(sla, {"status": "GREEN", "expected_trade_date": "2026-11-02"})
            s1 = ShadowTradingSession(td, initial_cash=100_000.0, min_order_cny=1_000.0, cash_buffer_ratio=0.0)
            r1 = s1.run_trading_day(
                date(2026, 11, 2),
                target_weights={"688981.SH": 0.298},
                open_prices={"688981.SH": 100.0},
                close_prices={"688981.SH": 100.0},
                sla_path=sla,
            )
            self.assertEqual(r1.orders_filled, 1)
            self.assertEqual(r1.orders_rejected, 0)

            atomic_write_json(sla, {"status": "GREEN", "expected_trade_date": "2026-11-03"})
            s2 = ShadowTradingSession(td, initial_cash=100_000.0, min_order_cny=1_000.0, cash_buffer_ratio=0.0)
            r2 = s2.run_trading_day(
                date(2026, 11, 3),
                target_weights={"688981.SH": 0.063},
                open_prices={"688981.SH": 100.0},
                close_prices={"688981.SH": 100.0},
                sla_path=sla,
            )
            self.assertEqual(r2.orders_filled, 1)
            self.assertEqual(r2.orders_rejected, 0)
            self.assertTrue(r2.reconciled)

    def test_p2_5_1_survival_mask_blocks_midlife_zero_volume_suspension(self) -> None:
        close = np.full((60, 2), 10.0, dtype=np.float64)
        amt = np.full((60, 2), 5.0e7, dtype=np.float64)
        amt[30:55, 1] = 0.0
        mask = compute_survival_mask(close, amt, min_adv20_cny=2.0e7, max_dd250=-0.65)
        self.assertTrue(bool(mask[50, 0]))
        self.assertFalse(bool(mask[50, 1]))

    def test_p2_5_3_bounded_trade_calendar_does_not_infinite_loop(self) -> None:
        cal = AShareTradeCalendar(trade_dates=[date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31)])
        nxt = cal.next_trading_day(date(2026, 12, 31))
        prv = cal.prev_trading_day(date(2026, 12, 29))
        self.assertGreater(nxt, date(2026, 12, 31))
        self.assertLess(prv, date(2026, 12, 29))

    def test_p2_5_4_rebalancer_never_breaches_max_weight_with_few_holdings(self) -> None:
        reb = HysteresisRebalancer(buy_top_q=0.5, hold_top_q=0.8, max_weight=0.10, min_holdings=5)
        scores = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        vols = np.array([0.02, 0.02, 0.02, 0.02, 0.02, 0.02])
        valid = np.ones(6, dtype=bool)
        dec = reb.rebalance(np.zeros(6), scores, vols, valid, valid)
        self.assertLessEqual(float(np.max(dec.target_weights)), 0.10 + 1e-9)
        self.assertAlmostEqual(float(np.sum(dec.target_weights)), 0.50, places=6)

    def test_panel_tensor_features_with_index_close_and_without(self) -> None:
        rng = np.random.default_rng(11)
        t_len, n_a = 80, 10
        close = 10.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.015, size=(t_len, n_a)), axis=0)
        bench = 1000.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.010, size=t_len))
        panel = ContiguousPanelTensor(
            dates=tuple(f"2026-01-{i+1:02d}" for i in range(t_len)),
            symbols=tuple(f"60000{j}.SH" for j in range(n_a)),
            open=close * 0.999,
            high=close * 1.01,
            low=close * 0.99,
            close=close,
            volume=np.full((t_len, n_a), 1e6),
            amount=close * 1e6,
            valid_mask=np.ones((t_len, n_a), dtype=bool),
        )
        # Must NOT raise UnboundLocalError when index_close is provided!
        feats_idx = compute_panel_features_2d(panel, index_close=bench)
        feats_no_idx = compute_panel_features_2d(panel, index_close=None)
        self.assertIn("rel_str20", feats_idx)
        self.assertIn("rel_str20", feats_no_idx)
        self.assertTrue(np.all(np.isfinite(feats_idx["rel_str20"][-1])))
        self.assertTrue(np.all(np.isfinite(feats_no_idx["rel_str20"][-1])))


if __name__ == "__main__":
    unittest.main()
