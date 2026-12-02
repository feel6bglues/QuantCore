"""Zero-IO 4-Stage Deterministic Hard Gate Pipeline (L0 Macro -> L1 Liquidity -> L2 Space Law -> L3 Structure)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import List, Optional, Tuple

import pandas as pd

from qcore_contracts import (
    DeterministicGateVerdict,
    TechnicalGateSnapshot,
    check_limit_status,
    get_board_rule,
)
from .indicators import compute_fast_indicators
from .risk_metrics import HistoricalSimulationRisk
from .structure import SignalEngineConfig, StructuralContext, UnifiedStructureDetector


@dataclass(frozen=True, slots=True)
class SpaceLawResult:
    passed: bool
    p_min: Optional[float]
    p_max: Optional[float]
    theta_limit: float
    reason: str = ""


def _ceil_fen(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _floor_fen(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR))


def evaluate_space_law(
    close: float,
    hard_stop_s: float,
    target_t: float,
    atr_14: float,
    lambda_rr: float = 2.50,
    w_min_floor: float = 0.0334,
    w_max_cap: float = 0.12,
) -> SpaceLawResult:
    """Closed-form volatility-adaptive Space Law with strict fen ceiling/floor rounding."""
    if close <= 0 or hard_stop_s <= 0 or target_t <= 0 or hard_stop_s >= target_t:
        return SpaceLawResult(False, None, None, 0.0, "INVALID_GEOMETRY_INPUTS")

    vol_ratio = atr_14 / close if atr_14 > 0 else w_min_floor
    w_min = max(w_min_floor, min(vol_ratio * 1.2, w_max_cap * 0.6))
    w_max = max(w_min + 0.01, min(w_max_cap, vol_ratio * 3.0))
    theta = (1.0 - w_min) / (1.0 + lambda_rr * w_min)

    if (hard_stop_s / target_t) > theta:
        return SpaceLawResult(False, None, None, theta, "SPACE_LAW_RATIO_EXCEEDED")

    p_min_raw = hard_stop_s / (1.0 - w_min)
    p_max_raw = min(hard_stop_s / (1.0 - w_max), (target_t + lambda_rr * hard_stop_s) / (1.0 + lambda_rr))
    p_min = _ceil_fen(p_min_raw)
    p_max = _floor_fen(p_max_raw)
    if p_min > p_max:
        return SpaceLawResult(False, p_min, p_max, theta, "VACUUM_ENTRY_BAND")
    return SpaceLawResult(True, p_min, p_max, theta, "OK")


class DeterministicGatePipeline:
    """Pure zero-IO pre-gate evaluator outputting TechnicalGateSnapshot + DeterministicGateVerdict."""

    def __init__(self, config: SignalEngineConfig | None = None) -> None:
        self.detector = UnifiedStructureDetector(config)
        self.tail_risk = HistoricalSimulationRisk()

    def evaluate(
        self,
        symbol: str,
        df: pd.DataFrame,
        *,
        name: Optional[str] = None,
        macro_lamp: str = "GREEN",
        market_regime: str = "NORMAL",
        adv20_yi: Optional[float] = None,
        days_listed: Optional[int] = None,
        is_st: bool = False,
        min_adv20_yi: float = 0.50,
    ) -> Tuple[TechnicalGateSnapshot, DeterministicGateVerdict]:
        if df is None or len(df) < 6:
            snap = TechnicalGateSnapshot(close=0.0, indicators={}, engines={"pipeline": {"status": "INSUFFICIENT_DATA"}})
            verdict = DeterministicGateVerdict(final_action="FORCE_WAIT", buy_blockers=("INSUFFICIENT_DATA",))
            return snap, verdict

        ind = compute_fast_indicators(df)
        struct: StructuralContext = self.detector.detect(df)
        rets = df["close"].pct_change()
        tail = self.tail_risk.evaluate(rets)

        buy_blockers: List[str] = []
        sell_triggers: List[str] = []
        veto_chain: List[str] = []

        # L0: Macro, Regime & Tail-Risk Gate
        if macro_lamp == "RED" or market_regime in ("FROZEN", "UNKNOWN"):
            buy_blockers.append(f"MACRO_OR_REGIME_{macro_lamp}_{market_regime}")
            veto_chain.append("L0_MACRO_VETO")
        if tail.regime == "CRISIS":
            buy_blockers.append("TAIL_RISK_CRISIS")
            veto_chain.append("L0_TAIL_CRISIS")
        if market_regime == "STRESSED":
            sell_triggers.append("REGIME_STRESSED")

        # L1: Liquidity & Exact Fen Limit Gate (ADV Fail-Closed!)
        last_vol = float(df["volume"].iloc[-1])
        if last_vol <= 0:
            buy_blockers.append("SUSPENDED_ZERO_VOLUME")
        if is_st:
            buy_blockers.append("ST_EXCLUDED")
        if days_listed is not None and days_listed < 120:
            buy_blockers.append("SUB_NEW_STOCK")
        if adv20_yi is None or adv20_yi <= 0:
            buy_blockers.append("ADV20_MISSING_FAIL_CLOSED")
        elif adv20_yi < min_adv20_yi:
            buy_blockers.append("ADV20_BELOW_FLOOR")

        pre_close = float(df["close"].iloc[-2])
        lim = check_limit_status(ind["close"], pre_close, symbol, name=name, trading_days_listed=days_listed)
        if lim.is_limit_up:
            buy_blockers.append("LIMIT_UP_BLOCKED")
        if lim.is_limit_down:
            sell_triggers.append("LIMIT_DOWN_SELL_BLOCKED")

        # L2: Closed-Form Space Law Gate
        sl = evaluate_space_law(ind["close"], struct.hard_stop_s, struct.target_t, struct.atr_14)
        if not sl.passed:
            buy_blockers.append(f"GEOMETRY_{sl.reason}")
        elif self.detector.config.enforce_entry_band and sl.p_min is not None and sl.p_max is not None:
            tol = self.detector.config.entry_band_tol
            if not (sl.p_min * (1.0 - tol) <= ind["close"] <= sl.p_max * (1.0 + tol)):
                buy_blockers.append("PRICE_OUT_OF_ENTRY_BAND")

        # L3: Structure & Action Synthesis
        score = 0.0
        if ind["ma_bull"]:
            score += 20.0
        if ind["macd_hist"] > 0:
            score += 15.0
        if any(e in struct.events for e in ("SPRING", "SOS", "LPS_PULLBACK")):
            score += 20.0
        if struct.phase == "MARKDOWN":
            sell_triggers.append("STRUCTURE_MARKDOWN")

        if "L0_MACRO_VETO" in veto_chain:
            final_action = "FORCE_WAIT"
        elif sell_triggers and not lim.is_limit_down:
            final_action = "SELL"
        elif not buy_blockers and score >= 35.0 and len(struct.events) > 0:
            final_action = "BUY"
        else:
            final_action = "HOLD"

        rule = get_board_rule(symbol, name=name)
        snap = TechnicalGateSnapshot(
            close=ind["close"],
            indicators=ind,
            engines={
                "structure": {
                    "phase": struct.phase,
                    "events": list(struct.events),
                    "creek_t": struct.creek_t,
                    "ice_l": struct.ice_l,
                    "hard_stop_s": struct.hard_stop_s,
                    "is_valid_tr": struct.is_valid_tr,
                },
                "geometry": {
                    "passed": sl.passed,
                    "p_min": sl.p_min,
                    "p_max": sl.p_max,
                    "theta_limit": round(sl.theta_limit, 4),
                    "reason": sl.reason,
                },
                "tail_risk": {
                    "regime": tail.regime,
                    "var_95": round(tail.var_95, 4),
                    "cvar_95": round(tail.cvar_95, 4),
                    "ann_vol": round(tail.ann_volatility, 4),
                },
                "board": {"type": rule.board.value, "limit_pct": rule.limit_pct},
            },
        )
        verdict = DeterministicGateVerdict(
            final_action=final_action,
            score=score,
            buy_blockers=tuple(buy_blockers),
            sell_triggers=tuple(sell_triggers),
            veto_chain=tuple(veto_chain),
            stop_loss_anchor=struct.hard_stop_s if struct.hard_stop_s > 0 else None,
            suggested_shares=0,
        )
        return snap, verdict
