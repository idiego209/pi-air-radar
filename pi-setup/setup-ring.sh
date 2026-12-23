#!/usr/bin/env bash
set -euo pipefail

# Private local helper to link a Ring account (refresh token only — password never stored!).
# Run directly on the Raspberry Pi via SSH.

BRIDGE_DIR="/opt/pi-air-radar/ring-bridge"
CREDS_FILE="/opt/pi-air-radar/data/ring-credentials.json"
CLI="${BRIDGE_DIR}/node_modules/.bin/ring-auth-cli"

echo "=== Pi Air Radar — Ring Battery Doorbell Setup ==="
echo "Tip: For least-privilege security, you can invite a secondary Shared User"
echo "Ring account limited to just your doorbell."
echo ""

if [[ ! -x "${CLI}" ]]; then
  echo "ring-auth-cli not found at ${CLI}. Ensure npm install succeeded." >&2
  exit 1
fi

echo "Run the 2FA login below, then copy ONLY the refreshToken value printed at the end."
echo ""
"${CLI}"
echo ""
read -r -s -p "Paste the Ring refreshToken (hidden): " RING_TOKEN
echo ""
RING_TOKEN="$(printf '%s' "${RING_TOKEN}" | tr -d '[:space:]')"
if [[ -z "${RING_TOKEN}" ]]; then
  echo "refreshToken cannot be empty." >&2
  exit 1
fi

export RING_TOKEN CREDS_FILE
python3 - <<'PY'
import json, os, pathlib
out = pathlib.Path(os.environ["CREDS_FILE"])
out.parent.mkdir(parents=True, exist_ok=True)
tmp = out.with_suffix(".tmp")
tmp.write_text(json.dumps({"refreshToken": os.environ["RING_TOKEN"]}, indent=2) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
tmp.replace(out)
print(f"Saved Ring refresh token securely to {out} (mode 0600).")
PY

sudo chown pi:pi "${CREDS_FILE}" 2>/dev/null || true
sudo systemctl restart pi-air-radar-ring.service
echo "Restarted pi-air-radar-ring.service — Ring doorbell & motion alerts are now active!"
