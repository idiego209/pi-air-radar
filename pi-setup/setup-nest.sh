#!/usr/bin/env bash
set -euo pipefail

# Private local helper to link Google Nest Device Access (SDM) + Pub/Sub pull to Pi Air Radar.
# Run directly on the Raspberry Pi via SSH — secrets never leave the device!
# Pass --reauth to reuse existing project_id/client_id/client_secret/subscription and mint a fresh refresh_token.

CREDS_FILE="/opt/pi-air-radar/data/nest-credentials.json"
echo "=== Pi Air Radar — Google Nest Battery Camera Setup ==="

if [[ "${1:-}" == "--reauth" && -f "${CREDS_FILE}" ]]; then
  echo "Reusing existing settings from ${CREDS_FILE} to mint a fresh refresh_token."
  read -r PROJECT_ID CLIENT_ID CLIENT_SECRET SUBSCRIPTION < <(python3 - <<'PY'
import json, pathlib
d = json.loads(pathlib.Path("/opt/pi-air-radar/data/nest-credentials.json").read_text())
print(d["project_id"].strip(), d["client_id"].strip(), d["client_secret"].strip(), d["subscription"].strip())
PY
)
else
  echo "Credentials will be written ONLY to ${CREDS_FILE} (mode 0600)."
  echo ""
  read -r -p "Device Access Project ID (UUID from console.nest.google.com/device-access): " PROJECT_ID
  read -r -p "GCP OAuth Client ID (ends with .apps.googleusercontent.com): " CLIENT_ID
  read -r -s -p "GCP OAuth Client Secret (hidden): " CLIENT_SECRET
  echo ""
  read -r -p "GCP Pub/Sub Subscription (projects/<gcp-id>/subscriptions/<name>): " SUBSCRIPTION
fi

# Trim accidental whitespace around pasted values.
PROJECT_ID="$(printf '%s' "${PROJECT_ID}" | tr -d '[:space:]')"
CLIENT_ID="$(printf '%s' "${CLIENT_ID}" | tr -d '[:space:]')"
CLIENT_SECRET="$(printf '%s' "${CLIENT_SECRET}" | tr -d '[:space:]')"
SUBSCRIPTION="$(printf '%s' "${SUBSCRIPTION}" | tr -d '[:space:]')"

if [[ -z "${PROJECT_ID}" || -z "${CLIENT_ID}" || -z "${CLIENT_SECRET}" || -z "${SUBSCRIPTION}" ]]; then
  echo "All 4 values are required." >&2
  exit 1
fi

AUTH_URL="https://nestservices.google.com/partnerconnections/${PROJECT_ID}/auth?redirect_uri=https://www.google.com&access_type=offline&prompt=consent&client_id=${CLIENT_ID}&response_type=code&scope=https://www.googleapis.com/auth/sdm.service%20https://www.googleapis.com/auth/pubsub"

echo ""
echo "1. Open this URL in your browser and approve access to your Nest camera(s):"
echo ""
echo "${AUTH_URL}"
echo ""
echo "2. After authorizing, Google redirects to https://www.google.com/?code=4/0A...&scope=..."
read -r -p "Paste the FULL redirect URL (or just the code value): " REDIRECT_INPUT

export PROJECT_ID CLIENT_ID CLIENT_SECRET SUBSCRIPTION REDIRECT_INPUT CREDS_FILE
python3 - <<'PY'
import json, os, pathlib, urllib.parse, urllib.request

inp = os.environ["REDIRECT_INPUT"].strip()
if inp.startswith("http"):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(inp).query)
    code = (q.get("code") or [""])[0]
else:
    code = inp
if not code:
    raise SystemExit("Could not extract OAuth authorization code.")

body = urllib.parse.urlencode({
    "client_id": os.environ["CLIENT_ID"],
    "client_secret": os.environ["CLIENT_SECRET"],
    "code": code,
    "grant_type": "authorization_code",
    "redirect_uri": "https://www.google.com",
}).encode("utf-8")

req = urllib.request.Request(
    "https://oauth2.googleapis.com/token",
    data=body,
    headers={"Content-Type": "application/x-www-form-urlencoded"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=15) as r:
    tok = json.loads(r.read().decode("utf-8"))

refresh = tok.get("refresh_token")
access = tok.get("access_token")
if not refresh or not access:
    raise SystemExit(f"Google did not return a refresh_token (response keys: {list(tok.keys())}). Make sure prompt=consent was included.")

proj = os.environ["PROJECT_ID"].strip()
dreq = urllib.request.Request(
    f"https://smartdevicemanagement.googleapis.com/v1/enterprises/{urllib.parse.quote(proj)}/devices",
    headers={"Authorization": f"Bearer {access}"},
)
with urllib.request.urlopen(dreq, timeout=15) as r:
    devs = json.loads(r.read().decode("utf-8")).get("devices") or []

print(f"\nVerified {len(devs)} Google device(s):")
for d in devs:
    info = (d.get("traits") or {}).get("sdm.devices.traits.Info") or {}
    rels = d.get("parentRelations") or []
    room = rels[0].get("displayName") if rels else ""
    print(f"  - {d.get('type', '').rsplit('.', 1)[-1]}: {info.get('customName') or room or 'Unnamed'}")

creds = {
    "project_id": proj,
    "client_id": os.environ["CLIENT_ID"].strip(),
    "client_secret": os.environ["CLIENT_SECRET"].strip(),
    "refresh_token": refresh,
    "subscription": os.environ["SUBSCRIPTION"].strip(),
}
out = pathlib.Path(os.environ["CREDS_FILE"])
out.parent.mkdir(parents=True, exist_ok=True)
tmp = out.with_suffix(".tmp")
tmp.write_text(json.dumps(creds, indent=2) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
tmp.replace(out)
print(f"\nSaved securely to {out} (mode 0600).")
PY

sudo chown pi:pi "${CREDS_FILE}" 2>/dev/null || true
sudo systemctl restart pi-air-radar.service
echo "Restarted pi-air-radar.service — live camera event alerts are now active!"
