"""Cross-sectional MAD normalization, single-side friction AlphaScorer, and nested OOF calibrator."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Sequence

import numpy as np
import pandas as pd


@dataclass(frozen=True, slots=True)
class AlphaScoreResult:
    gross_return: pd.Series
    net_return: pd.Series
    one_way_turnover: pd.Series
    mean_gross: float
    mean_net: float
    sharpe_net_period: float


class CrossSectionNormalizer:
    """Cross-sectional MAD winsorization, z-scoring, and optional industry/size neutralization."""

    def __init__(self, mad_clip: float = 3.5) -> None:
        self.mad_clip = float(mad_clip)

    def normalize(
        self,
        values: pd.Series,
        industry: pd.Series | None = None,
        log_mcap: pd.Series | None = None,
    ) -> pd.Series:
        s = pd.to_numeric(values, errors="coerce").astype(float)
        valid = s.dropna()
        if len(valid) < 3:
            return pd.Series(np.nan, index=values.index, dtype=float)

        med = float(valid.median())
        mad = float((valid - med).abs().median())
        scale = max(mad * 1.4826, 1e-9)
        clipped = s.clip(lower=med - self.mad_clip * scale, upper=med + self.mad_clip * scale)

        # Optional OLS neutralization against industry dummies and log market cap
        if industry is not None or log_mcap is not None:
            design_parts = [pd.Series(1.0, index=s.index, name="_intercept")]
            if log_mcap is not None:
                design_parts.append(pd.to_numeric(log_mcap, errors="coerce").rename("_log_mcap"))
            if industry is not None:
                dummies = pd.get_dummies(industry.astype(str), prefix="ind", drop_first=True, dtype=float)
                design_parts.append(dummies)
            X_df = pd.concat(design_parts, axis=1)
            mask = clipped.notna() & X_df.notna().all(axis=1)
            if int(mask.sum()) > X_df.shape[1] + 1:
                X = X_df.loc[mask].to_numpy(dtype=float)
                y = clipped.loc[mask].to_numpy(dtype=float)
                beta, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
                resid = y - X @ beta
                out = pd.Series(np.nan, index=s.index, dtype=float)
                out.loc[mask] = resid
                clipped = out

        std = float(clipped.std(ddof=0))
        if not np.isfinite(std) or std <= 1e-12:
            return pd.Series(0.0, index=s.index, dtype=float).where(clipped.notna(), np.nan)
        return (clipped - float(clipped.mean())) / std



    def normalize_panel_fwl(
        self,
        factor_panel: pd.DataFrame,
        industry: pd.Series | pd.DataFrame | None = None,
        log_mcap: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Vectorized O(T*N) Frisch-Waugh-Lovell (FWL) MAD winsorization + industry/size neutralization.

        Avoids daily `pd.get_dummies` and `np.linalg.lstsq` SVD overhead for 5,000+ stock panels.
        """
        mat = factor_panel.to_numpy(dtype=float, copy=True)
        t_len, n_syms = mat.shape
        # 1. Row-wise MAD clip
        med = np.nanmedian(mat, axis=1, keepdims=True)
        mad = np.nanmedian(np.abs(mat - med), axis=1, keepdims=True)
        scale = np.maximum(mad * 1.4826, 1e-9)
        mat = np.clip(mat, med - self.mad_clip * scale, med + self.mad_clip * scale)

        # 2. FWL Step A: industry group demeaning in O(T*N)
        size_mat = log_mcap.reindex(index=factor_panel.index, columns=factor_panel.columns).to_numpy(dtype=float, copy=True) if log_mcap is not None else None
        if industry is not None:
            if isinstance(industry, pd.DataFrame):
                # Native 2D (T, N) time-varying PIT industry matrix demeaning in O(T * N)
                ind_2d = industry.reindex(index=factor_panel.index, columns=factor_panel.columns).astype(str).to_numpy()
                for grp_val in np.unique(ind_2d):
                    gmask = ind_2d == grp_val
                    valid = gmask & np.isfinite(mat)
                    cnt = np.sum(valid, axis=1, keepdims=True)
                    gsum = np.sum(np.where(valid, mat, 0.0), axis=1, keepdims=True)
                    gmean = np.divide(gsum, np.maximum(cnt, 1))
                    mat = np.where(valid, mat - gmean, mat)
                    if size_mat is not None:
                        sval = gmask & np.isfinite(size_mat)
                        scnt = np.sum(sval, axis=1, keepdims=True)
                        ssum = np.sum(np.where(sval, size_mat, 0.0), axis=1, keepdims=True)
                        smean = np.divide(ssum, np.maximum(scnt, 1))
                        size_mat = np.where(sval, size_mat - smean, size_mat)
            else:
                ind_aligned = industry.reindex(factor_panel.columns).astype(str).to_numpy()
                for grp_val in np.unique(ind_aligned):
                    cols = np.flatnonzero(ind_aligned == grp_val)
                    if len(cols) == 0:
                        continue
                    sub = mat[:, cols]
                    valid = np.isfinite(sub)
                    cnt = np.sum(valid, axis=1, keepdims=True)
                    grp_mean = np.divide(np.nansum(sub, axis=1, keepdims=True), np.maximum(cnt, 1))
                    mat[:, cols] = np.where(valid, sub - grp_mean, np.nan)
                    if size_mat is not None:
                        ssub = size_mat[:, cols]
                        sval = np.isfinite(ssub)
                        scnt = np.sum(sval, axis=1, keepdims=True)
                        smean = np.divide(np.nansum(ssub, axis=1, keepdims=True), np.maximum(scnt, 1))
                        size_mat[:, cols] = np.where(sval, ssub - smean, np.nan)
        else:
            row_mean = np.nanmean(mat, axis=1, keepdims=True)
            mat = mat - row_mean
            if size_mat is not None:
                size_mat = size_mat - np.nanmean(size_mat, axis=1, keepdims=True)

        # 3. FWL Step B: 1D vectorized dot-product regression on residualized log_mcap
        if size_mat is not None:
            both = np.isfinite(mat) & np.isfinite(size_mat)
            y0 = np.where(both, mat, 0.0)
            x0 = np.where(both, size_mat, 0.0)
            denom = np.sum(x0 * x0, axis=1, keepdims=True)
            beta = np.divide(np.sum(x0 * y0, axis=1, keepdims=True), np.where(denom > 1e-12, denom, 1.0))
            mat = np.where(both, mat - beta * size_mat, np.nan)

        # 4. Row-wise z-score
        mu = np.nanmean(mat, axis=1, keepdims=True)
        sd = np.nanstd(mat, axis=1, ddof=0, keepdims=True)
        z = np.divide(mat - mu, np.where(sd > 1e-12, sd, 1.0))
        z = np.where(np.isfinite(mat) & (sd > 1e-12), z, np.where(np.isfinite(mat), 0.0, np.nan))
        return pd.DataFrame(z, index=factor_panel.index, columns=factor_panel.columns)


class AlphaScorer:
    """Long-short or long-only factor portfolio scorer with single-side friction deduction.

    P0 Fix: Turnover is computed as `0.5 * sum(|w_t - w_{t-1}|)` (one-way turnover),
    and friction is deducted as `one_way_turnover * (buy_cost + sell_cost)` rather than
    double-counting round-trip costs on both legs. Supports `direction in (+1, -1)`.
    """

    def __init__(
        self,
        one_way_buy_cost_bps: float = 3.0,
        one_way_sell_cost_bps: float = 8.0,
    ) -> None:
        self.round_trip_rate = (float(one_way_buy_cost_bps) + float(one_way_sell_cost_bps)) / 10_000.0

    def score_panel(
        self,
        factor_panel: pd.DataFrame,
        forward_return_panel: pd.DataFrame,
        direction: int = 1,
        top_quantile: float = 0.2,
    ) -> AlphaScoreResult:
        if direction not in (1, -1):
            raise ValueError("direction must be +1 or -1.")
        dates = factor_panel.index.intersection(forward_return_panel.index)
        syms = factor_panel.columns.intersection(forward_return_panel.columns)

        f_mat = factor_panel.loc[dates, syms].astype(float) * float(direction)
        r_mat = forward_return_panel.loc[dates, syms].astype(float)

        gross_list = []
        net_list = []
        turn_list = []
        prev_w = pd.Series(0.0, index=syms, dtype=float)

        for dt in dates:
            f_row = f_mat.loc[dt].dropna()
            r_row = r_mat.loc[dt].reindex(f_row.index).dropna()
            f_row = f_row.reindex(r_row.index)
            w = pd.Series(0.0, index=syms, dtype=float)
            if len(f_row) >= 5:
                cutoff = float(f_row.quantile(1.0 - top_quantile))
                selected = f_row[f_row >= cutoff].index
                if len(selected) > 0:
                    w.loc[selected] = 1.0 / len(selected)

            # One-way turnover: sum(|w_t - w_{t-1}|) / 2
            one_way_turn = float(0.5 * (w - prev_w).abs().sum())
            gross = float((w.reindex(r_row.index).fillna(0.0) * r_row).sum())
            # Single-side friction: each unit of one-way turnover sells 1 unit and buys 1 unit
            friction = one_way_turn * self.round_trip_rate
            gross_list.append(gross)
            net_list.append(gross - friction)
            turn_list.append(one_way_turn)
            prev_w = w

        gross_s = pd.Series(gross_list, index=dates, dtype=float)
        net_s = pd.Series(net_list, index=dates, dtype=float)
        turn_s = pd.Series(turn_list, index=dates, dtype=float)
        std_net = float(net_s.std(ddof=1)) if len(net_s) > 1 else 0.0
        sr = float(net_s.mean() / std_net) if std_net > 1e-12 else 0.0
        return AlphaScoreResult(
            gross_return=gross_s,
            net_return=net_s,
            one_way_turnover=turn_s,
            mean_gross=float(gross_s.mean()) if len(gross_s) else 0.0,
            mean_net=float(net_s.mean()) if len(net_s) else 0.0,
            sharpe_net_period=sr,
        )


class NestedRegimeCalibrator:
    """Strictly nested Out-Of-Fold (OOF) ridge/linear calibrator per market regime.

    P0 Fix: Never fits regime slope/intercept on the evaluation fold itself.
    Each fold `k` is calibrated exclusively using historical folds `< k` (expanding window)
    to preserve strict temporal causality.
    """

    def __init__(self, n_splits: int = 5, l2_alpha: float = 1.0) -> None:
        if n_splits < 2:
            raise ValueError("n_splits must be >= 2.")
        self.n_splits = int(n_splits)
        self.l2_alpha = float(l2_alpha)

    def fit_predict_oof(
        self,
        raw_scores: Sequence[float],
        targets: Sequence[float],
        regimes: Sequence[str],
    ) -> np.ndarray:
        x = np.asarray(raw_scores, dtype=float)
        y = np.asarray(targets, dtype=float)
        reg = np.asarray(regimes, dtype=object)
        n = len(x)
        if not (len(y) == len(reg) == n):
            raise ValueError("raw_scores, targets, and regimes must have equal length.")

        oof = np.full(n, np.nan, dtype=float)
        fold_edges = np.linspace(0, n, self.n_splits + 1, dtype=int)

        # Fold 0 has no prior history -> remains NaN (strictly causal OOF)
        for k in range(1, self.n_splits):
            train_end = int(fold_edges[k])
            val_start = train_end
            val_end = int(fold_edges[k + 1])

            x_tr, y_tr, reg_tr = x[:train_end], y[:train_end], reg[:train_end]
            _x_va, reg_va = x[val_start:val_end], reg[val_start:val_end]

            # Fit per-regime ridge slope & intercept strictly on past folds
            params: dict[str, tuple[float, float]] = {}
            global_valid = np.isfinite(x_tr) & np.isfinite(y_tr)
            g_slope, g_inter = self._fit_ridge_1d(x_tr[global_valid], y_tr[global_valid])

            for r_val in np.unique(reg_va):
                mask = (reg_tr == r_val) & np.isfinite(x_tr) & np.isfinite(y_tr)
                if int(mask.sum()) >= 5:
                    params[str(r_val)] = self._fit_ridge_1d(x_tr[mask], y_tr[mask])
                else:
                    params[str(r_val)] = (g_slope, g_inter)

            for i in range(val_start, val_end):
                if np.isfinite(x[i]):
                    slope, inter = params[str(reg[i])]
                    oof[i] = slope * x[i] + inter
        return oof

    def _fit_ridge_1d(self, x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
        if len(x) < 2:
            return 0.0, float(np.nanmean(y)) if len(y) else 0.0
        xm = float(np.mean(x))
        ym = float(np.mean(y))
        xc = x - xm
        yc = y - ym
        denom = float(np.dot(xc, xc)) + self.l2_alpha
        slope = float(np.dot(xc, yc) / denom) if denom > 1e-12 else 0.0
        inter = ym - slope * xm
        return slope, inter
