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

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
import ipaddress
import logging
import multiprocessing
import queue
import re
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable, Sequence

import pandas as pd

from qcore_contracts import is_index_symbol, market_code_int, to_canonical_symbol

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

DEFAULT_CONNECT_CFG_PATHS: tuple[Path, ...] = (
    Path.home() / ".local/share/tdxcfv/drive_c/tc/connect.cfg",
    Path("/opt/apps/com.tdx.tdxcfv/files/tc/connect.cfg"),
    Path("/home/james/Documents/Project/wyckoff/connect.cfg"),
)

DEFAULT_TDX_NODES: tuple[tuple[str, str, int], ...] = (
    ("通达信上海双线主站12", "124.70.133.119", 7709),
    ("通达信上海双线主站8", "118.25.98.114", 7709),
    ("通达信上海双线主站9", "121.36.225.169", 7709),
    ("东方证券行情主站", "101.230.66.1", 7709),
    ("东方证券上海", "180.153.18.170", 7709),
    ("东方证券金桥移动", "112.54.160.211", 7709),
    ("通达信上海双线主站13", "124.71.187.72", 7709),
    ("通达信上海双线主站18", "111.231.113.208", 7709),
    ("东方证券高桥电信", "114.80.145.191", 7709),
    ("通达信上海双线主站17", "101.35.121.35", 7709),
    ("通达信上海双线主站7", "122.51.232.182", 7709),
    ("通达信武汉电信主站1", "119.97.185.59", 7709),
    ("通达信上海双线主站11", "123.60.73.44", 7709),
    ("通达信上海双线主站15", "123.60.84.66", 7709),
    ("通达信上海双线主站3", "150.158.160.2", 7709),
    ("通达信上海双线主站5", "111.229.247.189", 7709),
    ("通达信上海双线主站6", "124.70.199.56", 7709),
    ("通达信上海双线主站1", "124.223.163.242", 7709),
    ("通达信上海双线主站2", "122.51.120.217", 7709),
    ("通达信上海双线主站10", "123.60.70.228", 7709),
)


def _resolve_ipv4_host(host: str) -> str | None:
    """Return IPv4 literal for `host` (resolving domain names); return None for IPv6."""
    if ":" in host:
        return None
    try:
        ip = ipaddress.ip_address(host)
        return host if ip.version == 4 else None
    except ValueError:
        pass
    try:
        resolved = socket.gethostbyname(host)
        return resolved if ":" not in resolved else None
    except OSError:
        return host


def deduplicate_nodes_by_ip(nodes: Sequence[ServerNode], resolve_dns: bool = True) -> list[ServerNode]:
    """Resolve domain hosts (e.g. `tdxhq.dfzq.com.cn`) and deduplicate nodes by `(ip, port)`.

    Two cfg entries sharing one resolved IP (like `tdxhq.dfzq.com.cn` and `101.230.66.1`)
    would otherwise assign two pool workers to the same server IP and trigger TDX's
    per-client-IP concurrency throttle.
    """
    seen: set[tuple[str, int]] = set()
    unique: list[ServerNode] = []
    for node in nodes:
        eff_host = _resolve_ipv4_host(node.host) if resolve_dns else node.host
        if not eff_host or ":" in eff_host:
            continue
        key = (eff_host, int(node.port))
        if key in seen:
            continue
        seen.add(key)
        unique.append(
            ServerNode(
                name=node.name,
                host=eff_host,
                port=int(node.port),
                latency_ms=node.latency_ms,
                failures=node.failures,
            )
        )
    return unique


def load_tdx_nodes_from_cfg(cfg_path: str | Path) -> list[ServerNode]:
    """Parse a TDX `connect.cfg` `[HQHOST]` block into `ServerNode`s.

    `connect.cfg` is a GBK-encoded Windows-INI written by the Tongdaxin terminal. The `[HQHOST]`
    section holds the real-time quote hosts as `HostName01`/`IPAddress01`/`Port01` triplets
    indexed by a shared numeric suffix (so `HostName10` pairs with `IPAddress10`, NOT `HostName1`).
    Only `[HQHOST]` (port 7709) is taken and IPv6 addresses are skipped (wire client is IPv4).
    """
    path = Path(cfg_path)
    if not path.exists():
        return []
    text = path.read_text(encoding="gbk", errors="ignore")
    hq_block = re.search(r"\[HQHOST\](.*?)(?=\n\[|\Z)", text, re.S)
    if not hq_block:
        return []
    block = hq_block.group(1)
    by_idx: dict[str, dict[str, str]] = {}
    for key_prefix, field in (("HostName", "name"), ("IPAddress", "host"), ("Port", "port")):
        for idx, val in re.findall(rf"{key_prefix}(\d+)=([^\r\n]+)", block):
            by_idx.setdefault(idx, {})[field] = val.strip()
    nodes: list[ServerNode] = []
    for idx in sorted(by_idx, key=int):
        entry = by_idx[idx]
        host = entry.get("host", "")
        port_s = entry.get("port", "")
        name = entry.get("name", f"HQ-{idx}")
        if not host or not port_s or ":" in host:
            continue
        try:
            nodes.append(ServerNode(name=name, host=host, port=int(port_s)))
        except ValueError:
            continue
    return nodes


def load_tdx_nodes_from_cfgs(
    cfg_paths: Sequence[str | Path] | None = None,
    include_defaults: bool = True,
    resolve_dns: bool = True,
) -> list[ServerNode]:
    """Load, merge, and IP-deduplicate `[HQHOST]` nodes across multiple `connect.cfg` files."""
    paths = list(cfg_paths) if cfg_paths is not None else list(DEFAULT_CONNECT_CFG_PATHS)
    collected: list[ServerNode] = []
    for p in paths:
        collected.extend(load_tdx_nodes_from_cfg(p))
    if include_defaults:
        collected.extend(ServerNode(n, h, p) for n, h, p in DEFAULT_TDX_NODES)
    return deduplicate_nodes_by_ip(collected, resolve_dns=resolve_dns)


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
        probe_timeout_sec: float = 0.8,
        cfg_path: str | Path | Sequence[str | Path] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._probe_timeout = float(probe_timeout_sec)
        if nodes is not None:
            self._nodes: list[ServerNode] = list(nodes)
        elif cfg_path is not None:
            if isinstance(cfg_path, (str, Path)):
                cfg_nodes = deduplicate_nodes_by_ip(load_tdx_nodes_from_cfg(cfg_path), resolve_dns=True)
                self._nodes = cfg_nodes or [ServerNode(n, h, p) for n, h, p in DEFAULT_TDX_NODES]
            else:
                merged = load_tdx_nodes_from_cfgs(cfg_path, include_defaults=True, resolve_dns=True)
                self._nodes = merged or [ServerNode(n, h, p) for n, h, p in DEFAULT_TDX_NODES]
        else:
            merged = load_tdx_nodes_from_cfgs(DEFAULT_CONNECT_CFG_PATHS, include_defaults=True, resolve_dns=True)
            self._nodes = merged or [ServerNode(n, h, p) for n, h, p in DEFAULT_TDX_NODES]

    def probe_all(self, max_workers: int = 16, verify_tdx: bool = True) -> list[ServerNode]:
        """Concurrently probe all configured TDX nodes and rank by actual request latency.

        When `verify_tdx=True` and `tdxdata` is available, each node runs a full C02/auth
        handshake plus a 1-bar probe (`600519.SH`) so SYN-only zombie nodes (e.g. nodes that
        accept TCP SYN but time out on protocol frames) are marked failed instead of poisoning
        downstream worker pools.
        """
        tdx_probe_ready = False
        if verify_tdx:
            try:
                from tdxdata.client import C02, build_auth  # noqa: F401
                from tdxdata.commands.bars import build_bars_req  # noqa: F401

                tdx_probe_ready = True
            except ImportError:
                tdx_probe_ready = False

        def _probe(node: ServerNode) -> ServerNode:
            sock: socket.socket | None = None
            try:
                if not tdx_probe_ready:
                    t0 = time.perf_counter()
                    with socket.create_connection((node.host, node.port), timeout=self._probe_timeout):
                        node.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        node.failures = 0
                    return node

                from tdxdata.client import C02, build_auth
                from tdxdata.commands.bars import build_bars_req

                sock = socket.create_connection((node.host, node.port), timeout=self._probe_timeout)
                sock.sendall(C02)
                fast_recv_tdx_frame(sock, timeout_sec=self._probe_timeout)
                sock.sendall(build_auth())
                fast_recv_tdx_frame(sock, timeout_sec=self._probe_timeout)
                req = build_bars_req(9, 1, "600519", 0, 1)
                t0 = time.perf_counter()
                sock.sendall(req)
                resp = fast_recv_tdx_frame(sock, timeout_sec=self._probe_timeout)
                if len(resp) <= 18:
                    raise ConnectionError("empty TDX bar probe response")
                node.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                node.failures = 0
            except Exception:
                node.latency_ms = 9999.0
                node.failures += 1
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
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


def parse_index_bars_response(body: bytes, category: int) -> list[dict[str, Any]]:
    """Decode an INDEX bars response, consuming each bar's extra 4-byte `up/down_count` tail.

    Index (000001.SH / 399001.SZ / ...) binary bars append `up_count(u16) + down_count(u16)`
    after volume/amount. Stock decoders (tdxdata's `parse_bars_response`) do NOT consume those
    4 bytes, so every bar after the first is misaligned (garbage OHLC). This decoder mirrors
    the reference implementations: for each bar it reads date, OHLC (via `get_price` deltas),
    vol/amount, then the 4-byte index tail before advancing — keeping the pointer aligned.

    Daily/weekly/monthly (`category >= 4` and not 7/8) use a u32 YYYYMMDD date; minute cats use
    a packed u16 date + u16 minutes. Prices are delta-encoded with a running `pre` accumulator.
    """
    from tdxdata.commands.quotes import get_price

    if len(body) < 2:
        return []
    (ret_count,) = struct.unpack("<H", body[0:2])
    pos = 2
    out: list[dict[str, Any]] = []
    pre = 0
    for _ in range(ret_count):
        if category < 4 or category in (7, 8):
            zipday, tminutes = struct.unpack("<HH", body[pos : pos + 4])
            pos += 4
            year = (zipday >> 11) + 2004
            month = int((zipday % 2048) / 100)
            day = (zipday % 2048) % 100
            hour = int(tminutes / 60)
            minute = tminutes % 60
            dt_str = f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"
        else:
            (d,) = struct.unpack("<I", body[pos : pos + 4])
            pos += 4
            dt_str = f"{d // 10000:04d}-{d // 100 % 100:02d}-{d % 100:02d}"

        od, pos = get_price(body, pos)
        cd, pos = get_price(body, pos)
        hd, pos = get_price(body, pos)
        ld, pos = get_price(body, pos)
        vol_raw, amt_raw = struct.unpack("<ff", body[pos : pos + 8])
        pos += 8
        # The index-specific 4-byte tail — consuming it keeps the pointer aligned.
        up_cnt, dn_cnt = struct.unpack("<HH", body[pos : pos + 4])
        pos += 4

        o = (od + pre) / 1000.0
        c = (od + pre + cd) / 1000.0
        h = (od + pre + hd) / 1000.0
        low = (od + pre + ld) / 1000.0
        pre = od + cd + pre
        out.append(
            {
                "datetime": dt_str,
                # NOTE: round to 3dp (not 2). Index prices are float32 on the wire (~7 sig
                # digits), so at 5-digit magnitudes (11520.59) the source itself carries
                # ~0.001-0.04 of representation fuzz regardless of display rounding — rounding
                # to 2dp here does NOT improve agreement with a reference decode and breaks
                # sub-cent synthetic test values. The delta-accumulator uses raw ints, so
                # prices are internally consistent; only the final display digit can differ.
                "open": round(o, 3),
                "close": round(c, 3),
                "high": round(h, 3),
                "low": round(low, 3),
                "vol": vol_raw,
                "amount": amt_raw,
                "up_count": up_cnt,
                "down_count": dn_cnt,
            }
        )
    return out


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
        # CONVERGED connection model (accuracy-first): ONE shared connection guarded by an
        # exclusive lock held for a WHOLE multi-page fetch. TDX is a strict request/response
        # wire — a second request must not be interleaved on a socket mid-response, and the
        # `tdxdata` client has NO internal lock (verified), so concurrent `bars()` on a shared
        # socket can cross responses. Because the wire serializes anyway (measured: 8-thread
        # fan-out = 1.01x vs serial), an exclusive per-fetch lock costs ~nothing but structurally
        # makes crossed responses IMPOSSIBLE, while fast-handshake + socket reuse keep it fast.
        # This matches the reference Wyckoff `_client_lock` model and is simpler/safer than
        # per-thread sockets (which buy no throughput on a single-healthy-node pool).
        self._client_lock = threading.Lock()
        self._client: Any = None
        self._client_node: tuple[str, int] | None = None

    def _create_client(self, host: str, port: int) -> Any:
        if self._client_factory is not None:
            return self._client_factory(host, port, self._timeout)
        from tdxdata.client import TdxClient

        # Installed tdxdata's TdxClient.__init__(host, port) takes no `timeout`;
        # socket-level timeouts are handled by fast_recv_tdx_frame at recv time.
        # patch_tdx_client swaps the stock blind-wait connect/_req for protocol-aware
        # zero-wait equivalents (~200x faster request round-trip, see patch docstring).
        return patch_tdx_client(TdxClient(host=host, port=port))

    def _connect_node(self, node: ServerNode) -> Any:
        """Return a live shared client for `node`, reconnecting only if the current one is dead/mismatched.

        Caller MUST hold `self._client_lock`. Reuses `self._client` when it is already connected to
        this node and healthy (`SO_ERROR == 0`), amortizing the fast-handshake across symbols; otherwise
        closes the stale socket and reconnects. The returned client is exclusive to the caller because
        the lock is held for the whole fetch — no other thread can touch this socket mid-response.
        """
        key = (node.host, node.port)
        if self._client is not None and self._client_node == key:
            sock = getattr(self._client, "sock", None)
            if sock is not None:
                try:
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                        return self._client
                except OSError:
                    pass
        # No reusable client for this node -> (re)connect. Close any stale one first.
        if self._client is not None:
            self._close_quietly(self._client)
            self._client = None
        client = self._create_client(node.host, node.port)
        if hasattr(client, "connect"):
            client.connect()
        self._client = client
        self._client_node = key
        return client

    def _drop_client(self) -> None:
        """Discard the shared client after an unrecoverable error (caller holds the lock)."""
        if self._client is not None:
            self._close_quietly(self._client)
            self._client = None
            self._client_node = None

    @staticmethod
    def _close_quietly(client: Any) -> None:
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception as close_err:
                logger.debug("Ignoring TDX client close error: %s", close_err)

    def close(self) -> None:
        """Close the shared connection (graceful shutdown). Safe to call concurrently."""
        with self._client_lock:
            self._drop_client()

    def _fetch_index_page(
        self,
        client: Any,
        cat: int,
        code6: str,
        market: int,
        start_off: int,
        count: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch one page of INDEX bars via the index-safe decoder.

        `client.bars()` would route through tdxdata's stock `parse_bars_response`, which
        misaligns index bars (unconsumed 4-byte up/down_count tail). Instead we build the raw
        request, decompress, and decode with `parse_index_bars_response`. The payload is
        identical to the stock path's first 16 bytes (header) + body; we slice [16:] to drop
        the response header exactly as the stock decoder does.
        """
        from tdxdata.client import maybe_decompress
        from tdxdata.commands.bars import build_bars_req

        req_count = int(count) if count is not None else self._page_size
        payload = build_bars_req(cat, market, code6, start_off, req_count)
        # Send the request, then read exactly one length-delimited frame. The patched client
        # exposes its live socket as `.sock`; fall back to `_req` for unpatched/factory clients.
        if hasattr(client, "sock"):
            client.sock.sendall(payload)
            raw = fast_recv_tdx_frame(client.sock, timeout_sec=self._timeout)
        else:
            raw = client._req(payload)
        raw = maybe_decompress(raw)
        if len(raw) <= 18:
            return []
        return parse_index_bars_response(raw[16:], cat)

    def _estimate_first_page_size(self, start_date: date, end_date: date) -> int:
        """Size page 0 to the requested date span (avoids decoding 800 bars for a 15-day incremental pull)."""
        span_days = max(0, (end_date - start_date).days)
        if span_days > 300:
            return self._page_size
        return max(20, min(self._page_size, span_days + 15))

    def _fetch_symbol_history(
        self,
        client: Any,
        canon: str,
        start_date: date,
        end_date: date,
        max_pages: int,
    ) -> pd.DataFrame:
        """Fetch + decode daily history for ONE symbol over an EXPLICIT client.

        The caller owns `client` exclusively for the whole call, so no shared lock is needed
        here. Both the single-symbol path (`fetch_daily_raw`, passing the shared lock-guarded
        client) and the universe pools (`UniverseTdxPool`, `ProcessUniversePool`) funnel through
        this ONE method, keeping pagination + index/stock decode + cleaning in one place.
        """
        code6, _, _exch = canon.partition(".")
        market = market_code_int(canon)  # SZ=0, SH=1, BJ=2
        cat = FREQ_TO_CATEGORY["daily"]
        is_index = is_index_symbol(canon)

        pages: list[list[dict[str, Any]]] = []
        start_off = 0
        for page_idx in range(max_pages):
            cur_count = self._estimate_first_page_size(start_date, end_date) if page_idx == 0 else self._page_size
            if is_index:
                bars = self._fetch_index_page(client, cat, code6, market, start_off, count=cur_count)
            else:
                bars = client.bars(cat, code6, start=start_off, count=cur_count, market=market)
            if not bars:
                break
            pages.append(list(bars))
            start_off += len(bars)
            # Early stop once earliest bar is on or before start_date
            first_dt = str(bars[0].get("datetime", bars[0].get("date", "")))[:10]
            if first_dt and first_dt <= start_date.isoformat():
                break
            if len(bars) < cur_count:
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

    def fetch_daily_raw(self, symbol: str, start_date: date, end_date: date, max_pages: int = 8) -> pd.DataFrame:
        canon = to_canonical_symbol(symbol)
        last_err: Exception | None = None
        # Exclusive lock held for the ENTIRE multi-page fetch: only one request/response
        # conversation is ever in flight on the shared socket, so crossed responses (the only
        # real accuracy threat on a non-thread-safe TDX client) are structurally impossible.
        # This is the accuracy-first SINGLE-SOCKET path — ideal for a handful of symbols. For
        # universe-scale pulls (thousands), use `UniverseTdxPool` which shards across N nodes
        # (one dedicated socket per worker) to get real multi-connection parallelism.
        with self._client_lock:
            for node in self._pool.get_ordered_nodes():
                try:
                    # Reuse the shared persistent socket for this node (handshake amortized to
                    # ~zero across symbols); on failure drop it so the next node reconnects fresh.
                    client = self._connect_node(node)
                    return self._fetch_symbol_history(client, canon, start_date, end_date, max_pages)
                except Exception as exc:
                    last_err = exc
                    self._pool.mark_failure(node.host, node.port)
                    # Drop the possibly-poisoned shared socket so the next node reconnects fresh.
                    self._drop_client()
        raise ConnectionError(f"TdxDataFastAdapter failed on all pool nodes for {canon}: {last_err}")


class UniverseTdxPool:
    """Multi-node work-stealing universe puller (the Wyckoff `FastTdxPool` architecture).

    `TdxDataFastAdapter.fetch_daily_raw` is accuracy-perfect but caps throughput at ONE
    connection (exclusive per-fetch lock) — right for a handful of symbols, but a full
    5,200-stock universe pull then serializes on a single wire. The reference Wyckoff puller
    breaks that ceiling by giving each worker its OWN persistent socket to a DIFFERENT healthy
    node and sharding symbols across them via a shared work-stealing queue, so N nodes pull in
    parallel (measured on Wyckoff: 8 IPs pull the whole A-share daily universe in <50s).

    Design (mirrors `fast_tdx_pool.py`):
    - Pick the top-N lowest-latency HEALTHY nodes from the adapter's pool (N = worker count).
    - One worker per node, each owning ONE long-lived socket (a second connection to the same
      IP triggers server rate-limiting + GIL contention, so exactly one connection per node).
    - Shared `queue.Queue` of `(symbol, attempt)`; workers `get_nowait()` — work-stealing so a
      single slow/loaded node cannot strand the tail of the universe on itself.
    - Accuracy is preserved because each worker's socket is EXCLUSIVE to that worker for a whole
      multi-page fetch — no two threads ever share a socket, so crossed responses are impossible
      (the same guarantee the single-socket lock gives, achieved here by socket-ownership instead).
    - Circuit-break: N consecutive network errors -> stop pulling from that poisoned socket;
      failed symbols are re-queued (up to `max_retries`) so a healthy node picks them up.
    """

    def __init__(
        self,
        adapter: TdxDataFastAdapter,
        max_workers: int = 8,
        max_retries: int = 2,
        circuit_break_errors: int = 3,
    ) -> None:
        self._adapter = adapter
        self._max_workers = int(max_workers)
        self._max_retries = int(max_retries)
        self._circuit_break = int(circuit_break_errors)

    def _select_nodes(self, want: int) -> list[ServerNode]:
        """Top-`want` HEALTHY nodes (failures==0, probed latency) from the adapter's pool."""
        ordered = self._adapter._pool.get_ordered_nodes()
        healthy = [n for n in ordered if n.failures == 0 and n.latency_ms < 9999.0]
        return healthy[:want]

    def _build_worker_client(self, node: ServerNode) -> Any:
        """Open a dedicated persistent socket for ONE worker to `node` (fast-handshake)."""
        client = self._adapter._create_client(node.host, node.port)
        if hasattr(client, "connect"):
            client.connect()
        return client

    def fetch_universe_daily(
        self,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
        max_pages: int = 8,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Pull daily history for MANY symbols across N nodes in parallel (work-stealing).

        Returns a dict keyed by canonical symbol; a symbol that ultimately fails on every
        attempt maps to an EMPTY DataFrame (never raises), so the caller can keep going and
        count it failed. With 1 healthy node this degrades gracefully to a single connection
        (same throughput as the single-socket path); with N healthy nodes it scales ~N×.
        """
        canon_symbols = [to_canonical_symbol(s) for s in symbols]
        nodes = self._select_nodes(self._max_workers)
        if not nodes:
            raise ConnectionError("UniverseTdxPool: no healthy TDX nodes available")

        work_q: queue.Queue = queue.Queue()
        for sym in canon_symbols:
            work_q.put((sym, 0))
        results: dict[str, pd.DataFrame] = {}
        results_lock = threading.Lock()
        total = len(canon_symbols)
        completed = {"n": 0}

        def _tick() -> None:
            if progress is not None:
                with results_lock:
                    done = completed["n"]
            else:
                return
            progress(done, total)

        def worker(node: ServerNode) -> None:
            try:
                client = self._build_worker_client(node)
            except Exception:
                # Cannot even connect to this node -> mark it and let the others (work-stealing)
                # drain the whole queue; this worker contributes nothing.
                self._adapter._pool.mark_failure(node.host, node.port)
                return
            consecutive_errors = 0
            try:
                while True:
                    try:
                        sym, attempt = work_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        df = self._adapter._fetch_symbol_history(client, sym, start_date, end_date, max_pages)
                        with results_lock:
                            results[sym] = df
                            completed["n"] += 1
                        consecutive_errors = 0  # a clean fetch resets the breaker
                        _tick()
                    except Exception:
                        consecutive_errors += 1
                        if attempt < self._max_retries:
                            work_q.put((sym, attempt + 1))  # re-queue for another (healthy) node
                        else:
                            with results_lock:
                                results[sym] = pd.DataFrame()  # give up -> empty frame
                                completed["n"] += 1
                            _tick()
                        if consecutive_errors >= self._circuit_break:
                            # Poisoned socket -> abandon it. Already re-queued/gave-up this symbol;
                            # remaining queue items are picked up by other workers (or drained below).
                            return
            finally:
                self._adapter._close_quietly(client)

        with ThreadPoolExecutor(max_workers=len(nodes)) as ex:
            futures = [ex.submit(worker, node) for node in nodes]
            for fut in as_completed(futures):
                fut.result()  # surface any unexpected worker crash
        # Drain any symbols stranded when every worker circuit-broke before reaching them.
        for sym in canon_symbols:
            if sym not in results:
                results[sym] = pd.DataFrame()
        return results

    def fetch_universe_quotes(
        self,
        symbols: Sequence[str],
        batch_size: int = 60,
    ) -> dict[str, dict[str, Any]]:
        """Pull real-time quotes for MANY symbols across N nodes in parallel (60-80 per packet).

        Mirrors Wyckoff `FastTdxPool.fetch_universe_quotes`: packs up to 80 stocks into a single
        TDX quotes packet (~88 packets for the entire 5,200-stock A-share market), turning a
        ~200s per-symbol loop into a ~2-6s burst. Returns `{canon_symbol: quote_dict}`.
        """
        from tdxdata.commands.quotes import build_quotes_req

        if not symbols:
            return {}
        nodes = self._select_nodes(self._max_workers)
        if not nodes:
            raise ConnectionError("UniverseTdxPool: no healthy TDX nodes available for quotes")

        eff_batch = max(1, min(int(batch_size), 80))
        items: list[tuple[str, int, str]] = []
        for raw_sym in symbols:
            canon = to_canonical_symbol(raw_sym)
            code6, _, _exch = canon.partition(".")
            items.append((canon, market_code_int(canon), code6))

        work_q: queue.Queue = queue.Queue()
        num_batches = 0
        for idx in range(0, len(items), eff_batch):
            work_q.put((items[idx : idx + eff_batch], 0))
            num_batches += 1

        worker_nodes = nodes[: min(len(nodes), max(1, num_batches))]
        results: dict[str, dict[str, Any]] = {}
        results_lock = threading.Lock()

        def quote_worker(node: ServerNode) -> None:
            try:
                client = self._build_worker_client(node)
            except Exception:
                self._adapter._pool.mark_failure(node.host, node.port)
                return
            consecutive_errors = 0
            try:
                while True:
                    try:
                        batch_items, attempt = work_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        pairs = [(mkt, code6) for _canon, mkt, code6 in batch_items]
                        raw_resp = client._req(build_quotes_req(pairs), secs=self._adapter._timeout)
                        parsed_list = parse_batch_quotes_response(raw_resp)
                        by_key = {(q["market"], q["code"]): q for q in parsed_list}
                        with results_lock:
                            for canon, mkt, code6 in batch_items:
                                item = by_key.get((mkt, code6))
                                if item is not None:
                                    results[canon] = item
                        if not parsed_list and attempt < self._max_retries:
                            work_q.put((batch_items, attempt + 1))
                        consecutive_errors = 0
                    except Exception:
                        consecutive_errors += 1
                        if attempt < self._max_retries:
                            work_q.put((batch_items, attempt + 1))
                        if consecutive_errors >= self._circuit_break:
                            return
            finally:
                self._adapter._close_quietly(client)

        with ThreadPoolExecutor(max_workers=len(worker_nodes)) as ex:
            futures = [ex.submit(quote_worker, node) for node in worker_nodes]
            for fut in as_completed(futures):
                fut.result()
        return results

    def fetch_universe_xdxr(self, symbols: Sequence[str]) -> pd.DataFrame:
        """Pull raw GBBQ/XDXR records (`0x000f`) across healthy nodes in raw 8-column contract."""
        from tdxdata.client import maybe_decompress
        from tdxdata.commands.xdxr import build_xdxr_req, parse_xdxr

        cols = ["code", "market", "date", "category", "cash_div", "split_ratio", "rights_ratio", "rights_price"]
        if not symbols:
            return pd.DataFrame(columns=cols)
        nodes = self._select_nodes(self._max_workers)
        if not nodes:
            raise ConnectionError("UniverseTdxPool: no healthy TDX nodes available for xdxr")

        work_q: queue.Queue = queue.Queue()
        for raw_sym in symbols:
            canon = to_canonical_symbol(raw_sym)
            code6, _, _exch = canon.partition(".")
            work_q.put((market_code_int(canon), code6, 0))

        rows: list[dict[str, Any]] = []
        rows_lock = threading.Lock()

        def xdxr_worker(node: ServerNode) -> None:
            try:
                client = self._build_worker_client(node)
            except Exception:
                self._adapter._pool.mark_failure(node.host, node.port)
                return
            consecutive_errors = 0
            try:
                while True:
                    try:
                        mkt, code6, attempt = work_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        raw_resp = client._req(build_xdxr_req(mkt, code6), secs=self._adapter._timeout)
                        dec = maybe_decompress(raw_resp)
                        recs = parse_xdxr(dec[16:]) if len(dec) > 16 else []
                        if recs:
                            parsed_rows = [
                                {
                                    "code": str(r.get("code", code6)).zfill(6),
                                    "market": int(r.get("market", mkt)),
                                    "date": int(r.get("date", 0)),
                                    "category": int(r.get("category", 0)),
                                    "cash_div": float(r.get("fenhong", 0.0) or 0.0),
                                    "split_ratio": float(r.get("songzhuangu", 0.0) or 0.0),
                                    "rights_ratio": float(r.get("peigu", 0.0) or 0.0),
                                    "rights_price": float(r.get("peigujia", 0.0) or 0.0),
                                }
                                for r in recs
                            ]
                            with rows_lock:
                                rows.extend(parsed_rows)
                        consecutive_errors = 0
                    except Exception:
                        consecutive_errors += 1
                        if attempt < self._max_retries:
                            work_q.put((mkt, code6, attempt + 1))
                        if consecutive_errors >= self._circuit_break:
                            return
            finally:
                self._adapter._close_quietly(client)

        with ThreadPoolExecutor(max_workers=len(nodes)) as ex:
            futures = [ex.submit(xdxr_worker, node) for node in nodes]
            for fut in as_completed(futures):
                fut.result()
        return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)


def parse_batch_quotes_response(raw_resp: bytes) -> list[dict[str, Any]]:
    """Decode a multi-stock TDX quotes frame (1..80 stocks per packet).

    Ported from Wyckoff `FastTdxPool.parse_batch_quotes_response`:
    - Decompresses payload via `maybe_decompress`.
    - Supports arbitrary batch counts (bypassing `tdxdata.parse_quotes` single-stock limits).
    - Converts `vol` (hands) to `volume_shares` (`* 100.0`) and flags `is_suspended` when
      `price <= 0` or `vol <= 0`.
    """
    from tdxdata.client import maybe_decompress
    from tdxdata.commands.quotes import get_price

    if not raw_resp or len(raw_resp) < 20:
        return []
    dec = maybe_decompress(raw_resp)
    if len(dec) < 20:
        return []

    b = dec[18:]
    if len(b) < 11:
        return []
    (num_stock,) = struct.unpack("<H", b[0:2])
    if num_stock <= 0 or num_stock > 200:
        return []

    pos = 2
    out: list[dict[str, Any]] = []
    for _ in range(num_stock):
        if pos + 9 > len(b):
            break
        market, code_bytes, _active1 = struct.unpack("<B6sH", b[pos : pos + 9])
        pos += 9
        code_str = code_bytes.decode("ascii", errors="ignore").strip("\x00").zfill(6)

        price_base, pos = get_price(b, pos)
        lc_diff, pos = get_price(b, pos)
        op_diff, pos = get_price(b, pos)
        hi_diff, pos = get_price(b, pos)
        lo_diff, pos = get_price(b, pos)
        _rev0, pos = get_price(b, pos)
        _rev1, pos = get_price(b, pos)
        vol, pos = get_price(b, pos)
        cur_vol, pos = get_price(b, pos)
        if pos + 4 > len(b):
            break
        (amount_raw,) = struct.unpack("<f", b[pos : pos + 4])
        pos += 4
        _s_vol, pos = get_price(b, pos)
        _b_vol, pos = get_price(b, pos)
        _, pos = get_price(b, pos)
        _, pos = get_price(b, pos)

        bids: list[float] = []
        asks: list[float] = []
        bid_vols: list[int] = []
        ask_vols: list[int] = []
        for _ in range(5):
            bd, pos = get_price(b, pos)
            aq, pos = get_price(b, pos)
            bv, pos = get_price(b, pos)
            av, pos = get_price(b, pos)
            bids.append(round((price_base + bd) / 100.0, 4))
            asks.append(round((price_base + aq) / 100.0, 4))
            bid_vols.append(int(bv))
            ask_vols.append(int(av))

        pos += 2
        for _ in range(4):
            _, pos = get_price(b, pos)
        pos += 4

        price = round(price_base / 100.0, 4)
        last_close = round((price_base + lc_diff) / 100.0, 4)
        open_px = round((price_base + op_diff) / 100.0, 4)
        high_px = round((price_base + hi_diff) / 100.0, 4)
        low_px = round((price_base + lo_diff) / 100.0, 4)
        vol_hands = int(vol)
        volume_shares = float(vol_hands) * 100.0
        is_suspended = (price <= 0.0) or (vol_hands <= 0)
        exch = "SH" if market == 1 else ("BJ" if market == 2 else "SZ")
        out.append(
            {
                "market": int(market),
                "code": code_str,
                "symbol": f"{code_str}.{exch}",
                "price": price,
                "last_close": last_close,
                "open": open_px,
                "high": high_px,
                "low": low_px,
                "vol": vol_hands,
                "cur_vol": int(cur_vol),
                "volume_shares": volume_shares,
                "amount": float(amount_raw),
                "bid": bids,
                "ask": asks,
                "bid_vol": bid_vols,
                "ask_vol": ask_vols,
                "is_suspended": is_suspended,
            }
        )
    return out


_CANON_BAR_COLS: tuple[str, ...] = ("date", "open", "high", "low", "close", "volume", "amount", "symbol")


def _encode_frames_to_arrow_ipc(frames: list[pd.DataFrame]) -> bytes:
    """Concatenate worker frames in RAM and serialize as one zero-pickle Arrow IPC stream."""
    if not frames:
        return b""
    import pyarrow as pa
    import pyarrow.ipc as pa_ipc

    shard = pd.concat(frames, ignore_index=True)
    shard = shard[list(_CANON_BAR_COLS)].copy()
    shard["date"] = pd.to_datetime(shard["date"])
    for col in ("open", "high", "low", "close", "volume", "amount"):
        shard[col] = pd.to_numeric(shard[col], errors="coerce").astype("float64")
    shard["symbol"] = shard["symbol"].astype(str)
    table = pa.Table.from_pandas(shard, preserve_index=False)
    sink = pa.BufferOutputStream()
    with pa_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def _decode_arrow_ipc_shards(buffers: Sequence[bytes]) -> pd.DataFrame:
    """Merge in-memory worker Arrow IPC buffers into one consolidated DataFrame."""
    import pyarrow as pa
    import pyarrow.ipc as pa_ipc

    tables: list[pa.Table] = []
    for buf in buffers:
        if not buf:
            continue
        with pa_ipc.open_stream(pa.py_buffer(buf)) as reader:
            tables.append(reader.read_all())
    if not tables:
        return pd.DataFrame(columns=list(_CANON_BAR_COLS))
    merged = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
    df = merged.to_pandas()
    df["date"] = pd.to_datetime(df["date"])
    return df


def _process_worker(
    worker_idx: int,
    node_tuples: list[tuple[str, str, int]],
    work_q: Any,
    done_q: Any,
    start_date: date,
    end_date: date,
    timeout_sec: float,
    page_size: int,
    max_pages: int,
    client_factory: Callable[[str, int, float], Any] | None = None,
) -> tuple[bytes, list[str]]:
    """Work-stealing multiprocess worker returning one in-memory Arrow IPC shard.

    Each worker rotates `node_tuples` by `worker_idx` so every worker binds its primary long-lived
    socket to a DISTINCT node IP (avoiding same-IP concurrency throttles), keeps its fetched frames
    in worker RAM, and emits a single Arrow IPC stream instead of pickling hundreds of tiny
    DataFrames across IPC.
    """
    rotated = node_tuples[worker_idx:] + node_tuples[:worker_idx]
    pool = HAConnectionPool(nodes=[ServerNode(nm, host, port, latency_ms=1.0) for nm, host, port in rotated])
    adapter = TdxDataFastAdapter(pool=pool, timeout_sec=timeout_sec, page_size=page_size, client_factory=client_factory)
    frames: list[pd.DataFrame] = []
    failed: list[str] = []
    try:
        while True:
            try:
                chunk = work_q.get_nowait()
            except queue.Empty:
                break
            for sym in chunk:
                try:
                    df = adapter.fetch_daily_raw(sym, start_date, end_date, max_pages)
                    if df is not None and not df.empty:
                        frames.append(df)
                    else:
                        failed.append(sym)
                except Exception:
                    failed.append(sym)
            if done_q is not None:
                done_q.put(len(chunk))
    finally:
        adapter.close()
    return _encode_frames_to_arrow_ipc(frames), failed


class ProcessUniversePool:
    """Multiprocess work-stealing universe puller (GIL-free + Arrow IPC + cross-node failover).

    Each worker process runs on its own core with NO shared GIL contention for decode+clean+validate,
    binds its primary persistent socket to a DISTINCT healthy IP, steals micro-chunks from a shared
    queue, and streams its shard back in memory via Arrow IPC. Falls back to `UniverseTdxPool`
    when `max_workers <= 1` or <= 1 node is alive.
    """

    def __init__(
        self,
        adapter: TdxDataFastAdapter,
        max_workers: int = 12,
        timeout_sec: float = 3.0,
        page_size: int = 800,
    ) -> None:
        self._adapter = adapter
        self._max_workers = int(max_workers)
        self._timeout = float(timeout_sec)
        self._page_size = int(page_size)

    def _select_nodes(self, want: int) -> list[ServerNode]:
        ordered = self._adapter._pool.get_ordered_nodes()
        healthy = [n for n in ordered if n.failures == 0 and n.latency_ms < 9999.0]
        return healthy[:want]

    def fetch_universe_table(
        self,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
        max_pages: int = 8,
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[pd.DataFrame, list[str]]:
        """Pull daily history into ONE consolidated in-memory DataFrame + failed-symbol list."""
        import os

        canon_symbols = [to_canonical_symbol(s) for s in symbols]
        if not canon_symbols:
            return pd.DataFrame(columns=list(_CANON_BAR_COLS)), []
        nodes = self._select_nodes(self._max_workers)
        n = len(nodes)
        if n <= 1 or len(canon_symbols) <= 1:
            threaded = UniverseTdxPool(adapter=self._adapter, max_workers=max(1, n))
            by_sym = threaded.fetch_universe_daily(canon_symbols, start_date, end_date, max_pages, progress)
            parts = [df for df in by_sym.values() if df is not None and not df.empty]
            failed = [s for s in canon_symbols if s not in by_sym or by_sym[s].empty]
            combined = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=list(_CANON_BAR_COLS))
            return combined, failed

        n_procs = min(n, len(canon_symbols), max(1, os.cpu_count() or n))
        node_tuples = [(nd.name, nd.host, nd.port) for nd in nodes]
        total = len(canon_symbols)
        chunk_size = 1 if total <= n_procs * 2 else max(1, min(20, total // (n_procs * 4)))
        client_factory = self._adapter._client_factory

        ipc_buffers: list[bytes] = []
        failed_set: set[str] = set()
        done_n = 0
        with multiprocessing.Manager() as mgr:
            work_q = mgr.Queue()
            done_q = mgr.Queue() if progress is not None else None
            for i in range(0, total, chunk_size):
                work_q.put(canon_symbols[i : i + chunk_size])

            with ProcessPoolExecutor(max_workers=n_procs) as ex:
                futures = [
                    ex.submit(
                        _process_worker,
                        idx,
                        node_tuples,
                        work_q,
                        done_q,
                        start_date,
                        end_date,
                        self._timeout,
                        self._page_size,
                        max_pages,
                        client_factory,
                    )
                    for idx in range(n_procs)
                ]
                if done_q is not None and progress is not None:
                    while not all(f.done() for f in futures):
                        try:
                            inc = done_q.get(timeout=0.05)
                            done_n += inc
                            progress(done_n, total)
                        except queue.Empty:
                            pass
                    while True:
                        try:
                            done_n += done_q.get_nowait()
                            progress(done_n, total)
                        except queue.Empty:
                            break
                for fut in as_completed(futures):
                    buf, shard_failed = fut.result()
                    if buf:
                        ipc_buffers.append(buf)
                    failed_set.update(shard_failed)

        combined = _decode_arrow_ipc_shards(ipc_buffers)
        present_syms = set(combined["symbol"].unique()) if not combined.empty else set()
        failed_list = [s for s in canon_symbols if s in failed_set or s not in present_syms]
        return combined, failed_list

    def fetch_universe_daily(
        self,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
        max_pages: int = 8,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, pd.DataFrame]:
        canon_symbols = [to_canonical_symbol(s) for s in symbols]
        combined, _failed = self.fetch_universe_table(canon_symbols, start_date, end_date, max_pages, progress)
        results: dict[str, pd.DataFrame] = {}
        if not combined.empty:
            for sym, grp in combined.groupby("symbol", sort=False):
                results[str(sym)] = grp.reset_index(drop=True)
        for sym in canon_symbols:
            if sym not in results:
                results[sym] = pd.DataFrame()
        return results
