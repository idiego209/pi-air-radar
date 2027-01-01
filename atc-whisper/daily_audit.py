#!/usr/bin/env python3
"""Read-only daily/weekly ATC transcription quality & system health audit.

Prints a concise summary covering:
  - Call volume, match rate, conf=1.0, latency, and filter counts by model & feed
  - Prompt-echo leaks & recurring phraseology garble counts
  - Top unmatched airline/word+number hints (candidate telephony additions)
  - Alerts caught (go-arounds, holding, emergencies)
  - Optional GamingPC GPU/WAV dataset status & homelab container/memory health

Intended to run manually or via cron / scheduled task; never modifies models or configs.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import gzip
import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("TZ", "America/Los_Angeles"))
GARBLE_PATTERNS = {
    "clear_to": r"\bclear to (?:land|takeoff|take off|cross)\b",
    "descend_err": r"\b(?:decent and|distant and|listen and|design and|attend and|send and)\s+maintain\b",
    "maintain_rwy": r"\bmaintain\s+\d{1,2}[lr]\b",
    "tower_err": r"\b(?:contact power|power \d{3}|hour \d{3})\b",
    "ils_err": r"\b(?:the island|eyes approach|eyeless|island \d)\b",
    "lineup_err": r"\b(?:light up and wait|line up the way|out of wait|out of weight)\b",
    "hold_err": r"\b(?:whole short|old short|hold your echo|hold shirt)\b",
    "wind_err": r"\b(?:wind com|when calm|win calm|when com)\b",
    "wind_gust_rwy": r"\bwind\s+\d{3}[\s,]+(?:at\s+)?\d{1,3}[lLrR]?[\s,]+(?:coast\s+)?\d{2}[lLrR]\b",
    "norcal_err": r"\b(?:north cal|nor call|northcall|north coast parchment)\b",
    "fix_err": r"\b(?:axle|aqmul|axmal|surfer|bodega|dumbo|tie[- ]?dye|tide eye)\b",
    "non_ascii": r"[^\x00-\x7F]",
}
UNMATCHED_RE = re.compile(r"\b([A-Za-z]{3,14})\s+(\d{3,4})\b")
STOP_WORDS = {
    "runway", "heading", "maintain", "descend", "climb", "speed", "knots", "thousand",
    "hundred", "flight", "level", "squawk", "wind", "contact", "point", "cross", "above",
    "below", "turn", "left", "right", "cleared", "visual", "traffic", "miles", "mile",
    "short", "line", "wait", "approach", "tower", "ground", "departure", "from", "with",
    "after", "over", "altimeter", "good", "morning", "afternoon", "evening", "heavy",
    "united", "skywest", "southwest", "alaska", "american", "delta", "jetblue", "frontier",
    "hawaiian", "horizon", "spirit", "fedex", "lufthansa", "klm", "eva", "japan", "fiji",
    "southern", "aloha", "air", "airlines", "speedbird", "westjet", "korean", "omni",
    "navy", "force", "coast", "guard", "november", "niner", "reach", "skyhawk", "cessna",
    "frequency", "center", "number", "final", "base", "block", "and", "for", "the", "that",
    "this", "your", "have", "copy", "roger", "affirm", "unable", "wilco", "thank", "thanks",
}
ALERT_RE = re.compile(
    r"\b(mayday|pan[\s-]+pan|declar(?:e|ing)\s+(?:an\s+)?emergency|squawk\s+7700|"
    r"go[\s-]+around|going\s+around|missed\s+approach|enter\s+holding|holding\s+pattern)\b",
    re.IGNORECASE,
)


def _iter_rows(log_path: Path, max_backups: int, start_day: str, end_day: str):
    files: list[Path] = []
    for i in range(max_backups, 0, -1):
        gz = log_path.parent / f"{log_path.name}.{i}.gz"
        if gz.exists():
            files.append(gz)
    if log_path.exists():
        files.append(log_path)
    for fp in files:
        opener = (lambda p: gzip.open(p, "rt", encoding="utf-8", errors="ignore")) if fp.suffix == ".gz" else (lambda p: open(p, "r", encoding="utf-8", errors="ignore"))
        try:
            with opener(fp) as fh:
                for ln in fh:
                    if not ln.strip():
                        continue
                    try:
                        r = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    ts = float(r.get("ts") or 0)
                    if not ts:
                        continue
                    day = datetime.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
                    if start_day <= day <= end_day:
                        yield day, r
        except OSError:
            continue


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default="/home/diego/atc-whisper/logs/transcripts.jsonl")
    ap.add_argument("--max-backups", type=int, default=100)
    ap.add_argument("--days", type=int, default=1, help="Number of trailing local days ending yesterday (use 0 for today only)")
    ap.add_argument("--gpu-url", default="http://192.168.1.230:8091")
    ap.add_argument("--out", default="", help="Optional output file path to write report")
    args = ap.parse_args()

    today = datetime.datetime.now(TZ).date()
    if args.days <= 0:
        start_day = end_day = today.strftime("%Y-%m-%d")
    else:
        end_d = today - datetime.timedelta(days=1)
        start_d = end_d - datetime.timedelta(days=args.days - 1)
        start_day, end_day = start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d")

    by_mod: dict[str, dict] = collections.defaultdict(lambda: {"ok": 0, "flt": collections.Counter(), "mat": 0, "c1": 0, "ms": [], "cap8": 0})
    by_feed: dict[str, list] = collections.defaultdict(lambda: [0, 0, []])
    garbles = collections.Counter()
    hints = collections.Counter()
    alerts: list[str] = []
    feed_last: dict[str, float] = {}
    compiled_garbles = {k: re.compile(v, re.IGNORECASE) for k, v in GARBLE_PATTERNS.items()}

    for _day, r in _iter_rows(Path(args.log), args.max_backups, start_day, end_day):
        lbl = str(r.get("label") or r.get("view") or "ATC").upper()
        mod = str(r.get("model") or "unknown")
        ts = float(r.get("ts") or 0)
        if ts > feed_last.get(lbl, 0.0):
            feed_last[lbl] = ts
        sm = by_mod[mod]
        if r.get("filtered"):
            sm["flt"][str(r["filtered"])] += 1
            continue
        sm["ok"] += 1
        if r.get("elapsed_ms") is not None:
            sm["ms"].append(int(r["elapsed_ms"]))
            by_feed[lbl][2].append(int(r["elapsed_ms"]))
        by_feed[lbl][0] += 1
        if float(r.get("dur_s") or 0) >= 7.9:
            sm["cap8"] += 1
        txt = str(r.get("text") or "")
        if r.get("matched_callsign"):
            sm["mat"] += 1
            by_feed[lbl][1] += 1
            if float(r.get("confidence") or 0) >= 0.95:
                sm["c1"] += 1
        else:
            for m in UNMATCHED_RE.finditer(txt):
                w = m.group(1).lower()
                if w not in STOP_WORDS:
                    hints[w] += 1
        for gname, rx in compiled_garbles.items():
            if rx.search(txt):
                garbles[gname] += 1
        if ALERT_RE.search(txt):
            tstr = datetime.datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M")
            alerts.append(f"  {tstr} [{lbl}] {r.get('matched_callsign') or '-'}: {txt[:100]}")

    lines: list[str] = []
    lines.append(f"=== ATC AUDIT ({start_day} .. {end_day}) ===")
    for mod, s in sorted(by_mod.items()):
        if s["ok"] == 0 and not s["flt"]:
            continue
        ms = sorted(s["ms"])
        p50 = ms[len(ms) // 2] if ms else None
        mpct = round(100.0 * s["mat"] / max(s["ok"], 1), 1)
        c1pct = round(100.0 * s["c1"] / max(s["ok"], 1), 1)
        cpct = round(100.0 * s["cap8"] / max(s["ok"], 1), 1)
        lines.append(f"  MODEL {mod:20s} | ok={s['ok']:5d} match={mpct:4.1f}% c1={c1pct:4.1f}% p50={p50}ms cap>=7.9s={cpct:4.1f}% flt={dict(s['flt'])}")

    lines.append("  BY FEED:")
    for lbl, (tot, mat, ms) in sorted(by_feed.items()):
        ms.sort()
        p50 = ms[len(ms) // 2] if ms else None
        lines.append(f"    {lbl:8s}: ok={tot:5d} match={100.0*mat/max(tot,1):4.1f}% p50={p50}ms")

    if garbles:
        lines.append(f"  GARBLES: {dict(garbles.most_common(12))}")
    if hints:
        lines.append(f"  UNMATCHED HINTS: {hints.most_common(12)}")
    lines.append(f"  ALERTS ({len(alerts)}):")
    for a in alerts[-8:]:
        lines.append(a)

    if args.gpu_url:
        try:
            st = json.loads(urllib.request.urlopen(f"{args.gpu_url.rstrip('/')}/dataset/stats", timeout=3).read().decode())
            lines.append(f"  GPU DATASET: {st.get('clips')} clips ({st.get('labeled')} labeled) | {st.get('size_mb')}/{st.get('max_mb')} MB | days={st.get('days')}")
        except Exception as exc:
            lines.append(f"  GPU DATASET: unreachable ({exc})")

    try:
        out = subprocess.check_output(["bash", "-c", "uptime | sed 's/.*load average/load average/'; free -h | awk '/Mem:/{print \"RAM avail: \"$7}'"], text=True).strip()
        lines.append("  HOMELAB: " + " | ".join(ln.strip() for ln in out.splitlines()))
    except Exception:
        pass
    report = "\n".join(lines) + "\n"
    print(report, end="")
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(report, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
