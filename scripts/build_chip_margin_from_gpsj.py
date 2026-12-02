#!/usr/bin/env python3
"""Build compressed `data_lake/pit_chip_margin.parquet` from local TDX `gpsj/gp*.dat` files."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time

import pyarrow as pa
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parents[1]
for pkg in ("qcore-contracts", "qcore-infra", "qcore-data"):
    p = str((REPO_ROOT / "packages" / pkg / "src").resolve())
    if p not in sys.path:
        sys.path.insert(0, p)

from qcore_data import build_pit_chip_margin_frame, scan_gpsj_stocks  # noqa: E402
from qcore_infra import atomic_write_json  # noqa: E402


def build_chip_margin_lake(
    gpsj_dir: Path,
    lake_dir: Path,
    *,
    max_workers: int | None = None,
    compression_level: int = 9,
) -> dict[str, object]:
    t0 = time.perf_counter()
    lake_dir.mkdir(parents=True, exist_ok=True)
    matched = scan_gpsj_stocks(gpsj_dir)
    df = build_pit_chip_margin_frame(gpsj_dir, max_workers=max_workers)
    out_path = lake_dir / "pit_chip_margin.parquet"
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    tbl = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(
        tbl,
        tmp_path,
        compression="zstd",
        compression_level=compression_level,
        use_dictionary=["symbol"],
    )
    tmp_path.replace(out_path)

    size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
    manifest: dict[str, object] = {
        "gpsj_dir": str(gpsj_dir),
        "stock_dat_files": len(matched),
        "rows": int(len(df)),
        "symbols": int(df["symbol"].nunique()) if not df.empty else 0,
        "columns": list(df.columns),
        "min_date": df["date"].min().strftime("%Y-%m-%d") if not df.empty else None,
        "max_date": df["date"].max().strftime("%Y-%m-%d") if not df.empty else None,
        "shareholder_rows": int(df["shareholder_count"].notna().sum()) if not df.empty else 0,
        "margin_rows": int(df["fin_balance_wan"].notna().sum()) if not df.empty else 0,
        "northbound_rows": int(df["northbound_shares"].notna().sum()) if not df.empty else 0,
        "market_cap_rows": int(df["market_cap_wan"].notna().sum()) if not df.empty else 0,
        "pledge_rows": int(df["pledge_shares_wan"].notna().sum()) if not df.empty else 0,
        "file_size_mb": size_mb,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    atomic_write_json(lake_dir / "chip_margin_manifest.json", manifest)
    print(
        f"[Chip/Margin Build] {manifest['stock_dat_files']} files -> "
        f"{manifest['rows']} rows ({manifest['symbols']} syms, {manifest['min_date']}..{manifest['max_date']}), "
        f"{size_mb} MB in {manifest['elapsed_sec']}s",
        flush=True,
    )
    return manifest


def main() -> int:
    default_workers = max(1, (os.cpu_count() or 8) - 4)
    parser = argparse.ArgumentParser(description="Build compressed pit_chip_margin.parquet from TDX gpsj/*.dat")
    parser.add_argument("--gpsj-dir", type=Path, default=REPO_ROOT / "gpsj")
    parser.add_argument("--lake-dir", type=Path, default=REPO_ROOT / "data_lake")
    parser.add_argument("--workers", type=int, default=default_workers)
    parser.add_argument("--zstd-level", type=int, default=9)
    args = parser.parse_args()
    build_chip_margin_lake(args.gpsj_dir, args.lake_dir, max_workers=args.workers, compression_level=args.zstd_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
