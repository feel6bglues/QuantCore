"""Turnover-controlled hysteresis rebalancer with inverse-volatility sizing."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class RebalanceDecision:
    target_weights: np.ndarray
    one_way_turnover: float
    n_holdings: int


class HysteresisRebalancer:
    """Buffer-band portfolio rebalancer that slashes churn while preserving alpha.

    Rules:
    - Existing holdings stay in the portfolio as long as they remain inside `hold_top_q`
      (e.g. top 40%) and remain valid.
    - Vacant slots up to `target_count` are filled from the highest-ranked buyable candidates
      within `buy_top_q` (e.g. top 15-20%).
    - Selected positions are weighted by inverse volatility (clipped at `max_weight`).
    """

    def __init__(
        self,
        buy_top_q: float = 0.15,
        hold_top_q: float = 0.40,
        max_weight: float = 0.10,
        min_holdings: int = 5,
    ) -> None:
        if not (0.0 < buy_top_q <= hold_top_q <= 1.0):
            raise ValueError("Require 0 < buy_top_q <= hold_top_q <= 1.0")
        self.buy_top_q = float(buy_top_q)
        self.hold_top_q = float(hold_top_q)
        self.max_weight = float(max_weight)
        self.min_holdings = int(min_holdings)

    def rebalance(
        self,
        prev_weights: np.ndarray,
        scores: np.ndarray,
        vols: np.ndarray,
        buyable_mask: np.ndarray,
        valid_mask: np.ndarray,
    ) -> RebalanceDecision:
        n = len(scores)
        prev_w = np.asarray(prev_weights, dtype=np.float64)
        sc = np.asarray(scores, dtype=np.float64)
        v = np.asarray(vols, dtype=np.float64)

        eligible = valid_mask & np.isfinite(sc)
        if int(eligible.sum()) < self.min_holdings:
            return RebalanceDecision(target_weights=prev_w.copy(), one_way_turnover=0.0, n_holdings=int((prev_w > 1e-8).sum()))

        elig_idx = np.where(eligible)[0]
        order_desc = elig_idx[np.argsort(sc[elig_idx])[::-1]]
        n_elig = len(order_desc)

        target_k = max(self.min_holdings, int(round(n_elig * self.buy_top_q)))
        hold_cut = max(target_k, int(round(n_elig * self.hold_top_q)))
        hold_set = set(int(i) for i in order_desc[:hold_cut])

        # 1. Retain current holdings still inside the hysteresis hold band
        current_held = [int(i) for i in np.where(prev_w > 1e-8)[0] if int(i) in hold_set]
        # Sort retained by current score descending, cap at target_k
        current_held.sort(key=lambda i: sc[i], reverse=True)
        selected = current_held[:target_k]
        selected_set = set(selected)

        # 2. Fill remaining slots with top-ranked BUYABLE candidates
        for idx in order_desc:
            if len(selected) >= target_k:
                break
            ii = int(idx)
            if ii not in selected_set and bool(buyable_mask[ii]):
                selected.append(ii)
                selected_set.add(ii)

        w = np.zeros(n, dtype=np.float64)
        if selected:
            sel_arr = np.asarray(selected, dtype=np.int64)
            sel_v = np.where(np.isfinite(v[sel_arr]) & (v[sel_arr] > 1e-6), v[sel_arr], np.nanmedian(v[elig_idx]))
            sel_v = np.where(np.isfinite(sel_v) & (sel_v > 1e-6), sel_v, 0.02)
            inv_v = 1.0 / sel_v
            raw_w = inv_v / np.sum(inv_v)
            # Iterative cap to max_weight: if max feasible sum < 1.0, keep residual in cash instead of breaching max_weight
            if len(selected) * self.max_weight <= 1.0 + 1e-12:
                raw_w = np.full(len(selected), self.max_weight, dtype=np.float64)
            else:
                for _ in range(10):
                    over = raw_w > self.max_weight
                    if not np.any(over):
                        break
                    capped = np.minimum(raw_w, self.max_weight)
                    rem = 1.0 - float(np.sum(capped))
                    under = ~over
                    if rem > 1e-12 and np.any(under):
                        u_sum = float(np.sum(capped[under]))
                        if u_sum > 1e-12:
                            capped[under] += rem * (capped[under] / u_sum)
                    raw_w = capped
            w[sel_arr] = raw_w

        turnover = 0.5 * float(np.sum(np.abs(w - prev_w)))
        return RebalanceDecision(target_weights=w, one_way_turnover=turnover, n_holdings=len(selected))
