"""Evidence-SHA256 Cache (path-traversal hardened & symmetrically locked),
Read-Only Pull Tool Harness (3 Tools), and Push Report Pipeline."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Protocol
from collections.abc import Callable

from qcore_contracts import DataStorageError, GateEvidencePacket, to_canonical_symbol
from qcore_infra import atomic_write_json, process_thread_lock

from .hallucination_guard import HallucinationGuard, LintResult

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class EvidenceCache:
    """Atomic JSON cache keyed by `(symbol, as_of_date, prompt_version, evidence_sha256)`."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_token(label: str, token: str) -> str:
        if not token or not _SAFE_TOKEN_RE.match(token) or ".." in token or "/" in token or "\\" in token:
            raise DataStorageError(f"Unsafe cache key component '{label}': {token!r}")
        return token

    def _key_path(self, symbol: str, as_of_date: str, prompt_version: str, evidence_sha256: str) -> Path:
        safe_sym = to_canonical_symbol(symbol).replace(".", "_")
        safe_date = self._validate_token("as_of_date", as_of_date)
        safe_ver = self._validate_token("prompt_version", prompt_version)
        safe_sha = self._validate_token("evidence_sha256", evidence_sha256)[:32]
        candidate = (self.cache_dir / f"{safe_sym}_{safe_date}_{safe_ver}_{safe_sha}.json").resolve()
        if not candidate.is_relative_to(self.cache_dir):
            raise DataStorageError(f"Cache path traversal blocked: {candidate}")
        return candidate

    def get(
        self, symbol: str, as_of_date: str, prompt_version: str, evidence_sha256: str
    ) -> dict[str, Any] | None:
        path = self._key_path(symbol, as_of_date, prompt_version, evidence_sha256)
        lock_p = path.parent / f".{path.name}.lock"
        with process_thread_lock(lock_p, shared=True):
            if not path.exists():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return None
            if not isinstance(data, dict) or data.get("evidence_sha256") != evidence_sha256:
                return None
            return data

    def put(
        self,
        symbol: str,
        as_of_date: str,
        prompt_version: str,
        evidence_sha256: str,
        payload: dict[str, Any],
    ) -> Path:
        path = self._key_path(symbol, as_of_date, prompt_version, evidence_sha256)
        lock_p = path.parent / f".{path.name}.lock"
        record = dict(payload)
        record["evidence_sha256"] = evidence_sha256
        with process_thread_lock(lock_p, shared=False):
            atomic_write_json(path, record)
        return path


@dataclass(frozen=True, slots=True)
class ToolResponse:
    tool_name: str
    symbol: str
    as_of_date: str
    evidence_sha256: str
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.payload, MappingProxyType):
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


class _PacketProvider(Protocol):
    def get_evidence_packet(self, symbol: str, as_of_date: str) -> GateEvidencePacket: ...


class ReadOnlyToolHarness:
    """Pull/Tool mode: exposes 3 strictly read-only, schema-validated tools with `evidence_sha256`."""

    def __init__(self, provider: _PacketProvider) -> None:
        self._provider = provider

    def qcore_get_price_pit(self, symbol: str, as_of_date: str) -> ToolResponse:
        canon = to_canonical_symbol(symbol)
        pkt = self._provider.get_evidence_packet(canon, as_of_date)
        return ToolResponse(
            tool_name="qcore_get_price_pit",
            symbol=canon,
            as_of_date=as_of_date,
            evidence_sha256=pkt.compute_sha256(),
            payload={
                "close": pkt.technical_pre_gate.close,
                "indicators": dict(pkt.technical_pre_gate.indicators),
                "adjust_mode": pkt.adjust_mode,
                "freshness_sla": pkt.freshness_sla,
            },
        )

    def qcore_run_pre_gate(self, symbol: str, as_of_date: str) -> ToolResponse:
        canon = to_canonical_symbol(symbol)
        pkt = self._provider.get_evidence_packet(canon, as_of_date)
        v = pkt.deterministic_gate_verdict
        return ToolResponse(
            tool_name="qcore_run_pre_gate",
            symbol=canon,
            as_of_date=as_of_date,
            evidence_sha256=pkt.compute_sha256(),
            payload={
                "final_action": v.final_action,
                "score": v.score,
                "buy_blockers": list(v.buy_blockers),
                "sell_triggers": list(v.sell_triggers),
                "veto_chain": list(v.veto_chain),
                "stop_loss_anchor": v.stop_loss_anchor,
            },
        )

    def qcore_get_factor_profile(self, symbol: str, as_of_date: str) -> ToolResponse:
        canon = to_canonical_symbol(symbol)
        pkt = self._provider.get_evidence_packet(canon, as_of_date)
        f = pkt.financial_and_factor_pit
        return ToolResponse(
            tool_name="qcore_get_factor_profile",
            symbol=canon,
            as_of_date=as_of_date,
            evidence_sha256=pkt.compute_sha256(),
            payload={
                "report_period": f.report_period,
                "announce_date": f.announce_date,
                "is_pit_verified": f.is_pit_verified,
                "valuations": dict(f.valuations),
                "cross_sectional_factors": dict(f.cross_sectional_factors),
                "missing_fields": list(pkt.missing_fields),
            },
        )


@dataclass(frozen=True, slots=True)
class MultimodalReportOutput:
    symbol: str
    as_of_date: str
    status: str  # "PASSED" | "LINT_BLOCKED"
    recommended_action: str
    report_text: str
    evidence_sha256: str
    from_cache: bool
    lint_result: LintResult


class MultimodalReportPipeline:
    """Push-mode EOD report generator with EvidenceCache and mandatory HallucinationGuard."""

    def __init__(
        self,
        llm_fn: Callable[[GateEvidencePacket], tuple[str, str]],
        cache: EvidenceCache | None = None,
        guard: HallucinationGuard | None = None,
        prompt_version: str = "v2",
    ) -> None:
        self._llm_fn = llm_fn
        self._cache = cache
        self._guard = guard or HallucinationGuard()
        self._prompt_version = prompt_version

    def generate_one(self, packet: GateEvidencePacket) -> MultimodalReportOutput:
        sha = packet.compute_sha256()
        if self._cache is not None:
            cached = self._cache.get(packet.symbol, packet.as_of_date, self._prompt_version, sha)
            if cached is not None:
                lint = self._guard.audit(packet, cached["report_text"], cached["recommended_action"])
                return MultimodalReportOutput(
                    symbol=packet.symbol,
                    as_of_date=packet.as_of_date,
                    status=lint.status,
                    recommended_action=cached["recommended_action"],
                    report_text=cached["report_text"],
                    evidence_sha256=sha,
                    from_cache=True,
                    lint_result=lint,
                )

        rec_action, report_text = self._llm_fn(packet)
        lint = self._guard.audit(packet, report_text, rec_action)
        if lint.passed and self._cache is not None:
            self._cache.put(
                packet.symbol,
                packet.as_of_date,
                self._prompt_version,
                sha,
                {"recommended_action": rec_action, "report_text": report_text},
            )
        return MultimodalReportOutput(
            symbol=packet.symbol,
            as_of_date=packet.as_of_date,
            status=lint.status,
            recommended_action=rec_action,
            report_text=report_text,
            evidence_sha256=sha,
            from_cache=False,
            lint_result=lint,
        )
