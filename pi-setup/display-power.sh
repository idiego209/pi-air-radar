#!/usr/bin/env bash
set -euo pipefail

# Control HDMI-A-1 power cleanly via wlopm (Wayland Output Power Management).
# Usage: display-power.sh {on|off|status}

ACTION="${1:-status}"
OUTPUT_NAME="${2:-HDMI-A-1}"
UID_NUM="$(id -u)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${UID_NUM}}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"

case "${ACTION}" in
  on)
    /usr/bin/wlopm --on "${OUTPUT_NAME}"
    ;;
  off)
    /usr/bin/wlopm --off "${OUTPUT_NAME}"
    ;;
  status)
    /usr/bin/wlopm
    ;;
  *)
    echo "Usage: $0 {on|off|status} [output]" >&2
    exit 1
    ;;
esac
