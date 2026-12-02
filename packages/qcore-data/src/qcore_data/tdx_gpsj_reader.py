"""Vectorized reader for TongDaXin (TDX) binary ``gpsj`` (`gp<ex><code>.dat`) files.

Binary layout per 13-byte record (little-endian ``<BIff``):
- ``tag`` (uint8): metric type identifier (e.g. ``1`` shareholder count, ``3/11/12/13`` margin,
  ``6/7`` Northbound Stock Connect, ``16`` daily market cap in 10k CNY, ``19/20`` pledge)
- ``date_int`` (uint32): ``YYYYMMDD`` integer
- ``val1`` (float32), ``val2`` (float32): primary and secondary metric values
"""
from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

import numpy as np
import pandas as pd

from qcore_contracts import DataContractError

from .tdx_day_reader import canonical_a_share_symbol

_TDX_GPSJ_DTYPE = np.dtype(
    [
        ("tag", "<u1"),
        ("date_int", "<u4"),
        ("val1", "<f4"),
        ("val2", "<f4"),
    ]
)

# Verified mapping: (tag, field_index: 0=val1 | 1=val2) -> output column name
GPSJ_METRIC_SPECS: tuple[tuple[int, int, str], ...] = (
    (1, 0, "shareholder_count"),
    (3, 0, "fin_balance_wan"),
    (3, 1, "sec_lending_shares"),
    (11, 0, "fin_buy_wan"),
    (11, 1, "fin_repay_wan"),
    (13, 0, "fin_net_buy_wan"),
    (12, 0, "sec_sell_shares"),
    (12, 1, "sec_repay_shares"),
    (13, 1, "sec_net_sell_shares"),
    (6, 0, "northbound_shares"),
    (7, 0, "northbound_net_inflow_wan"),
    (19, 0, "pledge_shares_wan"),
    (20, 0, "pledge_ratio_pct"),
    (16, 0, "market_cap_wan"),
)

_WANTED_TAGS = np.array(sorted({tag for tag, _, _ in GPSJ_METRIC_SPECS}), dtype=np.uint8)
_METRIC_COLS = [col for _, _, col in GPSJ_METRIC_SPECS]
CHIP_MARGIN_COLS = ["symbol", "date", *_METRIC_COLS]


def parse_gpsj_dat_bytes(raw: bytes, symbol: str | None = None) -> pd.DataFrame:
    """Decode raw bytes of a TDX ``gp<ex><code>.dat`` file into wide daily metrics."""
    rec_size = _TDX_GPSJ_DTYPE.itemsize
    usable = len(raw) - (len(raw) % rec_size)
    if usable <= 0:
        cols = CHIP_MARGIN_COLS if symbol is not None else ["date", *_METRIC_COLS]
        return pd.DataFrame(columns=cols)

    arr = np.frombuffer(raw[:usable], dtype=_TDX_GPSJ_DTYPE)
    tags = arr["tag"]
    dates_int = arr["date_int"]
    mask = np.isin(tags, _WANTED_TAGS) & (dates_int >= 19900101) & (dates_int <= 21001231)
    if not np.any(mask):
        cols = CHIP_MARGIN_COLS if symbol is not None else ["date", *_METRIC_COLS]
        return pd.DataFrame(columns=cols)

    arr = arr[mask]
    tags = arr["tag"]
    dates_int = arr["date_int"]
    u_dates, inv = np.unique(dates_int, return_inverse=True)

    # Guard against corrupted YYYYMMDD like 20260230 via vectorized to_datetime
    parsed_dates = pd.to_datetime(u_dates.astype(str), format="%Y%m%d", errors="coerce")
    valid_date_idx = np.asarray(parsed_dates.notna(), dtype=bool)
    if not np.all(valid_date_idx):
        remap = np.full(len(u_dates), -1, dtype=np.int64)
        remap[valid_date_idx] = np.arange(int(valid_date_idx.sum()), dtype=np.int64)
        new_inv = remap[inv]
        keep_rec = new_inv >= 0
        if not np.any(keep_rec):
            cols = CHIP_MARGIN_COLS if symbol is not None else ["date", *_METRIC_COLS]
            return pd.DataFrame(columns=cols)
        arr = arr[keep_rec]
        tags = arr["tag"]
        inv = new_inv[keep_rec]
        parsed_dates = parsed_dates[valid_date_idx]

    n_dates = len(parsed_dates)
    mat = np.full((n_dates, len(GPSJ_METRIC_SPECS)), np.nan, dtype=np.float32)

    # Pre-slice tag masks once per unique tag so paired tags (3, 11, 12, 13) reuse boolean index
    tag_masks: dict[int, np.ndarray] = {}
    for col_idx, (tag, field_idx, _) in enumerate(GPSJ_METRIC_SPECS):
        m = tag_masks.get(tag)
        if m is None:
            m = tags == tag
            tag_masks[tag] = m
        if np.any(m):
            vals = arr["val1"][m] if field_idx == 0 else arr["val2"][m]
            mat[inv[m], col_idx] = vals

    data: dict[str, object] = {}
    if symbol is not None:
        data["symbol"] = np.repeat(symbol, n_dates)
    data["date"] = parsed_dates
    for col_idx, col_name in enumerate(_METRIC_COLS):
        data[col_name] = mat[:, col_idx]
    return pd.DataFrame(data)


def parse_gpsj_dat_file(path: Path, symbol: str | None = None) -> pd.DataFrame:
    """Read a TDX ``gpsj/*.dat`` file from disk into canonical wide metrics."""
    if not path.exists():
        raise DataContractError(f"TDX gpsj file does not exist: {path}")
    return parse_gpsj_dat_bytes(path.read_bytes(), symbol=symbol)


def infer_symbol_from_gpsj_path(path: Path, *, stocks_only: bool = True) -> str | None:
    """Infer canonical symbol from ``gpsh600519.dat`` / ``gpsz000001.dat`` / ``gpbj430017.dat``."""
    stem = path.stem.lower()
    if len(stem) != 10 or not stem.startswith("gp"):
        return None
    return canonical_a_share_symbol(stem[2:4], stem[4:], stocks_only=stocks_only)


def scan_gpsj_stocks(gpsj_dir: Path, symbols: Sequence[str] | None = None) -> dict[str, Path]:
    """Return ``{canonical_symbol: path}`` for A-share stock `.dat` files under ``gpsj_dir``."""
    if not gpsj_dir.exists():
        raise DataContractError(f"TDX gpsj directory does not exist: {gpsj_dir}")
    wanted = set(symbols) if symbols is not None else None
    result: dict[str, Path] = {}
    for p in sorted(gpsj_dir.glob("gp*.dat")):
        sym = infer_symbol_from_gpsj_path(p, stocks_only=True)
        if sym is None:
            continue
        if wanted is not None and sym not in wanted:
            continue
        result[sym] = p
    return result


def build_pit_chip_margin_frame(
    gpsj_dir: Path,
    *,
    max_workers: int | None = None,
    symbols: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Vectorized parallel extraction across all A-share ``gpsj/*.dat`` files."""
    files = scan_gpsj_stocks(gpsj_dir, symbols=symbols)
    if not files:
        return pd.DataFrame(columns=CHIP_MARGIN_COLS)

    workers = max_workers if max_workers is not None else max(1, (os.cpu_count() or 4) - 4)
    items = sorted(files.items())

    def _parse_one(item: tuple[str, Path]) -> pd.DataFrame:
        sym, p = item
        return parse_gpsj_dat_bytes(p.read_bytes(), symbol=sym)

    frames: list[pd.DataFrame]
    if workers <= 1:
        frames = [_parse_one(it) for it in items]
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            frames = list(ex.map(_parse_one, items, chunksize=32))

    non_empty = [f for f in frames if not f.empty]
    if not non_empty:
        return pd.DataFrame(columns=CHIP_MARGIN_COLS)
    out = pd.concat(non_empty, ignore_index=True)
    return out[CHIP_MARGIN_COLS]
