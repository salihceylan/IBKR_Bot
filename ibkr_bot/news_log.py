"""
Haber logu (YEREL DOSYA G/C; ag yok): her gorulen (makale id, sembol) icin tek satirlik JSONL kaydi.

Amac: kullaniciya bilgi vermenin yani sira, ileride on kayitli bir test icin NOKTA-ZAMANLI haber veri seti
biriktirmek. Kayit ilk gorulen anin goruntusudur (baslik sonradan duzenlenebilir); bu yuzden `first_seen_at` ve
ham `created_at`/`updated_at` birlikte saklanir. Ticaret akisina HICBIR etkisi yoktur.

Kurallar:
  * logs/news/YYYY-MM.jsonl, yalnizca ekleme (append-only); yol bu dosyaya gore kurulur (calisma klasorunden
    bagimsiz, bot.py'deki LOG_PATH gibi). Ay, kaydin `first_seen_at` zamaninin UTC ayidir. Klasor ilk yazimda olusur.
  * HICBIR fonksiyon istisna firlatmaz: G/C hatasi tek bir "[!]" uyarisi loglar ve False/bos deger doner.
  * Metin alanlari ASCII'ye indirilmis ve kisaltilmistir (news_rules.sanitize_text); makale govdesi ve yazar saklanmaz.
Siniflandirma kurallari news_rules.py'dedir; bu modul onu yalnizca temizleme/zaman damgasi icin kullanir.
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from . import news_rules

logger = logging.getLogger("ibkr_bot.news_log")

# Log klasoru bu dosyaya gore kurulur; testler NEWS_LOG_DIR'i tmp_path'e yonlendirir (cagri aninda okunur).
NEWS_LOG_DIR = Path(__file__).resolve().parent / "logs" / "news"

HEADLINE_LOG_CHARS = 300
SUMMARY_LOG_CHARS = 300
URL_LOG_CHARS = 500
SOURCE_LOG_CHARS = 60
SYMBOL_LOG_CHARS = 20
TIMESTAMP_LOG_CHARS = 64
SYMBOLS_LOG_MAX = 50
DEFAULT_SEEN_MAX = 5000

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _short(exc: BaseException) -> str:
    """Istisna metnini tek satirlik, kisa ve ASCII yapar (loga girecek)."""
    return news_rules.sanitize_text(str(exc), 120)


def month_path(when: Any = None, directory: Any = None) -> Path:
    """`when` (datetime/ISO metin; yoksa simdi) icin UTC ayina ait dosya: <klasor>/YYYY-MM.jsonl."""
    moment = news_rules.parse_timestamp(when) or _now_utc()
    base = Path(NEWS_LOG_DIR if directory is None else directory)
    return base / f"{moment:%Y-%m}.jsonl"


# --------------------------------------------------------------------------------------------------
# Kayit olusturma
# --------------------------------------------------------------------------------------------------


def _timestamp_field(value: Any) -> Optional[str]:
    """Ham zaman damgasi: metin aynen (temizlenip) saklanir, datetime UTC 'Z' bicimine cevrilir."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return news_rules.utc_iso(value)
    return news_rules.sanitize_text(value, TIMESTAMP_LOG_CHARS) or None


def _symbol_tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    tags: list[str] = []
    for item in list(raw)[:SYMBOLS_LOG_MAX]:
        if item is None:
            continue
        text = news_rules.sanitize_text(item, SYMBOL_LOG_CHARS)
        if text:
            tags.append(text)
    return tags


def _classification_fields(classification: Any) -> tuple[list[str], Optional[str]]:
    """[(anahtar, etiket, seviye), ...] -> (anahtar listesi, en yuksek seviye veya None). Bozuk ogeler atlanir."""
    keys: list[str] = []
    levels: list[str] = []
    try:
        items = list(classification or ())
    except TypeError:
        items = []
    for item in items:
        try:
            key, _label, level = item
        except (TypeError, ValueError):
            continue
        if isinstance(key, str) and level in news_rules.LEVEL_RANK:
            keys.append(key)
            levels.append(level)
    return keys, news_rules.top_level(levels)


MATCHED_LOG_MAX = 8
MATCHED_LOG_CHARS = 80


def _matched_field(matched: Any) -> list[str]:
    """Eslesen ifadeler (liste ya da tek metin) -> temiz, tekrarsiz, kisaltilmis metin listesi."""
    if isinstance(matched, str):
        matched = [matched]
    if not isinstance(matched, (list, tuple)):
        return []
    phrases: list[str] = []
    for item in matched:
        text = news_rules.sanitize_text(item, MATCHED_LOG_CHARS) if item is not None else ""
        if text and text.lower() not in (known.lower() for known in phrases):
            phrases.append(text)
        if len(phrases) >= MATCHED_LOG_MAX:
            break
    return phrases


def build_entry(
    article: Any, symbol: Any, classification: Any, first_seen_at: Any = None, relevant: bool = True,
    matched: Any = None,
) -> dict:
    """
    Bir (makale, sembol) cifti icin log kaydi (sozluk) uretir; asla istisna firlatmaz.

    Alanlar: id, symbol, created_at, updated_at, first_seen_at (UTC), headline (temiz), summary (ilk 300
    karakter, temiz), symbols, url, source, lexicon_version, categories (anahtarlar), level (en yuksek seviye;
    rutin haberde None), relevant (news_rules.is_relevant sonucu; False = etiketli ama ilgisiz/gurultu: yine loglanir ama
    uyari olarak ASLA okunmaz). `classification` news_rules.classify() ciktisidir (bos liste = rutin haber).
    `matched` (EKLENEN alan, yalnizca verilirse yazilir): kategorileri tetikleyen ifadelerin metindeki yazimi
    (news_rules.match_details); eski kayitlarda bu alan yoktur ve okuyucular yokluguna dayanikli olmalidir.
    """
    art = article if isinstance(article, dict) else {}
    article_id = art.get("id")
    if isinstance(article_id, bool) or article_id is None:
        article_id = None
    elif not isinstance(article_id, (int, str)):
        article_id = str(article_id)
    seen = news_rules.parse_timestamp(first_seen_at) or _now_utc()
    categories, level = _classification_fields(classification)
    entry = {
        "id": article_id,
        "symbol": news_rules.sanitize_text(symbol, SYMBOL_LOG_CHARS),
        "created_at": _timestamp_field(art.get("created_at")),
        "updated_at": _timestamp_field(art.get("updated_at")),
        "first_seen_at": news_rules.utc_iso(seen),
        "headline": news_rules.sanitize_text(art.get("headline"), HEADLINE_LOG_CHARS),
        "summary": news_rules.fold_ascii(art.get("summary"))[:SUMMARY_LOG_CHARS],  # ilk 300 karakter (kesme isareti yok)
        "symbols": _symbol_tags(art.get("symbols")),
        "url": news_rules.sanitize_text(art.get("url"), URL_LOG_CHARS),
        "source": news_rules.sanitize_text(art.get("source"), SOURCE_LOG_CHARS),
        "lexicon_version": news_rules.NEWS_LEXICON_VERSION,
        "categories": categories,
        "level": level,
        "relevant": bool(relevant),
    }
    if matched is not None:
        entry["matched"] = _matched_field(matched)
    return entry


# --------------------------------------------------------------------------------------------------
# Yazma
# --------------------------------------------------------------------------------------------------


def append_entry(entry: Any, directory: Any = None, now: Any = None) -> bool:
    """
    Kaydi ilgili ay dosyasina TEK satir olarak ekler (UTF-8, LF, yalnizca ASCII icerik). Basarida True.
    Herhangi bir hata (G/C, serilestirme, gecersiz girdi) tek "[!]" uyarisi loglar ve False doner; asla firlatmaz.
    Ay: kaydin first_seen_at zamani (yoksa `now`, o da yoksa simdi) UTC.
    """
    try:
        if not isinstance(entry, dict):
            raise TypeError("kayit sozluk degil")
        moment = news_rules.parse_timestamp(entry.get("first_seen_at")) or news_rules.parse_timestamp(now)
        line = json.dumps(entry, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
        path = month_path(moment, directory)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
        return True
    except Exception as exc:  # noqa: BLE001 - haber logu ticareti asla bozmamali
        logger.warning("[!] Haber logu yazilamadi (%s): %s", type(exc).__name__, _short(exc))
        return False


def log_article(
    article: Any, symbol: Any, classification: Any, first_seen_at: Any = None, directory: Any = None,
    relevant: bool = True, matched: Any = None,
) -> bool:
    """build_entry + append_entry. Makale sozluk degilse hicbir sey yazmadan False; asla istisna firlatmaz."""
    try:
        if not isinstance(article, dict):
            return False
        entry = build_entry(article, symbol, classification, first_seen_at, relevant, matched)
        return append_entry(entry, directory=directory)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[!] Haber logu yazilamadi (%s): %s", type(exc).__name__, _short(exc))
        return False


# --------------------------------------------------------------------------------------------------
# Okuma
# --------------------------------------------------------------------------------------------------


def _recent_month_files(now: Any, directory: Any) -> list[Path]:
    """[onceki ay, bu ay] dosya yollari (eskiden yeniye); ay UTC'ye gore, Ocak icin onceki Aralik."""
    current = news_rules.parse_timestamp(now) or _now_utc()
    previous = current.replace(day=1) - timedelta(days=1)
    return [month_path(previous, directory), month_path(current, directory)]


def _read_entries(paths: list[Path]) -> list[dict]:
    """Dosyalardaki gecerli JSON-nesne satirlari (dosya sirasiyla). Bozuk satirlar sessizce atlanir."""
    entries: list[dict] = []
    for path in paths:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:  # noqa: BLE001 - bozuk/kesik satir
                        continue
                    if isinstance(obj, dict):
                        entries.append(obj)
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("[!] Haber logu okunamadi (%s): %s", path.name, type(exc).__name__)
    return entries


def _entry_key(entry: dict) -> Optional[tuple[str, str]]:
    article_id = entry.get("id")
    symbol = entry.get("symbol")
    if article_id is None or isinstance(article_id, bool) or not isinstance(symbol, str):
        return None
    return SeenIds.make_key(article_id, symbol)


def _recency_key(entry: dict) -> datetime:
    return (
        news_rules.parse_timestamp(entry.get("created_at"))
        or news_rules.parse_timestamp(entry.get("first_seen_at"))
        or _EPOCH
    )


def read_recent_alerts(symbols: Any = None, limit: Any = 10, directory: Any = None, now: Any = None) -> list[dict]:
    """
    Verilen semboller (None = hepsi; BRK.B/BRK-B esit) icin SON `limit` uyari kaydi (kategorisi olan),
    bu ay + onceki ay dosyalarindan, EN YENI ONCE (created_at, yoksa first_seen_at). Ayni (id, sembol)
    bir kez doner. Bozuk satirlar atlanir; hata durumunda bos liste (asla firlatmaz). /haberler icin.
    """
    try:
        try:
            count = int(limit)
        except (TypeError, ValueError):
            return []
        if count <= 0:
            return []
        if symbols is None:
            wanted = None
        else:
            wanted = {news_rules.canonical_symbol(s) for s in ([symbols] if isinstance(symbols, str) else symbols)}
            wanted.discard("")
            if not wanted:
                return []
        seen: set[tuple[str, str]] = set()
        alerts: list[dict] = []
        for entry in _read_entries(_recent_month_files(now, directory)):
            key = _entry_key(entry)
            categories = entry.get("categories")
            if key is None or not isinstance(categories, list) or not categories:
                continue
            if entry.get("relevant") is False:  # etiketli ama ilgisiz (gurultu): loglanir, uyari sayilmaz
                continue
            if wanted is not None and key[1] not in wanted:
                continue
            if key in seen:
                continue
            seen.add(key)
            alerts.append(entry)
        alerts.reverse()  # esit zamanda dosyada sonra yazilan once gelsin
        alerts.sort(key=_recency_key, reverse=True)
        return alerts[:count]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[!] Haber logu okunamadi (%s): %s", type(exc).__name__, _short(exc))
        return []


def read_recent(
    directory: Any = None,
    *,
    symbol: Optional[str] = None,
    limit: int = 10,
    now: Any = None,
    include_routine: bool = True,
) -> list[dict]:
    """Read newest relevant news entries (alerts or all relevant headlines). Fail-open."""
    if not include_routine:
        return read_recent_alerts(symbols=symbol, limit=limit, directory=directory, now=now)
    try:
        count = max(1, min(50, int(limit)))
        wanted = {news_rules.canonical_symbol(symbol)} if symbol else None
        if wanted is not None:
            wanted.discard("")
            if not wanted:
                return []
        seen: set[tuple[str, str]] = set()
        rows: list[dict] = []
        for entry in _read_entries(_recent_month_files(now, directory)):
            key = _entry_key(entry)
            if key is None or entry.get("relevant") is False:
                continue
            if wanted is not None and key[1] not in wanted:
                continue
            if key in seen:
                continue
            seen.add(key)
            rows.append(entry)
        rows.reverse()
        rows.sort(key=_recency_key, reverse=True)
        return rows[:count]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[!] Haber logu okunamadi (%s): %s", type(exc).__name__, _short(exc))
        return []


# --------------------------------------------------------------------------------------------------
# Tekrar onleme (sinirli "gorulen" kumesi)
# --------------------------------------------------------------------------------------------------


class SeenIds:
    """
    Sinirli (FIFO) "gorulen (makale id, sembol)" kumesi: sinir asilinca en eski anahtar atilir. Anahtarlar
    normallestirilir (id metne, sembol kanonik bicime: BRK.B == BRK-B). Bellekte tutulur; baslangicta
    `SeenIds.load()` ile son iki ayin log dosyalarindan (rutin haberler dahil HER kayit) doldurulur.
    """

    def __init__(self, maxlen: Any = DEFAULT_SEEN_MAX) -> None:
        try:
            size = int(maxlen)
        except (TypeError, ValueError):
            size = DEFAULT_SEEN_MAX
        self.maxlen = max(1, size)
        self._keys: OrderedDict[tuple[str, str], None] = OrderedDict()

    @staticmethod
    def make_key(article_id: Any, symbol: Any) -> tuple[str, str]:
        return (str(article_id).strip(), news_rules.canonical_symbol(symbol))

    def contains(self, article_id: Any, symbol: Any) -> bool:
        return self.make_key(article_id, symbol) in self._keys

    def __contains__(self, item: Any) -> bool:
        try:
            article_id, symbol = item
        except (TypeError, ValueError):
            return False
        return self.contains(article_id, symbol)

    def add(self, article_id: Any, symbol: Any) -> None:
        key = self.make_key(article_id, symbol)
        if key in self._keys:
            return
        self._keys[key] = None
        while len(self._keys) > self.maxlen:
            self._keys.popitem(last=False)

    def check_and_add(self, article_id: Any, symbol: Any) -> bool:
        """Anahtar YENIYSE ekler ve True doner; zaten gorulduyse False."""
        if self.contains(article_id, symbol):
            return False
        self.add(article_id, symbol)
        return True

    def __len__(self) -> int:
        return len(self._keys)

    @classmethod
    def load(cls, directory: Any = None, now: Any = None, maxlen: Any = DEFAULT_SEEN_MAX) -> "SeenIds":
        """Son iki ayin (onceki + bu ay) log dosyalarindan kume kurar; en yeniler korunur. Asla firlatmaz."""
        seen = cls(maxlen)
        try:
            for entry in _read_entries(_recent_month_files(now, directory)):
                key = _entry_key(entry)
                if key is not None:
                    seen.add(*key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[!] Haber logu okunamadi (%s): %s", type(exc).__name__, _short(exc))
        return seen
