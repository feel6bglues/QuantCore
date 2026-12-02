"""Comprehensive M4 unit tests for qcore-ai & qcore-execution (all P0 fixes)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import tempfile
import unittest

import numpy as np

from qcore_ai import (
    EvidenceCache,
    HallucinationGuard,
    MultimodalReportPipeline,
    ReadOnlyToolHarness,
)
from qcore_contracts import (
    CandidateSignal,
    DeterministicGateVerdict,
    FundamentalFactorSnapshot,
    GateEvidencePacket,
    TechnicalGateSnapshot,
)
from qcore_execution import (
    AtomicTailAllocator,
    CFFEXFuturesEngine,
    ComplianceProfile,
    DailyClearingHouse,
    ExecutionWatchdog,
    FuturesSide,
    OrderIntent,
    OrderRecord,
    OrderStore,
    PortfolioOptimizer,
    PortfolioSizer,
    PositionSizer,
    PreTradeComplianceEngine,
    UnifiedSignalArbitrator,
)


def _sample_packet(
    final_action: str = "HOLD",
    announce_date: str = "2025-04-20",
    as_of_date: str = "2025-05-15",
    missing_fields: tuple[str, ...] = ("roe_ttm",),
) -> GateEvidencePacket:
    return GateEvidencePacket(
        symbol="600519.SH",
        as_of_date=as_of_date,
        technical_pre_gate=TechnicalGateSnapshot(
            close=1520.50,
            indicators={"atr14": 24.5, "vr10": 1.35},
        ),
        deterministic_gate_verdict=DeterministicGateVerdict(
            final_action=final_action,
            score=72.0,
            stop_loss_anchor=1460.0,
        ),
        financial_and_factor_pit=FundamentalFactorSnapshot(
            report_period="2025-03-31",
            report_type="Q1",
            announce_date=announce_date,
            is_pit_verified=True,
            valuations={"pe_ttm": 22.4, "pb_mrq": 7.8},
        ),
        missing_fields=missing_fields,
    )


class TestM4QCoreAI(unittest.TestCase):
    def test_hallucination_guard_blocks_hold_buy_table_mismatch_and_pit_leak(self) -> None:
        guard = HallucinationGuard()

        # 1. HOLD blocks ALIGN_BUY
        pkt_hold = _sample_packet(final_action="HOLD")
        res = guard.audit(pkt_hold, "close: 1520.50\n| pe_ttm | 22.4 |", recommended_action="ALIGN_BUY")
        self.assertFalse(res.passed)
        self.assertEqual(res.status, "LINT_BLOCKED")
        self.assertTrue(any("GATE_ACTION_CONFLICT" in v for v in res.violations))

        # 2. Markdown table numeric mismatch & fabricated missing field caught
        pkt_buy = _sample_packet(final_action="BUY")
        bad_report = (
            "Analysis:\n"
            "| Metric | Value |\n"
            "| --- | --- |\n"
            "| pe_ttm | 99.9 |\n"
            "| roe_ttm | 28.5 |\n"
        )
        res2 = guard.audit(pkt_buy, bad_report, recommended_action="BUY")
        self.assertFalse(res2.passed)
        self.assertTrue(any("NUMERIC_MISMATCH_TABLE:pe_ttm" in v for v in res2.violations))
        self.assertTrue(any("MISSING_FIELD_FABRICATED_TABLE:roe_ttm" in v for v in res2.violations))

        # 3. PIT announce_date >= as_of_date caught
        pkt_leak = _sample_packet(final_action="BUY", announce_date="2025-05-15", as_of_date="2025-05-15")
        res3 = guard.audit(pkt_leak, "close: 1520.50", recommended_action="BUY")
        self.assertFalse(res3.passed)
        self.assertTrue(any("PIT_DATE_VIOLATION" in v for v in res3.violations))

        # 4. Clean grounded report passes
        good_report = "close: 1520.50, atr14 = 24.5\n| pe_ttm | 22.4 |\n| pb_mrq | 7.8 |\n"
        res4 = guard.audit(pkt_buy, good_report, recommended_action="BUY")
        self.assertTrue(res4.passed)
        self.assertEqual(res4.status, "PASSED")

    def test_evidence_sha256_cache_and_readonly_tool_harness(self) -> None:
        pkt1 = _sample_packet(final_action="BUY")
        calls = {"n": 0}

        def fake_llm(p: GateEvidencePacket) -> tuple[str, str]:
            calls["n"] += 1
            return "BUY", f"close: {p.technical_pre_gate.close}\n| pe_ttm | 22.4 |"

        with tempfile.TemporaryDirectory() as tmp:
            cache = EvidenceCache(Path(tmp))
            pipe = MultimodalReportPipeline(llm_fn=fake_llm, cache=cache)
            out1 = pipe.generate_one(pkt1)
            out2 = pipe.generate_one(pkt1)
            self.assertTrue(out1.lint_result.passed)
            self.assertFalse(out1.from_cache)
            self.assertTrue(out2.from_cache)
            self.assertEqual(calls["n"], 1)

            # Mutating packet evidence changes SHA256 -> cache miss -> re-runs LLM
            pkt2 = _sample_packet(final_action="BUY", missing_fields=())
            out3 = pipe.generate_one(pkt2)
            self.assertFalse(out3.from_cache)
            self.assertEqual(calls["n"], 2)

        class _StubProvider:
            def get_evidence_packet(self, symbol: str, as_of_date: str) -> GateEvidencePacket:
                return pkt1

        harness = ReadOnlyToolHarness(_StubProvider())
        t1 = harness.qcore_get_price_pit("600519", "2025-05-15")
        t2 = harness.qcore_run_pre_gate("600519.SH", "2025-05-15")
        t3 = harness.qcore_get_factor_profile("600519.SH", "2025-05-15")
        self.assertEqual(t1.evidence_sha256, pkt1.compute_sha256())
        self.assertEqual(t2.payload["final_action"], "BUY")
        self.assertEqual(t3.payload["valuations"]["pe_ttm"], 22.4)


class TestM4QCoreExecution(unittest.TestCase):
    def test_arbitrator_absolute_sell_priority(self) -> None:
        arb = UnifiedSignalArbitrator()
        sig = arb.arbitrate(
            "600519.SH",
            [
                CandidateSignal(source="momentum", action="BUY", confidence=0.95, direction=1, strength=1.0),
                CandidateSignal(source="stop_loss", action="PROTECTIVE_EXIT", confidence=0.30, direction=-1, strength=0.5),
            ],
        )
        self.assertEqual(sig.action, "SELL")
        self.assertIn("ABSOLUTE_SELL_PRIORITY", sig.reason)

    def test_sizer_circuit_break_erc_optimizer_and_dual_compliance(self) -> None:
        sizer = PositionSizer(max_single_weight=0.20, max_drawdown_break=0.10)
        # Circuit break MUST zero out suggested_weight (建议仓位)
        cb = sizer.size_position(
            "688001.SH", nav=1_000_000, price=50.0, win_prob=0.65, payoff_ratio=2.0, current_drawdown=0.12
        )
        self.assertTrue(cb.circuit_broken)
        self.assertEqual(cb.suggested_weight, 0.0)
        self.assertEqual(cb.target_shares, 0)

        # STAR board sizing respects (200, 1) rule
        ok = sizer.size_position(
            "688001.SH", nav=1_000_000, price=50.0, win_prob=0.65, payoff_ratio=2.0, current_drawdown=0.02
        )
        self.assertGreaterEqual(ok.target_shares, 200)

        # PortfolioSizer synchronously scales weights
        scaled = PortfolioSizer(max_total_weight=0.80).scale_weights({"600519.SH": 0.5, "000001.SZ": 0.5})
        self.assertAlmostEqual(sum(scaled.values()), 0.80, places=6)

        # ERC Optimizer with annualized cov * 252 gives higher weight to lower-vol asset
        cov = np.array([[0.0001, 0.0], [0.0, 0.0009]])  # vol 1% vs 3% daily -> ERC weights 0.75 vs 0.25
        w_erc = PortfolioOptimizer(max_weight=0.90).optimize_erc(cov)
        self.assertAlmostEqual(w_erc[0], 0.75, places=3)
        self.assertAlmostEqual(w_erc[1], 0.25, places=3)

        # Dual-profile compliance: per-product PB sum() check & market-neutral net check
        comp_lo = PreTradeComplianceEngine(
            profile=ComplianceProfile.LONG_ONLY_SWING, max_single_weight=0.5, max_product_exposure=0.6
        )
        v_pb = comp_lo.check_portfolio(
            {"600519.SH": 0.4, "000001.SZ": 0.3},
            product_map={"600519.SH": "PB_A", "000001.SZ": "PB_A"},
        )
        self.assertFalse(v_pb.passed)
        self.assertTrue(any("PRODUCT_PB_SUM_BREACH" in x for x in v_pb.violations))

        comp_mn = PreTradeComplianceEngine(profile=ComplianceProfile.MARKET_NEUTRAL_HEDGE, max_single_weight=0.6)
        v_mn = comp_mn.check_portfolio({"600519.SH": 0.5, "IF2506": -0.48})
        self.assertTrue(v_mn.passed)

    def test_cffex_10x_close_today_fee(self) -> None:
        eng = CFFEXFuturesEngine(open_fee_rate=0.000023, close_today_multiplier=10.0)
        f_open = eng.execute("IF2506", FuturesSide.LONG_OPEN, lots=2, price=4000.0)
        f_ct = eng.execute("IF2506", FuturesSide.LONG_CLOSE_TODAY, lots=2, price=4000.0)
        self.assertAlmostEqual(f_ct.fee_cny, f_open.fee_cny * 10.0, places=6)

    def test_watchdog_never_cancels_sell_atomic_allocator_and_clearing_t1(self) -> None:
        wd = ExecutionWatchdog(buy_timeout_seconds=60.0)
        orders = [
            OrderRecord("o1", "600519.SH", "BUY", 100, 1500.0, created_at_epoch=100.0),
            OrderRecord("o2", "600519.SH", "SELL", 100, 1480.0, created_at_epoch=100.0, tag="PROTECTIVE_EXIT"),
        ]
        cancelled = wd.select_orders_to_cancel(orders, now_epoch=500.0)
        self.assertEqual([o.order_id for o in cancelled], ["o1"])

        with tempfile.TemporaryDirectory() as tmp:
            store = OrderStore(Path(tmp) / "orders.json")
            store.upsert(orders[0])
            store.upsert(orders[1])
            self.assertEqual(len(store.list_orders()), 2)

        # Atomic 14:50 multi-symbol allocator: descending score, ADV20 Fail-Closed, atomic cash/slot deduction
        alloc = AtomicTailAllocator(min_adv20_yi=0.5, max_industry_weight=0.35)
        intents = [
            OrderIntent("600519.SH", score=90.0, price=100.0, industry="FOOD", adv20_yi=5.0, target_weight=0.30),
            OrderIntent("000858.SZ", score=85.0, price=100.0, industry="FOOD", adv20_yi=3.0, target_weight=0.30),
            OrderIntent("000001.SZ", score=95.0, price=10.0, industry="BANK", adv20_yi=None, target_weight=0.20),
        ]
        decs, rem_cash, rem_slots = alloc.allocate_batch(intents, nav=100_000.0, available_cash=50_000.0, available_slots=2)
        by_sym = {d.symbol: d for d in decs}
        self.assertEqual(by_sym["000001.SZ"].reason, "FAIL_CLOSED_ADV20")
        self.assertTrue(by_sym["600519.SH"].approved)
        self.assertEqual(by_sym["600519.SH"].shares, 300)
        # FOOD industry cap 0.35 leaves only 0.05 (5000 CNY = 50 shares < 100 min lot) for 000858.SZ
        self.assertFalse(by_sym["000858.SZ"].approved)
        self.assertEqual(rem_cash, 20_000.0)
        self.assertEqual(rem_slots, 1)

        # DailyClearingHouse: T+1 returns DEFERRED_T1, insufficient cash returns REJECTED_INSUFFICIENT_CASH
        ch = DailyClearingHouse(initial_cash=20_000.0, trade_date=date(2025, 5, 15))
        r_poor = ch.submit_buy("600519.SH", shares=100, price=1500.0)
        self.assertEqual(r_poor.status, "REJECTED_INSUFFICIENT_CASH")

        r_buy = ch.submit_buy("000001.SZ", shares=1000, price=10.0)
        self.assertEqual(r_buy.status, "FILLED")

        r_t0_sell = ch.submit_sell("000001.SZ", shares=1000, price=10.5)
        self.assertEqual(r_t0_sell.status, "DEFERRED_T1")
        self.assertEqual(r_t0_sell.deferred_shares, 1000)

        ch.roll_to_next_day(date(2025, 5, 16))
        r_t1_sell = ch.submit_sell("000001.SZ", shares=1000, price=10.5)
        self.assertEqual(r_t1_sell.status, "FILLED")
        self.assertGreater(r_t1_sell.fee_cny, 0.0)


if __name__ == "__main__":
    unittest.main()
