"""A-Share official trading calendar implementing TradeCalendarProtocol."""

from __future__ import annotations

from datetime import date, timedelta
from collections.abc import Iterable


# Official SSE/SZSE market holidays (2025-2026 core statutory closures; extensible via constructor)
_DEFAULT_HOLIDAYS_ISO = (
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
)


class AShareTradeCalendar:
    """Deterministic A-share trading calendar (satisfies TradeCalendarProtocol)."""

    def __init__(self, extra_holidays: Iterable[date] = ()) -> None:
        self._holidays: set[date] = {date.fromisoformat(s) for s in _DEFAULT_HOLIDAYS_ISO}
        self._holidays.update(extra_holidays)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self._holidays

    def next_trading_day(self, d: date) -> date:
        cur = d + timedelta(days=1)
        while not self.is_trading_day(cur):
            cur += timedelta(days=1)
        return cur

    def prev_trading_day(self, d: date) -> date:
        cur = d - timedelta(days=1)
        while not self.is_trading_day(cur):
            cur -= timedelta(days=1)
        return cur

    def latest_trading_day(self, as_of: date) -> date:
        return as_of if self.is_trading_day(as_of) else self.prev_trading_day(as_of)
