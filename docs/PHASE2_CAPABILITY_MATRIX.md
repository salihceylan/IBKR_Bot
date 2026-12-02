# Aşama 2 — IBKR Yetenek Matrisi, Kapasite ve Erişim Planı

Bu belge `IBKR_Bot` geçişinin Aşama 2 kararlarını, desteklenen/desteklenmeyen özellikleri ve Client Portal doğrulama gereksinimlerini tanımlar.

---

## 1. Alpaca → IBKR Özellik ve Yetenek Matrisi

| Özellik | Alpaca Davranışı | IBKR Karşılığı (`ibkr_bot`) | Durum / Karar |
|---|---|---|---|
| **Paper / Live seçimi** | Farklı API key + `ALPACA_PAPER` | **IB Gateway giriş ekranında** `Paper Trading` (`127.0.0.1:4002`, `DU...`) veya `Live Trading` (`127.0.0.1:4001`, `U...`) seçimi + manuel IB Key | Bot hem portu hem hesap önekini (`DU...`/`U...`) çift katmanlı doğrular; varsayılan `IBKR_PAPER=true` + `IBKR_READ_ONLY=true`. |
| **Sembol / Kontrat çözümleme** | String sembol (`BRK.B`) | `conId` + `STK` + `SMART` + `USD`; `BRK.B` ↔ `BRK B` dönüşümü | `ibkr_client.py` içinde çevrimdışı test edildi; Paper'da canlı `reqContractDetails` ile doğrulanacak. |
| **Market / Limit / Stop emirleri** | REST API | `ibapi` `MKT`/`LMT`/`STP` (`DAY`/`GTC`) | Çevrimdışı test edildi; Aşama 5 Paper'da doğrulanacak. |
| **Bracket ve OTO Stop** | Tek REST isteği (`order_class`) | Parent (`transmit=False`) + Child TP/SL (`parentId`, son ayakta `transmit=True`) | Çevrimdışı test edildi; Aşama 5 Paper'da kısmi dolum ve kopma senaryolarıyla doğrulanacak. |
| **Kesirli hisse ve kesirli DAY stop** | `FRACTIONAL_SHARES=true` ile Alpaca kesirli alış + DAY stop | IBKR'de hesap izni, sembol uygunluğu ve kesirli emir tipi kısıtları bulunur | **Varsayılan KAPALI (`FRACTIONAL_SHARES=false`).** Paper'da kanıtlanmadan eşdeğer ilan edilmez; desteklenmezse tam adet stratejisiyle devam kararı alınır. |
| **Nakit park (`BIL`)** | Tam/kesirli `BIL` alış/satış | Yalnızca yapılandırılmış `CASH_PARKING_SYMBOL` için kısıtlı emir | Tam adet çevrimdışı test edildi; ABD ETF izni Client Portal'dan doğrulanacak. |
| **Çoklu para birimi (TRY / USD)** | Yalnızca USD | TRY ve USD ayrı bakiyeler; otomatik FX kapsam dışı | `ibkr_client.py` TRY bakiyesini harcanabilir USD'ye **dahil etmez**; tahmini komisyon (`IBKR_ESTIMATED_FEE_USD`) ve açık alış rezervi düşülür. |
| **Portföy geçmişi (`/kar` vb.)** | Alpaca `/account/portfolio/history` | TWS API birebir eşdeğer uç sağlamaz | Yerel günlük `equity_history.jsonl` kaydı + IBKR ekstre mutabakatı kullanılır. |
| **Piyasa verisi (OHLCV / Fiyat)** | IEX (ücretsiz) / SIP (ücretli) | Gecikmeli (`MarketDataType=3`) veya ücretli ABD L1/Snapshot aboneliği | Ücretli veri kalemleri Client Portal'dan doğrulanacak; strateji kararında güncel/tamamlanmış günlük bar zorunludur. |
| **Haber akışı (`news_ai`)** | Alpaca News API | IBKR haber sağlayıcıları ayrı lisans/abonelik gerektirir | Kapsam ve lisans doğrulanana kadar `get_news` boş liste döner (fail-open, alım-satımı bloklamaz). |
| **Manuel vs Bot emir ayrımı** | Client order ID öneki | `orderRef` öneki (`IBKRBOT:PAPER:` / `IBKRBOT:LIVE:`) + `clientId` eşleşmesi | Bot iptalleri yalnızca kendi emirlerine dokunur; manuel emirler korunur. |
| **Panel / Telegram erişimi** | Dashboard doğrudan anahtar okuyordu | Broker maskelenmiş `snapshot.json` yayımlar; komutlar hedef doğrulamalı `commands.jsonl` ile gider | Panel/Telegram broker sırrı okumaz; Gateway kapalıyken Telegram erişilebilir kalır. |

---

## 2. IB Gateway Yerleşim ve Kapasite Karar Çerçevesi

IB Gateway Stable standalone (dahili JRE ile, `-Xmx512m`–`-Xmx768m`), izole grafik oturumu (`Xvfb` + `x11vnc` + `noVNC`) ve Python 3.11 `ibkr_bot` süreci toplamda yaklaşık **450–650 MiB ek RAM** tüketir.

### Karar Seçenekleri

| Seçenek | Artıları | Risk / Maliyet | Ne Zaman Seçilir? |
|---|---|---|---|
| **A · Mevcut 2 GiB sunucuda sınırlı Paper denemesi** | Ek sunucu maliyeti yok | Kullanılabilir RAM ~1,0 GiB; halihazırda swap kullanımı mevcut. Yedekleme ve ABD seans açılışında OOM / swap thrashing riski yüksek. | Yalnızca `phase2_capacity_probe.py` 24 saatlik (ABD seansı + gece yedekleri) ölçümü temiz (`GO_LOCAL_TRIAL`) çıkarsa ve bellek limiti (`-Xmx512m`, systemd `MemoryMax`) ile denenebilir. |
| **B · Mevcut sunucuyu 4 GiB RAM'e yükseltme** | Tek makine yönetimi; komşu servislerle rahat bellek marjı (>2,5 GiB boş) | VPS plan yükseltme maliyeti; bakım sırasında kısa yeniden başlatma planlaması gerekir. | Mevcut sağlayıcıda uygun maliyetli RAM yükseltmesi varsa güçlü pratik seçenek. |
| **C · IBKR için ayrı küçük VM (2 vCPU / 4 GiB RAM)** | Tam izolasyon: komşu uygulamalar ve yedeklerle sıfır kaynak rekabeti, arıza yalıtımı | Ayrı VM maliyeti ve SSH/izleme bakımı | **Üretim/Live hedefi için en güvenli mimari.** Mevcut sunucuda swap/OOM görülürse doğrudan bu seçeneğe geçilir. |

### Otomatik Kapasite Ölçüm Protokolü

```bash
# 24 saatlik (ABD seans açılış/kapanış + gece yedekleri) izleme — servislere dokunmaz
python3 scripts/phase2_capacity_probe.py sample \
  --output ~/phase2_capacity/samples.jsonl \
  --count 1440 \
  --interval 60

# GO / NO-GO özeti
python3 scripts/phase2_capacity_probe.py summarize --input ~/phase2_capacity/samples.jsonl
```

**Durdurma / NO-GO eşikleri:** `oom_kill > 0`, mevcut Alpaca servislerinden herhangi birinde yeniden başlatma (`restarts > 0`), örneklerin >%10'unda aktif swap I/O, veya kullanılabilir RAM'in `550 MiB` altına düşmesi.

---

## 3. Güvenli Mobil Oturum ve Python 3.11 İzolasyonu

- **Python ≥3.11:** Mevcut sistem Python 3.10.12 ve Alpaca sanal ortamlarına dokunulmaz. `ibkr_bot` için ayrı Python 3.11+ yorumlayıcısı ve izole `.venv` kurulur (ör. kullanıcı alanına `uv` ile Python 3.11 kurulumu — root/apt sistem Python'ına müdahale gerektirmez).
- **Grafik oturumu ve mobil erişim:**
  - `Xvfb` + `x11vnc` (`127.0.0.1:5900`) + `noVNC`/`websockify` (`127.0.0.1:6080`) yalnızca **loopback** üzerinde dinler; güvenlik duvarından dış dünyaya VNC/noVNC portu açılmaz.
  - Telefondan veya bilgisayardan mevcut SSH bağlantısı üzerinden tünel açılır:
    `ssh -L 6080:127.0.0.1:6080 <kullanici>@<sunucu>` → tarayıcıda `http://127.0.0.1:6080/vnc.html`.
  - Parola ve **IB Key** manuel girilir (IBC kullanılmaz); günlük Auto Restart etkinleştirilir.

---

## 4. Client Portal Kullanıcı Doğrulama Listesi (Aşama 2 Kapanışı)

Aşağıdaki kalemler IBKR Client Portal'dan doğrulanıp doldurulduğunda Aşama 2 kapanır ve Aşama 4 (Paper salt okunur) başlar:

| Kontrol Kalemi | Beklenen / Seçenek | Doğrulanan Değer |
|---|---|---|
| Hesap türü | `Cash` / `Margin` | **Cash** (T+1 takaslı nakit zorunlu; `ibkr_client.py` `min(usd_cash, settled_usd)` ile uyumlu) |
| Baz para birimi | `USD` / `TRY` | **USD** |
| Paper hesap kimliği | `DU[0-9]+` | Açık ve fonlu (sunucu `.env` aşamasında girilecek) |
| ABD Hisse & ETF işlem izni | Açık (NYSE/NASDAQ/ARCA) | **Stocks** (+ Currency Forex) açık |
| Kesirli hisse (Fractional) izni | Açık / Kapalı | Doğrulanmadı → varsayılan **`FRACTIONAL_SHARES=false`** (tam adet) |
| Komisyon planı | `Fixed` / `Tiered` | **IBKR Pro** (`Fixed`/`Tiered` alt seçimi Aşama 5 komisyon mutabakatında netleşecek) |
| Piyasa verisi aboneliği | Gecikmeli (ücretsiz) / ABD L1 (ücretli kalemler) | **Total USD 0** (ücretsiz `US Real-Time Non Consolidated Streaming Quotes` açık). **Tamamlandı:** `Market Data API Acknowledgement` imzalandı, `Market Data Subscriber Status` / `Non-Commercial Form` **Non-Professional** olarak ayarlandı. Önce ücretsiz gecikmeli/tarihsel veri (`IBKR_MARKET_DATA_TYPE=3`) Aşama 4'te test edilecek; yetmezse onay ile Non-Pro ABD L1 (~$1.50–$4.50/ay) açılacak. |
| İkinci / kısıtlı bot kullanıcısı | Ayrı kullanıcı adı + veri paylaşımı | **Tamamlandı** (kısıtlı `TWS` erişimli ikinci kullanıcı oluşturuldu; ana oturum çakışması engellendi) |
| Gateway yerleşim kararı | Seçenek A / B / C | **Seçenek A (mevcut 2 GiB sunucu, bellek korumalı deneme)** — 24s ölçüm aktif; IB Gateway `-Xmx512m` + `MemoryMax=700M` + `OOMScoreAdjust=500` ile izole edildi; OOM/swap artışında durdurulur |

---

## 5. Sabitlenen Sürümler ve Paket Hash'leri (Aşama 2 / 4 Kilit)

| Bileşen | Sürüm / Build | SHA-256 / Not |
|---|---|---|
| Python (izole `~/IBKR_bot/.venv`) | `Python 3.11.18` (`uv`) | Sistem `Python 3.10.12` ve Alpaca `.venv`'lerine dokunulmadı |
| IB Gateway Stable Standalone (Linux x64) | `10.50 (.1i)` (`1.050.1.9`, JRE `25.0.5.0.3-zulu`) | `5e7a3acc2cc40095496ce473f0a6cba3b40be558dda51bb0ab2742e4282ab13f` (`-Xmx512m`) |
| Resmi TWS Python API (`ibapi`) | `10.50.1` (`twsapi_macunix.1050.01.zip`, `protobuf 5.29.5`) | `aa065722ca732a41aab202c7bb72932e179b86e7ec51cefa063eb1983fe9f597` |
| Grafik oturumu (loopback-only) | `Xvfb` + `openbox` + `x11vnc` (`127.0.0.1:5900`) + `noVNC`/`websockify` (`127.0.0.1:6080`) | UFW pasif olduğu için yalnızca `127.0.0.1` dinler; dış ağa kapalı, erişim SSH tüneliyle |
