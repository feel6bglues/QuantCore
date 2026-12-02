"""Cold/Hot Dual-Lake Manager (`hot_eod_300d.parquet`) & FreshnessValidator (`pre_market_sla.json`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import threading
from typing import Dict, List, Mapping, Optional, Sequence
import uuid

import pandas as pd

from qcore_contracts import DataStorageError, to_canonical_symbol
from qcore_infra import atomic_write_json, process_thread_lock, read_json_locked

from .trade_calendar import AShareTradeCalendar


class HotLakeManager:
    """Maintains a consolidated 300-day rolling Parquet hot lake for fast pre-market/intraday loads."""

    def __init__(self, lake_dir: Path | str, rolling_days: int = 300) -> None:
        self.lake_dir = Path(lake_dir).resolve()
        self.lake_dir.mkdir(parents=True, exist_ok=True)
        self.rolling_days = int(rolling_days)
        self.hot_path = self.lake_dir / f"hot_eod_{self.rolling_days}d.parquet"

    def build_hot_lake(self, symbol_frames: Mapping[str, pd.DataFrame]) -> Path:
        parts: List[pd.DataFrame] = []
        for sym, df in symbol_frames.items():
            if df is None or df.empty:
                continue
            sub = df.sort_values("date").tail(self.rolling_days).copy()
            sub["symbol"] = to_canonical_symbol(sym)
            parts.append(sub)
        if not parts:
            raise DataStorageError("Cannot build hot lake from empty symbol_frames.")
        combined = pd.concat(parts, ignore_index=True)

        lock_p = self.hot_path.parent / f".{self.hot_path.name}.lock"
        tmp = self.hot_path.parent / f".hot.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        with process_thread_lock(lock_p, shared=False):
            try:
                combined.to_parquet(tmp, index=False)
                os.replace(tmp, self.hot_path)
            except Exception:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
                raise
        return self.hot_path

    def load_hot_lake(self, symbols: Optional[Sequence[str]] = None) -> pd.DataFrame:
        lock_p = self.hot_path.parent / f".{self.hot_path.name}.lock"
        with process_thread_lock(lock_p, shared=True):
            if not self.hot_path.exists():
                return pd.DataFrame()
            df = pd.read_parquet(self.hot_path)
        if symbols:
            wanted = {to_canonical_symbol(s) for s in symbols}
            df = df[df["symbol"].isin(wanted)].copy()
        return df


@dataclass(frozen=True, slots=True)
class FreshnessSLAReport:
    status: str  # "GREEN" | "RED"
    expected_trade_date: str
    checked_symbols: int
    stale_symbols: tuple[str, ...]
    missing_symbols: tuple[str, ...]


class FreshnessValidator:
    """Validates hot lake date freshness against AShareTradeCalendar and writes SLA gate JSON."""

    def __init__(self, calendar: Optional[AShareTradeCalendar] = None) -> None:
        self._calendar = calendar or AShareTradeCalendar()

    def validate_and_write_sla(
        self,
        hot_df: pd.DataFrame,
        expected_symbols: Sequence[str],
        as_of_date: date,
        sla_path: Path | str,
    ) -> FreshnessSLAReport:
        expected_td = self._calendar.latest_trading_day(as_of_date)
        wanted = [to_canonical_symbol(s) for s in expected_symbols]
        stale: List[str] = []
        missing: List[str] = []

        if hot_df.empty:
            missing = list(wanted)
        else:
            latest_by_sym: Dict[str, date] = {}
            tmp = hot_df[["symbol", "date"]].copy()
            tmp["d"] = pd.to_datetime(tmp["date"]).dt.date
            for sym, max_d in tmp.groupby("symbol")["d"].max().items():
                latest_by_sym[str(sym)] = max_d
            for sym in wanted:
                if sym not in latest_by_sym:
                    missing.append(sym)
                elif latest_by_sym[sym] < expected_td:
                    stale.append(sym)

        status = "GREEN" if (not stale and not missing) else "RED"
        report = FreshnessSLAReport(
            status=status,
            expected_trade_date=expected_td.isoformat(),
            checked_symbols=len(wanted),
            stale_symbols=tuple(stale),
            missing_symbols=tuple(missing),
        )
        atomic_write_json(
            sla_path,
            {
                "status": report.status,
                "expected_trade_date": report.expected_trade_date,
                "checked_symbols": report.checked_symbols,
                "stale_symbols": list(report.stale_symbols),
                "missing_symbols": list(report.missing_symbols),
            },
        )
        return report

    @staticmethod
    def assert_sla_green(sla_path: Path | str) -> Dict[str, object]:
        p = Path(sla_path)
        if not p.exists():
            raise DataStorageError(f"SLA gate file missing (Fail-Closed): {p}")
        data = read_json_locked(p)
        if not isinstance(data, dict) or data.get("status") != "GREEN":
            raise DataStorageError(f"SLA gate RED or corrupt (Fail-Closed): {data}")
        return data
