"""A-Share official trading calendar implementing TradeCalendarProtocol."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)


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
    """Deterministic A-share trading calendar (satisfies TradeCalendarProtocol).

    Two construction modes:
    - Default: weekend rule + hardcoded recent (2025-2026) statutory holidays. Fine for
      freshness/SLA gating on recent dates, but imprecise for historical backfills.
    - ``trade_dates``: an authoritative trading-day set (e.g. AkShare Sina calendar or
      ``trade_calendar.csv``). When provided it takes precedence and is exact across the
      full covered history.
    """

    def __init__(
        self,
        extra_holidays: Iterable[date] = (),
        *,
        trade_dates: Iterable[date] | None = None,
    ) -> None:
        self._holidays: set[date] = {date.fromisoformat(s) for s in _DEFAULT_HOLIDAYS_ISO}
        self._holidays.update(extra_holidays)
        self._trade_dates: set[date] | None = {date.fromisoformat(d) if isinstance(d, str) else d for d in trade_dates} if trade_dates is not None else None
        self._min_trade_date: date | None = min(self._trade_dates) if self._trade_dates else None
        self._max_trade_date: date | None = max(self._trade_dates) if self._trade_dates else None

    def _is_weekday_non_holiday(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self._holidays

    def is_trading_day(self, d: date) -> bool:
        if self._trade_dates is not None:
            return d in self._trade_dates
        return self._is_weekday_non_holiday(d)

    def next_trading_day(self, d: date) -> date:
        cur = d + timedelta(days=1)
        if self._trade_dates is not None and (self._max_trade_date is None or cur > self._max_trade_date):
            while not self._is_weekday_non_holiday(cur):
                cur += timedelta(days=1)
            return cur
        while not self.is_trading_day(cur):
            cur += timedelta(days=1)
        return cur

    def prev_trading_day(self, d: date) -> date:
        cur = d - timedelta(days=1)
        if self._trade_dates is not None and (self._min_trade_date is None or cur < self._min_trade_date):
            while not self._is_weekday_non_holiday(cur):
                cur -= timedelta(days=1)
            return cur
        while not self.is_trading_day(cur):
            cur -= timedelta(days=1)
        return cur

    def latest_trading_day(self, as_of: date) -> date:
        return as_of if self.is_trading_day(as_of) else self.prev_trading_day(as_of)


def load_trade_calendar(
    csv_path: str | Path | None = None,
    *,
    prefer_network: bool = True,
    save_csv: str | Path | None = None,
) -> AShareTradeCalendar:
    """Build an authoritative `AShareTradeCalendar` from AkShare (Sina) or a trade_calendar CSV.

    Tries the AkShare Sina trade-date history first (full 1990->current+1Y, exact holidays),
    optionally persisting to `save_csv` for offline reuse, then falls back to `csv_path`,
    and finally to the default hardcoded-holiday calendar if neither is available.
    """
    import pandas as pd

    def _to_days(series: pd.Series) -> set[date]:
        return {d.date() if hasattr(d, "date") else d for d in pd.to_datetime(series)}

    days: set[date] | None = None

    if prefer_network:
        try:
            import akshare as ak

            cal_fn = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(ak, "tool_trade_date_hist_sina", None)
            if cal_fn is None:
                raise AttributeError("akshare missing trade calendar function")
            cal = cal_fn()
            col = "trade_date" if "trade_date" in cal.columns else cal.columns[0]
            days = _to_days(cal[col])
            logger.info("trade calendar loaded from AkShare Sina: %d days", len(days))
            if save_csv is not None and days:
                out_p = Path(save_csv)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                tmp_p = out_p.with_name(f".{out_p.name}.tmp")
                pd.DataFrame({"trade_date": [d.isoformat() for d in sorted(days)]}).to_csv(tmp_p, index=False)
                tmp_p.replace(out_p)
        except Exception as exc:  # network / akshare unavailable -> fall through
            logger.debug("AkShare trade calendar unavailable: %s", exc)

    if days is None and csv_path is not None:
        p = Path(csv_path)
        if p.exists():
            df = pd.read_csv(p, encoding="utf-8-sig")
            col = "trade_date" if "trade_date" in df.columns else df.columns[0]
            days = _to_days(df[col])
            logger.info("trade calendar loaded from CSV %s: %d days", p, len(days))

    if days is None:
        logger.warning("No authoritative trade calendar source; using hardcoded-holiday fallback.")
        return AShareTradeCalendar()
    return AShareTradeCalendar(trade_dates=days)
