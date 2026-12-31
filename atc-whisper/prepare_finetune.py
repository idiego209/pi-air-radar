"""Export high-confidence labeled ATC audio clips for Whisper LoRA fine-tuning.

Usage:
  C:\\atc-whisper\\.venv\\Scripts\\python.exe C:\\atc-whisper\\prepare_finetune.py
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=r"C:\atc-whisper\dataset")
    ap.add_argument("--min-confidence", type=float, default=0.95)
    ap.add_argument("--val-frac", type=float, default=0.1)
    args = ap.parse_args()

    ds = Path(args.dataset)
    manifest = ds / "manifest.jsonl"
    labels_path = ds / "labels.jsonl"
    if not manifest.exists() or not labels_path.exists():
        print("Need both manifest.jsonl and labels.jsonl to export fine-tune set.")
        return 1

    labels = {}
    for ln in labels_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
            labels[str(d["clip_id"])] = d
        except Exception:
            continue

    items = []
    for ln in manifest.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except Exception:
            continue
        lbl = labels.get(str(r.get("clip_id")))
        if not lbl or lbl.get("filtered"):
            continue
        conf = float(lbl.get("confidence") or 0.0)
        dur = float(r.get("dur_s") or 0.0)
        text = str(lbl.get("text") or r.get("text") or "").strip()
        wav_path = ds / str(r.get("wav_rel") or "")
        if conf >= args.min_confidence and 1.2 <= dur <= 10.0 and len(text) >= 10 and wav_path.is_file():
            items.append({
                "audio": str(wav_path),
                "sentence": text,
                "station": r.get("station"),
                "label": r.get("label"),
                "callsign": lbl.get("matched_callsign"),
                "confidence": conf,
                "dur_s": dur,
            })

    random.Random(42).shuffle(items)
    n_val = max(1, int(len(items) * args.val_frac)) if len(items) >= 10 else 0
    val = items[:n_val]
    train = items[n_val:]

    out_dir = ds / "finetune"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "train.jsonl").write_text("\n".join(json.dumps(x) for x in train) + ("\n" if train else ""), encoding="utf-8")
    (out_dir / "val.jsonl").write_text("\n".join(json.dumps(x) for x in val) + ("\n" if val else ""), encoding="utf-8")
    total_min = sum(x["dur_s"] for x in items) / 60.0
    print(f"Exported {len(train)} train / {len(val)} val clips ({total_min:.1f} min) -> {out_dir}")
    if len(train) < 500:
        print("NOTE: Recommend accumulating >= 500-1,000 clips (and spot-checking transcripts) before LoRA fine-tuning.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
