import struct
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from qcore_ai.harness_bridge import EvidenceCache, ReadOnlyToolHarness
from qcore_ai.visual_renderer import MultimodalChartRenderer
from qcore_contracts import DeterministicGateVerdict, FundamentalFactorSnapshot, GateEvidencePacket, TechnicalGateSnapshot
from qcore_data.adapters import DualSourceMarketAdapter
from qcore_data.tdxdata_adapter import (
    HAConnectionPool,
    ServerNode,
    TdxDataFastAdapter,
    assemble_reverse_pages,
    fast_recv_tdx_frame,
    parse_index_bar_tail,
    parse_index_bars_response,
)


class TestV291TdxDataAdaptersAndCoverage(unittest.TestCase):
    def test_tdxdata_protocol_helpers_and_fast_adapter_mock(self):
        # 1. Protocol-aware zero-wait recv
        payload = b"ABCD1234"
        hdr = bytes(12) + struct.pack("<HH", len(payload), len(payload))
        fake_sock = MagicMock()
        fake_sock.recv.side_effect = [hdr[:8], hdr[8:], payload[:3], payload[3:]]
        frame = fast_recv_tdx_frame(fake_sock, timeout_sec=1.0)
        self.assertEqual(frame, hdr + payload)

        # 2. Index 4-byte tail parser
        up_cnt, dn_cnt = parse_index_bar_tail(struct.pack("<HH", 1234, 567))
        self.assertEqual((up_cnt, dn_cnt), (1234, 567))

        # 3. Reverse pagination chronological assembly
        ordered = assemble_reverse_pages([[{"d": 3}, {"d": 4}], [{"d": 1}, {"d": 2}]])
        self.assertEqual([x["d"] for x in ordered], [1, 2, 3, 4])

        # 4. Full TdxDataFastAdapter fetch with mocked client (verifies hands*100 -> shares)
        class _FakeClient:
            def __init__(self, host, port, timeout):
                self.closed = False

            def connect(self):
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                return [
                    {"datetime": "2026-11-26 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0},
                    {"datetime": "2026-11-27 15:00", "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5, "vol": 1500, "amount": 1560000.0},
                ]

            def close(self):
                self.closed = True

        pool = HAConnectionPool(nodes=[ServerNode("mock", "127.0.0.1", 7709, latency_ms=10.0)])
        adapter = TdxDataFastAdapter(pool=pool, client_factory=_FakeClient)
        df = adapter.fetch_daily_raw("600519.SH", date(2026, 11, 1), date(2026, 12, 1))
        self.assertEqual(len(df), 2)
        self.assertAlmostEqual(float(df["volume"].iloc[0]), 100000.0)  # 1000 hands * 100 shares

    def test_shared_client_reuse_and_drop_on_dead_socket(self):
        """Shared connection must reuse ONE client across symbols and reconnect when it dies.

        Locks the converged connection model: a single lock-guarded socket is reused across
        symbols (handshake amortized; verified live: 5 symbols -> 1 _create_client call), and a
        dead socket (SO_ERROR != 0) is dropped so the next fetch reconnects fresh. Accuracy is
        guaranteed because the exclusive `_client_lock` is held for a whole fetch, so responses
        can never cross on the shared socket.
        """
        created = {"n": 0}

        class _CountingClient:
            def __init__(self, host, port, timeout):
                created["n"] += 1
                self.host = host
                self.sock = MagicMock()  # present -> health-checked via SO_ERROR
                self.sock.getsockopt.return_value = 0  # healthy

            def connect(self):
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                return [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0}]

            def close(self):
                pass

        pool = HAConnectionPool(nodes=[ServerNode("mock", "127.0.0.1", 7709, latency_ms=10.0)])
        adapter = TdxDataFastAdapter(pool=pool, client_factory=_CountingClient)

        # 3 sequential fetches -> ONE client instantiation (shared socket reused)
        for sym in ("600519.SH", "000001.SZ", "300750.SZ"):
            adapter.fetch_daily_raw(sym, date(2026, 11, 1), date(2026, 12, 1))
        self.assertEqual(created["n"], 1, "expected a single reused shared client across symbols")
        self.assertEqual(adapter._client_node, ("127.0.0.1", 7709))

        # Simulate the shared socket dying -> next fetch must reconnect (drop + recreate)
        adapter._client.sock.getsockopt.return_value = 1  # SO_ERROR != 0 -> unhealthy
        adapter.fetch_daily_raw("601318.SH", date(2026, 11, 1), date(2026, 12, 1))
        self.assertEqual(created["n"], 2, "expected a fresh client after the shared socket died")

        adapter.close()
        self.assertIsNone(adapter._client)

        adapter.close()

    def test_parse_index_bars_response_consumes_4byte_tail(self):
        """Index decoder must consume each bar's 4-byte up/down_count tail -> pointer stays aligned.

        Builds a synthetic 2-bar DAILY index body. Each bar = u32 date + 4 varint prices + f32 vol
        + f32 amount + u16 up_count + u16 down_count. A stock decoder would stop after amount and
        read the NEXT bar's date from the tail bytes (garbage); ours must land on the real date.
        """
        def _varint(value: int) -> bytes:
            # Single-byte non-negative delta (< 64) — exactly what get_price consumes in one byte.
            assert 0 <= value < 64
            return bytes([value])

        def _bar(date_int: int, od: int, cd: int, hd: int, ld: int, vol: float, amt: float, up: int, dn: int) -> bytes:
            buf = struct.pack("<I", date_int)
            buf += _varint(od) + _varint(cd) + _varint(hd) + _varint(ld)
            buf += struct.pack("<ff", vol, amt)
            buf += struct.pack("<HH", up, dn)  # the index-specific 4-byte tail
            return buf

        body = struct.pack("<H", 2)  # ret_count = 2 bars
        # bar1: pre=0 -> open=od/1000, close=(od+cd)/1000, ...
        body += _bar(20261201, 40, 15, 20, 10, 1.0e6, 4.0e9, 93, 199)
        # bar2 date is placed right after bar1's tail; a misaligned reader would read tail bytes as date
        body += _bar(20261202, 41, 12, 18, 9, 1.1e6, 4.4e9, 88, 210)

        bars = parse_index_bars_response(body, 9)  # category 9 = daily
        self.assertEqual(len(bars), 2)
        # dates align to the real u32 fields, proving the 4-byte tail was consumed
        self.assertEqual(bars[0]["datetime"], "2026-12-01")
        self.assertEqual(bars[1]["datetime"], "2026-12-02")
        # OHLC delta-encoding with running `pre`
        self.assertAlmostEqual(bars[0]["open"], 0.040, places=3)
        self.assertAlmostEqual(bars[0]["close"], 0.055, places=3)
        self.assertAlmostEqual(bars[0]["high"], 0.060, places=3)
        self.assertAlmostEqual(bars[0]["low"], 0.050, places=3)
        # up/down_count surfaced (the whole reason for the special decoder)
        self.assertEqual(bars[0]["up_count"], 93)
        self.assertEqual(bars[0]["down_count"], 199)

    def test_dual_source_3tier_failover_with_mocked_adapters(self):
        good_df = pd.DataFrame([
            {"date": pd.Timestamp("2026-11-27"), "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 100000.0, "amount": 1020000.0, "symbol": "000001.SZ"}
        ])
        bad_primary = MagicMock()
        bad_primary.fetch_daily_raw.side_effect = ConnectionError("tdxdata blocked")
        bad_secondary = MagicMock()
        bad_secondary.fetch_daily_raw.side_effect = ConnectionError("pytdx blocked")
        ok_tertiary = MagicMock()
        ok_tertiary.fetch_daily_raw.return_value = good_df

        dual = DualSourceMarketAdapter(primary=bad_primary, fallback=bad_secondary, tertiary=ok_tertiary)
        res = dual.fetch_batch(["000001.SZ"], date(2026, 11, 1), date(2026, 12, 1))
        self.assertIn("000001.SZ", res.data)
        self.assertEqual(res.failed_symbols, ())

    def test_fetch_daily_bars_single_symbol_failover_and_empty(self):
        """`fetch_daily_bars` mirrors fetch_batch's primary→fallback→tertiary failover for ONE symbol.

        Locks the sync-script contract: returns the first non-empty frame, degrades to an
        empty DataFrame (never raises) when all adapters fail, and canonicalizes the symbol.
        """
        good_df = pd.DataFrame([
            {"date": pd.Timestamp("2026-11-27"), "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 100000.0, "amount": 1020000.0, "symbol": "000001.SZ"}
        ])
        # (a) primary fails, fallback serves -> returns fallback frame, primary not retried
        bad_primary = MagicMock()
        bad_primary.fetch_daily_raw.side_effect = ConnectionError("tdxdata down")
        ok_fallback = MagicMock()
        ok_fallback.fetch_daily_raw.return_value = good_df
        never = MagicMock()
        dual = DualSourceMarketAdapter(primary=bad_primary, fallback=ok_fallback, tertiary=never)
        out = dual.fetch_daily_bars("000001.SZ", date(2026, 11, 1), date(2026, 12, 1))
        self.assertFalse(out.empty)
        self.assertTrue(out["symbol"].eq("000001.SZ").all())
        never.fetch_daily_raw.assert_not_called()  # short-circuits on first success

        # (b) all adapters fail -> empty DataFrame, no exception (sync loop counts it failed)
        all_bad = DualSourceMarketAdapter(
            primary=bad_primary,
            fallback=MagicMock(fetch_daily_raw=MagicMock(side_effect=ConnectionError("x"))),
            tertiary=MagicMock(fetch_daily_raw=MagicMock(return_value=pd.DataFrame())),
        )
        empty = all_bad.fetch_daily_bars("600519.SH", date(2026, 11, 1), date(2026, 12, 1))
        self.assertTrue(empty.empty)

        # (c) bare 6-digit code is canonicalized before hitting adapters
        canon_adapter = MagicMock()
        canon_adapter.fetch_daily_raw.return_value = good_df
        DualSourceMarketAdapter(primary=canon_adapter).fetch_daily_bars("000001", date(2026, 11, 1), date(2026, 12, 1))
        called_sym = canon_adapter.fetch_daily_raw.call_args[0][0]
        self.assertEqual(called_sym, "000001.SZ")

    def test_visual_renderer_and_harness_bridge_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "chart.png"
            dates = list(pd.date_range("2026-10-01", periods=30, freq="B"))
            closes = list(np.linspace(10.1, 12.2, 30))
            pkt = GateEvidencePacket(
                symbol="600519.SH",
                as_of_date="2026-11-27",
                technical_pre_gate=TechnicalGateSnapshot(
                    close=12.2, indicators={"atr14": 0.4, "clv": 0.6, "volume_ratio": 1.1}
                ),
                deterministic_gate_verdict=DeterministicGateVerdict(
                    final_action="HOLD", score=0.42, buy_blockers=("L3_NO_BREAKOUT",), stop_loss_anchor=9.7
                ),
                financial_and_factor_pit=FundamentalFactorSnapshot(
                    report_period="2026-09-30", announce_date="2026-10-28", is_pit_verified=True,
                    fundamentals={"roe_ttm": 30.0}, valuations={"pe_ttm": 22.5, "pb_mrq": 6.5}, forensics={"z_cnmm": -0.2}
                ),
            )
            renderer = MultimodalChartRenderer()
            renderer.render_packet_chart(
                dates=dates, closes=closes, packet=pkt, output_png=out_png, creek_t=12.0, ice_l=10.0
            )
            self.assertTrue(out_png.exists())
            self.assertGreater(out_png.stat().st_size, 1000)

            cache = EvidenceCache(Path(tmp) / "cache")
            cache.put("600519.SH", "2026-11-27", "v1", "a" * 64, {"summary": "HOLD"})
            loaded = cache.get("600519.SH", "2026-11-27", "v1", "a" * 64)
            self.assertEqual(loaded["summary"], "HOLD")

            class _Prov:
                def get_evidence_packet(self, symbol: str, as_of_date: str) -> GateEvidencePacket:
                    return pkt

            harness = ReadOnlyToolHarness(_Prov())
            r1 = harness.qcore_get_price_pit("600519.SH", "2026-11-27")
            r2 = harness.qcore_run_pre_gate("600519.SH", "2026-11-27")
            r3 = harness.qcore_get_factor_profile("600519.SH", "2026-11-27")
            self.assertTrue(bool(r1.evidence_sha256) and bool(r2.evidence_sha256) and bool(r3.evidence_sha256))

    def test_layer4_ast_guard_catches_undeclared_third_party_import(self):
        import importlib.util
        guard_file = Path(__file__).resolve().parent.parent / "scripts" / "check_dag_boundaries.py"
        spec = importlib.util.spec_from_file_location("check_dag_boundaries", guard_file)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            bad_py = Path(tmp) / "bad_mod.py"
            bad_py.write_text(chr(10).join(["import sklearn", "def f():", "    import akshare"]), encoding="utf-8")
            viols = mod._check_third_party_imports(bad_py, "qcore_factors", {"numpy"}, set())
            self.assertEqual(len(viols), 2)
            self.assertIn("UNDECLARED_THIRD_PARTY_DEP", viols[0])
            self.assertIn("UNDECLARED_OPTIONAL_DEP", viols[1])


if __name__ == "__main__":
    unittest.main()
