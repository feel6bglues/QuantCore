"""Strict causal OHLCV+amount data cleaner (zero bfill, zero synthetic amount)."""

from __future__ import annotations

import pandas as pd

from qcore_contracts.exceptions import DataContractError
from qcore_contracts.logging_utils import get_logger

logger = get_logger("qcore_data.cleaner")


class DataCleaner:
    def clean(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()

        out = df.copy()
        out.columns = [str(c).lower() for c in out.columns]
        self._assert_contract(out)

        for col in ("open", "high", "low", "close", "volume", "amount"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce")

        out["volume"] = out["volume"].fillna(0.0)
        # Preserve amount NaN untouched — NEVER synthesize close * volume
        out = out.dropna(subset=["date", "close"])
        out["date"] = pd.to_datetime(out["date"])
        # Strictly sort chronologically & deduplicate BEFORE causal ffill to forbid reverse-fill lookahead
        out = out.sort_values("date", kind="mergesort").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

        # Causal ffill ONLY (forbids bfill lookahead)
        for col in ("open", "high", "low"):
            if col in out.columns:
                out[col] = out[col].ffill()

        repaired = {"high": 0, "low": 0}
        if {"open", "high", "low", "close"}.issubset(out.columns):
            orig_h = out["high"].copy()
            orig_l = out["low"].copy()
            swapped = out["high"] < out["low"]
            if swapped.any():
                out.loc[swapped, ["high", "low"]] = out.loc[swapped, ["low", "high"]].to_numpy()
            out["high"] = out[["open", "close", "high"]].max(axis=1)
            out["low"] = out[["open", "close", "low"]].min(axis=1)
            repaired["high"] = int((orig_h != out["high"]).sum())
            repaired["low"] = int((orig_l != out["low"]).sum())

        price_cols = [c for c in ("open", "high", "low", "close") if c in out.columns]
        if price_cols:
            price_ok = (out[price_cols] > 0).all(axis=1)
            repaired["non_positive_prices_dropped"] = int((~price_ok).sum())
            out = out[price_ok].reset_index(drop=True)
        out.attrs["cleaner_repaired"] = repaired
        return out

    @staticmethod
    def _assert_contract(df: pd.DataFrame) -> None:
        missing = [c for c in ("date", "close") if c not in df.columns]
        if missing:
            raise DataContractError(f"Missing required columns: {missing}")
        if "amount" not in df.columns:
            raise DataContractError("Missing 'amount' column (synthesizing close*volume is forbidden)")
        if "volume" not in df.columns:
            if "vol" in df.columns:
                raise DataContractError("Detected legacy 'vol' column; rename upstream to 'volume'")
            raise DataContractError("Missing required 'volume' column")
