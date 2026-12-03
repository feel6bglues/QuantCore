"""Vectorized reader for TongDaXin (TDX) binary ``*.day`` bar files.

Binary layout per 32-byte record (little-endian ``<IIIIIfII``):
- ``date`` (uint32): ``YYYYMMDD`` integer
- ``open``, ``high``, ``low``, ``close`` (uint32 each): price * 100 in CNY
- ``amount`` (float32): turnover in CNY
- ``volume`` (uint32): volume in shares
- ``reserved`` (uint32): unused padding/flags
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from qcore_contracts import DataContractError, to_canonical_symbol

_TDX_DAY_DTYPE = np.dtype(
    [
        ("date_int", "<u4"),
        ("open_x100", "<u4"),
        ("high_x100", "<u4"),
        ("low_x100", "<u4"),
        ("close_x100", "<u4"),
        ("amount", "<f4"),
        ("volume", "<u4"),
        ("reserved", "<u4"),
    ]
)

_A_SHARE_PREFIXES: dict[str, tuple[str, ...]] = {
    "SH": ("600", "601", "603", "605", "688", "689"),
    "SZ": ("000", "001", "002", "003", "300", "301", "302"),
    "BJ": ("43", "83", "87", "92"),
}

_DAY_COLS = ["date", "open", "high", "low", "close", "volume", "amount"]


def parse_tdx_day_bytes(raw: bytes, symbol: str | None = None) -> pd.DataFrame:
    """Decode raw bytes of a TDX ``.day`` file into canonical OHLCV columns."""
    record_size = _TDX_DAY_DTYPE.itemsize
    usable = len(raw) - (len(raw) % record_size)
    if usable <= 0:
        cols = [*_DAY_COLS, "symbol"] if symbol is not None else _DAY_COLS
        return pd.DataFrame(columns=cols)

    arr = np.frombuffer(raw[:usable], dtype=_TDX_DAY_DTYPE)
    dates_int = arr["date_int"].astype(np.int64)
    # Guard against malformed YYYYMMDD integers before parsing to datetime
    valid_mask = (dates_int >= 19900101) & (dates_int <= 21001231)
    if not np.all(valid_mask):
        arr = arr[valid_mask]
        dates_int = dates_int[valid_mask]

    if len(arr) == 0:
        cols = [*_DAY_COLS, "symbol"] if symbol is not None else _DAY_COLS
        return pd.DataFrame(columns=cols)

    dates = pd.to_datetime(dates_int.astype(str), format="%Y%m%d", errors="coerce")
    valid_dates = dates.notna()
    if not bool(valid_dates.all()):
        arr = arr[valid_dates]
        dates = dates[valid_dates]

    df = pd.DataFrame(
        {
            "date": dates,
            "open": arr["open_x100"].astype(np.float64) / 100.0,
            "high": arr["high_x100"].astype(np.float64) / 100.0,
            "low": arr["low_x100"].astype(np.float64) / 100.0,
            "close": arr["close_x100"].astype(np.float64) / 100.0,
            "volume": arr["volume"].astype(np.float64),
            "amount": arr["amount"].astype(np.float64),
        }
    )
    if symbol is not None:
        df["symbol"] = to_canonical_symbol(symbol)
    return df


def parse_tdx_day_file(path: Path, symbol: str | None = None) -> pd.DataFrame:
    """Read a TDX ``.day`` file from disk into a DataFrame."""
    if not path.exists():
        raise DataContractError(f"TDX day file does not exist: {path}")
    return parse_tdx_day_bytes(path.read_bytes(), symbol=symbol)


def canonical_a_share_symbol(exch: str, code: str, *, stocks_only: bool = True) -> str | None:
    """Validate exchange + 6-digit code and return canonical symbol or None."""
    exch_u = exch.upper()
    if exch_u not in _A_SHARE_PREFIXES or len(code) != 6 or not code.isdigit():
        return None
    if stocks_only:
        if not code.startswith(_A_SHARE_PREFIXES[exch_u]):
            return None
        return to_canonical_symbol(f"{code}.{exch_u}", asset_type="stock")
    return f"{code}.{exch_u}"


def infer_symbol_from_day_path(path: Path, *, stocks_only: bool = True) -> str | None:
    """Infer canonical symbol from a `.day` path (supports literal backslash archive filenames)."""
    stem = path.name.replace("\\", "/").split("/")[-1].rsplit(".", 1)[0].lower()
    if len(stem) != 8:
        return None
    return canonical_a_share_symbol(stem[:2], stem[2:], stocks_only=stocks_only)


def scan_tdx_day_stocks(day_dir: Path) -> dict[str, Path]:
    """Return ``{canonical_symbol: path}`` for all A-share stock ``.day`` files under ``day_dir``."""
    if not day_dir.exists():
        raise DataContractError(f"TDX day directory does not exist: {day_dir}")
    result: dict[str, Path] = {}
    for p in sorted(day_dir.rglob("*.day")):
        sym = infer_symbol_from_day_path(p, stocks_only=True)
        if sym is not None:
            result[sym] = p
    return result
