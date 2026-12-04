"""Pure-stdlib free Yahoo Finance RSS news feed adapter (ZERO numpy/pandas).

Fail-open: network or XML parse failures return [] without disrupting trading.
"""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional, Sequence
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

from .news_rules import canonical_symbol, sanitize_text


YAHOO_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US"


def _parse_pubdate_utc_iso(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rss_xml(xml_bytes: bytes, symbol: str, *, max_items: int = 8) -> list[dict]:
    """Parse Yahoo RSS XML payload into normalized article dicts compatible with news_rules."""
    clean_sym = canonical_symbol(symbol)
    if not clean_sym or not xml_bytes:
        return []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    articles: list[dict] = []
    for item in root.findall(".//item"):
        title = sanitize_text(item.findtext("title") or "", 300)
        if not title:
            continue
        link = sanitize_text(item.findtext("link") or "", 500)
        desc = sanitize_text(item.findtext("description") or "", 500)
        guid = sanitize_text(item.findtext("guid") or "", 300)
        pub_iso = _parse_pubdate_utc_iso(item.findtext("pubDate"))
        id_seed = f"{clean_sym}|{guid or link or title}"
        art_id = hashlib.sha1(id_seed.encode("utf-8", errors="replace")).hexdigest()[:16]
        articles.append(
            {
                "id": art_id,
                "headline": title,
                "summary": desc,
                "symbols": [clean_sym],
                "created_at": pub_iso,
                "updated_at": pub_iso,
                "source": "yahoo_rss",
                "url": link,
            }
        )
        if len(articles) >= max_items:
            break
    return articles


def _default_fetch_url(url: str, timeout: float = 8.0) -> bytes:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_yahoo_rss_news(
    symbols: Sequence[str],
    *,
    max_per_symbol: int = 8,
    timeout: float = 8.0,
    fetch_url_fn: Optional[Callable[[str], bytes]] = None,
) -> list[dict]:
    """Fetch recent headlines for canonical equity symbols from Yahoo Finance RSS. Fail-open."""
    reader = fetch_url_fn or (lambda url: _default_fetch_url(url, timeout=timeout))
    all_articles: list[dict] = []
    seen_syms: set[str] = set()
    for raw_sym in symbols or ():
        sym = canonical_symbol(raw_sym)
        if not sym or sym in seen_syms:
            continue
        seen_syms.add(sym)
        yahoo_sym = sym.replace(".", "-")
        url = YAHOO_RSS_URL.format(symbol=quote_plus(yahoo_sym))
        try:
            xml_bytes = reader(url)
            all_articles.extend(parse_rss_xml(xml_bytes, sym, max_items=max_per_symbol))
        except Exception:
            continue
    return all_articles
