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


def is_last_trading_day_of_week(today: date, next_trading_day: date) -> bool:
    """True when `next_trading_day` enters a strictly later ISO week (or year)."""
    return next_trading_day.isocalendar()[:2] > today.isocalendar()[:2]


def is_last_trading_day_of_month(today: date, next_trading_day: date) -> bool:
    """True when `next_trading_day` enters a strictly later calendar month."""
    return (next_trading_day.year, next_trading_day.month) > (today.year, today.month)


def compute_performance_metrics(
    points: list[tuple[date, float]],
    *,
    current_equity: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Compute cumulative return, peak equity, max drawdown, current drawdown, best/worst day."""
    series = list(points)
    cur = _finite(current_equity)
    if cur is not None and cur > 0:
        if not series:
            return None
        last_day, _ = series[-1]
        today_ny = datetime.now(NEW_YORK).date()
        if today_ny > last_day:
            series.append((today_ny, cur))
        else:
            series[-1] = (last_day, cur)
    if len(series) < 2:
        if not series:
            return None
        d0, eq0 = series[0]
        return {
            "start_day": d0.isoformat(),
            "end_day": d0.isoformat(),
            "days_tracked": 1,
            "start_equity": eq0,
            "current_equity": eq0,
            "peak_equity": eq0,
            "total_return_usd": 0.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "current_drawdown_pct": 0.0,
            "best_day": None,
            "worst_day": None,
        }

    start_day, start_eq = series[0]
    end_day, end_eq = series[-1]
    peak = start_eq
    max_dd = 0.0
    best_day: Optional[tuple[str, float]] = None
    worst_day: Optional[tuple[str, float]] = None

    prev_eq = start_eq
    for idx, (day, eq) in enumerate(series):
        if eq > peak:
            peak = eq
        dd = ((eq - peak) / peak) * 100.0 if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
        if idx > 0 and prev_eq > 0:
            chg = ((eq - prev_eq) / prev_eq) * 100.0
            if best_day is None or chg > best_day[1]:
                best_day = (day.isoformat(), chg)
            if worst_day is None or chg < worst_day[1]:
                worst_day = (day.isoformat(), chg)
        prev_eq = eq

    cur_dd = ((end_eq - peak) / peak) * 100.0 if peak > 0 else 0.0
    tot_usd = end_eq - start_eq
    tot_pct = (tot_usd / start_eq) * 100.0 if start_eq > 0 else 0.0
    return {
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "days_tracked": len(series),
        "start_equity": start_eq,
        "current_equity": end_eq,
        "peak_equity": peak,
        "total_return_usd": tot_usd,
        "total_return_pct": tot_pct,
        "max_drawdown_pct": max_dd,
        "current_drawdown_pct": cur_dd,
        "best_day": best_day,
        "worst_day": worst_day,
    }


def format_performance_report(metrics: Optional[dict[str, Any]]) -> str:
    if not metrics:
        return "Henüz performans istatistiği için yeterli özkaynak geçmişi yok."
    sign = "+" if metrics["total_return_usd"] >= 0 else ""
    lines = [
        f"Performans Özeti ({metrics['start_day']} → {metrics['end_day']}, {metrics['days_tracked']} gün):",
        f"Güncel Özkaynak: ${metrics['current_equity']:,.2f} (Zirve: ${metrics['peak_equity']:,.2f})",
        f"Toplam Getiri: {sign}${metrics['total_return_usd']:,.2f} ({sign}{metrics['total_return_pct']:.2f}%)",
        f"Maks. Düşüş (MaxDD): {metrics['max_drawdown_pct']:.2f}% | Güncel Düşüş: {metrics['current_drawdown_pct']:.2f}%",
    ]
    if metrics.get("best_day"):
        bd_day, bd_pct = metrics["best_day"]
        lines.append(f"En İyi Gün: {bd_day} ({bd_pct:+.2f}%)")
    if metrics.get("worst_day"):
        wd_day, wd_pct = metrics["worst_day"]
        lines.append(f"En Kötü Gün: {wd_day} ({wd_pct:+.2f}%)")
    return "\n".join(lines)


def format_period_report(
    kind: str,
    summary: Optional[dict[str, Any]],
    *,
    mode: str,
    account_masked: str,
    pos_count: int,
) -> str:
    mode_up = (mode or "paper").upper()
    title = "HAFTALIK K/Z RAPORU" if kind == "hafta" else "AYLIK K/Z RAPORU"
    if not summary:
        return f"IBKR {mode_up} [{account_masked}] — {title}\nYeterli özkaynak verisi henüz birikmedi."
    target_prefix = "Bu hafta" if kind == "hafta" else "Bu ay"
    row = next((r for r in summary["periods"] if target_prefix in str(r.get("label", ""))), None)
    lines = [
        f"IBKR {mode_up} [{account_masked}] — {title} ({summary['as_of']})",
        f"Özkaynak: ${summary['current_equity']:,.2f} | Açık pozisyon: {pos_count}",
    ]
    if row is not None:
        sign = "+" if row["delta_usd"] >= 0 else ""
        lines.append(
            f"Dönem Sonucu ({row['base_day']} → {summary['as_of']}): {sign}${row['delta_usd']:,.2f} ({sign}{row['delta_pct']:.2f}%)"
        )
    since = summary["since_start"]
    s_sign = "+" if since["delta_usd"] >= 0 else ""
    lines.append(
        f"Başlangıçtan Beri ({since['base_day']}): {s_sign}${since['delta_usd']:,.2f} ({s_sign}{since['delta_pct']:.2f}%)"
    )
    return "\n".join(lines)
