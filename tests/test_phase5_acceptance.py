"""Safety gate tests for Phase 5 Paper acceptance harness."""

from pathlib import Path
import pytest

from ibkr_bot.broker_interface import ReadOnlyModeError
from ibkr_bot.config import Config
from scripts.phase5_paper_acceptance import assert_paper_only


def test_phase5_harness_strictly_refuses_live_and_read_only(tmp_path: Path):
    cfg_live = Config.from_env(
        {
            "IBKR_PAPER": "false",
            "IBKR_READ_ONLY": "false",
            "IBKR_ALLOW_LIVE_ORDERS": "true",
            "IBKR_PORT": "4001",
            "IBKR_ACCOUNT": "U1234567",
        },
        runtime_root=tmp_path,
    )
    with pytest.raises(RuntimeError, match="IBKR_PAPER=false"):
        assert_paper_only(cfg_live)

    cfg_ro = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "true",
            "IBKR_PORT": "4002",
            "IBKR_ACCOUNT": "DUR123456",
        },
        runtime_root=tmp_path,
    )
    with pytest.raises(ReadOnlyModeError):
        assert_paper_only(cfg_ro)

    cfg_ok = Config.from_env(
        {
            "IBKR_PAPER": "true",
            "IBKR_READ_ONLY": "false",
            "IBKR_PORT": "4002",
            "IBKR_ACCOUNT": "DUR123456",
        },
        runtime_root=tmp_path,
    )
    assert_paper_only(cfg_ok)
