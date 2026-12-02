"""Safe error-handling decorator enforcing immutable defaults or explicit factories."""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable, Optional, Tuple, Type

from qcore_contracts.logging_utils import get_logger

_IMMUTABLE_TYPES = (type(None), bool, int, float, str, bytes, tuple, frozenset)
_logger = get_logger("qcore_infra.error_handling")


def handle_errors(
    *exceptions: Type[BaseException],
    default_return: Any = None,
    default_factory: Optional[Callable[[], Any]] = None,
    log_level: int = logging.ERROR,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Catch declared exceptions and return a fresh default (forbids mutable default_return)."""
    if default_factory is None and not isinstance(default_return, _IMMUTABLE_TYPES):
        raise TypeError(
            f"Mutable default_return of type {type(default_return).__name__} is forbidden; "
            "pass default_factory=... instead."
        )
    caught: Tuple[Type[BaseException], ...] = exceptions or (RuntimeError,)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return func(*args, **kwargs)
            except caught as exc:
                _logger.log(log_level, "%s failed: %s", func.__qualname__, exc)
                return default_factory() if default_factory is not None else default_return

        return wrapper

    return decorator
