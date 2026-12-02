"""Zero-IO fast-track technical indicator kernel + O(1) incremental state.

Fixes all dual-repo indicator discrepancies:
- Single unified Wilder ATR (eliminates SMA vs Wilder split).
- Explicit `exclude_current` volume ratio (eliminates silent shift(1) mismatch).
- Fixed limit-up CLV (h == l returns 1.0 when close >= prev_close, not 0.0).
- O(T + B) fixed-bin sliding-histogram MarketEntropy (eliminates O(T*W) np.histogram loop).
- Zero @smart_cache, zero DataFetcher IO.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

import numpy as np
import pandas as pd


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    n = len(c)
    if n == 0:
        return np.array([], dtype=np.float64)
    tr = np.empty(n, dtype=np.float64)
    tr[0] = h[0] - l[0]
    if n > 1:
        prev_c = c[:-1]
        tr[1:] = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - prev_c), np.abs(l[1:] - prev_c)))
    atr = np.empty(n, dtype=np.float64)
    alpha = 1.0 / float(period)
    atr[0] = tr[0]
    for i in range(1, n):
        atr[i] = alpha * tr[i] + (1.0 - alpha) * atr[i - 1]
    return atr


def calc_ema(values: np.ndarray, span: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    n = len(x)
    if n == 0:
        return np.array([], dtype=np.float64)
    alpha = 2.0 / (float(span) + 1.0)
    out = np.empty(n, dtype=np.float64)
    out[0] = x[0]
    for i in range(1, n):
        out[i] = alpha * x[i] + (1.0 - alpha) * out[i - 1]
    return out


def calc_macd(
    close: np.ndarray,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    ema_fast = calc_ema(close, fast)
    ema_slow = calc_ema(close, slow)
    dif = ema_fast - ema_slow
    dea = calc_ema(dif, signal)
    hist = 2.0 * (dif - dea)
    return dif, dea, hist


def calc_rsi_wilder(close: np.ndarray, period: int = 14) -> np.ndarray:
    c = np.asarray(close, dtype=np.float64)
    n = len(c)
    if n == 0:
        return np.array([], dtype=np.float64)
    rsi = np.full(n, 50.0, dtype=np.float64)
    if n < 2:
        return rsi
    diff = np.diff(c, prepend=c[0])
    gains = np.where(diff > 0.0, diff, 0.0)
    losses = np.where(diff < 0.0, -diff, 0.0)
    alpha = 1.0 / float(period)
    avg_g = gains[0]
    avg_l = losses[0]
    for i in range(1, n):
        avg_g = alpha * gains[i] + (1.0 - alpha) * avg_g
        avg_l = alpha * losses[i] + (1.0 - alpha) * avg_l
        if avg_l <= 1e-12:
            rsi[i] = 100.0 if avg_g > 1e-12 else 50.0
        else:
            rs = avg_g / avg_l
            rsi[i] = 100.0 - 100.0 / (1.0 + rs)
    return rsi


def calc_bollinger(
    close: np.ndarray,
    window: int = 20,
    num_std: float = 2.0,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    s = pd.Series(np.asarray(close, dtype=np.float64))
    mid = s.rolling(window=window, min_periods=1).mean().to_numpy()
    std = s.rolling(window=window, min_periods=1).std(ddof=0).fillna(0.0).to_numpy()
    upper = mid + num_std * std
    lower = mid - num_std * std
    width = upper - lower
    pos = np.where(width > 1e-12, (s.to_numpy() - lower) / np.maximum(width, 1e-12), 0.5)
    return mid, upper, lower, pos


def calc_vr(volume: np.ndarray, window: int = 10, exclude_current: bool = False) -> np.ndarray:
    v = np.asarray(volume, dtype=np.float64)
    s = pd.Series(v)
    base = s.shift(1) if exclude_current else s
    ma = base.rolling(window=window, min_periods=window).mean().to_numpy()
    out = np.where((ma > 1e-12) & np.isfinite(ma), v / np.maximum(ma, 1e-12), 1.0)
    return out


def calc_clv(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Close Location Value in [0, 1]; fixes limit-up flat bars (h == l -> 1.0 if up else 0.0)."""
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    span = h - l
    prev_c = np.empty_like(c)
    if len(c) > 0:
        prev_c[0] = c[0]
        if len(c) > 1:
            prev_c[1:] = c[:-1]
    flat_val = np.where(c >= prev_c, 1.0, 0.0)
    return np.where(span > 1e-9, np.clip((c - l) / np.maximum(span, 1e-9), 0.0, 1.0), flat_val)


def calc_market_entropy(
    close: np.ndarray,
    window: int = 20,
    bins: int = 10,
    clip_ret: float = 0.10,
) -> np.ndarray:
    """O(T + B) fixed-bin sliding-histogram Shannon entropy of returns."""
    c = np.asarray(close, dtype=np.float64)
    n = len(c)
    out = np.zeros(n, dtype=np.float64)
    if n < 2:
        return out
    rets = np.zeros(n, dtype=np.float64)
    rets[1:] = np.where(c[:-1] > 1e-12, (c[1:] - c[:-1]) / np.maximum(c[:-1], 1e-12), 0.0)
    clipped = np.clip(rets, -clip_ret, clip_ret)
    scaled = (clipped + clip_ret) / (2.0 * clip_ret) * bins
    bin_idx = np.clip(scaled.astype(np.int64), 0, bins - 1)

    # True O(T) incremental Shannon entropy using precomputed c*log2(c) lookup table
    lut = np.zeros(window + 2, dtype=np.float64)
    idx_nz = np.arange(1, window + 2, dtype=np.float64)
    lut[1:] = idx_nz * np.log2(idx_nz)
    log2_lut = np.zeros(window + 2, dtype=np.float64)
    log2_lut[1:] = np.log2(idx_nz)

    counts = np.zeros(bins, dtype=np.int64)
    sum_c_log_c = 0.0
    for i in range(n):
        b_in = int(bin_idx[i])
        c_old = int(counts[b_in])
        counts[b_in] = c_old + 1
        sum_c_log_c += float(lut[c_old + 1] - lut[c_old])
        if i >= window:
            b_out = int(bin_idx[i - window])
            co_old = int(counts[b_out])
            counts[b_out] = co_old - 1
            sum_c_log_c += float(lut[co_old - 1] - lut[co_old])
        total = min(i + 1, window)
        if total >= 2:
            out[i] = max(0.0, float(log2_lut[total]) - sum_c_log_c / float(total))
    return out


@dataclass
class IncrementalIndicatorState:
    """O(1) online incremental updater matching batch EMA / MACD / Wilder ATR exactly."""

    fast: int = 12
    slow: int = 26
    signal: int = 9
    atr_period: int = 14
    ema_fast: float = 0.0
    ema_slow: float = 0.0
    dea: float = 0.0
    atr: float = 0.0
    prev_close: float = 0.0
    initialized: bool = False

    def update(self, high: float, low: float, close: float) -> Dict[str, float]:
        if not self.initialized:
            self.ema_fast = close
            self.ema_slow = close
            self.dea = 0.0
            self.atr = high - low
            self.prev_close = close
            self.initialized = True
        else:
            af = 2.0 / (self.fast + 1.0)
            as_ = 2.0 / (self.slow + 1.0)
            asig = 2.0 / (self.signal + 1.0)
            a_atr = 1.0 / float(self.atr_period)

            self.ema_fast = af * close + (1.0 - af) * self.ema_fast
            self.ema_slow = as_ * close + (1.0 - as_) * self.ema_slow
            dif = self.ema_fast - self.ema_slow
            self.dea = asig * dif + (1.0 - asig) * self.dea

            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
            self.atr = a_atr * tr + (1.0 - a_atr) * self.atr
            self.prev_close = close

        dif = self.ema_fast - self.ema_slow
        hist = 2.0 * (dif - self.dea)
        return {"dif": dif, "dea": self.dea, "macd_hist": hist, "atr_14": self.atr}


def compute_fast_indicators(df: pd.DataFrame) -> Dict[str, Any]:
    """Compute full fast-track latest indicator snapshot from a cleaned OHLCV DataFrame."""
    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    v = df["adj_volume"].to_numpy(dtype=np.float64) if "adj_volume" in df.columns else df["volume"].to_numpy(dtype=np.float64)

    atr14 = wilder_atr(h, l, c, 14)
    dif, dea, hist = calc_macd(c)
    rsi14 = calc_rsi_wilder(c, 14)
    mid, upper, lower, bpos = calc_bollinger(c, 20)
    vr10 = calc_vr(v, 10, exclude_current=False)
    clv_arr = calc_clv(h, l, c)
    ent = calc_market_entropy(c, 20)
    ma20 = float(pd.Series(c).rolling(20, min_periods=1).mean().iloc[-1])
    ma60 = float(pd.Series(c).rolling(60, min_periods=1).mean().iloc[-1])

    return {
        "close": float(c[-1]),
        "atr_14": float(atr14[-1]),
        "macd_dif": float(dif[-1]),
        "macd_dea": float(dea[-1]),
        "macd_hist": float(hist[-1]),
        "rsi_14": float(rsi14[-1]),
        "boll_pos": float(bpos[-1]),
        "vr_10": float(vr10[-1]),
        "clv": float(clv_arr[-1]),
        "market_entropy": float(ent[-1]),
        "ma_20": ma20,
        "ma_60": ma60,
        "ma_bull": ma20 > ma60,
    }
