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
import re
import zipfile
from collections.abc import Callable
from pathlib import Path

import pandas as pd

# Quarterly full-market financial archive, e.g. gpcw20260930.zip (+ inner .dat).
GPCW_ZIP_RE = re.compile(r"^gpcw(\d{8})\.zip$")
GPCW_DAT_RE = re.compile(r"^gpcw(\d{8})\.dat$")

# Future-period placeholder shells are ~164 bytes; real quarterly archives are MB-scale.
MIN_REAL_ZIP_BYTES = 10_000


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
    if not zip_path.exists():
        if fetch is None:
            from mootdx.affair import Affair

            fetch = lambda downdir, fn: Affair.fetch(downdir=str(downdir), filename=fn)  # noqa: E731
        fetch(cache_dir, filename)
    expected = str(entry.get("hash", ""))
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
