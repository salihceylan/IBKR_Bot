"""Strategy/risk parity tests against alpaca-py & end-to-end IBKRTradingBot cycle tests."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ibkr_bot import cash_parking, company_info, risk, strategy
from ibkr_bot.bot import IBKRTradingBot
from ibkr_bot.config import Config
from ibkr_bot.ibkr_client import IBKRBroker
from ibkr_bot.ledger import OrderLedger
from ibkr_bot.snapshot import CommandQueue, SnapshotPublisher
from ibkr_bot.state import BotState, StateScopeError
from ibkr_bot.telegram import handle as telegram_handle
from tests.test_ibkr_adapter import FakeIBKRTransport


def _synthetic_ohlcv(start_price: float, drift: float, n: int = 270) -> pd.DataFrame:
    idx = pd.date_range("2025-06-01", periods=n, freq="B")
    steps = np.arange(n, dtype=float)
    closes = start_price * np.exp(drift * steps + 0.01 * np.sin(steps / 5.0))
    return pd.DataFrame(
        {
            "open": closes * 0.998,
            "high": closes * 1.012,
            "low": closes * 0.988,
            "close": closes,
            "volume": np.full(n, 1_000_000.0),
        },
        index=idx,
    )


def _load_sibling_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_strategy_risk_cash_parking_exact_parity_with_alpaca_py():
    alpaca_root = Path(__file__).resolve().parent.parent.parent / "alpaca-py"
    if not (alpaca_root / "strategy.py").exists():
        pytest.skip("Sibling alpaca-py repository not present")

    alp_strat = _load_sibling_module(alpaca_root / "strategy.py", "alpaca_ref_strategy")
    alp_risk = _load_sibling_module(alpaca_root / "risk.py", "alpaca_ref_risk")
    alp_park = _load_sibling_module(alpaca_root / "cash_parking.py", "alpaca_ref_cash_parking")

    df_up = _synthetic_ohlcv(100.0, 0.002, 270)
    df_down = _synthetic_ohlcv(200.0, -0.002, 270)

    # Regime parity
    assert strategy.regime_risk_on(df_up) == alp_strat.regime_risk_on(df_up)
    assert strategy.regime_risk_on(df_down) == alp_strat.regime_risk_on(df_down)

    # Single-symbol strategy parity
    for name in ("trend", "mean_reversion", "combined", "sma"):
        s_ibkr = strategy.build_strategy(name)
        s_alp = alp_strat.build_strategy(name)
        for df in (df_up, df_down):
            for has_pos in (False, True):
                assert s_ibkr.generate_signal(df, has_pos).value == s_alp.generate_signal(df, has_pos).value

    # v5-S stock selection parity
    panel = strategy.closes_panel(
        {
            "NVDA": _synthetic_ohlcv(100.0, 0.0030, 270),
            "AAPL": _synthetic_ohlcv(150.0, 0.0025, 270),
            "MSFT": _synthetic_ohlcv(300.0, 0.0022, 270),
            "AVGO": _synthetic_ohlcv(120.0, 0.0020, 270),
            "JPM": _synthetic_ohlcv(180.0, 0.0018, 270),
            "XOM": _synthetic_ohlcv(110.0, -0.0010, 270),
        }
    )
    sector_of = lambda s: (c.sector if (c := company_info.lookup(s)) is not None else None)
    ibkr_picks = strategy.select_v5_stocks(
        panel, top_k=4, max_per_sector=2, sector_of=sector_of, entry_trend_sma=50, excluded={"AAPL"}
    )
    alp_picks = alp_strat.select_v5_stocks(
        panel, top_k=4, max_per_sector=2, sector_of=sector_of, entry_trend_sma=50, excluded={"AAPL"}
    )
    assert ibkr_picks == alp_picks

    # Risk & cash parking parity
    assert risk.position_size(50_000, 125.0, 7.6, 1.5, 10.0) == alp_risk.position_size(50_000, 125.0, 7.6, 1.5, 10.0)
    assert risk.fractional_position_size(1_000, 350.0, 7.6, 1.5, 10.0) == alp_risk.fractional_position_size(1_000, 350.0, 7.6, 1.5, 10.0)
    assert risk.bracket_prices(200.0, 2.0, 5.0) == alp_risk.bracket_prices(200.0, 2.0, 5.0)
    assert cash_parking.idle_cash(15_000, 500, 50_000, 2.0) == alp_park.idle_cash(15_000, 500, 50_000, 2.0)
    assert cash_parking.park_quantity(13_500, 91.5) == alp_park.park_quantity(13_500, 91.5)


def test_bot_read_only_cycle_publishes_masked_snapshot_and_zero_orders(tmp_path: Path):
    cfg = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "true",
            "IBKR_ACCOUNT": "DU1234567",
            "STRATEGY": "portfolio",
            "TRADING_SYMBOLS": "SPY,QQQ,NVDA,AAPL,JPM",
            "PORTFOLIO_TOP_K": "2",
            "IBKR_TELEGRAM_TOKEN": "999:TOP_SECRET_DO_NOT_LEAK",
            "IBKR_TELEGRAM_CHAT_ID": "42",
        },
        runtime_root=tmp_path,
    )
    tr = FakeIBKRTransport(usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.0025), ("NVDA", 0.003), ("AAPL", 0.002), ("JPM", 0.0015)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)  # 11:00 ET
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: fixed_now)
    broker.connect()
    bot = IBKRTradingBot(cfg, broker=broker, ledger=ledger, now_fn=lambda: fixed_now)
    try:
        report = bot.run_once()
        assert report.read_only is True
        assert report.regime_on is True
        assert report.submitted_orders == []
        assert tr.placed_legs == []

        snap = SnapshotPublisher.read(cfg.snapshot_path)
        assert snap is not None
        assert snap["account_masked"] == "DU***567"
        assert snap["account"]["account_id"] == "DU***567"
        raw_text = cfg.snapshot_path.read_text(encoding="utf-8")
        assert "DU1234567" not in raw_text
        assert "TOP_SECRET_DO_NOT_LEAK" not in raw_text

        # Telegram reads masked snapshot even without Gateway access
        msg_status = telegram_handle({"chat": {"type": "private", "id": 42}, "text": "/durum"}, "42", "DU1234567", snapshot_path=cfg.snapshot_path)
        assert "DU***567" in msg_status and "SALT OKUNUR" in msg_status
        msg_acct = telegram_handle({"chat": {"type": "private", "id": 42}, "text": "/hesap"}, "42", "DU1234567", snapshot_path=cfg.snapshot_path)
        assert "50,000.00" in msg_acct and "DU***567" in msg_acct
    finally:
        bot.close()
        ledger.close()


def test_bot_active_paper_orders_and_manual_pause_survives_restart(tmp_path: Path):
    env = {
        "IBKR_PAPER": "true",
        "IBKR_READ_ONLY": "false",
        "IBKR_ACCOUNT": "DU7654321",
        "STRATEGY": "portfolio",
        "TRADING_SYMBOLS": "SPY,QQQ,NVDA,AAPL,JPM",
        "PORTFOLIO_TOP_K": "2",
        "PORTFOLIO_MAX_PER_SECTOR": "1",
        "CASH_PER_TRADE_PERCENT": "20",
    }
    cfg = Config.from_env(env, runtime_root=tmp_path)
    tr = FakeIBKRTransport(managed_accounts={"DU7654321"}, usd_cash=50_000.0, equity=50_000.0)
    for sym, drift in (("SPY", 0.002), ("QQQ", 0.0025), ("NVDA", 0.003), ("AAPL", 0.0025), ("JPM", 0.0018)):
        tr.bars[sym] = _synthetic_ohlcv(100.0, drift, 270)

    fixed_now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
    # 1. Enqueue /durdur via Telegram -> must pause bot and persist across restart
    queue = CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)
    reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/durdur"},
        "1",
        "DU7654321",
        command_queue=queue,
    )
    assert "kuyruğa alındı" in reply

    ledger1 = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker1 = IBKRBroker(cfg, ledger=ledger1, transport=tr, now_fn=lambda: fixed_now)
    broker1.connect()
    bot1 = IBKRTradingBot(cfg, broker=broker1, ledger=ledger1, now_fn=lambda: fixed_now)
    try:
        report1 = bot1.run_once()
        assert report1.manual_pause is True
        assert report1.submitted_orders == []
    finally:
        bot1.close()
        ledger1.close()

    # 2. Restart bot instance -> manual_pause MUST survive restart!
    ledger2 = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker2 = IBKRBroker(cfg, ledger=ledger2, transport=tr, now_fn=lambda: fixed_now)
    broker2.connect()
    bot2 = IBKRTradingBot(cfg, broker=broker2, ledger=ledger2, now_fn=lambda: fixed_now)
    try:
        assert bot2.broker.readiness.manual_pause is True
        report2 = bot2.run_once()
        assert report2.submitted_orders == []

        # 3. Resume via /devam -> now portfolio executes (and sector cap=1 picks NVDA + JPM, not NVDA + AAPL!)
        queue.enqueue("resume", source="telegram")
        report3 = bot2.run_once()
        assert report3.manual_pause is False
        assert report3.rebalance_target == ["JPM", "NVDA"]
        bought = {o["symbol"] for o in report3.submitted_orders if o["action"] == "BUY"}
        assert {"JPM", "NVDA"}.issubset(bought)
    finally:
        bot2.close()
        ledger2.close()


def test_state_and_command_queue_isolation_reject_wrong_scope(tmp_path: Path):
    state_file = tmp_path / "bot_state.json"
    st = BotState(mode="paper", account="DU1234567", manual_pause=True)
    st.save(state_file)

    with pytest.raises(StateScopeError):
        BotState.load(state_file, expected_mode="live", expected_account="DU1234567")
    with pytest.raises(StateScopeError):
        BotState.load(state_file, expected_mode="paper", expected_account="DU9999999")

    q_path = tmp_path / "commands.jsonl"
    q_paper = CommandQueue(q_path, mode="paper", account="DU1234567")
    q_live = CommandQueue(q_path, mode="live", account="U9999999")
    q_paper.enqueue("pause")
    # Live consumer must NOT execute a command targeted at Paper!
    assert q_live.drain_matching() == []


def test_bot_ensure_connected_handles_disconnect_and_reconnects(tmp_path: Path):
    cfg = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "true",
            "IBKR_ACCOUNT": "DU1234567",
            "STRATEGY": "portfolio",
            "TRADING_SYMBOLS": "SPY,QQQ,NVDA",
            "PORTFOLIO_TOP_K": "1",
        },
        runtime_root=tmp_path,
    )
    tr = FakeIBKRTransport(usd_cash=50_000.0, equity=50_000.0)
    for sym in ("SPY", "QQQ", "NVDA"):
        tr.bars[sym] = _synthetic_ohlcv(100.0, 0.002, 270)

    fixed_now = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    ledger = OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
    broker = IBKRBroker(cfg, ledger=ledger, transport=tr, now_fn=lambda: fixed_now)
    bot = IBKRTradingBot(cfg, broker=broker, ledger=ledger, now_fn=lambda: fixed_now)
    try:
        # 1. Simulate Gateway unreachable during connect() -> marks disconnected & publishes snapshot
        orig_connect = tr.connect

        def _failing_connect(*args, **kwargs):
            raise ConnectionRefusedError("port 4002 closed")

        tr.connect = _failing_connect  # type: ignore[method-assign]
        assert bot._ensure_connected() is False
        assert bot.broker.readiness.connected is False
        snap_down = SnapshotPublisher.read(cfg.snapshot_path)
        assert snap_down is not None
        assert "gateway_disconnected" in snap_down["readiness"]["blocking_reasons"]

        # 2. Gateway recovers -> _ensure_connected() reconnects and cycle succeeds
        tr.connect = orig_connect  # type: ignore[method-assign]
        assert bot._ensure_connected() is True
        report = bot.run_once()
        assert report.ready_for_new_orders is True
        snap_up = SnapshotPublisher.read(cfg.snapshot_path)
        assert snap_up is not None
        assert snap_up["readiness"]["connected"] is True
    finally:
        bot.close()
        ledger.close()
