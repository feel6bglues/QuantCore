"""Dynamic Daily Risk Control, Correlation-Aware Diversification & Conditional Bear Hedge (v2.9.0)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class DynamicRiskDecision:
    target_equity_exposure: float
    target_hedge_ratio: float  # fraction of equity exposure hedged via index futures (0.0 to 0.75)
    regime: str


class DynamicRiskController:
    """Daily mark-to-market risk controller with smooth trend, downside-vol targeting,
    drawdown brake, fast recovery re-entry, and optional conditional bear-market IF hedge.
    """

    def __init__(
        self,
        target_vol_ann: float = 0.20,
        soft_dd_thresh: float = -0.10,
        hard_dd_thresh: float = -0.16,
        bear_min_exposure: float = 0.20,
        enable_bear_hedge: bool = False,
        bear_hedge_ratio: float = 0.50,
    ) -> None:
        self.target_vol_ann = float(target_vol_ann)
        self.soft_dd_thresh = float(soft_dd_thresh)
        self.hard_dd_thresh = float(hard_dd_thresh)
        self.bear_min_exposure = float(bear_min_exposure)
        self.enable_bear_hedge = bool(enable_bear_hedge)
        self.bear_hedge_ratio = float(bear_hedge_ratio)

    def evaluate_day(
        self,
        bench_close: float,
        ma20: float,
        ma60: float,
        ma120: float,
        ma200: float,
        downside_vol_ann: float,
        portfolio_dd: float,
    ) -> DynamicRiskDecision:
        v = downside_vol_ann if (np.isfinite(downside_vol_ann) and downside_vol_ann > 1e-4) else 0.16
        # Downside vol is ~0.7x total vol, so scale target accordingly
        tv_scale = min(1.0, (self.target_vol_ann * 0.72) / v)

        in_deep_bear = bool(np.isfinite(ma200) and bench_close < ma200 and np.isfinite(ma60) and ma60 < ma120)
        in_mild_bear = bool(np.isfinite(ma120) and bench_close < ma120)
        fast_rebound = bool(np.isfinite(ma20) and bench_close > ma20)

        if in_deep_bear:
            trend_cap = 0.45 if fast_rebound else self.bear_min_exposure
            regime = "DEEP_BEAR_REBOUND" if fast_rebound else "DEEP_BEAR"
        elif in_mild_bear:
            trend_cap = 0.70 if fast_rebound else 0.45
            regime = "MILD_BEAR_REBOUND" if fast_rebound else "MILD_BEAR"
        else:
            trend_cap = 1.0
            regime = "BULL_NORMAL"

        if portfolio_dd <= self.hard_dd_thresh:
            dd_cap = 0.45 if fast_rebound else self.bear_min_exposure
        elif portfolio_dd <= self.soft_dd_thresh:
            dd_cap = 0.65 if fast_rebound else 0.50
        else:
            dd_cap = 1.0

        if self.enable_bear_hedge and in_deep_bear and not fast_rebound:
            # In confirmed structural bear market, maintain 0.65 equity alpha leg + hedge beta via IF futures
            eq_exp = float(min(tv_scale, 0.70))
            hedge_r = self.bear_hedge_ratio
            return DynamicRiskDecision(target_equity_exposure=round(eq_exp, 4), target_hedge_ratio=round(hedge_r, 4), regime="BEAR_HEDGED")

        eq_exp = float(min(tv_scale, trend_cap, dd_cap))
        return DynamicRiskDecision(target_equity_exposure=round(eq_exp, 4), target_hedge_ratio=0.0, regime=regime)


def diversify_weights_by_correlation(
    base_weights: np.ndarray,
    recent_returns: np.ndarray,
    max_weight: float = 0.05,
    penalty_strength: float = 0.50,
) -> np.ndarray:
    """Reduce crowding by downweighting holdings with high average pairwise correlation."""
    w = np.asarray(base_weights, dtype=np.float64).copy()
    active = np.where(w > 1e-8)[0]
    if len(active) < 6 or recent_returns.shape[0] < 20:
        return w
    sub = np.nan_to_num(recent_returns[:, active], nan=0.0)
    stds = np.std(sub, axis=0)
    ok = stds > 1e-8
    if int(ok.sum()) < 5:
        return w
    corr = np.corrcoef(sub[:, ok], rowvar=False)
    corr = np.nan_to_num(corr, nan=0.0)
    np.fill_diagonal(corr, 0.0)
    avg_corr = np.maximum(np.mean(corr, axis=1), 0.0)
    # Penalty factor in [0.5, 1.0]: higher correlation -> lower weight
    scale_ok = 1.0 / (1.0 + penalty_strength * avg_corr)
    w_act = w[active].copy()
    w_act[ok] *= scale_ok
    s = float(np.sum(w_act))
    if s > 1e-12:
        w_act /= s
        for _ in range(5):
            if not np.any(w_act > max_weight):
                break
            w_act = np.minimum(w_act, max_weight)
            w_act /= float(np.sum(w_act))
        w[active] = w_act
    return w
