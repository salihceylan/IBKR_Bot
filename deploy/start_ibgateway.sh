#!/usr/bin/env bash
# Wrapper that stays alive across IB Gateway's built-in daily Auto Restart
# (prevents systemd KillMode=control-group from killing the newly spawned GWClient JVM).
set -euo pipefail
export DISPLAY=":99"
/home/salihceylan/Jts/ibgateway/ibgateway &
sleep 8
while pgrep -u "${USER:-salihceylan}" -f 'install4j\.ibgateway\.GWClient' >/dev/null 2>&1; do
  sleep 5
done
