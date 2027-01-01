"""Build high-agreement Whisper large-v3 teacher pseudo-labels for LoRA fine-tuning.

Runs faster-whisper large-v3 BOTH with and without initial_prompt on saved ATC
WAV clips (strictly holding out benchmark_100_v3_vs_turbo.json clips so eval
stays leak-free), then keeps only clips where:
  1. v3+prompt and v3_noprompt strongly agree (difflib ratio >= --min-sim),
     eliminating prompt-echo hallucinations.
  2. Duration is clean (1.5s - 9.0s), zero repeat loops, zero prompt echo.
  3. Text contains genuine ATC phraseology (and/or a callsign whose digits
     independently appeared without prompt).

Saves:
  <dataset>/finetune_v3/train.jsonl
  <dataset>/finetune_v3/val.jsonl
  <dataset>/finetune_v3/teacher_cache.jsonl (resumable cache)
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import wave
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


def _add_nvidia_dll_dirs() -> None:
    if sys.platform != "win32":
        return
    venv_root = Path(sys.executable).resolve().parent.parent
    sp = venv_root / "Lib" / "site-packages"
    for sub in (
        sp / "nvidia" / "cublas" / "bin",
        sp / "nvidia" / "cudnn" / "bin",
        sp / "nvidia" / "cuda_runtime" / "bin",
    ):
        if sub.is_dir():
            try:
                os.add_dll_directory(str(sub))
            except OSError:
                pass
            os.environ["PATH"] = str(sub) + os.pathsep + os.environ.get("PATH", "")


_add_nvidia_dll_dirs()

import numpy as np  # noqa: E402
from faster_whisper import WhisperModel  # noqa: E402

WORD_RE = re.compile(r"[a-z0-9]+")
CALLSIGN_LIKE_RE = re.compile(
    r"\b(?:united|delta|american|alaska|southwest|skywest|hawaiian|jetblue|fedex|ups|"
    r"lufthansa|singapore|all nippon|eva|korean|air|horizon|envoy|flexjet|netjets|"
    r"speedbird|cathay|qantas|asiana|dynasty|westjet|aeromexico|volaris|atlas)\s+\d{1,4}\b",
    re.IGNORECASE,
)
ATC_WORD_RE = re.compile(
    r"\b(?:cleared|land|takeoff|hold|short|heading|turn|left|right|descend|climb|"
    r"maintain|contact|tower|approach|departure|norcal|center|ground|roger|wilco|"
    r"affirm|unable|wind|altimeter|gust|visual|ils|runway|taxi|cross|position|"
    r"traffic|feet|knots|miles|final|base|downwind|go around|going around|missed|"
    r"ident|squawk|heavy|super|line up|wait|speed|reduce|direct|expedite|frequency|"
    r"good day|aloha|radar|vector|vectors|separation|caution|wake|turbulence)\b",
    re.IGNORECASE,
)
RUNWAY_CODE_RE = re.compile(r"\b(?:28|10|0?1|19|0?8|26|22|0?4)[lLrR]?\b")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (s or "").lower())).strip()


def _sim(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def _has_loop(text: str) -> bool:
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


def _is_echo(text: str) -> bool:
    return len(CALLSIGN_LIKE_RE.findall(text)) >= 3 and len(ATC_WORD_RE.findall(text)) == 0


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


def _passes_quality(
    v3_p: str,
    v3_np: str,
    ref_cs: str,
    min_sim: float,
) -> tuple[bool, float, str]:
    if not v3_p or not v3_np:
        return False, 0.0, "empty"
    if len(v3_p) < 16 or len(v3_np) < 12:
        return False, 0.0, "too_short"
    if _has_loop(v3_p) or _has_loop(v3_np):
        return False, 0.0, "repeat_loop"
    if _is_echo(v3_p) or _is_echo(v3_np):
        return False, 0.0, "prompt_echo"
    s = _sim(v3_p, v3_np)
    if s < min_sim:
        return False, s, "low_agreement"
    atc_hits = len(ATC_WORD_RE.findall(v3_p))
    if atc_hits >= 2:
        return True, s, "ok_atc2"
    if atc_hits >= 1 and ref_cs:
        num_m = re.search(r"(\d{1,4}[A-Z]?)$", ref_cs)
        if num_m and num_m.group(1).lower() in v3_np.lower():
            return True, s, "ok_cs_np"
    if atc_hits >= 1 and RUNWAY_CODE_RE.search(v3_p):
        return True, s, "ok_atc_rwy"
    return False, s, "weak_atc_content"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=r"C:\atc-whisper\dataset")
    ap.add_argument("--teacher-model", default="large-v3")
    ap.add_argument("--scan-limit", type=int, default=2400)
    ap.add_argument("--target-clips", type=int, default=1200)
    ap.add_argument("--min-sim", type=float, default=0.82)
    ap.add_argument("--val-frac", type=float, default=0.1)
    ap.add_argument("--beam-size", type=int, default=2)
    args = ap.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    ds = Path(args.dataset)
    out_dir = ds / "finetune_v3"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / "teacher_cache.jsonl"

    holdout_ids: set[str] = set()
    bench_path = ds / "benchmark_100_v3_vs_turbo.json"
    if bench_path.exists():
        bd = json.loads(bench_path.read_text(encoding="utf-8"))
        holdout_ids = set(bd.get("clips", {}).keys())
    print(f"Holdout benchmark clips excluded: {len(holdout_ids)}", flush=True)

    labels: dict[str, dict[str, Any]] = {}
    lbl_path = ds / "labels.jsonl"
    if lbl_path.exists():
        for ln in lbl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                d = json.loads(ln)
                labels[str(d["clip_id"])] = d
            except Exception:
                continue

    candidates: list[dict[str, Any]] = []
    for ln in (ds / "manifest.jsonl").read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except Exception:
            continue
        cid = str(r.get("clip_id") or "")
        if not cid or cid in holdout_ids:
            continue
        dur = float(r.get("dur_s") or 0.0)
        if not (1.5 <= dur <= 9.0):
            continue
        lbl = labels.get(cid, {})
        if lbl.get("filtered"):
            continue
        turbo_txt = str(lbl.get("text") or r.get("text") or "").strip()
        if len(turbo_txt) < 16 or _has_loop(turbo_txt) or _is_echo(turbo_txt):
            continue
        if len(ATC_WORD_RE.findall(turbo_txt)) < 1:
            continue
        wav_path = ds / str(r.get("wav_rel") or "")
        if not wav_path.is_file():
            continue
        r["label_info"] = lbl
        r["wav_path"] = str(wav_path)
        candidates.append(r)

    # Stratify evenly across stations/feeds so SFO & HNL are balanced.
    by_label: dict[str, list[dict[str, Any]]] = {}
    rng = random.Random(1234)
    for r in candidates:
        k = str(r.get("label") or r.get("station") or "UNK")
        by_label.setdefault(k, []).append(r)
    for k in by_label:
        rng.shuffle(by_label[k])
    interleaved: list[dict[str, Any]] = []
    keys = sorted(by_label.keys())
    idx = 0
    while len(interleaved) < len(candidates):
        added = False
        for k in keys:
            if idx < len(by_label[k]):
                interleaved.append(by_label[k][idx])
                added = True
        if not added:
            break
        idx += 1

    print(f"Eligible pool: {len(candidates)} across { {k: len(v) for k, v in by_label.items()} }", flush=True)
    pool = interleaved[: args.scan_limit]

    cache: dict[str, dict[str, Any]] = {}
    if cache_path.exists():
        for ln in cache_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                d = json.loads(ln)
                cache[str(d["clip_id"])] = d
            except Exception:
                continue
    print(f"Loaded {len(cache)} cached teacher rows", flush=True)

    need = [r for r in pool if str(r["clip_id"]) not in cache]
    if need:
        print(f"Loading teacher '{args.teacher_model}' (cuda, float16)...", flush=True)
        model = WhisperModel(args.teacher_model, device="cuda", compute_type="float16")
        list(model.transcribe(np.zeros(16000, dtype=np.float32), language="en", beam_size=1)[0])
        t_start = time.monotonic()
        accepted_so_far = 0
        for cid, d in cache.items():
            if d.get("accepted"):
                accepted_so_far += 1

        with open(cache_path, "a", encoding="utf-8") as cf:
            for i, r in enumerate(need, 1):
                if accepted_so_far >= args.target_clips:
                    print(f"Reached target_clips={args.target_clips}, stopping early.", flush=True)
                    break
                cid = str(r["clip_id"])
                audio = _load_wav(Path(r["wav_path"]))
                kw = dict(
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
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 350, "speech_pad_ms": 200},
                    condition_on_previous_text=False,
                )
                segs_p, _ = model.transcribe(audio, initial_prompt=r.get("prompt") or None, **kw)
                v3_p = " ".join(s.text.strip() for s in segs_p).strip()
                # Fast pre-reject before second pass if v3_p is clearly bad.
                if len(v3_p) < 16 or _has_loop(v3_p) or _is_echo(v3_p):
                    ok, sim_val, reason = False, 0.0, "v3p_rejected"
                    v3_np = ""
                else:
                    segs_np, _ = model.transcribe(audio, initial_prompt=None, **kw)
                    v3_np = " ".join(s.text.strip() for s in segs_np).strip()
                    ref_cs = str(r["label_info"].get("matched_callsign") or "")
                    ok, sim_val, reason = _passes_quality(v3_p, v3_np, ref_cs, args.min_sim)

                rec = {
                    "clip_id": cid,
                    "audio": r["wav_path"],
                    "sentence": v3_p,
                    "v3_noprompt": v3_np,
                    "turbo_orig": str(r.get("text") or ""),
                    "sim_v3": round(sim_val, 3),
                    "accepted": ok,
                    "reason": reason,
                    "station": r.get("station"),
                    "label": r.get("label"),
                    "callsign": r["label_info"].get("matched_callsign"),
                    "dur_s": r.get("dur_s"),
                }
                cache[cid] = rec
                cf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if ok:
                    accepted_so_far += 1
                if i % 50 == 0 or i == len(need):
                    elapsed = time.monotonic() - t_start
                    rate = i / max(elapsed, 1e-3)
                    print(
                        f"  [{i}/{len(need)}] accepted={accepted_so_far} "
                        f"rate={rate:.2f} clips/s elapsed={elapsed:.0f}s",
                        flush=True,
                    )

    # Export accepted items with balanced train/val split.
    accepted = [d for d in cache.values() if d.get("accepted") and Path(d["audio"]).is_file()]
    random.Random(42).shuffle(accepted)
    n_val = max(40, int(len(accepted) * args.val_frac)) if len(accepted) >= 200 else max(1, len(accepted) // 10)
    val = accepted[:n_val]
    train = accepted[n_val:]

    (out_dir / "train.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in train) + "\n", encoding="utf-8")
    (out_dir / "val.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in val) + "\n", encoding="utf-8")

    # Summary stats
    by_feed: dict[str, int] = {}
    diff_from_turbo = 0
    for x in accepted:
        k = str(x.get("label") or x.get("station") or "UNK")
        by_feed[k] = by_feed.get(k, 0) + 1
        if _sim(x["sentence"], x.get("turbo_orig", "")) < 0.90:
            diff_from_turbo += 1
    total_min = sum(float(x.get("dur_s") or 0.0) for x in accepted) / 60.0
    print(f"DONE: {len(train)} train / {len(val)} val ({total_min:.1f} min) -> {out_dir}", flush=True)
    print(f"By feed: {by_feed} | turbo disagreed (<0.90) on {diff_from_turbo}/{len(accepted)} clips", flush=True)
    print("=== 6 ACCEPTED SAMPLES (where teacher improved turbo) ===", flush=True)
    shown = 0
    for x in accepted:
        if _sim(x["sentence"], x.get("turbo_orig", "")) < 0.90:
            print(f"  [{x['label']}] sim_v3={x['sim_v3']}")
            print(f"    turbo : {x.get('turbo_orig','')}")
            print(f"    v3_tgt: {x['sentence']}")
            shown += 1
            if shown >= 6:
                break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
