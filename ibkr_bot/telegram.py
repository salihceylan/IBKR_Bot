"""IBKR Paper status & safe control commands. Run with python -m ibkr_bot.telegram.

Pure stdlib + lightweight local modules (ZERO numpy/pandas imports) so memory stays ~15 MiB.
Stays reachable even when IB Gateway is offline. Reads only masked snapshots, equity history,
trade journal, and static company info; writes pause/resume commands to CommandQueue and
issues short-lived one-time HTTPS screen links (/ekran).
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode
from urllib.request import urlopen

from . import company_info, news_ai, news_log, profit_report, trade_journal
from .config import Config, PROJECT_ROOT, mask_account
from .gateway import check_paper_account
from .notifier import SnapshotWatchdog, TelegramNotifier, _parse_iso_utc
from .screen_auth import DEFAULT_TTL_SECONDS, issue_session, revoke_session
from .snapshot import CommandQueue, SnapshotPublisher
from .x11_raise import raise_ibkr_gateway_window


_ALIASES = {
    "help": "yardim",
    "portfolio": "portfoy",
    "pozisyonlar": "portfoy",
    "kazanc": "kar",
    "son_islem": "why",
    "sektor": "sirket",
    "sirketler": "sirket",
    "baslat": "devam",
    "giris": "ekran",
    "buy": "al",
    "alis": "al",
    "satin_al": "al",
    "set": "ayarla",
    "mod": "ayarla",
    "canli": "ayarla",
    "paper": "ayarla",
    "strateji": "ayarla",
    "risk": "ayarla",
}


def _format_age(published_at: Optional[str], *, now: Optional[datetime] = None) -> str:
    dt = _parse_iso_utc(published_at)
    if dt is None:
        return "-"
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    else:
        cur = cur.astimezone(timezone.utc)
    secs = max(0, int((cur - dt).total_seconds()))
    if secs < 90:
        return f"{secs} sn önce"
    mins = secs // 60
    if mins >= 5:
        return f"{mins} dk önce (GECİKMELİ)"
    return f"{mins} dk önce"


def _format_status(snapshot: Optional[dict], *, now: Optional[datetime] = None) -> str:
    if not snapshot:
        return "IBKR Paper izleyicisi çalışıyor. Henüz bot durumu yayımlanmadı. Kontrol: /gateway"
    mode = str(snapshot.get("mode", "paper")).upper()
    acct = snapshot.get("account_masked", "UNSET")
    ro = "SALT OKUNUR" if snapshot.get("read_only", True) else "EMİR AÇIK"
    paused = "DURAKLATILDI" if snapshot.get("manual_pause") else "AKTİF"
    readiness = snapshot.get("readiness") or {}
    connected = bool(readiness.get("connected"))
    conn_txt = "BAĞLI" if connected else "KOPUK"
    ready = "HAZIR" if readiness.get("ready_for_new_orders") else "HAZIR DEĞİL"
    reasons = readiness.get("blocking_reasons") or []
    reason_txt = f" ({', '.join(reasons)})" if reasons else ""
    uncertain = len(snapshot.get("uncertain_orders") or [])
    extra = snapshot.get("extra") or {}
    mkt_val = extra.get("market_open")
    mkt_txt = "AÇIK" if mkt_val is True else ("KAPALI" if mkt_val is False else "-")
    age_txt = _format_age(snapshot.get("published_at"), now=now)
    lines = [
        f"IBKR {mode} [{acct}] | {ro} | {paused}",
        f"Gateway: {conn_txt} | Borsa: {mkt_txt} | Durum: {ready}{reason_txt}",
        f"Belirsiz emir: {uncertain} | Son nabız: {age_txt} ({snapshot.get('published_at', '-')})",
    ]
    if not connected:
        lines.append("Yeniden giriş ekranı için: /ekran")
    return "\n".join(lines)


def _format_account(snapshot: Optional[dict]) -> str:
    if not snapshot or not snapshot.get("account"):
        return "Henüz hesap özeti yayımlanmadı."
    acct = snapshot["account"]
    return (
        f"Hesap: {acct.get('account_id', 'UNSET')} ({snapshot.get('mode', 'paper').upper()})\n"
        f"Özkaynak: ${float(acct.get('equity', 0.0)):,.2f}\n"
        f"USD Nakit: ${float(acct.get('usd_cash', 0.0)):,.2f}\n"
        f"Harcanabilir USD: ${float(acct.get('spendable_usd', 0.0)):,.2f}\n"
        f"Açık Emir Rezervi: ${float(acct.get('reserved_usd_cash', 0.0)):,.2f}\n"
        f"TRY Nakit (işlem dışı): {float(acct.get('try_cash', 0.0)):,.2f} TRY"
    )


def _format_positions(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz pozisyon özeti yayımlanmadı."
    positions = snapshot.get("positions") or {}
    if not positions:
        return "Açık pozisyon yok."
    lines = ["Açık pozisyonlar:"]
    for sym in sorted(positions):
        pos = positions[sym]
        lines.append(
            f"- {sym}: {float(pos.get('qty', 0.0)):g} adet | "
            f"Değer: ${float(pos.get('market_value', 0.0)):,.2f}"
        )
    return "\n".join(lines)


def _format_orders(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz emir özeti yayımlanmadı."
    open_orders = snapshot.get("open_orders") or []
    uncertain = snapshot.get("uncertain_orders") or []
    lines = []
    if open_orders:
        lines.append(f"Açık emirler ({len(open_orders)}):")
        for o in open_orders[:15]:
            owner = "BOT" if o.get("is_bot_order") else "MANUEL"
            lines.append(
                f"- [{owner}] {o.get('symbol')} {str(o.get('side', '')).upper()} "
                f"{o.get('qty')} ({str(o.get('type', '')).upper()} / {o.get('status')})"
            )
    else:
        lines.append("Açık emir yok.")
    if uncertain:
        lines.append(f"BELİRSİZ EMİRLER ({len(uncertain)} - sembol bloklu):")
        for u in uncertain[:10]:
            lines.append(f"- {u.get('symbol')} {u.get('side')} {u.get('qty')} ({u.get('order_ref')})")
    return "\n".join(lines)


def _pct_str(val: Optional[float]) -> str:
    if not isinstance(val, (int, float)):
        return "-"
    return f"{float(val):+.1f}%"


def _rank_pure(symbol: str, values: dict[str, Optional[float]]) -> Optional[tuple[int, int]]:
    usable = {k: round(float(v), 6) for k, v in values.items() if isinstance(v, (int, float))}
    if symbol not in usable or len(usable) < 2:
        return None
    mine = usable[symbol]
    pos = 1 + sum(1 for v in usable.values() if v > mine)
    return pos, len(usable)


def _format_peer_block(symbol: str, sector: str, symbol_stats: dict) -> str:
    if not isinstance(symbol_stats, dict) or not symbol_stats:
        return ""
    peers = list(company_info.peers_of(symbol) or ()) if hasattr(company_info, "peers_of") else []
    etfs = list(company_info.benchmark_etfs(sector) or ()) if hasattr(company_info, "benchmark_etfs") else []
    ordered_stock = [symbol] + [p for p in peers if p != symbol]
    ordered_etf = [e for e in etfs if e not in ordered_stock]
    if len(ordered_stock) <= 1 and not ordered_etf:
        return ""

    lines = ["", "Rakiplere göre (1A / 3A / 12A / Mom / SMA200):"]
    r12 = _rank_pure(symbol, {s: (symbol_stats.get(s) or {}).get("ret_12m") for s in ordered_stock})
    r3 = _rank_pure(symbol, {s: (symbol_stats.get(s) or {}).get("ret_3m") for s in ordered_stock})
    if r12 or r3:
        parts = []
        if r12:
            parts.append(f"12A sıra: {r12[0]}/{r12[1]}")
        if r3:
            parts.append(f"3A sıra: {r3[0]}/{r3[1]}")
        lines.append("Sıralama: " + " | ".join(parts))

    for tag, group in (("Hisse", ordered_stock), ("ETF", ordered_etf)):
        for sym in group:
            st = symbol_stats.get(sym)
            if not isinstance(st, dict) or not st.get("bars"):
                lines.append(f"- {sym} ({tag}): veri yok")
                continue
            lines.append(
                f"- {sym}: {_pct_str(st.get('ret_1m'))} / {_pct_str(st.get('ret_3m'))} / "
                f"{_pct_str(st.get('ret_12m'))} / {_pct_str(st.get('momentum'))} / {_pct_str(st.get('sma200_dist'))}"
            )
    return "\n".join(lines)


def _format_portfolio(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz portföy özeti yayımlanmadı."
    acct = snapshot.get("account") or {}
    positions = snapshot.get("positions") or {}
    eq = float(acct.get("equity", 0.0)) if isinstance(acct, dict) else 0.0
    spendable = float(acct.get("spendable_usd", 0.0)) if isinstance(acct, dict) else 0.0
    lines = [
        f"Portföy ({snapshot.get('account_masked', 'UNSET')}): Özkaynak ${eq:,.2f} | Harcanabilir ${spendable:,.2f}"
    ]
    if not positions:
        lines.append("Açık pozisyon yok.")
        return "\n".join(lines)
    ordered = sorted(
        positions.items(),
        key=lambda kv: float((kv[1] or {}).get("market_value", 0.0)),
        reverse=True,
    )
    for sym, pos in ordered:
        qty = float(pos.get("qty", 0.0))
        mv = float(pos.get("market_value", 0.0))
        wt = (mv / eq * 100.0) if eq > 0 else 0.0
        upl = float(pos.get("unrealized_pl", 0.0))
        upl_pct = float(pos.get("unrealized_plpc", 0.0)) * 100.0
        lines.append(
            f"- {sym}: {qty:g} adet | ${mv:,.2f} (%{wt:.1f}) | K/Z: {upl:+,.2f}$ ({upl_pct:+.1f}%)"
        )
    return "\n".join(lines)


def _format_regime(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz rejim bilgisi yayımlanmadı."
    extra = snapshot.get("extra") or {}
    detail = extra.get("regime_detail") or {}
    regime_on = snapshot.get("regime_on")
    status = "RISK-ON (AÇIK)" if regime_on is True else ("RISK-OFF (KAPALI)" if regime_on is False else "BEKLİYOR")
    if detail and detail.get("close") is not None:
        close_px = detail.get("close")
        sma200 = detail.get("sma200")
        dist = detail.get("dist_pct")
        sma_txt = f"${sma200:,.2f}" if isinstance(sma200, (int, float)) else "-"
        dist_txt = f"{dist:+.2f}%" if isinstance(dist, (int, float)) else "-"
        return (
            f"Piyasa Rejimi (SPY SMA200): {status}\n"
            f"SPY: ${float(close_px):,.2f} | SMA200: {sma_txt} | Fark: {dist_txt}"
        )
    return f"Piyasa Rejimi (SPY SMA200): {status}"


def _format_signals(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz sinyal bilgisi yayımlanmadı."
    extra = snapshot.get("extra") or {}
    sigs = extra.get("signals") or {}
    if not sigs:
        return "Aktif kol sinyali bulunamadı (ETF/tekil sinyal yok)."
    lines = ["Son strateji sinyalleri:"]
    for sym in sorted(sigs):
        lines.append(f"- {sym}: {str(sigs[sym]).upper()}")
    return "\n".join(lines)


def _format_rebalance(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz rebalans özeti yayımlanmadı."
    rec = (snapshot.get("extra") or {}).get("rebalance")
    if not isinstance(rec, dict) or not rec:
        return "Henüz aylık rebalans kaydı oluşmadı."
    target = rec.get("target") or []
    sells = rec.get("sell_pending") or []
    buys = rec.get("buy_pending") or []
    topups = rec.get("topup_pending") or []
    sold = rec.get("sold") or []
    bought = rec.get("bought") or []
    return "\n".join(
        [
            f"Aylık Rebalans ({rec.get('month', '-')} | Gün: {rec.get('day', '-')}):",
            f"Rejim: {'RISK-ON' if rec.get('regime_on') else 'RISK-OFF'}",
            f"Hedef ({len(target)}): {', '.join(target) if target else '-'}",
            f"Bekleyen Satış: {', '.join(sells) if sells else 'yok'} | Tamamlanan: {', '.join(sold) if sold else 'yok'}",
            f"Bekleyen Alış: {', '.join(buys) if buys else 'yok'} | Tamamlanan: {', '.join(bought) if bought else 'yok'}",
            f"Bekleyen Tamamlama: {', '.join(topups) if topups else 'yok'}",
        ]
    )


def _format_market(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz piyasa seans bilgisi yayımlanmadı."
    extra = snapshot.get("extra") or {}
    mkt = extra.get("market_open")
    mkt_txt = "AÇIK" if mkt is True else ("KAPALI" if mkt is False else "-")
    sess = extra.get("session") or {}
    if not isinstance(sess, dict) or not sess:
        return f"ABD Borsası: {mkt_txt}"
    day_type = "İşlem Günü" if sess.get("is_trading_day") else "Tatil / Kapalı"
    early = " (Erken Kapanış)" if sess.get("is_early_close") else ""
    return (
        f"ABD Borsası: {mkt_txt}\n"
        f"Tarih: {sess.get('day', '-')} | {day_type}{early}\n"
        f"Seans (ET): {sess.get('open_et', '-')} – {sess.get('close_et', '-')}"
    )


def _format_recent_trades(journal_dir: Optional[Path], arg: str) -> str:
    if journal_dir is None:
        return "İşlem günlüğü yolu yapılandırılmadı."
    days = 7
    if arg:
        try:
            days = max(1, min(90, int(arg.split()[0])))
        except ValueError:
            return "Kullanım: /islemler [gün_sayısı] (örnek: /islemler 14)"
    entries = trade_journal.read_recent(journal_dir, limit=30)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    recent = []
    for e in entries:
        ts = _parse_iso_utc(e.get("ts"))
        if ts is None or ts >= cutoff:
            recent.append(e)
    if not recent:
        return f"Son {days} günde kayıtlı işlem yok."
    lines = [f"Son {days} gün işlemleri ({len(recent)}):"]
    for item in recent[:15]:
        ts_txt = str(item.get("ts", ""))[:16].replace("T", " ")
        qty = item.get("qty")
        px = item.get("price")
        q_txt = f" {qty:g}" if isinstance(qty, (int, float)) else ""
        p_txt = f" @ ${px:.2f}" if isinstance(px, (int, float)) else ""
        lines.append(f"- [{ts_txt}] {item.get('action', '?')} {item.get('symbol', '?')}{q_txt}{p_txt}")
    return "\n".join(lines)


def _format_news(news_dir: Optional[Path], news_ai_dir: Optional[Path], arg: str) -> str:
    if news_dir is None:
        return "Haber günlüğü yolu yapılandırılmadı."
    sym: Optional[str] = None
    limit = 5
    for tok in (arg or "").split():
        if tok.isdigit():
            limit = max(1, min(20, int(tok)))
        elif sym is None:
            sym = tok.upper().replace("-", ".")
    entries = news_log.read_recent(news_dir, symbol=sym, limit=limit, include_routine=True)
    if not entries:
        return f"{sym + ' için ' if sym else ''}henüz kayıtlı haber bulunamadı."
    ai_map: dict[tuple[str, str], dict] = {}
    if news_ai_dir is not None:
        for d in news_ai.read_recent_decisions(news_ai_dir, symbol=sym, limit=20):
            k = (str(d.get("article_id", "")), str(d.get("symbol", "")).upper())
            ai_map[k] = d
    lines = [f"Son haberler{f' ({sym})' if sym else ''} ({len(entries)}):"]
    for e in entries:
        lvl = e.get("level") or "RUTIN"
        esym = str(e.get("symbol", "?"))
        ts = str(e.get("created_at") or e.get("first_seen_at") or "")[:16].replace("T", " ")
        head = str(e.get("headline", ""))[:120]
        lines.append(f"- [{lvl}] {esym} ({ts}): {head}")
        ai = ai_map.get((str(e.get("id", "")), esym.upper()))
        if ai:
            lines.append(f"  Kalkan ({ai.get('source', 'rules')}, puan={ai.get('score')}): {ai.get('summary_tr', '')}")
    return "\n".join(lines)


def _format_blocklist(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz durum özeti yayımlanmadı."
    extra = snapshot.get("extra") or {}
    bl = extra.get("blocklist") or []
    cd = extra.get("stop_cooldowns") or {}
    lines = [
        f"Engelli semboller ({len(bl)}): {', '.join(bl) if bl else 'yok'}",
    ]
    if cd:
        lines.append("Soğuma / Veto listesi:")
        for s in sorted(cd):
            lines.append(f"- {s} (tarih: {cd[s]})")
    else:
        lines.append("Aktif soğuma / veto sembolü yok.")
    return "\n".join(lines)


def _format_health(snapshot: Optional[dict], *, now: Optional[datetime] = None) -> str:
    if not snapshot:
        return "Henüz sağlık verisi yayımlanmadı."
    rd = snapshot.get("readiness") or {}
    extra = snapshot.get("extra") or {}
    errs = extra.get("last_cycle_errors") or []
    uncertain = snapshot.get("uncertain_orders") or []
    cb = bool(extra.get("circuit_breaker_tripped"))
    quiet = extra.get("quiet_until_utc")
    age_txt = _format_age(snapshot.get("published_at"), now=now)
    return "\n".join(
        [
            f"Sistem Sağlığı ({snapshot.get('account_masked', 'UNSET')}):",
            f"Gateway: {'BAĞLI' if rd.get('connected') else 'KOPUK'} | Hazır: {'EVET' if rd.get('ready_for_new_orders') else 'HAYIR'}",
            f"Son nabız: {age_txt} | Devre kesici: {'TETİKLENDİ' if cb else 'NORMAL'}",
            f"Belirsiz emir: {len(uncertain)} | Sessiz mod: {quiet or 'KAPALI'}",
            f"Son döngü hataları ({len(errs)}): {'; '.join(errs) if errs else 'yok'}",
        ]
    )


def _format_settings(snapshot: Optional[dict]) -> str:
    if not snapshot:
        return "Henüz yapılandırma özeti yayımlanmadı."
    cfg = (snapshot.get("extra") or {}).get("config_summary") or {}
    if not cfg:
        return "Yapılandırma özeti henüz yayımlanmadı."
    return "\n".join(
        [
            f"Bot Ayarları ({snapshot.get('mode', 'paper').upper()} | {snapshot.get('account_masked', 'UNSET')}):",
            f"Salt okunur: {'EVET' if snapshot.get('read_only', True) else 'HAYIR'} | Strateji: {cfg.get('strategy', '-')}",
            f"Top-K: {cfg.get('portfolio_top_k', '-')} | Sektör sınırı: {cfg.get('portfolio_max_per_sector', '-')} | SMA filtre: {cfg.get('portfolio_entry_trend_sma', '-')}",
            f"Pozisyon başı nakit: %{cfg.get('cash_per_trade_percent', '-')} | Felaket stop: -%{cfg.get('disaster_stop_percent', '-')} | Günlük kayıp limiti: -%{cfg.get('max_daily_loss_percent', '-')}",
            f"Nakit parkı: {cfg.get('cash_parking_symbol', '-')} (alt sınır %{cfg.get('cash_parking_min_pct', '-')})",
            f"Haber tarama: {'AÇIK' if cfg.get('news_enabled') else 'KAPALI'} | AI veto: {'AÇIK' if cfg.get('news_ai_veto_enabled') else 'KAPALI'} | AI stop daraltma: {'AÇIK' if cfg.get('news_ai_tighten_stop_enabled') else 'KAPALI'}",
        ]
    )


def _format_company(query: str, snapshot: Optional[dict] = None) -> str:
    q = (query or "").strip()
    if not q:
        positions = (snapshot or {}).get("positions") or {}
        if not positions:
            return "Açık pozisyon yok. Kullanım: /sirket SEMBOL (örnek: /sirket NVDA)"
        acct = (snapshot or {}).get("account") or {}
        eq = float(acct.get("equity", 0.0)) if isinstance(acct, dict) else 0.0
        by_sector: dict[str, float] = {}
        lines = ["Açık pozisyonların sektör dağılımı:"]
        for sym in sorted(positions):
            pos = positions[sym]
            mv = float(pos.get("market_value", 0.0))
            card = company_info.lookup(sym)
            sec = card.sector if card is not None else "Diğer / ETF"
            by_sector[sec] = by_sector.get(sec, 0.0) + mv
        for sec, mv in sorted(by_sector.items(), key=lambda kv: kv[1], reverse=True):
            wt = (mv / eq * 100.0) if eq > 0 else 0.0
            lines.append(f"- {sec}: ${mv:,.2f} (%{wt:.1f})")
        lines.append("\nDetaylı şirket kartı için: /sirket SEMBOL")
        return "\n".join(lines)

    card = company_info.lookup(q)
    if card is not None:
        peers = company_info.peers_of(card.symbol) if hasattr(company_info, "peers_of") else ()
        peer_txt = f"\nRakipler: {', '.join(peers)}" if peers else ""
        held_txt = ""
        positions = (snapshot or {}).get("positions") or {}
        pos = positions.get(card.symbol)
        if isinstance(pos, dict):
            acct = (snapshot or {}).get("account") or {}
            eq = float(acct.get("equity", 0.0)) if isinstance(acct, dict) else 0.0
            mv = float(pos.get("market_value", 0.0))
            wt = (mv / eq * 100.0) if eq > 0 else 0.0
            held_txt = f"\nElde tutulan: {float(pos.get('qty', 0.0)):g} adet | ${mv:,.2f} (%{wt:.1f})"
        symbol_stats = ((snapshot or {}).get("extra") or {}).get("symbol_stats") or {}
        peer_block = _format_peer_block(card.symbol, card.sector, symbol_stats)
        return (
            f"{card.symbol} — {card.name}\n"
            f"Sektör: {card.sector} | İş kolu: {card.industry}\n"
            f"{card.desc}{peer_txt}{held_txt}{peer_block}"
        )
    return f"'{q}' evrende bulunamadı."


def _format_help(topic: str = "") -> str:
    t = _ALIASES.get(topic.strip().lstrip("/").lower(), topic.strip().lstrip("/").lower())
    details = {
        "sat": "Kullanım: /sat SEMBOL\nÖnce onay ister; 5 dakika içinde /onayla veya /iptal ile tamamlanır.",
        "acil_nakit": "Kullanım: /acil_nakit\nTüm açık pozisyonları kapatıp yeni alımları durdurmak için 5 dk onay ister (/onayla / /iptal).",
        "engelle": "Kullanım: /engelle SEMBOL — Sembolü kara listeye ekler (yeni alım yapılmaz).",
        "izin": "Kullanım: /izin SEMBOL — Sembolü kara listeden çıkarır.",
        "sessiz": "Kullanım: /sessiz [saat] — Rutin bildirimleri susturur (varsayılan 12 saat; kritik uyarılar açık kalır).",
        "sirket": "Kullanım: /sirket [SEMBOL] — Sembol yoksa sektör dağılımı; varsa şirket kartı + rakip getirileri.",
        "haberler": "Kullanım: /haberler [SEMBOL] [N] — Son haber kayıtları ve varsa AI Kalkan kararları.",
    }
    if t and t in details:
        return details[t]
    return (
        "Bilgi:\n"
        "/durum — bot, Gateway ve nabız durumu\n"
        "/portfoy (/hesap) — özkaynak ve tüm pozisyonlar\n"
        "/emirler — açık ve belirsiz emirler\n"
        "/islemler [gün] — son günlerin işlem dökümü\n"
        "/why [SEMBOL] — son işlem nedenleri\n"
        "/kar | /performans — K/Z özeti ve MaxDD/getiri\n"
        "/rejim | /sinyaller | /rebalans | /piyasa\n"
        "/sirket [SEMBOL] — sektör dağılımı ve rakip kıyası\n"
        "/haberler [SEMBOL] [N] — haberler ve AI kalkan\n"
        "/engelliler | /saglik | /ayarlar\n\n"
        "Yönetim & İşlem:\n"
        "/ekran | /ekran_kapat | /gateway\n"
        "/durdur | /devam (/baslat)\n"
        "/engelle SEMBOL | /izin SEMBOL\n"
        "/sessiz [saat] | /sesli\n"
        "/sat SEMBOL | /acil_nakit | /onayla | /iptal"
    )


def handle(
    message,
    chat_id,
    account,
    probe=check_paper_account,
    *,
    snapshot_path: Optional[Path] = None,
    command_queue: Optional[CommandQueue] = None,
    screen_base_url: str = "",
    screen_session_path: Optional[Path] = None,
    screen_ttl_seconds: int = DEFAULT_TTL_SECONDS,
    journal_dir: Optional[Path] = None,
    equity_history_path: Optional[Path] = None,
    news_dir: Optional[Path] = None,
    news_ai_dir: Optional[Path] = None,
    raise_window_fn: Optional[Callable[[], bool]] = None,
):
    chat = message.get("chat", {})
    if chat.get("type") != "private" or str(chat.get("id")) != chat_id:
        return None
    words = (message.get("text") or "").split()
    if not words or not words[0].startswith("/"):
        return None
    raw_cmd = words[0].split("@")[0].lstrip("/").lower()
    command = f"/{_ALIASES.get(raw_cmd, raw_cmd)}"
    arg = " ".join(words[1:]).strip()
    snapshot = SnapshotPublisher.read(snapshot_path) if snapshot_path is not None else None

    if command == "/durum":
        return _format_status(snapshot)
    if command == "/hesap":
        return _format_account(snapshot)
    if command == "/portfoy":
        return _format_portfolio(snapshot)
    if command == "/emirler":
        return _format_orders(snapshot)
    if command == "/why":
        if journal_dir is None:
            return "İşlem günlüğü yolu yapılandırılmadı."
        sym = words[1] if len(words) >= 2 else None
        entries = trade_journal.read_recent(journal_dir, symbol=sym, limit=5)
        return trade_journal.format_why(entries, symbol=sym)
    if command == "/islemler":
        return _format_recent_trades(journal_dir, arg)
    if command == "/kar":
        points = profit_report.load_equity_points(equity_history_path) if equity_history_path is not None else []
        cur_eq = (snapshot or {}).get("account", {}).get("equity") if isinstance((snapshot or {}).get("account"), dict) else None
        summary = profit_report.compute_profit_summary(points, current_equity=cur_eq)
        return profit_report.format_profit_report(summary)
    if command == "/performans":
        points = profit_report.load_equity_points(equity_history_path) if equity_history_path is not None else []
        cur_eq = (snapshot or {}).get("account", {}).get("equity") if isinstance((snapshot or {}).get("account"), dict) else None
        metrics = profit_report.compute_performance_metrics(points, current_equity=cur_eq)
        return profit_report.format_performance_report(metrics)
    if command == "/rejim":
        return _format_regime(snapshot)
    if command == "/sinyaller":
        return _format_signals(snapshot)
    if command == "/rebalans":
        return _format_rebalance(snapshot)
    if command == "/piyasa":
        return _format_market(snapshot)
    if command == "/sirket":
        return _format_company(arg, snapshot=snapshot)
    if command == "/haberler":
        return _format_news(news_dir, news_ai_dir, arg)
    if command == "/engelliler":
        return _format_blocklist(snapshot)
    if command == "/saglik":
        return _format_health(snapshot)
    if command == "/ayarlar":
        return _format_settings(snapshot)
    if command in ("/ekran", "/giris"):
        base = (screen_base_url or "").strip().rstrip("/")
        if not base or screen_session_path is None:
            return "Ekran erişim adresi (IBKR_SCREEN_BASE_URL) henüz yapılandırılmadı."
        try:
            raiser = raise_window_fn or raise_ibkr_gateway_window
            raiser()
        except Exception:
            pass
        sess = issue_session(screen_session_path, ttl_seconds=screen_ttl_seconds)
        mins = max(1, int(screen_ttl_seconds // 60))
        return (
            f"IB Gateway giriş ekranı ({mins} dk geçerli, tek kullanımlık link):\n"
            f"{base}/open?token={sess.entry_token}\n\n"
            f"İşiniz bitince kapatmak için: /ekran_kapat"
        )
    if command == "/ekran_kapat":
        if screen_session_path is None:
            return "Ekran oturumu yapılandırılmadı."
        revoked = revoke_session(screen_session_path)
        return "IB Gateway ekran erişimi kapatıldı." if revoked else "Zaten açık bir ekran oturumu yoktu."
    if command == "/durdur":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("pause", args={"reason": "telegram /durdur"}, source="telegram")
        return "Duraklatma komutu kuyruğa alındı. Yeni alımlar durdurulacak."
    if command == "/devam":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("resume", source="telegram")
        return "Devam komutu kuyruğa alındı."
    if command == "/engelle":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        if not arg:
            return "Kullanım: /engelle SEMBOL (örnek: /engelle TSLA)"
        command_queue.enqueue("engelle", args={"symbol": arg.split()[0]}, source="telegram")
        return f"{arg.split()[0].upper()} engelleme komutu kuyruğa alındı."
    if command == "/izin":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        if not arg:
            return "Kullanım: /izin SEMBOL (örnek: /izin TSLA)"
        command_queue.enqueue("izin", args={"symbol": arg.split()[0]}, source="telegram")
        return f"{arg.split()[0].upper()} engelden çıkarma komutu kuyruğa alındı."
    if command == "/sessiz":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        hours = 12
        if arg:
            try:
                hours = max(1, min(168, int(arg.split()[0])))
            except ValueError:
                return "Kullanım: /sessiz [saat] (1..168)"
        command_queue.enqueue("sessiz", args={"hours": hours}, source="telegram")
        return f"Sessiz mod ({hours} saat) kuyruğa alındı."
    if command == "/sesli":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("sesli", source="telegram")
        return "Sesli mod komutu kuyruğa alındı."
    if command == "/sat":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        if not arg:
            return "Kullanım: /sat SEMBOL (örnek: /sat NVDA)"
        command_queue.enqueue("sat", args={"symbol": arg.split()[0]}, source="telegram")
        return f"{arg.split()[0].upper()} manuel satış isteği bota iletildi; onay mesajı bekleniyor."
    if command == "/acil_nakit":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("acil_nakit", source="telegram")
        return "Acil nakit isteği bota iletildi; onay mesajı bekleniyor."
    if command == "/onayla":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("onayla", source="telegram")
        return "Onay komutu bota iletildi."
    if command == "/iptal":
        if command_queue is None:
            return "Komut kuyruğu yapılandırılmadı."
        command_queue.enqueue("iptal", source="telegram")
        return "İptal komutu bota iletildi."
    if command in ("/al", "/ayarla"):
        return "Güvenlik nedeniyle doğrudan manuel alım (/al) ve canlı ayar değişimi (/ayarla) Telegram'dan kapalıdır."
    if command == "/gateway":
        if not account:
            return "Beklenen IBKR Paper hesabı henüz tanımlanmadı."
        try:
            probe(account)
        except (OSError, RuntimeError, ValueError):
            return "Paper bağlantısı doğrulanamadı. Gateway oturumunu, API kurulumunu ve hesap ayarını kontrol edin."
        return "IBKR Paper oturumu ve hesap kimliği doğrulandı."
    if command in ("/start", "/yardim"):
        return _format_help(arg)
    return "Bilinmeyen komut. Tüm komutlar için: /yardim"


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    token = os.getenv("IBKR_TELEGRAM_TOKEN", "").strip()
    chat_id = os.getenv("IBKR_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id.isascii() or not chat_id.isdecimal() or int(chat_id) < 1:
        raise SystemExit("IBKR Telegram token and positive private chat ID required")

    cfg = Config.from_env(load_dotenv_file=False)
    snapshot_path = cfg.snapshot_path if cfg.account else None
    command_queue = (
        CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)
        if cfg.account
        else None
    )
    journal_dir = (cfg.log_dir / "trades") if cfg.account else None
    news_dir = (cfg.log_dir / "news") if cfg.account else None
    news_ai_dir = (cfg.log_dir / "news_ai") if cfg.account else None
    equity_history_path = cfg.equity_history_path if cfg.account else None
    screen_base_url = os.getenv("IBKR_SCREEN_BASE_URL", "").strip()
    screen_session_path = PROJECT_ROOT / "data" / "screen_session.json"

    notifier = TelegramNotifier(token, chat_id)
    watchdog = SnapshotWatchdog(
        snapshot_path,
        notifier,
        stale_seconds=cfg.watchdog_stale_seconds,
        mode=cfg.mode_label,
        account_masked=mask_account(cfg.account),
    )

    def call(method, **params):
        url = f"https://api.telegram.org/bot{token}/{method}"
        with urlopen(url, data=urlencode(params).encode(), timeout=35) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise RuntimeError("Telegram request failed")
        return result["result"]

    offset = None
    delay = 2
    while True:
        try:
            updates = call(
                "getUpdates",
                timeout=25,
                allowed_updates='["message"]',
                **({"offset": offset} if offset is not None else {}),
            )
            for update in updates:
                reply = handle(
                    update.get("message", {}),
                    chat_id,
                    os.getenv("IBKR_ACCOUNT", "") or os.getenv("IBKR_PAPER_ACCOUNT", ""),
                    snapshot_path=snapshot_path,
                    command_queue=command_queue,
                    screen_base_url=screen_base_url,
                    screen_session_path=screen_session_path,
                    journal_dir=journal_dir,
                    equity_history_path=equity_history_path,
                    news_dir=news_dir,
                    news_ai_dir=news_ai_dir,
                )
                if reply:
                    call("sendMessage", chat_id=chat_id, text=reply, disable_web_page_preview="true")
                offset = update["update_id"] + 1
            try:
                watchdog.check()
            except Exception:
                pass
            try:
                raise_ibkr_gateway_window(only_if_hidden=True)
            except Exception:
                pass
            delay = 2
        except (OSError, ValueError, RuntimeError):
            try:
                watchdog.check()
            except Exception:
                pass
            try:
                raise_ibkr_gateway_window(only_if_hidden=True)
            except Exception:
                pass
            print("[WARN] Telegram temporarily unavailable", flush=True)
            time.sleep(delay)
            delay = min(60, delay * 2)


if __name__ == "__main__":
    main()
