"""IBKR Trading Bot orchestrator with Alpaca strategy/risk parity and fail-closed safety.

Runs deterministically via `run_once()` (single cycle) or `run_forever()`.
All strategy and risk decisions execute on the main thread using pure modules
(`strategy.py`, `risk.py`, `cash_parking.py`, `company_info.py`).
"""

from __future__ import annotations

import logging
import math
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Optional
from zoneinfo import ZoneInfo

from . import cash_parking, company_info
from .broker_interface import BrokerError, ReadOnlyModeError, UncertainOrderError
from .config import Config, EXIT_MODE_BRACKET, STRATEGY_PORTFOLIO
from .ibkr_client import IBKRBroker
from .ledger import OrderLedger
from .risk import (
    CircuitBreaker,
    SameDayGuard,
    affordable_quantity,
    bracket_prices,
    can_open_position,
    fractional_affordable_quantity,
    fractional_position_size,
    position_size,
    stop_distance,
)
from .snapshot import CommandQueue, SnapshotPublisher
from .state import BotState
from .strategy import (
    MomentumRotation,
    REGIME_SYMBOL,
    Signal,
    atr,
    build_portfolio,
    build_strategy,
    closes_panel,
    regime_risk_on,
    select_v5_stocks,
)


MARKET_TZ = ZoneInfo("America/New_York")
BARS_LIMIT = 270
logger = logging.getLogger("ibkr_bot")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _business_days_elapsed(start: date, end: date) -> int:
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


def _month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


@dataclass
class CycleReport:
    timestamp_utc: str
    market_open: bool
    read_only: bool
    manual_pause: bool
    ready_for_new_orders: bool
    blocking_reasons: list[str] = field(default_factory=list)
    regime_on: Optional[bool] = None
    signals: dict[str, str] = field(default_factory=dict)
    rebalance_target: Optional[list[str]] = None
    submitted_orders: list[dict] = field(default_factory=list)
    skipped_actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class IBKRTradingBot:
    """Main IBKR trading orchestrator."""

    def __init__(
        self,
        cfg: Config,
        *,
        broker: Optional[IBKRBroker] = None,
        ledger: Optional[OrderLedger] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        errors = cfg.validate()
        if errors:
            raise ValueError("Invalid IBKR configuration: " + "; ".join(errors))

        self.cfg = cfg
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._owns_ledger = ledger is None
        self.ledger = ledger or OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
        self.broker = broker or IBKRBroker(cfg, ledger=self.ledger, now_fn=self._now)

        self.state = BotState.load(
            cfg.state_path, expected_mode=cfg.mode_label, expected_account=cfg.account
        )
        # Restore persistent manual pause into ReadinessGate immediately (survives restarts!)
        self.broker.readiness.manual_pause = self.state.manual_pause

        self.snapshot_publisher = SnapshotPublisher(
            cfg.snapshot_path,
            mode=cfg.mode_label,
            account=cfg.account,
            read_only=not cfg.orders_allowed(),
        )
        self.command_queue = CommandQueue(
            cfg.command_queue_path,
            mode=cfg.mode_label,
            account=cfg.account,
        )

        self.circuit_breaker = CircuitBreaker(cfg.max_daily_loss_percent)
        self.same_day_guard = SameDayGuard()
        today = self._market_today()
        if self.state.circuit_breaker:
            try:
                self.circuit_breaker.apply_state(self.state.circuit_breaker, today)
            except Exception:
                pass
        if self.state.same_day_guard:
            try:
                self.same_day_guard.apply_state(self.state.same_day_guard, today)
            except Exception:
                pass

        self._portfolio = cfg.strategy_name == STRATEGY_PORTFOLIO
        if self._portfolio:
            self.sleeves = build_portfolio(cfg.symbols, top_k=cfg.portfolio_top_k)
            self.owners = {sym: sl.name for sl in self.sleeves for sym in sl.symbols}
            self.max_positions = sum(sl.slots for sl in self.sleeves)
            self.strategy = None
        else:
            self.sleeves = ()
            self.owners = {}
            self.max_positions = cfg.max_open_positions
            self.strategy = build_strategy(cfg.strategy_name)

        self._stop_requested = False

    def close(self) -> None:
        try:
            self._save_state()
        finally:
            try:
                self.broker.disconnect()
            except Exception:
                pass
            if self._owns_ledger:
                self.ledger.close()

    def _market_now(self) -> datetime:
        return self._now().astimezone(MARKET_TZ)

    def _market_today(self) -> date:
        return self._market_now().date()

    def _save_state(self) -> None:
        self.state.manual_pause = bool(self.broker.readiness.manual_pause)
        self.state.circuit_breaker = self.circuit_breaker.to_state()
        self.state.same_day_guard = self.same_day_guard.to_state()
        self.state.save(self.cfg.state_path)

    def _drain_commands(self) -> None:
        for item in self.command_queue.drain_matching():
            cmd = item.get("command")
            if cmd in ("pause", "durdur"):
                self.broker.readiness.manual_pause = True
                self.state.manual_pause = True
                self.state.paused_reason = str(item.get("args", {}).get("reason", "manual command"))
                self._save_state()
                logger.warning("[!] Manual pause enabled via command queue.")
            elif cmd in ("resume", "devam", "baslat"):
                self.broker.readiness.manual_pause = False
                self.state.manual_pause = False
                self.state.paused_reason = ""
                self._save_state()
                logger.info("[OK] Manual pause cleared via command queue.")

    def _prune_cooldowns(self, today: date) -> set[str]:
        days = self.cfg.portfolio_stop_cooldown_days
        if days <= 0:
            self.state.stop_cooldowns.clear()
            return set()
        expired = []
        for sym, iso in self.state.stop_cooldowns.items():
            try:
                stop_day = date.fromisoformat(iso)
            except ValueError:
                expired.append(sym)
                continue
            if _business_days_elapsed(stop_day, today) >= days:
                expired.append(sym)
        for sym in expired:
            self.state.stop_cooldowns.pop(sym, None)
        return set(self.state.stop_cooldowns)

    def _compute_order_qty(
        self,
        *,
        symbol: str,
        df,
        price: float,
        equity: float,
        spendable_usd: float,
    ) -> float:
        atr_series = atr(df, period=self.cfg.atr_period) if df is not None and len(df) > self.cfg.atr_period else None
        atr_val = float(atr_series.iloc[-1]) if atr_series is not None and not atr_series.empty and math.isfinite(float(atr_series.iloc[-1])) else None
        stop_pct = self.cfg.disaster_stop_percent if self.cfg.exit_mode != EXIT_MODE_BRACKET else self.cfg.stop_loss_percent
        dist = stop_distance(price, atr_val, stop_pct)

        usable_cash = max(0.0, spendable_usd - self.cfg.estimated_fee_usd)
        if self.cfg.fractional_shares and self.broker.is_fractionable(symbol):
            target_qty = fractional_position_size(
                equity=equity,
                price=price,
                cash_per_trade_percent=self.cfg.cash_per_trade_percent,
                risk_per_trade_percent=self.cfg.risk_per_trade_percent,
                stop_distance=dist,
            )
            max_aff = fractional_affordable_quantity(usable_cash, price)
            return min(target_qty, max_aff)

        target_int = position_size(
            equity=equity,
            price=price,
            cash_per_trade_percent=self.cfg.cash_per_trade_percent,
            risk_per_trade_percent=self.cfg.risk_per_trade_percent,
            stop_distance=dist,
        )
        max_aff_int = affordable_quantity(usable_cash, price)
        return float(min(target_int, max_aff_int))

    def _try_open_position(
        self,
        *,
        symbol: str,
        df,
        price: float,
        equity: float,
        spendable_usd: float,
        positions: dict[str, dict],
        pending_buys: set[str],
        today: date,
        report: CycleReport,
    ) -> None:
        if symbol in positions or symbol in pending_buys:
            report.skipped_actions.append(f"BUY {symbol}: already held or pending")
            return
        if symbol in self.state.blocklist:
            report.skipped_actions.append(f"BUY {symbol}: blocklisted")
            return
        if not self.same_day_guard.can_buy(symbol, today):
            report.skipped_actions.append(f"BUY {symbol}: same-day guard")
            return
        if not report.market_open:
            report.skipped_actions.append(f"BUY {symbol}: market closed")
            return
        if not self.cfg.orders_allowed():
            report.skipped_actions.append(f"BUY {symbol}: read-only mode")
            return
        ready_now, reasons_now = self.broker.readiness.can_place_new_orders(self._now())
        if not ready_now:
            report.skipped_actions.append(f"BUY {symbol}: readiness blocked ({', '.join(reasons_now)})")
            return

        qty = self._compute_order_qty(
            symbol=symbol, df=df, price=price, equity=equity, spendable_usd=spendable_usd
        )
        if qty <= 0:
            report.skipped_actions.append(f"BUY {symbol}: computed qty=0")
            return

        try:
            if self.cfg.exit_mode == EXIT_MODE_BRACKET:
                sl, tp = bracket_prices(price, self.cfg.stop_loss_percent, self.cfg.take_profit_percent)
                res = self.broker.submit_bracket_buy(
                    symbol, int(qty), sl, tp, reference_price=price
                )
            elif self.cfg.fractional_shares and self.broker.is_fractionable(symbol):
                res = self.broker.submit_fractional_buy(symbol, qty, reference_price=price)
            else:
                stop_price = round(price * (1.0 - self.cfg.disaster_stop_percent / 100.0), 2)
                res = self.broker.submit_oto_stop_buy(
                    symbol, int(qty), stop_price, reference_price=price
                )
            self.same_day_guard.record_buy(symbol, today)
            pending_buys.add(symbol)
            report.submitted_orders.append(
                {"action": "BUY", "symbol": symbol, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
            )
        except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
            report.errors.append(f"BUY {symbol}: {exc}")

    def _try_close_position(
        self,
        *,
        symbol: str,
        positions: dict[str, dict],
        today: date,
        report: CycleReport,
    ) -> None:
        if symbol not in positions:
            return
        if not self.same_day_guard.can_sell(symbol, today):
            report.skipped_actions.append(f"SELL {symbol}: same-day guard")
            return
        if not report.market_open:
            report.skipped_actions.append(f"SELL {symbol}: market closed")
            return
        if not self.cfg.orders_allowed():
            report.skipped_actions.append(f"SELL {symbol}: read-only mode")
            return
        try:
            res = self.broker.close_position(symbol)
            if res is not None:
                self.same_day_guard.record_exit(symbol, today)
                report.submitted_orders.append(
                    {"action": "SELL", "symbol": symbol, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
                )
        except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
            report.errors.append(f"SELL {symbol}: {exc}")

    def _run_portfolio_cycle(
        self,
        *,
        acct: dict,
        positions: dict[str, dict],
        pending_buys: set[str],
        today: date,
        entries_blocked: bool,
        report: CycleReport,
    ) -> None:
        frames: Dict[str, object] = {}
        for symbol in dict.fromkeys([*self.owners, REGIME_SYMBOL]):
            try:
                df = self.broker.get_historical_bars(symbol, timeframe=self.cfg.timeframe, limit=BARS_LIMIT)
                if df is not None and not df.empty:
                    frames[symbol] = df
            except Exception as exc:
                report.errors.append(f"bars {symbol}: {exc}")

        regime = regime_risk_on(frames.get(REGIME_SYMBOL))
        report.regime_on = regime
        if regime is not None:
            self.state.regime_on = regime

        equity = float(acct.get("equity", 0.0))
        spendable_usd = float(acct.get("spendable_usd", 0.0))
        cooldowns = self._prune_cooldowns(today)

        etf_sleeve = next((s for s in self.sleeves if s.kind == "signal"), None)
        if etf_sleeve is not None:
            for symbol in etf_sleeve.symbols:
                df = frames.get(symbol)
                if df is None:
                    continue
                has_pos = symbol in positions
                sig = etf_sleeve.strategy.generate_signal(df, has_position=has_pos)
                report.signals[symbol] = sig.value
                last_close = float(df["close"].iloc[-1])
                if sig == Signal.SELL and has_pos:
                    self._try_close_position(symbol=symbol, positions=positions, today=today, report=report)
                elif sig == Signal.BUY and not has_pos:
                    if entries_blocked or regime is not True:
                        report.skipped_actions.append(f"BUY {symbol}: regime risk-off/unknown or entries blocked")
                        continue
                    if symbol in cooldowns:
                        report.skipped_actions.append(f"BUY {symbol}: stop cooldown active")
                        continue
                    owned_etfs = (set(positions) | pending_buys) & set(etf_sleeve.symbols)
                    if len(owned_etfs) >= etf_sleeve.slots:
                        report.skipped_actions.append(f"BUY {symbol}: ETF sleeve full")
                        continue
                    self._try_open_position(
                        symbol=symbol,
                        df=df,
                        price=last_close,
                        equity=equity,
                        spendable_usd=spendable_usd,
                        positions=positions,
                        pending_buys=pending_buys,
                        today=today,
                        report=report,
                    )

        stock_sleeve = next((s for s in self.sleeves if s.kind == "rotation"), None)
        if stock_sleeve is not None and stock_sleeve.symbols and not self.broker.readiness.manual_pause:
            month = _month_key(today)
            if report.market_open and self.state.rebalanced_month != month:
                if regime is None:
                    report.skipped_actions.append(f"rebalance {month}: regime unknown (fail-closed)")
                elif regime is False:
                    target: set[str] = set()
                    report.rebalance_target = []
                    for sym in stock_sleeve.symbols:
                        if sym in positions:
                            self._try_close_position(symbol=sym, positions=positions, today=today, report=report)
                    if self.cfg.orders_allowed() and not report.errors:
                        self.state.rebalanced_month = month
                else:
                    missing = [sym for sym in stock_sleeve.symbols if sym not in frames]
                    if missing:
                        report.skipped_actions.append(f"rebalance {month}: missing bars ({len(missing)} symbols)")
                    else:
                        panel = closes_panel({sym: frames[sym] for sym in stock_sleeve.symbols})
                        if isinstance(stock_sleeve.strategy, MomentumRotation) and (
                            self.cfg.portfolio_max_per_sector > 0
                            or self.cfg.portfolio_entry_trend_sma >= 2
                            or self.cfg.portfolio_stop_cooldown_days > 0
                        ):
                            sector_of = (
                                (lambda s: (c.sector if (c := company_info.lookup(s)) is not None else None))
                                if self.cfg.portfolio_max_per_sector > 0
                                else None
                            )
                            picked = set(
                                select_v5_stocks(
                                    panel,
                                    top_k=stock_sleeve.strategy.top_k,
                                    lookback=stock_sleeve.strategy.lookback,
                                    skip=stock_sleeve.strategy.skip,
                                    absolute_filter=stock_sleeve.strategy.absolute_filter,
                                    max_per_sector=self.cfg.portfolio_max_per_sector or None,
                                    sector_of=sector_of,
                                    entry_trend_sma=self.cfg.portfolio_entry_trend_sma or None,
                                    excluded=cooldowns or None,
                                )
                            )
                        else:
                            held_stocks = {s for s in stock_sleeve.symbols if s in positions}
                            picked = stock_sleeve.strategy.select(panel, current_holdings=held_stocks)

                        target = {str(s) for s in picked} & set(stock_sleeve.symbols)
                        report.rebalance_target = sorted(target)

                        for sym in stock_sleeve.symbols:
                            if sym in positions and sym not in target:
                                self._try_close_position(symbol=sym, positions=positions, today=today, report=report)

                        if not entries_blocked:
                            for sym in sorted(target):
                                if sym not in positions:
                                    df = frames[sym]
                                    self._try_open_position(
                                        symbol=sym,
                                        df=df,
                                        price=float(df["close"].iloc[-1]),
                                        equity=equity,
                                        spendable_usd=spendable_usd,
                                        positions=positions,
                                        pending_buys=pending_buys,
                                        today=today,
                                        report=report,
                                    )
                        if self.cfg.orders_allowed() and not report.errors:
                            self.state.rebalanced_month = month

        # Cash parking (pure rules from cash_parking.py)
        park_sym = self.cfg.cash_parking_symbol
        after_t = cash_parking.parse_after_et(self.cfg.cash_parking_after_et)
        if (
            park_sym
            and after_t is not None
            and report.market_open
            and self.cfg.orders_allowed()
            and report.ready_for_new_orders
            and self.state.last_park_day != today.isoformat()
            and cash_parking.window_open(self._market_now().time(), after_t)
        ):
            idle = cash_parking.idle_cash(
                acct.get("spendable_usd", 0.0),
                0.0,
                equity,
                self.cfg.cash_parking_min_pct,
            )
            park_price = self.broker.get_latest_price(park_sym)
            if idle is not None and park_price is not None:
                park_qty = (
                    cash_parking.park_quantity_fractional(idle, park_price)
                    if (self.cfg.fractional_shares and self.broker.is_fractionable(park_sym))
                    else float(cash_parking.park_quantity(idle, park_price))
                )
                if park_qty > 0:
                    try:
                        res = self.broker.submit_park_buy(park_sym, park_qty, reference_price=park_price)
                        self.state.last_park_day = today.isoformat()
                        report.submitted_orders.append(
                            {"action": "PARK_BUY", "symbol": park_sym, "qty": res.qty, "order_ref": res.order_ref}
                        )
                    except (ReadOnlyModeError, BrokerError, ValueError) as exc:
                        report.errors.append(f"PARK_BUY {park_sym}: {exc}")

    def _run_single_strategy_cycle(
        self,
        *,
        acct: dict,
        positions: dict[str, dict],
        pending_buys: set[str],
        today: date,
        entries_blocked: bool,
        report: CycleReport,
    ) -> None:
        equity = float(acct.get("equity", 0.0))
        spendable_usd = float(acct.get("spendable_usd", 0.0))

        for symbol in self.cfg.symbols:
            try:
                df = self.broker.get_historical_bars(symbol, timeframe=self.cfg.timeframe, limit=BARS_LIMIT)
                if df is None or df.empty:
                    continue
            except Exception as exc:
                report.errors.append(f"bars {symbol}: {exc}")
                continue

            has_pos = symbol in positions
            sig = self.strategy.generate_signal(df, has_position=has_pos)
            report.signals[symbol] = sig.value
            last_close = float(df["close"].iloc[-1])

            if sig == Signal.SELL and has_pos:
                self._try_close_position(symbol=symbol, positions=positions, today=today, report=report)
            elif sig == Signal.BUY and not has_pos:
                if entries_blocked:
                    report.skipped_actions.append(f"BUY {symbol}: entries blocked")
                    continue
                open_count = len(set(positions) | pending_buys)
                if not can_open_position(open_count, self.max_positions):
                    report.skipped_actions.append(f"BUY {symbol}: max open positions reached")
                    continue
                self._try_open_position(
                    symbol=symbol,
                    df=df,
                    price=last_close,
                    equity=equity,
                    spendable_usd=spendable_usd,
                    positions=positions,
                    pending_buys=pending_buys,
                    today=today,
                    report=report,
                )

    def run_once(self) -> CycleReport:
        """Execute one deterministic reconciliation + strategy + snapshot cycle."""
        self._drain_commands()
        today = self._market_today()
        acct_info = self.broker.reconcile()
        acct = acct_info.to_dict()
        positions = self.broker.get_open_positions()
        open_orders = self.broker.get_open_orders()
        pending_buys = self.broker.get_pending_buy_symbols()

        self.same_day_guard.sync_positions(set(positions), today)
        tripped = self.circuit_breaker.update(float(acct["equity"]), today)

        # Fetch fresh data check before evaluating readiness for new entries
        market_open = self.broker.is_market_open()
        ready, reasons = self.broker.readiness.can_place_new_orders(self._now())
        entries_blocked = tripped or self.broker.readiness.manual_pause

        report = CycleReport(
            timestamp_utc=self._now().isoformat(),
            market_open=market_open,
            read_only=not self.cfg.orders_allowed(),
            manual_pause=self.broker.readiness.manual_pause,
            ready_for_new_orders=ready,
            blocking_reasons=list(reasons),
        )

        if self._portfolio:
            self._run_portfolio_cycle(
                acct=acct,
                positions=positions,
                pending_buys=pending_buys,
                today=today,
                entries_blocked=entries_blocked,
                report=report,
            )
        else:
            self._run_single_strategy_cycle(
                acct=acct,
                positions=positions,
                pending_buys=pending_buys,
                today=today,
                entries_blocked=entries_blocked,
                report=report,
            )

        # Recompute readiness after cycle data fetches & any uncertain orders
        ready_after, reasons_after = self.broker.readiness.can_place_new_orders(self._now())
        report.ready_for_new_orders = ready_after
        report.blocking_reasons = list(reasons_after)

        uncertain_dicts = [
            {
                "order_ref": o.order_ref,
                "symbol": o.symbol,
                "side": o.side,
                "qty": o.qty,
                "notes": o.notes,
            }
            for o in self.ledger.list_uncertain_orders()
        ]
        self.snapshot_publisher.publish(
            readiness=self.broker.readiness.to_status_dict(self._now()),
            account_info=acct,
            positions=positions,
            open_orders=open_orders,
            uncertain_orders=uncertain_dicts,
            manual_pause=self.broker.readiness.manual_pause,
            regime_on=self.state.regime_on,
            extra={
                "strategy": self.cfg.strategy_name,
                "circuit_breaker_tripped": tripped,
                "last_cycle_errors": report.errors[-5:],
            },
        )
        self._save_state()
        return report

    def run_forever(self) -> None:
        _configure_stdio()

        def _handle_stop(_signum, _frame):
            self._stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass

        self.broker.connect()
        try:
            while not self._stop_requested:
                try:
                    self.run_once()
                except Exception as exc:
                    logger.error(f"[ERR] Cycle error: {type(exc).__name__}: {exc}")
                deadline = time.monotonic() + self.cfg.check_interval
                while not self._stop_requested and time.monotonic() < deadline:
                    self._drain_commands()
                    time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))
        finally:
            self.close()
