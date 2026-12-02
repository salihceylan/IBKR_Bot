# IBKR Bot

Bağımsız IBKR algoritmik ticaret uygulaması (`alpaca-py` strateji, risk ve nakit park kurallarıyla birebir eşdeğer). Varsayılan olarak **Paper (`IBKR_PAPER=true`)** ve **Salt Okunur (`IBKR_READ_ONLY=true`)** çalışır.

## Mimari

- `ibkr_bot/strategy.py`, `risk.py`, `cash_parking.py`, `company_info.py`: `alpaca-py` ile birebir aynı saf strateji, risk, v5-S sektör tavanı ve nakit park hesapları.
- `ibkr_bot/config.py`: Paper/Live port-hesap doğrulaması, çift kilitli Live koruması, hesap bazlı izole veri/günlük yolları (`data/ibkr_<mode>_<account>/`).
- `ibkr_bot/broker_interface.py`: 4 eşdeğerlik grubunu kapsayan broker sözleşmesi (hesap/seans, veri/rapor, emir/koruma, mutabakat) ve `BRK.B` <-> `BRK B` sembol eşlemesi.
- `ibkr_bot/ledger.py`: Tek-yazan dosya kilidi + SQLite WAL kalıcı emir defteri; gönderim öncesi `INTENT` + `orderRef`, çift `execId` tekilleştirme, geç komisyon bağlama ve `UNCERTAIN` emirde mükerrer emir engeli.
- `ibkr_bot/readiness.py`: Başlangıç/yeniden bağlantı hazırlık kapısı ve IBKR `1100`/`1101`/`1102`/`1300` hata kodu durum makinesi + sınırlı watchdog.
- `ibkr_bot/ibkr_client.py`: Resmi `ibapi` için sınırlı callback kuyruklu adaptör, TRY hariç harcanabilir USD + tahmini ücret kontrolü, parent/child `transmit` bracket/OTO desteği, kısmi dolum bazlı stop koruması ve manuel/bot emir ayrımı.
- `ibkr_bot/state.py` & `snapshot.py`: Kapsam doğrulamalı atomik durum kaydı ve sır içermeyen maskelenmiş `snapshot.json` + hedef doğrulamalı komut kuyruğu.
- `ibkr_bot/bot.py`: Tek döngü (`run_once`) ve sürekli döngü (`run_forever`) orkestratörü.
- `ibkr_bot/telegram.py`: Gateway kapalıyken de ulaşılabilen, yalnızca maskelenmiş özet ve komut kuyruğuyla çalışan Telegram izleyicisi.

## Kurulum ve Çalıştırma

> **Önemli (IBKR oturum seçimi):** Alpaca'daki gibi API key ile Paper/Live ayrımı yoktur. IBKR'de IB Gateway giriş ekranında (kullanıcı adı + parola + IB Key) **`Paper Trading`** veya **`Live Trading`** modu açıkça seçilerek giriş yapılır. Paper oturumu `127.0.0.1:4002` portunu ve `DU...` hesabını, Live oturumu `127.0.0.1:4001` portunu ve `U...` hesabını açar. Bot, yanlış modla açılmış bir Gateway'e bağlanmamak için hem portu hem hesap önekini zorunlu olarak doğrular.

Python 3.11+ ile proje kökünde ayrı sanal ortam oluşturun:

```bash
python -m venv .venv
pip install -r requirements-dev.txt
```

CLI komutları:
- `python -m ibkr_bot validate-config` — `.env` ayarlarını bağlantı kurmadan doğrular.
- `python -m ibkr_bot check-paper` — `127.0.0.1:4002` üzerinde beklenen `DU...` Paper hesabını salt okunur doğrular (`clientId=71`).
- `python -m ibkr_bot regime SPY.csv` — tamamlanmış günlük SPY barlarından (`date,close`) rejimi çevrimdışı hesaplar.
- `python -m ibkr_bot run-once` — bağlanır, mutabakat yapar, tek döngü çalıştırır ve maskelenmiş `snapshot.json` yayımlar.
- `python -m ibkr_bot run` — sürekli döngüyü başlatır (varsayılan: Paper + Salt Okunur).
- `python -m ibkr_bot.telegram` — Telegram izleyicisini başlatır (`/durum`, `/gateway`, `/hesap`, `/pozisyonlar`, `/emirler`, `/durdur`, `/devam`).

## Aşama 1 Manifest ve Geri Yükleme Provası

- Yerel manifest, tutarlı durum/günlük yedeği ve boş dizine geri yükleme + SHA-256 + import + sıfır-emir açılış provası:
  ```bash
  python scripts/phase1_baseline.py --source ../alpaca-py --output data/phase1_baseline/backup --secrets-dir data/phase1_baseline/secrets_restricted --restore-dir data/phase1_baseline/restore_drill
  ```
- Sunucu envanteri (`alpaca-bot`, `alpaca-bot-live`, `alpaca-dashboard` sağlık/kaynak ölçümü, servis/timer kaydı, Paper+Live manifest ve geri yükleme provası — hiçbir servisi yeniden başlatmaz):
  ```bash
  bash scripts/server_phase1_audit.sh
  ```

## Testler

```bash
python -m pytest -v
python -m unittest discover -s tests -v
```

Servis tanımı [deploy/IBKR_bot.service](deploy/IBKR_bot.service) altındadır. Alpaca Paper kendi servisinde çalışmaya devam eder; yerel sunucu envanteri içeren geçiş belgesi `.gitignore` kapsamındadır.
