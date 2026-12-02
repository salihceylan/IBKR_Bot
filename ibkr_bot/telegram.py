"""IBKR Paper status commands. Run with python -m ibkr_bot.telegram."""

import json
import os
import time
from urllib.parse import urlencode
from urllib.request import urlopen

from .gateway import check_paper_account


def handle(message, chat_id, account, probe=check_paper_account):
    chat = message.get("chat", {})
    if chat.get("type") != "private" or str(chat.get("id")) != chat_id:
        return None
    words = (message.get("text") or "").split()
    if not words:
        return None
    command = words[0].split("@")[0].lower()
    if command == "/durum":
        return "IBKR Paper izleyicisi çalışıyor. Otomatik emir kapalı. Bağlantı kontrolü: /gateway"
    if command == "/gateway":
        if not account:
            return "Beklenen IBKR Paper hesabı henüz tanımlanmadı."
        try:
            probe(account)
        except (OSError, RuntimeError, ValueError):
            return "Paper bağlantısı doğrulanamadı. Gateway oturumunu, API kurulumunu ve hesap ayarını kontrol edin."
        return "IBKR Paper oturumu ve hesap kimliği doğrulandı."
    if command in ("/start", "/yardim"):
        return "/durum — bot durumu\n/gateway — Paper oturumu ve hesap kontrolü"
    return None


def main():
    token = os.getenv("IBKR_TELEGRAM_TOKEN", "").strip()
    chat_id = os.getenv("IBKR_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id.isascii() or not chat_id.isdecimal() or int(chat_id) < 1:
        raise SystemExit("IBKR Telegram token and positive private chat ID required")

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
            updates = call("getUpdates", timeout=25, allowed_updates='["message"]',
                           **({"offset": offset} if offset is not None else {}))
            for update in updates:
                reply = handle(update.get("message", {}), chat_id, os.getenv("IBKR_PAPER_ACCOUNT", ""))
                if reply:
                    call("sendMessage", chat_id=chat_id, text=reply)
                offset = update["update_id"] + 1
            delay = 2
        except (OSError, ValueError, RuntimeError):
            print("[WARN] Telegram temporarily unavailable", flush=True)
            time.sleep(delay)
            delay = min(60, delay * 2)


if __name__ == "__main__":
    main()
