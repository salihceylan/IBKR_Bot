"""Ephemeral one-time-token auth gate for loopback noVNC IB Gateway screen access.

Security model:
- Normally CLOSED (403 Forbidden) when no active session file exists.
- Authorized Telegram /ekran command issues a 32-byte one-time entry token + separate
  32-byte session cookie valid for a short TTL (default 10 minutes).
- First real browser hit on /open?token=<entry_token> redeems the entry token (one-time),
  sets an HttpOnly + Secure + SameSite=Strict cookie, and redirects to noVNC.
- Preview crawlers (HEAD / TelegramBot / WhatsApp / etc.) never consume the entry token.
- Every noVNC HTTP + WebSocket request is verified via Nginx auth_request -> /verify.
- /ekran_kapat revokes both entry token and session cookie immediately.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse


COOKIE_NAME = "ibkr_vnc_sid"
DEFAULT_TTL_SECONDS = 600
_PREVIEW_UA_FRAGMENTS = ("telegrambot", "whatsapp", "slackbot", "twitterbot", "facebookexternalhit", "discordbot")


@dataclass(frozen=True)
class ScreenSession:
    entry_token: str
    session_cookie: str
    issued_at: float
    expires_at: float
    entry_used: bool = False


def _atomic_write_json(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":  # pragma: no cover - Linux permissions
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_raw(path: Path) -> Optional[dict]:
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def issue_session(
    session_path: Path,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now_fn=time.time,
) -> ScreenSession:
    now = float(now_fn())
    ttl = max(60, min(3600, int(ttl_seconds)))
    sess = ScreenSession(
        entry_token=secrets.token_urlsafe(32),
        session_cookie=secrets.token_urlsafe(32),
        issued_at=now,
        expires_at=now + ttl,
        entry_used=False,
    )
    _atomic_write_json(
        Path(session_path),
        {
            "entry_token": sess.entry_token,
            "session_cookie": sess.session_cookie,
            "issued_at": sess.issued_at,
            "expires_at": sess.expires_at,
            "entry_used": False,
        },
    )
    return sess


def revoke_session(session_path: Path) -> bool:
    path = Path(session_path)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def is_preview_bot(user_agent: str) -> bool:
    low = (user_agent or "").lower()
    return any(frag in low for frag in _PREVIEW_UA_FRAGMENTS)


def redeem_entry_token(
    session_path: Path,
    token: str,
    *,
    user_agent: str = "",
    now_fn=time.time,
) -> Optional[tuple[str, int]]:
    """Validate and consume one-time entry token. Returns (cookie_value, remaining_seconds) or None."""
    if not token or is_preview_bot(user_agent):
        return None
    raw = _load_raw(session_path)
    if not raw:
        return None
    now = float(now_fn())
    expires_at = float(raw.get("expires_at", 0.0))
    if now >= expires_at:
        revoke_session(session_path)
        return None
    if bool(raw.get("entry_used", False)):
        return None
    expected = str(raw.get("entry_token", ""))
    if not expected or not hmac.compare_digest(expected, str(token)):
        return None

    # Mark entry token consumed (one-time) while keeping session_cookie active until expires_at
    raw["entry_used"] = True
    _atomic_write_json(Path(session_path), raw)
    remaining = max(1, int(expires_at - now))
    return str(raw.get("session_cookie", "")), remaining


def verify_session_cookie(
    session_path: Path,
    cookie_header: str,
    *,
    now_fn=time.time,
) -> bool:
    """Verify active session cookie for Nginx auth_request."""
    if not cookie_header:
        return False
    raw = _load_raw(session_path)
    if not raw:
        return False
    now = float(now_fn())
    if now >= float(raw.get("expires_at", 0.0)):
        revoke_session(session_path)
        return False
    expected = str(raw.get("session_cookie", ""))
    if not expected:
        return False

    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return False
    morsel = jar.get(COOKIE_NAME)
    if morsel is None:
        return False
    return hmac.compare_digest(expected, str(morsel.value))


def make_handler(session_path: Path, *, url_prefix: str = "/ibkr-vnc"):
    clean_prefix = "/" + url_prefix.strip("/")
    ws_path = clean_prefix.lstrip("/") + "/websockify"

    class _AuthHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - suppress raw token query logging!
            return

        def do_HEAD(self):  # noqa: N802
            # Never consume one-time tokens on HEAD probes
            self.send_response(405)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/verify":
                ok = verify_session_cookie(session_path, self.headers.get("Cookie", ""))
                self.send_response(204 if ok else 403)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if parsed.path == "/open":
                params = parse_qs(parsed.query)
                token = (params.get("token") or [""])[0]
                ua = self.headers.get("User-Agent", "")
                redeemed = redeem_entry_token(session_path, token, user_agent=ua)
                if redeemed is None:
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(b"Access denied or link expired. Request a new link with /ekran in Telegram.\n")
                    return

                cookie_val, remaining = redeemed
                target = f"{clean_prefix}/vnc.html?autoconnect=true&resize=scale&path={ws_path}"
                self.send_response(302)
                self.send_header(
                    "Set-Cookie",
                    f"{COOKIE_NAME}={cookie_val}; Path={clean_prefix}/; Max-Age={remaining}; "
                    f"HttpOnly; Secure; SameSite=Strict",
                )
                self.send_header("Location", target)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            self.send_response(404)
            self.end_headers()

    return _AuthHandler


def serve(session_path: Path, *, host: str = "127.0.0.1", port: int = 6081, url_prefix: str = "/ibkr-vnc") -> None:
    server = ThreadingHTTPServer((host, int(port)), make_handler(session_path, url_prefix=url_prefix))
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Loopback auth_request server for IBKR noVNC screen")
    parser.add_argument(
        "--session-file",
        default=str(Path(__file__).resolve().parent.parent / "data" / "screen_session.json"),
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6081)
    parser.add_argument("--url-prefix", default="/ibkr-vnc")
    args = parser.parse_args()
    serve(Path(args.session_file), host=args.host, port=args.port, url_prefix=args.url_prefix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
