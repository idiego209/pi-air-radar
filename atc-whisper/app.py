"""ATC Whisper worker for homelab (CPU int8 via faster-whisper).

Polls Pi Air Radar /api/atc/config for user-configured Icecast/MP3 stream URLs,
segments audio via RMS squelch/VAD, primes Whisper with live ADS-B callsigns
from /api/atc/prompt, and POSTs transcripts to /api/atc/caption.
"""

from __future__ import annotations

import base64
import datetime
import gzip
import io
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from faster_whisper import WhisperModel

SAMPLE_RATE = 16000
CHUNK_SEC = 0.2
CHUNK_BYTES = int(SAMPLE_RATE * CHUNK_SEC) * 2  # s16le mono
MIN_SPEECH_SEC = 0.8
MAX_SPEECH_SEC = 10.0
SILENCE_HANG_SEC = 0.7
RMS_THRESHOLD = float(os.environ.get("VAD_RMS_THRESHOLD", "0.018"))

RADAR_URL = os.environ.get("RADAR_URL", "http://192.168.1.79:8080").rstrip("/")
REMOTE_STT_URL = os.environ.get("REMOTE_STT_URL", "").rstrip("/")
MODEL_NAME = os.environ.get("WHISPER_MODEL", "base.en")
BEAM_SIZE = int(os.environ.get("WHISPER_BEAM_SIZE", "1"))
REPETITION_PENALTY = float(os.environ.get("WHISPER_REPETITION_PENALTY", "1.08"))
NO_REPEAT_NGRAM_SIZE = int(os.environ.get("WHISPER_NO_REPEAT_NGRAM_SIZE", "5"))
CPU_THREADS = int(os.environ.get("WHISPER_THREADS", "4"))
PORT = int(os.environ.get("PORT", "8090"))
TRANSCRIPT_LOG = os.environ.get("TRANSCRIPT_LOG", "/app/logs/transcripts.jsonl")
LOG_MAX_BYTES = int(os.environ.get("LOG_MAX_BYTES", str(50 * 1024 * 1024)))
LOG_MAX_BACKUPS = int(os.environ.get("LOG_MAX_BACKUPS", "100"))
DIGEST_DIR = os.environ.get("DIGEST_DIR", "/app/logs/digests")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "")
VAD_FILTER = os.environ.get("WHISPER_VAD_FILTER", "1").strip().lower() not in {"0", "false", "no", "off"}
AGC_ENABLED = os.environ.get("WHISPER_AGC", "1").strip().lower() not in {"0", "false", "no", "off"}
_TEMP_RAW = os.environ.get("WHISPER_TEMPERATURE", "0.0").strip()
TEMPERATURES: float | list[float] = (
    [float(x) for x in _TEMP_RAW.split(",") if x.strip()]
    if "," in _TEMP_RAW
    else float(_TEMP_RAW or "0.0")
)

VIEW_TO_STATION = {
    "radar": "sfo",
    "sfo_dep": "sfo",
    "hnl": "hnl",
    "hnl_dep": "hnl",
}

model_lock = threading.Lock()
log_lock = threading.Lock()
remote_lock = threading.Lock()
remote_down_until = 0.0
remote_last_model = ""
model: WhisperModel | None = None
status_lock = threading.Lock()
worker_status: dict[str, dict[str, Any]] = {}
tap_stats: dict[str, Any] = {"transcribe_count": 0, "filtered_count": 0, "remote_count": 0, "local_count": 0, "last_model": None, "last_text": "", "last_ts": None, "last_view": None, "last_ms": None}

HALLUCINATION_RE = re.compile(
    r"^(thank you(\s+for\s+watching)?|thanks for watching|you|bye|goodbye|okay|ok|uh+|um+|hmm+|\.+|\[.*\]|\(.*\)|music|subtitles by.*)$",
    re.IGNORECASE,
)
WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")
CALLSIGN_ECHO_RE = re.compile(
    r"\b(?:united|delta|american|alaska|southwest|skywest|hawaiian|jetblue|fedex|ups|"
    r"lufthansa|singapore|all nippon|eva|korean|air canada|air france|aeromexico|"
    r"speedbird|westjet|horizon|envoy|flexjet|execjet|frontier|spirit|aloha|southern|"
    r"atlas|cathay|qantas|asiana|dynasty|fiji|volaris|breeze|avelo)\s+\d{1,4}[a-z]?\b",
    re.IGNORECASE,
)
ATC_CONTENT_RE = re.compile(
    r"\b(?:cleared|land|takeoff|hold|short|heading|turn|left|right|descend|climb|"
    r"maintain|contact|tower|approach|departure|norcal|center|ground|roger|wilco|"
    r"affirm|unable|wind|altimeter|gust|visual|ils|runway|taxi|cross|position|"
    r"traffic|feet|knots|miles|final|base|downwind|go around|going around|missed|"
    r"ident|squawk|heavy|super|line up|wait|speed|reduce|direct|expedite|frequency|"
    r"good day|radar|vector|vectors|separation|caution|wake|turbulence|fl\d{3})\b",
    re.IGNORECASE,
)
CLIP_ID_RE = re.compile(r"^\d{6}_[0-9a-f]{8}$")
LOCAL_TZ = ZoneInfo(os.environ.get("TZ", "America/Los_Angeles"))


def _normalize_atc_text(text: str, station: str = "") -> str:
    """Fix unambiguous Whisper phonetic ATC typos while keeping raw_text unmodified in logs."""
    t = text
    t = re.sub(
        r"\b(climb|descend|descending|climbing)(\s+and\s+|\s+at\s+pilot'?s?\s+discretion[\s,]+(?:and\s+)?)maintain[\s,]+(\d{1,2})[lL]\b",
        r"\1\2maintain \3,000",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\bclear\s+to\s+(land|take\s?off|cross)\b", r"cleared to \1", t, flags=re.IGNORECASE)
    t = re.sub(r"\blight\s+up\s+and\s+(?:wait|white)\b", "line up and wait", t, flags=re.IGNORECASE)
    t = re.sub(r"\bline\s+up\s+the\s+way\b", "line up and wait", t, flags=re.IGNORECASE)
    t = re.sub(r"\bcontact\s+power\b", "contact tower", t, flags=re.IGNORECASE)
    t = re.sub(r"\b(?:wind\s+com|when\s+calm|win\s+calm|when\s+com)\b", "wind calm", t, flags=re.IGNORECASE)
    # Fix Whisper turning wind gusts into runway designators (e.g. "wind 060, 18L, 28R" -> "wind 060 at 18, gusts 28").
    t = re.sub(
        r"\bwind\s+(\d{3})[\s,]+(?:at\s+)?(\d{1,2})[lLrR][\s,]+(\d{2})[lLrR]\b",
        r"wind \1 at \2, gusts \3",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"\bwind\s+(\d{3})[\s,]+(?:at\s+)?(\d{1,2})\d?[\s,]+(?:coast|gusts?)\s+(\d{2})[lLrR]\b",
        r"wind \1 at \2, gusts \3",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"\bwind\s+(\d{3})[\s,]+(?:at\s+)?(\d{1,2})\d?[\s,]+(\d{2})[lLrR](?=[\s,]+runway\b)",
        r"wind \1 at \2, gusts \3",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\b(?:decent|attend|send)\s+and\s+maintain\b", "descend and maintain", t, flags=re.IGNORECASE)
    t = re.sub(r"\bflight\s+(?:level|double)\s+(\d{3})\b", r"FL\1", t, flags=re.IGNORECASE)
    t = re.sub(r"\bniner\b", "9", t, flags=re.IGNORECASE)
    t = re.sub(
        r"\btwo[- ]way\s+(left|right)\b",
        lambda m: "28L" if m.group(1).lower() == "left" else "28R",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"\b(runway|rwy|visual|ils|bridge|land|takeoff|take\s+off|cross|short|approach|into|for|on)\s+(?:the\s+)?(?:two|to)[- ]eight\s+(left|right)\b",
        lambda m: f"{m.group(1)} 28{'L' if m.group(2).lower() == 'left' else 'R'}",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"\b(?:sliding|flying|flighting)\s+(\d{3})(?!\s*(?:knots?|kts?|miles?|feet|ft|thousand))\b",
        r"fly heading \1",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"\baircraft\s+(\d{1,2}[lLrR])\s+at\s+(Juliet|Kilo|Alpha|Bravo|Charlie|Delta|Echo|Foxtrot|Golf|Hotel|Lima|Mike|November|Quebec|Romeo|Sierra|Tango|Uniform|Victor|Whiskey|Yankee|Zulu)\b",
        r"cross \1 at \2",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\bnorth\s+(?:cal|call)\b", "NorCal", t, flags=re.IGNORECASE)
    t = re.sub(r"\bgo\s+round\b", "go around", t, flags=re.IGNORECASE)
    if station == "sfo":
        t = re.sub(r"\b(?:north\s*(?:coast|side)|nor\s*call)[\s,]+(?:parchments?|departure)\b", "NorCal Departure", t, flags=re.IGNORECASE)
        t = re.sub(r"\brunway\s+11([lLrR])\b", r"runway 1\1", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(?:cloud|required)\s+bridge\b", "Quiet Bridge", t, flags=re.IGNORECASE)
        t = re.sub(r"\bdown\s+on\s+(?:the\s+)?quiet\s+bridge(?:\s+visual)?\b", "cleared Quiet Bridge Visual", t, flags=re.IGNORECASE)
        t = re.sub(r"\bclear(?:ed)?\s+(?:to\s+|for\s+)?(?:the\s+)?quiet\s+bridge(?:\s*,?\s*visual)?\b", "cleared Quiet Bridge Visual", t, flags=re.IGNORECASE)
        t = re.sub(r"\btip[- ]?toe(?:\s+visual)?\b", "Tip Toe Visual", t, flags=re.IGNORECASE)
        t = re.sub(r"\bbay\s*shore\s+visual\b", "Bayshore Visual", t, flags=re.IGNORECASE)
        t = re.sub(r"\bfms\s+bridge(?:\s+visual)?\b", "FMS Bridge Visual", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(from|via|on\s+the|to)\s+(?:the\s+)?surfer\b", r"\1 SERFR", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(via\s+the|on\s+the)\s+diamond(\s+(?:5|five))?\b", r"\1 DYAMD\2", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(via|on\s+the|direct(?:\s+to)?|after|cross|from|to)\s+(?:the\s+)?bodega\b", r"\1 BDEGA", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(via|on\s+the|direct(?:\s+to)?|after|cross|from|to)\s+(?:the\s+)?pirate\b", r"\1 PIRAT", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(via|direct(?:\s+to)?|after|cross|at|from|to)\s+eddie\b", r"\1 EDDYY", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(from|direct|to|at)\s+axle\b", r"\1 AXMUL", t, flags=re.IGNORECASE)
        t = re.sub(
            r"\b(?:on\s+Apto|RNAV|RNF|RNAF|R&S)(?:[\s,]+(?:to|2))?[\s,-]+(?:tie[- ]?dye|tide\s+eye|tideye|tidye|tydi|tidi)\b",
            "RNAV to TYDYE",
            t,
            flags=re.IGNORECASE,
        )
        t = re.sub(
            r"\b(?:RNAV|RNF|RNAF|R&S)(?:[\s,]+(?:to|2))?[\s,]+(?:stick|stic|sti)\b",
            "RNAV to SSTIK",
            t,
            flags=re.IGNORECASE,
        )
        t = re.sub(r"\b(after|at|cross|direct|to)\s+Archie\b", r"\1 ARCHI", t, flags=re.IGNORECASE)
    elif station == "hnl":
        t = re.sub(r"\b(?:ACF|VHF|8CF|8T|ATF|NASA)\s+(Approach|Departure)\b", r"HCF \1", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(via\s+the\s+|direct\s+(?:to\s+)?)pele(\s+(?:3|three))?\b", r"\1PALAY\2", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(after|direct(?:\s+to)?|via|cross|to)\s+opaka\b", r"\1 OPACA", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(depart|after|direct(?:\s+to)?|via|cross|to)\s+bamboo\b", r"\1 BAMBO", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(after|cross|across|direct(?:\s+to)?|via|to)\s+julie\b", r"\1 JULLE", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(direct(?:\s+to)?|heading\s+to|after|cross|via)\s+book\b", r"\1 BOOKE", t, flags=re.IGNORECASE)
        t = re.sub(r"\b(direct(?:\s+to)?|after|cross|at|via)\s+pearlie\b", r"\1 PERLY", t, flags=re.IGNORECASE)
    return t


def _clean_transcript_with_reason(text: str, station: str = "") -> tuple[str, str]:
    t = " ".join(str(text or "").strip().split())
    if len(t) < 4:
        return "", "too_short"
    bare = t.strip(" .,!?;:-")
    if len(bare) < 3:
        return "", "too_short"
    if HALLUCINATION_RE.match(bare):
        return "", "stock_hallucination"
    if len(CALLSIGN_ECHO_RE.findall(t)) >= 3 and len(ATC_CONTENT_RE.findall(t)) == 0:
        return "", "prompt_echo"
    words = WORD_TOKEN_RE.findall(t.lower())
    if words:
        # Drop greedy repetition loops (e.g. "FOCE, FOCE, FOCE, FOCE...").
        run = 1
        for i in range(1, len(words)):
            if words[i] == words[i - 1]:
                run += 1
                if run >= 4:
                    return "", f"repeat_loop:{words[i]}"
            else:
                run = 1
        if len(words) >= 8 and (len(set(words)) / len(words)) < 0.35:
            return "", "low_lexical_diversity"
    return _normalize_atc_text(t, station), ""


def _clean_transcript(text: str) -> str:
    return _clean_transcript_with_reason(text)[0]


def _rotate_transcript_log() -> None:
    """Shift .gz archives up and gzip-compress the active JSONL file (~6x smaller)."""
    for idx in range(LOG_MAX_BACKUPS, 0, -1):
        src = f"{TRANSCRIPT_LOG}.{idx}.gz"
        if not os.path.exists(src):
            continue
        if idx == LOG_MAX_BACKUPS:
            try:
                os.remove(src)
            except OSError:
                pass
        else:
            try:
                os.replace(src, f"{TRANSCRIPT_LOG}.{idx + 1}.gz")
            except OSError:
                pass
    gz_path = f"{TRANSCRIPT_LOG}.1.gz"
    tmp_path = f"{gz_path}.tmp"
    with open(TRANSCRIPT_LOG, "rb") as f_in, gzip.open(tmp_path, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.replace(tmp_path, gz_path)
    with open(TRANSCRIPT_LOG, "wb"):
        pass


def _append_transcript_log(entry: dict[str, Any]) -> None:
    if not TRANSCRIPT_LOG:
        return
    line = json.dumps(entry, separators=(",", ":")) + "\n"
    with log_lock:
        try:
            parent = os.path.dirname(TRANSCRIPT_LOG)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if os.path.exists(TRANSCRIPT_LOG) and os.path.getsize(TRANSCRIPT_LOG) >= LOG_MAX_BYTES:
                if LOG_MAX_BACKUPS > 0:
                    _rotate_transcript_log()
                else:
                    os.replace(TRANSCRIPT_LOG, f"{TRANSCRIPT_LOG}.1")
            with open(TRANSCRIPT_LOG, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def _read_recent_logs(limit: int) -> list[dict[str, Any]]:
    return _query_logs(limit=limit, include_filtered=True)["items"]


UI_ALERT_PATTERNS = [
    ("emergency", re.compile(r"\b(mayday|pan[\s-]+pan|declar(?:e|ing)\s+(?:an\s+)?emergency|emergency\s+equipment|fire\s+on\s+board|engine\s+failure|squawk\s+7700|bird\s+strike)\b", re.IGNORECASE)),
    ("go_around", re.compile(r"\b(go[\s-]+around|going\s+around|missed\s+approach|execute\s+missed|on\s+the\s+go)\b", re.IGNORECASE)),
    ("hold", re.compile(r"\b(enter\s+holding|holding\s+pattern|expect\s+further\s+clearance)\b", re.IGNORECASE)),
]
UI_RUNWAY_RE = re.compile(r"\b(?:runway|rwy|ils|visual)\s+(?:for\s+|to\s+)?(?:the\s+)?(28|10|0?1|19|0?8|26|22|0?4)\s*[- ]?\s*(left|right|l|r)?\b", re.IGNORECASE)
UI_HTML_PATH = os.environ.get("UI_HTML_PATH", "/app/ui.html")


def _detect_ui_alert(text: str) -> str:
    for kind, rx in UI_ALERT_PATTERNS:
        if rx.search(text or ""):
            return kind
    return ""


def _iter_log_lines(include_gz: bool = False) -> list[str]:
    if not TRANSCRIPT_LOG:
        return []
    files: list[str] = []
    if include_gz:
        parent = os.path.dirname(TRANSCRIPT_LOG) or "."
        base = os.path.basename(TRANSCRIPT_LOG)
        for i in range(LOG_MAX_BACKUPS, 0, -1):
            gzp = os.path.join(parent, f"{base}.{i}.gz")
            if os.path.exists(gzp):
                files.append(gzp)
    if os.path.exists(TRANSCRIPT_LOG):
        files.append(TRANSCRIPT_LOG)
    lines: list[str] = []
    with log_lock:
        for p in files:
            try:
                if p.endswith(".gz"):
                    with gzip.open(p, "rt", encoding="utf-8", errors="ignore") as fh:
                        lines.extend(fh.readlines())
                else:
                    with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                        lines.extend(fh.readlines())
            except OSError:
                continue
    return lines


def _query_logs(
    limit: int = 250,
    q: str = "",
    label: str = "",
    model_filter: str = "",
    min_conf: float = 0.0,
    date_filter: str = "",
    hour_filter: int | None = None,
    matched_only: bool = False,
    alerts_only: bool = False,
    include_filtered: bool = False,
    include_gz: bool = False,
) -> dict[str, Any]:
    import collections as _col
    limit = max(1, min(limit, 500))
    ql = q.strip().lower()
    lbl_filter = label.strip().upper()
    mod_filter = model_filter.strip()
    dt_filter = date_filter.strip()
    need_gz = include_gz or bool(dt_filter)
    lines = _iter_log_lines(include_gz=need_gz)
    if not need_gz:
        lines = lines[-6000:]
    else:
        lines = lines[-40000:]
    total_scanned = 0
    filtered_rows: list[dict[str, Any]] = []
    cs_counts: _col.Counter[str] = _col.Counter()
    rw_counts: _col.Counter[str] = _col.Counter()
    model_counts: _col.Counter[str] = _col.Counter()
    by_label_counts: dict[str, dict[str, int]] = {}
    feed_last_ts: dict[str, float] = {}
    latencies: list[int] = []
    ok_count = 0
    matched_count = 0
    alert_count = 0
    now_ts = time.time()

    for ln in lines:
        if not ln.strip():
            continue
        try:
            row = json.loads(ln)
        except json.JSONDecodeError:
            continue
        total_scanned += 1
        row_lbl = str(row.get("label") or "").upper()
        row_ts = float(row.get("ts") or 0.0)
        if row_lbl and row_ts > feed_last_ts.get(row_lbl, 0.0):
            feed_last_ts[row_lbl] = row_ts
        row_mod = str(row.get("model") or "")
        if row_mod:
            model_counts[row_mod] += 1
        is_flt = bool(row.get("filtered"))
        if is_flt and not include_filtered:
            continue
        if lbl_filter and row_lbl != lbl_filter:
            continue
        if mod_filter and row_mod != mod_filter:
            continue
        if dt_filter or hour_filter is not None:
            dt_obj = datetime.datetime.fromtimestamp(row_ts, LOCAL_TZ) if row_ts else None
            if not dt_obj:
                continue
            if dt_filter and dt_obj.strftime("%Y-%m-%d") != dt_filter:
                continue
            if hour_filter is not None and dt_obj.hour != hour_filter:
                continue
        txt = str(row.get("text") or "")
        alert = _detect_ui_alert(txt) if txt else ""
        if alert:
            row["alert"] = alert
        if matched_only and not row.get("matched_callsign"):
            continue
        if min_conf > 0.0 and float(row.get("confidence") or 0.0) < min_conf:
            continue
        if alerts_only and not alert:
            continue
        if ql:
            hay = " ".join([
                txt,
                str(row.get("raw_text") or ""),
                str(row.get("matched_callsign") or ""),
                str(row.get("matched_phrase") or ""),
                str(row.get("label") or ""),
                row_mod,
            ]).lower()
            if ql not in hay:
                continue
        if not is_flt:
            ok_count += 1
            b = by_label_counts.setdefault(row_lbl or "ATC", {"ok": 0, "matched": 0})
            b["ok"] += 1
            if row.get("elapsed_ms") is not None:
                latencies.append(int(row["elapsed_ms"]))
            if row.get("matched_callsign"):
                matched_count += 1
                b["matched"] += 1
                cs_counts[str(row["matched_callsign"])] += 1
            if alert:
                alert_count += 1
            for m in UI_RUNWAY_RE.finditer(txt):
                num = m.group(1).zfill(2)
                side_raw = (m.group(2) or "").lower()
                side = "L" if side_raw in {"l", "left"} else ("R" if side_raw in {"r", "right"} else "")
                rw_counts[f"{num}{side}"] += 1
        filtered_rows.append(row)

    latencies.sort()
    feed_health = {
        lbl: {"last_ts": round(ts, 1), "age_sec": max(0, int(round(now_ts - ts)))}
        for lbl, ts in sorted(feed_last_ts.items())
    }
    stats = {
        "ok_count": ok_count,
        "matched_count": matched_count,
        "match_pct": round(100.0 * matched_count / ok_count, 1) if ok_count else None,
        "p50_ms": latencies[len(latencies) // 2] if latencies else None,
        "alert_count": alert_count,
        "top_callsigns": cs_counts.most_common(10),
        "top_runways": rw_counts.most_common(6),
        "by_label": {
            k: {**v, "match_pct": round(100.0 * v["matched"] / v["ok"], 1) if v["ok"] else 0.0}
            for k, v in sorted(by_label_counts.items())
        },
    }
    return {
        "count": len(filtered_rows),
        "total_scanned": total_scanned,
        "model": tap_stats.get("last_model") or MODEL_NAME,
        "available_models": [m for m, _ in model_counts.most_common(8)],
        "feed_health": feed_health,
        "stats": stats,
        "items": filtered_rows[-limit:],
    }


def _prepare_audio(audio_f32: np.ndarray) -> np.ndarray:
    """Remove DC offset and level quiet pilot readbacks against loud controllers."""
    if audio_f32.size == 0:
        return audio_f32
    x = audio_f32 - float(np.mean(audio_f32))
    if AGC_ENABLED and x.size > 1600:
        win = 8000
        pad = win // 2
        sq = np.pad(x * x, (pad, pad), mode="edge")
        cs = np.cumsum(np.insert(sq, 0, 0.0), dtype=np.float64)
        env = np.sqrt(np.maximum((cs[win:] - cs[:-win]) / win, 1e-8))[:x.size]
        gain = np.where(env > 0.02, np.clip(0.12 / env, 0.4, 3.0), 1.0)
        x = x * gain.astype(np.float32)
    else:
        rms = float(np.sqrt(np.mean(x * x)))
        if rms > 0.14:
            x = x * (0.12 / rms)
        elif 0.002 < rms < 0.04:
            x = x * min(3.5, 0.08 / rms)
    peak = float(np.max(np.abs(x)))
    if peak > 0.95:
        x = x * (0.95 / peak)
    return x.astype(np.float32, copy=False)


def _http_get_json(url: str, timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "AtcWhisper/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, body: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "AtcWhisper/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        try:
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}


def _try_remote_transcribe(raw_pcm: bytes, station: str, prompt: str, label: str = "", view: str = "") -> tuple[str, str, str] | None:
    """Offload transcription to REMOTE_STT_URL (e.g. GamingPC RTX GPU) if reachable."""
    global remote_down_until, remote_last_model
    if not REMOTE_STT_URL:
        return None
    now = time.monotonic()
    with remote_lock:
        if now < remote_down_until:
            return None
    parsed = urllib.parse.urlsplit(REMOTE_STT_URL)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        return None
    try:
        with socket.create_connection((host, port), timeout=0.6):
            pass
        headers = {
            "Content-Type": "application/octet-stream",
            "User-Agent": "AtcWhisperProxy/1.0",
            "X-Atc-Label": label,
            "X-Atc-View": view,
        }
        if prompt:
            headers["X-Atc-Prompt-B64"] = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            f"{REMOTE_STT_URL}/transcribe?station={station}",
            data=raw_pcm,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("ok"):
            rmodel = f"gpu:{res.get('model') or 'remote'}"
            with remote_lock:
                remote_last_model = rmodel
            return str(res.get("text") or ""), rmodel, str(res.get("clip_id") or "")
    except Exception as exc:
        with remote_lock:
            remote_down_until = time.monotonic() + 20.0
        print(f"[fallback] remote GPU STT unreachable ({exc}); using local {MODEL_NAME}", flush=True)
    return None


def _send_remote_label(clip_id: str, payload: dict[str, Any]) -> None:
    if not REMOTE_STT_URL or not clip_id:
        return
    def _post() -> None:
        try:
            body = json.dumps({**payload, "clip_id": clip_id}).encode("utf-8")
            req = urllib.request.Request(
                f"{REMOTE_STT_URL}/dataset/label",
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "AtcWhisperProxy/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0):
                pass
        except Exception:
            pass
    threading.Thread(target=_post, daemon=True, name="gpu-label-feedback").start()


def _transcribe_with_backend(raw_pcm: bytes, audio_f32: np.ndarray, station: str, label: str = "", view: str = "") -> tuple[str, str, str]:
    prompt = ""
    try:
        res = _http_get_json(f"{RADAR_URL}/api/atc/prompt?station={station}&view={urllib.parse.quote(view or '')}", timeout=3.0)
        prompt = str(res.get("prompt") or "")
    except Exception:
        pass
    remote = _try_remote_transcribe(raw_pcm, station, prompt, label=label, view=view)
    if remote is not None:
        return remote
    prepared = _prepare_audio(audio_f32)
    assert model is not None
    with model_lock:
        segments, _ = model.transcribe(
            prepared,
            language="en",
            beam_size=BEAM_SIZE,
            best_of=max(1, BEAM_SIZE),
            temperature=TEMPERATURES,
            repetition_penalty=REPETITION_PENALTY,
            no_repeat_ngram_size=NO_REPEAT_NGRAM_SIZE,
            compression_ratio_threshold=2.2,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
            hallucination_silence_threshold=1.5,
            initial_prompt=prompt or None,
            vad_filter=VAD_FILTER,
            vad_parameters={"min_silence_duration_ms": 350, "speech_pad_ms": 200} if VAD_FILTER else None,
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
    return text, MODEL_NAME, ""


def _transcribe(audio_f32: np.ndarray, station: str) -> str:
    raw = (np.clip(audio_f32, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
    return _transcribe_with_backend(raw, audio_f32, station)[0]


class StreamWorker(threading.Thread):
    def __init__(self, view_id: str, url: str) -> None:
        super().__init__(daemon=True, name=f"atc-{view_id}")
        self.view_id = view_id
        self.station = VIEW_TO_STATION.get(view_id, "sfo")
        self.url = url
        self.stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None

    def stop(self) -> None:
        self.stop_event.set()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def _set_status(self, state: str, error: str | None = None, last_text: str | None = None) -> None:
        with status_lock:
            cur = worker_status.setdefault(self.view_id, {})
            cur["state"] = state
            cur["url_set"] = bool(self.url)
            cur["updated_at"] = time.time()
            if error is not None:
                cur["error"] = error
            if last_text is not None:
                cur["last_text"] = last_text

    def run(self) -> None:
        while not self.stop_event.is_set():
            self._set_status("connecting", "")
            cmd = [
                "ffmpeg", "-loglevel", "error", "-reconnect", "1",
                "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                "-i", self.url,
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
            ]
            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as exc:
                self._set_status("error", str(exc)[:120])
                self.stop_event.wait(10.0)
                continue

            self._set_status("listening", "")
            buf: list[bytes] = []
            in_speech = False
            silence_sec = 0.0
            speech_sec = 0.0

            try:
                assert self._proc.stdout is not None
                while not self.stop_event.is_set():
                    raw = self._proc.stdout.read(CHUNK_BYTES)
                    if not raw or len(raw) < CHUNK_BYTES:
                        break
                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(samples * samples)))
                    if rms >= RMS_THRESHOLD:
                        if not in_speech:
                            in_speech = True
                            buf.clear()
                            speech_sec = 0.0
                        buf.append(raw)
                        speech_sec += CHUNK_SEC
                        silence_sec = 0.0
                    elif in_speech:
                        buf.append(raw)
                        silence_sec += CHUNK_SEC
                        speech_sec += CHUNK_SEC
                    if in_speech and (silence_sec >= SILENCE_HANG_SEC or speech_sec >= MAX_SPEECH_SEC):
                        if speech_sec >= MIN_SPEECH_SEC:
                            pcm = np.frombuffer(b"".join(buf), dtype=np.int16).astype(np.float32) / 32768.0
                            text = _transcribe(pcm, self.station)
                            if text and len(text) >= 4:
                                self._set_status("listening", "", text)
                                try:
                                    _http_post_json(
                                        f"{RADAR_URL}/api/atc/caption",
                                        {"view": self.view_id, "station": self.station, "text": text, "ts": time.time()},
                                    )
                                except Exception as exc:
                                    self._set_status("post_error", str(exc)[:120])
                        buf.clear()
                        in_speech = False
                        silence_sec = 0.0
                        speech_sec = 0.0
            finally:
                if self._proc and self._proc.poll() is None:
                    try:
                        self._proc.terminate()
                    except OSError:
                        pass
                try:
                    if self._proc:
                        self._proc.wait(timeout=2)
                except Exception:
                    pass
            if not self.stop_event.is_set():
                self._set_status("reconnecting")
                self.stop_event.wait(5.0)
        self._set_status("stopped")


def config_supervisor() -> None:
    workers: dict[str, StreamWorker] = {}
    while True:
        try:
            cfg = _http_get_json(f"{RADAR_URL}/api/atc/config", timeout=5.0)
            enabled = bool(cfg.get("enabled", True))
            streams = cfg.get("streams") or {}
            desired: dict[str, str] = {}
            if enabled:
                for vid, info in streams.items():
                    url = str((info or {}).get("url") or "").strip()
                    if url.startswith(("http://", "https://")) and vid in VIEW_TO_STATION:
                        desired[vid] = url
            # Stop removed or changed streams.
            for vid in list(workers.keys()):
                if vid not in desired or workers[vid].url != desired[vid]:
                    workers[vid].stop()
                    del workers[vid]
                    with status_lock:
                        worker_status.pop(vid, None)
            # Start newly configured streams.
            for vid, url in desired.items():
                if vid not in workers:
                    w = StreamWorker(vid, url)
                    workers[vid] = w
                    w.start()
        except Exception:
            pass
        time.sleep(15.0)


class HealthHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parsed.path in {"/", "/ui"}:
            try:
                with open(UI_HTML_PATH, "rb") as fh:
                    body = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self._send_json(404, {"error": "ui.html missing"})
            return
        if parsed.path == "/digest":
            from digest import generate_digest
            qs = urllib.parse.parse_qs(parsed.query)
            day = (qs.get("date") or [None])[0]
            try:
                res = generate_digest(
                    TRANSCRIPT_LOG, LOG_MAX_BACKUPS, target_date=day,
                    ollama_url=OLLAMA_URL, ollama_model=OLLAMA_MODEL, save_dir=DIGEST_DIR,
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)[:160]})
            return
        if parsed.path == "/clip":
            qs = urllib.parse.parse_qs(parsed.query)
            cid = str((qs.get("id") or [""])[0]).strip()
            if not REMOTE_STT_URL or not CLIP_ID_RE.match(cid):
                self._send_json(400, {"error": "invalid clip id"})
                return
            try:
                req = urllib.request.Request(f"{REMOTE_STT_URL}/clip/{cid}", headers={"User-Agent": "AtcWhisperProxy/1.0"})
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    wav = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(wav)
            except urllib.error.HTTPError as exc:
                self._send_json(exc.code, {"error": "clip unavailable"})
            except Exception as exc:
                self._send_json(502, {"error": str(exc)[:120]})
            return
        if parsed.path == "/transcripts":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["250"])[0])
            except ValueError:
                limit = 250
            try:
                min_conf = float((qs.get("min_conf") or ["0"])[0])
            except ValueError:
                min_conf = 0.0
            hr_raw = (qs.get("hour") or [""])[0].strip()
            try:
                hour_filter = int(hr_raw) if hr_raw != "" and 0 <= int(hr_raw) <= 23 else None
            except ValueError:
                hour_filter = None
            res = _query_logs(
                limit=limit,
                q=(qs.get("q") or [""])[0],
                label=(qs.get("label") or [""])[0],
                model_filter=(qs.get("model") or [""])[0],
                min_conf=min_conf,
                date_filter=(qs.get("date") or [""])[0],
                hour_filter=hour_filter,
                matched_only=(qs.get("matched") or ["0"])[0] == "1",
                alerts_only=(qs.get("alerts") or ["0"])[0] == "1",
                include_filtered=(qs.get("include_filtered") or ["0"])[0] == "1",
                include_gz=(qs.get("include_gz") or ["0"])[0] == "1",
            )
            self._send_json(200, res)
            return
        if parsed.path != "/health":
            self._send_json(404, {"error": "not found"})
            return
        with status_lock:
            payload = {
                "ok": model is not None,
                "model": tap_stats.get("last_model") or MODEL_NAME,
                "fallback_model": MODEL_NAME,
                "remote_stt_url": REMOTE_STT_URL or None,
                "beam_size": BEAM_SIZE,
                "vad_filter": VAD_FILTER,
                "radar_url": RADAR_URL,
                "workers": worker_status,
                "tap": dict(tap_stats),
            }
        self._send_json(200, payload)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/correction":
            if not REMOTE_STT_URL:
                self._send_json(503, {"error": "remote GPU unavailable"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > 8192:
                    self._send_json(400, {"error": "invalid body"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                cid = str(body.get("clip_id") or "").strip()
                txt_corr = " ".join(str(body.get("text") or "").strip().split())[:500]
                if not CLIP_ID_RE.match(cid) or not txt_corr:
                    self._send_json(400, {"error": "invalid clip_id or text"})
                    return
                res = _http_post_json(
                    f"{REMOTE_STT_URL}/dataset/correction",
                    {"clip_id": cid, "text": txt_corr, "orig_text": str(body.get("orig_text") or "")[:500]},
                    timeout=5.0,
                )
                self._send_json(200, {"ok": True, **res})
            except Exception as exc:
                self._send_json(502, {"error": str(exc)[:120]})
            return
        if parsed.path == "/digest/generate":
            from digest import generate_digest
            try:
                res = generate_digest(
                    TRANSCRIPT_LOG, LOG_MAX_BACKUPS, target_date=None,
                    ollama_url=OLLAMA_URL, ollama_model=OLLAMA_MODEL, save_dir=DIGEST_DIR,
                )
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)[:160]})
            return
        if parsed.path != "/transcribe":
            self._send_json(404, {"error": "not found"})
            return
        if model is None:
            self._send_json(503, {"error": "model loading"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "invalid content-length"})
            return
        # Cap at ~14s of 16kHz s16le mono (448 KB).
        if length < 3200 or length > 460000 or (length % 2 != 0):
            self._send_json(400, {"error": "invalid audio size"})
            return
        raw = self.rfile.read(length)
        qs = urllib.parse.parse_qs(parsed.query)
        view_id = (qs.get("view") or ["radar"])[0]
        if view_id not in VIEW_TO_STATION:
            view_id = "radar"
        station = (qs.get("station") or [VIEW_TO_STATION[view_id]])[0]
        if station not in {"sfo", "hnl"}:
            station = VIEW_TO_STATION[view_id]
        label = str((qs.get("label") or ["LIVE AUDIO"])[0])[:24]

        t0 = time.monotonic()
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        dur_s = round(pcm.size / SAMPLE_RATE, 2)
        peak_rms = round(float(np.sqrt(np.mean(pcm * pcm))), 4) if pcm.size else 0.0
        raw_text, used_model, clip_id = _transcribe_with_backend(raw, pcm, station, label=label, view=view_id)
        text, filtered_reason = _clean_transcript_with_reason(raw_text, station=station)
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))

        with status_lock:
            tap_stats["transcribe_count"] = int(tap_stats["transcribe_count"]) + 1
            if used_model.startswith("gpu:"):
                tap_stats["remote_count"] = int(tap_stats["remote_count"]) + 1
            else:
                tap_stats["local_count"] = int(tap_stats["local_count"]) + 1
            tap_stats["last_model"] = used_model
            if filtered_reason:
                tap_stats["filtered_count"] = int(tap_stats["filtered_count"]) + 1
            tap_stats["last_ms"] = elapsed_ms
            tap_stats["last_view"] = view_id
            tap_stats["last_ts"] = time.time()
            if text:
                tap_stats["last_text"] = text

        posted = False
        matched_callsign = None
        matched_phrase = None
        confidence = 0.0
        now_ts = time.time()
        if text:
            try:
                post_res = _http_post_json(
                    f"{RADAR_URL}/api/atc/caption",
                    {"view": view_id, "station": station, "text": text, "label": label, "ts": now_ts},
                )
                cap = post_res.get("caption") or {}
                matched_callsign = cap.get("matched_callsign")
                matched_phrase = cap.get("matched_phrase")
                confidence = float(cap.get("confidence") or 0.0)
                posted = True
            except Exception as exc:
                _append_transcript_log({
                    "ts": round(now_ts, 2), "view": view_id, "station": station, "label": label,
                    "model": used_model, "dur_s": dur_s, "peak_rms": peak_rms, "elapsed_ms": elapsed_ms,
                    "clip_id": clip_id or None,
                    "raw_text": raw_text, "text": text, "filtered": filtered_reason,
                    "post_error": str(exc)[:120],
                })
                self._send_json(502, {"ok": False, "text": text, "model": used_model, "elapsed_ms": elapsed_ms, "error": str(exc)[:120]})
                return
        _append_transcript_log({
            "ts": round(now_ts, 2), "view": view_id, "station": station, "label": label,
            "model": used_model, "dur_s": dur_s, "peak_rms": peak_rms, "elapsed_ms": elapsed_ms,
            "clip_id": clip_id or None,
            "raw_text": raw_text, "text": text, "filtered": filtered_reason,
            "matched_callsign": matched_callsign, "matched_phrase": matched_phrase, "confidence": confidence,
        })
        if clip_id:
            _send_remote_label(clip_id, {
                "matched_callsign": matched_callsign,
                "matched_phrase": matched_phrase,
                "confidence": confidence,
                "filtered": filtered_reason,
                "text": text,
            })
        self._send_json(200, {"ok": True, "text": text, "model": used_model, "filtered": filtered_reason, "posted": posted, "elapsed_ms": elapsed_ms})


def main() -> None:
    global model
    print(f"Loading faster-whisper '{MODEL_NAME}' (int8, threads={CPU_THREADS})...", flush=True)
    model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=CPU_THREADS)
    print("Model ready.", flush=True)
    threading.Thread(target=config_supervisor, daemon=True, name="cfg-supervisor").start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"ATC Whisper listening on :{PORT} (radar={RADAR_URL})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
