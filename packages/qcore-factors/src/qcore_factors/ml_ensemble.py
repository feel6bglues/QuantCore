"""Strictly causal Online IC-Weighted Sparse ML Ensemble (v2.3.0)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

import numpy as np
from scipy.stats import spearmanr

from .ml_alpha import cross_section_rank_zscore


@dataclass(frozen=True, slots=True)
class EnsembleReport:
    oos_dates: int
    mean_rank_ic: float
    ic_ir: float
    positive_ic_ratio: float
    avg_model_weights: Dict[str, float]


class OnlineICWeightedEnsemble:
    """Combines multiple OOS alpha score matrices using strictly causal trailing realized Rank-IC.

    At date `t`, only realized Rank-ICs from dates `<= t - lag_days` are visible
    (where `lag_days >= horizon_days`), guaranteeing zero lookahead leakage.
    Models with non-positive trailing exponentially-weighted IC receive zero weight.
    """

    def __init__(
        self,
        lag_days: int = 12,
        ic_half_life: float = 40.0,
        min_history: int = 20,
        temperature: float = 1.0,
    ) -> None:
        self.lag_days = int(lag_days)
        self.ic_half_life = float(ic_half_life)
        self.min_history = int(min_history)
        self.temperature = float(temperature)

    def combine(
        self,
        model_scores: Dict[str, np.ndarray],
        fwd_returns: np.ndarray,
        valid_mask: np.ndarray | None = None,
    ) -> Tuple[np.ndarray, EnsembleReport]:
        names = sorted(model_scores.keys())
        m_cnt = len(names)
        if m_cnt == 0:
            raise ValueError("model_scores cannot be empty")

        normed = [cross_section_rank_zscore(model_scores[k]) for k in names]
        t, n = normed[0].shape
        stack = np.stack(normed, axis=0)  # (M, T, N)

        # Precompute daily realized Rank-IC per model
        daily_ic = np.full((m_cnt, t), np.nan, dtype=np.float64)
        for mi in range(m_cnt):
            sc_m = stack[mi]
            for d in range(t):
                mask = np.isfinite(sc_m[d]) & np.isfinite(fwd_returns[d])
                if valid_mask is not None:
                    mask &= valid_mask[d]
                if int(mask.sum()) >= 10:
                    s_v = sc_m[d, mask]
                    y_v = fwd_returns[d, mask]
                    if np.std(s_v) > 1e-12 and np.std(y_v) > 1e-12:
                        r, _ = spearmanr(s_v, y_v)
                        if np.isfinite(r):
                            daily_ic[mi, d] = float(r)

        decay = float(0.5 ** (1.0 / max(self.ic_half_life, 1.0)))
        combined = np.full((t, n), np.nan, dtype=np.float64)
        weight_hist: List[np.ndarray] = []

        ewm_ic = np.zeros(m_cnt, dtype=np.float64)
        ewm_w = np.zeros(m_cnt, dtype=np.float64)
        seen_cnt = np.zeros(m_cnt, dtype=np.int32)

        for d in range(t):
            # Update trailing realized IC using strictly matured date (d - lag_days)
            matured = d - self.lag_days
            if matured >= 0:
                for mi in range(m_cnt):
                    v = daily_ic[mi, matured]
                    if np.isfinite(v):
                        ewm_ic[mi] = ewm_ic[mi] * decay + v
                        ewm_w[mi] = ewm_w[mi] * decay + 1.0
                        seen_cnt[mi] += 1

            avail = np.array([np.any(np.isfinite(stack[mi, d])) for mi in range(m_cnt)], dtype=bool)
            if not np.any(avail):
                continue

            if int(np.max(seen_cnt[avail])) < self.min_history:
                w = avail.astype(np.float64)
                w /= np.sum(w)
            else:
                mean_ic = np.where(ewm_w > 1e-9, ewm_ic / np.maximum(ewm_w, 1e-9), 0.0)
                pos = np.where(avail, np.maximum(mean_ic, 0.0), 0.0)
                if np.sum(pos) > 1e-12:
                    w = np.power(pos, self.temperature)
                    w /= np.sum(w)
                else:
                    w = avail.astype(np.float64)
                    w /= np.sum(w)

            weight_hist.append(w.copy())
            # Weighted average across finite model predictions per asset
            num = np.zeros(n, dtype=np.float64)
            den = np.zeros(n, dtype=np.float64)
            for mi in range(m_cnt):
                if w[mi] <= 0.0:
                    continue
                row = stack[mi, d]
                fin = np.isfinite(row)
                num[fin] += w[mi] * row[fin]
                den[fin] += w[mi]
            ok = den > 1e-12
            combined[d, ok] = num[ok] / den[ok]

        # Evaluate combined OOS Rank-IC
        ics: List[float] = []
        for d in range(t):
            mask = np.isfinite(combined[d]) & np.isfinite(fwd_returns[d])
            if valid_mask is not None:
                mask &= valid_mask[d]
            if int(mask.sum()) >= 10:
                s_v = combined[d, mask]
                y_v = fwd_returns[d, mask]
                if np.std(s_v) > 1e-12 and np.std(y_v) > 1e-12:
                    r, _ = spearmanr(s_v, y_v)
                    if np.isfinite(r):
                        ics.append(float(r))

        ic_arr = np.asarray(ics, dtype=np.float64)
        mean_ic = float(np.mean(ic_arr)) if len(ic_arr) else 0.0
        ic_std = float(np.std(ic_arr, ddof=1)) if len(ic_arr) > 1 else 0.0
        ic_ir = float(mean_ic / ic_std) if ic_std > 1e-12 else 0.0
        pos_ratio = float(np.mean(ic_arr > 0)) if len(ic_arr) else 0.0

        if weight_hist:
            avg_w = np.mean(np.stack(weight_hist, axis=0), axis=0)
            w_dict = {names[i]: round(float(avg_w[i]), 4) for i in range(m_cnt)}
        else:
            w_dict = {names[i]: 0.0 for i in range(m_cnt)}

        rep = EnsembleReport(
            oos_dates=len(ics),
            mean_rank_ic=round(mean_ic, 5),
            ic_ir=round(ic_ir, 4),
            positive_ic_ratio=round(pos_ratio, 4),
            avg_model_weights=w_dict,
        )
        return combined, rep
