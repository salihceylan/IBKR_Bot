"""Offline strategy preview and read-only Paper Gateway diagnostics."""

import argparse
import os
import sys




from .gateway import check_paper_account


def main():
    parser = argparse.ArgumentParser(prog="python -m ibkr_bot")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-paper", help="verify the expected Paper account on localhost:4002")
    preview = commands.add_parser("regime", help="evaluate completed SPY daily closes offline")
    preview.add_argument("csv", help="CSV with date,close columns in ascending trading-date order")
    args = parser.parse_args()
    try:
        if args.command == "check-paper":
            check_paper_account(os.getenv("IBKR_PAPER_ACCOUNT", ""))
            print("[OK] IBKR Paper account verified (read-only)")
        else:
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
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[ERR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
