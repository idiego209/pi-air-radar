#!/usr/bin/env bash
set -euo pipefail

export HOME="/home/atc"
export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="/tmp/xdg-atc"
export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/pulse/native"

SCREEN_W="${SCREEN_WIDTH:-1440}"
SCREEN_H="${SCREEN_HEIGHT:-800}"
HALF_W=$((SCREEN_W / 2))

mkdir -p "${XDG_RUNTIME_DIR}/pulse" "${HOME}/profiles/twr" "${HOME}/profiles/app" "${HOME}/.config/pulse"
chmod 700 "${XDG_RUNTIME_DIR}"
# Clear stale Firefox lock files after container restarts.
rm -f "${HOME}/profiles/twr/lock" "${HOME}/profiles/twr/.parentlock"
rm -f "${HOME}/profiles/app/lock" "${HOME}/profiles/app/.parentlock"
rm -f "/tmp/.X99-lock" "/tmp/.X11-unix/X99"

# Minimal PulseAudio config with NO module-suspend-on-idle so monitor streams stay live.
cat > "${HOME}/.config/pulse/default.pa" <<'EOF'
load-module module-native-protocol-unix
load-module module-null-sink sink_name=atc_default sink_properties=device.description=Default_Mute
load-module module-null-sink sink_name=atc_sfo_twr sink_properties=device.description=SFO_Tower
load-module module-null-sink sink_name=atc_sfo_app sink_properties=device.description=SFO_Approach
set-default-sink atc_default
EOF

write_user_js() {
  local profile_dir="$1"
  cat > "${profile_dir}/user.js" <<'EOF'
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.newtabpage.activity-stream.feeds.section.topstories", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("dom.webnotifications.enabled", false);
user_pref("app.update.enabled", false);
user_pref("media.autoplay.default", 0);
user_pref("media.autoplay.blocking_policy", 0);
EOF
}

write_user_js "${HOME}/profiles/twr"
write_user_js "${HOME}/profiles/app"

pids=()
cleanup() {
  for p in "${pids[@]}"; do
    kill "$p" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup SIGTERM SIGINT

# 1. Isolated PulseAudio server with 2 virtual null sinks.
pulseaudio -n --daemonize=no --exit-idle-time=-1 --disallow-exit --use-pid-file=no \
  --file="${HOME}/.config/pulse/default.pa" --log-level=error &
pids+=($!)
for _ in $(seq 1 30); do
  if pactl info >/dev/null 2>&1; then break; fi
  sleep 0.2
done
echo "[init] PulseAudio ready; sinks:"
pactl list short sinks

# 2. Virtual X11 display + Openbox window manager.
Xvfb "${DISPLAY}" -screen 0 "${SCREEN_W}x${SCREEN_H}x24" -ac -nolisten tcp &
pids+=($!)
for _ in $(seq 1 30); do
  if [ -S "/tmp/.X11-unix/X${DISPLAY#:}" ]; then break; fi
  sleep 0.2
done

dbus-launch --exit-with-session openbox --sm-disable &
pids+=($!)
sleep 1

# 3. x11vnc (localhost only) + noVNC web UI on :6080.
x11vnc -display "${DISPLAY}" -localhost -nopw -forever -shared -rfbport 5900 -noxdamage -quiet &
pids+=($!)
websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 >/dev/null 2>&1 &
pids+=($!)
echo "[init] noVNC listening on :6080 (display ${SCREEN_W}x${SCREEN_H})"

# 4. Launch two isolated Firefox ESR windows side-by-side (one sink per feed).
PULSE_SINK=atc_sfo_twr firefox-esr --no-remote --profile "${HOME}/profiles/twr" \
  --name atc-twr --class atc-twr --width "${HALF_W}" --height "${SCREEN_H}" \
  --new-window "${TWR_URL}" &
pids+=($!)

PULSE_SINK=atc_sfo_app firefox-esr --no-remote --profile "${HOME}/profiles/app" \
  --name atc-app --class atc-app --width "${HALF_W}" --height "${SCREEN_H}" \
  --new-window "${APP_URL}" &
pids+=($!)

# Nudge window placement via wmctrl after startup in case WM mapped them overlapping.
(
  for _ in $(seq 1 20); do
    twr_win="$(wmctrl -lx 2>/dev/null | awk 'tolower($3) ~ /atc-twr/ {print $1; exit}')"
    app_win="$(wmctrl -lx 2>/dev/null | awk 'tolower($3) ~ /atc-app/ {print $1; exit}')"
    if [ -n "${twr_win}" ] && [ -n "${app_win}" ]; then
      wmctrl -i -r "${twr_win}" -b remove,maximized_vert,maximized_horz || true
      wmctrl -i -r "${twr_win}" -e "0,0,0,${HALF_W},${SCREEN_H}" || true
      wmctrl -i -r "${app_win}" -b remove,maximized_vert,maximized_horz || true
      wmctrl -i -r "${app_win}" -e "0,${HALF_W},0,${HALF_W},${SCREEN_H}" || true
      break
    fi
    sleep 1
  done
) &

# 5. Start one isolated audio tap per sink -> atc-whisper.
TAP_SINK=atc_sfo_twr TAP_VIEW="${TWR_VIEW:-sfo_dep}" TAP_STATION="${TWR_STATION:-sfo}" \
  TAP_LABEL="${TWR_LABEL:-SFO TWR}" python3 /app/tap.py &
pids+=($!)

TAP_SINK=atc_sfo_app TAP_VIEW="${APP_VIEW:-radar}" TAP_STATION="${APP_STATION:-sfo}" \
  TAP_LABEL="${APP_LABEL:-SFO APP}" python3 /app/tap.py &
pids+=($!)

wait -n "${pids[@]}"
