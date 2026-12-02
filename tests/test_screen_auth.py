"""Tests for ephemeral one-time-token noVNC screen auth and Telegram /ekran commands."""

from pathlib import Path

from ibkr_bot.screen_auth import (
    COOKIE_NAME,
    issue_session,
    redeem_entry_token,
    revoke_session,
    verify_session_cookie,
)
from ibkr_bot.telegram import handle as telegram_handle


def test_screen_session_one_time_redeem_expiry_and_revoke(tmp_path: Path):
    sess_file = tmp_path / "screen_session.json"
    clock = [1000.0]

    # Closed by default
    assert verify_session_cookie(sess_file, f"{COOKIE_NAME}=anything", now_fn=lambda: clock[0]) is False

    sess = issue_session(sess_file, ttl_seconds=600, now_fn=lambda: clock[0])

    # Preview crawlers must NOT consume the one-time token
    assert redeem_entry_token(sess_file, sess.entry_token, user_agent="TelegramBot (like TwitterBot)", now_fn=lambda: clock[0]) is None

    # Wrong token fails
    assert redeem_entry_token(sess_file, "wrong-token", user_agent="Mozilla/5.0", now_fn=lambda: clock[0]) is None

    # First real browser hit succeeds and returns cookie
    redeemed = redeem_entry_token(sess_file, sess.entry_token, user_agent="Mozilla/5.0", now_fn=lambda: clock[0])
    assert redeemed is not None
    cookie_val, remaining = redeemed
    assert cookie_val == sess.session_cookie
    assert remaining == 600

    # Second hit within short TTL still succeeds (supports Telegram -> Chrome/Safari handoff)
    redeemed_again = redeem_entry_token(sess_file, sess.entry_token, user_agent="Mozilla/5.0", now_fn=lambda: clock[0])
    assert redeemed_again is not None and redeemed_again[0] == sess.session_cookie

    # Valid cookie verifies cleanly; wrong cookie rejected
    assert verify_session_cookie(sess_file, f"{COOKIE_NAME}={cookie_val}", now_fn=lambda: clock[0]) is True
    assert verify_session_cookie(sess_file, f"{COOKIE_NAME}=bad", now_fn=lambda: clock[0]) is False

    # After expiry -> rejected
    clock[0] = 1601.0
    assert verify_session_cookie(sess_file, f"{COOKIE_NAME}={cookie_val}", now_fn=lambda: clock[0]) is False

    # Re-issue then explicitly revoke
    clock[0] = 2000.0
    sess2 = issue_session(sess_file, ttl_seconds=600, now_fn=lambda: clock[0])
    assert revoke_session(sess_file) is True
    assert redeem_entry_token(sess_file, sess2.entry_token, user_agent="Mozilla/5.0", now_fn=lambda: clock[0]) is None


def test_telegram_ekran_and_ekran_kapat(tmp_path: Path):
    sess_file = tmp_path / "screen_session.json"
    base_url = "https://example.test/ibkr-vnc"

    # Unauthorized chat cannot open screen
    assert telegram_handle(
        {"chat": {"type": "private", "id": 999}, "text": "/ekran"},
        "1",
        "DUR123456",
        screen_base_url=base_url,
        screen_session_path=sess_file,
    ) is None
    assert not sess_file.exists()

    # Authorized private chat receives one-time URL
    reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/ekran"},
        "1",
        "DUR123456",
        screen_base_url=base_url,
        screen_session_path=sess_file,
    )
    assert reply is not None
    assert "https://example.test/ibkr-vnc/open?token=" in reply
    assert sess_file.exists()

    # /ekran_kapat immediately revokes session
    close_reply = telegram_handle(
        {"chat": {"type": "private", "id": 1}, "text": "/ekran_kapat"},
        "1",
        "DUR123456",
        screen_base_url=base_url,
        screen_session_path=sess_file,
    )
    assert "kapatıldı" in close_reply
    assert not sess_file.exists()
