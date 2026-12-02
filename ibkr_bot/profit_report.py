"""Pure period profit/loss calculations and formatter for Telegram /kar.

Zero broker or network dependencies. Reads daily equity points recorded by
IBKRBroker (equity_history.jsonl) combined with current snapshot equity.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo


NEW_YORK = ZoneInfo("America/New_York")


def _finite(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    return num if math.isfinite(num) else None


def load_equity_points(history_path: Path) -> list[tuple[date, float]]:
    """Load sorted (NY trading date, equity) pairs from equity_history.jsonl."""
    path = Path(history_path)
    if not path.exists():
        return []
    by_day: dict[date, float] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            day_raw = row.get("date")
            eq = _finite(row.get("equity"))
            if not isinstance(day_raw, str) or eq is None or eq <= 0:
                continue
            try:
                day = date.fromisoformat(day_raw[:10])
            except ValueError:
                continue
            by_day[day] = eq
    except OSError:
        return []
    return sorted(by_day.items(), key=lambda pair: pair[0])


def _pick_base(points: list[tuple[date, float]], period_start: date) -> tuple[date, float, bool]:
    """Return (base_day, base_equity, is_partial) using last point before period_start, or first point."""
    chosen: Optional[tuple[date, float]] = None
    for day, eq in points:
        if day < period_start:
            chosen = (day, eq)
    if chosen is not None:
        return chosen[0], chosen[1], False
    first_day, first_eq = points[0]
    return first_day, first_eq, True


def compute_profit_summary(
    points: list[tuple[date, float]],
    *,
    current_equity: Optional[float],
    today: Optional[date] = None,
) -> Optional[dict[str, Any]]:
    cur = _finite(current_equity)
    if cur is None or cur <= 0:
        if not points:
            return None
        cur = points[-1][1]

    ref_today = today or datetime.now(NEW_YORK).date()
    effective_points = list(points)
    if not effective_points:
        effective_points = [(ref_today, cur)]

    starts = {
        "hafta": ref_today - timedelta(days=ref_today.weekday()),
        "ay": ref_today.replace(day=1),
        "yil": date(ref_today.year, 1, 1),
    }

    rows: list[dict[str, Any]] = []
    seen_bases: dict[date, int] = {}
    for label, start in (("Bu hafta", starts["hafta"]), ("Bu ay", starts["ay"]), ("Bu yıl", starts["yil"])):
        base_day, base_eq, partial = _pick_base(effective_points, start)
        delta = cur - base_eq
        pct = (delta / base_eq) * 100.0 if base_eq > 0 else 0.0
        if base_day in seen_bases and partial:
            rows[seen_bases[base_day]]["label"] += f" / {label}"
            continue
        seen_bases[base_day] = len(rows)
        rows.append(
            {
                "label": label,
                "base_day": base_day.isoformat(),
                "base_equity": base_eq,
                "delta_usd": delta,
                "delta_pct": pct,
                "partial": partial,
            }
        )

    first_day, first_eq = effective_points[0]
    since_delta = cur - first_eq
    since_pct = (since_delta / first_eq) * 100.0 if first_eq > 0 else 0.0

    return {
        "as_of": ref_today.isoformat(),
        "current_equity": cur,
        "periods": rows,
        "since_start": {
            "base_day": first_day.isoformat(),
            "base_equity": first_eq,
            "delta_usd": since_delta,
            "delta_pct": since_pct,
        },
        "point_count": len(effective_points),
    }


def format_profit_report(summary: Optional[dict[str, Any]]) -> str:
    if not summary:
        return "Henüz kâr/zarar hesabı için yeterli özkaynak geçmişi yok."
    lines = [
        f"Özkaynak K/Z Özeti ({summary['as_of']}):",
        f"Güncel Özkaynak: ${summary['current_equity']:,.2f}",
    ]
    for row in summary["periods"]:
        sign = "+" if row["delta_usd"] >= 0 else ""
        tag = f" (başlangıç: {row['base_day']})" if row["partial"] else ""
        lines.append(
            f"- {row['label']}: {sign}${row['delta_usd']:,.2f} ({sign}{row['delta_pct']:.2f}%){tag}"
        )
    since = summary["since_start"]
    s_sign = "+" if since["delta_usd"] >= 0 else ""
    lines.append(
        f"- Başlangıçtan beri ({since['base_day']}): {s_sign}${since['delta_usd']:,.2f} ({s_sign}{since['delta_pct']:.2f}%)"
    )
    return "\n".join(lines)
