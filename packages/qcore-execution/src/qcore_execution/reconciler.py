"""End-of-Day Broker vs Local Ledger Reconciler (auto-triggers KillSwitch on mismatch)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Tuple

from qcore_infra import PersistentKillSwitch


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    matched: bool
    cash_diff_cny: float
    position_mismatches: Tuple[str, ...]
    kill_switch_triggered: bool


class EODReconciler:
    """Reconciles local portfolio state against broker account/positions; Fail-Closed on mismatch."""

    def __init__(self, cash_tol_cny: float = 0.05) -> None:
        self.cash_tol_cny = float(cash_tol_cny)

    def reconcile(
        self,
        local_cash: float,
        local_positions: Mapping[str, int],
        broker_cash: float,
        broker_positions: Mapping[str, int],
        kill_switch: Optional[PersistentKillSwitch] = None,
    ) -> ReconciliationReport:
        cash_diff = float(abs(local_cash - broker_cash))
        mismatches: List[str] = []
        all_syms = sorted(set(local_positions.keys()) | set(broker_positions.keys()))
        for sym in all_syms:
            l_qty = int(local_positions.get(sym, 0))
            b_qty = int(broker_positions.get(sym, 0))
            if l_qty != b_qty:
                mismatches.append(f"{sym}:local={l_qty},broker={b_qty}")

        matched = (cash_diff <= self.cash_tol_cny) and (len(mismatches) == 0)
        ks_fired = False
        if not matched and kill_switch is not None:
            kill_switch.trigger(f"EOD_RECON_MISMATCH:cash_diff={cash_diff:.2f},pos={mismatches}")
            ks_fired = True

        return ReconciliationReport(
            matched=matched,
            cash_diff_cny=round(cash_diff, 4),
            position_mismatches=tuple(mismatches),
            kill_switch_triggered=ks_fired,
        )
