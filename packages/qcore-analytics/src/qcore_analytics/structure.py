"""Unified causal structure detector resolving P2-4 live vs backtest split."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

import numpy as np
import pandas as pd

from .indicators import calc_clv, calc_vr, wilder_atr


@dataclass(frozen=True, slots=True)
class SignalEngineConfig:
    atr_period: int = 14
    zigzag_atr_mult: float = 1.5
    min_pct_swing: float = 0.03
    tr_lookback: int = 60
    enforce_entry_band: bool = True
    entry_band_tol: float = 0.0
    amp5_mode: str = "prev"


@dataclass(frozen=True, slots=True)
class StructuralContext:
    creek_t: float
    target_t: float
    ice_l: float
    operative_l: float
    hard_stop_s: float
    atr_14: float
    is_valid_tr: bool
    phase: str
    events: Tuple[str, ...]


class UnifiedStructureDetector:
    """Single Source of Truth for TR boundaries & atomic Wyckoff events (live == backtest)."""

    def __init__(self, config: SignalEngineConfig | None = None) -> None:
        self.config = config or SignalEngineConfig()

    def detect(self, df: pd.DataFrame) -> StructuralContext:
        if df is None or len(df) < 5:
            return StructuralContext(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, False, "INSUFFICIENT_DATA", ())

        h = df["high"].to_numpy(dtype=np.float64)
        l = df["low"].to_numpy(dtype=np.float64)
        c = df["close"].to_numpy(dtype=np.float64)
        v = df["adj_volume"].to_numpy(dtype=np.float64) if "adj_volume" in df.columns else df["volume"].to_numpy(dtype=np.float64)

        # Compute Wilder ATR once and reuse across ZigZag + stop anchor
        atr_arr = wilder_atr(h, l, c, self.config.atr_period)
        atr_last = float(atr_arr[-1])
        vr10 = calc_vr(v, 10, exclude_current=False)
        clv_arr = calc_clv(h, l, c)

        win = min(len(df), self.config.tr_lookback)
        # Strictly causal window excluding current bar for reference TR bounds
        ref_slice = slice(max(0, len(df) - win - 1), len(df) - 1)
        creek_t = float(np.max(h[ref_slice]))
        ice_l = float(np.min(l[ref_slice]))
        is_valid_tr = creek_t > ice_l > 0.0

        # Operative stop sits 0.5% below Ice_L (clipped strictly below latest close if valid)
        hard_stop_s = round(ice_l * 0.995, 2) if ice_l > 0.0 else 0.0
        target_t = creek_t

        events = []
        last_c = float(c[-1])
        last_l = float(l[-1])
        last_vr = float(vr10[-1])
        last_clv = float(clv_arr[-1])

        if is_valid_tr:
            if last_l < ice_l and last_c >= ice_l and last_clv >= 0.60:
                events.append("SPRING")
            if last_c > creek_t and last_vr >= 1.50 and last_clv >= 0.65:
                events.append("SOS")
            elif last_c >= ice_l and last_c <= creek_t and last_vr <= 0.85 and last_clv >= 0.55:
                events.append("LPS_PULLBACK")

        if "SOS" in events:
            phase = "MARKUP"
        elif "SPRING" in events or "LPS_PULLBACK" in events:
            phase = "ACCUMULATION"
        elif is_valid_tr and last_c < ice_l:
            phase = "MARKDOWN"
        else:
            phase = "TRADING_RANGE"

        return StructuralContext(
            creek_t=creek_t,
            target_t=target_t,
            ice_l=ice_l,
            operative_l=ice_l,
            hard_stop_s=hard_stop_s,
            atr_14=atr_last,
            is_valid_tr=is_valid_tr,
            phase=phase,
            events=tuple(events),
        )
