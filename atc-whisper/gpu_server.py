"""GPU Whisper transcription server for GamingPC (RTX 5070 Ti / CUDA).

Exposes /health and POST /transcribe (s16le 16kHz mono PCM) on :8091 so homelab
atc-whisper can offload transcription to the GPU with automatic CPU fallback.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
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
COMPUTE_TYPE = os.environ.get("WHISPER_COMPUTE_TYPE", "float16")
BEAM_SIZE = int(os.environ.get("WHISPER_BEAM_SIZE", "3"))
VAD_FILTER = os.environ.get("WHISPER_VAD_FILTER", "1").strip().lower() not in {"0", "false", "no", "off"}
PORT = int(os.environ.get("PORT", "8091"))
RADAR_URL = os.environ.get("RADAR_URL", "http://192.168.1.79:8080").rstrip("/")

model_lock = threading.Lock()
model: WhisperModel | None = None
stats_lock = threading.Lock()
stats: dict[str, Any] = {"count": 0, "last_ms": None, "last_ts": None, "last_text": ""}


def _prepare_audio(audio_f32: np.ndarray) -> np.ndarray:
    if audio_f32.size == 0:
        return audio_f32
    x = audio_f32 - float(np.mean(audio_f32))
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

    def do_GET(self) -> None:
        if urllib.parse.urlsplit(self.path).path != "/health":
            self._send_json(404, {"error": "not found"})
            return
        with stats_lock:
            snap = dict(stats)
        self._send_json(200, {
            "ok": model is not None,
            "model": MODEL_NAME,
            "device": "cuda",
            "compute_type": COMPUTE_TYPE,
            "beam_size": BEAM_SIZE,
            "vad_filter": VAD_FILTER,
            "stats": snap,
        })

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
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
                prompt = base64.b64decode(b64_prompt.encode("ascii")).decode("utf-8")[:700]
            except Exception:
                prompt = ""
        if not prompt:
            prompt = _fetch_prompt(station)

        t0 = time.monotonic()
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        prepared = _prepare_audio(pcm)
        with model_lock:
            segments, _ = model.transcribe(
                prepared,
                language="en",
                beam_size=BEAM_SIZE,
                best_of=BEAM_SIZE,
                temperature=0.0,
                repetition_penalty=1.18,
                no_repeat_ngram_size=3,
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
            "model": MODEL_NAME,
            "device": "cuda",
            "elapsed_ms": elapsed_ms,
        })


def main() -> None:
    global model
    print(f"Loading faster-whisper '{MODEL_NAME}' (cuda, {COMPUTE_TYPE})...", flush=True)
    model = WhisperModel(MODEL_NAME, device="cuda", compute_type=COMPUTE_TYPE)
    # Warm up CUDA kernels so the first real call is fast.
    _ = list(model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="en", beam_size=1)[0])
    print(f"Model ready on RTX GPU. Listening on :{PORT}", flush=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), GpuWhisperHandler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
