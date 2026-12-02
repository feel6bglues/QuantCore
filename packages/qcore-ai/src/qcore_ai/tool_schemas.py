"""OpenAI / MCP-compatible JSON Schema exports for qcore-ai Read-Only Pull Tools."""

from __future__ import annotations

from typing import Any, Dict, List


def export_tool_json_schemas() -> List[Dict[str, Any]]:
    """Return strict JSON Schemas for the 3 read-only QuantCore Pull Tools."""
    base_props = {
        "symbol": {
            "type": "string",
            "description": "A-share stock symbol (e.g. '002216.SZ', '600519.SH', '920001.BJ').",
            "pattern": r"^[0-9]{6}(\.(SH|SZ|BJ))?$",
        },
        "as_of_date": {
            "type": "string",
            "description": "Point-in-Time evaluation date in YYYY-MM-DD format.",
            "pattern": r"^\d{4}-\d{2}-\d{2}$",
        },
    }
    return [
        {
            "name": "qcore_get_price_pit",
            "description": "Read-only PIT price & fast-track indicator snapshot with evidence_sha256.",
            "parameters": {"type": "object", "properties": base_props, "required": ["symbol", "as_of_date"], "additionalProperties": False},
        },
        {
            "name": "qcore_run_pre_gate",
            "description": "Read-only deterministic 4-stage gate verdict (BUY/HOLD/SELL/FORCE_WAIT) with blockers.",
            "parameters": {"type": "object", "properties": base_props, "required": ["symbol", "as_of_date"], "additionalProperties": False},
        },
        {
            "name": "qcore_get_factor_profile",
            "description": "Read-only PIT financial valuation, forensics (Z_CNMM), and missing_fields profile.",
            "parameters": {"type": "object", "properties": base_props, "required": ["symbol", "as_of_date"], "additionalProperties": False},
        },
    ]
