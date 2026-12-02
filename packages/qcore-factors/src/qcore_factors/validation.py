"""Purged/Embargoed WFO, CPCV/PBO, and Multi-Cutoff Full-OHLCV Placebo Audit.

P0 Fixes enforced on entry:
- `PurgedWalkForwardSplitter` explicitly tracks `event_exit_date_idx` per sample, purges all
  training samples overlapping `[test_start, test_end]`, applies `embargo_bars` after test end,
  enforces causal `lookback_buffer`, and computes the exact HAC lag from holding horizon.
- `CPCVPBOAnalyzer` upgrades CSCV to Combinatorial Purged Cross-Validation with Purge+Embargo.
- `PlaceboAuditor` tests multiple cutoff dates with full-OHLCV + PIT future perturbation to catch
  any lookahead leakage (zero tolerance), plus >= 200 same-mask block permutations.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
import math
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy import stats


@dataclass(frozen=True, slots=True)
class PurgedWFOSplit:
    fold_id: int
    train_indices: np.ndarray
    test_indices: np.ndarray
    test_start_idx: int
    test_end_idx: int
    purged_count: int
    embargoed_count: int
    recommended_hac_lag: int


class PurgedWalkForwardSplitter:
    """Walk-Forward splitter with label-overlap purging, post-test embargo, and lookback buffer."""

    def __init__(
        self,
        n_splits: int = 5,
        embargo_bars: int = 5,
        lookback_buffer: int = 20,
        min_train_size: int = 30,
    ) -> None:
        if n_splits < 2:
            raise ValueError("n_splits must be >= 2.")
        self.n_splits = int(n_splits)
        self.embargo_bars = max(0, int(embargo_bars))
        self.lookback_buffer = max(0, int(lookback_buffer))
        self.min_train_size = max(5, int(min_train_size))

    def split(
        self,
        entry_date_idx: Sequence[int],
        event_exit_date_idx: Sequence[int],
    ) -> List[PurgedWFOSplit]:
        entries = np.asarray(entry_date_idx, dtype=int)
        exits = np.asarray(event_exit_date_idx, dtype=int)
        if len(entries) != len(exits) or len(entries) == 0:
            raise ValueError("entry_date_idx and event_exit_date_idx must be non-empty and equal length.")
        if np.any(exits < entries):
            raise ValueError("event_exit_date_idx must be >= entry_date_idx for all samples.")

        min_t = int(entries.min()) + self.lookback_buffer
        max_t = int(entries.max())
        if max_t <= min_t:
            return []

        edges = np.linspace(min_t, max_t + 1, self.n_splits + 2, dtype=int)
        med_horizon = int(np.median(exits - entries))
        hac_lag = max(1, med_horizon)

        splits: List[PurgedWFOSplit] = []
        for fold in range(self.n_splits):
            test_start = int(edges[fold + 1])
            test_end = int(edges[fold + 2]) - 1
            if test_end < test_start:
                continue

            test_mask = (entries >= test_start) & (entries <= test_end)
            # Expanding walk-forward: train strictly before test, purging any label whose exit >= test_start
            raw_train_mask = (entries >= min_t) & (entries < test_start)
            overlap_mask = raw_train_mask & (exits >= test_start)
            # Pre-test embargo buffer: exclude non-overlapping training samples within embargo_bars of test_start
            embargo_mask = raw_train_mask & (~overlap_mask) & (exits >= test_start - self.embargo_bars)

            clean_train_mask = raw_train_mask & (~overlap_mask) & (~embargo_mask)
            train_idx = np.flatnonzero(clean_train_mask)
            test_idx = np.flatnonzero(test_mask)

            if len(train_idx) < self.min_train_size or len(test_idx) == 0:
                continue

            splits.append(
                PurgedWFOSplit(
                    fold_id=fold,
                    train_indices=train_idx,
                    test_indices=test_idx,
                    test_start_idx=test_start,
                    test_end_idx=test_end,
                    purged_count=int(overlap_mask.sum()),
                    embargoed_count=int(embargo_mask.sum()),
                    recommended_hac_lag=hac_lag,
                )
            )
        return splits


@dataclass(frozen=True, slots=True)
class CPCVResult:
    pbo: float
    n_combinations: int
    median_logit: float
    mean_oos_rank_pct: float
    logits: Tuple[float, ...]


class CPCVPBOAnalyzer:
    """Combinatorial Purged Cross-Validation (CPCV) & Probability of Backtest Overfitting (PBO).

    Splits T observations into S contiguous blocks; each combination selects S//2 blocks for IS
    and the remaining for OOS, applying `purge_bars` + `embargo_bars` around every IS/OOS boundary.
    """

    def __init__(
        self,
        n_blocks: int = 8,
        purge_bars: int = 5,
        embargo_bars: int = 5,
    ) -> None:
        if n_blocks < 4 or n_blocks % 2 != 0:
            raise ValueError("n_blocks must be an even integer >= 4.")
        self.n_blocks = int(n_blocks)
        self.purge_bars = max(0, int(purge_bars))
        self.embargo_bars = max(0, int(embargo_bars))

    def analyze(self, strategy_returns: np.ndarray) -> CPCVResult:
        """`strategy_returns`: 2D array of shape (T, M) where M >= 2 candidate configurations."""
        mat = np.asarray(strategy_returns, dtype=float)
        if mat.ndim != 2 or mat.shape[1] < 2:
            raise ValueError("strategy_returns must be 2D with shape (T, M>=2).")
        t_len, n_strats = mat.shape
        if t_len < self.n_blocks * (self.purge_bars + self.embargo_bars + 4):
            raise ValueError("Time series too short for requested n_blocks + purge/embargo.")

        edges = np.linspace(0, t_len, self.n_blocks + 1, dtype=int)
        block_ranges = [(int(edges[i]), int(edges[i + 1])) for i in range(self.n_blocks)]
        half = self.n_blocks // 2

        # Precompute prefix sums of (valid_count, sum, sum_sq) in O(T * M) -> zero matrix copies in loop!
        valid = np.isfinite(mat)
        clean = np.where(valid, mat, 0.0)
        p_cnt = np.vstack([np.zeros((1, n_strats), dtype=float), np.cumsum(valid, axis=0, dtype=float)])
        p_sum = np.vstack([np.zeros((1, n_strats), dtype=float), np.cumsum(clean, axis=0)])
        p_sq = np.vstack([np.zeros((1, n_strats), dtype=float), np.cumsum(clean * clean, axis=0)])

        def _range_stats(s_idx: int, e_idx: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
            if e_idx <= s_idx:
                z = np.zeros(n_strats, dtype=float)
                return z, z, z
            return p_cnt[e_idx] - p_cnt[s_idx], p_sum[e_idx] - p_sum[s_idx], p_sq[e_idx] - p_sq[s_idx]

        def _sharpe_from_stats(cnt: np.ndarray, sm: np.ndarray, sq: np.ndarray) -> np.ndarray:
            mu = np.divide(sm, np.where(cnt > 1.0, cnt, 1.0))
            var = np.divide(np.maximum(sq - cnt * mu * mu, 0.0), np.where(cnt > 1.0, cnt - 1.0, 1.0))
            sd = np.sqrt(var)
            return np.where((cnt > 1.0) & (sd > 1e-12), mu / np.where(sd > 1e-12, sd, 1.0), 0.0)

        blk_stats = [_range_stats(s, e) for s, e in block_ranges]
        logits: List[float] = []
        oos_ranks: List[float] = []

        for is_blocks in combinations(range(self.n_blocks), half):
            is_set = set(is_blocks)
            oos_blocks = [b for b in range(self.n_blocks) if b not in is_set]

            is_cnt = np.zeros(n_strats, dtype=float)
            is_sum = np.zeros(n_strats, dtype=float)
            is_sq = np.zeros(n_strats, dtype=float)
            oos_cnt = np.zeros(n_strats, dtype=float)
            oos_sum = np.zeros(n_strats, dtype=float)
            oos_sq = np.zeros(n_strats, dtype=float)

            for b in is_blocks:
                c, sm, sq = blk_stats[b]
                is_cnt += c
                is_sum += sm
                is_sq += sq
            for b in oos_blocks:
                c, sm, sq = blk_stats[b]
                oos_cnt += c
                oos_sum += sm
                oos_sq += sq

            # Subtract purge (before OOS block if prev block is IS) & embargo (after OOS block if next block is IS)
            for b in oos_blocks:
                s, e = block_ranges[b]
                if b > 0 and (b - 1) in is_set and self.purge_bars > 0:
                    ps = max(block_ranges[b - 1][0], s - self.purge_bars)
                    c, sm, sq = _range_stats(ps, s)
                    is_cnt -= c
                    is_sum -= sm
                    is_sq -= sq
                if b + 1 < self.n_blocks and (b + 1) in is_set and self.embargo_bars > 0:
                    pe = min(block_ranges[b + 1][1], e + self.embargo_bars)
                    c, sm, sq = _range_stats(e, pe)
                    is_cnt -= c
                    is_sum -= sm
                    is_sq -= sq

            if float(np.min(is_cnt)) < 5 or float(np.min(oos_cnt)) < 5:
                continue

            is_sr = _sharpe_from_stats(is_cnt, is_sum, is_sq)
            oos_sr = _sharpe_from_stats(oos_cnt, oos_sum, oos_sq)

            best_is_idx = int(np.argmax(is_sr))
            # Relative OOS rank in (0, 1)
            ranks = stats.rankdata(oos_sr, method="average")
            rank_pos = float(ranks[best_is_idx])
            w_bar = float(np.clip(rank_pos / (n_strats + 1.0), 1e-6, 1.0 - 1e-6))
            logit = float(math.log(w_bar / (1.0 - w_bar)))
            logits.append(logit)
            oos_ranks.append(w_bar)

        if not logits:
            raise ValueError("No valid CPCV splits remained after purge and embargo.")

        logits_arr = np.asarray(logits, dtype=float)
        pbo = float(np.mean(logits_arr <= 0.0))
        return CPCVResult(
            pbo=pbo,
            n_combinations=len(logits),
            median_logit=float(np.median(logits_arr)),
            mean_oos_rank_pct=float(np.mean(oos_ranks)),
            logits=tuple(logits),
        )

    @staticmethod
    def _col_sharpe(mat: np.ndarray) -> np.ndarray:
        mu = np.nanmean(mat, axis=0)
        sd = np.nanstd(mat, axis=0, ddof=1)
        return np.where(sd > 1e-12, mu / sd, 0.0)


@dataclass(frozen=True, slots=True)
class PlaceboAuditResult:
    lookahead_passed: bool
    max_lookahead_diff: float
    cutoffs_tested: int
    observed_score: float
    permutation_pvalue: float
    n_permutations: int
    passed: bool


class PlaceboAuditor:
    """Multi-cutoff full-OHLCV lookahead audit + >=200 same-mask block permutation test."""

    OHLCV_COLS = ("open", "high", "low", "close", "volume", "amount")

    def __init__(
        self,
        n_permutations: int = 200,
        block_size: int = 5,
        lookahead_tol: float = 1e-12,
        alpha: float = 0.05,
        seed: int = 42,
    ) -> None:
        if n_permutations < 200:
            raise ValueError("PlaceboAuditor requires n_permutations >= 200 per QuantCore P0 standard.")
        self.n_permutations = int(n_permutations)
        self.block_size = max(1, int(block_size))
        self.lookahead_tol = float(lookahead_tol)
        self.alpha = float(alpha)
        self.seed = int(seed)

    def audit(
        self,
        ohlcv_df: pd.DataFrame,
        factor_fn: Callable[[pd.DataFrame], pd.Series],
        forward_returns: pd.Series,
        cutoff_fractions: Sequence[float] = (0.35, 0.55, 0.75),
    ) -> PlaceboAuditResult:
        """Verify zero future leakage across multiple cutoffs + run same-mask permutation test."""
        base_factor = factor_fn(ohlcv_df).reindex(ohlcv_df.index)
        n = len(ohlcv_df)
        rng = np.random.default_rng(self.seed)

        max_diff = 0.0
        cutoffs_tested = 0
        for frac in cutoff_fractions:
            cut = int(n * frac)
            if cut < 5 or cut >= n - 2:
                continue
            perturbed = ohlcv_df.copy()
            # Perturb ALL OHLCV + any PIT numeric columns strictly AFTER cutoff
            for col in perturbed.columns:
                if col in self.OHLCV_COLS or pd.api.types.is_numeric_dtype(perturbed[col]):
                    scale = rng.uniform(0.5, 1.8, size=n - cut)
                    perturbed.iloc[cut:, perturbed.columns.get_loc(col)] = (
                        perturbed.iloc[cut:][col].to_numpy(dtype=float) * scale + rng.normal(0.0, 1.0, size=n - cut)
                    )
            pert_factor = factor_fn(perturbed).reindex(ohlcv_df.index)

            a = base_factor.iloc[:cut].to_numpy(dtype=float)
            b = pert_factor.iloc[:cut].to_numpy(dtype=float)
            both_finite = np.isfinite(a) & np.isfinite(b)
            # NaN pattern mismatch also counts as lookahead leakage!
            if not np.array_equal(np.isfinite(a), np.isfinite(b)):
                max_diff = float("inf")
            elif np.any(both_finite):
                diff = float(np.max(np.abs(a[both_finite] - b[both_finite])))
                max_diff = max(max_diff, diff)
            cutoffs_tested += 1

        lookahead_ok = bool(math.isfinite(max_diff) and max_diff <= self.lookahead_tol)

        # Same-mask block permutation test on factor vs forward_returns
        aligned_f = base_factor.reindex(forward_returns.index)
        mask = aligned_f.notna() & forward_returns.notna()
        fx = aligned_f[mask].to_numpy(dtype=float)
        rx = forward_returns[mask].to_numpy(dtype=float)

        if len(fx) < 10 or np.std(fx) <= 1e-12 or np.std(rx) <= 1e-12:
            return PlaceboAuditResult(
                lookahead_passed=lookahead_ok,
                max_lookahead_diff=max_diff,
                cutoffs_tested=cutoffs_tested,
                observed_score=0.0,
                permutation_pvalue=1.0,
                n_permutations=self.n_permutations,
                passed=False,
            )

        obs_corr = float(np.corrcoef(fx, rx)[0, 1])
        # Partition indices into contiguous blocks of `block_size` and permute blocks
        blocks = [np.arange(i, min(i + self.block_size, len(rx))) for i in range(0, len(rx), self.block_size)]
        exceed = 0
        for _ in range(self.n_permutations):
            perm_order = rng.permutation(len(blocks))
            perm_idx = np.concatenate([blocks[j] for j in perm_order])
            perm_corr = float(np.corrcoef(fx, rx[perm_idx])[0, 1])
            if abs(perm_corr) >= abs(obs_corr):
                exceed += 1

        pval = float((exceed + 1.0) / (self.n_permutations + 1.0))
        return PlaceboAuditResult(
            lookahead_passed=lookahead_ok,
            max_lookahead_diff=max_diff,
            cutoffs_tested=cutoffs_tested,
            observed_score=obs_corr,
            permutation_pvalue=pval,
            n_permutations=self.n_permutations,
            passed=bool(lookahead_ok and pval <= self.alpha),
        )

    def audit_panel(
        self,
        close_panel: pd.DataFrame,
        factor_panel_fn: Callable[[pd.DataFrame], pd.DataFrame],
        cutoff_fractions: Sequence[float] = (0.35, 0.55, 0.75),
    ) -> Tuple[bool, float]:
        """Cross-sectional multi-cutoff lookahead audit on a `(T, N)` panel."""
        base = factor_panel_fn(close_panel).reindex(index=close_panel.index, columns=close_panel.columns)
        n = len(close_panel)
        rng = np.random.default_rng(self.seed)
        max_diff = 0.0
        for frac in cutoff_fractions:
            cut = int(n * frac)
            if cut < 5 or cut >= n - 2:
                continue
            pert = close_panel.copy()
            noise = rng.uniform(0.6, 1.6, size=(n - cut, pert.shape[1]))
            pert.iloc[cut:, :] = pert.iloc[cut:, :].to_numpy(dtype=float) * noise
            pf = factor_panel_fn(pert).reindex(index=close_panel.index, columns=close_panel.columns)
            a = base.iloc[:cut, :].to_numpy(dtype=float)
            b = pf.iloc[:cut, :].to_numpy(dtype=float)
            if not np.array_equal(np.isfinite(a), np.isfinite(b)):
                return False, float("inf")
            both = np.isfinite(a) & np.isfinite(b)
            if np.any(both):
                max_diff = max(max_diff, float(np.max(np.abs(a[both] - b[both]))))
        return bool(math.isfinite(max_diff) and max_diff <= self.lookahead_tol), max_diff
