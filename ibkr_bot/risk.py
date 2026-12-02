"""
Alpaca Trading Bot - Saf Risk Motoru (Faz 3a)

Bu modul YALNIZCA hesaplama yapar: ag, Alpaca, pandas, numpy veya dosya erisimi yoktur.
Yalnizca `math`, `dataclasses` ve `datetime` kullanilir; boylece tamamen offline test edilebilir.

Icerik:
    bracket_prices      : sabit % ile (stop, take-profit) fiyatlari
    stop_distance       : adet hesabinda kullanilan stop mesafesi (sabit % ile 1.5*ATR'nin buyugu)
    position_size       : min(butce adedi, risk adedi); zorla 1 adet ALINMAZ
    affordable_quantity : kalan NAKITLE alinabilecek tam adet (marj/buying_power yok)
    fractional_*        : KESIRLI hisse (FRACTIONAL_SHARES) esdegerleri: 6 ondalik haneye ASAGI yuvarlanir, ayni formul,
                          tutar 1 $'dan azsa 0; is_whole_qty / floor_qty yardimcilari. Tam adetli fonksiyonlara DOKUNMAZ.
    can_open_position   : max acik pozisyon siniri
    CircuitBreaker      : gunluk kayip devre kesicisi (gun icinde kalici)
    SameDayGuard        : ayni gun al-sat / ayni gun yeniden alim korumasi (PDT riski)

Gecersiz veya bozuk (NaN/inf) girdilerde guvenli taraf secilir: adet 0, yeni alim yasak degil
ama emir boyutu 0 olur; sessizce yanlis hesap yapilmaz.

Kalicilik: CircuitBreaker ve SameDayGuard `to_state()` ile JSON'a yazilabilir bir dict uretir,
`apply_state(data, today)` ile geri yukler. Dosya okuma/yazma bu modulde YOKTUR (bot.py yapar).
`apply_state` bozuk veride ValueError verir ve nesneyi DEGISTIRMEZ; onceki gunun durumu sessizce
atilir (False). Gunun ne oldugu (ABD piyasa tarihi) cagiran tarafindan `today` olarak verilir.
"""

import math
from dataclasses import dataclass, field
from datetime import date

# ATR tabanli stop icin katsayi (stop_distance): stop mesafesi en az 1.5 * ATR
ATR_STOP_MULTIPLIER = 1.5

# Fiyat yuvarlamasi icin tolerans (cent biriminde): ikili kayan nokta gurultusunu emer
_ROUND_EPS = 1e-6

# Kesirli hisse (Alpaca): adet en fazla 9 ondalik kabul edilir; bot alis adedini 6 haneye ASAGI yuvarlar. Pratik asgari emir
# tutari 1 $'dir: adet x fiyat bunun altindaysa emir verilmez (0 adet).
FRACTIONAL_QTY_DECIMALS = 6
MIN_NOTIONAL_USD = 1.0
# Bir adedin "tam sayi" sayilmasi icin en fazla bu kadar uzaklik (Alpaca adetleri en fazla 9 ondalik; kayan nokta gurultusunu emer)
WHOLE_QTY_TOLERANCE = 1e-9


def _parse_day(value: object, what: str) -> date:
    """ISO 'YYYY-MM-DD' metnini date'e cevirir; baska HER sey ValueError (bozuk durum dosyasi)."""
    if not isinstance(value, str):
        raise ValueError(f"{what} ISO tarih metni olmali; verilen: {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what} gecerli bir ISO tarih degil: {value!r}") from None


def _is_valid_baseline(value: object) -> bool:
    """Gun tabani olarak kullanilabilir mi: bool olmayan int/float, sonlu ve > 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def _parse_symbols(value: object, what: str) -> set[str]:
    """Bos olmayan sembol metinlerinden olusan liste -> set; aksi halde ValueError."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{what} bir liste olmali; verilen: {value!r}")
    out: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{what} bos olmayan sembol metinleri icermeli; verilen: {item!r}")
        out.add(item)
    return out


def _round_price(value: float) -> float:
    """
    Fiyati 2 ondalik haneye YARIM YUKARI yuvarlar.

    Python'un yerlesik round() fonksiyonu ikili gosterim yuzunden 140.385'i 140.38 yapar
    (133.7 * 1.05 = 140.38499999999999...). Borsa fiyatlari icin beklenen sonuc 140.39'dur.
    Cent biriminde 1e-6'lik tolerans yalnizca bu gurultuyu emer; gercek ara degerler etkilenmez.
    """
    return math.floor(value * 100.0 + 0.5 + _ROUND_EPS) / 100.0


def bracket_prices(entry: float, stop_loss_percent: float, take_profit_percent: float) -> tuple[float, float]:
    """
    (stop_price, take_profit_price) dondurur, 2 ondalik yuvarlanmis.

    stop = entry * (1 - stop_loss_percent/100), take_profit = entry * (1 + take_profit_percent/100).
    entry<=0 veya NaN/inf -> ValueError. Yuzdeler NaN/inf, stop yuzdesi negatif veya >=100,
    take-profit yuzdesi negatif ise de ValueError (anlamsiz bracket emri gonderilmesin).
    """
    if not (math.isfinite(entry) and entry > 0):
        raise ValueError(f"entry fiyati sonlu ve 0'dan buyuk olmali; verilen: {entry}")
    if not (math.isfinite(stop_loss_percent) and 0 <= stop_loss_percent < 100):
        raise ValueError(f"stop_loss_percent 0 ile 100 arasinda olmali (100 haric); verilen: {stop_loss_percent}")
    if not (math.isfinite(take_profit_percent) and take_profit_percent >= 0):
        raise ValueError(f"take_profit_percent sonlu ve negatif olmayan olmali; verilen: {take_profit_percent}")

    stop_price = _round_price(entry * (100.0 - stop_loss_percent) / 100.0)
    take_profit_price = _round_price(entry * (100.0 + take_profit_percent) / 100.0)
    return stop_price, take_profit_price


def stop_distance(price: float, atr: float | None, stop_loss_percent: float) -> float:
    """
    Adet hesabinda kullanilan stop mesafesi (fiyat birimi, dolar).

    Mesafe = max(sabit % stop, 1.5 * ATR). Volatil hissede stop genisler -> adet kuculur.
    ATR None / NaN / inf / <=0 ise yalnizca sabit % kullanilir (price * stop_loss_percent / 100).
    NOT: Bracket emrinin stop FIYATI bracket_prices ile sabit % kalir; ATR sadece adet icindir.
    Gecersiz price (NaN) NaN dondurur; position_size bunu 0 adet sayar.
    """
    fixed = price * stop_loss_percent / 100.0
    if atr is None or not math.isfinite(atr) or atr <= 0:
        return fixed
    return max(fixed, ATR_STOP_MULTIPLIER * atr)


def position_size(
    equity: float,
    price: float,
    cash_per_trade_percent: float,
    risk_per_trade_percent: float,
    stop_distance: float,
) -> int:
    """
    Alinacak adet = min(butce_adedi, risk_adedi).

        butce_adedi = floor(equity * cash% / price)        -> sermaye koruma (AGENTS Kural 1)
        risk_adedi  = floor(equity * risk% / stop_distance) -> islem basi azami kayip

    Gecersiz girdi (price<=0, equity<=0, stop_distance<=0, yuzdeler <=0, NaN/inf) -> 0.
    Butce 1 adete yetmiyorsa 0 doner: eski bot max(1, ...) ile zorla 1 adet aliyordu, burada ALINMAZ.
    Sonuc hicbir zaman equity * cash% / price'i asmaz (floor yalnizca asagi yuvarlar).

    Not: `stop_distance` parametre adi plandaki sabit imza geregidir; modul fonksiyonunu golgeler.
    """
    values = (equity, price, cash_per_trade_percent, risk_per_trade_percent, stop_distance)
    if not all(math.isfinite(v) for v in values):
        return 0
    if equity <= 0 or price <= 0 or stop_distance <= 0:
        return 0
    if cash_per_trade_percent <= 0 or risk_per_trade_percent <= 0:
        return 0

    # Once carpim, sonra tek bolme: ara yuvarlama hatasi en aza iner (100000*6.5/(100*100) tam 65.0)
    budget_qty = equity * cash_per_trade_percent / (100.0 * price)
    risk_qty = equity * risk_per_trade_percent / (100.0 * stop_distance)
    if math.isnan(budget_qty) or math.isnan(risk_qty):
        return 0

    qty = min(budget_qty, risk_qty)
    if math.isinf(qty) or qty < 1:
        return 0
    return int(math.floor(qty))


def affordable_quantity(cash: float, price: float) -> int:
    """
    Kalan NAKITLE alinabilecek tam adet = floor(cash / price).

    Yalnizca nakit: buying_power marj icerebilir ve burada kullanilmaz. Gecersiz girdi (NaN/inf,
    price<=0, cash<=0 yani nakit yok ya da marjda) veya tasan bolum -> 0 (alim yok).
    """
    if not (math.isfinite(cash) and math.isfinite(price)):
        return 0
    if cash <= 0 or price <= 0:
        return 0
    qty = cash / price
    if not math.isfinite(qty):
        return 0
    return int(math.floor(qty))


def _real_number(value: object) -> bool:
    """bool olmayan sonlu int/float mi."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def is_whole_qty(qty: object) -> bool:
    """
    Adet (numerik olarak) tam sayi mi: |qty - round(qty)| < 1e-9. Gecersiz girdi (None, NaN, inf, bool, metin) True sayilir:
    bilinmeyen adet kesirli sayilmaz, eski (tam adetli) yol yonetir. 0 da "tam"dir (pozisyon degildir).
    """
    if not _real_number(qty):
        return True
    return abs(qty - round(qty)) < WHOLE_QTY_TOLERANCE


def floor_qty(value: object, decimals: int = FRACTIONAL_QTY_DECIMALS) -> float:
    """
    `value`yi `decimals` ondalik haneye ASAGI yuvarlar (sonuc ASLA girdiyi asmaz). Gecersiz girdi (NaN, inf, negatif,
    bool, metin, None) -> 0.0.
    """
    if not _real_number(value) or value <= 0:
        return 0.0
    scale = 10 ** decimals
    units = math.floor(value * scale)
    if (units + 1) / scale <= value:  # carpim asagi yuvarlandi (0.016123 * 1e6 = 16122.999...): deger zaten bu hassasiyette -> idempotent
        units += 1
    elif units / scale > value:  # kayan nokta carpimi yukari tasirdiysa bir birim geri al: sonuc girdiyi asmaz
        units -= 1
    return max(units, 0) / scale


def _min_notional(qty: float, price: float) -> float:
    """qty, qty x price asgari emir tutarina (1 $) ulasiyorsa AYNEN, ulasmiyorsa 0.0."""
    return qty if qty * price >= MIN_NOTIONAL_USD else 0.0


def fractional_position_size(
    equity: float,
    price: float,
    cash_per_trade_percent: float,
    risk_per_trade_percent: float,
    stop_distance: float,
) -> float:
    """
    position_size'in KESIRLI esdegeri: alinacak adet = min(butce_adedi, risk_adedi), FRACTIONAL_QTY_DECIMALS (6) haneye
    ASAGI yuvarlanir (tam sayiya degil). Ayni formul:

        butce_adedi = equity * cash% / price          -> sermaye koruma (AGENTS Kural 1)
        risk_adedi  = equity * risk% / stop_distance  -> islem basi azami kayip

    Sonuc ne butce ne risk sinirini asar. adet x fiyat < MIN_NOTIONAL_USD (1 $) ise 0.0 (Alpaca asgari emir tutari).
    Gecersiz girdi (price<=0, equity<=0, stop_distance<=0, yuzdeler <=0, NaN/inf) -> 0.0.
    """
    values = (equity, price, cash_per_trade_percent, risk_per_trade_percent, stop_distance)
    if not all(_real_number(v) for v in values):
        return 0.0
    if equity <= 0 or price <= 0 or stop_distance <= 0:
        return 0.0
    if cash_per_trade_percent <= 0 or risk_per_trade_percent <= 0:
        return 0.0

    budget_qty = equity * cash_per_trade_percent / (100.0 * price)
    risk_qty = equity * risk_per_trade_percent / (100.0 * stop_distance)
    qty = min(budget_qty, risk_qty)
    if not math.isfinite(qty):
        return 0.0
    return _min_notional(floor_qty(qty), price)


def fractional_affordable_quantity(cash: float, price: float) -> float:
    """
    affordable_quantity'nin KESIRLI esdegeri: kalan NAKITLE alinabilecek adet = cash / price, 6 haneye ASAGI (maliyet
    nakdi asmaz). Tutar 1 $'dan azsa ya da girdi gecersizse (NaN/inf, price<=0, cash<=0) 0.0.
    """
    if not (_real_number(cash) and _real_number(price)) or cash <= 0 or price <= 0:
        return 0.0
    qty = cash / price
    if not math.isfinite(qty):
        return 0.0
    return _min_notional(floor_qty(qty), price)


def fractional_topup_quantity(target_qty: float, held_qty: float, price: float) -> float:
    """
    Tamamlama (top-up) icin eklenecek KESIRLI adet = hedef adet - eldeki adet, 6 haneye ASAGI. Eklenecek tutar 1 $'dan azsa,
    pozisyon hedefte / ustundeyse ya da girdi gecersizse 0.0.
    """
    if not (_real_number(target_qty) and _real_number(held_qty) and _real_number(price)) or price <= 0:
        return 0.0
    return _min_notional(floor_qty(target_qty - held_qty), price)


def can_open_position(open_count: int, max_open_positions: int) -> bool:
    """Acik pozisyon sayisi siniran altindaysa True (yeni pozisyon acilabilir)."""
    return open_count < max_open_positions


@dataclass
class CircuitBreaker:
    """
    Gunluk kayip devre kesicisi.

    Gunun taban degeri: cagiran gecerli (sonlu, > 0) bir `baseline` (onceki kapanis equity'si,
    Alpaca `last_equity`) verdiyse o, yoksa gunun ilk gorulen equity'si. Boylece bot gec baslasa da
    gun ici kayip kacirilmaz. Kayip yuzdesi >= max_daily_loss_percent olursa `tripped` True olur ve
    ayni gun icinde KALICI kalir (equity toparlansa bile). Yeni gunde sifirlanir.
    `update` True donerse YENI ALIM YASAKTIR.
    """

    max_daily_loss_percent: float
    start_equity: float | None = None
    start_day: date | None = None
    tripped: bool = False

    def update(self, equity: float, today: date, *, baseline: float | None = None) -> bool:
        """
        Equity'yi isler ve yeni alim yasagi var mi (tripped) dondurur.

        Gun degistiyse (veya ilk cagri) start_equity = gecerli `baseline` (yoksa/gecersizse equity),
        start_day=today, tripped=False. `baseline` yalnizca gun baslarken okunur; ayni gun icinde
        (ve dosyadan yuklenen gun ici taban varken) yok sayilir. Gecerli = bool olmayan sayi, sonlu, > 0.
        Kayip % = (start_equity - equity) / start_equity * 100 >= esik ise tripped=True (esik DAHIL).
        start_equity <= 0 ise kayip yuzdesi hesaplanmaz (sifira bolme yok).
        Sonlu olmayan equity (NaN/inf) bozuk veri sayilir: durum degismez, gun baslangici yapilmaz,
        mevcut tripped degeri dondurulur.
        """
        if not math.isfinite(equity):
            return self.tripped

        if self.start_equity is None or self.start_day != today:
            self.start_equity = baseline if _is_valid_baseline(baseline) else equity
            self.start_day = today
            self.tripped = False

        if self.start_equity > 0:
            # Once carpim, sonra bolme: esik sinirinda (ornegin tam %3) kayan nokta sapmasi olmaz
            loss_percent = (self.start_equity - equity) * 100.0 / self.start_equity
            if loss_percent >= self.max_daily_loss_percent:
                self.tripped = True

        return self.tripped

    def to_state(self) -> dict:
        """
        JSON'a yazilabilir durum: {"start_equity", "start_day" (ISO metin | None), "tripped"}.
        Esik (max_daily_loss_percent) AYARDAN gelir, burada saklanmaz.
        """
        return {
            "start_equity": self.start_equity,
            "start_day": None if self.start_day is None else self.start_day.isoformat(),
            "tripped": self.tripped,
        }

    def apply_state(self, data: dict, today: date) -> bool:
        """
        `to_state()` ciktisini geri yukler (yeniden baslatma sonrasi gunluk taban korunur).

        True  : durum `today` icin yuklendi.
        False : yuklenecek bir sey yok (hic baslamamis durum) veya durum onceki gune ait -> atildi.
        ValueError : bozuk veri (tur/anahtar/sonsuz equity); bu durumda nesne DEGISMEZ.
        """
        if not isinstance(data, dict):
            raise ValueError(f"circuit breaker durumu dict olmali; verilen: {type(data).__name__}")
        missing = [k for k in ("start_equity", "start_day", "tripped") if k not in data]
        if missing:
            raise ValueError(f"circuit breaker durumunda eksik anahtar(lar): {missing}")

        tripped = data["tripped"]
        if not isinstance(tripped, bool):
            raise ValueError(f"tripped bool olmali; verilen: {tripped!r}")
        if data["start_day"] is None:
            return False  # hic gun baslamamis (taze) durum: yuklenecek bir sey yok
        start_day = _parse_day(data["start_day"], "start_day")

        equity = data["start_equity"]
        if isinstance(equity, bool) or not isinstance(equity, (int, float)) or not math.isfinite(equity):
            raise ValueError(f"start_equity sonlu bir sayi olmali; verilen: {equity!r}")

        if start_day != today:
            return False  # onceki gunun durumu gecersiz: taze baslanir
        self.start_equity = float(equity)
        self.start_day = start_day
        self.tripped = tripped
        return True


@dataclass
class SameDayGuard:
    """
    Ayni islem gunu (ABD piyasa tarihi) icinde al-sat / sat-al dongusunu engeller (PDT riski).

        can_sell(symbol) : bugun ALINAN sembol, strateji sinyaliyle bugun SATILMAZ.
        can_buy(symbol)  : bugun CIKILAN sembol (sinyal satisi veya pozisyonlardan kaybolma)
                           bugun YENIDEN ALINMAZ.

    Bu bir yurutme/risk korumasidir; strateji sinyal mantigina dokunmaz. Broker tarafindaki
    bracket (TP/SL) dolumlari engellenemez; yalnizca fark edilip yeniden alim engellenir.

    Her degistirici ve sorgu `today` alir (CircuitBreaker.update gibi); gun degisince bugune ait
    tum kayitlar (alinanlar, cikanlar, pozisyon goruntusu) silinir.

    open_symbols: son dongude brokerin bildirdigi acik pozisyonlar (None = bilinmiyor). Bir sonraki
    `sync_positions` cagrisinda bu kumeden kaybolan sembol "bugun cikti" sayilir. Yeni gunun ilk
    cagrisinda goruntu yoktur (None), bu yuzden gece boyu olan degisiklikler bugunun cikisi sayilmaz.
    """

    day: date | None = None
    bought: set[str] = field(default_factory=set)
    exited: set[str] = field(default_factory=set)
    open_symbols: set[str] | None = None

    def _roll(self, today: date) -> None:
        if self.day != today:
            self.day = today
            self.bought = set()
            self.exited = set()
            self.open_symbols = None

    def record_buy(self, symbol: str, today: date) -> None:
        """Bugun `symbol` icin alis emri iletildi."""
        self._roll(today)
        self.bought.add(symbol)

    def record_exit(self, symbol: str, today: date) -> None:
        """Bugun `symbol` pozisyonundan cikildi (sinyal satisi veya tespit edilen kapanis)."""
        self._roll(today)
        self.exited.add(symbol)

    def sync_positions(self, open_symbols: set[str], today: date) -> set[str]:
        """
        Brokerdeki acik pozisyon sembollerini isler; ONCEKI goruntude olup simdi olmayanlari
        bugunun cikisi olarak kaydeder ve YENI tespit edilenleri dondurur (loglama icin).
        """
        self._roll(today)
        current = set(open_symbols)  # kopya: disaridaki set sonradan degisse de goruntu sabit kalir
        newly_gone: set[str] = set()
        if self.open_symbols is not None:
            newly_gone = (self.open_symbols - current) - self.exited
            self.exited |= newly_gone
        self.open_symbols = current
        return newly_gone

    def can_sell(self, symbol: str, today: date) -> bool:
        """Sinyal satisina izin var mi? Bugun alinan sembol icin False."""
        return self.day != today or symbol not in self.bought

    def can_buy(self, symbol: str, today: date) -> bool:
        """Alisa izin var mi? Bugun pozisyondan cikilan sembol icin False."""
        return self.day != today or symbol not in self.exited

    def to_state(self) -> dict:
        """JSON'a yazilabilir durum (kumeler deterministik olarak siralanmis listeler)."""
        return {
            "day": None if self.day is None else self.day.isoformat(),
            "bought": sorted(self.bought),
            "exited": sorted(self.exited),
            "open_symbols": None if self.open_symbols is None else sorted(self.open_symbols),
        }

    def apply_state(self, data: dict, today: date) -> bool:
        """
        `to_state()` ciktisini geri yukler. True: `today` icin yuklendi. False: yuklenecek bir sey
        yok veya durum onceki gune ait (atildi). ValueError: bozuk veri; nesne DEGISMEZ.
        """
        if not isinstance(data, dict):
            raise ValueError(f"same-day durumu dict olmali; verilen: {type(data).__name__}")
        missing = [k for k in ("day", "bought", "exited", "open_symbols") if k not in data]
        if missing:
            raise ValueError(f"same-day durumunda eksik anahtar(lar): {missing}")

        bought = _parse_symbols(data["bought"], "bought")
        exited = _parse_symbols(data["exited"], "exited")
        raw_open = data["open_symbols"]
        open_symbols = None if raw_open is None else _parse_symbols(raw_open, "open_symbols")
        if data["day"] is None:
            return False
        day = _parse_day(data["day"], "day")

        if day != today:
            return False
        self.day = day
        self.bought = bought
        self.exited = exited
        self.open_symbols = open_symbols
        return True
