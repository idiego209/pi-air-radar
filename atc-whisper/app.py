"""ATC Whisper worker for homelab (CPU int8 via faster-whisper).

Polls Pi Air Radar /api/atc/config for user-configured Icecast/MP3 stream URLs,
segments audio via RMS squelch/VAD, primes Whisper with live ADS-B callsigns
from /api/atc/prompt, and POSTs transcripts to /api/atc/caption.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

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
MODEL_NAME = os.environ.get("WHISPER_MODEL", "base.en")
CPU_THREADS = int(os.environ.get("WHISPER_THREADS", "4"))
PORT = int(os.environ.get("PORT", "8090"))

VIEW_TO_STATION = {
    "radar": "sfo",
    "sfo_dep": "sfo",
    "hnl": "hnl",
    "hnl_dep": "hnl",
}

model_lock = threading.Lock()
model: WhisperModel | None = None
status_lock = threading.Lock()
worker_status: dict[str, dict[str, Any]] = {}
tap_stats: dict[str, Any] = {"transcribe_count": 0, "last_text": "", "last_ts": None, "last_view": None, "last_ms": None}

HALLUCINATION_RE = re.compile(
    r"^(thank you(\s+for\s+watching)?|thanks for watching|you|bye|goodbye|okay|ok|uh+|um+|hmm+|\.+|\[.*\]|\(.*\)|music|subtitles by.*)$",
    re.IGNORECASE,
)


def _clean_transcript(text: str) -> str:
    t = " ".join(str(text or "").strip().split())
    if len(t) < 4:
        return ""
    bare = t.strip(" .,!?;:-")
    if len(bare) < 3 or HALLUCINATION_RE.match(bare):
        return ""
    return t


def _http_get_json(url: str, timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "AtcWhisper/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, body: dict[str, Any], timeout: float = 5.0) -> None:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "AtcWhisper/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout):
        pass


def _transcribe(audio_f32: np.ndarray, station: str) -> str:
    prompt = ""
    try:
        res = _http_get_json(f"{RADAR_URL}/api/atc/prompt?station={station}", timeout=3.0)
        prompt = str(res.get("prompt") or "")
    except Exception:
        pass
    assert model is not None
    with model_lock:
        segments, _ = model.transcribe(
            audio_f32,
            language="en",
            beam_size=1,
            best_of=1,
            temperature=0.0,
            initial_prompt=prompt or None,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
    return text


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
        if urllib.parse.urlsplit(self.path).path != "/health":
            self._send_json(404, {"error": "not found"})
            return
        with status_lock:
            payload = {
                "ok": model is not None,
                "model": MODEL_NAME,
                "radar_url": RADAR_URL,
                "workers": worker_status,
                "tap": dict(tap_stats),
            }
        self._send_json(200, payload)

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
        text = _clean_transcript(_transcribe(pcm, station))
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))

        with status_lock:
            tap_stats["transcribe_count"] = int(tap_stats["transcribe_count"]) + 1
            tap_stats["last_ms"] = elapsed_ms
            tap_stats["last_view"] = view_id
            tap_stats["last_ts"] = time.time()
            if text:
                tap_stats["last_text"] = text

        posted = False
        if text:
            try:
                _http_post_json(
                    f"{RADAR_URL}/api/atc/caption",
                    {"view": view_id, "station": station, "text": text, "label": label, "ts": time.time()},
                )
                posted = True
            except Exception as exc:
                self._send_json(502, {"ok": False, "text": text, "elapsed_ms": elapsed_ms, "error": str(exc)[:120]})
                return
        self._send_json(200, {"ok": True, "text": text, "posted": posted, "elapsed_ms": elapsed_ms})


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
