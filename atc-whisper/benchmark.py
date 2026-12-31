"""Benchmark Whisper models on real saved ATC WAV clips (runs on GamingPC GPU).

Usage:
  C:\\atc-whisper\\.venv\\Scripts\\python.exe C:\\atc-whisper\\benchmark.py --models base.en small.en large-v3-turbo --limit 25
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import wave
from pathlib import Path
from typing import Any


def _add_nvidia_dll_dirs() -> None:
    if sys.platform != "win32":
        return
    venv_root = Path(sys.executable).resolve().parent.parent
    sp = venv_root / "Lib" / "site-packages"
    for sub in (sp / "nvidia" / "cublas" / "bin", sp / "nvidia" / "cudnn" / "bin", sp / "nvidia" / "cuda_runtime" / "bin"):
        if sub.is_dir():
            try:
                os.add_dll_directory(str(sub))
            except OSError:
                pass
            os.environ["PATH"] = str(sub) + os.pathsep + os.environ.get("PATH", "")


_add_nvidia_dll_dirs()

import numpy as np  # noqa: E402
from faster_whisper import WhisperModel  # noqa: E402

RUNWAY_RE = re.compile(r"\b(?:runway|rwy|ils|visual)\s+(?:for\s+|to\s+)?(?:the\s+)?(28|10|0?1|19|0?8|26|22|0?4)\s*[- ]?\s*(left|right|l|r)?\b", re.IGNORECASE)
WORD_RE = re.compile(r"[a-z0-9]+")


def _load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    x = x - float(np.mean(x))
    rms = float(np.sqrt(np.mean(x * x)))
    if rms > 0.14:
        x = x * (0.12 / rms)
    elif 0.002 < rms < 0.04:
        x = x * min(3.5, 0.08 / rms)
    peak = float(np.max(np.abs(x)))
    if peak > 0.95:
        x = x * (0.95 / peak)
    return x.astype(np.float32, copy=False)


def _has_repeat_loop(text: str) -> bool:
    words = WORD_RE.findall((text or "").lower())
    run = 1
    for i in range(1, len(words)):
        if words[i] == words[i - 1]:
            run += 1
            if run >= 4:
                return True
        else:
            run = 1
    return False


def _load_dataset(dataset_dir: Path, limit: int) -> list[dict[str, Any]]:
    manifest = dataset_dir / "manifest.jsonl"
    labels_file = dataset_dir / "labels.jsonl"
    labels: dict[str, dict[str, Any]] = {}
    if labels_file.exists():
        for ln in labels_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                d = json.loads(ln)
                labels[str(d["clip_id"])] = d
            except Exception:
                continue
    rows: list[dict[str, Any]] = []
    if not manifest.exists():
        return rows
    for ln in manifest.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except Exception:
            continue
        wav_path = dataset_dir / str(r.get("wav_rel") or "")
        if not wav_path.is_file():
            continue
        lbl = labels.get(str(r.get("clip_id")), {})
        r["label_info"] = lbl
        r["wav_path"] = str(wav_path)
        rows.append(r)
    # Prioritize clips that have verified live ADS-B callsign matches.
    rows.sort(key=lambda r: (0 if r["label_info"].get("confidence") == 1.0 else (1 if r["label_info"].get("matched_callsign") else 2), -float(r.get("ts") or 0)))
    return rows[:limit]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=r"C:\atc-whisper\dataset")
    ap.add_argument("--models", nargs="+", default=["base.en", "small.en", "large-v3-turbo"])
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute-type", default="float16")
    ap.add_argument("--beam-size", type=int, default=3)
    args = ap.parse_args()

    ds_dir = Path(args.dataset)
    clips = _load_dataset(ds_dir, args.limit)
    if not clips:
        print("No WAV clips found yet in", ds_dir)
        return 1
    print(f"Benchmarking {len(args.models)} model(s) on {len(clips)} real ATC clip(s)...")

    loaded = [(c, _load_wav(Path(c["wav_path"]))) for c in clips]
    summary: list[dict[str, Any]] = []
    per_clip: dict[str, dict[str, str]] = {c["clip_id"]: {"ref_cs": str(c["label_info"].get("matched_callsign") or "")} for c in clips}

    for mname in args.models:
        t_load = time.monotonic()
        model = WhisperModel(mname, device=args.device, compute_type=args.compute_type)
        # Warmup
        list(model.transcribe(np.zeros(16000, dtype=np.float32), language="en", beam_size=1)[0])
        load_s = round(time.monotonic() - t_load, 2)

        times: list[int] = []
        cs_hits = 0
        cs_total = 0
        rw_hits = 0
        loops = 0
        for c, audio in loaded:
            t0 = time.monotonic()
            segs, _ = model.transcribe(
                audio,
                language="en",
                beam_size=args.beam_size,
                best_of=args.beam_size,
                temperature=0.0,
                repetition_penalty=1.18,
                no_repeat_ngram_size=3,
                compression_ratio_threshold=2.2,
                log_prob_threshold=-1.0,
                no_speech_threshold=0.6,
                hallucination_silence_threshold=1.5,
                initial_prompt=c.get("prompt") or None,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 350, "speech_pad_ms": 200},
                condition_on_previous_text=False,
            )
            txt = " ".join(s.text.strip() for s in segs).strip()
            ms = int(round((time.monotonic() - t0) * 1000))
            times.append(ms)
            per_clip[c["clip_id"]][mname] = txt
            if _has_repeat_loop(txt):
                loops += 1
            if RUNWAY_RE.search(txt):
                rw_hits += 1
            ref_cs = str(c["label_info"].get("matched_callsign") or "")
            if ref_cs:
                cs_total += 1
                num_m = re.search(r"(\d{1,4}[A-Z]?)$", ref_cs)
                if num_m and num_m.group(1).lower() in txt.lower():
                    cs_hits += 1
        times.sort()
        row = {
            "model": mname,
            "load_s": load_s,
            "clips": len(loaded),
            "p50_ms": times[len(times) // 2],
            "avg_ms": round(sum(times) / len(times)),
            "max_ms": times[-1],
            "cs_num_recall_pct": round(100.0 * cs_hits / cs_total, 1) if cs_total else None,
            "cs_hits": f"{cs_hits}/{cs_total}",
            "runway_mentions": rw_hits,
            "repeat_loops": loops,
        }
        summary.append(row)
        print(f"  {mname:16s} | p50={row['p50_ms']:4d}ms avg={row['avg_ms']:4d}ms | cs={row['cs_hits']} ({row['cs_num_recall_pct']}%) | rwy={rw_hits} | loops={loops}")
        del model

    out_path = ds_dir / "benchmark_latest.json"
    out_path.write_text(json.dumps({"summary": summary, "clips": per_clip}, indent=2), encoding="utf-8")
    print(f"Saved report -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
