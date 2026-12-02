"""
Nakit park (portfoy v4 varyanti E) - SAF MANTIK.

Karar ve gerekce: docs/backtest/portfoy-v4-kar-koruma.md ("Sonuc ve karar"): stratejinin kullanmadigi bos nakit
kisa vadeli ABD Hazine bonosu fonunda (BIL) bekler; strateji alimi icin nakit gerekirse once BIL satilir. BIL slot
degildir, stop almaz, rejimden etkilenmez.

Bu modul YALNIZCA hesaplama yapar (AGENTS Kural 5): ag, dosya, broker, pandas ya da saat okumasi yoktur. Emirler
alpaca_client.py'de, akis (ne zaman) bot.py'dedir. Gecersiz / bozuk (NaN, inf, bool, metin) girdilerde guvenli taraf
secilir: park etme / satma YOK (0 adet ya da None).

Kesirli hisse (FRACTIONAL_SHARES acik ve park sembolu Alpaca'da kesirli ise) park_quantity_fractional / unpark_quantity_fractional
kullanilir: adet 6 ondalik haneye, park esigi yalnizca tutara (MIN_EXTRA_DOLLARS) baglidir. Eski tam adet fonksiyonlari degismez.
"""

import math
import re
from datetime import time as clock_time
from typing import Optional

DEFAULT_SYMBOL = "BIL"
DEFAULT_MIN_PCT = 2.0
DEFAULT_AFTER_ET = "15:30"
# CASH_PARKING_MIN_PCT (ozkaynagin yuzdesi olarak nakit tamponu) gecerli araligi, iki uc dahil
MIN_PCT_RANGE = (0.0, 20.0)
# Park yalnizca bos nakit, bir hisse fiyati ARTI bu tutari asarsa yapilir (ufak tutarlar icin emir verilmez)
MIN_EXTRA_DOLLARS = 100.0
# Nakit acmak icin satilirken yuvarlama payi olarak eklenen adet
UNPARK_EXTRA_SHARES = 1
# KESIRLI hisse (FRACTIONAL_SHARES): "+1 adet" payi yerine eksik nakdin bu yuzdesi kadar fazla satilir
UNPARK_EXTRA_PCT = 2.0
# Kesirli adet hassasiyeti ve asgari emir tutari: risk.FRACTIONAL_QTY_DECIMALS / risk.MIN_NOTIONAL_USD ile AYNI degerler. Bu modul
# yalnizca math / re / datetime / typing iceri alir (saflik testi), bu yuzden burada yinelenir; esitlik tests/test_fractional_cash_parking.py'de.
QTY_DECIMALS = 6
MIN_NOTIONAL = 1.0

_TIME_PATTERN = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
# Borsa sembolu: BIL, BRK.B gibi; 1-10 karakter, harfle baslar. [0-9] bilincli: \d Unicode rakamlarini da kabul ederdi.
_SYMBOL_PATTERN = re.compile(r"[A-Z][A-Z0-9]{0,9}(\.[A-Z]{1,2})?")


def _finite(value) -> Optional[float]:
    """bool olmayan sonlu sayi -> float, aksi halde None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def canonical_symbol(symbol) -> str:
    """Karsilastirma icin sembol: buyuk harf, kirpilmis, '-' -> '.' (BRK-B = BRK.B); metin degilse ''."""
    return symbol.strip().upper().replace("-", ".") if isinstance(symbol, str) else ""


def valid_symbol(value) -> bool:
    """Bos olmayan, gecerli bicimde (buyuk harf) bir sembol mu."""
    return isinstance(value, str) and _SYMBOL_PATTERN.fullmatch(value) is not None


def valid_min_pct(value) -> bool:
    """CASH_PARKING_MIN_PCT: bool olmayan sonlu sayi, 0..20 (iki uc dahil)."""
    number = _finite(value)
    return number is not None and MIN_PCT_RANGE[0] <= number <= MIN_PCT_RANGE[1]


def parse_after_et(value) -> Optional[clock_time]:
    """CASH_PARKING_AFTER_ET: 'SS:DD' (24 saat, New York duvar saati) -> datetime.time; gecersizse None."""
    if not isinstance(value, str):
        return None
    match = _TIME_PATTERN.fullmatch(value.strip())
    if match is None:
        return None
    return clock_time(int(match.group(1)), int(match.group(2)))


def window_open(now: clock_time, after: clock_time) -> bool:
    """Park penceresi acik mi: New York duvar saati esikten once DEGIL (esikte dahil acik)."""
    return now >= after


def idle_cash(cash, pending_notional, equity, min_pct) -> Optional[float]:
    """
    Bos nakit = hesap nakiti - henuz dolmamis alis emirlerinin tutari - ozkaynagin min_pct yuzdesi (tampon).
    Girdilerden biri kullanilamazsa (None, NaN, bool, ozkaynak <= 0, negatif bekleyen tutar) None: cagiran park etmez.
    Sonuc negatif olabilir (nakit tampondan az).
    """
    cash, pending, equity, pct = _finite(cash), _finite(pending_notional), _finite(equity), _finite(min_pct)
    if cash is None or pending is None or equity is None or pct is None:
        return None
    if equity <= 0 or pending < 0 or pct < 0:
        return None
    return cash - pending - equity * pct / 100.0


def park_quantity(idle, price) -> int:
    """
    Alinacak adet: bos nakit bir hisse fiyati ARTI MIN_EXTRA_DOLLARS'a ulasiyorsa floor(idle / fiyat), aksi halde 0.
    Gecersiz girdi -> 0.
    """
    idle, price = _finite(idle), _finite(price)
    if idle is None or price is None or price <= 0:
        return 0
    if idle < price + MIN_EXTRA_DOLLARS:
        return 0
    return int(math.floor(idle / price))


def unpark_quantity(shortfall, price, held_qty) -> int:
    """
    Nakit acmak icin satilacak adet: ceil(eksik nakit / fiyat) + 1, eldeki TAM adetle sinirli. Eksik nakit yok / gecersiz
    girdi / elde tam adet yok -> 0.
    """
    shortfall, price, held = _finite(shortfall), _finite(price), _finite(held_qty)
    if shortfall is None or price is None or held is None or shortfall <= 0 or price <= 0:
        return 0
    whole = int(math.floor(held))
    if whole < 1:
        return 0
    return min(whole, int(math.ceil(shortfall / price)) + UNPARK_EXTRA_SHARES)


def _floor_qty(value) -> float:
    """risk.floor_qty ile ayni kural: QTY_DECIMALS haneye ASAGI yuvarlar (girdiyi asmaz, idempotent); gecersiz / <= 0 -> 0.0."""
    number = _finite(value)
    if number is None or number <= 0:
        return 0.0
    scale = 10 ** QTY_DECIMALS
    units = math.floor(number * scale)
    if (units + 1) / scale <= number:
        units += 1
    elif units / scale > number:
        units -= 1
    return max(units, 0) / scale


def park_quantity_fractional(idle, price) -> float:
    """
    park_quantity'nin KESIRLI esdegeri (FRACTIONAL_SHARES acik ve park sembolu kesirli): bos nakit en az MIN_EXTRA_DOLLARS ise
    floor6(bos / fiyat) adet (6 haneye ASAGI; maliyet bos nakdi asmaz), aksi halde 0.0. Tam hisse fiyati esigi YOKTUR (kesirli adet
    alinabilir); alt sinir tutar esigidir. Gecersiz girdi ya da tutar < 1 $ -> 0.0.
    """
    idle, price = _finite(idle), _finite(price)
    if idle is None or price is None or price <= 0 or idle < MIN_EXTRA_DOLLARS:
        return 0.0
    qty = _floor_qty(idle / price)
    return qty if qty * price >= MIN_NOTIONAL else 0.0


def unpark_quantity_fractional(shortfall, price, held_qty) -> float:
    """
    unpark_quantity'nin KESIRLI esdegeri: nakit acmak icin satilacak adet = eksik nakdin %UNPARK_EXTRA_PCT fazlasi (en az 1 $)
    / fiyat, 6 haneye YUKARI, eldeki adedin 6 haneye asagi yuvarlanmisiyla sinirli. Eksik nakit yok / gecersiz girdi / eldeki
    adedin degeri 1 $'dan az -> 0.0.
    """
    shortfall, price, held = _finite(shortfall), _finite(price), _finite(held_qty)
    if shortfall is None or price is None or held is None or shortfall <= 0 or price <= 0:
        return 0.0
    available = _floor_qty(held)
    if available * price < MIN_NOTIONAL:
        return 0.0
    notional = max(shortfall * (1.0 + UNPARK_EXTRA_PCT / 100.0), MIN_NOTIONAL)
    scale = 10 ** QTY_DECIMALS
    qty = min(math.ceil(notional / price * scale) / scale, available)
    return qty if qty * price >= MIN_NOTIONAL else 0.0
