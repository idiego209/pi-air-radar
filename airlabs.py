"""AirLabs Tier-2 live flight route client with SQLite caching and strict quota guards.

Designed to stay safely inside the AirLabs free tier (~1,000 requests/month):
- Batch-polls airport schedules (KSFO arr + dep, optionally PHNL) on a configurable interval.
- Falls back to per-flight lookups ONLY for active commercial aircraft flagged as route_stale
  by `_is_route_plausible()`, capped by a daily reserve.
- Resolves airport coordinates via PRESET_AIRPORTS + free ADSBDB /v0/airport/{code} cached forever.
- Never exposes or logs the API key.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import queue
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

AIRLABS_BASE = "https://airlabs.co/api/v9"
ADSBDB_AIRPORT_URL = "https://api.adsbdb.com/v0/airport/{code}"
USER_AGENT = "PiAirRadar/1.0 (+local-raspberry-pi-display)"
SCHEDULE_FIELDS = "flight_icao,flight_iata,airline_icao,dep_iata,dep_icao,arr_iata,arr_icao,status"

AIRLINE_NAMES: dict[str, str] = {
    "UAL": "United Airlines",
    "SWA": "Southwest Airlines",
    "DAL": "Delta Air Lines",
    "AAL": "American Airlines",
    "ASA": "Alaska Airlines",
    "SKW": "SkyWest Airlines",
    "HAL": "Hawaiian Airlines",
    "JBU": "JetBlue Airways",
    "FFT": "Frontier Airlines",
    "NKS": "Spirit Airlines",
    "SCX": "Sun Country Airlines",
    "QXE": "Horizon Air",
    "ENY": "Envoy Air",
    "RPA": "Republic Airways",
    "VXP": "Avelo Airlines",
    "MXY": "Breeze Airways",
    "FDX": "FedEx Express",
    "UPS": "UPS Airlines",
    "GTI": "Atlas Air",
    "ABX": "ABX Air",
    "EJA": "NetJets",
    "LXJ": "Flexjet",
    "AFR": "Air France",
    "DLH": "Lufthansa",
    "BAW": "British Airways",
    "VIR": "Virgin Atlantic",
    "KLM": "KLM Royal Dutch",
    "ACA": "Air Canada",
    "WJA": "WestJet",
    "AMX": "Aeromexico",
    "VOI": "Volaris",
    "JAL": "Japan Airlines",
    "ANA": "All Nippon Airways",
    "CPA": "Cathay Pacific",
    "SIA": "Singapore Airlines",
    "EVA": "EVA Air",
    "CAL": "China Airlines",
    "KAL": "Korean Air",
    "AAR": "Asiana Airlines",
    "UAE": "Emirates",
    "QFA": "Qantas",
    "ANZ": "Air New Zealand",
    "FJI": "Fiji Airways",
    "OAE": "Omni Air International",
    "ATN": "Air Transport International",
    "PAL": "Philippine Airlines",
    "SJX": "STARLUX Airlines",
    "TZP": "ZIPAIR",
    "CES": "China Eastern",
    "CCA": "Air China",
    "CSN": "China Southern",
    "MUI": "TransAir",
    "KMK": "Kamaka Air",
    "MHO": "Mokulele Airlines",
    "STT": "Air St. Thomas",
    "VOZ": "Virgin Australia",
    "AUA": "Austrian Airlines",
}

AIRPORT_CITIES: dict[str, str] = {
    "SFO": "San Francisco", "OAK": "Oakland", "SJC": "San Jose", "SMF": "Sacramento",
    "HNL": "Honolulu", "OGG": "Maui", "KOA": "Kona", "LIH": "Lihue", "ITO": "Hilo",
    "LAX": "Los Angeles", "SAN": "San Diego", "BUR": "Burbank", "SNA": "Santa Ana", "ONT": "Ontario",
    "SEA": "Seattle", "PDX": "Portland", "LAS": "Las Vegas", "PHX": "Phoenix", "SLC": "Salt Lake City",
    "DEN": "Denver", "DFW": "Dallas", "IAH": "Houston", "AUS": "Austin", "ORD": "Chicago", "MDW": "Chicago",
    "MSP": "Minneapolis", "DTW": "Detroit", "ATL": "Atlanta", "CLT": "Charlotte", "MIA": "Miami",
    "FLL": "Fort Lauderdale", "MCO": "Orlando", "BOS": "Boston", "EWR": "Newark", "JFK": "New York",
    "LGA": "New York", "IAD": "Washington", "DCA": "Washington", "PHL": "Philadelphia", "BWI": "Baltimore",
    "RDU": "Raleigh", "BNA": "Nashville", "MSY": "New Orleans", "CVG": "Cincinnati", "MEM": "Memphis",
    "SDF": "Louisville", "IND": "Indianapolis", "STL": "St. Louis", "MCI": "Kansas City", "ANC": "Anchorage",
    "YVR": "Vancouver", "YYZ": "Toronto", "YUL": "Montreal", "YYC": "Calgary", "MEX": "Mexico City",
    "GDL": "Guadalajara", "SJD": "Los Cabos", "PVR": "Puerto Vallarta", "CUN": "Cancun",
    "HND": "Tokyo", "NRT": "Tokyo", "KIX": "Osaka", "ICN": "Seoul", "TPE": "Taipei", "HKG": "Hong Kong",
    "SIN": "Singapore", "MNL": "Manila", "SYD": "Sydney", "MEL": "Melbourne", "AKL": "Auckland",
    "NAN": "Nadi", "PPG": "Pago Pago", "GUM": "Guam", "PVG": "Shanghai", "PEK": "Beijing", "CAN": "Guangzhou",
    "LHR": "London", "CDG": "Paris", "AMS": "Amsterdam", "FRA": "Frankfurt", "MUC": "Munich",
    "ZRH": "Zurich", "FCO": "Rome", "MAD": "Madrid", "BCN": "Barcelona", "DUB": "Dublin",
    "DXB": "Dubai", "DOH": "Doha", "IST": "Istanbul", "KEF": "Reykjavik", "PTY": "Panama City",
}


def _utc_day() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _utc_month() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")


def _safe_float(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _redact(msg: str, api_key: str) -> str:
    out = str(msg or "")[:180]
    if api_key:
        out = out.replace(api_key, "***")
    return out


class AirLabsManager:
    """Thread-safe AirLabs client backed by the shared cache.db SQLite database."""

    HIT_TTL_SEC = 24 * 3600
    MISS_TTL_SEC = 2 * 3600
    ERROR_BACKOFF_SEC = 15 * 60

    def __init__(
        self,
        db_path: pathlib.Path,
        get_config: Callable[[], dict[str, Any]],
        preset_airports: list[dict[str, Any]],
    ) -> None:
        self._get_config = get_config
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS airlabs_routes (
                callsign TEXT PRIMARY KEY,
                day_utc TEXT NOT NULL,
                payload TEXT NOT NULL,
                found INTEGER NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS airlabs_usage (
                bucket TEXT PRIMARY KEY,
                count INTEGER NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS airport_meta (
                code TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS airlabs_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

        self._preset_map: dict[str, dict[str, Any]] = {}
        for ap in preset_airports:
            entry = {
                "iata": str(ap.get("code") or "").upper(),
                "icao": str(ap.get("icao") or ap.get("code") or "").upper(),
                "city": str(ap.get("city") or ""),
                "name": str(ap.get("name") or ap.get("code") or ""),
                "lat": _safe_float(ap.get("lat")),
                "lon": _safe_float(ap.get("lon")),
            }
            for k in (entry["iata"], entry["icao"]):
                if k:
                    self._preset_map[k] = entry

        self._fallback_queue: queue.Queue[str] = queue.Queue(maxsize=64)
        self._queued: set[str] = set()
        self._last_sync_ts: dict[str, float] = {}
        self._last_sync_count = 0
        self._load_sync_meta()
        self._last_error = ""
        self._backoff_until = 0.0
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="airlabs-worker")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _cfg(self) -> dict[str, Any]:
        return dict(self._get_config().get("airlabs") or {})

    def _load_sync_meta(self) -> None:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM airlabs_meta").fetchall()
        for k, v in rows:
            if k.startswith("sync_ts:"):
                code = k.split(":", 1)[1]
                fv = _safe_float(v)
                if fv:
                    self._last_sync_ts[code] = fv
            elif k == "last_sync_count":
                try:
                    self._last_sync_count = int(v)
                except (TypeError, ValueError):
                    pass

    def _save_sync_meta(self, code: str, ts: float, count: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO airlabs_meta (key, value) VALUES (?, ?)",
                (f"sync_ts:{code}", f"{ts:.2f}"),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO airlabs_meta (key, value) VALUES (?, ?)",
                ("last_sync_count", str(count)),
            )
            self._conn.commit()

    def _usage_get(self, bucket: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT count FROM airlabs_usage WHERE bucket = ?", (bucket,)).fetchone()
        return int(row[0]) if row else 0

    def _usage_inc(self, *buckets: str) -> None:
        with self._lock:
            for b in buckets:
                self._conn.execute(
                    "INSERT INTO airlabs_usage (bucket, count) VALUES (?, 1) "
                    "ON CONFLICT(bucket) DO UPDATE SET count = count + 1",
                    (b,),
                )
            self._conn.commit()

    def _can_spend(self, cfg: dict[str, Any], is_fallback: bool = False) -> bool:
        api_key = str(cfg.get("api_key") or "").strip()
        if not cfg.get("enabled") or not api_key:
            return False
        if time.time() < self._backoff_until:
            return False
        m_limit = max(1, int(cfg.get("monthly_limit") or 900))
        d_limit = max(1, int(cfg.get("daily_limit") or 30))
        f_raw = cfg.get("fallback_daily_limit")
        f_limit = max(0, int(f_raw) if f_raw is not None else 6)
        day = _utc_day()
        mon = _utc_month()
        if self._usage_get(f"m:{mon}") >= m_limit:
            return False
        if self._usage_get(f"d:{day}") >= d_limit:
            return False
        if is_fallback and self._usage_get(f"f:{day}") >= f_limit:
            return False
        return True

    def get_cached_route(self, callsign: str) -> tuple[bool, dict[str, Any] | None]:
        cs = str(callsign or "").strip().upper()
        if not cs:
            return (False, None)
        now = time.time()
        today = _utc_day()
        with self._lock:
            row = self._conn.execute(
                "SELECT day_utc, payload, found, fetched_at FROM airlabs_routes WHERE callsign = ?",
                (cs,),
            ).fetchone()
        if not row:
            return (False, None)
        day_utc, payload, found, fetched_at = row
        ttl = self.HIT_TTL_SEC if found else self.MISS_TTL_SEC
        if now - fetched_at > ttl:
            return (False, None)
        if not found:
            return (True, None)
        try:
            route = json.loads(payload)
            if isinstance(route, dict):
                if not route.get("airline_name"):
                    al_ic = str(route.get("airline_icao") or cs[:3]).upper()
                    route["airline_name"] = AIRLINE_NAMES.get(al_ic, "")
                for key in ("origin", "destination"):
                    ap = route.get(key)
                    if isinstance(ap, dict) and not ap.get("city"):
                        iata_k = str(ap.get("iata") or "").upper()
                        icao_k = str(ap.get("icao") or "").upper()
                        city = AIRPORT_CITIES.get(iata_k) or ""
                        if not city:
                            preset = self._preset_map.get(icao_k) or self._preset_map.get(iata_k)
                            if preset:
                                city = preset.get("city") or str(preset.get("name") or "").replace(" Intl", "").replace(" International", "").strip()
                        if city:
                            ap["city"] = city
            return (True, route)
        except json.JSONDecodeError:
            return (False, None)

    def _put_route(self, callsign: str, route: dict[str, Any] | None) -> None:
        cs = str(callsign or "").strip().upper()
        if not cs:
            return
        now = time.time()
        today = _utc_day()
        found = 1 if route is not None else 0
        payload = json.dumps(route) if route is not None else "{}"
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO airlabs_routes (callsign, day_utc, payload, found, fetched_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (cs, today, payload, found, now),
            )
            self._conn.commit()

    def _resolve_airport(self, iata: str, icao: str) -> dict[str, Any]:
        ia = str(iata or "").strip().upper()
        ic = str(icao or "").strip().upper()
        for key in (ic, ia):
            if key and key in self._preset_map:
                out = dict(self._preset_map[key])
                if not out.get("city"):
                    out["city"] = AIRPORT_CITIES.get(out.get("iata", ""), "") or str(out.get("name") or "").replace(" Intl", "").replace(" International", "").strip()
                return out
        lookup = ic or ia
        if not lookup:
            return {"iata": "", "icao": "", "city": "", "name": "", "lat": None, "lon": None}
        with self._lock:
            row = self._conn.execute("SELECT payload FROM airport_meta WHERE code = ?", (lookup,)).fetchone()
        if row:
            try:
                return json.loads(row[0])
            except json.JSONDecodeError:
                pass
        meta = {"iata": ia or ic, "icao": ic or ia, "city": "", "name": ia or ic, "lat": None, "lon": None}
        try:
            req = urllib.request.Request(
                ADSBDB_AIRPORT_URL.format(code=urllib.parse.quote(lookup)),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ap = (data.get("response") or {}).get("airport") or {}
            if ap:
                meta = {
                    "iata": str(ap.get("iata_code") or ia or ic).upper(),
                    "icao": str(ap.get("icao_code") or ic or ia).upper(),
                    "city": str(ap.get("municipality") or ""),
                    "name": str(ap.get("name") or ia or ic),
                    "lat": _safe_float(ap.get("latitude")),
                    "lon": _safe_float(ap.get("longitude")),
                }
        except Exception:
            pass
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO airport_meta (code, payload, fetched_at) VALUES (?, ?, ?)",
                (lookup, json.dumps(meta), time.time()),
            )
            self._conn.commit()
        return meta

    def _call_api(self, endpoint: str, params: dict[str, str], is_fallback: bool = False) -> dict[str, Any] | None:
        cfg = self._cfg()
        api_key = str(cfg.get("api_key") or "").strip()
        if not self._can_spend(cfg, is_fallback=is_fallback):
            return None
        q = dict(params, api_key=api_key)
        url = f"{AIRLABS_BASE}/{endpoint}?{urllib.parse.urlencode(q)}"
        day = _utc_day()
        mon = _utc_month()
        buckets = [f"m:{mon}", f"d:{day}"] + ([f"f:{day}"] if is_fallback else [])
        self._usage_inc(*buckets)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            self._last_error = _redact(f"AirLabs {endpoint} error: {exc}", api_key)
            self._backoff_until = time.time() + self.ERROR_BACKOFF_SEC
            return None
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            emsg = err.get("message") if isinstance(err, dict) else str(err)
            self._last_error = _redact(f"AirLabs: {emsg}", api_key)
            self._backoff_until = time.time() + self.ERROR_BACKOFF_SEC
            return None
        self._last_error = ""
        return data if isinstance(data, dict) else None

    def _build_route(self, item: dict[str, Any]) -> dict[str, Any] | None:
        dep_iata = str(item.get("dep_iata") or "").upper()
        dep_icao = str(item.get("dep_icao") or "").upper()
        arr_iata = str(item.get("arr_iata") or "").upper()
        arr_icao = str(item.get("arr_icao") or "").upper()
        if not (dep_iata or dep_icao) or not (arr_iata or arr_icao):
            return None
        origin = self._resolve_airport(dep_iata, dep_icao)
        dest = self._resolve_airport(arr_iata, arr_icao)
        airline_icao = str(item.get("airline_icao") or str(item.get("flight_icao") or "")[:3]).upper()
        airline_name = str(item.get("airline_name") or "").strip() or AIRLINE_NAMES.get(airline_icao, "")
        return {
            "callsign_iata": str(item.get("flight_iata") or "").upper(),
            "airline_name": airline_name,
            "airline_icao": airline_icao,
            "origin": origin,
            "destination": dest,
            "source": "airlabs",
        }

    def sync_airport_board(self, icao: str, force: bool = False) -> dict[str, Any]:
        cfg = self._cfg()
        if not cfg.get("enabled") or not str(cfg.get("api_key") or "").strip():
            return {"ok": False, "error": "AirLabs API key not configured or disabled."}
        code = str(icao or "KSFO").strip().upper()
        if not force and not self._can_spend(cfg, is_fallback=False):
            return {"ok": False, "error": "Quota cap reached or backoff active."}
        if force and self._usage_get(f"m:{_utc_month()}") >= int(cfg.get("monthly_limit") or 900):
            return {"ok": False, "error": "Monthly quota limit reached."}
        stored = 0
        calls = 0
        for param_key in ("arr_icao", "dep_icao"):
            if not self._can_spend(cfg, is_fallback=False):
                break
            data = self._call_api(
                "schedules",
                {param_key: code, "_fields": SCHEDULE_FIELDS},
                is_fallback=False,
            )
            calls += 1
            if not data:
                break
            items = data.get("response") or []
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                cs = str(item.get("flight_icao") or "").strip().upper()
                if not cs:
                    continue
                route = self._build_route(item)
                if route:
                    self._put_route(cs, route)
                    stored += 1
        now_ts = time.time()
        if calls > 0:
            self._last_sync_ts[code] = now_ts
            self._last_sync_count = stored
            self._save_sync_meta(code, now_ts, stored)
        return {"ok": calls > 0 and not self._last_error, "icao": code, "calls": calls, "stored": stored, "status": self.get_status()}

    def enqueue_fallback(self, callsign: str) -> None:
        cs = str(callsign or "").strip().upper()
        if not cs:
            return
        cached, _ = self.get_cached_route(cs)
        if cached:
            return
        cfg = self._cfg()
        if not self._can_spend(cfg, is_fallback=True):
            return
        with self._lock:
            if cs in self._queued:
                return
            try:
                self._fallback_queue.put_nowait(cs)
                self._queued.add(cs)
            except queue.Full:
                pass
        self._wake_event.set()

    def _lookup_single_flight(self, callsign: str) -> None:
        data = self._call_api("flight", {"flight_icao": callsign}, is_fallback=True)
        if not data:
            return
        resp = data.get("response")
        if isinstance(resp, dict) and (resp.get("dep_iata") or resp.get("dep_icao")):
            route = self._build_route(resp)
            self._put_route(callsign, route)
        else:
            self._put_route(callsign, None)

    def get_status(self) -> dict[str, Any]:
        cfg = self._cfg()
        day = _utc_day()
        mon = _utc_month()
        now = time.time()
        with self._lock:
            cached = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM airlabs_routes WHERE found = 1 AND fetched_at >= ?",
                    (now - self.HIT_TTL_SEC,),
                ).fetchone()[0]
            )
        return {
            "enabled": bool(cfg.get("enabled")),
            "configured": bool(str(cfg.get("api_key") or "").strip()),
            "include_hnl": bool(cfg.get("include_hnl")),
            "board_interval_min": int(cfg.get("board_interval_min") or 120),
            "month_used": self._usage_get(f"m:{mon}"),
            "month_limit": int(cfg.get("monthly_limit") or 900),
            "day_used": self._usage_get(f"d:{day}"),
            "day_limit": int(cfg.get("daily_limit") or 30),
            "fallback_used": self._usage_get(f"f:{day}"),
            "fallback_limit": int(cfg["fallback_daily_limit"]) if cfg.get("fallback_daily_limit") is not None else 6,
            "cached_today": cached,
            "last_sync_ts": max(self._last_sync_ts.values(), default=None),
            "last_sync_count": self._last_sync_count,
            "last_error": self._last_error,
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self._cfg()
            if cfg.get("enabled") and str(cfg.get("api_key") or "").strip():
                iv_sec = max(1800, int(cfg.get("board_interval_min") or 120) * 60)
                targets = ["KSFO"] + (["PHNL"] if cfg.get("include_hnl") else [])
                now = time.time()
                for code in targets:
                    if self._stop_event.is_set():
                        return
                    if now - self._last_sync_ts.get(code, 0.0) >= iv_sec and self._can_spend(cfg, is_fallback=False):
                        self.sync_airport_board(code, force=False)
                # Process queued stale-route fallbacks within daily reserve.
                while not self._stop_event.is_set():
                    try:
                        cs = self._fallback_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        cached, _ = self.get_cached_route(cs)
                        if not cached and self._can_spend(cfg, is_fallback=True):
                            self._lookup_single_flight(cs)
                    finally:
                        with self._lock:
                            self._queued.discard(cs)
            self._wake_event.wait(timeout=30.0)
            self._wake_event.clear()
