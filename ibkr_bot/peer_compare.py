"""
Alpaca Trading Bot - Rakip karsilastirmasi (SAF HESAP)

peer_compare.py Telegram /sirket SEMBOL komutunun "Rakiplere gore" blogunun hesabidir (AGENTS Kural 5): sirket, rakipleri ve
sektor ETF'leri icin gunluk kapanislardan 1 / 3 / 12 aylik getiri (21 / 63 / 252 islem gunu), 12-1 momentum (close[t-21] /
close[t-252] - 1; botun hisse siralamasiyla ayni tanim) ve SMA200'e yuzde uzaklik; sirketin rakipleri arasindaki sirasi.
Saf hesap: ag, dosya, broker, saat ya da ortam okumasi YOKTUR (fiyatlar cagiranin verdigi DataFrame / Series'lerdir);
bicimlendirme notifier.py'dedir. Alim-satimi hicbir sekilde etkilemez. ASCII.

Kurallar:
  - Kapanislar TAMAMLANMIS gunluk barlardir (broker.get_historical_bars varsayilani); burada yalnizca gecerli (sonlu, > 0)
    kapanislar sayilir, NaN / sonsuz / pozitif olmayan degerler atilir, ASLA doldurulmaz. "N islem gunu" temizlenmis seride N bar
    geri gitmektir; yeterli bar yoksa ilgili olcu None'dir (blokta "-") ve siralamaya girmez.
  - Ortak son tarih: tum sembollerin son bar tarihlerinin en yenisi (as_of). Son bari bundan eski olan sembol "eski" (stale)
    isaretlenir (kendi son barina gore hesaplanir, siralamada sayilir, notla belirtilir).
  - Siralama yalnizca sirket + rakipler arasindadir (ETF'ler kiyas satiridir, siralamaya girmez); esit degerler ayni sirayi
    paylasir; olcusu olmayan sembol toplama girmez; toplam < 2 ise sira yoktur.
Bozuk girdi asla istisna firlatmaz: o sembol "veri yok" olur.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Mapping, Optional, Sequence

import numpy as np
import pandas as pd

DAYS_1M = 21
DAYS_3M = 63
DAYS_12M = 252
MOMENTUM_SKIP = 21
SMA_PERIOD = 200

KIND_COMPANY = "company"
KIND_PEER = "peer"
KIND_ETF = "etf"

_TIE_DIGITS = 6  # yuzde puaninin milyonda biri: kayan nokta gurultusu esitligi bozmasin
_MARKET_TZ = "America/New_York"  # Alpaca gunluk barlari New York gece yarisinda baslar


@dataclass(frozen=True)
class Stats:
    """Bir sembolun olculeri (yuzde); hesaplanamayan olcu None. `bars`: kullanilan gecerli kapanis sayisi."""

    symbol: str
    bars: int = 0
    last_date: Optional[date] = None
    ret_1m: Optional[float] = None
    ret_3m: Optional[float] = None
    ret_12m: Optional[float] = None
    momentum: Optional[float] = None
    sma200_dist: Optional[float] = None

    @property
    def has_data(self) -> bool:
        return self.bars > 0


@dataclass(frozen=True)
class Rank:
    """`position`: sira (1 = en iyi), `total`: siralamaya giren sembol sayisi (sirket dahil)."""

    position: int
    total: int


@dataclass(frozen=True)
class Row:
    """Bir blok satiri: sembol, tur (KIND_*), olculer ve son barin ortak tarihten eski olup olmadigi."""

    symbol: str
    kind: str
    stats: Stats
    stale: bool = False


@dataclass(frozen=True)
class Comparison:
    """compare() sonucu: satirlar (sirket, rakipler, ETF'ler sirasiyla), ortak son tarih ve sirketin sirasi."""

    company: str
    as_of: Optional[date]
    rows: tuple
    rank_12m: Optional[Rank] = None
    rank_3m: Optional[Rank] = None

    @property
    def stale_rows(self) -> tuple:
        return tuple(row for row in self.rows if row.stale)

    @property
    def missing(self) -> tuple:
        """Fiyat verisi olmayan sembollerin adlari (satir sirasiyla)."""
        return tuple(row.symbol for row in self.rows if not row.stats.has_data)

    @property
    def has_any_data(self) -> bool:
        return any(row.stats.has_data for row in self.rows)


def _finite(value) -> bool:
    return isinstance(value, (int, float, np.floating)) and not isinstance(value, bool) and math.isfinite(value)


def _pct(newer: float, older: float) -> Optional[float]:
    """(newer / older - 1) * 100; sonlu degilse None."""
    try:
        value = (newer / older - 1.0) * 100.0
    except (ZeroDivisionError, FloatingPointError):
        return None
    return float(value) if math.isfinite(value) else None


def _closes(data):
    """
    (kapanislar: numpy dizisi eskiden yeniye, son bar tarihi ya da None). Gecerli kapanis yoksa (bos dizi, None).
    DataFrame icin 'close' kolonu, Series icin kendisi; baska girdi ya da hata -> bos.
    """
    empty = (np.array([], dtype=float), None)
    try:
        if isinstance(data, pd.DataFrame):
            if "close" not in data.columns:
                return empty
            series = data["close"]
        elif isinstance(data, pd.Series):
            series = data
        else:
            return empty
        values = pd.to_numeric(series, errors="coerce").astype("float64")
        values = values[np.isfinite(values.to_numpy()) & (values.to_numpy() > 0.0)]
        if values.empty:
            return empty
        last_date = None
        if isinstance(values.index, pd.DatetimeIndex):
            values = values.sort_index(kind="stable")
            values = values[~values.index.duplicated(keep="last")]
            stamp = values.index[-1]
            if not pd.isna(stamp):
                if stamp.tzinfo is not None:
                    stamp = stamp.tz_convert(_MARKET_TZ)
                last_date = stamp.date()
        return values.to_numpy(dtype=float), last_date
    except Exception:
        return empty


def compute_stats(symbol: str, data) -> Stats:
    """
    Tek sembol icin olculer. `data`: 'close' kolonlu DataFrame ya da kapanis Series'i (DatetimeIndex'li; tz'li indeks New York
    gunune cevrilir). Eksik / bozuk / yetersiz veri olcuyu None yapar; ASLA istisna firlatmaz, girdiyi degistirmez.
      ret_N        : close[t] / close[t-N] - 1   (N = 21, 63, 252; en az N+1 bar)
      momentum     : close[t-21] / close[t-252] - 1   (en az 253 bar)
      sma200_dist  : close[t] / mean(son 200 kapanis) - 1   (en az 200 bar)
    """
    closes, last_date = _closes(data)
    count = len(closes)
    if count == 0:
        return Stats(symbol=str(symbol))
    last = float(closes[-1])

    def ret(days: int) -> Optional[float]:
        return _pct(last, float(closes[-1 - days])) if count > days else None

    momentum = None
    if count > DAYS_12M:
        momentum = _pct(float(closes[-1 - MOMENTUM_SKIP]), float(closes[-1 - DAYS_12M]))
    sma_dist = _pct(last, float(np.mean(closes[-SMA_PERIOD:]))) if count >= SMA_PERIOD else None
    return Stats(
        symbol=str(symbol), bars=count, last_date=last_date, ret_1m=ret(DAYS_1M), ret_3m=ret(DAYS_3M),
        ret_12m=ret(DAYS_12M), momentum=momentum, sma200_dist=sma_dist,
    )


def rank_among(symbol: str, values: Mapping[str, Optional[float]]) -> Optional[Rank]:
    """
    `symbol`un `values` (sembol -> olcu ya da None) icindeki sirasi: 1 + kesinlikle daha iyi (buyuk) deger sayisi (esitler ayni
    sirayi paylasir). Olcusu olmayan (None / NaN / sonsuz) semboller toplama girmez. Sembolun degeri yoksa ya da kullanilabilir
    deger 2'den azsa None.
    """
    usable = {name: round(float(v), _TIE_DIGITS) for name, v in values.items() if _finite(v)}
    if symbol not in usable or len(usable) < 2:
        return None
    mine = usable[symbol]
    return Rank(1 + sum(1 for v in usable.values() if v > mine), len(usable))


def compare(
    company: str,
    frames: Optional[Mapping[str, object]],
    peers: Sequence[str] = (),
    etfs: Sequence[str] = (),
) -> Comparison:
    """
    Sirket + rakipler + sektor ETF'leri icin karsilastirma. `frames`: sembol -> DataFrame / Series / None (olmayan sembol "veri
    yok"). Satirlar sirasi: sirket, rakipler (verilen sirayla), ETF'ler; tekrarlar ve sirketin kendisi atilir. Ortak son tarih
    (as_of) en yeni son bar tarihidir; ondan eski bari olan satir stale isaretlenir. Sira: sirketin 12 ve 3 aylik getirisi, YALNIZCA
    sirket + olcusu olan rakipler arasinda. Girdiler degistirilmez; asla istisna firlatmaz.
    """
    frames = frames or {}
    plan: list = []
    seen: set = set()
    for kind, names in ((KIND_COMPANY, [company]), (KIND_PEER, peers or ()), (KIND_ETF, etfs or ())):
        for name in names:
            name = str(name)
            if name and name not in seen:
                seen.add(name)
                plan.append((name, kind))

    stats = [compute_stats(name, frames.get(name)) for name, _ in plan]
    dates = [item.last_date for item in stats if item.last_date is not None]
    as_of = max(dates) if dates else None
    rows = tuple(
        Row(
            symbol=name, kind=kind, stats=item,
            stale=item.last_date is not None and as_of is not None and item.last_date < as_of,
        )
        for (name, kind), item in zip(plan, stats)
    )
    ranked = [row for row in rows if row.kind in (KIND_COMPANY, KIND_PEER)]
    company_name = str(company)
    return Comparison(
        company=company_name,
        as_of=as_of,
        rows=rows,
        rank_12m=rank_among(company_name, {row.symbol: row.stats.ret_12m for row in ranked}),
        rank_3m=rank_among(company_name, {row.symbol: row.stats.ret_3m for row in ranked}),
    )
