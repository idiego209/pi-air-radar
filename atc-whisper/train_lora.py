"""LoRA fine-tune openai/whisper-large-v3-turbo on verified ATC pseudo-labels.

Runs on GamingPC RTX 5070 Ti (Blackwell sm_120) using bfloat16 Tensor Cores,
merges LoRA weights into the base model, and exports a CTranslate2 float16
model ready for faster-whisper.

Usage (in C:\\atc-whisper\\.train-venv):
  python train_lora.py --data-dir C:\\atc-whisper\\dataset\\finetune_v3 --out-dir C:\\atc-whisper\\models\\turbo-atc-v1
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
from jiwer import wer
from peft import LoraConfig, PeftModel, get_peft_model
from torch.utils.data import DataLoader, Dataset
from transformers import (
    WhisperForConditionalGeneration,
    WhisperProcessor,
    get_cosine_schedule_with_warmup,
)

SAMPLE_RATE = 16000


def _load_wav(path: str) -> np.ndarray:
    with wave.open(path, "rb") as wf:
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


class AtcDataset(Dataset):
    def __init__(self, jsonl_path: Path, processor: WhisperProcessor) -> None:
        self.items: list[dict[str, Any]] = []
        for ln in jsonl_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                self.items.append(json.loads(ln))
        self.processor = processor

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, idx: int) -> dict[str, Any]:
        row = self.items[idx]
        audio = _load_wav(row["audio"])
        feats = self.processor.feature_extractor(
            audio, sampling_rate=SAMPLE_RATE, return_tensors="pt"
        ).input_features[0]
        labels = self.processor.tokenizer(row["sentence"]).input_ids
        return {"input_features": feats, "labels": labels, "sentence": row["sentence"]}


@dataclass
class WhisperCollator:
    processor: WhisperProcessor
    decoder_start_token_id: int

    def __call__(self, batch: list[dict[str, Any]]) -> dict[str, Any]:
        input_features = torch.stack([b["input_features"] for b in batch])
        label_features = [{"input_ids": b["labels"]} for b in batch]
        labels_batch = self.processor.tokenizer.pad(label_features, return_tensors="pt")
        labels = labels_batch["input_ids"].masked_fill(labels_batch.attention_mask.ne(1), -100)
        # Drop leading BOS if tokenizer added it; Whisper shifts right internally.
        if (labels[:, 0] == self.decoder_start_token_id).all().cpu().item():
            labels = labels[:, 1:]
        return {"input_features": input_features, "labels": labels}


@torch.no_grad()
def evaluate(
    model: torch.nn.Module,
    val_loader: DataLoader,
    processor: WhisperProcessor,
    device: torch.device,
    max_gen_batches: int = 8,
) -> tuple[float, float]:
    model.eval()
    losses: list[float] = []
    preds: list[str] = []
    refs: list[str] = []
    for i, batch in enumerate(val_loader):
        feats = batch["input_features"].to(device, dtype=torch.bfloat16)
        labels = batch["labels"].to(device)
        out = model(input_features=feats, labels=labels)
        losses.append(float(out.loss.item()))
        if i < max_gen_batches:
            gen_ids = model.generate(
                input_features=feats,
                language="en",
                task="transcribe",
                max_new_tokens=96,
                use_cache=True,
            )
            p_txt = processor.batch_decode(gen_ids, skip_special_tokens=True)
            lbl_cpu = labels.clone()
            lbl_cpu[lbl_cpu == -100] = processor.tokenizer.pad_token_id
            r_txt = processor.batch_decode(lbl_cpu, skip_special_tokens=True)
            preds.extend([re.sub(r"[^a-z0-9\s]", " ", x.lower()).strip() for x in p_txt])
            refs.extend([re.sub(r"[^a-z0-9\s]", " ", x.lower()).strip() for x in r_txt])
    mean_loss = sum(losses) / max(len(losses), 1)
    score_wer = float(wer(refs, preds)) if refs else 0.0
    model.train()
    return mean_loss, score_wer


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-model", default="openai/whisper-large-v3-turbo")
    ap.add_argument("--data-dir", default=r"C:\atc-whisper\dataset\finetune_v3")
    ap.add_argument("--out-dir", default=r"C:\atc-whisper\models\turbo-atc-v1")
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--grad-accum", type=int, default=2)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--lora-r", type=int, default=32)
    ap.add_argument("--lora-alpha", type=int, default=64)
    ap.add_argument("--lora-dropout", type=float, default=0.05)
    ap.add_argument("--target-modules", nargs="+", default=["q_proj", "v_proj"])
    ap.add_argument("--skip-ct2", action="store_true")
    args = ap.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    torch.manual_seed(42)
    np.random.seed(42)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    adapter_dir = out_dir / "adapter"
    best_adapter_dir = out_dir / "adapter_best"
    merged_dir = out_dir / "merged"
    ct2_dir = out_dir / "ct2_float16"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Loading processor & base model: {args.base_model}", flush=True)
    processor = WhisperProcessor.from_pretrained(args.base_model, language="en", task="transcribe")
    processor.tokenizer.set_prefix_tokens(language="en", task="transcribe")

    train_ds = AtcDataset(data_dir / "train.jsonl", processor)
    val_ds = AtcDataset(data_dir / "val.jsonl", processor)
    print(f"Dataset: {len(train_ds)} train / {len(val_ds)} val", flush=True)
    if len(train_ds) < 50:
        print("Too few training clips; aborting.", flush=True)
        return 1

    base_model = WhisperForConditionalGeneration.from_pretrained(
        args.base_model,
        dtype=torch.bfloat16,
    ).to(device)
    if hasattr(base_model, "set_use_kernels"):
        base_model.set_use_kernels(False)
    if hasattr(base_model, "config") and hasattr(base_model.config, "use_kernels"):
        base_model.config.use_kernels = False
    if hasattr(base_model.config, "forced_decoder_ids"):
        base_model.config.forced_decoder_ids = None
    base_model.generation_config.language = "en"
    base_model.generation_config.task = "transcribe"
    base_model.generation_config.forced_decoder_ids = None
    base_model.config.use_cache = False

    collator = WhisperCollator(processor, base_model.config.decoder_start_token_id)
    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, collate_fn=collator, num_workers=0)
    val_loader = DataLoader(val_ds, batch_size=args.batch_size, shuffle=False, collate_fn=collator, num_workers=0)

    lora_cfg = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        target_modules=args.target_modules,
        lora_dropout=args.lora_dropout,
        bias="none",
    )
    model = get_peft_model(base_model, lora_cfg)
    model.print_trainable_parameters()

    print("Evaluating baseline (epoch 0)...", flush=True)
    base_loss, base_wer = evaluate(model, val_loader, processor, device)
    print(f"BASELINE | val_loss={base_loss:.4f} | val_wer={base_wer * 100:.2f}%", flush=True)

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    steps_per_epoch = math.ceil(len(train_loader) / args.grad_accum)
    total_steps = steps_per_epoch * args.epochs
    warmup_steps = max(10, int(total_steps * 0.1))
    scheduler = get_cosine_schedule_with_warmup(optimizer, warmup_steps, total_steps)

    best_wer = base_wer
    best_loss = base_loss
    history: list[dict[str, Any]] = [{"epoch": 0, "val_loss": round(base_loss, 4), "val_wer": round(base_wer, 4)}]
    t0 = time.monotonic()

    global_step = 0
    for ep in range(1, args.epochs + 1):
        model.train()
        running_loss = 0.0
        n_batches = 0
        optimizer.zero_grad(set_to_none=True)
        for bi, batch in enumerate(train_loader, 1):
            feats = batch["input_features"].to(device, dtype=torch.bfloat16)
            labels = batch["labels"].to(device)
            out = model(input_features=feats, labels=labels)
            loss = out.loss / args.grad_accum
            loss.backward()
            running_loss += float(out.loss.item())
            n_batches += 1

            if bi % args.grad_accum == 0 or bi == len(train_loader):
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                global_step += 1

            if bi % 25 == 0 or bi == len(train_loader):
                print(
                    f"  ep {ep}/{args.epochs} batch {bi}/{len(train_loader)} "
                    f"train_loss={running_loss / n_batches:.4f} "
                    f"lr={scheduler.get_last_lr()[0]:.2e} elapsed={time.monotonic() - t0:.0f}s",
                    flush=True,
                )

        val_loss, val_wer = evaluate(model, val_loader, processor, device)
        print(
            f"EPOCH {ep} | train_loss={running_loss / max(n_batches, 1):.4f} "
            f"| val_loss={val_loss:.4f} | val_wer={val_wer * 100:.2f}%",
            flush=True,
        )
        history.append({
            "epoch": ep,
            "train_loss": round(running_loss / max(n_batches, 1), 4),
            "val_loss": round(val_loss, 4),
            "val_wer": round(val_wer, 4),
        })
        if val_wer < best_wer or (abs(val_wer - best_wer) < 1e-4 and val_loss < best_loss):
            best_wer = val_wer
            best_loss = val_loss
            if best_adapter_dir.exists():
                shutil.rmtree(best_adapter_dir)
            model.save_pretrained(best_adapter_dir)
            print(f"  -> Saved new best adapter (val_wer={best_wer * 100:.2f}%)", flush=True)

    if adapter_dir.exists():
        shutil.rmtree(adapter_dir)
    model.save_pretrained(adapter_dir)
    (out_dir / "train_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")

    chosen = best_adapter_dir if best_adapter_dir.exists() else adapter_dir
    print(f"Merging best adapter from {chosen} -> {merged_dir}", flush=True)
    del model, base_model, optimizer
    torch.cuda.empty_cache()

    clean_base = WhisperForConditionalGeneration.from_pretrained(
        args.base_model, dtype=torch.float32, low_cpu_mem_usage=True
    )
    if hasattr(clean_base, "set_use_kernels"):
        clean_base.set_use_kernels(False)
    peft_loaded = PeftModel.from_pretrained(clean_base, chosen)
    merged = peft_loaded.merge_and_unload().to(torch.float16)
    if hasattr(merged.config, "forced_decoder_ids"):
        merged.config.forced_decoder_ids = None
    merged.generation_config.forced_decoder_ids = None
    merged.config.use_cache = True
    if merged_dir.exists():
        shutil.rmtree(merged_dir)
    merged.save_pretrained(merged_dir)
    processor.save_pretrained(merged_dir)
    print(f"Saved merged HF model -> {merged_dir}", flush=True)

    if not args.skip_ct2:
        if ct2_dir.exists():
            shutil.rmtree(ct2_dir)
        converter = Path(sys.executable).parent / ("ct2-transformers-converter.exe" if sys.platform == "win32" else "ct2-transformers-converter")
        copy_files = [
            f
            for f in ("tokenizer.json", "preprocessor_config.json", "processor_config.json")
            if (merged_dir / f).exists()
        ]
        cmd = [
            str(converter),
            "--model", str(merged_dir),
            "--output_dir", str(ct2_dir),
            "--quantization", "float16",
            "--force",
        ]
        if copy_files:
            cmd += ["--copy_files", *copy_files]
        print("Converting to CTranslate2 float16:", " ".join(cmd), flush=True)
        subprocess.run(cmd, check=True)
        # faster-whisper expects a flat preprocessor_config.json (transformers 5.x nests it inside processor_config.json).
        pre_p = ct2_dir / "preprocessor_config.json"
        proc_p = ct2_dir / "processor_config.json"
        if not pre_p.exists() and proc_p.exists():
            proc_cfg = json.loads(proc_p.read_text(encoding="utf-8"))
            fe_cfg = proc_cfg.get("feature_extractor") or proc_cfg
            pre_p.write_text(json.dumps(fe_cfg, indent=2), encoding="utf-8")
        print(f"CT2 model ready -> {ct2_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
