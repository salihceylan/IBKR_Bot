"""
Strateji Modülü
Piyasa verilerini analiz eder ve 'BUY', 'SELL', 'HOLD' sinyalleri üretir.
İstediğiniz indikatör veya özel kuralları bu dosyada düzenleyebilirsiniz.

Icerik (AGENTS.md Kural 5: yalnizca matematik + sinyal; emir/API yok):
- Saf indikatorler: sma, ema, rsi_wilder, atr, bollinger, supertrend
- Stratejiler: BaseStrategy (SMA+RSI, geriye uyumlu), TrendStrategy,
  MeanReversionStrategy, CombinedStrategy
- Fabrika: build_strategy(name)
- ADAY stratejiler (YALNIZCA BACKTEST; build_strategy'de KAYITLI DEGIL):
  SMATrendFilterStrategy, RSI2PullbackStrategy, MomentumRotation
- ON KAYITLI PORTFOY (build_strategy'de KAYITLI DEGIL; sembol basi strateji degildir). Backtest'i gecti ve
  canli bot varsayilani oldu: bot.py bunu ayri bir portfoy dongusuyle calistirir.
  regime_risk_on, Sleeve, build_portfolio, sleeve_owners, closes_panel
"""

import math
from dataclasses import dataclass
from enum import Enum
import numpy as np
import pandas as pd


class Signal(Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class BaseStrategy:
    """
    Örnek Hareketli Ortalama Kesişimi (SMA Crossover) & RSI Filtreli Strateji:
    - Hızlı Ortalama (Fast SMA, örn: 9 bar), Yavaş Ortalamayı (Slow SMA, örn: 21 bar)
      aşağıdan yukarı keserse ve RSI aşırı alım bölgesinde (>70) değilse: 'BUY' (Alış)
    - Hızlı Ortalama Yavaş Ortalamayı yukarıdan aşağı keserse: 'SELL' (Satış)
    """

    def __init__(self, fast_period: int = 9, slow_period: int = 21, rsi_period: int = 14):
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.rsi_period = rsi_period

    @staticmethod
    def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
        """Göreceli Güç Endeksi (RSI) hesaplar."""
        delta = series.diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()

        rs = gain / loss
        rsi = 100 - (100 / (1 + rs))
        return rsi

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        """
        Geçmiş bar verilerini inceleyerek sinyal üretir.
        df sütunları: 'close', 'high', 'low', 'open', 'volume'
        """
        if df.empty or len(df) < self.slow_period + 2:
            return Signal.HOLD

        closes = df["close"]

        # İndikatörleri hesapla
        fast_sma = closes.rolling(window=self.fast_period).mean()
        slow_sma = closes.rolling(window=self.slow_period).mean()
        rsi = self.calculate_rsi(closes, period=self.rsi_period)

        # Son 2 barın değerleri
        curr_fast = fast_sma.iloc[-1]
        prev_fast = fast_sma.iloc[-2]

        curr_slow = slow_sma.iloc[-1]
        prev_slow = slow_sma.iloc[-2]

        curr_rsi = rsi.iloc[-1]

        # Alt kesişim (Golden Cross) - Alış Sinyali
        # Hızlı ortalama, yavaş ortalamayı yukarı kesti mi?
        golden_cross = (prev_fast <= prev_slow) and (curr_fast > curr_slow)

        # Üst kesişim (Death Cross) - Satış Sinyali
        # Hızlı ortalama, yavaş ortalamayı aşağı kesti mi?
        death_cross = (prev_fast >= prev_slow) and (curr_fast < curr_slow)

        if not has_position:
            # Elimde hisse yoksa ve alım sinyali varsa + RSI aşırı şişmemişse
            if golden_cross and (curr_rsi < 70):
                return Signal.BUY
        else:
            # Elimde hisse varsa ve düşüş sinyali geldiyse veya aşırı karda/zararda satmak için
            if death_cross or (curr_rsi > 80):
                return Signal.SELL

        return Signal.HOLD


# =============================================================================
# Saf indikator fonksiyonlari (yan etkisiz; girdi uzunlugu = cikti uzunlugu)
# =============================================================================

# Strateji min_bars hesabinda en yavas indikatorun ustune eklenen isinma payi.
# Gerekce: (1) sinyal kosullari bir onceki bari da okur (+1),
# (2) adjust=False EMA/Wilder ortalamalari ilk gozlemle tohumlanir; tohumun etkisi
# ek barlarla soner, (3) SuperTrend final bantlari ilk gecerli bardan sonra oturur.
_WARMUP_BARS = 10


def sma(series: pd.Series, period: int) -> pd.Series:
    """
    Basit hareketli ortalama (rolling mean, min_periods=period).

    Ilk period-1 deger NaN. Pencerede herhangi bir NaN varsa sonuc NaN: eksik veriyle
    kisaltilmis bir ortalama sessizce hesaplanmaz.
    """
    return series.rolling(window=period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    """Ustel hareketli ortalama: alpha = 2 / (period + 1), adjust=False (y0 = x0)."""
    return series.ewm(span=period, adjust=False).mean()


def rsi_wilder(series: pd.Series, period: int = 14) -> pd.Series:
    """
    Wilder RSI: kazanc/kayiplarin Wilder ortalamasi (ewm alpha=1/period, adjust=False).

    - Ilk `period` deger NaN (isinma: en az period+1 kapanis gerekir).
    - Ortalama kayip 0 ve ortalama kazanc > 0 -> 100.0 (yalnizca yukselis).
    - Ortalama kayip 0 ve ortalama kazanc 0 (tamamen yatay seri) -> 50.0 (notr).
      Tercih gerekcesi: 0/0 tanimsizdir; NaN birakmak yatay piyasada sinyali
      sessizce bloklar, 100 ise yaniltici bicimde "asiri alim" der. Hareketsizlik
      momentum acisindan notrdur.
    """
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    alpha = 1.0 / period
    avg_gain = gain.ewm(alpha=alpha, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=alpha, adjust=False, min_periods=period).mean()

    rs = avg_gain / avg_loss.where(avg_loss != 0)  # kayip 0 ise NaN (asagida ele alinir)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    no_loss = avg_loss == 0
    rsi = rsi.mask(no_loss & (avg_gain > 0), 100.0)
    rsi = rsi.mask(no_loss & (avg_gain == 0), 50.0)
    return rsi


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Average True Range: True Range'in Wilder ortalamasi (ewm alpha=1/period, adjust=False).

    True Range = max(high - low, |high - onceki close|, |low - onceki close|).
    Ilk barda onceki kapanis yoktur -> TR = high - low. Ilk period-1 deger NaN (isinma).
    """
    prev_close = df["close"].shift(1)
    ranges = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    true_range = ranges.max(axis=1)  # skipna: ilk barda yalnizca high - low
    return true_range.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def bollinger(
    series: pd.Series, period: int = 20, num_std: float = 2.0
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Bollinger bantlari -> (alt, orta, ust). Orta = period SMA, std populasyon (ddof=0)."""
    rolling = series.rolling(window=period, min_periods=period)
    mid = rolling.mean()
    std = rolling.std(ddof=0)
    return mid - num_std * std, mid, mid + num_std * std


def supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    """
    SuperTrend (klasik final-band algoritmasi).

    Donus: df ile ayni index'e sahip DataFrame
      - 'supertrend': aktif cizgi (yukari trendde alt final bant, asagida ust final bant)
      - 'direction' : +1.0 yukari (yesil), -1.0 asagi (kirmizi); ATR isinmasinda NaN

    Adimlar:
      basic_upper/lower = hl2 +- multiplier * ATR
      final_upper: basic_upper onceki final_upper'dan kucukse VEYA onceki kapanis
                   onceki final_upper'in ustundeyse basic_upper, aksi halde onceki deger
                   (ust bant asagi trendde yalnizca asagi iner).
      final_lower: simetrik (alt bant yukari trendde yalnizca yukari cikar).
      Yon: onceki yon -1 iken close > final_upper -> +1; onceki yon +1 iken
           close < final_lower -> -1; aksi halde yon korunur.
      Ilk gecerli barda yon -1 kabul edilir (TradingView ta.supertrend baslangici).
    """
    hl2 = (df["high"] + df["low"]) / 2.0
    atr_values = atr(df, period)
    basic_upper = (hl2 + multiplier * atr_values).tolist()
    basic_lower = (hl2 - multiplier * atr_values).tolist()
    closes = df["close"].tolist()

    n = len(df)
    nan = float("nan")
    final_upper = [nan] * n
    final_lower = [nan] * n
    line = [nan] * n
    direction = [nan] * n

    for i in range(n):
        bu, bl = basic_upper[i], basic_lower[i]
        if math.isnan(bu) or math.isnan(bl):
            continue  # ATR isinmasi veya eksik veri: bu bar tanimsiz

        if i == 0 or math.isnan(final_upper[i - 1]):
            # Ilk gecerli bar (veya bosluk sonrasi yeniden baslangic)
            final_upper[i] = bu
            final_lower[i] = bl
            direction[i] = -1.0
        else:
            prev_close = closes[i - 1]
            prev_upper = final_upper[i - 1]
            prev_lower = final_lower[i - 1]

            if bu < prev_upper or prev_close > prev_upper:
                final_upper[i] = bu
            else:
                final_upper[i] = prev_upper

            if bl > prev_lower or prev_close < prev_lower:
                final_lower[i] = bl
            else:
                final_lower[i] = prev_lower

            if direction[i - 1] == -1.0:
                direction[i] = 1.0 if closes[i] > final_upper[i] else -1.0
            else:
                direction[i] = -1.0 if closes[i] < final_lower[i] else 1.0

        line[i] = final_lower[i] if direction[i] == 1.0 else final_upper[i]

    return pd.DataFrame({"supertrend": line, "direction": direction}, index=df.index)


def _has_nan(*values) -> bool:
    return any(pd.isna(v) for v in values)


# =============================================================================
# Strateji siniflari
# =============================================================================


class TrendStrategy:
    """
    Trend takibi: EMA hizalanmasi + SuperTrend.

    BUY  (pozisyon yok): close > ema_fast > ema_slow VE direction == +1 VE yeni trend
         baslangici: onceki barda direction == -1 VEYA onceki barda ema_fast < ema_slow.
         (Surekli yukselen piyasada her bar BUY uretmemek icin olay kosulu.)
    SELL (pozisyon var): direction == -1 VEYA close < ema_slow.
    Aksi HOLD. Bos df, len(df) < min_bars veya son barda NaN -> HOLD.

    min_bars = max(ema_fast, ema_slow, st_period) + _WARMUP_BARS (varsayilanla 60).
    Not: giris kosulu ayni barda hem olay (yon donusu / EMA kesisimi) hem durum
    (close > ema_fast > ema_slow) ister; ikisi ayni barda hizalanmazsa giris bir
    sonraki SuperTrend donusune kadar atlanir.
    """

    def __init__(
        self,
        ema_fast: int = 20,
        ema_slow: int = 50,
        st_period: int = 10,
        st_mult: float = 3.0,
    ):
        self.ema_fast = ema_fast
        self.ema_slow = ema_slow
        self.st_period = st_period
        self.st_mult = st_mult
        self.min_bars: int = int(max(ema_fast, ema_slow, st_period) + _WARMUP_BARS)

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        if df is None or df.empty or len(df) < self.min_bars:
            return Signal.HOLD

        close = df["close"]
        fast = ema(close, self.ema_fast)
        slow = ema(close, self.ema_slow)
        direction = supertrend(df, self.st_period, self.st_mult)["direction"]

        c, f, s, d = close.iloc[-1], fast.iloc[-1], slow.iloc[-1], direction.iloc[-1]
        if _has_nan(c, f, s, d):
            return Signal.HOLD

        if has_position:
            if d == -1 or c < s:
                return Signal.SELL
            return Signal.HOLD

        prev_f, prev_s, prev_d = fast.iloc[-2], slow.iloc[-2], direction.iloc[-2]
        if _has_nan(prev_f, prev_s, prev_d):
            return Signal.HOLD

        new_trend = d == 1 and (prev_d == -1 or prev_f < prev_s)
        if new_trend and c > f > s:
            return Signal.BUY
        return Signal.HOLD


class MeanReversionStrategy:
    """
    Ortalamaya donus: Bollinger alt bandi + Wilder RSI.

    BUY  (pozisyon yok): close < alt_bant VE rsi_wilder < rsi_buy.
    SELL (pozisyon var): close >= orta_bant.
    Aksi HOLD. Bos df, len(df) < min_bars veya son barda NaN -> HOLD.

    min_bars = max(bb_period, rsi_period + 1) + _WARMUP_BARS (varsayilanla 30).
    (RSI ilk degeri icin rsi_period + 1 kapanis gerekir; Bollinger icin bb_period.)
    """

    def __init__(
        self,
        bb_period: int = 20,
        bb_std: float = 2.0,
        rsi_period: int = 14,
        rsi_buy: float = 30.0,
    ):
        self.bb_period = bb_period
        self.bb_std = bb_std
        self.rsi_period = rsi_period
        self.rsi_buy = rsi_buy
        self.min_bars: int = int(max(bb_period, rsi_period + 1) + _WARMUP_BARS)

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        if df is None or df.empty or len(df) < self.min_bars:
            return Signal.HOLD

        close = df["close"]
        lower, mid, _upper = bollinger(close, self.bb_period, self.bb_std)
        rsi = rsi_wilder(close, self.rsi_period)

        c, lo, m, r = close.iloc[-1], lower.iloc[-1], mid.iloc[-1], rsi.iloc[-1]
        if _has_nan(c, lo, m, r):
            return Signal.HOLD

        if has_position:
            return Signal.SELL if c >= m else Signal.HOLD

        if c < lo and r < self.rsi_buy:
            return Signal.BUY
        return Signal.HOLD


class CombinedStrategy:
    """
    Iki stratejinin birlesimi (varsayilan: TrendStrategy + MeanReversionStrategy).

    - Pozisyon yokken: alt stratejilerden biri BUY derse BUY.
    - Pozisyon varken: alt stratejilerden HERHANGI biri SELL derse SELL.
    - Aksi HOLD. Bos df veya len(df) < min_bars -> HOLD.
      min_bars = alt stratejilerin min_bars'larinin en kucugu (her alt strateji
      kendi yetersiz-bar kontrolunu ayrica yapar; hazir olan engellenmez).

    BILINEN SINIRLAMA (known limitation): Pozisyonun hangi alt stratejiyle acildigi
    izlenmez (YAGNI). Pozisyon varken iki stratejiden birinin SELL'i pozisyonu kapatir.
    Pratik sonuc: MeanReversion'in alt bant altinda actigi pozisyonda fiyat genellikle
    ema_slow'un altindadir; TrendStrategy'nin cikis kurali (close < ema_slow veya
    direction == -1) bu yuzden bir sonraki dongude SELL uretip ortalamaya donus
    islemini hedefine (orta bant) ulasmadan kapatabilir.
    """

    def __init__(self, trend, mean_reversion):
        self.trend = trend
        self.mean_reversion = mean_reversion
        self.min_bars: int = int(
            min(getattr(trend, "min_bars", 0), getattr(mean_reversion, "min_bars", 0))
        )

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        if df is None or df.empty or len(df) < self.min_bars:
            return Signal.HOLD

        signals = (
            self.trend.generate_signal(df, has_position),
            self.mean_reversion.generate_signal(df, has_position),
        )
        if has_position:
            return Signal.SELL if Signal.SELL in signals else Signal.HOLD
        return Signal.BUY if Signal.BUY in signals else Signal.HOLD


def build_strategy(name: str):
    """Strateji fabrikasi: 'trend' | 'mean_reversion' | 'combined' | 'sma'. Bilinmeyen -> ValueError."""
    key = str(name).strip().lower()
    if key == "trend":
        return TrendStrategy()
    if key == "mean_reversion":
        return MeanReversionStrategy()
    if key == "combined":
        return CombinedStrategy(TrendStrategy(), MeanReversionStrategy())
    if key == "sma":
        return BaseStrategy()
    raise ValueError(
        f"Bilinmeyen strateji: {name!r}; gecerli: trend, mean_reversion, combined, sma"
    )


# =============================================================================
# ADAY (CANDIDATE) stratejiler -- YALNIZCA BACKTEST
# =============================================================================
# Bu siniflar build_strategy()'ye ve config.VALID_STRATEGIES'e bilerek KAYITLI DEGILDIR;
# canli bot bunlari secemez (tests/test_strategy.py bunu kilitler). Backtest'i gecenler
# daha sonra ayri ve acik bir kararla kaydedilecektir.
# Arastirma: research-strategies.md bolum 5 #1 (trend filtresi), #2 (12-1 momentum),
# #4 (52 hafta zirvesi; #2 icinde alternatif skor), #7 (RSI(2) geri cekilme).
# Ortak sozlesme: karar gunu = verilen verinin SON satiri; sonrasina bakilmaz, durum
# (state) tutulmaz. Ayni girdi her zaman ayni karari verir.


def _close_series(df, min_bars: int):
    """Gecerli 'close' serisi; None/bos df, 'close' kolonu yok veya len(df) < min_bars -> None."""
    if df is None or df.empty or len(df) < min_bars or "close" not in df.columns:
        return None
    return df["close"]


def _require_at_least_one(**params) -> None:
    for name, value in params.items():
        if value < 1:
            raise ValueError(f"{name} en az 1 olmali, verilen: {value!r}")


class SMATrendFilterStrategy:
    """
    ADAY (yalnizca backtest; canli botta secilemez). Tek sembol trend filtresi:
    Faber (2007) 10 aylik SMA kuralinin gunluk karsiligi / zaman serisi momentumu.

    BUY  (pozisyon yok): close > SMA(period).
    SELL (pozisyon var): close < SMA(period).
    Aksi HOLD; close == SMA sinyal degildir (kesin esitsizlikler).
    None/bos df, 'close' kolonu yok, len(df) < min_bars, son barda close veya SMA NaN -> HOLD.
    SMA penceresinde herhangi bir NaN SMA'yi NaN yapar (bkz. sma) -> HOLD.

    min_bars = period: SMA'nin ilk tanimli oldugu bar. Kural yalnizca son bari okur ve
    ustel tohum (EMA/Wilder) yoktur; bu yuzden _WARMUP_BARS eklenmez.

    Not: Faber kurali ay sonunda kontrol eder; her gunluk barda kontrol etmek daha fazla
    whipsaw (gereksiz al-sat) uretir. Kontrol sikligi backtest motorunun isidir.
    Bilinen zayifliklar (arastirma #1): V seklindeki toparlanmalarda gecikir, yatay
    piyasada whipsaw uretir; getiriden cok dusus (drawdown) azaltir.
    """

    def __init__(self, period: int = 200):
        _require_at_least_one(period=period)
        self.period = period
        self.min_bars: int = int(period)

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        close = _close_series(df, self.min_bars)
        if close is None:
            return Signal.HOLD

        c = close.iloc[-1]
        s = sma(close, self.period).iloc[-1]
        if _has_nan(c, s):
            return Signal.HOLD

        if has_position:
            return Signal.SELL if c < s else Signal.HOLD
        return Signal.BUY if c > s else Signal.HOLD


class RSI2PullbackStrategy:
    """
    ADAY (yalnizca backtest; canli botta secilemez). Connors & Alvarez RSI(2) geri
    cekilme stratejisi, yalnizca long kurallari (arastirma #7).

    BUY  (pozisyon yok): close > SMA(trend_period) VE RSI(rsi_period) < entry_threshold.
    SELL (pozisyon var): close > SMA(exit_sma).
    Aksi HOLD; esitlikler sinyal degildir (kesin esitsizlikler).
    None/bos df, 'close' kolonu yok veya len(df) < min_bars -> HOLD. NaN kontrolu dala
    gore yapilir: giris close, SMA(trend) ve RSI'nin, cikis close ve SMA(exit)'in son bar
    degerlerini ister; biri NaN ise HOLD. Boylece SMA200 penceresindeki eski bir NaN
    girisi durdurur ama acik pozisyonun cikisini bloklamaz.

    RSI secimi: modulun Wilder RSI'si (rsi_wilder; ewm alpha=1/period, adjust=False).
    Arastirma dokumani yumusatma turunu belirtmiyor; Connors'in RSI(2)'si Wilder'in
    standart RSI'sidir. Fark yalnizca tohumlamadadir (Wilder'in orijinali ilk period
    degisimin basit ortalamasiyla, rsi_wilder ilk degisimle baslar); tohumun agirligi
    (1 - 1/period)^n ile soner, RSI(2) icin 0.5^n -> SMA200 isinmasindan sonra etkisiz.

    min_bars = max(trend_period, exit_sma, rsi_period + 1) + _WARMUP_BARS
    (varsayilanla 210): en uzun bakis + RSI isinmasi. RSI'nin ilk degeri rsi_period + 1
    kapanis ister; _WARMUP_BARS ek bar adjust=False Wilder tohumunun sonmesi icindir.
    Varsayilanlarla karar barinda RSI(2) ~207 bardir calisiyordur.

    BILINEN SINIRLAMALAR: orijinal tasarimda stop yoktur; geri cekilme cokuse donerse
    pozisyon close > SMA(exit_sma) olana kadar tutulur (negatif carpiklik: cok sayida
    kucuk kazanc, seyrek buyuk kayip). Cikis trend filtresine bakmaz (SMA200 altinda da
    close > SMA5 ise SELL). Felaket stop'u, ayni gun cikis (PDT) korumasi ve maliyetler
    risk/backtest katmaninin isidir.
    """

    def __init__(
        self,
        trend_period: int = 200,
        rsi_period: int = 2,
        entry_threshold: float = 10.0,
        exit_sma: int = 5,
    ):
        _require_at_least_one(trend_period=trend_period, rsi_period=rsi_period, exit_sma=exit_sma)
        self.trend_period = trend_period
        self.rsi_period = rsi_period
        self.entry_threshold = entry_threshold
        self.exit_sma = exit_sma
        self.min_bars: int = int(max(trend_period, exit_sma, rsi_period + 1) + _WARMUP_BARS)

    def generate_signal(self, df: pd.DataFrame, has_position: bool) -> Signal:
        close = _close_series(df, self.min_bars)
        if close is None:
            return Signal.HOLD

        c = close.iloc[-1]
        if has_position:
            exit_level = sma(close, self.exit_sma).iloc[-1]
            if _has_nan(c, exit_level):
                return Signal.HOLD
            return Signal.SELL if c > exit_level else Signal.HOLD

        trend = sma(close, self.trend_period).iloc[-1]
        r = rsi_wilder(close, self.rsi_period).iloc[-1]
        if _has_nan(c, trend, r):
            return Signal.HOLD
        if c > trend and r < self.entry_threshold:
            return Signal.BUY
        return Signal.HOLD


class MomentumRotation:
    """
    ADAY (yalnizca backtest; canli botta secilemez). Kesitsel 12-1 momentum rotasyonu:
    yalnizca long, top-K + mutlak momentum (nakit) filtresi (arastirma #2).
    Kaynak: Jegadeesh & Titman (1993); Antonacci dual momentum (evren ici);
    score="high52": George & Hwang (2004) 52 hafta zirvesine yakinlik (arastirma #4).

    Sembol basina sinyal DEGIL, portfoy secicidir: select() tutulacak sembol kumesini
    dondurur. Yeniden dengeleme zamanlamasi ve agirliklandirma backtest motorunun isidir.

    select(closes, current_holdings=None) -> set[str]
      closes: DatetimeIndex, sembol basina bir kolon, karar gunu (SON SATIR) dahil veri.
      Son satirdan sonrasina bakilmaz. Pozisyonlar her kolonun kendi gecerli (NaN'siz)
      gecmisinde sayilir; t = son satir (karar gunu).
        score="momentum": close[t - skip] / close[t - lookback] - 1
        score="high52"  : close[t] / max(son 252 gecerli kapanis, t dahil)  (<= 1)
      absolute_filter=True: yalnizca lookback getirisi close[t] / close[t - lookback] - 1
        > 0 olanlar nitelikli. Bu, skip'siz tam 12 ay getirisidir (Antonacci mutlak
        momentumu; T-bill verisi olmadigi icin esik 0). Tam 0 nitelikli DEGIL.
      Skora gore azalan ilk top_k sembol; esit skorda sembol adina gore (artan) secilir.
      Nitelikli sembol top_k'dan azsa daha az sembol doner; kalan kisim nakittir.

    Defansif davranis:
      - None, bos DataFrame veya len(closes) < min_bars -> set()
      - Karar gunu (son satir) fiyati NaN olan sembol atlanir (eski fiyatla karar yok)
      - Gecerli gecmisi < min_bars olan sembol (yeni listelenen, tamamen NaN) atlanir;
        eksik gecmis bfill vb. ile UYDURULMAZ (bu gelecekten bilgi sizdirirdi)
      - Kullanilan pencerede pozitif olmayan/sonsuz fiyat -> sembol atlanir
      - Sirasiz index -> ValueError (son satir karar gunu olmaktan cikar);
        DataFrame olmayan girdi -> TypeError

    current_holdings: arayuz uyumu icin kabul edilir; secimi ETKILEMEZ (tampon/histerezis
    kurali yok, YAGNI) ve degistirilmez.

    min_bars = lookback + 1 (score="momentum"); score="high52" icin
    max(lookback + 1, 252), cunku 252 satirlik zirve penceresi de dolmali
    (varsayilanlarla ikisi de 253).

    BILINEN SINIRLAMALAR: momentum cokusleri (dusus sonrasi sert toparlanmalarda
    kaybedenler kazananlari gecer: 1932, 2009); ayda tek gun yeniden dengeleme "timing
    luck" tasir (motor farkli gun ofsetlerini denemeli); 15 sembollu, sonradan secilmis
    evren sonuclari yukari yanli yapar. Bos kume "nakit" demektir: motor verisi olmayan
    bir gunu (tum satir NaN) karar gunu olarak kullanmamalidir.
    """

    HIGH52_WINDOW = 252
    VALID_SCORES = ("momentum", "high52")

    def __init__(
        self,
        lookback: int = 252,
        skip: int = 21,
        top_k: int = 4,
        absolute_filter: bool = True,
        score: str = "momentum",
    ):
        score_key = str(score).strip().lower()
        if score_key not in self.VALID_SCORES:
            raise ValueError(f"Bilinmeyen skor: {score!r}; gecerli: {', '.join(self.VALID_SCORES)}")
        _require_at_least_one(lookback=lookback, top_k=top_k)
        if not 0 <= skip < lookback:
            raise ValueError(f"0 <= skip < lookback olmali, verilen: skip={skip!r}, lookback={lookback!r}")

        self.lookback = int(lookback)
        self.skip = int(skip)
        self.top_k = int(top_k)
        self.absolute_filter = bool(absolute_filter)
        self.score = score_key
        needed = self.lookback + 1
        if score_key == "high52":
            needed = max(needed, self.HIGH52_WINDOW)
        self.min_bars: int = int(needed)

    def select(self, closes: pd.DataFrame, current_holdings: set | None = None) -> set[str]:
        if closes is None:
            return set()
        if not isinstance(closes, pd.DataFrame):
            raise TypeError(f"closes bir pandas DataFrame olmali, verilen: {type(closes).__name__}")
        if closes.empty or len(closes) < self.min_bars:
            return set()
        if not closes.index.is_monotonic_increasing:
            raise ValueError("closes index'i artan sirali olmali (son satir = karar gunu)")

        ranked = []
        for symbol, column in closes.items():
            value = self._score(column)
            if value is not None:
                ranked.append((-value, str(symbol), symbol))
        ranked.sort()  # yuksek skor once; esitlikte sembol adi (deterministik)
        return {symbol for _, _, symbol in ranked[: self.top_k]}

    def _score(self, column: pd.Series):
        """Tek sembolun skoru; veri yetersiz/gecersiz veya filtreden kalirsa None."""
        values = pd.to_numeric(column, errors="coerce").replace([math.inf, -math.inf], math.nan)
        if pd.isna(values.iloc[-1]):
            return None  # karar gununde fiyat yok
        history = values.dropna().to_numpy(dtype=float)[-self.min_bars :]
        if len(history) < self.min_bars or (history <= 0.0).any():
            return None

        last = history[-1]
        base = history[-1 - self.lookback]
        if self.absolute_filter and not (last / base - 1.0 > 0.0):
            return None
        if self.score == "momentum":
            value = history[-1 - self.skip] / base - 1.0
        else:
            value = last / history[-self.HIGH52_WINDOW :].max()
        return float(value) if math.isfinite(value) else None


# =============================================================================
# ON KAYITLI COKLU STRATEJI PORTFOYU ("portfolio")
# =============================================================================
# Tasarim: docs/backtest/portfoy-tasarimi.md (herhangi bir sonuc gorulmeden once commit
# edildi; parametreler sonuca bakilarak DEGISTIRILMEZ). Bu bolum yalnizca saf hesap ve
# tanim icerir: rejim filtresi, kol (sleeve) tanimi, portfoy kurucu, sahiplik haritasi ve
# hisse kolunun karar paneli. Emir, boyutlandirma, felaket stop'u ve rebalans zamanlamasi
# backtest motorunun ve canli bot.py'nin isidir. Backtest'i gecti (docs/backtest/
# sonuclar-2026-10-26.md) ve config.VALID_STRATEGIES'e alindi; ama sembol basi bir strateji
# olmadigi icin build_strategy()'ye bilerek KAYITLI DEGILDIR (tests/test_strategy.py kilitler).

PORTFOLIO_ETF_SYMBOLS = ("SPY", "QQQ", "SMH")  # Kol A (spec); evrendeki diger her sembol Kol B
REGIME_SYMBOL = "SPY"  # rejim filtresinin okudugu sembol
SLEEVE_KINDS = ("signal", "rotation")


def regime_risk_on(spy_df, period: int = 200):
    """
    ADAY (yalnizca backtest; canli botta secilemez). Piyasa rejimi filtresi (spec: SPY'in
    son tamamlanmis gunluk kapanisi SMA(200)'un ustundeyse risk-on).

    True : son kapanis > SMA(period)  -> risk-on
    False: son kapanis <= SMA(period) -> risk-off (esitlik "ustunde" degildir)
    None : karar verilemez: None/bos girdi, 'close' kolonu yok, satir < period, son kapanis
           NaN/sonsuz veya SMA tanimsiz (pencerede eksik veri; bkz. sma).
           CAGIRAN None'i RISK-OFF sayar (fail closed): veri yokken yeni alim yapilmaz.

    spy_df: SPY gunluk barlari (DataFrame, 'close' kolonu) veya kapanis Series'i. Son satir
    karar gunudur ve TAMAMLANMIS bar olmalidir (tamamlanmamis bugunku bari atmak ve tarih
    hizalamasi cagiranin isidir). Sonrasina bakilmaz, durum tutulmaz.
    period < 1 -> ValueError. Donus Python bool veya None'dir (numpy bool degil).
    """
    _require_at_least_one(period=period)
    if isinstance(spy_df, pd.DataFrame):
        if "close" not in spy_df.columns:
            return None
        close = spy_df["close"]
    elif isinstance(spy_df, pd.Series):
        close = spy_df
    else:
        return None  # None veya desteklenmeyen tip
    if close.empty or len(close) < period:
        return None

    close = pd.to_numeric(close, errors="coerce")
    c = close.iloc[-1]
    s = sma(close, period).iloc[-1]
    if _has_nan(c, s) or not (math.isfinite(c) and math.isfinite(s)):
        return None
    return bool(c > s)


@dataclass(frozen=True)
class Sleeve:
    """
    ADAY (yalnizca backtest; canli botta secilemez). Portfoyun bir kolu (sleeve).

    name    : kol adi ("etf" veya "stocks")
    symbols : bu kolun SAHIP oldugu semboller (degismez tuple). Bir pozisyonun sahibi
              sembolden belirlenir; bir sembol yalnizca bir kolda olabilir (sleeve_owners).
    kind    : "signal"   -> sembol basina generate_signal(df, has_position): giris ve cikis
                            sinyali (Kol A)
              "rotation" -> portfoy secici select(closes, current_holdings): aylik rebalans
                            (Kol B)
    strategy: strateji ornegi (SMATrendFilterStrategy veya MomentumRotation)

    slots: kolun ayni anda tutabilecegi azami pozisyon. "signal" kolu: sembol sayisi (sembol
    basina en fazla bir pozisyon); "rotation" kolu: min(top_k, sembol sayisi). Portfoyun ortak
    azami pozisyonu kollarin slot toplamidir (spec: 3 + 4 = 7; 7 x %6.5 = %45.5 maruziyet).
    Bilinmeyen kind -> ValueError.
    """

    name: str
    symbols: tuple
    kind: str
    strategy: object
    max_slots: int | None = None

    def __post_init__(self):
        if self.kind not in SLEEVE_KINDS:
            raise ValueError(f"Bilinmeyen kol turu: {self.kind!r}; gecerli: {', '.join(SLEEVE_KINDS)}")
        object.__setattr__(self, "symbols", tuple(self.symbols))

    @property
    def slots(self) -> int:
        if self.kind == "rotation":
            try:
                top_k = int(getattr(self.strategy, "top_k", 0) or 0)
            except (TypeError, ValueError):
                top_k = 0
            return max(0, min(top_k, len(self.symbols)))
        if self.max_slots is not None:
            return max(0, min(int(self.max_slots), len(self.symbols)))
        return len(self.symbols)


def _normalize_symbols(symbols) -> list[str]:
    """Kirpar, buyuk harfe cevirir, bos ve tekrarlari atar (ilk gorulen sira korunur)."""
    if symbols is None:
        return []
    if isinstance(symbols, str):
        symbols = symbols.split(",")
    out: list[str] = []
    seen: set[str] = set()
    for item in symbols:
        if item is None:
            continue
        key = str(item).strip().upper()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def build_portfolio(
    symbols,
    *,
    sma_period: int = 200,
    top_k: int = 4,
    lookback: int = 252,
    skip: int = 21,
    etf_symbols=None,
    etf_max_slots: int | None = None,
) -> list:
    """
    ADAY (yalnizca backtest; canli botta secilemez). On kayitli iki kollu portfoyu kurar
    (docs/backtest/portfoy-tasarimi.md). Donus: [Kol A, Kol B] (Sleeve listesi).

    Kol A "etf"   : symbols icindeki SPY, QQQ, SMH (girdi sirasiyla), kind="signal",
                    SMATrendFilterStrategy(period=sma_period). Giris close > SMA, cikis
                    close < SMA (rejim kapisini motor uygular).
    Kol B "stocks": symbols icindeki DIGER her sembol (girdi sirasiyla), kind="rotation",
                    MomentumRotation(lookback, skip, top_k, absolute_filter=True,
                    score="momentum"). Rebalans zamanlamasi motorun isidir (spec: ayin ilk
                    islem gunu).

    Semboller kirpilir, buyuk harfe cevrilir, tekrarlar atilir: bir sembol ASLA iki kolda
    olmaz. Virgullu metin de kabul edilir; None -> bos evren. Iki kol her zaman doner (bos kol
    islem yapmaz). Gecersiz parametre -> ValueError (alt stratejilerin dogrulamasi).
    Rejim filtresi (regime_risk_on) iki kolun ortak giris kapisidir; motor uygular.
    """
    universe = _normalize_symbols(symbols)
    etf_set = set(_normalize_symbols(PORTFOLIO_ETF_SYMBOLS if etf_symbols is None else etf_symbols))
    etf = tuple(s for s in universe if s in etf_set)
    stocks = tuple(s for s in universe if s not in etf_set)
    return [
        Sleeve("etf", etf, "signal", SMATrendFilterStrategy(period=sma_period), max_slots=etf_max_slots),
        Sleeve(
            "stocks",
            stocks,
            "rotation",
            MomentumRotation(lookback=lookback, skip=skip, top_k=top_k, absolute_filter=True, score="momentum"),
        ),
    ]


def sleeve_owners(sleeves) -> dict[str, str]:
    """
    ADAY (yalnizca backtest). Sahiplik haritasi: sembol -> kol adi. Bir pozisyonun sahibi
    sembolden belirlenir. Ayni sembol iki kolda ise ValueError (sessizce ilk kol secilmez).
    """
    owners: dict[str, str] = {}
    for sleeve in sleeves or ():
        for sym in sleeve.symbols:
            if sym in owners:
                raise ValueError(f"{sym} iki kolda birden: {owners[sym]!r} ve {sleeve.name!r}")
            owners[sym] = sleeve.name
    return owners


def _panel_close(df):
    """
    Tek sembolun panel kapanis serisi: gun damgali (tz'siz) indeks, artan, tekrarsiz, yalnizca sonlu ve > 0
    degerler. Alpaca gunluk barlari 00:00 New York = 04:00/05:00 UTC damgalidir; UTC tarihi islem gunudur.
    Kullanilamayan girdi (None, bos, 'close' yok, tarih olmayan indeks) -> None.
    """
    if not isinstance(df, pd.DataFrame) or df.empty or "close" not in df.columns:
        return None
    try:
        index = pd.DatetimeIndex(df.index)
    except (TypeError, ValueError):
        return None
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    close = pd.to_numeric(df["close"], errors="coerce").astype("float64")
    close.index = index.normalize()
    values = close.to_numpy()
    close = close[np.isfinite(values) & (values > 0)]
    close = close[~close.index.duplicated(keep="last")].sort_index()
    return None if close.empty else close


def closes_panel(frames, max_gap: int = 5, min_coverage: float = 0.5) -> pd.DataFrame:
    """
    Canli portfoy modunun hisse kolu karar paneli (MomentumRotation.select girdisi): sembol basina bir kolon,
    gun damgali artan indeks, SON SATIR = son tamamlanmis bar. backtest.MarketData.decision_panel ile ayni anlam:
      - takvim: bir tarih yalnizca o tarihte "listelenmis" (ilk..son bari arasinda) sembollerin en az
        `min_coverage` kadarinda bar varsa tutulur; tek sembolde gorunen sahte tarihler (tatil/hafta sonu satiri,
        yarim gelen son gun) panele girmez;
      - bosluk: en fazla `max_gap` ardisik eksik gun bir onceki kapanisla koprulenir (yalnizca gecmis veri;
        eksik bar yuzunden elde tutulan sembol rotasyondan dusmesin). Sembolun ILK gercek barindan once ASLA
        doldurulmaz; `max_gap` gunden uzun eksiklik NaN kalir (karar gununde fiyati NaN sembol secilmez).
    `frames`: sembol -> OHLCV DataFrame ('close' kolonu). None/bos/kullanilamayan tablolar atlanir (sutun olmaz);
    hicbiri kullanilamazsa bos DataFrame. Girdiler degistirilmez. max_gap < 0 veya min_coverage disinda
    [0, 1] -> ValueError.
    """
    if max_gap < 0:
        raise ValueError(f"max_gap negatif olamaz, verilen: {max_gap!r}")
    if not 0.0 <= min_coverage <= 1.0:
        raise ValueError(f"min_coverage 0 ile 1 arasinda olmali, verilen: {min_coverage!r}")
    columns = {}
    for symbol, df in (frames or {}).items():
        close = _panel_close(df)
        if close is not None:
            columns[str(symbol)] = close
    if not columns:
        return pd.DataFrame()

    panel = pd.DataFrame(columns)  # sozluk sirasi korunur; indeks tarihlerin birlesimi (artan)
    have = panel.notna().sum(axis=1).to_numpy()
    listed = np.zeros(len(panel))
    for series in columns.values():
        listed += (panel.index >= series.index[0]) & (panel.index <= series.index[-1])
    keep = have >= min_coverage * np.maximum(listed, 1.0)
    return panel.loc[keep].ffill(limit=max_gap)


# =============================================================================
# PORTFOY v4 YARDIMCILARI (docs/backtest/portfoy-v4-kar-koruma.md; yalnizca backtest)
# =============================================================================
# Saf hesap: iz suren stop seviyesi ve bosalan hisse yuvasi icin aday secimi. Emir, zamanlama
# (karar t kapanisinda, dolum t+1 acilisinda) ve soguma sayaci backtest motorunun isidir.


def _finite_positive(value) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0.0


def trailing_stop_level(prev_level, highest_close, pct) -> float:
    """
    ADAY (yalnizca backtest). Iz suren stop seviyesi (kural T):
    max(prev_level, highest_close x (1 - pct / 100)). Seviye ASLA dusurulmez.

    prev_level   : mevcut seviye (ilk deger = felaket stop'u); None/NaN -> yalnizca aday kullanilir.
    highest_close: girisden bu yana en yuksek TAMAMLANMIS gunluk kapanis (cagiran t kapanisina kadar verir;
                   seviye t+1'den itibaren gecerlidir). None/NaN/sonsuz/<= 0 -> seviye degismez.
    pct          : iz yuzdesi, 0 < pct < 100; gecersizse seviye degismez.
    Donus Python float'tir; prev_level ve aday ikisi de yoksa NaN.
    """
    prev = float(prev_level) if _finite_positive(prev_level) else math.nan
    try:
        p = float(pct)
    except (TypeError, ValueError):
        return prev
    if not (math.isfinite(p) and 0.0 < p < 100.0) or isinstance(pct, bool):
        return prev
    if not _finite_positive(highest_close):
        return prev
    candidate = float(highest_close) * (1.0 - p / 100.0)
    if math.isnan(prev):
        return candidate
    return max(prev, candidate)


def rank_refill_candidates(closes, held, cooldown, *, lookback: int = 252, skip: int = 21,
                           trend_sma: int = 50) -> list:
    """
    ADAY (yalnizca backtest). Bosalan hisse yuvasi icin uygun adaylar, 12-1 momentum sirasina gore (kural R):
      - o gunku 12-1 siralamasinda (MomentumRotation skoru: close[t-skip] / close[t-lookback] - 1),
      - mutlak filtre: close[t] / close[t-lookback] - 1 > 0,
      - trend: son kapanis > SMA(trend_sma) (sembolun kendi gecerli gecmisi uzerinde),
      - elde tutulmayan (held) ve sogumada olmayan (cooldown).
    closes: karar gunu (SON SATIR) dahil kapanis paneli; sonrasina bakilmaz. Esit skorda sembol adi (artan).
    Bos/None/kisa panel -> []. Karar gununde fiyati olmayan sembol atlanir.
    """
    if not isinstance(closes, pd.DataFrame) or closes.empty:
        return []
    rot = MomentumRotation(lookback=lookback, skip=skip, top_k=max(1, closes.shape[1]), absolute_filter=True)
    _require_at_least_one(trend_sma=trend_sma)
    if len(closes) < rot.min_bars:
        return []
    excluded = {str(s) for s in (held or ())} | {str(s) for s in (cooldown or ())}
    ranked = []
    for symbol, column in closes.items():
        if str(symbol) in excluded:
            continue
        score = rot._score(column)
        if score is None:  # siralamada degil veya mutlak filtreden kaldi
            continue
        history = pd.to_numeric(column, errors="coerce").replace([math.inf, -math.inf], math.nan).dropna()
        if len(history) < trend_sma:
            continue
        level = float(history.iloc[-trend_sma:].mean())
        last = float(history.iloc[-1])
        if not (math.isfinite(level) and last > level):
            continue
        ranked.append((-score, str(symbol), symbol))
    ranked.sort()
    return [symbol for _, _, symbol in ranked]


def select_refill_candidate(closes, held, cooldown, *, lookback: int = 252, skip: int = 21, trend_sma: int = 50):
    """ADAY (yalnizca backtest). rank_refill_candidates'in ilk (en yuksek sirali) uygun sembolu; yoksa None."""
    ranked = rank_refill_candidates(closes, held, cooldown, lookback=lookback, skip=skip, trend_sma=trend_sma)
    return ranked[0] if ranked else None


# =============================================================================
# PORTFOY v5 YARDIMCILARI (docs/backtest/portfoy-v5-risk-ve-cesitlendirme.md)
# =============================================================================
# Saf matematik: sektor tavanli + trend filtreli + risk-ayarli hisse secimi,
# ters-volatilite agirliklandirma, piyasa genisligi ve coklu varlik ETF secimi.

MULTI_ASSET_ETF_SYMBOLS = ("SPY", "QQQ", "SMH", "GLD", "IEF", "EFA", "DBC")
DEFENSIVE_ETF_SYMBOLS = ("GLD", "IEF", "DBC")


def _clean_close_history(column: pd.Series) -> tuple[float | None, np.ndarray]:
    """Karar gunu (son satir) fiyati gecerliyse (son_fiyat, gecerli_pozitif_gecmis), yoksa (None, bos)."""
    values = pd.to_numeric(column, errors="coerce").replace([math.inf, -math.inf], math.nan)
    if values.empty or pd.isna(values.iloc[-1]):
        return None, np.empty(0, dtype=float)
    last = float(values.iloc[-1])
    if not (math.isfinite(last) and last > 0.0):
        return None, np.empty(0, dtype=float)
    hist = values.dropna().to_numpy(dtype=float)
    return last, hist


def select_v5_stocks(
    closes,
    *,
    top_k: int = 10,
    lookback: int = 252,
    skip: int = 21,
    absolute_filter: bool = True,
    score: str = "momentum",
    vol_window: int = 63,
    max_per_sector: int | None = None,
    sector_of=None,
    entry_trend_sma: int | None = None,
    excluded=None,
) -> list[str]:
    """
    Portfoy v5 hisse secici (saf, deterministik, sifir gelecek sizintisi).
    - score="momentum": 12-1 momentum; score="risk_adjusted": 12-1 / yilliklandirilmis vol(vol_window).
    - entry_trend_sma: verilisse close[t] > SMA(entry_trend_sma) sarti aranir.
    - excluded: sogumada/engelli semboller atlanir.
    - max_per_sector + sector_of: her GICS sektorunden en fazla max_per_sector hisse secilir.
    Donus: skora gore azalan sirali secilen sembol listesi (en fazla top_k).
    """
    if not isinstance(closes, pd.DataFrame) or closes.empty:
        return []
    score_key = str(score).strip().lower()
    if score_key not in ("momentum", "risk_adjusted"):
        raise ValueError(f"Gecersiz v5 skor: {score!r}")
    _require_at_least_one(lookback=lookback, top_k=top_k)
    if not 0 <= skip < lookback:
        raise ValueError(f"0 <= skip < lookback olmali: skip={skip!r}, lookback={lookback!r}")
    min_needed = lookback + 1
    if entry_trend_sma is not None:
        _require_at_least_one(entry_trend_sma=entry_trend_sma)
        min_needed = max(min_needed, int(entry_trend_sma))
    if score_key == "risk_adjusted":
        _require_at_least_one(vol_window=vol_window)
        min_needed = max(min_needed, int(vol_window) + 1)
    if len(closes) < min_needed:
        return []
    if not closes.index.is_monotonic_increasing:
        raise ValueError("closes index'i artan sirali olmali (son satir = karar gunu)")

    excluded_set = {str(s).strip().upper() for s in (excluded or ())}
    ranked: list[tuple[float, str, str]] = []
    for symbol, column in closes.items():
        sym = str(symbol).strip().upper()
        if sym in excluded_set:
            continue
        last, hist = _clean_close_history(column)
        if last is None or len(hist) < min_needed:
            continue
        window = hist[-min_needed:]
        if (window <= 0.0).any():
            continue
        base = hist[-1 - lookback]
        if absolute_filter and not (last / base - 1.0 > 0.0):
            continue
        if entry_trend_sma is not None:
            sma_val = float(hist[-int(entry_trend_sma) :].mean())
            if not (math.isfinite(sma_val) and last > sma_val):
                continue
        raw_mom = hist[-1 - skip] / base - 1.0
        if score_key == "risk_adjusted":
            seg = hist[-(int(vol_window) + 1) :]
            rets = np.diff(seg) / seg[:-1]
            vol = float(np.std(rets, ddof=1) * math.sqrt(252.0))
            if not (math.isfinite(vol) and vol > 1e-8):
                continue
            val = raw_mom / vol
        else:
            val = raw_mom
        if math.isfinite(val):
            ranked.append((-float(val), sym, str(symbol)))

    ranked.sort()
    if max_per_sector is None or sector_of is None:
        return [symbol for _, _, symbol in ranked[: int(top_k)]]

    cap = int(max_per_sector)
    if cap < 1:
        raise ValueError(f"max_per_sector >= 1 olmali: {max_per_sector!r}")
    picked: list[str] = []
    counts: dict[str, int] = {}
    for _, sym, symbol in ranked:
        sec = sector_of(sym) if callable(sector_of) else sector_of.get(sym)
        if sec is not None:
            if counts.get(sec, 0) >= cap:
                continue
            counts[sec] = counts.get(sec, 0) + 1
        picked.append(symbol)
        if len(picked) >= int(top_k):
            break
    return picked


def inverse_vol_weights(
    closes,
    symbols,
    *,
    slot_pct: float = 7.6,
    vol_window: int = 20,
    min_pct: float = 3.0,
    max_pct: float = 10.0,
) -> dict[str, float]:
    """
    Secilen sembollere ters-volatilite (1 / std(vol_window)) yuzde agirlik dagitir.
    Toplam hedef agirlik = len(symbols) * slot_pct (eksik yuvalar nakitte kalir).
    Her sembol [min_pct, max_pct] araliginda kirpilir (su doldurma / water-filling).
    """
    syms = [str(s) for s in (symbols or ())]
    if not syms:
        return {}
    n = len(syms)
    target_total = n * float(slot_pct)
    lo = min(float(min_pct), float(slot_pct))
    hi = max(float(max_pct), float(slot_pct))
    vols: dict[str, float] = {}
    if isinstance(closes, pd.DataFrame) and not closes.empty:
        col_map = {str(c).strip().upper(): c for c in closes.columns}
        for s in syms:
            col_name = s if s in closes.columns else col_map.get(s.strip().upper())
            if col_name is None:
                continue
            last, hist = _clean_close_history(closes[col_name])
            if last is None or len(hist) < int(vol_window) + 1:
                continue
            seg = hist[-(int(vol_window) + 1) :]
            if (seg <= 0.0).any():
                continue
            rets = np.diff(seg) / seg[:-1]
            v = float(np.std(rets, ddof=1))
            if math.isfinite(v) and v > 1e-8:
                vols[s] = v
    if not vols:
        return {s: float(slot_pct) for s in syms}
    med_vol = float(np.median(list(vols.values())))
    inv = {s: 1.0 / vols.get(s, med_vol) for s in syms}

    # Water-filling: [lo, hi] sinirlari icinde target_total'i koru (her iterasyonda en cok tasan siniri sabitle)
    fixed: dict[str, float] = {}
    free = list(syms)
    rem_total = max(n * lo, min(n * hi, target_total))
    for _ in range(n + 2):
        if not free:
            break
        inv_sum = sum(inv[s] for s in free)
        if inv_sum <= 0:
            eq = rem_total / len(free)
            for s in free:
                fixed[s] = max(lo, min(hi, eq))
            free = []
            break
        raw = {s: rem_total * inv[s] / inv_sum for s in free}
        over = [(raw[s] - hi, s) for s in free if raw[s] > hi + 1e-9]
        under = [(lo - raw[s], s) for s in free if raw[s] < lo - 1e-9]
        if not over and not under:
            fixed.update(raw)
            free = []
            break
        if over and (not under or max(over)[0] >= max(under)[0]):
            _, s_fix = max(over)
            fixed[s_fix] = hi
            rem_total -= hi
        else:
            _, s_fix = max(under)
            fixed[s_fix] = lo
            rem_total -= lo
        free = [s for s in free if s != s_fix]
    for s in free:
        fixed[s] = max(lo, min(hi, rem_total / len(free)))
    return fixed


def market_breadth_above_sma(closes, period: int = 50) -> float | None:
    """
    Evrendeki hisselerden karar gunu kapanisi SMA(period) ustunde olanlarin yuzdesi (0..100).
    Hic gecerli hisse yoksa None.
    """
    if not isinstance(closes, pd.DataFrame) or closes.empty or len(closes) < int(period):
        return None
    _require_at_least_one(period=period)
    valid = 0
    above = 0
    p = int(period)
    for _, column in closes.items():
        last, hist = _clean_close_history(column)
        if last is None or len(hist) < p:
            continue
        seg = hist[-p:]
        if (seg <= 0.0).any():
            continue
        sma_val = float(seg.mean())
        if math.isfinite(sma_val):
            valid += 1
            if last > sma_val:
                above += 1
    if valid == 0:
        return None
    return 100.0 * above / valid


def select_multi_asset_etfs(
    closes,
    *,
    top_k: int = 3,
    sma_period: int = 200,
    lookback: int = 252,
    skip: int = 21,
    risk_on: bool = True,
    defensive_symbols=DEFENSIVE_ETF_SYMBOLS,
    excluded=None,
) -> list[str]:
    """
    Coklu varlik ETF kolu secici (kural M):
    - close[t] > SMA(sma_period) ve 12 ay getiri > 0 sarti;
    - risk_on=False ise yalnizca defensive_symbols (GLD, IEF, DBC) aday olabilir;
    - 12-1 momentumuna gore en yuksek ilk top_k ETF doner.
    """
    if not isinstance(closes, pd.DataFrame) or closes.empty:
        return []
    min_needed = max(int(sma_period), int(lookback) + 1)
    if len(closes) < min_needed:
        return []
    defensive = {str(s).strip().upper() for s in (defensive_symbols or ())}
    excluded_set = {str(s).strip().upper() for s in (excluded or ())}
    ranked: list[tuple[float, str, str]] = []
    for symbol, column in closes.items():
        sym = str(symbol).strip().upper()
        if sym in excluded_set:
            continue
        if not risk_on and sym not in defensive:
            continue
        last, hist = _clean_close_history(column)
        if last is None or len(hist) < min_needed:
            continue
        if (hist[-min_needed:] <= 0.0).any():
            continue
        sma_val = float(hist[-int(sma_period) :].mean())
        base = hist[-1 - int(lookback)]
        if not (math.isfinite(sma_val) and last > sma_val and (last / base - 1.0 > 0.0)):
            continue
        score = float(hist[-1 - int(skip)] / base - 1.0)
        if math.isfinite(score):
            ranked.append((-score, sym, str(symbol)))
    ranked.sort()
    return [symbol for _, _, symbol in ranked[: int(top_k)]]
