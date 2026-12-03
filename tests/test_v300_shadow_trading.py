"""Unit tests for Stage C v3.0.0 ShadowTradingSession (lot compliance, T+1, crash restart, Fail-Closed SLA)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

from qcore_contracts import DataStorageError, KillSwitchError
from qcore_infra import atomic_write_json
from qcore_execution.shadow_runner import ShadowTradingSession


class TestV300ShadowTrading(unittest.TestCase):
    def test_lot_rounding_main_vs_star(self) -> None:
        self.assertEqual(ShadowTradingSession.round_buy_shares("600519.SH", 250.9), 200)
        self.assertEqual(ShadowTradingSession.round_buy_shares("000001.SZ", 99.9), 0)
        # STAR board 688xxx requires >= 200 shares, 1-share increment above 200
        self.assertEqual(ShadowTradingSession.round_buy_shares("688981.SH", 199.9), 0)
        self.assertEqual(ShadowTradingSession.round_buy_shares("688981.SH", 237.8), 237)

    def test_multi_day_restart_t1_and_eod_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sla_path = Path(td) / "pre_market_sla.json"
            atomic_write_json(sla_path, {"status": "GREEN", "expected_trade_date": "2026-11-02"})

            # Day 1: fresh session buys Main + STAR
            s1 = ShadowTradingSession(td, initial_cash=1_000_000.0, min_order_cny=5_000.0)
            rep1 = s1.run_trading_day(
                trade_date=date(2026, 11, 2),
                target_weights={"600519.SH": 0.40, "688981.SH": 0.20},
                open_prices={"600519.SH": 1500.0, "688981.SH": 80.0},
                close_prices={"600519.SH": 1520.0, "688981.SH": 82.0},
                prev_closes={"600519.SH": 1490.0, "688981.SH": 79.0},
                sla_path=sla_path,
            )
            self.assertTrue(rep1.reconciled)
            self.assertEqual(rep1.cash_diff_cny, 0.0)
            self.assertEqual(rep1.orders_filled, 2)
            self.assertEqual(rep1.n_positions, 2)
            self.assertGreater(rep1.nav_cny, 1_000_000.0)

            # Day 2: brand-new process instance reloads state from disk, rolls T+1, sells 688981.SH
            atomic_write_json(sla_path, {"status": "GREEN", "expected_trade_date": "2026-11-03"})
            s2 = ShadowTradingSession(td, initial_cash=1_000_000.0, min_order_cny=5_000.0)
            rep2 = s2.run_trading_day(
                trade_date=date(2026, 11, 3),
                target_weights={"600519.SH": 0.50},
                open_prices={"600519.SH": 1530.0, "688981.SH": 83.0},
                close_prices={"600519.SH": 1540.0, "688981.SH": 81.0},
                prev_closes={"600519.SH": 1520.0, "688981.SH": 82.0},
                sla_path=sla_path,
            )
            self.assertTrue(rep2.reconciled)
            self.assertEqual(rep2.n_positions, 1)
            self.assertEqual(rep2.orders_deferred_t1, 0)

    def test_fail_closed_on_red_sla_and_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sla_path = Path(td) / "pre_market_sla.json"
            atomic_write_json(sla_path, {"status": "RED", "expected_trade_date": "2026-11-02"})
            s = ShadowTradingSession(td, initial_cash=500_000.0)
            with self.assertRaises(DataStorageError):
                s.run_trading_day(
                    trade_date=date(2026, 11, 2),
                    target_weights={"000001.SZ": 0.5},
                    open_prices={"000001.SZ": 10.0},
                    close_prices={"000001.SZ": 10.2},
                    sla_path=sla_path,
                )
            atomic_write_json(sla_path, {"status": "GREEN", "expected_trade_date": "2026-11-02"})
            s.kill_switch.trigger("MANUAL_TEST_HALT")
            with self.assertRaises(KillSwitchError):
                s.run_trading_day(
                    trade_date=date(2026, 11, 2),
                    target_weights={"000001.SZ": 0.5},
                    open_prices={"000001.SZ": 10.0},
                    close_prices={"000001.SZ": 10.2},
                    sla_path=sla_path,
                )


if __name__ == "__main__":
    unittest.main()
