"""Comprehensive M1 verification suite (qcore-contracts + qcore-infra + qcore-data + 3-layer AST guard)."""

from __future__ import annotations

import concurrent.futures
import datetime
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

M1_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(M1_ROOT / "packages" / "qcore-contracts" / "src"))
sys.path.insert(0, str(M1_ROOT / "packages" / "qcore-infra" / "src"))
sys.path.insert(0, str(M1_ROOT / "packages" / "qcore-data" / "src"))
sys.path.insert(0, str(M1_ROOT / "scripts"))

import check_dag_boundaries  # noqa: E402
from qcore_contracts import (  # noqa: E402
    BoardType,
    DataContractError,
    DataStorageError,
    DeterministicGateVerdict,
    FundamentalFactorSnapshot,
    GateEvidencePacket,
    GbbqBaselineMissingError,
    KillSwitchError,
    MarketDataProvider,
    TechnicalGateSnapshot,
    TradingSignal,
    calculate_trade_fees,
    check_limit_status,
    detect_board_type,
    get_board_rule,
    is_index_symbol,
    round_buy_shares,
    to_canonical_symbol,
    to_tdx_prefix,
    validate_order_shares,
)
from qcore_data import (  # noqa: E402
    CorporateActionAdjuster,
    DataCleaner,
    DataValidator,
    LakeStorageManager,
)
from qcore_infra import (  # noqa: E402
    PersistentKillSwitch,
    handle_errors,
    update_json_atomic,
)


class TestM1ContractsAndRules(unittest.TestCase):
    def test_symbol_normalization_and_bse_920(self) -> None:
        self.assertEqual(to_canonical_symbol("920001"), "920001.BJ")
        self.assertEqual(to_canonical_symbol("bj920001"), "920001.BJ")
        self.assertEqual(to_tdx_prefix("920001.BJ"), ("bj920001", "920001"))
        self.assertEqual(detect_board_type("920001"), BoardType.BSE)
        self.assertEqual(detect_board_type("302001"), BoardType.GEM)
        self.assertEqual(to_canonical_symbol("000001"), "000001.SZ")
        self.assertFalse(is_index_symbol("000001.SZ"))
        self.assertTrue(is_index_symbol("000001.SH"))

    def test_board_first_then_st_and_star_200_plus_1(self) -> None:
        # ChiNext & STAR ST stay +-20%, NOT +-5%!
        self.assertEqual(get_board_rule("300001.SZ", name="*ST创业").limit_pct, 0.20)
        self.assertEqual(get_board_rule("688001.SH", name="ST科创").limit_pct, 0.20)
        self.assertEqual(get_board_rule("600001.SH", name="ST主板").limit_pct, 0.05)

        # STAR buy: >=200 + 1-share increment; odd-lot sell allowed
        self.assertFalse(validate_order_shares("688981.SH", 100, "BUY"))
        self.assertTrue(validate_order_shares("688981.SH", 200, "BUY"))
        self.assertTrue(validate_order_shares("688981.SH", 201, "BUY"))
        self.assertTrue(validate_order_shares("688981.SH", 37, "SELL"))
        self.assertEqual(round_buy_shares("688981.SH", 253), 253)
        self.assertEqual(round_buy_shares("600519.SH", 253), 200)

    def test_exact_fen_limit_rounding_and_ipo_unlimited(self) -> None:
        # 10.04 * 1.10 = 11.044 -> 11.04; 10.05 * 1.10 = 11.055 -> 11.06
        st1 = check_limit_status(11.04, 10.04, "600519.SH")
        self.assertEqual(st1.limit_up_price, 11.04)
        self.assertTrue(st1.is_limit_up)
        st2 = check_limit_status(11.05, 10.05, "600519.SH")
        self.assertEqual(st2.limit_up_price, 11.06)
        self.assertFalse(st2.is_limit_up)
        # Registration IPO day 3 has no limit
        st_ipo = check_limit_status(25.0, 10.0, "600519.SH", trading_days_listed=3)
        self.assertFalse(st_ipo.is_limit_up)
        self.assertIsNone(st_ipo.limit_up_price)

    def test_fees_and_signal_roundtrip_and_packet_nan_rejection(self) -> None:
        buy_fee = calculate_trade_fees(10000.0, "BUY", datetime.date(2026, 11, 30))
        sell_fee = calculate_trade_fees(10000.0, "SELL", datetime.date(2026, 11, 30))
        self.assertEqual(buy_fee.stamp_duty, 0.0)
        self.assertEqual(buy_fee.commission, 5.0)
        self.assertAlmostEqual(sell_fee.stamp_duty, 5.0)

        sig = TradingSignal(action="BUY", source="fsm", shares=200, symbol="600519.SH", price=1500.0)
        self.assertEqual(TradingSignal.from_dict(sig.to_dict()).source, "fsm")

        pkt_bad = GateEvidencePacket(
            symbol="600519.SH",
            as_of_date="2026-11-30",
            technical_pre_gate=TechnicalGateSnapshot(close=float("nan")),
            deterministic_gate_verdict=DeterministicGateVerdict(final_action="HOLD"),
            financial_and_factor_pit=FundamentalFactorSnapshot(),
        )
        with self.assertRaises(ValueError):
            pkt_bad.compute_sha256()

    def test_runtime_checkable_protocol(self) -> None:
        class DummyProvider:
            def get_price(self, symbol, adjust="qfq", start_date=None, end_date=None):
                return None

            def get_minute(self, symbol, freq=5):
                return None

            def fetch_realtime_quotes(self, symbols):
                return {}

        self.assertTrue(isinstance(DummyProvider(), MarketDataProvider))


class TestM1InfraConcurrency(unittest.TestCase):
    def test_handle_errors_forbids_mutable_default(self) -> None:
        with self.assertRaises(TypeError):
            handle_errors(ValueError, default_return=pd.DataFrame())

        @handle_errors(ValueError, default_factory=pd.DataFrame)
        def broken() -> pd.DataFrame:
            raise ValueError("boom")

        df1 = broken()
        df1["x"] = [1]
        df2 = broken()
        self.assertTrue(df2.empty)

    def test_update_json_atomic_multithreaded_no_lost_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "orders.json"

            def worker(idx: int) -> None:
                update_json_atomic(p, lambda d: {**d, f"k{idx}": idx}, default_factory=dict)

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(worker, range(32)))

            import json
            final = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(len(final), 32)

    def test_persistent_kill_switch_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ks = PersistentKillSwitch(Path(tmp) / "ks.json")
            self.assertFalse(ks.is_killed)
            ks.trigger("manual halt")
            ks2 = PersistentKillSwitch(Path(tmp) / "ks.json")
            self.assertTrue(ks2.is_killed)
            with self.assertRaises(KillSwitchError):
                ks2.assert_not_killed()
            ks2.reset()
            self.assertFalse(ks2.is_killed)


class TestM1DataLayer(unittest.TestCase):
    def test_cleaner_and_validator_adj_factor(self) -> None:
        cleaner = DataCleaner()
        validator = DataValidator()
        with self.assertRaises(DataContractError):
            cleaner.clean(pd.DataFrame({"date": ["2026-11-30"], "close": [10.0], "volume": [100]}))

        raw = pd.DataFrame({
            "date": ["2026-11-28", "2026-11-30"],
            "symbol": ["600519.SH", "600519.SH"],
            "open": [10.0, 11.0],
            "high": [9.5, 11.5],   # intentionally below open to test repair
            "low": [9.0, 10.5],
            "close": [10.2, 11.2],
            "volume": [1000.0, 1200.0],
            "amount": [10100.0, 13440.0],
        })
        cleaned = cleaner.clean(raw)
        self.assertEqual(cleaned.attrs["cleaner_repaired"]["high"], 1)
        self.assertTrue(validator.validate(cleaned, require_adjusted=False))
        self.assertFalse(validator.validate(cleaned, require_adjusted=True))

    def test_dual_key_adjuster_and_adj_volume(self) -> None:
        with self.assertRaises(GbbqBaselineMissingError):
            CorporateActionAdjuster(pd.DataFrame())

        # 10-for-10 stock split on day 2 (split=1.0): price halves 20 -> 10, volume doubles 1000 -> 2000
        gbbq = pd.DataFrame({"symbol": ["600519.SH"], "date": ["2026-11-30"], "cash": [0.0], "split": [1.0]})
        df = pd.DataFrame({
            "date": ["2026-11-28", "2026-11-30"],
            "symbol": ["600519.SH", "600519.SH"],
            "open": [20.0, 10.0],
            "high": [20.0, 10.0],
            "low": [20.0, 10.0],
            "close": [20.0, 10.0],
            "volume": [1000.0, 2000.0],
            "amount": [20000.0, 20000.0],
        })
        adj = CorporateActionAdjuster(gbbq).adjust(df, "sh600519", adjust_type="qfq")
        self.assertAlmostEqual(adj["close"].iloc[0], 10.0)
        self.assertAlmostEqual(adj["close"].iloc[1], 10.0)
        # adj_volume equalizes pre-split volume to post-split shares (2000 vs 2000 -> VR=1.0!)
        self.assertAlmostEqual(adj["adj_volume"].iloc[0], 2000.0)
        self.assertAlmostEqual(adj["adj_volume"].iloc[1], 2000.0)
        self.assertTrue(DataValidator().validate(adj, require_adjusted=True))

    def test_storage_manager_atomic_and_path_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = LakeStorageManager(tmp)
            df = pd.DataFrame({"date": ["2026-11-30"], "close": [10.0]})
            written = mgr.write_daily("920001", df)
            self.assertEqual(written.name, "920001.BJ.parquet")
            loaded = mgr.read_daily("bj920001")
            self.assertEqual(len(loaded), 1)
            with self.assertRaises(DataStorageError):
                mgr.delete_file(Path(tmp).parent / "outside.txt")


class TestM1ThreeLayerASTGuard(unittest.TestCase):
    def test_m1_workspace_passes_3_layer_guard(self) -> None:
        violations = check_dag_boundaries.check_workspace(M1_ROOT / "packages")
        self.assertEqual(violations, [])

    def test_blocks_analytics_to_infra_and_open_call_and_pyproject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "qcore-analytics"
            mod = pkg / "src" / "qcore_analytics"
            mod.mkdir(parents=True)
            (pkg / "pyproject.toml").write_text(
                '[project]\nname = "qcore-analytics"\ndependencies = ["qcore-infra>=0.1.0"]\n',
                encoding="utf-8",
            )
            (mod / "bad.py").write_text(
                "import qcore_infra\ndef f():\n    return open('x')\n",
                encoding="utf-8",
            )
            violations = check_dag_boundaries.check_workspace(Path(tmp))
            joined = "\n".join(violations)
            self.assertIn("PYPROJECT_DAG_VIOLATION", joined)
            self.assertIn("DAG_VIOLATION", joined)
            self.assertIn("ZERO_IO_CALL", joined)


if __name__ == "__main__":
    unittest.main()
