"""Broker contract, normalized records, and IBKR-safe domain errors.

Covers the four equivalence groups required by the migration architecture:
1. Account & session: get_account_info, get_open_positions, is_market_open, get_market_clock, get_session
2. Data & reporting: get_historical_bars, get_latest_price, get_news, get_portfolio_history, is_fractionable
3. Orders & protection: submit_bracket_buy, submit_oto_stop_buy, submit_protective_stop,
   submit_fractional_buy, submit_day_stop, wait_for_fill, submit_park_buy, submit_park_sell
4. Reconciliation: get_open_orders, get_pending_buy_symbols, get_filled_orders,
   cancel_orders_and_wait, close_position, close_all_positions
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Dict, List, Optional, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover
    import pandas as pd


class BrokerError(RuntimeError):
    """Base error for broker operations."""


class ReadOnlyModeError(BrokerError):
    """Raised when any mutating order operation is attempted in read-only mode."""


class AccountMismatchError(BrokerError):
    """Raised when the connected broker account does not match the configured account."""


class InsufficientUsdError(BrokerError):
    """Raised when an order plus estimated fees exceeds spendable USD cash."""


class UncertainOrderError(BrokerError):
    """Raised when an order's submission outcome is uncertain and further orders are blocked."""


class NotSupportedError(BrokerError):
    """Raised when a feature (e.g. fractional stop) is not verified/supported on the broker."""


class ContractResolutionError(BrokerError):
    """Raised when a symbol cannot be unambiguously resolved to an IBKR contract (conId)."""


def to_ibkr_symbol(symbol: str) -> str:
    """Convert canonical ticker (e.g. BRK.B) to IBKR local/symbol notation (BRK B)."""
    clean = symbol.strip().upper().replace("-", ".")
    return clean.replace(".", " ")


def from_ibkr_symbol(symbol: str) -> str:
    """Convert IBKR ticker notation (e.g. BRK B) back to canonical form (BRK.B)."""
    parts = symbol.strip().upper().split()
    return ".".join(parts) if len(parts) > 1 else (parts[0] if parts else "")


@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    con_id: int
    sec_type: str = "STK"
    exchange: str = "SMART"
    primary_exchange: str = ""
    currency: str = "USD"
    ibkr_symbol: str = ""

    def __post_init__(self):
        if not self.ibkr_symbol:
            object.__setattr__(self, "ibkr_symbol", to_ibkr_symbol(self.symbol))


@dataclass(frozen=True)
class AccountInfo:
    account_id: str
    mode: str  # "paper" | "live"
    base_currency: str
    equity: float
    net_liquidation: float
    buying_power: float
    cash: float
    usd_cash: float
    settled_usd_cash: float
    reserved_usd_cash: float
    spendable_usd: float
    try_cash: float = 0.0
    updated_at: Optional[datetime] = None

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "mode": self.mode,
            "base_currency": self.base_currency,
            "equity": self.equity,
            "net_liquidation": self.net_liquidation,
            "buying_power": self.buying_power,
            "cash": self.cash,
            "usd_cash": self.usd_cash,
            "settled_usd_cash": self.settled_usd_cash,
            "reserved_usd_cash": self.reserved_usd_cash,
            "spendable_usd": self.spendable_usd,
            "try_cash": self.try_cash,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


@dataclass(frozen=True)
class PositionInfo:
    symbol: str
    qty: float
    avg_entry_price: float
    current_price: float
    market_value: float
    unrealized_pl: float
    unrealized_plpc: float
    con_id: int = 0
    currency: str = "USD"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "qty": self.qty,
            "avg_entry_price": self.avg_entry_price,
            "current_price": self.current_price,
            "market_value": self.market_value,
            "unrealized_pl": self.unrealized_pl,
            "unrealized_plpc": self.unrealized_plpc,
            "con_id": self.con_id,
            "currency": self.currency,
        }


@dataclass(frozen=True)
class OrderRecord:
    order_id: int
    perm_id: int
    client_id: int
    order_ref: str
    symbol: str
    side: str  # "BUY" | "SELL"
    order_type: str  # "MKT" | "LMT" | "STP"
    qty: float
    filled_qty: float
    remaining_qty: float
    limit_price: Optional[float]
    stop_price: Optional[float]
    tif: str  # "DAY" | "GTC"
    status: str
    parent_id: Optional[int] = None
    is_bot_order: bool = False
    avg_fill_price: float = 0.0
    commission: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": str(self.order_id),
            "order_id": self.order_id,
            "perm_id": self.perm_id,
            "client_id": self.client_id,
            "client_order_id": self.order_ref,
            "order_ref": self.order_ref,
            "symbol": self.symbol,
            "side": self.side.lower(),
            "type": self.order_type.lower(),
            "qty": self.qty,
            "filled_qty": self.filled_qty,
            "remaining_qty": self.remaining_qty,
            "limit_price": self.limit_price,
            "stop_price": self.stop_price,
            "time_in_force": self.tif.lower(),
            "status": self.status,
            "parent_id": self.parent_id,
            "is_bot_order": self.is_bot_order,
            "avg_fill_price": self.avg_fill_price,
            "commission": self.commission,
        }


@dataclass(frozen=True)
class FillRecord:
    exec_id: str
    order_id: int
    perm_id: int
    order_ref: str
    symbol: str
    side: str
    qty: float
    price: float
    time_utc: datetime
    commission: float = 0.0
    currency: str = "USD"


@dataclass(frozen=True)
class MarketClock:
    is_open: bool
    timestamp_utc: datetime
    next_open_utc: Optional[datetime] = None
    next_close_utc: Optional[datetime] = None
    source: str = "schedule"


@dataclass(frozen=True)
class SessionWindow:
    day: date
    open_et: str
    close_et: str
    is_trading_day: bool
    is_early_close: bool = False


@dataclass(frozen=True)
class OrderSubmitResult:
    order_id: int
    order_ref: str
    symbol: str
    side: str
    qty: float
    status: str
    child_order_ids: tuple[int, ...] = field(default_factory=tuple)


@runtime_checkable
class BrokerProtocol(Protocol):
    # 1. Account & session
    def get_account_info(self) -> dict: ...
    def get_open_positions(self) -> Dict[str, dict]: ...
    def is_market_open(self) -> bool: ...
    def get_market_clock(self) -> MarketClock: ...
    def get_session(self, day: date) -> Optional[SessionWindow]: ...

    # 2. Data & reporting
    def get_historical_bars(self, symbol: str, timeframe: str = "1Day", limit: int = 270) -> pd.DataFrame: ...
    def get_latest_price(self, symbol: str) -> Optional[float]: ...
    def get_news(
        self,
        symbols: Sequence[str],
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[dict]: ...
    def get_portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list[dict]: ...
    def is_fractionable(self, symbol: str) -> bool: ...

    # 3. Orders & protection
    def submit_bracket_buy(
        self, symbol: str, qty: int, stop_price: float, take_profit_price: float
    ) -> OrderSubmitResult: ...
    def submit_oto_stop_buy(self, symbol: str, qty: int, stop_price: float) -> OrderSubmitResult: ...
    def submit_protective_stop(self, symbol: str, qty: int, stop_price: float) -> OrderSubmitResult: ...
    def submit_fractional_buy(self, symbol: str, qty: float) -> OrderSubmitResult: ...
    def submit_day_stop(self, symbol: str, qty: float, stop_price: float) -> OrderSubmitResult: ...
    def wait_for_fill(self, order_id: int, timeout: float = 30.0) -> Optional[OrderRecord]: ...
    def submit_park_buy(self, symbol: str, qty: float) -> OrderSubmitResult: ...
    def submit_park_sell(self, symbol: str, qty: float) -> OrderSubmitResult: ...

    # 4. Reconciliation
    def get_open_orders(self, symbol: Optional[str] = None) -> List[dict]: ...
    def get_pending_buy_symbols(self) -> set[str]: ...
    def get_filled_orders(self, after: Optional[datetime] = None, limit: int = 100) -> List[dict]: ...
    def cancel_orders_and_wait(self, symbol: str, timeout: float = 15.0) -> bool: ...
    def close_position(self, symbol: str) -> Optional[OrderSubmitResult]: ...
    def close_all_positions(self) -> list[OrderSubmitResult]: ...
