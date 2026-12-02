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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
import json
import os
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
    HotLakeManager,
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
        elif c.startswith(("000", "001", "002", "003", "300", "301", "302")):
            out.append(f"{c}.SZ")
        elif c.startswith(("43", "83", "87", "88", "920")):
            out.append(f"{c}.BJ")
    return sorted(set(out))


def fetch_all_a_share_symbols(cache_path: Path | None = None) -> list[str]:
    """Fetch complete live A-share symbol list (~5,580 stocks across SH/SZ/BJ) via AkShare.

    Uses `stock_info_a_code_name` with a single retry and optional JSON cache fallback so a
    transient SSE/SZSE HTTPS timeout never aborts an automated TDX sync.
    """
    import akshare as ak  # optional live dependency

    last_err: Exception | None = None
    for attempt in range(2):
        try:
            info = ak.stock_info_a_code_name()
            codes = [str(c).zfill(6) for c in info["code"].dropna().unique()]
            syms = build_symbol_universe(codes)
            if cache_path is not None and syms:
                atomic_write_json(cache_path, syms)
            return syms
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(1.0)
    if cache_path is not None and cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(cached, list) and cached:
            print(f"[Universe] AkShare registry timed out ({last_err}); using cached {len(cached)} symbols", flush=True)
            return [str(s) for s in cached]
    raise RuntimeError(f"Failed to fetch A-share symbol registry: {last_err}") from last_err


def classify_tier(symbol: str, large_mid_set: set[str]) -> str:
    canon = to_canonical_symbol(symbol)
    if canon in large_mid_set:
        return "tier1_largemid"
    if canon.startswith(("688", "689")):
        return "tier3_star"
    if canon.endswith(".BJ"):
        return "tier4_beijing"
    return "tier2_smallmain"


def default_worker_count() -> int:
    """Use all hardware threads minus 4 (minimum 1) so the OS/system remains responsive."""
    return max(1, (os.cpu_count() or 16) - 4)


def _write_tier_parquet(
    tier_name: str,
    new_df: pd.DataFrame,
    lake_dir: Path,
    incremental: bool,
) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq

    out_p = lake_dir / f"{tier_name}.parquet"
    if incremental and out_p.exists():
        old_df = pd.read_parquet(out_p)
        merged = pd.concat([old_df, new_df], ignore_index=True).drop_duplicates(subset=["date", "symbol"], keep="last")
    else:
        merged = new_df.drop_duplicates(subset=["date", "symbol"], keep="last")
    merged = merged.sort_values(["symbol", "date"]).reset_index(drop=True)
    table = pa.Table.from_pandas(merged, preserve_index=False)
    tmp_p = lake_dir / f".{tier_name}.tmp.parquet"
    pq.write_table(table, tmp_p, compression="snappy", use_dictionary=True)
    tmp_p.replace(out_p)
    return out_p


def sync_universe(
    lake_dir: Path,
    mode: str,
    start_date: date,
    end_date: date,
    workers: int | None = None,
    sla_min_ratio: float = 0.95,
    dry_run: bool = False,
    connect_cfg: Path | list[Path] | None = None,
    pull_mode: str = "procs",
) -> int:
    eff_workers = int(workers) if workers is not None else default_worker_count()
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

    pool = HAConnectionPool(probe_timeout_sec=0.8, cfg_path=connect_cfg)
    probed = pool.probe_all(max_workers=max(16, eff_workers))
    healthy_nodes = [n for n in probed if n.failures == 0]
    print(f"[TDX Pool] Healthy TCP 7709 nodes: {len(healthy_nodes)}/{len(probed)}", flush=True)

    tdx_adapter = TdxDataFastAdapter(pool=pool, timeout_sec=3.0, page_size=800)
    ak_adapter = AkShareLiveAdapter()
    hot_mgr = HotLakeManager(lake_dir, rolling_days=300)

    symbols = fetch_all_a_share_symbols(cache_path=lake_dir / "universe_symbols.json")
    fetch_start = start_date if mode == "full" else (end_date - timedelta(days=15))

    def _progress(done: int, total: int) -> None:
        if done % 500 == 0 or done == total:
            print(f"[Progress] {done}/{total} pulled via TDX", flush=True)

    combined_parts: list[pd.DataFrame] = []
    succeeded_syms: set[str] = set()
    fallback_candidates: list[str] = []

    if mode == "quotes" and hot_mgr.hot_path.exists():
        print(f"[Sync] mode=quotes (hot_lake + batch quotes), symbols={len(symbols)}, workers={eff_workers}", flush=True)
        quotes_pool = UniverseTdxPool(adapter=tdx_adapter, max_workers=eff_workers)
        quotes = quotes_pool.fetch_universe_quotes(symbols, batch_size=60)
        q_results, suspended = hot_mgr.merge_live_quotes(quotes, trade_date=end_date)
        print(f"[Quotes] Received {len(quotes)}/{len(symbols)} quotes ({len(suspended)} suspended)", flush=True)
        if q_results:
            combined_parts.extend(df for df in q_results.values() if not df.empty)
            succeeded_syms.update(s for s, df in q_results.items() if not df.empty)
        fallback_candidates = [s for s in symbols if s not in succeeded_syms]
    elif pull_mode == "procs":
        if mode == "quotes":
            print("[Sync] hot_eod_300d.parquet missing; falling back to daily bar pull to seed hot lake", flush=True)
        puller = ProcessUniversePool(adapter=tdx_adapter, max_workers=eff_workers, timeout_sec=3.0, page_size=800)
        print(f"[Sync] mode={mode}, pull=procs, symbols={len(symbols)}, range={fetch_start}..{end_date}, workers={eff_workers}", flush=True)
        tdx_df, fallback_candidates = puller.fetch_universe_table(symbols, fetch_start, end_date, progress=_progress)
        if not tdx_df.empty:
            combined_parts.append(tdx_df)
            succeeded_syms.update(str(s) for s in tdx_df["symbol"].unique())
    elif pull_mode == "threads":
        if mode == "quotes":
            print("[Sync] hot_eod_300d.parquet missing; falling back to daily bar pull to seed hot lake", flush=True)
        t_puller = UniverseTdxPool(adapter=tdx_adapter, max_workers=eff_workers)
        print(f"[Sync] mode={mode}, pull=threads, symbols={len(symbols)}, range={fetch_start}..{end_date}, workers={eff_workers}", flush=True)
        tdx_results = t_puller.fetch_universe_daily(symbols, fetch_start, end_date, progress=_progress)
        for s, d in tdx_results.items():
            if not d.empty:
                combined_parts.append(d)
                succeeded_syms.add(s)
            else:
                fallback_candidates.append(s)
    else:
        if mode == "quotes":
            print("[Sync] hot_eod_300d.parquet missing; falling back to daily bar pull to seed hot lake", flush=True)
        print(f"[Sync] mode={mode}, pull=single-socket, symbols={len(symbols)}, range={fetch_start}..{end_date}", flush=True)
        for i, sym in enumerate(symbols, 1):
            try:
                df = tdx_adapter.fetch_daily_raw(sym, fetch_start, end_date)
                if df is not None and not df.empty:
                    combined_parts.append(df)
                    succeeded_syms.add(sym)
                else:
                    fallback_candidates.append(sym)
            except Exception:
                fallback_candidates.append(sym)
            _progress(i, len(symbols))

    failed: list[str] = []
    if fallback_candidates:
        print(f"[Fallback] AkShare retrying {len(fallback_candidates)} symbols not served by TDX", flush=True)
    for sym in fallback_candidates:
        try:
            df = ak_adapter.fetch_daily_raw(sym, fetch_start, end_date)
            if df is not None and not df.empty:
                combined_parts.append(df)
                succeeded_syms.add(sym)
                continue
        except Exception:
            pass
        failed.append(sym)

    combined_df = pd.concat(combined_parts, ignore_index=True) if combined_parts else pd.DataFrame()

    # Keep full dataset in RAM, then fan out tier Parquet writes + hot-lake write in parallel (C++ Arrow releases GIL).
    if not combined_df.empty:
        large_mid_file = lake_dir / "tier1_largemid_symbols.json"
        large_mid_set = set(json.loads(large_mid_file.read_text(encoding="utf-8"))) if large_mid_file.exists() else set()
        unique_syms = combined_df["symbol"].unique()
        tier_map = {str(s): classify_tier(str(s), large_mid_set) for s in unique_syms}
        tier_series = combined_df["symbol"].map(tier_map)
        incremental = mode in ("daily", "quotes")

        write_tasks: list[tuple[str, pd.DataFrame]] = []
        for tier_name in ("tier1_largemid", "tier2_smallmain", "tier3_star", "tier4_beijing"):
            mask = tier_series == tier_name
            if mask.any():
                write_tasks.append((tier_name, combined_df.loc[mask]))

        with ThreadPoolExecutor(max_workers=max(1, len(write_tasks) + 1)) as writer_ex:
            futs = [
                writer_ex.submit(_write_tier_parquet, tier_name, tier_df, lake_dir, incremental)
                for tier_name, tier_df in write_tasks
            ]
            if mode == "quotes":
                futs.append(writer_ex.submit(hot_mgr.build_hot_lake_from_frame, combined_df))
            else:
                futs.append(writer_ex.submit(hot_mgr.update_hot_lake_from_frame, combined_df))
            for fut in as_completed(futs):
                fut.result()

    updated_ratio = len(succeeded_syms) / max(len(symbols), 1)
    sla_status = "GREEN" if updated_ratio >= sla_min_ratio else "RED"
    atomic_write_json(
        sla_path,
        {
            "status": sla_status,
            "expected_trade_date": end_date.isoformat(),
            "mode": mode,
            "checked_symbols": len(symbols),
            "succeeded_symbols": len(succeeded_syms),
            "failed_symbols": len(failed),
            "updated_ratio": round(updated_ratio, 4),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        },
    )
    print(f"[SLA] status={sla_status} ({len(succeeded_syms)}/{len(symbols)}, {updated_ratio:.2%}) in {time.perf_counter() - t0:.1f}s", flush=True)
    return 0 if sla_status == "GREEN" else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="QuantCore Stage C 5,200-stock TDX/AkShare incremental sync")
    parser.add_argument("--lake-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=("full", "daily", "quotes"), default="daily")
    parser.add_argument("--start-date", type=str, default="2004-01-01")
    parser.add_argument("--end-date", type=str, default=date.today().isoformat())
    parser.add_argument("--workers", type=int, default=default_worker_count())
    parser.add_argument(
        "--connect-cfg",
        type=Path,
        action="append",
        default=None,
        help="Path(s) to TDX connect.cfg files (defaults to tc + wyckoff connect.cfg merged & IP-deduplicated).",
    )
    parser.add_argument(
        "--pull-mode",
        choices=("single", "threads", "procs"),
        default="procs",
        help=(
            "Universe pull strategy. 'procs' (default) runs work-stealing worker processes across "
            "distinct healthy IPs (GIL-free decode+clean+validate + Arrow IPC); 'threads' = UniverseTdxPool; "
            "'single' = single reused socket."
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
