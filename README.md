# IBKR Bot

Bağımsız IBKR Paper uygulaması. Strateji ve risk hesaplarının ilk sürümü Alpaca projesinden alınmıştır. İlk teslim Telegram izleme, hesap kimliği kontrolü ve çevrimdışı SMA200 önizlemesini kapsar. Otomatik işlem motoru henüz uygulanmadı.

## Çalıştırma

Proje kökünde ayrı sanal ortam oluşturun. CSV analizi için bu ortama `pip install -r requirements.txt` ile bağımlılıkları kurun. `python -m ibkr_bot regime SPY.csv` artan tarih sırasındaki tamamlanmış günlük SPY barlarından rejimi okur (sütunlar: `date,close`).

Telegram izleyicisi yalnızca standart kütüphane kullanır. Yeni bir BotFather botunun token'ını ve izin verilen özel sohbetin sayısal kimliğini servis ortamına tanımlayın. Mevcut Alpaca token'ını kullanmayın. Yeni bota Telegram'da `/start` yazın. İsteğe bağlı `IBKR_PAPER_ACCOUNT` doğrulama için beklenen DU hesabıdır. Şifre veya IB Key saklanmaz.

`python -m ibkr_bot.telegram` ortam değişkenlerini okur. systemd bunları izinleri 600 olan yerel `.env` dosyasından yükler. Komutlar: `/start`, `/yardim`, `/durum`, `/gateway`. Bir bot token'ı için tek poller çalıştırın.

`python -m ibkr_bot check-paper` ve Telegram `/gateway` doğrulamasının önkoşulları resmi ve uyumlu TWS Python istemcisi, loopback:4002 üzerinde manuel doğrulanmış Paper Gateway ve read-only API ayarıdır. Client ID 71 yalnız bu probe için ayrılır. Gerçek IBKR bağlantısı ilk sürümde saha doğrulaması bekliyor.

Test: `python -m unittest discover -s tests`. Servis tanımı [deploy/IBKR_bot.service](deploy/IBKR_bot.service) altında; yüklemeden önce kullanıcı ve kurulum yolunu doğrulayın.

## Geçiş sırası

1. Bağımsız kod, çalışma dizini, Telegram kimliği ve Paper bağlantı kontrolü.
2. Gateway ve Python SDK sürümlerini Paper'da sabitle. Hesap, nakit/para birimleri, pozisyonlar ve açık emirler için salt okunur mutabakat yap.
3. Kalıcı emir referansları, kısmi dolum, stop koruması ve kopma sonrası mükerrer emir engeli geliştir.
4. En az 14 takvim günü Paper kabul testleri ve manuel oturum yenilemesi. Live denemesi ve otomatik emir için ayrı kullanıcı onayı gerekir.

Alpaca Paper ayrı serviste çalışmaya devam eder. Altyapı envanterini içeren tam geçiş belgesi yerel çalışma kopyasında tutulur.
