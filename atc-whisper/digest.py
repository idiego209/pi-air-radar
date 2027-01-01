"""Daily ATC operations digest generator (zero external dependencies).

Reads active JSONL + rotated .gz archives, computes deterministic airfield stats
(busiest hour, feed breakdown, heavy/international flights, runways/flow, alerts,
and unmatched airline alias hints), and optionally asks an Ollama LLM endpoint
for a concise natural-language briefing — falling back cleanly to a deterministic
narrative when no LLM is reachable.
"""

from __future__ import annotations

import collections
import datetime
import gzip
import json
import os
import re
import urllib.request
from typing import Any
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo(os.environ.get("TZ", "America/Los_Angeles"))
HEAVY_INTL_PREFIXES = {
    "AFR": "Air France",
    "DLH": "Lufthansa",
    "EVA": "EVA Air",
    "JAL": "Japan Airlines",
    "ANA": "All Nippon",
    "KLM": "KLM",
    "CPA": "Cathay Pacific",
    "UAE": "Emirates",
    "QFA": "Qantas",
    "ANZ": "Air New Zealand",
    "SIA": "Singapore",
    "BAW": "British Airways",
    "CAL": "China Airlines",
    "KAL": "Korean Air",
    "AAR": "Asiana",
    "FJI": "Fiji Airways",
    "OAE": "Omni Air",
    "ATN": "Air Transport",
    "FDX": "FedEx",
    "UPS": "UPS",
    "GTI": "Atlas Air",
}
RUNWAY_RE = re.compile(
    r"\b(?:runway|rwy|ils|visual)\s+(?:for\s+|to\s+)?(?:the\s+)?(28|10|0?1|19|0?8|26|22|0?4)\s*[- ]?\s*(left|right|l|r)?\b",
    re.IGNORECASE,
)
ALERT_PATTERNS = [
    ("emergency", re.compile(r"\b(mayday|pan[\s-]+pan|declar(?:e|ing)\s+(?:an\s+)?emergency|emergency\s+equipment|fire\s+on\s+board|engine\s+failure|squawk\s+7700|bird\s+strike)\b", re.IGNORECASE)),
    ("go_around", re.compile(r"\b(go[\s-]+around|going\s+around|missed\s+approach|execute\s+missed|on\s+the\s+go)\b", re.IGNORECASE)),
    ("hold", re.compile(r"\b(enter\s+holding|holding\s+pattern|expect\s+further\s+clearance)\b", re.IGNORECASE)),
]
UNMATCHED_HINT_RE = re.compile(r"\b([A-Za-z]{3,14})\s+(\d{3,4})\b")
STOP_HINT_WORDS = {
    "runway", "heading", "maintain", "descend", "climb", "speed", "knots", "thousand",
    "hundred", "flight", "level", "squawk", "wind", "contact", "point", "cross", "above",
    "below", "turn", "left", "right", "cleared", "visual", "traffic", "miles", "mile",
    "short", "line", "wait", "approach", "tower", "ground", "departure", "from", "with",
    "after", "over", "altimeter", "good", "morning", "afternoon", "evening", "heavy",
    "united", "skywest", "southwest", "alaska", "american", "delta", "jetblue", "frontier",
    "hawaiian", "horizon", "spirit", "fedex", "lufthansa", "klm", "eva", "japan",
    "southern", "aloha", "air", "airlines", "speedbird", "westjet", "korean", "fiji",
    "navy", "force", "coast", "guard", "november", "niner", "reach", "skyhawk", "cessna",
}


def today_local() -> str:
    return datetime.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")


def _load_rows_for_date(log_path: str, max_backups: int, target_date: str) -> list[dict[str, Any]]:
    files: list[str] = []
    parent = os.path.dirname(log_path) or "."
    base = os.path.basename(log_path)
    for i in range(max_backups, 0, -1):
        gzp = os.path.join(parent, f"{base}.{i}.gz")
        if os.path.exists(gzp):
            files.append(gzp)
    if os.path.exists(log_path):
        files.append(log_path)
    rows: list[dict[str, Any]] = []
    for p in files:
        try:
            opener = (lambda path: gzip.open(path, "rt", encoding="utf-8", errors="ignore")) if p.endswith(".gz") else (lambda path: open(path, "r", encoding="utf-8", errors="ignore"))
            with opener(p) as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    try:
                        r = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    ts = r.get("ts")
                    if not ts:
                        continue
                    day = datetime.datetime.fromtimestamp(float(ts), LOCAL_TZ).strftime("%Y-%m-%d")
                    if day == target_date:
                        rows.append(r)
        except OSError:
            continue
    return rows


def _flow_from_counts(station: str, counts: collections.Counter[str]) -> str:
    if not counts:
        return "UNKNOWN"
    if station == "hnl":
        trade = sum(v for k, v in counts.items() if k.startswith(("08", "04")))
        kona = sum(v for k, v in counts.items() if k.startswith(("26", "22")))
        return "KONA WIND" if kona > trade else "TRADEWINDS"
    west = sum(v for k, v in counts.items() if k.startswith(("28", "01")))
    se = sum(v for k, v in counts.items() if k.startswith(("19", "10")))
    return "SE FLOW" if se > west else "WEST FLOW"


def _deterministic_narrative(stats: dict[str, Any]) -> str:
    ok = stats["ok_clips"]
    if ok == 0:
        return f"No transcribed radio calls were recorded yet for {stats['date']}."
    parts = [
        f"Logged {ok:,} transcribed calls across SFO & HNL on {stats['date']} "
        f"({stats['match_pct']}% matched to live ADS-B callsigns, {stats['p50_ms']} ms median latency)."
    ]
    bh = stats.get("busiest_hour")
    if bh and bh["count"] > 0:
        parts.append(f"Peak traffic hit {bh['hour']:02d}:00 PT with {bh['count']} calls.")
    sfo_rw = stats["runways"]["sfo"]
    hnl_rw = stats["runways"]["hnl"]
    flow_bits = []
    if sfo_rw["top"]:
        flow_bits.append(f"SFO ran {sfo_rw['flow']} ({'/'.join(k for k, _ in sfo_rw['top'][:2])})")
    if hnl_rw["top"]:
        flow_bits.append(f"HNL ran {hnl_rw['flow']} ({'/'.join(k for k, _ in hnl_rw['top'][:2])})")
    if flow_bits:
        parts.append("; ".join(flow_bits) + ".")
    heavies = stats.get("notable_heavies") or []
    if heavies:
        sample = ", ".join(h["callsign"] for h in heavies[:5])
        parts.append(f"Notable heavy/international flights heard: {sample}.")
    alerts = stats.get("alerts") or []
    if alerts:
        go_arounds = [a for a in alerts if a.get("kind") == "go_around"]
        emerg = [a for a in alerts if a.get("kind") == "emergency"]
        summary_bits = []
        if emerg:
            summary_bits.append(f"{len(emerg)} emergency")
        if go_arounds:
            ga_cs = ", ".join(f"{a['callsign']} ({a['time'][:5]})" if a.get("callsign") else a["time"][:5] for a in go_arounds[:5])
            summary_bits.append(f"{len(go_arounds)} go-around(s): {ga_cs}")
        other = len(alerts) - len(emerg) - len(go_arounds)
        if other > 0:
            summary_bits.append(f"{other} holding")
        parts.append("Flagged " + "; ".join(summary_bits) + ".")
    else:
        parts.append("No go-arounds or emergencies were flagged.")
    return " ".join(parts)


def _try_ollama_narrative(stats: dict[str, Any], ollama_url: str, ollama_model: str) -> str | None:
    if not ollama_url or not ollama_model:
        return None
    compact = {
        "date": stats["date"],
        "ok_clips": stats["ok_clips"],
        "match_pct": stats["match_pct"],
        "p50_ms": stats["p50_ms"],
        "by_label": stats["by_label"],
        "busiest_hour": stats["busiest_hour"],
        "runways": stats["runways"],
        "top_callsigns": stats["top_callsigns"][:8],
        "notable_heavies": stats["notable_heavies"][:8],
        "alerts": stats["alerts"][:6],
    }
    prompt = (
        "Write a crisp 3-4 sentence air traffic operations daily briefing based strictly on this JSON. "
        "Do NOT invent any numbers, callsigns, or events not in the JSON.\n\n"
        + json.dumps(compact)
    )
    payload = json.dumps({
        "model": ollama_model,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": 180},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            f"{ollama_url.rstrip('/')}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=18.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        txt = str(data.get("response") or "").strip()
        return txt if len(txt) >= 30 else None
    except Exception:
        return None


def generate_digest(
    log_path: str,
    max_backups: int,
    target_date: str | None = None,
    ollama_url: str = "",
    ollama_model: str = "",
    save_dir: str = "",
) -> dict[str, Any]:
    day = target_date or today_local()
    rows = _load_rows_for_date(log_path, max_backups, day)
    hourly = [0] * 24
    by_label: dict[str, dict[str, int]] = {}
    cs_counts: collections.Counter[str] = collections.Counter()
    airline_counts: collections.Counter[str] = collections.Counter()
    heavy_counts: collections.Counter[str] = collections.Counter()
    rw_counts = {"sfo": collections.Counter(), "hnl": collections.Counter()}
    unmatched_hints: collections.Counter[str] = collections.Counter()
    alerts: list[dict[str, Any]] = []
    latencies: list[int] = []
    ok_clips = 0
    matched_clips = 0
    gpu_clips = 0
    cpu_clips = 0

    for r in rows:
        model = str(r.get("model") or "")
        if model.startswith("gpu:"):
            gpu_clips += 1
        else:
            cpu_clips += 1
        if r.get("filtered"):
            continue
        ok_clips += 1
        lbl = str(r.get("label") or r.get("view") or "ATC")
        st = "hnl" if "HNL" in lbl.upper() or r.get("station") == "hnl" else "sfo"
        bucket = by_label.setdefault(lbl, {"ok": 0, "matched": 0})
        bucket["ok"] += 1
        ts = float(r.get("ts") or 0)
        hr = datetime.datetime.fromtimestamp(ts, LOCAL_TZ).hour
        hourly[hr] += 1
        if r.get("elapsed_ms") is not None:
            latencies.append(int(r["elapsed_ms"]))
        txt = str(r.get("text") or "")
        cs = str(r.get("matched_callsign") or "").upper()
        if cs:
            matched_clips += 1
            bucket["matched"] += 1
            cs_counts[cs] += 1
            pref = cs[:3]
            if pref.isalpha():
                airline_counts[pref] += 1
                if pref in HEAVY_INTL_PREFIXES:
                    heavy_counts[cs] += 1
        else:
            for m in UNMATCHED_HINT_RE.finditer(txt):
                w = m.group(1).lower()
                if w not in STOP_HINT_WORDS:
                    unmatched_hints[f"{w} {m.group(2)}"] += 1
        for m in RUNWAY_RE.finditer(txt):
            num = m.group(1).zfill(2)
            sr = (m.group(2) or "").lower()
            side = "L" if sr in {"l", "left"} else ("R" if sr in {"r", "right"} else "")
            rw_counts[st][f"{num}{side}"] += 1
        for kind, rx in ALERT_PATTERNS:
            if rx.search(txt):
                alerts.append({
                    "kind": kind,
                    "time": datetime.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%H:%M:%S"),
                    "label": lbl,
                    "callsign": cs or None,
                    "clip_id": r.get("clip_id") or None,
                    "text": txt,
                })
                break

    latencies.sort()
    best_hr = max(range(24), key=lambda h: hourly[h]) if ok_clips else 0
    by_label_out = {
        k: {**v, "match_pct": round(100.0 * v["matched"] / v["ok"], 1) if v["ok"] else 0.0}
        for k, v in sorted(by_label.items())
    }
    notable_heavies = [
        {"callsign": cs, "airline": HEAVY_INTL_PREFIXES.get(cs[:3], cs[:3]), "calls": cnt}
        for cs, cnt in heavy_counts.most_common(12)
    ]
    digest: dict[str, Any] = {
        "date": day,
        "generated_at": datetime.datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
        "total_rows": len(rows),
        "ok_clips": ok_clips,
        "matched_clips": matched_clips,
        "match_pct": round(100.0 * matched_clips / ok_clips, 1) if ok_clips else 0.0,
        "p50_ms": latencies[len(latencies) // 2] if latencies else None,
        "gpu_clips": gpu_clips,
        "cpu_clips": cpu_clips,
        "by_label": by_label_out,
        "hourly": hourly,
        "busiest_hour": {"hour": best_hr, "count": hourly[best_hr]},
        "top_callsigns": cs_counts.most_common(12),
        "top_airlines": airline_counts.most_common(10),
        "notable_heavies": notable_heavies,
        "runways": {
            "sfo": {"flow": _flow_from_counts("sfo", rw_counts["sfo"]), "top": rw_counts["sfo"].most_common(4)},
            "hnl": {"flow": _flow_from_counts("hnl", rw_counts["hnl"]), "top": rw_counts["hnl"].most_common(4)},
        },
        "alerts": alerts[-25:],
        "alias_candidates": unmatched_hints.most_common(10),
    }
    llm_text = _try_ollama_narrative(digest, ollama_url, ollama_model)
    digest["narrative_source"] = f"ollama:{ollama_model}" if llm_text else "stats"
    digest["narrative"] = llm_text or _deterministic_narrative(digest)

    if save_dir:
        os.makedirs(save_dir, exist_ok=True)
        out_path = os.path.join(save_dir, f"{day}.json")
        tmp = f"{out_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(digest, fh, indent=2)
        os.replace(tmp, out_path)
    return digest
