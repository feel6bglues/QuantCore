"""Zero-IO true-immutable (`frozen=True, slots=True` + MappingProxyType) cross-package contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import datetime
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any


_ACTION_MAP = {
    "EXECUTE_BUY": "BUY",
    "EXECUTE_SELL": "SELL",
    "ADD": "BUY",
    "FORCE_WAIT": "HOLD",
    "FORCE_EXIT": "SELL",
    "CIRCUIT_BREAK": "HOLD",
    "STAY_CURRENT_STATE": "HOLD",
}


def _freeze_value(val: Any) -> Any:
    """Recursively freeze mutable dict/list containers into MappingProxyType/tuple."""
    if isinstance(val, MappingProxyType):
        return val
    if isinstance(val, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in val.items()})
    if isinstance(val, list):
        return tuple(_freeze_value(x) for x in val)
    if isinstance(val, tuple):
        return tuple(_freeze_value(x) for x in val)
    return val


def _unfreeze_value(val: Any) -> Any:
    """Convert MappingProxyType cleanly into plain Python structures for serialization."""
    if isinstance(val, Mapping):
        return {k: _unfreeze_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_unfreeze_value(x) for x in val]
    return val


def _canonicalize_value(val: Any) -> Any:
    """Normalize values for deterministic JSON + SHA-256 (rejects NaN/Inf, normalizes -0.0)."""
    if isinstance(val, GateEvidencePacket):
        return _canonicalize_value({
            "adjust_mode": val.adjust_mode,
            "as_of_date": val.as_of_date,
            "deterministic_gate_verdict": val.deterministic_gate_verdict,
            "financial_and_factor_pit": val.financial_and_factor_pit,
            "freshness_sla": val.freshness_sla,
            "missing_fields": val.missing_fields,
            "schema_version": val.schema_version,
            "symbol": val.symbol,
            "technical_pre_gate": val.technical_pre_gate,
            "timeframe": val.timeframe,
        })
    if isinstance(val, TechnicalGateSnapshot):
        return _canonicalize_value({"close": val.close, "engines": val.engines, "indicators": val.indicators})
    if isinstance(val, DeterministicGateVerdict):
        return _canonicalize_value({
            "buy_blockers": val.buy_blockers,
            "final_action": val.final_action,
            "score": val.score,
            "sell_triggers": val.sell_triggers,
            "stop_loss_anchor": val.stop_loss_anchor,
            "suggested_shares": val.suggested_shares,
            "veto_chain": val.veto_chain,
        })
    if isinstance(val, FundamentalFactorSnapshot):
        return _canonicalize_value({
            "announce_date": val.announce_date,
            "announce_staleness_days": val.announce_staleness_days,
            "cf_to_np_status": val.cf_to_np_status,
            "cross_sectional_factors": val.cross_sectional_factors,
            "event_risks": val.event_risks,
            "forensics": val.forensics,
            "fundamentals": val.fundamentals,
            "has_restatement_flag": val.has_restatement_flag,
            "industry_rs60": val.industry_rs60,
            "is_pit_verified": val.is_pit_verified,
            "report_period": val.report_period,
            "report_type": val.report_type,
            "sw_l1_code": val.sw_l1_code,
            "sw_l1_name": val.sw_l1_name,
            "valuations": val.valuations,
        })
    if isinstance(val, bool) or val is None or isinstance(val, str):
        return val
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float forbidden in frozen contract: {val!r}")
        return 0.0 if val == 0.0 else float(val)
    if isinstance(val, (datetime.datetime, datetime.date)):
        return val.isoformat()
    if isinstance(val, Mapping):
        return {str(k): _canonicalize_value(v) for k, v in sorted(val.items(), key=lambda x: str(x[0]))}
    if isinstance(val, (list, tuple)):
        return [_canonicalize_value(x) for x in val]
    if hasattr(val, "item") and callable(val.item):
        return _canonicalize_value(val.item())
    return str(val)


@dataclass(frozen=True, slots=True)
class TradingSignal:
    action: str
    reason: str = ""
    confidence: float = 0.0
    source: str = ""
    shares: int = 0
    symbol: str = ""
    price: float = 0.0
    timestamp: datetime.datetime | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze_value(self.metadata))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TradingSignal:
        raw_action = str(data.get("action", "HOLD"))
        action = _ACTION_MAP.get(raw_action, raw_action)
        ts = data.get("timestamp")
        parsed_ts: datetime.datetime | None = None
        if isinstance(ts, datetime.datetime):
            parsed_ts = ts
        elif isinstance(ts, str) and ts:
            parsed_ts = datetime.datetime.fromisoformat(ts)
        return cls(
            action=action,
            reason=str(data.get("reason", "")),
            confidence=float(data.get("confidence", 0.0)),
            source=str(data.get("source", "")),
            shares=int(data.get("shares", 0)),
            symbol=str(data.get("symbol", "")),
            price=float(data.get("price", 0.0)),
            timestamp=parsed_ts,
            metadata=dict(data.get("metadata") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        ts = self.timestamp.isoformat() if isinstance(self.timestamp, datetime.datetime) else None
        return {
            "action": self.action,
            "reason": self.reason,
            "confidence": self.confidence,
            "source": self.source,
            "shares": self.shares,
            "symbol": self.symbol,
            "price": self.price,
            "timestamp": ts,
            "metadata": _unfreeze_value(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class CandidateSignal:
    source: str
    action: str
    confidence: float
    direction: int
    strength: float
    price_target: float | None = None
    stop_loss: float | None = None
    timestamp: datetime.datetime | None = None
    shares: int = 0
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze_value(self.metadata))


@dataclass(frozen=True, slots=True)
class TechnicalGateSnapshot:
    close: float
    indicators: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    engines: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "indicators", _freeze_value(self.indicators))
        object.__setattr__(self, "engines", _freeze_value(self.engines))


@dataclass(frozen=True, slots=True)
class FundamentalFactorSnapshot:
    """PIT-aligned financial, forensics, industry, and event-risk snapshot."""

    report_period: str = ""
    report_type: str = ""  # Q1 | H1 | Q3 | FY
    announce_date: str = ""
    announce_staleness_days: int | None = None
    is_pit_verified: bool = False
    has_restatement_flag: bool = False
    sw_l1_code: str = ""
    sw_l1_name: str = ""
    industry_rs60: float | None = None
    cf_to_np_status: str = "DATA_UNAVAILABLE"  # NORMAL | NEGATIVE_DENOMINATOR | DATA_UNAVAILABLE
    fundamentals: Mapping[str, float | None] = field(default_factory=lambda: MappingProxyType({}))
    valuations: Mapping[str, float | None] = field(default_factory=lambda: MappingProxyType({}))
    forensics: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    cross_sectional_factors: Mapping[str, float | None] = field(default_factory=lambda: MappingProxyType({}))
    event_risks: Mapping[str, float | None] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "fundamentals", _freeze_value(self.fundamentals))
        object.__setattr__(self, "valuations", _freeze_value(self.valuations))
        object.__setattr__(self, "forensics", _freeze_value(self.forensics))
        object.__setattr__(self, "cross_sectional_factors", _freeze_value(self.cross_sectional_factors))
        object.__setattr__(self, "event_risks", _freeze_value(self.event_risks))


@dataclass(frozen=True, slots=True)
class DeterministicGateVerdict:
    final_action: str  # BUY | SELL | HOLD | FORCE_WAIT
    score: float = 0.0
    buy_blockers: tuple[str, ...] = ()
    sell_triggers: tuple[str, ...] = ()
    veto_chain: tuple[str, ...] = ()
    stop_loss_anchor: float | None = None
    suggested_shares: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "buy_blockers", tuple(self.buy_blockers))
        object.__setattr__(self, "sell_triggers", tuple(self.sell_triggers))
        object.__setattr__(self, "veto_chain", tuple(self.veto_chain))


@dataclass(frozen=True, slots=True)
class GateEvidencePacket:
    symbol: str
    as_of_date: str
    technical_pre_gate: TechnicalGateSnapshot
    deterministic_gate_verdict: DeterministicGateVerdict
    financial_and_factor_pit: FundamentalFactorSnapshot
    schema_version: str = "2.1.0"
    timeframe: str = "daily+5m"
    freshness_sla: str = "GREEN"
    adjust_mode: str = "qfq"
    missing_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "missing_fields", tuple(self.missing_fields))

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize_value(self)

    def compute_sha256(self) -> str:
        canonical = self.to_canonical_dict()
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        canonical = self.to_canonical_dict()
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        canonical["evidence_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return canonical


@dataclass(frozen=True, slots=True)
class BatchFetchResult:
    data: Mapping[str, Any]
    failed_symbols: tuple[str, ...] = ()
    partial_batches: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", _freeze_value(self.data))
        object.__setattr__(self, "failed_symbols", tuple(self.failed_symbols))
