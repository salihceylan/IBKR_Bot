"""Pure-stdlib loopback-only read-only web dashboard and authenticated command endpoint.

ZERO numpy/pandas dependencies. Never touches IB Gateway or reads broker credentials.
Reads ONLY masked snapshot.json, equity_history.jsonl, trade/news JSONL logs, and non-secret
status fields; writes approved commands strictly into isolated CommandQueue.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from . import news_ai, news_log, profit_report, trade_journal
from .config import Config
from .snapshot import CommandQueue, SnapshotPublisher, _strip_secrets


ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
DASHBOARD_ALLOWED_COMMANDS = frozenset({
    "durdur",
    "devam",
    "engelle",
    "izin",
    "sessiz",
    "sesli",
    "sat",
    "acil_nakit",
    "onayla",
    "iptal",
})

_DASHBOARD_HTML = """<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>IBKR Bot Paneli</title>
  <style>
    :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --ok:#3fb950; --warn:#d29922; --bad:#f85149; --accent:#58a6ff; }
    * { box-sizing:border-box; }
    body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); padding:16px; }
    h1,h2 { margin:0 0 10px; font-weight:600; }
    h1 { font-size:1.25rem; } h2 { font-size:1rem; color:var(--accent); }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); gap:14px; max-width:1280px; margin:0 auto; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px; }
    .wide { grid-column:1 / -1; }
    .kpi { font-size:1.35rem; font-weight:700; margin:4px 0; }
    .muted { color:var(--muted); font-size:0.86rem; }
    .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:0.78rem; font-weight:600; }
    .ok { background:rgba(63,185,80,.18); color:var(--ok); }
    .bad { background:rgba(248,81,73,.18); color:var(--bad); }
    .warn { background:rgba(210,153,34,.18); color:var(--warn); }
    table { width:100%; border-collapse:collapse; font-size:0.88rem; }
    th,td { text-align:left; padding:6px 4px; border-bottom:1px solid var(--border); }
    th { color:var(--muted); font-weight:500; }
    button { background:#21262d; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:6px 10px; cursor:pointer; margin:2px; }
    button:hover { border-color:var(--accent); }
  </style>
</head>
<body>
  <div class="grid">
    <div class="card wide" id="hdr"><h1>IBKR İzleme Paneli</h1><div class="muted" id="meta">Yükleniyor...</div></div>
    <div class="card"><h2>Hesap &amp; Rejim</h2><div id="acct" class="muted">-</div></div>
    <div class="card"><h2>Performans</h2><div id="perf" class="muted">-</div></div>
    <div class="card"><h2>Hızlı Komutlar</h2>
      <div>
        <button onclick="sendCmd('durdur')">Duraklat</button>
        <button onclick="sendCmd('devam')">Devam Et</button>
        <button onclick="sendCmd('sesli')">Sesli Mod</button>
        <button onclick="sendCmd('iptal')">Onayı İptal Et</button>
      </div>
      <div class="muted" id="cmdmsg" style="margin-top:8px;">Komutlar için yönetici parolası gerekir.</div>
    </div>
    <div class="card wide"><h2>Açık Pozisyonlar</h2><div id="pos">-</div></div>
    <div class="card"><h2>Son İşlemler</h2><div id="trades">-</div></div>
    <div class="card"><h2>Son Haberler &amp; Kalkan</h2><div id="news">-</div></div>
  </div>
<script>
async function refresh() {
  const r = await fetch('/api/status');
  if (!r.ok) { document.getElementById('meta').textContent = 'HTTP ' + r.status; return; }
  const d = await r.json();
  const s = d.snapshot || {};
  const rd = s.readiness || {};
  const ex = s.extra || {};
  const eq = (s.account || {}).equity;
  document.getElementById('meta').innerHTML =
    `Mod: <b>${(s.mode||'-').toUpperCase()}</b> [${s.account_masked||'-'}] | ` +
    `<span class="badge ${rd.connected?'ok':'bad'}">${rd.connected?'BAĞLI':'KOPUK'}</span> ` +
    `<span class="badge ${ex.market_open?'ok':'warn'}">${ex.market_open?'BORSA AÇIK':'BORSA KAPALI'}</span> ` +
    `| Güncelleme: ${s.published_at || '-'}`;
  document.getElementById('acct').innerHTML =
    `<div class="kpi">${eq != null ? '$'+Number(eq).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}) : '-'}</div>` +
    `Harcanabilir USD: $${Number((s.account||{}).spendable_usd||0).toLocaleString('en-US',{minimumFractionDigits:2})}<br>` +
    `Rejim (SPY): ${s.regime_on===true?'RISK-ON':(s.regime_on===false?'RISK-OFF':'-')} | Duraklatma: ${s.manual_pause?'EVET':'HAYIR'}`;
  const pf = d.performance || {};
  document.getElementById('perf').innerHTML = pf.days_tracked
    ? `Getiri: ${Number(pf.total_return_pct||0).toFixed(2)}% | MaxDD: ${Number(pf.max_drawdown_pct||0).toFixed(2)}% (${pf.days_tracked} gün)`
    : 'Yeterli geçmiş yok.';
  const pos = s.positions || {};
  const rows = Object.entries(pos).sort((a,b)=>(b[1].market_value||0)-(a[1].market_value||0))
    .map(([sym,p])=>`<tr><td><b>${sym}</b></td><td>${p.qty}</td><td>$${Number(p.market_value||0).toLocaleString('en-US',{minimumFractionDigits:2})}</td><td>${Number(p.unrealized_pl||0).toFixed(2)}$</td></tr>`).join('');
  document.getElementById('pos').innerHTML = rows ? `<table><tr><th>Sembol</th><th>Adet</th><th>Değer</th><th>K/Z</th></tr>${rows}</table>` : 'Açık pozisyon yok.';
  document.getElementById('trades').innerHTML = (d.recent_trades||[]).map(t=>`<div>[${(t.ts||'').slice(0,16)}] <b>${t.action}</b> ${t.symbol} (${t.qty||''})</div>`).join('') || 'Kayıt yok.';
  document.getElementById('news').innerHTML = (d.recent_news||[]).map(n=>`<div>[${n.level||'RUTIN'}] <b>${n.symbol}</b>: ${n.headline}</div>`).join('') || 'Kayıt yok.';
}
async function sendCmd(name) {
  const pw = sessionStorage.getItem('ibkr_pw') || prompt('Dashboard parolası:') || '';
  if (pw) sessionStorage.setItem('ibkr_pw', pw);
  const r = await fetch('/api/command', {
    method:'POST',
    headers:{'Content-Type':'application/json','Authorization':'Bearer '+pw},
    body: JSON.stringify({command:name, args:{}})
  });
  const txt = await r.text();
  document.getElementById('cmdmsg').textContent = `HTTP ${r.status}: ${txt}`;
}
refresh();
setInterval(refresh, 30000);
</script>
</body>
</html>
"""


def validate_bind_host(host: str) -> str:
    clean = (host or "").strip()
    if clean not in ALLOWED_HOSTS:
        raise ValueError(f"Dashboard host must be loopback ({sorted(ALLOWED_HOSTS)}); got {host!r}")
    return clean


def verify_password(auth_header: Optional[str], expected_password: str) -> bool:
    """Constant-time Bearer / HTTP Basic password verification."""
    if not expected_password or not auth_header:
        return False
    raw = auth_header.strip()
    if raw.lower().startswith("bearer "):
        candidate = raw[7:].strip()
        return hmac.compare_digest(candidate, expected_password)
    if raw.lower().startswith("basic "):
        token = raw[6:].strip()
        try:
            decoded = base64.b64decode(token, validate=True).decode("utf-8")
        except Exception:
            return False
        candidate = decoded.split(":", 1)[1] if ":" in decoded else decoded
        return hmac.compare_digest(candidate, expected_password)
    return False


def build_status_payload(cfg: Config) -> dict[str, Any]:
    """Assemble masked, read-only status JSON for GET /api/status (never reads secrets)."""
    snapshot = SnapshotPublisher.read(cfg.snapshot_path)
    cur_eq = (
        snapshot.get("account", {}).get("equity")
        if isinstance(snapshot, dict) and isinstance(snapshot.get("account"), dict)
        else None
    )
    points = profit_report.load_equity_points(cfg.equity_history_path)
    perf = profit_report.compute_performance_metrics(points, current_equity=cur_eq)
    summary = profit_report.compute_profit_summary(points, current_equity=cur_eq)
    trades = trade_journal.read_recent(cfg.log_dir / "trades", limit=15)
    news = news_log.read_recent(cfg.log_dir / "news", limit=15, include_routine=True)
    news_decisions = news_ai.read_recent_decisions(cfg.log_dir / "news_ai", limit=10)
    return _strip_secrets(
        {
            "mode": cfg.mode_label,
            "snapshot": snapshot,
            "performance": perf,
            "profit_summary": summary,
            "recent_trades": trades,
            "recent_news": news,
            "recent_news_ai": news_decisions,
        }
    )


def create_dashboard_server(
    cfg: Config,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    password: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Create a loopback-only HTTP server for IBKR Bot monitoring & gated commands."""
    bind_host = validate_bind_host(host)
    pw = os.getenv("IBKR_DASHBOARD_PASSWORD", "").strip() if password is None else str(password).strip()
    queue = CommandQueue(cfg.command_queue_path, mode=cfg.mode_label, account=cfg.account)

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _require_read_auth(self) -> bool:
            if not pw:
                return True
            if verify_password(self.headers.get("Authorization"), pw):
                return True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="IBKR Dashboard"')
            self.end_headers()
            return False

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if not self._require_read_auth():
                return
            if path == "/":
                raw = _DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/status":
                self._send_json(HTTPStatus.OK, build_status_payload(cfg))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/api/command":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            if not pw:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "IBKR_DASHBOARD_PASSWORD not configured; write commands disabled"},
                )
                return
            if not verify_password(self.headers.get("Authorization"), pw):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 8192:
                    raise ValueError("invalid payload length")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                cmd = str(payload.get("command", "")).strip().lower()
                args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                return
            if cmd not in DASHBOARD_ALLOWED_COMMANDS:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "command_not_allowed"})
                return
            cmd_id = queue.enqueue(cmd, args=args, source="dashboard")
            self._send_json(HTTPStatus.ACCEPTED, {"queued": True, "id": cmd_id, "command": cmd})

    return ThreadingHTTPServer((bind_host, int(port)), _Handler)
