"""IBKR Gateway adapter implementing BrokerProtocol with fail-closed safety guarantees.

Key invariants:
- Official TWS Python API (`ibapi`) is imported lazily; all callbacks are marshaled through
  a bounded queue so the socket reader thread never executes strategy or mutates state.
- An injectable transport protocol enables 100% deterministic offline tests covering
  reconnects, error codes (1100/1101/1102/1300), partial fills, duplicate executions,
  late commissions, and mid-order disconnects.
- Read-only mode blocks EVERY mutating order call before touching ledger or socket.
- Every order persists an INTENT + unique orderRef in OrderLedger BEFORE sending.
- Buy orders verify spendable USD cash (excluding TRY, deducting open buy reserves and
  estimated fees); automatic FX conversion is never triggered.
- Bot orders are distinguished from manual / other-client orders via orderRef prefix + clientId.
"""

from __future__ import annotations

import json
import math
import queue
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Sequence
from zoneinfo import ZoneInfo

import pandas as pd

from . import cash_parking
from .broker_interface import (
    AccountInfo,
    AccountMismatchError,
    BrokerError,
    ContractResolutionError,
    ContractSpec,
    FillRecord,
    InsufficientUsdError,
    MarketClock,
    NotSupportedError,
    OrderRecord,
    OrderSubmitResult,
    PositionInfo,
    ReadOnlyModeError,
    SessionWindow,
    UncertainOrderError,
    from_ibkr_symbol,
    to_ibkr_symbol,
)
from .config import Config
from .ledger import OrderLedger
from .readiness import ConnectionAction, ReadinessGate
from .risk import floor_qty, is_whole_qty


MARKET_TZ = ZoneInfo("America/New_York")
NORMAL_OPEN_ET = clock_time(9, 30)
NORMAL_CLOSE_ET = clock_time(16, 0)
EARLY_CLOSE_ET = clock_time(13, 0)

# Major fixed + observed US equity market holidays (2025-2027) for offline schedule checks
US_MARKET_HOLIDAYS = frozenset({
    # 2025
    date(2025, 1, 1), date(2025, 1, 20), date(2025, 2, 17), date(2025, 4, 18),
    date(2025, 5, 26), date(2025, 6, 19), date(2025, 7, 4), date(2025, 9, 1),
    date(2025, 11, 27), date(2025, 12, 25),
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})

US_EARLY_CLOSE_DAYS = frozenset({
    date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})

IBKR_TIMEFRAME_MAP = {
    "1Min": ("1 min", "5 D"),
    "5Min": ("5 mins", "10 D"),
    "15Min": ("15 mins", "1 M"),
    "1Hour": ("1 hour", "3 M"),
    "1Day": ("1 day", "2 Y"),
}


@dataclass(frozen=True)
class OrderLegSpec:
    order_id: int
    order_ref: str
    contract: ContractSpec
    side: str  # "BUY" | "SELL"
    order_type: str  # "MKT" | "LMT" | "STP"
    qty: float
    tif: str = "DAY"
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    parent_id: Optional[int] = None
    transmit: bool = True


class IBKRTransportProtocol(Protocol):
    """Low-level Gateway transport contract (real `ibapi` or offline test fake)."""

    def connect(self, host: str, port: int, client_id: int, timeout: float = 10.0) -> tuple[set[str], int]: ...
    @staticmethod
    def _safe_run(client) -> None:
        try:
            client.run()
        except TypeError:
            # ibapi 10.50.1 may see serverVersion()==None during disconnect teardown
            if client.isConnected():
                raise

    def disconnect(self) -> None: ...
    def is_connected(self) -> bool: ...
    def set_market_data_type(self, data_type: int) -> None: ...
    def next_order_id(self) -> int: ...
    def resolve_contract(self, symbol: str) -> ContractSpec: ...
    def fetch_account_summary(self, account: str) -> dict: ...
    def fetch_positions(self, account: str) -> list[PositionInfo]: ...
    def fetch_open_orders(self) -> list[OrderRecord]: ...
    def fetch_executions(self, after: Optional[datetime] = None) -> list[FillRecord]: ...
    def fetch_historical_bars(self, contract: ContractSpec, timeframe: str, limit: int) -> pd.DataFrame: ...
    def fetch_latest_price(self, contract: ContractSpec) -> Optional[float]: ...
    def place_order(self, leg: OrderLegSpec) -> None: ...
    def cancel_order(self, order_id: int) -> None: ...
    def drain_events(self) -> list[dict]: ...


class TwsApiTransport:
    """Official `ibapi` transport with bounded callback queue (reader thread stays isolated)."""

    def __init__(self, *, max_queue_size: int = 4096):
        self._events: queue.Queue[dict] = queue.Queue(maxsize=max_queue_size)
        self._client = None
        self._reader: Optional[threading.Thread] = None
        self._next_id: int = 1
        self._id_lock = threading.Lock()
        self._req_id: int = 1000
        self._managed_accounts: set[str] = set()

    def _next_req_id(self) -> int:
        with self._id_lock:
            self._req_id += 1
            return self._req_id

    def next_order_id(self) -> int:
        with self._id_lock:
            oid = self._next_id
            self._next_id += 1
            return oid

    def _push_event(self, event: dict) -> None:
        try:
            self._events.put_nowait(event)
        except queue.Full:
            # Drop oldest event to remain bounded without blocking the TWS socket reader thread
            try:
                self._events.get_nowait()
            except queue.Empty:
                pass
            try:
                self._events.put_nowait(event)
            except queue.Full:
                pass

    def drain_events(self) -> list[dict]:
        items: list[dict] = []
        while True:
            try:
                items.append(self._events.get_nowait())
            except queue.Empty:
                break
        return items

    def connect(self, host: str, port: int, client_id: int, timeout: float = 10.0) -> tuple[set[str], int]:
        try:
            from ibapi.client import EClient
            from ibapi.wrapper import EWrapper
        except ImportError as exc:
            raise BrokerError("Official TWS Python API ('ibapi') is required for live Gateway transport") from exc

        transport = self
        self.drain_events()
        handshake_done = threading.Event()
        ready_state = {"next_id": None, "accounts": None}

        class _Client(EWrapper, EClient):
            def __init__(self):
                EWrapper.__init__(self)
                EClient.__init__(self, self)
                self._pending_lock = threading.Lock()
                self._pending: dict[int, tuple[threading.Event, list]] = {}
                self._open_orders_ev = threading.Event()
                self._open_orders_buf: list[OrderRecord] = []
                self._pos_ev = threading.Event()
                self._pos_buf: list[PositionInfo] = []
                self._exec_ev = threading.Event()
                self._exec_buf: list[FillRecord] = []
                self._acct_summary_lock = threading.Lock()
                self._acct_summary_req_id: Optional[int] = None
                self._acct_summary_ready = threading.Event()
                self._acct_summary_data: dict[str, dict[str, str]] = {}

            def nextValidId(self, orderId):
                ready_state["next_id"] = int(orderId)
                with transport._id_lock:
                    transport._next_id = max(transport._next_id, int(orderId))
                self.reqManagedAccts()
                if ready_state["accounts"] is not None:
                    handshake_done.set()

            def managedAccounts(self, accountsList):
                accts = {a.strip() for a in str(accountsList).split(",") if a.strip()}
                ready_state["accounts"] = accts
                transport._managed_accounts = accts
                if ready_state["next_id"] is not None:
                    handshake_done.set()

            def error(self, reqId, *args):
                # Support both ibapi 10.50+ (reqId, errorTime, errorCode, errorString, advancedOrderRejectJson)
                # and older ibapi (reqId, errorCode, errorString, advancedOrderRejectJson)
                if len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
                    _error_time, error_code, error_string = args[0], args[1], args[2]
                elif len(args) >= 2:
                    error_code, error_string = args[0], args[1]
                else:
                    error_code, error_string = 0, " ".join(str(a) for a in args)
                transport._push_event(
                    {
                        "type": "error",
                        "req_id": int(reqId),
                        "code": int(error_code),
                        "message": str(error_string),
                    }
                )

            def connectionClosed(self):
                if transport._client is self:
                    transport._push_event({"type": "disconnected"})
                handshake_done.set()

            def contractDetails(self, reqId, contractDetails):
                with self._pending_lock:
                    slot = self._pending.get(reqId)
                if slot is not None:
                    slot[1].append(contractDetails.contract)

            def contractDetailsEnd(self, reqId):
                with self._pending_lock:
                    slot = self._pending.get(reqId)
                if slot is not None:
                    slot[0].set()

            def accountSummary(self, reqId, account, tag, value, currency):
                with self._acct_summary_lock:
                    if self._acct_summary_req_id == reqId:
                        self._acct_summary_data.setdefault(currency or "BASE", {})[tag] = value

            def accountSummaryEnd(self, reqId):
                with self._acct_summary_lock:
                    if self._acct_summary_req_id == reqId:
                        self._acct_summary_ready.set()

            def position(self, account, contract, position, avgCost):
                qty = float(position)
                if qty != 0.0:
                    self._pos_buf.append(
                        PositionInfo(
                            symbol=from_ibkr_symbol(contract.symbol),
                            qty=qty,
                            avg_entry_price=float(avgCost),
                            current_price=float(avgCost),
                            market_value=qty * float(avgCost),
                            unrealized_pl=0.0,
                            unrealized_plpc=0.0,
                            con_id=int(contract.conId),
                            currency=str(contract.currency or "USD"),
                        )
                    )

            def positionEnd(self):
                self._pos_ev.set()

            def openOrder(self, orderId, contract, order, orderState):
                self._open_orders_buf.append(
                    OrderRecord(
                        order_id=int(orderId),
                        perm_id=int(order.permId),
                        client_id=int(order.clientId),
                        order_ref=str(order.orderRef or ""),
                        symbol=from_ibkr_symbol(contract.symbol),
                        side=str(order.action).upper(),
                        order_type=str(order.orderType).upper(),
                        qty=float(order.totalQuantity),
                        filled_qty=0.0,
                        remaining_qty=float(order.totalQuantity),
                        limit_price=float(order.lmtPrice) if order.lmtPrice and order.lmtPrice < 1e100 else None,
                        stop_price=float(order.auxPrice) if order.auxPrice and order.auxPrice < 1e100 else None,
                        tif=str(order.tif or "DAY").upper(),
                        status=str(orderState.status),
                        parent_id=int(order.parentId) if order.parentId else None,
                    )
                )

            def openOrderEnd(self):
                self._open_orders_ev.set()

            def execDetails(self, reqId, contract, execution):
                fill = FillRecord(
                    exec_id=str(execution.execId),
                    order_id=int(execution.orderId),
                    perm_id=int(execution.permId),
                    order_ref=str(execution.orderRef or ""),
                    symbol=from_ibkr_symbol(contract.symbol),
                    side="BUY" if str(execution.side).upper() in ("BOT", "BUY") else "SELL",
                    qty=float(execution.shares),
                    price=float(execution.price),
                    time_utc=datetime.now(timezone.utc),
                    currency=str(contract.currency or "USD"),
                )
                self._exec_buf.append(fill)
                transport._push_event({"type": "execution", "fill": fill})

            def execDetailsEnd(self, reqId):
                self._exec_ev.set()

            def commissionAndFeesReport(self, commissionAndFeesReport):
                val = getattr(
                    commissionAndFeesReport,
                    "commissionAndFees",
                    getattr(commissionAndFeesReport, "commission", 0.0),
                )
                transport._push_event(
                    {
                        "type": "commission",
                        "exec_id": str(commissionAndFeesReport.execId),
                        "commission": float(val),
                        "currency": str(commissionAndFeesReport.currency or "USD"),
                    }
                )

            def commissionReport(self, commissionReport):
                self.commissionAndFeesReport(commissionReport)

            def historicalData(self, reqId, bar):
                with self._pending_lock:
                    slot = self._pending.get(reqId)
                if slot is not None:
                    slot[1].append(
                        {
                            "date": bar.date,
                            "open": float(bar.open),
                            "high": float(bar.high),
                            "low": float(bar.low),
                            "close": float(bar.close),
                            "volume": float(bar.volume),
                        }
                    )

            def historicalDataEnd(self, reqId, start, end):
                with self._pending_lock:
                    slot = self._pending.get(reqId)
                if slot is not None:
                    slot[0].set()

        client = _Client()
        client.connect(host, int(port), int(client_id))
        if not client.isConnected():
            raise BrokerError(f"Could not connect to IB Gateway at {host}:{port}")
        reader = threading.Thread(target=self._safe_run, args=(client,), daemon=True, name="ibkr-tws-reader")
        reader.start()
        if not handshake_done.wait(timeout) or ready_state["next_id"] is None or ready_state["accounts"] is None:
            client.disconnect()
            raise BrokerError("IB Gateway handshake timed out before nextValidId + managedAccounts")
        self._client = client
        self._reader = reader
        return set(ready_state["accounts"]), int(ready_state["next_id"])

    @staticmethod
    def _safe_run(client) -> None:
        try:
            client.run()
        except TypeError:
            # ibapi 10.50.1 may see serverVersion()==None during disconnect teardown
            if client.isConnected():
                raise

    def disconnect(self) -> None:
        if self._client is not None:
            try:
                req_id = getattr(self._client, "_acct_summary_req_id", None)
                if req_id is not None and self._client.isConnected():
                    try:
                        self._client.cancelAccountSummary(req_id)
                    except Exception:
                        pass
                self._client.disconnect()
            finally:
                self._client = None

    def is_connected(self) -> bool:
        return bool(self._client is not None and self._client.isConnected())

    def set_market_data_type(self, data_type: int) -> None:
        if self._client is not None:
            self._client.reqMarketDataType(int(data_type))

    def resolve_contract(self, symbol: str) -> ContractSpec:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        from ibapi.contract import Contract

        req_id = self._next_req_id()
        ev = threading.Event()
        buf: list = []
        with self._client._pending_lock:
            self._client._pending[req_id] = (ev, buf)
        try:
            contract = Contract()
            contract.symbol = to_ibkr_symbol(symbol)
            contract.secType = "STK"
            contract.exchange = "SMART"
            contract.currency = "USD"
            self._client.reqContractDetails(req_id, contract)
            if not ev.wait(10.0) or not buf:
                raise ContractResolutionError(f"Could not resolve IBKR USD stock contract for {symbol}")
            matched = buf[0]
            return ContractSpec(
                symbol=symbol.strip().upper(),
                con_id=int(matched.conId),
                sec_type=str(matched.secType or "STK"),
                exchange="SMART",
                primary_exchange=str(matched.primaryExchange or ""),
                currency=str(matched.currency or "USD"),
                ibkr_symbol=str(matched.symbol),
            )
        finally:
            with self._client._pending_lock:
                self._client._pending.pop(req_id, None)

    def fetch_account_summary(self, account: str) -> dict:
        """Maintain a single persistent reqAccountSummary stream per connection (avoids IBKR Error 322)."""
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        need_subscribe = False
        with self._client._acct_summary_lock:
            if self._client._acct_summary_req_id is None:
                req_id = self._next_req_id()
                self._client._acct_summary_req_id = req_id
                self._client._acct_summary_ready.clear()
                self._client._acct_summary_data = {}
                need_subscribe = True
        if need_subscribe:
            tags = "NetLiquidation,BuyingPower,TotalCashValue,SettledCash,AvailableFunds"
            self._client.reqAccountSummary(req_id, "All", tags)
        if not self._client._acct_summary_ready.wait(10.0):
            with self._client._acct_summary_lock:
                self._client._acct_summary_req_id = None
            raise BrokerError("Account summary request timed out")
        with self._client._acct_summary_lock:
            return {cur: dict(vals) for cur, vals in self._client._acct_summary_data.items()}

    def fetch_positions(self, account: str) -> list[PositionInfo]:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        self._client._pos_buf = []
        self._client._pos_ev.clear()
        self._client.reqPositions()
        if not self._client._pos_ev.wait(10.0):
            raise BrokerError("Positions request timed out")
        return list(self._client._pos_buf)

    def fetch_open_orders(self) -> list[OrderRecord]:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        self._client._open_orders_buf = []
        self._client._open_orders_ev.clear()
        self._client.reqAllOpenOrders()
        if not self._client._open_orders_ev.wait(10.0):
            raise BrokerError("Open orders request timed out")
        return list(self._client._open_orders_buf)

    def fetch_executions(self, after: Optional[datetime] = None) -> list[FillRecord]:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        from ibapi.execution import ExecutionFilter

        req_id = self._next_req_id()
        self._client._exec_buf = []
        self._client._exec_ev.clear()
        flt = ExecutionFilter()
        if after is not None:
            flt.time = after.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")
        self._client.reqExecutions(req_id, flt)
        if not self._client._exec_ev.wait(10.0):
            raise BrokerError("Executions request timed out")
        return list(self._client._exec_buf)

    def fetch_historical_bars(self, contract: ContractSpec, timeframe: str, limit: int) -> pd.DataFrame:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        from ibapi.contract import Contract

        bar_size, duration = IBKR_TIMEFRAME_MAP.get(timeframe, ("1 day", "2 Y"))
        req_id = self._next_req_id()
        ev = threading.Event()
        rows: list[dict] = []
        with self._client._pending_lock:
            self._client._pending[req_id] = (ev, rows)
        try:
            c = Contract()
            c.conId = contract.con_id
            c.symbol = contract.ibkr_symbol
            c.secType = contract.sec_type
            c.exchange = contract.exchange
            c.currency = contract.currency
            self._client.reqHistoricalData(
                req_id, c, "", duration, bar_size, "TRADES", 1, 1, False, []
            )
            if not ev.wait(20.0):
                raise BrokerError(f"Historical bars request timed out for {contract.symbol}")
            if not rows:
                return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
            df = pd.DataFrame(rows)
            df["date"] = pd.to_datetime(df["date"])
            df = df.set_index("date").sort_index()
            return df[["open", "high", "low", "close", "volume"]].tail(int(limit))
        finally:
            with self._client._pending_lock:
                self._client._pending.pop(req_id, None)

    def fetch_latest_price(self, contract: ContractSpec) -> Optional[float]:
        df = self.fetch_historical_bars(contract, "1Day", 2)
        if df is None or df.empty:
            return None
        val = float(df["close"].iloc[-1])
        return val if math.isfinite(val) and val > 0 else None

    def place_order(self, leg: OrderLegSpec) -> None:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        from decimal import Decimal
        from ibapi.contract import Contract
        from ibapi.order import Order

        c = Contract()
        c.conId = leg.contract.con_id
        c.symbol = leg.contract.ibkr_symbol
        c.secType = leg.contract.sec_type
        c.exchange = leg.contract.exchange
        c.currency = leg.contract.currency

        o = Order()
        o.orderId = int(leg.order_id)
        o.action = leg.side.upper()
        o.orderType = leg.order_type.upper()
        o.totalQuantity = Decimal(str(leg.qty))
        o.tif = leg.tif.upper()
        o.orderRef = leg.order_ref
        o.transmit = bool(leg.transmit)
        if leg.parent_id is not None:
            o.parentId = int(leg.parent_id)
        if leg.limit_price is not None:
            o.lmtPrice = round(float(leg.limit_price), 2)
        if leg.stop_price is not None:
            o.auxPrice = round(float(leg.stop_price), 2)
        self._client.placeOrder(int(leg.order_id), c, o)

    def cancel_order(self, order_id: int) -> None:
        if not self.is_connected():
            raise BrokerError("Not connected to IB Gateway")
        try:
            from ibapi.order_cancel import OrderCancel

            self._client.cancelOrder(int(order_id), OrderCancel())
        except ImportError:
            self._client.cancelOrder(int(order_id), "")


class IBKRBroker:
    """High-level IBKR broker adapter implementing BrokerProtocol."""

    def __init__(
        self,
        cfg: Config,
        *,
        ledger: OrderLedger,
        readiness: Optional[ReadinessGate] = None,
        transport: Optional[IBKRTransportProtocol] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        fractionable_symbols: Optional[Iterable[str]] = None,
    ):
        self.cfg = cfg
        self.ledger = ledger
        self.readiness = readiness or ReadinessGate(
            expected_account=cfg.account,
            expected_mode=cfg.mode_label,
            data_stale_seconds=cfg.data_stale_seconds,
        )
        self.transport: IBKRTransportProtocol = transport or TwsApiTransport()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._contracts: dict[str, ContractSpec] = {}
        self._fractionable: set[str] = {s.strip().upper() for s in (fractionable_symbols or ())}
        self._last_account_info: Optional[AccountInfo] = None

    # ------------------------------------------------------------------
    # Lifecycle, events & reconciliation
    # ------------------------------------------------------------------
    def connect(self, timeout: float = 10.0) -> AccountInfo:
        managed, _next_id = self.transport.connect(
            self.cfg.host, self.cfg.port, self.cfg.client_id, timeout=timeout
        )
        self.readiness.mark_connected()
        if not self.readiness.verify_account(managed):
            self.transport.disconnect()
            self.readiness.mark_disconnected("Account mismatch")
            raise AccountMismatchError(
                f"Expected IBKR {self.cfg.mode_label} account {self.cfg.account!r}, got {sorted(managed)!r}"
            )
        self.transport.set_market_data_type(self.cfg.market_data_type)
        return self.reconcile()

    @staticmethod
    def _safe_run(client) -> None:
        try:
            client.run()
        except TypeError:
            # ibapi 10.50.1 may see serverVersion()==None during disconnect teardown
            if client.isConnected():
                raise

    def disconnect(self) -> None:
        self.transport.disconnect()
        self.readiness.mark_disconnected("Manual disconnect")

    def process_events(self) -> list[ConnectionAction]:
        """Drain bounded transport events on the main thread (never in socket thread)."""
        actions: list[ConnectionAction] = []
        for event in self.transport.drain_events():
            etype = event.get("type")
            if etype == "error":
                action = self.readiness.handle_ibkr_error(
                    int(event.get("code", 0)), str(event.get("message", ""))
                )
                if action != ConnectionAction.NONE:
                    actions.append(action)
            elif etype == "disconnected":
                if not self.transport.is_connected():
                    self.readiness.mark_disconnected("Gateway connection closed")
                    actions.append(ConnectionAction.RECONNECT)
            elif etype == "execution":
                fill: FillRecord = event["fill"]
                self._ingest_fill(fill)
            elif etype == "commission":
                self.ledger.attach_commission(
                    str(event["exec_id"]),
                    float(event["commission"]),
                    str(event.get("currency", "USD")),
                )
        return actions

    def _ingest_fill(self, fill: FillRecord) -> None:
        order_ref = fill.order_ref
        if not order_ref and fill.order_id > 0:
            known = self.ledger.find_by_order_id(fill.order_id)
            if known is not None:
                order_ref = known.order_ref
        if not order_ref:
            return
        if self.ledger.get_order(order_ref) is None:
            return
        self.ledger.record_execution(
            exec_id=fill.exec_id,
            order_ref=order_ref,
            order_id=fill.order_id,
            perm_id=fill.perm_id,
            symbol=fill.symbol,
            side=fill.side,
            qty=fill.qty,
            price=fill.price,
            executed_at=fill.time_utc.isoformat(),
            commission=fill.commission,
            currency=fill.currency,
        )

    def reconcile(self) -> AccountInfo:
        """Synchronize cash, positions, open orders, executions, and uncertain ledger items."""
        self.process_events()
        acct = self._load_account_info()
        positions = self.transport.fetch_positions(self.cfg.account)
        open_orders = self._tag_orders(self.transport.fetch_open_orders())
        fills = self.transport.fetch_executions()
        for fill in fills:
            self._ingest_fill(fill)
        still_uncertain = self.ledger.reconcile_uncertain(open_orders=open_orders, fills=fills)
        self.readiness.mark_reconciled(
            cash=acct is not None,
            positions=positions is not None,
            orders=open_orders is not None,
            ledger_writable=self.ledger.check_writable(),
            uncertain_count=len(still_uncertain),
        )
        self._record_daily_equity(acct)
        return acct

    # ------------------------------------------------------------------
    # Group 1: Account & Session
    # ------------------------------------------------------------------
    def _parse_float(self, val: object, default: float = 0.0) -> float:
        try:
            num = float(val)
            return num if math.isfinite(num) else default
        except (TypeError, ValueError):
            return default

    def _compute_open_buy_reserve_usd(self, open_orders: list[OrderRecord]) -> float:
        reserve = 0.0
        for order in open_orders:
            if order.side.upper() != "BUY":
                continue
            rem = max(0.0, float(order.remaining_qty))
            if rem <= 0:
                continue
            price = order.limit_price or order.stop_price or 0.0
            if price > 0:
                reserve += rem * price + self.cfg.estimated_fee_usd
        return reserve

    def _load_account_info(self) -> AccountInfo:
        raw = self.transport.fetch_account_summary(self.cfg.account)
        open_orders = self._tag_orders(self.transport.fetch_open_orders())
        reserved_usd = self._compute_open_buy_reserve_usd(open_orders)

        usd_bucket = raw.get("USD", {})
        try_bucket = raw.get("TRY", {})
        base_bucket = raw.get(self.cfg.base_currency, usd_bucket or raw.get("BASE", {}))

        net_liq = self._parse_float(
            usd_bucket.get("NetLiquidation", base_bucket.get("NetLiquidation", 0.0))
        )
        buying_power = self._parse_float(
            usd_bucket.get("BuyingPower", base_bucket.get("BuyingPower", 0.0))
        )
        usd_cash = self._parse_float(usd_bucket.get("TotalCashValue", 0.0))
        settled_usd = self._parse_float(
            usd_bucket.get("SettledCash", usd_bucket.get("AvailableFunds", usd_cash))
        )
        try_cash = self._parse_float(try_bucket.get("TotalCashValue", 0.0))

        # Spendable USD strictly uses USD settled/available cash minus open buy reserves (never TRY).
        spendable_usd = max(0.0, min(usd_cash, settled_usd) - reserved_usd)

        info = AccountInfo(
            account_id=self.cfg.account,
            mode=self.cfg.mode_label,
            base_currency=self.cfg.base_currency,
            equity=net_liq,
            net_liquidation=net_liq,
            buying_power=buying_power,
            cash=usd_cash,
            usd_cash=usd_cash,
            settled_usd_cash=settled_usd,
            reserved_usd_cash=reserved_usd,
            spendable_usd=spendable_usd,
            try_cash=try_cash,
            updated_at=self._now(),
        )
        self._last_account_info = info
        return info

    def get_account_info(self) -> dict:
        return self._load_account_info().to_dict()

    def get_open_positions(self) -> Dict[str, dict]:
        positions = self.transport.fetch_positions(self.cfg.account)
        return {pos.symbol.upper(): pos.to_dict() for pos in positions if pos.qty != 0}

    def get_session(self, day: date) -> Optional[SessionWindow]:
        if day.weekday() >= 5 or day in US_MARKET_HOLIDAYS:
            return SessionWindow(day=day, open_et="09:30", close_et="16:00", is_trading_day=False)
        early = day in US_EARLY_CLOSE_DAYS
        return SessionWindow(
            day=day,
            open_et="09:30",
            close_et="13:00" if early else "16:00",
            is_trading_day=True,
            is_early_close=early,
        )

    def get_market_clock(self) -> MarketClock:
        now_utc = self._now().astimezone(timezone.utc)
        now_et = now_utc.astimezone(MARKET_TZ)
        session = self.get_session(now_et.date())
        is_open = False
        next_close = None
        if session is not None and session.is_trading_day:
            close_t = EARLY_CLOSE_ET if session.is_early_close else NORMAL_CLOSE_ET
            open_dt = datetime.combine(now_et.date(), NORMAL_OPEN_ET, tzinfo=MARKET_TZ)
            close_dt = datetime.combine(now_et.date(), close_t, tzinfo=MARKET_TZ)
            is_open = open_dt <= now_et < close_dt
            if is_open:
                next_close = close_dt.astimezone(timezone.utc)
        return MarketClock(
            is_open=is_open,
            timestamp_utc=now_utc,
            next_close_utc=next_close,
            source="us_equity_schedule",
        )

    def is_market_open(self) -> bool:
        return self.get_market_clock().is_open

    # ------------------------------------------------------------------
    # Group 2: Data & Reporting
    # ------------------------------------------------------------------
    def resolve_contract(self, symbol: str) -> ContractSpec:
        clean = symbol.strip().upper().replace("-", ".")
        if clean not in self._contracts:
            spec = self.transport.resolve_contract(clean)
            if spec.con_id <= 0 or spec.currency.upper() != "USD":
                raise ContractResolutionError(
                    f"Invalid resolved contract for {clean}: conId={spec.con_id}, currency={spec.currency}"
                )
            self._contracts[clean] = spec
        return self._contracts[clean]

    def _drop_unfinished_daily_bar(self, df: pd.DataFrame) -> pd.DataFrame:
        """Drop today's in-progress daily bar before US session close (completed-bar parity)."""
        if df is None or df.empty:
            return df
        now_et = self._now().astimezone(MARKET_TZ)
        today_et = now_et.date()
        session = self.get_session(today_et)
        close_t = (
            EARLY_CLOSE_ET
            if (session is not None and session.is_early_close)
            else NORMAL_CLOSE_ET
        )
        if now_et.time() >= close_t:
            return df
        try:
            last_idx = df.index[-1]
            last_day = last_idx.date() if hasattr(last_idx, "date") else date.fromisoformat(str(last_idx)[:10])
        except Exception:
            return df
        if last_day >= today_et:
            return df.iloc[:-1]
        return df

    def get_historical_bars(self, symbol: str, timeframe: str = "1Day", limit: int = 270) -> pd.DataFrame:
        contract = self.resolve_contract(symbol)
        # Request 1 extra bar for 1Day so dropping today's unfinished bar still leaves `limit` completed bars
        req_limit = int(limit) + 1 if timeframe == "1Day" else int(limit)
        df = self.transport.fetch_historical_bars(contract, timeframe, req_limit)
        if df is not None and not df.empty and timeframe == "1Day":
            df = self._drop_unfinished_daily_bar(df).tail(int(limit))
        if df is not None and not df.empty:
            self.readiness.mark_data_fresh(self._now())
        return df

    def get_latest_price(self, symbol: str) -> Optional[float]:
        contract = self.resolve_contract(symbol)
        price = self.transport.fetch_latest_price(contract)
        if price is not None and math.isfinite(price) and price > 0:
            self.readiness.mark_data_fresh(self._now())
            return float(price)
        return None

    def get_news(
        self,
        symbols: Sequence[str],
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[dict]:
        # News provider license & scope is verified separately in Phase 2/4; return empty safely.
        return []

    def _record_daily_equity(self, acct: AccountInfo) -> None:
        path = self.cfg.equity_history_path
        path.parent.mkdir(parents=True, exist_ok=True)
        day_str = self._now().astimezone(MARKET_TZ).date().isoformat()
        existing = self.get_portfolio_history()
        if existing and existing[-1].get("date") == day_str:
            return
        entry = {
            "date": day_str,
            "equity": acct.equity,
            "usd_cash": acct.usd_cash,
            "spendable_usd": acct.spendable_usd,
            "recorded_at": self._now().isoformat(),
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def get_portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list[dict]:
        path = self.cfg.equity_history_path
        if not path.exists():
            return []
        records: list[dict] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
        return records

    def is_fractionable(self, symbol: str) -> bool:
        return symbol.strip().upper().replace("-", ".") in self._fractionable

    # ------------------------------------------------------------------
    # Group 3: Orders & Protection
    # ------------------------------------------------------------------
    def _require_write_allowed(self, *, is_new_entry: bool = True) -> None:
        if not self.cfg.orders_allowed():
            raise ReadOnlyModeError(
                f"Order blocked: IBKR {self.cfg.mode_label} instance is in read-only mode "
                "(set IBKR_READ_ONLY=false to enable orders)"
            )
        if is_new_entry:
            ok, reasons = self.readiness.can_place_new_orders(self._now())
            if not ok:
                raise BrokerError(f"Order blocked by readiness gate: {', '.join(reasons)}")
        else:
            ok, reasons = self.readiness.can_manage_protection(self._now())
            if not ok:
                raise BrokerError(f"Protective order blocked by readiness gate: {', '.join(reasons)}")

    def _require_spendable_usd(self, symbol: str, qty: float, ref_price: Optional[float]) -> None:
        price = ref_price
        if price is None or not (math.isfinite(price) and price > 0):
            price = self.get_latest_price(symbol)
        if price is None or price <= 0:
            raise BrokerError(f"Cannot verify USD cash requirement for {symbol}: no valid price")
        acct = self._load_account_info()
        required = float(qty) * float(price) + float(self.cfg.estimated_fee_usd)
        if required > acct.spendable_usd + 1e-9:
            raise InsufficientUsdError(
                f"Order for {symbol} needs ${required:.2f} USD (incl. ${self.cfg.estimated_fee_usd:.2f} est. fee), "
                f"but spendable USD is ${acct.spendable_usd:.2f} (TRY cash is excluded)"
            )

    def _submit_leg_with_ledger(
        self,
        *,
        kind: str,
        contract: ContractSpec,
        side: str,
        order_type: str,
        qty: float,
        tif: str,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        parent_id: Optional[int] = None,
        parent_order_ref: Optional[str] = None,
        transmit: bool = True,
        allow_if_uncertain: bool = False,
    ) -> OrderLegSpec:
        order_ref = OrderLedger.new_order_ref(self.cfg.order_ref_prefix, kind, contract.symbol)
        self.ledger.record_intent(
            order_ref=order_ref,
            account=self.cfg.account,
            mode=self.cfg.mode_label,
            client_id=self.cfg.client_id,
            symbol=contract.symbol,
            side=side,
            order_type=order_type,
            qty=qty,
            con_id=contract.con_id,
            limit_price=limit_price,
            stop_price=stop_price,
            tif=tif,
            parent_order_ref=parent_order_ref,
            allow_if_uncertain=allow_if_uncertain,
        )
        oid = self.transport.next_order_id()
        leg = OrderLegSpec(
            order_id=oid,
            order_ref=order_ref,
            contract=contract,
            side=side,
            order_type=order_type,
            qty=qty,
            tif=tif,
            limit_price=limit_price,
            stop_price=stop_price,
            parent_id=parent_id,
            transmit=transmit,
        )
        try:
            self.transport.place_order(leg)
        except Exception as exc:
            # Connection drop / ambiguous failure -> mark UNCERTAIN and block future orders for symbol!
            self.ledger.mark_uncertain(order_ref, f"{type(exc).__name__}: {exc}")
            self.readiness.uncertain_order_count = len(self.ledger.list_uncertain_orders())
            raise UncertainOrderError(
                f"Order {order_ref} ({contract.symbol}) became UNCERTAIN during submission: {exc}"
            ) from exc

        self.ledger.mark_submitted(order_ref, order_id=oid)
        return leg

    def submit_bracket_buy(
        self,
        symbol: str,
        qty: int,
        stop_price: float,
        take_profit_price: float,
        *,
        reference_price: Optional[float] = None,
    ) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=True)
        if not is_whole_qty(qty) or int(qty) < 1:
            raise ValueError("Bracket buy requires whole share quantity >= 1")
        if stop_price <= 0 or take_profit_price <= stop_price:
            raise ValueError("Invalid bracket stop/take-profit prices")

        contract = self.resolve_contract(symbol)
        self._require_spendable_usd(contract.symbol, int(qty), reference_price)

        parent = self._submit_leg_with_ledger(
            kind="BRKT",
            contract=contract,
            side="BUY",
            order_type="MKT",
            qty=int(qty),
            tif="DAY",
            transmit=False,
        )
        tp = self._submit_leg_with_ledger(
            kind="TP",
            contract=contract,
            side="SELL",
            order_type="LMT",
            qty=int(qty),
            tif="GTC",
            limit_price=round(float(take_profit_price), 2),
            parent_id=parent.order_id,
            parent_order_ref=parent.order_ref,
            transmit=False,
        )
        sl = self._submit_leg_with_ledger(
            kind="SL",
            contract=contract,
            side="SELL",
            order_type="STP",
            qty=int(qty),
            tif="GTC",
            stop_price=round(float(stop_price), 2),
            parent_id=parent.order_id,
            parent_order_ref=parent.order_ref,
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=parent.order_id,
            order_ref=parent.order_ref,
            symbol=contract.symbol,
            side="BUY",
            qty=float(int(qty)),
            status="SUBMITTED",
            child_order_ids=(tp.order_id, sl.order_id),
        )

    def submit_oto_stop_buy(
        self,
        symbol: str,
        qty: int,
        stop_price: float,
        *,
        reference_price: Optional[float] = None,
    ) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=True)
        if not is_whole_qty(qty) or int(qty) < 1:
            raise ValueError("OTO stop buy requires whole share quantity >= 1")
        if stop_price <= 0:
            raise ValueError("stop_price must be positive")

        contract = self.resolve_contract(symbol)
        self._require_spendable_usd(contract.symbol, int(qty), reference_price)

        parent = self._submit_leg_with_ledger(
            kind="OTO",
            contract=contract,
            side="BUY",
            order_type="MKT",
            qty=int(qty),
            tif="DAY",
            transmit=False,
        )
        sl = self._submit_leg_with_ledger(
            kind="STOP",
            contract=contract,
            side="SELL",
            order_type="STP",
            qty=int(qty),
            tif="GTC",
            stop_price=round(float(stop_price), 2),
            parent_id=parent.order_id,
            parent_order_ref=parent.order_ref,
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=parent.order_id,
            order_ref=parent.order_ref,
            symbol=contract.symbol,
            side="BUY",
            qty=float(int(qty)),
            status="SUBMITTED",
            child_order_ids=(sl.order_id,),
        )

    def submit_protective_stop(self, symbol: str, qty: float, stop_price: float) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=False)
        if not is_whole_qty(qty) or int(qty) < 1:
            raise ValueError("GTC protective stop requires whole share quantity >= 1")
        if stop_price <= 0:
            raise ValueError("stop_price must be positive")

        contract = self.resolve_contract(symbol)
        leg = self._submit_leg_with_ledger(
            kind="PSTOP",
            contract=contract,
            side="SELL",
            order_type="STP",
            qty=int(qty),
            tif="GTC",
            stop_price=round(float(stop_price), 2),
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=contract.symbol,
            side="SELL",
            qty=float(int(qty)),
            status="SUBMITTED",
        )

    def submit_fractional_buy(
        self, symbol: str, qty: float, *, reference_price: Optional[float] = None
    ) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=True)
        if not self.cfg.fractional_shares:
            raise NotSupportedError("FRACTIONAL_SHARES is disabled in config")
        contract = self.resolve_contract(symbol)
        if not self.is_fractionable(contract.symbol):
            raise NotSupportedError(f"Fractional trading is not verified/enabled for {contract.symbol} on IBKR")
        clean_qty = floor_qty(qty)
        if clean_qty <= 0:
            raise ValueError("Fractional buy quantity must be positive")
        self._require_spendable_usd(contract.symbol, clean_qty, reference_price)

        leg = self._submit_leg_with_ledger(
            kind="FBUY",
            contract=contract,
            side="BUY",
            order_type="MKT",
            qty=clean_qty,
            tif="DAY",
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=contract.symbol,
            side="BUY",
            qty=clean_qty,
            status="SUBMITTED",
        )

    def submit_day_stop(self, symbol: str, qty: float, stop_price: float) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=False)
        clean_qty = floor_qty(qty)
        if clean_qty <= 0 or stop_price <= 0:
            raise ValueError("DAY stop requires positive qty and stop_price")
        contract = self.resolve_contract(symbol)
        if not is_whole_qty(clean_qty) and not self.is_fractionable(contract.symbol):
            raise NotSupportedError(f"Fractional DAY stop is not verified/supported for {contract.symbol} on IBKR")
        leg = self._submit_leg_with_ledger(
            kind="DSTOP",
            contract=contract,
            side="SELL",
            order_type="STP",
            qty=clean_qty,
            tif="DAY",
            stop_price=round(float(stop_price), 2),
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=contract.symbol,
            side="SELL",
            qty=clean_qty,
            status="SUBMITTED",
        )

    def submit_protective_stop_for_filled(self, order_ref: str, stop_price: float) -> Optional[OrderSubmitResult]:
        """Protect ONLY the actual filled quantity recorded in ledger (partial-fill safe)."""
        rec = self.ledger.get_order(order_ref)
        if rec is None or rec.filled_qty <= 0:
            return None
        if is_whole_qty(rec.filled_qty):
            return self.submit_protective_stop(rec.symbol, int(round(rec.filled_qty)), stop_price)
        return self.submit_day_stop(rec.symbol, rec.filled_qty, stop_price)

    def wait_for_fill(self, order_id: int, timeout: float = 30.0, poll_interval: float = 0.25) -> Optional[OrderRecord]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            self.process_events()
            fills = self.transport.fetch_executions()
            for fill in fills:
                self._ingest_fill(fill)
            ledger_rec = self.ledger.find_by_order_id(order_id)
            if ledger_rec is not None and ledger_rec.status in ("FILLED", "CANCELLED", "REJECTED"):
                return OrderRecord(
                    order_id=ledger_rec.order_id,
                    perm_id=ledger_rec.perm_id,
                    client_id=ledger_rec.client_id,
                    order_ref=ledger_rec.order_ref,
                    symbol=ledger_rec.symbol,
                    side=ledger_rec.side,
                    order_type=ledger_rec.order_type,
                    qty=ledger_rec.qty,
                    filled_qty=ledger_rec.filled_qty,
                    remaining_qty=max(0.0, ledger_rec.qty - ledger_rec.filled_qty),
                    limit_price=ledger_rec.limit_price,
                    stop_price=ledger_rec.stop_price,
                    tif=ledger_rec.tif,
                    status=ledger_rec.status,
                    is_bot_order=True,
                    avg_fill_price=ledger_rec.avg_fill_price,
                    commission=ledger_rec.commission,
                )
            if time.monotonic() >= deadline:
                if ledger_rec is not None:
                    return OrderRecord(
                        order_id=ledger_rec.order_id,
                        perm_id=ledger_rec.perm_id,
                        client_id=ledger_rec.client_id,
                        order_ref=ledger_rec.order_ref,
                        symbol=ledger_rec.symbol,
                        side=ledger_rec.side,
                        order_type=ledger_rec.order_type,
                        qty=ledger_rec.qty,
                        filled_qty=ledger_rec.filled_qty,
                        remaining_qty=max(0.0, ledger_rec.qty - ledger_rec.filled_qty),
                        limit_price=ledger_rec.limit_price,
                        stop_price=ledger_rec.stop_price,
                        tif=ledger_rec.tif,
                        status=ledger_rec.status,
                        is_bot_order=True,
                        avg_fill_price=ledger_rec.avg_fill_price,
                        commission=ledger_rec.commission,
                    )
                return None
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

    def _require_park_symbol(self, symbol: str) -> str:
        configured = cash_parking.canonical_symbol(self.cfg.cash_parking_symbol)
        target = cash_parking.canonical_symbol(symbol)
        if not configured or target != configured:
            raise ValueError(f"Cash parking order restricted to configured symbol {configured!r}, got {symbol!r}")
        return configured

    def submit_park_buy(
        self, symbol: str, qty: float, *, reference_price: Optional[float] = None
    ) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=True)
        park_sym = self._require_park_symbol(symbol)
        contract = self.resolve_contract(park_sym)
        if not is_whole_qty(qty) and not (self.cfg.fractional_shares and self.is_fractionable(park_sym)):
            raise NotSupportedError(f"Fractional cash parking not enabled/verified for {park_sym}")
        clean_qty = int(round(qty)) if is_whole_qty(qty) else floor_qty(qty)
        if clean_qty <= 0:
            raise ValueError("Park buy qty must be positive")
        self._require_spendable_usd(park_sym, clean_qty, reference_price)
        leg = self._submit_leg_with_ledger(
            kind="PARKBUY",
            contract=contract,
            side="BUY",
            order_type="MKT",
            qty=clean_qty,
            tif="DAY",
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=park_sym,
            side="BUY",
            qty=float(clean_qty),
            status="SUBMITTED",
        )

    def submit_park_sell(self, symbol: str, qty: float) -> OrderSubmitResult:
        self._require_write_allowed(is_new_entry=False)
        park_sym = self._require_park_symbol(symbol)
        contract = self.resolve_contract(park_sym)
        clean_qty = int(round(qty)) if is_whole_qty(qty) else floor_qty(qty)
        if clean_qty <= 0:
            raise ValueError("Park sell qty must be positive")
        leg = self._submit_leg_with_ledger(
            kind="PARKSELL",
            contract=contract,
            side="SELL",
            order_type="MKT",
            qty=clean_qty,
            tif="DAY",
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=park_sym,
            side="SELL",
            qty=float(clean_qty),
            status="SUBMITTED",
        )

    # ------------------------------------------------------------------
    # Group 4: Reconciliation & Exits
    # ------------------------------------------------------------------
    def _is_bot_order(self, order: OrderRecord) -> bool:
        return (
            order.order_ref.startswith(self.cfg.order_ref_prefix)
            and int(order.client_id) == int(self.cfg.client_id)
        )

    def _tag_orders(self, orders: list[OrderRecord]) -> list[OrderRecord]:
        tagged: list[OrderRecord] = []
        for order in orders:
            tagged.append(
                OrderRecord(
                    order_id=order.order_id,
                    perm_id=order.perm_id,
                    client_id=order.client_id,
                    order_ref=order.order_ref,
                    symbol=order.symbol.upper(),
                    side=order.side.upper(),
                    order_type=order.order_type.upper(),
                    qty=order.qty,
                    filled_qty=order.filled_qty,
                    remaining_qty=order.remaining_qty,
                    limit_price=order.limit_price,
                    stop_price=order.stop_price,
                    tif=order.tif.upper(),
                    status=order.status,
                    parent_id=order.parent_id,
                    is_bot_order=self._is_bot_order(order),
                    avg_fill_price=order.avg_fill_price,
                    commission=order.commission,
                )
            )
        return tagged

    def get_open_orders(self, symbol: Optional[str] = None, *, bot_only: bool = False) -> List[dict]:
        orders = self._tag_orders(self.transport.fetch_open_orders())
        target = symbol.strip().upper().replace("-", ".") if symbol else None
        out = []
        for order in orders:
            if target and order.symbol != target:
                continue
            if bot_only and not order.is_bot_order:
                continue
            out.append(order.to_dict())
        return out

    def get_pending_buy_symbols(self) -> set[str]:
        orders = self._tag_orders(self.transport.fetch_open_orders())
        return {order.symbol for order in orders if order.side == "BUY"}

    def get_filled_orders(self, after: Optional[datetime] = None, limit: int = 100) -> List[dict]:
        fills = self.transport.fetch_executions(after=after)
        for fill in fills:
            self._ingest_fill(fill)
        return [
            {
                "exec_id": f.exec_id,
                "order_id": f.order_id,
                "perm_id": f.perm_id,
                "order_ref": f.order_ref,
                "symbol": f.symbol,
                "side": f.side.lower(),
                "qty": f.qty,
                "price": f.price,
                "commission": f.commission,
                "currency": f.currency,
                "time_utc": f.time_utc.isoformat(),
            }
            for f in fills[: int(limit)]
        ]

    def cancel_orders_and_wait(
        self,
        symbol: str,
        timeout: float = 15.0,
        *,
        include_manual: bool = False,
        poll_interval: float = 0.2,
    ) -> bool:
        self._require_write_allowed(is_new_entry=False)
        target = symbol.strip().upper().replace("-", ".")
        orders = self._tag_orders(self.transport.fetch_open_orders())
        to_cancel = [
            o for o in orders if o.symbol == target and (include_manual or o.is_bot_order)
        ]
        if not to_cancel:
            return True
        cancel_ids = {o.order_id for o in to_cancel}
        for order in to_cancel:
            self.transport.cancel_order(order.order_id)
            if order.order_ref and self.ledger.get_order(order.order_ref) is not None:
                self.ledger.mark_cancelled(order.order_ref, "Cancelled by bot")

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remaining = {
                o.order_id for o in self.transport.fetch_open_orders() if o.order_id in cancel_ids
            }
            if not remaining:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

    def close_position(self, symbol: str) -> Optional[OrderSubmitResult]:
        self._require_write_allowed(is_new_entry=False)
        target = symbol.strip().upper().replace("-", ".")
        positions = self.get_open_positions()
        pos = positions.get(target)
        if pos is None or float(pos.get("qty", 0.0)) <= 0:
            return None
        if not self.cancel_orders_and_wait(target):
            raise BrokerError(f"Could not cancel existing bot orders for {target} before closing position")
        qty = float(pos["qty"])
        contract = self.resolve_contract(target)
        clean_qty = int(round(qty)) if is_whole_qty(qty) else floor_qty(qty)
        leg = self._submit_leg_with_ledger(
            kind="CLOSE",
            contract=contract,
            side="SELL",
            order_type="MKT",
            qty=clean_qty,
            tif="DAY",
            transmit=True,
        )
        return OrderSubmitResult(
            order_id=leg.order_id,
            order_ref=leg.order_ref,
            symbol=target,
            side="SELL",
            qty=float(clean_qty),
            status="SUBMITTED",
        )

    def close_all_positions(self) -> list[OrderSubmitResult]:
        self._require_write_allowed(is_new_entry=False)
        results: list[OrderSubmitResult] = []
        positions = self.get_open_positions()
        for sym in sorted(positions):
            res = self.close_position(sym)
            if res is not None:
                results.append(res)
        return results
