"""Masked read-only snapshot publisher and target-verified command queue.

Ensures dashboards and Telegram monitors NEVER read broker credentials or raw account
secrets directly: the broker process publishes a masked, timestamped JSON snapshot, and
external control interfaces communicate solely through an isolated, target-tagged queue.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import mask_account


SNAPSHOT_SCHEMA_VERSION = 1
FORBIDDEN_SECRET_KEYS = frozenset({
    "api_key",
    "secret_key",
    "password",
    "token",
    "telegram_bot_token",
    "gemini_api_key",
    "ib_key",
    "credentials",
})


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            low = str(k).lower()
            if any(bad in low for bad in FORBIDDEN_SECRET_KEYS):
                continue
            cleaned[k] = _strip_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_secrets(item) for item in obj]
    return obj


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


class SnapshotPublisher:
    """Publishes a masked, timestamped runtime snapshot for external readers."""

    def __init__(self, snapshot_path: Path, *, mode: str, account: str, read_only: bool):
        self.snapshot_path = Path(snapshot_path)
        self.mode = mode
        self.account_masked = mask_account(account)
        self.read_only = bool(read_only)

    def publish(
        self,
        *,
        readiness: dict,
        account_info: Optional[dict],
        positions: dict[str, dict],
        open_orders: list[dict],
        uncertain_orders: list[dict],
        manual_pause: bool,
        regime_on: Optional[bool],
        extra: Optional[dict] = None,
    ) -> dict:
        masked_acct_info = None
        if isinstance(account_info, dict):
            masked_acct_info = dict(account_info)
            masked_acct_info["account_id"] = self.account_masked

        payload = _strip_secrets(
            {
                "schema_version": SNAPSHOT_SCHEMA_VERSION,
                "broker": "ibkr",
                "mode": self.mode,
                "account_masked": self.account_masked,
                "read_only": self.read_only,
                "published_at": datetime.now(timezone.utc).isoformat(),
                "manual_pause": bool(manual_pause),
                "regime_on": regime_on,
                "readiness": readiness,
                "account": masked_acct_info,
                "positions": positions,
                "open_orders": open_orders,
                "uncertain_orders": uncertain_orders,
                "extra": extra or {},
            }
        )
        _atomic_write_json(self.snapshot_path, payload)
        return payload

    @staticmethod
    def read(snapshot_path: Path) -> Optional[dict]:
        path = Path(snapshot_path)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None


class CommandQueue:
    """Target-verified append/consume JSONL queue for safe dashboard/Telegram commands."""

    def __init__(self, queue_path: Path, *, mode: str, account: str):
        self.queue_path = Path(queue_path)
        self.broker = "ibkr"
        self.mode = mode
        self.account_masked = mask_account(account)

    def enqueue(self, command: str, *, args: Optional[dict] = None, source: str = "telegram") -> str:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        cmd_id = uuid.uuid4().hex[:12]
        entry = {
            "id": cmd_id,
            "broker": self.broker,
            "mode": self.mode,
            "account_masked": self.account_masked,
            "command": command.strip().lower(),
            "args": _strip_secrets(args or {}),
            "source": source,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self.queue_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
        return cmd_id

    def drain_matching(self) -> list[dict]:
        """Atomically consume commands strictly matching this (broker, mode, account_masked)."""
        if not self.queue_path.exists():
            return []
        processing_path = self.queue_path.with_suffix(".processing")
        try:
            os.replace(self.queue_path, processing_path)
        except OSError:
            return []

        matched: list[dict] = []
        try:
            with processing_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if (
                        isinstance(item, dict)
                        and item.get("broker") == self.broker
                        and item.get("mode") == self.mode
                        and item.get("account_masked") == self.account_masked
                    ):
                        matched.append(item)
        finally:
            try:
                processing_path.unlink(missing_ok=True)
            except OSError:
                pass
        return matched
