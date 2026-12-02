"""Point-in-Time (PIT) Metadata Interval Store: SW Industry, ST Status, Dynamic Total Shares."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from qcore_contracts import to_canonical_symbol


@dataclass(frozen=True, slots=True)
class PITInterval:
    start_date: date
    end_date: date | None  # None means open-ended (active through present)
    value: object


class PITIntervalStore:
    """Point-in-Time interval lookup store eliminating static-industry, ST, and share lookahead."""

    def __init__(self) -> None:
        self._industries: dict[str, list[PITInterval]] = {}
        self._st_flags: dict[str, list[PITInterval]] = {}
        self._total_shares: dict[str, list[PITInterval]] = {}

    @staticmethod
    def _add(store: dict[str, list[PITInterval]], symbol: str, start: date, end: date | None, value: object) -> None:
        canon = to_canonical_symbol(symbol)
        items = store.setdefault(canon, [])
        items.append(PITInterval(start, end, value))
        items.sort(key=lambda x: x.start_date)

    @staticmethod
    def _lookup(store: dict[str, list[PITInterval]], symbol: str, as_of: date) -> object | None:
        canon = to_canonical_symbol(symbol)
        items = store.get(canon)
        if not items:
            return None
        matched: object | None = None
        for iv in items:
            if iv.start_date <= as_of and (iv.end_date is None or as_of <= iv.end_date):
                matched = iv.value
        return matched

    def add_industry_interval(self, symbol: str, start_date: date, end_date: date | None, sw_l1_code: str) -> None:
        self._add(self._industries, symbol, start_date, end_date, str(sw_l1_code))

    def add_st_interval(self, symbol: str, start_date: date, end_date: date | None, is_st: bool) -> None:
        self._add(self._st_flags, symbol, start_date, end_date, bool(is_st))

    def add_shares_interval(self, symbol: str, start_date: date, end_date: date | None, total_shares: float) -> None:
        self._add(self._total_shares, symbol, start_date, end_date, float(total_shares))

    def resolve_industry(self, symbol: str, as_of_date: date) -> str | None:
        val = self._lookup(self._industries, symbol, as_of_date)
        return str(val) if val is not None else None

    def is_st_as_of(self, symbol: str, as_of_date: date) -> bool:
        val = self._lookup(self._st_flags, symbol, as_of_date)
        return bool(val) if val is not None else False

    def total_shares_as_of(self, symbol: str, as_of_date: date) -> float | None:
        val = self._lookup(self._total_shares, symbol, as_of_date)
        return float(val) if isinstance(val, (int, float, str)) else None
