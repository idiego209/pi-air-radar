#!/usr/bin/env python3
"""PulseAudio sink-monitor tap for homelab atc-browser.

Captures a single isolated PulseAudio null-sink monitor via `parec`,
runs lightweight RMS squelch/VAD, and POSTs speech clips to atc-whisper.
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
import urllib.parse
import urllib.request

SAMPLE_RATE = 16000
CHUNK_SEC = 0.2
CHUNK_BYTES = int(SAMPLE_RATE * CHUNK_SEC) * 2  # s16le mono
PREROLL_CHUNKS = 3
MIN_SPEECH_SEC = 0.8
SOFT_SPLIT_SEC = 6.0
SOFT_SILENCE_SEC = 0.35
MAX_SPEECH_SEC = 12.0
SILENCE_HANG_SEC = 0.6

SINK = os.environ["TAP_SINK"]
VIEW = os.environ.get("TAP_VIEW", "radar")
STATION = os.environ.get("TAP_STATION", "sfo")
LABEL = os.environ.get("TAP_LABEL", "LIVE AUDIO")
STT_URL = os.environ.get("STT_URL", "http://atc-whisper:8090").rstrip("/")
RADAR_URL = os.environ.get("RADAR_URL", "http://192.168.1.79:8080").rstrip("/")
GATE_ACTIVE = os.environ.get("ATC_GATE_ACTIVE", "1").strip().lower() not in {"0", "false", "no", "off"}
RMS_THRESHOLD = float(os.environ.get("TAP_VAD_RMS") or os.environ.get("ATC_VAD_RMS", "0.06"))
VAD_OVERRIDE_FILE = os.environ.get("ATC_VAD_FILE", "/home/atc/profiles/vad_rms")
SINK_VAD_OVERRIDE_FILE = f"{VAD_OVERRIDE_FILE}_{SINK}"

stop_event = threading.Event()
send_queue: queue.Queue[tuple[bytes, float, float]] = queue.Queue(maxsize=4)
_gate_cache: tuple[float, bool, str] = (0.0, True, "init")


def should_transcribe() -> bool:
    """Return True only when this tap's view should be sent to Whisper."""
    global _gate_cache
    if not GATE_ACTIVE or not RADAR_URL:
        return True
    now = time.monotonic()
    cached_ts, cached_ok, _ = _gate_cache
    if now - cached_ts < 2.0:
        return cached_ok
    try:
        req = urllib.request.Request(f"{RADAR_URL}/api/atc/tap-target", headers={"User-Agent": "AtcBrowserTap/1.0"})
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        enabled = bool(d.get("enabled", True))
        mode = str(d.get("mode") or "auto")
        target_view = str(d.get("view") or "")
        kiosk_active = d.get("kiosk_active", True)
        if not enabled:
            ok, reason = False, "atc disabled"
        elif mode == "auto" and kiosk_active is False:
            ok, reason = False, "kiosk not on radar"
        elif target_view != VIEW:
            ok, reason = False, f"active={target_view or 'none'}"
        else:
            ok, reason = True, f"active={target_view}"
    except Exception:
        # Fail open on transient network blips to the Pi.
        ok, reason = True, "radar unreachable (fail-open)"
    prev_ok, prev_reason = _gate_cache[1], _gate_cache[2]
    _gate_cache = (now, ok, reason)
    if ok != prev_ok or reason != prev_reason:
        print(f"[{VIEW}/{LABEL}] gate -> {'ACTIVE' if ok else 'PAUSED'} ({reason})", flush=True)
    return ok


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


def sender_loop() -> None:
    while not stop_event.is_set():
        try:
            pcm, peak_rms, dur_sec = send_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        if not should_transcribe():
            continue
        qs = urllib.parse.urlencode({"view": VIEW, "station": STATION, "label": LABEL})
        url = f"{STT_URL}/transcribe?{qs}"
        req = urllib.request.Request(
            url,
            data=pcm,
            headers={"Content-Type": "application/octet-stream", "User-Agent": "AtcBrowserTap/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            txt = str(res.get("text") or "").strip()
            print(
                f"[{VIEW}/{LABEL}] dur={dur_sec:.1f}s peak={peak_rms:.3f} ({res.get('elapsed_ms')}ms) {txt or '(filtered)'}",
                flush=True,
            )
        except Exception as exc:
            print(f"[{VIEW}/{LABEL}] [warn] transcribe failed: {exc}", file=sys.stderr, flush=True)


def _read_vad_threshold(current: float) -> float:
    paths = (SINK_VAD_OVERRIDE_FILE,) if os.environ.get("TAP_VAD_RMS") else (SINK_VAD_OVERRIDE_FILE, VAD_OVERRIDE_FILE)
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                val = float(fh.read().strip())
            if 0.001 <= val <= 0.9:
                return val
        except (OSError, ValueError):
            continue
    return current


def capture_loop() -> None:
    device = f"{SINK}.monitor"
    cmd = [
        "parec",
        f"--device={device}",
        "--format=s16le",
        f"--rate={SAMPLE_RATE}",
        "--channels=1",
        "--latency-msec=100",
    ]
    vad_threshold = _read_vad_threshold(RMS_THRESHOLD)
    while not stop_event.is_set():
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            print(f"[{VIEW}/{LABEL}] capturing {device} (vad={vad_threshold})", flush=True)
            preroll: collections.deque[bytes] = collections.deque(maxlen=PREROLL_CHUNKS)
            buf: list[bytes] = []
            in_speech = False
            silence_sec = 0.0
            speech_sec = 0.0
            peak_rms = 0.0
            last_meter = time.monotonic()
            last_vad_check = last_meter
            window_peak = 0.0

            assert proc.stdout is not None
            while not stop_event.is_set():
                raw = proc.stdout.read(CHUNK_BYTES)
                if not raw or len(raw) < CHUNK_BYTES:
                    break
                rms = chunk_rms(raw)
                if rms > window_peak:
                    window_peak = rms
                now = time.monotonic()
                if now - last_vad_check >= 5.0:
                    updated = _read_vad_threshold(vad_threshold)
                    if abs(updated - vad_threshold) > 1e-6:
                        print(f"[{VIEW}/{LABEL}] vad updated {vad_threshold:.4f} -> {updated:.4f}", flush=True)
                        vad_threshold = updated
                    last_vad_check = now
                if now - last_meter >= 60.0:
                    if window_peak > 0.0005:
                        print(f"[{VIEW}/{LABEL}] meter 60s peak_rms={window_peak:.4f}", flush=True)
                    window_peak = 0.0
                    last_meter = now

                if rms >= vad_threshold:
                    if not in_speech:
                        in_speech = True
                        buf = list(preroll)
                        speech_sec = len(buf) * CHUNK_SEC
                        peak_rms = rms
                    elif rms > peak_rms:
                        peak_rms = rms
                    buf.append(raw)
                    speech_sec += CHUNK_SEC
                    silence_sec = 0.0
                elif in_speech:
                    buf.append(raw)
                    silence_sec += CHUNK_SEC
                    speech_sec += CHUNK_SEC
                else:
                    preroll.append(raw)

                if in_speech and (
                    silence_sec >= SILENCE_HANG_SEC
                    or (speech_sec >= SOFT_SPLIT_SEC and silence_sec >= SOFT_SILENCE_SEC)
                    or speech_sec >= MAX_SPEECH_SEC
                ):
                    if speech_sec >= MIN_SPEECH_SEC and should_transcribe():
                        pcm = b"".join(buf)
                        try:
                            send_queue.put_nowait((pcm, peak_rms, speech_sec))
                        except queue.Full:
                            print(f"[{VIEW}/{LABEL}] [warn] queue full, dropped {speech_sec:.1f}s clip", flush=True)
                    buf.clear()
                    preroll.clear()
                    in_speech = False
                    silence_sec = 0.0
                    speech_sec = 0.0
                    peak_rms = 0.0
        except Exception as exc:
            print(f"[{VIEW}/{LABEL}] [warn] capture error: {exc}", file=sys.stderr, flush=True)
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
    threading.Thread(target=sender_loop, daemon=True, name="tap-sender").start()
    capture_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
