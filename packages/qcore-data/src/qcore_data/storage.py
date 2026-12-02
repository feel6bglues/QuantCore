"""Crash-safe, path-traversal-guarded Parquet lake storage manager."""

from __future__ import annotations

import os
from pathlib import Path
import threading
from typing import Optional
import uuid

import pandas as pd

from qcore_contracts.exceptions import DataStorageError
from qcore_contracts.symbol import to_canonical_symbol
from qcore_infra.error_handling import handle_errors
from qcore_infra.locks import process_thread_lock


class LakeStorageManager:
    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.daily_dir = self.data_dir / "lake" / "quotes" / "daily"
        self.daily_dir.mkdir(parents=True, exist_ok=True)

    def _assert_within_data_dir(self, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.data_dir):
            raise DataStorageError(f"Path traversal blocked: {path} outside {self.data_dir}")
        return resolved

    def daily_path(self, symbol: str) -> Path:
        canon = to_canonical_symbol(symbol)
        return self._assert_within_data_dir(self.daily_dir / f"{canon}.parquet")

    def write_daily(self, symbol: str, df: pd.DataFrame) -> Path:
        if df is None or df.empty:
            raise DataStorageError(f"Refusing to write empty DataFrame for {symbol}")
        target = self.daily_path(symbol)
        lock_file = target.parent / f".{target.name}.lock"
        tmp = target.parent / f".{target.name}.{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:8]}.tmp"
        with process_thread_lock(lock_file, shared=False):
            try:
                df.to_parquet(tmp, index=False)
                with open(tmp, "rb") as fh:
                    os.fsync(fh.fileno())
                os.replace(tmp, target)
            except Exception:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                raise
        return target

    def read_daily(self, symbol: str) -> pd.DataFrame:
        target = self._assert_within_data_dir(self.daily_path(symbol))
        lock_file = target.parent / f".{target.name}.lock"
        with process_thread_lock(lock_file, shared=True):
            if not target.exists():
                return pd.DataFrame()
            try:
                return pd.read_parquet(target)
            except Exception as exc:
                raise DataStorageError(f"Failed reading Parquet {target}: {exc}") from exc

    def delete_file(self, file_path: Path | str) -> bool:
        target = self._assert_within_data_dir(Path(file_path))
        if target.suffix == ".lock":
            raise DataStorageError(f"Deleting lock file is forbidden: {target}")
        if not target.exists():
            return False
        lock_file = target.parent / f".{target.name}.lock"
        # Acquire lock and NEVER unlink the lock file itself (preserves POSIX inode locks)
        with process_thread_lock(lock_file, shared=False):
            if target.exists():
                target.unlink()
                return True
            return False
