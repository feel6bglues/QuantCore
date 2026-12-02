#!/usr/bin/env python3
"""Import historical base assets (delisted A-shares, indices, GBBQ) from UniQuant into QuantCore `data_lake`."""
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

from qcore_contracts import to_canonical_symbol  # noqa: E402
from qcore_data import DataCleaner, DataValidator, UniQuantImporter  # noqa: E402
from qcore_infra import atomic_write_json  # noqa: E402

CANON_COLS = ["date", "open", "high", "low", "close", "volume", "amount", "symbol"]
_A_SHARE_STOCK_PREFIXES = ("600", "601", "603", "605", "688", "689", "000", "001", "002", "003", "300", "301", "302", "43", "83", "87", "88", "920")
_NON_STOCK_SPECIAL = {"000001.SH", "000300.SH", "510300.SH", "880472.SH", "999997.SH", "999998.SH", "999999.SH"}


def _is_delisted_a_share(canon_sym: str, active_syms: set[str]) -> bool:
    if canon_sym in active_syms or canon_sym in _NON_STOCK_SPECIAL:
        return False
    code6, _, exch = canon_sym.partition(".")
    if exch == "SH" and code6.startswith("000"):
        return False
    return code6.startswith(_A_SHARE_STOCK_PREFIXES)


def _load_active_symbols(lake_dir: Path) -> set[str]:
    active: set[str] = set()
    for p in sorted(lake_dir.glob("tier*.parquet")):
        df = pd.read_parquet(p, columns=["symbol"])
        active.update(str(s) for s in df["symbol"].unique())
    return active


def _clean_and_normalize_frame(
    df: pd.DataFrame,
    canon_sym: str,
    start_date: date | None,
    cleaner: DataCleaner,
    validator: DataValidator,
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=CANON_COLS)
    work = df.copy()
    work["date"] = pd.to_datetime(work["date"])
    if start_date is not None:
        work = work[work["date"] >= pd.Timestamp(start_date)]
    if work.empty:
        return pd.DataFrame(columns=CANON_COLS)
    work["symbol"] = canon_sym
    for col in ("open", "high", "low", "close", "volume", "amount"):
        work[col] = pd.to_numeric(work[col], errors="coerce").astype("float64")
    # Indices in UniQuant may have volume == 0 on early 1990s bars; DataCleaner preserves volume >= 0.
    work = work[CANON_COLS]
    cleaned = cleaner.clean(work)
    if cleaned.empty:
        return pd.DataFrame(columns=CANON_COLS)
    if not validator.validate(cleaned, require_adjusted=False):
        return pd.DataFrame(columns=CANON_COLS)
    return cleaned[CANON_COLS]


def _atomic_write_parquet(df: pd.DataFrame, out_path: Path) -> None:
    tmp = out_path.with_name(f".{out_path.name}.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out_path)


def import_uniquant_base(
    uniquant_root: Path,
    lake_dir: Path,
    start_date: date | None = date(2004, 1, 1),
    *,
    skip_delisted: bool = True,
) -> dict[str, object]:
    t0 = time.perf_counter()
    lake_dir.mkdir(parents=True, exist_ok=True)
    cleaner = DataCleaner()
    validator = DataValidator()

    uq_daily_dir = uniquant_root / "data" / "lake" / "quotes" / "daily"
    uq_index_dir = uniquant_root / "data" / "lake" / "quotes" / "index"
    uq_gbbq_path = uniquant_root / "data" / "fq" / "gbbq.parquet"

    active_syms = _load_active_symbols(lake_dir)

    # 1. Delisted A-shares (skipped by default because UniQuant delisted quotes are Qfq-distorted;
    # prefer scripts/build_delisted_from_day.py for authentic raw TDX bars)
    delisted_frames: list[pd.DataFrame] = []
    delisted_syms: list[str] = []
    delisted_rows = 0
    if skip_delisted:
        print("[UniQuant Import] Skipping delisted.parquet (--skip-delisted active).", flush=True)
    else:
        for p in sorted(uq_daily_dir.glob("*.parquet")):
            canon = to_canonical_symbol(p.stem)
            if not _is_delisted_a_share(canon, active_syms):
                continue
            cleaned = _clean_and_normalize_frame(pd.read_parquet(p), canon, start_date, cleaner, validator)
            if not cleaned.empty:
                delisted_frames.append(cleaned)
                delisted_syms.append(canon)
        delisted_df = (
            pd.concat(delisted_frames, ignore_index=True).sort_values(["symbol", "date"]).reset_index(drop=True)
            if delisted_frames
            else pd.DataFrame(columns=CANON_COLS)
        )
        _atomic_write_parquet(delisted_df, lake_dir / "delisted.parquet")
        delisted_rows = int(len(delisted_df))

    # 2. Indices (keep full history by default? No: use start_date=None for indices so 1990+ benchmark history is intact)
    index_frames: list[pd.DataFrame] = []
    index_syms: list[str] = []
    for p in sorted(uq_index_dir.glob("*.parquet")):
        try:
            canon = to_canonical_symbol(p.stem, asset_type="index")
        except ValueError:
            canon = p.stem.strip().upper()
        cleaned = _clean_and_normalize_frame(pd.read_parquet(p), canon, None, cleaner, validator)
        if not cleaned.empty:
            index_frames.append(cleaned)
            index_syms.append(canon)
    indices_df = (
        pd.concat(index_frames, ignore_index=True).sort_values(["symbol", "date"]).reset_index(drop=True)
        if index_frames
        else pd.DataFrame(columns=CANON_COLS)
    )
    _atomic_write_parquet(indices_df, lake_dir / "indices.parquet")

    # 3. GBBQ (raw lossless + normalized cat=1 for CorporateActionAdjuster)
    gbbq_raw = pd.read_parquet(uq_gbbq_path)
    gbbq_norm = UniQuantImporter.normalize_gbbq(gbbq_raw, require_category_1=True, per_10_shares=True)
    gbbq_norm["date"] = pd.to_datetime(gbbq_norm["date"])
    _atomic_write_parquet(gbbq_raw, lake_dir / "gbbq_raw.parquet")
    _atomic_write_parquet(gbbq_norm, lake_dir / "gbbq.parquet")

    manifest: dict[str, object] = {
        "source": str(uniquant_root),
        "delisted_skipped": skip_delisted,
        "delisted_start_date": start_date.isoformat() if start_date else None,
        "delisted_symbols": len(delisted_syms),
        "delisted_rows": delisted_rows,
        "index_symbols": len(index_syms),
        "index_rows": int(len(indices_df)),
        "gbbq_raw_rows": int(len(gbbq_raw)),
        "gbbq_cat1_rows": int(len(gbbq_norm)),
        "gbbq_symbols": int(gbbq_norm["symbol"].nunique()),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    atomic_write_json(lake_dir / "uniquant_base_manifest.json", manifest)
    print(
        f"[UniQuant Import] delisted_skipped={skip_delisted} ({manifest['delisted_symbols']}/{manifest['delisted_rows']}), "
        f"indices={manifest['index_symbols']} ({manifest['index_rows']} rows), "
        f"gbbq_cat1={manifest['gbbq_cat1_rows']} ({manifest['gbbq_symbols']} syms) in {manifest['elapsed_sec']}s",
        flush=True,
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Import UniQuant indices and GBBQ (plus optional delisted) into QuantCore data_lake")
    parser.add_argument("--uniquant-root", type=Path, default=Path("/home/james/Documents/Project/UniQuant"))
    parser.add_argument("--lake-dir", type=Path, default=REPO_ROOT / "data_lake")
    parser.add_argument("--delisted-start-date", type=str, default="2004-01-01")
    parser.add_argument(
        "--skip-delisted",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip delisted quotes import (default: True; prefer build_delisted_from_day.py over distorted UniQuant delisted bars).",
    )
    args = parser.parse_args()
    start_d = date.fromisoformat(args.delisted_start_date) if args.delisted_start_date else None
    import_uniquant_base(args.uniquant_root, args.lake_dir, start_date=start_d, skip_delisted=args.skip_delisted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
