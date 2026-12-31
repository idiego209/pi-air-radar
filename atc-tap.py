#!/usr/bin/env python3
"""PipeWire audio monitor tap for Pi Air Radar.

Captures whatever audio plays through the Pi's default PipeWire sink
(e.g. a normal Chromium tab playing LiveATC or any web audio), runs
lightweight RMS squelch/VAD, and sends speech clips to homelab atc-whisper.

Zero external dependencies (Python 3.13+ compatible, no audioop).
"""

from __future__ import annotations

import array
import collections
import json
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SAMPLE_RATE = 16000
CHUNK_SEC = 0.2
CHUNK_BYTES = int(SAMPLE_RATE * CHUNK_SEC) * 2  # s16le mono
PREROLL_CHUNKS = 2  # 0.4s pre-roll keeps the first syllable intact
MIN_SPEECH_SEC = 0.8
MAX_SPEECH_SEC = 9.5
SILENCE_HANG_SEC = 0.7

RADAR_URL = os.environ.get("RADAR_URL", "http://127.0.0.1:8080").rstrip("/")
DEFAULT_STT_URL = os.environ.get("STT_URL", "http://192.168.1.111:8090").rstrip("/")
RMS_THRESHOLD = float(os.environ.get("ATC_VAD_RMS", "0.012"))
LABEL = os.environ.get("ATC_TAP_LABEL", "LIVE AUDIO")

stop_event = threading.Event()
send_queue: queue.Queue[bytes] = queue.Queue(maxsize=4)


def chunk_rms(raw: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    if n == 0:
        return 0.0
    acc = sum(s * s for s in samples)
    return math.sqrt(acc / n) / 32768.0


def fetch_target() -> tuple[bool, str, str, str]:
    try:
        req = urllib.request.Request(f"{RADAR_URL}/api/atc/tap-target", headers={"User-Agent": "AtcTap/1.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        enabled = bool(d.get("enabled", True))
        view = str(d.get("view") or "radar")
        station = str(d.get("station") or ("hnl" if view in {"hnl", "hnl_dep"} else "sfo"))
        stt_url = str(d.get("stt_url") or DEFAULT_STT_URL).rstrip("/")
        return enabled, view, station, stt_url
    except Exception:
        return True, "radar", "sfo", DEFAULT_STT_URL


def sender_loop() -> None:
    while not stop_event.is_set():
        try:
            pcm = send_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        enabled, view, station, stt_url = fetch_target()
        if not enabled or not stt_url:
            continue
        qs = urllib.parse.urlencode({"view": view, "station": station, "label": LABEL})
        url = f"{stt_url}/transcribe?{qs}"
        req = urllib.request.Request(
            url,
            data=pcm,
            headers={"Content-Type": "application/octet-stream", "User-Agent": "AtcTap/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            txt = str(res.get("text") or "").strip()
            if txt:
                print(f"[{view}] ({res.get('elapsed_ms')}ms) {txt}", flush=True)
        except Exception as exc:
            print(f"[warn] transcribe failed: {exc}", file=sys.stderr, flush=True)


def capture_loop() -> None:
    cmd = [
        "pw-record",
        "--rate", str(SAMPLE_RATE),
        "--channels", "1",
        "--format", "s16",
        "--raw",
        "-P", '{"stream.capture.sink":true}',
        "-",
    ]
    while not stop_event.is_set():
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            print("atc-tap capturing default PipeWire sink monitor...", flush=True)
            preroll: collections.deque[bytes] = collections.deque(maxlen=PREROLL_CHUNKS)
            buf: list[bytes] = []
            in_speech = False
            silence_sec = 0.0
            speech_sec = 0.0
            assert proc.stdout is not None
            while not stop_event.is_set():
                raw = proc.stdout.read(CHUNK_BYTES)
                if not raw or len(raw) < CHUNK_BYTES:
                    break
                rms = chunk_rms(raw)
                if rms >= RMS_THRESHOLD:
                    if not in_speech:
                        in_speech = True
                        buf = list(preroll)
                        speech_sec = len(buf) * CHUNK_SEC
                    buf.append(raw)
                    speech_sec += CHUNK_SEC
                    silence_sec = 0.0
                elif in_speech:
                    buf.append(raw)
                    silence_sec += CHUNK_SEC
                    speech_sec += CHUNK_SEC
                else:
                    preroll.append(raw)

                if in_speech and (silence_sec >= SILENCE_HANG_SEC or speech_sec >= MAX_SPEECH_SEC):
                    if speech_sec >= MIN_SPEECH_SEC:
                        pcm = b"".join(buf)
                        try:
                            send_queue.put_nowait(pcm)
                        except queue.Full:
                            pass
                    buf.clear()
                    preroll.clear()
                    in_speech = False
                    silence_sec = 0.0
                    speech_sec = 0.0
        except Exception as exc:
            print(f"[warn] capture error: {exc}", file=sys.stderr, flush=True)
        finally:
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        if not stop_event.is_set():
            stop_event.wait(3.0)


def main() -> int:
    def _stop(_sig, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    t = threading.Thread(target=sender_loop, daemon=True, name="atc-sender")
    t.start()
    capture_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
