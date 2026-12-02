"""Sprint 2 V1.0 Minimal Live-Ready Loop Tests (Calendar, Dual-Source, Hot Lake, WAL Broker, Recon, Orchestrator)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

import pandas as pd

from qcore_contracts import BrokerExecutionProtocol, DataStorageError, KillSwitchError
from qcore_data import (
    AShareTradeCalendar,
    DualSourceMarketAdapter,
    FreshnessValidator,
    HotLakeManager,
)
from qcore_execution import (
    EODReconciler,
    OrderIntent,
    OrderStatus,
    PaperBrokerGateway,
    SQLiteOrderLedger,
    TailPhaseOrchestrator,
)
from qcore_infra import PersistentKillSwitch


class TestSprint2LiveLoop(unittest.TestCase):
    def test_trade_calendar_skips_statutory_holidays(self) -> None:
        cal = AShareTradeCalendar()
        # 2026-04-30 (Thu) -> next trading day skips May 1-5 holiday -> 2026-05-06 (Wed)
        self.assertEqual(cal.next_trading_day(date(2026, 4, 30)), date(2026, 5, 6))
        self.assertFalse(cal.is_trading_day(date(2026, 10, 1)))
        self.assertTrue(cal.is_trading_day(date(2026, 12, 1)))

    def test_dual_source_adapter_failover_and_hot_lake_sla(self) -> None:
        class _BrokenPrimary:
            def fetch_daily_raw(self, sym: str, s: date, e: date) -> pd.DataFrame:
                raise ConnectionError("TCP 7709 blocked")

        class _GoodFallback:
            def fetch_daily_raw(self, sym: str, s: date, e: date) -> pd.DataFrame:
                if sym == "999999.SH":
                    return pd.DataFrame()
                return pd.DataFrame(
                    {
                        "date": pd.to_datetime(["2026-11-30", "2026-12-01"]),
                        "open": [11.50, 11.55], "high": [11.65, 11.62],
                        "low": [11.40, 11.38], "close": [11.56, 11.45],
                        "volume": [7_000_000.0, 7_449_445.0], "amount": [80_920_000.0, 85_296_145.0],
                        "symbol": [sym, sym],
                    }
                )

        dual = DualSourceMarketAdapter(primary=_BrokenPrimary(), fallback=_GoodFallback())
        batch = dual.fetch_batch(["002216", "999999.SH"], date(2026, 11, 1), date(2026, 12, 1))
        self.assertIn("002216.SZ", batch.data)
        self.assertEqual(batch.failed_symbols, ("999999.SH",))

        with tempfile.TemporaryDirectory() as tmp:
            hlm = HotLakeManager(Path(tmp) / "lake", rolling_days=300)
            hlm.build_hot_lake(batch.data)
            hot = hlm.load_hot_lake(["002216.SZ"])
            self.assertEqual(len(hot), 2)

            fv = FreshnessValidator()
            sla_p = Path(tmp) / "pre_market_sla.json"
            rep_ok = fv.validate_and_write_sla(hot, ["002216.SZ"], date(2026, 12, 1), sla_p)
            self.assertEqual(rep_ok.status, "GREEN")
            self.assertEqual(FreshnessValidator.assert_sla_green(sla_p)["status"], "GREEN")

            # Missing symbol -> RED -> assert_sla_green raises Fail-Closed
            rep_red = fv.validate_and_write_sla(hot, ["002216.SZ", "300442.SZ"], date(2026, 12, 1), sla_p)
            self.assertEqual(rep_red.status, "RED")
            with self.assertRaises(DataStorageError):
                FreshnessValidator.assert_sla_green(sla_p)

    def test_paper_broker_partial_fill_cancel_race_corp_action_and_eod_recon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ks = PersistentKillSwitch(Path(tmp) / "ks.json")
            ledger = SQLiteOrderLedger(Path(tmp) / "orders.db")
            broker = PaperBrokerGateway(100_000.0, date(2026, 12, 1), ledger, kill_switch=ks)
            self.assertIsInstance(broker, BrokerExecutionProtocol)

            # 1. Partial fill (50% of 1000 shares @ 10.0) -> freezes cash for remaining 500 -> cancel releases frozen cash
            o1 = broker.submit_order("ord_p1", "002216.SZ", "BUY", 1000, 10.0, ref_price=10.0, fill_ratio=0.5, now_epoch=100.0)
            self.assertEqual(o1.status, OrderStatus.PARTIALLY_FILLED)
            self.assertEqual(o1.filled_shares, 500)
            acct_mid = broker.query_account({"002216.SZ": 10.0})
            self.assertGreater(acct_mid["frozen_cash"], 4999.0)

            o1_c = broker.cancel_order("ord_p1", now_epoch=250.0)
            self.assertEqual(o1_c.status, OrderStatus.CANCELLED)
            self.assertEqual(broker.query_account({"002216.SZ": 10.0})["frozen_cash"], 0.0)

            # 2. Async cancel race: cancelling already-FILLED order is idempotent
            o2 = broker.submit_order("ord_f1", "002216.SZ", "BUY", 500, 10.0, ref_price=10.0, fill_ratio=1.0, now_epoch=120.0)
            self.assertEqual(o2.status, OrderStatus.FILLED)
            cash_before = broker.cash
            self.assertEqual(broker.cancel_order("ord_f1").status, OrderStatus.FILLED)
            self.assertEqual(broker.cash, cash_before)

            # 3. Corporate action: 10送10 + 0.50 CNY cash dividend per share on 1000 shares
            broker.apply_corporate_action("002216.SZ", cash_div_per_share=0.50, bonus_ratio=1.0)
            self.assertEqual(broker.query_positions()["002216.SZ"], 2000)
            self.assertAlmostEqual(broker.cash, cash_before + 500.0, places=2)

            # 4. EOD Reconciler triggers KillSwitch on mismatch
            recon = EODReconciler()
            bad_rep = recon.reconcile(
                local_cash=broker.cash,
                local_positions={"002216.SZ": 1000},  # local missed bonus shares!
                broker_cash=broker.cash,
                broker_positions=broker.query_positions(),
                kill_switch=ks,
            )
            self.assertFalse(bad_rep.matched)
            self.assertTrue(bad_rep.kill_switch_triggered)
            self.assertTrue(ks.is_killed)

    def test_tail_orchestrator_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ks = PersistentKillSwitch(Path(tmp) / "ks.json")
            ledger = SQLiteOrderLedger(Path(tmp) / "orders.db")
            broker = PaperBrokerGateway(200_000.0, date(2026, 12, 1), ledger, kill_switch=ks)
            orch = TailPhaseOrchestrator(broker, ks, buy_timeout_sec=60.0)

            # Write GREEN SLA
            sla_p = Path(tmp) / "pre_market_sla.json"
            hot = pd.DataFrame({"symbol": ["002216.SZ"], "date": [pd.Timestamp("2026-12-01")]})
            FreshnessValidator().validate_and_write_sla(hot, ["002216.SZ"], date(2026, 12, 1), sla_p)
            self.assertEqual(orch.run_pre_market_gate(sla_p)["status"], "GREEN")

            # 14:50 tail allocation
            orders = orch.run_tail_allocation_1450(
                [OrderIntent("002216.SZ", score=80.0, price=11.45, industry="FOOD", adv20_yi=0.83, target_weight=0.20)],
                available_slots=3,
                now_epoch=1000.0,
            )
            self.assertEqual(len(orders), 1)
            self.assertEqual(orders[0].status, OrderStatus.FILLED)

            # 14:54 watchdog: cancels stale BUY, chases stalled PROTECTIVE_EXIT SELL
            o_stale_buy = broker.submit_order("b_stale", "300442.SZ", "BUY", 100, 51.20, ref_price=51.20, fill_ratio=0.0, now_epoch=100.0)
            broker.roll_to_next_day(date(2026, 12, 2))
            o_prot_sell = broker.submit_order("s_prot", "002216.SZ", "SELL", 100, 11.45, ref_price=11.45, tag="PROTECTIVE_EXIT", fill_ratio=0.0, now_epoch=100.0)
            wd_acts = orch.run_watchdog_1454([o_stale_buy, o_prot_sell], now_epoch=300.0, latest_prices={"002216.SZ": 11.30})
            act_map = {a.order_id: a for a in wd_acts}
            self.assertEqual(act_map["b_stale"].action, "CANCEL_BUY")
            self.assertEqual(act_map["s_prot"].action, "CHASE_REPRICE_SELL")
            self.assertEqual(act_map["s_prot"].new_price, 11.30)

            # EOD Recon matched
            rep = orch.run_eod_recon(broker.cash, broker.query_positions(), next_trade_date=date(2026, 12, 3))
            self.assertTrue(rep.matched)
            self.assertFalse(ks.is_killed)


if __name__ == "__main__":
    unittest.main()
