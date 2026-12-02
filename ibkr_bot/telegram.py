"""IBKR Paper status & safe control commands. Run with python -m ibkr_bot.telegram.

Designed to stay reachable even when IB Gateway is offline. Reads only masked
snapshots (never broker credentials), writes pause/resume commands to the
isolated target-verified CommandQueue, and issues short-lived one-time HTTPS
screen links (/ekran) backed by loopback auth_request.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode
from urllib.request import urlopen

from .config import Config, PROJECT_ROOT
from .gateway import check_paper_account
from .screen_auth import DEFAULT_TTL_SECONDS, issue_session, revoke_session
from .snapshot import CommandQueue, SnapshotPublisher


def _format_status(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "IBKR Paper izleyicisi çalışıyor. Otomatik emir kapalı. Bağlantı kontrolü: /gateway"
    mode = str(snapshot.get("mode", "paper")).upper()
    acct = snapshot.get("account_masked", "UNSET")
    ro = "SALT OKUNUR" if snapshot.get("read_only", True) else "EMİR AÇIK"
    paused = "DURAKLATILDI" if snapshot.get("manual_pause") else "AKTİF"
    readiness = snapshot.get("readiness") or {}
    ready = "HAZIR" if readiness.get("ready_for_new_orders") else "HAZIR DEĞİL"
    reasons = readiness.get("blocking_reasons") or []
    reason_txt = f" ({', '.join(reasons)})" if reasons else ""
    uncertain = len(snapshot.get("uncertain_orders") or [])
    return (
        f"IBKR {mode} [{acct}] | {ro} | {paused}\n"
        f"Durum: {ready}{reason_txt}\n"
        f"Belirsiz emir: {uncertain} | Güncelleme: {snapshot.get('published_at', '-')}"
    )


def _format_account(snapshot: Optional[dict]) -> str:
    if not snapshot or not snapshot.get("account"):
        return "Henüz hesap özeti yayımlanmadı."
    acct = snapshot["account"]
    return (
        f"Hesap: {acct.get('account_id', 'UNSET')} ({snapshot.get('mode', 'paper').upper()})\n"
        f"Özkaynak: ${float(acct.get('equity', 0.0)):,.2f}\n"
        f"USD Nakit: ${float(acct.get('usd_cash', 0.0)):,.2f}\n"
        f"Harcanabilir USD: ${float(acct.get('spendable_usd', 0.0)):,.2f}\n"
        f"Açık Emir Rezervi: ${float(acct.get('reserved_usd_cash', 0.0)):,.2f}\n"
        f"TRY Nakit (işlem dışı): {float(acct.get('try_cash', 0.0)):,.2f} TRY"
    )


def _format_positions(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz pozisyon özeti yayımlanmadı."
    positions = snapshot.get("positions") or {}
    if not positions:
        return "Açık pozisyon yok."
    lines = ["Açık pozisyonlar:"]
    for sym in sorted(positions):
        pos = positions[sym]
        lines.append(
            f"- {sym}: {float(pos.get('qty', 0.0)):g} adet | "
            f"Değer: ${float(pos.get('market_value', 0.0)):,.2f}"
        )
    return "\n".join(lines)


def _format_orders(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz emir özeti yayımlanmadı."
    open_orders = snapshot.get("open_orders") or []
    uncertain = snapshot.get("uncertain_orders") or []
    lines = []
    if open_orders:
        lines.append(f"Açık emirler ({len(open_orders)}):")
        for o in open_orders[:15]:
            owner = "BOT" if o.get("is_bot_order") else "MANUEL"
            lines.append(
                f"- [{owner}] {o.get('symbol')} {str(o.get('side', '')).upper()} "
                f"{o.get('qty')} ({str(o.get('type', '')).upper()} / {o.get('status')})"
            )
    else:
        lines.append("Açık emir yok.")
    if uncertain:
        lines.append(f"BELİRSİZ EMİRLER ({len(uncertain)} - sembol bloklu):")
        for u in uncertain[:10]:
            lines.append(f"- {u.get('symbol')} {u.get('side')} {u.get('qty')} ({u.get('order_ref')})")
    return "\n".join(lines)


def handle(
    message,
    chat_id,
    account,
    probe=check_paper_account,
    *,
    snapshot_path: Optional[Path] = None,
    command_queue: Optional[CommandQueue] = None,
    screen_base_url: str = "",
    screen_session_path: Optional[Path] = None,
    screen_ttl_seconds: int = DEFAULT_TTL_SECONDS,
):
    chat = message.get("chat", {})
    if chat.get("type") != "private" or str(chat.get("id")) != chat_id:
        return None
    words = (message.get("text") or "").split()
    if not words:
        return None
    command = words[0].split("@")[0].lower()
    snapshot = SnapshotPublisher.read(snapshot_path) if snapshot_path is not None else None

    if command == "/durum":
        return _format_status(snapshot)
    if command == "/hesap":
        return _format_account(snapshot)
    if command == "/pozisyonlar":
        return _format_positions(snapshot)
    if command == "/emirler":
        return _format_orders(snapshot)
    if command in ("/ekran", "/giris"):
        base = (screen_base_url or "").strip().rstrip("/")
        if not base or screen_session_path is None:
            return "Ekran erişim adresi (IBKR_SCREEN_BASE_URL) henüz yapılandırılmadı."
        sess = issue_session(screen_session_path, ttl_seconds=screen_ttl_seconds)
        mins = max(1, int(screen_ttl_seconds // 60))
        return (
            f"IB Gateway giriş ekranı ({mins} dk geçerli, tek kullanımlık link):\n"
            f"{base}/open?token={sess.entry_token}\n\n"
            f"İşiniz bitince kapatmak için: /ekran_kapat"
        )
    if command == "/ekran_kapat":
        if screen_session_path is None:
            return "Ekran oturumu yapılandırılmadı."
        revoked = revoke_session(screen_session_path)
        return "IB Gateway ekran erişimi kapatıldı." if revoked else "Zaten açık bir ekran oturumu yoktu."
    if command == "/durdur":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("pause", args={"reason": "telegram /durdur"}, source="telegram")
        return "Duraklatma komutu kuyruğa alındı. Yeni alımlar durdurulacak."
    if command == "/devam":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("resume", source="telegram")
        return "Devam komutu kuyruğa alındı."
    if command == "/gateway":
        if not account:
            return "Beklenen IBKR Paper hesabı henüz tanımlanmadı."
        try:
            probe(account)
        except (OSError, RuntimeError, ValueError):
            return "Paper bağlantısı doğrulanamadı. Gateway oturumunu, API kurulumunu ve hesap ayarını kontrol edin."
        return "IBKR Paper oturumu ve hesap kimliği doğrulandı."
    if command in ("/start", "/yardim"):
        return (
            "/durum — bot ve hazırlık durumu\n"
            "/gateway — Paper oturumu ve hesap kontrolü\n"
            "/ekran — 10 dk geçerli tek kullanımlık IB Gateway ekran linki\n"
            "/ekran_kapat — ekran erişimini hemen kapat\n"
            "/hesap — maskelenmiş özkaynak ve harcanabilir USD\n"
            "/pozisyonlar — açık pozisyonlar\n"
            "/emirler — açık ve belirsiz emirler\n"
            "/durdur — yeni alımları duraklat\n"
            "/devam — duraklatmayı kaldır"
        )
    return None


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    token = os.getenv("IBKR_TELEGRAM_TOKEN", "").strip()
    chat_id = os.getenv("IBKR_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id.isascii() or not chat_id.isdecimal() or int(chat_id) < 1:
        raise SystemExit("IBKR Telegram token and positive private chat ID required")

    cfg = Config.from_env(load_dotenv_file=False)
    snapshot_path = cfg.snapshot_path if cfg.account else None
    command_queue = (
        CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)
        if cfg.account
        else None
    )
    screen_base_url = os.getenv("IBKR_SCREEN_BASE_URL", "").strip()
    screen_session_path = PROJECT_ROOT / "data" / "screen_session.json"

    def call(method, **params):
        url = f"https://api.telegram.org/bot{token}/{method}"
        with urlopen(url, data=urlencode(params).encode(), timeout=35) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise RuntimeError("Telegram request failed")
        return result["result"]

    offset = None
    delay = 2
    while True:
        try:
            updates = call(
                "getUpdates",
                timeout=25,
                allowed_updates='["message"]',
                **({"offset": offset} if offset is not None else {}),
            )
            for update in updates:
                reply = handle(
                    update.get("message", {}),
                    chat_id,
                    os.getenv("IBKR_ACCOUNT", "") or os.getenv("IBKR_PAPER_ACCOUNT", ""),
                    snapshot_path=snapshot_path,
                    command_queue=command_queue,
                    screen_base_url=screen_base_url,
                    screen_session_path=screen_session_path,
                )
                if reply:
                    call("sendMessage", chat_id=chat_id, text=reply, disable_web_page_preview="true")
                offset = update["update_id"] + 1
            delay = 2
        except (OSError, ValueError, RuntimeError):
            print("[WARN] Telegram temporarily unavailable", flush=True)
            time.sleep(delay)
            delay = min(60, delay * 2)


if __name__ == "__main__":
    main()
