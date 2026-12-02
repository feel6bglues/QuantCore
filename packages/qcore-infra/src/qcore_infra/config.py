"""Environment-variable-first configuration resolver (zero hardcoded dev paths)."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_data_dir(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("QCORE_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.cwd() / "data").resolve()


def resolve_tdx_path(explicit: Path | str | None = None) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_tdx = os.environ.get("QCORE_TDX_PATH")
    return Path(env_tdx).expanduser().resolve() if env_tdx else None
