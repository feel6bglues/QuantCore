"""Comprehensive tests closing qcore-data coverage & integration gaps (MarketLakeReader, adapters, storage, xdxr, sentinel)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

from qcore_contracts import DataContractError, DataStorageError
from qcore_data import (
    AkShareLiveAdapter,
    DataCleaner,
    DataValidator,
    DualSourceMarketAdapter,
    HAConnectionPool,
    HotLakeManager,
    LakeStorageManager,
    MarketLakeReader,
    ProcessUniversePool,
    ServerNode,
    TdxDataFastAdapter,
    TdxTcpAdapter,
    UniQuantImporter,
    UniverseTdxPool,
    load_trade_calendar,
)
from qcore_data.tdxdata_adapter import (
    fast_recv_tdx_frame,
    parse_index_bar_tail,
    parse_index_bars_response,
    patch_tdx_client,
)


class TestQcoreDataCompletion(unittest.TestCase):
    def test_market_lake_reader_and_per_10_shares_gbbq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lake = Path(tmp)
            df_sh = pd.DataFrame(
                [
                    {"date": pd.Timestamp("2026-06-25"), "open": 20.0, "high": 20.5, "low": 19.8, "close": 20.0, "volume": 10000.0, "amount": 200000.0, "symbol": "600519.SH"},
                    {"date": pd.Timestamp("2026-06-26"), "open": 19.5, "high": 20.0, "low": 19.4, "close": 19.5, "volume": 10000.0, "amount": 195000.0, "symbol": "600519.SH"},
                ]
            )
            df_del = pd.DataFrame(
                [{"date": pd.Timestamp("2025-04-01"), "open": 5.0, "high": 5.2, "low": 4.9, "close": 5.1, "volume": 5000.0, "amount": 25500.0, "symbol": "000004.SZ"}]
            )
            df_idx = pd.DataFrame(
                [{"date": pd.Timestamp("2026-06-26"), "open": 3000.0, "high": 3020.0, "low": 2990.0, "close": 3010.0, "volume": 1.0e8, "amount": 1.0e11, "symbol": "000001.SH"}]
            )
            df_sh.to_parquet(lake / "tier2_smallmain.parquet", index=False)
            df_del.to_parquet(lake / "delisted.parquet", index=False)
            df_idx.to_parquet(lake / "indices.parquet", index=False)

            raw_gbbq = pd.DataFrame(
                [{"code": "600519", "market": 1, "date": 20260626, "category": 1, "cash_div": 5.0, "split_ratio": 0.0, "rights_ratio": 0.0, "rights_price": 0.0}]
            )
            norm = UniQuantImporter.normalize_gbbq(raw_gbbq, require_category_1=True, per_10_shares=True)
            self.assertAlmostEqual(float(norm["cash"].iloc[0]), 0.5)
            norm["date"] = pd.to_datetime(norm["date"])
            norm.to_parquet(lake / "gbbq.parquet", index=False)

            reader = MarketLakeReader(lake)
            self.assertEqual(reader.list_available_symbols(include_delisted=False), ["600519.SH"])
            self.assertEqual(reader.list_available_symbols(include_delisted=True), ["000004.SZ", "600519.SH"])

            qfq = reader.load_bars(["600519.SH"], adjust="qfq")
            self.assertAlmostEqual(float(qfq["close"].iloc[0]), 19.5)  # 20.0 * (19.5 / 20.0)
            panel = reader.load_close_panel(include_delisted=True, adjust="qfq")
            self.assertEqual(set(panel.columns), {"000004.SZ", "600519.SH"})
            idx_out = reader.load_index_bars(["000001.SH"])
            self.assertEqual(len(idx_out), 1)

            # Missing GBBQ fails closed
            (lake / "gbbq.parquet").unlink()
            with self.assertRaises(DataStorageError):
                reader.load_gbbq()

            # Per-symbol storage fallback when consolidated tier files are absent
            (lake / "tier2_smallmain.parquet").unlink()
            (lake / "delisted.parquet").unlink()
            LakeStorageManager(lake).write_daily("300750.SZ", df_sh.assign(symbol="300750.SZ"))
            fb = reader.load_bars(["300750.SZ"], start_date=date(2026, 6, 26), end_date=date(2026, 6, 26))
            self.assertEqual(len(fb), 1)
            self.assertTrue(reader.load_bars(["999999.SH"]).empty)

    def test_hot_lake_vectorized_updates_and_ex_div_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hot = HotLakeManager(tmp, rolling_days=2)
            f1 = pd.DataFrame(
                [
                    {"date": pd.Timestamp("2026-11-25"), "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1000.0, "amount": 10000.0, "symbol": "600519.SH"},
                    {"date": pd.Timestamp("2026-11-26"), "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1000.0, "amount": 10000.0, "symbol": "600519.SH"},
                ]
            )
            hot.update_hot_lake({"600519.SH": f1})
            f2 = pd.DataFrame(
                [{"date": pd.Timestamp("2026-11-27"), "open": 9.0, "high": 9.1, "low": 8.9, "close": 9.0, "volume": 1000.0, "amount": 9000.0, "symbol": "600519.SH"}]
            )
            hot.update_hot_lake({"600519.SH": f2})
            loaded = hot.load_hot_lake(["600519.SH"])
            self.assertEqual(len(loaded), 2)

            # Unregistered ex-div drop (last_close 8.1 < prev 9.0 * 0.995 without gbbq row)
            quotes = {
                "600519.SH": {"price": 8.3, "last_close": 8.1, "open": 8.1, "high": 8.4, "low": 8.0, "volume_shares": 5000.0, "amount": 45000.0, "is_suspended": False}
            }
            merged, suspended = hot.merge_live_quotes(quotes, trade_date=date(2026, 11, 28))
            self.assertEqual(suspended, set())
            self.assertIn("600519.SH", hot.last_unregistered_ex_div_alerts)
            self.assertAlmostEqual(hot.last_unregistered_ex_div_alerts["600519.SH"]["implied_k"], 0.9)

            # Registered in gbbq -> no alert
            gbbq_df = pd.DataFrame([{"symbol": "600519.SH", "date": date(2026, 11, 28), "cash": 1.0, "split": 0.0, "rights": 0.0, "r_price": 0.0}])
            hot.merge_live_quotes(quotes, trade_date=date(2026, 11, 28), gbbq_df=gbbq_df)
            self.assertEqual(hot.last_unregistered_ex_div_alerts, {})

    def test_adapters_storage_cleaner_and_validator_edge_branches(self) -> None:
        # Cleaner edge cases
        cleaner = DataCleaner()
        self.assertTrue(cleaner.clean(pd.DataFrame()).empty)
        with self.assertRaises(DataContractError):
            cleaner.clean(pd.DataFrame([{"close": 1.0, "amount": 1.0, "volume": 1.0}]))
        with self.assertRaises(DataContractError):
            cleaner.clean(pd.DataFrame([{"date": "2026-01-01", "close": 1.0, "volume": 1.0}]))
        with self.assertRaises(DataContractError):
            cleaner.clean(pd.DataFrame([{"date": "2026-01-01", "close": 1.0, "amount": 1.0, "vol": 1.0}]))
        with self.assertRaises(DataContractError):
            cleaner.clean(pd.DataFrame([{"date": "2026-01-01", "close": 1.0, "amount": 1.0}]))

        # Validator edge cases
        val = DataValidator()
        self.assertFalse(val.validate(pd.DataFrame()))
        base = pd.DataFrame([{"date": "2026-01-01", "symbol": "600519.SH", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 100.0, "amount": 1000.0}])
        self.assertFalse(val.validate(base.drop(columns=["amount"])))
        self.assertFalse(val.validate(base.assign(close=float("nan"))))
        self.assertFalse(val.validate(base.assign(high=9.0, low=9.5)))
        self.assertFalse(val.validate(base.assign(high=10.1)))
        self.assertFalse(val.validate(base.assign(low=10.1)))
        self.assertFalse(val.validate(base.assign(volume=-1.0)))
        self.assertFalse(val.validate(base, require_adjusted=True))
        self.assertFalse(val.validate(base.assign(adj_factor=0.0), require_adjusted=True))

        # Storage manager edge cases
        with tempfile.TemporaryDirectory() as tmp:
            sm = LakeStorageManager(tmp)
            with self.assertRaises(DataStorageError):
                sm.write_daily("600519.SH", pd.DataFrame())
            with self.assertRaises(DataStorageError):
                sm.delete_file(Path("/etc/passwd"))
            with self.assertRaises(DataStorageError):
                sm.delete_file(sm.daily_dir / "foo.lock")
            self.assertFalse(sm.delete_file(sm.daily_dir / "missing.parquet"))
            p = sm.write_daily("600519.SH", base)
            self.assertTrue(sm.delete_file(p))
            p.write_bytes(b"corrupt")
            with self.assertRaises(DataStorageError):
                sm.read_daily("600519.SH")

        # AkShareLiveAdapter & TdxTcpAdapter mocked
        fake_ak = types.ModuleType("akshare")
        fake_ak.stock_zh_a_hist_tx = MagicMock(
            return_value=pd.DataFrame([{"date": "2026-11-27", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "volume": 1000.0, "amount": 10200.0}])
        )
        with patch.dict(sys.modules, {"akshare": fake_ak}):
            df_ak = AkShareLiveAdapter().fetch_daily_raw("600519.SH", date(2026, 11, 1), date(2026, 12, 1))
            self.assertEqual(len(df_ak), 1)
            fake_ak.stock_zh_a_hist_tx.return_value = pd.DataFrame()
            self.assertTrue(AkShareLiveAdapter().fetch_daily_raw("600519.SH", date(2026, 11, 1), date(2026, 12, 1)).empty)

        fake_pytdx_hq = types.ModuleType("pytdx.hq")
        fake_api = MagicMock()
        fake_api.connect.return_value = True
        fake_api.get_security_bars.return_value = [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 10, "amount": 10200.0}]
        fake_pytdx_hq.TdxHq_API = MagicMock(return_value=fake_api)
        fake_pytdx_cfg = types.ModuleType("pytdx.config.hosts")
        fake_pytdx_cfg.hq_hosts = [("H", "127.0.0.1", 7709)]
        with patch.dict(sys.modules, {"pytdx": types.ModuleType("pytdx"), "pytdx.hq": fake_pytdx_hq, "pytdx.config": types.ModuleType("pytdx.config"), "pytdx.config.hosts": fake_pytdx_cfg}):
            df_tdx = TdxTcpAdapter(max_hosts=1).fetch_daily_raw("600519.SH", date(2026, 11, 1), date(2026, 12, 1))
            self.assertAlmostEqual(float(df_tdx["volume"].iloc[0]), 1000.0)
            fake_api.connect.return_value = False
            with self.assertRaises(ConnectionError):
                TdxTcpAdapter(max_hosts=1).fetch_daily_raw("600519.SH", date(2026, 11, 1), date(2026, 12, 1))

        dual = DualSourceMarketAdapter.build_default_failover()
        self.assertIsNotNone(dual)

    def test_tdxdata_probe_xdxr_index_minute_and_trade_calendar(self) -> None:
        # fast_recv EOF & parse_index_bar_tail short guard
        eof_sock = MagicMock()
        eof_sock.recv.return_value = b""
        with self.assertRaises(ConnectionError):
            fast_recv_tdx_frame(eof_sock)
        with self.assertRaises(ValueError):
            parse_index_bar_tail(b"\x01")
        self.assertEqual(parse_index_bars_response(b"", 9), [])

        # Minute category index bar parse
        zipday = ((2026 - 2004) << 11) | (11 * 100 + 27)
        tminutes = 15 * 60
        m_body = struct.pack("<H", 1) + struct.pack("<HH", zipday, tminutes) + bytes([10, 1, 2, 0]) + struct.pack("<ffHH", 100.0, 200.0, 10, 5)
        m_bars = parse_index_bars_response(m_body, 0)
        self.assertEqual(m_bars[0]["datetime"], "2026-11-27 15:00")

        # patch_tdx_client + probe_all(verify_tdx=True) mocked sockets (2 recv calls per frame)
        good_hdr = bytes(12) + struct.pack("<HH", 4, 4)
        mock_sock = MagicMock()
        mock_sock.recv.side_effect = [good_hdr, b"ABCD"] * 3
        with patch("qcore_data.tdxdata_adapter.socket.create_connection", return_value=mock_sock):
            pool = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709)])
            probed = pool.probe_all(max_workers=1, verify_tdx=True)
            self.assertEqual(probed[0].failures, 0)

        cli = patch_tdx_client(MagicMock(host="10.0.0.1", port=7709))
        self.assertTrue(callable(cli.connect))
        self.assertTrue(callable(cli._req))

        # Index daily fetch + all-nodes-fail error + xdxr pool + 1-node fetch_universe_table fallback
        class _XdxrAndIndexClient:
            def __init__(self, host, port, timeout):
                self.sock = MagicMock()
                self.sock.getsockopt.return_value = 0

            def connect(self):
                return True

            def _req(self, payload, secs=3.0):
                # 16B header + 11B xdxr body with count=1 + 29B record
                rec = struct.pack("<B6sBIB", 1, b"600519", 0, 20260626, 1) + struct.pack("<ffff", 280.0, 0.0, 0.0, 0.0)
                return bytes(16) + bytes(9) + struct.pack("<H", 1) + rec

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                return [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 100, "amount": 100000.0}]

            def close(self):
                pass

        pool1 = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0)])
        adp1 = TdxDataFastAdapter(pool=pool1, client_factory=_XdxrAndIndexClient)
        xdxr_df = UniverseTdxPool(adp1, max_workers=1).fetch_universe_xdxr(["600519.SH"])
        self.assertEqual(len(xdxr_df), 1)
        self.assertAlmostEqual(float(xdxr_df["cash_div"].iloc[0]), 280.0)

        tbl_df, failed = ProcessUniversePool(adp1, max_workers=1).fetch_universe_table(["600519.SH"], date(2026, 11, 1), date(2026, 12, 1))
        self.assertEqual(len(tbl_df), 1)
        self.assertEqual(failed, [])

        # trade_calendar save_csv + offline CSV reload
        fake_ak = types.ModuleType("akshare")
        fake_ak.calendar_trade_date_hist_sina = MagicMock(return_value=pd.DataFrame({"trade_date": ["2026-11-26", "2026-11-27"]}))
        with tempfile.TemporaryDirectory() as tmp:
            cal_csv = Path(tmp) / "trade_calendar.csv"
            with patch.dict(sys.modules, {"akshare": fake_ak}):
                cal1 = load_trade_calendar(save_csv=cal_csv, prefer_network=True)
            self.assertTrue(cal_csv.exists())
            cal2 = load_trade_calendar(csv_path=cal_csv, prefer_network=False)
            self.assertTrue(cal1.is_trading_day(date(2026, 11, 27)))
            self.assertTrue(cal2.is_trading_day(date(2026, 11, 27)))


if __name__ == "__main__":
    unittest.main()
