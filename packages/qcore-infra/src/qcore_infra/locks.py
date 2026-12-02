"""Cross-process + re-entrant thread-safe file locks (POSIX flock + Windows msvcrt fallback)."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
from typing import Dict, Iterator, Tuple
import weakref

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
    import msvcrt  # type: ignore[import-not-found]

_REGISTRY_GUARD = threading.Lock()
_THREAD_LOCKS: "weakref.WeakValueDictionary[str, threading.RLock]" = weakref.WeakValueDictionary()
_TLS = threading.local()


def _get_thread_lock(key: str) -> threading.RLock:
    with _REGISTRY_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _tls_held() -> Dict[str, list]:
    held = getattr(_TLS, "held", None)
    if held is None:
        held = {}
        _TLS.held = held
    return held


def _acquire_os_lock(fd: int, shared: bool) -> None:
    if fcntl is not None:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, mode)
    else:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)


def _release_os_lock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def process_thread_lock(lock_path: Path | str, shared: bool = False) -> Iterator[None]:
    """Acquire both intra-process RLock and cross-process OS lock without self-deadlock on re-entry.

    Never unlinks the .lock file so POSIX inode lock semantics remain intact.
    """
    lp = Path(lock_path).resolve()
    lp.parent.mkdir(parents=True, exist_ok=True)
    key = str(lp)
    tlock = _get_thread_lock(key)

    with tlock:
        held = _tls_held()
        entry = held.get(key)
        if entry is not None:
            fh, refcount, held_shared = entry
            if held_shared and not shared:
                raise RuntimeError(f"Cannot upgrade shared lock to exclusive lock on same thread: {lp}")
            entry[1] = refcount + 1
            try:
                yield
            finally:
                entry[1] -= 1
            return

        fh = open(lp, "a+", encoding="utf-8")
        try:
            _acquire_os_lock(fh.fileno(), shared=shared)
            held[key] = [fh, 1, shared]
            try:
                yield
            finally:
                held.pop(key, None)
                try:
                    _release_os_lock(fh.fileno())
                finally:
                    fh.close()
        except Exception:
            if key not in held:
                fh.close()
            raise
