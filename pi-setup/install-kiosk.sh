#!/usr/bin/env bash
set -euo pipefail

# Pi Air Radar — idempotent installer for Raspberry Pi OS Trixie (64-bit Desktop)
# Usage: sudo bash install-kiosk.sh [target_user]

LOG_FILE="/var/log/pi-air-radar-install.log"
mkdir -p "$(dirname "$LOG_FILE")"
exec > >(tee -a "$LOG_FILE") 2>&1

echo "=== [$(date -Is)] Starting Pi Air Radar installation ==="

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/server.py" ]]; then
  SRC_DIR="${SCRIPT_DIR}"
elif [[ -f "${SCRIPT_DIR}/../server.py" ]]; then
  SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
else
  echo "Could not locate server.py next to ${SCRIPT_DIR}." >&2
  exit 1
fi

TARGET_USER="${1:-}"
if [[ -z "${TARGET_USER}" && -f "${SRC_DIR}/target_user" ]]; then
  TARGET_USER="$(tr -d '[:space:]' < "${SRC_DIR}/target_user")"
fi
if [[ -z "${TARGET_USER}" ]]; then
  TARGET_USER="$(awk -F: '$3 >= 1000 && $3 < 60000 { print $1; exit }' /etc/passwd)"
fi
if [[ -z "${TARGET_USER}" ]] || ! id "${TARGET_USER}" >/dev/null 2>&1; then
  echo "Target user '${TARGET_USER}' not found." >&2
  exit 1
fi

TARGET_HOME="$(eval echo "~${TARGET_USER}")"
APP_DIR="/opt/pi-air-radar"
echo "Installing for user '${TARGET_USER}' (home: ${TARGET_HOME}) from ${SRC_DIR}"

# 1. Install app files without overwriting user config/caches on upgrades.
mkdir -p "${APP_DIR}/data" "${APP_DIR}/static"
cp -f "${SRC_DIR}/server.py" "${APP_DIR}/server.py"
if [[ -f "${SRC_DIR}/collectors.py" ]]; then
  cp -f "${SRC_DIR}/collectors.py" "${APP_DIR}/collectors.py"
fi
if [[ -f "${SRC_DIR}/nest.py" ]]; then
  cp -f "${SRC_DIR}/nest.py" "${APP_DIR}/nest.py"
fi
cp -rf "${SRC_DIR}/static/." "${APP_DIR}/static/"
if [[ -f "${SRC_DIR}/pi-setup/launch-kiosk.sh" ]]; then
  cp -f "${SRC_DIR}/pi-setup/launch-kiosk.sh" "${APP_DIR}/launch-kiosk.sh"
elif [[ -f "${SRC_DIR}/launch-kiosk.sh" ]]; then
  cp -f "${SRC_DIR}/launch-kiosk.sh" "${APP_DIR}/launch-kiosk.sh"
else
  echo "Could not locate launch-kiosk.sh." >&2
  exit 1
fi

chmod +x "${APP_DIR}/server.py" "${APP_DIR}/launch-kiosk.sh"
chown -R "${TARGET_USER}:${TARGET_USER}" "${APP_DIR}"

# 2. Ensure Chromium is installed (2026-12-22 Trixie Desktop ships browser-choice only).
if ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1; then
  echo "Waiting for network connectivity before installing Chromium..."
  for i in $(seq 1 90); do
    if getent hosts deb.debian.org >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o DPkg::Lock::Timeout=120 update
  apt-get -o DPkg::Lock::Timeout=120 install -y chromium
fi

# 3. Install systemd service for the local radar backend.
cat > /etc/systemd/system/pi-air-radar.service <<EOF
[Unit]
Description=Pi Air Radar live ADS-B web server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${TARGET_USER}
Group=${TARGET_USER}
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/python3 ${APP_DIR}/server.py --host 0.0.0.0 --port 8080 --data-dir ${APP_DIR}/data
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable pi-air-radar.service
systemctl restart pi-air-radar.service

# 4. Configure desktop autologin with LightDM + labwc Wayland session.
WAYLAND_SESSION=""
for candidate in rpd-labwc LXDE-pi-labwc labwc; do
  if [[ -f "/usr/share/wayland-sessions/${candidate}.desktop" ]]; then
    WAYLAND_SESSION="${candidate}"
    break
  fi
done
if [[ -z "${WAYLAND_SESSION}" && -d /usr/share/wayland-sessions ]]; then
  first_desktop="$(find /usr/share/wayland-sessions -maxdepth 1 -name '*.desktop' | head -n 1 || true)"
  if [[ -n "${first_desktop}" ]]; then
    WAYLAND_SESSION="$(basename "${first_desktop}" .desktop)"
  fi
fi

mkdir -p /etc/lightdm/lightdm.conf.d
{
  echo "[Seat:*]"
  echo "autologin-user=${TARGET_USER}"
  echo "autologin-user-timeout=0"
  if [[ -n "${WAYLAND_SESSION}" ]]; then
    echo "user-session=${WAYLAND_SESSION}"
  fi
} > /etc/lightdm/lightdm.conf.d/50-pi-air-radar-autologin.conf

systemctl set-default graphical.target

# Disable first-boot desktop wizard if present so it doesn't cover the radar.
if [[ -f /etc/xdg/autostart/piwiz.desktop ]]; then
  mv /etc/xdg/autostart/piwiz.desktop /etc/xdg/autostart/piwiz.desktop.disabled || true
fi

# Ensure SSH is enabled regardless of cloud-init schema variations.
if command -v systemctl >/dev/null 2>&1; then
  systemctl enable --now ssh || true
fi

# 5. Disable screen blanking.
if command -v raspi-config >/dev/null 2>&1; then
  raspi-config nonint do_blanking 1 || true
fi

# 6. Register kiosk launcher in labwc user autostart.
LABWC_DIR="${TARGET_HOME}/.config/labwc"
mkdir -p "${LABWC_DIR}"
AUTOSTART_FILE="${LABWC_DIR}/autostart"
touch "${AUTOSTART_FILE}"
sed -i.bak 's|^\([^#]*swayidle.*\)|# \1|' "${AUTOSTART_FILE}" 2>/dev/null || true
rm -f "${AUTOSTART_FILE}.bak"
if ! grep -q "/opt/pi-air-radar/launch-kiosk.sh" "${AUTOSTART_FILE}"; then
  echo "/opt/pi-air-radar/launch-kiosk.sh &" >> "${AUTOSTART_FILE}"
fi

# Add desktop shortcut icon as a convenient backup launcher if kiosk is closed.
DESKTOP_DIR="${TARGET_HOME}/Desktop"
mkdir -p "${DESKTOP_DIR}"
cat > "${DESKTOP_DIR}/pi-air-radar.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Pi Air Radar
Comment=Open live air traffic radar in kiosk mode
Exec=/opt/pi-air-radar/launch-kiosk.sh
Terminal=false
Icon=applications-internet
EOF
chmod +x "${DESKTOP_DIR}/pi-air-radar.desktop"

chown -R "${TARGET_USER}:${TARGET_USER}" "${TARGET_HOME}/.config" "${DESKTOP_DIR}"

# Ensure marker exists and kick LightDM once so the display brings up the radar right away.
mkdir -p /var/lib/pi-air-radar
date -Is > /var/lib/pi-air-radar/installed

echo "=== [$(date -Is)] Pi Air Radar installation complete (session: ${WAYLAND_SESSION:-default}) ==="
if systemctl is-active --quiet lightdm; then
  systemctl restart lightdm || true
fi
