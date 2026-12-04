"""One-way fail-open Telegram notifications and snapshot freshness watchdog.

Pure stdlib only (ZERO numpy/pandas imports) so lightweight services such as
`ibkr_bot.telegram` keep their minimal memory footprint. Never logs bot tokens
and never raises exceptions into trading or polling loops.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlencode
from urllib.request import urlopen

from .snapshot import SnapshotPublisher


logger = logging.getLogger("ibkr_bot.notifier")

_TOKEN_URL_RE = re.compile(r"bot[0-9]+:[A-Za-z0-9_-]+")


def _sanitize_reason(reason: str, max_len: int = 160) -> str:
    clean = " ".join(str(reason or "").split())
    clean = _TOKEN_URL_RE.sub("bot<REDACTED>", clean)
    if len(clean) > max_len:
        return clean[: max_len - 3] + "..."
    return clean


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _regime_label(regime_on: Optional[bool]) -> str:
    if regime_on is True:
        return "RISK-ON (ACIK)"
    if regime_on is False:
        return "RISK-OFF (KAPALI)"
    return "BEKLIYOR"


class TelegramNotifier:
    """Fail-open one-way Telegram sender (never polls getUpdates, never logs tokens)."""

    def __init__(
        self,
        token: str = "",
        chat_id: str = "",
        *,
        send_fn: Optional[Callable[[str], bool]] = None,
        timeout: float = 15.0,
    ):
        self._token = (token or "").strip()
        self._chat_id = (chat_id or "").strip()
        self._send_fn = send_fn
        self.timeout = float(timeout)

    @property
    def enabled(self) -> bool:
        return self._send_fn is not None or (bool(self._token) and bool(self._chat_id))

    def send(self, text: str) -> bool:
        msg = (text or "").strip()
        if not self.enabled or not msg:
            return False
        if self._send_fn is not None:
            try:
                return bool(self._send_fn(msg))
            except Exception as exc:
                logger.warning(f"[WARN] Telegram notify callback failed: {type(exc).__name__}")
                return False

        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = urlencode(
            {
                "chat_id": self._chat_id,
                "text": msg,
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
        try:
            with urlopen(url, data=payload, timeout=self.timeout) as response:
                result = json.load(response)
            ok = bool(isinstance(result, dict) and result.get("ok"))
            if not ok:
                logger.warning("[WARN] Telegram sendMessage returned ok=false")
            return ok
        except Exception as exc:
            logger.warning(f"[WARN] Telegram sendMessage unavailable ({type(exc).__name__})")
            return False

    def notify_online(
        self,
        *,
        mode: str,
        account_masked: str,
        strategy: str,
        market_open: bool,
        regime_on: Optional[bool],
        pos_count: int,
        order_count: int,
        equity: Optional[float] = None,
        recovered: bool = False,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        if recovered:
            header = f"IBKR {mode_up} [{account_masked}] — BAĞLANTI GERİ GELDİ (AKTİF)"
            note = "IB Gateway bağlantısı yeniden kuruldu, bot normal çalışmaya devam ediyor."
        else:
            header = f"IBKR {mode_up} [{account_masked}] — AKTİF VE BAĞLI"
            note = "Bağlantı koparsa haber veririm; aksi halde sistem çevrimiçi çalışır."

        market_txt = "AÇIK" if market_open else "KAPALI"
        lines = [
            header,
            note,
            f"Borsa: {market_txt} | Strateji: {strategy}",
            f"Rejim (SPY): {_regime_label(regime_on)} | Pozisyon: {pos_count} | Açık emir: {order_count}",
        ]
        if equity is not None:
            lines.append(f"Özkaynak: ${float(equity):,.2f}")
        return self.send("\n".join(lines))

    def notify_market_opened(
        self,
        *,
        mode: str,
        account_masked: str,
        equity: float,
        regime_on: Optional[bool],
        pos_count: int,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        lines = [
            f"ABD BORSASI AÇILDI — IBKR {mode_up} [{account_masked}]",
            f"Özkaynak: ${float(equity):,.2f} | Açık pozisyon: {pos_count}",
            f"Rejim (SPY): {_regime_label(regime_on)}",
        ]
        return self.send("\n".join(lines))

    def notify_market_closed(
        self,
        *,
        mode: str,
        account_masked: str,
        equity: float,
        spendable_usd: float,
        pos_count: int,
        order_count: int,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        lines = [
            f"ABD BORSASI KAPANDI — IBKR {mode_up} [{account_masked}]",
            f"Gün sonu özkaynak: ${float(equity):,.2f}",
            f"Harcanabilir USD: ${float(spendable_usd):,.2f}",
            f"Açık pozisyon: {pos_count} | Açık emir: {order_count}",
        ]
        return self.send("\n".join(lines))

    def notify_disconnected(
        self,
        *,
        mode: str,
        account_masked: str,
        minutes_down: float,
        reason: str,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        mins = max(1, int(round(max(0.0, float(minutes_down)))))
        clean_reason = _sanitize_reason(reason) or "Bağlantı yok"
        lines = [
            f"UYARI: IBKR BAĞLANTISI KOPTU — {mode_up} [{account_masked}]",
            f"{mins} dakikadır IB Gateway bağlantısı yok.",
            f"Neden: {clean_reason}",
            "Giriş ekranını açıp yeniden oturum açmak için /ekran yazabilirsiniz. Bağlantı kendiliğinden gelirse otomatik bağlanıp haber vereceğim.",
        ]
        return self.send("\n".join(lines))

    def notify_trade(
        self,
        *,
        mode: str,
        action: str,
        symbol: str,
        qty: Optional[float],
        price: Optional[float],
        reason: str,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        parts = [f"IBKR {mode_up} | {action} {symbol}"]
        if qty is not None:
            parts.append(f"{float(qty):g} adet")
        if price is not None:
            parts.append(f"@ ${float(price):,.2f}")
        header = " ".join(parts)
        clean_reason = _sanitize_reason(reason, max_len=200)
        text = f"{header}\nNeden: {clean_reason}" if clean_reason else header
        return self.send(text)

    def notify_bot_stale(
        self,
        *,
        mode: str,
        account_masked: str,
        stale_minutes: float,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        mins = max(1, int(round(max(0.0, float(stale_minutes)))))
        lines = [
            f"UYARI: IBKR BOTU YANIT VERMİYOR — {mode_up} [{account_masked}]",
            f"Son durum güncellemesi {mins} dakika önce alındı. Bot durmuş veya takılmış olabilir. /durum ve /ekran ile kontrol edebilirsiniz.",
        ]
        return self.send("\n".join(lines))

    def notify_bot_recovered(
        self,
        *,
        mode: str,
        account_masked: str,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        lines = [
            f"IBKR {mode_up} [{account_masked}] — BOT TEKRAR AKTİF",
            "Durum güncellemeleri normale döndü, bot çevrimiçi çalışıyor.",
        ]
        return self.send("\n".join(lines))

    def notify_news_alert(
        self,
        *,
        mode: str,
        account_masked: str,
        symbol: str,
        level: str,
        headline: str,
        categories: Sequence[str],
        ai_decision: Any = None,
    ) -> bool:
        mode_up = (mode or "paper").upper()
        cats = ", ".join(str(c) for c in (categories or ())) or "-"
        clean_head = _sanitize_reason(headline, max_len=200)
        lines = [
            f"HABER [{level}] — IBKR {mode_up} [{account_masked}] | {symbol}",
            f"Kategori: {cats}",
            f"Başlık: {clean_head}",
        ]
        if ai_decision is not None:
            score = getattr(ai_decision, "score", None)
            action = getattr(ai_decision, "action", None)
            source = getattr(ai_decision, "source", "rules")
            summary_tr = getattr(ai_decision, "summary_tr", "")
            act_map = {
                "veto_buy": "20 gün alım vetosu",
                "tighten_stop": "Stop daraltma + alım vetosu",
                "none": "İzleme",
            }
            lines.append(
                f"Kalkan ({source}): Puan {score} | Karar: {act_map.get(str(action), str(action))}"
            )
            if summary_tr:
                lines.append(f"Özet: {_sanitize_reason(summary_tr, max_len=220)}")
        return self.send("\n".join(lines))

    def notify_period_report(self, *, text: str) -> bool:
        return self.send(text)


class SnapshotWatchdog:
    """Monitors bot snapshot.json freshness without importing numpy/pandas."""

    def __init__(
        self,
        snapshot_path: Optional[Path],
        notifier: TelegramNotifier,
        *,
        stale_seconds: int = 300,
        mode: str = "paper",
        account_masked: str = "UNSET",
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.snapshot_path = Path(snapshot_path) if snapshot_path is not None else None
        self.notifier = notifier
        self.stale_seconds = max(60, int(stale_seconds))
        self.mode = mode
        self.account_masked = account_masked
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.alert_sent: bool = False
        self._ever_seen_snapshot: bool = False
        self._first_missing_at: Optional[datetime] = None

    def check(self) -> Optional[str]:
        if self.snapshot_path is None:
            return None
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        snap = SnapshotPublisher.read(self.snapshot_path)
        if not snap:
            if not self._ever_seen_snapshot:
                return None
            if self._first_missing_at is None:
                self._first_missing_at = now
                return None
            missing_age = (now - self._first_missing_at).total_seconds()
            if missing_age >= self.stale_seconds and not self.alert_sent:
                self.notifier.notify_bot_stale(
                    mode=self.mode,
                    account_masked=self.account_masked,
                    stale_minutes=missing_age / 60.0,
                )
                self.alert_sent = True
                return "stale_alert"
            return None

        self._first_missing_at = None
        self._ever_seen_snapshot = True
        if snap.get("mode"):
            self.mode = str(snap["mode"])
        if snap.get("account_masked"):
            self.account_masked = str(snap["account_masked"])

        published_dt = _parse_iso_utc(snap.get("published_at"))
        if published_dt is None:
            return None

        age = max(0.0, (now - published_dt).total_seconds())
        if age >= self.stale_seconds:
            if not self.alert_sent:
                self.notifier.notify_bot_stale(
                    mode=self.mode,
                    account_masked=self.account_masked,
                    stale_minutes=age / 60.0,
                )
                self.alert_sent = True
                return "stale_alert"
            return None

        if self.alert_sent:
            self.notifier.notify_bot_recovered(
                mode=self.mode,
                account_masked=self.account_masked,
            )
            self.alert_sent = False
            return "recovered"
        return None
