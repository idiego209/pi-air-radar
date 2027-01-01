"""ATC audio relay, live caption buffer, and ADS-B callsign matcher.

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import collections
import ipaddress
import re
import threading
import time
import urllib.parse
from typing import Any

# Common KSFO & PHNL ICAO prefix -> spoken ATC telephony word(s).
AIRLINE_TELEPHONY: dict[str, tuple[str, ...]] = {
    "UAL": ("united",),
    "SKW": ("skywest", "sky west"),
    "SWA": ("southwest", "south west"),
    "ASA": ("alaska",),
    "AAL": ("american",),
    "DAL": ("delta",),
    "JBU": ("jetblue", "jet blue"),
    "FFT": ("frontier",),
    "HAL": ("hawaiian",),
    "AAH": ("aloha", "cargo"),
    "FDY": ("southern", "sun air"),
    "STT": ("trans", "mokulele", "st thomas"),
    "MOK": ("mokulele",),
    "MHO": ("mokulele",),
    "MUI": ("transair", "trans air"),
    "KMK": ("kamaka",),
    "QXE": ("horizon",),
    "NKS": ("spirit", "spirit wings"),
    "SCX": ("sun country",),
    "FDX": ("fedex", "fed ex"),
    "UPS": ("ups", "united parcel"),
    "GTI": ("atlas", "giant"),
    "ABX": ("abx", "airborne"),
    "JAL": ("japan air", "japan"),
    "ANA": ("all nippon", "nippon"),
    "CPA": ("cathay",),
    "SIA": ("singapore",),
    "EVA": ("eva",),
    "CAL": ("dynasty", "china airlines"),
    "KAL": ("korean air", "korean"),
    "AAR": ("asiana",),
    "UAE": ("emirates",),
    "QFA": ("qantas",),
    "ANZ": ("new zealand",),
    "BAW": ("speedbird", "british"),
    "DLH": ("lufthansa",),
    "AFR": ("air france",),
    "KLM": ("klm",),
    "ACA": ("air canada", "canada"),
    "WJA": ("westjet", "west jet"),
    "AMX": ("aeromexico", "aero mexico"),
    "VOI": ("volaris",),
    "VXP": ("avelo",),
    "MXY": ("moxy", "breeze"),
    "ENY": ("envoy",),
    "RPA": ("brickyard", "republic"),
    "EJA": ("execjet", "netjets"),
    "LXJ": ("flexjet", "flex jet"),
    "FJI": ("fiji",),
    "OAE": ("omni air", "omni"),
    "ATN": ("air transport",),
    "RCH": ("reach",),
    "CNV": ("navy",),
    "SAM": ("air force",),
    "N": ("november",),
    "OPS": ("ops", "operations"),
}

NATO_WORDS: dict[str, str] = {
    "alpha": "A", "alfa": "A", "bravo": "B", "charlie": "C", "delta": "D",
    "echo": "E", "foxtrot": "F", "golf": "G", "hotel": "H", "india": "I",
    "juliet": "J", "juliett": "J", "kilo": "K", "lima": "L", "mike": "M",
    "november": "N", "oscar": "O", "papa": "P", "quebec": "Q", "romeo": "R",
    "sierra": "S", "tango": "T", "uniform": "U", "victor": "V", "whiskey": "W",
    "xray": "X", "x-ray": "X", "yankee": "Y", "zulu": "Z",
}

DIGIT_WORDS: dict[str, str] = {
    "zero": "0", "oh": "0", "o": "0",
    "one": "1", "wun": "1",
    "two": "2", "too": "2", "to": "2",
    "three": "3", "tree": "3",
    "four": "4", "fower": "4", "for": "4",
    "five": "5", "fife": "5",
    "six": "6",
    "seven": "7",
    "eight": "8", "ait": "8",
    "nine": "9", "niner": "9",
}

TEENS: dict[str, int] = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}

TENS: dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

WORD_SPLIT_RE = re.compile(r"[a-z0-9-]+")
RAW_CALLSIGN_RE = re.compile(r"\b([A-Z]{2,3})\s?(\d{1,4}[A-Z]?)\b")
RAW_TAIL_RE = re.compile(r"\b(N\d{1,5}[A-Z]{0,2})\b")

# Heavy/super suffixes pilots/ATC append after callsigns.
IGNORED_SUFFIX_WORDS = {"heavy", "super", "tango", "approach", "tower", "ground", "departure", "center"}

RUNWAY_MENTION_RE = re.compile(
    r"\b(?:runway|rwy|ils|visual)\s+(?:for\s+|to\s+)?(?:the\s+)?(28|10|0?1|19|0?8|26|22|0?4)\s*[- ]?\s*(left|right|l|r)?\b",
    re.IGNORECASE,
)
ALERT_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "emergency",
        "EMERGENCY",
        re.compile(
            r"\b(mayday|pan[\s-]+pan|declar(?:e|ing)\s+(?:an\s+)?emergency|emergency\s+equipment|"
            r"fire\s+on\s+board|engine\s+failure|squawk\s+7700|bird\s+strike)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "go_around",
        "GO-AROUND",
        re.compile(
            r"\b(go[\s-]+around|going\s+around|missed\s+approach|execute\s+missed|on\s+the\s+go)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "hold",
        "HOLDING",
        re.compile(
            r"\b(enter\s+holding|holding\s+pattern|expect\s+further\s+clearance)\b",
            re.IGNORECASE,
        ),
    ),
]
SFO_RUNWAYS = {"28L", "28R", "28", "10L", "10R", "10", "01L", "01R", "01", "19L", "19R", "19"}
HNL_RUNWAYS = {"08L", "08R", "08", "26L", "26R", "26", "04L", "04R", "04", "22L", "22R", "22"}


def detect_runways(text: str, station_id: str) -> list[str]:
    """Extract normalized active runway codes (e.g. '28L', '08R') from ATC text."""
    allowed = HNL_RUNWAYS if station_id == "hnl" else SFO_RUNWAYS
    out: list[str] = []
    for m in RUNWAY_MENTION_RE.finditer(text or ""):
        num = m.group(1).zfill(2)
        side_raw = (m.group(2) or "").lower()
        side = "L" if side_raw in {"l", "left"} else ("R" if side_raw in {"r", "right"} else "")
        code = f"{num}{side}"
        if code in allowed and code not in out:
            out.append(code)
    return out


def detect_alert(text: str) -> tuple[str, str, str] | None:
    """Return (kind, badge_label, matched_phrase) for notable ATC alerts or None."""
    for kind, badge, rx in ALERT_PATTERNS:
        m = rx.search(text or "")
        if m:
            return (kind, badge, m.group(0))
    return None


def _compute_flow(station_id: str, mentions: list[tuple[float, str]]) -> dict[str, Any] | None:
    if not mentions:
        return None
    counts: collections.Counter[str] = collections.Counter(rw for _, rw in mentions)
    if station_id == "hnl":
        trade = sum(v for k, v in counts.items() if k.startswith(("08", "04")))
        kona = sum(v for k, v in counts.items() if k.startswith(("26", "22")))
        if trade == 0 and kona == 0:
            return None
        label = "KONA WIND" if kona > trade else "TRADEWINDS"
        unusual = kona > trade
    else:
        west = sum(v for k, v in counts.items() if k.startswith(("28", "01")))
        se = sum(v for k, v in counts.items() if k.startswith(("19", "10")))
        if west == 0 and se == 0:
            return None
        label = "SE FLOW" if se > west else "WEST FLOW"
        unusual = se > west
    top_rws = [k for k, _ in counts.most_common(4) if len(k) == 3]
    if not top_rws:
        top_rws = [k for k, _ in counts.most_common(2)]
    return {
        "label": label,
        "runways": top_rws,
        "unusual": unusual,
        "mentions": sum(counts.values()),
        "updated_ts": mentions[-1][0],
    }


def is_safe_stream_url(url: str) -> bool:
    """Allow HTTP(S) stream URLs except loopback/link-local metadata targets."""
    u = str(url or "").strip()
    if not u:
        return True
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "localhost.localdomain"}:
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


def _parse_spoken_digits(tokens: list[str]) -> tuple[str, int]:
    """Convert consecutive ATC spoken number words starting at tokens[0] into digits.

    Returns (digit_string, tokens_consumed).
    Handles both digit-by-digit ("five four three three" -> "5433") and grouped
    ("eleven eighty nine" -> "1189", "ten twenty five" -> "1025").
    """
    digits: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.isdigit():
            digits.append(tok)
            i += 1
            continue
        if tok in DIGIT_WORDS:
            # Skip ambiguous filler words like "to"/"for" unless already inside a number run
            if tok in {"to", "for", "o"} and not digits:
                break
            if tok in {"to", "for"} and i + 1 < len(tokens):
                nxt = tokens[i + 1]
                if nxt not in DIGIT_WORDS and not nxt.isdigit() and nxt not in TENS and nxt not in TEENS:
                    break
            digits.append(DIGIT_WORDS[tok])
            i += 1
            continue
        if tok in TEENS:
            digits.append(str(TEENS[tok]))
            i += 1
            continue
        if tok in TENS:
            val = TENS[tok]
            if i + 1 < len(tokens) and tokens[i + 1] in DIGIT_WORDS and tokens[i + 1] not in {"zero", "oh", "o", "to", "for"}:
                val += int(DIGIT_WORDS[tokens[i + 1]])
                i += 2
            else:
                i += 1
            digits.append(str(val))
            continue
        if tok == "hundred" and digits:
            digits.append("00")
            i += 1
            continue
        break
    return ("".join(digits), i)


def _extract_candidates(text: str) -> list[tuple[str, str]]:
    """Return candidate (callsign_hint, matched_phrase) pairs from transcript text."""
    out: list[tuple[str, str]] = []
    upper = text.upper()
    for m in RAW_CALLSIGN_RE.finditer(upper):
        prefix, num = m.group(1), m.group(2)
        if prefix in AIRLINE_TELEPHONY or len(prefix) == 3:
            out.append((f"{prefix}{num}", m.group(0)))
    for m in RAW_TAIL_RE.finditer(upper):
        out.append((m.group(1), m.group(0)))

    tokens = WORD_SPLIT_RE.findall(text.lower())
    n = len(tokens)

    # Airline telephony phrase + spoken digits (e.g. "united eleven eighty nine").
    for icao, phrases in AIRLINE_TELEPHONY.items():
        if icao == "N":
            continue
        for phrase in phrases:
            p_toks = phrase.split()
            plen = len(p_toks)
            for i in range(n - plen):
                if tokens[i : i + plen] == p_toks:
                    # Allow up to 1 filler word ("flight") before number.
                    j = i + plen
                    if j < n and tokens[j] == "flight":
                        j += 1
                    num_str, used = _parse_spoken_digits(tokens[j : j + 7])
                    if num_str and len(num_str) <= 5:
                        raw_phrase = " ".join(tokens[i : j + used])
                        out.append((f"{icao}{num_str}", raw_phrase))
                    elif j < n and re.fullmatch(r"\d{1,4}[a-z]?", tokens[j]):
                        raw_phrase = " ".join(tokens[i : j + 1])
                        out.append((f"{icao}{tokens[j].upper()}", raw_phrase))

    # Tail number starting with "november ...".
    for i in range(n):
        if tokens[i] == "november":
            chars = ["N"]
            j = i + 1
            while j < n and len(chars) < 6:
                tok = tokens[j]
                if tok in DIGIT_WORDS and tok not in {"to", "for", "o"}:
                    chars.append(DIGIT_WORDS[tok])
                    j += 1
                elif tok.isdigit() and len(tok) <= 4:
                    chars.append(tok)
                    j += 1
                elif tok in NATO_WORDS and len(chars) >= 2:
                    chars.append(NATO_WORDS[tok])
                    j += 1
                elif len(tok) == 1 and tok.isalpha() and len(chars) >= 2:
                    chars.append(tok.upper())
                    j += 1
                else:
                    break
            if len(chars) >= 4:
                out.append(("".join(chars), " ".join(tokens[i:j])))

    # Standalone 3-4 digit spoken flight numbers (for garbled airline names),
    # skipping numbers preceded by heading/runway/altitude/wind/squawk keywords.
    skip_prev = {"heading", "runway", "maintain", "climb", "descend", "cross", "speed", "knots", "squawk", "wind", "altimeter", "fl", "level", "at", "above", "below", "to", "for", "contact", "frequency", "point"}
    i = 0
    while i < n:
        prev = tokens[i - 1] if i > 0 else ""
        if prev not in skip_prev and (tokens[i] in DIGIT_WORDS or tokens[i] in TEENS or tokens[i] in TENS or tokens[i].isdigit()):
            num_str, used = _parse_spoken_digits(tokens[i : i + 6])
            if used > 0 and len(num_str) in {3, 4}:
                out.append((f"UNK{num_str}", " ".join(tokens[i : i + used])))
                i += used
                continue
        i += 1

    return out


def match_callsign(text: str, aircraft_list: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match an ATC transcript against currently tracked aircraft.

    Returns dict with hex, callsign, phrase, confidence or None.
    """
    if not text or not aircraft_list:
        return None
    by_cs: dict[str, dict[str, Any]] = {}
    by_cs_norm: dict[str, dict[str, Any]] = {}
    by_reg: dict[str, dict[str, Any]] = {}
    by_num: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for ac in aircraft_list:
        cs = str(ac.get("callsign") or "").strip().upper()
        reg = str(ac.get("reg") or "").strip().upper()
        if cs:
            by_cs[cs] = ac
            # Normalize leading zeros (e.g. KAL016 -> KAL16) and trailing letter suffix (ASA835A -> ASA835).
            cs_nozero = re.sub(r"^([A-Z]{2,3})0+(\d)", r"\1\2", cs)
            by_cs_norm.setdefault(cs_nozero, ac)
            if re.match(r"^[A-Z]{3}\d{1,4}[A-Z]$", cs_nozero):
                by_cs_norm.setdefault(cs_nozero[:-1], ac)
            m = re.match(r"^[A-Z]{2,3}(\d{1,4}[A-Z]?)$", cs)
            if m:
                raw_num = m.group(1)
                by_num[raw_num].append(ac)
                stripped_num = raw_num.lstrip("0") or raw_num
                if stripped_num != raw_num and len(stripped_num) >= 2:
                    by_num[stripped_num].append(ac)
        if reg:
            by_reg[reg] = ac

    candidates = _extract_candidates(text)
    # 1. Exact ICAO callsign or tail number match (highest confidence).
    for hint, phrase in candidates:
        up = hint.upper()
        if up in by_cs:
            ac = by_cs[up]
            return {"hex": ac["hex"], "callsign": ac["callsign"], "phrase": phrase, "confidence": 1.0}
        up_nozero = re.sub(r"^([A-Z]{2,3})0+(\d)", r"\1\2", up)
        if up_nozero in by_cs_norm:
            ac = by_cs_norm[up_nozero]
            return {"hex": ac["hex"], "callsign": ac["callsign"], "phrase": phrase, "confidence": 0.98}
        if re.match(r"^[A-Z]{3}\d{1,4}[A-Z]$", up_nozero) and up_nozero[:-1] in by_cs_norm:
            ac = by_cs_norm[up_nozero[:-1]]
            return {"hex": ac["hex"], "callsign": ac["callsign"], "phrase": phrase, "confidence": 0.95}
        if up in by_reg:
            ac = by_reg[up]
            return {"hex": ac["hex"], "callsign": ac["callsign"] or ac["reg"], "phrase": phrase, "confidence": 0.95}

    # 2. Unique numeric flight-number match (e.g. garbled airline, clear "5433").
    for hint, phrase in candidates:
        m = re.match(r"^[A-Z]{2,3}(\d{2,4}[A-Z]?)$", hint.upper())
        if m:
            raw_num = m.group(1)
            stripped_num = raw_num.lstrip("0") or raw_num
            matches = by_num.get(raw_num) or (by_num.get(stripped_num) if len(stripped_num) >= 2 else None) or []
            if len(matches) == 1:
                ac = matches[0]
                return {"hex": ac["hex"], "callsign": ac["callsign"], "phrase": phrase, "confidence": 0.78}

    # 3. Direct substring fallback for exact raw callsigns in text (length >= 4).
    compact = re.sub(r"[^A-Z0-9]", "", text.upper())
    for cs, ac in by_cs.items():
        if len(cs) >= 4 and cs in compact:
            return {"hex": ac["hex"], "callsign": cs, "phrase": cs, "confidence": 0.85}

    # 4. Airline-locked edit-distance-1 fallback (handles Whisper stutter like "United 12298" -> UAL1298).
    def _edit_dist_le1(a: str, b: str) -> bool:
        if abs(len(a) - len(b)) > 1:
            return False
        if a == b:
            return True
        if len(a) == len(b):
            return sum(1 for x, y in zip(a, b) if x != y) == 1
        if len(a) > len(b):
            a, b = b, a
        i = j = diffs = 0
        while i < len(a) and j < len(b):
            if a[i] == b[j]:
                i += 1
                j += 1
            else:
                diffs += 1
                if diffs > 1:
                    return False
                j += 1
        return True

    fuzzy_hits: list[tuple[dict[str, Any], str]] = []
    for hint, phrase in candidates:
        m = re.match(r"^([A-Z]{3})(\d{3,5})$", hint.upper())
        if not m or m.group(1) == "UNK":
            continue
        pref, hnum = m.group(1), m.group(2)
        for cs, ac in by_cs.items():
            mc = re.match(r"^([A-Z]{3})(\d{3,4})$", cs)
            if mc and mc.group(1) == pref and _edit_dist_le1(hnum, mc.group(2)):
                fuzzy_hits.append((ac, phrase))
    if len(fuzzy_hits) == 1:
        ac, phrase = fuzzy_hits[0]
        return {"hex": ac["hex"], "callsign": ac["callsign"], "phrase": phrase, "confidence": 0.72}

    return None


DISPLAY_AIRLINE_NAME: dict[str, str] = {
    "KLM": "KLM",
    "UPS": "UPS",
    "ABX": "ABX",
    "EVA": "EVA",
    "FDX": "FedEx",
    "JBU": "JetBlue",
    "SKW": "SkyWest",
    "WJA": "WestJet",
    "AMX": "AeroMexico",
    "JAL": "Japan Air",
    "ANA": "All Nippon",
    "KAL": "Korean Air",
    "AAR": "Asiana",
    "AFR": "Air France",
    "ACA": "Air Canada",
    "ANZ": "New Zealand",
    "SCX": "Sun Country",
    "CAL": "Dynasty",
    "BAW": "Speedbird",
    "EJA": "ExecJet",
    "LXJ": "Flexjet",
    "FJI": "Fiji",
    "OAE": "Omni Air",
    "ATN": "Air Transport",
    "MUI": "TransAir",
    "KMK": "Kamaka",
    "MHO": "Mokulele",
}


def build_whisper_prompt(station_id: str, aircraft_list: list[dict[str, Any]], view: str = "arr") -> str:
    """Build a concise Whisper initial_prompt primed with ATC phraseology and active spoken callsigns."""
    if station_id == "hnl":
        head = (
            "HCF Approach, HCF Departure, Honolulu Tower, PHNL, runway 8L, 8R, 26L, 26R, 4L, 4R, 22L, 22R, "
            "Reef Runway, Koko Head, Molokai, EWABE, PERLY, PALAY, KEOLA, KAENA, OPIHI, BOOKE, BAMBO, JULLE, OPACA, ALANA, Juliet, Kilo. "
            "Good morning, radar contact, fly heading, vector visual approach, descend and maintain, climb and maintain, "
            "cross runway, hold short, line up and wait, cleared ILS, cleared to land, cleared for takeoff, "
            "contact tower, wind 060 at 18 gusts 28, wind calm, squawk, flight level 350, 6,000, 16,000, heavy. "
        )
    else:
        head = (
            "San Francisco Tower, NorCal Approach, Departure, KSFO, runway 28L, 28R, 10L, 10R, 1L, 1R, 19L, 19R, "
            "TYDYE, SSTIK, NIITE, PORTE, WESLA, TRUKN, AXMUL, CEPIN, MENLO, DUMBA, ARCHI, FAITH, SERFR, DYAMD, BDEGA, Quiet Bridge, RNAV. "
            "Fly heading, vector visual approach, descend and maintain, climb and maintain, visual separation, "
            "cross runway, hold short, line up and wait, cleared ILS, cleared to land, cleared for takeoff, "
            "contact tower, wind 280 at 14 gusts 22, wind calm, squawk, flight level 350, 6,000, 10,000, heavy. "
        )
    cs_examples: list[str] = []
    seen_cs: set[str] = set()
    for ac in aircraft_list[:60]:
        cs = str(ac.get("callsign") or "").strip().upper()
        if not cs or cs in seen_cs:
            continue
        m = re.match(r"^([A-Z]{3})(\d{1,4}[A-Z]?)$", cs)
        if not m:
            continue
        prefix, num = m.group(1), m.group(2)
        if prefix == "OPS":
            continue
        tele = AIRLINE_TELEPHONY.get(prefix)
        if not tele:
            # Skip unpronounced raw ICAO codes (e.g. TAI562) that bias Whisper toward letter salad.
            continue
        name = DISPLAY_AIRLINE_NAME.get(prefix, tele[0].title())
        cs_examples.append(f"{name} {num}")
        seen_cs.add(cs)
        if len(cs_examples) >= 14:
            break
    body = ", ".join(cs_examples)
    return (head + ("Active: " + body + "." if body else "")).strip()[:760]


class AtcManager:
    """Thread-safe store for ATC captions and active aircraft radio highlights."""

    MAX_CAPTIONS_PER_VIEW = 12
    MAX_HISTORY_PER_CALLSIGN = 20
    MAX_TRACKED_CALLSIGNS = 200
    FLOW_WINDOW_SEC = 15 * 60
    ALERT_DISPLAY_SEC = 25.0
    ALERT_COOLDOWN_SEC = 180.0
    DEFAULT_HIGHLIGHT_SEC = 10.0

    def __init__(self, get_config) -> None:
        self._get_config = get_config
        self._lock = threading.Lock()
        self._next_id = 1
        self._captions: dict[str, collections.deque[dict[str, Any]]] = collections.defaultdict(
            lambda: collections.deque(maxlen=self.MAX_CAPTIONS_PER_VIEW)
        )
        self._callsign_history: collections.OrderedDict[str, collections.deque[dict[str, Any]]] = collections.OrderedDict()
        self._runway_mentions: dict[str, collections.deque[tuple[float, str]]] = collections.defaultdict(
            lambda: collections.deque(maxlen=120)
        )
        self._last_flow_label: dict[str, str] = {}
        self._active_alert: dict[str, dict[str, Any]] = {}
        self._alert_cooldowns: dict[tuple[str, str], float] = {}
        self._daily_ga: dict[str, tuple[str, int]] = {}
        self._active_highlight: dict[str, dict[str, Any]] = {}
        self._last_kiosk_view = "radar"
        self._last_kiosk_view_ts = 0.0

    def _fire_ha_webhook(self, url: str, payload: dict[str, Any]) -> None:
        if not url or not url.startswith(("http://", "https://")):
            return
        def _send() -> None:
            import json as _json
            import urllib.request as _req
            try:
                body = _json.dumps(payload).encode("utf-8")
                r = _req.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json", "User-Agent": "PiAirRadar/1.0"},
                    method="POST",
                )
                with _req.urlopen(r, timeout=5.0):
                    pass
            except Exception:
                pass
        threading.Thread(target=_send, daemon=True, name="atc-ha-alert").start()

    def get_callsign_history(self, callsign: str) -> dict[str, Any]:
        cs = str(callsign or "").strip().upper()
        if not cs:
            return {"callsign": "", "count": 0, "items": []}
        with self._lock:
            dq = self._callsign_history.get(cs)
            items = list(dq) if dq else []
        return {"callsign": cs, "count": len(items), "items": items}

    def note_kiosk_view(self, view_id: str) -> None:
        if view_id in {"radar", "sfo_dep", "hnl", "hnl_dep"}:
            with self._lock:
                self._last_kiosk_view = view_id
                self._last_kiosk_view_ts = time.monotonic()

    def get_tap_target(self) -> dict[str, Any]:
        cfg = self._get_config()
        atc_cfg = cfg.get("atc") or {}
        mode = str(atc_cfg.get("tap_target") or "auto").strip()
        with self._lock:
            kiosk_view = self._last_kiosk_view
            kiosk_age = time.monotonic() - self._last_kiosk_view_ts if self._last_kiosk_view_ts else 9999.0
        kiosk_active = kiosk_age < 10.0
        view = kiosk_view if mode == "auto" else (mode if mode in {"radar", "sfo_dep", "hnl", "hnl_dep"} else kiosk_view)
        station = "hnl" if view in {"hnl", "hnl_dep"} else "sfo"
        return {
            "enabled": bool(atc_cfg.get("enabled", True)),
            "mode": mode,
            "view": view,
            "station": station,
            "kiosk_active": kiosk_active,
            "stt_url": str(atc_cfg.get("stt_url") or ""),
        }

    def ingest_caption(
        self,
        view_id: str,
        text: str,
        aircraft_list: list[dict[str, Any]],
        label: str = "",
        simulated: bool = False,
        ts: float | None = None,
    ) -> dict[str, Any]:
        clean = str(text or "").strip()[:320]
        if not clean:
            raise ValueError("Empty caption text.")
        now = time.time()
        event_ts = float(ts) if ts else now
        match = match_callsign(clean, aircraft_list)
        cfg = self._get_config()
        atc_cfg = cfg.get("atc") or {}
        streams = atc_cfg.get("streams") or {}
        lbl = label or ((streams.get(view_id) or {}).get("label")) or view_id.upper()
        ttl = float(atc_cfg.get("highlight_sec") or self.DEFAULT_HIGHLIGHT_SEC)
        station_id = "hnl" if view_id in {"hnl", "hnl_dep"} else "sfo"
        runways = detect_runways(clean, station_id)
        alert_hit = detect_alert(clean)
        ha_webhook = str(atc_cfg.get("ha_webhook_url") or "").strip()
        notify_payload: dict[str, Any] | None = None

        with self._lock:
            entry = {
                "id": self._next_id,
                "view": view_id,
                "label": lbl,
                "text": clean,
                "ts": event_ts,
                "matched_hex": match["hex"] if match else None,
                "matched_callsign": match["callsign"] if match else None,
                "matched_phrase": match["phrase"] if match else None,
                "confidence": match["confidence"] if match else 0.0,
                "runways": runways,
                "alert": alert_hit[0] if alert_hit else None,
                "simulated": bool(simulated),
            }
            self._next_id += 1
            self._captions[view_id].append(entry)
            if match:
                cs_key = str(match["callsign"]).upper()
                dq = self._callsign_history.get(cs_key)
                if dq is None:
                    dq = collections.deque(maxlen=self.MAX_HISTORY_PER_CALLSIGN)
                    self._callsign_history[cs_key] = dq
                self._callsign_history.move_to_end(cs_key)
                dq.append({
                    "id": entry["id"],
                    "ts": event_ts,
                    "view": view_id,
                    "label": lbl,
                    "text": clean,
                    "matched_phrase": match["phrase"],
                    "confidence": match["confidence"],
                })
                while len(self._callsign_history) > self.MAX_TRACKED_CALLSIGNS:
                    self._callsign_history.popitem(last=False)
                self._active_highlight[view_id] = {
                    "hex": match["hex"],
                    "callsign": match["callsign"],
                    "phrase": match["phrase"],
                    "caption_id": entry["id"],
                    "expires_at": now + ttl,
                }
            if runways and not simulated:
                rm = self._runway_mentions[station_id]
                for rw in runways:
                    rm.append((now, rw))
                recent_rm = [(t, r) for (t, r) in rm if now - t <= self.FLOW_WINDOW_SEC]
                flow_now = _compute_flow(station_id, recent_rm)
                if flow_now:
                    prev_lbl = self._last_flow_label.get(station_id)
                    self._last_flow_label[station_id] = flow_now["label"]
                    if prev_lbl and prev_lbl != flow_now["label"] and ha_webhook:
                        notify_payload = {
                            "kind": "flow_change",
                            "station": station_id.upper(),
                            "title": f"{station_id.upper()} flow switched to {flow_now['label']}",
                            "message": f"Runways: {'/'.join(flow_now['runways'])} (was {prev_lbl})",
                            "callsign": "",
                            "text": clean,
                            "label": lbl,
                        }
            if alert_hit:
                kind, badge, phrase = alert_hit
                self._active_alert[view_id] = {
                    "kind": kind,
                    "badge": badge,
                    "phrase": phrase,
                    "callsign": match["callsign"] if match else None,
                    "label": lbl,
                    "text": clean,
                    "expires_at": now + self.ALERT_DISPLAY_SEC,
                }
                if not simulated and kind == "go_around":
                    day_key = time.strftime("%Y-%m-%d", time.localtime(now))
                    prev_day, prev_cnt = self._daily_ga.get(station_id, (day_key, 0))
                    new_cnt = (prev_cnt + 1) if prev_day == day_key else 1
                    self._daily_ga[station_id] = (day_key, new_cnt)
                cd_key = (station_id, kind)
                if not simulated and ha_webhook and (now - self._alert_cooldowns.get(cd_key, 0.0) >= self.ALERT_COOLDOWN_SEC):
                    self._alert_cooldowns[cd_key] = now
                    cs_txt = f" ({match['callsign']})" if match else ""
                    notify_payload = {
                        "kind": kind,
                        "station": station_id.upper(),
                        "title": f"ATC {badge} · {lbl}{cs_txt}",
                        "message": clean,
                        "callsign": match["callsign"] if match else "",
                        "text": clean,
                        "label": lbl,
                    }
        if notify_payload and ha_webhook:
            self._fire_ha_webhook(ha_webhook, notify_payload)
        return entry

    def trigger_test_caption(self, view_id: str, station_id: str, aircraft_list: list[dict[str, Any]]) -> dict[str, Any]:
        """Generate a realistic simulated ATC call targeting a real live aircraft if available."""
        target = None
        for ac in aircraft_list:
            cs = str(ac.get("callsign") or "").strip().upper()
            if re.match(r"^[A-Z]{3}\d{1,4}$", cs):
                if view_id in {"sfo_dep", "hnl_dep"} and ac.get("flight_role") in {"departure", "surface"}:
                    target = ac
                    break
                if view_id in {"radar", "hnl"} and ac.get("flight_role") == "arrival":
                    target = ac
                    break
        if target is None:
            target = next((a for a in aircraft_list if re.match(r"^[A-Z]{3}\d{1,4}$", str(a.get("callsign") or "").upper())), None)
        if target is None and aircraft_list:
            target = aircraft_list[0]

        if target:
            cs = str(target.get("callsign") or "").upper()
            m = re.match(r"^([A-Z]{3})(\d{1,4})$", cs)
            if m and m.group(1) in AIRLINE_TELEPHONY:
                spoken = f"{AIRLINE_TELEPHONY[m.group(1)][0].title()} {m.group(2)}"
            else:
                spoken = cs or str(target.get("reg") or "N12345")
        else:
            spoken = "United 1234" if station_id == "sfo" else "Hawaiian 2"

        if view_id == "sfo_dep":
            text = f"{spoken}, San Francisco Tower, wind two eight zero at one two, runway two eight right, cleared for takeoff."
        elif view_id == "hnl_dep":
            text = f"{spoken}, Honolulu Tower, runway eight right, cleared for takeoff, fly heading zero eight zero."
        elif view_id == "hnl":
            text = f"{spoken}, Honolulu Approach, descend and maintain four thousand, expect ILS runway eight left."
        else:
            text = f"{spoken}, NorCal Approach, cross CEPIN at or above four thousand, cleared ILS runway two eight right."

        return self.ingest_caption(view_id, text, aircraft_list, label=f"{view_id.upper()} TEST", simulated=True)

    def get_status(self, view_id: str) -> dict[str, Any]:
        now = time.time()
        cfg = self._get_config()
        atc_cfg = cfg.get("atc") or {}
        streams = atc_cfg.get("streams") or {}
        st_info = streams.get(view_id) or {}
        stream_url = str(st_info.get("url") or "").strip()
        station_id = "hnl" if view_id in {"hnl", "hnl_dep"} else "sfo"
        with self._lock:
            caps = list(self._captions.get(view_id) or [])
            hl = self._active_highlight.get(view_id)
            if hl and hl["expires_at"] <= now:
                self._active_highlight.pop(view_id, None)
                hl = None
            elif hl:
                hl = {**hl, "remaining_sec": round(max(0.0, hl["expires_at"] - now), 1)}
            alert = self._active_alert.get(view_id)
            if alert and alert["expires_at"] <= now:
                self._active_alert.pop(view_id, None)
                alert = None
            elif alert:
                alert = {**alert, "remaining_sec": round(max(0.0, alert["expires_at"] - now), 1)}
            recent_rm = [(t, r) for (t, r) in self._runway_mentions.get(station_id, ()) if now - t <= self.FLOW_WINDOW_SEC]
            flow = _compute_flow(station_id, recent_rm)
            day_key = time.strftime("%Y-%m-%d", time.localtime(now))
            ga_day, ga_cnt = self._daily_ga.get(station_id, (day_key, 0))
            go_around_today = ga_cnt if ga_day == day_key else 0
        # Return only recent substantive captions within 120s (max 4); drop <=2-word unmatched chatter on kiosk.
        recent = [
            c for c in caps
            if now - c["ts"] <= 120
            and (c.get("matched_callsign") or c.get("alert") or len(str(c.get("text") or "").split()) >= 3)
        ][-4:]
        return {
            "enabled": bool(atc_cfg.get("enabled", True)),
            "view": view_id,
            "label": str(st_info.get("label") or "").strip() or view_id.upper(),
            "has_stream": bool(stream_url),
            "stt_url": str(atc_cfg.get("stt_url") or ""),
            "captions": recent,
            "highlight": hl,
            "flow": flow,
            "alert": alert,
            "go_around_today": go_around_today,
        }
