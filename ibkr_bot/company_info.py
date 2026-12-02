"""
Alpaca Trading Bot - Sirket Bilgisi (saf statik veri + arama)

company_info.py Telegram /sirket komutunun veri kaynagidir (AGENTS Kural 5): her sembol icin sirket adi, GICS sektoru (Turkce),
kisa is kolu ve 1-2 cumlelik tanitim; ayrica /sirket SEMBOL "Rakiplere gore" blogunun sembol listeleri (PEERS: 3-5 rakip
sembol, SECTOR_BENCHMARK_ETFS: sektor kiyas ETF'i). Saf veri ve arama: ag, dosya, broker, saat ya da ortam okumasi YOKTUR; ASCII
(Turkce aksansiz) yazilir. Alim-satimi hicbir sekilde etkilemez.

Evren degisirse (config.DEFAULT_SYMBOLS) ya da nakit park sembolu degisirse yeni sembol icin buraya girdi eklenmelidir:
tests/test_company_info.py kapsami denetler. Tanitimlar olgusaldir: tarihli ustunluk iddiasi ("dunyanin en buyugu" vb.) ve
fiyat iddiasi icermez. ETF'ler ve nakit park fonu "ETF" sektorunde, neyi tuttuklariyla anlatilir.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

SECTOR_ETF = "ETF"

# Izin verilen sektor adlari: GICS sektorlerinin Turkce karsiliklari (aksansiz) + ETF
SECTORS = frozenset({
    "Bilgi Teknolojisi",   # Information Technology
    "Iletisim Hizmetleri",  # Communication Services
    "Ihtiyari Tuketim",    # Consumer Discretionary
    "Temel Tuketim",       # Consumer Staples
    "Finans",              # Financials
    "Saglik",              # Health Care
    "Enerji",              # Energy
    "Sanayi",              # Industrials
    "Malzemeler",          # Materials
    SECTOR_ETF,
})

_IT, _COMM, _DISC, _STAPLES = "Bilgi Teknolojisi", "Iletisim Hizmetleri", "Ihtiyari Tuketim", "Temel Tuketim"
_FIN, _HEALTH, _ENERGY, _IND, _MAT = "Finans", "Saglik", "Enerji", "Sanayi", "Malzemeler"


@dataclass(frozen=True)
class Company:
    """Bir sembolun sirket bilgisi. Tum alanlar tek satirlik ASCII metindir."""

    symbol: str
    name: str
    sector: str
    industry: str
    desc: str


_ENTRIES = (
    # --- ETF'ler ve nakit park fonu ---
    Company(
        "SPY", "SPDR S&P 500 ETF Trust", SECTOR_ETF, "S&P 500 endeksi",
        "S&P 500 endeksini izleyen ETF'tir; endeksteki ABD'li buyuk sirketlerin hisselerini endeks agirliklariyla tutar. "
        "Tek islemle genis bir ABD hisse sepetine yatirim saglar.",
    ),
    Company(
        "QQQ", "Invesco QQQ Trust", SECTOR_ETF, "Nasdaq-100 endeksi",
        "Nasdaq-100 endeksini izleyen ETF'tir; Nasdaq borsasinda islem goren finans disi 100 buyuk sirketin hisselerini tutar. "
        "Agirlikli olarak teknoloji sirketlerinden olusur.",
    ),
    Company(
        "SMH", "VanEck Semiconductor ETF", SECTOR_ETF, "yari iletken sirketleri sepeti",
        "Yari iletken (cip) tasarim, uretim ve ekipman sirketlerinden olusan bir sirket sepetini izleyen ETF'tir. "
        "Yatirim tek bir sektorle sinirlidir.",
    ),
    Company(
        "BIL", "SPDR Bloomberg 1-3 Month T-Bill ETF", SECTOR_ETF, "1-3 aylik ABD Hazine bonolari",
        "Vadesine 1-3 ay kalan ABD Hazine bonolarini tutan ETF'tir. Botun varsayilan nakit park semboludur: "
        "stratejinin kullanmadigi bos nakit burada bekler.",
    ),
    # --- Bilgi Teknolojisi ---
    Company(
        "NVDA", "NVIDIA", _IT, "yari iletkenler ve yapay zeka hizlandirici cipleri",
        "Grafik islemciler (GPU) ile veri merkezlerinde yapay zeka ve hesaplama icin kullanilan hizlandirici cipler ve "
        "sistemler tasarlar. CUDA yazilim platformu ve ag urunleri de sunar.",
    ),
    Company(
        "AAPL", "Apple", _IT, "tuketici elektronigi ve yazilim hizmetleri",
        "iPhone, Mac, iPad ve giyilebilir cihazlar tasarlar ve satar. App Store, iCloud ve abonelik gibi dijital hizmetler de sunar.",
    ),
    Company(
        "MSFT", "Microsoft", _IT, "yazilim ve bulut hizmetleri",
        "Windows ve Office gibi yazilimlar ile Azure bulut platformunu sunar. LinkedIn, Xbox ve yapay zeka asistani (Copilot) "
        "gibi urunleri de vardir.",
    ),
    Company(
        "AVGO", "Broadcom", _IT, "yari iletkenler ve altyapi yazilimi",
        "Veri merkezi, ag ve kablosuz haberlesme icin yari iletken cipleri ile ozel (ASIC) yapay zeka cipleri tasarlar. "
        "Kurumsal altyapi yazilimi (VMware dahil) da sunar.",
    ),
    Company(
        "MU", "Micron Technology", _IT, "bellek cipleri (DRAM, NAND)",
        "DRAM ve NAND bellek ile depolama cozumleri uretir. Veri merkezleri, bilgisayarlar, akilli telefonlar ve otomotiv gibi "
        "pazarlara satar.",
    ),
    Company(
        "AMD", "Advanced Micro Devices (AMD)", _IT, "islemciler ve grafik islemciler",
        "Bilgisayar ve sunucu islemcileri (CPU), grafik islemciler (GPU) ve veri merkezi yapay zeka hizlandiricilari tasarlar. "
        "Uretimi fason yari iletken fabrikalarina yaptirir.",
    ),
    Company(
        "INTC", "Intel", _IT, "islemciler ve cip uretimi",
        "Bilgisayar ve sunucu islemcileri tasarlar ve kendi fabrikalarinda uretir. Baskalari adina cip uretimi (foundry) hizmeti de sunar.",
    ),
    Company(
        "PLTR", "Palantir Technologies", _IT, "veri analitigi ve yapay zeka yazilimi",
        "Kamu kurumlari ve sirketler icin veri entegrasyonu, analiz ve yapay zeka yazilim platformlari (Gotham, Foundry, AIP) "
        "gelistirir.",
    ),
    Company(
        "CSCO", "Cisco Systems", _IT, "ag donanimi ve guvenlik",
        "Yonlendirici ve anahtar gibi ag donanimlari ile ag guvenligi ve is birligi (Webex) urunleri sunar. "
        "Kurumsal ve operator ag altyapilari icin yazilim ve abonelik hizmetleri de verir.",
    ),
    Company(
        "ORCL", "Oracle", _IT, "veritabani ve kurumsal bulut yazilimi",
        "Veritabani yazilimi, kurumsal uygulamalar ve Oracle Cloud Infrastructure bulut altyapisi hizmetleri sunar.",
    ),
    Company(
        "PANW", "Palo Alto Networks", _IT, "siber guvenlik",
        "Guvenlik duvari, bulut guvenligi ve guvenlik operasyonlari platformlariyla kurumsal siber guvenlik cozumleri sunar.",
    ),
    Company(
        "AMAT", "Applied Materials", _IT, "yari iletken uretim ekipmanlari",
        "Yari iletken cip ve ekran uretiminde kullanilan ince film kaplama, iyon implantasyonu ve olcum gibi uretim "
        "ekipmanlari ile ilgili hizmetleri satar.",
    ),
    Company(
        "DELL", "Dell Technologies", _IT, "PC'ler, sunucular ve depolama",
        "Kisisel bilgisayarlar, sunucular (yapay zeka sunuculari dahil), depolama sistemleri ve ag urunleri uretir. "
        "Kurumsal musterilere ilgili destek hizmetleri de sunar.",
    ),
    Company(
        "LRCX", "Lam Research", _IT, "yari iletken uretim ekipmanlari",
        "Yari iletken cip uretiminde kullanilan ince film kaplama ve asindirma (etch) ekipmanlari ile temizleme sistemlerini "
        "ve ilgili hizmetleri satar.",
    ),
    Company(
        "TXN", "Texas Instruments", _IT, "analog ve gomulu yari iletkenler",
        "Sanayi, otomotiv, kisisel elektronik ve iletisim ekipmanlarinda kullanilan analog cipler ve gomulu islemciler uretir.",
    ),
    Company(
        "IBM", "International Business Machines (IBM)", _IT, "kurumsal yazilim, hibrit bulut ve danismanlik",
        "Hibrit bulut ve yapay zeka yazilimlari, ana bilgisayar (mainframe) sistemleri ve danismanlik hizmetleri sunar.",
    ),
    Company(
        "ANET", "Arista Networks", _IT, "veri merkezi ag donanimi",
        "Bulut ve yapay zeka veri merkezleri icin yuksek hizli ag anahtarlari ile EOS ag isletim sistemi ve ag yazilimi sunar.",
    ),
    # --- Iletisim Hizmetleri ---
    Company(
        "GOOGL", "Alphabet (Google)", _COMM, "internet arama, reklam ve bulut",
        "Google Arama ve YouTube gibi platformlardan reklam geliri elde eder. Google Cloud bulut hizmetleri ve Android "
        "isletim sistemi de faaliyetleri arasindadir.",
    ),
    Company(
        "META", "Meta Platforms", _COMM, "sosyal medya ve dijital reklam",
        "Facebook, Instagram, WhatsApp ve Messenger uygulamalarini isletir; geliri agirlikli olarak reklamlardan saglar. "
        "Sanal ve artirilmis gerceklik cihazlari (Reality Labs) ile yapay zeka alaninda da calisir.",
    ),
    Company(
        "NFLX", "Netflix", _COMM, "abonelikli video yayin hizmeti",
        "Abonelik tabanli dizi, film ve belgesel yayin hizmeti sunar. Kendi orijinal icerigini de uretir.",
    ),
    # --- Ihtiyari Tuketim ---
    Company(
        "AMZN", "Amazon", _DISC, "e-ticaret ve bulut (AWS)",
        "Online perakende ve ucuncu taraf satici pazaryeri isletir. Amazon Web Services bulut hizmetleri, abonelik (Prime) "
        "ve reklam gelirleri de vardir.",
    ),
    Company(
        "TSLA", "Tesla", _DISC, "elektrikli araclar ve enerji depolama",
        "Elektrikli otomobil tasarlar ve uretir. Enerji depolama sistemleri ile gunes enerjisi urunleri de satar.",
    ),
    Company(
        "HD", "The Home Depot", _DISC, "ev yapi ve tadilat perakendesi",
        "Bireysel ve profesyonel musterilere yapi malzemesi, alet ve ev tadilat urunleri satan magaza zincirini ve cevrimici "
        "satis kanallarini isletir.",
    ),
    # --- Finans ---
    Company(
        "BRK.B", "Berkshire Hathaway (B sinifi)", _FIN, "sigorta ve cok sektorlu holding",
        "Sigorta ve reasurans sirketlerinin (GEICO dahil) yani sira demiryolu, enerji ve cesitli sanayi ile perakende "
        "isletmelerine sahip holdingdir. Ayrica genis bir hisse senedi portfoyu tutar.",
    ),
    Company(
        "JPM", "JPMorgan Chase", _FIN, "evrensel banka",
        "Bireysel bankacilik, kurumsal ve yatirim bankaciligi, ticaret hizmetleri ve varlik yonetimi alanlarinda faaliyet gosterir.",
    ),
    Company(
        "V", "Visa", _FIN, "elektronik odeme agi",
        "Kredi ve banka karti odemeleri icin kuresel bir odeme agi isletir; gelirini islem hacmi uzerinden alinan ucretlerden "
        "saglar. Kendisi kredi vermez.",
    ),
    Company(
        "MA", "Mastercard", _FIN, "elektronik odeme agi",
        "Kredi ve banka karti odemeleri icin kuresel bir odeme agi isletir; gelirini islem hacmi uzerinden alinan ucretlerden "
        "ve ilgili hizmetlerden saglar. Kendisi kredi vermez.",
    ),
    Company(
        "BAC", "Bank of America", _FIN, "evrensel banka",
        "Bireysel bankacilik, ticari bankacilik, yatirim bankaciligi ve servet yonetimi hizmetleri sunar.",
    ),
    Company(
        "MS", "Morgan Stanley", _FIN, "yatirim bankaciligi ve servet yonetimi",
        "Yatirim bankaciligi, menkul kiymet islemleri ile servet ve varlik yonetimi hizmetleri sunar.",
    ),
    Company(
        "GS", "Goldman Sachs", _FIN, "yatirim bankaciligi ve piyasa islemleri",
        "Yatirim bankaciligi, piyasa yapiciligi ve menkul kiymet islemleri ile varlik ve servet yonetimi hizmetleri sunar.",
    ),
    Company(
        "WFC", "Wells Fargo", _FIN, "evrensel banka",
        "Bireysel ve ticari bankacilik, konut kredisi (mortgage), yatirim ve servet yonetimi hizmetleri sunar.",
    ),
    # --- Saglik ---
    Company(
        "LLY", "Eli Lilly", _HEALTH, "ilac (biyofarma)",
        "Diyabet, obezite, onkoloji, immunoloji ve noroloji gibi alanlarda recete ilaclari gelistirir, uretir ve satar.",
    ),
    Company(
        "JNJ", "Johnson & Johnson", _HEALTH, "ilac ve tibbi cihaz",
        "Iki ana alanda faaliyet gosterir: recete ilaclari (immunoloji, onkoloji, noroloji vb.) ve tibbi cihazlar "
        "(cerrahi, ortopedi, kardiyovaskuler).",
    ),
    Company(
        "ABBV", "AbbVie", _HEALTH, "ilac (biyofarma)",
        "Immunoloji, onkoloji, noroloji ve estetik alanlarinda recete ilaclari ve biyolojik ilaclar gelistirir ve satar.",
    ),
    Company(
        "UNH", "UnitedHealth Group", _HEALTH, "saglik sigortasi ve saglik hizmetleri",
        "UnitedHealthcare markasiyla saglik sigortasi planlari sunar. Optum markasiyla eczane hizmetleri, saglik hizmetleri "
        "ve veri-teknoloji hizmetleri verir.",
    ),
    Company(
        "MRK", "Merck & Co.", _HEALTH, "ilac ve asi",
        "Onkoloji, enfeksiyon hastaliklari ve diger alanlarda recete ilaclari ile asilar gelistirir ve satar. "
        "Hayvan sagligi urunleri de vardir.",
    ),
    Company(
        "TMO", "Thermo Fisher Scientific", _HEALTH, "laboratuvar ekipmani ve yasam bilimleri",
        "Bilim insanlari, hastaneler ve ilac sirketleri icin laboratuvar cihazlari, analiz ve tani urunleri ile sarf malzeme "
        "sunar. Ilac uretimi ve klinik arastirma hizmetleri de verir.",
    ),
    Company(
        "AMGN", "Amgen", _HEALTH, "biyoteknoloji ve biyofarma",
        "Biyoteknoloji yontemleriyle uretilen ilaclar gelistirir ve satar; onkoloji, kardiyovaskuler hastaliklar, inflamasyon "
        "ve kemik sagligi basta olmak uzere cesitli alanlari kapsar.",
    ),
    # --- Temel Tuketim ---
    Company(
        "WMT", "Walmart", _STAPLES, "hipermarket ve perakende",
        "Hipermarket, indirim magazalari ve cevrimici kanallarla gida ve genel urun satar. Sam's Club uyelik tabanli "
        "magazalarini da isletir.",
    ),
    Company(
        "COST", "Costco Wholesale", _STAPLES, "uyelik tabanli toptan perakende",
        "Uyelik ucreti ile calisan depo tipi magazalarda gida ve genel urunleri toplu paketlerle satar.",
    ),
    Company(
        "KO", "The Coca-Cola Company", _STAPLES, "alkolsuz icecekler",
        "Coca-Cola dahil alkolsuz icecek markalarinin konsantre ve surubunu uretir ve dolum ortaklarina satar.",
    ),
    Company(
        "PG", "Procter & Gamble", _STAPLES, "tuketici urunleri",
        "Ev bakimi, kisisel bakim, guzellik ve bebek bakimi alanlarinda Tide, Pampers ve Gillette gibi markalarla urunler "
        "uretir ve satar.",
    ),
    Company(
        "PM", "Philip Morris International", _STAPLES, "tutun ve nikotin urunleri",
        "Sigara, isitmali tutun ve nikotin poset urunleri (IQOS, ZYN gibi markalar) uretir ve satar. "
        "Sigara satislari ABD disindaki pazarlardadir.",
    ),
    # --- Enerji ---
    Company(
        "XOM", "Exxon Mobil", _ENERGY, "entegre petrol ve dogal gaz",
        "Ham petrol ve dogal gaz arama-uretimi, rafineri ve petrokimya faaliyetlerini yurutur.",
    ),
    Company(
        "CVX", "Chevron", _ENERGY, "entegre petrol ve dogal gaz",
        "Ham petrol ve dogal gaz arama-uretimi, tasima, rafineri ve kimyasal urunler alanlarinda faaliyet gosterir.",
    ),
    # --- Sanayi ---
    Company(
        "CAT", "Caterpillar", _IND, "insaat ve madencilik makineleri",
        "Insaat, madencilik ve enerji sektorleri icin agir makineler, motorlar ve gaz turbinleri uretir. "
        "Bayilik agi ve finansman hizmetleri de vardir.",
    ),
    Company(
        "GE", "GE Aerospace", _IND, "ucak motorlari ve havacilik",
        "Ticari ve askeri ucaklar icin ucak motorlari uretir. Motorlarin bakim ve yedek parca hizmetlerini de saglar.",
    ),
    Company(
        "RTX", "RTX Corporation", _IND, "havacilik ve savunma",
        "Ucak motorlari (Pratt & Whitney), havacilik sistemleri (Collins Aerospace) ile fuze ve savunma sistemleri (Raytheon) uretir.",
    ),
    Company(
        "GEV", "GE Vernova", _IND, "enerji uretim ekipmanlari ve elektrik sebekesi teknolojileri",
        "Gaz ve ruzgar turbinleri gibi elektrik uretim ekipmanlari ile elektrik sebekesi ve elektriklendirme teknolojileri "
        "ve ilgili hizmetleri sunar.",
    ),
    # --- Malzemeler ---
    Company(
        "LIN", "Linde", _MAT, "endustriyel gazlar",
        "Oksijen, azot, argon ve hidrojen gibi endustriyel gazlari uretir ve saglik, kimya, metal ile elektronik gibi "
        "sektorlere satar. Muhendislik hizmetleri de verir.",
    ),
)

# Sembol -> Company. Anahtar her zaman girdinin kendi semboludur (BRK.B noktali yazilir).
COMPANIES: dict[str, Company] = {company.symbol: company for company in _ENTRIES}

# Ayirici olmadan yazilan bicim ("BRKB") -> kanonik sembol; yalnizca '.' iceren semboller icin
_NO_SEPARATOR = {symbol.replace(".", ""): symbol for symbol in COMPANIES if "." in symbol}
_SYMBOL_SHAPE = re.compile(r"[A-Z0-9]{1,8}(\.[A-Z0-9]{1,3})?")


def canonical_symbol(raw) -> Optional[str]:
    """
    Girdiyi COMPANIES anahtarina cevirir: buyuk/kucuk harf duyarsiz, bastaki/sondaki bosluk atilir, "BRK-B" / "BRK.B" / "BRKB" hepsi
    "BRK.B" olur. Metin degilse, sembol bicimine uymuyorsa ya da tabloda yoksa None.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper().replace("-", ".")
    if not text.isascii() or _SYMBOL_SHAPE.fullmatch(text) is None:
        return None
    if text in COMPANIES:
        return text
    return _NO_SEPARATOR.get(text)


def lookup(raw) -> Optional[Company]:
    """Sembol (herhangi bir yazimla; bkz. canonical_symbol) icin sirket bilgisi; bilinmiyorsa None."""
    symbol = canonical_symbol(raw)
    return None if symbol is None else COMPANIES[symbol]


# =============================================================================
# Rakipler ve sektor kiyas ETF'leri (/sirket SEMBOL "Rakiplere gore" blogu)
# =============================================================================
# YALNIZCA sembol listeleri: "lider", "daha guclu", hedef fiyat gibi nitelik iddiasi YOKTUR; kiyas gecmis fiyat performansidir.
# Rakipler is koluna gore secilmis ABD'de (NYSE / NASDAQ) islem goren hisse ya da ADR'lerdir; botun evreninde olmak zorunda
# degildir (evren disindakilerin fiyati yalnizca komut aninda kisa yolla okunur). Her evren hissesi icin 3-5 rakip vardir; ETF'lerin
# ve nakit park fonunun (BIL) rakip blogu yoktur. Kurumsal olaylar (birlesme, borsa kaydi degisimi) listeyi eskitebilir:
# bir rakibin verisi gelmezse blokta "veri yok" yazar, komut yine calisir.
PEERS: dict[str, tuple[str, ...]] = {
    # --- Bilgi Teknolojisi ---
    "NVDA": ("AMD", "AVGO", "INTC", "MRVL"),         # yapay zeka hizlandirici / veri merkezi cipleri
    "AAPL": ("MSFT", "GOOGL", "HPQ", "DELL"),        # cihaz + isletim sistemi + hizmetler / bilgisayarlar
    "MSFT": ("AMZN", "GOOGL", "ORCL", "CRM"),        # bulut + kurumsal yazilim
    "AVGO": ("MRVL", "QCOM", "NVDA", "AMD"),         # ag cipleri, ozel yapay zeka cipleri, kablosuz
    "MU": ("SNDK", "WDC", "STX"),                    # bellek (NAND) ve veri merkezi depolama
    "AMD": ("NVDA", "INTC", "QCOM", "ARM"),          # islemci + grafik islemci
    "INTC": ("AMD", "NVDA", "QCOM", "TSM"),          # islemci + cip uretimi (foundry)
    "PLTR": ("SNOW", "AI", "BAH", "LDOS"),           # veri / yapay zeka yazilimi ve kamu BT hizmetleri
    "CSCO": ("ANET", "HPE", "FTNT", "PANW"),         # ag donanimi ve guvenlik
    "ORCL": ("MSFT", "SAP", "CRM", "AMZN", "IBM"),   # veritabani, kurumsal uygulamalar, bulut
    "PANW": ("CRWD", "FTNT", "ZS", "CHKP"),          # siber guvenlik
    "AMAT": ("LRCX", "KLAC", "ASML"),                # yari iletken uretim ekipmanlari
    "DELL": ("HPQ", "HPE", "SMCI", "NTAP"),          # PC, sunucu, depolama
    "LRCX": ("AMAT", "KLAC", "ASML"),                # yari iletken uretim ekipmanlari
    "TXN": ("ADI", "MCHP", "NXPI", "ON"),            # analog ve gomulu yari iletkenler
    "IBM": ("ACN", "ORCL", "MSFT", "CTSH"),          # hibrit bulut, yazilim, danismanlik
    "ANET": ("CSCO", "HPE", "NVDA"),                 # veri merkezi ag anahtarlari
    # --- Iletisim Hizmetleri ---
    "GOOGL": ("META", "MSFT", "AMZN", "AAPL"),       # reklam, bulut, arama / mobil platform
    "META": ("GOOGL", "SNAP", "PINS", "RDDT"),       # sosyal medya ve dijital reklam
    "NFLX": ("DIS", "CMCSA", "ROKU", "SPOT"),        # video / abonelikli yayin hizmetleri
    # --- Ihtiyari Tuketim ---
    "AMZN": ("WMT", "EBAY", "MSFT", "GOOGL"),       # e-ticaret ve bulut
    "TSLA": ("GM", "F", "RIVN", "NIO"),              # elektrikli otomobil
    "HD": ("LOW", "FND", "TSCO", "SHW"),             # ev yapi / tadilat perakendesi
    # --- Finans ---
    "BRK.B": ("PGR", "ALL", "CB", "MKL"),            # sigorta / reasurans ve sigorta merkezli holding
    "JPM": ("BAC", "C", "WFC", "GS"),                # evrensel / yatirim bankalari
    "V": ("MA", "AXP", "PYPL"),                      # odeme aglari
    "MA": ("V", "AXP", "PYPL"),                      # odeme aglari
    "BAC": ("JPM", "WFC", "C", "USB"),               # evrensel / bireysel bankalar
    "MS": ("GS", "JPM", "SCHW", "RJF"),              # yatirim bankaciligi ve servet yonetimi
    "GS": ("MS", "JPM", "C", "EVR"),                 # yatirim bankaciligi ve danismanlik
    "WFC": ("JPM", "BAC", "C", "USB"),               # evrensel / bireysel bankalar
    # --- Saglik ---
    "LLY": ("NVO", "MRK", "PFE", "ABBV"),            # biyofarma (diyabet, obezite, onkoloji)
    "JNJ": ("PFE", "MRK", "ABT", "MDT"),             # ilac ve tibbi cihaz
    "ABBV": ("JNJ", "LLY", "PFE", "BMY"),            # biyofarma (immunoloji, onkoloji)
    "UNH": ("ELV", "CI", "CVS", "HUM", "CNC"),       # saglik sigortasi ve saglik hizmetleri
    "MRK": ("PFE", "BMY", "LLY", "AZN"),             # ilac ve asi
    "TMO": ("DHR", "A", "WAT", "IQV"),               # laboratuvar ekipmani ve yasam bilimleri
    "AMGN": ("GILD", "REGN", "VRTX", "BIIB"),        # biyoteknoloji / biyofarma
    # --- Temel Tuketim ---
    "WMT": ("COST", "TGT", "AMZN", "KR", "DG"),     # hipermarket ve perakende
    "COST": ("WMT", "BJ", "TGT", "KR"),              # uyelik tabanli toptan perakende
    "KO": ("PEP", "KDP", "MNST"),                    # alkolsuz icecekler
    "PG": ("CL", "KMB", "CLX", "CHD"),               # ev ve kisisel bakim urunleri
    "PM": ("MO", "BTI", "TPB"),                      # tutun ve nikotin urunleri
    # --- Enerji ---
    "XOM": ("CVX", "COP", "SHEL", "BP"),             # entegre petrol ve dogal gaz
    "CVX": ("XOM", "COP", "SHEL", "BP"),             # entegre petrol ve dogal gaz
    # --- Sanayi ---
    "CAT": ("DE", "CMI", "TEX"),                     # insaat / madencilik makineleri ve motorlar
    "GE": ("RTX", "HON", "HEI", "TDG"),              # ucak motorlari ve havacilik satis sonrasi
    "RTX": ("LMT", "NOC", "GD", "GE"),               # havacilik ve savunma
    "GEV": ("ETN", "HUBB", "VRT", "BE"),             # elektrik sebekesi ve guc uretim teknolojileri
    # --- Malzemeler ---
    "LIN": ("APD", "DD", "ECL"),                     # endustriyel gazlar (yalnizca APD dogrudan rakip) ve ozel kimyasallar
}

# GICS sektoru (Turkce, aksansiz) -> sektor kiyas ETF'i. "ETF" sektoru yoktur: ETF'ler ve BIL kiyas blogu almaz.
SECTOR_BENCHMARK_ETFS: dict[str, tuple[str, ...]] = {
    "Bilgi Teknolojisi": ("XLK",),
    "Iletisim Hizmetleri": ("XLC",),
    "Ihtiyari Tuketim": ("XLY",),
    "Temel Tuketim": ("XLP",),
    "Finans": ("XLF",),
    "Saglik": ("XLV",),
    "Enerji": ("XLE",),
    "Sanayi": ("XLI",),
    "Malzemeler": ("XLB",),
}

# Yari iletken sirketleri: sektor ETF'ine ek olarak yari iletken ETF'i (SMH) ile de kiyaslanir
SEMICONDUCTOR_ETF = "SMH"
SEMICONDUCTOR_SYMBOLS = frozenset({"NVDA", "AVGO", "MU", "AMD", "INTC", "AMAT", "LRCX", "TXN"})


def peers_of(raw) -> tuple:
    """Sembol (herhangi bir yazimla) icin rakip sembolleri; ETF / BIL / bilinmeyen sembol icin bos tuple."""
    symbol = canonical_symbol(raw)
    return () if symbol is None else PEERS.get(symbol, ())


def benchmark_etfs(raw) -> tuple:
    """Sembolun sektor kiyas ETF'i (+ yari iletken sirketleri icin SMH); ETF / BIL / bilinmeyen sembol icin bos tuple."""
    symbol = canonical_symbol(raw)
    if symbol is None:
        return ()
    etfs = SECTOR_BENCHMARK_ETFS.get(COMPANIES[symbol].sector, ())
    if etfs and symbol in SEMICONDUCTOR_SYMBOLS:
        etfs = etfs + (SEMICONDUCTOR_ETF,)
    return etfs
