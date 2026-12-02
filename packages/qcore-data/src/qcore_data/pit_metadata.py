"""Point-in-Time (PIT) Metadata Interval Store: SW Industry, ST Status, Dynamic Total Shares."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Tuple

from qcore_contracts import to_canonical_symbol


@dataclass(frozen=True, slots=True)
class PITInterval:
    start_date: date
    end_date: Optional[date]  # None means open-ended (active through present)
    value: object


class PITIntervalStore:
    """Point-in-Time interval lookup store eliminating static-industry, ST, and share lookahead."""

    def __init__(self) -> None:
        self._industries: Dict[str, List[PITInterval]] = {}
        self._st_flags: Dict[str, List[PITInterval]] = {}
        self._total_shares: Dict[str, List[PITInterval]] = {}

    @staticmethod
    def _add(store: Dict[str, List[PITInterval]], symbol: str, start: date, end: Optional[date], value: object) -> None:
        canon = to_canonical_symbol(symbol)
        items = store.setdefault(canon, [])
        items.append(PITInterval(start, end, value))
        items.sort(key=lambda x: x.start_date)

    @staticmethod
    def _lookup(store: Dict[str, List[PITInterval]], symbol: str, as_of: date) -> Optional[object]:
        canon = to_canonical_symbol(symbol)
        items = store.get(canon)
        if not items:
            return None
        matched: Optional[object] = None
        for iv in items:
            if iv.start_date <= as_of and (iv.end_date is None or as_of <= iv.end_date):
                matched = iv.value
        return matched

    def add_industry_interval(self, symbol: str, start_date: date, end_date: Optional[date], sw_l1_code: str) -> None:
        self._add(self._industries, symbol, start_date, end_date, str(sw_l1_code))

    def add_st_interval(self, symbol: str, start_date: date, end_date: Optional[date], is_st: bool) -> None:
        self._add(self._st_flags, symbol, start_date, end_date, bool(is_st))

    def add_shares_interval(self, symbol: str, start_date: date, end_date: Optional[date], total_shares: float) -> None:
        self._add(self._total_shares, symbol, start_date, end_date, float(total_shares))

    def resolve_industry(self, symbol: str, as_of_date: date) -> Optional[str]:
        val = self._lookup(self._industries, symbol, as_of_date)
        return str(val) if val is not None else None

    def is_st_as_of(self, symbol: str, as_of_date: date) -> bool:
        val = self._lookup(self._st_flags, symbol, as_of_date)
        return bool(val) if val is not None else False

    def total_shares_as_of(self, symbol: str, as_of_date: date) -> Optional[float]:
        val = self._lookup(self._total_shares, symbol, as_of_date)
        return float(val) if val is not None else None
