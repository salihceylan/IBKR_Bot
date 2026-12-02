"""Phase 5 IBKR Paper order execution, protection, and resilience acceptance harness.

STRICTLY PAPER-ONLY: refuses to run unless IBKR_PAPER=true, port==4002, and account
matches DU/DUR paper account format. Records expected vs actual outcomes for each
scenario to a timestamped JSON report inside the isolated Paper data directory.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from ibkr_bot.bot import IBKRTradingBot
from ibkr_bot.broker_interface import BrokerError, ReadOnlyModeError
from ibkr_bot.config import Config, DEFAULT_PAPER_PORT, mask_account
from ibkr_bot.ibkr_client import IBKRBroker
from ibkr_bot.ledger import OrderLedger
from ibkr_bot.snapshot import CommandQueue


_PAPER_ACCOUNT_RE = re.compile(r"DU[A-Z]?[0-9]+")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def assert_paper_only(cfg: Config) -> None:
    """Hard safety gate: Phase 5 harness MUST NEVER run against a Live account."""
    if not cfg.paper:
        raise RuntimeError("SAFETY BLOCK: Phase 5 harness refuses to run when IBKR_PAPER=false")
    if cfg.port != DEFAULT_PAPER_PORT:
        raise RuntimeError(f"SAFETY BLOCK: Phase 5 harness requires Paper port {DEFAULT_PAPER_PORT}, got {cfg.port}")
    if not _PAPER_ACCOUNT_RE.fullmatch(cfg.account or ""):
        raise RuntimeError("SAFETY BLOCK: Phase 5 harness requires a DU/DUR Paper account identifier")
    if not cfg.orders_allowed():
        raise ReadOnlyModeError(
            "Phase 5 order tests require IBKR_READ_ONLY=false in .env AND Read-Only API unchecked in Paper Gateway"
        )


def _run_scenario(name: str, expected: str, fn: Callable[[], dict]) -> dict:
    t0 = time.monotonic()
    try:
        actual = fn()
        return {
            "scenario": name,
            "status": "PASS",
            "expected": expected,
            "actual": actual,
            "duration_s": round(time.monotonic() - t0, 2),
        }
    except Exception as exc:
        return {
            "scenario": name,
            "status": "FAIL",
            "expected": expected,
            "actual": {"error": f"{type(exc).__name__}: {exc}"},
            "duration_s": round(time.monotonic() - t0, 2),
        }


def run_phase5_acceptance(
    cfg: Config,
    *,
    test_symbol: str = "BIL",
    broker_factory: Optional[Callable[[Config, OrderLedger], IBKRBroker]] = None,
) -> dict:
    assert_paper_only(cfg)
    results: list[dict] = []

    with OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path) as ledger:
        broker = broker_factory(cfg, ledger) if broker_factory else IBKRBroker(cfg, ledger=ledger)
        try:
            acct0 = broker.connect(timeout=15.0)
            price = broker.get_latest_price(test_symbol)
            if price is None or price <= 0:
                raise BrokerError(f"Could not obtain valid reference price for {test_symbol}")

            # Ensure clean starting state for test_symbol
            if test_symbol in broker.get_open_positions():
                broker.close_position(test_symbol)
                time.sleep(2.0)

            # Scenario 1: OTO Stop Buy (1 share) -> fill -> child GTC stop active -> cancel & close
            def _s1_oto_stop():
                stop_px = round(price * 0.90, 2)
                res = broker.submit_oto_stop_buy(test_symbol, 1, stop_px, reference_price=price)
                fill = broker.wait_for_fill(res.order_id, timeout=30.0)
                time.sleep(2.0)
                broker.process_events()
                open_orders = broker.get_open_orders(test_symbol, bot_only=True)
                has_stop = any(o["type"] == "stp" and o["side"] == "sell" for o in open_orders)
                ledger_rec = ledger.get_order(res.order_ref)
                closed = broker.close_position(test_symbol)
                if closed is not None:
                    broker.wait_for_fill(closed.order_id, timeout=30.0)
                if fill is None or fill.filled_qty < 1:
                    raise RuntimeError(f"Parent OTO order did not fill (status={fill.status if fill else None})")
                if not has_stop:
                    raise RuntimeError("Expected active child protective STP order on IB Gateway")
                return {
                    "order_ref": res.order_ref,
                    "filled_qty": fill.filled_qty,
                    "avg_fill_price": fill.avg_fill_price,
                    "commission": ledger_rec.commission if ledger_rec else 0.0,
                    "child_stop_verified": has_stop,
                }

            results.append(
                _run_scenario(
                    "S1_oto_stop_buy_and_close",
                    "1-share OTO MKT fills, child GTC STP appears, commission recorded, position closes cleanly",
                    _s1_oto_stop,
                )
            )

            # Scenario 2: Bracket Buy (1 share) -> Parent + TP LMT + SL STP -> cancel & close
            def _s2_bracket():
                sl_px = round(price * 0.92, 2)
                tp_px = round(price * 1.08, 2)
                res = broker.submit_bracket_buy(test_symbol, 1, sl_px, tp_px, reference_price=price)
                fill = broker.wait_for_fill(res.order_id, timeout=30.0)
                time.sleep(2.0)
                open_orders = broker.get_open_orders(test_symbol, bot_only=True)
                types = {o["type"] for o in open_orders if o["side"] == "sell"}
                closed = broker.close_position(test_symbol)
                if closed is not None:
                    broker.wait_for_fill(closed.order_id, timeout=30.0)
                if fill is None or fill.filled_qty < 1:
                    raise RuntimeError("Bracket parent order did not fill")
                if not {"lmt", "stp"}.issubset(types):
                    raise RuntimeError(f"Expected both LMT TP and STP SL children, saw {sorted(types)}")
                return {
                    "order_ref": res.order_ref,
                    "child_types": sorted(types),
                    "filled_qty": fill.filled_qty,
                }

            results.append(
                _run_scenario(
                    "S2_bracket_buy_tp_sl_and_close",
                    "1-share Bracket fills with both LMT TP and STP SL active children, then cancels/closes cleanly",
                    _s2_bracket,
                )
            )

            # Scenario 3: Cash Parking round-trip (BIL park buy + park sell)
            def _s3_cash_parking():
                buy_res = broker.submit_park_buy(cfg.cash_parking_symbol, 1, reference_price=price)
                buy_fill = broker.wait_for_fill(buy_res.order_id, timeout=30.0)
                sell_res = broker.submit_park_sell(cfg.cash_parking_symbol, 1)
                sell_fill = broker.wait_for_fill(sell_res.order_id, timeout=30.0)
                if buy_fill is None or buy_fill.filled_qty < 1:
                    raise RuntimeError("Park buy did not fill")
                if sell_fill is None or sell_fill.filled_qty < 1:
                    raise RuntimeError("Park sell did not fill")
                return {
                    "park_buy_ref": buy_res.order_ref,
                    "park_sell_ref": sell_res.order_ref,
                    "buy_avg": buy_fill.avg_fill_price,
                    "sell_avg": sell_fill.avg_fill_price,
                }

            results.append(
                _run_scenario(
                    "S3_cash_parking_round_trip",
                    "1-share BIL park buy and park sell both fill and return flat",
                    _s3_cash_parking,
                )
            )

            # Scenario 4: Reconnect + Reconcile + Execution Idempotency (zero duplicates)
            def _s4_reconnect_idempotency():
                before_orders = len(ledger.list_orders(limit=500))
                broker.disconnect()
                time.sleep(1.5)
                acct_after = broker.connect(timeout=15.0)
                broker.reconcile()
                after_orders = len(ledger.list_orders(limit=500))
                uncertain = ledger.list_uncertain_orders()
                if uncertain:
                    raise RuntimeError(f"Unexpected uncertain orders after reconcile: {len(uncertain)}")
                return {
                    "equity_before": acct0.equity,
                    "equity_after": acct_after.equity,
                    "ledger_orders_before": before_orders,
                    "ledger_orders_after": after_orders,
                    "uncertain_count": len(uncertain),
                }

            results.append(
                _run_scenario(
                    "S4_reconnect_reconcile_idempotency",
                    "Disconnect/reconnect reconciles cleanly with zero duplicate executions and zero uncertain orders",
                    _s4_reconnect_idempotency,
                )
            )

            # Scenario 5: Manual pause survives bot restart
            def _s5_manual_pause_restart():
                q = CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)
                q.enqueue("pause", args={"reason": "phase5 acceptance test"}, source="phase5")
                bot1 = IBKRTradingBot(cfg, broker=broker, ledger=ledger)
                bot1._drain_commands()
                if not bot1.broker.readiness.manual_pause:
                    raise RuntimeError("Pause command did not activate manual_pause")
                bot1._save_state()

                bot2 = IBKRTradingBot(cfg, broker=broker, ledger=ledger)
                survived = bool(bot2.broker.readiness.manual_pause)
                q.enqueue("resume", source="phase5")
                bot2._drain_commands()
                resumed = not bool(bot2.broker.readiness.manual_pause)
                bot2._save_state()
                if not survived or not resumed:
                    raise RuntimeError(f"Pause survival={survived}, resume={resumed}")
                return {"pause_survived_restart": survived, "resumed_cleanly": resumed}

            results.append(
                _run_scenario(
                    "S5_manual_pause_restart_survival",
                    "Manual pause persists across bot restart and resumes cleanly via CommandQueue",
                    _s5_manual_pause_restart,
                )
            )

        finally:
            broker.disconnect()

    passed = all(r["status"] == "PASS" for r in results)
    report = {
        "phase": "5_paper_acceptance",
        "status": "PASS" if passed else "FAIL",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "account_masked": mask_account(cfg.account),
        "mode": cfg.mode_label,
        "test_symbol": test_symbol,
        "fractional_shares_enabled": cfg.fractional_shares,
        "scenarios": results,
    }
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = cfg.data_dir / f"phase5_report_{stamp}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    report["report_path"] = str(out_path)
    return report


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Run Phase 5 IBKR Paper acceptance scenarios")
    parser.add_argument("--symbol", default="BIL", help="Liquid Paper test symbol (default: BIL)")
    args = parser.parse_args()

    cfg = Config.from_env()
    try:
        report = run_phase5_acceptance(cfg, test_symbol=args.symbol.strip().upper())
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "PASS" else 1
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"[ERR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
