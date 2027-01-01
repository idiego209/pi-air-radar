"""GPU Whisper transcription server for GamingPC (RTX 5070 Ti / CUDA).

Exposes /health and POST /transcribe (s16le 16kHz mono PCM) on :8091 so homelab
atc-whisper can offload transcription to the GPU with automatic CPU fallback.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def _add_nvidia_dll_dirs() -> None:
    if sys.platform != "win32":
        return
    venv_root = Path(sys.executable).resolve().parent.parent
    site_packages = venv_root / "Lib" / "site-packages"
    for sub in (
        site_packages / "nvidia" / "cublas" / "bin",
        site_packages / "nvidia" / "cudnn" / "bin",
        site_packages / "nvidia" / "cuda_runtime" / "bin",
        site_packages / "nvidia" / "cuda_nvrtc" / "bin",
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

SAMPLE_RATE = 16000
MODEL_NAME = os.environ.get("WHISPER_MODEL", "large-v3-turbo")
MODEL_LABEL = os.environ.get("WHISPER_MODEL_LABEL", "").strip() or (
    Path(MODEL_NAME).parent.name if Path(MODEL_NAME).is_dir() else MODEL_NAME
)
COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "float16")
BEAM_SIZE = int(os.environ.get("WHISPER_BEAM_SIZE", "3"))
REPETITION_PENALTY = float(os.environ.get("WHISPER_REPETITION_PENALTY", "1.08"))
NO_REPEAT_NGRAM_SIZE = int(os.environ.get("WHISPER_NO_REPEAT_NGRAM_SIZE", "5"))
VAD_FILTER = os.environ.get("WHISPER_VAD_FILTER", "1").strip().lower() not in {"0", "false", "no", "off"}
AGC_ENABLED = os.environ.get("WHISPER_AGC", "1").strip().lower() not in {"0", "false", "no", "off"}
PORT = int(os.environ.get("PORT", "8091"))
RADAR_URL = os.environ.get("RADAR_URL", "http://192.168.1.79:8080").rstrip("/")
SAVE_DATASET = os.environ.get("SAVE_DATASET", "1").strip().lower() not in {"0", "false", "no", "off"}
DATASET_DIR = Path(os.environ.get("DATASET_DIR", r"C:\atc-whisper\dataset"))
MAX_DATASET_MB = int(os.environ.get("MAX_DATASET_MB", "2000"))
CLIP_ID_RE = re.compile(r"^\d{6}_[0-9a-f]{8}$")
_clip_path_cache: dict[str, Path] = {}

model_lock = threading.Lock()
ds_lock = threading.Lock()
model: WhisperModel | None = None
stats_lock = threading.Lock()
stats: dict[str, Any] = {"count": 0, "saved_clips": 0, "labeled_clips": 0, "last_ms": None, "last_ts": None, "last_text": ""}
_last_prune_ts = 0.0


def _prune_dataset_if_needed() -> None:
    global _last_prune_ts
    now = time.monotonic()
    if now - _last_prune_ts < 300.0:
        return
    _last_prune_ts = now
    clips_root = DATASET_DIR / "clips"
    if not clips_root.exists():
        return
    max_bytes = MAX_DATASET_MB * 1024 * 1024
    total = sum(p.stat().st_size for p in clips_root.rglob("*.wav") if p.is_file())
    if total <= max_bytes:
        return
    days = sorted([d for d in clips_root.iterdir() if d.is_dir()])
    for day_dir in days[:-1]:
        if total <= max_bytes * 0.85:
            break
        dir_bytes = sum(p.stat().st_size for p in day_dir.rglob("*") if p.is_file())
        shutil.rmtree(day_dir, ignore_errors=True)
        total -= dir_bytes


def _save_dataset_clip(raw_pcm: bytes, station: str, label: str, view: str, prompt: str, text: str, elapsed_ms: int, rms: float) -> str:
    if not SAVE_DATASET or not text:
        return ""
    now_dt = datetime.datetime.now()
    day_str = now_dt.strftime("%Y-%m-%d")
    clip_id = f"{now_dt.strftime('%H%M%S')}_{uuid.uuid4().hex[:8]}"
    wav_rel = f"clips/{day_str}/{clip_id}.wav"
    wav_abs = DATASET_DIR / wav_rel
    dur_s = round((len(raw_pcm) / 2) / SAMPLE_RATE, 2)
    with ds_lock:
        try:
            wav_abs.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(wav_abs), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(raw_pcm)
            entry = {
                "clip_id": clip_id,
                "ts": round(time.time(), 2),
                "day": day_str,
                "station": station,
                "label": label,
                "view": view,
                "model": MODEL_LABEL,
                "elapsed_ms": elapsed_ms,
                "dur_s": dur_s,
                "rms": round(rms, 4),
                "prompt": prompt,
                "text": text,
                "wav_rel": wav_rel,
            }
            with open(DATASET_DIR / "manifest.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
            _prune_dataset_if_needed()
            with stats_lock:
                stats["saved_clips"] = int(stats["saved_clips"]) + 1
            return clip_id
        except OSError:
            return ""


def _dataset_stats() -> dict[str, Any]:
    clips_root = DATASET_DIR / "clips"
    size_bytes = sum(p.stat().st_size for p in clips_root.rglob("*.wav") if p.is_file()) if clips_root.exists() else 0
    clip_count = sum(1 for p in clips_root.rglob("*.wav") if p.is_file()) if clips_root.exists() else 0
    days = sorted([d.name for d in clips_root.iterdir() if d.is_dir()]) if clips_root.exists() else []
    lbl_file = DATASET_DIR / "labels.jsonl"
    lbl_count = sum(1 for _ in open(lbl_file, "r", encoding="utf-8", errors="ignore")) if lbl_file.exists() else 0
    return {
        "enabled": SAVE_DATASET,
        "clips": clip_count,
        "labeled": lbl_count,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "max_mb": MAX_DATASET_MB,
        "days": days,
    }


def _prepare_audio(audio_f32: np.ndarray) -> np.ndarray:
    if audio_f32.size == 0:
        return audio_f32
    x = audio_f32 - float(np.mean(audio_f32))
    if AGC_ENABLED and x.size > 1600:
        # Smooth 0.5s sliding-window AGC so quiet pilot readbacks match loud controllers.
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


def _fetch_prompt(station: str) -> str:
    try:
        req = urllib.request.Request(f"{RADAR_URL}/api/atc/prompt?station={station}", headers={"User-Agent": "AtcWhisperGPU/1.0"})
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return str(json.loads(resp.read().decode("utf-8")).get("prompt") or "")
    except Exception:
        return ""


class GpuWhisperHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _resolve_clip_path(self, clip_id: str) -> Path | None:
        if not CLIP_ID_RE.match(clip_id):
            return None
        cached = _clip_path_cache.get(clip_id)
        if cached and cached.is_file():
            return cached
        clips_root = DATASET_DIR / "clips"
        if not clips_root.is_dir():
            return None
        for p in sorted(clips_root.glob(f"*/{clip_id}.wav"), reverse=True):
            if p.is_file():
                _clip_path_cache[clip_id] = p
                if len(_clip_path_cache) > 4000:
                    _clip_path_cache.pop(next(iter(_clip_path_cache)))
                return p
        return None

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/clip/"):
            cid = path[len("/clip/"):].strip()
            wav_p = self._resolve_clip_path(cid)
            if not wav_p:
                self._send_json(404, {"error": "clip not found"})
                return
            try:
                data = wav_p.read_bytes()
            except OSError:
                self._send_json(404, {"error": "clip unreadable"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/dataset/stats":
            self._send_json(200, _dataset_stats())
            return
        if path != "/health":
            self._send_json(404, {"error": "not found"})
            return
        with stats_lock:
            snap = dict(stats)
        self._send_json(200, {
            "ok": model is not None,
            "model": MODEL_LABEL,
            "device": "cuda",
            "compute_type": COMPUTE_TYPE,
            "beam_size": BEAM_SIZE,
            "repetition_penalty": REPETITION_PENALTY,
            "no_repeat_ngram_size": NO_REPEAT_NGRAM_SIZE,
            "vad_filter": VAD_FILTER,
            "agc": AGC_ENABLED,
            "save_dataset": SAVE_DATASET,
            "stats": snap,
        })

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/dataset/correction":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > 8192:
                    self._send_json(400, {"error": "invalid body"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                cid = str(body.get("clip_id") or "").strip()
                corr_text = " ".join(str(body.get("text") or "").strip().split())[:500]
                if not CLIP_ID_RE.match(cid) or not corr_text:
                    self._send_json(400, {"error": "invalid clip_id or text"})
                    return
                DATASET_DIR.mkdir(parents=True, exist_ok=True)
                with ds_lock:
                    with open(DATASET_DIR / "corrections.jsonl", "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "clip_id": cid,
                            "text": corr_text,
                            "orig_text": str(body.get("orig_text") or "")[:500],
                            "ts": round(time.time(), 2),
                        }, separators=(",", ":")) + "\n")
                self._send_json(200, {"ok": True, "clip_id": cid})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)[:120]})
            return
        if parsed.path == "/dataset/label":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > 8192:
                    self._send_json(400, {"error": "invalid body"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                cid = str(body.get("clip_id") or "").strip()
                if not cid:
                    self._send_json(400, {"error": "missing clip_id"})
                    return
                DATASET_DIR.mkdir(parents=True, exist_ok=True)
                with ds_lock:
                    with open(DATASET_DIR / "labels.jsonl", "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "clip_id": cid,
                            "matched_callsign": body.get("matched_callsign"),
                            "matched_phrase": body.get("matched_phrase"),
                            "confidence": float(body.get("confidence") or 0.0),
                            "filtered": str(body.get("filtered") or ""),
                            "text": str(body.get("text") or ""),
                            "ts": round(time.time(), 2),
                        }, separators=(",", ":")) + "\n")
                with stats_lock:
                    stats["labeled_clips"] = int(stats["labeled_clips"]) + 1
                self._send_json(200, {"ok": True})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)[:120]})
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
        if length < 3200 or length > 460000 or (length % 2 != 0):
            self._send_json(400, {"error": "invalid audio size"})
            return
        raw = self.rfile.read(length)
        qs = urllib.parse.parse_qs(parsed.query)
        station = "hnl" if (qs.get("station") or ["sfo"])[0] == "hnl" else "sfo"

        prompt = ""
        b64_prompt = self.headers.get("X-Atc-Prompt-B64") or ""
        if b64_prompt:
            try:
                prompt = base64.b64decode(b64_prompt.encode("ascii")).decode("utf-8")[:800]
            except Exception:
                prompt = ""
        if not prompt:
            prompt = _fetch_prompt(station)

        t0 = time.monotonic()
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        orig_rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
        prepared = _prepare_audio(pcm)
        with model_lock:
            segments, _ = model.transcribe(
                prepared,
                language="en",
                beam_size=BEAM_SIZE,
                best_of=BEAM_SIZE,
                temperature=0.0,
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
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        label = str(self.headers.get("X-Atc-Label") or "")[:24]
        view = str(self.headers.get("X-Atc-View") or "")[:24]
        clip_id = _save_dataset_clip(raw, station, label, view, prompt, text, elapsed_ms, orig_rms)

        with stats_lock:
            stats["count"] = int(stats["count"]) + 1
            stats["last_ms"] = elapsed_ms
            stats["last_ts"] = time.time()
            if text:
                stats["last_text"] = text

        print(f"[{station}] ({elapsed_ms}ms) {text}", flush=True)
        self._send_json(200, {
            "ok": True,
            "text": text,
            "model": MODEL_LABEL,
            "device": "cuda",
            "elapsed_ms": elapsed_ms,
            "clip_id": clip_id,
        })


def main() -> None:
    global model
    print(f"Loading faster-whisper '{MODEL_LABEL}' ({MODEL_NAME}, cuda, {COMPUTE_TYPE})...", flush=True)
    model = WhisperModel(MODEL_NAME, device="cuda", compute_type=COMPUTE_TYPE)
    # Warm up CUDA kernels so the first real call is fast.
    _ = list(model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="en", beam_size=1)[0])
    print(f"Model ready on RTX GPU. Listening on :{PORT}", flush=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), GpuWhisperHandler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
