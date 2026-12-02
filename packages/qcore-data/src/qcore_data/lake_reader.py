"""Unified Read-Only Market Data Lake Reader (`tier1..4 + delisted + indices + gbbq + hot_eod`)."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from collections.abc import Sequence

import pandas as pd
import pyarrow.parquet as pq

from qcore_contracts import DataStorageError, to_canonical_symbol

from .adjuster import AdjustType, CorporateActionAdjuster
from .storage import LakeStorageManager

_TIER_FILES: tuple[str, ...] = (
    "tier1_largemid.parquet",
    "tier2_smallmain.parquet",
    "tier3_star.parquet",
    "tier4_beijing.parquet",
)
_BAR_COLS: tuple[str, ...] = ("date", "open", "high", "low", "close", "volume", "amount", "symbol")


class MarketLakeReader:
    """Unified read-only facade over QuantCore's consolidated & per-symbol Parquet data lake."""

    def __init__(self, lake_dir: Path | str) -> None:
        self.lake_dir = Path(lake_dir).resolve()
        self._storage = LakeStorageManager(self.lake_dir)

    def _parquet_files(self, *, include_delisted: bool) -> list[Path]:
        files = [self.lake_dir / name for name in _TIER_FILES if (self.lake_dir / name).exists()]
        if include_delisted:
            delisted_p = self.lake_dir / "delisted.parquet"
            if delisted_p.exists():
                files.append(delisted_p)
        return files

    @staticmethod
    def _read_filtered_parquet(
        path: Path,
        symbols: set[str] | None,
        start_date: date | None,
        end_date: date | None,
    ) -> pd.DataFrame:
        filters: list[tuple[str, str, object]] = []
        if symbols:
            filters.append(("symbol", "in", sorted(symbols)))
        if start_date is not None:
            filters.append(("date", ">=", pd.Timestamp(start_date)))
        if end_date is not None:
            filters.append(("date", "<=", pd.Timestamp(end_date)))
        table = pq.read_table(path, filters=filters or None)
        if table.num_rows == 0:
            return pd.DataFrame(columns=list(_BAR_COLS))
        df = table.to_pandas()
        df["date"] = pd.to_datetime(df["date"])
        return df

    def list_available_symbols(self, *, include_delisted: bool = True) -> list[str]:
        """Return sorted canonical symbols present in the consolidated lake."""
        syms: set[str] = set()
        for p in self._parquet_files(include_delisted=include_delisted):
            tbl = pq.read_table(p, columns=["symbol"])
            syms.update(str(s) for s in tbl["symbol"].unique().to_pylist())
        if not syms and self._storage.daily_dir.exists():
            syms.update(p.stem for p in self._storage.daily_dir.glob("*.parquet"))
        return sorted(syms)

    def load_gbbq(self) -> pd.DataFrame:
        """Load normalized `gbbq.parquet` (or fail-closed if absent/empty)."""
        gbbq_p = self.lake_dir / "gbbq.parquet"
        if not gbbq_p.exists():
            raise DataStorageError(f"GBBQ file missing in {self.lake_dir}")
        df = pd.read_parquet(gbbq_p)
        if df.empty:
            raise DataStorageError(f"GBBQ file is empty: {gbbq_p}")
        return df

    def load_bars(
        self,
        symbols: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        *,
        include_delisted: bool = True,
        adjust: AdjustType = "none",
    ) -> pd.DataFrame:
        """Load OHLCV bars from tier + delisted lakes (falling back to per-symbol storage)."""
        wanted = {to_canonical_symbol(s) for s in symbols} if symbols else None
        files = self._parquet_files(include_delisted=include_delisted)
        parts: list[pd.DataFrame] = []
        for p in files:
            df = self._read_filtered_parquet(p, wanted, start_date, end_date)
            if not df.empty:
                parts.append(df)

        if not parts and wanted:
            for sym in sorted(wanted):
                df = self._storage.read_daily(sym)
                if df.empty:
                    continue
                df = df.copy()
                df["date"] = pd.to_datetime(df["date"])
                if start_date is not None:
                    df = df[df["date"] >= pd.Timestamp(start_date)]
                if end_date is not None:
                    df = df[df["date"] <= pd.Timestamp(end_date)]
                if not df.empty:
                    parts.append(df)

        if not parts:
            return pd.DataFrame(columns=list(_BAR_COLS))

        combined = (
            pd.concat(parts, ignore_index=True)
            .drop_duplicates(subset=["symbol", "date"], keep="last")
            .sort_values(["symbol", "date"])
            .reset_index(drop=True)
        )
        if adjust == "none":
            return combined

        adjuster = CorporateActionAdjuster(self.load_gbbq())
        adjusted_parts = [
            adjuster.adjust(grp, str(sym), adjust_type=adjust)
            for sym, grp in combined.groupby("symbol", sort=False)
        ]
        return pd.concat(adjusted_parts, ignore_index=True)

    def load_index_bars(
        self,
        symbols: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> pd.DataFrame:
        """Load index OHLCV bars from `indices.parquet`."""
        idx_p = self.lake_dir / "indices.parquet"
        if not idx_p.exists():
            return pd.DataFrame(columns=list(_BAR_COLS))
        wanted = {to_canonical_symbol(s, asset_type="index") for s in symbols} if symbols else None
        df = self._read_filtered_parquet(idx_p, wanted, start_date, end_date)
        return df.sort_values(["symbol", "date"]).reset_index(drop=True)

    def load_close_panel(
        self,
        symbols: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        *,
        include_delisted: bool = True,
        adjust: AdjustType = "qfq",
    ) -> pd.DataFrame:
        """Assemble an aligned `(date x symbol)` close-price matrix ready for factor/alpha models."""
        bars = self.load_bars(
            symbols=symbols,
            start_date=start_date,
            end_date=end_date,
            include_delisted=include_delisted,
            adjust=adjust,
        )
        if bars.empty:
            return pd.DataFrame()
        return bars.pivot(index="date", columns="symbol", values="close").sort_index()

    def _load_filtered_financial_table(
        self,
        filename: str,
        symbols: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> pd.DataFrame:
        path = self.lake_dir / filename
        if not path.exists():
            raise DataStorageError(f"Financial table missing in {self.lake_dir}: {filename}")
        filters: list[tuple[str, str, object]] = []
        if symbols:
            wanted = sorted({to_canonical_symbol(s, asset_type="stock") for s in symbols})
            filters.append(("symbol", "in", wanted))
        if start_date is not None:
            filters.append(("date", ">=", pd.Timestamp(start_date)))
        if end_date is not None:
            filters.append(("date", "<=", pd.Timestamp(end_date)))
        tbl = pq.read_table(path, filters=filters or None)
        if tbl.num_rows == 0:
            return pd.DataFrame(columns=tbl.column_names)
        return tbl.to_pandas()

    def load_pit_fundamentals(self, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        """Load Table A (`pit_fundamentals.parquet`) for `PITFinancialBridge` / PE / PB / Z_CNMM."""
        return self._load_filtered_financial_table("pit_fundamentals.parquet", symbols=symbols)

    def load_pit_cnmm_qar(self, symbols: Sequence[str] | None = None) -> pd.DataFrame:
        """Load Table B (`pit_cnmm_qar.parquet`) for `build_pit_cnmm_qar_panel`."""
        return self._load_filtered_financial_table("pit_cnmm_qar.parquet", symbols=symbols)

    def load_pit_chip_margin(
        self,
        symbols: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> pd.DataFrame:
        """Load TDX chip/margin/Northbound/market-cap series (`pit_chip_margin.parquet`)."""
        return self._load_filtered_financial_table(
            "pit_chip_margin.parquet",
            symbols=symbols,
            start_date=start_date,
            end_date=end_date,
        )
