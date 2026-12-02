"""Offline configuration & safety invariant tests."""

from pathlib import Path

from ibkr_bot.config import (
    Config,
    DEFAULT_LIVE_PORT,
    DEFAULT_PAPER_PORT,
    PROBE_CLIENT_ID,
    mask_account,
    parse_flag,
    parse_paper,
    parse_read_only,
)


def _paper_env(**overrides):
    base = {
        "IBKR_PAPER": "true",
        "IBKR_READ_ONLY": "true",
        "IBKR_ACCOUNT": "DU1234567",
        "IBKR_PORT": "4002",
        "IBKR_CLIENT_ID": "10",
    }
    base.update(overrides)
    return base


def test_fail_safe_parsers():
    for val in ("", "true", "TRUE", "ture", "1", "yes", "anything"):
        assert parse_paper(val) is True
        assert parse_read_only(val) is True
    assert parse_paper("false") is False
    assert parse_paper(" FALSE ") is False
    assert parse_read_only("false") is False

    for val in ("", "false", "ture", "enabled", "0"):
        assert parse_flag(val) is False
    for val in ("true", "ON", "1", "yes"):
        assert parse_flag(val) is True


def test_default_paper_config_is_valid_and_read_only(tmp_path: Path):
    cfg = Config.from_env(_paper_env(), runtime_root=tmp_path)
    assert cfg.validate() == []
    assert cfg.paper is True
    assert cfg.read_only is True
    assert cfg.orders_allowed() is False
    assert cfg.port == DEFAULT_PAPER_PORT
    assert cfg.data_dir == tmp_path / "data" / "ibkr_paper_DU1234567"

    # Also accept modern DUR-prefixed IBKR Paper accounts
    cfg_dur = Config.from_env(_paper_env(IBKR_ACCOUNT="DUR123456"), runtime_root=tmp_path)
    assert cfg_dur.validate() == []


def test_paper_live_port_and_account_mismatch_rejected(tmp_path: Path):
    # Paper mode with Live port
    cfg_bad_port = Config.from_env(_paper_env(IBKR_PORT=str(DEFAULT_LIVE_PORT)), runtime_root=tmp_path)
    assert any("Live Gateway port" in e for e in cfg_bad_port.validate())

    # Paper mode with non-DU account
    cfg_bad_acct = Config.from_env(_paper_env(IBKR_ACCOUNT="U9876543"), runtime_root=tmp_path)
    assert any("DU paper account" in e for e in cfg_bad_acct.validate())

    # Live mode with DU account
    cfg_live_du = Config.from_env(
        _paper_env(IBKR_PAPER="false", IBKR_PORT=str(DEFAULT_LIVE_PORT), IBKR_ACCOUNT="DU1234567"),
        runtime_root=tmp_path,
    )
    assert any("cannot target a DU" in e for e in cfg_live_du.validate())

    # Live mode with Paper port
    cfg_live_port = Config.from_env(
        _paper_env(IBKR_PAPER="false", IBKR_PORT=str(DEFAULT_PAPER_PORT), IBKR_ACCOUNT="U9876543"),
        runtime_root=tmp_path,
    )
    assert any("Paper Gateway port" in e for e in cfg_live_port.validate())


def test_live_orders_require_explicit_double_gate(tmp_path: Path):
    cfg_blocked = Config.from_env(
        _paper_env(
            IBKR_PAPER="false",
            IBKR_PORT=str(DEFAULT_LIVE_PORT),
            IBKR_ACCOUNT="U9876543",
            IBKR_READ_ONLY="false",
        ),
        runtime_root=tmp_path,
    )
    assert cfg_blocked.orders_allowed() is False
    assert any("IBKR_ALLOW_LIVE_ORDERS" in e for e in cfg_blocked.validate())

    cfg_allowed = Config.from_env(
        _paper_env(
            IBKR_PAPER="false",
            IBKR_PORT=str(DEFAULT_LIVE_PORT),
            IBKR_ACCOUNT="U9876543",
            IBKR_READ_ONLY="false",
            IBKR_ALLOW_LIVE_ORDERS="true",
        ),
        runtime_root=tmp_path,
    )
    assert cfg_allowed.validate() == []
    assert cfg_allowed.orders_allowed() is True


def test_reserved_client_id_and_non_loopback_host_rejected(tmp_path: Path):
    cfg = Config.from_env(
        _paper_env(IBKR_CLIENT_ID=str(PROBE_CLIENT_ID), IBKR_HOST="0.0.0.0"),
        runtime_root=tmp_path,
    )
    errs = cfg.validate()
    assert any("reserved" in e for e in errs)
    assert any("loopback" in e for e in errs)


def test_exposure_and_strategy_invariants_and_secret_masking(tmp_path: Path):
    cfg_over = Config.from_env(
        _paper_env(STRATEGY="trend", CASH_PER_TRADE_PERCENT="20", MAX_OPEN_POSITIONS="6"),
        runtime_root=tmp_path,
    )
    assert any("total exposure" in e for e in cfg_over.validate())

    cfg_secret = Config.from_env(
        _paper_env(IBKR_TELEGRAM_TOKEN="123456:SUPER_SECRET_TOKEN"),
        runtime_root=tmp_path,
    )
    assert "SUPER_SECRET_TOKEN" not in repr(cfg_secret)
    assert mask_account("DU1234567") == "DU***567"
