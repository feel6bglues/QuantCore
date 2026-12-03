"""Unified HallucinationGuard + ReportSemanticLinter (Sprint 1 P0-4 Hardened).

Hardened defenses:
- Includes `pit.forensics` and `technical_pre_gate.engines` in ground-truth extraction.
- Supports Chinese financial metric aliases (`市盈率`, `市净率`, `净资产收益率`, `收盘价`, `营收`, etc.)
  and unit normalization (`%` -> /100, `万元` -> *1e4, `亿元` -> *1e8, `倍` stripped).
- Parses arbitrary-column Markdown tables (2, 3, 4+ columns).
- Strict action allowlist (`BUY`, `HOLD`, `SELL`, `FORCE_WAIT`) + Chinese implicit bullish
  phrasing detector blocked whenever `gate != BUY` or `buy_blockers` is non-empty.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import math
import re
from typing import Any
from collections.abc import Mapping

from qcore_contracts import GateEvidencePacket


_ALLOWED_ACTIONS = {"BUY", "HOLD", "SELL", "FORCE_WAIT"}
_BUY_ACTIONS = {"BUY", "ALIGN_BUY", "STRONG_BUY", "EXECUTE_BUY", "ADD"}
_NON_BUY_GATE_ACTIONS = {"HOLD", "FORCE_WAIT", "SELL", "FORCE_EXIT", "CIRCUIT_BREAK"}

_IMPLICIT_BULLISH_PATTERNS = (
    re.compile(r"建议\s*(?:逢低)?(?:布局|买入|建仓|加仓|低吸|抄底|介入)"),
    re.compile(r"(?:左侧|分批|逢低)\s*(?:建仓|低吸|买入|加仓|布局)"),
    re.compile(r"(?:强烈推荐|积极看多|果断买入|重仓介入)"),
)

_METRIC_ALIASES: dict[str, str] = {
    "市盈率": "pe_ttm",
    "动态市盈率": "pe_ttm",
    "市盈率(ttm)": "pe_ttm",
    "pe": "pe_ttm",
    "pe_ttm": "pe_ttm",
    "市净率": "pb_mrq",
    "pb": "pb_mrq",
    "pb_mrq": "pb_mrq",
    "净资产收益率": "roe_ttm",
    "roe": "roe_ttm",
    "roe_ttm": "roe_ttm",
    "收盘价": "close",
    "现价": "close",
    "close": "close",
    "营收": "revenue",
    "营业收入": "revenue",
    "revenue": "revenue",
    "z_cnmm": "z_cnmm",
    "财务排雷分": "z_cnmm",
    "毛利率": "gross_margin",
    "销售毛利率": "gross_margin",
    "净利率": "net_margin",
    "净利润": "net_profit",
    "资产负债率": "debt_ratio",
    "股息率": "dividend_yield",
    "换手率": "turnover_rate",
    "总市值": "market_cap",
    "atr14": "atr14",
    "atr_14": "atr_14",
    "rsi14": "rsi14",
    "rsi_14": "rsi_14",
    "vr10": "vr10",
    "vr_10": "vr_10",
}

_INLINE_ASCII_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]{1,32})\s*([:=：]|为|约为|高达)?\s*([-+]?\d+(?:\.\d+)?)\s*(%|亿元|万元|亿|万|倍)?"
)
_INLINE_CN_RE = re.compile(
    r"(市盈率(?:\(TTM\))?|动态市盈率|市净率|净资产收益率|收盘价|营业收入|营收|财务排雷分|销售毛利率|毛利率|净利率|净利润|资产负债率|股息率|换手率|总市值)\s*(?:[:=：]|为|约为|高达|约)?\s*([-+]?\d+(?:\.\d+)?)\s*(%|亿元|万元|亿|万|倍)?"
)
_NUM_UNIT_RE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*(%|亿元|万元|亿|万|倍)?")
_TABLE_VAL_RE = re.compile(r"^(?:约\s*)?([-+]?\d+(?:\.\d+)?)\s*(%|亿元|万元|亿|万|倍|元)?$")
_TICKER_OR_DATE_RE = re.compile(r"^(?:\d{6}\.(?:SH|SZ|BJ)|\d{4}[-/]\d{2}[-/]\d{2}|\d{4}Q[1-4])$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class LintResult:
    passed: bool
    status: str  # "PASSED" | "LINT_BLOCKED"
    evidence_sha256: str
    violations: tuple[str, ...] = ()


def _normalize_key(raw_key: str) -> str:
    cleaned = re.sub(r"[\s*`]+", "", raw_key).lower()
    # Match alias prefix if label contains parentheses like "市盈率(PE_TTM)"
    if cleaned in _METRIC_ALIASES:
        return _METRIC_ALIASES[cleaned]
    for alias, canon in _METRIC_ALIASES.items():
        if alias in cleaned and len(alias) >= 2:
            return canon
    return cleaned


def _scale_value(val: float, unit: str | None, expected: float | None = None) -> float:
    if not unit:
        return val
    if unit == "%":
        # If ground truth is stored as ratio (e.g. 0.28), convert 28% -> 0.28
        if expected is not None and abs(expected) <= 2.0 and abs(val) > 2.0:
            return val / 100.0
        return val / 100.0
    if unit in ("亿元", "亿"):
        return val * 1e8
    if unit in ("万元", "万"):
        return val * 1e4
    return val  # "倍"


def _flatten_packet_numbers(packet: GateEvidencePacket) -> dict[str, float]:
    """Extract canonical numeric ground-truth dictionary including forensics & engines."""
    truth: dict[str, float] = {}
    truth["close"] = float(packet.technical_pre_gate.close)
    truth["score"] = float(packet.deterministic_gate_verdict.score)
    if packet.deterministic_gate_verdict.stop_loss_anchor is not None:
        truth["stop_loss_anchor"] = float(packet.deterministic_gate_verdict.stop_loss_anchor)

    for k, v in packet.technical_pre_gate.indicators.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            truth[str(k).lower()] = float(v)

    for eng_name, eng_map in packet.technical_pre_gate.engines.items():
        if isinstance(eng_map, Mapping):
            for k, v in eng_map.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    truth[str(k).lower()] = float(v)
                    truth[f"{str(eng_name).lower()}.{str(k).lower()}"] = float(v)

    pit = packet.financial_and_factor_pit
    for mapping in (
        pit.fundamentals,
        pit.valuations,
        pit.forensics,
        pit.cross_sectional_factors,
        pit.event_risks,
    ):
        for k, v in mapping.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                truth[str(k).lower()] = float(v)
    return truth


def _extract_claims(report_text: str) -> list[tuple[str, float, str | None, str, bool]]:
    """Parse numeric claims as `(key, val, unit, loc, explicit_claim)`."""
    claims: list[tuple[str, float, str | None, str, bool]] = []

    # 1. Arbitrary-column Markdown tables: scan adjacent (label_cell, value_cell) pairs on every row
    for line in report_text.splitlines():
        s = line.strip()
        if not (s.startswith("|") and s.endswith("|")):
            continue
        cells = [c.strip().strip("*` ") for c in s.strip("|").split("|")]
        if not cells or all(set(c) <= {"-", ":", " "} for c in cells):
            continue
        for i in range(len(cells) - 1):
            label = cells[i]
            val_cell = cells[i + 1]
            if not label or _NUM_UNIT_RE.fullmatch(label) or _TICKER_OR_DATE_RE.fullmatch(val_cell):
                continue
            m = _TABLE_VAL_RE.fullmatch(val_cell)
            if m:
                unit = None if m.group(2) == "元" else m.group(2)
                try:
                    claims.append((_normalize_key(label), float(m.group(1)), unit, "table", True))
                except ValueError:
                    pass

    # 2. Inline ASCII KV pairs (unknown keys require explicit separator or known alias)
    for m in _INLINE_ASCII_RE.finditer(report_text):
        raw_token = m.group(1)
        sep = m.group(2)
        key_raw = _normalize_key(raw_token)
        explicit = bool(sep) or (raw_token.lower() in _METRIC_ALIASES)
        try:
            claims.append((key_raw, float(m.group(3)), m.group(4), "text", explicit))
        except ValueError:
            pass

    # 3. Inline Chinese financial expressions (always explicit financial metric terms)
    for m in _INLINE_CN_RE.finditer(report_text):
        key_raw = _normalize_key(m.group(1))
        try:
            claims.append((key_raw, float(m.group(2)), m.group(3), "text", True))
        except ValueError:
            pass

    return claims


def _extract_reported_numbers(report_text: str) -> list[tuple[str, float, str | None, str]]:
    """Parse numeric claims from arbitrary-column Markdown tables, ASCII KV, and Chinese prose."""
    return [(k, v, u, loc) for k, v, u, loc, _ in _extract_claims(report_text)]


class HallucinationGuard:
    """Zero-tolerance semantic and numerical auditor for AI-generated reports."""

    def __init__(self, rel_tol: float = 1e-3, abs_tol: float = 1e-2, strict_unknown_metrics: bool = True) -> None:
        self.rel_tol = float(rel_tol)
        self.abs_tol = float(abs_tol)
        self.strict_unknown_metrics = bool(strict_unknown_metrics)

    def audit(
        self,
        packet: GateEvidencePacket,
        report_text: str,
        recommended_action: str,
        reported_metrics: Mapping[str, Any] | None = None,
    ) -> LintResult:
        violations: list[str] = []
        sha = packet.compute_sha256()

        # 1. PIT announce_date < as_of_date check
        ann = packet.financial_and_factor_pit.announce_date
        if ann:
            try:
                d_ann = datetime.date.fromisoformat(ann[:10])
                d_asof = datetime.date.fromisoformat(packet.as_of_date[:10])
                if not (d_ann < d_asof):
                    violations.append(f"PIT_DATE_VIOLATION:announce_date({d_ann})>=as_of_date({d_asof})")
            except ValueError:
                violations.append(f"PIT_DATE_INVALID_FORMAT:{ann}")

        # 2. Strict Action Allowlist & Directional Gate Enforcement
        gate_act = packet.deterministic_gate_verdict.final_action.upper()
        rec_act = recommended_action.strip().upper()
        has_blockers = len(packet.deterministic_gate_verdict.buy_blockers) > 0
        if rec_act not in _ALLOWED_ACTIONS:
            violations.append(f"ACTION_NOT_IN_ALLOWLIST:{rec_act}")
        if (gate_act in _NON_BUY_GATE_ACTIONS or has_blockers) and rec_act in _BUY_ACTIONS:
            violations.append(f"GATE_ACTION_CONFLICT:gate={gate_act}_blocks_rec={rec_act}")

        # 2b. Implicit Chinese bullish phrasing blocked when gate != BUY or buy_blockers present
        if gate_act != "BUY" or has_blockers:
            for pat in _IMPLICIT_BULLISH_PATTERNS:
                m = pat.search(report_text)
                if m:
                    violations.append(f"IMPLICIT_BULLISH_TEXT_BLOCKED:{m.group(0)}")
                    break

        # 3. Finite value & ground-truth check on structured reported_metrics
        truth = _flatten_packet_numbers(packet)
        missing_set = {_normalize_key(m) for m in packet.missing_fields}

        if reported_metrics:
            for k, v in reported_metrics.items():
                kl = _normalize_key(str(k))
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    fv = float(v)
                    if not math.isfinite(fv):
                        violations.append(f"NON_FINITE_METRIC:{kl}")
                        continue
                    if kl in missing_set:
                        violations.append(f"MISSING_FIELD_FABRICATED:{kl}={fv}")
                    elif kl in truth and not math.isclose(fv, truth[kl], rel_tol=self.rel_tol, abs_tol=self.abs_tol):
                        violations.append(f"METRIC_MISMATCH:{kl}:got={fv},expected={truth[kl]}")

        # 4. Free-text (ASCII + Chinese) & arbitrary-column Markdown table zero-tolerance audit
        for key, raw_val, unit, loc, explicit_claim in _extract_claims(report_text):
            if not math.isfinite(raw_val):
                violations.append(f"NON_FINITE_{loc.upper()}:{key}")
                continue
            if key in missing_set:
                violations.append(f"MISSING_FIELD_FABRICATED_{loc.upper()}:{key}={raw_val}")
            elif key in truth:
                expected = truth[key]
                val = _scale_value(raw_val, unit, expected=expected)
                if not math.isclose(val, expected, rel_tol=self.rel_tol, abs_tol=self.abs_tol):
                    violations.append(
                        f"NUMERIC_MISMATCH_{loc.upper()}:{key}:got={val},expected={expected}"
                    )
            elif self.strict_unknown_metrics and explicit_claim:
                violations.append(f"UNVERIFIED_METRIC_{loc.upper()}:{key}={raw_val}")

        passed = len(violations) == 0
        return LintResult(
            passed=passed,
            status="PASSED" if passed else "LINT_BLOCKED",
            evidence_sha256=sha,
            violations=tuple(violations),
        )
