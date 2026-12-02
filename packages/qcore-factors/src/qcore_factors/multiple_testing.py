"""Non-annualized Bartlett T_eff DSR, Nyholt M_eff, LORD++ Alpha-Investing Ledger & AlphaTierEngine.

P0 Fixes enforced on entry:
- `deflated_sharpe_ratio`: strictly uses NON-ANNUALIZED per-period Sharpe ratio and Bartlett
  autocorrelation effective sample size `T_eff`.
- `nyholt_effective_trials`: computes `M_eff = 1 + (M - 1) * (1 - Var(lambda) / M)` from the
  factor correlation matrix eigenvalues.
- `LORDPlusPlusLedger`: online FDR control via LORD++ wealth dynamics with atomic persistence.
- `AlphaTierEngine`: supports `direction in (+1, -1)` so inverted factors are properly oriented
  before sign-sensitive promotion gates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

from qcore_infra import atomic_write_json, read_json_locked, update_json_atomic


EULER_MASCHERONI = 0.5772156649015329


@dataclass(frozen=True, slots=True)
class DSRResult:
    sr_period: float
    sr_benchmark: float
    t_raw: int
    t_eff: float
    skewness: float
    kurtosis: float
    m_eff: float
    dsr: float


def nyholt_effective_trials(corr_matrix: np.ndarray) -> float:
    """Nyholt (2004) effective number of independent tests from a correlation matrix."""
    mat = np.asarray(corr_matrix, dtype=float)
    if mat.ndim != 2 or mat.shape[0] != mat.shape[1]:
        raise ValueError("corr_matrix must be square.")
    m = mat.shape[0]
    if m <= 1:
        return 1.0
    sym = 0.5 * (mat + mat.T)
    eigvals = np.linalg.eigvalsh(sym)
    eigvals = np.maximum(eigvals, 0.0)
    s_eig = float(np.sum(eigvals))
    if s_eig > 1e-12:
        eigvals = eigvals * (float(m) / s_eig)
    var_lam = float(np.var(eigvals, ddof=1))
    m_eff = 1.0 + (m - 1.0) * (1.0 - var_lam / m)
    return float(np.clip(m_eff, 1.0, float(m)))


def _bartlett_t_eff(returns: np.ndarray, max_lag: Optional[int] = None) -> float:
    t_len = len(returns)
    if t_len < 4:
        return float(t_len)
    u = returns - float(np.mean(returns))
    denom = float(np.dot(u, u))
    if denom <= 1e-18:
        return float(t_len)
    lag = max_lag if max_lag is not None else max(1, min(t_len // 4, int(round(t_len ** (1.0 / 3.0)))))
    rho_sum = 0.0
    for k in range(1, lag + 1):
        w = 1.0 - k / (lag + 1.0)
        rho_k = float(np.dot(u[k:], u[:-k]) / denom)
        rho_sum += w * rho_k
    infl = max(1.0, 1.0 + 2.0 * rho_sum)
    return float(max(2.0, t_len / infl))


def deflated_sharpe_ratio(
    period_returns: Sequence[float],
    m_eff: float = 1.0,
    sr_variance: Optional[float] = None,
    bartlett_lag: Optional[int] = None,
) -> DSRResult:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (non-annualized, Bartlett T_eff)."""
    arr = np.asarray(period_returns, dtype=float)
    arr = arr[np.isfinite(arr)]
    t_raw = len(arr)
    m_eff_clamped = max(1.0, float(m_eff))
    if t_raw < 5:
        return DSRResult(0.0, 0.0, t_raw, float(t_raw), 0.0, 3.0, m_eff_clamped, 0.0)

    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return DSRResult(0.0, 0.0, t_raw, float(t_raw), 0.0, 3.0, m_eff_clamped, 0.0)

    sr_hat = float(np.mean(arr) / sd)  # Strictly NON-ANNUALIZED per-period SR
    skew = float(stats.skew(arr, bias=False))
    kurt = float(stats.kurtosis(arr, fisher=False, bias=False))  # Normal == 3.0
    t_eff = _bartlett_t_eff(arr, max_lag=bartlett_lag)

    # Expected maximum SR under null across m_eff independent trials
    std_sr = math.sqrt(sr_variance) if (sr_variance is not None and sr_variance > 0) else (1.0 / math.sqrt(t_eff))
    if m_eff_clamped <= 1.0:
        sr0 = 0.0
    elif m_eff_clamped < 2.0:
        z1_2 = float(stats.norm.ppf(1.0 - 1.0 / 2.0))
        z2_2 = float(stats.norm.ppf(1.0 - 1.0 / (2.0 * math.e)))
        sr0_2 = max(0.0, std_sr * ((1.0 - EULER_MASCHERONI) * z1_2 + EULER_MASCHERONI * z2_2))
        sr0 = (m_eff_clamped - 1.0) * sr0_2
    else:
        z1 = float(stats.norm.ppf(1.0 - 1.0 / m_eff_clamped))
        z2 = float(stats.norm.ppf(1.0 - 1.0 / (m_eff_clamped * math.e)))
        sr0 = max(0.0, std_sr * ((1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2))

    # Pearson inequality domain projection: kurt >= 1 + skew^2 + eps
    kurt_proj = max(kurt, 1.0 + skew * skew + 1e-6)
    var_term = 1.0 - skew * sr_hat + ((kurt_proj - 1.0) / 4.0) * (sr_hat ** 2)
    denom = math.sqrt(max(var_term, 1e-9))
    z_stat = ((sr_hat - sr0) * math.sqrt(max(t_eff - 1.0, 1.0))) / denom
    dsr = float(stats.norm.cdf(z_stat))

    return DSRResult(
        sr_period=sr_hat,
        sr_benchmark=float(sr0),
        t_raw=t_raw,
        t_eff=t_eff,
        skewness=skew,
        kurtosis=kurt,
        m_eff=m_eff_clamped,
        dsr=dsr,
    )


@dataclass(frozen=True, slots=True)
class LORDDecision:
    trial_index: int
    factor_id: str
    p_value: float
    alpha_t: float
    rejected_null: bool


class LORDPlusPlusLedger:
    """Online FDR control using LORD++ (Ramdas et al., 2017) with atomic JSON persistence."""

    def __init__(
        self,
        target_fdr: float = 0.05,
        w0: Optional[float] = None,
        ledger_path: Optional[Path] = None,
        max_trials: Optional[int] = 200,
    ) -> None:
        if not (0.0 < target_fdr < 1.0):
            raise ValueError("target_fdr must be in (0, 1).")
        self.alpha = float(target_fdr)
        self.w0 = float(w0) if w0 is not None else self.alpha * 0.5
        if not (0.0 < self.w0 < self.alpha):
            raise ValueError("w0 must satisfy 0 < w0 < target_fdr.")
        self.ledger_path = ledger_path
        self.max_trials = int(max_trials) if max_trials is not None else None
        self._gamma_norm = 1.0
        if self.max_trials is not None and self.max_trials > 0:
            raw_sum = sum(self._raw_gamma(k) for k in range(1, self.max_trials + 1))
            if raw_sum > 0:
                self._gamma_norm = 1.0 / raw_sum
        self._decisions: List[LORDDecision] = []
        self._discovery_times: List[int] = []
        if self.ledger_path is not None:
            self._load()

    @staticmethod
    def _raw_gamma(k: int) -> float:
        if k <= 0:
            return 0.0
        return float(0.07720838 * math.log(max(k, 2)) / (k * math.exp(math.sqrt(math.log(k)))))

    def _gamma(self, k: int) -> float:
        if k <= 0:
            return 0.0
        if self.max_trials is not None and k > self.max_trials:
            return 0.0
        return self._raw_gamma(k) * self._gamma_norm

    def next_alpha(self) -> float:
        t = len(self._decisions) + 1
        alpha_t = self.w0 * self._gamma(t)
        if self._discovery_times:
            tau1 = self._discovery_times[0]
            alpha_t += (self.alpha - self.w0) * self._gamma(t - tau1)
            for tau_j in self._discovery_times[1:]:
                alpha_t += self.alpha * self._gamma(t - tau_j)
        return float(min(self.alpha, max(0.0, alpha_t)))

    def test_and_record(self, factor_id: str, p_value: float) -> LORDDecision:
        if not (0.0 <= p_value <= 1.0):
            raise ValueError("p_value must be in [0, 1].")
        if self.ledger_path is None:
            t = len(self._decisions) + 1
            alpha_t = self.next_alpha()
            rejected = bool(p_value <= alpha_t)
            dec = LORDDecision(t, factor_id, float(p_value), alpha_t, rejected)
            self._decisions.append(dec)
            if rejected:
                self._discovery_times.append(t)
            return dec

        holder: List[LORDDecision] = []

        def _mut(data: Dict[str, object]) -> Dict[str, object]:
            self._hydrate_from_dict(data)
            t = len(self._decisions) + 1
            alpha_t = self.next_alpha()
            rejected = bool(p_value <= alpha_t)
            dec = LORDDecision(t, factor_id, float(p_value), alpha_t, rejected)
            self._decisions.append(dec)
            if rejected:
                self._discovery_times.append(t)
            holder.append(dec)
            return {
                "target_fdr": self.alpha,
                "w0": self.w0,
                "decisions": [
                    {
                        "trial_index": d.trial_index,
                        "factor_id": d.factor_id,
                        "p_value": d.p_value,
                        "alpha_t": d.alpha_t,
                        "rejected_null": d.rejected_null,
                    }
                    for d in self._decisions
                ],
            }

        update_json_atomic(
            self.ledger_path,
            _mut,
            default_factory=lambda: {"target_fdr": self.alpha, "w0": self.w0, "decisions": []},
        )
        return holder[0]

    @property
    def total_trials(self) -> int:
        return len(self._decisions)

    @property
    def total_discoveries(self) -> int:
        return len(self._discovery_times)

    def _save(self) -> None:
        assert self.ledger_path is not None
        payload = {
            "target_fdr": self.alpha,
            "w0": self.w0,
            "decisions": [
                {
                    "trial_index": d.trial_index,
                    "factor_id": d.factor_id,
                    "p_value": d.p_value,
                    "alpha_t": d.alpha_t,
                    "rejected_null": d.rejected_null,
                }
                for d in self._decisions
            ],
        }
        atomic_write_json(self.ledger_path, payload)

    def _hydrate_from_dict(self, data: Dict[str, object]) -> None:
        if not data:
            return
        saved_alpha = data.get("target_fdr")
        saved_w0 = data.get("w0")
        if saved_alpha is not None and not math.isclose(float(saved_alpha), self.alpha, rel_tol=1e-9):
            raise ValueError(f"LORD++ ledger target_fdr mismatch: disk={saved_alpha}, init={self.alpha}")
        if saved_w0 is not None and not math.isclose(float(saved_w0), self.w0, rel_tol=1e-9):
            raise ValueError(f"LORD++ ledger w0 mismatch: disk={saved_w0}, init={self.w0}")
        self._decisions = []
        self._discovery_times = []
        for item in data.get("decisions", []):  # type: ignore[union-attr]
            dec = LORDDecision(
                trial_index=int(item["trial_index"]),
                factor_id=str(item["factor_id"]),
                p_value=float(item["p_value"]),
                alpha_t=float(item["alpha_t"]),
                rejected_null=bool(item["rejected_null"]),
            )
            self._decisions.append(dec)
            if dec.rejected_null:
                self._discovery_times.append(dec.trial_index)

    def _load(self) -> None:
        assert self.ledger_path is not None
        if not self.ledger_path.exists():
            return
        data = read_json_locked(self.ledger_path)
        if isinstance(data, dict):
            self._hydrate_from_dict(data)


class AlphaTier(str, Enum):
    REJECTED = "REJECTED"
    WATCHLIST = "WATCHLIST"
    CANDIDATE = "CANDIDATE"
    PRODUCTION_WHITELIST = "PRODUCTION_WHITELIST"


@dataclass(frozen=True, slots=True)
class AlphaTierDecision:
    factor_id: str
    direction: int
    tier: AlphaTier
    oriented_mean_ic: float
    dsr: float
    pbo: float
    lord_rejected: bool
    reasons: Tuple[str, ...] = ()


class AlphaTierEngine:
    """Deterministic factor promotion gate integrating IC, DSR, CPCV PBO, Placebo & LORD++."""

    def __init__(
        self,
        min_ic: float = 0.02,
        min_dsr: float = 0.90,
        max_pbo: float = 0.40,
    ) -> None:
        self.min_ic = float(min_ic)
        self.min_dsr = float(min_dsr)
        self.max_pbo = float(max_pbo)

    def evaluate(
        self,
        factor_id: str,
        raw_mean_ic: float,
        direction: int,
        dsr_result: DSRResult,
        pbo: float,
        placebo_passed: bool,
        lord_decision: LORDDecision,
    ) -> AlphaTierDecision:
        if direction not in (1, -1):
            raise ValueError("direction must be +1 or -1.")
        # P0 Fix: orient inverted factor sign before checking positive edge
        oriented_ic = float(raw_mean_ic * direction)
        reasons: List[str] = []

        if not placebo_passed:
            reasons.append("PLACEBO_OR_LOOKAHEAD_FAILED")
            return AlphaTierDecision(
                factor_id=factor_id,
                direction=direction,
                tier=AlphaTier.REJECTED,
                oriented_mean_ic=oriented_ic,
                dsr=dsr_result.dsr,
                pbo=pbo,
                lord_rejected=lord_decision.rejected_null,
                reasons=tuple(reasons),
            )

        if oriented_ic < self.min_ic:
            reasons.append(f"ORIENTED_IC_TOO_LOW:{oriented_ic:.4f}<{self.min_ic:.4f}")
        if dsr_result.dsr < self.min_dsr:
            reasons.append(f"DSR_TOO_LOW:{dsr_result.dsr:.4f}<{self.min_dsr:.4f}")
        if pbo > self.max_pbo:
            reasons.append(f"PBO_TOO_HIGH:{pbo:.4f}>{self.max_pbo:.4f}")
        if not lord_decision.rejected_null:
            reasons.append("LORD_FDR_NOT_REJECTED")

        if not reasons:
            tier = AlphaTier.PRODUCTION_WHITELIST
        elif oriented_ic >= self.min_ic and pbo <= self.max_pbo and len(reasons) == 1:
            tier = AlphaTier.CANDIDATE
        elif oriented_ic >= self.min_ic * 0.5:
            tier = AlphaTier.WATCHLIST
        else:
            tier = AlphaTier.REJECTED

        return AlphaTierDecision(
            factor_id=factor_id,
            direction=direction,
            tier=tier,
            oriented_mean_ic=oriented_ic,
            dsr=dsr_result.dsr,
            pbo=pbo,
            lord_rejected=lord_decision.rejected_null,
            reasons=tuple(reasons),
        )
