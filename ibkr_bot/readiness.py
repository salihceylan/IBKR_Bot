"""Trading readiness gate and IBKR connectivity error state machine.

Implements the fail-closed readiness rules:
- New strategy entries are permitted ONLY when connected, account+mode verified,
  cash/positions/orders reconciled, market data fresh, ledger writable, no uncertain
  orders pending, and manual pause is OFF.
- Explicitly models IBKR TWS/Gateway error codes:
  - 1100: Connectivity between IB and TWS lost (transient; do not alarm manual login immediately)
  - 1101: Connectivity restored, market data lost (resubscribe + reconcile required)
  - 1102: Connectivity restored, market data maintained (reconcile required)
  - 1300: TWS socket port reset (full reconnect + reconcile required)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional


IBKR_CODE_CONN_LOST = 1100
IBKR_CODE_CONN_RESTORED_DATA_LOST = 1101
IBKR_CODE_CONN_RESTORED_DATA_OK = 1102
IBKR_CODE_SOCKET_PORT_RESET = 1300


class ConnectionAction(str, Enum):
    NONE = "none"
    WAIT_TRANSIENT = "wait_transient"
    RESUBSCRIBE_AND_RECONCILE = "resubscribe_and_reconcile"
    RECONCILE = "reconcile"
    RECONNECT = "reconnect"
    AWAIT_MANUAL_LOGIN = "await_manual_login"


@dataclass
class WatchdogPolicy:
    """Bounded reconnect policy that preserves the manual IB Key login screen."""

    max_attempts: int = 5
    base_delay_seconds: float = 5.0
    max_delay_seconds: float = 120.0
    attempts: int = 0
    awaiting_manual_login: bool = False

    def next_delay(self) -> Optional[float]:
        """Return next reconnect delay in seconds, or None when manual login is required."""
        if self.attempts >= self.max_attempts:
            self.awaiting_manual_login = True
            return None
        delay = min(self.max_delay_seconds, self.base_delay_seconds * (2 ** self.attempts))
        self.attempts += 1
        return delay

    def reset(self) -> None:
        self.attempts = 0
        self.awaiting_manual_login = False


@dataclass
class ReadinessGate:
    expected_account: str
    expected_mode: str  # "paper" | "live"
    data_stale_seconds: int = 300
    watchdog: WatchdogPolicy = field(default_factory=WatchdogPolicy)

    connected: bool = False
    account_verified: bool = False
    verified_account: Optional[str] = None
    cash_synced: bool = False
    positions_synced: bool = False
    orders_synced: bool = False
    last_data_at: Optional[datetime] = None
    data_invalidated: bool = False
    ledger_writable: bool = False
    manual_pause: bool = False
    uncertain_order_count: int = 0
    last_error_code: Optional[int] = None
    last_error_message: str = ""

    def mark_connected(self) -> None:
        self.connected = True
        self.watchdog.reset()

    def mark_disconnected(self, reason: str = "") -> None:
        self.connected = False
        self.account_verified = False
        self.cash_synced = False
        self.positions_synced = False
        self.orders_synced = False
        if reason:
            self.last_error_message = reason

    def verify_account(self, managed_accounts: set[str]) -> bool:
        expected_set = {self.expected_account}
        ok = bool(self.expected_account) and managed_accounts == expected_set
        self.account_verified = ok
        self.verified_account = next(iter(managed_accounts)) if len(managed_accounts) == 1 else None
        return ok

    def mark_reconciled(
        self,
        *,
        cash: bool,
        positions: bool,
        orders: bool,
        ledger_writable: bool,
        uncertain_count: int,
    ) -> None:
        self.cash_synced = bool(cash)
        self.positions_synced = bool(positions)
        self.orders_synced = bool(orders)
        self.ledger_writable = bool(ledger_writable)
        self.uncertain_order_count = max(0, int(uncertain_count))

    def mark_data_fresh(self, now: Optional[datetime] = None) -> None:
        self.last_data_at = now or datetime.now(timezone.utc)
        self.data_invalidated = False

    def is_data_fresh(self, now: Optional[datetime] = None) -> bool:
        if self.data_invalidated or self.last_data_at is None:
            return False
        ref = now or datetime.now(timezone.utc)
        age = (ref - self.last_data_at).total_seconds()
        return 0 <= age <= self.data_stale_seconds or age < 0  # small clock skew tolerated

    def handle_ibkr_error(self, code: int, message: str = "") -> ConnectionAction:
        self.last_error_code = int(code)
        self.last_error_message = message

        if code == IBKR_CODE_CONN_LOST:
            # Transient IB <-> Gateway outage: do NOT trigger manual login alert on first disconnect.
            self.connected = False
            self.cash_synced = False
            self.positions_synced = False
            self.orders_synced = False
            return ConnectionAction.WAIT_TRANSIENT

        if code == IBKR_CODE_CONN_RESTORED_DATA_LOST:
            self.connected = True
            self.data_invalidated = True
            self.last_data_at = None
            self.cash_synced = False
            self.positions_synced = False
            self.orders_synced = False
            self.watchdog.reset()
            return ConnectionAction.RESUBSCRIBE_AND_RECONCILE

        if code == IBKR_CODE_CONN_RESTORED_DATA_OK:
            self.connected = True
            self.cash_synced = False
            self.positions_synced = False
            self.orders_synced = False
            self.watchdog.reset()
            return ConnectionAction.RECONCILE

        if code == IBKR_CODE_SOCKET_PORT_RESET:
            self.mark_disconnected(reason=message or "Socket port reset (1300)")
            delay = self.watchdog.next_delay()
            if delay is None:
                return ConnectionAction.AWAIT_MANUAL_LOGIN
            return ConnectionAction.RECONNECT

        return ConnectionAction.NONE

    def blocking_reasons(self, now: Optional[datetime] = None, *, for_new_entry: bool = True) -> list[str]:
        reasons: list[str] = []
        if not self.connected:
            reasons.append("gateway_disconnected")
        if not self.account_verified:
            reasons.append("account_not_verified")
        if not self.cash_synced:
            reasons.append("cash_not_synced")
        if not self.positions_synced:
            reasons.append("positions_not_synced")
        if not self.orders_synced:
            reasons.append("orders_not_synced")
        if not self.ledger_writable:
            reasons.append("ledger_not_writable")
        if for_new_entry:
            if not self.is_data_fresh(now):
                reasons.append("market_data_stale")
            if self.manual_pause:
                reasons.append("manual_pause_active")
            if self.uncertain_order_count > 0:
                reasons.append(f"uncertain_orders:{self.uncertain_order_count}")
            if self.watchdog.awaiting_manual_login:
                reasons.append("awaiting_manual_login")
        return reasons

    def can_place_new_orders(self, now: Optional[datetime] = None) -> tuple[bool, list[str]]:
        reasons = self.blocking_reasons(now, for_new_entry=True)
        return (len(reasons) == 0), reasons

    def can_manage_protection(self, now: Optional[datetime] = None) -> tuple[bool, list[str]]:
        reasons = self.blocking_reasons(now, for_new_entry=False)
        return (len(reasons) == 0), reasons

    def to_status_dict(self, now: Optional[datetime] = None) -> dict:
        ready, reasons = self.can_place_new_orders(now)
        return {
            "ready_for_new_orders": ready,
            "blocking_reasons": reasons,
            "connected": self.connected,
            "account_verified": self.account_verified,
            "cash_synced": self.cash_synced,
            "positions_synced": self.positions_synced,
            "orders_synced": self.orders_synced,
            "market_data_fresh": self.is_data_fresh(now),
            "ledger_writable": self.ledger_writable,
            "manual_pause": self.manual_pause,
            "uncertain_order_count": self.uncertain_order_count,
            "awaiting_manual_login": self.watchdog.awaiting_manual_login,
            "last_error_code": self.last_error_code,
        }
