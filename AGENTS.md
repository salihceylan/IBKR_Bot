# AGENT KURALLARI (AGENTS.md)

Bu dosya, `IBKR_Bot` deposunda çalışan tüm yapay zeka ajanları ve geliştiriciler için bağlayıcı kuralları içerir.

## 1. Finansal Güvenlik ve Mod Kısıtı (Kritik)
- Varsayılan mod daima **Paper (`IBKR_PAPER=true`)** ve **Salt Okunur (`IBKR_READ_ONLY=true`)** olmalıdır.
- **Alpaca vs IBKR oturum farkı:** Alpaca'da Paper/Live ayrımı API anahtarları ile yapılırken, **IBKR'de IB Gateway giriş ekranında (kullanıcı adı + parola + IB Key) açıkça `Paper Trading` veya `Live Trading` seçilerek oturum açılır.** Gateway oturum modu ile bot ayarı eşleşmelidir:
  - Paper Trading oturumu -> `127.0.0.1:4002` + `DU...` hesap
  - Live Trading oturumu -> `127.0.0.1:4001` + `U...` hesap
- Kullanıcı açık ve yazılı olarak onay vermedikçe `IBKR_PAPER=false` veya `IBKR_ALLOW_LIVE_ORDERS=true` yapılmaz.
- Paper modda yalnızca `DU...` hesap ve `4002` portu; Live modda yalnızca `U...` hesap ve `4001` portu kabul edilir.
- Toplam portföy maruziyeti %100'ü aşamaz; TRY bakiyesi asla USD alım gücü olarak sayılmaz; otomatik FX transferi yapılmaz.
- Belirsiz (`UNCERTAIN`) emir bulunan sembolde mutabakat tamamlanmadan ikinci emir gönderilmez.

## 2. Gizlilik ve Repo Hijyeni
- `.env`, Telegram token'ları, IBKR şifreleri/IB Key ve altyapı envanteri (`MIGRATION_PLAN.md`) asla commit edilmez.
- Dış arayüzler (panel/Telegram) yalnızca maskelenmiş `snapshot.json` dosyasını okur; broker sırlarına erişmez.

## 3. Python Ortamı ve Windows Uyumluluğu
- Paketler yalnızca `g:\projeler\IBKR_Bot\.venv` (Python ≥3.11) sanal ortamına kurulur.
- Konsol çıktılarında UTF-8 `reconfigure` veya ASCII etiketler (`[OK]`, `[!]`, `[ERR]`) kullanılır.

## 4. Strateji Eşdeğerliği ve Modülerlik
- Saf strateji (`strategy.py`), risk (`risk.py`), nakit park (`cash_parking.py`) ve şirket sektör verisi (`company_info.py`) `alpaca-py` ile birebir matematiksel eşdeğerlik taşır.
- IBKR ağ/TWS ayrıntıları yalnızca `ibkr_client.py` / `gateway.py` içinde tutulur; TWS callback'leri sınırlı kuyruktan ana iş parçacığına aktarılır.
- Her değişiklikten sonra `.venv` içinden `python -m pytest -v` çalıştırılır.
