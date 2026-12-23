"""Background telemetry collectors for Pi Air Radar carousel mode.

Zero external dependencies (Python 3 stdlib only):
- WeatherCollector: Open-Meteo forecast + Air Quality + RainViewer radar tiles
- SpaceCollector: WhereTheISS.at live position & orbit track + NOAA SWPC Kp / solar wind
- NetworkCollector: Raspberry Pi / Linux hardware + LAN/WAN latency + optional UniFi stats
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import math
import os
import pathlib
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

USER_AGENT = "PiAirRadar/2.0 (+local-raspberry-pi-display)"

OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat:.4f}&longitude={lon:.4f}"
    "&current=temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,"
    "weather_code,cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,"
    "wind_gusts_10m,is_day"
    "&hourly=temperature_2m,precipitation_probability,weather_code"
    "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
    "uv_index_max,precipitation_probability_max"
    "&temperature_unit=celsius&wind_speed_unit=kmh&precipitation_unit=mm"
    "&timezone=auto&forecast_days=5"
)

OPEN_METEO_AQI_URL = (
    "https://air-quality-api.open-meteo.com/v1/air-quality"
    "?latitude={lat:.4f}&longitude={lon:.4f}"
    "&current=us_aqi,pm2_5,pm10"
)

RAINVIEWER_META_URL = "https://api.rainviewer.com/public/weather-maps.json"
ISS_NOW_URL = "https://api.wheretheiss.at/v1/satellites/25544?units=kilometers"
ISS_POSITIONS_URL = "https://api.wheretheiss.at/v1/satellites/25544/positions?timestamps={ts}&units=kilometers"
NOAA_KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
NOAA_WIND_SPEED_URL = "https://services.swpc.noaa.gov/products/summary/solar-wind-speed.json"
NOAA_WIND_MAG_URL = "https://services.swpc.noaa.gov/products/summary/solar-wind-mag-field.json"


def _http_get_json(url: str, timeout: float = 10.0, headers: dict[str, str] | None = None, verify_ssl: bool = True) -> Any:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    ctx = None
    if not verify_ssl:
        ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, body: dict[str, Any], timeout: float = 10.0, headers: dict[str, str] | None = None, verify_ssl: bool = True) -> Any:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    ctx = None
    if not verify_ssl:
        ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r_km * math.asin(min(1.0, math.sqrt(a)))


def compute_moon_phase(now: dt.datetime | None = None) -> dict[str, Any]:
    """Compute moon phase (0=new, 0.5=full) using synodic month epoch."""
    ref = dt.datetime(2000, 1, 6, 18, 14, tzinfo=dt.timezone.utc)
    ts = now or dt.datetime.now(dt.timezone.utc)
    synodic = 29.530588853
    days = (ts - ref).total_seconds() / 86400.0
    age = days % synodic
    phase = age / synodic
    illum = (1.0 - math.cos(2.0 * math.pi * phase)) / 2.0
    if phase < 0.03 or phase > 0.97:
        name = "New Moon"
    elif phase < 0.22:
        name = "Waxing Crescent"
    elif phase < 0.28:
        name = "First Quarter"
    elif phase < 0.47:
        name = "Waxing Gibbous"
    elif phase < 0.53:
        name = "Full Moon"
    elif phase < 0.72:
        name = "Waning Gibbous"
    elif phase < 0.78:
        name = "Last Quarter"
    else:
        name = "Waning Crescent"
    return {
        "phase": round(phase, 4),
        "age_days": round(age, 1),
        "illumination_pct": round(illum * 100.0, 0),
        "name": name,
    }


def _safe_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Weather & RainViewer Collector
# ---------------------------------------------------------------------------


class WeatherCollector:
    """Fetches Open-Meteo weather/AQI and RainViewer precipitation radar tiles."""

    WEATHER_INTERVAL_SEC = 600.0
    RADAR_META_INTERVAL_SEC = 300.0

    def __init__(self, get_config: Callable[[], dict[str, Any]], stop_event: threading.Event) -> None:
        self._get_config = get_config
        self._stop = stop_event
        self._lock = threading.Lock()
        self._last_loc: tuple[float, float] | None = None
        self._weather: dict[str, Any] | None = None
        self._aqi: dict[str, Any] | None = None
        self._rain: dict[str, Any] = {"host": "https://tilecache.rainviewer.com", "frames": []}
        self._last_weather_ok: float | None = None
        self._last_radar_ok: float | None = None
        self._last_error: str | None = None
        self._wake = threading.Event()
        self._rain_tile_cache: collections.OrderedDict[str, tuple[float, bytes]] = collections.OrderedDict()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="weather-collector")

    def start(self) -> None:
        self._thread.start()

    def notify_location_changed(self) -> None:
        self._wake.set()

    def _fetch_weather(self, lat: float, lon: float) -> None:
        data = _http_get_json(OPEN_METEO_URL.format(lat=lat, lon=lon), timeout=10.0)
        aqi_data = None
        try:
            aqi_raw = _http_get_json(OPEN_METEO_AQI_URL.format(lat=lat, lon=lon), timeout=8.0)
            aqi_data = aqi_raw.get("current") or None
        except Exception:
            pass

        # Slice next 18 hours starting from the current local hour.
        cur = data.get("current") or {}
        cur_time = str(cur.get("time") or "")
        hourly_raw = data.get("hourly") or {}
        h_times = hourly_raw.get("time") or []
        h_temps = hourly_raw.get("temperature_2m") or []
        h_pops = hourly_raw.get("precipitation_probability") or []
        h_codes = hourly_raw.get("weather_code") or []

        start_idx = 0
        if cur_time:
            cur_hour = cur_time[:13]
            for i, t in enumerate(h_times):
                if str(t)[:13] >= cur_hour:
                    start_idx = i
                    break

        hourly = []
        for i in range(start_idx, min(len(h_times), start_idx + 18)):
            hourly.append({
                "time": h_times[i],
                "temp_c": _safe_float(h_temps[i]) if i < len(h_temps) else None,
                "pop_pct": _safe_float(h_pops[i]) if i < len(h_pops) else None,
                "code": h_codes[i] if i < len(h_codes) else None,
            })

        daily_raw = data.get("daily") or {}
        d_times = daily_raw.get("time") or []
        daily = []
        for i in range(len(d_times)):
            def _pick(key: str) -> Any:
                arr = daily_raw.get(key) or []
                return arr[i] if i < len(arr) else None

            daily.append({
                "date": d_times[i],
                "code": _pick("weather_code"),
                "max_c": _safe_float(_pick("temperature_2m_max")),
                "min_c": _safe_float(_pick("temperature_2m_min")),
                "sunrise": _pick("sunrise"),
                "sunset": _pick("sunset"),
                "uv_max": _safe_float(_pick("uv_index_max")),
                "pop_max": _safe_float(_pick("precipitation_probability_max")),
            })

        with self._lock:
            self._weather = {
                "timezone": data.get("timezone"),
                "timezone_abbr": data.get("timezone_abbreviation"),
                "current": {
                    "time": cur.get("time"),
                    "temp_c": _safe_float(cur.get("temperature_2m")),
                    "feels_c": _safe_float(cur.get("apparent_temperature")),
                    "humidity": _safe_float(cur.get("relative_humidity_2m")),
                    "precip_mm": _safe_float(cur.get("precipitation")),
                    "code": cur.get("weather_code"),
                    "cloud_cover": _safe_float(cur.get("cloud_cover")),
                    "pressure_hpa": _safe_float(cur.get("pressure_msl")),
                    "wind_kmh": _safe_float(cur.get("wind_speed_10m")),
                    "wind_gust_kmh": _safe_float(cur.get("wind_gusts_10m")),
                    "wind_dir": _safe_float(cur.get("wind_direction_10m")),
                    "is_day": bool(cur.get("is_day", 1)),
                },
                "hourly": hourly,
                "daily": daily,
            }
            if aqi_data:
                self._aqi = {
                    "us_aqi": _safe_float(aqi_data.get("us_aqi")),
                    "pm2_5": _safe_float(aqi_data.get("pm2_5")),
                    "pm10": _safe_float(aqi_data.get("pm10")),
                }
            self._last_weather_ok = time.time()
            self._last_loc = (lat, lon)
            self._last_error = None

    def _fetch_rain_meta(self) -> None:
        raw = _http_get_json(RAINVIEWER_META_URL, timeout=8.0)
        host = str(raw.get("host") or "https://tilecache.rainviewer.com").rstrip("/")
        if not host.startswith("https://tilecache.rainviewer.com"):
            host = "https://tilecache.rainviewer.com"
        past = (raw.get("radar") or {}).get("past") or []
        frames = []
        for entry in past[-6:]:
            ts = entry.get("time")
            path = str(entry.get("path") or "")
            if isinstance(ts, int) and re.fullmatch(r"/v2/radar/[a-zA-Z0-9_-]+", path):
                frames.append({"time": ts, "path": path})
        with self._lock:
            self._rain = {"host": host, "frames": frames}
            self._last_radar_ok = time.time()

    def get_rain_tile(self, frame_ts: int, z: int, x: int, y: int) -> bytes | None:
        if not (1 <= z <= 10):
            return None
        max_xy = (1 << z) - 1
        if not (0 <= x <= max_xy and 0 <= y <= max_xy):
            return None
        with self._lock:
            host = self._rain["host"]
            frame = next((f for f in self._rain["frames"] if f["time"] == frame_ts), None)
        if not frame:
            return None
        key = f"{frame_ts}/{z}/{x}/{y}"
        with self._lock:
            cached = self._rain_tile_cache.get(key)
            if cached and time.time() - cached[0] < 600:
                self._rain_tile_cache.move_to_end(key)
                return cached[1]
        url = f"{host}{frame['path']}/256/{z}/{x}/{y}/6/1_1.png"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                if resp.status == 200:
                    data = resp.read()
                    if data.startswith(b"\x89PNG\r\n\x1a\n"):
                        with self._lock:
                            self._rain_tile_cache[key] = (time.time(), data)
                            while len(self._rain_tile_cache) > 120:
                                self._rain_tile_cache.popitem(last=False)
                        return data
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        return None

    def _resolve_target(self, cfg: dict[str, Any]) -> tuple[float, float, str]:
        wl = cfg.get("weather_location") or {}
        wlat = _safe_float(wl.get("lat"))
        wlon = _safe_float(wl.get("lon"))
        if wlat is not None and wlon is not None:
            return wlat, wlon, str(wl.get("name") or "").strip()
        return float(cfg["lat"]), float(cfg["lon"]), ""

    def _loop(self) -> None:
        while not self._stop.is_set():
            cfg = self._get_config()
            lat, lon, _ = self._resolve_target(cfg)
            now = time.time()
            loc_changed = self._last_loc is None or abs(lat - self._last_loc[0]) > 0.02 or abs(lon - self._last_loc[1]) > 0.02
            if loc_changed or self._last_weather_ok is None or (now - self._last_weather_ok >= self.WEATHER_INTERVAL_SEC):
                try:
                    self._fetch_weather(lat, lon)
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)[:120]
            if self._last_radar_ok is None or (now - self._last_radar_ok >= self.RADAR_META_INTERVAL_SEC):
                try:
                    self._fetch_rain_meta()
                except Exception:
                    pass
            self._wake.wait(timeout=30.0)
            self._wake.clear()

    def get_state(self) -> dict[str, Any]:
        lat, lon, name = self._resolve_target(self._get_config())
        with self._lock:
            return {
                "ok": self._weather is not None,
                "updated_at": self._last_weather_ok,
                "error": self._last_error,
                "location_name": name,
                "lat": lat,
                "lon": lon,
                "weather": self._weather,
                "aqi": self._aqi,
                "rain": {
                    "frames": [{"time": f["time"]} for f in self._rain["frames"]],
                    "updated_at": self._last_radar_ok,
                },
                "moon": compute_moon_phase(),
            }


# ---------------------------------------------------------------------------
# ISS & NOAA Space Weather Collector
# ---------------------------------------------------------------------------


class SpaceCollector:
    """Fetches live ISS position, ground track trajectory, and NOAA space weather."""

    ISS_INTERVAL_SEC = 15.0
    TRACK_INTERVAL_SEC = 180.0
    KP_INTERVAL_SEC = 600.0
    WIND_INTERVAL_SEC = 180.0

    def __init__(self, get_config: Callable[[], dict[str, Any]], stop_event: threading.Event) -> None:
        self._get_config = get_config
        self._stop = stop_event
        self._lock = threading.Lock()
        self._iss: dict[str, Any] | None = None
        self._track: list[dict[str, float]] = []
        self._kp: list[dict[str, Any]] = []
        self._solar_wind: dict[str, Any] = {}
        self._last_track_ts = 0.0
        self._last_kp_ts = 0.0
        self._last_wind_ts = 0.0
        self._last_ok: float | None = None
        self._last_error: str | None = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="space-collector")

    def start(self) -> None:
        self._thread.start()

    def _fetch_iss_now(self) -> None:
        d = _http_get_json(ISS_NOW_URL, timeout=8.0)
        lat = _safe_float(d.get("latitude"))
        lon = _safe_float(d.get("longitude"))
        if lat is None or lon is None:
            return
        with self._lock:
            self._iss = {
                "lat": round(lat, 4),
                "lon": round(lon, 4),
                "alt_km": round(_safe_float(d.get("altitude")) or 0.0, 1),
                "vel_kmh": round(_safe_float(d.get("velocity")) or 0.0, 0),
                "footprint_km": round(_safe_float(d.get("footprint")) or 4500.0, 0),
                "visibility": str(d.get("visibility") or "unknown"),
                "solar_lat": _safe_float(d.get("solar_lat")),
                "solar_lon": _safe_float(d.get("solar_lon")),
                "timestamp": d.get("timestamp") or int(time.time()),
            }
            self._last_ok = time.time()
            self._last_error = None

    def _fetch_iss_track(self) -> None:
        now = int(time.time())
        # 4 batches of 10 timestamps spanning -24 min to +93 min (every 3 min) for smooth orbital arcs.
        all_ts = [now + offset * 60 for offset in range(-24, 96, 3)]
        points: list[dict[str, float]] = []
        for i in range(0, len(all_ts), 10):
            chunk = ",".join(str(t) for t in all_ts[i : i + 10])
            arr = _http_get_json(ISS_POSITIONS_URL.format(ts=chunk), timeout=10.0)
            if isinstance(arr, list):
                for item in arr:
                    lat = _safe_float(item.get("latitude"))
                    lon = _safe_float(item.get("longitude"))
                    ts = _safe_float(item.get("timestamp"))
                    if lat is not None and lon is not None and ts is not None:
                        points.append({"lat": round(lat, 3), "lon": round(lon, 3), "ts": ts})
            if i + 10 < len(all_ts):
                time.sleep(0.45)
        if points:
            points.sort(key=lambda p: p["ts"])
            with self._lock:
                self._track = points
                self._last_track_ts = time.time()

    def _fetch_kp(self) -> None:
        raw = _http_get_json(NOAA_KP_URL, timeout=10.0)
        bars = []
        if isinstance(raw, list):
            for entry in raw[-16:]:
                if isinstance(entry, dict):
                    kp_val = _safe_float(entry.get("Kp"))
                    if kp_val is not None:
                        bars.append({
                            "time": str(entry.get("time_tag") or ""),
                            "kp": round(kp_val, 2),
                        })
        if bars:
            with self._lock:
                self._kp = bars
                self._last_kp_ts = time.time()

    def _fetch_wind(self) -> None:
        info: dict[str, Any] = {}
        try:
            sp = _http_get_json(NOAA_WIND_SPEED_URL, timeout=8.0)
            if isinstance(sp, list) and sp and isinstance(sp[0], dict):
                info["speed_kms"] = _safe_float(sp[0].get("proton_speed"))
                info["time"] = sp[0].get("time_tag")
        except Exception:
            pass
        try:
            mag = _http_get_json(NOAA_WIND_MAG_URL, timeout=8.0)
            if isinstance(mag, list) and mag and isinstance(mag[0], dict):
                info["bt_nt"] = _safe_float(mag[0].get("bt"))
                info["bz_nt"] = _safe_float(mag[0].get("bz_gsm"))
        except Exception:
            pass
        if info:
            with self._lock:
                self._solar_wind = info
                self._last_wind_ts = time.time()

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            try:
                self._fetch_iss_now()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:120]
            if now - self._last_track_ts >= self.TRACK_INTERVAL_SEC:
                try:
                    self._fetch_iss_track()
                except Exception:
                    pass
            if now - self._last_kp_ts >= self.KP_INTERVAL_SEC:
                try:
                    self._fetch_kp()
                except Exception:
                    pass
            if now - self._last_wind_ts >= self.WIND_INTERVAL_SEC:
                try:
                    self._fetch_wind()
                except Exception:
                    pass
            self._stop.wait(timeout=self.ISS_INTERVAL_SEC)

    def get_state(self) -> dict[str, Any]:
        cfg = self._get_config()
        home_lat, home_lon = float(cfg["lat"]), float(cfg["lon"])
        with self._lock:
            iss = dict(self._iss) if self._iss else None
            track = list(self._track)
            kp = list(self._kp)
            wind = dict(self._solar_wind)
            last_ok = self._last_ok
            err = self._last_error

        dist_km = None
        next_close = None
        now_ts = time.time()
        if iss:
            dist_km = round(_haversine_km(home_lat, home_lon, iss["lat"], iss["lon"]), 0)
        future = [p for p in track if p["ts"] > now_ts]
        if future:
            best = min(future, key=lambda p: _haversine_km(home_lat, home_lon, p["lat"], p["lon"]))
            best_d = _haversine_km(home_lat, home_lon, best["lat"], best["lon"])
            next_close = {
                "dist_km": round(best_d, 0),
                "eta_min": max(0, int(round((best["ts"] - now_ts) / 60.0))),
                "ts": best["ts"],
                "lat": best["lat"],
                "lon": best["lon"],
            }

        cur_kp = kp[-1]["kp"] if kp else None
        if cur_kp is None:
            storm = "UNKNOWN"
        elif cur_kp >= 7:
            storm = "SEVERE G3+"
        elif cur_kp >= 6:
            storm = "STRONG G2"
        elif cur_kp >= 5:
            storm = "STORM G1"
        elif cur_kp >= 4:
            storm = "ACTIVE"
        elif cur_kp >= 3:
            storm = "UNSETTLED"
        else:
            storm = "QUIET"

        return {
            "ok": iss is not None,
            "updated_at": last_ok,
            "error": err,
            "iss": iss,
            "distance_from_home_km": dist_km,
            "next_closest": next_close,
            "track": track,
            "kp_current": cur_kp,
            "kp_status": storm,
            "kp_history": kp,
            "solar_wind": wind,
            "moon": compute_moon_phase(),
        }


# ---------------------------------------------------------------------------
# Pi 4 Hardware, Network Latency & Optional UniFi Collector
# ---------------------------------------------------------------------------


def _run_cmd(args: list[str], timeout: float = 3.0) -> str:
    try:
        out = subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=timeout)
        return out.decode("utf-8", errors="replace").strip()
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return ""


def _ping_rtt_ms(host: str, is_linux: bool) -> float | None:
    if is_linux:
        cmd = ["ping", "-c", "1", "-W", "2", host]
    else:
        cmd = ["ping", "-c", "1", "-W", "1500", host]
    out = _run_cmd(cmd, timeout=3.0)
    m = re.search(r"time[=<]\s*([0-9.]+)\s*ms", out)
    return float(m.group(1)) if m else None


class NetworkCollector:
    """Collects local Pi/host hardware health, LAN/WAN RTT, Wi-Fi stats, and optional UniFi API."""

    SAMPLE_SEC = 3.0
    PING_INTERVAL_SEC = 6.0
    UNIFI_INTERVAL_SEC = 20.0

    def __init__(self, get_config: Callable[[], dict[str, Any]], stop_event: threading.Event) -> None:
        self._get_config = get_config
        self._stop = stop_event
        self._is_linux = platform.system() == "Linux"
        self._lock = threading.Lock()

        self._prev_cpu: list[tuple[int, int]] | None = None
        self._prev_net: tuple[float, int, int] | None = None
        self._last_ping_ts = 0.0
        self._last_unifi_ts = 0.0
        self._last_unifi_sec_ts = 0.0
        self._unifi_security: dict[str, Any] = {}
        self._last_homelab_ts = 0.0
        self._homelab_state: dict[str, Any] = {"host": "192.168.1.111", "ok": False, "services": {}}

        self._cpu_total = 0.0
        self._cpu_cores: list[float] = []
        self._rx_kbps = 0.0
        self._tx_kbps = 0.0
        self._active_iface = ""
        self._gateway_ip = ""
        self._local_ip = ""
        self._wifi: dict[str, Any] = {}
        self._dns_ms: float | None = None
        self._services: dict[str, str] = {}
        self._ping_loss_window: collections.deque[int] = collections.deque(maxlen=20)
        self._temp_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._wan_rtt_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._gw_rtt_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._rx_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._tx_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._unifi_rx_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._unifi_tx_hist: collections.deque[float] = collections.deque(maxlen=36)
        self._unifi_state: dict[str, Any] = {"configured": False, "ok": False}

        self._thread = threading.Thread(target=self._loop, daemon=True, name="network-collector")

    def start(self) -> None:
        self._thread.start()

    def _detect_network_addrs(self) -> tuple[str, str, str]:
        local_ip = ""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("1.1.1.1", 80))
            local_ip = s.getsockname()[0]
            s.close()
        except OSError:
            pass

        gw = ""
        iface = ""
        if self._is_linux:
            out = _run_cmd(["ip", "route", "show", "default"])
            m = re.search(r"default via ([0-9.]+) dev (\S+)", out)
            if m:
                gw, iface = m.group(1), m.group(2)
        else:
            out = _run_cmd(["route", "-n", "get", "default"])
            mg = re.search(r"gateway:\s*([0-9.]+)", out)
            mi = re.search(r"interface:\s*(\S+)", out)
            if mg:
                gw = mg.group(1)
            if mi:
                iface = mi.group(1)
        return local_ip, gw, iface

    def _read_cpu_linux(self) -> tuple[float, list[float]]:
        try:
            lines = pathlib.Path("/proc/stat").read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0.0, []
        parsed: list[tuple[int, int]] = []
        for line in lines:
            if line.startswith("cpu") and (line[3] == " " or line[3].isdigit()):
                parts = [int(x) for x in line.split()[1:]]
                if len(parts) >= 4:
                    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
                    total = sum(parts)
                    parsed.append((total, idle))
        if not parsed:
            return 0.0, []
        if self._prev_cpu is None or len(self._prev_cpu) != len(parsed):
            self._prev_cpu = parsed
            return 0.0, [0.0] * (len(parsed) - 1)
        pcts = []
        for (t0, i0), (t1, i1) in zip(self._prev_cpu, parsed):
            dt_total = max(1, t1 - t0)
            dt_idle = max(0, i1 - i0)
            pcts.append(round(max(0.0, min(100.0, (1.0 - dt_idle / dt_total) * 100.0)), 1))
        self._prev_cpu = parsed
        return pcts[0], pcts[1:]

    def _read_mem_linux(self) -> dict[str, Any]:
        info: dict[str, int] = {}
        try:
            for line in pathlib.Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1]) * 1024
        except OSError:
            return {}
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = max(0, total - avail)
        return {
            "total_mb": round(total / (1024 * 1024)),
            "used_mb": round(used / (1024 * 1024)),
            "avail_mb": round(avail / (1024 * 1024)),
            "pct": round((used / total) * 100.0, 1) if total else 0.0,
        }

    def _read_net_bytes(self, iface: str) -> tuple[int, int]:
        if self._is_linux and iface:
            try:
                for line in pathlib.Path("/proc/net/dev").read_text(encoding="utf-8").splitlines()[2:]:
                    name, rest = line.split(":", 1)
                    if name.strip() == iface:
                        cols = rest.split()
                        return int(cols[0]), int(cols[8])
            except (OSError, ValueError, IndexError):
                pass
        return 0, 0

    def _read_wifi_linux(self, iface: str) -> dict[str, Any]:
        if not self._is_linux or not iface.startswith("wl"):
            return {}
        out = _run_cmd(["iw", "dev", iface, "link"])
        if not out:
            return {}
        ssid_m = re.search(r"SSID:\s*(.+)", out)
        sig_m = re.search(r"signal:\s*(-?\d+)\s*dBm", out)
        rx_m = re.search(r"rx bitrate:\s*([0-9.]+\s*\S+)", out)
        tx_m = re.search(r"tx bitrate:\s*([0-9.]+\s*\S+)", out)
        freq_m = re.search(r"freq:\s*([0-9.]+)", out)
        return {
            "ssid": ssid_m.group(1).strip() if ssid_m else "",
            "rssi_dbm": int(sig_m.group(1)) if sig_m else None,
            "rx_rate": rx_m.group(1).strip() if rx_m else "",
            "tx_rate": tx_m.group(1).strip() if tx_m else "",
            "freq_mhz": _safe_float(freq_m.group(1)) if freq_m else None,
        }

    def _read_temp_and_throttle(self) -> tuple[float | None, str]:
        temp_c = None
        throttled = "0x0"
        if self._is_linux:
            try:
                raw = pathlib.Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="utf-8").strip()
                temp_c = round(int(raw) / 1000.0, 1)
            except (OSError, ValueError):
                pass
            if shutil.which("vcgencmd"):
                t_out = _run_cmd(["vcgencmd", "get_throttled"])
                if "=" in t_out:
                    throttled = t_out.split("=", 1)[1].strip()
        return temp_c, throttled

    def _read_uptime_sec(self) -> int:
        if self._is_linux:
            try:
                return int(float(pathlib.Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
            except (OSError, ValueError, IndexError):
                pass
        return 0

    def _read_services(self) -> dict[str, str]:
        if not self._is_linux:
            return {"pi-air-radar": "preview"}
        out = {}
        for svc in ("pi-air-radar", "ssh", "lightdm"):
            st = _run_cmd(["systemctl", "is-active", svc], timeout=2.0)
            out[svc] = st or "unknown"
        return out

    def _poll_unifi(self, cfg: dict[str, Any]) -> None:
        u = cfg.get("unifi") or {}
        if not u.get("enabled") or not u.get("url") or not u.get("api_key"):
            with self._lock:
                self._unifi_state = {"configured": False, "ok": False}
            return
        base = str(u["url"]).rstrip("/")
        api_key = str(u["api_key"])
        verify_ssl = bool(u.get("verify_ssl", False))
        headers = {"X-API-KEY": api_key}
        try:
            sites_resp = _http_get_json(f"{base}/proxy/network/integration/v1/sites", timeout=8.0, headers=headers, verify_ssl=verify_ssl)
            sites = sites_resp.get("data") if isinstance(sites_resp, dict) else []
            if not sites:
                raise RuntimeError("No sites returned")
            target_ref = str(u.get("site") or "").strip().lower()
            site = next(
                (s for s in sites if str(s.get("internalReference") or "").lower() == target_ref or str(s.get("name") or "").lower() == target_ref),
                sites[0],
            )
            site_id = site.get("id")
            if not site_id:
                raise RuntimeError("Missing site ID")
            clients_resp = _http_get_json(
                f"{base}/proxy/network/integration/v1/sites/{urllib.parse.quote(str(site_id))}/clients?limit=200",
                timeout=8.0,
                headers=headers,
                verify_ssl=verify_ssl,
            )
            devices_resp = _http_get_json(
                f"{base}/proxy/network/integration/v1/sites/{urllib.parse.quote(str(site_id))}/devices?limit=100",
                timeout=8.0,
                headers=headers,
                verify_ssl=verify_ssl,
            )
            clients = clients_resp.get("data") if isinstance(clients_resp, dict) else []
            devices = devices_resp.get("data") if isinstance(devices_resp, dict) else []

            # Per-client uplink distribution (no MACs or private identifiers stored/returned).
            wired_count = sum(1 for c in clients if str(c.get("type") or "").upper() == "WIRED")
            wireless_count = sum(1 for c in clients if str(c.get("type") or "").upper() == "WIRELESS")
            clients_by_uplink: dict[str, int] = collections.Counter()
            for c in clients:
                uid = c.get("uplinkDeviceId")
                if uid:
                    clients_by_uplink[str(uid)] += 1

            # Per-device live statistics (CPU, RAM, uptime, live uplink bps).
            dev_summaries = []
            for d in devices:
                did = str(d.get("id") or "")
                stats: dict[str, Any] = {}
                if did:
                    try:
                        stats = _http_get_json(
                            f"{base}/proxy/network/integration/v1/sites/{urllib.parse.quote(str(site_id))}/devices/{urllib.parse.quote(did)}/statistics/latest",
                            timeout=5.0,
                            headers=headers,
                            verify_ssl=verify_ssl,
                        )
                    except Exception:
                        stats = {}
                uplink = (stats.get("uplink") or {}) if isinstance(stats, dict) else {}
                dev_summaries.append({
                    "name": str(d.get("name") or d.get("model") or "Device").strip(),
                    "model": str(d.get("model") or "").strip(),
                    "state": str(d.get("state") or "UNKNOWN").upper(),
                    "firmware": str(d.get("firmwareVersion") or "").strip(),
                    "updatable": bool(d.get("firmwareUpdatable")),
                    "features": list(d.get("features") or []),
                    "clients": clients_by_uplink.get(did, 0),
                    "uptime_sec": int(stats.get("uptimeSec") or 0) if isinstance(stats, dict) else 0,
                    "cpu_pct": _safe_float(stats.get("cpuUtilizationPct")) if isinstance(stats, dict) else None,
                    "mem_pct": _safe_float(stats.get("memoryUtilizationPct")) if isinstance(stats, dict) else None,
                    "rx_bps": _safe_float(uplink.get("rxRateBps")),
                    "tx_bps": _safe_float(uplink.get("txRateBps")),
                })

            # Sort: gateways/consoles first, then switches, then APs, then others.
            def _dev_rank(item: dict[str, Any]) -> tuple[int, str]:
                nm = (item["model"] + " " + item["name"]).lower()
                if "dream machine" in nm or "gateway" in nm or "udm" in nm:
                    return (0, item["name"])
                if "accessPoint" in item["features"] or "u7 " in nm or "u6 " in nm:
                    return (2, item["name"])
                if "ups" in nm:
                    return (3, item["name"])
                return (1, item["name"])

            dev_summaries.sort(key=_dev_rank)
            online_devs = sum(1 for d in dev_summaries if d["state"] in {"ONLINE", "CONNECTED"})
            updates_avail = sum(1 for d in dev_summaries if d["updatable"])

            # Optional WAN health + UPS 2U battery/load via legacy read-only endpoints (omits public WAN IP / MACs).
            wan_info: dict[str, Any] = {}
            ups_info: dict[str, Any] | None = None
            site_ref = str(site.get("internalReference") or target_ref or "default")
            try:
                health_resp = _http_get_json(
                    f"{base}/proxy/network/api/s/{urllib.parse.quote(site_ref)}/stat/health",
                    timeout=5.0,
                    headers=headers,
                    verify_ssl=verify_ssl,
                )
                subsystems = health_resp.get("data") if isinstance(health_resp, dict) else []
                wan_sub = next((s for s in subsystems if s.get("subsystem") == "wan"), {})
                www_sub = next((s for s in subsystems if s.get("subsystem") == "www"), {})
                rx_bps = (_safe_float(wan_sub.get("rx_bytes-r")) or 0.0) * 8.0
                tx_bps = (_safe_float(wan_sub.get("tx_bytes-r")) or 0.0) * 8.0
                rx_mbps = round(rx_bps / 1_000_000.0, 2)
                tx_mbps = round(tx_bps / 1_000_000.0, 2)
                wan_info = {
                    "status": str(wan_sub.get("status") or www_sub.get("status") or "unknown").upper(),
                    "isp_name": str(wan_sub.get("isp_name") or "").strip(),
                    "rx_mbps": rx_mbps,
                    "tx_mbps": tx_mbps,
                    "latency_ms": _safe_float(www_sub.get("latency")),
                    "uptime_sec": int(www_sub.get("uptime") or 0),
                }
                with self._lock:
                    self._unifi_rx_hist.append(rx_mbps)
                    self._unifi_tx_hist.append(tx_mbps)
            except Exception:
                pass

            try:
                dev_raw = _http_get_json(
                    f"{base}/proxy/network/api/s/{urllib.parse.quote(site_ref)}/stat/device",
                    timeout=6.0,
                    headers=headers,
                    verify_ssl=verify_ssl,
                )
                for rd in (dev_raw.get("data") if isinstance(dev_raw, dict) else []) or []:
                    vbms = rd.get("vbms_table")
                    if isinstance(vbms, dict) and isinstance(vbms.get("battpool"), dict):
                        bp = vbms["battpool"]
                        rem_s = _safe_float(bp.get("timeToRemain"))
                        ups_info = {
                            "battery_pct": _safe_float(bp.get("batteryLevel")),
                            "load_watts": _safe_float(bp.get("device_total_power_output")),
                            "budget_watts": _safe_float(bp.get("device_total_power_budget")),
                            "voltage_v": round(_safe_float(bp.get("device_output_voltage")) or 0.0, 1) if bp.get("device_output_voltage") is not None else None,
                            "runtime_min": int(round(rem_s / 60.0)) if rem_s is not None and rem_s > 0 else None,
                            "on_battery": bool(vbms.get("is_battery_mode", False)),
                            "charging": bool(bp.get("ischarging", False)),
                        }
                        break
            except Exception:
                pass

            if ups_info:
                for ds in dev_summaries:
                    if "ups" in (ds["model"] + " " + ds["name"]).lower() or ds["model"].upper() == "USWDA25":
                        ds["ups"] = ups_info

            # Poll 24h blocked flows & security log counts every 60s to keep UDM load minimal.
            now_s = time.time()
            if (now_s - self._last_unifi_sec_ts) >= 60.0 or not self._unifi_security:
                self._last_unifi_sec_ts = now_s
                sec_info = dict(self._unifi_security)
                now_ms = int(now_s * 1000)
                day_ms = now_ms - 86400 * 1000
                try:
                    tf_resp = _http_post_json(
                        f"{base}/proxy/network/v2/api/site/{urllib.parse.quote(site_ref)}/traffic-flows",
                        {"timestampFrom": day_ms, "timestampTo": now_ms, "pageSize": 100, "action": ["blocked"]},
                        timeout=6.0,
                        headers=headers,
                        verify_ssl=verify_ssl,
                    )
                    if isinstance(tf_resp, dict):
                        total_b = int(tf_resp.get("total_element_count") or 0)
                        rows = tf_resp.get("data") or []
                        ad_c = 0
                        fw_c = 0
                        for row in rows:
                            pols = row.get("policies") or []
                            types = {str(p.get("type") or p.get("internal_type") or "").upper() for p in pols if isinstance(p, dict)}
                            if "AD_BLOCKING" in types:
                                ad_c += 1
                            else:
                                fw_c += 1
                        sample_n = ad_c + fw_c
                        sec_info["blocked_24h"] = total_b
                        sec_info["adblock_pct"] = int(round((ad_c / sample_n) * 100)) if sample_n else None
                        sec_info["firewall_pct"] = int(round((fw_c / sample_n) * 100)) if sample_n else None
                except Exception:
                    pass
                try:
                    sl_resp = _http_post_json(
                        f"{base}/proxy/network/v2/api/site/{urllib.parse.quote(site_ref)}/system-log/count",
                        {"timestampFrom": day_ms, "timestampTo": now_ms},
                        timeout=5.0,
                        headers=headers,
                        verify_ssl=verify_ssl,
                    )
                    if isinstance(sl_resp, dict):
                        cats = sl_resp.get("categories") or []
                        sec_cat = next((c for c in cats if str(c.get("name") or "").upper() == "SECURITY"), {})
                        sec_info["security_events_24h"] = int(sec_cat.get("count") or 0)
                except Exception:
                    pass
                self._unifi_security = sec_info

            with self._lock:
                self._unifi_state = {
                    "configured": True,
                    "ok": True,
                    "site_name": site.get("name") or site.get("internalReference") or "Default",
                    "clients_total": clients_resp.get("totalCount") if isinstance(clients_resp, dict) and "totalCount" in clients_resp else len(clients),
                    "clients_wireless": wireless_count,
                    "clients_wired": wired_count,
                    "devices_total": devices_resp.get("totalCount") if isinstance(devices_resp, dict) and "totalCount" in devices_resp else len(devices),
                    "devices_online": online_devs,
                    "updates_available": updates_avail,
                    "wan": wan_info,
                    "ups": ups_info,
                    "security": dict(self._unifi_security),
                    "wan_rx_history": list(self._unifi_rx_hist),
                    "wan_tx_history": list(self._unifi_tx_hist),
                    "devices": dev_summaries,
                    "updated_at": time.time(),
                    "error": None,
                }
        except Exception as exc:
            with self._lock:
                self._unifi_state = {
                    "configured": True,
                    "ok": False,
                    "error": str(exc)[:100],
                    "updated_at": time.time(),
                }

    def _probe_http(self, url: str, verify_ssl: bool = True, timeout: float = 1.6) -> bool:
        ctx = None if verify_ssl else ssl._create_unverified_context()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return 200 <= resp.status < 500
        except urllib.error.HTTPError as exc:
            return 200 <= exc.code < 500
        except Exception:
            return False

    def _poll_homelab(self) -> None:
        host = "192.168.1.111"
        rtt = _ping_rtt_ms(host, self._is_linux)
        svcs = {
            "HA": self._probe_http(f"http://{host}:8123"),
            "Scrypted": self._probe_http(f"https://{host}:10443", verify_ssl=False),
            "Homepage": self._probe_http(f"http://{host}:3000"),
            "AdGuard": self._probe_http(f"http://{host}:8088") or self._probe_http(f"http://{host}:3080"),
        }
        up_count = sum(1 for v in svcs.values() if v)
        with self._lock:
            self._homelab_state = {
                "host": host,
                "ok": (rtt is not None) or (up_count > 0),
                "rtt_ms": round(rtt, 1) if rtt is not None else None,
                "services": svcs,
                "up_count": up_count,
                "total_count": len(svcs),
                "updated_at": time.time(),
            }

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            local_ip, gw_ip, iface = self._detect_network_addrs()
            if self._is_linux:
                cpu_total, cpu_cores = self._read_cpu_linux()
            else:
                try:
                    load1 = os.getloadavg()[0]
                    ncpu = os.cpu_count() or 1
                    cpu_total = round(min(100.0, (load1 / ncpu) * 100.0), 1)
                    cpu_cores = [cpu_total] * min(4, ncpu)
                except OSError:
                    cpu_total, cpu_cores = 0.0, []

            rx_b, tx_b = self._read_net_bytes(iface)
            rx_kbps, tx_kbps = 0.0, 0.0
            if self._is_linux and iface:
                if self._prev_net and (now - self._prev_net[0]) > 0.2:
                    dt_s = now - self._prev_net[0]
                    rx_kbps = max(0.0, (rx_b - self._prev_net[1]) / 1024.0 / dt_s)
                    tx_kbps = max(0.0, (tx_b - self._prev_net[2]) / 1024.0 / dt_s)
                self._prev_net = (now, rx_b, tx_b)

            temp_c, throttled = self._read_temp_and_throttle()
            wifi = self._read_wifi_linux(iface)

            do_ping = (now - self._last_ping_ts) >= self.PING_INTERVAL_SEC
            wan_rtt = None
            gw_rtt = None
            dns_ms = None
            if do_ping:
                self._last_ping_ts = now
                wan_rtt = _ping_rtt_ms("1.1.1.1", self._is_linux)
                if gw_ip:
                    gw_rtt = _ping_rtt_ms(gw_ip, self._is_linux)
                t0 = time.monotonic()
                try:
                    socket.getaddrinfo("opendata.adsb.fi", 443)
                    dns_ms = round((time.monotonic() - t0) * 1000.0, 1)
                except OSError:
                    dns_ms = None

            cfg = self._get_config()
            if (now - self._last_unifi_ts) >= self.UNIFI_INTERVAL_SEC:
                self._last_unifi_ts = now
                self._poll_unifi(cfg)
            if (now - self._last_homelab_ts) >= 15.0:
                self._last_homelab_ts = now
                self._poll_homelab()

            with self._lock:
                self._cpu_total = cpu_total
                self._cpu_cores = cpu_cores
                self._rx_kbps = round(rx_kbps, 1)
                self._tx_kbps = round(tx_kbps, 1)
                self._rx_hist.append(round(rx_kbps, 1))
                self._tx_hist.append(round(tx_kbps, 1))
                self._local_ip = local_ip
                self._gateway_ip = gw_ip
                self._active_iface = iface
                self._wifi = wifi
                if temp_c is not None:
                    self._temp_hist.append(temp_c)
                if do_ping:
                    self._dns_ms = dns_ms
                    self._ping_loss_window.append(0 if wan_rtt is not None else 1)
                    if wan_rtt is not None:
                        self._wan_rtt_hist.append(round(wan_rtt, 1))
                    if gw_rtt is not None:
                        self._gw_rtt_hist.append(round(gw_rtt, 1))
                self._services = self._read_services()
                self._throttled = throttled
                self._temp_c = temp_c

            self._stop.wait(timeout=self.SAMPLE_SEC)

    def get_state(self) -> dict[str, Any]:
        disk = shutil.disk_usage("/")
        disk_info = {
            "total_gb": round(disk.total / (1024 ** 3), 1),
            "used_gb": round(disk.used / (1024 ** 3), 1),
            "free_gb": round(disk.free / (1024 ** 3), 1),
            "pct": round((disk.used / disk.total) * 100.0, 1) if disk.total else 0.0,
        }
        load1, load5, load15 = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
        mem = self._read_mem_linux() if self._is_linux else {}

        with self._lock:
            wan_hist = list(self._wan_rtt_hist)
            gw_hist = list(self._gw_rtt_hist)
            loss_w = list(self._ping_loss_window)
            jitter = None
            if len(wan_hist) >= 2:
                diffs = [abs(wan_hist[i] - wan_hist[i - 1]) for i in range(1, len(wan_hist))]
                jitter = round(sum(diffs) / len(diffs), 1)
            loss_pct = round((sum(loss_w) / len(loss_w)) * 100.0, 1) if loss_w else 0.0
            return {
                "hostname": socket.gethostname(),
                "platform": "Raspberry Pi" if self._is_linux else platform.system(),
                "uptime_sec": self._read_uptime_sec(),
                "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
                "cpu": {"total_pct": self._cpu_total, "cores": list(self._cpu_cores)},
                "memory": mem,
                "disk": disk_info,
                "temp_c": getattr(self, "_temp_c", None),
                "temp_history": list(self._temp_hist),
                "throttled": getattr(self, "_throttled", "0x0"),
                "services": dict(self._services),
                "network": {
                    "iface": self._active_iface,
                    "local_ip": self._local_ip,
                    "gateway_ip": self._gateway_ip,
                    "rx_kbps": self._rx_kbps,
                    "tx_kbps": self._tx_kbps,
                    "rx_history": list(self._rx_hist),
                    "tx_history": list(self._tx_hist),
                    "wifi": dict(self._wifi),
                    "wan_rtt_ms": wan_hist[-1] if wan_hist else None,
                    "wan_rtt_history": wan_hist,
                    "gw_rtt_ms": gw_hist[-1] if gw_hist else None,
                    "gw_rtt_history": gw_hist,
                    "jitter_ms": jitter,
                    "loss_pct": loss_pct,
                    "dns_ms": self._dns_ms,
                },
                "unifi": dict(self._unifi_state),
                "homelab": dict(self._homelab_state),
                "updated_at": time.time(),
            }
