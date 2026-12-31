#!/usr/bin/env bash
set -euo pipefail

# Opens a normal (non-kiosk) Chromium window for LiveATC or any web audio.
# Audio played here routes through the Pi's default PipeWire sink and is
# automatically captured by atc-tap.service for live captions + highlighting.

export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export DISPLAY="${DISPLAY:-:0}"

URL="${1:-https://www.liveatc.net/}"
exec chromium \
  --ozone-platform=wayland \
  --user-data-dir="${HOME}/.config/chromium-atc" \
  --no-first-run \
  --no-default-browser-check \
  --window-size=900,640 \
  "${URL}" >/dev/null 2>&1 &
echo "Opened ATC browser window -> ${URL}"
