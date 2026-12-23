#!/usr/bin/env python3
"""Pi Air Radar — zero-dependency Python backend for live ADS-B radar kiosk."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import http.server
import json
import math
import mimetypes
import os
import pathlib
import queue
import re
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from collectors import NetworkCollector, SpaceCollector, WeatherCollector
from nest import NestManager

ROOT_DIR = pathlib.Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"
DEFAULT_DATA_DIR = ROOT_DIR / "data"

ADSB_FI_URL = "https://opendata.adsb.fi/api/v3/lat/{lat:.4f}/lon/{lon:.4f}/dist/{dist}"
ADSBDB_CALLSIGN_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"
# Esri World Dark Gray Base (ArcGIS tile order is {z}/{y}/{x}; JPEG/PNG).
TILE_UPSTREAM_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
USER_AGENT = "PiAirRadar/1.0 (+local-raspberry-pi-display)"

CALLSIGN_ROUTE_RE = re.compile(r"^[A-Z]{3}\d[A-Z0-9]{0,3}$")
HEX_RE = re.compile(r"^[0-9a-fA-F]{4,8}$")
RING_ID_RE = re.compile(r"^[0-9]{3,24}$")
RING_BRIDGE_URL = "http://127.0.0.1:8081"

# Built-in reference airports for regional radar context (extended with route endpoints).
PRESET_AIRPORTS = [
    # San Francisco Bay Area
    {"code": "SFO", "name": "San Francisco Intl", "lat": 37.6190, "lon": -122.3750, "major": True},
    {"code": "OAK", "name": "Oakland Intl", "lat": 37.7126, "lon": -122.2197, "major": True},
    {"code": "SJC", "name": "San Jose Mineta Intl", "lat": 37.3639, "lon": -121.9289, "major": True},
    {"code": "SQL", "name": "San Carlos", "lat": 37.5119, "lon": -122.2495, "major": False},
    {"code": "PAO", "name": "Palo Alto", "lat": 37.4611, "lon": -122.1150, "major": False},
    {"code": "NUQ", "name": "Moffett Federal", "lat": 37.4161, "lon": -122.0491, "major": False},
    {"code": "HWD", "name": "Hayward Executive", "lat": 37.6589, "lon": -122.1217, "major": False},
    {"code": "CCR", "name": "Buchanan Field", "lat": 37.9897, "lon": -122.0569, "major": False},
    {"code": "LVK", "name": "Livermore Municipal", "lat": 37.6934, "lon": -121.8203, "major": False},
    {"code": "HAF", "name": "Half Moon Bay", "lat": 37.5134, "lon": -122.5012, "major": False},
    {"code": "APC", "name": "Napa County", "lat": 38.2132, "lon": -122.2807, "major": False},
    {"code": "STS", "name": "Sonoma County", "lat": 38.5090, "lon": -122.8129, "major": False},
    {"code": "MRY", "name": "Monterey Regional", "lat": 36.5870, "lon": -121.8429, "major": False},
    {"code": "SMF", "name": "Sacramento Intl", "lat": 38.6954, "lon": -121.5908, "major": True},
    # Los Angeles
    {"code": "LAX", "name": "Los Angeles Intl", "lat": 33.9416, "lon": -118.4085, "major": True},
    {"code": "BUR", "name": "Hollywood Burbank", "lat": 34.2007, "lon": -118.3587, "major": True},
    {"code": "LGB", "name": "Long Beach", "lat": 33.8177, "lon": -118.1516, "major": False},
    {"code": "SNA", "name": "John Wayne", "lat": 33.6757, "lon": -117.8682, "major": True},
    {"code": "ONT", "name": "Ontario Intl", "lat": 34.0560, "lon": -117.6012, "major": True},
    {"code": "SMO", "name": "Santa Monica", "lat": 34.0158, "lon": -118.4513, "major": False},
    {"code": "VNY", "name": "Van Nuys", "lat": 34.2098, "lon": -118.4899, "major": False},
    # New York
    {"code": "JFK", "name": "John F. Kennedy Intl", "lat": 40.6413, "lon": -73.7781, "major": True},
    {"code": "LGA", "name": "LaGuardia", "lat": 40.7769, "lon": -73.8740, "major": True},
    {"code": "EWR", "name": "Newark Liberty Intl", "lat": 40.6895, "lon": -74.1745, "major": True},
    {"code": "TEB", "name": "Teterboro", "lat": 40.8501, "lon": -74.0608, "major": False},
    # Other hubs
    {"code": "ORD", "name": "Chicago O'Hare", "lat": 41.9742, "lon": -87.9073, "major": True},
    {"code": "MDW", "name": "Chicago Midway", "lat": 41.7868, "lon": -87.7522, "major": True},
    {"code": "SEA", "name": "Seattle-Tacoma Intl", "lat": 47.4502, "lon": -122.3088, "major": True},
    {"code": "BFI", "name": "Boeing Field", "lat": 47.5300, "lon": -122.3019, "major": False},
    {"code": "DFW", "name": "Dallas/Fort Worth", "lat": 32.8998, "lon": -97.0403, "major": True},
    {"code": "DAL", "name": "Dallas Love Field", "lat": 32.8471, "lon": -96.8518, "major": True},
    {"code": "DEN", "name": "Denver Intl", "lat": 39.8561, "lon": -104.6737, "major": True},
    {"code": "BOS", "name": "Boston Logan", "lat": 42.3656, "lon": -71.0096, "major": True},
    {"code": "MIA", "name": "Miami Intl", "lat": 25.7959, "lon": -80.2870, "major": True},
    {"code": "ATL", "name": "Atlanta Intl", "lat": 33.6407, "lon": -84.4277, "major": True},
]

STATION_PRESETS = [
    {"id": "sfo", "label": "San Francisco (SFO)", "station": "SFO RADAR", "lat": 37.6190, "lon": -122.3750, "radius_nm": 35},
    {"id": "lax", "label": "Los Angeles (LAX)", "station": "LAX RADAR", "lat": 33.9416, "lon": -118.4085, "radius_nm": 35},
    {"id": "jfk", "label": "New York (JFK/LGA/EWR)", "station": "NYC RADAR", "lat": 40.7128, "lon": -73.9352, "radius_nm": 35},
    {"id": "ord", "label": "Chicago (ORD)", "station": "ORD RADAR", "lat": 41.9742, "lon": -87.9073, "radius_nm": 35},
    {"id": "sea", "label": "Seattle (SEA)", "station": "SEA RADAR", "lat": 47.4502, "lon": -122.3088, "radius_nm": 35},
    {"id": "dfw", "label": "Dallas (DFW)", "station": "DFW RADAR", "lat": 32.8998, "lon": -97.0403, "radius_nm": 35},
]

VALID_SCREENS = ("radar", "weather", "space", "network", "unifi", "clock")
TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

DEFAULT_CONFIG: dict[str, Any] = {
    "station_name": "SFO RADAR",
    "lat": 37.6190,
    "lon": -122.3750,
    "radius_nm": 35,
    "units": "imperial",
    "poll_interval_sec": 8,
    "show_map": True,
    "show_sweep": True,
    "show_trails": True,
    "labels_mode": "auto",
    "filter_mode": "airborne",
    "carousel": {
        "enabled": True,
        "interval_sec": 40,
        "screens": ["radar", "weather", "space", "network", "unifi", "clock"],
        "night_schedule_enabled": True,
        "night_start": "22:30",
        "night_end": "06:30",
        "night_brightness": 45,
        "emergency_override": True,
    },
    "unifi": {
        "enabled": False,
        "url": "",
        "site": "default",
        "api_key": "",
        "verify_ssl": False,
    },
    "weather_location": {
        "name": "",
        "lat": None,
        "lon": None,
    },
    "nest": {
        "enabled": True,
        "events": ["person", "chime"],
        "cooldown_sec": 60,
        "popup_duration_sec": 20,
        "suppress_during_sleep": True,
        "sleep_start": "23:30",
        "sleep_end": "07:00",
    },
    "ring": {
        "enabled": True,
        "events": ["ding", "motion"],
        "ding_live_video": True,
        "motion_live_video": True,
        "cooldown_sec": 60,
        "popup_duration_sec": 20,
        "suppress_during_sleep": True,
    },
}


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def classify_aircraft(raw: dict[str, Any]) -> str:
    cat = str(raw.get("category") or "").upper()
    t = str(raw.get("t") or "").upper()
    desc = str(raw.get("desc") or "").upper()
    if cat == "A7" or "HELI" in desc or t in {"R22", "R44", "R66", "EC35", "EC45", "AS50", "B06", "B407", "S76", "UH60", "AW39"}:
        return "heli"
    if cat in {"A5"} or t.startswith(("B74", "B76", "B77", "B78", "A33", "A34", "A35", "A38", "MD11")):
        return "heavy"
    if cat in {"A4"} or t.startswith(("B75", "B73", "A31", "A32", "A20", "A21", "E19", "E17", "BCS", "CRJ", "MD8", "MD9")):
        return "airliner"
    if cat in {"A3"}:
        return "jet"
    if cat in {"A1", "A2"}:
        return "ga"
    if "GLIDER" in desc or cat == "B1":
        return "ga"
    return "airliner" if str(raw.get("flight") or "").strip()[:3].isalpha() and str(raw.get("flight") or "").strip()[3:4].isdigit() else "unknown"


def safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def safe_int(value: Any) -> int | None:
    f = safe_float(value)
    return int(round(f)) if f is not None else None


def normalize_config(raw: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    src = DEFAULT_CONFIG if base is None else base
    cfg: dict[str, Any] = {
        **src,
        "carousel": dict(DEFAULT_CONFIG["carousel"], **(src.get("carousel") or {})),
        "unifi": dict(DEFAULT_CONFIG["unifi"], **(src.get("unifi") or {})),
        "weather_location": dict(DEFAULT_CONFIG["weather_location"], **(src.get("weather_location") or {})),
        "nest": dict(DEFAULT_CONFIG["nest"], **(src.get("nest") or {})),
        "ring": dict(DEFAULT_CONFIG["ring"], **(src.get("ring") or {})),
    }
    if "station_name" in raw:
        name = str(raw["station_name"]).strip()[:32]
        if name:
            cfg["station_name"] = name
    if "lat" in raw:
        lat = safe_float(raw["lat"])
        if lat is None or not (-85.0 <= lat <= 85.0):
            raise ValueError("Latitude must be between -85 and 85.")
        cfg["lat"] = round(lat, 5)
    if "lon" in raw:
        lon = safe_float(raw["lon"])
        if lon is None or not (-180.0 <= lon <= 180.0):
            raise ValueError("Longitude must be between -180 and 180.")
        cfg["lon"] = round(lon, 5)
    if "radius_nm" in raw:
        radius = safe_int(raw["radius_nm"])
        if radius is None or not (5 <= radius <= 250):
            raise ValueError("Radius must be between 5 and 250 NM.")
        cfg["radius_nm"] = radius
    if "units" in raw and raw["units"] in {"imperial", "metric"}:
        cfg["units"] = raw["units"]
    if "poll_interval_sec" in raw:
        interval = safe_int(raw["poll_interval_sec"])
        if interval is None or not (5 <= interval <= 60):
            raise ValueError("Poll interval must be between 5 and 60 seconds.")
        cfg["poll_interval_sec"] = interval
    for key in ("show_map", "show_sweep", "show_trails"):
        if key in raw:
            cfg[key] = bool(raw[key])
    if "labels_mode" in raw and raw["labels_mode"] in {"auto", "all", "off"}:
        cfg["labels_mode"] = raw["labels_mode"]
    if "filter_mode" in raw and raw["filter_mode"] in {"all", "airborne", "commercial", "ga_heli"}:
        cfg["filter_mode"] = raw["filter_mode"]

    if isinstance(raw.get("carousel"), dict):
        c_raw = raw["carousel"]
        car = cfg["carousel"]
        for key in ("enabled", "night_schedule_enabled", "emergency_override"):
            if key in c_raw:
                car[key] = bool(c_raw[key])
        if "interval_sec" in c_raw:
            iv = safe_int(c_raw["interval_sec"])
            if iv is None or not (10 <= iv <= 300):
                raise ValueError("Carousel interval must be between 10 and 300 seconds.")
            car["interval_sec"] = iv
        if "night_brightness" in c_raw:
            br = safe_int(c_raw["night_brightness"])
            if br is None or not (15 <= br <= 100):
                raise ValueError("Night brightness must be between 15% and 100%.")
            car["night_brightness"] = br
        for key in ("night_start", "night_end"):
            if key in c_raw:
                tval = str(c_raw[key]).strip()
                if not TIME_HHMM_RE.match(tval):
                    raise ValueError(f"{key} must use HH:MM 24-hour format.")
                car[key] = tval
        if isinstance(c_raw.get("screens"), list):
            chosen = [str(s) for s in c_raw["screens"] if str(s) in VALID_SCREENS]
            deduped = list(dict.fromkeys(chosen))
            if not deduped:
                raise ValueError("Enable at least one carousel screen.")
            car["screens"] = deduped

    if isinstance(raw.get("unifi"), dict):
        u_raw = raw["unifi"]
        uni = cfg["unifi"]
        for key in ("enabled", "verify_ssl"):
            if key in u_raw:
                uni[key] = bool(u_raw[key])
        if "url" in u_raw:
            url_val = str(u_raw["url"]).strip().rstrip("/")
            if url_val and not url_val.startswith(("https://", "http://")):
                raise ValueError("UniFi URL must start with https:// or http://")
            uni["url"] = url_val[:120]
        if "site" in u_raw:
            uni["site"] = str(u_raw["site"]).strip()[:40] or "default"
        if "api_key" in u_raw:
            key_val = str(u_raw["api_key"]).strip()
            # Blank keeps existing key unless clear_api_key is explicitly passed.
            if key_val:
                uni["api_key"] = key_val[:256]
        if u_raw.get("clear_api_key"):
            uni["api_key"] = ""

    if isinstance(raw.get("weather_location"), dict):
        w_raw = raw["weather_location"]
        wl = cfg["weather_location"]
        if "name" in w_raw:
            wl["name"] = str(w_raw["name"]).strip()[:48]
        if w_raw.get("lat") in (None, "") or w_raw.get("lon") in (None, ""):
            if "lat" in w_raw or "lon" in w_raw:
                wl["lat"] = None
                wl["lon"] = None
        else:
            wlat = safe_float(w_raw.get("lat"))
            wlon = safe_float(w_raw.get("lon"))
            if wlat is None or not (-85.0 <= wlat <= 85.0):
                raise ValueError("Weather latitude must be between -85 and 85.")
            if wlon is None or not (-180.0 <= wlon <= 180.0):
                raise ValueError("Weather longitude must be between -180 and 180.")
            wl["lat"] = round(wlat, 5)
            wl["lon"] = round(wlon, 5)

    if isinstance(raw.get("nest"), dict):
        n_raw = raw["nest"]
        nest = cfg["nest"]
        for key in ("enabled", "suppress_during_sleep"):
            if key in n_raw:
                nest[key] = bool(n_raw[key])
        if "cooldown_sec" in n_raw:
            cd = safe_int(n_raw["cooldown_sec"])
            if cd is None or not (15 <= cd <= 600):
                raise ValueError("Nest cooldown must be between 15 and 600 seconds.")
            nest["cooldown_sec"] = cd
        if "popup_duration_sec" in n_raw:
            pd = safe_int(n_raw["popup_duration_sec"])
            if pd is None or not (10 <= pd <= 60):
                raise ValueError("Popup duration must be between 10 and 60 seconds.")
            nest["popup_duration_sec"] = pd
        if isinstance(n_raw.get("events"), list):
            valid_ev = {"person", "chime", "motion", "sound"}
            chosen = list(dict.fromkeys(str(e) for e in n_raw["events"] if str(e) in valid_ev))
            nest["events"] = chosen or ["person", "chime"]

    if isinstance(raw.get("ring"), dict):
        r_raw = raw["ring"]
        ring = cfg["ring"]
        for key in ("enabled", "ding_live_video", "motion_live_video", "suppress_during_sleep"):
            if key in r_raw:
                ring[key] = bool(r_raw[key])
        if "cooldown_sec" in r_raw:
            cd = safe_int(r_raw["cooldown_sec"])
            if cd is None or not (15 <= cd <= 600):
                raise ValueError("Ring cooldown must be between 15 and 600 seconds.")
            ring["cooldown_sec"] = cd
        if "popup_duration_sec" in r_raw:
            pd = safe_int(r_raw["popup_duration_sec"])
            if pd is None or not (10 <= pd <= 60):
                raise ValueError("Popup duration must be between 10 and 60 seconds.")
            ring["popup_duration_sec"] = pd
        if isinstance(r_raw.get("events"), list):
            valid_rev = {"ding", "motion"}
            chosen = list(dict.fromkeys(str(e) for e in r_raw["events"] if str(e) in valid_rev))
            ring["events"] = chosen or ["ding", "motion"]
    return cfg


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Strip secret UniFi API key before returning config over HTTP."""
    uni = cfg.get("unifi") or {}
    return {
        **cfg,
        "carousel": dict(cfg.get("carousel") or DEFAULT_CONFIG["carousel"]),
        "unifi": {
            "enabled": bool(uni.get("enabled")),
            "url": uni.get("url") or "",
            "site": uni.get("site") or "default",
            "verify_ssl": bool(uni.get("verify_ssl", False)),
            "has_api_key": bool(uni.get("api_key")),
        },
    }


class RouteCache:
    """SQLite-backed cache for ADSBDB flight route lookups."""

    HIT_TTL_SEC = 24 * 3600
    MISS_TTL_SEC = 2 * 3600

    def __init__(self, db_path: pathlib.Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS routes (
                callsign TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                found INTEGER NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def get(self, callsign: str) -> tuple[bool, dict[str, Any] | None]:
        """Returns (is_cached, route_dict_or_none)."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, found, fetched_at FROM routes WHERE callsign = ?",
                (callsign,),
            ).fetchone()
        if not row:
            return (False, None)
        payload, found, fetched_at = row
        ttl = self.HIT_TTL_SEC if found else self.MISS_TTL_SEC
        if now - fetched_at > ttl:
            return (False, None)
        if not found:
            return (True, None)
        try:
            return (True, json.loads(payload))
        except json.JSONDecodeError:
            return (False, None)

    def put(self, callsign: str, route: dict[str, Any] | None) -> None:
        now = time.time()
        found = 1 if route is not None else 0
        payload = json.dumps(route) if route is not None else "{}"
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO routes (callsign, payload, found, fetched_at) VALUES (?, ?, ?, ?)",
                (callsign, payload, found, now),
            )
            self._conn.commit()


class TileCache:
    """Disk-cached proxy for dark basemap raster tiles."""

    TTL_SEC = 30 * 24 * 3600

    def __init__(self, tiles_dir: pathlib.Path) -> None:
        self.tiles_dir = tiles_dir
        self.tiles_dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _tile_lock(self, key: str) -> threading.Lock:
        with self._guard:
            if key not in self._locks:
                if len(self._locks) > 512:
                    self._locks.clear()
                self._locks[key] = threading.Lock()
            return self._locks[key]

    def get_tile(self, z: int, x: int, y: int) -> tuple[bytes, str] | None:
        if not (0 <= z <= 14):
            return None
        max_xy = (1 << z) - 1
        if not (0 <= x <= max_xy and 0 <= y <= max_xy):
            return None
        tile_path = self.tiles_dir / str(z) / str(x) / f"{y}.tile"
        lock = self._tile_lock(f"{z}/{x}/{y}")
        with lock:
            if tile_path.exists():
                age = time.time() - tile_path.stat().st_mtime
                if age < self.TTL_SEC:
                    data = tile_path.read_bytes()
                    ctype = self._detect_mime(data)
                    if ctype:
                        return (data, ctype)
            url = TILE_UPSTREAM_URL.format(z=z, x=x, y=y)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        data = resp.read()
                        ctype = self._detect_mime(data)
                        if ctype:
                            tile_path.parent.mkdir(parents=True, exist_ok=True)
                            tmp = tile_path.with_suffix(".tmp")
                            tmp.write_bytes(data)
                            tmp.replace(tile_path)
                            return (data, ctype)
            except (urllib.error.URLError, TimeoutError, OSError):
                if tile_path.exists():
                    data = tile_path.read_bytes()
                    ctype = self._detect_mime(data)
                    if ctype:
                        return (data, ctype)
        return None

    @staticmethod
    def _detect_mime(data: bytes) -> str | None:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        return None


class RadarEngine:
    """Manages configuration, live ADS-B polling, flight trails, and route enrichment."""

    MAX_TRAIL_POINTS = 28
    TRAIL_EXPIRE_SEC = 180

    def __init__(self, data_dir: pathlib.Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.route_cache = RouteCache(self.data_dir / "cache.db")
        self.tile_cache = TileCache(self.data_dir / "tiles")

        self._lock = threading.Lock()
        self._config = self._load_config()
        self._aircraft_by_hex: dict[str, dict[str, Any]] = {}
        self._trails: dict[str, collections.deque[list[float]]] = {}
        self._last_seen_ts: dict[str, float] = {}
        self._route_queue: queue.Queue[str] = queue.Queue(maxsize=256)
        self._queued_callsigns: set[str] = set()
        self._in_flight_lock = threading.Lock()

        self._last_poll_ok: float | None = None
        self._last_poll_attempt: float | None = None
        self._last_error: str | None = None
        self._feed_status = "starting"
        self._poll_count = 0
        self._no_pos_count = 0
        self._poll_event = threading.Event()
        self._stop_event = threading.Event()
        self._backoff_sec = 0.0

        self._poller_thread = threading.Thread(target=self._poll_loop, daemon=True, name="adsb-poller")
        self._enrich_thread = threading.Thread(target=self._enrich_loop, daemon=True, name="route-enricher")
        self.weather = WeatherCollector(self.get_config, self._stop_event)
        self.space = SpaceCollector(self.get_config, self._stop_event)
        self.network = NetworkCollector(self.get_config, self._stop_event)
        self.nest = NestManager(self.data_dir, self.get_config, self._stop_event)

    def start(self) -> None:
        self._poller_thread.start()
        self._enrich_thread.start()
        self.weather.start()
        self.space.start()
        self.network.start()
        self.nest.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._poll_event.set()

    def _load_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return normalize_config(loaded)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                print(f"[warn] Ignoring invalid config.json: {exc}", file=sys.stderr)
        cfg = dict(DEFAULT_CONFIG)
        self._save_config(cfg)
        return cfg

    def _save_config(self, cfg: dict[str, Any]) -> None:
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.config_path)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._config)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            old_lat, old_lon, old_r = self._config["lat"], self._config["lon"], self._config["radius_nm"]
            old_wl = dict(self._config.get("weather_location") or {})
            updated = normalize_config(patch, base=self._config)
            self._config = updated
            self._save_config(updated)
            moved_center = abs(updated["lat"] - old_lat) > 0.01 or abs(updated["lon"] - old_lon) > 0.01
            wx_changed = moved_center or (updated.get("weather_location") != old_wl)
            if moved_center:
                self._trails.clear()
            if moved_center or updated["radius_nm"] > old_r:
                self._poll_event.set()
        if wx_changed:
            self.weather.notify_location_changed()
        return dict(updated)

    def _queue_route_lookup(self, callsign: str) -> None:
        if not CALLSIGN_ROUTE_RE.match(callsign):
            return
        cached, _ = self.route_cache.get(callsign)
        if cached:
            return
        with self._in_flight_lock:
            if callsign in self._queued_callsigns:
                return
            try:
                self._route_queue.put_nowait(callsign)
                self._queued_callsigns.add(callsign)
            except queue.Full:
                pass

    def _fetch_adsb(self, lat: float, lon: float, radius_nm: int) -> list[dict[str, Any]]:
        url = ADSB_FI_URL.format(lat=lat, lon=lon, dist=min(250, max(5, radius_nm)))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("ac") or payload.get("aircraft") or []

    def _poll_once(self) -> None:
        cfg = self.get_config()
        lat0, lon0, radius_nm = cfg["lat"], cfg["lon"], cfg["radius_nm"]
        # Query slightly past the ring so edge targets don't pop in/out abruptly.
        query_dist = min(250, int(math.ceil(radius_nm * 1.15)))
        now = time.time()
        with self._lock:
            self._last_poll_attempt = now

        try:
            raw_list = self._fetch_adsb(lat0, lon0, query_dist)
        except urllib.error.HTTPError as exc:
            with self._lock:
                self._last_error = f"HTTP {exc.code} from adsb.fi"
                self._feed_status = "stale" if self._last_poll_ok else "error"
            self._backoff_sec = 20.0 if exc.code == 429 else min(30.0, max(5.0, self._backoff_sec * 1.5))
            return
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            with self._lock:
                self._last_error = str(exc)[:120]
                self._feed_status = "stale" if self._last_poll_ok else "error"
            self._backoff_sec = min(30.0, max(4.0, self._backoff_sec * 1.5))
            return

        self._backoff_sec = 0.0
        updated_aircraft: dict[str, dict[str, Any]] = {}
        no_pos = 0
        closest_for_enrich: list[tuple[float, str]] = []

        for raw in raw_list:
            hx = str(raw.get("hex") or "").strip().lower()
            if not hx:
                continue
            lat = safe_float(raw.get("lat"))
            lon = safe_float(raw.get("lon"))
            if lat is None or lon is None:
                no_pos += 1
                continue

            alt_raw = raw.get("alt_baro")
            on_ground = isinstance(alt_raw, str) and alt_raw.lower() == "ground"
            alt_geom_ft = safe_int(raw.get("alt_geom"))
            alt_ft = 0 if on_ground else safe_int(alt_raw)
            if alt_ft is None:
                alt_ft = alt_geom_ft
            elif not on_ground and alt_ft < 0:
                # High barometric pressure can push uncorrected pressure altitude below 0 near sea level.
                alt_ft = alt_geom_ft if (alt_geom_ft is not None and alt_geom_ft >= 0) else 0

            callsign = str(raw.get("flight") or "").strip().upper()
            reg = str(raw.get("r") or "").strip().upper()
            ac_type = str(raw.get("t") or "").strip().upper()
            desc = str(raw.get("desc") or "").strip()
            operator = str(raw.get("ownOp") or "").strip()
            year = str(raw.get("year") or "").strip()
            squawk = str(raw.get("squawk") or "").strip()
            emergency = str(raw.get("emergency") or "none").strip().lower()
            is_emergency = emergency not in {"", "none"} or squawk in {"7500", "7600", "7700"}

            dst = safe_float(raw.get("dst"))
            if dst is None:
                dst = haversine_nm(lat0, lon0, lat, lon)
            bearing = safe_float(raw.get("dir"))
            if bearing is None:
                bearing = initial_bearing_deg(lat0, lon0, lat, lon)

            gs = safe_float(raw.get("gs"))
            track = safe_float(raw.get("track"))
            vrate = safe_int(raw.get("baro_rate"))
            if vrate is None:
                vrate = safe_int(raw.get("geom_rate"))

            ac_class = classify_aircraft(raw)
            is_commercial = bool(CALLSIGN_ROUTE_RE.match(callsign)) and ac_class in {"heavy", "airliner", "jet", "unknown"}

            if callsign and is_commercial:
                closest_for_enrich.append((dst, callsign))

            updated_aircraft[hx] = {
                "hex": hx,
                "callsign": callsign,
                "reg": reg,
                "type": ac_type,
                "desc": desc,
                "operator": operator,
                "year": year,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "alt_ft": alt_ft,
                "alt_geom_ft": safe_int(raw.get("alt_geom")),
                "on_ground": on_ground,
                "gs_kt": round(gs, 1) if gs is not None else None,
                "track": round(track, 1) if track is not None else None,
                "vrate_fpm": vrate,
                "squawk": squawk,
                "emergency": emergency if is_emergency else "none",
                "is_emergency": is_emergency,
                "dist_nm": round(dst, 2),
                "bearing_deg": round(bearing, 1),
                "ac_class": ac_class,
                "is_commercial": is_commercial,
                "seen_pos": round(safe_float(raw.get("seen_pos")) or 0.0, 1),
                "rssi": safe_float(raw.get("rssi")),
                "source_ts": now,
            }

        # Update trails under lock.
        with self._lock:
            for hx, ac in updated_aircraft.items():
                dq = self._trails.setdefault(hx, collections.deque(maxlen=self.MAX_TRAIL_POINTS))
                alt_val = ac["alt_ft"] if ac["alt_ft"] is not None else -1
                if not dq or haversine_nm(dq[-1][0], dq[-1][1], ac["lat"], ac["lon"]) > 0.04:
                    dq.append([ac["lat"], ac["lon"], alt_val, round(now, 1)])
                self._last_seen_ts[hx] = now

            expired = [hx for hx, ts in self._last_seen_ts.items() if now - ts > self.TRAIL_EXPIRE_SEC]
            for hx in expired:
                self._last_seen_ts.pop(hx, None)
                self._trails.pop(hx, None)

            self._aircraft_by_hex = updated_aircraft
            self._no_pos_count = no_pos
            self._last_poll_ok = now
            self._last_error = None
            self._feed_status = "live"
            self._poll_count += 1

        # Enqueue top 20 closest commercial callsigns for route lookup.
        closest_for_enrich.sort(key=lambda item: item[0])
        for _, cs in closest_for_enrich[:20]:
            self._queue_route_lookup(cs)

    def _poll_loop(self) -> None:
        last_request_ts = 0.0
        while not self._stop_event.is_set():
            # Strictly respect adsb.fi public rate limit (>= 2.5s between requests even on config changes).
            since = time.monotonic() - last_request_ts
            if last_request_ts > 0 and since < 2.5:
                self._stop_event.wait(timeout=2.5 - since)
                if self._stop_event.is_set():
                    break
            last_request_ts = time.monotonic()
            self._poll_once()
            cfg = self.get_config()
            wait_sec = max(5.0, float(cfg["poll_interval_sec"])) + self._backoff_sec
            self._poll_event.wait(timeout=wait_sec)
            self._poll_event.clear()

    def _fetch_route(self, callsign: str) -> dict[str, Any] | None:
        url = ADSBDB_CALLSIGN_URL.format(callsign=urllib.parse.quote(callsign))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status != 200:
                    return None
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        route = (data.get("response") or {}).get("flightroute")
        if not route:
            return None
        origin = route.get("origin") or {}
        dest = route.get("destination") or {}
        airline = route.get("airline") or {}
        return {
            "callsign_iata": route.get("callsign_iata") or "",
            "airline_name": airline.get("name") or "",
            "airline_icao": airline.get("icao") or "",
            "origin": {
                "iata": origin.get("iata_code") or origin.get("icao_code") or "",
                "icao": origin.get("icao_code") or "",
                "city": origin.get("municipality") or "",
                "name": origin.get("name") or "",
                "lat": safe_float(origin.get("latitude")),
                "lon": safe_float(origin.get("longitude")),
            },
            "destination": {
                "iata": dest.get("iata_code") or dest.get("icao_code") or "",
                "icao": dest.get("icao_code") or "",
                "city": dest.get("municipality") or "",
                "name": dest.get("name") or "",
                "lat": safe_float(dest.get("latitude")),
                "lon": safe_float(dest.get("longitude")),
            },
        }

    def _enrich_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                callsign = self._route_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                cached, _ = self.route_cache.get(callsign)
                if not cached:
                    route = self._fetch_route(callsign)
                    self.route_cache.put(callsign, route)
                    # Stay very gentle on public adsbdb rate limit (< 2 req/sec).
                    time.sleep(0.55)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
                time.sleep(2.0)
            finally:
                with self._in_flight_lock:
                    self._queued_callsigns.discard(callsign)

    def get_state(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cfg = dict(self._config)
            aircraft_copy = [dict(ac) for ac in self._aircraft_by_hex.values()]
            trails_copy = {hx: list(dq) for hx, dq in self._trails.items()}
            last_ok = self._last_poll_ok
            last_err = self._last_error
            status = self._feed_status
            no_pos = self._no_pos_count
            poll_count = self._poll_count

        if last_ok and now - last_ok > max(30.0, cfg["poll_interval_sec"] * 3.5):
            status = "stale"

        for ac in aircraft_copy:
            cs = ac["callsign"]
            if cs and CALLSIGN_ROUTE_RE.match(cs):
                _, route = self.route_cache.get(cs)
                if route:
                    ac["route"] = route
            ac["trail"] = trails_copy.get(ac["hex"], [])

        aircraft_copy.sort(key=lambda item: (item["on_ground"], item["dist_nm"]))

        airborne = [ac for ac in aircraft_copy if not ac["on_ground"]]
        in_range = [ac for ac in aircraft_copy if ac["dist_nm"] <= cfg["radius_nm"]]
        max_alt_ac = max((ac for ac in airborne if ac["alt_ft"] is not None), key=lambda a: a["alt_ft"], default=None)
        fastest_ac = max((ac for ac in airborne if ac["gs_kt"] is not None), key=lambda a: a["gs_kt"], default=None)
        emergencies = [ac for ac in aircraft_copy if ac["is_emergency"]]

        airports = []
        for ap in PRESET_AIRPORTS:
            d = haversine_nm(cfg["lat"], cfg["lon"], ap["lat"], ap["lon"])
            if d <= cfg["radius_nm"] * 1.4:
                airports.append(dict(ap, dist_nm=round(d, 1)))

        return {
            "server_time": now,
            "server_iso": dt.datetime.now(dt.timezone.utc).isoformat(),
            "hostname": socket.gethostname(),
            "config": public_config(cfg),
            "presets": STATION_PRESETS,
            "feed": {
                "status": status,
                "last_ok": last_ok,
                "age_sec": round(now - last_ok, 1) if last_ok else None,
                "error": last_err,
                "poll_count": poll_count,
                "no_pos_count": no_pos,
            },
            "stats": {
                "total": len(aircraft_copy),
                "in_range": len(in_range),
                "airborne": len(airborne),
                "on_ground": len(aircraft_copy) - len(airborne),
                "emergencies": len(emergencies),
                "max_alt_ft": max_alt_ac["alt_ft"] if max_alt_ac else None,
                "max_alt_callsign": (max_alt_ac["callsign"] or max_alt_ac["reg"] or max_alt_ac["hex"].upper()) if max_alt_ac else None,
                "max_gs_kt": fastest_ac["gs_kt"] if fastest_ac else None,
                "max_gs_callsign": (fastest_ac["callsign"] or fastest_ac["reg"] or fastest_ac["hex"].upper()) if fastest_ac else None,
            },
            "airports": airports,
            "aircraft": aircraft_copy,
        }

    def get_aircraft(self, hx: str) -> dict[str, Any] | None:
        hx = hx.strip().lower()
        if not HEX_RE.match(hx):
            return None
        with self._lock:
            ac = self._aircraft_by_hex.get(hx)
            if not ac:
                return None
            out = dict(ac)
            out["trail"] = list(self._trails.get(hx, []))
        cs = out.get("callsign") or ""
        if cs and CALLSIGN_ROUTE_RE.match(cs):
            cached, route = self.route_cache.get(cs)
            if cached and route:
                out["route"] = route
            else:
                self._queue_route_lookup(cs)
        return out

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "status": self._feed_status,
                "aircraft_count": len(self._aircraft_by_hex),
                "last_poll_ok": self._last_poll_ok,
            }


def make_handler(engine: RadarEngine):
    static_root = STATIC_DIR.resolve()

    class RadarHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep logs concise on Raspberry Pi journald.
            if args and str(args[0]).startswith(("GET /api/state", "GET /api/tile", "GET /api/rain", "GET /api/health", "GET /api/weather", "GET /api/space", "GET /api/network", "GET /api/nest/status", "GET /api/ring/status")):
                return
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

        def _send_bytes(self, code: int, body: bytes, content_type: str, cache_control: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self._send_bytes(code, body, "application/json; charset=utf-8")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/health":
                self._send_json(200, engine.health())
                return
            if path == "/api/state":
                self._send_json(200, engine.get_state())
                return
            if path == "/api/weather":
                self._send_json(200, engine.weather.get_state())
                return
            if path == "/api/space":
                self._send_json(200, engine.space.get_state())
                return
            if path == "/api/network":
                self._send_json(200, engine.network.get_state())
                return
            if path == "/api/nest/status":
                self._send_json(200, engine.nest.get_state())
                return
            if path == "/api/ring/status":
                try:
                    with urllib.request.urlopen(f"{RING_BRIDGE_URL}/status", timeout=2.5) as r:
                        self._send_bytes(200, r.read(), "application/json; charset=utf-8")
                except Exception:
                    self._send_json(200, {"configured": False, "ok": False, "devices": [], "error": None})
                return
            if path.startswith("/api/ring/snapshot/"):
                dev_id = path[len("/api/ring/snapshot/"):].strip("/")
                if not RING_ID_RE.match(dev_id):
                    self._send_bytes(400, b"", "text/plain")
                    return
                try:
                    with urllib.request.urlopen(f"{RING_BRIDGE_URL}/snapshot/{dev_id}", timeout=12.0) as r:
                        data = r.read()
                        self._send_bytes(200, data, "image/jpeg", cache_control="no-store")
                except Exception:
                    self._send_bytes(502, b"", "text/plain")
                return
            if path.startswith("/api/ring/live/"):
                dev_id = path[len("/api/ring/live/"):].strip("/")
                if not RING_ID_RE.match(dev_id):
                    self._send_bytes(400, b"", "text/plain")
                    return
                try:
                    upstream = urllib.request.urlopen(f"{RING_BRIDGE_URL}/live/{dev_id}", timeout=18.0)
                except Exception:
                    self._send_bytes(502, b"", "text/plain")
                    return
                try:
                    ctype = upstream.headers.get("Content-Type") or "multipart/x-mixed-replace; boundary=frame"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    while True:
                        chunk = upstream.read(8192)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    upstream.close()
                return
            if path == "/api/config":
                self._send_json(200, {"config": public_config(engine.get_config()), "presets": STATION_PRESETS})
                return
            if path.startswith("/api/rain/"):
                parts = path[len("/api/rain/"):].split("/")
                if len(parts) == 4 and parts[3].endswith(".png"):
                    try:
                        frame_ts = int(parts[0])
                        z = int(parts[1])
                        x = int(parts[2])
                        y = int(parts[3][:-4])
                    except ValueError:
                        self._send_bytes(400, b"", "text/plain")
                        return
                    data = engine.weather.get_rain_tile(frame_ts, z, x, y)
                    if data:
                        self._send_bytes(200, data, "image/png", cache_control="public, max-age=600")
                    else:
                        self.send_response(204)
                        self.send_header("Cache-Control", "public, max-age=120")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    return
                self._send_bytes(404, b"", "text/plain")
                return
            if path.startswith("/api/aircraft/"):
                hx = path[len("/api/aircraft/"):].strip("/")
                ac = engine.get_aircraft(hx)
                if ac is None:
                    self._send_json(404, {"error": "Aircraft not found"})
                else:
                    self._send_json(200, ac)
                return
            if path.startswith("/api/tile/"):
                parts = path[len("/api/tile/"):].split("/")
                if len(parts) == 3 and parts[2].endswith(".png"):
                    try:
                        z = int(parts[0])
                        x = int(parts[1])
                        y = int(parts[2][:-4])
                    except ValueError:
                        self._send_bytes(400, b"", "text/plain")
                        return
                    tile = engine.tile_cache.get_tile(z, x, y)
                    if tile:
                        data, ctype = tile
                        self._send_bytes(200, data, ctype, cache_control="public, max-age=86400")
                    else:
                        self.send_response(204)
                        self.send_header("Cache-Control", "public, max-age=300")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    return
                self._send_bytes(404, b"", "text/plain")
                return

            # Static files with strict path traversal prevention.
            rel = "index.html" if path in {"", "/"} else path.lstrip("/")
            candidate = (static_root / rel).resolve()
            if not candidate.is_relative_to(static_root) or not candidate.is_file():
                self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
                return
            mime, _ = mimetypes.guess_type(str(candidate))
            if not mime:
                mime = "application/octet-stream"
            if mime.startswith("text/") or mime in {"application/javascript", "application/json"}:
                mime = f"{mime}; charset=utf-8"
            self._send_bytes(200, candidate.read_bytes(), mime, cache_control="no-cache")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length < 0 or length > 65536:
                    self._send_json(400, {"error": "Invalid request body size"})
                    return
                body_bytes = self.rfile.read(length) if length > 0 else b"{}"
                raw = json.loads(body_bytes.decode("utf-8"))
                if not isinstance(raw, dict):
                    self._send_json(400, {"error": "JSON object expected"})
                    return
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if parsed.path == "/api/config":
                try:
                    cfg = engine.update_config(raw)
                    self._send_json(200, {"ok": True, "config": public_config(cfg)})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return
            if parsed.path == "/api/nest/webrtc/start":
                try:
                    res = engine.nest.start_webrtc(str(raw.get("device_id") or ""), str(raw.get("offer_sdp") or ""))
                    self._send_json(200, res)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(502, {"error": str(exc)[:160]})
                return
            if parsed.path == "/api/nest/webrtc/stop":
                try:
                    engine.nest.stop_webrtc(str(raw.get("device_id") or ""), str(raw.get("media_session_id") or ""))
                except Exception:
                    pass
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/api/nest/dismiss":
                engine.nest.dismiss_alert(safe_int(raw.get("id")))
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/api/nest/test":
                self._send_json(200, {"ok": True, "alert": engine.nest.trigger_test_alert("nest")})
                return
            if parsed.path == "/api/ring/test":
                self._send_json(200, {"ok": True, "alert": engine.nest.trigger_test_alert("ring")})
                return
            if parsed.path == "/api/ring/event":
                if self.client_address[0] not in {"127.0.0.1", "::1"}:
                    self._send_json(403, {"error": "Localhost only"})
                    return
                try:
                    res = engine.nest.enqueue_ring_event(raw)
                    self._send_json(200, {"ok": True, **res})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return
            self._send_json(404, {"error": "Not found"})

    return RadarHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Pi Air Radar live ADS-B server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="Persistent state directory")
    args = parser.parse_args()

    engine = RadarEngine(pathlib.Path(args.data_dir))
    engine.start()

    server = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(engine))
    server.daemon_threads = True

    def _shutdown(_signum: int, _frame: Any) -> None:
        engine.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    print(f"Pi Air Radar listening on http://{args.host}:{args.port} (data: {args.data_dir})", flush=True)
    try:
        server.serve_forever()
    finally:
        engine.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
