"""Orthogonal Dual-Track Alpha Fusion with Zero-Floor Style-Momentum Gating (v2.6.0).

Upgrades in Iteration 3:
- Zero-Floor QAR Weighting (`qar_weight_bounds=(0.0, 0.75)`): monitors strictly lagged
  trailing Rank-IC AND trailing Top-20% vs Bottom-20% realized factor spread of QAR Quality.
  During quality-factor valuation compressions (e.g. 2021-2025), `w_qar` smoothly drops to 0.0.
- Proportional Orthogonalization: `tech_eff = (1 - w_qar) * z_tech + w_qar * tech_orth`,
  so when `w_qar == 0.0`, the portfolio recovers 100% undistorted adaptive price/vol alpha.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

import numpy as np
from scipy.stats import spearmanr

from .ml_alpha import cross_section_rank_zscore


@dataclass(frozen=True, slots=True)
class OrthogonalFusionReport:
    oos_dates: int
    mean_rank_ic: float
    ic_ir: float
    avg_qar_weight: float
    avg_fast_tech_weight: float
    qar_zero_days_ratio: float


def orthogonalize_cross_section(target: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Remove linear projection of `reference` from `target` per trading date (strictly causal)."""
    t, n = target.shape
    out = np.full((t, n), np.nan, dtype=np.float64)
    for d in range(t):
        y = target[d]
        x = reference[d]
        both = np.isfinite(y) & np.isfinite(x)
        if int(both.sum()) >= 10:
            xb = x[both] - np.mean(x[both])
            yb = y[both] - np.mean(y[both])
            denom = float(np.dot(xb, xb))
            beta = float(np.dot(xb, yb) / denom) if denom > 1e-12 else 0.0
            resid = yb - beta * xb
            sd = float(np.std(resid))
            out[d, both] = resid / sd if sd > 1e-12 else 0.0
        else:
            out[d] = y
    return out


class OrthogonalDualTrackEngine:
    """Zero-floor dual-timescale technical track + zero-floor style-gated CNMM-QAR fusion."""

    def __init__(
        self,
        lag_days: int = 12,
        tech_ic_half_life: float = 30.0,
        fusion_ic_half_life: float = 45.0,
        max_fast_weight: float = 0.55,
        qar_weight_bounds: Tuple[float, float] = (0.0, 0.75),
        vol_shock_ratio: float = 1.50,
    ) -> None:
        self.lag_days = int(lag_days)
        self.tech_ic_half_life = float(tech_ic_half_life)
        self.fusion_ic_half_life = float(fusion_ic_half_life)
        self.max_fast_weight = float(max_fast_weight)
        self.qar_weight_bounds = (float(qar_weight_bounds[0]), float(qar_weight_bounds[1]))
        self.vol_shock_ratio = float(vol_shock_ratio)

    def _daily_ic_and_spread(
        self, mat: np.ndarray, fwd: np.ndarray, valid_mask: np.ndarray | None
    ) -> Tuple[np.ndarray, np.ndarray]:
        t = mat.shape[0]
        ics = np.full(t, np.nan, dtype=np.float64)
        spreads = np.full(t, np.nan, dtype=np.float64)
        for d in range(t):
            m = np.isfinite(mat[d]) & np.isfinite(fwd[d])
            if valid_mask is not None:
                m &= valid_mask[d]
            cnt = int(m.sum())
            if cnt >= 15 and np.std(mat[d, m]) > 1e-12:
                sv = mat[d, m]
                yv = fwd[d, m]
                r, _ = spearmanr(sv, yv)
                if np.isfinite(r):
                    ics[d] = float(r)
                q = max(3, int(round(cnt * 0.20)))
                order = np.argsort(sv)
                spreads[d] = float(np.mean(yv[order[-q:]]) - np.mean(yv[order[:q]]))
        return ics, spreads

    def fuse(
        self,
        qar_quality_score: np.ndarray,
        tech_slow_score: np.ndarray,
        tech_fast_score: np.ndarray,
        fwd_returns: np.ndarray,
        benchmark_close: np.ndarray | None = None,
        valid_mask: np.ndarray | None = None,
        fixed_qar_weight: float | None = None,
    ) -> Tuple[np.ndarray, OrthogonalFusionReport]:
        z_qar = cross_section_rank_zscore(qar_quality_score)
        z_slow = cross_section_rank_zscore(tech_slow_score)
        z_fast = cross_section_rank_zscore(tech_fast_score)
        t, n = z_qar.shape

        ic_slow, _ = self._daily_ic_and_spread(z_slow, fwd_returns, valid_mask)
        ic_fast, _ = self._daily_ic_and_spread(z_fast, fwd_returns, valid_mask)

        # Causal benchmark volatility shock detector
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

        # Step 1: Zero-floor adaptive technical track
        decay_t = float(0.5 ** (1.0 / max(self.tech_ic_half_life, 1.0)))
        ef, efw, es, esw = 0.0, 0.0, 0.0, 0.0
        tech_comb = np.full((t, n), np.nan, dtype=np.float64)
        fast_ws = []

        for d in range(t):
            md = d - self.lag_days
            if md >= 0:
                if np.isfinite(ic_fast[md]):
                    ef = ef * decay_t + ic_fast[md]
                    efw = efw * decay_t + 1.0
                if np.isfinite(ic_slow[md]):
                    es = es * decay_t + ic_slow[md]
                    esw = esw * decay_t + 1.0

            has_s = bool(np.any(np.isfinite(z_slow[d])))
            has_f = bool(np.any(np.isfinite(z_fast[d])))
            if not has_s and not has_f:
                continue
            if has_f and not has_s:
                wf = 1.0
            elif has_s and not has_f:
                wf = 0.0
            else:
                mf = ef / efw if efw > 5.0 else 0.0
                ms = es / esw if esw > 5.0 else 0.0
                if mf > ms:
                    gap = float(np.clip((mf - ms) * 20.0, 0.0, 1.0))
                    wf = gap * self.max_fast_weight
                else:
                    wf = 0.0
                if vol_shock[d] and mf > -0.01:
                    wf = max(wf, 0.40)

            fast_ws.append(wf)
            ws = 1.0 - wf
            rf, rs = z_fast[d], z_slow[d]
            ff, fs = np.isfinite(rf), np.isfinite(rs)
            both = ff & fs
            tech_comb[d, both] = wf * rf[both] + ws * rs[both]
            tech_comb[d, ff & ~fs] = rf[ff & ~fs]
            tech_comb[d, fs & ~ff] = rs[fs & ~ff]

        # Step 2: Cross-sectionally orthogonalized technical track
        tech_orth = orthogonalize_cross_section(tech_comb, z_qar)
        z_tech_raw = cross_section_rank_zscore(tech_comb)

        # Step 3: Zero-floor style-momentum gated fusion
        ic_qar, sp_qar = self._daily_ic_and_spread(z_qar, fwd_returns, valid_mask)
        ic_tech, sp_tech = self._daily_ic_and_spread(z_tech_raw, fwd_returns, valid_mask)

        decay_f = float(0.5 ** (1.0 / max(self.fusion_ic_half_life, 1.0)))
        eq_ic, eq_sp, eq_w = 0.0, 0.0, 0.0
        et_ic, et_sp, et_w = 0.0, 0.0, 0.0

        fused = np.full((t, n), np.nan, dtype=np.float64)
        qar_ws = []
        lo_q, hi_q = self.qar_weight_bounds

        for d in range(t):
            md = d - self.lag_days
            if md >= 0:
                if np.isfinite(ic_qar[md]) and np.isfinite(sp_qar[md]):
                    eq_ic = eq_ic * decay_f + ic_qar[md]
                    eq_sp = eq_sp * decay_f + sp_qar[md]
                    eq_w = eq_w * decay_f + 1.0
                if np.isfinite(ic_tech[md]) and np.isfinite(sp_tech[md]):
                    et_ic = et_ic * decay_f + ic_tech[md]
                    et_sp = et_sp * decay_f + sp_tech[md]
                    et_w = et_w * decay_f + 1.0

            has_q = bool(np.any(np.isfinite(z_qar[d])))
            has_t = bool(np.any(np.isfinite(z_tech_raw[d])))
            if not has_q and not has_t:
                continue

            if fixed_qar_weight is not None:
                wq = float(fixed_qar_weight)
            elif not has_t:
                wq = 1.0
            elif not has_q:
                wq = 0.0
            else:
                mq_ic = eq_ic / eq_w if eq_w > 10.0 else 0.01
                mq_sp = eq_sp / eq_w if eq_w > 10.0 else 0.002
                mt_ic = et_ic / et_w if et_w > 10.0 else 0.01
                # Zero-floor gate: if QAR quality factor has negative trailing realized IC AND negative spread -> shut off QAR
                if eq_w > 15.0 and mq_ic <= 0.0 and mq_sp <= 0.0:
                    wq = lo_q
                else:
                    # Positive quality momentum: allocate proportional to relative IC strength
                    pos_q = max(mq_ic, 0.0) + max(mq_sp * 2.0, 0.0)
                    pos_t = max(mt_ic, 0.005)
                    raw_wq = pos_q / max(pos_q + pos_t, 1e-6)
                    wq = float(np.clip(raw_wq, lo_q, hi_q))

            qar_ws.append(wq)
            wt = 1.0 - wq
            rq = z_qar[d]
            # Proportional orthogonalization: when wq -> 0, recovers 100% pure z_tech_raw
            rt_raw = z_tech_raw[d]
            rt_orth = tech_orth[d]
            rt = np.where(
                np.isfinite(rt_raw) & np.isfinite(rt_orth),
                (1.0 - wq) * rt_raw + wq * rt_orth,
                np.where(np.isfinite(rt_raw), rt_raw, rt_orth),
            )
            fq, ft = np.isfinite(rq), np.isfinite(rt)
            both = fq & ft
            fused[d, both] = wq * rq[both] + wt * rt[both]
            fused[d, fq & ~ft] = rq[fq & ~ft]
            fused[d, ft & ~fq] = rt[ft & ~fq]

        ics, _ = self._daily_ic_and_spread(fused, fwd_returns, valid_mask)
        fin_ic = ics[np.isfinite(ics)]
        mean_ic = float(np.mean(fin_ic)) if len(fin_ic) else 0.0
        ic_ir = float(mean_ic / (np.std(fin_ic, ddof=1) + 1e-12)) if len(fin_ic) > 1 else 0.0
        zero_ratio = float(np.mean(np.asarray(qar_ws) <= 0.05)) if qar_ws else 0.0

        rep = OrthogonalFusionReport(
            oos_dates=int(len(fin_ic)),
            mean_rank_ic=round(mean_ic, 5),
            ic_ir=round(ic_ir, 4),
            avg_qar_weight=round(float(np.mean(qar_ws)), 4) if qar_ws else 0.5,
            avg_fast_tech_weight=round(float(np.mean(fast_ws)), 4) if fast_ws else 0.0,
            qar_zero_days_ratio=round(zero_ratio, 4),
        )
        return fused, rep
