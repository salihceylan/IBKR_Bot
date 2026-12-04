"""CLI entrypoint for IBKR Bot diagnostics, offline regime preview, and bot execution."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .config import Config
from .gateway import check_paper_account


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(prog="python -m ibkr_bot")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-paper", help="verify the expected Paper account on localhost:4002")
    commands.add_parser("validate-config", help="validate IBKR environment configuration without connecting")
    preview = commands.add_parser("regime", help="evaluate completed SPY daily closes offline")
    preview.add_argument("csv", help="CSV with date,close columns in ascending trading-date order")
    commands.add_parser("run-once", help="connect, reconcile, run one cycle, and publish masked snapshot")
    commands.add_parser("run", help="run continuous IBKR bot loop (Paper + Read-Only by default)")
    dash = commands.add_parser("dashboard", help="run loopback-only web monitoring dashboard")
    dash.add_argument("--host", default="127.0.0.1", help="loopback bind host (127.0.0.1 or localhost)")
    dash.add_argument("--port", type=int, default=8766, help="bind port (default 8766)")
    args = parser.parse_args()

    try:
        if args.command == "check-paper":
            acct = os.getenv("IBKR_ACCOUNT", "") or os.getenv("IBKR_PAPER_ACCOUNT", "")
            check_paper_account(acct)
            print("[OK] IBKR Paper account verified (read-only)")
        elif args.command == "validate-config":
            cfg = Config.from_env()
            errs = cfg.validate()
            if errs:
                for err in errs:
                    print(f"[ERR] {err}", file=sys.stderr)
                return 1
            print(
                f"[OK] Config valid | mode={cfg.mode_label} | orders_allowed={cfg.orders_allowed()} | "
                f"strategy={cfg.strategy_name} | symbols={len(cfg.symbols)}"
            )
        elif args.command == "regime":
            import pandas as pd
            from .strategy import regime_risk_on

            bars = pd.read_csv(args.csv, usecols=["date", "close"])
            dates = pd.to_datetime(bars["date"], format="%Y-%m-%d", errors="raise")
            if dates.isna().any() or dates.duplicated().any() or not dates.is_monotonic_increasing:
                raise ValueError("Expected unique ascending session dates")
            signal = regime_risk_on(bars)
            if signal is None:
                raise ValueError("Insufficient or invalid completed SPY bars")
            print("RISK_ON" if signal else "RISK_OFF")
        elif args.command == "run-once":
            from .bot import IBKRTradingBot

            cfg = Config.from_env()
            bot = IBKRTradingBot(cfg)
            try:
                bot.broker.connect()
                report = bot.run_once()
                print(json.dumps(report.__dict__, indent=2, default=str))
            finally:
                bot.close()
        elif args.command == "run":
            from .bot import IBKRTradingBot

            cfg = Config.from_env()
            bot = IBKRTradingBot(cfg)
            bot.run_forever()
        elif args.command == "dashboard":
            from .dashboard import create_dashboard_server

            cfg = Config.from_env()
            server = create_dashboard_server(cfg, host=args.host, port=args.port)
            print(f"[OK] IBKR Dashboard listening on http://{args.host}:{args.port} (loopback only)")
            server.serve_forever()
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[ERR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
