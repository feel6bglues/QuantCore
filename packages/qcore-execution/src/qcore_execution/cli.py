"""Fail-Closed CLI gate runner returning explicit exit code 2 on RED SLA or KillSwitch."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from qcore_contracts import DataStorageError, KillSwitchError
from qcore_data import FreshnessValidator
from qcore_infra import PersistentKillSwitch


def run_pre_market_cli(sla_path: Path | str, kill_switch_path: Path | str) -> int:
    """Return 0 if KillSwitch unarmed and SLA is GREEN; return 2 (Fail-Closed) otherwise."""
    ks = PersistentKillSwitch(kill_switch_path)
    try:
        ks.assert_not_killed()
        FreshnessValidator.assert_sla_green(sla_path)
    except (KillSwitchError, DataStorageError):
        return 2
    return 0


def main(argv: Sequence[str]) -> int:
    if len(argv) < 3:
        return 2
    return run_pre_market_cli(argv[1], argv[2])
