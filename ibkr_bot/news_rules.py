"""
Haber kurallari (SAF MANTIK): siddet sozlugu, sirket adi eslesmesi, ilgi kurali, uyari adaylari.

Bu modul ag, dosya veya broker erisimi icermez; ticaret akisina HICBIR etkisi yoktur (yalnizca bilgilendirme ve
ileride on kayitli bir test icin nokta-zamanli veri). Dosya yazimi news_log.py'de, Telegram bicimlendirmesi
notifier.py'de, haber cekme alpaca_client.py'de yapilir (AGENTS Kural 5).

Sozluk DONDURULMUSTUR (NEWS_LEXICON_VERSION = 1): desenler, etiketler, seviyeler, olumsuzlama ve ozet kurallari
degisirse surum artirilir ve lexicon_fingerprint() degeri testte guncellenir. Boylece gecmis kayitlar hangi
kurallarla siniflandirildigini gosterebilir.

Siniflandirma kurallari:
  * Baslik BIRINCILdir. Ozet yalnizca ONEMLI kategori ekleyebilir; KRITIK asla ozetten gelmez (yanlis alarmi azaltir).
  * Baslik bir kategoriyi olumsuzluyorsa ("avoids bankruptcy", "no lawsuit") ozet o kategoriyi geri getiremez.
  * Eslesmeler kelime sinirli ve buyuk/kucuk harf duyarsizdir (SEC/DOJ kisaltmalari istisna: buyuk harf).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Iterable, NamedTuple, Optional

# --------------------------------------------------------------------------------------------------
# Surum ve seviyeler
# --------------------------------------------------------------------------------------------------

NEWS_LEXICON_VERSION = 1

LEVEL_KRITIK = "KRITIK"
LEVEL_ONEMLI = "ONEMLI"
LEVEL_RANK = MappingProxyType({LEVEL_ONEMLI: 1, LEVEL_KRITIK: 2})

# Ozet metninden okunacak en fazla karakter (uzun metinde gurultuyu ve regex maliyetini sinirlar)
_SUMMARY_MAX_CHARS = 1000
# Olumsuzlama kelimesi eslesmeden onceki en fazla bu kadar kelime icinde aranir (ayni cumlecikte)
_NEG_WINDOW_WORDS = 3
# Bir makale en fazla bu kadar sembole etiketliyse baslikta ad aranmaz (konu buyuk olasilikla o sirkettir)
MAX_TAGS_WITHOUT_NAME = 2

_NEGATION_SRC = (
    r"\b(?:no|not|never|without|nothing|avoids?|avoided|averts?|averted|(?:rules?|ruled)\s+out|\w+n't)\b"
)


@dataclass(frozen=True)
class Category:
    """Bir siddet kategorisi: ASCII anahtar, Turkce (ASCII) etiket, seviye, kisa amac ve regex desenleri."""

    key: str
    label: str
    level: str
    intent: str
    patterns: tuple[str, ...]


# --------------------------------------------------------------------------------------------------
# Desen parcalari (yalnizca bu dosyada kullanilir; birlesmis son desenler LEXICON'dadir ve donduruldur)
# --------------------------------------------------------------------------------------------------

_CEO = r"(?:CEO|chief\s+executive(?:\s+officer)?)"
_LEAVE = r"(?:resign(?:s|ed|ing)?|step(?:s|ped|ping)?\s+down)"
_GUIDE_VERB = (
    r"(?:cuts?|cutting|lowers?|lowered|lowering|slash(?:es|ed|ing)|trims?|trimmed|reduc(?:es|ed|ing)|"
    r"withdraws?|withdrew|withdrawn|withdrawing|suspends?|suspended|suspending|pulls?|pulled|scraps?|scrapped)"
)
_GUIDE_MOD = (
    r"(?:(?:its|the|full-year|full\s+year|annual|FY\d{2,4}|FY|\d{4}|quarterly|Q[1-4]|sales|revenue|profit|"
    r"earnings|EPS|growth|financial|and|view)\s+)"
)
_DIV_VERB = (
    r"(?:cuts?|cutting|slash(?:es|ed|ing)|suspends?|suspended|suspending|eliminat(?:es|ed|ing)|scraps?|"
    r"scrapped|omits?|omitted|halts?|halted|axes?|axed)"
)
_RATING = (
    r"(?:strong\s+buy|buy|sell|hold|neutral|outperform|underperform|overweight|underweight|equal[- ]weight|"
    r"market[- ]perform|sector[- ]perform|market[- ]weight|peer[- ]perform|in[- ]line|top\s+pick)"
)
# Not degisikligi yapan analist/kurum adlari ("Citi upgrades Intel"); yalnizca "upgrades" icin kullanilir
_BROKERS = (
    r"analysts?|Morgan\s+Stanley|Goldman(?:\s+Sachs)?|JPMorgan|J\.?P\.?\s?Morgan|Citi(?:group)?|BofA|"
    r"Bank\s+of\s+America|UBS|Barclays|Wells\s+Fargo|Jefferies|Bernstein|Mizuho|Piper\s+Sandler|Wedbush|"
    r"Evercore(?:\s+ISI)?|Raymond\s+James|KeyBanc|Cantor(?:\s+Fitzgerald)?|Needham|Oppenheimer|Loop\s+Capital|"
    r"Stifel|Truist|BMO|RBC|TD\s+Cowen|Cowen|Baird|D\.?A\.?\s+Davidson|Rosenblatt|Melius|Susquehanna|"
    r"Deutsche\s+Bank|HSBC|Daiwa|Nomura|Macquarie|Redburn|Guggenheim|Benchmark|Argus|Morningstar|CFRA|Zacks|"
    r"Moody'?s|S&P|Fitch"
)
_PT_VERB = (
    r"(?:cuts?|cutting|lowers?|lowered|raises?|raised|raising|boosts?|boosted|hikes?|hiked|slash(?:es|ed)|"
    r"trims?|trimmed|lifts?|lifted|increases?|increased|reduces?|reduced)"
)

# --------------------------------------------------------------------------------------------------
# DONDURULMUS SOZLUK (v1). Once KRITIK, sonra ONEMLI; her kategori icin desenlerin amaci kisaca yazilidir.
# --------------------------------------------------------------------------------------------------

LEXICON: tuple[Category, ...] = (
    # ---------------------------------- KRITIK ----------------------------------
    Category(
        key="iflas",
        label="iflas",
        level=LEVEL_KRITIK,
        intent="iflas, iflas koruma basvurusu (Chapter 7/11/15) veya odeme acizligi",
        patterns=(
            # iflas kelimesi (bankrupt, bankruptcy, bankruptcies)
            r"\bbankrupt(?:cy|cies)?\b",
            # ABD iflas koruma bolumleri; "Chapter 110" gibi sayilari eslestirmez
            r"\bchapter\s+(?:7|11|15)\b",
            # odeme acizligi
            r"\binsolven(?:cy|t)\b",
        ),
    ),
    Category(
        key="islem_durdurma",
        label="islem durdurma",
        level=LEVEL_KRITIK,
        intent="hissede islem durdurma (trading halt/suspension); uretimi durdurma gibi anlamlari eslestirmez",
        patterns=(
            # "trading halt", "trading halted", "trading suspended", "trading suspension"
            r"\btrading\s+(?:halts?|halted|suspension|suspended)\b",
            # "halts trading", "suspends all trading"
            r"\b(?:halts?|halted|suspends?|suspended)\s+(?:all\s+)?trading\b",
            # "shares halted", "stock was halted"
            r"\b(?:stock|shares)\s+(?:were\s+|was\s+|are\s+|is\s+)?halted\b",
        ),
    ),
    Category(
        key="sec_doj_suclama",
        label="SEC/DOJ suclamasi",
        level=LEVEL_KRITIK,
        intent="SEC/DOJ suclamasi, iddianame veya dolandiricilik suclamasi",
        patterns=(
            # SEC'in suclamasi/davasi; SEC buyuk harfle yazilir ("sec" saniye anlamina gelebilir)
            r"(?-i:\bSEC)\s+(?:charges|charged|sues|sued|accuses|accused|alleges)\b",
            # DOJ'un suclamasi/iddianamesi
            r"(?-i:\bDOJ)\s+(?:charges|charged|indicts|indicted|sues|sued|accuses)\b",
            # Adalet Bakanligi'nin suclamasi
            r"\bJustice\s+Department\s+(?:charges|indicts|sues|accuses)\b",
            # iddianame (indicts, indicted, indictment)
            r"\bindict(?:s|ed|ment|ments)\b",
            # "fraud charges" (dolandiricilik suclamalari)
            r"\bfraud\s+charges\b",
            # "charged with (wire/securities) fraud"
            r"\bcharged\s+with\s+(?:[\w-]+\s+){0,2}fraud\b",
            # muhasebe/menkul kiymet dolandiriciligi; "fraud detection" gibi urun haberlerini eslestirmez
            r"\b(?:accounting|securities)\s+fraud\b",
        ),
    ),
    Category(
        key="ceo_ayrilik",
        label="CEO ayriligi",
        level=LEVEL_KRITIK,
        intent="CEO istifasi, ayrilisi, gorevden alinmasi; 'fired up' / 'steps up' deyimlerini eslestirmez",
        patterns=(
            # "CEO (Ad Soyad) resigns/steps down/departs/ousted/fired"; "fired up" deyimi haric
            r"\b" + _CEO + r"\s+(?:[\w.'-]+\s+){0,3}?(?:" + _LEAVE + r"|departs|departure|ousted|fired(?!\s+up\b))\b",
            # bitisik: "CEO exit/departure/resignation/ouster/firing" ("CEO exits")
            r"\b" + _CEO + r"(?:'s)?\s+(?:abrupt\s+|sudden\s+|surprise\s+|unexpected\s+)?"
            r"(?:exits?|departure|resignation|ouster|firing)\b",
            # ters sira: "steps down as CEO", "to resign as chief executive"
            r"\b(?:" + _LEAVE + r"|departs)\s+as\s+(?:[\w.'-]+\s+){0,2}?" + _CEO + r"\b",
            # "ousts CEO", "fires the CEO"; "fires back at CEO" ve "CEO's" sahiplik bicimini eslestirmez
            r"\b(?:ousts?|ousted|fires?|fired|removes?|removed|sacks?|sacked)\s+"
            r"(?:(?:its|the|their|longtime|embattled|veteran|top)\s+)?(?:[\w.'-]+\s+)?" + _CEO + r"\b(?!'s)",
        ),
    ),
    Category(
        key="tahmin_dusurme",
        label="tahmin dusurme / geri cekme",
        level=LEVEL_KRITIK,
        intent="sirketin kendi beklentisini (guidance/outlook) dusurmesi, geri cekmesi veya kar uyarisi",
        patterns=(
            # "cuts/lowers/withdraws/suspends (full-year) guidance|outlook"
            r"\b" + _GUIDE_VERB + r"\s+" + _GUIDE_MOD + r"{0,4}(?:guidance|outlook)\b",
            # isim bicimi: "guidance cut", "guidance withdrawal"
            r"\bguidance\s+(?:cut|cuts|reduction|withdrawal|suspension|withdrawn|suspended|lowered|reduced)\b",
            # "profit warning", "earnings warning"
            r"\b(?:profit|earnings|revenue|sales)\s+warning\b",
        ),
    ),
    Category(
        key="mali_tablo_duzeltme",
        label="mali tablo duzeltme",
        level=LEVEL_KRITIK,
        intent="mali tablolarin yeniden duzenlenmesi (restatement) veya onceki tablolara guvenilmemesi (non-reliance)",
        patterns=(
            # "restatement"
            r"\brestatements?\b",
            # "restates (2024 and 2025) financial results"; "restates commitment" gibi kullanimlari eslestirmez
            r"\brestate[sd]?\s+(?:[\w$%.,'-]+\s+){0,4}?(?:financials?|financial\s+statements?|results|earnings|"
            r"revenues?|accounts)\b",
            # 8-K Item 4.02 dili: "non-reliance on previously issued financial statements"
            r"\bnon-?reliance\b",
        ),
    ),
    Category(
        key="temettu_kesintisi",
        label="temettu kesintisi",
        level=LEVEL_KRITIK,
        intent="temettunun kesilmesi, askiya alinmasi veya kaldirilmasi",
        patterns=(
            # "cuts/suspends/eliminates (its quarterly) dividend"
            r"\b" + _DIV_VERB + r"\s+(?:(?:its|the|their|quarterly|annual|special|common|stock|cash|a)\s+){0,3}dividends?\b",
            # isim bicimi: "dividend cut", "dividend suspension"
            r"\bdividend\s+(?:cut|cuts|suspension|suspended|elimination|eliminated|omission|slashed)\b",
        ),
    ),
    Category(
        key="siber_saldiri",
        label="siber saldiri",
        level=LEVEL_KRITIK,
        intent="siber saldiri, veri ihlali veya fidye yazilimi; 'cybersecurity platform' / 'Cyber Monday' haric",
        patterns=(
            # veri ihlali
            r"\bdata\s+breach(?:es)?\b",
            # siber saldiri (cyberattack, cyber attack, cyber-attack)
            r"\bcyber[\s-]?attacks?\b",
            # fidye yazilimi
            r"\bransomware\b",
            # guvenlik olayi/ihlali
            r"\b(?:cyber[\s-]?security|security)\s+(?:incident|breach(?:es)?)\b",
        ),
    ),
    # ---------------------------------- ONEMLI ----------------------------------
    Category(
        key="bilanco",
        label="bilanco",
        level=LEVEL_ONEMLI,
        intent="bilanco/kazanc haberi: earnings, ceyreklik sonuc, beklentiyi asma/kacirma, EPS",
        patterns=(
            # "earnings" (kelime sinirli; "learnings" eslesmez)
            r"\bearnings\b",
            # "quarterly results/earnings/profit/revenue/report"
            r"\bquarterly\s+(?:results|earnings|profits?|revenues?|report)\b",
            # "beats/misses/tops (Q3) estimates|expectations|revenue"; "Beats" kulaklik markasini eslestirmez
            r"\b(?:beats?|misses|missed|tops|topped)\s+(?:[\w$%.,'-]+\s+){0,2}?"
            r"(?:estimates?|expectations?|forecasts?|consensus|views?|profit|earnings|revenues?|sales|EPS|targets?)\b",
            # isim bicimi: "earnings beat", "revenue miss"
            r"\b(?:earnings|revenue|sales|EPS|profit)\s+(?:beat|miss)\b",
            # "beat and raise"
            r"\bbeat\s+and\s+raise\b",
            # "Q1..Q4 (FY26) results/earnings/revenue/EPS"
            r"\bQ[1-4](?:\s+(?:FY)?\d{2,4})?\s+(?:results|earnings|report|revenues?|profits?|sales|EPS|numbers)\b",
            # "first/second/third/fourth-quarter results"
            r"\b(?:first|second|third|fourth|1st|2nd|3rd|4th)[-\s]quarter\s+(?:results|earnings|report|revenues?|"
            r"profits?|sales|EPS)\b",
            # hisse basi kazanc
            r"\bEPS\b",
        ),
    ),
    Category(
        key="not_degisikligi",
        label="not degisikligi",
        level=LEVEL_ONEMLI,
        intent="analist/kredi notu veya hedef fiyat degisikligi; 'software upgrade' gibi urun yukseltmelerini eslestirmez",
        patterns=(
            # downgrade genis tutulur; yazilim/surum/plan dususlerini eslestirmez
            r"(?<!software\s)(?<!firmware\s)(?<!version\s)(?<!plan\s)(?<!account\s)\bdowngrad(?:e|es|ed|ing)\b",
            # upgrade: derecelendirme baglami sart ("upgrades X to Buy", "upgraded from Hold to Buy")
            r"\bupgrad(?:es|ed|ing)\b[^.;:]{0,60}?\b(?:to|from)\s+(?:an?\s+)?" + _RATING + r"\b",
            # "analyst/rating/credit upgrade"
            r"\b(?:analyst|rating|ratings|credit)\s+upgrades?\b",
            # bilinen kurum + upgrades ("Citi upgrades Intel")
            r"\b(?:" + _BROKERS + r")\s+(?:upgrades?|upgraded)\b",
            # "upgraded by/at <kurum>" ("Nvidia Upgraded At Bank Of America")
            r"\bupgrad(?:es|ed|ing)\b[^.;:]{0,40}?\b(?:by|at)\s+(?:" + _BROKERS + r")\b",
            # isim bicimi: "price target cut/raised/boost"
            r"\bprice\s+targets?\s+(?:cut|cuts|lowered|lowers|raised|raises|raise|boosted|boosts|boost|hiked|hikes|"
            r"hike|slashed|reduced|reduction|increased|increase|trimmed|lifted|lift|cutting|raising)\b",
            # fiil bicimi: "raises (Nvidia) price target"
            r"\b" + _PT_VERB + r"\s+(?:[\w'-]+\s+){0,2}?price\s+targets?\b",
        ),
    ),
    Category(
        key="birlesme_satin_alma",
        label="birlesme/satin alma",
        level=LEVEL_ONEMLI,
        intent="birlesme, satin alma, devralma; 'customer acquisition' gibi pazarlama terimlerini eslestirmez",
        patterns=(
            # "to acquire", "acquires", "acquired", "acquiring"
            r"\bacquir(?:e|es|ed|ing)\b",
            # "acquisition"; musteri/kullanici/veri edinimi haric
            r"(?<!customer\s)(?<!user\s)(?<!data\s)(?<!subscriber\s)(?<!talent\s)(?<!lead\s)\bacquisitions?\b",
            # birlesme
            r"\bmergers?\b",
            # "merges with"
            r"\bmerg(?:es|ed|ing)\s+with\b",
            # satin alma (buyout) ve devralma (takeover)
            r"\bbuy-?outs?\b",
            r"\btake-?overs?\b",
        ),
    ),
    Category(
        key="dava_sorusturma",
        label="dava/sorusturma",
        level=LEVEL_ONEMLI,
        intent="dava, sorusturma, celpname, rekabet (antitrust) incelemesi",
        patterns=(
            # dava
            r"\blawsuits?\b",
            r"\blitigation\b",
            r"\bclass[- ]actions?\b",
            # "sued", "sues", "suing" ("pursued" gibi kelime icindeki 'sued' eslesmez)
            r"\bsu(?:ed|es|ing)\b",
            # sorusturma
            r"\bprobes?\b",
            r"\binvestigat(?:e|es|ed|ing|ion|ions)\b",
            # celpname
            r"\bsubpoenas?\b",
            # rekabet
            r"\banti-?trust\b",
        ),
    ),
    Category(
        key="fda",
        label="FDA",
        level=LEVEL_ONEMLI,
        intent="FDA onayi, reddi veya 'complete response letter'",
        patterns=(
            # "FDA approval/approves/approved/clearance/rejects/rejection/nod" ("FDA-approved" dahil)
            r"\bFDA[\s-]+(?:approv(?:al|als|es|ed)|clear(?:ance|s|ed)|reject(?:s|ed|ion)|denies|declines|nod)\b",
            # "approved by the (U.S.) FDA"
            r"\bapproved\s+by\s+(?:the\s+)?(?:U\.?S\.?\s+)?FDA\b",
            # "complete response letter"
            r"\bcomplete\s+response\s+letters?\b",
        ),
    ),
    Category(
        key="urun_geri_cagirma",
        label="urun geri cagirma",
        level=LEVEL_ONEMLI,
        intent="urun geri cagirma (recall); Microsoft 'Windows Recall' ozelligini eslestirmez",
        patterns=(
            # recall/recalls/recalled/recalling; "Windows Recall", "Copilot Recall", "Recall feature/AI" haric
            r"(?<!Windows\s)(?<!Copilot\s)\b(?:recalls?|recalled|recalling)\b(?!\s+(?:feature|snapshots?|AI|tool))",
        ),
    ),
    Category(
        key="buyuk_anlasma",
        label="buyuk anlasma",
        level=LEVEL_ONEMLI,
        intent="milyar dolarlik anlasma veya kazanilan/imzalanan sozlesme; yalin 'contract' kelimesini eslestirmez",
        patterns=(
            # "$10 billion deal", "multibillion-dollar contract", "$40 Billion Apollo AI Chip Deal"
            r"\b(?:\d[\d.,]*\s?(?:billion|bn)|multi-?billion|billion(?:-dollar)?)\b(?:[\s-]+\w+){0,3}?"
            r"[\s-]+(?:deal|contract|agreement)s?\b",
            # "wins/awarded/secures/signs ... contract"
            r"\b(?:wins?|won|awarded|awards?|secures?|secured|lands?|landed|signs?|signed|inks?|inked)\b"
            r"[^.;:]{0,40}?\bcontracts?\b",
            # "contract win/award"
            r"\bcontract\s+(?:wins?|awards?)\b",
        ),
    ),
)

_LABELS = MappingProxyType({c.key: c.label for c in LEXICON})
_ORDER = MappingProxyType({c.key: i for i, c in enumerate(LEXICON)})

_NEG_RE = re.compile(_NEGATION_SRC, re.IGNORECASE)
_COMPILED = tuple((c, tuple(re.compile(p, re.IGNORECASE) for p in c.patterns)) for c in LEXICON)


def lexicon_fingerprint() -> str:
    """Siniflandirmayi belirleyen tum donmus kurallarin SHA-256 ozeti (sozluk + olumsuzlama + ozet siniri)."""
    payload = {
        "version": NEWS_LEXICON_VERSION,
        "categories": [[c.key, c.label, c.level, list(c.patterns)] for c in LEXICON],
        "negation": _NEGATION_SRC,
        "negation_window_words": _NEG_WINDOW_WORDS,
        "summary_max_chars": _SUMMARY_MAX_CHARS,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def label_for(key: str) -> str:
    """Kategori anahtarinin Turkce (ASCII) etiketi; bilinmeyen anahtar aynen doner."""
    return _LABELS.get(key, key)


def top_level(levels: Iterable[str]) -> Optional[str]:
    """Seviyeler arasindaki en yuksek (KRITIK > ONEMLI); bilinen seviye yoksa None."""
    best: Optional[str] = None
    for level in levels:
        if level in LEVEL_RANK and (best is None or LEVEL_RANK[level] > LEVEL_RANK[best]):
            best = level
    return best


# --------------------------------------------------------------------------------------------------
# Metin temizleme ve zaman damgasi
# --------------------------------------------------------------------------------------------------

_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
_SMART_PUNCT = str.maketrans(
    {
        "\u2018": "'", "\u2019": "'", "\u201a": ",", "\u201b": "'", "\u201c": '"', "\u201d": '"', "\u201e": '"',
        "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-",
        "\u20ac": "EUR", "\u00a3": "GBP", "\u00a0": " ",
    }
)  # fmt: skip


def fold_ascii(text: Any) -> str:
    """
    Metni ASCII'ye indirger (eslestirme ve guvenli loglama icin): HTML varlik/etiketleri temizlenir, akilli tirnak
    ve tireler duzlestirilir, unicodedata ile aksan/uyumluluk bicimleri cozulur, ASCII disi karakterler ve kontrol
    karakterleri (satir sonu dahil) atilir, bosluklar tek bosluga indirilir. Uzunluk SINIRLANMAZ.
    """
    if text is None:
        return ""
    value = text if isinstance(text, str) else str(text)
    value = html.unescape(value)
    value = _TAG_RE.sub(" ", value)
    value = value.translate(_SMART_PUNCT)
    value = unicodedata.normalize("NFKC", value)
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = _CONTROL_RE.sub(" ", value)
    return _WS_RE.sub(" ", value).strip()


def sanitize_text(text: Any, max_len: int = 200) -> str:
    """fold_ascii + uzunluk siniri (sinir asilirsa '...' ile biter; toplam uzunluk max_len'i gecmez)."""
    value = fold_ascii(text)
    if max_len <= 0:
        return ""
    if len(value) <= max_len:
        return value
    if max_len <= 3:
        return value[:max_len]
    return value[: max_len - 3].rstrip() + "..."


_TS_RE = re.compile(
    r"^\s*(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:[.,](\d{1,9}))?\s*(Z|z|[+-]\d{2}(?::?\d{2})?)?\s*$"
)


def parse_timestamp(value: Any) -> Optional[datetime]:
    """
    ISO-8601 metni veya datetime -> UTC'ye cevrilmis aware datetime; cevrilemezse None.
    Saat dilimi yoksa UTC varsayilir. 'Z' son eki ve 1-9 haneli kesirler kabul edilir.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        match = _TS_RE.match(value)
        if not match:
            return None
        year, month, day, hour, minute, second, frac, tz = match.groups()
        try:
            tzinfo = timezone.utc
            if tz and tz.upper() != "Z":
                sign = -1 if tz[0] == "-" else 1
                digits = tz[1:].replace(":", "")
                offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
                tzinfo = timezone(sign * offset)
            micro = int((frac or "0").ljust(6, "0")[:6])
            parsed = datetime(
                int(year), int(month), int(day), int(hour), int(minute), int(second or 0), micro, tzinfo=tzinfo
            )
        except (ValueError, OverflowError):
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def utc_iso(value: datetime) -> str:
    """datetime -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC; mikro saniye varsa 6 haneli kesir). Saat dilimsizse UTC varsayilir."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    text = value.isoformat(timespec="seconds" if value.microsecond == 0 else "microseconds")
    return text[: -len("+00:00")] + "Z" if text.endswith("+00:00") else text


# --------------------------------------------------------------------------------------------------
# Siniflandirma
# --------------------------------------------------------------------------------------------------


def _is_negated(text: str, start: int) -> bool:
    """
    Eslesmeden (start) onceki en fazla _NEG_WINDOW_WORDS kelime icinde, ayni cumlecikte, TEK sayida olumsuzlama
    kelimesi varsa True ("avoids bankruptcy", "not facing"). Cift olumsuzlama ("couldn't avoid") olumludur.
    Cumlecik ".;:!?" ile biter. "denies" olumsuzlama SAYILMAZ: "denies SEC charges" hala suclama haberidir.
    """
    clause_start = max(text.rfind(ch, 0, start) for ch in ".;:!?") + 1
    words = re.findall(r"[A-Za-z0-9']+", text[clause_start:start])[-_NEG_WINDOW_WORDS:]
    return len(_NEG_RE.findall(" ".join(words))) % 2 == 1


def _scan(text: str, regexes: tuple[re.Pattern, ...]) -> tuple[bool, bool]:
    """(olumsuzlanmamis eslesme var mi, eslesme var ama hepsi olumsuzlanmis mi)."""
    fired = vetoed = False
    for regex in regexes:
        for match in regex.finditer(text):
            if _is_negated(text, match.start()):
                vetoed = True
            else:
                fired = True
                break
        if fired:
            break
    return fired, vetoed and not fired


def classify(headline: Any, summary: Any = "") -> list[tuple[str, str, str]]:
    """
    Basligi (ve ozeti) siniflandirir -> [(kategori_anahtari, turkce_etiket, seviye), ...] (KRITIK'ler once,
    sozluk sirasiyla). Rutin haber icin bos liste.

    Baslik birincildir; ozet yalnizca ONEMLI kategori ekleyebilir, KRITIK asla ozetten gelmez. Baslik bir
    kategoriyi olumsuzluyorsa ("no lawsuit") ozet o kategoriyi geri getiremez.
    """
    head = fold_ascii(headline)
    summ = fold_ascii(summary)[:_SUMMARY_MAX_CHARS] if summary else ""
    result: list[tuple[str, str, str]] = []
    for category, regexes in _COMPILED:
        fired, vetoed = _scan(head, regexes)
        if not fired and not vetoed and summ and category.level == LEVEL_ONEMLI:
            fired, _ = _scan(summ, regexes)
        if fired:
            result.append((category.key, category.label, category.level))
    return result


def _clear_spans(text: str, regexes: tuple[re.Pattern, ...]) -> tuple[list[tuple[int, int]], bool]:
    """([olumsuzlanmamis eslesme araliklari], olumsuzlanmis eslesme var mi). _scan ile AYNI olumsuzlama kurali."""
    spans: list[tuple[int, int]] = []
    negated = False
    for regex in regexes:
        for match in regex.finditer(text):
            if match.end() <= match.start():
                continue
            if _is_negated(text, match.start()):
                negated = True
            else:
                spans.append((match.start(), match.end()))
    return spans, negated


def _phrases(text: str, spans: list[tuple[int, int]]) -> list[str]:
    """Araliklari metindeki GERCEK yazimiyla eslesen ifadelere cevirir: ust uste binen / icice araliklar birlesir, konum sirali, tekrarsiz."""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    phrases: list[str] = []
    for start, end in merged:
        phrase = text[start:end]
        if phrase.lower() not in (known.lower() for known in phrases):
            phrases.append(phrase)
    return phrases


def match_details(headline: Any, summary: Any = "") -> list[tuple[str, str, str, str]]:
    """
    classify() ile AYNI kurallarla [(kategori_anahtari, turkce_etiket, seviye, eslesen_metin), ...] dondurur: eslesen_metin,
    kategoriyi tetikleyen ifadenin (ASCII'ye indirilmis) baslik / ozetteki GERCEK yazimidir (ornek: "Beats Estimates").
    Bir kategori birden fazla farkli ifadeyle eslesirse her ifade icin bir satir vardir (konum sirasiyla). Kategori sirasi
    ve kumesi classify() ile birebir aynidir (KRITIK once, sozluk sirasi); rutin haber icin bos liste. SAF: classify()
    sonucunu ve dondurulmus sozlugu DEGISTIRMEZ; yalnizca gosterim / kayit (bilgi) icindir.
    """
    head = fold_ascii(headline)
    summ = fold_ascii(summary)[:_SUMMARY_MAX_CHARS] if summary else ""
    result: list[tuple[str, str, str, str]] = []
    for category, regexes in _COMPILED:
        source = head
        spans, negated = _clear_spans(head, regexes)
        if not spans and not negated and summ and category.level == LEVEL_ONEMLI:
            source = summ
            spans, _ = _clear_spans(summ, regexes)
        for phrase in _phrases(source, spans):
            result.append((category.key, category.label, category.level, phrase))
    return result


def matched_phrases(details: Any, categories: Any = None, limit: int = 6, max_len: int = 80) -> list[str]:
    """match_details() ciktisindan (istege bagli yalniz `categories` anahtarlari icin) tekrarsiz, kisaltilmis ifade listesi."""
    wanted = None if categories is None else set(categories)
    phrases: list[str] = []
    try:
        items = list(details or ())
    except TypeError:
        return phrases
    for item in items:
        try:
            key, _label, _level, text = item
        except (TypeError, ValueError):
            continue
        if wanted is not None and key not in wanted:
            continue
        phrase = sanitize_text(text, max_len)
        if phrase and phrase.lower() not in (known.lower() for known in phrases):
            phrases.append(phrase)
        if len(phrases) >= limit:
            break
    return phrases


# --------------------------------------------------------------------------------------------------
# Sirket adlari ve ilgi kurali
# --------------------------------------------------------------------------------------------------

# 25 hisse icin ad ve yaygin takma adlar (buyuk/kucuk harf duyarsiz; "Visa" istisna). ETF'ler uyarilmaz.
COMPANY_NAMES = MappingProxyType(
    {
        "NVDA": ("NVIDIA", "Nvidia"),
        "AAPL": ("Apple",),
        "MSFT": ("Microsoft",),
        "GOOGL": ("Alphabet", "Google"),
        "AMZN": ("Amazon",),
        "META": ("Meta", "Meta Platforms", "Facebook"),
        "AVGO": ("Broadcom",),
        "TSLA": ("Tesla",),
        "BRK.B": ("Berkshire", "Berkshire Hathaway"),
        "LLY": ("Eli Lilly", "Lilly"),
        "MU": ("Micron",),
        "WMT": ("Walmart", "Wal-Mart"),
        "JPM": ("JPMorgan", "JPMorgan Chase", "JP Morgan", "J.P. Morgan"),
        "AMD": ("Advanced Micro Devices",),
        "V": ("Visa", "Visa Inc"),
        "XOM": ("Exxon", "ExxonMobil", "Exxon Mobil"),
        "JNJ": ("Johnson & Johnson", "Johnson and Johnson", "J&J"),
        "MA": ("Mastercard", "MasterCard"),
        "ABBV": ("AbbVie",),
        "INTC": ("Intel",),
        "PLTR": ("Palantir",),
        "CVX": ("Chevron",),
        "COST": ("Costco",),
        "CSCO": ("Cisco",),
        "KO": ("Coca-Cola", "Coca Cola"),
    }
)
ALERT_SYMBOLS = frozenset(COMPANY_NAMES)
ETF_SYMBOLS = frozenset({"SPY", "QQQ", "SMH"})

# Ayni sirketin farkli hisse siniflari tek sirket sayilir (Benzinga ikisini de etiketleyebilir)
_CLASS_ALIASES = MappingProxyType({"GOOG": "GOOGL", "BRKA": "BRKB"})
# Basliktaki ticker bicimleri (anahtar: kanonik sembol)
_TICKER_FORMS = MappingProxyType(
    {
        "BRKB": ("BRK.B", "BRK-B", "BRKB", "BRK/B", "BRK.A", "BRK-A", "BRKA", "BRK/A"),
        "GOOGL": ("GOOGL", "GOOG"),
    }
)
# Ingilizce kelime olan ticker'lar; <=2 harfli ticker'lar da bunlar gibi yalnizca $V, (V), (NYSE: V) biciminde sayilir
_STRICT_TICKERS = frozenset({"COST"})
# Yalnizca buyuk/kucuk harf DUYARLI eslesen takma adlar ("visa" gundelik kelimesi sirket degildir)
_CASE_SENSITIVE_ALIASES = frozenset({"Visa", "Visa Inc"})

_I = re.IGNORECASE
# Takma ad baglam reddi (kanonik sembol -> (onceki metin regex'i, sonraki metin regex'i)); eslesme sirket DEGILDIR:
# "H-1B Visa Fee" seyahat vizesi, "JPMorgan upgrades ..." analist kurumu, "Amazon Rainforest" orman.
_NAME_REJECT = MappingProxyType(
    {
        "V": (
            re.compile(
                r"(?:\bH-?1B|\bH-?2B|\bH-?4|\bO-?1|\bL-?1|\bB-?[12]|\bF-?1|\bJ-?1|\bE-?2|\bwork|\bstudent|\btourist|"
                r"\btravel|\bentry|\bexit|\bimmigrant|\bimmigration|\bgreen|\bgolden|\bskilled|\bemployment|"
                r"\bvisitor|\btransit|\bschengen|\binvestor|\bbusiness|\bspouse|\bfamily|\bdiplomatic|\bUS|"
                r"\bU\.S\.|\bIndian|\bChinese|\bRussian|\bUK|\bEU)[\s-]+$",
                _I,
            ),
            re.compile(
                r"^[\s-]+(?:fees?|restrictions?|applications?|applicants?|requirements?|waivers?|holders?|"
                r"processing|appointments?|denials?|revocations?|lotter(?:y|ies)|quotas?|extensions?|"
                r"categor(?:y|ies)|interviews?|officers?|sponsorships?|backlog|crackdown|overhaul|programs?|"
                r"polic(?:y|ies)|free)\b",
                _I,
            ),
        ),
        "JPM": (
            None,
            re.compile(
                r"^\W*(?:(?:upgrades|downgrades|upgraded|downgraded|initiates|reiterates|maintains|reaffirms|"
                r"resumes|assumes)\b|(?:raises|lowers|cuts|lifts|boosts|trims|hikes|slashes)\s+"
                r"(?:[\w'-]+\s+){0,3}?price\s+targets?\b)",
                _I,
            ),
        ),
        "AMZN": (None, re.compile(r"^\W*(?:rainforest|river|basin|deforestation|forest|jungle)\b", _I)),
    }
)


def canonical_symbol(symbol: Any) -> str:
    """Sembol/etiket -> kanonik anahtar: buyuk harf, harf-rakam disi atilir (BRK.B/BRK-B/BRKB -> BRKB), GOOG -> GOOGL."""
    if symbol is None:
        return ""
    cleaned = re.sub(r"[^A-Z0-9]", "", str(symbol).upper())
    return _CLASS_ALIASES.get(cleaned, cleaned)


_ETF_CANON = frozenset(canonical_symbol(s) for s in ETF_SYMBOLS)
_NAME_BOUNDARY_BEFORE = r"(?<![A-Za-z0-9])"
_NAME_BOUNDARY_AFTER = r"(?![A-Za-z0-9])"


def _alias_regex(alias: str) -> re.Pattern:
    body = r"\s+".join(re.escape(part) for part in alias.split())
    flags = 0 if alias in _CASE_SENSITIVE_ALIASES else re.IGNORECASE
    return re.compile(_NAME_BOUNDARY_BEFORE + body + _NAME_BOUNDARY_AFTER, flags)


def _ticker_regex(forms: tuple[str, ...], strict: bool) -> re.Pattern:
    alt = "|".join(re.escape(f) for f in forms)
    if strict:
        exchange = r"(?:NYSE|NASDAQ|NYSEARCA|NYSE\s+American|AMEX|BATS)"
        pattern = (
            r"(?:\$(?:" + alt + r")(?![A-Za-z0-9])"
            r"|\(\s*(?:" + exchange + r"\s*:\s*)?(?:" + alt + r")\s*\)"
            r"|\b" + exchange + r"\s*:\s*(?:" + alt + r")(?![A-Za-z0-9]))"
        )
    else:
        pattern = _NAME_BOUNDARY_BEFORE + r"\$?(?:" + alt + r")" + _NAME_BOUNDARY_AFTER
    return re.compile(pattern)  # buyuk/kucuk harf DUYARLI: "nvda" ticker degildir


_NAME_REGEXES = MappingProxyType(
    {canonical_symbol(sym): tuple(_alias_regex(a) for a in names) for sym, names in COMPANY_NAMES.items()}
)


def _ticker_regex_for(canon: str, symbol: str) -> re.Pattern:
    forms = _TICKER_FORMS.get(canon) or (str(symbol).strip().upper(),)
    return _ticker_regex(forms, strict=len(canon) <= 2 or canon in _STRICT_TICKERS)


def _mentions_company(headline: str, canon: str, symbol: str) -> bool:
    """Basliktaki (ASCII'ye indirilmis) metinde sirket adi/takma adi ya da ticker tam kelime olarak geciyor mu."""
    reject_before, reject_after = _NAME_REJECT.get(canon, (None, None))
    for regex in _NAME_REGEXES.get(canon, ()):
        for match in regex.finditer(headline):
            if reject_before is not None and reject_before.search(headline[: match.start()]):
                continue
            if reject_after is not None and reject_after.search(headline[match.end():]):
                continue
            return True
    return bool(_ticker_regex_for(canon, symbol).search(headline))


def _article_tags(article: dict) -> list[str]:
    """Makalenin etiketli sembolleri -> kanonik, tekrarsiz, sirali liste (bozuk girdiler atlanir)."""
    raw = article.get("symbols")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    tags: list[str] = []
    for item in raw:
        canon = canonical_symbol(item)
        if canon and canon not in tags:
            tags.append(canon)
    return tags


def is_relevant(article: Any, symbol: Any) -> bool:
    """
    Makale `symbol` icin ilgili mi? Evet ancak: sembol makalenin etiketlerinde VAR ve (sirket adi / takma ad /
    ticker baslikta tam kelime olarak geciyor VEYA makale en fazla MAX_TAGS_WITHOUT_NAME (2) farkli sirkete
    etiketli). ETF'ler (SPY, QQQ, SMH) asla ilgili sayilmaz. Etiket bicimleri (BRK.B/BRK-B/BRKB, GOOG/GOOGL) esittir.
    """
    if not isinstance(article, dict):
        return False
    canon = canonical_symbol(symbol)
    if not canon or canon in _ETF_CANON:
        return False
    tags = _article_tags(article)
    if canon not in tags:
        return False
    if len(tags) <= MAX_TAGS_WITHOUT_NAME:
        return True
    return _mentions_company(fold_ascii(article.get("headline")), canon, str(symbol))


# --------------------------------------------------------------------------------------------------
# Uyari adaylari
# --------------------------------------------------------------------------------------------------

_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


class AlertCandidate(NamedTuple):
    """
    Bir (makale, sembol) cifti icin uyari adayi. `categories` kategori anahtarlari, `levels` ayni sirada her
    kategorinin seviyesidir (sozluk sirasi, KRITIK once). `level` property'si cifti icin EN YUKSEK seviyedir.
    `headline` ASCII'ye indirilmis ve kisaltilmistir; `created_at` UTC 'Z' biciminde (cozulemezse '').
    """

    article_id: Any
    symbol: str
    levels: tuple
    categories: tuple
    headline: str
    url: str
    created_at: str

    @property
    def level(self) -> Optional[str]:
        return top_level(self.levels)

    @property
    def labels(self) -> tuple:
        return tuple(label_for(key) for key in self.categories)


def _id_sort_key(id_text: str) -> tuple:
    return (0, int(id_text), "") if id_text.isdigit() else (1, 0, id_text)


def _id_text(article_id: Any) -> str:
    """Makale id'si -> karsilastirma metni; id yok/bool/bos ise ''. (123 ile '123' ayni makaledir.)"""
    return "" if article_id is None or isinstance(article_id, bool) else str(article_id).strip()


def is_etf(symbol: Any) -> bool:
    """Sembol bilinen bir ETF mi (SPY, QQQ, SMH)? ETF'ler icin haber uyarisi uretilmez."""
    return canonical_symbol(symbol) in _ETF_CANON


def stock_symbols(held_symbols: Any) -> list[str]:
    """Semboller (liste, sozluk anahtarlari ya da tek metin) -> buyuk harfli, tekrarsiz HISSE listesi; ETF'ler ve bos ogeler atilir."""
    if held_symbols is None:
        return []
    if isinstance(held_symbols, str):
        held_symbols = [held_symbols]
    held: list[str] = []
    seen: set[str] = set()
    for sym in held_symbols:
        canon = canonical_symbol(sym)
        if not canon or canon in _ETF_CANON or canon in seen:
            continue
        seen.add(canon)
        held.append(str(sym).strip().upper())
    return held


def _candidate_from(article: dict, article_id: Any, symbol: str, cats: dict) -> AlertCandidate:
    """Kategori anahtari -> seviye sozlugunden aday olusturur (kategoriler sozluk sirasiyla)."""
    ordered = sorted(cats, key=lambda k: _ORDER[k])
    parsed = parse_timestamp(article.get("created_at"))
    return AlertCandidate(
        article_id=article_id,
        symbol=symbol,
        levels=tuple(cats[k] for k in ordered),
        categories=tuple(ordered),
        headline=sanitize_text(article.get("headline"), 200),
        url=sanitize_text(article.get("url"), 500),
        created_at=utc_iso(parsed) if parsed else "",
    )


def _sort_key(article: dict, id_text: str, symbol: str) -> tuple:
    return (parse_timestamp(article.get("created_at")) or _FAR_FUTURE, _id_sort_key(id_text), canonical_symbol(symbol))


def is_tagged(article: Any, symbol: Any) -> bool:
    """
    Sembol makalenin etiketlerinde var mi? (is_relevant'in ilk kosulu: ad / etiket sayisi kurali UYGULANMAZ.)
    ETF'ler asla etiketli sayilmaz. Etiket bicimleri esittir (BRK.B/BRK-B/BRKB, GOOG/GOOGL). Log icin kullanilir.
    """
    if not isinstance(article, dict):
        return False
    canon = canonical_symbol(symbol)
    if not canon or canon in _ETF_CANON:
        return False
    return canon in _article_tags(article)


def tagged_pairs(articles: Any, held_symbols: Any) -> list[tuple[dict, str]]:
    """
    (makale, elde tutulan sembol) ciftleri: makale sembolle ETIKETLI olmali. Ayni (id, sembol) bir kez; created_at'e
    gore artan (esitlikte id, sembol; cozulemeyen zaman en sonda). Sembol, `held_symbols`taki yazimiyla (BRK.B) doner.
    Bozuk makaleler (sozluk degil / id yok) atlanir.
    """
    held = stock_symbols(held_symbols)
    if articles is None or not held:
        return []
    found: dict[tuple[str, str], tuple[tuple, dict, str]] = {}
    for article in articles:
        if not isinstance(article, dict):
            continue
        id_text = _id_text(article.get("id"))
        if not id_text:
            continue
        for sym in held:
            key = (id_text, canonical_symbol(sym))
            if key not in found and is_tagged(article, sym):
                found[key] = (_sort_key(article, id_text, sym), article, sym)
    return [(article, sym) for _key, article, sym in sorted(found.values(), key=lambda item: item[0])]


def make_candidate(article: Any, symbol: Any, classification: Any) -> Optional[AlertCandidate]:
    """
    Tek (makale, sembol) icin aday: `classification` classify() ciktisidir. Rutin haber (bos siniflandirma), bozuk
    makale ya da id'siz makale icin None. Ilgi (is_relevant) denetimi CAGIRANIN isidir.
    """
    if not isinstance(article, dict) or not _id_text(article.get("id")):
        return None
    cats: dict[str, str] = {}
    try:
        items = list(classification or ())
    except TypeError:
        return None
    for item in items:
        try:
            key, _label, level = item
        except (TypeError, ValueError):
            continue
        if key in _ORDER and level in LEVEL_RANK:
            cats.setdefault(key, level)
    if not cats:
        return None
    return _candidate_from(article, article.get("id"), str(symbol).strip().upper(), cats)


def build_alert_candidates(articles: Any, held_symbols: Any) -> list[AlertCandidate]:
    """
    Ham makale sozlukleri + elde tutulan semboller -> tekillestirilmis uyari adaylari.

    Yalnizca ilgili (is_relevant) ve en az bir kategorili makaleler kalir; ETF semboller atlanir. Ayni
    (makale id, sembol) birden fazla gelirse TEK aday olur: kategoriler birlesir, seviye en yuksek olandir, baslik
    ilk gorulen surumundur. Sonuc created_at'e gore artan siralidir (esitlikte id, sonra sembol; cozulemeyen
    zaman damgasi en sonda). Bozuk girdiler sessizce atlanir.
    """
    if articles is None or held_symbols is None:
        return []
    held = stock_symbols(held_symbols)

    merged: dict[tuple[str, str], dict] = {}
    for article in articles:
        if not isinstance(article, dict):
            continue
        article_id = article.get("id")
        id_text = _id_text(article_id)
        if not id_text:
            continue
        categories = classify(article.get("headline"), article.get("summary"))
        if not categories:
            continue
        for sym in held:
            if not is_relevant(article, sym):
                continue
            key = (id_text, canonical_symbol(sym))
            slot = merged.get(key)
            if slot is None:
                slot = merged[key] = {"article": article, "id": article_id, "symbol": sym, "id_text": id_text, "cats": {}}
            for cat_key, _label, level in categories:
                slot["cats"].setdefault(cat_key, level)

    candidates: list[tuple[tuple, AlertCandidate]] = []
    for slot in merged.values():
        article = slot["article"]
        candidate = _candidate_from(article, slot["id"], slot["symbol"], slot["cats"])
        candidates.append((_sort_key(article, slot["id_text"], slot["symbol"]), candidate))
    candidates.sort(key=lambda pair: pair[0])
    return [candidate for _key, candidate in candidates]


# --------------------------------------------------------------------------------------------------
# Mesaj plani (Telegram'a ne gidecek): KRITIK tek tek, ONEMLI ozet + gunluk sembol siniri
# --------------------------------------------------------------------------------------------------

MAX_KRITIK_MESSAGES = 8


class NewsPlan(NamedTuple):
    """
    plan_news_messages() sonucu. `kritik`: makale basina bir grup (ayni makale birden fazla sembolu ilgilendirebilir),
    `kritik_overflow`: mesaj sinirini asan KRITIK adaylar (tek ozet satiri), `digest`: ozete girecek ONEMLI adaylar,
    `suppressed`: gunluk sembol sinirini asan ONEMLI adaylar (yalnizca loglanir, gonderilmez).
    """

    kritik: list
    kritik_overflow: list
    digest: list
    suppressed: list


def plan_news_messages(
    candidates: Any, sent_onemli_today: Any, max_onemli_per_symbol: Any, max_kritik_messages: int = MAX_KRITIK_MESSAGES
) -> NewsPlan:
    """
    Yeni uyari adaylarindan (created_at sirali) gonderim plani cikarir; girdileri DEGISTIRMEZ.

    * En yuksek seviyesi KRITIK olan aday: KRITIK; makale basina TEK grup (mesaj), en fazla `max_kritik_messages`
      grup, kalani `kritik_overflow`. KRITIK, gunluk ONEMLI siniriyla ILGILI DEGILDIR.
    * Digerleri (ONEMLI): sembol basina bugun gonderilen `sent_onemli_today[sembol]` + bu plandakiler
      `max_onemli_per_symbol`'i gecmiyorsa `digest`, gecerse `suppressed`.
    Her aday tam olarak bir kovaya girer.
    """
    try:
        cap = max(0, int(max_onemli_per_symbol))
    except (TypeError, ValueError):
        cap = 0
    sent: dict[str, int] = {}
    if isinstance(sent_onemli_today, dict):
        for symbol, count in sent_onemli_today.items():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                sent[str(symbol)] = count

    groups: dict[str, list] = {}
    kritik_order: list[str] = []
    digest: list = []
    suppressed: list = []
    for candidate in candidates or ():
        if candidate.level == LEVEL_KRITIK:
            group_key = _id_text(candidate.article_id)
            if group_key not in groups:
                groups[group_key] = []
                kritik_order.append(group_key)
            groups[group_key].append(candidate)
        elif sent.get(candidate.symbol, 0) < cap:
            sent[candidate.symbol] = sent.get(candidate.symbol, 0) + 1
            digest.append(candidate)
        else:
            suppressed.append(candidate)

    limit = max(0, int(max_kritik_messages))
    kritik = [groups[key] for key in kritik_order[:limit]]
    overflow = [candidate for key in kritik_order[limit:] for candidate in groups[key]]
    return NewsPlan(kritik=kritik, kritik_overflow=overflow, digest=digest, suppressed=suppressed)


def tally_levels(candidates: Any) -> dict[str, tuple[int, int]]:
    """Adaylar -> {sembol: (KRITIK sayisi, ONEMLI sayisi)}; her aday en yuksek seviyesiyle bir kez sayilir."""
    counts: dict[str, list[int]] = {}
    for candidate in candidates or ():
        slot = counts.setdefault(candidate.symbol, [0, 0])
        slot[0 if candidate.level == LEVEL_KRITIK else 1] += 1
    return {symbol: (kritik, onemli) for symbol, (kritik, onemli) in counts.items()}
