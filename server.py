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

from airlabs import AirLabsManager
from atc import AtcManager, build_whisper_prompt, is_safe_stream_url
from collectors import NetworkCollector, SpaceCollector, WeatherCollector
from nest import NestManager

ROOT_DIR = pathlib.Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"
DEFAULT_DATA_DIR = ROOT_DIR / "data"

ADSB_FI_URL = "https://opendata.adsb.fi/api/v3/lat/{lat:.4f}/lon/{lon:.4f}/dist/{dist}"
ADSBDB_CALLSIGN_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"
# Esri World Dark Gray Base & World Imagery Satellite (ArcGIS tile order is {z}/{y}/{x}).
TILE_UPSTREAM_URLS = {
    "dark": "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    "sat": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
}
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
    # Oahu / Hawaiian Islands
    {"code": "HNL", "name": "Daniel K. Inouye Intl", "lat": 21.3187, "lon": -157.9225, "major": True},
    {"code": "JRF", "name": "Kalaeloa / John Rodgers", "lat": 21.3071, "lon": -158.0704, "major": False},
    {"code": "NGF", "name": "MCAS Kaneohe Bay", "lat": 21.4505, "lon": -157.7679, "major": False},
    {"code": "HDH", "name": "Dillingham Airfield", "lat": 21.5795, "lon": -158.1973, "major": False},
    {"code": "MKK", "name": "Molokai", "lat": 21.1528, "lon": -157.0964, "major": False},
    {"code": "LNY", "name": "Lanai", "lat": 20.7856, "lon": -156.9514, "major": False},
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

# Verified FAA/ICAO navigation waypoints and VOR/VORTAC navaids for SFO & HNL scopes.
PRESET_WAYPOINTS = [
    # San Francisco (KSFO) VOR/VORTACs
    {"code": "SAU", "name": "Sausalito VORTAC", "lat": 37.8553, "lon": -122.5230, "kind": "vor"},
    {"code": "OSI", "name": "Woodside VORTAC", "lat": 37.3925, "lon": -122.2813, "kind": "vor"},
    {"code": "PYE", "name": "Point Reyes VOR/DME", "lat": 38.0798, "lon": -122.8678, "kind": "vor"},
    # San Francisco (KSFO) approach / arrival / departure fixes
    {"code": "AXMUL", "name": "RWY 28R FAF", "lat": 37.5715, "lon": -122.2572, "kind": "fix"},
    {"code": "CEPIN", "name": "RWY 28R IF", "lat": 37.5359, "lon": -122.1729, "kind": "fix"},
    {"code": "MENLO", "name": "Peninsula Arrival Fix", "lat": 37.4637, "lon": -122.1537, "kind": "fix"},
    {"code": "SIDBY", "name": "RWY 28 Bridge/RNAV Fix", "lat": 37.4507, "lon": -122.1447, "kind": "fix"},
    {"code": "EDDYY", "name": "SERFR Approach Fix", "lat": 37.3749, "lon": -122.1188, "kind": "fix"},
    {"code": "DUMBA", "name": "Dumbarton IAF", "lat": 37.3875, "lon": -122.0156, "kind": "fix"},
    {"code": "ARCHI", "name": "RWY 28R IAF", "lat": 37.4908, "lon": -121.8756, "kind": "fix"},
    {"code": "FAITH", "name": "Down-the-Bay IAF", "lat": 37.4012, "lon": -121.8619, "kind": "fix"},
    {"code": "BERKS", "name": "ALWYS STAR Fix", "lat": 37.8608, "lon": -122.2117, "kind": "fix"},
    {"code": "BDEGA", "name": "BDEGA STAR Fix", "lat": 37.8231, "lon": -122.5922, "kind": "fix"},
    {"code": "LOZIT", "name": "BDEGA North Arrival Fix", "lat": 37.8993, "lon": -122.6732, "kind": "fix"},
    {"code": "STINS", "name": "Coastal Arrival Fix", "lat": 37.8233, "lon": -122.7567, "kind": "fix"},
    {"code": "STLER", "name": "STLER Coastal Arrival Fix", "lat": 37.7014, "lon": -122.7111, "kind": "fix"},
    {"code": "PIRAT", "name": "PIRAT STAR Fix SW", "lat": 37.2576, "lon": -122.8634, "kind": "fix"},
    {"code": "SSTIK", "name": "SSTIK RNAV SID Fix", "lat": 37.6783, "lon": -122.3617, "kind": "fix"},
    {"code": "TYDYE", "name": "RWY 1R RNAV Dep Fix", "lat": 37.6893, "lon": -122.2689, "kind": "fix"},
    {"code": "TRUKN", "name": "Departure Fix NE", "lat": 37.7176, "lon": -122.2146, "kind": "fix"},
    {"code": "NIITE", "name": "NIITE Night SID Fix", "lat": 37.8452, "lon": -122.3869, "kind": "fix"},
    {"code": "WESLA", "name": "WESLA RNAV SID Fix", "lat": 37.6644, "lon": -122.4803, "kind": "fix"},
    {"code": "CORKK", "name": "NW Oceanic Dep Fix", "lat": 37.7336, "lon": -122.4976, "kind": "fix"},
    {"code": "PORTE", "name": "PORTE Coastal SID Fix", "lat": 37.4898, "lon": -122.4746, "kind": "fix"},
    {"code": "WAMMY", "name": "West Oceanic Dep Fix", "lat": 37.5411, "lon": -122.7241, "kind": "fix"},
    {"code": "HADLY", "name": "SW Coastal Dep Fix", "lat": 37.4024, "lon": -122.5756, "kind": "fix"},
    {"code": "BOLDR", "name": "Big Sur STAR Fix", "lat": 37.1708, "lon": -122.0761, "kind": "fix"},
    {"code": "CEDES", "name": "CEDES DYAMD STAR Fix", "lat": 37.5508, "lon": -121.6246, "kind": "fix"},
    {"code": "RISTI", "name": "RISTI East Arrival Fix", "lat": 37.6081, "lon": -121.5333, "kind": "fix"},
    {"code": "MOVDD", "name": "East Arrival Fix", "lat": 37.6614, "lon": -121.4482, "kind": "fix"},
    # Honolulu (PHNL) VOR/VORTACs
    {"code": "CKH", "name": "Koko Head VORTAC", "lat": 21.2653, "lon": -157.7031, "kind": "vor"},
    {"code": "MKK", "name": "Molokai VORTAC", "lat": 21.1383, "lon": -157.1667, "kind": "vor"},
    {"code": "LNY", "name": "Lanai VORTAC", "lat": 20.7856, "lon": -156.9514, "kind": "vor"},
    {"code": "LIH", "name": "Lihue VORTAC", "lat": 21.9761, "lon": -159.3389, "kind": "vor"},
    {"code": "SOK", "name": "South Kauai VORTAC", "lat": 21.9000, "lon": -159.5283, "kind": "vor"},
    # Honolulu (PHNL) approach / arrival / departure fixes
    {"code": "EWABE", "name": "RWY 08L Outer Marker", "lat": 21.3253, "lon": -158.0489, "kind": "fix"},
    {"code": "SHIGI", "name": "West Airway Fix", "lat": 21.3042, "lon": -158.1715, "kind": "fix"},
    {"code": "SELIC", "name": "RNAV RWY 08L IF", "lat": 21.3250, "lon": -158.2082, "kind": "fix"},
    {"code": "PERLY", "name": "ILS RWY 04R FAF", "lat": 21.2685, "lon": -157.9914, "kind": "fix"},
    {"code": "YEPGU", "name": "ILS RWY 04R IF", "lat": 21.1699, "lon": -158.1307, "kind": "fix"},
    {"code": "OPIHI", "name": "OPIHI Three SID Fix", "lat": 21.0959, "lon": -158.0040, "kind": "fix"},
    {"code": "ALANA", "name": "South Arrival Fix", "lat": 21.0753, "lon": -157.9391, "kind": "fix"},
    {"code": "BAMBO", "name": "Northeast Fix", "lat": 21.4165, "lon": -157.5100, "kind": "fix"},
    {"code": "PALAY", "name": "PALAY Three SID Fix", "lat": 21.1058, "lon": -157.5703, "kind": "fix"},
    {"code": "LOKIE", "name": "Molokai / PALAY Fix", "lat": 21.1240, "lon": -157.3451, "kind": "fix"},
    {"code": "KAENA", "name": "KAENA STAR Fix NW", "lat": 21.5411, "lon": -158.3628, "kind": "fix"},
    {"code": "KEOLA", "name": "KEOLA Three SID Fix", "lat": 21.2981, "lon": -158.4905, "kind": "fix"},
    {"code": "BOOKE", "name": "BOOKE Eight STAR", "lat": 21.4631, "lon": -158.4498, "kind": "fix"},
    {"code": "OPACA", "name": "OPACA Four STAR", "lat": 20.9389, "lon": -158.2374, "kind": "fix"},
    {"code": "JULLE", "name": "JULLE Five STAR", "lat": 20.9599, "lon": -157.5765, "kind": "fix"},
    {"code": "SAKKI", "name": "SAKKI Five STAR", "lat": 20.9318, "lon": -157.4883, "kind": "fix"},
]

STATION_PRESETS = [
    {"id": "sfo", "label": "San Francisco (SFO)", "station": "SFO RADAR", "lat": 37.6190, "lon": -122.3750, "radius_nm": 35},
    {"id": "hnl", "label": "Honolulu (HNL)", "station": "HNL RADAR", "lat": 21.3187, "lon": -157.9225, "radius_nm": 35},
    {"id": "lax", "label": "Los Angeles (LAX)", "station": "LAX RADAR", "lat": 33.9416, "lon": -118.4085, "radius_nm": 35},
    {"id": "jfk", "label": "New York (JFK/LGA/EWR)", "station": "NYC RADAR", "lat": 40.7128, "lon": -73.9352, "radius_nm": 35},
    {"id": "ord", "label": "Chicago (ORD)", "station": "ORD RADAR", "lat": 41.9742, "lon": -87.9073, "radius_nm": 35},
    {"id": "sea", "label": "Seattle (SEA)", "station": "SEA RADAR", "lat": 47.4502, "lon": -122.3088, "radius_nm": 35},
    {"id": "dfw", "label": "Dallas (DFW)", "station": "DFW RADAR", "lat": 32.8998, "lon": -97.0403, "radius_nm": 35},
]

# FAA-verified runway threshold coordinates for zoomed-in departure surface views.
AIRPORT_RUNWAYS: dict[str, list[dict[str, Any]]] = {
    "SFO": [
        {"name": "10L/28R", "end1": "10L", "lat1": 37.62873, "lon1": -122.39368, "end2": "28R", "lat2": 37.61354, "lon2": -122.35729, "width_ft": 200},
        {"name": "10R/28L", "end1": "10R", "lat1": 37.62630, "lon1": -122.39310, "end2": "28L", "lat2": 37.61170, "lon2": -122.35840, "width_ft": 200},
        {"name": "01L/19R", "end1": "01L", "lat1": 37.60794, "lon1": -122.38309, "end2": "19R", "lat2": 37.62644, "lon2": -122.37066, "width_ft": 200},
        {"name": "01R/19L", "end1": "01R", "lat1": 37.60630, "lon1": -122.38100, "end2": "19L", "lat2": 37.62730, "lon2": -122.36710, "width_ft": 200},
    ],
    "HNL": [
        {"name": "08L/26R", "end1": "08L", "lat1": 21.32525, "lon1": -157.94338, "end2": "26R", "lat2": 21.32525, "lon2": -157.90706, "width_ft": 150},
        {"name": "08R/26L", "end1": "08R", "lat1": 21.30675, "lon1": -157.94585, "end2": "26L", "lat2": 21.30675, "lon2": -157.91059, "width_ft": 200},
        {"name": "04L/22R", "end1": "04L", "lat1": 21.31833, "lon1": -157.92332, "end2": "22R", "lat2": 21.32985, "lon2": -157.90700, "width_ft": 150},
        {"name": "04R/22L", "end1": "04R", "lat1": 21.31392, "lon1": -157.92713, "end2": "22L", "lat2": 21.32883, "lon2": -157.90601, "width_ft": 150},
    ],
}

# Verified OpenStreetMap taxiway centerlines + FAA designators for KSFO & PHNL.
TAXIWAYS_PATH = ROOT_DIR / "taxiways.json"
try:
    AIRPORT_TAXIWAYS: dict[str, dict[str, Any]] = json.loads(TAXIWAYS_PATH.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    AIRPORT_TAXIWAYS = {}

VALID_SCREENS = ("radar", "sfo_dep", "hnl", "hnl_dep", "weather", "space", "network", "unifi", "clock")
VALID_FILTER_MODES = ("airport", "arrivals", "departures", "all", "airborne", "commercial", "ga_heli")
TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

AIRPORT_CODE_ALIASES: dict[str, set[str]] = {
    "SFO": {"SFO", "KSFO"},
    "HNL": {"HNL", "PHNL"},
}

DEFAULT_CONFIG: dict[str, Any] = {
    "station_name": "SFO ARRIVALS",
    "airport_code": "SFO",
    "lat": 37.6190,
    "lon": -122.3750,
    "radius_nm": 35,
    "units": "imperial",
    "poll_interval_sec": 8,
    "show_map": True,
    "show_sweep": True,
    "show_trails": True,
    "show_weather_radar": True,
    "show_waypoints": True,
    "labels_mode": "auto",
    "filter_mode": "arrivals",
    "sfo_dep_radar": {
        "station_name": "SFO LIVE",
        "airport_code": "SFO",
        "lat": 37.6190,
        "lon": -122.3750,
        "radius_nm": 2.2,
        "filter_mode": "airport",
    },
    "hnl_radar": {
        "station_name": "HNL ARRIVALS",
        "airport_code": "HNL",
        "lat": 21.3187,
        "lon": -157.9225,
        "radius_nm": 35,
        "filter_mode": "arrivals",
    },
    "hnl_dep_radar": {
        "station_name": "HNL LIVE",
        "airport_code": "HNL",
        "lat": 21.3178,
        "lon": -157.9235,
        "radius_nm": 2.4,
        "filter_mode": "airport",
    },
    "carousel": {
        "enabled": True,
        "interval_sec": 40,
        "screen_durations": {
            "radar": 300,
            "sfo_dep": 300,
            "hnl": 300,
            "hnl_dep": 300,
        },
        "screens": ["radar", "sfo_dep", "hnl", "hnl_dep", "weather", "space", "network", "unifi", "clock"],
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
    "atc": {
        "enabled": True,
        "stt_url": "http://192.168.1.111:8090",
        "ha_webhook_url": "http://192.168.1.111:8123/api/webhook/pi_air_radar_atc_alert",
        "tap_target": "auto",
        "highlight_sec": 10,
        "default_muted": True,
        "volume": 0.65,
        "streams": {
            "radar": {"label": "SFO APP", "url": ""},
            "sfo_dep": {"label": "SFO TWR/GND", "url": ""},
            "hnl": {"label": "HNL APP", "url": ""},
            "hnl_dep": {"label": "HNL TWR/GND", "url": ""},
        },
    },
    "airlabs": {
        "enabled": False,
        "api_key": "",
        "include_hnl": False,
        "board_interval_min": 120,
        "daily_limit": 30,
        "monthly_limit": 900,
        "fallback_daily_limit": 6,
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
    src_car = src.get("carousel") or {}
    merged_durs = dict(DEFAULT_CONFIG["carousel"]["screen_durations"], **(src_car.get("screen_durations") or {}))
    src_atc = src.get("atc") or {}
    def_atc_streams = DEFAULT_CONFIG["atc"]["streams"]
    merged_streams = {
        k: dict(def_atc_streams[k], **((src_atc.get("streams") or {}).get(k) or {}))
        for k in def_atc_streams
    }
    cfg: dict[str, Any] = {
        **src,
        "sfo_dep_radar": dict(DEFAULT_CONFIG["sfo_dep_radar"], **(src.get("sfo_dep_radar") or {})),
        "hnl_radar": dict(DEFAULT_CONFIG["hnl_radar"], **(src.get("hnl_radar") or {})),
        "hnl_dep_radar": dict(DEFAULT_CONFIG["hnl_dep_radar"], **(src.get("hnl_dep_radar") or {})),
        "carousel": {**dict(DEFAULT_CONFIG["carousel"], **src_car), "screen_durations": merged_durs},
        "unifi": dict(DEFAULT_CONFIG["unifi"], **(src.get("unifi") or {})),
        "weather_location": dict(DEFAULT_CONFIG["weather_location"], **(src.get("weather_location") or {})),
        "nest": dict(DEFAULT_CONFIG["nest"], **(src.get("nest") or {})),
        "ring": dict(DEFAULT_CONFIG["ring"], **(src.get("ring") or {})),
        "atc": {**dict(DEFAULT_CONFIG["atc"], **src_atc), "streams": merged_streams},
        "airlabs": dict(DEFAULT_CONFIG["airlabs"], **(src.get("airlabs") or {})),
    }
    if "station_name" in raw:
        name = str(raw["station_name"]).strip()[:32]
        if name:
            cfg["station_name"] = name
    if "airport_code" in raw:
        code = str(raw["airport_code"]).strip().upper()[:4]
        if code:
            cfg["airport_code"] = code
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
    for key in ("show_map", "show_sweep", "show_trails", "show_weather_radar", "show_waypoints"):
        if key in raw:
            cfg[key] = bool(raw[key])
    if "labels_mode" in raw and raw["labels_mode"] in {"auto", "all", "off"}:
        cfg["labels_mode"] = raw["labels_mode"]
    if "filter_mode" in raw and raw["filter_mode"] in VALID_FILTER_MODES:
        cfg["filter_mode"] = raw["filter_mode"]

    for sub_key, min_r, max_r in (("sfo_dep_radar", 1.0, 25.0), ("hnl_radar", 5.0, 250.0), ("hnl_dep_radar", 1.0, 25.0)):
        if isinstance(raw.get(sub_key), dict):
            s_raw = raw[sub_key]
            sub = cfg[sub_key]
            if "station_name" in s_raw:
                name = str(s_raw["station_name"]).strip()[:32]
                if name:
                    sub["station_name"] = name
            if "radius_nm" in s_raw:
                sr = safe_float(s_raw["radius_nm"])
                if sr is None or not (min_r <= sr <= max_r):
                    raise ValueError(f"{sub_key} radius must be between {min_r} and {max_r} NM.")
                sub["radius_nm"] = round(sr, 2) if sub_key.endswith("_dep_radar") else int(round(sr))
            if "filter_mode" in s_raw and s_raw["filter_mode"] in VALID_FILTER_MODES:
                sub["filter_mode"] = s_raw["filter_mode"]

    if isinstance(raw.get("carousel"), dict):
        c_raw = raw["carousel"]
        car = cfg["carousel"]
        for key in ("enabled", "night_schedule_enabled", "emergency_override"):
            if key in c_raw:
                car[key] = bool(c_raw[key])
        if "interval_sec" in c_raw:
            iv = safe_int(c_raw["interval_sec"])
            if iv is None or not (10 <= iv <= 600):
                raise ValueError("Carousel interval must be between 10 and 600 seconds.")
            car["interval_sec"] = iv
        if isinstance(c_raw.get("screen_durations"), dict):
            durs = dict(car.get("screen_durations") or {})
            for sid, sval in c_raw["screen_durations"].items():
                if str(sid) not in VALID_SCREENS:
                    continue
                if sval in (None, ""):
                    durs.pop(str(sid), None)
                    continue
                dv = safe_int(sval)
                if dv is None or not (10 <= dv <= 600):
                    raise ValueError(f"Duration for {sid} must be between 10 and 600 seconds.")
                durs[str(sid)] = dv
            car["screen_durations"] = durs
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

    if isinstance(raw.get("atc"), dict):
        a_raw = raw["atc"]
        atc = cfg["atc"]
        for key in ("enabled", "default_muted"):
            if key in a_raw:
                atc[key] = bool(a_raw[key])
        if "stt_url" in a_raw:
            s_url = str(a_raw["stt_url"] or "").strip().rstrip("/")
            if s_url and not s_url.startswith(("http://", "https://")):
                raise ValueError("ATC STT URL must start with http:// or https://")
            atc["stt_url"] = s_url[:160]
        if "ha_webhook_url" in a_raw:
            w_url = str(a_raw["ha_webhook_url"] or "").strip()
            if w_url and not w_url.startswith(("http://", "https://")):
                raise ValueError("HA webhook URL must start with http:// or https://")
            atc["ha_webhook_url"] = w_url[:240]
        if "tap_target" in a_raw and str(a_raw["tap_target"]) in {"auto", "radar", "sfo_dep", "hnl", "hnl_dep"}:
            atc["tap_target"] = str(a_raw["tap_target"])
        if "highlight_sec" in a_raw:
            hs = safe_int(a_raw["highlight_sec"])
            if hs is None or not (4 <= hs <= 30):
                raise ValueError("ATC highlight duration must be between 4 and 30 seconds.")
            atc["highlight_sec"] = hs
        if "volume" in a_raw:
            vol = safe_float(a_raw["volume"])
            if vol is None or not (0.0 <= vol <= 1.0):
                raise ValueError("ATC volume must be between 0 and 1.")
            atc["volume"] = round(vol, 2)
        if isinstance(a_raw.get("streams"), dict):
            streams = atc["streams"]
            for vid in ("radar", "sfo_dep", "hnl", "hnl_dep"):
                if isinstance(a_raw["streams"].get(vid), dict):
                    sinfo = a_raw["streams"][vid]
                    if "label" in sinfo:
                        streams[vid]["label"] = str(sinfo["label"] or "").strip()[:24]
                    if "url" in sinfo:
                        u = str(sinfo["url"] or "").strip()[:300]
                        if u and not is_safe_stream_url(u):
                            raise ValueError(f"Invalid stream URL for {vid}.")
                        streams[vid]["url"] = u

    if isinstance(raw.get("airlabs"), dict):
        al_raw = raw["airlabs"]
        al = cfg["airlabs"]
        for key in ("enabled", "include_hnl"):
            if key in al_raw:
                al[key] = bool(al_raw[key])
        if "api_key" in al_raw:
            ak = str(al_raw["api_key"] or "").strip()
            if ak:
                al["api_key"] = ak[:256]
        if al_raw.get("clear_api_key"):
            al["api_key"] = ""
        if "board_interval_min" in al_raw:
            iv = safe_int(al_raw["board_interval_min"])
            if iv is None or not (30 <= iv <= 720):
                raise ValueError("AirLabs board interval must be between 30 and 720 minutes.")
            al["board_interval_min"] = iv
        if "daily_limit" in al_raw:
            dl = safe_int(al_raw["daily_limit"])
            if dl is None or not (1 <= dl <= 200):
                raise ValueError("AirLabs daily limit must be between 1 and 200.")
            al["daily_limit"] = dl
        if "monthly_limit" in al_raw:
            ml = safe_int(al_raw["monthly_limit"])
            if ml is None or not (1 <= ml <= 5000):
                raise ValueError("AirLabs monthly limit must be between 1 and 5000.")
            al["monthly_limit"] = ml
        if "fallback_daily_limit" in al_raw:
            fl = safe_int(al_raw["fallback_daily_limit"])
            if fl is None or not (0 <= fl <= 50):
                raise ValueError("AirLabs fallback daily limit must be between 0 and 50.")
            al["fallback_daily_limit"] = fl
    return cfg


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Strip secret API keys before returning config over HTTP."""
    uni = cfg.get("unifi") or {}
    al = cfg.get("airlabs") or {}
    car = cfg.get("carousel") or DEFAULT_CONFIG["carousel"]
    return {
        **cfg,
        "sfo_dep_radar": dict(DEFAULT_CONFIG["sfo_dep_radar"], **(cfg.get("sfo_dep_radar") or {})),
        "hnl_radar": dict(DEFAULT_CONFIG["hnl_radar"], **(cfg.get("hnl_radar") or {})),
        "hnl_dep_radar": dict(DEFAULT_CONFIG["hnl_dep_radar"], **(cfg.get("hnl_dep_radar") or {})),
        "carousel": {
            **dict(DEFAULT_CONFIG["carousel"], **car),
            "screen_durations": dict(DEFAULT_CONFIG["carousel"]["screen_durations"], **(car.get("screen_durations") or {})),
        },
        "unifi": {
            "enabled": bool(uni.get("enabled")),
            "url": uni.get("url") or "",
            "site": uni.get("site") or "default",
            "verify_ssl": bool(uni.get("verify_ssl", False)),
            "has_api_key": bool(uni.get("api_key")),
        },
        "airlabs": {
            "enabled": bool(al.get("enabled")),
            "include_hnl": bool(al.get("include_hnl")),
            "board_interval_min": int(al.get("board_interval_min") or 120),
            "daily_limit": int(al.get("daily_limit") or 30),
            "monthly_limit": int(al.get("monthly_limit") or 900),
            "fallback_daily_limit": int(al["fallback_daily_limit"]) if al.get("fallback_daily_limit") is not None else 6,
            "has_api_key": bool(al.get("api_key")),
        },
    }


def _airport_aliases(code: str) -> set[str]:
    up = str(code or "").strip().upper()
    if not up:
        return set()
    if up in AIRPORT_CODE_ALIASES:
        return AIRPORT_CODE_ALIASES[up]
    return {up, f"K{up}", f"P{up}"}


def _is_route_plausible(ac: dict[str, Any], route: dict[str, Any]) -> bool:
    """Reject stale/reassigned ADSBDB routes that contradict live aircraft position/altitude."""
    orig = route.get("origin") or {}
    dest = route.get("destination") or {}
    olat, olon = safe_float(orig.get("lat")), safe_float(orig.get("lon"))
    dlat, dlon = safe_float(dest.get("lat")), safe_float(dest.get("lon"))
    alat, alon = safe_float(ac.get("lat")), safe_float(ac.get("lon"))
    if None in (olat, olon, dlat, dlon, alat, alon):
        return True
    d_orig = haversine_nm(alat, alon, olat, olon)
    d_dest = haversine_nm(alat, alon, dlat, dlon)
    # Near either endpoint (incl. OAK/SJC/inter-island) -> plausible.
    if min(d_orig, d_dest) <= 25.0:
        return True
    # On ground or low terminal flight far from both claimed airports -> stale flight number.
    alt = ac.get("alt_ft")
    dist_home = safe_float(ac.get("dist_nm"))
    if ac.get("on_ground") or (alt is not None and alt <= 4000 and dist_home is not None and dist_home <= 8.0):
        return False
    # Huge great-circle detour -> reassigned flight number (e.g. ORD->SDF seen over SFO).
    d_route = haversine_nm(olat, olon, dlat, dlon)
    if (d_orig + d_dest - d_route) > max(180.0, 0.25 * d_route):
        return False
    return True


def _classify_airport_role(ac: dict[str, Any], airport_code: str) -> tuple[str, str]:
    """Return (role, phase) relative to airport_code.
    role: 'arrival' | 'departure' | 'surface' | 'other'
    phase: 'GATE' | 'TAXI' | 'T/O' | 'DEP' | 'APP' | 'LND' | 'LVL'
    """
    aliases = _airport_aliases(airport_code)
    on_ground = bool(ac.get("on_ground"))
    gs = safe_float(ac.get("gs_kt")) or 0.0
    alt = ac.get("alt_ft")
    vrate = ac.get("vrate_fpm") or 0
    dist_nm = safe_float(ac.get("dist_nm"))
    ac_class = ac.get("ac_class")

    route = ac.get("route")
    is_orig = False
    is_dest = False
    has_route = False
    if isinstance(route, dict):
        orig = route.get("origin") or {}
        dest = route.get("destination") or {}
        o_codes = {str(orig.get("iata") or "").upper(), str(orig.get("icao") or "").upper()} - {""}
        d_codes = {str(dest.get("iata") or "").upper(), str(dest.get("icao") or "").upper()} - {""}
        has_route = bool(o_codes or d_codes)
        if aliases:
            is_orig = bool(o_codes & aliases)
            is_dest = bool(d_codes & aliases)

    if on_ground:
        if gs >= 45:
            phase = "LND" if (is_dest and not is_orig) else "T/O"
        elif gs >= 3:
            phase = "TAXI"
        else:
            phase = "GATE"
    elif is_orig and not is_dest:
        phase = "DEP"
    elif is_dest and not is_orig:
        phase = "APP"
    elif vrate > 250:
        phase = "DEP"
    elif vrate < -250:
        phase = "APP"
    else:
        phase = "LVL"

    if is_orig and not is_dest:
        return ("departure", phase)
    if is_dest and not is_orig:
        return ("arrival", phase)
    if not has_route and dist_nm is not None and ac_class not in {"ga", "heli"}:
        if dist_nm <= 2.3 and (on_ground or alt is None or alt <= 2000):
            return ("surface", phase)
        # Keep low final-approach / initial-climb airliners when route data is missing or discarded as stale
        # (<= 6.5 NM stays inside SFO/HNL terminal airspace without grabbing OAK at 9.1 NM).
        if not on_ground and dist_nm <= 6.5 and alt is not None and alt <= 5000:
            if vrate < -250:
                return ("arrival", "APP")
            if vrate > 250:
                return ("departure", "DEP")
    return ("other", phase)


def _is_airport_traffic(ac: dict[str, Any], airport_code: str) -> bool:
    role, _ = _classify_airport_role(ac, airport_code)
    return role in {"arrival", "departure", "surface"}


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

    def get_tile(self, z: int, x: int, y: int, layer: str = "dark") -> tuple[bytes, str] | None:
        layer_key = "sat" if layer == "sat" else "dark"
        max_z = 18 if layer_key == "sat" else 14
        if not (0 <= z <= max_z):
            return None
        max_xy = (1 << z) - 1
        if not (0 <= x <= max_xy and 0 <= y <= max_xy):
            return None
        base_dir = self.tiles_dir / "sat" if layer_key == "sat" else self.tiles_dir
        tile_path = base_dir / str(z) / str(x) / f"{y}.tile"
        lock = self._tile_lock(f"{layer_key}/{z}/{x}/{y}")
        with lock:
            if tile_path.exists():
                age = time.time() - tile_path.stat().st_mtime
                if age < self.TTL_SEC:
                    data = tile_path.read_bytes()
                    ctype = self._detect_mime(data)
                    if ctype:
                        return (data, ctype)
            url = TILE_UPSTREAM_URLS[layer_key].format(z=z, x=x, y=y)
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
    """Manages configuration, dual-station ADS-B polling (SFO + HNL), trails, and route enrichment."""

    MAX_TRAIL_POINTS = 28
    TRAIL_EXPIRE_SEC = 180
    STATION_IDS = ("sfo", "hnl")

    def __init__(self, data_dir: pathlib.Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.route_cache = RouteCache(self.data_dir / "cache.db")
        self.tile_cache = TileCache(self.data_dir / "tiles")

        self._lock = threading.Lock()
        self._config = self._load_config()
        self._active_station = "sfo"
        self._stations: dict[str, dict[str, Any]] = {sid: self._new_station_state() for sid in self.STATION_IDS}
        self._route_queue: queue.Queue[str] = queue.Queue(maxsize=384)
        self._queued_callsigns: set[str] = set()
        self._in_flight_lock = threading.Lock()

        self._poll_event = threading.Event()
        self._stop_event = threading.Event()
        self._backoff_sec = 0.0

        self._poller_thread = threading.Thread(target=self._poll_loop, daemon=True, name="adsb-poller")
        self._enrich_thread = threading.Thread(target=self._enrich_loop, daemon=True, name="route-enricher")
        self.weather = WeatherCollector(self.get_config, self._stop_event)
        self.space = SpaceCollector(self.get_config, self._stop_event)
        self.network = NetworkCollector(self.get_config, self._stop_event)
        self.nest = NestManager(self.data_dir, self.get_config, self._stop_event)
        self.atc = AtcManager(self.get_config)
        self.airlabs = AirLabsManager(self.data_dir / "cache.db", self.get_config, PRESET_AIRPORTS)

    @staticmethod
    def _new_station_state() -> dict[str, Any]:
        return {
            "aircraft": {},
            "trails": {},
            "last_seen": {},
            "last_poll_ok": None,
            "last_poll_attempt": None,
            "last_error": None,
            "feed_status": "starting",
            "poll_count": 0,
            "no_pos_count": 0,
        }

    @staticmethod
    def _normalize_station_id(station: str | None) -> str:
        sid = str(station or "sfo").strip().lower()
        return sid if sid in ("sfo", "hnl") else "sfo"

    def _station_params(self, cfg: dict[str, Any], station_id: str, view: str = "arr") -> dict[str, Any]:
        is_dep = view == "dep"
        if station_id == "hnl":
            if is_dep:
                h = cfg.get("hnl_dep_radar") or DEFAULT_CONFIG["hnl_dep_radar"]
                return {
                    "id": "hnl",
                    "view": "dep",
                    "map_layer": "sat",
                    "station_name": h.get("station_name") or "HNL DEPARTURES",
                    "airport_code": h.get("airport_code") or "HNL",
                    "lat": float(h.get("lat", 21.3178)),
                    "lon": float(h.get("lon", -157.9235)),
                    "radius_nm": float(h.get("radius_nm", 2.4)),
                    "filter_mode": h.get("filter_mode") or "departures",
                }
            h = cfg.get("hnl_radar") or DEFAULT_CONFIG["hnl_radar"]
            return {
                "id": "hnl",
                "view": "arr",
                "map_layer": "dark",
                "station_name": h.get("station_name") or "HNL ARRIVALS",
                "airport_code": h.get("airport_code") or "HNL",
                "lat": float(h.get("lat", 21.3187)),
                "lon": float(h.get("lon", -157.9225)),
                "radius_nm": float(h.get("radius_nm", 35)),
                "filter_mode": h.get("filter_mode") or "arrivals",
            }
        if is_dep:
            s = cfg.get("sfo_dep_radar") or DEFAULT_CONFIG["sfo_dep_radar"]
            return {
                "id": "sfo",
                "view": "dep",
                "map_layer": "sat",
                "station_name": s.get("station_name") or "SFO DEPARTURES",
                "airport_code": s.get("airport_code") or "SFO",
                "lat": float(s.get("lat", 37.6190)),
                "lon": float(s.get("lon", -122.3750)),
                "radius_nm": float(s.get("radius_nm", 2.2)),
                "filter_mode": s.get("filter_mode") or "departures",
            }
        return {
            "id": "sfo",
            "view": "arr",
            "map_layer": "dark",
            "station_name": cfg.get("station_name") or "SFO ARRIVALS",
            "airport_code": cfg.get("airport_code") or "SFO",
            "lat": float(cfg["lat"]),
            "lon": float(cfg["lon"]),
            "radius_nm": float(cfg["radius_nm"]),
            "filter_mode": cfg.get("filter_mode") or "arrivals",
        }

    def start(self) -> None:
        self._poller_thread.start()
        self._enrich_thread.start()
        self.weather.start()
        self.space.start()
        self.network.start()
        self.nest.start()
        self.airlabs.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._poll_event.set()
        self.airlabs.stop()

    def _load_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return normalize_config(loaded)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                print(f"[warn] Ignoring invalid config.json: {exc}", file=sys.stderr)
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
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
            old_hnl_r = int((self._config.get("hnl_radar") or {}).get("radius_nm", 35))
            old_wl = dict(self._config.get("weather_location") or {})
            updated = normalize_config(patch, base=self._config)
            self._config = updated
            self._save_config(updated)
            moved_center = abs(updated["lat"] - old_lat) > 0.01 or abs(updated["lon"] - old_lon) > 0.01
            wx_changed = moved_center or (updated.get("weather_location") != old_wl)
            if moved_center:
                self._stations["sfo"]["trails"].clear()
            new_hnl_r = int((updated.get("hnl_radar") or {}).get("radius_nm", 35))
            if moved_center or updated["radius_nm"] > old_r or new_hnl_r > old_hnl_r:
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

    def _poll_station(self, station_id: str) -> None:
        cfg = self.get_config()
        sp = self._station_params(cfg, station_id)
        lat0, lon0, radius_nm = sp["lat"], sp["lon"], sp["radius_nm"]
        # Always poll at least 45 NM so ATC matching/prompting sees outer approach traffic
        # even when the display is zoomed tightly into the runways.
        query_dist = min(250, max(45, int(math.ceil(radius_nm * 1.15))))
        now = time.time()
        with self._lock:
            st = self._stations[station_id]
            st["last_poll_attempt"] = now

        try:
            raw_list = self._fetch_adsb(lat0, lon0, query_dist)
        except urllib.error.HTTPError as exc:
            with self._lock:
                st = self._stations[station_id]
                st["last_error"] = f"HTTP {exc.code} from adsb.fi"
                st["feed_status"] = "stale" if st["last_poll_ok"] else "error"
            self._backoff_sec = 22.0 if exc.code == 429 else min(30.0, max(5.0, self._backoff_sec * 1.5))
            return
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            with self._lock:
                st = self._stations[station_id]
                st["last_error"] = str(exc)[:120]
                st["feed_status"] = "stale" if st["last_poll_ok"] else "error"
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

            if callsign and CALLSIGN_ROUTE_RE.match(callsign):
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
                "alt_geom_ft": alt_geom_ft,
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

        with self._lock:
            st = self._stations[station_id]
            trails = st["trails"]
            last_seen = st["last_seen"]
            for hx, ac in updated_aircraft.items():
                dq = trails.setdefault(hx, collections.deque(maxlen=self.MAX_TRAIL_POINTS))
                alt_val = ac["alt_ft"] if ac["alt_ft"] is not None else -1
                if not dq or haversine_nm(dq[-1][0], dq[-1][1], ac["lat"], ac["lon"]) > 0.04:
                    dq.append([ac["lat"], ac["lon"], alt_val, round(now, 1)])
                last_seen[hx] = now

            expired = [hx for hx, ts in last_seen.items() if now - ts > self.TRAIL_EXPIRE_SEC]
            for hx in expired:
                last_seen.pop(hx, None)
                trails.pop(hx, None)

            st["aircraft"] = updated_aircraft
            st["no_pos_count"] = no_pos
            st["last_poll_ok"] = now
            st["last_error"] = None
            st["feed_status"] = "live"
            st["poll_count"] += 1

        # Enqueue top 40 closest callsigns for fast route resolution (essential for SFO-only mode).
        closest_for_enrich.sort(key=lambda item: item[0])
        for _, cs in closest_for_enrich[:40]:
            self._queue_route_lookup(cs)

    def _poll_loop(self) -> None:
        last_request_ts = 0.0
        while not self._stop_event.is_set():
            cfg = self.get_config()
            active_iv = max(6.0, float(cfg.get("poll_interval_sec") or 8))
            bg_iv = max(32.0, active_iv * 4.0)
            now = time.time()
            with self._lock:
                active = self._active_station
                candidates = []
                for sid in self.STATION_IDS:
                    last_att = self._stations[sid]["last_poll_attempt"] or 0.0
                    iv = active_iv if sid == active else bg_iv
                    due_at = last_att + iv
                    candidates.append((due_at, 0 if sid == active else 1, sid))
            candidates.sort()
            due_at, _, target_sid = candidates[0]

            wait_due = max(0.0, due_at - now) + self._backoff_sec
            if wait_due > 0.05:
                self._poll_event.wait(timeout=wait_due)
                self._poll_event.clear()
                if self._stop_event.is_set():
                    break

            # Strictly respect adsb.fi public rate limit (>= 4.0s between any two station requests).
            since = time.monotonic() - last_request_ts
            if last_request_ts > 0 and since < 4.0:
                self._stop_event.wait(timeout=4.0 - since)
                if self._stop_event.is_set():
                    break
            last_request_ts = time.monotonic()
            self._poll_station(target_sid)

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

    def get_state(self, station: str | None = None, view: str | None = None) -> dict[str, Any]:
        sid = self._normalize_station_id(station)
        view_id = "dep" if str(view or "arr").strip().lower() == "dep" else "arr"
        now = time.time()
        with self._lock:
            if sid != self._active_station:
                self._active_station = sid
                if (self._stations[sid]["last_poll_attempt"] or 0.0) < now - 8.0:
                    self._poll_event.set()
            cfg = dict(self._config)
            st = self._stations[sid]
            aircraft_copy = [dict(ac) for ac in st["aircraft"].values()]
            trails_copy = {hx: list(dq) for hx, dq in st["trails"].items()}
            last_ok = st["last_poll_ok"]
            last_err = st["last_error"]
            status = st["feed_status"]
            no_pos = st["no_pos_count"]
            poll_count = st["poll_count"]

        sp = self._station_params(cfg, sid, view_id)
        display_limit_nm = max(sp["radius_nm"] * 1.25, 4.0)
        aircraft_copy = [ac for ac in aircraft_copy if float(ac.get("dist_nm") or 0.0) <= display_limit_nm]
        ap_code = sp["airport_code"]
        if last_ok and now - last_ok > max(30.0, cfg["poll_interval_sec"] * 4.5):
            status = "stale"

        for ac in aircraft_copy:
            cs = ac["callsign"]
            if cs and CALLSIGN_ROUTE_RE.match(cs):
                al_hit, al_route = self.airlabs.get_cached_route(cs)
                if al_hit and al_route and _is_route_plausible(ac, al_route):
                    ac["route"] = al_route
                    ac["route_source"] = "airlabs"
                else:
                    _, route = self.route_cache.get(cs)
                    if route:
                        if _is_route_plausible(ac, route):
                            ac["route"] = route
                            ac["route_source"] = "adsbdb"
                        else:
                            ac["route_stale"] = True
                            if ac.get("is_commercial") and not ac.get("on_ground") and ac.get("dist_nm", 99) <= 12.0:
                                self.airlabs.enqueue_fallback(cs)
            role, phase = _classify_airport_role(ac, ap_code)
            ac["flight_role"] = role
            ac["flight_phase"] = phase
            ac["is_home_airport_traffic"] = role in {"arrival", "departure", "surface"}
            ac["trail"] = trails_copy.get(ac["hex"], [])

        if view_id == "dep":
            phase_rank = {"T/O": 0, "LND": 1, "DEP": 2, "APP": 3, "TAXI": 4, "LVL": 5, "GATE": 6}
            aircraft_copy.sort(key=lambda item: (phase_rank.get(item["flight_phase"], 7), item["dist_nm"]))
        else:
            aircraft_copy.sort(key=lambda item: (item["on_ground"], item["dist_nm"]))

        fmode = sp["filter_mode"]
        if fmode == "arrivals":
            stat_pool = [ac for ac in aircraft_copy if ac["flight_role"] == "arrival" and not ac["on_ground"]]
        elif fmode == "departures":
            stat_pool = [ac for ac in aircraft_copy if ac["flight_role"] in {"departure", "surface"}]
        elif fmode == "airport":
            stat_pool = [ac for ac in aircraft_copy if ac["is_home_airport_traffic"]]
        else:
            stat_pool = aircraft_copy
        airborne = [ac for ac in stat_pool if not ac["on_ground"]]
        in_range = [ac for ac in stat_pool if ac["dist_nm"] <= sp["radius_nm"]]
        moving = [ac for ac in stat_pool if ac["flight_phase"] in {"TAXI", "T/O", "LND", "DEP", "APP"}]
        max_alt_ac = max((ac for ac in airborne if ac["alt_ft"] is not None), key=lambda a: a["alt_ft"], default=None)
        fastest_ac = max((ac for ac in airborne if ac["gs_kt"] is not None), key=lambda a: a["gs_kt"], default=None)
        emergencies = [ac for ac in stat_pool if ac["is_emergency"]]

        airports = []
        for ap in PRESET_AIRPORTS:
            d = haversine_nm(sp["lat"], sp["lon"], ap["lat"], ap["lon"])
            if d <= sp["radius_nm"] * 1.4:
                airports.append(dict(ap, dist_nm=round(d, 1)))

        wp_limit_nm = max(20.0, sp["radius_nm"] * 2.4) if view_id == "dep" else max(45.0, sp["radius_nm"] * 2.2)
        waypoints = []
        for wp in PRESET_WAYPOINTS:
            d = haversine_nm(sp["lat"], sp["lon"], wp["lat"], wp["lon"])
            if d <= wp_limit_nm:
                waypoints.append(dict(wp, dist_nm=round(d, 1)))

        wx_state = self.weather.get_state()
        rain_frames = ((wx_state.get("rain") or {}).get("frames")) or []

        return {
            "server_time": now,
            "server_iso": dt.datetime.now(dt.timezone.utc).isoformat(),
            "asset_version": self._asset_version(),
            "hostname": socket.gethostname(),
            "station_id": sid,
            "view": view_id,
            "station": sp,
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
                "total": len(stat_pool),
                "all_total": len(aircraft_copy),
                "in_range": len(in_range),
                "airborne": len(airborne),
                "moving": len(moving),
                "on_ground": len(stat_pool) - len(airborne),
                "emergencies": len(emergencies),
                "max_alt_ft": max_alt_ac["alt_ft"] if max_alt_ac else None,
                "max_alt_callsign": (max_alt_ac["callsign"] or max_alt_ac["reg"] or max_alt_ac["hex"].upper()) if max_alt_ac else None,
                "max_gs_kt": fastest_ac["gs_kt"] if fastest_ac else None,
                "max_gs_callsign": (fastest_ac["callsign"] or fastest_ac["reg"] or fastest_ac["hex"].upper()) if fastest_ac else None,
            },
            "airports": airports,
            "waypoints": waypoints,
            "runways": AIRPORT_RUNWAYS.get(ap_code, []),
            "taxiways": AIRPORT_TAXIWAYS.get(ap_code, {"segments": [], "labels": []}),
            "rain_frames": rain_frames,
            "aircraft": aircraft_copy,
        }

    def _asset_version(self) -> str:
        static_dir = pathlib.Path(__file__).resolve().parent / "static"
        parts = []
        for name in ("index.html", "app.js", "styles.css", "panels.js"):
            p = static_dir / name
            try:
                st = p.stat()
                parts.append(f"{int(st.st_mtime)}-{st.st_size}")
            except OSError:
                continue
        return ":".join(parts)

    def get_atc_aircraft(self, station: str | None = None, view: str = "arr") -> list[dict[str, Any]]:
        """Return all tracked aircraft within 45 NM for ATC prompt/matching (independent of display zoom)."""
        sid = self._normalize_station_id(station)
        with self._lock:
            st = self._stations[sid]
            ac_list = [dict(ac) for ac in st["aircraft"].values() if float(ac.get("dist_nm") or 0.0) <= 45.0]
        if view == "dep":
            ac_list.sort(key=lambda a: (float(a.get("dist_nm") or 99.0),))
        else:
            ac_list.sort(key=lambda a: (bool(a.get("on_ground")), float(a.get("dist_nm") or 99.0)))
        return ac_list

    def get_aircraft(self, hx: str, station: str | None = None) -> dict[str, Any] | None:
        hx = hx.strip().lower()
        if not HEX_RE.match(hx):
            return None
        sids = (self._normalize_station_id(station),) if station else self.STATION_IDS
        out = None
        with self._lock:
            for sid in sids:
                ac = self._stations[sid]["aircraft"].get(hx)
                if ac:
                    out = dict(ac)
                    out["trail"] = list(self._stations[sid]["trails"].get(hx, []))
                    break
        if not out:
            return None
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
                "status": self._stations["sfo"]["feed_status"],
                "aircraft_count": len(self._stations["sfo"]["aircraft"]),
                "hnl_aircraft_count": len(self._stations["hnl"]["aircraft"]),
                "last_poll_ok": self._stations["sfo"]["last_poll_ok"],
                "hnl_last_poll_ok": self._stations["hnl"]["last_poll_ok"],
            }


def _is_lan_client(ip_str: str) -> bool:
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip_str)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def make_handler(engine: RadarEngine):
    static_root = STATIC_DIR.resolve()

    class RadarHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep logs concise on Raspberry Pi journald.
            if args and str(args[0]).startswith(("GET /api/state", "GET /api/tile", "GET /api/rain", "GET /api/health", "GET /api/weather", "GET /api/space", "GET /api/network", "GET /api/nest/status", "GET /api/ring/status", "GET /api/atc/status", "GET /api/atc/history", "GET /api/atc/prompt", "GET /api/atc/tap-target", "GET /api/airlabs/status")):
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
                qs = urllib.parse.parse_qs(parsed.query)
                station = (qs.get("station") or ["sfo"])[0]
                view = (qs.get("view") or ["arr"])[0]
                self._send_json(200, engine.get_state(station, view))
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
            if path == "/api/airlabs/status":
                self._send_json(200, engine.airlabs.get_status())
                return
            if path == "/api/atc/status":
                qs = urllib.parse.parse_qs(parsed.query)
                view_id = (qs.get("view") or ["radar"])[0]
                if view_id not in {"radar", "sfo_dep", "hnl", "hnl_dep"}:
                    view_id = "radar"
                if self.client_address[0] in {"127.0.0.1", "::1"}:
                    engine.atc.note_kiosk_view(view_id)
                self._send_json(200, engine.atc.get_status(view_id))
                return
            if path == "/api/atc/history":
                qs = urllib.parse.parse_qs(parsed.query)
                cs = (qs.get("callsign") or [""])[0]
                self._send_json(200, engine.atc.get_callsign_history(cs))
                return
            if path == "/api/atc/tap-target":
                if not _is_lan_client(self.client_address[0]):
                    self._send_json(403, {"error": "LAN only"})
                    return
                self._send_json(200, engine.atc.get_tap_target())
                return
            if path == "/api/atc/config":
                if not _is_lan_client(self.client_address[0]):
                    self._send_json(403, {"error": "LAN only"})
                    return
                atc_cfg = (engine.get_config().get("atc") or {})
                self._send_json(200, {"enabled": bool(atc_cfg.get("enabled", True)), "streams": atc_cfg.get("streams") or {}})
                return
            if path == "/api/atc/prompt":
                qs = urllib.parse.parse_qs(parsed.query)
                station = "hnl" if (qs.get("station") or ["sfo"])[0] == "hnl" else "sfo"
                view = str((qs.get("view") or [""])[0]).strip()
                vmode = "dep" if view in {"sfo_dep", "hnl_dep", "dep"} else "arr"
                ac_list = engine.get_atc_aircraft(station, view=vmode)
                self._send_json(200, {"station": station, "prompt": build_whisper_prompt(station, ac_list, view=vmode)})
                return
            if path == "/api/atc/stt-health":
                stt_url = str(((engine.get_config().get("atc") or {}).get("stt_url")) or "").strip().rstrip("/")
                if not stt_url:
                    self._send_json(200, {"configured": False, "ok": False})
                    return
                try:
                    with urllib.request.urlopen(f"{stt_url}/health", timeout=2.5) as r:
                        self._send_bytes(200, r.read(), "application/json; charset=utf-8")
                except Exception as exc:
                    self._send_json(200, {"configured": True, "ok": False, "error": str(exc)[:100]})
                return
            if path.startswith("/api/atc/stream/"):
                view_id = path[len("/api/atc/stream/"):].strip("/")
                if view_id not in {"radar", "sfo_dep", "hnl", "hnl_dep"}:
                    self._send_bytes(404, b"", "text/plain")
                    return
                streams = ((engine.get_config().get("atc") or {}).get("streams")) or {}
                url = str((streams.get(view_id) or {}).get("url") or "").strip()
                if not url or not is_safe_stream_url(url):
                    self._send_bytes(404, b"No ATC stream configured", "text/plain")
                    return
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Icy-MetaData": "0"})
                    upstream = urllib.request.urlopen(req, timeout=10.0)
                except Exception:
                    self._send_bytes(502, b"ATC stream unavailable", "text/plain")
                    return
                try:
                    ctype = upstream.headers.get("Content-Type") or "audio/mpeg"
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
                qs = urllib.parse.parse_qs(parsed.query)
                station = (qs.get("station") or [None])[0]
                ac = engine.get_aircraft(hx, station)
                if ac is None:
                    self._send_json(404, {"error": "Aircraft not found"})
                else:
                    self._send_json(200, ac)
                return
            if path.startswith("/api/tile/"):
                parts = path[len("/api/tile/"):].split("/")
                layer = "dark"
                if len(parts) == 4 and parts[0] in {"dark", "sat"}:
                    layer = parts[0]
                    parts = parts[1:]
                if len(parts) == 3 and parts[2].endswith(".png"):
                    try:
                        z = int(parts[0])
                        x = int(parts[1])
                        y = int(parts[2][:-4])
                    except ValueError:
                        self._send_bytes(400, b"", "text/plain")
                        return
                    tile = engine.tile_cache.get_tile(z, x, y, layer=layer)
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
            if parsed.path == "/api/airlabs/sync":
                if not _is_lan_client(self.client_address[0]):
                    self._send_json(403, {"error": "LAN only"})
                    return
                code = str(raw.get("icao") or "KSFO").strip().upper()
                if code not in {"KSFO", "PHNL"}:
                    self._send_json(400, {"error": "Only KSFO or PHNL supported."})
                    return
                res = engine.airlabs.sync_airport_board(code, force=True)
                self._send_json(200 if res.get("ok") else 400, res)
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
            if parsed.path == "/api/atc/caption":
                if not _is_lan_client(self.client_address[0]):
                    self._send_json(403, {"error": "LAN only"})
                    return
                try:
                    view_id = str(raw.get("view") or "radar").strip()
                    if view_id not in {"radar", "sfo_dep", "hnl", "hnl_dep"}:
                        raise ValueError("Invalid view id.")
                    station_id = "hnl" if view_id in {"hnl", "hnl_dep"} else "sfo"
                    view_mode = "dep" if view_id in {"sfo_dep", "hnl_dep"} else "arr"
                    atc_ac = engine.get_atc_aircraft(station_id, view=view_mode)
                    entry = engine.atc.ingest_caption(
                        view_id,
                        str(raw.get("text") or ""),
                        atc_ac,
                        label=str(raw.get("label") or ""),
                        ts=safe_float(raw.get("ts")),
                    )
                    self._send_json(200, {"ok": True, "caption": entry})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                return
            if parsed.path == "/api/atc/test":
                view_id = str(raw.get("view") or "radar").strip()
                if view_id not in {"radar", "sfo_dep", "hnl", "hnl_dep"}:
                    view_id = "radar"
                station_id = "hnl" if view_id in {"hnl", "hnl_dep"} else "sfo"
                view_mode = "dep" if view_id in {"sfo_dep", "hnl_dep"} else "arr"
                st_data = engine.get_state(station_id, view_mode)
                entry = engine.atc.trigger_test_caption(view_id, station_id, st_data.get("aircraft") or [])
                self._send_json(200, {"ok": True, "caption": entry})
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
