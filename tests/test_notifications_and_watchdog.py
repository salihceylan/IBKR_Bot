"""Tests for Telegram online/disconnect notifications, market open/close alerts,
trade alerts, snapshot watchdog, X11 window raise helper, and BotState compatibility."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from ibkr_bot.bot import IBKRTradingBot
from ibkr_bot.config import Config
from ibkr_bot.ibkr_client import IBKRBroker
from ibkr_bot.ledger import OrderLedger
from ibkr_bot.notifier import SnapshotWatchdog, TelegramNotifier
from ibkr_bot.snapshot import SnapshotPublisher
from ibkr_bot.state import BotState
from ibkr_bot.telegram import _format_status, handle as telegram_handle
from ibkr_bot.x11_raise import _is_window_viewable, _parse_matching_window_ids
from tests.test_ibkr_adapter import FakeIBKRTransport


def _synthetic_ohlcv(start_price: float, drift: float, n: int = 270) -> pd.DataFrame:
    idx = pd.date_range("2025-06-01", periods=n, freq="B")
    steps = np.arange(n, dtype=float)
    closes = start_price * np.exp(drift * steps + 0.006 * np.sin(steps / 5.0))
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


def _make_cfg(tmp_path: Path, **extra_env: str) -> Config:
    env = {
        "IBKR_PAPER": "true",
        "IBKR_READ_ONLY": "false",
        "IBKR_ACCOUNT": "DUR123456",
        "STRATEGY": "portfolio",
        "TRADING_SYMBOLS": "SPY,QQQ,NVDA,JPM",
        "PORTFOLIO_TOP_K": "2",
        "CASH_PER_TRADE_PERCENT": "20",
        "IBKR_DISCONNECT_ALERT_SECONDS": "180",
        "IBKR_WATCHDOG_STALE_SECONDS": "300",
    }
    env.update(extra_env)
    return Config.from_env(env, runtime_root=tmp_path)


def test_notifier_fail_open_disabled_and_never_leaks_token(caplog):
    disabled = TelegramNotifier("", "")
    assert not disabled.enabled
    assert disabled.send("hello") is False

    secret = "12345678:SUPER_SECRET_TOKEN_XYZ"
    sent: list[str] = []

    def boom(_msg: str) -> bool:
        raise RuntimeError(f"failed POST https://api.telegram.org/bot{secret}/sendMessage")

    with caplog.at_level(logging.WARNING, logger="ibkr_bot.notifier"):
        bad = TelegramNotifier(secret, "42", send_fn=boom)
        assert bad.send("ping") is False

    assert secret not in caplog.text

    n = TelegramNotifier("", "", send_fn=lambda txt: sent.append(txt) or True)
    assert n.notify_online(
        mode="paper",
        account_masked="DU***456",
        strategy="portfolio",
        market_open=False,
        regime_on=True,
        pos_count=12,
        order_count=11,
        equity=1_000_000.0,
        recovered=False,
    )
    assert n.notify_online(
        mode="paper",
        account_masked="DU***456",
        strategy="portfolio",
        market_open=True,
        regime_on=True,
        pos_count=12,
        order_count=11,
        equity=1_000_000.0,
        recovered=True,
    )
    assert n.notify_disconnected(
        mode="paper",
        account_masked="DU***456",
        minutes_down=3.2,
        reason=f"Timeout calling bot{secret} socket reset",
    )
    assert n.notify_market_opened(
        mode="paper",
        account_masked="DU***456",
        equity=1_000_000.0,
        regime_on=True,
        pos_count=12,
    )
    assert n.notify_market_closed(
        mode="paper",
        account_masked="DU***456",
        equity=1_002_500.0,
        spendable_usd=5000.0,
        pos_count=12,
        order_count=11,
    )
    assert n.notify_trade(
        mode="paper",
        action="BUY",
        symbol="NVDA",
        qty=5,
        price=140.0,
        reason="v5-S momentum entry",
    )
    assert n.notify_bot_stale(mode="paper", account_masked="DU***456", stale_minutes=6.0)
    assert n.notify_bot_recovered(mode="paper", account_masked="DU***456")

    assert len(sent) == 8
    assert "AKTİF VE BAĞLI" in sent[0]
    assert "BAĞLANTI GERİ GELDİ" in sent[1]
    assert "/ekran" in sent[2] and secret not in sent[2]
    assert "ABD BORSASI AÇILDI" in sent[3]
    assert "ABD BORSASI KAPANDI" in sent[4]
    assert "BUY NVDA" in sent[5]
    assert "YANIT VERMİYOR" in sent[6]
    assert "BOT TEKRAR AKTİF" in sent[7]


def test_bot_startup_online_once_and_market_open_close_cycles(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("JPM", 0.002)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    # Start during closed pre-market: 2026-12-03 13:00 UTC = 08:00 ET (Thursday)
    clock = [datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc)]
    sent: list[str] = []
    notifier = TelegramNotifier(send_fn=lambda txt: sent.append(txt) or True)

    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: clock[0])
    broker.connect()
    bot = IBKRTradingBot(
        cfg, broker=broker, ledger=ledger, now_fn=lambda: clock[0], notifier=notifier
    )
    try:
        # Cycle 1 (08:00 ET): only startup AKTİF VE BAĞLI message, no open/close
        bot.run_once()
        assert sum("AKTİF VE BAĞLI" in m for m in sent) == 1
        assert sum("AÇILDI" in m for m in sent) == 0
        assert sum("KAPANDI" in m for m in sent) == 0

        # Cycle 2 (still 08:01 ET): startup message is NOT repeated
        clock[0] += timedelta(minutes=1)
        bot.run_once()
        assert sum("AKTİF VE BAĞLI" in m for m in sent) == 1

        # Cycle 3 (09:35 ET): market opens -> ABD BORSASI AÇILDI once (+ trade alerts)
        clock[0] = datetime(2026, 12, 3, 14, 35, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("ABD BORSASI AÇILDI" in m for m in sent) == 1
        assert any("BUY " in m for m in sent)

        # Cycle 4 (10:00 ET): still open -> does NOT repeat open message
        clock[0] = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("ABD BORSASI AÇILDI" in m for m in sent) == 1

        # Cycle 5 (16:01 ET, 1st closed cycle): does NOT fire yet (anti-flapping requires 2 cycles)
        clock[0] = datetime(2026, 12, 3, 21, 1, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("ABD BORSASI KAPANDI" in m for m in sent) == 0

        # Cycle 6 (16:02 ET, 2nd consecutive closed cycle): fires ONCE
        clock[0] = datetime(2026, 12, 3, 21, 2, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("ABD BORSASI KAPANDI" in m for m in sent) == 1

        # Cycle 7 (16:03 ET): does NOT repeat close message
        clock[0] = datetime(2026, 12, 3, 21, 3, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("ABD BORSASI KAPANDI" in m for m in sent) == 1
    finally:
        bot.close()

    # Restart late at night after close -> must NOT duplicate open or close for same NY day
    sent_restart: list[str] = []
    notifier2 = TelegramNotifier(send_fn=lambda txt: sent_restart.append(txt) or True)
    broker2 = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: clock[0])
    broker2.connect()
    bot2 = IBKRTradingBot(
        cfg, broker=broker2, ledger=ledger, now_fn=lambda: clock[0], notifier=notifier2
    )
    try:
        clock[0] = datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc)
        bot2.run_once()
        bot2.run_once()
        assert sum("AKTİF VE BAĞLI" in m for m in sent_restart) == 1
        assert sum("AÇILDI" in m for m in sent_restart) == 0
        assert sum("KAPANDI" in m for m in sent_restart) == 0
    finally:
        bot2.close()
        ledger.close()


class _DisconnectableTransport(FakeIBKRTransport):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connect_error: Exception | None = None

    def connect(self, host: str, port: int, client_id: int, timeout: float = 10.0):
        if self.connect_error is not None:
            raise self.connect_error
        return super().connect(host, port, client_id, timeout=timeout)


def test_bot_disconnect_grace_window_and_recovery_including_1100(tmp_path: Path):
    cfg = _make_cfg(tmp_path, IBKR_DISCONNECT_ALERT_SECONDS="180")
    tr = _DisconnectableTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("JPM", 0.002)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    clock = [datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc)]
    sent: list[str] = []
    notifier = TelegramNotifier(send_fn=lambda txt: sent.append(txt) or True)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: clock[0])
    broker.connect()
    bot = IBKRTradingBot(
        cfg, broker=broker, ledger=ledger, now_fn=lambda: clock[0], notifier=notifier
    )
    try:
        bot.run_once()
        assert len(sent) == 1 and "AKTİF VE BAĞLI" in sent[0]

        # 1) Transient disconnect < 180s -> ZERO disconnect alert, ZERO false recovery alert
        tr.connected = False
        tr.connect_error = RuntimeError("Gateway restarting")
        assert bot._ensure_connected() is False
        clock[0] += timedelta(seconds=120)
        assert bot._ensure_connected() is False
        assert sum("KOPTU" in m for m in sent) == 0

        # Reconnects before 180s -> silent recovery
        tr.connect_error = None
        assert bot._ensure_connected() is True
        bot.run_once()
        assert sum("BAĞLANTI GERİ GELDİ" in m for m in sent) == 0

        # 2) Sustained disconnect >= 180s -> EXACTLY ONE alert with /ekran, then recovery notice
        tr.connected = False
        tr.connect_error = RuntimeError("Session expired")
        assert bot._ensure_connected() is False
        clock[0] += timedelta(seconds=185)
        assert bot._ensure_connected() is False
        assert bot._ensure_connected() is False  # repeated failure must NOT spam
        disconnect_msgs = [m for m in sent if "KOPTU" in m]
        assert len(disconnect_msgs) == 1
        assert "/ekran" in disconnect_msgs[0]
        assert bot.state.disconnect_alert_sent is True

        tr.connect_error = None
        assert bot._ensure_connected() is True
        bot.run_once()
        assert sum("BAĞLANTI GERİ GELDİ" in m for m in sent) == 1
        assert bot.state.disconnect_alert_sent is False

        # 3) IBKR 1100 (socket up, readiness.connected=False) -> grace window -> alert -> recovery
        broker.readiness.mark_disconnected("1100 connectivity lost")
        bot.run_once()
        assert sum("KOPTU" in m for m in sent) == 1
        clock[0] += timedelta(seconds=190)
        bot.run_once()
        assert sum("KOPTU" in m for m in sent) == 2

        broker.readiness.mark_connected()
        bot.run_once()
        assert sum("BAĞLANTI GERİ GELDİ" in m for m in sent) == 2
    finally:
        bot.close()
        ledger.close()


def test_snapshot_watchdog_and_telegram_ekran_auto_raise(tmp_path: Path):
    snap_path = tmp_path / "snapshot.json"
    pub = SnapshotPublisher(snap_path, mode="paper", account="DUR123456", read_only=False)
    clock = [datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)]
    sent: list[str] = []
    notifier = TelegramNotifier(send_fn=lambda txt: sent.append(txt) or True)
    watchdog = SnapshotWatchdog(
        snap_path,
        notifier,
        stale_seconds=300,
        mode="paper",
        account_masked="DU***456",
        now_fn=lambda: clock[0],
    )

    # No snapshot yet -> quiet
    assert watchdog.check() is None

    # Publish snapshot at clock[0] (we overwrite published_at explicitly to tie it to fake clock)
    payload = pub.publish(
        readiness={"connected": True, "ready_for_new_orders": True, "blocking_reasons": []},
        account_info={"account_id": "DUR123456", "equity": 1_000_000.0},
        positions={},
        open_orders=[],
        uncertain_orders=[],
        manual_pause=False,
        regime_on=True,
        extra={"market_open": True},
    )
    payload["published_at"] = clock[0].isoformat()
    snap_path.write_text(json.dumps(payload), encoding="utf-8")

    # Fresh -> no alert
    clock[0] += timedelta(seconds=60)
    assert watchdog.check() is None
    assert sent == []

    # Stale (>= 300s) -> alert ONCE
    clock[0] += timedelta(seconds=300)
    assert watchdog.check() == "stale_alert"
    assert watchdog.check() is None
    assert len(sent) == 1 and "YANIT VERMİYOR" in sent[0]

    # /durum shows GECİKMELİ when stale
    status_txt = _format_status(payload, now=clock[0])
    assert "Gateway: BAĞLI" in status_txt
    assert "Borsa: AÇIK" in status_txt
    assert "GECİKMELİ" in status_txt

    # Snapshot updated -> recovery alert ONCE
    payload["published_at"] = clock[0].isoformat()
    snap_path.write_text(json.dumps(payload), encoding="utf-8")
    assert watchdog.check() == "recovered"
    assert watchdog.check() is None
    assert len(sent) == 2 and "BOT TEKRAR AKTİF" in sent[1]

    # /ekran triggers raise_window_fn and fails open if window raise errors
    called = []
    sess_file = tmp_path / "screen_session.json"
    reply1 = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/ekran"},
        "1",
        "DUR123456",
        screen_base_url="https://example.test/ibkr-vnc",
        screen_session_path=sess_file,
        raise_window_fn=lambda: called.append(True) or True,
    )
    assert called == [True]
    assert "https://example.test/ibkr-vnc/open?token=" in reply1

    reply2 = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/giris"},
        "1",
        "DUR123456",
        screen_base_url="https://example.test/ibkr-vnc",
        screen_session_path=sess_file,
        raise_window_fn=lambda: (_ for _ in ()).throw(RuntimeError("no X display")),
    )
    assert "https://example.test/ibkr-vnc/open?token=" in reply2


def test_state_backward_compatibility_and_xwininfo_parser(tmp_path: Path):
    old_state = {
        "version": 1,
        "broker": "ibkr",
        "mode": "paper",
        "account": "DUR123456",
        "manual_pause": False,
        "blocklist": [],
        "stop_cooldowns": {},
    }
    state_path = tmp_path / "bot_state.json"
    state_path.write_text(json.dumps(old_state), encoding="utf-8")
    loaded = BotState.load(state_path, expected_mode="paper", expected_account="DUR123456")
    assert loaded.last_open_announce_day is None
    assert loaded.last_close_announce_day is None
    assert loaded.disconnect_alert_sent is False

    sample_tree = (
        '     0x400007 "IBKR Gateway": ()  1024x768+0+0  +0+0\n'
        '     0x200001 "Openbox": ()  10x10+0+0  +0+0\n'
    )
    assert _parse_matching_window_ids(sample_tree, ("IBKR Gateway",)) == [0x400007]
    assert _is_window_viewable("  Map State: IsViewable\n") is True
    assert _is_window_viewable("  Map State: IsUnMapped\n") is False


def test_telegram_and_notifier_import_zero_numpy_pandas():
    code = (
        "import sys; "
        "import ibkr_bot.notifier, ibkr_bot.x11_raise, ibkr_bot.telegram; "
        "assert 'numpy' not in sys.modules; "
        "assert 'pandas' not in sys.modules; "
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
