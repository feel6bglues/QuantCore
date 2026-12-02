"""Read-only data validation gate (checks `adj_factor`, blocks NaN & OHLC violations)."""

from __future__ import annotations

import pandas as pd

from qcore_contracts.logging_utils import get_logger

logger = get_logger("qcore_data.validator")


class DataValidator:
    REQUIRED_COLS = ("date", "symbol", "open", "high", "low", "close", "volume", "amount")

    def validate(self, df: pd.DataFrame, require_adjusted: bool = False) -> bool:
        if df is None or df.empty:
            return False
        for col in self.REQUIRED_COLS:
            if col not in df.columns:
                logger.warning("DataValidator: missing column %s", col)
                return False

        core = ["open", "high", "low", "close", "volume"]
        if df[core].isna().any().any():
            logger.error("DataValidator: NaN detected in core OHLCV columns")
            return False
        if (df["high"] < df["low"]).any():
            return False
        if ((df["high"] < df["open"]) | (df["high"] < df["close"])).any():
            return False
        if ((df["low"] > df["open"]) | (df["low"] > df["close"])).any():
            return False
        if (df["volume"] < 0).any():
            return False
        if require_adjusted:
            if "adj_factor" not in df.columns:
                logger.error("DataValidator: missing 'adj_factor' on adjusted frame")
                return False
            if df["adj_factor"].isna().any() or (df["adj_factor"] <= 0).any():
                logger.error("DataValidator: invalid non-positive/NaN 'adj_factor'")
                return False
        return True
