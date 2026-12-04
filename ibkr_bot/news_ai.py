"""Pure-stdlib News AI Shield (Level 1-2-3): Gemini v1 Interactions + deterministic rule fallback.

Zero third-party dependencies (uses urllib.request, never requests, zero numpy/pandas).
API keys are NEVER logged, repr'd, or leaked into exception strings.
Fail-open: always falls back to `score_by_rules` on any network/parse error.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.request import Request, urlopen


DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"

ACTION_NONE = "none"
ACTION_VETO = "veto_buy"
ACTION_TIGHTEN = "tighten_stop"

SEVERE_CATEGORIES = frozenset({
    "iflas",
    "islem_durdurma",
    "sec_doj_suclama",
    "mali_tablo_duzeltme",
})
MODERATE_KRITIK_CATEGORIES = frozenset({
    "tahmin_dusurme",
    "siber_saldiri",
    "temettu_kesintisi",
    "ceo_ayrilik",
})

_CATEGORY_TR_DESC = {
    "iflas": "iflas / odeme acizligi riski",
    "islem_durdurma": "borsa islem durdurma / kottan cikarma riski",
    "sec_doj_suclama": "SEC/DOJ resmi sorusturma veya suclamasi",
    "mali_tablo_duzeltme": "gecmis mali tablolarda yeniden duzenleme / muhasebe sorunu",
    "tahmin_dusurme": "sirketin gelir/kar beklentisini dusurmesi veya geri cekmesi",
    "siber_saldiri": "onemli siber saldiri / veri ihlali",
    "temettu_kesintisi": "temettu kesintisi veya askiya alma",
    "ceo_ayrilik": "ust yonetici (CEO) ayriligi / istifasi",
}

_GEMINI_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {
            "type": "integer",
            "description": "Impact score on stock fundamentals from -10 (catastrophic negative) to +10 (major positive); 0 if noise/opinion.",
        },
        "confidence": {
            "type": "number",
            "description": "Confidence between 0.0 and 1.0 that this headline represents a real, unpriced fundamental event.",
        },
        "summary_tr": {
            "type": "string",
            "description": "1-2 concise Turkish sentences explaining what happened and its risk impact (max 200 chars).",
        },
    },
    "required": ["score", "confidence", "summary_tr"],
}


@dataclass(frozen=True)
class NewsDecision:
    symbol: str
    article_id: str
    headline: str
    categories: tuple[str, ...]
    score: int
    confidence: float
    summary_tr: str
    action: str  # "none" | "veto_buy" | "tighten_stop"
    source: str  # "gemini" | "rules"


def _decide_action(score: int, confidence: float) -> str:
    if score <= -8 and confidence >= 0.70:
        return ACTION_TIGHTEN
    if score <= -6 and confidence >= 0.60:
        return ACTION_VETO
    return ACTION_NONE


def score_by_rules(
    symbol: str,
    article_id: str,
    headline: str,
    categories: Sequence[str],
) -> NewsDecision:
    """Deterministic fallback: works completely offline with zero API key."""
    cats = tuple(str(c) for c in (categories or ()))
    cat_set = set(cats)
    descs = [_CATEGORY_TR_DESC.get(c, c) for c in cats]
    joined = ", ".join(descs) if descs else "kritik baslik"

    if cat_set & SEVERE_CATEGORIES:
        score, conf = -9, 0.90
        action = ACTION_TIGHTEN
        summary = f"Agir yapisal risk ({joined}): yeni alim veto edildi ve acik pozisyon stopu daraltiliyor."
    elif len(cat_set & MODERATE_KRITIK_CATEGORIES) >= 2:
        score, conf = -8, 0.85
        action = ACTION_TIGHTEN
        summary = f"Coklu kritik olumsuz gelisme ({joined}): yeni alim veto edildi ve stop daraltiliyor."
    elif cat_set & MODERATE_KRITIK_CATEGORIES:
        score, conf = -7, 0.80
        action = ACTION_VETO
        summary = f"Olumsuz temel gelisme ({joined}): yeni alim 20 is gunu veto edildi, mevcut stop korunuyor."
    else:
        score, conf = -4, 0.60
        action = ACTION_NONE
        summary = f"Haber izleniyor ({joined}); otomatik mudehale esigi asilmadi."

    return NewsDecision(
        symbol=str(symbol).strip().upper(),
        article_id=str(article_id),
        headline=str(headline or "")[:200],
        categories=cats,
        score=score,
        confidence=conf,
        summary_tr=summary[:240],
        action=action,
        source="rules",
    )


def _call_gemini_interactions(
    api_key: str,
    model: str,
    symbol: str,
    headline: str,
    summary: str,
    categories: Sequence[str],
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Pure-stdlib Gemini v1 Interactions REST call. Never logs or leaks api_key."""
    sys_inst = (
        "You are an institutional equity risk analyst. Evaluate the news headline and summary for ticker "
        f"{symbol}. Ignore clickbait, opinion columns, or retrospectives ('why stock fell'). "
        "Only assign severe negative scores (-8 to -10) for concrete, confirmed fundamental shocks "
        "(bankruptcy, SEC/DOJ charges, accounting restatement, trading halt, severe guidance withdrawal/cut). "
        "Write summary_tr in clear, concise Turkish."
    )
    prompt = (
        f"Ticker: {symbol}\n"
        f"Matched categories: {', '.join(categories)}\n"
        f"Headline: {str(headline or '')[:300]}\n"
        f"Summary: {str(summary or '')[:700]}"
    )
    use_model = (model or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    payload = json.dumps(
        {
            "model": use_model,
            "system_instruction": sys_inst,
            "input": prompt,
            "store": False,
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": _GEMINI_SCHEMA,
            },
        }
    ).encode("utf-8")
    req = Request(
        GEMINI_INTERACTIONS_URL,
        data=payload,
        method="POST",
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            body = json.load(resp)
        out_text = body.get("output_text")
        if not out_text and isinstance(body.get("steps"), list):
            for step in reversed(body["steps"]):
                if isinstance(step, dict) and step.get("type") == "model_output":
                    for part in step.get("content") or ():
                        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                            out_text = part["text"]
                            break
                    if out_text:
                        break
        return json.loads(out_text) if out_text else None
    except Exception:
        return None


def analyze_article(
    symbol: str,
    article_id: str,
    headline: str,
    summary: str = "",
    categories: Sequence[str] = (),
    *,
    api_key: str = "",
    model: str = DEFAULT_GEMINI_MODEL,
) -> NewsDecision:
    """Evaluate a KRITIK headline via Gemini if configured, else deterministic rules. Never raises."""
    clean_key = str(api_key or "").strip()
    if clean_key:
        parsed = _call_gemini_interactions(clean_key, model, symbol, headline, summary, categories)
        if isinstance(parsed, dict):
            try:
                score = max(-10, min(10, int(parsed["score"])))
                conf = max(0.0, min(1.0, float(parsed["confidence"])))
                sum_tr = str(parsed.get("summary_tr") or "").strip()[:240]
                if sum_tr:
                    return NewsDecision(
                        symbol=str(symbol).strip().upper(),
                        article_id=str(article_id),
                        headline=str(headline or "")[:200],
                        categories=tuple(str(c) for c in (categories or ())),
                        score=score,
                        confidence=conf,
                        summary_tr=sum_tr,
                        action=_decide_action(score, conf),
                        source="gemini",
                    )
            except (KeyError, TypeError, ValueError):
                pass
    return score_by_rules(symbol, article_id, headline, categories)


def log_decision(decision: NewsDecision, now: datetime | None = None, log_dir: Path | None = None) -> bool:
    """Append AI/rule decision to logs/news_ai/YYYY-MM.jsonl (fail-open)."""
    if log_dir is None:
        return False
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    target_dir = Path(log_dir)
    path = target_dir / f"{stamp:%Y-%m}.jsonl"
    record = {
        "at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "symbol": decision.symbol,
        "article_id": decision.article_id,
        "headline": decision.headline,
        "categories": list(decision.categories),
        "score": decision.score,
        "confidence": round(decision.confidence, 2),
        "action": decision.action,
        "source": decision.source,
        "summary_tr": decision.summary_tr,
    }
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def read_recent_decisions(
    log_dir: Path,
    *,
    symbol: Optional[str] = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Read newest AI decisions from YYYY-MM.jsonl files (fail-open, newest first)."""
    try:
        base = Path(log_dir)
        if not base.exists():
            return []
        target_sym = symbol.strip().upper().replace("-", ".") if symbol else None
        max_items = max(1, min(50, int(limit)))
        files = sorted(base.glob("????-??.jsonl"), reverse=True)
        matches: list[dict[str, Any]] = []
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(item, dict):
                    continue
                if target_sym and str(item.get("symbol", "")).upper() != target_sym:
                    continue
                matches.append(item)
                if len(matches) >= max_items:
                    return matches
        return matches
    except Exception:
        return []
