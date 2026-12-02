"""Append-only local trade journal for IBKR Bot (/why lookup, zero broker/network dependency).

Fail-open by design: I/O errors log a warning and return False/empty list without ever
interrupting trading flow.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


logger = logging.getLogger("ibkr_bot.journal")


def _clean_text(value: Any, max_len: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text[:max_len]


def _finite_or_none(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _month_file(journal_dir: Path, moment: datetime) -> Path:
    return Path(journal_dir) / f"{moment.astimezone(timezone.utc):%Y-%m}.jsonl"


def record_trade(
    journal_dir: Path,
    *,
    action: str,
    symbol: str,
    reason: str,
    qty: Optional[float] = None,
    price: Optional[float] = None,
    order_ref: str = "",
    order_id: Optional[int] = None,
    details: Optional[dict[str, Any]] = None,
    when: Optional[datetime] = None,
) -> bool:
    """Append one trade/exit explanation record. Never raises."""
    try:
        moment = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
        target = _month_file(journal_dir, moment)
        target.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": moment.isoformat(),
            "action": _clean_text(action, 32).upper(),
            "symbol": _clean_text(symbol, 16).upper(),
            "qty": _finite_or_none(qty),
            "price": _finite_or_none(price),
            "order_ref": _clean_text(order_ref, 80),
            "order_id": int(order_id) if isinstance(order_id, int) and not isinstance(order_id, bool) else None,
            "reason": _clean_text(reason, 240),
            "details": {
                _clean_text(k, 40): (
                    _finite_or_none(v) if isinstance(v, float) else _clean_text(v, 120) if isinstance(v, str) else v
                )
                for k, v in (details or {}).items()
            },
        }
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=True, sort_keys=True) + "\n")
            handle.flush()
        return True
    except Exception as exc:
        logger.warning(f"[!] Trade journal write skipped: {type(exc).__name__}: {exc}")
        return False


def read_recent(
    journal_dir: Path,
    *,
    symbol: Optional[str] = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Read most recent trade journal entries (newest first). Never raises."""
    try:
        base = Path(journal_dir)
        if not base.exists():
            return []
        target_sym = symbol.strip().upper().replace("-", ".") if symbol else None
        max_items = max(1, min(50, int(limit)))
        files = sorted(base.glob("????-??.jsonl"), reverse=True)
        matches: list[dict[str, Any]] = []
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict):
                    continue
                if target_sym and str(item.get("symbol", "")).upper() != target_sym:
                    continue
                matches.append(item)
                if len(matches) >= max_items:
                    return matches
        return matches
    except Exception as exc:
        logger.warning(f"[!] Trade journal read failed: {type(exc).__name__}: {exc}")
        return []


def format_why(entries: list[dict[str, Any]], *, symbol: Optional[str] = None) -> str:
    """Format recent trade journal records for Telegram /why."""
    if not entries:
        if symbol:
            return f"{symbol.upper()} için kayıtlı işlem nedeni bulunamadı."
        return "Henüz kayıtlı işlem günlüğü yok."
    header = f"Son işlemler ({symbol.upper()}):" if symbol else "Son işlem nedenleri:"
    lines = [header]
    for item in entries:
        ts = str(item.get("ts", ""))[:16].replace("T", " ")
        act = str(item.get("action", "?"))
        sym = str(item.get("symbol", "?"))
        qty = item.get("qty")
        px = item.get("price")
        qty_txt = f" {qty:g} adet" if isinstance(qty, (int, float)) else ""
        px_txt = f" @ ${px:.2f}" if isinstance(px, (int, float)) else ""
        reason = str(item.get("reason", "-"))
        lines.append(f"- [{ts} UTC] {act} {sym}{qty_txt}{px_txt}: {reason}")
    return "\n".join(lines)
