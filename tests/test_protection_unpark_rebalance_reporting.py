"""Tests for RAM-light imports, stop audit/cooldown, auto BIL unpark, multi-step rebalance, and reporting."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from ibkr_bot import profit_report, trade_journal
from ibkr_bot.bot import IBKRTradingBot
from ibkr_bot.broker_interface import FillRecord, OrderRecord, PositionInfo
from ibkr_bot.config import Config
from ibkr_bot.ibkr_client import IBKRBroker, OrderLegSpec
from ibkr_bot.ledger import OrderLedger
from ibkr_bot.telegram import handle as telegram_handle
from tests.test_ibkr_adapter import FakeIBKRTransport


def _synthetic_ohlcv(start_price: float, drift: float, n: int = 270) -> pd.DataFrame:
    idx = pd.date_range("2025-06-01", periods=n, freq="B")
    steps = np.arange(n, dtype=float)
    closes = start_price * np.exp(drift * steps + 0.008 * np.sin(steps / 5.0))
    return pd.DataFrame(
        {
            "open": closes * 0.998,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(n, 1_000_000.0),
        },
        index=idx,
    )


def test_lightweight_services_do_not_import_numpy_or_pandas():
    code = (
        "import sys; "
        "import ibkr_bot.screen_auth, ibkr_bot.telegram, ibkr_bot.config, ibkr_bot.trade_journal, ibkr_bot.profit_report; "
        "assert 'numpy' not in sys.modules, 'numpy eagerly imported!'; "
        "assert 'pandas' not in sys.modules, 'pandas eagerly imported!'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


def test_protective_stop_restore_consolidation_and_stop_cooldown(tmp_path: Path):
    cfg = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "false",
            "IBKR_ACCOUNT": "DUR123456",
            "STRATEGY": "portfolio",
            "TRADING_SYMBOLS": "SPY,QQQ,NVDA,JPM",
            "PORTFOLIO_TOP_K": "2",
            "CASH_PER_TRADE_PERCENT": "20",
            "DISASTER_STOP_PERCENT": "15",
            "PORTFOLIO_STOP_COOLDOWN_DAYS": "20",
        },
        runtime_root=tmp_path,
    )
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("JPM", 0.002)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    # Hold NVDA (missing stop!), JPM (2 fragmented stops!), and BIL (parking -> must NEVER get a stop!)
    tr.positions = [
        PositionInfo("NVDA", 10.0, 150.0, 160.0, 1600.0, 100.0, 0.066),
        PositionInfo("JPM", 12.0, 180.0, 190.0, 2280.0, 120.0, 0.055),
        PositionInfo("BIL", 50.0, 91.5, 91.5, 4575.0, 0.0, 0.0),
    ]
    tr.open_orders = [
        OrderRecord(11, 1101, 10, "IBKRBOT:PAPER:STOP:JPM:a", "JPM", "SELL", "STP", 5.0, 0.0, 5.0, None, 153.0, "GTC", "Submitted"),
        OrderRecord(12, 1102, 10, "IBKRBOT:PAPER:STOP:JPM:b", "JPM", "SELL", "STP", 7.0, 0.0, 7.0, None, 153.0, "GTC", "Submitted"),
    ]

    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: fixed_now)
    broker.connect()
    bot = IBKRTradingBot(cfg, broker=broker, ledger=ledger, now_fn=lambda: fixed_now)
    try:
        report1 = bot.run_once()
        actions = {(o["action"], o["symbol"], o["qty"]) for o in report1.submitted_orders}
        # NVDA missing stop restored (10 shares), JPM fragmented stops consolidated (12 shares), BIL untouched!
        assert ("PROTECTIVE_STOP", "NVDA", 10.0) in actions
        assert ("CONSOLIDATE_STOP", "JPM", 12.0) in actions
        assert not any(o["symbol"] == "BIL" and "STOP" in o["action"] for o in report1.submitted_orders)
        assert 11 in tr.cancelled_ids and 12 in tr.cancelled_ids

        # Cycle 2: NVDA stopped out externally (vanishes from broker positions)
        tr.positions = [p for p in tr.positions if p.symbol != "NVDA"]
        bot.run_once()
        assert "NVDA" in bot.state.stop_cooldowns
        entries = trade_journal.read_recent(bot.journal_dir, symbol="NVDA", limit=5)
        assert any(e["action"] == "STOP_EXIT" for e in entries)
    finally:
        bot.close()
        ledger.close()


class _AutoFillParkTransport(FakeIBKRTransport):
    """Fake transport that immediately fills PARKSELL orders and credits settled USD."""

    def place_order(self, leg: OrderLegSpec) -> None:
        super().place_order(leg)
        if leg.side == "SELL" and leg.contract.symbol == "BIL":
            px = self.prices.get("BIL", 91.5)
            proceeds = leg.qty * px
            self.usd_cash += proceeds
            self.settled_usd += proceeds
            self.fills.append(
                FillRecord(
                    exec_id=f"EXEC-PARK-{leg.order_id}",
                    order_id=leg.order_id,
                    perm_id=leg.order_id + 10000,
                    order_ref=leg.order_ref,
                    symbol="BIL",
                    side="SELL",
                    qty=leg.qty,
                    price=px,
                    time_utc=datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc),
                )
            )
            self.positions = [
                PositionInfo("BIL", p.qty - leg.qty, p.avg_entry_price, p.current_price, (p.qty - leg.qty) * px, 0.0, 0.0)
                if p.symbol == "BIL" and p.qty > leg.qty
                else p
                for p in self.positions
                if not (p.symbol == "BIL" and p.qty <= leg.qty)
            ]
            self.open_orders = [o for o in self.open_orders if o.order_id != leg.order_id]


def test_automatic_bil_unpark_before_strategy_buy(tmp_path: Path):
    cfg = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "false",
            "IBKR_ACCOUNT": "DUR123456",
            "STRATEGY": "portfolio",
            "TRADING_SYMBOLS": "SPY,NVDA",
            "PORTFOLIO_TOP_K": "1",
            "CASH_PER_TRADE_PERCENT": "20",
            "CASH_PARKING_SYMBOL": "BIL",
        },
        runtime_root=tmp_path,
    )
    # Only $200 USD free, but 500 shares of BIL (~$45,750) parked!
    tr = _AutoFillParkTransport(
        managed_accounts={"DUR123456"}, usd_cash=200.0, settled_usd=200.0, equity=46_000.0
    )
    tr.positions = [PositionInfo("BIL", 500.0, 91.5, 91.5, 45750.0, 0.0, 0.0)]
    tr.bars["SPY"] = _synthetic_ohlcv(100.0, 0.002, 270)
    tr.bars["NVDA"] = _synthetic_ohlcv(100.0, 0.003, 270)

    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: fixed_now)
    broker.connect()
    bot = IBKRTradingBot(cfg, broker=broker, ledger=ledger, now_fn=lambda: fixed_now)
    try:
        report = bot.run_once()
        actions = [o["action"] for o in report.submitted_orders]
        assert "PARK_SELL" in actions
        assert "BUY" in actions
        # Park sell happened BEFORE strategy buy
        assert actions.index("PARK_SELL") < actions.index("BUY")
        unpark_logs = trade_journal.read_recent(bot.journal_dir, symbol="BIL", limit=5)
        assert any(e["action"] == "UNPARK" for e in unpark_logs)
    finally:
        bot.close()
        ledger.close()


def test_multistep_rebalance_sells_first_and_retries_next_cycle(tmp_path: Path):
    cfg = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "false",
            "IBKR_ACCOUNT": "DUR123456",
            "STRATEGY": "portfolio",
            "TRADING_SYMBOLS": "SPY,NVDA,XOM",
            "PORTFOLIO_TOP_K": "1",
            "CASH_PER_TRADE_PERCENT": "20",
        },
        runtime_root=tmp_path,
    )
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    tr.bars["SPY"] = _synthetic_ohlcv(100.0, 0.002, 270)
    tr.bars["NVDA"] = _synthetic_ohlcv(100.0, 0.003, 270)
    tr.bars["XOM"] = _synthetic_ohlcv(100.0, -0.002, 270)  # falling -> outside target
    tr.positions = [PositionInfo("XOM", 10.0, 100.0, 80.0, 800.0, -200.0, -0.20)]

    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: fixed_now)
    broker.connect()
    bot = IBKRTradingBot(cfg, broker=broker, ledger=ledger, now_fn=lambda: fixed_now)
    try:
        # Block XOM close via same-day guard in cycle 1 -> sells_pending keeps XOM, NVDA NOT bought yet!
        bot.same_day_guard.record_buy("XOM", date(2026, 12, 2))
        report1 = bot.run_once()
        assert report1.rebalance_target == ["NVDA"]
        assert bot.state.rebalance["sell_pending"] == ["XOM"]
        assert not any(o["symbol"] == "NVDA" and o["action"] == "BUY" for o in report1.submitted_orders)

        # Clear same-day guard -> cycle 2 sells XOM first, then buys NVDA!
        bot.same_day_guard.bought.clear()
        report2 = bot.run_once()
        actions = [(o["action"], o["symbol"]) for o in report2.submitted_orders]
        assert ("SELL", "XOM") in actions
        assert ("BUY", "NVDA") in actions
        assert actions.index(("SELL", "XOM")) < actions.index(("BUY", "NVDA"))
        assert bot.state.rebalance["sell_pending"] == []
        assert "NVDA" in bot.state.rebalance["bought"]
    finally:
        bot.close()
        ledger.close()


def test_telegram_why_kar_and_sirket_commands(tmp_path: Path):
    journal_dir = tmp_path / "trades"
    trade_journal.record_trade(
        journal_dir,
        action="BUY",
        symbol="NVDA",
        reason="Monthly rebalance v5-S momentum entry",
        qty=5,
        price=150.0,
        when=datetime(2026, 12, 2, 15, 30, tzinfo=timezone.utc),
    )

    eq_file = tmp_path / "equity_history.jsonl"
    eq_file.write_text(
        "\n".join(
            [
                json.dumps({"date": "2026-10-31", "equity": 100000.0}),
                json.dumps({"date": "2026-11-29", "equity": 103000.0}),
                json.dumps({"date": "2026-12-01", "equity": 104000.0}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    snap_file = tmp_path / "snapshot.json"
    snap_file.write_text(json.dumps({"account": {"equity": 105000.0}}), encoding="utf-8")

    # /why
    why_reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/why NVDA"},
        "1",
        "DUR123456",
        journal_dir=journal_dir,
    )
    assert "NVDA" in why_reply and "v5-S momentum" in why_reply

    # /kar
    kar_reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/kar"},
        "1",
        "DUR123456",
        snapshot_path=snap_file,
        equity_history_path=eq_file,
    )
    assert "105,000.00" in kar_reply and "+$5,000.00" in kar_reply

    # /sirket
    sirket_reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/sirket NVDA"},
        "1",
        "DUR123456",
    )
    assert "NVDA" in sirket_reply and "Bilgi Teknolojisi" in sirket_reply
