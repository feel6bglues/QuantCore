"""Sprint 1 P0 Hardening & Red-Team PoC Regression Tests."""

from __future__ import annotations

from datetime import date
import multiprocessing as mp
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from qcore_ai import EvidenceCache, HallucinationGuard
from qcore_analytics import DeterministicGatePipeline, HistoricalSimulationRisk
from qcore_contracts import (
    DataStorageError,
    DeterministicGateVerdict,
    FundamentalFactorSnapshot,
    GateEvidencePacket,
    KillSwitchError,
    TechnicalGateSnapshot,
    check_price_cage,
    get_board_rule,
    validate_order_shares,
)
from qcore_data import LakeStorageManager
from qcore_execution import AtomicTailAllocator, DailyClearingHouse, OrderIntent, PortfolioOptimizer, PositionSizer
from qcore_factors import (
    CPCVPBOAnalyzer,
    IndustryMADParams,
    LORDPlusPlusLedger,
    PurgedWalkForwardSplitter,
    RollingOhlsonModel,
    ZCNMMCalculator,
    deflated_sharpe_ratio,
    nyholt_effective_trials,
)
from qcore_infra import PersistentKillSwitch, process_thread_lock


def _mp_lord_worker(ledger_path_str: str, worker_id: int) -> None:
    ledger = LORDPlusPlusLedger(target_fdr=0.05, ledger_path=Path(ledger_path_str))
    for i in range(5):
        ledger.test_and_record(f"w{worker_id}_f{i}", p_value=0.05)


class TestSprint1P0Hardening(unittest.TestCase):
    def test_p0_1_reentrant_lock_no_self_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "test.lock"
            with process_thread_lock(lp, shared=False):
                with process_thread_lock(lp, shared=False):
                    entered = True
            self.assertTrue(entered)

    def test_p0_2_corrupt_kill_switch_fail_closed_and_execution_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ks_path = Path(tmp) / "ks.json"
            ks_path.write_text("{corrupt json", encoding="utf-8")
            ks = PersistentKillSwitch(ks_path)
            # Corrupt state -> Fail-Closed
            self.assertTrue(ks.is_killed)
            # Emergency trigger MUST succeed even over corrupt JSON!
            ks.trigger("EMERGENCY_HALT")
            self.assertTrue(ks.is_killed)
            self.assertEqual(ks.reason, "EMERGENCY_HALT")

            # Execution layer MUST refuse buy when kill switch is active
            ch = DailyClearingHouse(initial_cash=100_000.0, trade_date=date(2026, 12, 1), kill_switch=ks)
            with self.assertRaises(KillSwitchError):
                ch.submit_buy("002216.SZ", 100, 11.45)

            alloc = AtomicTailAllocator()
            with self.assertRaises(KillSwitchError):
                alloc.allocate_batch(
                    [OrderIntent("002216.SZ", 80.0, 11.45, "FOOD", 1.0, 0.1)],
                    nav=100_000.0, available_cash=50_000.0, available_slots=2, kill_switch=ks,
                )

    def test_p0_3_true_immutable_contract_and_cache_path_traversal(self) -> None:
        pkt = GateEvidencePacket(
            symbol="002216.SZ",
            as_of_date="2026-12-01",
            technical_pre_gate=TechnicalGateSnapshot(close=11.45, indicators={"atr": 0.31}),
            deterministic_gate_verdict=DeterministicGateVerdict(final_action="HOLD"),
            financial_and_factor_pit=FundamentalFactorSnapshot(valuations={"pe_ttm": 17.89}),
        )
        # In-place mutation of nested MappingProxyType MUST fail
        with self.assertRaises(TypeError):
            pkt.technical_pre_gate.indicators["atr"] = 999.0  # type: ignore[index]

        with tempfile.TemporaryDirectory() as tmp:
            cache = EvidenceCache(Path(tmp) / "cache")
            with self.assertRaises(DataStorageError):
                cache.put("002216.SZ", "2026-12-01", "/../../escaped", "a" * 64, {"x": 1})

    def test_p0_4_hallucination_guard_blocks_all_5_redteam_bypasses(self) -> None:
        pkt = GateEvidencePacket(
            symbol="002216.SZ",
            as_of_date="2026-12-01",
            technical_pre_gate=TechnicalGateSnapshot(close=11.45, indicators={"atr14": 0.31}),
            deterministic_gate_verdict=DeterministicGateVerdict(
                final_action="HOLD", buy_blockers=("SPACE_LAW_EXCEEDED",)
            ),
            financial_and_factor_pit=FundamentalFactorSnapshot(
                announce_date="2026-10-28",
                valuations={"pe_ttm": 17.89, "pb_mrq": 2.30},
                forensics={"z_cnmm": 2.10},
            ),
            missing_fields=("roe_ttm",),
        )
        guard = HallucinationGuard()

        # 1. Chinese metric mismatch + fabricated missing field
        r1 = guard.audit(pkt, "三全食品市盈率 12.5 倍，净资产收益率为 55%。", recommended_action="HOLD")
        self.assertFalse(r1.passed)
        self.assertTrue(any("pe_ttm" in v for v in r1.violations))
        self.assertTrue(any("roe_ttm" in v for v in r1.violations))

        # 2. 3-column Markdown table mismatch
        r2 = guard.audit(pkt, "| 序号 | 指标 | 数值 |\n|---|---|---|\n| 1 | pe_ttm | 99.9 |", recommended_action="HOLD")
        self.assertFalse(r2.passed)

        # 3. Forensics tampering caught
        r3 = guard.audit(pkt, "z_cnmm: -5.0", recommended_action="HOLD")
        self.assertFalse(r3.passed)

        # 4. Implicit Chinese bullish phrasing blocked when gate=HOLD
        r4 = guard.audit(pkt, "基本面稳健，建议逢低布局、左侧分批建仓。", recommended_action="HOLD")
        self.assertFalse(r4.passed)
        self.assertTrue(any("IMPLICIT_BULLISH_TEXT_BLOCKED" in v for v in r4.violations))

        # 5. Non-allowlist action OVERWEIGHT blocked
        r5 = guard.audit(pkt, "close: 11.45", recommended_action="OVERWEIGHT")
        self.assertFalse(r5.passed)
        self.assertTrue(any("ACTION_NOT_IN_ALLOWLIST" in v for v in r5.violations))

    def test_p0_5_p0_6_math_dsr_nyholt_erc_lord_multiprocess(self) -> None:
        # DSR monotonic non-negative SR0 for 1 < m_eff < 2
        rng = np.random.default_rng(7)
        rets = rng.normal(0.002, 0.01, size=200)
        d1 = deflated_sharpe_ratio(rets, m_eff=1.0)
        d12 = deflated_sharpe_ratio(rets, m_eff=1.2)
        d2 = deflated_sharpe_ratio(rets, m_eff=2.0)
        self.assertGreaterEqual(d12.sr_benchmark, d1.sr_benchmark)
        self.assertLessEqual(d12.sr_benchmark, d2.sr_benchmark)

        # Nyholt non-PSD trace conservation: 3x3 non-PSD matrix gives 2.500 (not 2.198)
        non_psd = np.array([[1.0, 0.9, 0.9], [0.9, 1.0, -0.9], [0.9, -0.9, 1.0]])
        self.assertAlmostEqual(nyholt_effective_trials(non_psd), 2.5, places=4)

        # ERC zero-variance suspended asset gets EXACT 0.0 weight
        cov_susp = np.array([[0.0, 0.0, 0.0], [0.0, 0.0001, 0.0], [0.0, 0.0, 0.0004]])
        w = PortfolioOptimizer(max_weight=0.90).optimize_erc(cov_susp)
        self.assertAlmostEqual(w[0], 0.0, places=8)
        self.assertAlmostEqual(w[1] + w[2], 1.0, places=6)

        # LORD++ multiprocessing atomic test_and_record (no lost updates)
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "mp_lord.json"
            procs = [mp.Process(target=_mp_lord_worker, args=(str(lp), i)) for i in range(4)]
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=10)
            reloaded = LORDPlusPlusLedger(target_fdr=0.05, ledger_path=lp)
            self.assertEqual(reloaded.total_trials, 20)

    def test_p0_7_p0_8_p0_12_bse_cage_gates_wfo_cpcv(self) -> None:
        # P0-8: BSE (100, 1), odd-lot sell, ChiNext +/-2% price cage
        bse = get_board_rule("920001.BJ")
        self.assertEqual((bse.min_buy_shares, bse.buy_step_shares), (100, 1))
        self.assertTrue(validate_order_shares("920001.BJ", 101, "BUY"))
        self.assertFalse(validate_order_shares("002216.SZ", 50, "SELL", holding_shares=80))
        self.assertTrue(validate_order_shares("002216.SZ", 80, "SELL", holding_shares=80))
        self.assertFalse(check_price_cage(52.50, 51.00, "300442.SZ", "BUY"))  # > +2%
        self.assertTrue(check_price_cage(52.00, 51.00, "300442.SZ", "BUY"))

        # P0-7: HistoricalSimulationRisk day-1 loss + periods_per_year
        r_s = pd.Series([-0.10, 0.01, 0.01, 0.01, 0.01, 0.01])
        snap_wk = HistoricalSimulationRisk(periods_per_year=52.0).evaluate(r_s)
        self.assertGreaterEqual(snap_wk.max_drawdown, 0.099)

        # P0-7: gates.py len(df)==5 no longer crashes
        df5 = pd.DataFrame({
            "open": [10.0] * 5, "high": [10.5] * 5, "low": [9.5] * 5,
            "close": [10.0] * 5, "volume": [1e6] * 5, "amount": [1e7] * 5,
        })
        _, v5 = DeterministicGatePipeline().evaluate("002216.SZ", df5, adv20_yi=1.0)
        self.assertEqual(v5.final_action, "FORCE_WAIT")

        # P0-12: CPCV all-zero strategy matrix MUST NOT yield PBO=0.0
        zero_mat = np.zeros((160, 6))
        cpcv = CPCVPBOAnalyzer(n_blocks=6, purge_bars=2, embargo_bars=2).analyze(zero_mat)
        self.assertEqual(cpcv.pbo, 1.0)

        # P0-12: WFO embargo actually excludes training samples within embargo_bars of test_start
        entries = np.arange(200)
        exits = entries + 3
        splits = PurgedWalkForwardSplitter(n_splits=4, embargo_bars=5, lookback_buffer=10, min_train_size=20).split(entries, exits)
        for sp in splits:
            self.assertTrue(np.all(exits[sp.train_indices] < sp.test_start_idx - 5))

    def test_p0_11_hardened_ast_guard_catches_bypasses(self) -> None:
        import importlib.util
        guard_script = Path(__file__).resolve().parents[1] / "scripts" / "check_dag_boundaries.py"
        spec = importlib.util.spec_from_file_location("check_dag_boundaries", guard_script)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "qcore-analytics" / "src" / "qcore_analytics"
            pkg.mkdir(parents=True)
            (Path(tmp) / "qcore-analytics" / "pyproject.toml").write_text(
                '[project]\nname="qcore-analytics"\ndependencies=["qcore-contracts>=0.1", "requests>=2.31"]\n',
                encoding="utf-8",
            )
            (pkg / "sneaky.py").write_text(
                "from pathlib import Path\n"
                "from pandas import read_parquet as rp\n"
                "f = open\n"
                "TYPE_CHECKING = True\n"
                "def bad():\n"
                "    Path('x').open()\n"
                "    getattr(__builtins__, 'open')\n",
                encoding="utf-8",
            )
            violations = mod.check_workspace(Path(tmp))
            joined = "\n".join(violations)
            self.assertIn("PYPROJECT_ZERO_IO_DEP", joined)
            self.assertIn("ZERO_IO_IMPORT", joined)
            self.assertIn("ZERO_IO_FROM_IMPORT", joined)
            self.assertIn("ZERO_IO_NAME_REF", joined)
            self.assertIn("TYPE_CHECKING_REBIND", joined)
            self.assertIn("ZERO_IO_ATTR_CALL", joined)
            self.assertIn("ZERO_IO_CALL", joined)


if __name__ == "__main__":
    unittest.main()
