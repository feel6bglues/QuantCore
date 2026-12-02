"""Canonical A-share symbol normalization (SSOT across QuantCore)."""

from __future__ import annotations

from enum import Enum
from typing import Literal, Tuple

AssetType = Literal["auto", "stock", "index"]


class BoardType(str, Enum):
    MAIN = "main"
    GEM = "gem"      # 创业板 300/301/302
    STAR = "star"    # 科创板 688/689
    BSE = "bse"      # 北交所 43/83/87/88/920
    INDEX = "index"
    UNKNOWN = "unknown"


_BSE_PREFIXES = ("43", "83", "87", "88", "920")
_SH_PREFIXES = ("60", "68", "90")
_SZ_PREFIXES = ("00", "30", "39")


def _extract_market_and_code(symbol: str, asset_type: AssetType = "auto") -> Tuple[str, str]:
    raw = str(symbol or "").strip().upper()
    if not raw:
        raise ValueError("Empty symbol cannot be normalized")

    explicit_exch: str | None = None
    if raw.startswith(("SH", "SZ", "BJ")) and len(raw) >= 8 and raw[2:8].isdigit():
        explicit_exch = raw[:2]
        code = raw[2:8]
    elif "." in raw:
        left, _, right = raw.partition(".")
        if right in ("SH", "SZ", "BJ") and left.isdigit():
            explicit_exch = right
            code = left.zfill(6)
        elif left in ("SH", "SZ", "BJ") and right.isdigit():
            explicit_exch = left
            code = right.zfill(6)
        else:
            raise ValueError(f"Unrecognized symbol format: {symbol!r}")
    else:
        if not raw.isdigit():
            raise ValueError(f"Unrecognized bare symbol: {symbol!r}")
        code = raw.zfill(6)

    if explicit_exch is not None:
        return explicit_exch, code

    if code == "000001":
        exch = "SH" if asset_type == "index" else "SZ"
    elif code == "000300":
        exch = "SZ" if asset_type == "stock" else "SH"
    elif asset_type == "index" and code.startswith("000"):
        exch = "SH"
    elif code.startswith(_BSE_PREFIXES):
        exch = "BJ"
    elif code.startswith(_SH_PREFIXES):
        exch = "SH"
    elif code.startswith(_SZ_PREFIXES):
        exch = "SZ"
    else:
        exch = "SZ"
    return exch, code


def to_canonical_symbol(symbol: str, asset_type: AssetType = "auto") -> str:
    """Return canonical uppercase suffix format, e.g. `600519.SH`, `920001.BJ`."""
    exch, code = _extract_market_and_code(symbol, asset_type=asset_type)
    return f"{code}.{exch}"


def to_tdx_prefix(symbol: str, asset_type: AssetType = "auto") -> Tuple[str, str]:
    """Return `(lowercase_prefixed_symbol, bare_6_digit_code)`, e.g. `('sh600519', '600519')`."""
    exch, code = _extract_market_and_code(symbol, asset_type=asset_type)
    return f"{exch.lower()}{code}", code


def market_code_int(symbol: str, asset_type: AssetType = "auto") -> int:
    """Return TDX numeric market code: SZ=0, SH=1, BJ=2."""
    exch, _ = _extract_market_and_code(symbol, asset_type=asset_type)
    if exch == "SH":
        return 1
    if exch == "BJ":
        return 2
    return 0


def is_index_symbol(symbol: str) -> bool:
    try:
        canonical = to_canonical_symbol(symbol)
    except ValueError:
        return False
    code, _, exch = canonical.partition(".")
    return (exch == "SH" and code.startswith("000")) or (
        exch == "SZ" and code.startswith("399")
    )


def detect_board_type(symbol: str) -> BoardType:
    canonical = to_canonical_symbol(symbol)
    if is_index_symbol(canonical):
        return BoardType.INDEX
    code, _, exch = canonical.partition(".")
    if exch == "BJ" or code.startswith(_BSE_PREFIXES):
        return BoardType.BSE
    if exch == "SH" and code.startswith(("688", "689")):
        return BoardType.STAR
    if exch == "SZ" and code.startswith(("300", "301", "302")):
        return BoardType.GEM
    if exch in ("SH", "SZ"):
        return BoardType.MAIN
    return BoardType.UNKNOWN
