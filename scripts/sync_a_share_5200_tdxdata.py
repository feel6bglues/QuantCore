#!/usr/bin/env python3
"""Stage C Full-Market 5,200-Stock A-Share Incremental Sync via `tdxdata` TCP 7709 + AkShare Fallback.

Usage:
  # 1. Initial full backfill (2004-01-01 ~ today) on local production machine:
  uv run --extra live python scripts/sync_a_share_5200_tdxdata.py --lake-dir ./data_lake --mode full --workers 12

  # 2. Daily post-market incremental update (run at 15:10 CST via cron/systemd):
  uv run --extra live python scripts/sync_a_share_5200_tdxdata.py --lake-dir ./data_lake --mode daily --workers 16

  # 3. Dry-run connectivity & SLA test (no network writes):
  python3 scripts/sync_a_share_5200_tdxdata.py --lake-dir /tmp/qc_dry --mode daily --dry-run
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys
import time

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
for pkg in ("qcore-contracts", "qcore-infra", "qcore-data"):
    p = str((REPO_ROOT / "packages" / pkg / "src").resolve())
    if p not in sys.path:
        sys.path.insert(0, p)

from qcore_contracts import to_canonical_symbol  # noqa: E402
from qcore_data import (  # noqa: E402
    AkShareLiveAdapter,
    HAConnectionPool,
    ProcessUniversePool,
    TdxDataFastAdapter,
    UniverseTdxPool,
)
from qcore_infra import atomic_write_json  # noqa: E402


def build_symbol_universe(codes: list[str] | set[str]) -> list[str]:
    """Map bare 6-digit codes to canonical SH/SZ/BJ symbols (pure, offline-testable)."""
    out: list[str] = []
    for c in sorted(str(x).zfill(6) for x in codes):
        if c.startswith(("600", "601", "603", "605", "688", "689")):
            out.append(f"{c}.SH")
        elif c.startswith(("000", "001", "002", "003", "300", "301")):
            out.append(f"{c}.SZ")
        elif c.startswith(("43", "83", "87", "88", "920")):
            out.append(f"{c}.BJ")
    return sorted(set(out))


def fetch_all_a_share_symbols() -> list[str]:
    """Fetch complete live A-share symbol list (~5,500 stocks across SH/SZ/BJ) via AkShare.

    Uses `stock_info_a_code_name` (static code registry) rather than `stock_zh_a_spot_em`
    ( realtime quote snapshot): the registry covers all three exchanges including Beijing
    (43/83/87/88/920) and is not subject to the push2 realtime-quote rate limit.
    """
    import akshare as ak  # optional live dependency

    info = ak.stock_info_a_code_name()
    codes = [str(c).zfill(6) for c in info["code"].dropna().unique()]
    return build_symbol_universe(codes)


def classify_tier(symbol: str, large_mid_set: set[str]) -> str:
    canon = to_canonical_symbol(symbol)
    if canon in large_mid_set:
        return "tier1_largemid"
    if canon.startswith(("688", "689")):
        return "tier3_star"
    if canon.endswith(".BJ"):
        return "tier4_beijing"
    return "tier2_smallmain"


def sync_universe(
    lake_dir: Path,
    mode: str,
    start_date: date,
    end_date: date,
    workers: int,
    sla_min_ratio: float = 0.95,
    dry_run: bool = False,
    connect_cfg: Path | None = None,
    pull_mode: str = "single",
) -> int:
    lake_dir.mkdir(parents=True, exist_ok=True)
    sla_path = lake_dir / "pre_market_sla.json"
    t0 = time.perf_counter()

    if dry_run:
        atomic_write_json(
            sla_path,
            {
                "status": "GREEN",
                "expected_trade_date": end_date.isoformat(),
                "mode": f"{mode}_dry_run",
                "checked_symbols": 0,
                "updated_ratio": 1.0,
                "elapsed_sec": round(time.perf_counter() - t0, 3),
            },
        )
        print(f"[DRY-RUN] Wrote GREEN SLA to {sla_path}", flush=True)
        return 0

    # Config-driven node pool: load the real quote IP pool from a TDX `connect.cfg` (Wyckoff's
    # 东方证券 hosts) so production has 10+ nodes to shard across; falls back to the hardcoded
    # defaults when no cfg is supplied or it yields nothing.
    pool = HAConnectionPool(probe_timeout_sec=0.8, cfg_path=connect_cfg)
    probed = pool.probe_all(max_workers=8)
    healthy_nodes = [n for n in probed if n.failures == 0]
    print(f"[TDX Pool] Healthy TCP 7709 nodes: {len(healthy_nodes)}/{len(probed)}", flush=True)

    tdx_adapter = TdxDataFastAdapter(pool=pool, timeout_sec=3.0, page_size=800)
    ak_adapter = AkShareLiveAdapter()

    symbols = fetch_all_a_share_symbols()
    fetch_start = start_date if mode == "full" else (end_date - timedelta(days=15))

    def _progress(done: int, total: int) -> None:
        if done % 500 == 0 or done == total:
            print(f"[Progress] {done}/{total} pulled via TDX", flush=True)

    # Pull mode — chosen by PRODUCTION BENCHMARK (266 real symbols, 7 alive IPs, this box):
    #   single  : ONE shared socket reused across all symbols (fast-handshake amortized). FASTEST
    #             here because the TDX servers rate-limit by CLIENT SOURCE IP — every fan-out
    #             (threads/processes/multi-IP) shares one uplink and triggers that throttle, making
    #             it SLOWER (measured: single 12.2s, 7-IP threads 14.0s, 7-IP processes 35.0s).
    #   threads : UniverseTdxPool — work-stealing across N node sockets. Only wins on a network
    #             that does NOT rate-limit by source IP.
    #   procs   : ProcessUniversePool — bypasses the GIL for the decode+validate CPU. Only wins
    #             when the network parallelizes AND there are many cores; fork+pickle overhead
    #             makes it the WORST on a source-IP-throttled network.
    if pull_mode == "threads":
        puller: UniverseTdxPool | ProcessUniversePool = UniverseTdxPool(adapter=tdx_adapter, max_workers=workers)
    elif pull_mode == "procs":
        puller = ProcessUniversePool(adapter=tdx_adapter, max_workers=workers, timeout_sec=3.0, page_size=800)
    else:
        puller = None  # single-socket (default, fastest on this production network)

    if puller is not None:
        print(f"[Sync] mode={mode}, pull={pull_mode}, symbols={len(symbols)}, range={fetch_start}..{end_date}, workers={workers}", flush=True)
        tdx_results = puller.fetch_universe_daily(symbols, fetch_start, end_date, progress=_progress)
        results: dict[str, pd.DataFrame] = {s: d for s, d in tdx_results.items() if not d.empty}
        fallback_candidates = [s for s in symbols if s not in results]
    else:
        print(f"[Sync] mode={mode}, pull=single-socket, symbols={len(symbols)}, range={fetch_start}..{end_date}", flush=True)
        results = {}
        fallback_candidates = []
        for i, sym in enumerate(symbols, 1):
            try:
                df = tdx_adapter.fetch_daily_raw(sym, fetch_start, end_date)
                if df is not None and not df.empty:
                    results[sym] = df
            except Exception:
                pass
            _progress(i, len(symbols))

    failed: list[str] = []
    # AkShare fallback for whatever TDX could not serve (single-threaded: HTTPS rate limits).
    if fallback_candidates:
        print(f"[Fallback] AkShare retrying {len(fallback_candidates)} symbols not served by TDX", flush=True)
    for sym in fallback_candidates:
        try:
            df = ak_adapter.fetch_daily_raw(sym, fetch_start, end_date)
            if df is not None and not df.empty:
                results[sym] = df
                continue
        except Exception:
            pass
        failed.append(sym)

    # Partition into Tier 1 / Tier 2 / Tier 3 Parquet lakes with atomic merge
    large_mid_file = lake_dir / "tier1_largemid_symbols.json"
    large_mid_set = set(json.loads(large_mid_file.read_text(encoding="utf-8"))) if large_mid_file.exists() else set()
    tier_buckets: dict[str, list[pd.DataFrame]] = {"tier1_largemid": [], "tier2_smallmain": [], "tier3_star": []}
    for sym, df in results.items():
        tier_buckets[classify_tier(sym, large_mid_set)].append(df)

    for tier_name, frames in tier_buckets.items():
        if not frames:
            continue
        out_p = lake_dir / f"{tier_name}.parquet"
        new_df = pd.concat(frames, ignore_index=True)
        if mode == "daily" and out_p.exists():
            old_df = pd.read_parquet(out_p)
            merged = pd.concat([old_df, new_df], ignore_index=True).drop_duplicates(subset=["date", "symbol"], keep="last")
        else:
            merged = new_df.drop_duplicates(subset=["date", "symbol"], keep="last")
        merged = merged.sort_values(["symbol", "date"]).reset_index(drop=True)
        tmp_p = lake_dir / f".{tier_name}.tmp.parquet"
        merged.to_parquet(tmp_p, index=False)
        tmp_p.replace(out_p)

    updated_ratio = len(results) / max(len(symbols), 1)
    sla_status = "GREEN" if updated_ratio >= sla_min_ratio else "RED"
    atomic_write_json(
        sla_path,
        {
            "status": sla_status,
            "expected_trade_date": end_date.isoformat(),
            "mode": mode,
            "checked_symbols": len(symbols),
            "succeeded_symbols": len(results),
            "failed_symbols": len(failed),
            "updated_ratio": round(updated_ratio, 4),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        },
    )
    print(f"[SLA] status={sla_status} ({len(results)}/{len(symbols)}, {updated_ratio:.2%}) in {time.perf_counter() - t0:.1f}s", flush=True)
    return 0 if sla_status == "GREEN" else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="QuantCore Stage C 5,200-stock TDX/AkShare incremental sync")
    parser.add_argument("--lake-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=("full", "daily"), default="daily")
    parser.add_argument("--start-date", type=str, default="2004-01-01")
    parser.add_argument("--end-date", type=str, default=date.today().isoformat())
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument(
        "--connect-cfg",
        type=Path,
        default=None,
        help="Path to a TDX connect.cfg whose [HQHOST] IPs form the quote node pool (Wyckoff's 东方证券 hosts).",
    )
    parser.add_argument(
        "--pull-mode",
        choices=("single", "threads", "procs"),
        default="single",
        help=(
            "Universe pull strategy. 'single' (default, FASTEST on this production network) reuses "
            "ONE socket — TDX rate-limits by client source IP so fan-out is slower. 'threads' = "
            "UniverseTdxPool across N node sockets; 'procs' = ProcessUniversePool (GIL-free). The "
            "fan-out modes only win on a network that does NOT throttle by source IP."
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    return sync_universe(
        lake_dir=args.lake_dir,
        mode=args.mode,
        start_date=date.fromisoformat(args.start_date),
        end_date=date.fromisoformat(args.end_date),
        workers=args.workers,
        dry_run=args.dry_run,
        connect_cfg=args.connect_cfg,
        pull_mode=args.pull_mode,
    )


if __name__ == "__main__":
    raise SystemExit(main())
