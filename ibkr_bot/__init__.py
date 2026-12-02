"""Independent IBKR algorithmic trading application (Paper & Read-Only by default).

Uses lazy attribute exports so lightweight stdlib services (screen_auth, telegram)
do not eagerly import numpy or pandas.
"""

from __future__ import annotations

__all__ = ["Config", "OrderLedger", "ReadinessGate"]


def __getattr__(name: str):
    if name == "Config":
        from .config import Config

        return Config
    if name == "OrderLedger":
        from .ledger import OrderLedger

        return OrderLedger
    if name == "ReadinessGate":
        from .readiness import ReadinessGate

        return ReadinessGate
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
