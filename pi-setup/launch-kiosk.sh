#!/usr/bin/env bash
set -u

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
URL="http://127.0.0.1:8080/"
HEALTH_URL="http://127.0.0.1:8080/api/health"
PROFILE_DIR="${HOME}/.config/chromium-kiosk"

# Keep portable HDMI display awake indefinitely.
pkill swayidle 2>/dev/null || true
if command -v wlopm >/dev/null 2>&1; then
  wlopm --on '*' 2>/dev/null || true
fi

# Find Chromium executable.
CHROME_BIN=""
if command -v chromium >/dev/null 2>&1; then
  CHROME_BIN="$(command -v chromium)"
elif command -v chromium-browser >/dev/null 2>&1; then
  CHROME_BIN="$(command -v chromium-browser)"
else
  echo "Chromium is not installed." >&2
  exit 1
fi

# Wait for local backend server to answer (up to 60 seconds).
for _ in $(seq 1 60); do
  if curl -sf "${HEALTH_URL}" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

mkdir -p "${PROFILE_DIR}/Default"

# Prevent "Restore pages?" crash bubble after power loss.
reset_crash_flag() {
  local prefs="${PROFILE_DIR}/Default/Preferences"
  if [[ -f "${prefs}" ]]; then
    python3 - "${prefs}" <<'PY' 2>/dev/null || true
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
data = json.loads(p.read_text(encoding="utf-8"))
prof = data.setdefault("profile", {})
prof["exited_cleanly"] = True
prof["exit_type"] = "Normal"
p.write_text(json.dumps(data), encoding="utf-8")
PY
  fi
}

PLATFORM_FLAG=()
if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
  PLATFORM_FLAG=(--ozone-platform=wayland)
fi

while true; do
  reset_crash_flag
  "${CHROME_BIN}" \
    "${PLATFORM_FLAG[@]}" \
    --user-data-dir="${PROFILE_DIR}" \
    --kiosk \
    --noerrdialogs \
    --disable-infobars \
    --no-first-run \
    --disable-session-crashed-bubble \
    --disable-component-update \
    --disable-features=Translate,MediaRouter \
    --check-for-update-interval=31536000 \
    --password-store=basic \
    --autoplay-policy=no-user-gesture-required \
    --disable-gpu \
    --disable-gpu-compositing \
    --disable-gpu-rasterization \
    --disable-accelerated-2d-canvas \
    --overscroll-history-navigation=0 \
    "${URL}"
  rc=$?
  if [[ "${rc}" -eq 0 ]]; then
    # Clean exit (e.g. user pressed Alt+F4 / Ctrl+Q to access desktop).
    exit 0
  fi
  sleep 3
done
