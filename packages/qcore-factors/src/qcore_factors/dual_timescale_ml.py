"""Dual-Timescale (Fast 120d + Slow 360d) Adaptive Purged WFO ML Engine (v2.4.0).

Solves regime-lag failure during sharp market pivots (e.g., 2024-09 policy surge) while
preserving long-horizon stability:
- Fast Branch: `max_train_days=120, decay_half_life=45d` (rapid regime adaptation).
- Slow Branch: `max_train_days=360, decay_half_life=120d` (low-variance structural alpha).
- Strictly causal online blending using lagged realized Rank-IC (`lag = horizon + 2`)
  plus volatility-shock detector that tilts toward Fast Branch during market regime shifts.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

import numpy as np
from scipy.stats import spearmanr

from .ml_alpha import MLAlphaReport, PurgedMLAlphaEngine, cross_section_rank_zscore


@dataclass(frozen=True, slots=True)
class DualTimescaleReport:
    fast_report: MLAlphaReport
    slow_report: MLAlphaReport
    oos_dates: int
    mean_rank_ic: float
    ic_ir: float
    avg_fast_weight: float


class DualTimescaleMLAlphaEngine:
    """Adaptive Fast(120d) + Slow(360d) Purged WFO synthesizer with causal regime switching."""

    def __init__(
        self,
        horizon_days: int = 10,
        purge_days: int = 10,
        embargo_days: int = 2,
        fast_train_days: int = 120,
        fast_half_life: float = 45.0,
        slow_train_days: int = 360,
        slow_half_life: float = 120.0,
        retrain_every: int = 20,
        top_k_features: int = 10,
        ic_half_life: float = 25.0,
        vol_shock_ratio: float = 1.45,
        random_state: int = 42,
    ) -> None:
        self.horizon_days = int(horizon_days)
        self.purge_days = int(purge_days)
        self.embargo_days = int(embargo_days)
        self.fast_train_days = int(fast_train_days)
        self.fast_half_life = float(fast_half_life)
        self.slow_train_days = int(slow_train_days)
        self.slow_half_life = float(slow_half_life)
        self.retrain_every = int(retrain_every)
        self.top_k_features = int(top_k_features)
        self.ic_half_life = float(ic_half_life)
        self.vol_shock_ratio = float(vol_shock_ratio)
        self.random_state = int(random_state)

    def fit_predict_adaptive(
        self,
        features: Dict[str, np.ndarray],
        fwd_returns: np.ndarray,
        benchmark_close: np.ndarray | None = None,
        valid_mask: np.ndarray | None = None,
        model_type: str = "elasticnet",
    ) -> Tuple[np.ndarray, DualTimescaleReport]:
        fast_eng = PurgedMLAlphaEngine(
            horizon_days=self.horizon_days,
            purge_days=self.purge_days,
            embargo_days=self.embargo_days,
            min_train_days=self.fast_train_days,
            retrain_every=self.retrain_every,
            max_train_days=self.fast_train_days,
            decay_half_life=self.fast_half_life,
            top_k_features=self.top_k_features,
            use_meta_labeling=False,
            random_state=self.random_state,
        )
        slow_eng = PurgedMLAlphaEngine(
            horizon_days=self.horizon_days,
            purge_days=self.purge_days,
            embargo_days=self.embargo_days,
            min_train_days=self.fast_train_days,
            retrain_every=self.retrain_every,
            max_train_days=self.slow_train_days,
            decay_half_life=self.slow_half_life,
            top_k_features=self.top_k_features,
            use_meta_labeling=False,
            random_state=self.random_state,
        )

        sc_fast, rep_fast = fast_eng.fit_predict_wfo(features, fwd_returns, model_type=model_type)
        sc_slow, rep_slow = slow_eng.fit_predict_wfo(features, fwd_returns, model_type=model_type)

        z_fast = cross_section_rank_zscore(sc_fast)
        z_slow = cross_section_rank_zscore(sc_slow)
        t, n = z_fast.shape

        # Precompute strictly causal realized daily Rank-IC per branch
        ic_fast = np.full(t, np.nan, dtype=np.float64)
        ic_slow = np.full(t, np.nan, dtype=np.float64)
        for d in range(t):
            y = fwd_returns[d]
            base_m = np.isfinite(y)
            if valid_mask is not None:
                base_m &= valid_mask[d]
            mf = base_m & np.isfinite(z_fast[d])
            if int(mf.sum()) >= 15 and np.std(z_fast[d, mf]) > 1e-12:
                r, _ = spearmanr(z_fast[d, mf], y[mf])
                if np.isfinite(r):
                    ic_fast[d] = float(r)
            ms = base_m & np.isfinite(z_slow[d])
            if int(ms.sum()) >= 15 and np.std(z_slow[d, ms]) > 1e-12:
                r, _ = spearmanr(z_slow[d, ms], y[ms])
                if np.isfinite(r):
                    ic_slow[d] = float(r)

        # Precompute strictly causal benchmark volatility shock indicator (vol20 / rolling_median_vol120)
        vol_shock = np.zeros(t, dtype=bool)
        if benchmark_close is not None and len(benchmark_close) == t:
            b = np.asarray(benchmark_close, dtype=np.float64)
            bret = np.zeros(t, dtype=np.float64)
            bret[1:] = np.where(b[:-1] > 0, b[1:] / np.where(b[:-1] > 0, b[:-1], 1.0) - 1.0, 0.0)
            v20 = np.full(t, np.nan, dtype=np.float64)
            for d in range(20, t):
                v20[d] = float(np.std(bret[d - 19 : d + 1], ddof=1))
            for d in range(120, t):
                med_v = float(np.nanmedian(v20[d - 119 : d + 1]))
                if np.isfinite(v20[d]) and med_v > 1e-8 and (v20[d] / med_v) >= self.vol_shock_ratio:
                    vol_shock[d] = True

        lag = self.horizon_days + self.embargo_days
        decay = float(0.5 ** (1.0 / max(self.ic_half_life, 1.0)))
        ewm_f, ewm_fw = 0.0, 0.0
        ewm_s, ewm_sw = 0.0, 0.0

        combined = np.full((t, n), np.nan, dtype=np.float64)
        fast_weights = []

        for d in range(t):
            mat_d = d - lag
            if mat_d >= 0:
                if np.isfinite(ic_fast[mat_d]):
                    ewm_f = ewm_f * decay + ic_fast[mat_d]
                    ewm_fw = ewm_fw * decay + 1.0
                if np.isfinite(ic_slow[mat_d]):
                    ewm_s = ewm_s * decay + ic_slow[mat_d]
                    ewm_sw = ewm_sw * decay + 1.0

            has_f = bool(np.any(np.isfinite(z_fast[d])))
            has_s = bool(np.any(np.isfinite(z_slow[d])))
            if not has_f and not has_s:
                continue
            if has_f and not has_s:
                wf = 1.0
            elif has_s and not has_f:
                wf = 0.0
            else:
                mf_ic = ewm_f / ewm_fw if ewm_fw > 5.0 else 0.0
                ms_ic = ewm_s / ewm_sw if ewm_sw > 5.0 else 0.0
                # Softmax-like bounded weight based on trailing realized IC gap
                diff = float(np.clip((mf_ic - ms_ic) * 25.0, -3.0, 3.0))
                wf = 1.0 / (1.0 + float(np.exp(-diff)))
                if vol_shock[d]:
                    # Regime volatility shock: tilt smoothly toward Fast 120d branch
                    wf = max(wf, 0.65)
                wf = float(np.clip(wf, 0.20, 0.80))

            fast_weights.append(wf)
            ws = 1.0 - wf
            row_f = z_fast[d]
            row_s = z_slow[d]
            fin_f = np.isfinite(row_f)
            fin_s = np.isfinite(row_s)
            both = fin_f & fin_s
            combined[d, both] = wf * row_f[both] + ws * row_s[both]
            combined[d, fin_f & ~fin_s] = row_f[fin_f & ~fin_s]
            combined[d, fin_s & ~fin_f] = row_s[fin_s & ~fin_f]

        ics = []
        for d in range(t):
            m = np.isfinite(combined[d]) & np.isfinite(fwd_returns[d])
            if valid_mask is not None:
                m &= valid_mask[d]
            if int(m.sum()) >= 15 and np.std(combined[d, m]) > 1e-12:
                r, _ = spearmanr(combined[d, m], fwd_returns[d, m])
                if np.isfinite(r):
                    ics.append(float(r))
        arr = np.asarray(ics, dtype=np.float64)
        mean_ic = float(np.mean(arr)) if len(arr) else 0.0
        ic_ir = float(mean_ic / (np.std(arr, ddof=1) + 1e-12)) if len(arr) > 1 else 0.0

        rep = DualTimescaleReport(
            fast_report=rep_fast,
            slow_report=rep_slow,
            oos_dates=len(ics),
            mean_rank_ic=round(mean_ic, 5),
            ic_ir=round(ic_ir, 4),
            avg_fast_weight=round(float(np.mean(fast_weights)), 4) if fast_weights else 0.5,
        )
        return combined, rep
