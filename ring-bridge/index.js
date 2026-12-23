import http from "node:http";
import fs from "node:fs";
import fsp from "node:fs/promises";
import path from "node:path";
import { RingApi } from "ring-client-api";

const HOST = "127.0.0.1";
const PORT = 8081;
const PY_WEBHOOK = "http://127.0.0.1:8080/api/ring/event";
const CREDS_FILE = process.env.RING_CREDS_FILE || "/opt/pi-air-radar/data/ring-credentials.json";
const MAX_STREAM_MS = 65_000;

let ringApi = null;
const camerasById = new Map();
const snapshotCache = new Map(); // id -> { buf, ts }
let activeSession = null;
let state = {
  configured: false,
  ok: false,
  error: null,
  lastEventAt: null,
  devices: [],
};

function sanitizeCamera(cam) {
  return {
    id: String(cam.id),
    name: String(cam.name || cam.deviceType || "Ring Camera"),
    kind: cam.isDoorbot ? "doorbell" : "camera",
    battery_pct: typeof cam.batteryLevel === "number" ? Math.round(cam.batteryLevel) : null,
    has_battery: Boolean(cam.hasBattery),
  };
}

function updateDeviceList() {
  state.devices = Array.from(camerasById.values()).map(sanitizeCamera);
}

async function saveRefreshToken(newToken) {
  const dir = path.dirname(CREDS_FILE);
  await fsp.mkdir(dir, { recursive: true });
  const tmp = `${CREDS_FILE}.tmp`;
  await fsp.writeFile(tmp, JSON.stringify({ refreshToken: newToken }, null, 2) + "\n", { mode: 0o600 });
  await fsp.chmod(tmp, 0o600);
  await fsp.rename(tmp, CREDS_FILE);
  console.log("[ring] Rotated and saved refresh token (0600).");
}

async function postEvent(payload) {
  try {
    const resp = await fetch(PY_WEBHOOK, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      console.warn("[ring] Webhook returned HTTP", resp.status);
    }
  } catch (err) {
    console.warn("[ring] Failed to deliver event to server.py:", err?.message || err);
  }
}

async function fetchSnapshot(cam, forceFresh = false) {
  const id = String(cam.id);
  const cached = snapshotCache.get(id);
  if (!forceFresh && cached && Date.now() - cached.ts < 8_000) {
    return cached.buf;
  }
  const buf = await cam.getSnapshot();
  snapshotCache.set(id, { buf, ts: Date.now() });
  return buf;
}

async function handleRingEvent(cam, kind) {
  const id = String(cam.id);
  state.lastEventAt = Date.now() / 1000;
  let hasSnapshot = false;
  try {
    await fetchSnapshot(cam, true);
    hasSnapshot = true;
  } catch (err) {
    console.warn(`[ring] Snapshot failed on ${kind} for ${cam.name}:`, err?.message || err);
  }
  updateDeviceList();
  await postEvent({
    device_id: id,
    name: cam.name || "Ring Doorbell",
    kind,
    battery_pct: typeof cam.batteryLevel === "number" ? Math.round(cam.batteryLevel) : null,
    timestamp: Date.now() / 1000,
    has_snapshot: hasSnapshot,
  });
}

async function initRing() {
  if (!fs.existsSync(CREDS_FILE)) {
    state.configured = false;
    state.ok = false;
    state.error = null;
    console.log("[ring] No credentials file yet; waiting for setup-ring.sh.");
    return;
  }

  let creds;
  try {
    creds = JSON.parse(await fsp.readFile(CREDS_FILE, "utf8"));
  } catch (err) {
    state.configured = true;
    state.ok = false;
    state.error = "Invalid credentials JSON";
    return;
  }

  if (!creds?.refreshToken) {
    state.configured = false;
    state.ok = false;
    state.error = "Missing refreshToken";
    return;
  }

  state.configured = true;
  try {
    ringApi = new RingApi({
      refreshToken: String(creds.refreshToken).trim(),
      avoidSnapshotBatteryDrain: true,
      cameraStatusPollingSeconds: 60,
    });

    ringApi.onRefreshTokenUpdated.subscribe(async ({ newRefreshToken }) => {
      if (newRefreshToken) {
        try {
          await saveRefreshToken(newRefreshToken);
        } catch (err) {
          console.error("[ring] Failed to persist rotated token:", err?.message || err);
        }
      }
    });

    const cameras = await ringApi.getCameras();
    camerasById.clear();
    for (const cam of cameras) {
      const id = String(cam.id);
      camerasById.set(id, cam);
      console.log(`[ring] Subscribed to ${cam.isDoorbot ? "doorbell" : "camera"}: ${cam.name} (id=${id}, batt=${cam.batteryLevel ?? "?"}%)`);

      cam.onDoorbellPressed.subscribe(() => {
        console.log(`[ring] Doorbell pressed: ${cam.name}`);
        handleRingEvent(cam, "ding");
      });

      cam.onMotionStarted.subscribe(() => {
        console.log(`[ring] Motion started: ${cam.name}`);
        handleRingEvent(cam, "motion");
      });

      cam.onBatteryLevel.subscribe(() => updateDeviceList());
    }

    updateDeviceList();
    state.ok = true;
    state.error = null;
  } catch (err) {
    state.ok = false;
    state.error = String(err?.message || err).slice(0, 120);
    console.error("[ring] Initialization error:", state.error);
  }
}

async function handleLiveMjpeg(cam, req, res) {
  // End any prior live session immediately to protect battery.
  if (activeSession) {
    try { activeSession.stop(); } catch { /* ignore */ }
    activeSession = null;
  }

  let session = null;
  let closed = false;
  const cleanup = () => {
    if (closed) return;
    closed = true;
    clearTimeout(hardTimer);
    if (session) {
      try { session.stop(); } catch { /* ignore */ }
      if (activeSession === session) activeSession = null;
      session = null;
    }
    if (!res.writableEnded) {
      try { res.end(); } catch { /* ignore */ }
    }
  };

  const hardTimer = setTimeout(() => {
    console.log("[ring] Live stream hit safety timeout; stopping to save battery.");
    cleanup();
  }, MAX_STREAM_MS);

  req.on("close", cleanup);
  req.on("error", cleanup);

  try {
    session = await cam.startLiveCall();
    if (closed) {
      session.stop();
      return;
    }
    activeSession = session;
    session.onCallEnded.subscribe(cleanup);

    res.writeHead(200, {
      "Content-Type": "multipart/x-mixed-replace; boundary=frame",
      "Cache-Control": "no-store",
      Connection: "close",
    });

    await session.startTranscoding({
      audio: ["-an"],
      video: ["-r", "10", "-vf", "scale=1280:-2", "-q:v", "6"],
      output: ["-f", "mpjpeg", "-boundary_tag", "frame", "pipe:1"],
      stdoutCallback: (chunk) => {
        if (!closed && !res.writableEnded) {
          res.write(chunk);
        }
      },
    });
  } catch (err) {
    console.warn("[ring] Live stream error:", err?.message || err);
    if (!res.headersSent) {
      res.writeHead(502, { "Content-Type": "text/plain" });
      res.end("Ring live stream failed");
    }
    cleanup();
  }
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || "/", `http://${HOST}:${PORT}`);
  const p = url.pathname;

  if (req.method === "GET" && p === "/status") {
    updateDeviceList();
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(state));
    return;
  }

  if (req.method === "GET" && p.startsWith("/snapshot/")) {
    const id = p.slice("/snapshot/".length).replace(/\/+$/, "");
    const cam = camerasById.get(id);
    if (!cam) {
      res.writeHead(404);
      res.end("Not found");
      return;
    }
    try {
      const buf = await fetchSnapshot(cam, false);
      res.writeHead(200, { "Content-Type": "image/jpeg", "Cache-Control": "no-store" });
      res.end(buf);
    } catch (err) {
      console.warn("[ring] Snapshot endpoint error:", err?.message || err);
      res.writeHead(502);
      res.end("Snapshot failed");
    }
    return;
  }

  if (req.method === "GET" && p.startsWith("/live/")) {
    const id = p.slice("/live/".length).replace(/\/+$/, "");
    const cam = camerasById.get(id);
    if (!cam) {
      res.writeHead(404);
      res.end("Not found");
      return;
    }
    await handleLiveMjpeg(cam, req, res);
    return;
  }

  res.writeHead(404);
  res.end("Not found");
});

server.listen(PORT, HOST, () => {
  console.log(`[ring] Bridge listening on http://${HOST}:${PORT}`);
  initRing();
});

for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    if (activeSession) {
      try { activeSession.stop(); } catch { /* ignore */ }
    }
    process.exit(0);
  });
}
