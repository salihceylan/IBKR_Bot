"""Unit tests for Phase 2 capacity GO/NO-GO evaluator."""

from scripts.phase2_capacity_probe import evaluate_samples


def _sample(
    *,
    ts: str,
    avail: float = 1050.0,
    swap_used: float = 580.0,
    si: int = 0,
    so: int = 0,
    oom: int = 0,
    restarts: int = 0,
    dash_ms: float = 350.0,
):
    return {
        "timestamp_utc": ts,
        "load_1m": 0.6,
        "mem_total_mb": 1963.0,
        "mem_avail_mb": avail,
        "swap_used_mb": swap_used,
        "swap_in_pages": si,
        "swap_out_pages": so,
        "oom_kill_total": oom,
        "oom_kill_delta": 0,
        "dashboard_http_ms": dash_ms,
        "services": {
            "alpaca-bot": {"active": "active", "restarts": restarts, "memory_mb": 65.0},
            "alpaca-bot-live": {"active": "active", "restarts": 0, "memory_mb": 64.0},
            "alpaca-dashboard": {"active": "active", "restarts": 0, "memory_mb": 6.0},
        },
    }


def test_healthy_samples_return_go():
    rows = [
        _sample(ts="2026-12-02T14:30:00Z", avail=1050.0),
        _sample(ts="2026-12-02T14:31:00Z", avail=1020.0),
        _sample(ts="2026-12-02T14:32:00Z", avail=980.0),
    ]
    res = evaluate_samples(rows)
    assert res["decision"] == "GO_LOCAL_TRIAL"
    assert res["reasons"] == []


def test_oom_or_service_restart_or_low_ram_returns_no_go():
    # OOM kill detected
    oom_rows = [
        _sample(ts="2026-12-02T14:30:00Z", oom=0),
        _sample(ts="2026-12-02T14:31:00Z", oom=1),
    ]
    res_oom = evaluate_samples(oom_rows)
    assert res_oom["decision"] == "NO_GO_UPGRADE_OR_SEPARATE_VM"
    assert any("oom_kills_detected" in r for r in res_oom["reasons"])

    # Alpaca service restart detected
    rst_rows = [
        _sample(ts="2026-12-02T14:30:00Z", restarts=0),
        _sample(ts="2026-12-02T14:31:00Z", restarts=1),
    ]
    res_rst = evaluate_samples(rst_rows)
    assert res_rst["decision"] == "NO_GO_UPGRADE_OR_SEPARATE_VM"
    assert any("service_restarts" in r for r in res_rst["reasons"])

    # Low available RAM (< 550 MiB)
    low_rows = [
        _sample(ts="2026-12-02T14:30:00Z", avail=420.0),
        _sample(ts="2026-12-02T14:31:00Z", avail=400.0),
    ]
    res_low = evaluate_samples(low_rows)
    assert res_low["decision"] == "NO_GO_UPGRADE_OR_SEPARATE_VM"
    assert any("low_mem_avail_mb" in r for r in res_low["reasons"])


def test_sustained_swap_io_returns_no_go():
    rows = [
        _sample(ts="2026-12-02T14:30:00Z", si=0, so=0),
        _sample(ts="2026-12-02T14:31:00Z", si=16, so=0),
        _sample(ts="2026-12-02T14:32:00Z", si=8, so=12),
    ]
    res = evaluate_samples(rows)
    assert res["decision"] == "NO_GO_UPGRADE_OR_SEPARATE_VM"
    assert any("sustained_swap_io_ratio" in r for r in res["reasons"])
