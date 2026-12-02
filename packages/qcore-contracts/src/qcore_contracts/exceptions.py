"""Zero-IO domain exception hierarchy for QuantCore."""

from __future__ import annotations


class QCoreError(Exception):
    """Base exception for all QuantCore packages."""


class DataContractError(QCoreError, ValueError):
    """Raised when incoming market/financial data violates frozen schema contracts."""


class DataStorageError(QCoreError, OSError):
    """Raised on lake storage read/write/security failures."""


class GbbqBaselineMissingError(QCoreError, FileNotFoundError):
    """Raised when GBBQ corporate-action baseline is missing or empty (Fail-Closed)."""


class InvalidOrderRuleError(QCoreError, ValueError):
    """Raised when an order violates A-share board lot or price-limit rules."""


class KillSwitchError(QCoreError, RuntimeError):
    """Raised when execution is blocked by an active persistent KillSwitch."""
