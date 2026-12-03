"""Cold/Hot Dual-Lake Manager (`hot_eod_300d.parquet`) & FreshnessValidator (`pre_market_sla.json`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import threading
from collections.abc import Mapping, Sequence
from typing import Any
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
        self.last_unregistered_ex_div_alerts: dict[str, dict[str, float]] = {}

    def _write_hot_parquet(self, df: pd.DataFrame) -> Path:
        import pyarrow as pa
        import pyarrow.parquet as pq

        lock_p = self.hot_path.parent / f".{self.hot_path.name}.lock"
        tmp = self.hot_path.parent / f".hot.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        table = pa.Table.from_pandas(df, preserve_index=False)
        with process_thread_lock(lock_p, shared=False):
            try:
                pq.write_table(table, tmp, compression="snappy", use_dictionary=True)
                os.replace(tmp, self.hot_path)
            except Exception:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
                raise
        return self.hot_path

    def build_hot_lake_from_frame(self, combined_df: pd.DataFrame) -> Path:
        """Vectorized rolling hot-lake builder from a single consolidated DataFrame."""
        if combined_df is None or combined_df.empty:
            raise DataStorageError("Cannot build hot lake from empty DataFrame.")
        work = combined_df.copy()
        work["date"] = pd.to_datetime(work["date"])
        work = (
            work.drop_duplicates(subset=["symbol", "date"], keep="last")
            .sort_values(["symbol", "date"])
            .groupby("symbol", sort=False)
            .tail(self.rolling_days)
            .reset_index(drop=True)
        )
        return self._write_hot_parquet(work)

    def build_hot_lake(self, symbol_frames: Mapping[str, pd.DataFrame]) -> Path:
        parts: list[pd.DataFrame] = []
        for sym, df in symbol_frames.items():
            if df is None or df.empty:
                continue
            canon = to_canonical_symbol(sym)
            if "symbol" in df.columns and (df["symbol"] == canon).all():
                parts.append(df)
            else:
                sub = df.copy()
                sub["symbol"] = canon
                parts.append(sub)
        if not parts:
            raise DataStorageError("Cannot build hot lake from empty symbol_frames.")
        combined = pd.concat(parts, ignore_index=True)
        return self.build_hot_lake_from_frame(combined)

    def load_hot_lake(self, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        lock_p = self.hot_path.parent / f".{self.hot_path.name}.lock"
        with process_thread_lock(lock_p, shared=True):
            if not self.hot_path.exists():
                return pd.DataFrame()
            df = pd.read_parquet(self.hot_path)
        if symbols:
            wanted = {to_canonical_symbol(s) for s in symbols}
            df = df[df["symbol"].isin(wanted)].copy()
        return df

    def update_hot_lake_from_frame(self, new_df: pd.DataFrame) -> Path:
        """Vectorized incremental merge of `new_df` into the rolling hot lake."""
        if new_df is None or new_df.empty:
            raise DataStorageError("Cannot update hot lake from empty DataFrame.")
        existing = self.load_hot_lake()
        if existing.empty:
            return self.build_hot_lake_from_frame(new_df)
        existing["date"] = pd.to_datetime(existing["date"])
        incoming = new_df.copy()
        incoming["date"] = pd.to_datetime(incoming["date"])
        return self.build_hot_lake_from_frame(pd.concat([existing, incoming], ignore_index=True))

    def update_hot_lake(self, symbol_frames: Mapping[str, pd.DataFrame]) -> Path:
        """Incrementally merge `symbol_frames` into the rolling hot lake (retaining `rolling_days`)."""
        parts: list[pd.DataFrame] = []
        for raw_sym, df in symbol_frames.items():
            if df is None or df.empty:
                continue
            canon = to_canonical_symbol(raw_sym)
            if "symbol" in df.columns and (df["symbol"] == canon).all():
                parts.append(df)
            else:
                sub = df.copy()
                sub["symbol"] = canon
                parts.append(sub)
        if not parts:
            raise DataStorageError("Cannot update hot lake from empty symbol_frames.")
        return self.update_hot_lake_from_frame(pd.concat(parts, ignore_index=True))

    def merge_live_quotes(
        self,
        quotes_by_sym: Mapping[str, Mapping[str, Any]],
        trade_date: date,
        base_df: pd.DataFrame | None = None,
        gbbq_df: pd.DataFrame | None = None,
    ) -> tuple[dict[str, pd.DataFrame], set[str]]:
        """Merge batch TDX quotes onto the hot EOD base in memory (Wyckoff `IntradayMemoryMerger` parity).

        - Truncates base bars strictly `< trade_date` to prevent duplicate/stale day rows.
        - Skips suspended quotes (`is_suspended` or `price <= 0` or `volume_shares <= 0`) and
          records them in the returned `suspended_symbols` set.
        - Cross-checks `quote.last_close` against `prev_raw_close * 0.995` when a GBBQ baseline is
          available; unregistered ex-div drops are recorded in `self.last_unregistered_ex_div_alerts`.
        - Returns `(merged_frames_by_symbol, suspended_symbols)`.
        """
        self.last_unregistered_ex_div_alerts = {}
        hot_df = self.load_hot_lake() if base_df is None else base_df.copy()
        if hot_df.empty:
            return {}, set()

        registered_ex_div: set[str] = set()
        eff_gbbq = gbbq_df
        if eff_gbbq is None:
            gbbq_p = self.lake_dir / "gbbq.parquet"
            if gbbq_p.exists():
                eff_gbbq = pd.read_parquet(gbbq_p)
        if eff_gbbq is not None and not eff_gbbq.empty and "symbol" in eff_gbbq.columns and "date" in eff_gbbq.columns:
            dt_series = pd.to_datetime(eff_gbbq["date"], errors="coerce").dt.date
            matched = eff_gbbq.loc[dt_series == trade_date, "symbol"]
            registered_ex_div = {to_canonical_symbol(str(s)) for s in matched.dropna().tolist()}

        hot_df["date"] = pd.to_datetime(hot_df["date"])
        trade_ts = pd.Timestamp(trade_date)
        hot_df = hot_df[hot_df["date"] < trade_ts]

        merged: dict[str, pd.DataFrame] = {}
        suspended: set[str] = set()
        norm_quotes = {to_canonical_symbol(k): v for k, v in quotes_by_sym.items()}

        for raw_sym, grp in hot_df.groupby("symbol", sort=False):
            canon = str(raw_sym)
            sub = grp.sort_values("date").tail(max(1, self.rolling_days - 1)).reset_index(drop=True)
            q = norm_quotes.get(canon)
            if q is None:
                merged[canon] = sub
                continue
            price = float(q.get("price", 0.0) or 0.0)
            vol_shares = float(q.get("volume_shares", 0.0) or 0.0)
            if bool(q.get("is_suspended", False)) or price <= 0.0 or vol_shares <= 0.0:
                suspended.add(canon)
                merged[canon] = sub
                continue
            last_close = float(q.get("last_close", 0.0) or 0.0)
            if not sub.empty and last_close > 0.0:
                prev_raw_close = float(sub["close"].iloc[-1])
                if prev_raw_close > 0.0 and last_close < prev_raw_close * 0.995 and canon not in registered_ex_div:
                    self.last_unregistered_ex_div_alerts[canon] = {
                        "prev_raw_close": prev_raw_close,
                        "quote_last_close": last_close,
                        "implied_k": round(last_close / prev_raw_close, 6),
                    }
            open_px = float(q.get("open", price) or price)
            high_px = max(float(q.get("high", price) or price), open_px, price)
            low_px = min(float(q.get("low", price) or price), open_px, price)
            row = pd.DataFrame(
                [
                    {
                        "date": trade_ts,
                        "open": open_px,
                        "high": high_px,
                        "low": low_px,
                        "close": price,
                        "volume": vol_shares,
                        "amount": float(q.get("amount", 0.0) or 0.0),
                        "symbol": canon,
                    }
                ]
            )
            merged[canon] = pd.concat([sub, row], ignore_index=True).tail(self.rolling_days).reset_index(drop=True)

        return merged, suspended


@dataclass(frozen=True, slots=True)
class FreshnessSLAReport:
    status: str  # "GREEN" | "RED"
    expected_trade_date: str
    checked_symbols: int
    stale_symbols: tuple[str, ...]
    missing_symbols: tuple[str, ...]


class FreshnessValidator:
    """Validates hot lake date freshness against AShareTradeCalendar and writes SLA gate JSON."""

    def __init__(self, calendar: AShareTradeCalendar | None = None) -> None:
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
        stale: list[str] = []
        missing: list[str] = []

        if hot_df.empty:
            missing = list(wanted)
        else:
            latest_by_sym: dict[str, date] = {}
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
    def assert_sla_green(
        sla_path: Path | str,
        *,
        expected_trade_date: date | str | None = None,
    ) -> dict[str, object]:
        p = Path(sla_path)
        if not p.exists():
            raise DataStorageError(f"SLA gate file missing (Fail-Closed): {p}")
        data = read_json_locked(p)
        if not isinstance(data, dict) or data.get("status") != "GREEN":
            raise DataStorageError(f"SLA gate RED or corrupt (Fail-Closed): {data}")
        if expected_trade_date is not None:
            exp_dt = date.fromisoformat(expected_trade_date) if isinstance(expected_trade_date, str) else expected_trade_date
            raw_sla_dt = data.get("expected_trade_date")
            if not isinstance(raw_sla_dt, str) or not raw_sla_dt:
                raise DataStorageError(f"SLA gate missing expected_trade_date (Fail-Closed): {data}")
            try:
                sla_dt = date.fromisoformat(raw_sla_dt)
            except ValueError as exc:
                raise DataStorageError(f"SLA gate corrupt expected_trade_date: {raw_sla_dt}") from exc
            if sla_dt < exp_dt:
                raise DataStorageError(
                    f"SLA gate STALE (Fail-Closed): sla_date={sla_dt.isoformat()} < expected={exp_dt.isoformat()}"
                )
        return data
