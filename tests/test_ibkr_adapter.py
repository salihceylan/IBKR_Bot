"""Offline IBKRBroker adapter tests using an injectable FakeIBKRTransport."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import pytest

from ibkr_bot.broker_interface import (
    AccountMismatchError,
    ContractSpec,
    FillRecord,
    InsufficientUsdError,
    NotSupportedError,
    OrderRecord,
    PositionInfo,
    ReadOnlyModeError,
    UncertainOrderError,
    from_ibkr_symbol,
    to_ibkr_symbol,
)
from ibkr_bot.config import Config
from ibkr_bot.ibkr_client import IBKRBroker, OrderLegSpec
from ibkr_bot.ledger import OrderLedger


class FakeIBKRTransport:
    def __init__(
        self,
        *,
        managed_accounts: set[str] | None = None,
        usd_cash: float = 10_000.0,
        settled_usd: float | None = None,
        try_cash: float = 0.0,
        equity: float = 10_000.0,
    ):
        self.managed_accounts = managed_accounts if managed_accounts is not None else {"DU1234567"}
        self.connected = False
        self.market_data_type = None
        self._next_id = 100
        self.usd_cash = usd_cash
        self.settled_usd = usd_cash if settled_usd is None else settled_usd
        self.try_cash = try_cash
        self.equity = equity
        self.positions: list[PositionInfo] = []
        self.open_orders: list[OrderRecord] = []
        self.fills: list[FillRecord] = []
        self.placed_legs: list[OrderLegSpec] = []
        self.cancelled_ids: list[int] = []
        self.events: list[dict] = []
        self.prices: dict[str, float] = {"AAPL": 200.0, "MSFT": 400.0, "BRK.B": 450.0, "BIL": 91.5, "SPY": 500.0}
        self.bars: dict[str, pd.DataFrame] = {}
        self.fail_next_place_order: Optional[Exception] = None
        self.client_id = 10

    def connect(self, host: str, port: int, client_id: int, timeout: float = 10.0):
        self.connected = True
        self.client_id = client_id
        return set(self.managed_accounts), self._next_id

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def set_market_data_type(self, data_type: int) -> None:
        self.market_data_type = data_type

    def next_order_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def resolve_contract(self, symbol: str) -> ContractSpec:
        clean = symbol.strip().upper().replace("-", ".")
        con_id = abs(hash(clean)) % 900000 + 1000
        return ContractSpec(symbol=clean, con_id=con_id, ibkr_symbol=to_ibkr_symbol(clean))

    def fetch_account_summary(self, account: str) -> dict:
        return {
            "USD": {
                "NetLiquidation": str(self.equity),
                "BuyingPower": str(self.equity),
                "TotalCashValue": str(self.usd_cash),
                "SettledCash": str(self.settled_usd),
            },
            "TRY": {
                "TotalCashValue": str(self.try_cash),
            },
        }

    def fetch_positions(self, account: str) -> list[PositionInfo]:
        return list(self.positions)

    def fetch_open_orders(self) -> list[OrderRecord]:
        return list(self.open_orders)

    def fetch_executions(self, after: Optional[datetime] = None) -> list[FillRecord]:
        return list(self.fills)

    def fetch_historical_bars(self, contract: ContractSpec, timeframe: str, limit: int) -> pd.DataFrame:
        if contract.symbol in self.bars:
            return self.bars[contract.symbol].tail(limit)
        price = self.prices.get(contract.symbol, 100.0)
        idx = pd.date_range("2026-01-01", periods=10, freq="B")
        return pd.DataFrame(
            {"open": price, "high": price * 1.01, "low": price * 0.99, "close": price, "volume": 1000.0},
            index=idx,
        )

    def fetch_latest_price(self, contract: ContractSpec) -> Optional[float]:
        return self.prices.get(contract.symbol)

    def place_order(self, leg: OrderLegSpec) -> None:
        if self.fail_next_place_order is not None:
            exc = self.fail_next_place_order
            self.fail_next_place_order = None
            raise exc
        self.placed_legs.append(leg)
        self.open_orders.append(
            OrderRecord(
                order_id=leg.order_id,
                perm_id=leg.order_id + 10000,
                client_id=self.client_id,
                order_ref=leg.order_ref,
                symbol=leg.contract.symbol,
                side=leg.side,
                order_type=leg.order_type,
                qty=leg.qty,
                filled_qty=0.0,
                remaining_qty=leg.qty,
                limit_price=leg.limit_price,
                stop_price=leg.stop_price,
                tif=leg.tif,
                status="Submitted",
                parent_id=leg.parent_id,
            )
        )

    def cancel_order(self, order_id: int) -> None:
        self.cancelled_ids.append(order_id)
        self.open_orders = [o for o in self.open_orders if o.order_id != order_id]

    def drain_events(self) -> list[dict]:
        out = list(self.events)
        self.events.clear()
        return out


def _make_broker(tmp_path: Path, *, read_only: bool = False, transport: FakeIBKRTransport | None = None, fractionable=()):
    env = {
        "IBKR_PAPER": "true",
        "IBKR_READ_ONLY": "true" if read_only else "false",
        "IBKR_ACCOUNT": "DU1234567",
        "IBKR_PORT": "4002",
        "IBKR_CLIENT_ID": "10",
        "IBKR_ESTIMATED_FEE_USD": "2.0",
    }
    cfg = Config.from_env(env, runtime_root=tmp_path)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    tr = transport or FakeIBKRTransport()
    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)  # 11:00 ET (market open)
    broker = IBKRBroker(
        cfg,
        ledger=ledger,
        transport=tr,
        now_fn=lambda: fixed_now,
        fractionable_symbols=fractionable,
    )
    return broker, tr, ledger


def test_symbol_normalization():
    assert to_ibkr_symbol("BRK.B") == "BRK B"
    assert to_ibkr_symbol("BRK-B") == "BRK B"
    assert from_ibkr_symbol("BRK B") == "BRK.B"
    assert from_ibkr_symbol("AAPL") == "AAPL"


def test_account_mismatch_rejected_on_connect(tmp_path: Path):
    tr = FakeIBKRTransport(managed_accounts={"DU9999999"})
    broker, _, ledger = _make_broker(tmp_path, read_only=True, transport=tr)
    try:
        with pytest.raises(AccountMismatchError):
            broker.connect()
        assert tr.is_connected() is False
    finally:
        ledger.close()


def test_read_only_blocks_all_mutating_order_calls(tmp_path: Path):
    broker, tr, ledger = _make_broker(tmp_path, read_only=True)
    try:
        broker.connect()
        broker.get_latest_price("AAPL")
        with pytest.raises(ReadOnlyModeError):
            broker.submit_bracket_buy("AAPL", 1, 190.0, 220.0, reference_price=200.0)
        with pytest.raises(ReadOnlyModeError):
            broker.submit_oto_stop_buy("AAPL", 1, 170.0, reference_price=200.0)
        with pytest.raises(ReadOnlyModeError):
            broker.submit_protective_stop("AAPL", 1, 170.0)
        with pytest.raises(ReadOnlyModeError):
            broker.submit_park_buy("BIL", 1, reference_price=91.5)
        with pytest.raises(ReadOnlyModeError):
            broker.cancel_orders_and_wait("AAPL")
        with pytest.raises(ReadOnlyModeError):
            broker.close_position("AAPL")
        assert tr.placed_legs == []
    finally:
        ledger.close()


def test_spendable_usd_excludes_try_and_includes_fee_and_reserve(tmp_path: Path):
    # Plenty of TRY (1,000,000 TRY) but only $500 USD cash!
    tr = FakeIBKRTransport(usd_cash=500.0, settled_usd=500.0, try_cash=1_000_000.0, equity=30_000.0)
    broker, _, ledger = _make_broker(tmp_path, read_only=False, transport=tr)
    try:
        broker.connect()
        broker.get_latest_price("AAPL")
        # 2 * $200 + $2 fee = $402 <= $500 -> OK
        res = broker.submit_oto_stop_buy("AAPL", 2, 170.0, reference_price=200.0)
        assert res.qty == 2.0

        # 3 * $200 + $2 fee = $602 > $500 -> InsufficientUsdError despite 1M TRY!
        with pytest.raises(InsufficientUsdError):
            broker.submit_oto_stop_buy("AAPL", 3, 170.0, reference_price=200.0)
    finally:
        ledger.close()


def test_bracket_and_oto_transmit_flags_and_parent_child(tmp_path: Path):
    broker, tr, ledger = _make_broker(tmp_path, read_only=False)
    try:
        broker.connect()
        broker.get_latest_price("BRK.B")
        res = broker.submit_bracket_buy("BRK.B", 2, 430.0, 490.0, reference_price=450.0)
        assert len(tr.placed_legs) == 3
        parent, tp, sl = tr.placed_legs
        assert parent.contract.ibkr_symbol == "BRK B"
        assert parent.transmit is False
        assert tp.transmit is False and tp.parent_id == parent.order_id and tp.order_type == "LMT"
        assert sl.transmit is True and sl.parent_id == parent.order_id and sl.order_type == "STP"
        assert res.child_order_ids == (tp.order_id, sl.order_id)
    finally:
        ledger.close()


def test_disconnect_mid_order_blocks_second_order_and_partial_fill_protection(tmp_path: Path):
    broker, tr, ledger = _make_broker(tmp_path, read_only=False)
    try:
        broker.connect()
        broker.get_latest_price("MSFT")
        tr.fail_next_place_order = ConnectionResetError("socket dropped mid-send")
        with pytest.raises(UncertainOrderError):
            broker.submit_oto_stop_buy("MSFT", 10, 340.0, reference_price=400.0)

        assert ledger.has_uncertain_order("MSFT") is True
        # Retrying MUST NOT place a second order!
        with pytest.raises(Exception):
            broker.submit_oto_stop_buy("MSFT", 10, 340.0, reference_price=400.0)
        assert len(tr.placed_legs) == 0

        # Reconcile partial fill of 4 out of 10 shares
        unc = ledger.list_uncertain_orders("MSFT")[0]
        tr.fills.append(
            FillRecord(
                exec_id="EXEC-PART-1",
                order_id=100,
                perm_id=10100,
                order_ref=unc.order_ref,
                symbol="MSFT",
                side="BUY",
                qty=4.0,
                price=400.0,
                time_utc=datetime(2026, 12, 2, 16, 1, tzinfo=timezone.utc),
            )
        )
        tr.open_orders.append(
            OrderRecord(
                order_id=100,
                perm_id=10100,
                client_id=10,
                order_ref=unc.order_ref,
                symbol="MSFT",
                side="BUY",
                order_type="MKT",
                qty=10.0,
                filled_qty=4.0,
                remaining_qty=6.0,
                limit_price=None,
                stop_price=None,
                tif="DAY",
                status="Submitted",
            )
        )
        broker.reconcile()
        assert ledger.has_uncertain_order("MSFT") is False

        # Partial fill protective stop protects ONLY 4 actual filled shares (not 10!)
        stop_res = broker.submit_protective_stop_for_filled(unc.order_ref, 340.0)
        assert stop_res is not None
        assert stop_res.qty == 4.0
        assert tr.placed_legs[-1].qty == 4
    finally:
        ledger.close()


def test_manual_orders_not_cancelled_by_bot(tmp_path: Path):
    broker, tr, ledger = _make_broker(tmp_path, read_only=False)
    try:
        broker.connect()
        broker.get_latest_price("AAPL")
        # Add a manual order (client_id=0, no bot orderRef) and a bot order
        tr.open_orders.append(
            OrderRecord(
                order_id=55,
                perm_id=5555,
                client_id=0,
                order_ref="",
                symbol="AAPL",
                side="SELL",
                order_type="LMT",
                qty=5.0,
                filled_qty=0.0,
                remaining_qty=5.0,
                limit_price=250.0,
                stop_price=None,
                tif="GTC",
                status="Submitted",
            )
        )
        bot_order = broker.submit_protective_stop("AAPL", 3, 170.0)
        assert broker.cancel_orders_and_wait("AAPL") is True
        assert bot_order.order_id in tr.cancelled_ids
        assert 55 not in tr.cancelled_ids
        remaining = broker.get_open_orders("AAPL")
        assert len(remaining) == 1
        assert remaining[0]["order_id"] == 55
        assert remaining[0]["is_bot_order"] is False
    finally:
        ledger.close()


def test_fractional_unsupported_fails_closed_and_schedule_checks(tmp_path: Path):
    broker, _, ledger = _make_broker(tmp_path, read_only=False)
    try:
        broker.connect()
        broker.get_latest_price("AAPL")
        assert broker.is_fractionable("AAPL") is False
        with pytest.raises(NotSupportedError):
            broker.submit_fractional_buy("AAPL", 0.5, reference_price=200.0)
        with pytest.raises(NotSupportedError):
            broker.submit_day_stop("AAPL", 0.5, 170.0)

        # Holiday & early close schedule checks
        assert broker.get_session(date(2026, 12, 25)).is_trading_day is False
        early = broker.get_session(date(2026, 11, 27))
        assert early.is_trading_day is True and early.is_early_close is True and early.close_et == "13:00"
        normal = broker.get_session(date(2026, 12, 2))
        assert normal.is_trading_day is True and normal.is_early_close is False and normal.close_et == "16:00"
    finally:
        ledger.close()


def test_unfinished_today_daily_bar_is_dropped_during_open_session(tmp_path: Path):
    tr = FakeIBKRTransport()
    # fixed_now in _make_broker is 2026-12-02 11:00 ET (session open -> 2026-12-02 bar is unfinished!)
    idx = pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02"])
    tr.bars["SPY"] = pd.DataFrame(
        {"open": [730, 735, 739], "high": [736, 740, 742], "low": [729, 733, 737], "close": [735, 738, 740], "volume": [100, 100, 50]},
        index=idx,
    )
    broker, _, ledger = _make_broker(tmp_path, read_only=True, transport=tr)
    try:
        broker.connect()
        df = broker.get_historical_bars("SPY", timeframe="1Day", limit=270)
        assert len(df) == 2
        assert str(df.index[-1])[:10] == "2026-12-01"
    finally:
        ledger.close()


def test_stale_disconnected_event_does_not_poison_live_connection(tmp_path: Path):
    tr = FakeIBKRTransport()
    tr.events.append({"type": "disconnected"})
    broker, _, ledger = _make_broker(tmp_path, read_only=True, transport=tr)
    try:
        broker.connect()
        assert tr.is_connected() is True
        assert broker.readiness.connected is True
        assert broker.readiness.account_verified is True
        tr.events.append({"type": "disconnected"})
        broker.reconcile()
        assert broker.readiness.connected is True
        assert broker.readiness.account_verified is True
    finally:
        ledger.close()
