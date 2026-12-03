"""Dual-key `(market, code6)` Fail-Closed GBBQ corporate-action adjuster with `adj_volume`."""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd

from qcore_contracts.exceptions import GbbqBaselineMissingError
from qcore_contracts.symbol import to_canonical_symbol

AdjustType = Literal["qfq", "hfq", "none"]


class CorporateActionAdjuster:
    """Single-track QFQ/HFQ adjuster keyed by canonical `(exch, code6)`.

    Guarantees:
    - Fail-Closed on missing/empty GBBQ baseline or invalid factors.
    - Chains `prev_close -> ex_price` sequentially when multiple corporate actions
      occur during a single trading suspension and map to the same resumption bar.
    - Computes `adj_volume = volume / adj_factor` so `adj_close * adj_volume == close * volume`
      (prevents split-day VR5/VR10 volume-ratio spikes).
    - No module-level frozen `REAL_TODAY` constant.
    """

    def __init__(self, gbbq_df: pd.DataFrame) -> None:
        if gbbq_df is None or gbbq_df.empty:
            raise GbbqBaselineMissingError("GBBQ baseline is missing or empty (Fail-Closed)")
        self._events_by_key: dict[tuple[str, str], pd.DataFrame] = {}
        df = gbbq_df.copy()
        df["date"] = pd.to_datetime(df["date"])
        if "symbol" in df.columns:
            canon = df["symbol"].map(to_canonical_symbol)
            df["_code6"] = canon.str.slice(0, 6)
            df["_exch"] = canon.str.slice(7, 9)
        else:
            raise GbbqBaselineMissingError("GBBQ DataFrame must carry canonical 'symbol' column")

        for col in ("cash", "split", "rights", "r_price"):
            if col not in df.columns:
                df[col] = 0.0
        agg = (
            df.groupby(["_exch", "_code6", "date"], as_index=False)
            .agg({"cash": "sum", "split": "sum", "rights": "sum", "r_price": "max"})
            .sort_values(["_exch", "_code6", "date"])
        )
        for (exch, code6), grp in agg.groupby(["_exch", "_code6"]):
            self._events_by_key[(str(exch), str(code6))] = grp.reset_index(drop=True)

    def _key(self, symbol: str) -> tuple[str, str]:
        canon = to_canonical_symbol(symbol)
        code6, _, exch = canon.partition(".")
        return exch, code6

    def adjust(self, df: pd.DataFrame, symbol: str, adjust_type: AdjustType = "qfq") -> pd.DataFrame:
        if df.empty or adjust_type == "none":
            return df.copy()

        out = df.copy().sort_values("date").reset_index(drop=True)
        out["date"] = pd.to_datetime(out["date"])
        events = self._events_by_key.get(self._key(symbol))

        n = len(out)
        factors = np.ones(n, dtype=np.float64)
        if events is not None and not events.empty:
            dates = out["date"].to_numpy()
            closes = out["close"].to_numpy(dtype=np.float64)
            last_idx = -1
            chained_prev_close = 0.0
            for row in events.itertuples(index=False):
                ev_dt = np.datetime64(row.date)
                idx = int(np.searchsorted(dates, ev_dt, side="left"))
                if idx <= 0 or idx >= n:
                    continue
                prev_close = chained_prev_close if idx == last_idx else float(closes[idx - 1])
                if prev_close <= 0:
                    continue
                # Exchange ex-rights formula: (prev_close - cash + rights * r_price) / (1 + split + rights)
                denom = 1.0 + float(row.split) + float(row.rights)
                if denom <= 0:
                    raise ValueError(f"Invalid split/rights denominator={denom} for {symbol}")
                ex_price = (prev_close - float(row.cash) + float(row.rights) * float(row.r_price)) / denom
                if ex_price <= 0:
                    raise ValueError(f"Non-positive ex-rights price={ex_price} for {symbol}")
                step_ratio = prev_close / ex_price
                factors[idx:] *= step_ratio
                last_idx = idx
                chained_prev_close = ex_price

        if not np.isfinite(factors).all() or (factors <= 0).any():
            raise ValueError(f"Invalid non-positive/non-finite adjustment factors for {symbol}")

        ratio = factors / factors[-1] if adjust_type == "qfq" else factors
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out[col] = out[col].astype(np.float64) * ratio
        out["adj_factor"] = ratio
        if "volume" in out.columns:
            out["adj_volume"] = out["volume"].astype(np.float64) / ratio
        return out
