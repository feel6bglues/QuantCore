"""Persistent Fail-Closed Kill Switch (survives corrupt state files)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Dict

from qcore_contracts import KillSwitchError

from .atomic_io import atomic_write_json, read_json_locked
from .locks import process_thread_lock


class PersistentKillSwitch:
    """Disk-backed Fail-Closed kill switch.

    - Corrupt or unreadable state file -> Fail-Closed (`is_killed == True`).
    - `trigger()` and `reset()` overwrite atomically under exclusive lock WITHOUT reading
      potentially corrupt old JSON, guaranteeing emergency halt always succeeds.
    """

    def __init__(self, state_path: Path | str) -> None:
        self.state_path = Path(state_path)
        self._lock_path = self.state_path.parent / f".{self.state_path.name}.lock"

    def _state(self) -> Dict[str, Any]:
        try:
            data = read_json_locked(self.state_path, default={"killed": False, "reason": ""})
        except (json.JSONDecodeError, OSError, ValueError):
            return {"killed": True, "reason": "CORRUPT_KILL_SWITCH_STATE"}
        if not isinstance(data, dict):
            return {"killed": True, "reason": "INVALID_KILL_SWITCH_SCHEMA"}
        return data

    @property
    def is_killed(self) -> bool:
        return bool(self._state().get("killed", True))

    @property
    def reason(self) -> str:
        return str(self._state().get("reason", ""))

    def trigger(self, reason: str) -> None:
        payload = {
            "killed": True,
            "reason": str(reason),
            "triggered_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        with process_thread_lock(self._lock_path, shared=False):
            atomic_write_json(self.state_path, payload)

    def reset(self) -> None:
        payload = {
            "killed": False,
            "reason": "",
            "reset_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        with process_thread_lock(self._lock_path, shared=False):
            atomic_write_json(self.state_path, payload)

    def assert_not_killed(self) -> None:
        st = self._state()
        if bool(st.get("killed", True)):
            raise KillSwitchError(f"KillSwitch ACTIVE: {st.get('reason', 'UNKNOWN')}")
