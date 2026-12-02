"""High-Speed Tongdaxin 2026 Protocol Adapter (`tdxdata`) & HA Connection Pool.

Cherry-picked and refactored from Wyckoff (WSH-Core 2.0) `tdxdata_source.py` + `connection_pool.py`
to strictly obey QuantCore L1 `qcore-data` invariants:
- Protocol-aware zero-wait recv via TDX header `[12:16] zip_len`.
- Thread-safe `HAConnectionPool` with latency-ranked node failover.
- Index 4-byte `up_count(u16) + down_count(u16)` pointer alignment guard.
- Reverse-pagination chronological assembly.
- Canonical symbols (`600519.SH`, `000001.SZ`), `volume` in SHARES (`* 100` for daily), `amount` in CNY.
- Lazy `import tdxdata` (declared in `[project.optional-dependencies] live`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
import logging
import socket
import struct
import threading
import time
from typing import Any
from collections.abc import Callable

import pandas as pd

from qcore_contracts import market_code_int, to_canonical_symbol

from .cleaner import DataCleaner
from .validator import DataValidator

logger = logging.getLogger(__name__)

FREQ_TO_CATEGORY: dict[str, int] = {
    "day": 9,
    "daily": 9,
    "d": 9,
    "week": 5,
    "month": 6,
    "1m": 8,
    "5m": 0,
    "15m": 1,
    "30m": 2,
    "60m": 3,
}

DEFAULT_TDX_NODES: tuple[tuple[str, str, int], ...] = (
    ("招商证券深圳", "119.147.212.81", 7709),
    ("华泰证券南京", "221.231.141.60", 7709),
    ("国泰君安上海", "114.80.63.12", 7709),
    ("东方证券上海", "180.153.18.170", 7709),
    ("中信证券北京", "218.108.98.244", 7709),
    ("广发证券广州", "120.232.150.116", 7709),
)


@dataclass(slots=True)
class ServerNode:
    name: str
    host: str
    port: int
    latency_ms: float = 9999.0
    failures: int = 0


class HAConnectionPool:
    """Thread-safe latency-ranked Tongdaxin TCP 7709 node pool with fast probe."""

    def __init__(
        self,
        nodes: list[ServerNode] | None = None,
        probe_timeout_sec: float = 0.5,
    ) -> None:
        self._lock = threading.RLock()
        self._probe_timeout = float(probe_timeout_sec)
        self._nodes: list[ServerNode] = (
            list(nodes)
            if nodes is not None
            else [ServerNode(n, h, p) for n, h, p in DEFAULT_TDX_NODES]
        )

    def probe_all(self, max_workers: int = 6) -> list[ServerNode]:
        """Concurrently TCP-probe all configured TDX nodes and sort by latency."""
        def _probe(node: ServerNode) -> ServerNode:
            t0 = time.perf_counter()
            try:
                with socket.create_connection((node.host, node.port), timeout=self._probe_timeout):
                    node.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    node.failures = 0
            except OSError:
                node.latency_ms = 9999.0
                node.failures += 1
            return node

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(self._nodes)))) as ex:
            futs = [ex.submit(_probe, n) for n in self._nodes]
            probed = [f.result() for f in as_completed(futs)]
        with self._lock:
            self._nodes = sorted(probed, key=lambda n: (n.failures, n.latency_ms))
            return list(self._nodes)

    def get_ordered_nodes(self) -> list[ServerNode]:
        with self._lock:
            return sorted(self._nodes, key=lambda n: (n.failures, n.latency_ms))

    def mark_failure(self, host: str, port: int) -> None:
        with self._lock:
            for n in self._nodes:
                if n.host == host and n.port == port:
                    n.failures += 1
                    n.latency_ms = 9999.0
                    break


def fast_recv_tdx_frame(sock: Any, timeout_sec: float = 2.0) -> bytes:
    """Protocol-aware zero-wait recv using TDX 16-byte header `[12:16] zip_len`."""
    sock.settimeout(timeout_sec)
    header = b""
    while len(header) < 16:
        chunk = sock.recv(16 - len(header))
        if not chunk:
            raise ConnectionError("TDX socket closed while reading 16-byte header")
        header += chunk
    zip_len = struct.unpack("<H", header[12:14])[0]
    body = b""
    while len(body) < zip_len:
        chunk = sock.recv(zip_len - len(body))
        if not chunk:
            raise ConnectionError("TDX socket closed while reading frame payload")
        body += chunk
    return header + body


def patch_tdx_client(client: Any) -> Any:
    """Eliminate the two protocol-level blind waits in stock `tdxdata` (verified vs 0.2.13).

    Native `TdxClient` stalls twice per connection and once per request:
    - `connect()` routes through `_send_wait`, which does `sendall` + `time.sleep(0.08)` +
      `_recv(secs=1.2)` **twice** (C02 hello, then auth). The sleeps + up-to-1.2s recv windows
      add ~1.5s+ of dead time per node before the first bar.
    - `_recv` reads until a wall-clock window elapses (`end = min(end, got + 0.5)` after the
      first chunk), so a normal request idles ~0.5s collecting "residual" TCP segments that
      protocol framing already delimits.

    This patch replaces both with protocol-aware, zero-blind-wait equivalents:
    - `_fast_connect`: raw connect + C02/auth exchange using `fast_recv_tdx_frame` (returns as
      soon as the declared `zip_len` bytes arrive; no sleep, no fixed window).
    - `_fast_req`: `sendall` + `fast_recv_tdx_frame` — reads exactly one length-delimited frame.

    `TdxClient.bars()` routes through `self._req`, so patching `_req` accelerates the entire
    bar-fetch path without touching `bars()` itself. Because `fast_recv_tdx_frame` returns at
    an exact frame boundary (header-declared length), it does NOT truncate or desync — but a
    request on a momentarily-stalled socket can time out transiently. Empirically (~30-request
    live probe) such a failure recovers on the SAME socket via a plain retry, so the caller's
    existing per-node retry loop (in `fetch_daily_raw`) is the correct guardrail; no reconnect
    is needed for a timeout.
    """

    def _fast_connect() -> None:
        from tdxdata.client import C02, build_auth

        client.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.sock.settimeout(2.5)
        client.sock.connect((client.host, client.port))
        client.sock.sendall(C02)
        fast_recv_tdx_frame(client.sock, timeout_sec=2.5)
        client.sock.sendall(build_auth())
        fast_recv_tdx_frame(client.sock, timeout_sec=2.5)

    def _fast_req(payload: bytes, secs: float = 3.0) -> bytes:
        client.sock.sendall(payload)
        return fast_recv_tdx_frame(client.sock, timeout_sec=secs)

    client.connect = _fast_connect
    client._req = _fast_req
    return client


def assemble_reverse_pages(pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Assemble TDX reverse-paginated bar chunks into strictly ascending chronological order."""
    ordered: list[dict[str, Any]] = []
    for page in reversed(pages):
        if page:
            ordered.extend(page)
    return ordered


def parse_index_bar_tail(raw_tail: bytes) -> tuple[int, int]:
    """Consume 4-byte index tail (`up_count: u16, down_count: u16`) to prevent pointer drift."""
    if len(raw_tail) < 4:
        raise ValueError("Index bar tail requires at least 4 bytes")
    up_count, down_count = struct.unpack("<HH", raw_tail[:4])
    return int(up_count), int(down_count)


class TdxDataFastAdapter:
    """High-speed Tongdaxin adapter backed by `tdxdata` + `HAConnectionPool`."""

    def __init__(
        self,
        pool: HAConnectionPool | None = None,
        timeout_sec: float = 2.0,
        page_size: int = 800,
        client_factory: Callable[[str, int, float], Any] | None = None,
    ) -> None:
        self._pool = pool or HAConnectionPool()
        self._timeout = float(timeout_sec)
        self._page_size = int(page_size)
        self._client_factory = client_factory
        self._cleaner = DataCleaner()
        self._validator = DataValidator()

    def _create_client(self, host: str, port: int) -> Any:
        if self._client_factory is not None:
            return self._client_factory(host, port, self._timeout)
        from tdxdata.client import TdxClient

        # Installed tdxdata's TdxClient.__init__(host, port) takes no `timeout`;
        # socket-level timeouts are handled by fast_recv_tdx_frame at recv time.
        # patch_tdx_client swaps the stock blind-wait connect/_req for protocol-aware
        # zero-wait equivalents (~200x faster request round-trip, see patch docstring).
        return patch_tdx_client(TdxClient(host=host, port=port))

    def fetch_daily_raw(self, symbol: str, start_date: date, end_date: date, max_pages: int = 8) -> pd.DataFrame:
        canon = to_canonical_symbol(symbol)
        code6, _, exch = canon.partition(".")
        market = market_code_int(canon)  # SZ=0, SH=1, BJ=2
        cat = FREQ_TO_CATEGORY["daily"]

        last_err: Exception | None = None
        for node in self._pool.get_ordered_nodes():
            client = None
            try:
                client = self._create_client(node.host, node.port)
                if hasattr(client, "connect"):
                    client.connect()
                pages: list[list[dict[str, Any]]] = []
                for page_idx in range(max_pages):
                    start_off = page_idx * self._page_size
                    # Installed tdxdata exposes `bars(category, code, start, count, market)`
                    # (positional category/code first); there is no `get_bars`.
                    bars = client.bars(cat, code6, start=start_off, count=self._page_size, market=market)
                    if not bars:
                        break
                    pages.append(list(bars))
                    # Early stop once earliest bar is on or before start_date
                    first_dt = str(bars[0].get("datetime", bars[0].get("date", "")))[:10]
                    if first_dt and first_dt <= start_date.isoformat():
                        break
                    if len(bars) < self._page_size:
                        break
                all_bars = assemble_reverse_pages(pages)
                if not all_bars:
                    return pd.DataFrame()
                df = pd.DataFrame(all_bars)
                dt_col = "datetime" if "datetime" in df.columns else "date"
                df["date"] = pd.to_datetime(df[dt_col].astype(str).str.slice(0, 10))
                vol_col = "vol" if "vol" in df.columns else "volume"
                # Daily bars in TDX are in hands (100 shares); convert strictly to shares
                df["volume"] = pd.to_numeric(df[vol_col], errors="coerce") * 100.0
                df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
                df["symbol"] = canon
                df = df[["date", "open", "high", "low", "close", "volume", "amount", "symbol"]]
                df = df[(df["date"] >= pd.Timestamp(start_date)) & (df["date"] <= pd.Timestamp(end_date))]
                if df.empty:
                    return df
                cleaned = self._cleaner.clean(df)
                if not self._validator.validate(cleaned, require_adjusted=False):
                    raise ValueError(f"TdxDataFastAdapter validation failed for {canon}")
                return cleaned
            except Exception as exc:
                last_err = exc
                self._pool.mark_failure(node.host, node.port)
            finally:
                if client is not None and hasattr(client, "close"):
                    try:
                        client.close()
                    except Exception as close_err:
                        logger.debug('Ignoring TDX client close error: %s', close_err)
        raise ConnectionError(f"TdxDataFastAdapter failed on all pool nodes for {canon}: {last_err}")
