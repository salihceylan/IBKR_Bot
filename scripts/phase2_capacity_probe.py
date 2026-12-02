"""Phase 2 non-intrusive server capacity monitor and GO/NO-GO evaluator.

Pure Python standard library (compatible with Ubuntu 22.04 Python 3.10+ without
installing any packages into system or Alpaca virtual environments).
NEVER restarts or mutates any service. Samples RAM, swap I/O, OOM kills, CPU load,
Alpaca service memory/restarts, and local dashboard latency into JSONL.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.error import URLError
from urllib.request import urlopen


ALPACA_SERVICES = ("alpaca-bot", "alpaca-bot-live", "alpaca-dashboard")
DEFAULT_MIN_AVAIL_MB_FOR_GATEWAY = 550.0  # IB Gateway (~400-500 MiB) + Xvfb/noVNC + safety margin
DEFAULT_MAX_SWAP_ACTIVE_RATIO = 0.10


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _read_proc_meminfo() -> dict[str, float]:
    out: dict[str, float] = {}
    path = Path("/proc/meminfo")
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) / 1024.0  # MiB
    return out


def _read_proc_vmstat() -> dict[str, int]:
    out: dict[str, int] = {}
    path = Path("/proc/vmstat")
    if not path.exists():
        return out
    wanted = {"pswpin", "pswpout", "oom_kill"}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in wanted and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _read_service_metrics(service: str) -> dict:
    try:
        proc = subprocess.run(
            [
                "systemctl",
                "show",
                service,
                "-p",
                "ActiveState",
                "-p",
                "NRestarts",
                "-p",
                "MemoryCurrent",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        kv = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        mem_raw = kv.get("MemoryCurrent", "")
        mem_mb = round(int(mem_raw) / (1024 * 1024), 2) if mem_raw.isdigit() else None
        restarts_raw = kv.get("NRestarts", "")
        restarts = int(restarts_raw) if restarts_raw.isdigit() else None
        return {
            "active": kv.get("ActiveState", "unknown"),
            "restarts": restarts,
            "memory_mb": mem_mb,
        }
    except Exception as exc:
        return {"active": "error", "restarts": None, "memory_mb": None, "error": type(exc).__name__}


def _probe_http_ms(url: str, timeout: float = 5.0) -> Optional[float]:
    t0 = time.monotonic()
    try:
        with urlopen(url, timeout=timeout) as resp:
            resp.read(256)
            if 200 <= resp.status < 400:
                return round((time.monotonic() - t0) * 1000.0, 1)
    except (OSError, URLError):
        return None
    return None


def collect_sample(
    *,
    prev_vmstat: Optional[dict[str, int]] = None,
    dashboard_url: str = "http://127.0.0.1:8765/",
) -> tuple[dict, dict[str, int]]:
    mem = _read_proc_meminfo()
    vm = _read_proc_vmstat()
    load_1m, load_5m, load_15m = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)

    swap_in_delta = 0
    swap_out_delta = 0
    oom_delta = 0
    if prev_vmstat:
        swap_in_delta = max(0, vm.get("pswpin", 0) - prev_vmstat.get("pswpin", 0))
        swap_out_delta = max(0, vm.get("pswpout", 0) - prev_vmstat.get("pswpout", 0))
        oom_delta = max(0, vm.get("oom_kill", 0) - prev_vmstat.get("oom_kill", 0))

    services = {svc: _read_service_metrics(svc) for svc in ALPACA_SERVICES}
    dash_ms = _probe_http_ms(dashboard_url) if dashboard_url else None

    mem_total = round(mem.get("MemTotal", 0.0), 1)
    mem_avail = round(mem.get("MemAvailable", 0.0), 1)
    swap_total = round(mem.get("SwapTotal", 0.0), 1)
    swap_free = round(mem.get("SwapFree", 0.0), 1)
    swap_used = round(max(0.0, swap_total - swap_free), 1)

    sample = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "load_1m": round(load_1m, 2),
        "load_5m": round(load_5m, 2),
        "load_15m": round(load_15m, 2),
        "mem_total_mb": mem_total,
        "mem_avail_mb": mem_avail,
        "swap_used_mb": swap_used,
        "swap_in_pages": swap_in_delta,
        "swap_out_pages": swap_out_delta,
        "oom_kill_total": vm.get("oom_kill", 0),
        "oom_kill_delta": oom_delta,
        "dashboard_http_ms": dash_ms,
        "services": services,
    }
    return sample, vm


def evaluate_samples(
    samples: Iterable[dict],
    *,
    min_avail_mb: float = DEFAULT_MIN_AVAIL_MB_FOR_GATEWAY,
    max_swap_active_ratio: float = DEFAULT_MAX_SWAP_ACTIVE_RATIO,
) -> dict:
    """Evaluate collected capacity samples against MIGRATION_PLAN GO/NO-GO criteria."""
    rows = list(samples)
    if not rows:
        return {"decision": "INSUFFICIENT_DATA", "sample_count": 0, "reasons": ["no_samples"]}

    avail_vals = [float(r["mem_avail_mb"]) for r in rows if r.get("mem_avail_mb") is not None]
    swap_used_vals = [float(r["swap_used_mb"]) for r in rows if r.get("swap_used_mb") is not None]
    loads = [float(r["load_1m"]) for r in rows if r.get("load_1m") is not None]
    latencies = [float(r["dashboard_http_ms"]) for r in rows if r.get("dashboard_http_ms") is not None]

    oom_deltas = sum(int(r.get("oom_kill_delta", 0)) for r in rows)
    oom_span = (
        int(rows[-1].get("oom_kill_total", 0)) - int(rows[0].get("oom_kill_total", 0))
        if len(rows) >= 2
        else 0
    )
    total_oom = max(oom_deltas, oom_span)

    swap_io_active = sum(
        1 for r in rows[1:] if (int(r.get("swap_in_pages", 0)) + int(r.get("swap_out_pages", 0))) > 0
    )
    interval_count = max(1, len(rows) - 1)
    swap_active_ratio = swap_io_active / interval_count

    service_restarts: dict[str, int] = {}
    inactive_events: list[str] = []
    for svc in ALPACA_SERVICES:
        restarts = [
            int(r["services"][svc]["restarts"])
            for r in rows
            if svc in (r.get("services") or {}) and r["services"][svc].get("restarts") is not None
        ]
        service_restarts[svc] = (max(restarts) - min(restarts)) if len(restarts) >= 2 else 0
        if any(
            (r.get("services") or {}).get(svc, {}).get("active") not in ("active", None)
            for r in rows
        ):
            inactive_events.append(svc)

    reasons: list[str] = []
    warnings: list[str] = []
    if total_oom > 0:
        reasons.append(f"oom_kills_detected:{total_oom}")
    if any(delta > 0 for delta in service_restarts.values()):
        reasons.append(f"service_restarts:{service_restarts}")
    if inactive_events:
        reasons.append(f"inactive_services:{sorted(set(inactive_events))}")
    if len(rows) >= 3 and swap_active_ratio > max_swap_active_ratio:
        reasons.append(f"sustained_swap_io_ratio:{swap_active_ratio:.2f}")

    min_avail = min(avail_vals) if avail_vals else 0.0
    if min_avail < min_avail_mb:
        reasons.append(f"low_mem_avail_mb:{min_avail:.1f}<{min_avail_mb:.1f}")
    elif min_avail < min_avail_mb + 250.0:
        warnings.append(f"tight_mem_headroom_mb:{min_avail:.1f}")

    if latencies and max(latencies) > 2000.0:
        warnings.append(f"high_dashboard_latency_ms:{max(latencies):.1f}")

    if reasons:
        decision = "NO_GO_UPGRADE_OR_SEPARATE_VM"
    elif warnings:
        decision = "CAUTION_TRIAL_ONLY_WITH_MEMORY_CAP"
    else:
        decision = "GO_LOCAL_TRIAL"

    return {
        "decision": decision,
        "sample_count": len(rows),
        "start_utc": rows[0].get("timestamp_utc"),
        "end_utc": rows[-1].get("timestamp_utc"),
        "min_mem_avail_mb": round(min_avail, 1),
        "avg_mem_avail_mb": round(sum(avail_vals) / len(avail_vals), 1) if avail_vals else 0.0,
        "max_swap_used_mb": round(max(swap_used_vals), 1) if swap_used_vals else 0.0,
        "swap_io_active_ratio": round(swap_active_ratio, 3),
        "max_load_1m": round(max(loads), 2) if loads else 0.0,
        "max_dashboard_http_ms": round(max(latencies), 1) if latencies else None,
        "oom_kills_in_window": total_oom,
        "service_restart_deltas": service_restarts,
        "reasons": reasons,
        "warnings": warnings,
    }


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Phase 2 server capacity monitor & GO/NO-GO evaluator")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sample_cmd = sub.add_parser("sample", help="collect capacity samples into a JSONL file")
    sample_cmd.add_argument("--output", required=True, help="JSONL file path")
    sample_cmd.add_argument("--count", type=int, default=5, help="number of samples (0 = infinite)")
    sample_cmd.add_argument("--interval", type=float, default=5.0, help="seconds between samples")
    sample_cmd.add_argument("--dashboard-url", default="http://127.0.0.1:8765/", help="local HTTP health probe URL")

    sum_cmd = sub.add_parser("summarize", help="evaluate collected JSONL capacity samples")
    sum_cmd.add_argument("--input", required=True, help="JSONL file path")
    sum_cmd.add_argument("--min-avail-mb", type=float, default=DEFAULT_MIN_AVAIL_MB_FOR_GATEWAY)

    args = parser.parse_args()
    if args.cmd == "sample":
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prev_vm: Optional[dict[str, int]] = None
        collected = 0
        while args.count == 0 or collected < args.count:
            row, prev_vm = collect_sample(prev_vmstat=prev_vm, dashboard_url=args.dashboard_url)
            with out_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
            collected += 1
            if args.count == 0 or collected < args.count:
                time.sleep(max(0.5, args.interval))
        rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        summary = evaluate_samples(rows)
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    in_path = Path(args.input)
    rows = [json.loads(line) for line in in_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    summary = evaluate_samples(rows, min_avail_mb=args.min_avail_mb)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
