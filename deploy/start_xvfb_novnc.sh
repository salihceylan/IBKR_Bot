#!/usr/bin/env bash
# Loopback-only Xvfb + Openbox + x11vnc (127.0.0.1:5900) + noVNC (127.0.0.1:6080)
# + ephemeral token auth gate (127.0.0.1:6081) for Telegram /ekran HTTPS access.
# Never listens on 0.0.0.0.

set -euo pipefail

export DISPLAY=":99"
BOT_ROOT="/home/salihceylan/IBKR_bot"

cleanup() {
  kill $(jobs -p) 2>/dev/null || true
}
trap cleanup EXIT INT TERM

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99

Xvfb :99 -screen 0 1280x800x16 -nolisten tcp &

for _ in $(seq 1 30); do
  if [ -S /tmp/.X11-unix/X99 ]; then
    break
  fi
  sleep 0.2
done

openbox &
sleep 0.5

x11vnc \
  -display :99 \
  -localhost \
  -listen 127.0.0.1 \
  -rfbport 5900 \
  -forever \
  -shared \
  -nopw \
  -noxdamage \
  -bg \
  -o /tmp/ibkr_x11vnc.log

"${BOT_ROOT}/.venv/bin/python" -m ibkr_bot.screen_auth \
  --session-file "${BOT_ROOT}/data/screen_session.json" \
  --host 127.0.0.1 \
  --port 6081 \
  --url-prefix /ibkr-vnc &

exec websockify --web=/usr/share/novnc/ 127.0.0.1:6080 127.0.0.1:5900
