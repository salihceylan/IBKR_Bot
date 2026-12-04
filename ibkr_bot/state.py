"""Isolated atomic JSON state persistence for IBKR Bot.

State is strictly scoped to (broker='ibkr', mode, account) so Paper/Live or
different broker/account states can never bleed into each other.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


STATE_VERSION = 1


class StateScopeError(ValueError):
    """Raised when a state file belongs to a different broker, mode, or account."""


def _atomic_write_json(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class BotState:
    mode: str
    account: str
    manual_pause: bool = False
    paused_reason: str = ""
    regime_on: Optional[bool] = None
    rebalanced_month: Optional[str] = None
    rebalance: Optional[dict[str, Any]] = None
    stop_cooldowns: dict[str, str] = field(default_factory=dict)
    blocklist: list[str] = field(default_factory=list)
    circuit_breaker: dict[str, Any] = field(default_factory=dict)
    same_day_guard: dict[str, Any] = field(default_factory=dict)
    last_park_day: Optional[str] = None
    last_open_announce_day: Optional[str] = None
    last_close_announce_day: Optional[str] = None
    disconnect_alert_sent: bool = False
    quiet_until_utc: Optional[str] = None
    last_weekly_report_key: Optional[str] = None
    last_monthly_report_key: Optional[str] = None
    pending_confirm: Optional[dict[str, Any]] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "broker": "ibkr",
            "mode": self.mode,
            "account": self.account,
            "manual_pause": bool(self.manual_pause),
            "paused_reason": str(self.paused_reason),
            "regime_on": self.regime_on,
            "rebalanced_month": self.rebalanced_month,
            "rebalance": self.rebalance,
            "stop_cooldowns": dict(self.stop_cooldowns),
            "blocklist": sorted({str(s).upper() for s in self.blocklist}),
            "circuit_breaker": dict(self.circuit_breaker),
            "same_day_guard": dict(self.same_day_guard),
            "last_park_day": self.last_park_day,
            "last_open_announce_day": self.last_open_announce_day,
            "last_close_announce_day": self.last_close_announce_day,
            "disconnect_alert_sent": bool(self.disconnect_alert_sent),
            "quiet_until_utc": self.quiet_until_utc,
            "last_weekly_report_key": self.last_weekly_report_key,
            "last_monthly_report_key": self.last_monthly_report_key,
            "pending_confirm": self.pending_confirm,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def save(self, path: Path) -> None:
        payload = self.to_dict()
        self.updated_at = payload["updated_at"]
        _atomic_write_json(path, payload)

    @classmethod
    def load(cls, path: Path, *, expected_mode: str, expected_account: str) -> "BotState":
        path = Path(path)
        if not path.exists():
            return cls(mode=expected_mode, account=expected_account)

        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)

        if not isinstance(raw, dict):
            raise StateScopeError("State file root must be a JSON object")
        if raw.get("version") != STATE_VERSION:
            raise StateScopeError(f"Unsupported state version: {raw.get('version')!r}")
        if raw.get("broker") != "ibkr":
            raise StateScopeError(f"State file broker mismatch: expected 'ibkr', got {raw.get('broker')!r}")
        if raw.get("mode") != expected_mode:
            raise StateScopeError(f"State file mode mismatch: expected {expected_mode!r}, got {raw.get('mode')!r}")
        if raw.get("account") != expected_account:
            raise StateScopeError("State file account mismatch")

        return cls(
            mode=expected_mode,
            account=expected_account,
            manual_pause=bool(raw.get("manual_pause", False)),
            paused_reason=str(raw.get("paused_reason", "")),
            regime_on=raw.get("regime_on") if isinstance(raw.get("regime_on"), bool) else None,
            rebalanced_month=raw.get("rebalanced_month"),
            rebalance=raw.get("rebalance") if isinstance(raw.get("rebalance"), dict) else None,
            stop_cooldowns=dict(raw.get("stop_cooldowns") or {}),
            blocklist=sorted({str(s).upper() for s in (raw.get("blocklist") or [])}),
            circuit_breaker=dict(raw.get("circuit_breaker") or {}),
            same_day_guard=dict(raw.get("same_day_guard") or {}),
            last_park_day=raw.get("last_park_day"),
            last_open_announce_day=raw.get("last_open_announce_day"),
            last_close_announce_day=raw.get("last_close_announce_day"),
            disconnect_alert_sent=bool(raw.get("disconnect_alert_sent", False)),
            quiet_until_utc=raw.get("quiet_until_utc"),
            last_weekly_report_key=raw.get("last_weekly_report_key"),
            last_monthly_report_key=raw.get("last_monthly_report_key"),
            pending_confirm=raw.get("pending_confirm") if isinstance(raw.get("pending_confirm"), dict) else None,
            updated_at=raw.get("updated_at"),
        )
