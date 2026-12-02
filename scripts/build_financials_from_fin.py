#!/usr/bin/env python3
"""Build QuantCore PIT financial lakes (`financials_raw_core`, `pit_fundamentals`, `pit_cnmm_qar`) from local `fin/gpcw*.dat`."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import os
from pathlib import Path
import sys
import time

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parents[1]
for pkg in ("qcore-contracts", "qcore-infra", "qcore-data"):
    p = str((REPO_ROOT / "packages" / pkg / "src").resolve())
    if p not in sys.path:
        sys.path.insert(0, p)

from qcore_data import UniQuantImporter, load_trade_calendar  # noqa: E402
from qcore_data.mootdx_financial import parse_gpcw_dat  # noqa: E402
from qcore_data.uniquant_importer import TABLE_A_CHINESE_MAP, TABLE_B_CHINESE_MAP  # noqa: E402
from qcore_infra import atomic_write_json  # noqa: E402

MIN_REAL_DAT_BYTES = 1000
_CORE_CHINESE_COLS: tuple[str, ...] = tuple(
    dict.fromkeys(
        ["code", "report_date", "其中：营业收入", *TABLE_A_CHINESE_MAP.keys(), *TABLE_B_CHINESE_MAP.keys()]
    )
)


def _parse_single_dat(dat_path_str: str) -> pd.DataFrame:
    dat_path = Path(dat_path_str)
    df = parse_gpcw_dat(dat_path)
    if df.index.name == "code" and "code" not in df.columns:
        df = df.reset_index()
    if "code" not in df.columns:
        return pd.DataFrame()
    df["code"] = df["code"].astype(str).str.strip().str.zfill(6)
    df = df[df["code"].str.fullmatch(r"\d{6}")]
    keep = [c for c in _CORE_CHINESE_COLS if c in df.columns]
    out = df[keep].copy()
    for col in keep:
        if col != "code":
            out[col] = pd.to_numeric(out[col], errors="coerce")
    return out


def _atomic_write_parquet(df: pd.DataFrame, out_path: Path) -> None:
    tmp = out_path.with_name(f".{out_path.name}.tmp")
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), tmp, compression="snappy", use_dictionary=True)
    tmp.replace(out_path)


def build_financials_from_fin(fin_dir: Path, lake_dir: Path, workers: int | None = None) -> dict[str, object]:
    t0 = time.perf_counter()
    lake_dir.mkdir(parents=True, exist_ok=True)
    dat_files = sorted(p for p in fin_dir.glob("gpcw*.dat") if p.stat().st_size >= MIN_REAL_DAT_BYTES)
    if not dat_files:
        raise FileNotFoundError(f"No valid gpcw*.dat files (>= {MIN_REAL_DAT_BYTES}B) found in {fin_dir}")

    n_workers = workers or max(1, min(16, (os.cpu_count() or 8) - 4))
    parts: list[pd.DataFrame] = []
    if n_workers <= 1 or len(dat_files) <= 2:
        for p in dat_files:
            part = _parse_single_dat(str(p))
            if not part.empty:
                parts.append(part)
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as ex:
            futs = [ex.submit(_parse_single_dat, str(p)) for p in dat_files]
            for fut in as_completed(futs):
                part = fut.result()
                if not part.empty:
                    parts.append(part)

    raw_df = pd.concat(parts, ignore_index=True)
    raw_df = raw_df.drop_duplicates(subset=["code", "report_date"], keep="last").sort_values(["code", "report_date"]).reset_index(drop=True)
    _atomic_write_parquet(raw_df, lake_dir / "financials_raw_core.parquet")

    cal_csv = lake_dir / "trade_calendar.csv"
    cal = load_trade_calendar(csv_path=cal_csv if cal_csv.exists() else None, prefer_network=False)

    table_a = UniQuantImporter.build_table_a_pit_fundamentals(raw_df, is_ytd_cumulative=True)
    for dt_col in ("report_period", "ann_date"):
        table_a[dt_col] = pd.to_datetime(table_a[dt_col])
    _atomic_write_parquet(table_a, lake_dir / "pit_fundamentals.parquet")

    table_b = UniQuantImporter.build_table_b_cnmm_qar(raw_df, calendar=cal, ocf_to_np_in_percent=True)
    for dt_col in ("report_period", "ann_date", "pit_effective_date"):
        table_b[dt_col] = pd.to_datetime(table_b[dt_col])
    _atomic_write_parquet(table_b, lake_dir / "pit_cnmm_qar.parquet")

    manifest: dict[str, object] = {
        "fin_dir": str(fin_dir),
        "dat_files_parsed": len(dat_files),
        "raw_rows": int(len(raw_df)),
        "raw_codes": int(raw_df["code"].nunique()),
        "table_a_rows": int(len(table_a)),
        "table_a_symbols": int(table_a["symbol"].nunique()),
        "table_a_range": [table_a["report_period"].min().strftime("%Y-%m-%d"), table_a["report_period"].max().strftime("%Y-%m-%d")],
        "table_b_rows": int(len(table_b)),
        "table_b_symbols": int(table_b["symbol"].nunique()),
        "table_b_max_ann_date": table_b["ann_date"].max().strftime("%Y-%m-%d"),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    atomic_write_json(lake_dir / "financials_manifest.json", manifest)
    print(
        f"[Financials Build] {manifest['dat_files_parsed']} dats -> raw={manifest['raw_rows']}, "
        f"TableA={manifest['table_a_rows']} ({manifest['table_a_symbols']} syms), "
        f"TableB={manifest['table_b_rows']} ({manifest['table_b_symbols']} syms) in {manifest['elapsed_sec']}s",
        flush=True,
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Build QuantCore PIT financial lakes from local fin/gpcw*.dat")
    parser.add_argument("--fin-dir", type=Path, default=REPO_ROOT / "fin")
    parser.add_argument("--lake-dir", type=Path, default=REPO_ROOT / "data_lake")
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args()
    build_financials_from_fin(args.fin_dir, args.lake_dir, workers=args.workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
