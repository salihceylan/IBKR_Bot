#!/usr/bin/env bash
# Loopback-only Xvfb + Openbox + x11vnc (127.0.0.1:5900) + noVNC/websockify (127.0.0.1:6080)
# Never listens on 0.0.0.0; access strictly via SSH port forwarding:
#   ssh -L 6080:127.0.0.1:6080 <user>@<host>  ->  http://127.0.0.1:6080/vnc.html

set -euo pipefail

export DISPLAY=":99"

cleanup() {
  kill $(jobs -p) 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# Clean stale lock if previous crash left one behind
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99

Xvfb :99 -screen 0 1280x800x16 -nolisten tcp &
XVFB_PID=$!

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

exec websockify --web=/usr/share/novnc/ 127.0.0.1:6080 127.0.0.1:5900
