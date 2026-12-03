"""Purged & Embargoed Walk-Forward ML Alpha Engine (v2.2.0).

Upgrades in Iteration 2:
- Pure 2D NumPy vectorized cross_section_rank_zscore (zero Python day loop).
- Strictly causal in-fold feature screening (top-K by training-slice Rank-IC).
- Exponential time-decay sample weighting.
- Robust regressors (RidgeCV, HuberRegressor, ElasticNetCV) + Binary Meta-Labeling gate.
"""
from __future__ import annotations

from dataclasses import dataclass
import time

import numpy as np
from scipy.stats import spearmanr
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import ElasticNetCV, HuberRegressor, LogisticRegression, RidgeCV


@dataclass(frozen=True, slots=True)
class MLAlphaReport:
    model_name: str
    oos_dates: int
    mean_rank_ic: float
    ic_std: float
    ic_ir: float
    positive_ic_ratio: float
    feature_importance: dict[str, float]
    fit_predict_ms: float


def cross_section_rank_zscore(mat: np.ndarray) -> np.ndarray:
    """Pure 2D vectorized per-date cross-sectional MAD winsorization + z-score (strictly causal)."""
    arr = np.asarray(mat, dtype=np.float64)
    finite = np.isfinite(arr)
    counts = finite.sum(axis=1)
    valid_rows = counts >= 5

    out = np.full(arr.shape, np.nan, dtype=np.float64)
    if not np.any(valid_rows):
        return out

    sub = arr[valid_rows]
    sub_fin = finite[valid_rows]
    med = np.nanmedian(sub, axis=1, keepdims=True)
    mad = np.nanmedian(np.abs(sub - med), axis=1, keepdims=True) * 1.4826
    has_mad = mad > 1e-12
    lo = np.where(has_mad, med - 3.5 * mad, -np.inf)
    hi = np.where(has_mad, med + 3.5 * mad, np.inf)
    clipped = np.where(sub_fin, np.clip(sub, lo, hi), np.nan)

    mean = np.nanmean(clipped, axis=1, keepdims=True)
    std = np.nanstd(clipped, axis=1, keepdims=True)
    z = np.where(std > 1e-12, (clipped - mean) / np.where(std > 1e-12, std, 1.0), 0.0)
    z = np.where(sub_fin, z, np.nan)
    out[valid_rows] = z
    return out


class PurgedMLAlphaEngine:
    """Strict Purged & Embargoed Walk-Forward ML synthesizer with causal screening & meta-labeling."""

    def __init__(
        self,
        horizon_days: int = 10,
        purge_days: int = 10,
        embargo_days: int = 2,
        min_train_days: int = 120,
        retrain_every: int = 20,
        max_train_days: int = 360,
        decay_half_life: float = 90.0,
        top_k_features: int | None = None,
        use_meta_labeling: bool = False,
        random_state: int = 42,
    ) -> None:
        self.horizon_days = int(horizon_days)
        self.purge_days = int(purge_days)
        self.embargo_days = int(embargo_days)
        self.min_train_days = int(min_train_days)
        self.retrain_every = int(retrain_every)
        self.max_train_days = int(max_train_days)
        self.decay_half_life = float(decay_half_life)
        self.top_k_features = top_k_features
        self.use_meta_labeling = bool(use_meta_labeling)
        self.random_state = int(random_state)

    def build_feature_cube(self, features: dict[str, np.ndarray]) -> tuple[list[str], np.ndarray]:
        names = sorted(features.keys())
        normed = [cross_section_rank_zscore(features[k]) for k in names]
        cube = np.stack([arr.astype(np.float32, copy=False) for arr in normed], axis=-1)
        return names, cube

    def _causal_select_features(self, x_tr: np.ndarray, y_tr: np.ndarray, f_dim: int) -> np.ndarray:
        if self.top_k_features is None or self.top_k_features >= f_dim:
            return np.arange(f_dim, dtype=np.int64)
        # Fast Pearson proxy on already rank/MAD-zscored features inside training slice only
        y_c = y_tr - np.mean(y_tr)
        y_norm = np.linalg.norm(y_c) + 1e-12
        scores = np.zeros(f_dim, dtype=np.float64)
        for j in range(f_dim):
            xj = x_tr[:, j]
            xj_c = xj - np.mean(xj)
            denom = (np.linalg.norm(xj_c) * y_norm) + 1e-12
            scores[j] = abs(float(np.dot(xj_c, y_c) / denom))
        idx = np.argsort(scores)[-self.top_k_features :]
        return np.sort(idx)

    def fit_predict_wfo(
        self,
        features: dict[str, np.ndarray],
        fwd_returns: np.ndarray,
        model_type: str = "ridge",
    ) -> tuple[np.ndarray, MLAlphaReport]:
        """Run strict purged walk-forward OOS prediction; returns (T, N) OOS score matrix."""
        t0 = time.perf_counter()
        names, cube = self.build_feature_cube(features)
        t, n, f_dim = cube.shape
        target_cs = cross_section_rank_zscore(fwd_returns)

        oos_pred = np.full((t, n), np.nan, dtype=np.float64)
        importances = np.zeros(f_dim, dtype=np.float64)
        n_fits = 0

        gap = self.purge_days + self.embargo_days
        cur_model = None
        cur_meta = None
        cur_sel_idx = np.arange(f_dim, dtype=np.int64)
        last_fit_t = -999999

        for day in range(self.min_train_days + gap, t):
            train_end = day - gap
            train_start = max(0, train_end - self.max_train_days)

            if cur_model is None or (day - last_fit_t) >= self.retrain_every:
                n_tr_days = train_end - train_start
                ages = np.arange(n_tr_days - 1, -1, -1, dtype=np.float64)
                day_weights = np.power(0.5, ages / max(self.decay_half_life, 1.0))
                w_mat = np.repeat(day_weights[:, None], n, axis=1).reshape(-1)

                x_slice = cube[train_start:train_end].reshape(-1, f_dim)
                y_slice = target_cs[train_start:train_end].reshape(-1)
                fwd_returns[train_start:train_end].reshape(-1)
                valid = np.isfinite(y_slice) & (np.isfinite(x_slice).sum(axis=1) >= max(1, f_dim // 2))

                if int(valid.sum()) >= 200:
                    x_tr_full = np.nan_to_num(x_slice[valid], nan=0.0)
                    y_tr = y_slice[valid]
                    w_tr = w_mat[valid]
                    sel_idx = self._causal_select_features(x_tr_full, y_tr, f_dim)
                    x_tr = x_tr_full[:, sel_idx]

                    if model_type == "ridge":
                        mdl = RidgeCV(alphas=np.logspace(0, 5, 16))
                        mdl.fit(x_tr, y_tr, sample_weight=w_tr)
                        coef_abs = np.abs(mdl.coef_)
                    elif model_type == "huber":
                        mdl = HuberRegressor(alpha=50.0, epsilon=1.35, max_iter=300)
                        mdl.fit(x_tr, y_tr, sample_weight=w_tr)
                        coef_abs = np.abs(mdl.coef_)
                    elif model_type == "elasticnet":
                        mdl = ElasticNetCV(
                            l1_ratio=[0.1, 0.3, 0.6, 0.9],
                            alphas=np.logspace(-3, 0, 12),
                            cv=3,
                            random_state=self.random_state,
                            max_iter=1000,
                        )
                        mdl.fit(x_tr, y_tr, sample_weight=w_tr)
                        coef_abs = np.abs(mdl.coef_)
                    elif model_type == "hgbr":
                        mdl = HistGradientBoostingRegressor(
                            max_iter=40,
                            max_depth=2,
                            learning_rate=0.04,
                            min_samples_leaf=80,
                            l2_regularization=50.0,
                            random_state=self.random_state,
                        )
                        mdl.fit(x_tr, y_tr, sample_weight=w_tr)
                        pred_tr = mdl.predict(x_tr)
                        coef_abs = np.array(
                            [abs(float(np.corrcoef(x_tr[:, j], pred_tr)[0, 1])) if np.std(x_tr[:, j]) > 1e-12 else 0.0 for j in range(len(sel_idx))],
                            dtype=np.float64,
                        )
                    else:
                        raise ValueError(f"Unknown model_type: {model_type}")

                    importances[sel_idx] += np.nan_to_num(coef_abs, nan=0.0)
                    cur_model = mdl
                    cur_sel_idx = sel_idx

                    if self.use_meta_labeling:
                        primary_pred = mdl.predict(x_tr)
                        # Meta-label: 1 if primary model predicted the correct cross-sectional sign (direction accuracy)
                        meta_y = ((primary_pred * y_tr) > 0.0).astype(np.int32)
                        meta_x = np.column_stack([primary_pred, np.abs(primary_pred), x_tr])
                        if len(np.unique(meta_y)) == 2:
                            meta_clf = LogisticRegression(C=0.2, max_iter=200)
                            meta_clf.fit(meta_x, meta_y, sample_weight=w_tr)
                            cur_meta = meta_clf
                        else:
                            cur_meta = None
                    else:
                        cur_meta = None

                    last_fit_t = day
                    n_fits += 1

            if cur_model is not None:
                x_day = cube[day]
                row_valid = np.isfinite(x_day).sum(axis=1) >= max(1, f_dim // 2)
                if int(row_valid.sum()) >= 5:
                    x_pred = np.nan_to_num(x_day[row_valid], nan=0.0)[:, cur_sel_idx]
                    preds = cur_model.predict(x_pred)
                    if cur_meta is not None:
                        meta_x_day = np.column_stack([preds, np.abs(preds), x_pred])
                        prob = cur_meta.predict_proba(meta_x_day)[:, 1]
                        # Confidence-scaled score: center probability around 0.5
                        preds = preds * (0.5 + prob)
                    oos_pred[day, row_valid] = preds

        ics: list[float] = []
        for day in range(t):
            p = oos_pred[day]
            y = fwd_returns[day]
            m = np.isfinite(p) & np.isfinite(y)
            if int(m.sum()) >= 10:
                rho, _ = spearmanr(p[m], y[m])
                if np.isfinite(rho):
                    ics.append(float(rho))

        ic_arr = np.asarray(ics, dtype=np.float64)
        mean_ic = float(np.mean(ic_arr)) if len(ic_arr) else 0.0
        ic_std = float(np.std(ic_arr, ddof=1)) if len(ic_arr) > 1 else 0.0
        ic_ir = float(mean_ic / ic_std) if ic_std > 1e-12 else 0.0
        pos_ratio = float(np.mean(ic_arr > 0)) if len(ic_arr) else 0.0

        if n_fits > 0 and importances.sum() > 0:
            imp_norm = importances / importances.sum()
            imp_dict = {names[j]: round(float(imp_norm[j]), 4) for j in range(f_dim)}
        else:
            imp_dict = {names[j]: 0.0 for j in range(f_dim)}

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        report = MLAlphaReport(
            model_name=f"{model_type}{'_meta' if self.use_meta_labeling else ''}",
            oos_dates=len(ics),
            mean_rank_ic=round(mean_ic, 5),
            ic_std=round(ic_std, 5),
            ic_ir=round(ic_ir, 4),
            positive_ic_ratio=round(pos_ratio, 4),
            feature_importance=dict(sorted(imp_dict.items(), key=lambda kv: kv[1], reverse=True)),
            fit_predict_ms=round(elapsed_ms, 2),
        )
        return oos_pred, report
