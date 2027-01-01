#!/usr/bin/env bash
set -euo pipefail

export HOME="/home/atc"
export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="/tmp/xdg-atc"
export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/pulse/native"

SCREEN_W="${SCREEN_WIDTH:-1600}"
SCREEN_H="${SCREEN_HEIGHT:-900}"
HALF_W=$((SCREEN_W / 2))
HALF_H=$((SCREEN_H / 2))

mkdir -p "${XDG_RUNTIME_DIR}/pulse" \
  "${HOME}/profiles/twr" "${HOME}/profiles/app" \
  "${HOME}/profiles/hnl_twr" "${HOME}/profiles/hnl_app" \
  "${HOME}/.config/pulse"
chmod 700 "${XDG_RUNTIME_DIR}"
for p in twr app hnl_twr hnl_app; do
  rm -f "${HOME}/profiles/${p}/lock" "${HOME}/profiles/${p}/.parentlock"
done
rm -f "/tmp/.X99-lock" "/tmp/.X11-unix/X99"

# Minimal PulseAudio config with NO module-suspend-on-idle so all 4 monitors stay live.
cat > "${HOME}/.config/pulse/default.pa" <<'EOF'
load-module module-native-protocol-unix
load-module module-null-sink sink_name=atc_default sink_properties=device.description=Default_Mute
load-module module-null-sink sink_name=atc_sfo_twr sink_properties=device.description=SFO_Tower
load-module module-null-sink sink_name=atc_sfo_app sink_properties=device.description=SFO_Approach
load-module module-null-sink sink_name=atc_hnl_twr sink_properties=device.description=HNL_Tower
load-module module-null-sink sink_name=atc_hnl_app sink_properties=device.description=HNL_Approach
set-default-sink atc_default
EOF

write_user_js() {
  local profile_dir="$1"
  cat > "${profile_dir}/user.js" <<'EOF'
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.sessionstore.interval", 600000);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.newtabpage.activity-stream.feeds.section.topstories", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("dom.webnotifications.enabled", false);
user_pref("app.update.enabled", false);
user_pref("media.autoplay.default", 0);
user_pref("media.autoplay.blocking_policy", 0);
user_pref("dom.ipc.processCount", 1);
user_pref("toolkit.cosmeticAnimations.enabled", false);
user_pref("general.smoothScroll", false);
user_pref("network.prefetch-next", false);
// Cap software WebRender repaint rate & streaming media RAM growth (Turnstile-safe).
user_pref("layout.frame_rate", 4);
user_pref("image.animation_mode", "none");
user_pref("accessibility.force_disabled", 1);
user_pref("browser.cache.disk.enable", false);
user_pref("browser.cache.memory.capacity", 32768);
user_pref("media.memory_cache_max_size", 8192);
user_pref("media.cache_size", 16384);
user_pref("toolkit.legacyUserProfileCustomizations.stylesheets", true);
EOF
  mkdir -p "${profile_dir}/chrome"
  cat > "${profile_dir}/chrome/userContent.css" <<'EOF'
/* Hide heavy decorative ad slots without touching LiveATC player controls or Cloudflare checks. */
ins.adsbygoogle,
iframe[id^="aswift_"],
div[id^="google_ads_iframe"] {
  display: none !important;
}
EOF
}

for p in twr app hnl_twr hnl_app; do
  write_user_js "${HOME}/profiles/${p}"
done

pids=()
cleanup() {
  for p in "${pids[@]}"; do
    kill "$p" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup SIGTERM SIGINT

# 1. Isolated PulseAudio server with 4 virtual feed sinks + 1 muted default sink.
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
x11vnc -display "${DISPLAY}" -localhost -nopw -forever -shared -rfbport 5900 -noxdamage -wait 100 -defer 100 -quiet &
pids+=($!)
websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 >/dev/null 2>&1 &
pids+=($!)
echo "[init] noVNC listening on :6080 (display ${SCREEN_W}x${SCREEN_H})"

# 4. Launch 4 isolated Firefox ESR windows in a 2x2 grid (one sink per feed).
launch_ff() {
  local sink="$1" profile="$2" cls="$3" url="$4"
  if [ -z "${url}" ]; then return; fi
  PULSE_SINK="${sink}" firefox-esr --no-remote --profile "${HOME}/profiles/${profile}" \
    --name "${cls}" --class "${cls}" --width "${HALF_W}" --height "${HALF_H}" \
    --new-window "${url}" &
  pids+=($!)
}

launch_ff atc_sfo_twr twr     atc-twr     "${TWR_URL:-}"
launch_ff atc_sfo_app app     atc-app     "${APP_URL:-}"
launch_ff atc_hnl_twr hnl_twr atc-hnl-twr "${HNL_TWR_URL:-}"
launch_ff atc_hnl_app hnl_app atc-hnl-app "${HNL_APP_URL:-}"

# Ensure clean 2x2 tiling via wmctrl after windows map.
(
  place() {
    local cls="$1" x="$2" y="$3"
    local wid
    wid="$(wmctrl -lx 2>/dev/null | awk -v c="$cls" 'tolower($3) ~ c {print $1; exit}')"
    if [ -n "${wid}" ]; then
      wmctrl -i -r "${wid}" -b remove,maximized_vert,maximized_horz || true
      wmctrl -i -r "${wid}" -e "0,${x},${y},${HALF_W},${HALF_H}" || true
      return 0
    fi
    return 1
  }
  for _ in $(seq 1 25); do
    ok=1
    place "atc-twr"     0         0         || ok=0
    place "atc-app"     "${HALF_W}" 0       || ok=0
    [ -z "${HNL_TWR_URL:-}" ] || place "atc-hnl-twr" 0 "${HALF_H}" || ok=0
    [ -z "${HNL_APP_URL:-}" ] || place "atc-hnl-app" "${HALF_W}" "${HALF_H}" || ok=0
    if [ "$ok" -eq 1 ]; then break; fi
    sleep 1
  done
) &

# 5. Start one isolated audio tap per sink -> atc-whisper (proxies to GamingPC GPU).
TAP_SINK=atc_sfo_twr TAP_VIEW="${TWR_VIEW:-sfo_dep}" TAP_STATION="${TWR_STATION:-sfo}" \
  TAP_LABEL="${TWR_LABEL:-SFO TWR}" TAP_VAD_RMS="${SFO_TWR_VAD_RMS:-0.028}" python3 /app/tap.py &
pids+=($!)

TAP_SINK=atc_sfo_app TAP_VIEW="${APP_VIEW:-radar}" TAP_STATION="${APP_STATION:-sfo}" \
  TAP_LABEL="${APP_LABEL:-SFO APP}" TAP_VAD_RMS="${SFO_APP_VAD_RMS:-0.070}" python3 /app/tap.py &
pids+=($!)

if [ -n "${HNL_TWR_URL:-}" ]; then
  TAP_SINK=atc_hnl_twr TAP_VIEW="${HNL_TWR_VIEW:-hnl_dep}" TAP_STATION="${HNL_TWR_STATION:-hnl}" \
    TAP_LABEL="${HNL_TWR_LABEL:-HNL TWR}" TAP_VAD_RMS="${HNL_TWR_VAD_RMS:-0.022}" python3 /app/tap.py &
  pids+=($!)
fi

if [ -n "${HNL_APP_URL:-}" ]; then
  TAP_SINK=atc_hnl_app TAP_VIEW="${HNL_APP_VIEW:-hnl}" TAP_STATION="${HNL_APP_STATION:-hnl}" \
    TAP_LABEL="${HNL_APP_LABEL:-HNL APP}" TAP_VAD_RMS="${HNL_APP_VAD_RMS:-0.032}" python3 /app/tap.py &
  pids+=($!)
fi

wait -n "${pids[@]}"
