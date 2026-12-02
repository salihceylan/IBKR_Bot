"""Tests for persistent SQLite OrderLedger, single-writer lock, and ReadinessGate."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ibkr_bot.broker_interface import FillRecord, OrderRecord, UncertainOrderError
from ibkr_bot.ledger import OrderLedger, WriterLockError
from ibkr_bot.readiness import (
    ConnectionAction,
    IBKR_CODE_CONN_LOST,
    IBKR_CODE_CONN_RESTORED_DATA_LOST,
    IBKR_CODE_CONN_RESTORED_DATA_OK,
    IBKR_CODE_SOCKET_PORT_RESET,
    ReadinessGate,
    WatchdogPolicy,
)


def test_single_writer_lock_blocks_concurrent_writer(tmp_path: Path):
    db = tmp_path / "ledger.sqlite3"
    lock = tmp_path / "writer.lock"
    with OrderLedger(db, lock_path=lock):
        with pytest.raises(WriterLockError):
            OrderLedger(db, lock_path=lock)
    # After exit, lock is released and a new writer succeeds
    with OrderLedger(db, lock_path=lock) as ledger:
        assert ledger.check_writable() is True


def test_duplicate_execution_idempotency_and_late_commission(tmp_path: Path):
    with OrderLedger(tmp_path / "ledger.sqlite3") as ledger:
        ref = OrderLedger.new_order_ref("IBKRBOT:PAPER:", "BUY", "AAPL")
        ledger.record_intent(
            order_ref=ref,
            account="DU1234567",
            mode="paper",
            client_id=10,
            symbol="AAPL",
            side="BUY",
            order_type="MKT",
            qty=10,
            con_id=265598,
        )
        ledger.mark_submitted(ref, order_id=101, perm_id=5001)

        # Partial fill 4 shares @ $100
        assert ledger.record_execution(
            exec_id="EXEC-1",
            order_ref=ref,
            order_id=101,
            perm_id=5001,
            symbol="AAPL",
            side="BUY",
            qty=4,
            price=100.0,
            executed_at="2026-12-02T15:00:00+00:00",
        ) is True

        # Duplicate EXEC-1 must be ignored
        assert ledger.record_execution(
            exec_id="EXEC-1",
            order_ref=ref,
            order_id=101,
            perm_id=5001,
            symbol="AAPL",
            side="BUY",
            qty=4,
            price=100.0,
            executed_at="2026-12-02T15:00:00+00:00",
        ) is False

        partial = ledger.get_order(ref)
        assert partial is not None
        assert partial.status == "PARTIAL"
        assert partial.filled_qty == 4.0
        assert partial.avg_fill_price == 100.0

        # Late commission report attaches cleanly without altering filled_qty
        assert ledger.attach_commission("EXEC-1", 1.05, "USD") is True
        partial_after_comm = ledger.get_order(ref)
        assert partial_after_comm is not None
        assert partial_after_comm.filled_qty == 4.0
        assert pytest.approx(partial_after_comm.commission) == 1.05

        # Remaining 6 shares @ $102 -> FILLED with weighted average
        assert ledger.record_execution(
            exec_id="EXEC-2",
            order_ref=ref,
            order_id=101,
            perm_id=5001,
            symbol="AAPL",
            side="BUY",
            qty=6,
            price=102.0,
            executed_at="2026-12-02T15:00:05+00:00",
            commission=1.20,
        ) is True
        filled = ledger.get_order(ref)
        assert filled is not None
        assert filled.status == "FILLED"
        assert filled.filled_qty == 10.0
        assert pytest.approx(filled.avg_fill_price) == (4 * 100.0 + 6 * 102.0) / 10.0
        assert pytest.approx(filled.commission) == 2.25


def test_uncertain_order_blocks_duplicate_and_reconciles(tmp_path: Path):
    with OrderLedger(tmp_path / "ledger.sqlite3") as ledger:
        ref1 = OrderLedger.new_order_ref("IBKRBOT:PAPER:", "BUY", "MSFT")
        ledger.record_intent(
            order_ref=ref1,
            account="DU1234567",
            mode="paper",
            client_id=10,
            symbol="MSFT",
            side="BUY",
            order_type="MKT",
            qty=5,
        )
        ledger.mark_uncertain(ref1, "disconnect mid-send")
        assert ledger.has_uncertain_order("MSFT") is True

        # Second order for MSFT must be blocked (zero duplicate orders)
        ref2 = OrderLedger.new_order_ref("IBKRBOT:PAPER:", "BUY", "MSFT")
        with pytest.raises(UncertainOrderError):
            ledger.record_intent(
                order_ref=ref2,
                account="DU1234567",
                mode="paper",
                client_id=10,
                symbol="MSFT",
                side="BUY",
                order_type="MKT",
                qty=5,
            )

        # Reconcile with empty broker state -> remains UNCERTAIN
        still = ledger.reconcile_uncertain(open_orders=[], fills=[])
        assert len(still) == 1

        # Reconcile when matching fill appears -> resolved to FILLED
        fill = FillRecord(
            exec_id="EXEC-MSFT-1",
            order_id=202,
            perm_id=9002,
            order_ref=ref1,
            symbol="MSFT",
            side="BUY",
            qty=5.0,
            price=420.0,
            time_utc=datetime(2026, 12, 2, 15, 5, tzinfo=timezone.utc),
            commission=1.0,
        )
        still_after = ledger.reconcile_uncertain(open_orders=[], fills=[fill])
        assert still_after == []
        assert ledger.has_uncertain_order("MSFT") is False
        rec = ledger.get_order(ref1)
        assert rec is not None and rec.status == "FILLED"


def test_readiness_gate_and_ibkr_error_codes():
    t0 = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
    gate = ReadinessGate(
        expected_account="DU1234567",
        expected_mode="paper",
        data_stale_seconds=60,
        watchdog=WatchdogPolicy(max_attempts=2, base_delay_seconds=5.0),
    )

    ready, reasons = gate.can_place_new_orders(t0)
    assert ready is False
    assert "gateway_disconnected" in reasons

    # Fully bring online
    gate.mark_connected()
    assert gate.verify_account({"DU1234567"}) is True
    gate.mark_reconciled(cash=True, positions=True, orders=True, ledger_writable=True, uncertain_count=0)
    gate.mark_data_fresh(t0)
    assert gate.can_place_new_orders(t0) == (True, [])

    # Stale data blocks new entries
    ready_stale, reasons_stale = gate.can_place_new_orders(t0 + timedelta(seconds=61))
    assert ready_stale is False
    assert "market_data_stale" in reasons_stale

    # 1100: transient disconnect -> does NOT trigger manual login alert
    assert gate.handle_ibkr_error(IBKR_CODE_CONN_LOST, "Conn lost") == ConnectionAction.WAIT_TRANSIENT
    assert gate.watchdog.awaiting_manual_login is False
    assert gate.can_place_new_orders(t0)[0] is False

    # 1101: restored but data lost -> invalidates market data & requires reconcile
    assert gate.handle_ibkr_error(IBKR_CODE_CONN_RESTORED_DATA_LOST, "Data lost") == ConnectionAction.RESUBSCRIBE_AND_RECONCILE
    assert gate.is_data_fresh(t0) is False

    # 1102: restored with data intact -> keeps fresh data, still requires reconcile
    gate.mark_data_fresh(t0)
    assert gate.handle_ibkr_error(IBKR_CODE_CONN_RESTORED_DATA_OK, "Data ok") == ConnectionAction.RECONCILE
    assert gate.is_data_fresh(t0) is True
    assert "cash_not_synced" in gate.can_place_new_orders(t0)[1]

    # 1300: socket port reset -> bounded retries then await manual login
    assert gate.handle_ibkr_error(IBKR_CODE_SOCKET_PORT_RESET) == ConnectionAction.RECONNECT
    assert gate.handle_ibkr_error(IBKR_CODE_SOCKET_PORT_RESET) == ConnectionAction.RECONNECT
    assert gate.handle_ibkr_error(IBKR_CODE_SOCKET_PORT_RESET) == ConnectionAction.AWAIT_MANUAL_LOGIN
    assert gate.watchdog.awaiting_manual_login is True
