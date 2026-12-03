"""Contiguous 2D (T, N) panel tensor and vectorized feature extractor (Zero-IO)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class ContiguousPanelTensor:
    """Compact C-contiguous float64 (T, N) market panel for zero-copy vectorized analytics."""

    dates: tuple[str, ...]
    symbols: tuple[str, ...]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    amount: np.ndarray
    valid_mask: np.ndarray

    def __post_init__(self) -> None:
        shape = self.close.shape
        if self.close.ndim != 2:
            raise ValueError("Panel arrays must be 2D (T, N).")
        for name, arr in (
            ("open", self.open),
            ("high", self.high),
            ("low", self.low),
            ("close", self.close),
            ("volume", self.volume),
            ("amount", self.amount),
        ):
            if arr.shape != shape:
                raise ValueError(f"Array '{name}' shape {arr.shape} != {shape}")
        if self.valid_mask.shape != shape:
            raise ValueError("valid_mask shape mismatch")

    @property
    def n_days(self) -> int:
        return int(self.close.shape[0])

    @property
    def n_assets(self) -> int:
        return int(self.close.shape[1])

    @property
    def memory_bytes(self) -> int:
        return int(
            self.open.nbytes
            + self.high.nbytes
            + self.low.nbytes
            + self.close.nbytes
            + self.volume.nbytes
            + self.amount.nbytes
            + self.valid_mask.nbytes
        )

    def to_float32(self) -> ContiguousPanelTensor:
        """Return a 50%-smaller float32 C-contiguous copy for 3,000-5,200 stock panels."""
        return ContiguousPanelTensor(
            dates=self.dates,
            symbols=self.symbols,
            open=np.ascontiguousarray(self.open, dtype=np.float32),
            high=np.ascontiguousarray(self.high, dtype=np.float32),
            low=np.ascontiguousarray(self.low, dtype=np.float32),
            close=np.ascontiguousarray(self.close, dtype=np.float32),
            volume=np.ascontiguousarray(self.volume, dtype=np.float32),
            amount=np.ascontiguousarray(self.amount, dtype=np.float32),
            valid_mask=self.valid_mask,
        )


def _rolling_mean_2d(arr: np.ndarray, window: int) -> np.ndarray:
    t, n = arr.shape
    out = np.full((t, n), np.nan, dtype=np.float64)
    if t < window:
        return out
    finite = np.isfinite(arr)
    vals = np.where(finite, arr, 0.0)
    cs_v = np.cumsum(vals, axis=0)
    cs_c = np.cumsum(finite.astype(np.int32), axis=0)
    sum_w = cs_v[window - 1 :].copy()
    cnt_w = cs_c[window - 1 :].copy()
    sum_w[1:] -= cs_v[:-window]
    cnt_w[1:] -= cs_c[:-window]
    valid = cnt_w >= max(2, int(window * 0.7))
    out[window - 1 :] = np.where(valid, sum_w / np.maximum(cnt_w, 1), np.nan)
    return out


def _rolling_std_2d(arr: np.ndarray, window: int) -> np.ndarray:
    t, n = arr.shape
    out = np.full((t, n), np.nan, dtype=np.float64)
    if t < window:
        return out
    finite = np.isfinite(arr)
    vals = np.where(finite, arr, 0.0)
    cs_v = np.cumsum(vals, axis=0)
    cs_v2 = np.cumsum(vals * vals, axis=0)
    cs_c = np.cumsum(finite.astype(np.int32), axis=0)
    s1 = cs_v[window - 1 :].copy()
    s2 = cs_v2[window - 1 :].copy()
    cnt = cs_c[window - 1 :].copy()
    s1[1:] -= cs_v[:-window]
    s2[1:] -= cs_v2[:-window]
    cnt[1:] -= cs_c[:-window]
    valid = cnt >= max(3, int(window * 0.7))
    mean = s1 / np.maximum(cnt, 1)
    var = np.maximum((s2 / np.maximum(cnt, 1)) - mean * mean, 0.0)
    # sample std correction
    var = var * (cnt / np.maximum(cnt - 1, 1))
    out[window - 1 :] = np.where(valid, np.sqrt(var), np.nan)
    return out


def _wilder_atr_2d(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    t, n = close.shape
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    prev_close[1:] = close[:-1]
    tr = np.maximum(
        high - low,
        np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
    )
    atr = np.full((t, n), np.nan, dtype=np.float64)
    if t == 0:
        return atr
    tr[0] = high[0] - low[0]
    atr[0] = tr[0]
    alpha = 1.0 / float(period)
    one_m = 1.0 - alpha
    for i in range(1, t):
        tr_i = tr[i]
        prev = atr[i - 1]
        atr[i] = np.where(np.isfinite(tr_i), np.where(np.isfinite(prev), prev * one_m + tr_i * alpha, tr_i), prev)
    return atr


def compute_panel_features_2d(
    panel: ContiguousPanelTensor,
    index_close: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    """Compute 12 causal technical & microstructure features on (T, N) contiguous arrays."""
    c = panel.close
    o = panel.open
    h = panel.high
    lo = panel.low
    v = panel.volume
    amt = panel.amount
    t, n = c.shape

    ret1 = np.full((t, n), np.nan, dtype=np.float64)
    ret1[1:] = (c[1:] / np.where(c[:-1] > 0, c[:-1], np.nan)) - 1.0

    def _ret_k(k: int) -> np.ndarray:
        out = np.full((t, n), np.nan, dtype=np.float64)
        if t > k:
            out[k:] = (c[k:] / np.where(c[:-k] > 0, c[:-k], np.nan)) - 1.0
        return out

    ret5 = _ret_k(5)
    ret10 = _ret_k(10)
    ret20 = _ret_k(20)
    ret60 = _ret_k(60)

    # Limit-up / zero-range safe CLV
    rng = h - lo
    prev_c = np.empty_like(c)
    prev_c[0] = c[0]
    prev_c[1:] = c[:-1]
    clv_raw = np.where(rng > 1e-12, ((c - lo) - (h - c)) / np.where(rng > 1e-12, rng, 1.0), 0.0)
    clv = np.where(
        rng <= 1e-12,
        np.where(c > prev_c * 1.001, 1.0, np.where(c < prev_c * 0.999, -1.0, 0.0)),
        clv_raw,
    )
    clv_ma5 = _rolling_mean_2d(clv, 5)

    # Wilder ATR%
    atr14 = _wilder_atr_2d(h, lo, c, 14)
    atr_pct = atr14 / np.where(c > 0, c, np.nan)

    # Realized volatility 20d & Parkinson range volatility
    vol20 = _rolling_std_2d(ret1, 20)
    hl_log = np.log(np.where((h > 0) & (lo > 0), h / np.where(lo > 0, lo, 1.0), np.nan))
    parkinson20 = np.sqrt(np.maximum(_rolling_mean_2d(hl_log * hl_log, 20) / (4.0 * np.log(2.0)), 0.0))

    # Volume ratio 5d / 20d
    v_ma5 = _rolling_mean_2d(v, 5)
    v_ma20 = _rolling_mean_2d(v, 20)
    vol_ratio = np.log(np.where((v_ma5 > 0) & (v_ma20 > 0), v_ma5 / np.where(v_ma20 > 0, v_ma20, 1.0), np.nan))

    # Amihud illiquidity (20d mean of |ret| / amount_1e8)
    amihud_daily = np.abs(ret1) / np.where(amt > 1e4, amt / 1e8, np.nan)
    amihud20 = np.log1p(np.maximum(_rolling_mean_2d(amihud_daily, 20), 0.0))

    # Intraday VWAP deviation: close / (amount/volume) - 1
    vwap = np.where(v > 0, amt / np.where(v > 0, v, 1.0), np.nan)
    vwap_dev = np.where(vwap > 0, (c / np.where(vwap > 0, vwap, 1.0)) - 1.0, np.nan)
    vwap_dev5 = _rolling_mean_2d(vwap_dev, 5)

    # Overnight vs intraday return split (microstructure)
    intraday_ret = np.where(o > 0, (c / np.where(o > 0, o, 1.0)) - 1.0, np.nan)
    intraday_ma5 = _rolling_mean_2d(intraday_ret, 5)

    # Price position vs 20d MA
    ma20 = _rolling_mean_2d(c, 20)
    bias20 = (c / np.where(ma20 > 0, ma20, np.nan)) - 1.0

    # Relative strength vs CSI 300 index (20d)
    if index_close is not None and len(index_close) == t:
        idx_ret20 = np.full(t, np.nan, dtype=np.float64)
        if t > 20:
            idx_ret20[20:] = (index_close[20:] / np.where(index_close[:-20] > 0, index_close[:-20], np.nan)) - 1.0
        rel_str20 = ret20 - idx_ret20[:, None]
    else:
        r20_cnt = np.sum(np.isfinite(ret20), axis=1, keepdims=True)
        r20_mean = np.where(r20_cnt > 0, np.nansum(ret20, axis=1, keepdims=True) / np.maximum(r20_cnt, 1), np.nan)
        rel_str20 = ret20 - r20_mean

    # Iter 2: Medium-horizon & downside microstructure features
    vol_adj_mom20 = ret20 / np.where(vol20 > 1e-6, vol20, np.nan)
    neg_ret = np.where(ret1 < 0.0, ret1, 0.0)
    downside_vol20 = np.sqrt(np.maximum(_rolling_mean_2d(neg_ret * neg_ret, 20), 0.0))
    overnight_ret = np.full((t, n), np.nan, dtype=np.float64)
    overnight_ret[1:] = np.where(c[:-1] > 0, (o[1:] / np.where(c[:-1] > 0, c[:-1], 1.0)) - 1.0, np.nan)
    overnight_ma10 = _rolling_mean_2d(overnight_ret, 10)
    # Volume-price divergence: low volume spike + pullback
    vol_pv_div = -vol_ratio * np.sign(np.nan_to_num(ret5, nan=0.0))

    # Cycle 2 (v2.8.0): Institutional trend consistency & Wyckoff VCP vol-compression breakout
    mean_ret60 = _rolling_mean_2d(ret1, 60)
    std_ret60 = _rolling_std_2d(ret1, 60)
    trend_sharpe60 = mean_ret60 / np.where(std_ret60 > 1e-6, std_ret60, np.nan)
    vcp_ratio = np.where(std_ret60 > 1e-6, vol20 / np.where(std_ret60 > 1e-6, std_ret60, 1.0), np.nan)
    vcp_breakout = -vcp_ratio * np.sign(np.nan_to_num(ret20, nan=0.0))

    return {
        "trend_sharpe60": trend_sharpe60,
        "vcp_breakout": vcp_breakout,
        "vol_adj_mom20": vol_adj_mom20,
        "low_downside_vol20": -downside_vol20,
        "overnight_ma10": overnight_ma10,
        "vol_pv_div": vol_pv_div,
        "rev_5d": -ret5,
        "rev_10d": -ret10,
        "mom_20d": ret20,
        "mom_60d": ret60,
        "clv_ma5": clv_ma5,
        "atr_pct14": -atr_pct,
        "low_vol20": -vol20,
        "low_parkinson20": -parkinson20,
        "vol_ratio_5_20": vol_ratio,
        "amihud20": amihud20,
        "vwap_dev5": -vwap_dev5,
        "intraday_ma5": -intraday_ma5,
        "bias20": -bias20,
        "rel_str20": rel_str20,
    }
