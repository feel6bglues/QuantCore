"""NaN-safe Historical Simulation Tail Risk (honest naming, np.nanpercentile, Fail-Closed)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True, slots=True)
class TailRiskSnapshot:
    var_95: float
    var_99: float
    cvar_95: float
    cvar_99: float
    max_drawdown: float
    ann_volatility: float
    regime: str  # CRISIS | HIGH_VOL | NORMAL


class HistoricalSimulationRisk:
    def __init__(self, lookback_days: int = 252, crisis_vol: float = 0.45, high_vol: float = 0.30, periods_per_year: float = 252.0) -> None:
        self.lookback_days = lookback_days
        self.crisis_vol = crisis_vol
        self.high_vol = high_vol
        self.periods_per_year = float(periods_per_year)

    def evaluate(self, returns: pd.Series) -> TailRiskSnapshot:
        if returns is None or not isinstance(returns, pd.Series) or returns.empty:
            raise ValueError("Empty returns series (Fail-Closed)")
        clean = returns.tail(self.lookback_days).dropna().to_numpy(dtype=np.float64)
        clean = clean[np.isfinite(clean)]
        if len(clean) < 5:
            raise ValueError("Insufficient finite returns for tail-risk evaluation (Fail-Closed)")

        var_95 = float(-np.nanpercentile(clean, 5.0))
        var_99 = float(-np.nanpercentile(clean, 1.0))
        tail95 = clean[clean <= -var_95]
        tail99 = clean[clean <= -var_99]
        cvar_95 = float(-np.mean(tail95)) if len(tail95) > 0 else var_95
        cvar_99 = float(-np.mean(tail99)) if len(tail99) > 0 else var_99

        wealth = np.concatenate([[1.0], np.cumprod(1.0 + clean)])
        peak = np.maximum.accumulate(wealth)
        mdd = float(np.max((peak - wealth) / np.maximum(peak, 1e-12)))

        ann_vol = float(np.std(clean, ddof=1) * np.sqrt(self.periods_per_year))
        if ann_vol >= self.crisis_vol:
            regime = "CRISIS"
        elif ann_vol >= self.high_vol:
            regime = "HIGH_VOL"
        else:
            regime = "NORMAL"

        return TailRiskSnapshot(
            var_95=var_95,
            var_99=var_99,
            cvar_95=cvar_95,
            cvar_99=cvar_99,
            max_drawdown=mdd,
            ann_volatility=ann_vol,
            regime=regime,
        )
