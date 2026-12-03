#!/usr/bin/env bash
# Idempotently configure Openbox so IBKR Gateway has no minimize button,
# cannot start iconified, and always stays in the 'above' window layer.

set -euo pipefail

SRC_RC="/etc/xdg/openbox/rc.xml"
DST_DIR="${HOME}/.config/openbox"
DST_RC="${DST_DIR}/rc.xml"

if [ ! -f "${SRC_RC}" ]; then
  exit 0
fi

mkdir -p "${DST_DIR}"

python3 - "${SRC_RC}" "${DST_RC}" <<'PY'
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])

text = src.read_text(encoding="utf-8")

# Remove 'I' (Iconify/Minimize) from window titlebars so accidental '-' click cannot hide Gateway
if "<titleLayout>NLIMC</titleLayout>" in text:
    text = text.replace("<titleLayout>NLIMC</titleLayout>", "<titleLayout>NLMC</titleLayout>", 1)

marker = "<!-- ibkr-keep-gateway-visible -->"
rules = f"""{marker}
  <application class="*ibgateway*">
    <layer>above</layer>
    <iconic>no</iconic>
    <focus>yes</focus>
  </application>
  <application title="*IBKR Gateway*">
    <layer>above</layer>
    <iconic>no</iconic>
    <focus>yes</focus>
  </application>"""

if marker not in text and "<applications>" in text:
    text = text.replace("<applications>", "<applications>\n" + rules, 1)

# Validate XML before writing atomically
ET.fromstring(text)

fd, tmp_name = tempfile.mkstemp(prefix=".rc.", suffix=".xml", dir=str(dst.parent))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp_name, dst)
except Exception:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    raise
PY

if [ -S /tmp/.X11-unix/X99 ] && command -v openbox >/dev/null 2>&1; then
  DISPLAY=:99 openbox --reconfigure || true
fi
