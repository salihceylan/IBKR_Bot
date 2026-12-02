#!/usr/bin/env bash
# Phase 1 Server Baseline Audit, Consistent Backup, and Restore Drill (Read-Only on Services)
# NEVER restarts Docker, Nginx, or running Alpaca services.
# Usage: bash scripts/server_phase1_audit.sh [output_root]

set -euo pipefail

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_ROOT="${1:-$HOME/phase1_baseline_${STAMP}}"
SECRETS_DIR="${OUT_ROOT}/secrets_restricted"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "${OUT_ROOT}" "${SECRETS_DIR}"
chmod 700 "${SECRETS_DIR}"

echo "[*] Phase 1 server audit output: ${OUT_ROOT}"

# 1. Host resource & service health snapshot (no restarts!)
{
  echo "=== UTC Timestamp ==="
  date -u --iso-8601=seconds
  echo "=== Uptime & Load ==="
  uptime
  echo "=== Memory & Swap (MiB) ==="
  free -m
  echo "=== VMStat (5x1s) ==="
  vmstat 1 5 || true
  echo "=== Disk ==="
  df -h /
  echo "=== Alpaca Services Health ==="
  for svc in alpaca-bot alpaca-bot-live alpaca-dashboard; do
    echo "--- ${svc} ---"
    systemctl show "${svc}" -p ActiveState -p SubState -p NRestarts -p MemoryCurrent -p MainPID -p ExecStart 2>&1 || true
  done
  echo "=== Systemd Timers ==="
  systemctl list-timers --all --no-pager 2>&1 || true
  echo "=== User Crontab ==="
  crontab -l 2>&1 || true
} > "${OUT_ROOT}/server_health_and_timers.txt"

# 2. Save systemd unit definitions (redacting any inline Environment secrets)
mkdir -p "${OUT_ROOT}/systemd_units"
for svc in alpaca-bot alpaca-bot-live alpaca-dashboard; do
  if systemctl cat "${svc}" >/dev/null 2>&1; then
    systemctl cat "${svc}" \
      | sed -E 's/(TOKEN|KEY|SECRET|PASS[^=]*)=.*/\1=<REDACTED>/Ig' \
      > "${OUT_ROOT}/systemd_units/${svc}.service"
  fi
done

# 3. Run Python manifest + consistent snapshot + empty-dir restore drill for Paper & Live
for name in alpaca-py alpaca-py-live; do
  SRC_DIR="$HOME/${name}"
  if [ -d "${SRC_DIR}" ]; then
    echo "[*] Freezing ${SRC_DIR}..."
    python3 "${SCRIPT_DIR}/phase1_baseline.py" \
      --source "${SRC_DIR}" \
      --output "${OUT_ROOT}/${name}" \
      --secrets-dir "${SECRETS_DIR}" \
      --restore-dir "${OUT_ROOT}/${name}_restore_drill"
  else
    echo "[!] Directory not found, skipping: ${SRC_DIR}"
  fi
done

echo "[OK] Phase 1 server baseline complete. Review ${OUT_ROOT}/server_health_and_timers.txt and */restore_report.json"
