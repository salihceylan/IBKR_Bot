"""IBKR Trading Bot orchestrator with full Alpaca strategy/risk parity and fail-closed safety.

Features:
- Dual-sleeve portfolio (ETF SMA trend + monthly v5-S stock momentum with GICS sector cap,
  entry SMA50, 20-business-day stop cooldown, and SPY SMA200 regime filter) plus single-symbol
  strategies (`trend`, `mean_reversion`, `combined`, `sma`).
- Multi-step persistent monthly rebalance (sells complete first; buys retry same NY day;
  config fingerprint check; top-up support for underweight holdings).
- Automatic protective stop audit, restoration, consolidation, and stop-exit cooldown detection.
- Automatic `BIL` cash parking and pre-buy cash unparking (`cash_parking.py`).
- Append-only trade journal (`trade_journal.py`) for `/why` observability.
"""

from __future__ import annotations

import logging
import math
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Optional
from zoneinfo import ZoneInfo

from . import cash_parking, company_info, news_ai, news_feed, news_log, news_rules, peer_compare, profit_report, trade_journal
from .broker_interface import BrokerError, ReadOnlyModeError, UncertainOrderError
from .config import Config, EXIT_MODE_BRACKET, STRATEGY_PORTFOLIO, mask_account
from .ibkr_client import IBKRBroker
from .ledger import OrderLedger
from .notifier import TelegramNotifier
from .risk import (
    CircuitBreaker,
    SameDayGuard,
    affordable_quantity,
    bracket_prices,
    can_open_position,
    floor_qty,
    fractional_affordable_quantity,
    fractional_position_size,
    is_whole_qty,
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
TOPUP_THRESHOLD_PP = 1.0
EARLIEST_EARLY_CLOSE_ET = dt_time(13, 0)
CLOSE_CONFIRM_CYCLES = 2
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
        notifier: Optional[TelegramNotifier] = None,
        news_fetcher: Optional[Callable[[list[str]], list[dict]]] = None,
    ):
        errors = cfg.validate()
        if errors:
            raise ValueError("Invalid IBKR configuration: " + "; ".join(errors))

        self.cfg = cfg
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._owns_ledger = ledger is None
        self.ledger = ledger or OrderLedger(cfg.ledger_path, lock_path=cfg.lock_path)
        self.broker = broker or IBKRBroker(cfg, ledger=self.ledger, now_fn=self._now)
        self.journal_dir: Path = cfg.log_dir / "trades"

        self.state = BotState.load(
            cfg.state_path, expected_mode=cfg.mode_label, expected_account=cfg.account
        )
        # Restore persistent manual pause into ReadinessGate immediately (survives restarts)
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

        self.notifier = (
            notifier
            if notifier is not None
            else TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
        )
        self._news_fetcher = news_fetcher or news_feed.fetch_yahoo_rss_news
        self.news_dir: Path = cfg.log_dir / "news"
        self.news_ai_dir: Path = cfg.log_dir / "news_ai"
        self._news_seen: Optional[news_log.SeenIds] = None
        self._last_news_poll_at: Optional[datetime] = None
        self._last_symbol_stats: dict[str, dict] = {}
        self._last_regime_detail: dict = {}
        self._last_signals: dict[str, str] = {}
        self._online_announced: bool = False
        self._disconnected_since: Optional[datetime] = None
        self._closed_cycles_streak: int = 0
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

    def _managed_symbols(self) -> set[str]:
        return set(self.owners) if self._portfolio else set(self.cfg.symbols)

    def _park_symbol(self) -> str:
        return cash_parking.canonical_symbol(self.cfg.cash_parking_symbol)

    def _save_state(self) -> None:
        self.state.manual_pause = bool(self.broker.readiness.manual_pause)
        self.state.circuit_breaker = self.circuit_breaker.to_state()
        self.state.same_day_guard = self.same_day_guard.to_state()
        self.state.save(self.cfg.state_path)

    def _journal(
        self,
        *,
        action: str,
        symbol: str,
        reason: str,
        qty: Optional[float] = None,
        price: Optional[float] = None,
        order_ref: str = "",
        order_id: Optional[int] = None,
        details: Optional[dict] = None,
    ) -> None:
        trade_journal.record_trade(
            self.journal_dir,
            action=action,
            symbol=symbol,
            reason=reason,
            qty=qty,
            price=price,
            order_ref=order_ref,
            order_id=order_id,
            details=details,
            when=self._now(),
        )
        self.notifier.notify_trade(
            mode=self.cfg.mode_label,
            action=action,
            symbol=symbol,
            qty=qty,
            price=price,
            reason=reason,
        )

    def _parse_utc(self, raw: Optional[str]) -> Optional[datetime]:
        if not raw or not isinstance(raw, str):
            return None
        try:
            dt = datetime.fromisoformat(raw.strip())
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _is_quiet(self) -> bool:
        until = self._parse_utc(self.state.quiet_until_utc)
        if until is None:
            return False
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)
        if now < until:
            return True
        self.state.quiet_until_utc = None
        return False

    def _canonical(self, symbol: str) -> str:
        clean = str(symbol or "").strip().upper().replace("-", ".")
        return company_info.canonical_symbol(clean) or clean

    def _current_positions_for_command(self) -> dict[str, dict]:
        if self.broker.transport.is_connected():
            try:
                return dict(self.broker.get_open_positions() or {})
            except Exception:
                pass
        prev = SnapshotPublisher.read(self.cfg.snapshot_path)
        if isinstance(prev, dict) and isinstance(prev.get("positions"), dict):
            return dict(prev["positions"])
        return {}

    def _execute_confirmed_action(self, pending: dict) -> None:
        action = str(pending.get("action") or "").lower()
        sym = str(pending.get("symbol") or "").upper()
        if not self.cfg.orders_allowed():
            self.notifier.send(
                "Onay reddedildi: Bot salt okunur modda (IBKR_READ_ONLY=true)."
            )
            return
        if not (self.broker.transport.is_connected() and self.broker.readiness.connected):
            self.notifier.send(
                "Onay reddedildi: IB Gateway bağlantısı yok. Yeniden giriş için /ekran yazabilirsiniz."
            )
            return
        if not self.broker.is_market_open():
            self.notifier.send(
                "Onay reddedildi: ABD borsası şu an kapalı; piyasa açıkken tekrar deneyin."
            )
            return

        today = self._market_today()
        if action == "sat" and sym:
            positions = self.broker.get_open_positions()
            if sym not in positions:
                self.notifier.send(f"Satış yapılmadı: {sym} artık açık pozisyonlarda değil.")
                return
            pos = positions[sym]
            try:
                res = self.broker.close_position(sym)
                if res is None:
                    self.notifier.send(f"Satış yapılmadı: {sym} pozisyonu bulunamadı.")
                    return
                self.same_day_guard.record_exit(sym, today)
                self._journal(
                    action="MANUAL_SELL",
                    symbol=sym,
                    reason="Telegram /sat + /onayla manuel pozisyon kapatma",
                    qty=res.qty,
                    price=float(pos.get("current_price", 0.0)) or None,
                    order_ref=res.order_ref,
                    order_id=res.order_id,
                )
                self._save_state()
            except Exception as exc:
                self.notifier.send(f"Manuel satış hatası ({sym}): {type(exc).__name__}: {exc}")
        elif action == "acil_nakit":
            self.broker.readiness.manual_pause = True
            self.state.manual_pause = True
            self.state.paused_reason = "Telegram /acil_nakit"
            try:
                results = self.broker.close_all_positions()
                for res in results:
                    self.same_day_guard.record_exit(res.symbol, today)
                    self._journal(
                        action="EMERGENCY_EXIT",
                        symbol=res.symbol,
                        reason="Telegram /acil_nakit + /onayla acil nakit çıkışı",
                        qty=res.qty,
                        order_ref=res.order_ref,
                        order_id=res.order_id,
                    )
                self._save_state()
                self.notifier.send(
                    f"ACİL NAKİT TAMAMLANDI: {len(results)} pozisyon kapatma emri gönderildi ve yeni alımlar duraklatıldı."
                )
            except Exception as exc:
                self._save_state()
                self.notifier.send(f"Acil nakit hatası: {type(exc).__name__}: {exc}")

    def _drain_commands(self) -> None:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        for item in self.command_queue.drain_matching():
            cmd = str(item.get("command") or "").strip().lower()
            args = item.get("args") if isinstance(item.get("args"), dict) else {}
            created_at = self._parse_utc(item.get("created_at"))
            stale_cmd = created_at is None or (now - created_at).total_seconds() > 300.0

            if cmd in ("pause", "durdur"):
                self.broker.readiness.manual_pause = True
                self.state.manual_pause = True
                self.state.paused_reason = str(args.get("reason", "manual command"))
                self._save_state()
                logger.warning("[!] Manual pause enabled via command queue.")
            elif cmd in ("resume", "devam", "baslat"):
                self.broker.readiness.manual_pause = False
                self.state.manual_pause = False
                self.state.paused_reason = ""
                self._save_state()
                logger.info("[OK] Manual pause cleared via command queue.")
            elif cmd == "engelle":
                sym = self._canonical(args.get("symbol", ""))
                if not sym:
                    continue
                if sym not in self.state.blocklist:
                    self.state.blocklist = sorted(set(self.state.blocklist) | {sym})
                    self._save_state()
                self.notifier.send(f"{sym} engelli listesine eklendi (yeni alım yapılmayacak).")
            elif cmd == "izin":
                sym = self._canonical(args.get("symbol", ""))
                if not sym:
                    continue
                if sym in self.state.blocklist:
                    self.state.blocklist = sorted(s for s in self.state.blocklist if s != sym)
                    self._save_state()
                    self.notifier.send(f"{sym} engelli listesinden çıkarıldı.")
                else:
                    self.notifier.send(f"{sym} zaten engelli listesinde değildi.")
            elif cmd == "sessiz":
                try:
                    hours = max(1, min(168, int(args.get("hours", 12))))
                except (TypeError, ValueError):
                    hours = 12
                until = now + timedelta(hours=hours)
                self.state.quiet_until_utc = until.isoformat()
                self._save_state()
                self.notifier.send(
                    f"Sessiz mod açıldı ({hours} saat). Rutin piyasa/rapor mesajları susturuldu; kritik uyarılar ve işlem bildirimleri açık kalır."
                )
            elif cmd == "sesli":
                self.state.quiet_until_utc = None
                self._save_state()
                self.notifier.send("Sessiz mod kapatıldı; tüm bildirimler yeniden aktif.")
            elif cmd == "iptal":
                had = self.state.pending_confirm is not None
                self.state.pending_confirm = None
                self._save_state()
                self.notifier.send(
                    "Bekleyen onay iptal edildi." if had else "Zaten bekleyen bir onay yoktu."
                )
            elif cmd == "sat":
                if stale_cmd:
                    self.notifier.send("Eski tarihli /sat komutu güvenlik nedeniyle yok sayıldı.")
                    continue
                sym = self._canonical(args.get("symbol", ""))
                positions = self._current_positions_for_command()
                if not sym or sym not in positions:
                    self.notifier.send(f"Satış başlatılamadı: {sym or '?'} açık pozisyonlarda bulunamadı.")
                    continue
                qty = float(positions[sym].get("qty", 0.0))
                self.state.pending_confirm = {
                    "action": "sat",
                    "symbol": sym,
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(seconds=300)).isoformat(),
                }
                self._save_state()
                self.notifier.send(
                    f"ONAY GEREKLİ: {sym} ({qty:g} adet) pozisyonu piyasa emriyle kapatılacak.\n"
                    f"5 dakika içinde onaylamak için /onayla, vazgeçmek için /iptal yazın."
                )
            elif cmd == "acil_nakit":
                if stale_cmd:
                    self.notifier.send("Eski tarihli /acil_nakit komutu güvenlik nedeniyle yok sayıldı.")
                    continue
                positions = self._current_positions_for_command()
                self.state.pending_confirm = {
                    "action": "acil_nakit",
                    "symbol": None,
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(seconds=300)).isoformat(),
                }
                self._save_state()
                self.notifier.send(
                    f"ACİL NAKİT ONAYI GEREKLİ: {len(positions)} açık pozisyon kapatılacak ve yeni alımlar duraklatılacak.\n"
                    f"5 dakika içinde onaylamak için /onayla, vazgeçmek için /iptal yazın."
                )
            elif cmd == "onayla":
                pending = self.state.pending_confirm
                self.state.pending_confirm = None
                self._save_state()
                if stale_cmd:
                    self.notifier.send("Eski tarihli /onayla komutu güvenlik nedeniyle yok sayıldı.")
                    continue
                if not isinstance(pending, dict):
                    self.notifier.send("Bekleyen onay işlemi yok.")
                    continue
                exp = self._parse_utc(pending.get("expires_at"))
                if exp is None or now > exp:
                    self.notifier.send("Bekleyen onayın 5 dakikalık süresi doldu; komutu yeniden verin.")
                    continue
                self._execute_confirmed_action(pending)

    # ------------------------------------------------------------------
    # Stop cooldown & protective stop audit / restoration / consolidation
    # ------------------------------------------------------------------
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

    def _record_external_exits_and_cooldowns(self, newly_gone: set[str], today: date) -> None:
        """Record stop cooldowns & journal entries for positions closed outside signal exits (e.g. disaster stop)."""
        managed = self._managed_symbols()
        park_sym = self._park_symbol()
        for sym in sorted(newly_gone):
            if sym == park_sym or sym not in managed:
                continue
            if self._portfolio and self.cfg.portfolio_stop_cooldown_days > 0:
                self.state.stop_cooldowns[sym] = today.isoformat()
            self._journal(
                action="STOP_EXIT",
                symbol=sym,
                reason=f"Position closed externally (likely protective stop); cooldown={self.cfg.portfolio_stop_cooldown_days}d",
                details={"cooldown_days": self.cfg.portfolio_stop_cooldown_days},
            )

    def _audit_protective_stops(
        self,
        *,
        positions: dict[str, dict],
        open_orders: list[dict],
        market_open: bool,
        report: CycleReport,
    ) -> None:
        """Ensure every managed open position has exactly ONE bot protective STP covering its full qty."""
        if not self.cfg.orders_allowed() or not market_open:
            return
        can_protect, _reasons = self.broker.readiness.can_manage_protection(self._now())
        if not can_protect:
            return

        managed = self._managed_symbols()
        park_sym = self._park_symbol()
        stop_pct = (
            self.cfg.stop_loss_percent
            if self.cfg.exit_mode == EXIT_MODE_BRACKET
            else self.cfg.disaster_stop_percent
        )

        for sym in sorted(positions):
            if sym == park_sym or sym not in managed:
                continue
            pos = positions[sym]
            pos_qty = float(pos.get("qty", 0.0))
            if pos_qty <= 0:
                continue

            bot_stops = [
                o
                for o in open_orders
                if str(o.get("symbol", "")).upper() == sym
                and o.get("is_bot_order")
                and str(o.get("side", "")).lower() == "sell"
                and str(o.get("type", "")).lower() == "stp"
            ]
            covered_qty = sum(float(o.get("remaining_qty", o.get("qty", 0.0))) for o in bot_stops)

            needs_restore = len(bot_stops) == 0
            needs_consolidate = len(bot_stops) > 1 or (
                len(bot_stops) == 1 and abs(covered_qty - pos_qty) > 1e-4
            )
            if not needs_restore and not needs_consolidate:
                continue

            avg_entry = float(pos.get("avg_entry_price", 0.0))
            cur_price = float(pos.get("current_price", 0.0)) or avg_entry
            if cur_price <= 0:
                cur_price = self.broker.get_latest_price(sym) or 0.0
            base_price = avg_entry if avg_entry > 0 else cur_price
            if base_price <= 0 or cur_price <= 0:
                continue

            raw_stop = round(base_price * (1.0 - stop_pct / 100.0), 2)
            safe_stop = round(min(raw_stop, cur_price * 0.995), 2)
            if safe_stop <= 0:
                continue

            try:
                if needs_consolidate:
                    if not self.broker.cancel_orders_and_wait(sym):
                        report.errors.append(f"STOP {sym}: failed to cancel old stops before consolidation")
                        continue
                if is_whole_qty(pos_qty):
                    res = self.broker.submit_protective_stop(sym, int(round(pos_qty)), safe_stop)
                else:
                    res = self.broker.submit_day_stop(sym, floor_qty(pos_qty), safe_stop)
                act = "CONSOLIDATE_STOP" if needs_consolidate else "PROTECTIVE_STOP"
                reason = (
                    f"Consolidated {len(bot_stops)} stops ({covered_qty:g} -> {pos_qty:g}) @ ${safe_stop:.2f}"
                    if needs_consolidate
                    else f"Restored missing protective stop (-{stop_pct:g}%) @ ${safe_stop:.2f}"
                )
                report.submitted_orders.append(
                    {"action": act, "symbol": sym, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
                )
                self._journal(
                    action=act,
                    symbol=sym,
                    reason=reason,
                    qty=res.qty,
                    price=safe_stop,
                    order_ref=res.order_ref,
                    order_id=res.order_id,
                )
            except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
                report.errors.append(f"STOP {sym}: {exc}")

    # ------------------------------------------------------------------
    # Position sizing, automatic BIL unpark, and order execution
    # ------------------------------------------------------------------
    def _target_order_qty(self, *, symbol: str, df, price: float, equity: float) -> float:
        atr_series = atr(df, period=self.cfg.atr_period) if df is not None and len(df) > self.cfg.atr_period else None
        atr_val = (
            float(atr_series.iloc[-1])
            if atr_series is not None and not atr_series.empty and math.isfinite(float(atr_series.iloc[-1]))
            else None
        )
        stop_pct = self.cfg.disaster_stop_percent if self.cfg.exit_mode != EXIT_MODE_BRACKET else self.cfg.stop_loss_percent
        dist = stop_distance(price, atr_val, stop_pct)

        if self.cfg.fractional_shares and self.broker.is_fractionable(symbol):
            return fractional_position_size(
                equity=equity,
                price=price,
                cash_per_trade_percent=self.cfg.cash_per_trade_percent,
                risk_per_trade_percent=self.cfg.risk_per_trade_percent,
                stop_distance=dist,
            )
        return float(
            position_size(
                equity=equity,
                price=price,
                cash_per_trade_percent=self.cfg.cash_per_trade_percent,
                risk_per_trade_percent=self.cfg.risk_per_trade_percent,
                stop_distance=dist,
            )
        )

    def _cap_qty_to_cash(self, *, symbol: str, desired_qty: float, price: float, spendable_usd: float) -> float:
        usable_cash = max(0.0, spendable_usd - self.cfg.estimated_fee_usd)
        if self.cfg.fractional_shares and self.broker.is_fractionable(symbol):
            return min(desired_qty, fractional_affordable_quantity(usable_cash, price))
        return float(min(int(desired_qty), affordable_quantity(usable_cash, price)))

    def _unpark_cash_if_needed(
        self,
        *,
        needed_usd: float,
        acct: dict,
        positions: dict[str, dict],
        report: CycleReport,
    ) -> float:
        """If spendable USD is short for a strategy buy and cash-parking shares are held, sell enough to free cash."""
        spendable = float(acct.get("spendable_usd", 0.0))
        park_sym = self._park_symbol()
        if not park_sym or spendable + 1e-9 >= needed_usd:
            return spendable
        park_pos = positions.get(park_sym)
        if not park_pos:
            return spendable
        held_qty = float(park_pos.get("qty", 0.0))
        if held_qty <= 0:
            return spendable

        park_price = float(park_pos.get("current_price", 0.0)) or (self.broker.get_latest_price(park_sym) or 0.0)
        if park_price <= 0:
            return spendable

        shortfall = needed_usd - spendable
        use_frac = self.cfg.fractional_shares and self.broker.is_fractionable(park_sym)
        sell_qty = (
            cash_parking.unpark_quantity_fractional(shortfall, park_price, held_qty)
            if use_frac
            else float(cash_parking.unpark_quantity(shortfall, park_price, held_qty))
        )
        if sell_qty <= 0:
            return spendable

        try:
            res = self.broker.submit_park_sell(park_sym, sell_qty)
            self.broker.wait_for_fill(res.order_id, timeout=20.0)
            report.submitted_orders.append(
                {"action": "PARK_SELL", "symbol": park_sym, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
            )
            self._journal(
                action="UNPARK",
                symbol=park_sym,
                reason=f"Freed cash for strategy entry (shortfall=${shortfall:.2f})",
                qty=res.qty,
                price=park_price,
                order_ref=res.order_ref,
                order_id=res.order_id,
            )
            refreshed_acct = self.broker.get_account_info()
            acct.update(refreshed_acct)
            refreshed_pos = self.broker.get_open_positions()
            positions.clear()
            positions.update(refreshed_pos)
            return float(acct.get("spendable_usd", 0.0))
        except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
            report.errors.append(f"UNPARK {park_sym}: {exc}")
            return spendable

    def _try_open_position(
        self,
        *,
        symbol: str,
        df,
        price: float,
        acct: dict,
        positions: dict[str, dict],
        pending_buys: set[str],
        today: date,
        report: CycleReport,
        reason: str = "strategy signal",
        topup: bool = False,
    ) -> bool:
        if not topup and (symbol in positions or symbol in pending_buys):
            report.skipped_actions.append(f"BUY {symbol}: already held or pending")
            return False
        if topup and symbol in pending_buys:
            report.skipped_actions.append(f"TOPUP {symbol}: buy already pending")
            return False
        if symbol in self.state.blocklist:
            report.skipped_actions.append(f"BUY {symbol}: blocklisted")
            return False
        if not self.same_day_guard.can_buy(symbol, today):
            report.skipped_actions.append(f"BUY {symbol}: same-day guard")
            return False
        if not report.market_open:
            report.skipped_actions.append(f"BUY {symbol}: market closed")
            return False
        if not self.cfg.orders_allowed():
            report.skipped_actions.append(f"BUY {symbol}: read-only mode")
            return False
        ready_now, reasons_now = self.broker.readiness.can_place_new_orders(self._now())
        if not ready_now:
            report.skipped_actions.append(f"BUY {symbol}: readiness blocked ({', '.join(reasons_now)})")
            return False

        equity = float(acct.get("equity", 0.0))
        desired_qty = self._target_order_qty(symbol=symbol, df=df, price=price, equity=equity)
        if topup and symbol in positions:
            held = float(positions[symbol].get("qty", 0.0))
            desired_qty = max(0.0, desired_qty - held)
            if not (self.cfg.fractional_shares and self.broker.is_fractionable(symbol)):
                desired_qty = float(math.floor(desired_qty))
        if desired_qty <= 0:
            report.skipped_actions.append(f"BUY {symbol}: computed qty=0")
            return False

        needed_usd = desired_qty * price + self.cfg.estimated_fee_usd
        spendable_usd = self._unpark_cash_if_needed(
            needed_usd=needed_usd, acct=acct, positions=positions, report=report
        )
        qty = self._cap_qty_to_cash(symbol=symbol, desired_qty=desired_qty, price=price, spendable_usd=spendable_usd)
        if qty <= 0:
            report.skipped_actions.append(f"BUY {symbol}: insufficient spendable USD (${spendable_usd:.2f})")
            return False

        try:
            if self.cfg.exit_mode == EXIT_MODE_BRACKET:
                sl, tp = bracket_prices(price, self.cfg.stop_loss_percent, self.cfg.take_profit_percent)
                res = self.broker.submit_bracket_buy(symbol, int(qty), sl, tp, reference_price=price)
            elif self.cfg.fractional_shares and self.broker.is_fractionable(symbol):
                res = self.broker.submit_fractional_buy(symbol, qty, reference_price=price)
            else:
                stop_price = round(price * (1.0 - self.cfg.disaster_stop_percent / 100.0), 2)
                res = self.broker.submit_oto_stop_buy(symbol, int(qty), stop_price, reference_price=price)
            self.same_day_guard.record_buy(symbol, today)
            pending_buys.add(symbol)
            acct["spendable_usd"] = max(0.0, spendable_usd - (float(res.qty) * price + self.cfg.estimated_fee_usd))
            act = "TOPUP" if topup else "BUY"
            report.submitted_orders.append(
                {"action": act, "symbol": symbol, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
            )
            self._journal(
                action=act,
                symbol=symbol,
                reason=reason,
                qty=res.qty,
                price=price,
                order_ref=res.order_ref,
                order_id=res.order_id,
            )
            return True
        except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
            report.errors.append(f"BUY {symbol}: {exc}")
            return False

    def _try_close_position(
        self,
        *,
        symbol: str,
        positions: dict[str, dict],
        today: date,
        report: CycleReport,
        reason: str = "strategy exit",
    ) -> bool:
        if symbol not in positions:
            return True
        if not self.same_day_guard.can_sell(symbol, today):
            report.skipped_actions.append(f"SELL {symbol}: same-day guard")
            return False
        if not report.market_open:
            report.skipped_actions.append(f"SELL {symbol}: market closed")
            return False
        if not self.cfg.orders_allowed():
            report.skipped_actions.append(f"SELL {symbol}: read-only mode")
            return False
        try:
            pos = positions[symbol]
            res = self.broker.close_position(symbol)
            if res is not None:
                self.same_day_guard.record_exit(symbol, today)
                report.submitted_orders.append(
                    {"action": "SELL", "symbol": symbol, "qty": res.qty, "order_ref": res.order_ref, "order_id": res.order_id}
                )
                self._journal(
                    action="SELL",
                    symbol=symbol,
                    reason=reason,
                    qty=res.qty,
                    price=float(pos.get("current_price", 0.0)) or None,
                    order_ref=res.order_ref,
                    order_id=res.order_id,
                )
            return True
        except (ReadOnlyModeError, UncertainOrderError, BrokerError, ValueError) as exc:
            report.errors.append(f"SELL {symbol}: {exc}")
            return False

    # ------------------------------------------------------------------
    # Multi-step persistent monthly rebalance
    # ------------------------------------------------------------------
    def _rebalance_fingerprint(self, sleeve) -> dict:
        top_k = getattr(sleeve.strategy, "top_k", self.cfg.portfolio_top_k)
        return {"top_k": int(top_k), "stocks": sorted(sleeve.symbols)}

    def _month_rebalanced(self, sleeve, today: date) -> bool:
        month = _month_key(today)
        if self.state.rebalanced_month != month:
            return False
        rec = self.state.rebalance
        return (
            isinstance(rec, dict)
            and rec.get("month") == month
            and rec.get("fingerprint") == self._rebalance_fingerprint(sleeve)
        )

    def _topup_candidates(self, sleeve, target: set[str], positions: dict[str, dict], equity: float) -> list[str]:
        if not (math.isfinite(equity) and equity > 0):
            return []
        candidates: list[str] = []
        for sym in sorted(target):
            if sym not in positions or sym in self.state.blocklist:
                continue
            pos = positions[sym]
            val = float(pos.get("market_value", 0.0))
            if val <= 0:
                val = float(pos.get("qty", 0.0)) * float(pos.get("current_price", 0.0))
            deficit_pp = self.cfg.cash_per_trade_percent - (val / equity * 100.0)
            if deficit_pp > TOPUP_THRESHOLD_PP + 1e-9:
                candidates.append(sym)
        return candidates

    def _start_rebalance(
        self,
        *,
        sleeve,
        frames: Dict[str, object],
        regime: Optional[bool],
        positions: dict[str, dict],
        equity: float,
        cooldowns: set[str],
        today: date,
        report: CycleReport,
    ) -> bool:
        month = _month_key(today)
        if regime is None:
            report.skipped_actions.append(f"rebalance {month}: regime unknown (fail-closed)")
            return False

        held = [sym for sym in sleeve.symbols if sym in positions]
        if regime is False:
            target: set[str] = set()
        else:
            missing = [sym for sym in sleeve.symbols if sym not in frames]
            if missing:
                report.skipped_actions.append(f"rebalance {month}: missing bars ({len(missing)} symbols)")
                return False
            panel = closes_panel({sym: frames[sym] for sym in sleeve.symbols})
            if isinstance(sleeve.strategy, MomentumRotation) and (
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
                        top_k=sleeve.strategy.top_k,
                        lookback=sleeve.strategy.lookback,
                        skip=sleeve.strategy.skip,
                        absolute_filter=sleeve.strategy.absolute_filter,
                        max_per_sector=self.cfg.portfolio_max_per_sector or None,
                        sector_of=sector_of,
                        entry_trend_sma=self.cfg.portfolio_entry_trend_sma or None,
                        excluded=cooldowns or None,
                    )
                )
            else:
                picked = sleeve.strategy.select(panel, current_holdings=set(held))
            target = {str(s) for s in picked} & set(sleeve.symbols)

        report.rebalance_target = sorted(target)
        sell_pending = [sym for sym in held if sym not in target]
        buy_pending = [sym for sym in sorted(target) if sym not in positions]
        topup_pending = self._topup_candidates(sleeve, target, positions, equity) if regime else []

        self.state.rebalance = {
            "month": month,
            "day": today.isoformat(),
            "regime_on": bool(regime),
            "fingerprint": self._rebalance_fingerprint(sleeve),
            "target": sorted(target),
            "sell_pending": sell_pending,
            "buy_pending": buy_pending,
            "topup_pending": topup_pending,
            "sold": [],
            "bought": [],
        }
        if self.cfg.orders_allowed():
            self.state.rebalanced_month = month
        return True

    def _continue_rebalance(
        self,
        *,
        frames: Dict[str, object],
        acct: dict,
        positions: dict[str, dict],
        pending_buys: set[str],
        entries_blocked: bool,
        today: date,
        report: CycleReport,
    ) -> None:
        rec = self.state.rebalance
        if not isinstance(rec, dict):
            return
        report.rebalance_target = list(rec.get("target") or [])

        # Drop stale buys/topups from an earlier trading day; sells ALWAYS continue until cleared
        if rec.get("day") != today.isoformat():
            rec["buy_pending"] = []
            rec["topup_pending"] = []

        # Step 1: Complete all outgoing sells BEFORE placing any rebalance buys
        remaining_sells: list[str] = []
        for sym in list(rec.get("sell_pending") or []):
            if sym not in positions:
                if sym not in rec.setdefault("sold", []):
                    rec["sold"].append(sym)
                continue
            ok = self._try_close_position(
                symbol=sym,
                positions=positions,
                today=today,
                report=report,
                reason=f"Monthly rebalance {rec.get('month')} exit (outside target)",
            )
            if ok and self.cfg.orders_allowed():
                if sym not in rec.setdefault("sold", []):
                    rec["sold"].append(sym)
                positions.pop(sym, None)
            else:
                remaining_sells.append(sym)
        rec["sell_pending"] = remaining_sells

        if remaining_sells:
            return  # Do not start buys while outgoing sells remain pending

        if entries_blocked or not rec.get("regime_on"):
            return

        # Step 2: Execute new target buys (same NY day only)
        remaining_buys: list[str] = []
        for sym in list(rec.get("buy_pending") or []):
            if sym in positions:
                if sym not in rec.setdefault("bought", []):
                    rec["bought"].append(sym)
                continue
            df = frames.get(sym)
            if df is None:
                remaining_buys.append(sym)
                continue
            ok = self._try_open_position(
                symbol=sym,
                df=df,
                price=float(df["close"].iloc[-1]),
                acct=acct,
                positions=positions,
                pending_buys=pending_buys,
                today=today,
                report=report,
                reason=f"Monthly rebalance {rec.get('month')} v5-S momentum entry",
            )
            if ok:
                if sym not in rec.setdefault("bought", []):
                    rec["bought"].append(sym)
            else:
                remaining_buys.append(sym)
        rec["buy_pending"] = remaining_buys

        # Step 3: Execute underweight top-ups (same NY day only)
        remaining_topups: list[str] = []
        for sym in list(rec.get("topup_pending") or []):
            df = frames.get(sym)
            if df is None or sym not in positions:
                continue
            ok = self._try_open_position(
                symbol=sym,
                df=df,
                price=float(df["close"].iloc[-1]),
                acct=acct,
                positions=positions,
                pending_buys=pending_buys,
                today=today,
                report=report,
                reason=f"Monthly rebalance {rec.get('month')} weight top-up",
                topup=True,
            )
            if not ok and self.cfg.orders_allowed():
                remaining_topups.append(sym)
        rec["topup_pending"] = remaining_topups

    # ------------------------------------------------------------------
    # Portfolio & Single-Strategy Cycles
    # ------------------------------------------------------------------
    def _run_portfolio_cycle(
        self,
        *,
        acct: dict,
        positions: dict[str, dict],
        open_orders: list[dict],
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
        self._update_analytics(frames)

        # Audit / restore / consolidate protective stops before trading sleeves
        self._audit_protective_stops(
            positions=positions, open_orders=open_orders, market_open=report.market_open, report=report
        )

        equity = float(acct.get("equity", 0.0))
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
                    self._try_close_position(
                        symbol=symbol,
                        positions=positions,
                        today=today,
                        report=report,
                        reason="ETF sleeve SMA trend SELL signal",
                    )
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
                        acct=acct,
                        positions=positions,
                        pending_buys=pending_buys,
                        today=today,
                        report=report,
                        reason="ETF sleeve SMA trend BUY (SPY risk-on)",
                    )

        stock_sleeve = next((s for s in self.sleeves if s.kind == "rotation"), None)
        if stock_sleeve is not None and stock_sleeve.symbols and not self.broker.readiness.manual_pause:
            rec = self.state.rebalance
            stale_config = (
                isinstance(rec, dict)
                and rec.get("month") == _month_key(today)
                and rec.get("fingerprint") != self._rebalance_fingerprint(stock_sleeve)
            )
            if isinstance(rec, dict) and not stale_config:
                self._continue_rebalance(
                    frames=frames,
                    acct=acct,
                    positions=positions,
                    pending_buys=pending_buys,
                    entries_blocked=entries_blocked,
                    today=today,
                    report=report,
                )
            if report.market_open and not self._month_rebalanced(stock_sleeve, today):
                started = self._start_rebalance(
                    sleeve=stock_sleeve,
                    frames=frames,
                    regime=regime,
                    positions=positions,
                    equity=equity,
                    cooldowns=cooldowns,
                    today=today,
                    report=report,
                )
                if started:
                    self._continue_rebalance(
                        frames=frames,
                        acct=acct,
                        positions=positions,
                        pending_buys=pending_buys,
                        entries_blocked=entries_blocked,
                        today=today,
                        report=report,
                    )

        # Cash parking (pure rules from cash_parking.py)
        park_sym = self._park_symbol()
        after_t = cash_parking.parse_after_et(self.cfg.cash_parking_after_et)
        if (
            park_sym
            and after_t is not None
            and report.market_open
            and self.cfg.orders_allowed()
            and self.state.last_park_day != today.isoformat()
            and cash_parking.window_open(self._market_now().time(), after_t)
        ):
            ready_now, _ = self.broker.readiness.can_place_new_orders(self._now())
            if ready_now:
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
                            self._journal(
                                action="PARK",
                                symbol=park_sym,
                                reason=f"Idle cash parked (idle=${idle:.2f}, min_pct={self.cfg.cash_parking_min_pct:g}%)",
                                qty=res.qty,
                                price=park_price,
                                order_ref=res.order_ref,
                                order_id=res.order_id,
                            )
                        except (ReadOnlyModeError, BrokerError, ValueError) as exc:
                            report.errors.append(f"PARK_BUY {park_sym}: {exc}")

    def _update_analytics(self, frames: Dict[str, object]) -> None:
        """Compute per-symbol peer stats and SPY regime detail from already-fetched bars (zero extra broker calls)."""
        try:
            for sym, df in frames.items():
                st = peer_compare.compute_stats(sym, df)
                self._last_symbol_stats[sym] = {
                    "bars": st.bars,
                    "last_date": st.last_date.isoformat() if st.last_date else None,
                    "ret_1m": round(st.ret_1m, 4) if st.ret_1m is not None else None,
                    "ret_3m": round(st.ret_3m, 4) if st.ret_3m is not None else None,
                    "ret_12m": round(st.ret_12m, 4) if st.ret_12m is not None else None,
                    "momentum": round(st.momentum, 4) if st.momentum is not None else None,
                    "sma200_dist": round(st.sma200_dist, 4) if st.sma200_dist is not None else None,
                }
            spy_df = frames.get(REGIME_SYMBOL)
            if spy_df is not None and not getattr(spy_df, "empty", True) and "close" in spy_df.columns:
                closes = spy_df["close"].dropna().astype(float)
                if not closes.empty:
                    last_px = float(closes.iloc[-1])
                    sma200 = float(closes.tail(200).mean()) if len(closes) >= 200 else None
                    dist_pct = ((last_px / sma200) - 1.0) * 100.0 if (sma200 and sma200 > 0) else None
                    self._last_regime_detail = {
                        "symbol": REGIME_SYMBOL,
                        "close": round(last_px, 2),
                        "sma200": round(sma200, 2) if sma200 is not None else None,
                        "dist_pct": round(dist_pct, 2) if dist_pct is not None else None,
                        "risk_on": self.state.regime_on,
                    }
        except Exception:
            pass

    def _run_single_strategy_cycle(
        self,
        *,
        acct: dict,
        positions: dict[str, dict],
        open_orders: list[dict],
        pending_buys: set[str],
        today: date,
        entries_blocked: bool,
        report: CycleReport,
    ) -> None:
        self._audit_protective_stops(
            positions=positions, open_orders=open_orders, market_open=report.market_open, report=report
        )

        frames: Dict[str, object] = {}
        for symbol in self.cfg.symbols:
            try:
                df = self.broker.get_historical_bars(symbol, timeframe=self.cfg.timeframe, limit=BARS_LIMIT)
                if df is None or df.empty:
                    continue
                frames[symbol] = df
            except Exception as exc:
                report.errors.append(f"bars {symbol}: {exc}")
                continue

            has_pos = symbol in positions
            sig = self.strategy.generate_signal(df, has_position=has_pos)
            report.signals[symbol] = sig.value
            last_close = float(df["close"].iloc[-1])

            if sig == Signal.SELL and has_pos:
                self._try_close_position(
                    symbol=symbol,
                    positions=positions,
                    today=today,
                    report=report,
                    reason=f"Strategy {self.cfg.strategy_name} SELL signal",
                )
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
                    acct=acct,
                    positions=positions,
                    pending_buys=pending_buys,
                    today=today,
                    report=report,
                    reason=f"Strategy {self.cfg.strategy_name} BUY signal",
                )
        self._update_analytics(frames)

    def run_once(self) -> CycleReport:
        """Execute one deterministic reconciliation + protection + strategy + snapshot cycle."""
        self._drain_commands()
        today = self._market_today()
        acct_info = self.broker.reconcile()
        acct = acct_info.to_dict()
        positions = self.broker.get_open_positions()
        open_orders = self.broker.get_open_orders()
        pending_buys = self.broker.get_pending_buy_symbols()

        newly_gone = self.same_day_guard.sync_positions(set(positions), today)
        if newly_gone:
            self._record_external_exits_and_cooldowns(newly_gone, today)

        tripped = self.circuit_breaker.update(float(acct["equity"]), today)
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
                open_orders=open_orders,
                pending_buys=pending_buys,
                today=today,
                entries_blocked=entries_blocked,
                report=report,
            )
        else:
            self._run_single_strategy_cycle(
                acct=acct,
                positions=positions,
                open_orders=open_orders,
                pending_buys=pending_buys,
                today=today,
                entries_blocked=entries_blocked,
                report=report,
            )

        if report.signals:
            self._last_signals = dict(report.signals)
        session = self.broker.get_session(today)
        session_dict = (
            {
                "day": session.day.isoformat(),
                "open_et": session.open_et,
                "close_et": session.close_et,
                "is_trading_day": session.is_trading_day,
                "is_early_close": session.is_early_close,
            }
            if session is not None
            else None
        )
        config_summary = {
            "strategy": self.cfg.strategy_name,
            "portfolio_top_k": self.cfg.portfolio_top_k,
            "portfolio_max_per_sector": self.cfg.portfolio_max_per_sector,
            "portfolio_entry_trend_sma": self.cfg.portfolio_entry_trend_sma,
            "portfolio_stop_cooldown_days": self.cfg.portfolio_stop_cooldown_days,
            "cash_per_trade_percent": self.cfg.cash_per_trade_percent,
            "disaster_stop_percent": self.cfg.disaster_stop_percent,
            "max_daily_loss_percent": self.cfg.max_daily_loss_percent,
            "cash_parking_symbol": self.cfg.cash_parking_symbol,
            "cash_parking_min_pct": self.cfg.cash_parking_min_pct,
            "news_enabled": self.cfg.news_enabled,
            "news_ai_veto_enabled": self.cfg.news_ai_veto_enabled,
            "news_ai_tighten_stop_enabled": self.cfg.news_ai_tighten_stop_enabled,
        }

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
                "market_open": market_open,
                "session": session_dict,
                "signals": dict(self._last_signals),
                "regime_detail": dict(self._last_regime_detail),
                "rebalance": self.state.rebalance,
                "blocklist": list(self.state.blocklist),
                "quiet_until_utc": self.state.quiet_until_utc,
                "pending_confirm": self.state.pending_confirm,
                "symbol_stats": dict(self._last_symbol_stats),
                "config_summary": config_summary,
                "circuit_breaker_tripped": tripped,
                "stop_cooldowns": dict(self.state.stop_cooldowns),
                "last_cycle_errors": report.errors[-5:],
            },
        )
        effective_connected = bool(self.broker.transport.is_connected() and self.broker.readiness.connected)
        if effective_connected:
            self._notify_connectivity_ok(
                acct=acct,
                positions=positions,
                open_orders=open_orders,
                market_open=market_open,
            )
        else:
            self._notify_connectivity_lost(
                self.broker.readiness.last_error_message or "IB Gateway disconnected (1100)"
            )
        self._notify_market_session_events(
            today=today,
            market_open=market_open,
            acct=acct,
            positions=positions,
            open_orders=open_orders,
        )
        self._maybe_send_period_reports(today=today, acct=acct, positions=positions)
        self._poll_news(positions=positions, today=today, market_open=market_open)
        self._save_state()
        return report

    def _notify_connectivity_lost(self, reason: str) -> None:
        now = self._now()
        if self._disconnected_since is None:
            self._disconnected_since = now
        elapsed = max(0.0, (now - self._disconnected_since).total_seconds())
        if elapsed >= self.cfg.disconnect_alert_seconds and not self.state.disconnect_alert_sent:
            self.notifier.notify_disconnected(
                mode=self.cfg.mode_label,
                account_masked=mask_account(self.cfg.account),
                minutes_down=elapsed / 60.0,
                reason=reason,
            )
            self.state.disconnect_alert_sent = True
            self._save_state()

    def _notify_connectivity_ok(
        self,
        *,
        acct: dict,
        positions: dict,
        open_orders: list,
        market_open: bool,
    ) -> None:
        if self.state.disconnect_alert_sent:
            self.notifier.notify_online(
                mode=self.cfg.mode_label,
                account_masked=mask_account(self.cfg.account),
                strategy=self.cfg.strategy_name,
                market_open=market_open,
                regime_on=self.state.regime_on,
                pos_count=len(positions),
                order_count=len(open_orders),
                equity=float(acct.get("equity", 0.0)),
                recovered=True,
            )
            self.state.disconnect_alert_sent = False
            self._disconnected_since = None
            self._online_announced = True
        elif not self._online_announced:
            self.notifier.notify_online(
                mode=self.cfg.mode_label,
                account_masked=mask_account(self.cfg.account),
                strategy=self.cfg.strategy_name,
                market_open=market_open,
                regime_on=self.state.regime_on,
                pos_count=len(positions),
                order_count=len(open_orders),
                equity=float(acct.get("equity", 0.0)),
                recovered=False,
            )
            self._disconnected_since = None
            self._online_announced = True
        else:
            self._disconnected_since = None

    def _notify_market_session_events(
        self,
        *,
        today: date,
        market_open: bool,
        acct: dict,
        positions: dict,
        open_orders: list,
    ) -> None:
        today_iso = today.isoformat()
        if market_open:
            self._closed_cycles_streak = 0
            if self.state.last_open_announce_day != today_iso:
                if not self._is_quiet():
                    self.notifier.notify_market_opened(
                        mode=self.cfg.mode_label,
                        account_masked=mask_account(self.cfg.account),
                        equity=float(acct.get("equity", 0.0)),
                        regime_on=self.state.regime_on,
                        pos_count=len(positions),
                    )
                self.state.last_open_announce_day = today_iso
            return

        session = self.broker.get_session(today)
        now_et = self._market_now().time()
        if (
            session is not None
            and session.is_trading_day
            and now_et >= EARLIEST_EARLY_CLOSE_ET
            and self.state.last_open_announce_day == today_iso
        ):
            self._closed_cycles_streak += 1
            if (
                self._closed_cycles_streak >= CLOSE_CONFIRM_CYCLES
                and self.state.last_close_announce_day != today_iso
            ):
                if not self._is_quiet():
                    self.notifier.notify_market_closed(
                        mode=self.cfg.mode_label,
                        account_masked=mask_account(self.cfg.account),
                        equity=float(acct.get("equity", 0.0)),
                        spendable_usd=float(acct.get("spendable_usd", 0.0)),
                        pos_count=len(positions),
                        order_count=len(open_orders),
                    )
                self.state.last_close_announce_day = today_iso
        else:
            self._closed_cycles_streak = 0

    def _next_trading_day(self, today: date) -> Optional[date]:
        for offset in range(1, 11):
            cand = today + timedelta(days=offset)
            sess = self.broker.get_session(cand)
            if sess is not None and sess.is_trading_day:
                return cand
        return None

    def _maybe_send_period_reports(self, *, today: date, acct: dict, positions: dict) -> None:
        """Send automatic weekly/monthly profit reports after market close on last trading day."""
        try:
            if self.state.last_close_announce_day != today.isoformat():
                return
            next_day = self._next_trading_day(today)
            if next_day is None:
                return

            checks: list[tuple[str, str, str]] = []
            if profit_report.is_last_trading_day_of_week(today, next_day):
                iso = today.isocalendar()
                w_key = f"{iso[0]}-W{iso[1]:02d}"
                if self.state.last_weekly_report_key != w_key:
                    checks.append(("hafta", "last_weekly_report_key", w_key))
            if profit_report.is_last_trading_day_of_month(today, next_day):
                m_key = f"{today.year:04d}-{today.month:02d}"
                if self.state.last_monthly_report_key != m_key:
                    checks.append(("ay", "last_monthly_report_key", m_key))
            if not checks:
                return

            points = profit_report.load_equity_points(self.cfg.equity_history_path)
            summary = profit_report.compute_profit_summary(
                points, current_equity=float(acct.get("equity", 0.0)), today=today
            )
            quiet = self._is_quiet()
            for kind, attr, key in checks:
                if not quiet:
                    txt = profit_report.format_period_report(
                        kind,
                        summary,
                        mode=self.cfg.mode_label,
                        account_masked=mask_account(self.cfg.account),
                        pos_count=len(positions),
                    )
                    self.notifier.notify_period_report(text=txt)
                setattr(self.state, attr, key)
        except Exception as exc:
            logger.warning(f"[WARN] Period report skipped: {type(exc).__name__}")

    def _poll_news(self, *, positions: dict, today: date, market_open: bool) -> None:
        """Poll held-stock headlines, log JSONL, alert Telegram, and apply Level 2-3 shield (fail-open)."""
        try:
            if not self.cfg.news_enabled:
                return
            now = self._now()
            if (
                self._last_news_poll_at is not None
                and (now - self._last_news_poll_at).total_seconds() < self.cfg.news_poll_seconds
            ):
                return
            self._last_news_poll_at = now

            etf_sleeve = next((s for s in self.sleeves if s.kind == "signal"), None)
            skip = {str(s).upper() for s in etf_sleeve.symbols} if etf_sleeve is not None else set()
            if self._park_symbol():
                skip.add(self._park_symbol())
            held_stocks = [
                sym for sym in news_rules.stock_symbols(sorted(positions)) if sym not in skip
            ]
            if not held_stocks:
                return

            articles = self._news_fetcher(held_stocks) or []
            if not articles:
                return
            if self._news_seen is None:
                self._news_seen = news_log.SeenIds.load(directory=self.news_dir, now=now)

            for article, sym in news_rules.tagged_pairs(articles, held_stocks):
                art_id = article.get("id")
                if self._news_seen.contains(art_id, sym):
                    continue
                classification = news_rules.classify(article.get("headline"), article.get("summary"))
                relevant = news_rules.is_relevant(article, sym)
                cats = [k for k, _label, _lvl in classification]
                matched = news_rules.matched_phrases(
                    news_rules.match_details(article.get("headline"), article.get("summary")),
                    cats,
                )
                news_log.log_article(
                    article,
                    sym,
                    classification,
                    first_seen_at=now,
                    directory=self.news_dir,
                    relevant=relevant,
                    matched=matched,
                )
                self._news_seen.add(art_id, sym)

                level = news_rules.top_level([lvl for _, _, lvl in classification])
                if not relevant or level is None:
                    continue

                if level == news_rules.LEVEL_KRITIK:
                    decision = news_ai.analyze_article(
                        sym,
                        str(art_id or ""),
                        str(article.get("headline") or ""),
                        str(article.get("summary") or ""),
                        cats,
                        api_key=self.cfg.gemini_api_key,
                        model=self.cfg.gemini_model,
                    )
                    news_ai.log_decision(decision, now=now, log_dir=self.news_ai_dir)
                    if self.cfg.news_ai_veto_enabled and decision.action in (
                        news_ai.ACTION_VETO,
                        news_ai.ACTION_TIGHTEN,
                    ):
                        self.state.stop_cooldowns[sym] = today.isoformat()
                    if (
                        self.cfg.news_ai_tighten_stop_enabled
                        and decision.action == news_ai.ACTION_TIGHTEN
                        and self.cfg.orders_allowed()
                        and market_open
                        and sym in positions
                    ):
                        self._tighten_stop_for_news(sym, positions[sym], decision.summary_tr)
                    self.notifier.notify_news_alert(
                        mode=self.cfg.mode_label,
                        account_masked=mask_account(self.cfg.account),
                        symbol=sym,
                        level=level,
                        headline=str(article.get("headline") or ""),
                        categories=cats,
                        ai_decision=decision,
                    )
                elif level == news_rules.LEVEL_ONEMLI and not self._is_quiet():
                    self.notifier.notify_news_alert(
                        mode=self.cfg.mode_label,
                        account_masked=mask_account(self.cfg.account),
                        symbol=sym,
                        level=level,
                        headline=str(article.get("headline") or ""),
                        categories=cats,
                        ai_decision=None,
                    )
        except Exception as exc:
            logger.warning(f"[WARN] News poll skipped: {type(exc).__name__}")

    def _tighten_stop_for_news(self, sym: str, pos: dict, summary_tr: str) -> None:
        try:
            qty = float(pos.get("qty", 0.0))
            cur_px = float(pos.get("current_price", 0.0)) or (self.broker.get_latest_price(sym) or 0.0)
            if qty <= 0 or cur_px <= 0:
                return
            tight_stop = round(min(cur_px * 0.95, cur_px * 0.995), 2)
            if tight_stop <= 0:
                return
            if not self.broker.cancel_orders_and_wait(sym):
                return
            if is_whole_qty(qty):
                res = self.broker.submit_protective_stop(sym, int(round(qty)), tight_stop)
            else:
                res = self.broker.submit_day_stop(sym, floor_qty(qty), tight_stop)
            self._journal(
                action="NEWS_TIGHTEN_STOP",
                symbol=sym,
                reason=f"News AI Level-3 stop tightened (-5% @ ${tight_stop:.2f}): {summary_tr[:120]}",
                qty=res.qty,
                price=tight_stop,
                order_ref=res.order_ref,
                order_id=res.order_id,
            )
        except Exception as exc:
            logger.warning(f"[WARN] News stop tighten failed for {sym}: {type(exc).__name__}")

    def _publish_disconnected_snapshot(self, error_text: str) -> None:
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
        prev = SnapshotPublisher.read(self.cfg.snapshot_path)
        acct_info = prev.get("account") if isinstance(prev, dict) else None
        positions = prev.get("positions") if isinstance(prev, dict) and isinstance(prev.get("positions"), dict) else {}
        open_orders = prev.get("open_orders") if isinstance(prev, dict) and isinstance(prev.get("open_orders"), list) else []
        self.snapshot_publisher.publish(
            readiness=self.broker.readiness.to_status_dict(self._now()),
            account_info=acct_info,
            positions=positions,
            open_orders=open_orders,
            uncertain_orders=uncertain_dicts,
            manual_pause=self.broker.readiness.manual_pause,
            regime_on=self.state.regime_on,
            extra={
                "strategy": self.cfg.strategy_name,
                "stop_cooldowns": dict(self.state.stop_cooldowns),
                "last_cycle_errors": [error_text],
            },
        )

    def _ensure_connected(self) -> bool:
        """Ensure Gateway transport is connected; reconnect cleanly and publish disconnected snapshot on failure."""
        if self.broker.transport.is_connected():
            return True
        try:
            self.broker.connect()
            return True
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            self.broker.readiness.mark_disconnected(err_msg)
            self._publish_disconnected_snapshot(err_msg)
            self._notify_connectivity_lost(err_msg)
            logger.warning(f"[WARN] IB Gateway unreachable ({err_msg}); will retry next cycle.")
            return False

    def run_forever(self) -> None:
        _configure_stdio()

        def _handle_stop(_signum, _frame):
            self._stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass

        try:
            while not self._stop_requested:
                self._drain_commands()
                if self._ensure_connected():
                    try:
                        self.run_once()
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}: {exc}"
                        logger.error(f"[ERR] Cycle error: {err_msg}")
                        if isinstance(exc, (BrokerError, OSError, TimeoutError)) or not self.broker.transport.is_connected():
                            try:
                                self.broker.disconnect()
                            except Exception:
                                pass
                            self.broker.readiness.mark_disconnected(err_msg)
                            self._publish_disconnected_snapshot(err_msg)
                            self._notify_connectivity_lost(err_msg)
                deadline = time.monotonic() + self.cfg.check_interval
                while not self._stop_requested and time.monotonic() < deadline:
                    self._drain_commands()
                    time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))
        finally:
            self.close()
