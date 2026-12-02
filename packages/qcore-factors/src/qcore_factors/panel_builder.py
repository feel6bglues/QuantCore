"""PIT Panel Builder & Versioned Factor Whitelist Publisher."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, Sequence

import pandas as pd

from qcore_contracts import to_canonical_symbol
from qcore_infra import atomic_write_json

from .multiple_testing import AlphaTier, AlphaTierDecision


class PITPanelBuilder:
    """Assembles aligned `(T, N)` close/volume/industry panels from symbol DataFrames."""

    @staticmethod
    def build_field_panel(symbol_frames: Mapping[str, pd.DataFrame], field: str = "close") -> pd.DataFrame:
        series_map: Dict[str, pd.Series] = {}
        for sym, df in symbol_frames.items():
            if df is None or df.empty or field not in df.columns:
                continue
            canon = to_canonical_symbol(sym)
            s = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").set_index("date")[field]
            series_map[canon] = pd.to_numeric(s, errors="coerce")
        if not series_map:
            return pd.DataFrame()
        return pd.DataFrame(series_map).sort_index()


class FactorWhitelistPublisher:
    """Publishes versioned `factors_whitelist.json` strictly allowing PRODUCTION_WHITELIST factors."""

    def publish(self, decisions: Sequence[AlphaTierDecision], output_path: Path | str, version: str = "2.0.0") -> Dict[str, object]:
        approved = [
            {
                "factor_id": d.factor_id,
                "direction": d.direction,
                "oriented_mean_ic": round(d.oriented_mean_ic, 6),
                "dsr": round(d.dsr, 6),
                "pbo": round(d.pbo, 6),
            }
            for d in decisions
            if d.tier == AlphaTier.PRODUCTION_WHITELIST
        ]
        rejected = [d.factor_id for d in decisions if d.tier != AlphaTier.PRODUCTION_WHITELIST]
        payload: Dict[str, object] = {
            "schema_version": version,
            "published_at_utc": datetime.now(timezone.utc).isoformat(),
            "approved_count": len(approved),
            "approved_factors": approved,
            "excluded_factors": rejected,
        }
        atomic_write_json(output_path, payload)
        return payload
