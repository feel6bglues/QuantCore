"""Dynamic Daily Risk Control, Correlation-Aware Diversification, Survival Gate & Multi-Tier Risk Parity (v2.9.5)."""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping, Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class DynamicRiskDecision:
    target_equity_exposure: float
    target_hedge_ratio: float  # fraction of equity exposure hedged via index futures (0.0 to 0.75)
    regime: str


@dataclass(frozen=True, slots=True)
class TierAllocationResult:
    weights_matrix: np.ndarray  # shape (T, K), strictly causal weights applied on day t
    blended_returns: np.ndarray  # shape (T,), net of inter-tier rebalance friction
    mean_weights_post2020: dict[str, float]
    mean_weights_pre2020: dict[str, float]
    avg_annual_rebalance_turnover: float


class DynamicRiskController:
    """Daily mark-to-market risk controller with smooth trend, downside-vol targeting,
    drawdown brake, right-side breakout & bull-momentum elasticity, and optional bear IF hedge.
    """

    def __init__(
        self,
        target_vol_ann: float = 0.20,
        soft_dd_thresh: float = -0.10,
        hard_dd_thresh: float = -0.16,
        bear_min_exposure: float = 0.20,
        enable_bear_hedge: bool = False,
        bear_hedge_ratio: float = 0.50,
        breakout_ret10_thresh: float = 0.05,
        breakout_vol_floor: float = 0.75,
        bull_vol_floor: float = 0.70,
    ) -> None:
        self.target_vol_ann = float(target_vol_ann)
        self.soft_dd_thresh = float(soft_dd_thresh)
        self.hard_dd_thresh = float(hard_dd_thresh)
        self.bear_min_exposure = float(bear_min_exposure)
        self.enable_bear_hedge = bool(enable_bear_hedge)
        self.bear_hedge_ratio = float(bear_hedge_ratio)
        self.breakout_ret10_thresh = float(breakout_ret10_thresh)
        self.breakout_vol_floor = float(breakout_vol_floor)
        self.bull_vol_floor = float(bull_vol_floor)

    def evaluate_day(
        self,
        bench_close: float,
        ma20: float,
        ma60: float,
        ma120: float,
        ma200: float,
        downside_vol_ann: float,
        portfolio_dd: float,
        bench_ret10: float = 0.0,
    ) -> DynamicRiskDecision:
        # Sign-invariant drawdown normalization: accepts both signed (-0.11) and magnitude (+0.11 from broker)
        portfolio_dd = -abs(float(portfolio_dd)) if np.isfinite(portfolio_dd) else 0.0
        v = downside_vol_ann if (np.isfinite(downside_vol_ann) and downside_vol_ann > 1e-4) else 0.16
        # Downside vol is ~0.72x total vol, so scale target accordingly
        tv_scale = min(1.0, (self.target_vol_ann * 0.72) / v)

        in_deep_bear = bool(np.isfinite(ma200) and bench_close < ma200 and np.isfinite(ma60) and ma60 < ma120)
        in_mild_bear = bool(np.isfinite(ma120) and bench_close < ma120)
        fast_rebound = bool(np.isfinite(ma20) and bench_close > ma20)

        # Right-side policy-surge / breakout unlock: sharp 10d rally above MA20 & MA60
        breakout_unlock = bool(
            np.isfinite(bench_ret10)
            and bench_ret10 >= self.breakout_ret10_thresh
            and np.isfinite(ma60)
            and bench_close > ma60
            and (not np.isfinite(ma20) or bench_close >= ma20)
        )
        # Confirmed bull momentum (golden cross alignment): close > MA20 > MA60 and close > MA120
        bull_momentum = bool(
            np.isfinite(ma20)
            and np.isfinite(ma60)
            and np.isfinite(ma120)
            and bench_close > ma20
            and ma20 > ma60
            and bench_close > ma120
        )

        if breakout_unlock:
            trend_cap = 0.95
            tv_scale = max(tv_scale, self.breakout_vol_floor)
            regime = "BREAKOUT_FAST_UNLOCK"
        elif bull_momentum:
            trend_cap = 1.0
            tv_scale = max(tv_scale, self.bull_vol_floor)
            regime = "BULL_MOMENTUM"
        elif in_deep_bear:
            trend_cap = 0.45 if fast_rebound else self.bear_min_exposure
            regime = "DEEP_BEAR_REBOUND" if fast_rebound else "DEEP_BEAR"
        elif in_mild_bear:
            trend_cap = 0.70 if fast_rebound else 0.45
            regime = "MILD_BEAR_REBOUND" if fast_rebound else "MILD_BEAR"
        else:
            trend_cap = 1.0
            regime = "BULL_NORMAL"

        if breakout_unlock:
            dd_cap = 0.90
        elif bull_momentum:
            if portfolio_dd <= self.hard_dd_thresh:
                dd_cap = 0.65
            elif portfolio_dd <= self.soft_dd_thresh:
                dd_cap = 0.85
            else:
                dd_cap = 1.0
        elif portfolio_dd <= self.hard_dd_thresh:
            dd_cap = 0.45 if fast_rebound else self.bear_min_exposure
        elif portfolio_dd <= self.soft_dd_thresh:
            dd_cap = 0.65 if fast_rebound else 0.50
        else:
            dd_cap = 1.0

        if self.enable_bear_hedge and in_deep_bear and not fast_rebound:
            eq_exp = float(min(tv_scale, 0.70))
            hedge_r = self.bear_hedge_ratio
            return DynamicRiskDecision(
                target_equity_exposure=round(eq_exp, 4),
                target_hedge_ratio=round(hedge_r, 4),
                regime="BEAR_HEDGED",
            )

        eq_exp = float(min(tv_scale, trend_cap, dd_cap))
        return DynamicRiskDecision(target_equity_exposure=round(eq_exp, 4), target_hedge_ratio=0.0, regime=regime)


class MultiTierRiskParityAllocator:
    """Strictly causal Dynamic Risk-Parity + Trailing Quality/Sharpe-Tilted Multi-Tier Allocator.

    On rebalance days (using ONLY returns strictly before day t: [t-window .. t-1]):
    1. Inverse-volatility risk parity base: w_rp_k ~ 1 / max(vol_k, vol_floor)
    2. Clipped trailing Sharpe tilt: m_k = clip(1.0 + sharpe_tilt * sharpe_k, tilt_min, tilt_max)
    3. Project onto per-tier institutional weight bounds [min_w_k, max_w_k] summing to 1.0
    4. Smooth transitions with EMA and charge explicit inter-tier friction on weight changes.
    """

    def __init__(
        self,
        vol_window: int = 60,
        sharpe_window: int = 120,
        rebalance_every: int = 10,
        sharpe_tilt: float = 0.25,
        tilt_bounds: tuple[float, float] = (0.65, 1.45),
        ema_alpha: float = 0.25,
        vol_floor_ann: float = 0.06,
        rebalance_cost_rate: float = 0.0030,
    ) -> None:
        self.vol_window = int(vol_window)
        self.sharpe_window = int(sharpe_window)
        self.rebalance_every = int(rebalance_every)
        self.sharpe_tilt = float(sharpe_tilt)
        self.tilt_bounds = (float(tilt_bounds[0]), float(tilt_bounds[1]))
        self.ema_alpha = float(ema_alpha)
        self.vol_floor_ann = float(vol_floor_ann)
        self.rebalance_cost_rate = float(rebalance_cost_rate)

    @staticmethod
    def _project_bounded_simplex(
        raw_w: np.ndarray,
        lows: np.ndarray,
        highs: np.ndarray,
    ) -> np.ndarray:
        """Project nonnegative scores onto {w: lows <= w <= highs, sum(w) == 1} via bisection."""
        k = len(raw_w)
        if k == 0:
            return raw_w.copy()
        if k == 1:
            return np.array([1.0], dtype=np.float64)
        s_raw = float(np.sum(raw_w))
        base = (raw_w / s_raw) if s_raw > 1e-12 else np.full(k, 1.0 / k, dtype=np.float64)
        lo_sum = float(np.sum(lows))
        hi_sum = float(np.sum(highs))
        if lo_sum >= 1.0 - 1e-12:
            return lows / max(lo_sum, 1e-12)
        if hi_sum <= 1.0 + 1e-12:
            return highs / max(hi_sum, 1e-12)
        # Water-filling bisection on additive shift lambda: clip(base + lam, lows, highs)
        lam_lo, lam_hi = -2.0, 2.0
        for _ in range(40):
            mid = 0.5 * (lam_lo + lam_hi)
            cand = np.clip(base + mid, lows, highs)
            if float(np.sum(cand)) > 1.0:
                lam_hi = mid
            else:
                lam_lo = mid
        out = np.clip(base + 0.5 * (lam_lo + lam_hi), lows, highs)
        return out / max(float(np.sum(out)), 1e-12)

    def allocate_series(
        self,
        tier_names: Sequence[str],
        tier_returns: np.ndarray,
        active_start_indices: Sequence[int],
        tier_bounds: Mapping[str, tuple[float, float]] | None = None,
        fallback_weights: Sequence[float] | None = None,
    ) -> TierAllocationResult:
        """Compute strictly causal daily tier weights and net blended return series.

        Args:
            tier_names: Sequence of K tier identifiers.
            tier_returns: Array of shape (T, K) with daily returns per tier.
            active_start_indices: First valid trading index for each tier.
            tier_bounds: Optional {tier_name: (min_w, max_w)} institutional bounds.
            fallback_weights: Optional initial weights before enough history exists.
        """
        ret = np.asarray(tier_returns, dtype=np.float64)
        t_len, k_tiers = ret.shape
        names = list(tier_names)
        starts = np.asarray(active_start_indices, dtype=np.int64)
        bounds_map = dict(tier_bounds) if tier_bounds is not None else {}

        lows_all = np.array([bounds_map.get(n, (0.05, 0.80))[0] for n in names], dtype=np.float64)
        highs_all = np.array([bounds_map.get(n, (0.05, 0.80))[1] for n in names], dtype=np.float64)

        w_mat = np.zeros((t_len, k_tiers), dtype=np.float64)
        blended = np.zeros(t_len, dtype=np.float64)
        cur_w = np.zeros(k_tiers, dtype=np.float64)
        prev_active_mask = np.zeros(k_tiers, dtype=bool)
        total_turnover = 0.0
        active_days = 0

        for t in range(t_len):
            active_mask = t >= starts
            n_act = int(active_mask.sum())
            if n_act == 0:
                continue

            act_idx = np.flatnonzero(active_mask)
            active_changed = not np.array_equal(active_mask, prev_active_mask)
            do_rebal = active_changed or (t % self.rebalance_every == 0)

            if do_rebal:
                # Strictly causal lookback: ONLY returns up to t-1 (never includes day t!)
                raw_scores = np.zeros(n_act, dtype=np.float64)
                for pos, j in enumerate(act_idx):
                    avail = t - int(starts[j])
                    if avail < 20:
                        # Cold-start: use fallback or inverse of active count
                        raw_scores[pos] = float(fallback_weights[int(j)]) if fallback_weights is not None else (1.0 / n_act)
                    else:
                        v_win = min(self.vol_window, avail)
                        r_v = ret[t - v_win : t, j]
                        vol_ann = float(np.std(r_v, ddof=1) * np.sqrt(252.0)) if len(r_v) > 1 else 0.18
                        vol_eff = max(vol_ann, self.vol_floor_ann)

                        s_win = min(self.sharpe_window, avail)
                        r_s = ret[t - s_win : t, j]
                        sd_s = float(np.std(r_s, ddof=1)) if len(r_s) > 1 else 0.01
                        sh_ann = float(np.mean(r_s) / max(sd_s, 1e-6) * np.sqrt(252.0))
                        tilt = float(np.clip(1.0 + self.sharpe_tilt * sh_ann, self.tilt_bounds[0], self.tilt_bounds[1]))
                        raw_scores[pos] = tilt / vol_eff

                target_act = self._project_bounded_simplex(raw_scores, lows_all[act_idx], highs_all[act_idx])
                target_full = np.zeros(k_tiers, dtype=np.float64)
                target_full[act_idx] = target_act

                if active_changed or float(np.sum(cur_w)) < 1e-8:
                    new_w = target_full
                else:
                    new_w = (1.0 - self.ema_alpha) * cur_w + self.ema_alpha * target_full
                    new_w[act_idx] = self._project_bounded_simplex(new_w[act_idx], lows_all[act_idx], highs_all[act_idx])
                    new_w[~active_mask] = 0.0

                one_way_to = 0.5 * float(np.sum(np.abs(new_w - cur_w))) if float(np.sum(cur_w)) > 1e-8 else 0.0
                rebal_cost = one_way_to * self.rebalance_cost_rate
                total_turnover += one_way_to
                cur_w = new_w
            else:
                rebal_cost = 0.0

            w_mat[t] = cur_w
            day_gross = float(np.dot(cur_w, ret[t]))
            blended[t] = (1.0 - rebal_cost) * (1.0 + day_gross) - 1.0

            # Drift weights end-of-day naturally
            denom = max(1.0 + day_gross, 1e-6)
            cur_w = cur_w * (1.0 + ret[t]) / denom
            prev_active_mask = active_mask
            active_days += 1

        max_start = int(np.max(starts))
        min_start = int(np.min(starts))
        pre_slice = w_mat[min_start:max_start] if max_start > min_start else w_mat[min_start:]
        post_slice = w_mat[max_start:] if max_start < t_len else w_mat[min_start:]

        mean_pre = {names[j]: round(float(np.mean(pre_slice[:, j])), 4) for j in range(k_tiers)} if len(pre_slice) else {}
        mean_post = {names[j]: round(float(np.mean(post_slice[:, j])), 4) for j in range(k_tiers)} if len(post_slice) else {}
        ann_to = (total_turnover / max(active_days / 252.0, 0.25)) if active_days > 0 else 0.0

        return TierAllocationResult(
            weights_matrix=w_mat,
            blended_returns=blended,
            mean_weights_post2020=mean_post,
            mean_weights_pre2020=mean_pre,
            avg_annual_rebalance_turnover=round(ann_to, 4),
        )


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


def compute_survival_mask(
    close: np.ndarray,
    amount: np.ndarray,
    min_adv20_cny: float = 2.0e7,
    max_dd250: float = -0.65,
) -> np.ndarray:
    """Strictly causal real-time liquidity & crash-death hard gate (prevents delisting tombstones).

    Blocks stocks with 20-day average daily turnover below `min_adv20_cny` (zombie liquidity)
    or drawdown from trailing 250-day high worse than `max_dd250` (regulatory/face-value collapse).
    Split-invariant on both raw and hfq series.
    """
    c = np.asarray(close, dtype=np.float64)
    amt = np.asarray(amount, dtype=np.float64)
    t_len, n_assets = c.shape

    fin_a = np.isfinite(amt) & (amt > 0)
    a_val = np.where(fin_a, amt, 0.0)
    cs_a = np.cumsum(a_val, axis=0)
    cs_c = np.cumsum(fin_a.astype(np.int32), axis=0)
    adv20 = np.full((t_len, n_assets), np.nan, dtype=np.float64)
    if t_len >= 20:
        s_a = cs_a[19:].copy()
        s_c = cs_c[19:].copy()
        s_a[1:] -= cs_a[:-20]
        s_c[1:] -= cs_c[:-20]
        adv20[19:] = np.where(s_c >= 5, s_a / np.maximum(s_c, 1), np.nan)
    adv20[:19] = np.where(cs_c[:19] >= 1, cs_a[:19] / np.maximum(cs_c[:19], 1), np.nan)
    # Distinguish true cold-start (first 20 days after listing) from mid-life zero-volume suspension
    ever_traded = np.cumsum(fin_a.astype(np.int32), axis=0) > 0
    days_since_first = np.cumsum(ever_traded.astype(np.int32), axis=0)
    in_cold_start = days_since_first <= 20
    liq_ok = np.where(np.isfinite(adv20), adv20 >= float(min_adv20_cny), in_cold_start & fin_a)

    dd_ok = np.ones((t_len, n_assets), dtype=bool)
    win = 250
    for d in range(20, t_len):
        s0 = max(0, d - win + 1)
        win_slice = c[s0 : d + 1]
        has_any = np.any(np.isfinite(win_slice), axis=0)
        pk = np.where(has_any, np.nanmax(np.where(np.isfinite(win_slice), win_slice, -np.inf), axis=0), np.nan)
        dd = np.where(np.isfinite(pk) & (pk > 0) & np.isfinite(c[d]), c[d] / np.where(pk > 0, pk, 1.0) - 1.0, 0.0)
        dd_ok[d] = dd > float(max_dd250)

    return liq_ok & dd_ok
