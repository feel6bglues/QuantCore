"""Causal CSI 300 market volatility & trend regime exposure gate (v2.3.0)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class RegimeGateDecision:
    exposure_scale: float
    regime_label: str
    realized_vol_ann: float


class MarketRegimeVolatilityGate:
    """Strictly causal market regime scaler protecting against systemic A-share drawdowns.

    Uses only benchmark prices up to and including decision date `t`:
    - NORMAL_TREND: full exposure (`1.0`).
    - HIGH_VOL_CAUTION: realized annualized vol exceeds `vol_cap_ann` -> target-vol scaling down to `min_exposure`.
    - BEAR_STRESS: price below `ma_window` AND realized vol exceeds `stress_vol_ann` -> `min_exposure`.
    """

    def __init__(
        self,
        vol_window: int = 20,
        ma_window: int = 60,
        vol_cap_ann: float = 0.25,
        stress_vol_ann: float = 0.20,
        min_exposure: float = 0.50,
    ) -> None:
        self.vol_window = int(vol_window)
        self.ma_window = int(ma_window)
        self.vol_cap_ann = float(vol_cap_ann)
        self.stress_vol_ann = float(stress_vol_ann)
        self.min_exposure = float(min_exposure)

    def evaluate(self, benchmark_close_history: np.ndarray) -> RegimeGateDecision:
        arr = np.asarray(benchmark_close_history, dtype=np.float64)
        arr = arr[np.isfinite(arr) & (arr > 0)]
        if len(arr) < max(self.vol_window + 1, self.ma_window):
            return RegimeGateDecision(exposure_scale=1.0, regime_label="WARMUP_FULL", realized_vol_ann=0.0)

        rets = np.diff(arr[-(self.vol_window + 1) :]) / arr[-(self.vol_window + 1) : -1]
        vol_ann = float(np.std(rets, ddof=1) * np.sqrt(252.0))
        ma = float(np.mean(arr[-self.ma_window :]))
        last_px = float(arr[-1])

        if last_px < ma and vol_ann > self.stress_vol_ann:
            scale = max(self.min_exposure, min(1.0, self.stress_vol_ann / max(vol_ann, 1e-6)))
            return RegimeGateDecision(exposure_scale=round(scale, 4), regime_label="BEAR_STRESS", realized_vol_ann=round(vol_ann, 4))
        if vol_ann > self.vol_cap_ann:
            scale = max(self.min_exposure, min(1.0, self.vol_cap_ann / max(vol_ann, 1e-6)))
            return RegimeGateDecision(exposure_scale=round(scale, 4), regime_label="HIGH_VOL_CAUTION", realized_vol_ann=round(vol_ann, 4))
        return RegimeGateDecision(exposure_scale=1.0, regime_label="NORMAL_TREND", realized_vol_ann=round(vol_ann, 4))
