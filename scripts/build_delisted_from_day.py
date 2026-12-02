#!/usr/bin/env python3
"""Build/repair `data_lake/delisted.parquet` from authentic local TDX `day/*.day` files."""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
import sys
import time

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
for pkg in ("qcore-contracts", "qcore-infra", "qcore-data"):
    p = str((REPO_ROOT / "packages" / pkg / "src").resolve())
    if p not in sys.path:
        sys.path.insert(0, p)

from qcore_data import DataCleaner, DataValidator, parse_tdx_day_file, scan_tdx_day_stocks  # noqa: E402
from qcore_infra import atomic_write_json  # noqa: E402

CANON_COLS = ["date", "open", "high", "low", "close", "volume", "amount", "symbol"]


def _load_active_symbols(lake_dir: Path) -> set[str]:
    active: set[str] = set()
    for p in sorted(lake_dir.glob("tier*.parquet")):
        df = pd.read_parquet(p, columns=["symbol"])
        active.update(str(s) for s in df["symbol"].unique())
    return active


def build_delisted_from_day(
    day_dir: Path,
    lake_dir: Path,
    start_date: date | None = date(2004, 1, 1),
) -> dict[str, object]:
    """Scan local TDX `.day` files, extract non-active A-shares, clean & write `delisted.parquet`."""
    t0 = time.perf_counter()
    lake_dir.mkdir(parents=True, exist_ok=True)
    active_syms = _load_active_symbols(lake_dir)
    day_stocks = scan_tdx_day_stocks(day_dir)

    cleaner = DataCleaner()
    validator = DataValidator()
    frames: list[pd.DataFrame] = []
    kept_syms: list[str] = []
    skipped_empty = 0
    skipped_invalid = 0

    for sym, path in sorted(day_stocks.items()):
        if sym in active_syms:
            continue
        raw_df = parse_tdx_day_file(path, symbol=sym)
        if raw_df.empty:
            skipped_empty += 1
            continue
        if start_date is not None:
            raw_df = raw_df[raw_df["date"] >= pd.Timestamp(start_date)]
        if raw_df.empty:
            skipped_empty += 1
            continue
        cleaned = cleaner.clean(raw_df[CANON_COLS])
        if cleaned.empty or not validator.validate(cleaned, require_adjusted=False):
            skipped_invalid += 1
            continue
        frames.append(cleaned[CANON_COLS])
        kept_syms.append(sym)

    out_df = (
        pd.concat(frames, ignore_index=True).sort_values(["symbol", "date"]).reset_index(drop=True)
        if frames
        else pd.DataFrame(columns=CANON_COLS)
    )
    out_path = lake_dir / "delisted.parquet"
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    out_df.to_parquet(tmp_path, index=False)
    tmp_path.replace(out_path)

    manifest: dict[str, object] = {
        "source": str(day_dir),
        "start_date": start_date.isoformat() if start_date else None,
        "delisted_symbols": len(kept_syms),
        "delisted_rows": int(len(out_df)),
        "skipped_empty_or_before_start": skipped_empty,
        "skipped_invalid": skipped_invalid,
        "min_date": out_df["date"].min().strftime("%Y-%m-%d") if not out_df.empty else None,
        "max_date": out_df["date"].max().strftime("%Y-%m-%d") if not out_df.empty else None,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    atomic_write_json(lake_dir / "delisted_manifest.json", manifest)
    print(
        f"[Delisted Build] day_stocks={len(day_stocks)} active={len(active_syms)} -> "
        f"delisted={manifest['delisted_symbols']} syms ({manifest['delisted_rows']} rows, "
        f"{manifest['min_date']}..{manifest['max_date']}) in {manifest['elapsed_sec']}s",
        flush=True,
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Build clean delisted.parquet from local TDX day/*.day")
    parser.add_argument("--day-dir", type=Path, default=REPO_ROOT / "day")
    parser.add_argument("--lake-dir", type=Path, default=REPO_ROOT / "data_lake")
    parser.add_argument("--start-date", type=str, default="2004-01-01")
    args = parser.parse_args()
    start_d = date.fromisoformat(args.start_date) if args.start_date else None
    build_delisted_from_day(args.day_dir, args.lake_dir, start_date=start_d)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
