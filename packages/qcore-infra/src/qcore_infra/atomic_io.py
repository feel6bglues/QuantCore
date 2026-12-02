"""Crash-safe atomic file I/O with fsync (file + POSIX parent dir) and locked JSON updates."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any
from collections.abc import Callable
import uuid

from .locks import process_thread_lock


def _fsync_parent_dir(parent: Path) -> None:
    if os.name != "posix":
        return
    try:
        dir_fd = os.open(str(parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_bytes(dest: Path | str, data: bytes) -> Path:
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_p.parent / f".{dest_p.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest_p)
        _fsync_parent_dir(dest_p.parent)
        return dest_p
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(dest: Path | str, payload: Any, *, indent: int = 2) -> Path:
    raw = json.dumps(payload, ensure_ascii=False, indent=indent, allow_nan=False).encode("utf-8")
    return atomic_write_bytes(dest, raw)


def read_json_locked(dest: Path | str, default: Any = None) -> Any:
    dest_p = Path(dest)
    lock_p = dest_p.parent / f".{dest_p.name}.lock"
    with process_thread_lock(lock_p, shared=True):
        if not dest_p.exists():
            return default
        return json.loads(dest_p.read_text(encoding="utf-8"))


def update_json_atomic(
    dest: Path | str,
    updater: Callable[[Any], Any],
    *,
    default_factory: Callable[[], Any] | None = None,
    indent: int = 2,
) -> Any:
    """Atomic Read-Modify-Write under exclusive cross-process + thread lock."""
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    lock_p = dest_p.parent / f".{dest_p.name}.lock"
    with process_thread_lock(lock_p, shared=False):
        if dest_p.exists():
            current = json.loads(dest_p.read_text(encoding="utf-8"))
        else:
            current = default_factory() if default_factory is not None else {}
        updated = updater(current)
        atomic_write_json(dest_p, updated, indent=indent)
        return updated
