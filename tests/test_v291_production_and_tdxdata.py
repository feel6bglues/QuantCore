import struct
import tempfile
import importlib.util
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
from qcore_data.hot_lake import HotLakeManager
from qcore_data.tdxdata_adapter import (
    HAConnectionPool,
    ProcessUniversePool,
    ServerNode,
    TdxDataFastAdapter,
    UniverseTdxPool,
    assemble_reverse_pages,
    deduplicate_nodes_by_ip,
    fast_recv_tdx_frame,
    load_tdx_nodes_from_cfg,
    load_tdx_nodes_from_cfgs,
    parse_batch_quotes_response,
    parse_index_bar_tail,
    parse_index_bars_response,
)


# Module-level so it is PICKLABLE — `ProcessUniversePool` ships the client_factory to worker
# processes, and a class defined inside a test method cannot be pickled (no stable qualname).
class _ModuleStoreClient:
    """Fake TDX client backed by a module-level bar store (shared across all worker processes)."""

    BAR_STORE: dict[str, list[dict]] = {}
    DEAD_HOSTS: set[str] = set()

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host = host

    def connect(self) -> bool:
        if self.host in _ModuleStoreClient.DEAD_HOSTS:
            raise ConnectionError(f"simulated dead host {self.host}")
        return True

    def bars(self, category, code, start=0, count=100, market=None):
        if self.host in _ModuleStoreClient.DEAD_HOSTS:
            raise ConnectionError(f"simulated dead host {self.host}")
        if start > 0:
            return []
        return [dict(r) for r in _ModuleStoreClient.BAR_STORE.get(code, [])]

    def close(self) -> None:
        pass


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
        if importlib.util.find_spec("tdxdata") is None:
            self.skipTest("optional live extra tdxdata not installed")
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

    def test_universe_pool_matches_single_symbol_bar_for_bar(self):
        """Universe work-stealing pull must yield IDENTICAL frames to the single-symbol path.

        Both paths funnel through `TdxDataFastAdapter._fetch_symbol_history`, so the pool is a
        pure throughput fan-out — it must not change a single bar. This locks the accuracy-first
        guarantee: multi-node parallelism never trades off correctness.
        """
        bar_store = {
            "600519": [
                {"datetime": "2026-11-27 15:00", "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5, "vol": 1500, "amount": 1560000.0},
                {"datetime": "2026-11-26 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0},
            ],
            "000001": [
                {"datetime": "2026-11-27 15:00", "open": 12.0, "high": 12.3, "low": 11.9, "close": 12.1, "vol": 2000, "amount": 2400000.0},
            ],
            "300750": [
                {"datetime": "2026-11-27 15:00", "open": 50.0, "high": 51.0, "low": 49.5, "close": 50.5, "vol": 800, "amount": 40000000.0},
            ],
        }

        class _StoreClient:
            def __init__(self, host: str, port: int, timeout: float) -> None:
                self.host = host

            def connect(self) -> bool:
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                return [dict(r) for r in bar_store.get(code, [])]

            def close(self) -> None:
                pass

        nodes = [
            ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0),
            ServerNode("B", "10.0.0.2", 7709, latency_ms=6.0),
            ServerNode("C", "10.0.0.3", 7709, latency_ms=7.0),
        ]
        pool = HAConnectionPool(nodes=nodes)
        single_adapter = TdxDataFastAdapter(pool=pool, client_factory=_StoreClient)
        pool_adapter = TdxDataFastAdapter(pool=pool, client_factory=_StoreClient)
        universe = UniverseTdxPool(adapter=pool_adapter, max_workers=3)
        syms = ["600519.SH", "000001.SZ", "300750.SZ"]
        out = universe.fetch_universe_daily(syms, date(2026, 11, 1), date(2026, 12, 1))

        self.assertEqual(set(out.keys()), set(syms))
        for sym in syms:
            self.assertFalse(out[sym].empty, f"{sym} should be served")
            single = single_adapter.fetch_daily_raw(sym, date(2026, 11, 1), date(2026, 12, 1)).sort_values("date").reset_index(drop=True)
            pooled = out[sym].sort_values("date").reset_index(drop=True)
            pd.testing.assert_frame_equal(single, pooled)

    def test_universe_pool_opens_one_dedicated_socket_per_node(self):
        """Work-stealing pool must give each worker its OWN socket to a DISTINCT node.

        A `threading.Barrier` in `connect()` forces all workers to open their sockets before any
        pulls, making the sharding deterministic — proving the pool really fans out to N IPs
        (the missed Wyckoff 精髓) instead of serializing on one connection.
        """
        import threading

        created_hosts: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(3, timeout=5.0)  # 3 workers must all connect together

        class _BarrierClient:
            def __init__(self, host: str, port: int, timeout: float) -> None:
                self.host = host

            def connect(self) -> bool:
                with lock:
                    created_hosts.append(self.host)
                barrier.wait()  # all 3 sockets open before any symbol is pulled
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                return [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0}]

            def close(self) -> None:
                pass

        nodes = [
            ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0),
            ServerNode("B", "10.0.0.2", 7709, latency_ms=6.0),
            ServerNode("C", "10.0.0.3", 7709, latency_ms=7.0),
        ]
        pool = HAConnectionPool(nodes=nodes)
        adapter = TdxDataFastAdapter(pool=pool, client_factory=_BarrierClient)
        universe = UniverseTdxPool(adapter=adapter, max_workers=3)
        syms = ["600519.SH", "000001.SZ", "300750.SZ", "601318.SH", "000002.SZ"]
        out = universe.fetch_universe_daily(syms, date(2026, 11, 1), date(2026, 12, 1))
        self.assertEqual(len(out), len(syms))
        self.assertEqual(set(out.keys()), set(syms))
        # One dedicated socket per node -> 3 distinct hosts (true multi-IP fan-out).
        self.assertEqual(len(set(created_hosts)), 3, f"expected one socket per node, got hosts={created_hosts}")

    def test_universe_pool_requeues_transient_failure_and_gives_up_after_retries(self):
        """A transiently-failing symbol is re-queued (served on retry); a persistently-failing one
        is retried up to `max_retries` then mapped to an empty frame (never raises)."""
        state = {"calls": 0}

        class _FlakyThenGoodClient:
            def __init__(self, host: str, port: int, timeout: float) -> None:
                pass

            def connect(self) -> bool:
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                state["calls"] += 1
                if state["calls"] == 1:
                    raise ConnectionError("transient socket stall")
                return [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0}]

            def close(self) -> None:
                pass

        pool = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0)])
        adapter = TdxDataFastAdapter(pool=pool, client_factory=_FlakyThenGoodClient)
        universe = UniverseTdxPool(adapter=adapter, max_workers=1, max_retries=2)
        out = universe.fetch_universe_daily(["600519.SH"], date(2026, 11, 1), date(2026, 12, 1))
        self.assertFalse(out["600519.SH"].empty, "transient failure should be served on re-queue")
        self.assertEqual(state["calls"], 2, "expected exactly one retry after the transient error")

        # Persistently-failing symbol -> retried max_retries times, then empty frame, never raises.
        state2 = {"calls": 0}

        class _AlwaysFailClient:
            def __init__(self, host: str, port: int, timeout: float) -> None:
                pass

            def connect(self) -> bool:
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                if start > 0:
                    return []
                state2["calls"] += 1
                raise ConnectionError("dead node")

            def close(self) -> None:
                pass

        pool2 = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0)])
        adapter2 = TdxDataFastAdapter(pool=pool2, client_factory=_AlwaysFailClient)
        universe2 = UniverseTdxPool(adapter=adapter2, max_workers=1, max_retries=2, circuit_break_errors=10)
        out2 = universe2.fetch_universe_daily(["000001.SZ"], date(2026, 11, 1), date(2026, 12, 1))
        self.assertTrue(out2["000001.SZ"].empty, "persistently-failing symbol -> empty frame")
        self.assertEqual(state2["calls"], 3, "1 initial + 2 retries before giving up")

    def test_load_tdx_nodes_from_cfg_parses_hqhost_and_skips_ipv6(self):
        """`load_tdx_nodes_from_cfg` parses `[HQHOST]` triplets by shared index suffix, skips IPv6.

        Locks the config-driven node pool: `HostName{N}`/`IPAddress{N}`/`Port{N}` are paired by
        their shared numeric suffix (so `HostName10` pairs with `IPAddress10`, not `HostName1`),
        IPv6 literals are dropped (wire client is IPv4), and only `[HQHOST]` (port 7709 quotes)
        is read — `[DSHOST]` (7721) is a different service QuantCore does not use.
        """
        import tempfile
        cfg_text = (
            "[HQHOST]\n"
            "HostNum=3\n"
            "HostName01=东方证券行情主站\n"
            "IPAddress01=tdxhq.dfzq.com.cn\n"
            "Weight01=80\n"
            "Port01=7709\n"
            "HostName02=东方证券IPv6移动\n"
            "IPAddress02=2409:871e:8f01:2031:192:168:166:12\n"  # IPv6 -> must be skipped
            "Port02=7709\n"
            "HostName03=东方证券金桥电信\n"
            "IPAddress03=101.230.66.1\n"
            "Port03=7709\n"
            # index-10 must pair with IPAddress10, NOT be confused with index-1
            "HostName10=东方证券东莞联通\n"
            "IPAddress10=221.4.142.184\n"
            "Port10=7709\n"
            "[DSHOST]\n"
            "HostName01=资讯节点\n"
            "IPAddress01=101.230.66.2\n"
            "Port01=7721\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False, encoding="gbk") as fh:
            fh.write(cfg_text)
            cfg_path = Path(fh.name)
        try:
            nodes = load_tdx_nodes_from_cfg(cfg_path)
        finally:
            cfg_path.unlink()
        hosts = [n.host for n in nodes]
        # IPv6 (idx 02) skipped; the domain (idx 01) + idx 03 + idx 10 survive.
        self.assertEqual(hosts, ["tdxhq.dfzq.com.cn", "101.230.66.1", "221.4.142.184"])
        # Index suffix pairing is correct (idx 10 not merged into idx 1).
        self.assertEqual(nodes[2].name, "东方证券东莞联通")
        self.assertTrue(all(n.port == 7709 for n in nodes), "only HQ (7709) nodes, no DSHOST (7721)")

    def test_ha_pool_loads_nodes_from_connect_cfg_with_fallback(self):
        """`HAConnectionPool(cfg_path=...)` uses the cfg IPs; falls back to defaults if cfg is empty."""
        import tempfile
        # (a) A cfg with one real IPv4 host -> pool uses it.
        cfg_text = "[HQHOST]\nHostName01=A\nIPAddress01=10.0.0.9\nPort01=7709\n"
        with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False, encoding="gbk") as fh:
            fh.write(cfg_text)
            cfg_path = Path(fh.name)
        try:
            pool = HAConnectionPool(cfg_path=cfg_path)
            hosts = [n.host for n in pool.get_ordered_nodes()]
            self.assertEqual(hosts, ["10.0.0.9"])
        finally:
            cfg_path.unlink()
        # (b) A missing cfg -> falls back to the hardcoded DEFAULT_TDX_NODES (non-empty).
        fallback = HAConnectionPool(cfg_path=Path("/nonexistent/connect.cfg"))
        self.assertGreater(len(fallback.get_ordered_nodes()), 0)

    def test_load_tdx_nodes_from_real_wyckoff_connect_cfg(self):
        """If the real Wyckoff `connect.cfg` is present, parse it into >=5 IPv4 quote nodes.

        This is the actual production IP pool the sync script shards across. Skipped (not failed)
        when the Wyckoff checkout isn't present, so the test is portable.
        """
        real_cfg = Path("/home/james/Documents/Project/wyckoff/connect.cfg")
        if not real_cfg.exists():
            self.skipTest("Wyckoff connect.cfg not present in this environment")
        nodes = load_tdx_nodes_from_cfg(real_cfg)
        self.assertGreaterEqual(len(nodes), 5, f"expected the 10-host 东方证券 pool, got {len(nodes)}")
        self.assertTrue(all(":" not in n.host for n in nodes), "no IPv6 literals should survive")
        self.assertTrue(all(n.port == 7709 for n in nodes))

    def test_process_universe_pool_matches_single_symbol_bar_for_bar(self):
        """ProcessUniversePool must yield IDENTICAL frames to the single-symbol path.

        The process pool shards symbols across worker processes, each running the full per-symbol
        pipeline (fetch + decode + clean + validate) on its own core. Accuracy is invariant to the
        concurrency model, so every pooled frame must equal the single-socket frame bar-for-bar.
        Uses a MODULE-LEVEL client factory (`_ModuleStoreClient`) because the factory is pickled
        to each worker process — a method-local class would fail to pickle.
        """
        _ModuleStoreClient.BAR_STORE = {
            "600519": [
                {"datetime": "2026-11-27 15:00", "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5, "vol": 1500, "amount": 1560000.0},
                {"datetime": "2026-11-26 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0},
            ],
            "000001": [
                {"datetime": "2026-11-27 15:00", "open": 12.0, "high": 12.3, "low": 11.9, "close": 12.1, "vol": 2000, "amount": 2400000.0},
            ],
            "300750": [
                {"datetime": "2026-11-27 15:00", "open": 50.0, "high": 51.0, "low": 49.5, "close": 50.5, "vol": 800, "amount": 40000000.0},
            ],
        }
        try:
            nodes = [
                ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0),
                ServerNode("B", "10.0.0.2", 7709, latency_ms=6.0),
                ServerNode("C", "10.0.0.3", 7709, latency_ms=7.0),
            ]
            pool = HAConnectionPool(nodes=nodes)
            single_adapter = TdxDataFastAdapter(pool=pool, client_factory=_ModuleStoreClient)
            pool_adapter = TdxDataFastAdapter(pool=pool, client_factory=_ModuleStoreClient)
            procs = ProcessUniversePool(adapter=pool_adapter, max_workers=3, timeout_sec=3.0, page_size=800)
            syms = ["600519.SH", "000001.SZ", "300750.SZ"]
            out = procs.fetch_universe_daily(syms, date(2026, 11, 1), date(2026, 12, 1))

            self.assertEqual(set(out.keys()), set(syms))
            for sym in syms:
                self.assertFalse(out[sym].empty, f"{sym} should be served")
                single = single_adapter.fetch_daily_raw(sym, date(2026, 11, 1), date(2026, 12, 1)).sort_values("date").reset_index(drop=True)
                pooled = out[sym].sort_values("date").reset_index(drop=True)
                pd.testing.assert_frame_equal(single, pooled)
        finally:
            _ModuleStoreClient.BAR_STORE = {}

    def test_process_universe_pool_failover_when_one_node_dies(self):
        """ProcessUniversePool must fail over to healthy nodes without dropping symbols."""
        _ModuleStoreClient.BAR_STORE = {
            "600519": [{"datetime": "2026-11-27 15:00", "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5, "vol": 1500, "amount": 1560000.0}],
            "000001": [{"datetime": "2026-11-27 15:00", "open": 12.0, "high": 12.3, "low": 11.9, "close": 12.1, "vol": 2000, "amount": 2400000.0}],
            "300750": [{"datetime": "2026-11-27 15:00", "open": 50.0, "high": 51.0, "low": 49.5, "close": 50.5, "vol": 800, "amount": 40000000.0}],
        }
        _ModuleStoreClient.DEAD_HOSTS = {"10.0.0.1"}
        try:
            nodes = [
                ServerNode("DEAD", "10.0.0.1", 7709, latency_ms=1.0),
                ServerNode("OK", "10.0.0.2", 7709, latency_ms=2.0),
            ]
            pool = HAConnectionPool(nodes=nodes)
            adapter = TdxDataFastAdapter(pool=pool, client_factory=_ModuleStoreClient)
            procs = ProcessUniversePool(adapter=adapter, max_workers=2, timeout_sec=3.0, page_size=800)
            out = procs.fetch_universe_daily(["600519.SH", "000001.SZ", "300750.SZ"], date(2026, 11, 1), date(2026, 12, 1))
            self.assertEqual(sum(1 for df in out.values() if not df.empty), 3)
        finally:
            _ModuleStoreClient.BAR_STORE = {}
            _ModuleStoreClient.DEAD_HOSTS = set()

    def test_deduplicate_nodes_resolves_dns_and_merges_multiple_cfgs(self):
        """Domain entries resolving to the same IP as another entry must be deduplicated."""
        from unittest.mock import patch

        nodes = [
            ServerNode("主站域名", "tdxhq.dfzq.com.cn", 7709),
            ServerNode("金桥电信", "101.230.66.1", 7709),
            ServerNode("高桥电信", "114.80.145.191", 7709),
        ]
        with patch("qcore_data.tdxdata_adapter.socket.gethostbyname", return_value="101.230.66.1"):
            deduped = deduplicate_nodes_by_ip(nodes, resolve_dns=True)
        self.assertEqual([(n.host, n.port) for n in deduped], [("101.230.66.1", 7709), ("114.80.145.191", 7709)])

        tc_cfg = Path("/opt/apps/com.tdx.tdxcfv/files/tc/connect.cfg")
        wy_cfg = Path("/home/james/Documents/Project/wyckoff/connect.cfg")
        if tc_cfg.exists() and wy_cfg.exists():
            merged = load_tdx_nodes_from_cfgs([tc_cfg, wy_cfg], include_defaults=True, resolve_dns=True)
            self.assertGreaterEqual(len(merged), 40)
            self.assertEqual(len({(n.host, n.port) for n in merged}), len(merged))

    def test_incremental_first_page_size_scales_with_date_span(self):
        """Short daily pulls must request small bar counts instead of full 800-bar pages."""
        seen_counts: list[int] = []

        class _CountSpyClient:
            def __init__(self, host, port, timeout):
                pass

            def connect(self):
                return True

            def bars(self, category, code, start=0, count=100, market=None):
                seen_counts.append(count)
                return [{"datetime": "2026-11-27 15:00", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "vol": 1000, "amount": 1020000.0}]

            def close(self):
                pass

        pool = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0)])
        adapter = TdxDataFastAdapter(pool=pool, page_size=800, client_factory=_CountSpyClient)
        adapter.fetch_daily_raw("600519.SH", date(2026, 11, 15), date(2026, 11, 30))
        adapter.fetch_daily_raw("600519.SH", date(2004, 1, 1), date(2026, 11, 30))
        self.assertEqual(seen_counts[0], 30)
        self.assertEqual(seen_counts[1], 800)

    def test_batch_quotes_decoder_pool_and_hot_lake_merge(self):
        if importlib.util.find_spec("tdxdata") is None:
            self.skipTest("optional live extra tdxdata not installed")
        """Verify batch quotes decoding (`*100` shares, suspended flag), pooled fetch, and hot lake merge."""
        def _varint(val: int) -> bytes:
            assert 0 <= val < 64
            return bytes([val])

        def _quote_rec(mkt: int, code: str, price_base: int, vol_hands: int, amt: float) -> bytes:
            buf = struct.pack("<B6sH", mkt, code.encode("ascii"), 1)
            # price_base, lc_diff, op_diff, hi_diff, lo_diff, rev0, rev1, vol, cur_vol
            for v in (price_base, 0, 0, 1, 0, 0, 0, vol_hands, 1):
                buf += _varint(v)
            buf += struct.pack("<f", amt)
            buf += _varint(0) * 4  # s_vol, b_vol, 2 unknown
            buf += _varint(0) * 20  # 5 bid/ask levels * 4
            buf += bytes(2) + _varint(0) * 4 + bytes(4)
            return buf

        body = struct.pack("<H", 2)
        body += _quote_rec(1, "600519", 50, 12, 60000.0)   # 0.50元, 12 hands = 1200 shares, active
        body += _quote_rec(0, "000001", 0, 0, 0.0)        # suspended
        raw_pkt = bytes(18) + body

        parsed = parse_batch_quotes_response(raw_pkt)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["symbol"], "600519.SH")
        self.assertAlmostEqual(parsed[0]["volume_shares"], 1200.0)
        self.assertFalse(parsed[0]["is_suspended"])
        self.assertEqual(parsed[1]["symbol"], "000001.SZ")
        self.assertTrue(parsed[1]["is_suspended"])

        class _QuoteClient:
            def __init__(self, host, port, timeout):
                pass

            def connect(self):
                return True

            def _req(self, payload, secs=3.0):
                return raw_pkt

            def close(self):
                pass

        pool = HAConnectionPool(nodes=[ServerNode("A", "10.0.0.1", 7709, latency_ms=5.0)])
        adapter = TdxDataFastAdapter(pool=pool, client_factory=_QuoteClient)
        quotes = UniverseTdxPool(adapter=adapter, max_workers=1).fetch_universe_quotes(["600519.SH", "000001.SZ"], batch_size=60)
        self.assertEqual(set(quotes.keys()), {"600519.SH", "000001.SZ"})

        with tempfile.TemporaryDirectory() as tmp:
            hot = HotLakeManager(tmp, rolling_days=300)
            base_df = pd.DataFrame(
                [{"date": pd.Timestamp("2026-11-26"), "open": 0.48, "high": 0.51, "low": 0.47, "close": 0.49, "volume": 1000.0, "amount": 49000.0, "symbol": "600519.SH"}]
            )
            base_sz = pd.DataFrame(
                [{"date": pd.Timestamp("2026-11-26"), "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "volume": 500.0, "amount": 5050.0, "symbol": "000001.SZ"}]
            )
            hot.build_hot_lake({"600519.SH": base_df, "000001.SZ": base_sz})
            merged, suspended = hot.merge_live_quotes(quotes, trade_date=date(2026, 11, 27))
            self.assertEqual(suspended, {"000001.SZ"})
            self.assertEqual(len(merged["600519.SH"]), 2)
            self.assertEqual(len(merged["000001.SZ"]), 1)
            self.assertAlmostEqual(float(merged["600519.SH"]["close"].iloc[-1]), 0.50)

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
