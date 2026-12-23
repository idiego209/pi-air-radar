#!/usr/bin/env bash
set -euo pipefail

# Pi Air Radar — Safe interactive SD card flasher & cloud-init provisioner (macOS)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_NAME="2026-12-22-raspios-trixie-arm64.img.xz"
EXPECTED_SHA256="c1557a318b2144e225596953ae0809de4d5c92444230c146c96ce0e624211f8d"
IMAGE_PATH="${SCRIPT_DIR}/downloads/${IMAGE_NAME}"

if [[ ! -f "${IMAGE_PATH}" ]]; then
  echo "Image not found at ${IMAGE_PATH}" >&2
  echo "Download it first from https://downloads.raspberrypi.com/raspios_arm64/images/raspios_arm64-2026-12-22/${IMAGE_NAME}" >&2
  exit 1
fi

for cmd in diskutil xz openssl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Missing required tool: ${cmd}" >&2
    exit 1
  fi
done

echo "=== Verifying SHA-256 checksum of ${IMAGE_NAME} ==="
echo "${EXPECTED_SHA256}  ${IMAGE_PATH}" | shasum -a 256 -c -

echo ""
echo "=== External Physical Disks ==="
diskutil list external physical
echo ""
read -r -p "Enter target microSD disk identifier (e.g., disk8): " DISK_ID
DISK_ID="${DISK_ID#/dev/}"

if [[ ! "${DISK_ID}" =~ ^disk[0-9]+$ ]]; then
  echo "Invalid disk identifier '${DISK_ID}'." >&2
  exit 1
fi

DISK_INFO="$(diskutil info "/dev/${DISK_ID}")"
if ! echo "${DISK_INFO}" | grep -q "Device Location:.*External"; then
  echo "REFUSING: /dev/${DISK_ID} is NOT an external disk!" >&2
  exit 1
fi
if echo "${DISK_INFO}" | grep -q "Disk Image"; then
  echo "REFUSING: /dev/${DISK_ID} appears to be a disk image!" >&2
  exit 1
fi

echo ""
echo "${DISK_INFO}" | grep -E "Device Node|Media Name|Disk Size|Protocol|Removable"
echo ""
read -r -p "Type YES to COMPLETELY ERASE /dev/${DISK_ID} and install Pi Air Radar: " CONFIRM
if [[ "${CONFIRM}" != "YES" ]]; then
  echo "Aborted."
  exit 1
fi

echo ""
echo "=== First-Boot Configuration (saved locally to SD card only) ==="
read -r -p "Hostname [air-radar]: " PI_HOST
PI_HOST="${PI_HOST:-air-radar}"

read -r -p "Pi username [pi]: " PI_USER
PI_USER="${PI_USER:-pi}"

while true; do
  read -r -s -p "Pi login/SSH password: " PI_PASS
  echo ""
  read -r -s -p "Confirm Pi password: " PI_PASS2
  echo ""
  if [[ -z "${PI_PASS}" ]]; then
    echo "Password cannot be empty."
  elif [[ "${PI_PASS}" != "${PI_PASS2}" ]]; then
    echo "Passwords did not match. Try again."
  else
    break
  fi
done

read -r -p "Wi-Fi SSID (leave blank for Ethernet): " WIFI_SSID
WIFI_PASS=""
if [[ -n "${WIFI_SSID}" ]]; then
  read -r -s -p "Wi-Fi password: " WIFI_PASS
  echo ""
fi

read -r -p "Wi-Fi country code [US]: " WIFI_COUNTRY
WIFI_COUNTRY="${WIFI_COUNTRY:-US}"

read -r -p "Timezone [America/Los_Angeles]: " PI_TZ
PI_TZ="${PI_TZ:-America/Los_Angeles}"

# Hash password safely using SHA-512 crypt (via openssl or python3 fallback).
PASS_HASH="$(printf '%s' "${PI_PASS}" | openssl passwd -6 -stdin 2>/dev/null || true)"
if [[ -z "${PASS_HASH}" ]]; then
  echo "Failed to hash password with openssl passwd -6." >&2
  exit 1
fi
unset PI_PASS PI_PASS2

echo ""
echo "=== Unmounting /dev/${DISK_ID} and flashing OS image (sudo required) ==="
diskutil unmountDisk "/dev/${DISK_ID}"
xz -dc "${IMAGE_PATH}" | sudo dd of="/dev/r${DISK_ID}" bs=4m status=progress
sync

echo ""
echo "=== Mounting bootfs partition ==="
diskutil mountDisk "/dev/${DISK_ID}" >/dev/null 2>&1 || true
BOOT_VOL=""
for _ in $(seq 1 20); do
  if [[ -d "/Volumes/bootfs" ]]; then
    BOOT_VOL="/Volumes/bootfs"
    break
  fi
  sleep 1
done
if [[ -z "${BOOT_VOL}" ]]; then
  diskutil mount "/dev/${DISK_ID}s1"
  BOOT_VOL="/Volumes/bootfs"
fi
if [[ ! -d "${BOOT_VOL}" ]]; then
  echo "Could not find /Volumes/bootfs after flashing." >&2
  exit 1
fi

echo "=== Copying Pi Air Radar bundle to ${BOOT_VOL}/pi-air-radar ==="
rm -rf "${BOOT_VOL}/pi-air-radar"
mkdir -p "${BOOT_VOL}/pi-air-radar/pi-setup" "${BOOT_VOL}/pi-air-radar/static"
cp -f "${SCRIPT_DIR}/server.py" "${BOOT_VOL}/pi-air-radar/server.py"
cp -f "${SCRIPT_DIR}/collectors.py" "${BOOT_VOL}/pi-air-radar/collectors.py"
cp -f "${SCRIPT_DIR}/nest.py" "${BOOT_VOL}/pi-air-radar/nest.py"
cp -rf "${SCRIPT_DIR}/static/." "${BOOT_VOL}/pi-air-radar/static/"
cp -f "${SCRIPT_DIR}/pi-setup/setup-nest.sh" "${BOOT_VOL}/pi-air-radar/pi-setup/setup-nest.sh"
cp -f "${SCRIPT_DIR}/pi-setup/display-power.sh" "${BOOT_VOL}/pi-air-radar/pi-setup/display-power.sh"
cp -f "${SCRIPT_DIR}/pi-setup/install-kiosk.sh" "${BOOT_VOL}/pi-air-radar/pi-setup/install-kiosk.sh"
cp -f "${SCRIPT_DIR}/pi-setup/launch-kiosk.sh" "${BOOT_VOL}/pi-air-radar/pi-setup/launch-kiosk.sh"
printf '%s\n' "${PI_USER}" > "${BOOT_VOL}/pi-air-radar/target_user"

echo "=== Writing cloud-init configuration ==="
export BOOT_VOL PI_HOST PI_USER PASS_HASH WIFI_SSID WIFI_PASS WIFI_COUNTRY PI_TZ
python3 - <<'PY'
import json
import os
import pathlib

boot = pathlib.Path(os.environ["BOOT_VOL"])
host = os.environ["PI_HOST"]
user = os.environ["PI_USER"]
pw_hash = os.environ["PASS_HASH"]
ssid = os.environ["WIFI_SSID"]
wifi_pw = os.environ["WIFI_PASS"]
country = os.environ["WIFI_COUNTRY"].upper()
tz = os.environ["PI_TZ"]

q = json.dumps

# meta-data
(boot / "meta-data").write_text(
    f"instance-id: pi-air-radar-{host}\nlocal-hostname: {q(host)}\n",
    encoding="utf-8",
)

# network-config (Netplan v2 with NetworkManager backend)
if ssid:
    net_cfg = (
        "network:\n"
        "  version: 2\n"
        "  renderer: NetworkManager\n"
        "  ethernets:\n"
        "    eth0:\n"
        "      dhcp4: true\n"
        "      optional: true\n"
        "  wifis:\n"
        "    wlan0:\n"
        "      dhcp4: true\n"
        f"      regulatory-domain: {q(country)}\n"
        "      access-points:\n"
        f"        {q(ssid)}:\n"
        f"          password: {q(wifi_pw)}\n"
        "      optional: true\n"
    )
else:
    net_cfg = (
        "network:\n"
        "  version: 2\n"
        "  renderer: NetworkManager\n"
        "  ethernets:\n"
        "    eth0:\n"
        "      dhcp4: true\n"
        "      optional: true\n"
    )
(boot / "network-config").write_text(net_cfg, encoding="utf-8")

# user-data (#cloud-config MUST be line 1 with no BOM)
user_data = (
    "#cloud-config\n"
    f"hostname: {q(host)}\n"
    f"manage_etc_hosts: true\n"
    f"timezone: {q(tz)}\n"
    "enable_ssh: true\n"
    "ssh_pwauth: true\n"
    "users:\n"
    f"  - name: {q(user)}\n"
    "    gecos: Pi Air Radar\n"
    "    groups: [adm, dialout, cdrom, sudo, audio, video, plugdev, games, users, input, render, netdev, spi, i2c, gpio]\n"
    "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
    "    shell: /bin/bash\n"
    "    lock_passwd: false\n"
    f"    passwd: {q(pw_hash)}\n"
    "runcmd:\n"
    f"  - [ bash, /boot/firmware/pi-air-radar/pi-setup/install-kiosk.sh, {q(user)} ]\n"
)
(boot / "user-data").write_text(user_data, encoding="utf-8")
PY
unset WIFI_PASS PASS_HASH

sync
echo "=== Safely ejecting /dev/${DISK_ID} ==="
diskutil eject "/dev/${DISK_ID}"

echo ""
echo "ALL DONE! Insert the microSD card into your Raspberry Pi 4 Model B,"
echo "connect your portable monitor via micro-HDMI + USB power, and power it on."
echo ""
echo "First boot takes ~2–4 minutes while cloud-init connects to Wi-Fi,"
echo "installs Chromium, starts the radar backend, and launches the kiosk."
echo "Afterwards you can also view it from any device on your network at:"
echo "  http://${PI_HOST}.local:8080"
echo "SSH access:"
echo "  ssh ${PI_USER}@${PI_HOST}.local"
