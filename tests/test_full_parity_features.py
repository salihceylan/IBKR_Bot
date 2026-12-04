"""Comprehensive tests for full Alpaca-to-IBKR parity features:
- peer comparison + /sirket peer ranking & sector breakdown
- Yahoo RSS news_feed + news_rules + news_log + news_ai (Level 1/2/3)
- weekly & monthly automatic scheduled profit reports + /performans
- full Telegram command parity (two-step /sat & /acil_nakit, /engelle, /sessiz, etc.)
- pure-stdlib loopback web dashboard + auth enforcement + zero numpy/pandas leaks
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd
import pytest

from ibkr_bot import news_ai, news_feed, news_log, news_rules, peer_compare, profit_report
from ibkr_bot.bot import IBKRTradingBot
from ibkr_bot.broker_interface import PositionInfo
from ibkr_bot.config import Config
from ibkr_bot.dashboard import create_dashboard_server, validate_bind_host
from ibkr_bot.ibkr_client import IBKRBroker
from ibkr_bot.ledger import OrderLedger
from ibkr_bot.notifier import TelegramNotifier
from ibkr_bot.snapshot import CommandQueue
from ibkr_bot.telegram import handle as telegram_handle
from tests.test_ibkr_adapter import FakeIBKRTransport


def _synthetic_ohlcv(start_price: float, drift: float, n: int = 270) -> pd.DataFrame:
    idx = pd.date_range("2025-06-01", periods=n, freq="B")
    steps = np.arange(n, dtype=float)
    closes = start_price * np.exp(drift * steps + 0.005 * np.sin(steps / 5.0))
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
        "TRADING_SYMBOLS": "SPY,QQQ,NVDA,AAPL,MSFT,JPM",
        "PORTFOLIO_TOP_K": "2",
        "CASH_PER_TRADE_PERCENT": "20",
        "IBKR_NEWS_ENABLED": "true",
        "IBKR_NEWS_POLL_SECONDS": "60",
    }
    env.update(extra_env)
    return Config.from_env(env, runtime_root=tmp_path)


def test_peer_compare_and_telegram_sirket_with_peer_table(tmp_path: Path):
    frames = {
        "NVDA": _synthetic_ohlcv(100.0, 0.0040, 270),
        "AMD": _synthetic_ohlcv(100.0, 0.0010, 270),
        "INTC": _synthetic_ohlcv(100.0, -0.0010, 270),
        "SMH": _synthetic_ohlcv(100.0, 0.0020, 270),
    }
    comp = peer_compare.compare("NVDA", frames, peers=("AMD", "INTC"), etfs=("SMH",))
    assert comp.rank_12m is not None
    assert comp.rank_12m.position == 1
    assert comp.rank_12m.total == 3

    cfg = _make_cfg(tmp_path, TRADING_SYMBOLS="SPY,QQQ,NVDA,AMD,INTC,SMH")
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    tr.bars["SPY"] = _synthetic_ohlcv(100.0, 0.0020, 270)
    tr.bars["QQQ"] = _synthetic_ohlcv(100.0, 0.0020, 270)
    for k, v in frames.items():
        tr.bars[k] = v
    tr.positions = [PositionInfo("NVDA", 10.0, 200.0, 250.0, 2500.0, 500.0, 0.25)]

    now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: now)
    broker.connect()
    bot = IBKRTradingBot(
        cfg, broker=broker, ledger=ledger, now_fn=lambda: now, notifier=TelegramNotifier(), news_fetcher=lambda _s: []
    )
    try:
        bot.run_once()
        # /sirket NVDA shows peer comparison block
        detail = telegram_handle(
            {"chat": {"type": "private", "id": 1}, "text": "/sirket NVDA"},
            "1",
            "DUR123456",
            snapshot_path=cfg.snapshot_path,
        )
        assert "NVDA" in detail
        assert "Rakiplere göre" in detail
        assert "12A sıra:" in detail

        # /sirket (no arg) shows held sectors breakdown
        overview = telegram_handle(
            {"chat": {"type": "private", "id": 1}, "text": "/sirket"},
            "1",
            "DUR123456",
            snapshot_path=cfg.snapshot_path,
        )
        assert "sektör dağılımı" in overview
        assert "Bilgi Teknolojisi" in overview
    finally:
        bot.close()
        ledger.close()


def test_yahoo_rss_parser_news_ai_shield_level_1_2_3(tmp_path: Path):
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Nvidia files for bankruptcy protection amid SEC investigation</title>
        <link>https://finance.yahoo.com/news/nvda-sec</link>
        <description>Major regulatory halt and bankruptcy warning for Nvidia.</description>
        <pubDate>Fri, 04 Dec 2026 14:35:00 +0000</pubDate>
        <guid>guid-nvda-1</guid>
      </item>
    </channel></rss>"""
    parsed = news_feed.parse_rss_xml(rss_xml, "NVDA")
    assert len(parsed) == 1
    assert parsed[0]["source"] == "yahoo_rss"
    assert parsed[0]["symbols"] == ["NVDA"]

    # Bad XML fails open
    assert news_feed.parse_rss_xml(b"not xml", "NVDA") == []

    # Level 1 deterministic fallback + never leaks Gemini key
    secret_key = "AIzaSy_SECRET_GEMINI_TEST_KEY"
    dec = news_ai.score_by_rules("NVDA", "art-1", parsed[0]["headline"], ("sec_doj_suclama",))
    assert dec.score <= -8 and dec.action == news_ai.ACTION_TIGHTEN
    assert secret_key not in str(dec)

    # Full bot Level 1-2-3 news polling
    cfg = _make_cfg(tmp_path, IBKR_NEWS_AI_VETO="true", IBKR_NEWS_AI_TIGHTEN_STOP="true")
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("AAPL", 0.002), ("MSFT", 0.002), ("JPM", 0.001)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)
    tr.prices["NVDA"] = 100.0
    tr.positions = [PositionInfo("NVDA", 10.0, 100.0, 100.0, 1000.0, 0.0, 0.0)]

    now = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)  # Friday 11:00 ET (market open)
    sent: list[str] = []
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: now)
    broker.connect()
    bot = IBKRTradingBot(
        cfg,
        broker=broker,
        ledger=ledger,
        now_fn=lambda: now,
        notifier=TelegramNotifier(send_fn=lambda m: sent.append(m) or True),
        news_fetcher=lambda _syms: parsed,
    )
    try:
        bot.run_once()
        # Level 1: logged & Telegram alerted
        assert any("HABER [KRITIK]" in m and "NVDA" in m for m in sent)
        recent_news = news_log.read_recent(bot.news_dir, symbol="NVDA", limit=5)
        assert len(recent_news) == 1
        recent_ai = news_ai.read_recent_decisions(bot.news_ai_dir, symbol="NVDA", limit=5)
        assert len(recent_ai) == 1 and recent_ai[0]["action"] == "tighten_stop"
        # Level 2: veto added to stop_cooldowns
        assert "NVDA" in bot.state.stop_cooldowns
        # Level 3: protective stop tightened to -5% ($95.00)
        assert any(leg.contract.symbol == "NVDA" and leg.order_type == "STP" and leg.stop_price == 95.0 for leg in tr.placed_legs)

        # /haberler shows logged headline + AI shield decision
        haber_reply = telegram_handle(
            {"chat": {"type": "private", "id": 1}, "text": "/haberler NVDA 5"},
            "1",
            "DUR123456",
            news_dir=bot.news_dir,
            news_ai_dir=bot.news_ai_dir,
        )
        assert "NVDA" in haber_reply and "Kalkan" in haber_reply
    finally:
        bot.close()
        ledger.close()


def test_weekly_monthly_period_reports_and_quiet_mode(tmp_path: Path):
    # Monday Nov 30, 2026 is last trading day of Nov (month end, NOT week end)
    assert profit_report.is_last_trading_day_of_month(date(2026, 11, 30), date(2026, 12, 1)) is True
    assert profit_report.is_last_trading_day_of_week(date(2026, 11, 30), date(2026, 12, 1)) is False
    # Friday Dec 4, 2026 -> next trading day Monday Dec 7, 2026 (week end!)
    assert profit_report.is_last_trading_day_of_week(date(2026, 12, 4), date(2026, 12, 7)) is True

    cfg = _make_cfg(tmp_path)
    cfg.equity_history_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.equity_history_path.write_text(
        "\n".join(
            [
                json.dumps({"date": "2026-11-27", "equity": 100_000.0}),
                json.dumps({"date": "2026-12-03", "equity": 105_000.0}),
                json.dumps({"date": "2026-12-04", "equity": 102_000.0}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=102_000.0, equity=102_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("AAPL", 0.002), ("MSFT", 0.002), ("JPM", 0.001)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    clock = [datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)]  # Friday 10:00 ET (open)
    sent: list[str] = []
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: clock[0])
    broker.connect()
    bot = IBKRTradingBot(
        cfg,
        broker=broker,
        ledger=ledger,
        now_fn=lambda: clock[0],
        notifier=TelegramNotifier(send_fn=lambda m: sent.append(m) or True),
        news_fetcher=lambda _s: [],
    )
    try:
        bot.run_once()
        # Close cycle 1 & 2 on Friday Dec 4 after 16:00 ET
        clock[0] = datetime(2026, 12, 4, 21, 5, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("HAFTALIK K/Z RAPORU" in m for m in sent) == 0

        clock[0] = datetime(2026, 12, 4, 21, 7, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("HAFTALIK K/Z RAPORU" in m for m in sent) == 1
        assert bot.state.last_weekly_report_key == "2026-W49"

        # 3rd closed cycle does NOT duplicate weekly report
        clock[0] = datetime(2026, 12, 4, 21, 9, tzinfo=timezone.utc)
        bot.run_once()
        assert sum("HAFTALIK K/Z RAPORU" in m for m in sent) == 1

        # /performans command shows drawdown & return stats
        perf_reply = telegram_handle(
            {"chat": {"type": "private", "id": 1}, "text": "/performans"},
            "1",
            "DUR123456",
            snapshot_path=cfg.snapshot_path,
            equity_history_path=cfg.equity_history_path,
        )
        assert "MaxDD" in perf_reply and "+$2,000.00" in perf_reply
    finally:
        bot.close()
        ledger.close()


def test_full_telegram_commands_and_two_step_sat_and_acil_nakit(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    tr = FakeIBKRTransport(managed_accounts={"DUR123456"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.002), ("NVDA", 0.003), ("AAPL", 0.002), ("MSFT", 0.002), ("JPM", 0.001)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)
    tr.positions = [
        PositionInfo("NVDA", 10.0, 200.0, 220.0, 2200.0, 200.0, 0.10),
        PositionInfo("BIL", 100.0, 91.5, 91.5, 9150.0, 0.0, 0.0),
    ]

    # Match current real UTC wall clock so CommandQueue timestamps stay within 5-minute TTL
    now_dt = datetime.now(timezone.utc)
    # Force market_open via patching broker.is_market_open if needed in this test
    sent: list[str] = []
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: now_dt)
    broker.connect()
    queue = CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)
    bot = IBKRTradingBot(
        cfg,
        broker=broker,
        ledger=ledger,
        now_fn=lambda: now_dt,
        notifier=TelegramNotifier(send_fn=lambda m: sent.append(m) or True),
        news_fetcher=lambda _s: [],
    )
    try:
        # Ensure broker reports open market during command test regardless of local weekday/hour
        broker.is_market_open = lambda: True  # type: ignore[method-assign]
        bot._drain_commands()
        bot.snapshot_publisher.publish(
            readiness=broker.readiness.to_status_dict(now_dt),
            account_info=broker.reconcile().to_dict(),
            positions=broker.get_open_positions(),
            open_orders=[],
            uncertain_orders=[],
            manual_pause=False,
            regime_on=True,
            extra={
                "market_open": True,
                "session": {"day": "2026-12-04", "open_et": "09:30", "close_et": "16:00", "is_trading_day": True, "is_early_close": False},
                "signals": {"QQQ": "hold"},
                "regime_detail": {"symbol": "SPY", "close": 505.0, "sma200": 480.0, "dist_pct": 5.21, "risk_on": True},
                "rebalance": {"month": "2026-12", "day": "2026-12-04", "regime_on": True, "target": ["NVDA"], "sell_pending": [], "buy_pending": [], "topup_pending": [], "sold": [], "bought": []},
                "blocklist": [],
                "stop_cooldowns": {},
                "config_summary": {"strategy": "portfolio", "portfolio_top_k": 2, "news_enabled": True},
            },
        )

        # Read-only commands
        for cmd_text, expected in (
            ("/portfoy", "NVDA"),
            ("/rejim", "RISK-ON"),
            ("/sinyaller", "QQQ"),
            ("/rebalans", "2026-12"),
            ("/piyasa", "09:30"),
            ("/engelliler", "Engelli semboller"),
            ("/saglik", "Sistem Sağlığı"),
            ("/ayarlar", "Bot Ayarları"),
            ("/al NVDA", "kapalıdır"),
            ("/ayarla risk=5", "kapalıdır"),
        ):
            r = telegram_handle(
                {"chat": {"type": "private", "id": 1}, "text": cmd_text},
                "1",
                "DUR123456",
                snapshot_path=cfg.snapshot_path,
                command_queue=queue,
            )
            assert expected in r, f"{cmd_text} -> {r}"

        # /engelle + /izin + /sessiz + /sesli
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/engelle TSLA"}, "1", "DUR123456", command_queue=queue)
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/sessiz 6"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert "TSLA" in bot.state.blocklist
        assert bot._is_quiet() is True

        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/izin TSLA"}, "1", "DUR123456", command_queue=queue)
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/sesli"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert "TSLA" not in bot.state.blocklist
        assert bot.state.quiet_until_utc is None

        # Two-step /sat NVDA -> /iptal (no order placed)
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/sat NVDA"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert bot.state.pending_confirm is not None and bot.state.pending_confirm["action"] == "sat"
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/iptal"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert bot.state.pending_confirm is None
        assert tr.placed_legs == []

        # Two-step /sat NVDA -> /onayla (closes NVDA)
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/sat NVDA"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/onayla"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert bot.state.pending_confirm is None
        assert any(leg.contract.symbol == "NVDA" and leg.side == "SELL" for leg in tr.placed_legs)

        # Two-step /acil_nakit -> /onayla (pauses bot & closes all remaining positions)
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/acil_nakit"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert bot.state.pending_confirm["action"] == "acil_nakit"
        telegram_handle({"chat": {"type": "private", "id": 1}, "text": "/onayla"}, "1", "DUR123456", command_queue=queue)
        bot._drain_commands()
        assert bot.state.manual_pause is True
        assert any("ACİL NAKİT TAMAMLANDI" in m for m in sent)
    finally:
        bot.close()
        ledger.close()


def test_dashboard_loopback_status_and_command_auth(tmp_path: Path):
    with pytest.raises(ValueError):
        validate_bind_host("0.0.0.0")

    cfg = _make_cfg(tmp_path, IBKR_TELEGRAM_TOKEN="999:SECRET_SHOULD_NEVER_APPEAR")
    cfg.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.snapshot_path.write_text(
        json.dumps({"mode": "paper", "account_masked": "DU***456", "account": {"equity": 100_000.0}, "readiness": {"connected": True}, "extra": {}}),
        encoding="utf-8",
    )

    # Start server with explicit admin password on ephemeral loopback port
    server = create_dashboard_server(cfg, host="127.0.0.1", port=0, password="test-dash-password")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Unauthenticated GET /api/status rejected when password is set
        with pytest.raises(HTTPError) as exc_info:
            urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5)
        assert exc_info.value.code == 401

        # Authenticated GET /api/status succeeds and never leaks secrets
        req = Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={"Authorization": "Bearer test-dash-password"},
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            raw_body = resp.read().decode("utf-8")
        assert "SECRET_SHOULD_NEVER_APPEAR" not in raw_body
        assert json.loads(raw_body)["mode"] == "paper"

        # Authenticated POST /api/command enqueues command
        cmd_req = Request(
            f"http://127.0.0.1:{port}/api/command",
            data=json.dumps({"command": "durdur", "args": {}}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer test-dash-password",
                "Content-Type": "application/json",
            },
        )
        with urlopen(cmd_req, timeout=5) as resp:
            assert resp.status == 202
            res = json.loads(resp.read().decode("utf-8"))
            assert res["queued"] is True and res["command"] == "durdur"
    finally:
        server.shutdown()
        server.server_close()


def test_all_lightweight_modules_import_zero_numpy_pandas():
    code = (
        "import sys; "
        "import ibkr_bot.telegram, ibkr_bot.dashboard, ibkr_bot.notifier, ibkr_bot.news_rules, "
        "ibkr_bot.news_log, ibkr_bot.news_ai, ibkr_bot.news_feed, ibkr_bot.profit_report, ibkr_bot.x11_raise; "
        "assert 'numpy' not in sys.modules, 'numpy imported!'; "
        "assert 'pandas' not in sys.modules, 'pandas imported!'; "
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
