# Pi Air Radar

A self-contained, zero-dependency multi-screen telemetry kiosk for a **Raspberry Pi 4 Model B** + **portable micro-HDMI display**.

## Screens (6-View Rotating Carousel)

1. **Air Radar** — Live ADS-B scope via `opendata.adsb.fi` v3 + `api.adsbdb.com` routes, Esri World Dark Gray Base cached tiles, range rings, trails, dead-reckoned silhouettes, and emergency squawk auto-override.
2. **Weather & Rain** — Open-Meteo current forecast, air quality (AQI / PM2.5), solar arc, 18-hour curve, 5-day strip, and animated RainViewer precipitation radar loop (supports an independent weather location override).
3. **ISS & Space Weather** — Live WhereTheISS.at orbital ground track (40-point curve, footprint, next close pass), NOAA SWPC 48-hour KP geomagnetic index, solar wind / IMF Bz, and lunar phase.
4. **Pi & Network** — Host CPU/core bars, RAM/disk, SoC temperature, throttling status, Wi-Fi signal, gateway & WAN (`1.1.1.1`) ping RTT sparklines, DNS latency, and systemd service badges.
5. **UniFi Fleet** — Optional local UniFi Network Integration API dashboard: ISP/WAN throughput & latency, active wired/wireless client counts, per-AP distribution, and per-device CPU/RAM/firmware/uptime cards.
6. **Night Clock** — Ultra-dim amber bedside clock with subtle anti-burn-in drift, weather/sunrise/sunset/moon metadata, and scheduled overnight HDMI sleep via `wlopm`.

## Optional Direct Google Nest Camera Alerts

Using Google's Smart Device Management (SDM) API and a self-hosted Google Cloud Pub/Sub pull subscription, Nest camera **Person** and **Doorbell Chime** events trigger an on-screen WebRTC popup overlay with event deduplication, queueing, per-camera cooldowns, and overnight suppression to preserve battery life.

See [PRIVACY.md](PRIVACY.md) for privacy details.

## Quick Start

- **Flash & provision microSD (macOS):** `./flash-sd.sh`
- **Local preview:** `python3 server.py --host 127.0.0.1 --port 8080`
- **Nightly monitor sleep helper:** `pi-setup/display-power.sh {on|off|status}`
- **Private Nest OAuth setup on Pi:** `/opt/pi-air-radar/setup-nest.sh`

## License

Personal project; all credentials and local caches are excluded via `.gitignore`.
