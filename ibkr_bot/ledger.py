"""Persistent SQLite order ledger with single-writer lock and idempotent execution tracking.

Guarantees:
1. Single-writer lock prevents two processes from mutating the same (mode, account) ledger.
2. Trade intent + unique orderRef are persisted BEFORE any broker submission.
3. Duplicate executions (same execId) are processed exactly once.
4. Late commission reports attach to the matching execution without duplicating fills.
5. Uncertain orders block any second order for the same symbol until explicitly reconciled.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .broker_interface import FillRecord, OrderRecord, UncertainOrderError


ACTIVE_STATUSES = frozenset({"INTENT", "SUBMITTED", "PARTIAL", "UNCERTAIN"})
TERMINAL_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class WriterLockError(RuntimeError):
    """Raised when another writer already holds the exclusive ledger lock."""


class SingleWriterLock:
    """Cross-platform non-blocking exclusive file lock for a single bot writer."""

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self._fd: Optional[int] = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - Linux/POSIX server path
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            self._fd = fd
        except OSError as exc:
            os.close(fd)
            raise WriterLockError(f"Another IBKR bot writer already holds lock: {self.lock_path}") from exc

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - Linux/POSIX server path
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "SingleWriterLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


@dataclass(frozen=True)
class LedgerOrder:
    order_ref: str
    account: str
    mode: str
    client_id: int
    order_id: int
    perm_id: int
    con_id: int
    symbol: str
    side: str
    order_type: str
    qty: float
    limit_price: Optional[float]
    stop_price: Optional[float]
    tif: str
    parent_order_ref: Optional[str]
    status: str
    filled_qty: float
    avg_fill_price: float
    commission: float
    notes: str
    created_at: str
    updated_at: str


class OrderLedger:
    """SQLite-backed order intent, execution, and commission ledger."""

    def __init__(
        self,
        db_path: Path,
        *,
        lock_path: Optional[Path] = None,
        acquire_lock: bool = True,
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = SingleWriterLock(lock_path or self.db_path.with_suffix(".lock"))
        if acquire_lock:
            self._lock.acquire()
        try:
            self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=FULL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()
        except Exception:
            self._lock.release()
            raise

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_ref TEXT PRIMARY KEY,
                account TEXT NOT NULL,
                mode TEXT NOT NULL,
                client_id INTEGER NOT NULL,
                order_id INTEGER NOT NULL DEFAULT 0,
                perm_id INTEGER NOT NULL DEFAULT 0,
                con_id INTEGER NOT NULL DEFAULT 0,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                qty REAL NOT NULL,
                limit_price REAL,
                stop_price REAL,
                tif TEXT NOT NULL DEFAULT 'DAY',
                parent_order_ref TEXT,
                status TEXT NOT NULL,
                filled_qty REAL NOT NULL DEFAULT 0.0,
                avg_fill_price REAL NOT NULL DEFAULT 0.0,
                commission REAL NOT NULL DEFAULT 0.0,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_orders_symbol_status ON orders(symbol, status);
            CREATE INDEX IF NOT EXISTS idx_orders_order_id ON orders(order_id);
            CREATE INDEX IF NOT EXISTS idx_orders_perm_id ON orders(perm_id);

            CREATE TABLE IF NOT EXISTS executions (
                exec_id TEXT PRIMARY KEY,
                order_ref TEXT NOT NULL,
                order_id INTEGER NOT NULL DEFAULT 0,
                perm_id INTEGER NOT NULL DEFAULT 0,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                qty REAL NOT NULL,
                price REAL NOT NULL,
                commission REAL NOT NULL DEFAULT 0.0,
                currency TEXT NOT NULL DEFAULT 'USD',
                executed_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY(order_ref) REFERENCES orders(order_ref)
            );
            CREATE INDEX IF NOT EXISTS idx_executions_order_ref ON executions(order_ref);
            """
        )

    def close(self) -> None:
        try:
            self._conn.close()
        finally:
            self._lock.release()

    def __enter__(self) -> "OrderLedger":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    @staticmethod
    def new_order_ref(prefix: str, kind: str, symbol: str) -> str:
        clean_sym = "".join(ch for ch in symbol.upper() if ch.isalnum())[:12] or "SYM"
        clean_kind = "".join(ch for ch in kind.upper() if ch.isalnum())[:12] or "ORD"
        return f"{prefix}{clean_kind}:{clean_sym}:{uuid.uuid4().hex[:10]}"

    def check_writable(self) -> bool:
        try:
            self._conn.execute("BEGIN IMMEDIATE;")
            self._conn.execute("ROLLBACK;")
            return True
        except sqlite3.Error:
            return False

    def has_uncertain_order(self, symbol: Optional[str] = None) -> bool:
        if symbol is None:
            row = self._conn.execute("SELECT 1 FROM orders WHERE status = 'UNCERTAIN' LIMIT 1").fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM orders WHERE status = 'UNCERTAIN' AND symbol = ? LIMIT 1",
                (symbol.upper(),),
            ).fetchone()
        return row is not None

    def list_uncertain_orders(self, symbol: Optional[str] = None) -> list[LedgerOrder]:
        if symbol is None:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status = 'UNCERTAIN' ORDER BY created_at ASC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status = 'UNCERTAIN' AND symbol = ? ORDER BY created_at ASC",
                (symbol.upper(),),
            ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def record_intent(
        self,
        *,
        order_ref: str,
        account: str,
        mode: str,
        client_id: int,
        symbol: str,
        side: str,
        order_type: str,
        qty: float,
        con_id: int = 0,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        tif: str = "DAY",
        parent_order_ref: Optional[str] = None,
        notes: str = "",
        allow_if_uncertain: bool = False,
    ) -> LedgerOrder:
        clean_sym = symbol.strip().upper()
        if not allow_if_uncertain and self.has_uncertain_order(clean_sym):
            raise UncertainOrderError(
                f"Blocked new order for {clean_sym}: an UNCERTAIN order already exists in ledger"
            )
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            self._conn.execute(
                """
                INSERT INTO orders (
                    order_ref, account, mode, client_id, order_id, perm_id, con_id,
                    symbol, side, order_type, qty, limit_price, stop_price, tif,
                    parent_order_ref, status, filled_qty, avg_fill_price, commission,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INTENT', 0.0, 0.0, 0.0, ?, ?, ?)
                """,
                (
                    order_ref,
                    account,
                    mode,
                    int(client_id),
                    int(con_id),
                    clean_sym,
                    side.upper(),
                    order_type.upper(),
                    float(qty),
                    limit_price,
                    stop_price,
                    tif.upper(),
                    parent_order_ref,
                    notes,
                    now,
                    now,
                ),
            )
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise
        order = self.get_order(order_ref)
        assert order is not None
        return order

    def mark_submitted(self, order_ref: str, *, order_id: int, perm_id: int = 0) -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE orders
            SET order_id = ?, perm_id = CASE WHEN ? > 0 THEN ? ELSE perm_id END,
                status = CASE WHEN status IN ('INTENT', 'UNCERTAIN') THEN 'SUBMITTED' ELSE status END,
                updated_at = ?
            WHERE order_ref = ?
            """,
            (int(order_id), int(perm_id), int(perm_id), now, order_ref),
        )

    def mark_uncertain(self, order_ref: str, reason: str) -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE orders
            SET status = 'UNCERTAIN',
                notes = CASE WHEN notes = '' THEN ? ELSE notes || '; ' || ? END,
                updated_at = ?
            WHERE order_ref = ? AND status NOT IN ('FILLED', 'CANCELLED', 'REJECTED')
            """,
            (reason, reason, now, order_ref),
        )

    def mark_rejected(self, order_ref: str, reason: str = "") -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE orders
            SET status = 'REJECTED',
                notes = CASE WHEN ? = '' THEN notes WHEN notes = '' THEN ? ELSE notes || '; ' || ? END,
                updated_at = ?
            WHERE order_ref = ? AND status != 'FILLED'
            """,
            (reason, reason, reason, now, order_ref),
        )

    def mark_cancelled(self, order_ref: str, reason: str = "") -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            UPDATE orders
            SET status = CASE WHEN filled_qty > 0 AND filled_qty + 1e-9 >= qty THEN 'FILLED' ELSE 'CANCELLED' END,
                notes = CASE WHEN ? = '' THEN notes WHEN notes = '' THEN ? ELSE notes || '; ' || ? END,
                updated_at = ?
            WHERE order_ref = ?
            """,
            (reason, reason, reason, now, order_ref),
        )

    def record_execution(
        self,
        *,
        exec_id: str,
        order_ref: str,
        order_id: int,
        perm_id: int,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        executed_at: str,
        commission: float = 0.0,
        currency: str = "USD",
    ) -> bool:
        """Record an execution idempotently. Returns True if new, False if duplicate execId."""
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO executions (
                    exec_id, order_ref, order_id, perm_id, symbol, side,
                    qty, price, commission, currency, executed_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exec_id,
                    order_ref,
                    int(order_id),
                    int(perm_id),
                    symbol.strip().upper(),
                    side.upper(),
                    float(qty),
                    float(price),
                    float(commission),
                    currency.upper(),
                    executed_at,
                    now,
                ),
            )
            inserted = cur.rowcount == 1
            if inserted:
                self._recompute_order_totals(order_ref, order_id=order_id, perm_id=perm_id, now=now)
            self._conn.execute("COMMIT;")
            return inserted
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

    def attach_commission(self, exec_id: str, commission: float, currency: str = "USD") -> bool:
        """Attach a late commission report to an existing execution and update order totals."""
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            row = self._conn.execute(
                "SELECT order_ref FROM executions WHERE exec_id = ?",
                (exec_id,),
            ).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK;")
                return False
            self._conn.execute(
                "UPDATE executions SET commission = ?, currency = ? WHERE exec_id = ?",
                (float(commission), currency.upper(), exec_id),
            )
            self._recompute_order_totals(row["order_ref"], now=now)
            self._conn.execute("COMMIT;")
            return True
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

    def _recompute_order_totals(
        self,
        order_ref: str,
        *,
        order_id: int = 0,
        perm_id: int = 0,
        now: str,
    ) -> None:
        order_row = self._conn.execute(
            "SELECT qty, status, order_id, perm_id FROM orders WHERE order_ref = ?",
            (order_ref,),
        ).fetchone()
        if order_row is None:
            return
        agg = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(qty), 0.0) AS total_qty,
                COALESCE(SUM(qty * price), 0.0) AS total_notional,
                COALESCE(SUM(commission), 0.0) AS total_comm
            FROM executions
            WHERE order_ref = ?
            """,
            (order_ref,),
        ).fetchone()
        filled_qty = float(agg["total_qty"])
        avg_price = float(agg["total_notional"]) / filled_qty if filled_qty > 0 else 0.0
        total_comm = float(agg["total_comm"])
        target_qty = float(order_row["qty"])

        new_status = order_row["status"]
        if filled_qty > 0:
            new_status = "FILLED" if filled_qty + 1e-9 >= target_qty else "PARTIAL"

        final_order_id = order_id if order_id > 0 else int(order_row["order_id"])
        final_perm_id = perm_id if perm_id > 0 else int(order_row["perm_id"])
        self._conn.execute(
            """
            UPDATE orders
            SET order_id = ?, perm_id = ?, filled_qty = ?, avg_fill_price = ?,
                commission = ?, status = ?, updated_at = ?
            WHERE order_ref = ?
            """,
            (final_order_id, final_perm_id, filled_qty, avg_price, total_comm, new_status, now, order_ref),
        )

    def reconcile_uncertain(
        self,
        *,
        open_orders: Iterable[OrderRecord],
        fills: Iterable[FillRecord],
    ) -> list[LedgerOrder]:
        """Reconcile UNCERTAIN orders against live open orders and executions.

        Returns any orders that STILL remain UNCERTAIN after reconciliation.
        """
        open_by_ref = {o.order_ref: o for o in open_orders if o.order_ref}
        open_by_id = {o.order_id: o for o in open_orders if o.order_id > 0}
        open_by_perm = {o.perm_id: o for o in open_orders if o.perm_id > 0}

        fills_list = list(fills)
        for unc in self.list_uncertain_orders():
            matched_fills = [
                f
                for f in fills_list
                if (f.order_ref and f.order_ref == unc.order_ref)
                or (unc.order_id > 0 and f.order_id == unc.order_id)
                or (unc.perm_id > 0 and f.perm_id == unc.perm_id)
            ]
            for fill in matched_fills:
                self.record_execution(
                    exec_id=fill.exec_id,
                    order_ref=unc.order_ref,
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

            refreshed = self.get_order(unc.order_ref)
            if refreshed is not None and refreshed.status == "FILLED":
                continue

            live_open = (
                open_by_ref.get(unc.order_ref)
                or (open_by_id.get(unc.order_id) if unc.order_id > 0 else None)
                or (open_by_perm.get(unc.perm_id) if unc.perm_id > 0 else None)
            )
            if live_open is not None:
                self.mark_submitted(unc.order_ref, order_id=live_open.order_id, perm_id=live_open.perm_id)

        return self.list_uncertain_orders()

    def get_order(self, order_ref: str) -> Optional[LedgerOrder]:
        row = self._conn.execute("SELECT * FROM orders WHERE order_ref = ?", (order_ref,)).fetchone()
        return self._row_to_order(row) if row is not None else None

    def find_by_order_id(self, order_id: int) -> Optional[LedgerOrder]:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE order_id = ? ORDER BY created_at DESC LIMIT 1",
            (int(order_id),),
        ).fetchone()
        return self._row_to_order(row) if row is not None else None

    def list_orders(self, *, status: Optional[str] = None, limit: int = 100) -> list[LedgerOrder]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status.upper(), int(limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def list_executions(self, order_ref: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM executions WHERE order_ref = ? ORDER BY executed_at ASC",
            (order_ref,),
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> LedgerOrder:
        return LedgerOrder(
            order_ref=row["order_ref"],
            account=row["account"],
            mode=row["mode"],
            client_id=int(row["client_id"]),
            order_id=int(row["order_id"]),
            perm_id=int(row["perm_id"]),
            con_id=int(row["con_id"]),
            symbol=row["symbol"],
            side=row["side"],
            order_type=row["order_type"],
            qty=float(row["qty"]),
            limit_price=float(row["limit_price"]) if row["limit_price"] is not None else None,
            stop_price=float(row["stop_price"]) if row["stop_price"] is not None else None,
            tif=row["tif"],
            parent_order_ref=row["parent_order_ref"],
            status=row["status"],
            filled_qty=float(row["filled_qty"]),
            avg_fill_price=float(row["avg_fill_price"]),
            commission=float(row["commission"]),
            notes=row["notes"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
