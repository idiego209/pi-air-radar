"""Direct Google Nest / SDM API + Pub/Sub pull client for Pi Air Radar.

Zero external dependencies (Python 3 stdlib only).
Stores OAuth credentials strictly in `data/nest-credentials.json` (0600) — never exposed over HTTP.
"""

from __future__ import annotations

import base64
import collections
import datetime as dt
import json
import os
import pathlib
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
SDM_BASE = "https://smartdevicemanagement.googleapis.com/v1"
PUBSUB_BASE = "https://pubsub.googleapis.com/v1"
USER_AGENT = "PiAirRadar/2.1 (+local-raspberry-pi-display)"

EVENT_MAP = {
    "sdm.devices.events.CameraPerson.Person": "person",
    "sdm.devices.events.DoorbellChime.Chime": "chime",
    "sdm.devices.events.CameraMotion.Motion": "motion",
    "sdm.devices.events.CameraSound.Sound": "sound",
}

EVENT_LABELS = {
    "person": "PERSON DETECTED",
    "chime": "DOORBELL CHIME",
    "ding": "RING DOORBELL",
    "motion": "MOTION DETECTED",
    "sound": "SOUND DETECTED",
    "test": "TEST ALERT",
}


def _in_hhmm_window(start_s: str, end_s: str) -> bool:
    m1 = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(start_s or ""))
    m2 = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(end_s or ""))
    if not m1 or not m2:
        return False
    s = int(m1.group(1)) * 60 + int(m1.group(2))
    e = int(m2.group(1)) * 60 + int(m2.group(2))
    if s == e:
        return False
    now = dt.datetime.now()
    cur = now.hour * 60 + now.minute
    return (s <= cur < e) if s < e else (cur >= s or cur < e)


def _display_is_asleep() -> bool:
    dpms_path = pathlib.Path("/sys/class/drm/card1-HDMI-A-1/dpms")
    if dpms_path.exists():
        try:
            if dpms_path.read_text(encoding="utf-8").strip().lower() == "off":
                return True
        except OSError:
            pass
    return False


class NestManager:
    """Listens to Google Cloud Pub/Sub pull subscription and proxies SDM WebRTC commands."""

    DEVICE_REFRESH_SEC = 1800.0
    MAX_EVENT_AGE_SEC = 90.0

    def __init__(self, data_dir: pathlib.Path, get_config: Callable[[], dict[str, Any]], stop_event: threading.Event) -> None:
        self.creds_path = data_dir / "nest-credentials.json"
        self._get_config = get_config
        self._stop = stop_event
        self._lock = threading.Lock()

        self._access_token: str | None = None
        self._token_expiry = 0.0
        self._cameras: dict[str, dict[str, Any]] = {}
        self._last_device_refresh = 0.0
        self._last_alert_ts_by_cam: dict[str, float] = {}
        self._seen_event_keys: collections.deque[str] = collections.deque(maxlen=200)
        self._seen_event_set: set[str] = set()
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=20)
        self._active_alert: dict[str, Any] | None = None
        self._alert_queue: collections.deque[dict[str, Any]] = collections.deque(maxlen=6)
        self._alert_seq = 0

        self._ok = False
        self._last_error: str | None = None
        self._last_poll_ok: float | None = None
        self._thread = threading.Thread(target=self._loop, daemon=True, name="nest-pubsub")

    def start(self) -> None:
        self._thread.start()

    def _load_creds(self) -> dict[str, Any] | None:
        if not self.creds_path.exists():
            return None
        try:
            data = json.loads(self.creds_path.read_text(encoding="utf-8"))
            req_keys = ("project_id", "client_id", "client_secret", "refresh_token", "subscription")
            if all(str(data.get(k) or "").strip() for k in req_keys):
                return {k: str(data[k]).strip() for k in req_keys}
        except (OSError, json.JSONDecodeError):
            pass
        return None

    def _ensure_token(self, creds: dict[str, Any]) -> str:
        with self._lock:
            if self._access_token and time.time() < self._token_expiry - 60:
                return self._access_token
        body = urllib.parse.urlencode({
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(
            OAUTH_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        token = str(payload["access_token"])
        expires_in = float(payload.get("expires_in") or 3600)
        with self._lock:
            self._access_token = token
            self._token_expiry = time.time() + expires_in
        return token

    def _api_request(self, url: str, token: str, method: str = "GET", body: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def _refresh_devices(self, creds: dict[str, Any], token: str) -> None:
        url = f"{SDM_BASE}/enterprises/{urllib.parse.quote(creds['project_id'])}/devices"
        payload = self._api_request(url, token, method="GET", timeout=12.0)
        cams: dict[str, dict[str, Any]] = {}
        for dev in payload.get("devices") or []:
            dtype = str(dev.get("type") or "")
            if "CAMERA" not in dtype and "DOORBELL" not in dtype:
                continue
            full_name = str(dev.get("name") or "")
            dev_id = full_name.rsplit("/", 1)[-1]
            traits = dev.get("traits") or {}
            info = traits.get("sdm.devices.traits.Info") or {}
            live = traits.get("sdm.devices.traits.CameraLiveStream") or {}
            rels = dev.get("parentRelations") or []
            room = str(rels[0].get("displayName") or "").strip() if rels else ""
            custom = str(info.get("customName") or "").strip()
            friendly = custom or room or ("Doorbell" if "DOORBELL" in dtype else "Nest Camera")
            protocols = list(live.get("supportedProtocols") or [])
            cams[dev_id] = {
                "id": dev_id,
                "name": friendly,
                "room": room,
                "type": "doorbell" if "DOORBELL" in dtype else "camera",
                "webrtc": "WEB_RTC" in protocols,
                "has_event_image": "sdm.devices.traits.CameraEventImage" in traits,
            }
        with self._lock:
            self._cameras = cams
            self._last_device_refresh = time.time()

    def _handle_pubsub_message(self, msg: dict[str, Any]) -> None:
        data_b64 = msg.get("data")
        if not data_b64:
            return
        try:
            event_payload = json.loads(base64.b64decode(data_b64).decode("utf-8"))
        except (ValueError, json.JSONDecodeError):
            return

        # Discard stale queued events so restarts don't flood the display or drain battery.
        ts_str = str(event_payload.get("timestamp") or "")
        event_ts = time.time()
        if ts_str:
            try:
                parsed = dt.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                event_ts = parsed.timestamp()
                if time.time() - event_ts > self.MAX_EVENT_AGE_SEC:
                    return
            except ValueError:
                pass

        res = event_payload.get("resourceUpdate") or {}
        dev_name = str(res.get("name") or "")
        dev_id = dev_name.rsplit("/", 1)[-1] if dev_name else ""
        events_dict = res.get("events") or {}
        if not dev_id or not events_dict:
            return

        cfg = self._get_config()
        nest_cfg = cfg.get("nest") or {}
        allowed = set(nest_cfg.get("events") or ["person", "chime"])
        cooldown = max(15, int(nest_cfg.get("cooldown_sec") or 60))
        popup_sec = max(10, min(60, int(nest_cfg.get("popup_duration_sec") or 20)))
        suppress_sleep = bool(nest_cfg.get("suppress_during_sleep", True))

        with self._lock:
            cam = self._cameras.get(dev_id) or {"id": dev_id, "name": "Nest Camera", "room": "", "webrtc": True}

        for ev_key, ev_data in events_dict.items():
            kind = EVENT_MAP.get(ev_key)
            if not kind:
                continue
            now = time.time()
            ev_id = str((ev_data or {}).get("eventId") or "")
            # Deduplicate repeated Pub/Sub deliveries for the same eventId.
            dedupe_key = f"{dev_id}:{kind}:{ev_id or int(event_ts)}"
            with self._lock:
                if dedupe_key in self._seen_event_set:
                    continue
                if len(self._seen_event_keys) == self._seen_event_keys.maxlen:
                    old = self._seen_event_keys.popleft()
                    self._seen_event_set.discard(old)
                self._seen_event_keys.append(dedupe_key)
                self._seen_event_set.add(dedupe_key)

            is_suppressed = suppress_sleep and (_display_is_asleep() or _in_hhmm_window(nest_cfg.get("sleep_start", "23:30"), nest_cfg.get("sleep_end", "07:00")))
            rec = {
                "device_id": dev_id,
                "camera_name": cam["name"],
                "room": cam.get("room") or "",
                "kind": kind,
                "label": EVENT_LABELS.get(kind, kind.upper()),
                "timestamp": event_ts,
                "suppressed": is_suppressed,
            }
            with self._lock:
                self._events.appendleft(rec)
                if not nest_cfg.get("enabled", True) or kind not in allowed or is_suppressed:
                    continue
                last_ts = self._last_alert_ts_by_cam.get(dev_id, 0.0)
                if now - last_ts < cooldown:
                    continue
                self._last_alert_ts_by_cam[dev_id] = now
                self._alert_seq += 1
                new_alert = {
                    "id": self._alert_seq,
                    "source": "nest",
                    "device_id": dev_id,
                    "camera_name": cam["name"],
                    "room": cam.get("room") or "",
                    "kind": kind,
                    "label": EVENT_LABELS.get(kind, kind.upper()),
                    "event_id": ev_id,
                    "webrtc": bool(cam.get("webrtc", True)),
                    "has_snapshot": False,
                    "live_stream": False,
                    "battery_pct": None,
                    "timestamp": event_ts,
                    "expires_at": now + popup_sec,
                    "duration_sec": popup_sec,
                    "simulated": False,
                }
                if self._active_alert and now < self._active_alert["expires_at"]:
                    self._alert_queue.append(new_alert)
                else:
                    self._active_alert = new_alert

    def _loop(self) -> None:
        while not self._stop.is_set():
            creds = self._load_creds()
            if not creds:
                with self._lock:
                    self._ok = False
                    self._last_error = None
                self._stop.wait(timeout=15.0)
                continue

            cfg = self._get_config()
            if not (cfg.get("nest") or {}).get("enabled", True):
                self._stop.wait(timeout=10.0)
                continue

            try:
                token = self._ensure_token(creds)
                if time.time() - self._last_device_refresh >= self.DEVICE_REFRESH_SEC or not self._cameras:
                    self._refresh_devices(creds, token)
                    with self._lock:
                        self._ok = True
                        self._last_error = None

                sub = creds["subscription"]
                pull_url = f"{PUBSUB_BASE}/{sub}:pull" if not sub.startswith("http") else sub
                # Note: sub should be "projects/<id>/subscriptions/<name>"
                resp = self._api_request(pull_url, token, method="POST", body={"maxMessages": 10}, timeout=45.0)
                received = resp.get("receivedMessages") or []
                ack_ids = []
                for item in received:
                    ack_id = item.get("ackId")
                    if ack_id:
                        ack_ids.append(ack_id)
                    self._handle_pubsub_message(item.get("message") or {})
                if ack_ids:
                    ack_url = f"{PUBSUB_BASE}/{sub}:acknowledge"
                    self._api_request(ack_url, token, method="POST", body={"ackIds": ack_ids}, timeout=10.0)

                with self._lock:
                    self._ok = True
                    self._last_error = None
                    self._last_poll_ok = time.time()
            except urllib.error.HTTPError as exc:
                err_txt = f"HTTP {exc.code}"
                try:
                    detail = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
                    if detail:
                        err_txt = f"HTTP {exc.code}: {detail[:90]}"
                except Exception:
                    pass
                with self._lock:
                    self._ok = False
                    self._last_error = err_txt
                self._stop.wait(timeout=12.0)
            except Exception as exc:
                with self._lock:
                    self._ok = False
                    self._last_error = str(exc)[:100]
                self._stop.wait(timeout=10.0)

    def start_webrtc(self, device_id: str, offer_sdp: str) -> dict[str, Any]:
        creds = self._load_creds()
        if not creds:
            raise RuntimeError("Nest credentials not configured")
        with self._lock:
            if device_id not in self._cameras:
                raise ValueError("Unknown camera device_id")
        if not offer_sdp or not offer_sdp.startswith("v=0"):
            raise ValueError("Invalid WebRTC SDP offer")
        token = self._ensure_token(creds)
        url = f"{SDM_BASE}/enterprises/{urllib.parse.quote(creds['project_id'])}/devices/{urllib.parse.quote(device_id)}:executeCommand"
        resp = self._api_request(
            url,
            token,
            method="POST",
            body={
                "command": "sdm.devices.commands.CameraLiveStream.GenerateWebRtcStream",
                "params": {"offerSdp": offer_sdp},
            },
            timeout=15.0,
        )
        results = resp.get("results") or {}
        if "answerSdp" not in results:
            raise RuntimeError("SDM did not return answerSdp")
        return {
            "answer_sdp": results["answerSdp"],
            "media_session_id": results.get("mediaSessionId", ""),
            "expires_at": results.get("expiresAt", ""),
        }

    def stop_webrtc(self, device_id: str, media_session_id: str) -> None:
        if not media_session_id:
            return
        creds = self._load_creds()
        if not creds:
            return
        with self._lock:
            if device_id not in self._cameras:
                return
        token = self._ensure_token(creds)
        url = f"{SDM_BASE}/enterprises/{urllib.parse.quote(creds['project_id'])}/devices/{urllib.parse.quote(device_id)}:executeCommand"
        self._api_request(
            url,
            token,
            method="POST",
            body={
                "command": "sdm.devices.commands.CameraLiveStream.StopWebRtcStream",
                "params": {"mediaSessionId": media_session_id},
            },
            timeout=8.0,
        )

    def _promote_next_alert(self, now: float) -> None:
        """Assumes self._lock is held."""
        while self._alert_queue:
            nxt = self._alert_queue.popleft()
            if now - nxt["timestamp"] <= self.MAX_EVENT_AGE_SEC:
                nxt["expires_at"] = now + nxt["duration_sec"]
                self._active_alert = nxt
                return
        self._active_alert = None

    def dismiss_alert(self, alert_id: int | None = None) -> None:
        with self._lock:
            if self._active_alert and (alert_id is None or self._active_alert["id"] == alert_id):
                self._promote_next_alert(time.time())

    def enqueue_ring_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Accepts a localhost-only Ring doorbell/motion event and shares the unified alert queue."""
        dev_id = str(payload.get("device_id") or "").strip()
        kind = str(payload.get("kind") or "").strip().lower()
        name = str(payload.get("name") or "Ring Doorbell").strip()[:64]
        battery_pct = payload.get("battery_pct")
        if isinstance(battery_pct, (int, float)):
            battery_pct = int(round(battery_pct))
        else:
            battery_pct = None
        if not dev_id or kind not in {"ding", "motion"}:
            raise ValueError("Invalid Ring event payload")

        cfg = self._get_config()
        ring_cfg = cfg.get("ring") or {}
        nest_cfg = cfg.get("nest") or {}
        allowed = set(ring_cfg.get("events") or ["ding", "motion"])
        cooldown = max(15, int(ring_cfg.get("cooldown_sec") or 60))
        popup_sec = max(10, min(60, int(ring_cfg.get("popup_duration_sec") or 20)))
        suppress_sleep = bool(ring_cfg.get("suppress_during_sleep", True))
        live_auto = bool(ring_cfg.get("ding_live_video", True)) if kind == "ding" else bool(ring_cfg.get("motion_live_video", False))

        now = time.time()
        event_ts = float(payload.get("timestamp") or now)
        is_suppressed = suppress_sleep and (
            _display_is_asleep()
            or _in_hhmm_window(nest_cfg.get("sleep_start", "23:30"), nest_cfg.get("sleep_end", "07:00"))
        )
        label = "RING DOORBELL" if kind == "ding" else "RING MOTION"
        rec = {
            "source": "ring",
            "device_id": dev_id,
            "camera_name": name,
            "room": "Ring",
            "kind": kind,
            "label": label,
            "timestamp": event_ts,
            "suppressed": is_suppressed,
        }
        with self._lock:
            self._events.appendleft(rec)
            if not ring_cfg.get("enabled", True) or kind not in allowed or is_suppressed:
                return {"queued": False, "suppressed": is_suppressed}
            key = f"ring:{dev_id}:{kind}"
            # Never suppress an actual doorbell press behind motion cooldown!
            if kind != "ding":
                if now - self._last_alert_ts_by_cam.get(key, 0.0) < cooldown:
                    return {"queued": False, "cooldown": True}
            self._last_alert_ts_by_cam[key] = now
            self._alert_seq += 1
            alert = {
                "id": self._alert_seq,
                "source": "ring",
                "device_id": dev_id,
                "camera_name": name,
                "room": "",
                "kind": kind,
                "label": label,
                "event_id": "",
                "webrtc": False,
                "has_snapshot": bool(payload.get("has_snapshot", True)),
                "live_stream": live_auto,
                "battery_pct": battery_pct,
                "timestamp": event_ts,
                "expires_at": now + popup_sec,
                "duration_sec": popup_sec,
                "simulated": False,
            }
            # Doorbell press preempts queued motion; otherwise queue cleanly.
            if kind == "ding" or not (self._active_alert and now < self._active_alert["expires_at"]):
                self._active_alert = alert
            else:
                self._alert_queue.append(alert)
            return {"queued": True, "alert_id": alert["id"]}

    def trigger_test_alert(self, source: str = "nest") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._alert_seq += 1
            if source == "ring":
                self._active_alert = {
                    "id": self._alert_seq,
                    "source": "ring",
                    "device_id": "test",
                    "camera_name": "Front Door (Ring)",
                    "room": "",
                    "kind": "ding",
                    "label": "RING DOORBELL (TEST)",
                    "event_id": "",
                    "webrtc": False,
                    "has_snapshot": False,
                    "live_stream": False,
                    "battery_pct": 84,
                    "timestamp": now,
                    "expires_at": now + 12.0,
                    "duration_sec": 12,
                    "simulated": True,
                }
            else:
                first_cam = next(iter(self._cameras.values()), None)
                self._active_alert = {
                    "id": self._alert_seq,
                    "source": "nest",
                    "device_id": first_cam["id"] if first_cam else "test",
                    "camera_name": first_cam["name"] if first_cam else "Demo Nest Cam",
                    "room": first_cam.get("room", "") if first_cam else "Front Yard",
                    "kind": "test",
                    "label": EVENT_LABELS["test"],
                    "event_id": "",
                    "webrtc": False,
                    "has_snapshot": False,
                    "live_stream": False,
                    "battery_pct": None,
                    "timestamp": now,
                    "expires_at": now + 12.0,
                    "duration_sec": 12,
                    "simulated": True,
                }
            return dict(self._active_alert)

    def get_state(self) -> dict[str, Any]:
        configured = self._load_creds() is not None
        now = time.time()
        with self._lock:
            if self._active_alert and now > self._active_alert["expires_at"] + 5:
                self._promote_next_alert(now)
            return {
                "configured": configured,
                "ok": self._ok,
                "error": self._last_error,
                "last_poll_ok": self._last_poll_ok,
                "cameras": list(self._cameras.values()),
                "events": list(self._events),
                "active_alert": dict(self._active_alert) if self._active_alert else None,
            }
