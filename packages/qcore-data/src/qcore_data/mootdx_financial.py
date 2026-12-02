"""Self-sufficient quarterly-financial download channel backed by `mootdx` (TDX protocol).

Mirrors the proven UniQuant `sync_online_financial` flow so QuantCore can pull A-share
quarterly financials WITHOUT depending on the sibling UniQuant lake:

    Affair.files()                      # official index: filename / filesize / md5
      -> select_gpcw_entries()          # keep gpcw*.zip, drop future-period placeholder shells
      -> download_gpcw_zip()            # cache-hit + MD5 verify vs official hash
      -> extract_gpcw_dat()             # unzip the single gpcw*.dat
      -> parse_gpcw_dat()               # FinancialReader.to_data + dedupe duplicate columns
      -> DataFrame (index=code, Chinese columns) ready for UniQuantImporter.build_table_a/b

`mootdx` runs over `tdxpy` (a separate stack from the `tdxdata` daily-bar channel), so this
path is independent of the daily-bar adapter. `mootdx` is an optional `[live]` dependency and
is imported lazily inside functions.
"""
from __future__ import annotations

import hashlib
import os
import re
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from qcore_infra import atomic_write_json

from .trade_calendar import AShareTradeCalendar, load_trade_calendar
from .uniquant_importer import TABLE_A_CHINESE_MAP, TABLE_B_CHINESE_MAP, UniQuantImporter

# Quarterly full-market financial archive, e.g. gpcw20260930.zip (+ inner .dat).
GPCW_ZIP_RE = re.compile(r"^gpcw(\d{8})\.zip$")
GPCW_DAT_RE = re.compile(r"^gpcw(\d{8})\.dat$")

# Future-period placeholder shells are ~164 bytes; real quarterly archives are MB-scale.
MIN_REAL_ZIP_BYTES = 10_000

CORE_FINANCIAL_CHINESE_COLS: tuple[str, ...] = tuple(
    dict.fromkeys(["code", "report_date", "其中：营业收入", *TABLE_A_CHINESE_MAP.keys(), *TABLE_B_CHINESE_MAP.keys()])
)


def select_gpcw_entries(index: list, *, latest: int | None = None) -> list[dict]:
    """Filter the official index down to real (non-placeholder) `gpcw*.zip` entries.

    Keeps only dict entries whose filename matches `gpcw\\d{8}.zip` and whose size is at
    least `MIN_REAL_ZIP_BYTES` (drops future-period announcement shells). Sorted newest
    report period first; returns at most `latest` when given, else all.
    """
    real = [
        e
        for e in (index or [])
        if isinstance(e, dict)
        and GPCW_ZIP_RE.match(str(e.get("filename", "")))
        and int(e.get("filesize") or 0) >= MIN_REAL_ZIP_BYTES
    ]
    real.sort(key=lambda e: str(e.get("filename", "")), reverse=True)
    return real[:latest] if latest is not None else real


def download_gpcw_zip(
    entry: dict,
    cache_dir: Path,
    *,
    fetch: Callable[[Path, str], None] | None = None,
) -> Path:
    """Download one `gpcw*.zip` into `cache_dir` (skipped on cache hit) and MD5-verify it.

    `fetch(downdir, filename)` defaults to `mootdx.affair.Affair.fetch`. The downloaded
    file's MD5 is checked against the official index `hash`; a mismatch raises.
    """
    filename = str(entry.get("filename", ""))
    if not GPCW_ZIP_RE.match(filename):
        raise ValueError(f"not a gpcw*.zip entry: {filename!r}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_path = cache_dir / filename
    expected = str(entry.get("hash", ""))
    need_fetch = not zip_path.exists()
    if zip_path.exists() and expected:
        if hashlib.md5(zip_path.read_bytes()).hexdigest() != expected:
            # Server updated an in-season gpcw*.zip with newly filed reports -> invalidate stale cache.
            zip_path.unlink()
            need_fetch = True
    if need_fetch:
        if fetch is None:
            from mootdx.affair import Affair

            fetch = lambda downdir, fn: Affair.fetch(downdir=str(downdir), filename=fn)  # noqa: E731
        fetch(cache_dir, filename)
    if expected:
        digest = hashlib.md5(zip_path.read_bytes()).hexdigest()
        if digest != expected:
            raise ValueError(f"MD5 mismatch for {filename}: expected {expected} got {digest}")
    return zip_path


def extract_gpcw_dat(zip_path: Path, staging_dir: Path) -> Path:
    """Extract the single `gpcw*.dat` from `zip_path` into `staging_dir` and return its path."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        dat_names = [n for n in zf.namelist() if GPCW_DAT_RE.match(Path(n).name)]
        if not dat_names:
            raise ValueError(f"no gpcw*.dat inside {zip_path.name}")
        zf.extract(dat_names[0], staging_dir)
    return staging_dir / Path(dat_names[0]).name


def parse_gpcw_dat(dat_path: Path, *, parse: Callable[[str], pd.DataFrame] | None = None) -> pd.DataFrame:
    """Parse a `gpcw*.dat` into a wide DataFrame (index=code, Chinese columns).

    `mootdx`'s `FinancialReader.to_data` emits a handful of DUPLICATE column names, which
    break `to_parquet`/some consumers; the first occurrence of each is kept. Returns the
    deduplicated frame.
    """
    if parse is None:
        from mootdx.financial.financial import FinancialReader

        parse = FinancialReader.to_data
    df = parse(str(dat_path))
    return df.loc[:, ~df.columns.duplicated()]


def fetch_quarterly_financials(
    cache_dir: Path,
    staging_dir: Path,
    *,
    latest: int = 1,
    index: list | None = None,
    fetch: Callable[[Path, str], None] | None = None,
    parse: Callable[[str], pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Download, verify, extract and parse the latest `latest` quarterly financial archive(s).

    Returns a single wide DataFrame (concatenating the requested periods). Pass `index` /
    `fetch` / `parse` to run hermetically in tests; by default the official mootdx index and
    downloader are used.
    """
    if index is None:
        from mootdx.affair import Affair

        index = Affair.files()
    entries = select_gpcw_entries(index, latest=latest)
    if not entries:
        raise ValueError("no real gpcw*.zip entries in the official index")

    frames: list[pd.DataFrame] = []
    for entry in entries:
        zip_path = download_gpcw_zip(entry, cache_dir, fetch=fetch)
        dat_path = extract_gpcw_dat(zip_path, staging_dir)
        frame = parse_gpcw_dat(dat_path, parse=parse)
        # `FinancialReader.to_data` carries the stock code as the INDEX. Promote it to a
        # real `code` column BEFORE any concat: `pd.concat(..., ignore_index=True)` would
        # otherwise discard it, leaving multi-period pulls with a meaningless RangeIndex and
        # no way for `UniQuantImporter.build_table_a/b` to map rows back to symbols.
        if frame.index.name == "code" and "code" not in frame.columns:
            frame = frame.reset_index()
        frames.append(frame)
    if len(frames) == 1:
        return frames[0]
    return pd.concat(frames, ignore_index=True)


def extract_core_financial_columns(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Slice a raw `gpcw` DataFrame down to canonical `code`, `report_date`, and PIT core fields."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()
    df = raw_df.copy()
    if df.index.name == "code" and "code" not in df.columns:
        df = df.reset_index()
    if "code" not in df.columns:
        return pd.DataFrame()
    df["code"] = df["code"].astype(str).str.strip().str.zfill(6)
    df = df[df["code"].str.fullmatch(r"\d{6}")]
    if df.empty:
        return pd.DataFrame()
    keep = [c for c in CORE_FINANCIAL_CHINESE_COLS if c in df.columns]
    out = df[keep].copy()
    for col in keep:
        if col != "code":
            out[col] = pd.to_numeric(out[col], errors="coerce")
    return out


def _atomic_write_parquet_table(df: pd.DataFrame, out_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), tmp, compression="snappy", use_dictionary=True)
        tmp.replace(out_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def incremental_update_financial_lake(
    incoming_raw_df: pd.DataFrame,
    lake_dir: Path,
    *,
    calendar: AShareTradeCalendar | None = None,
    source: str = "online_mootdx",
) -> dict[str, object]:
    """Merge incoming `gpcw` wide filings into `financials_raw_core.parquet` and rebuild PIT tables.

    Merging into `financials_raw_core.parquet` before computing Table A/B preserves all
    within-year quarters (Q1-Q4) so `ytd_to_single_quarter` cleanly isolates single-quarter flows
    while restatements/newly announced rows overwrite matching `(code, report_date)` entries.
    """
    lake_dir = Path(lake_dir)
    lake_dir.mkdir(parents=True, exist_ok=True)
    incoming_core = extract_core_financial_columns(incoming_raw_df)
    if incoming_core.empty:
        return {"status": "NO_OP_EMPTY", "raw_rows": 0, "table_a_rows": 0, "table_b_rows": 0, "updated": False}

    raw_path = lake_dir / "financials_raw_core.parquet"
    pit_a_path = lake_dir / "pit_fundamentals.parquet"
    pit_b_path = lake_dir / "pit_cnmm_qar.parquet"

    existing = pd.read_parquet(raw_path) if raw_path.exists() else None
    if existing is not None and not existing.empty:
        combined = pd.concat([existing, incoming_core], ignore_index=True)
        existing_norm = (
            existing.drop_duplicates(subset=["code", "report_date"], keep="last")
            .sort_values(["code", "report_date"])
            .reset_index(drop=True)
        )
    else:
        combined = incoming_core
        existing_norm = None

    merged = (
        combined.drop_duplicates(subset=["code", "report_date"], keep="last")
        .sort_values(["code", "report_date"])
        .reset_index(drop=True)
    )

    pit_present = pit_a_path.exists() and pit_b_path.exists()
    if existing_norm is not None and pit_present and merged.equals(existing_norm):
        return {
            "status": "NO_OP_UNCHANGED",
            "raw_rows": int(len(merged)),
            "raw_codes": int(merged["code"].nunique()),
            "updated": False,
        }

    cal = calendar
    if cal is None:
        cal_csv = lake_dir / "trade_calendar.csv"
        cal = load_trade_calendar(csv_path=cal_csv if cal_csv.exists() else None, prefer_network=False)

    _atomic_write_parquet_table(merged, raw_path)

    table_a = UniQuantImporter.build_table_a_pit_fundamentals(merged, is_ytd_cumulative=True)
    for dt_col in ("report_period", "ann_date"):
        if dt_col in table_a.columns:
            table_a[dt_col] = pd.to_datetime(table_a[dt_col])
    _atomic_write_parquet_table(table_a, pit_a_path)

    table_b = UniQuantImporter.build_table_b_cnmm_qar(merged, calendar=cal, ocf_to_np_in_percent=True)
    for dt_col in ("report_period", "ann_date", "pit_effective_date"):
        if dt_col in table_b.columns:
            table_b[dt_col] = pd.to_datetime(table_b[dt_col])
    _atomic_write_parquet_table(table_b, pit_b_path)

    manifest: dict[str, object] = {
        "source": source,
        "updated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "raw_rows": int(len(merged)),
        "raw_codes": int(merged["code"].nunique()),
        "table_a_rows": int(len(table_a)),
        "table_a_symbols": int(table_a["symbol"].nunique()) if not table_a.empty else 0,
        "table_a_range": (
            [table_a["report_period"].min().strftime("%Y-%m-%d"), table_a["report_period"].max().strftime("%Y-%m-%d")]
            if not table_a.empty
            else []
        ),
        "table_b_rows": int(len(table_b)),
        "table_b_symbols": int(table_b["symbol"].nunique()) if not table_b.empty else 0,
        "table_b_max_ann_date": table_b["ann_date"].max().strftime("%Y-%m-%d") if not table_b.empty else None,
        "updated": True,
    }
    atomic_write_json(lake_dir / "financials_manifest.json", manifest)
    return manifest
