(() => {
  "use strict";

  const EARTH_RADIUS_NM = 3440.065;
  const NM_TO_KM = 1.852;
  const FT_TO_M = 0.3048;
  const KT_TO_KMH = 1.852;

  const FILTER_ORDER = ["arrivals", "departures", "airport", "airborne", "all", "commercial", "ga_heli"];
  const FILTER_LABELS = {
    arrivals: "ARR",
    departures: "DEP",
    airport: "ONLY",
    airborne: "AIRBORNE",
    all: "ALL",
    commercial: "AIRLINE",
    ga_heli: "GA/HELI",
  };
  const LABEL_ORDER = ["auto", "all", "off"];

  const SLIDE_IDS = ["radar", "sfo_dep", "hnl", "hnl_dep", "weather", "space", "network", "unifi", "clock"];
  const RADAR_META = {
    radar:   { station: "sfo", view: "arr", cfgKey: null,            layer: "dark", title: "SFO ARRIVALS", ranges: [15, 35, 60, 100] },
    sfo_dep: { station: "sfo", view: "dep", cfgKey: "sfo_dep_radar", layer: "sat",  title: "SFO LIVE",     ranges: [0.5, 1.5, 2.2, 4, 8] },
    hnl:     { station: "hnl", view: "arr", cfgKey: "hnl_radar",     layer: "dark", title: "HNL ARRIVALS", ranges: [15, 35, 60, 100] },
    hnl_dep: { station: "hnl", view: "dep", cfgKey: "hnl_dep_radar", layer: "sat",  title: "HNL LIVE",     ranges: [0.5, 1.5, 2.4, 4, 8] },
  };
  const SLIDE_TITLES = {
    radar: "APPROACH",
    sfo_dep: "ARR & DEP · RUNWAYS",
    hnl: "APPROACH",
    hnl_dep: "ARR & DEP · RUNWAYS",
    weather: "WEATHER & RAIN",
    space: "ORBIT & SPACE",
    network: "PI & NETWORK",
    unifi: "UNIFI FLEET",
    clock: "NIGHT CLOCK",
  };

  function isRadarSlide(slideId) {
    return Object.prototype.hasOwnProperty.call(RADAR_META, slideId);
  }

  function currentRadarMeta(slideId) {
    return RADAR_META[slideId || state.activeSlide] || RADAR_META.radar;
  }

  function activeStationId() {
    return currentRadarMeta().station;
  }

  function activeViewId() {
    return currentRadarMeta().view;
  }

  function isSurfaceView() {
    return activeViewId() === "dep";
  }

  const state = {
    data: null,
    viewData: {},
    config: null,
    presets: [],
    selectedHex: null,
    filteredAircraft: [],
    screenPositions: [],
    sweepAngle: -Math.PI / 2,
    lastFrameTs: performance.now(),
    tiles: new Map(),
    rainTiles: new Map(),
    rainFrames: [],
    rainFrameIdx: 0,
    isFetching: false,
    pollTimer: null,
    zoomSaveTimer: null,
    dpr: window.devicePixelRatio || 1,
    width: 800,
    height: 600,
    radiusPx: 260,
    cx: 400,
    cy: 300,
    activeSlide: "radar",
    carouselPaused: false,
    carouselElapsedMs: 0,
    carouselLastTick: performance.now(),
    nightOverrideActive: false,
    lastEmergencyKey: null,
    radarRafActive: false,
    radarFrameTimer: null,
    bgGrad: null,
    atcMuted: true,
    atcVolume: 0.65,
    atcActiveView: null,
    atcStatus: null,
    atcHighlight: null,
    atcPulsePhase: 0,
    surfaceZoomOverride: null,
    surfaceAutoZoomPaused: false,
  };
  const RADAR_TARGET_FPS = 24;
  const RADAR_FRAME_MS = 1000 / RADAR_TARGET_FPS;

  const els = {
    app: document.getElementById("app"),
    nightDimmer: document.getElementById("night-dimmer"),
    canvas: document.getElementById("radar-canvas"),
    statusDot: document.getElementById("status-dot"),
    stationName: document.getElementById("station-name"),
    feedStatus: document.getElementById("feed-status"),
    viewBadge: document.getElementById("view-badge"),
    statInRange: document.getElementById("stat-in-range"),
    statAirborne: document.getElementById("stat-airborne"),
    statClosest: document.getElementById("stat-closest"),
    statCeiling: document.getElementById("stat-ceiling"),
    clockLocal: document.getElementById("clock-local"),
    clockUtc: document.getElementById("clock-utc"),
    rangeBadge: document.getElementById("range-badge"),
    coordsBadge: document.getElementById("coords-badge"),
    wxRadarStatus: document.getElementById("radar-wx-status"),
    scopeLegend: document.getElementById("scope-legend"),
    emergencyBanner: document.getElementById("emergency-banner"),
    metricLabelAirborne: document.querySelector("#stat-airborne")?.previousElementSibling || null,
    listTitleEl: document.querySelector(".list-header > span:first-child") || null,
    radarSlideEl: document.querySelector('.slide[data-slide="radar"]'),
    workspaceEl: document.querySelector('.slide[data-slide="radar"] .workspace'),
    sideRail: document.getElementById("side-rail"),
    focusEyebrow: document.getElementById("focus-eyebrow"),
    focusCallsign: document.getElementById("focus-callsign"),
    focusSub: document.getElementById("focus-sub"),
    btnUnpin: document.getElementById("btn-unpin"),
    focusRoute: document.getElementById("focus-route"),
    routeOrigCode: document.getElementById("route-orig-code"),
    routeOrigCity: document.getElementById("route-orig-city"),
    routeDestCode: document.getElementById("route-dest-code"),
    routeDestCity: document.getElementById("route-dest-city"),
    telAlt: document.getElementById("tel-alt"),
    telVrate: document.getElementById("tel-vrate"),
    telGs: document.getElementById("tel-gs"),
    telHdg: document.getElementById("tel-hdg"),
    telDist: document.getElementById("tel-dist"),
    telBrg: document.getElementById("tel-brg"),
    telSquawk: document.getElementById("tel-squawk"),
    telReg: document.getElementById("tel-reg"),
    focusMeta: document.getElementById("focus-meta"),
    focusRadioLog: document.getElementById("focus-radio-log"),
    listCount: document.getElementById("list-count"),
    flightList: document.getElementById("flight-list"),
    btnMap: document.getElementById("btn-map"),
    btnSweep: document.getElementById("btn-sweep"),
    btnTrails: document.getElementById("btn-trails"),
    btnWxRadar: document.getElementById("btn-wx-radar"),
    btnWaypoints: document.getElementById("btn-waypoints"),
    btnLabels: document.getElementById("btn-labels"),
    btnFilter: document.getElementById("btn-filter"),
    btnAtc: document.getElementById("btn-atc"),
    btnPanel: document.getElementById("btn-panel"),
    atcBar: document.getElementById("atc-caption-bar"),
    atcAudioCtrls: document.getElementById("atc-audio-ctrls"),
    routeSrcBadge: document.getElementById("route-src-badge"),
    atcRxDot: document.getElementById("atc-rx-dot"),
    atcFreqLabel: document.getElementById("atc-freq-label"),
    atcFlowPill: document.getElementById("atc-flow-pill"),
    atcAlertPill: document.getElementById("atc-alert-pill"),
    atcMatchPill: document.getElementById("atc-match-pill"),
    atcText: document.getElementById("atc-text"),
    btnAtcMute: document.getElementById("btn-atc-mute"),
    atcVolSlider: document.getElementById("atc-vol-slider"),
    atcAudio: document.getElementById("atc-audio"),
    chkAtcEnabled: document.getElementById("chk-atc-enabled"),
    inputAtcStt: document.getElementById("input-atc-stt"),
    inputAtcTap: document.getElementById("input-atc-tap"),
    inputAtcHl: document.getElementById("input-atc-hl"),
    atcSttStatus: document.getElementById("atc-stt-status"),
    btnAtcTest: document.getElementById("btn-atc-test"),
    btnSettings: document.getElementById("btn-settings"),
    settingsBackdrop: document.getElementById("settings-backdrop"),
    settingsForm: document.getElementById("settings-form"),
    presetSelect: document.getElementById("preset-select"),
    inputStation: document.getElementById("input-station"),
    inputLat: document.getElementById("input-lat"),
    inputLon: document.getElementById("input-lon"),
    inputRadius: document.getElementById("input-radius"),
    inputPoll: document.getElementById("input-poll"),
    inputUnits: document.getElementById("input-units"),
    inputWxName: document.getElementById("input-wx-name"),
    inputWxLat: document.getElementById("input-wx-lat"),
    inputWxLon: document.getElementById("input-wx-lon"),
    chkCarEnabled: document.getElementById("chk-car-enabled"),
    inputCarInterval: document.getElementById("input-car-interval"),
    inputDurSfo: document.getElementById("input-dur-sfo"),
    inputDurSfoDep: document.getElementById("input-dur-sfo-dep"),
    inputDurHnl: document.getElementById("input-dur-hnl"),
    inputDurHnlDep: document.getElementById("input-dur-hnl-dep"),
    chkEmergency: document.getElementById("chk-emergency"),
    chkNightSched: document.getElementById("chk-night-sched"),
    inputNightStart: document.getElementById("input-night-start"),
    inputNightEnd: document.getElementById("input-night-end"),
    inputNightBright: document.getElementById("input-night-bright"),
    nightBrightVal: document.getElementById("night-bright-val"),
    chkUnifiEnabled: document.getElementById("chk-unifi-enabled"),
    inputUnifiUrl: document.getElementById("input-unifi-url"),
    inputUnifiSite: document.getElementById("input-unifi-site"),
    inputUnifiKey: document.getElementById("input-unifi-key"),
    unifiKeyHint: document.getElementById("unifi-key-hint"),
    chkUnifiSsl: document.getElementById("chk-unifi-ssl"),
    chkAirlabsEnabled: document.getElementById("chk-airlabs-enabled"),
    inputAirlabsKey: document.getElementById("input-airlabs-key"),
    airlabsKeyHint: document.getElementById("airlabs-key-hint"),
    chkAirlabsHnl: document.getElementById("chk-airlabs-hnl"),
    btnAirlabsSync: document.getElementById("btn-airlabs-sync"),
    airlabsStatusLine: document.getElementById("airlabs-status-line"),
    settingsError: document.getElementById("settings-error"),
    settingsHost: document.getElementById("settings-host"),
    btnCloseSettings: document.getElementById("btn-close-settings"),
    btnFullscreen: document.getElementById("btn-fullscreen"),
    rangeButtons: Array.from(document.querySelectorAll("[data-range]")),
    slides: Array.from(document.querySelectorAll(".slide")),
    dockPills: Array.from(document.querySelectorAll(".dock-pill")),
    dockProgressFill: document.getElementById("dock-progress-fill"),
    dockCountdown: document.getElementById("dock-countdown"),
    btnPrevSlide: document.getElementById("btn-prev-slide"),
    btnPlayPause: document.getElementById("btn-play-pause"),
    btnNextSlide: document.getElementById("btn-next-slide"),
    tabButtons: Array.from(document.querySelectorAll(".tab-btn")),
    tabPanes: Array.from(document.querySelectorAll(".tab-pane")),
  };

  const ctx = els.canvas.getContext("2d");

  // Expose minimal shared hub so panels.js stays decoupled and clean.
  const hub = {
    getConfig: () => state.config,
    getRadarState: () => state.data,
    getActiveSlide: () => state.activeSlide,
    getTileImage,
    latLonToMercator,
    toRad,
    toDeg,
    onSlideChangeCallbacks: [],
    onConfigChangeCallbacks: [],
  };
  window.RadarHub = hub;

  /* ---------- Projection & Formatting Helpers ---------- */
  function toRad(deg) { return (deg * Math.PI) / 180; }
  function toDeg(rad) { return (rad * 180) / Math.PI; }

  function latLonToMercator(lat, lon, z) {
    const clamped = Math.max(-85.0511, Math.min(85.0511, lat));
    const n = Math.pow(2, z);
    const x = ((lon + 180) / 360) * n * 256;
    const rad = toRad(clamped);
    const y = ((1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) / 2) * n * 256;
    return { x, y };
  }

  function chooseMapZoom(radiusNm, radiusPx, centerLat, layer) {
    const cosLat = Math.max(0.25, Math.cos(toRad(centerLat)));
    const nmPerPx = radiusNm / Math.max(120, radiusPx);
    const metersPerPx = nmPerPx * 1852;
    const z = Math.log2((156543.03392 * cosLat) / metersPerPx);
    const maxZ = layer === "sat" ? 18 : 12;
    return Math.max(5, Math.min(maxZ, Math.round(z)));
  }

  function projectToCanvas(lat, lon, cfg) {
    const cZoom = state.mapZoom || chooseMapZoom(cfg.radius_nm, state.radiusPx, cfg.lat, cfg.map_layer);
    const c = latLonToMercator(cfg.lat, cfg.lon, cZoom);
    const p = latLonToMercator(lat, lon, cZoom);
    const scale = state.pxPerWorldPx || 1;
    return {
      x: state.cx + (p.x - c.x) * scale,
      y: state.cy + (p.y - c.y) * scale,
    };
  }

  function getStationViewConfig() {
    if (!state.config) return null;
    const meta = currentRadarMeta();
    const st = (state.data && state.data.station_id === meta.station && state.data.view === meta.view && state.data.station)
      || (meta.cfgKey ? (state.config[meta.cfgKey] || {}) : null);
    if (st) {
      const baseR = st.radius_nm != null ? Number(st.radius_nm) : state.config.radius_nm;
      const effR = (meta.view === "dep" && state.surfaceZoomOverride != null) ? state.surfaceZoomOverride : baseR;
      return {
        ...state.config,
        map_layer: st.map_layer || meta.layer,
        view: meta.view,
        station_name: st.station_name || meta.title,
        airport_code: st.airport_code || meta.station.toUpperCase(),
        lat: st.lat != null ? st.lat : state.config.lat,
        lon: st.lon != null ? st.lon : state.config.lon,
        radius_nm: effR,
        filter_mode: st.filter_mode || state.config.filter_mode,
      };
    }
    return {
      ...state.config,
      map_layer: meta.layer,
      view: meta.view,
      airport_code: state.config.airport_code || "SFO",
    };
  }

  function getRainTileImage(ts, z, x, y) {
    const key = `${ts}/${z}/${x}/${y}`;
    let entry = state.rainTiles.get(key);
    if (entry) return entry;
    const img = new Image();
    entry = { img, loaded: false, failed: false };
    img.onload = () => { entry.loaded = true; };
    img.onerror = () => { entry.failed = true; };
    img.src = `/api/rain/${ts}/${z}/${x}/${y}.png`;
    if (state.rainTiles.size > 260) {
      state.rainTiles.delete(state.rainTiles.keys().next().value);
    }
    state.rainTiles.set(key, entry);
    return entry;
  }

  function updateProjectionScale() {
    const cfg = getStationViewConfig();
    if (!cfg) return;
    const z = chooseMapZoom(cfg.radius_nm, state.radiusPx, cfg.lat, cfg.map_layer);
    const cosLat = Math.max(0.25, Math.cos(toRad(cfg.lat)));
    const worldMetersPerPx = (156543.03392 * cosLat) / Math.pow(2, z);
    const targetMetersPerPx = (cfg.radius_nm * 1852) / Math.max(100, state.radiusPx);
    state.mapZoom = z;
    state.pxPerWorldPx = worldMetersPerPx / targetMetersPerPx;
  }

  function deadReckon(ac, nowSec) {
    if (ac.on_ground || ac.gs_kt == null || ac.track == null || ac.gs_kt < 15) {
      return { lat: ac.lat, lon: ac.lon };
    }
    const elapsed = Math.max(0, Math.min(18, nowSec - (ac.source_ts || nowSec)));
    if (elapsed < 0.05) return { lat: ac.lat, lon: ac.lon };
    const distNm = (ac.gs_kt / 3600) * elapsed;
    const dRad = distNm / EARTH_RADIUS_NM;
    const brg = toRad(ac.track);
    const lat1 = toRad(ac.lat);
    const lon1 = toRad(ac.lon);
    const lat2 = Math.asin(Math.sin(lat1) * Math.cos(dRad) + Math.cos(lat1) * Math.sin(dRad) * Math.cos(brg));
    const lon2 = lon1 + Math.atan2(Math.sin(brg) * Math.sin(dRad) * Math.cos(lat1), Math.cos(dRad) - Math.sin(lat1) * Math.sin(lat2));
    return { lat: toDeg(lat2), lon: toDeg(lon2) };
  }

  function phaseColor(phase) {
    if (phase === "T/O") return "#34d399";
    if (phase === "DEP") return "#22d3ee";
    if (phase === "TAXI") return "#facc15";
    if (phase === "LND") return "#f97316";
    if (phase === "APP") return "#fb923c";
    if (phase === "GATE") return "#94a3b8";
    return "#60a5fa";
  }

  function altitudeColor(ac) {
    if (ac.is_emergency) return "#ef4444";
    if (isSurfaceView() && ac.flight_phase) return phaseColor(ac.flight_phase);
    if (ac.on_ground || ac.alt_ft == null || ac.alt_ft < 1500) return "#fb923c";
    if (ac.alt_ft < 8000) return "#facc15";
    if (ac.alt_ft < 18000) return "#34d399";
    if (ac.alt_ft < 30000) return "#22d3ee";
    return "#60a5fa";
  }

  function cardinal(deg) {
    const dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
    return dirs[Math.round((((deg % 360) + 360) % 360) / 22.5) % 16];
  }

  function displayLabel(ac) { return ac.callsign || ac.reg || ac.hex.toUpperCase(); }

  function fmtAlt(ft, onGround, units) {
    if (onGround) return "GND";
    if (ft == null) return "—";
    if (units === "metric") return `${Math.round(ft * FT_TO_M).toLocaleString()} m`;
    return `${Math.round(ft).toLocaleString()} ft`;
  }

  function fmtShortAlt(ac, units) {
    if (ac.on_ground) return "GND";
    if (ac.alt_ft == null) return "---";
    if (units === "metric") {
      const m = Math.round(ac.alt_ft * FT_TO_M);
      return m >= 1000 ? `${(m / 1000).toFixed(1)}km` : `${m}m`;
    }
    if (ac.alt_ft >= 18000) return `FL${String(Math.round(ac.alt_ft / 100)).padStart(3, "0")}`;
    return `${Math.round(ac.alt_ft).toLocaleString()}`;
  }

  function fmtSpeed(kt, units) {
    if (kt == null) return "—";
    if (units === "metric") return `${Math.round(kt * KT_TO_KMH)} km/h`;
    return `${Math.round(kt)} kt`;
  }

  function fmtDist(nm, units) {
    if (nm == null) return "—";
    if (units === "metric") return `${(nm * NM_TO_KM).toFixed(1)} km`;
    return `${nm.toFixed(1)} NM`;
  }

  function fmtCoords(lat, lon) {
    const ns = lat >= 0 ? "N" : "S";
    const ew = lon >= 0 ? "E" : "W";
    return `${Math.abs(lat).toFixed(4)}°${ns}  ${Math.abs(lon).toFixed(4)}°${ew}`;
  }

  function vrateArrow(vrate) {
    if (vrate == null) return "";
    if (vrate > 250) return "▲";
    if (vrate < -250) return "▼";
    return "—";
  }

  /* ---------- Tile Cache ---------- */
  function getTileImage(z, x, y, onLoad, layer) {
    const lk = layer === "sat" ? "sat" : "dark";
    const key = `${lk}:${z}/${x}/${y}`;
    let entry = state.tiles.get(key);
    if (entry) {
      if (onLoad && !entry.loaded && !entry.failed) entry.listeners.add(onLoad);
      return entry;
    }
    const img = new Image();
    const listeners = new Set();
    if (onLoad) listeners.add(onLoad);
    entry = { img, loaded: false, failed: false, listeners };
    img.onload = () => {
      entry.loaded = true;
      const cbs = Array.from(entry.listeners);
      entry.listeners.clear();
      for (const cb of cbs) { try { cb(); } catch (_e) { /* ignore */ } }
    };
    img.onerror = () => {
      entry.failed = true;
      entry.listeners.clear();
    };
    img.src = lk === "sat" ? `/api/tile/sat/${z}/${x}/${y}.png` : `/api/tile/${z}/${x}/${y}.png?v=esri`;
    if (state.tiles.size > 320) {
      const oldestKey = state.tiles.keys().next().value;
      state.tiles.delete(oldestKey);
    }
    state.tiles.set(key, entry);
    return entry;
  }

  /* ---------- Carousel & Night Schedule ---------- */
  function parseHHMM(str) {
    const m = /^(\d{2}):(\d{2})$/.exec(String(str || ""));
    if (!m) return null;
    return Number(m[1]) * 60 + Number(m[2]);
  }

  function isInNightWindow(car) {
    if (!car || !car.night_schedule_enabled) return false;
    const s = parseHHMM(car.night_start);
    const e = parseHHMM(car.night_end);
    if (s == null || e == null || s === e) return false;
    const now = new Date();
    const cur = now.getHours() * 60 + now.getMinutes();
    if (s < e) return cur >= s && cur < e;
    return cur >= s || cur < e;
  }

  function getRotationScreens() {
    const car = state.config && state.config.carousel;
    if (car && Array.isArray(car.screens) && car.screens.length > 0) {
      return car.screens.filter((id) => SLIDE_IDS.includes(id));
    }
    return SLIDE_IDS.slice();
  }

  function applyNightDimmer() {
    const car = state.config && state.config.carousel;
    const bright = car && car.night_brightness != null ? Number(car.night_brightness) : 45;
    if (state.activeSlide === "clock") {
      const opacity = Math.max(0, Math.min(0.85, 1 - bright / 100));
      els.nightDimmer.style.opacity = opacity.toFixed(2);
    } else {
      els.nightDimmer.style.opacity = "0";
    }
  }

  function getSlideDurationMs(slideId) {
    const car = state.config && state.config.carousel;
    const durs = (car && car.screen_durations) || {};
    const custom = durs[slideId];
    const sec = custom != null ? Number(custom) : Number((car && car.interval_sec) || 40);
    return Math.max(10, Math.min(600, Number.isFinite(sec) ? sec : 40)) * 1000;
  }

  function formatCountdown(remSec) {
    const s = Math.max(0, Math.ceil(remSec));
    if (s >= 60) {
      const m = Math.floor(s / 60);
      const r = s % 60;
      return `${m}:${String(r).padStart(2, "0")}`;
    }
    return `${s}s`;
  }

  function goToSlide(targetId, directionHint) {
    if (!SLIDE_IDS.includes(targetId)) return;
    const prevId = state.activeSlide;
    if (prevId === targetId) {
      state.carouselElapsedMs = 0;
      return;
    }
    const prevIdx = SLIDE_IDS.indexOf(prevId);
    const nextIdx = SLIDE_IDS.indexOf(targetId);
    const dir = directionHint || (nextIdx >= prevIdx ? 1 : -1);
    const prevDomId = isRadarSlide(prevId) ? "radar" : prevId;
    const nextDomId = isRadarSlide(targetId) ? "radar" : targetId;

    if (prevDomId !== nextDomId) {
      for (const s of els.slides) {
        const sid = s.dataset.slide;
        s.classList.remove("leaving-left", "leaving-right");
        if (sid === prevDomId) {
          s.classList.add(dir > 0 ? "leaving-left" : "leaving-right");
          s.classList.remove("active");
        } else if (sid === nextDomId) {
          s.classList.add("active");
        } else {
          s.classList.remove("active");
        }
      }
    } else if (els.workspaceEl) {
      els.workspaceEl.classList.remove("station-switching");
      void els.workspaceEl.offsetWidth;
      els.workspaceEl.classList.add("station-switching");
    }

    state.activeSlide = targetId;
    state.carouselElapsedMs = 0;
    els.app.dataset.activeSlide = targetId;
    els.viewBadge.textContent = SLIDE_TITLES[targetId] || "";
    syncCarouselDock();
    applyNightDimmer();

    if (isRadarSlide(targetId)) {
      state.selectedHex = null;
      state.data = state.viewData[targetId] || null;
      state.atcHighlight = null;
      const meta = currentRadarMeta(targetId);
      if (meta.view === "dep") {
        state.surfaceAutoZoomPaused = false;
        state.surfaceZoomOverride = meta.ranges[0];
      } else {
        state.surfaceZoomOverride = null;
      }
      resizeCanvas();
      updateProjectionScale();
      renderUI();
      fetchState(targetId);
      pollAtcStatus();
      syncAtcAudio();
      startRadarLoop();
    } else {
      syncAtcAudio();
    }
    for (const cb of hub.onSlideChangeCallbacks) {
      try { cb(targetId, prevId); } catch (_e) { /* keep carousel resilient */ }
    }
  }

  function stepSlide(delta) {
    const list = getRotationScreens();
    const pool = list.length ? list : SLIDE_IDS;
    const idx = pool.indexOf(state.activeSlide);
    const next = idx === -1 ? 0 : (idx + delta + pool.length) % pool.length;
    goToSlide(pool[next], delta >= 0 ? 1 : -1);
  }

  function syncCarouselDock() {
    const car = (state.config && state.config.carousel) || { enabled: true, interval_sec: 40, screens: SLIDE_IDS };
    const enabledSet = new Set(car.screens || SLIDE_IDS);
    for (const p of els.dockPills) {
      const id = p.dataset.goto;
      p.classList.toggle("active", id === state.activeSlide);
      p.classList.toggle("disabled-rot", !enabledSet.has(id));
    }
    const running = !!car.enabled && !state.carouselPaused && !state.nightOverrideActive;
    els.btnPlayPause.textContent = running ? "⏸" : "▶";
    els.btnPlayPause.title = running ? "Pause rotation (Space)" : "Resume rotation (Space)";
  }

  function tickCarousel() {
    const nowMs = performance.now();
    const dtMs = Math.min(1000, Math.max(0, nowMs - state.carouselLastTick));
    state.carouselLastTick = nowMs;
    const car = state.config && state.config.carousel;
    const settingsOpen = !els.settingsBackdrop.classList.contains("hidden");

    if (car) {
      const nightNow = isInNightWindow(car);
      if (nightNow && !state.nightOverrideActive) {
        state.nightOverrideActive = true;
        if (state.activeSlide !== "clock") goToSlide("clock", 1);
      } else if (!nightNow && state.nightOverrideActive) {
        state.nightOverrideActive = false;
        syncCarouselDock();
      }
      applyNightDimmer();

      const intervalMs = getSlideDurationMs(state.activeSlide);
      const shouldAdvance = car.enabled && !state.carouselPaused && !state.nightOverrideActive && !settingsOpen && (car.screens || []).length > 1;
      if (shouldAdvance) {
        state.carouselElapsedMs += dtMs;
        // Cycle zoomed surface views through 1.5 -> 2.2/2.4 -> 4 -> 8 NM across the 5m dwell (local only, zero config writes).
        if (isSurfaceView() && !state.surfaceAutoZoomPaused) {
          const ranges = currentRadarMeta().ranges || [];
          if (ranges.length > 1) {
            const zIdx = Math.min(ranges.length - 1, Math.floor((state.carouselElapsedMs / intervalMs) * ranges.length));
            const desiredR = ranges[zIdx];
            if (state.surfaceZoomOverride !== desiredR) {
              state.surfaceZoomOverride = desiredR;
              updateProjectionScale();
              renderUI();
            }
          }
        }
        const pct = Math.min(100, (state.carouselElapsedMs / intervalMs) * 100);
        els.dockProgressFill.style.width = `${pct.toFixed(1)}%`;
        const rem = Math.max(0, Math.ceil((intervalMs - state.carouselElapsedMs) / 1000));
        els.dockCountdown.textContent = formatCountdown(rem);
        if (state.carouselElapsedMs >= intervalMs) {
          stepSlide(1);
        }
      } else {
        els.dockProgressFill.style.width = "0%";
        els.dockCountdown.textContent = state.nightOverrideActive ? "NIGHT" : "PAUSED";
      }
    }
  }

  /* ---------- Radar Canvas Sizing ---------- */
  function resizeCanvas() {
    const parent = els.canvas.parentElement;
    if (!parent) return;
    const rect = parent.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
    state.dpr = Math.min(2, window.devicePixelRatio || 1);
    state.width = Math.max(200, Math.floor(rect.width));
    state.height = Math.max(200, Math.floor(rect.height));
    els.canvas.width = Math.floor(state.width * state.dpr);
    els.canvas.height = Math.floor(state.height * state.dpr);
    ctx.setTransform(state.dpr, 0, 0, state.dpr, 0, 0);

    const topPad = 24;
    const bottomPad = 50;
    const sidePad = 20;
    const availW = Math.max(160, state.width - sidePad * 2);
    const availH = Math.max(160, state.height - topPad - bottomPad);
    state.cx = state.width / 2;
    state.cy = topPad + availH / 2;
    state.radiusPx = Math.max(85, Math.min(availW, availH) * 0.455);
    const bgGrad = ctx.createRadialGradient(state.cx, state.cy, state.radiusPx * 0.1, state.cx, state.cy, Math.max(state.width, state.height) * 0.72);
    bgGrad.addColorStop(0, "#0a1a26");
    bgGrad.addColorStop(0.65, "#060d13");
    bgGrad.addColorStop(1, "#030608");
    state.bgGrad = bgGrad;
    updateProjectionScale();
  }

  /* ---------- Filtering & Selection ---------- */
  function applyFilter(list, mode) {
    if (mode === "arrivals") return list.filter((ac) => ac.flight_role === "arrival" && !ac.on_ground);
    if (mode === "departures") return list.filter((ac) => ac.flight_role === "departure" || ac.flight_role === "surface");
    if (mode === "airport") return list.filter((ac) => !!ac.is_home_airport_traffic);
    if (mode === "all") return list;
    if (mode === "airborne") return list.filter((ac) => !ac.on_ground);
    if (mode === "commercial") return list.filter((ac) => ac.is_commercial && !ac.on_ground);
    if (mode === "ga_heli") return list.filter((ac) => ac.ac_class === "ga" || ac.ac_class === "heli");
    return list;
  }

  function getActiveFocusAircraft() {
    if (!state.data) return null;
    if (state.selectedHex) {
      const pinned = state.data.aircraft.find((ac) => ac.hex === state.selectedHex);
      if (pinned) return { ac: pinned, pinned: true };
      state.selectedHex = null;
    }
    const candidate = state.filteredAircraft.find((ac) => !ac.on_ground) || state.filteredAircraft[0] || null;
    return candidate ? { ac: candidate, pinned: false } : null;
  }

  /* ---------- Aircraft Vector Silhouettes ---------- */
  function drawRadioHighlight(x, y) {
    const t = state.atcPulsePhase;
    ctx.save();
    for (let k = 0; k < 2; k++) {
      const p = (t + k * 0.5) % 1;
      const rad = 14 + p * 34;
      const alpha = (1 - p) * 0.78;
      ctx.beginPath();
      ctx.arc(x, y, rad, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(52, 211, 153, ${alpha.toFixed(3)})`;
      ctx.lineWidth = 2.2 - p * 0.9;
      ctx.stroke();
    }
    ctx.beginPath();
    ctx.arc(x, y, 16, 0, Math.PI * 2);
    ctx.strokeStyle = "#34d399";
    ctx.lineWidth = 2.4;
    ctx.stroke();
    ctx.restore();
  }

  function drawAircraftIcon(ac, x, y, color, isSelected, isClosest, isTalking) {
    if (isTalking) drawRadioHighlight(x, y);
    const surface = isSurfaceView();
    const isParked = surface && ac.flight_phase === "GATE" && !isSelected && !isClosest && !isTalking;
    if (isParked) {
      ctx.save();
      ctx.fillStyle = "rgba(148, 163, 184, 0.78)";
      ctx.strokeStyle = "rgba(4, 10, 18, 0.85)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(x, y, 3.6, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.restore();
      return;
    }

    const size = (isSelected ? 1.25 : 1.0) * (surface ? ((state.surfaceZoomOverride || 2.2) <= 2.5 ? 1.3 : 1.05) : 1.0);
    const hdgRad = toRad((ac.track != null ? ac.track : 0) - 90);

    if (isSelected || isClosest) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(x, y, isSelected ? 15 : 13, 0, Math.PI * 2);
      ctx.strokeStyle = isSelected ? "#22d3ee" : "rgba(52, 211, 153, 0.7)";
      ctx.lineWidth = isSelected ? 1.8 : 1.2;
      if (!isSelected) ctx.setLineDash([3, 3]);
      ctx.stroke();
      ctx.restore();
    }

    if (!ac.on_ground && ac.gs_kt != null && ac.track != null && ac.gs_kt > 40) {
      const vecLen = Math.min(34, Math.max(8, (ac.gs_kt / 450) * 28));
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.lineTo(x + Math.cos(hdgRad) * vecLen, y + Math.sin(hdgRad) * vecLen);
      ctx.strokeStyle = color;
      ctx.globalAlpha = 0.45;
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.restore();
    }

    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(hdgRad + Math.PI / 2);
    ctx.scale(size, size);
    ctx.fillStyle = color;

    if (ac.ac_class === "heli") {
      ctx.beginPath();
      ctx.ellipse(0, 0, 3.2, 5.2, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(-7.5, -5.5); ctx.lineTo(7.5, 4.5);
      ctx.moveTo(7.5, -5.5); ctx.lineTo(-7.5, 4.5);
      ctx.moveTo(0, 5); ctx.lineTo(0, 9.5);
      ctx.stroke();
    } else if (ac.ac_class === "heavy") {
      ctx.beginPath();
      ctx.moveTo(0, -10.5); ctx.lineTo(1.8, -3.2); ctx.lineTo(11, 2.2); ctx.lineTo(11, 4.2);
      ctx.lineTo(1.8, 1.4); ctx.lineTo(1.3, 6.8); ctx.lineTo(4.6, 9.2); ctx.lineTo(4.6, 10.6);
      ctx.lineTo(0, 9.0); ctx.lineTo(-4.6, 10.6); ctx.lineTo(-4.6, 9.2); ctx.lineTo(-1.3, 6.8);
      ctx.lineTo(-1.8, 1.4); ctx.lineTo(-11, 4.2); ctx.lineTo(-11, 2.2); ctx.lineTo(-1.8, -3.2);
      ctx.closePath();
      ctx.fill();
    } else if (ac.ac_class === "ga") {
      ctx.beginPath();
      ctx.moveTo(0, -7.8); ctx.lineTo(1.1, -2.0); ctx.lineTo(8.0, -0.8); ctx.lineTo(8.0, 1.0);
      ctx.lineTo(1.1, 0.8); ctx.lineTo(0.8, 4.6); ctx.lineTo(3.2, 6.0); ctx.lineTo(3.2, 7.1);
      ctx.lineTo(0, 6.4); ctx.lineTo(-3.2, 7.1); ctx.lineTo(-3.2, 6.0); ctx.lineTo(-0.8, 4.6);
      ctx.lineTo(-1.1, 0.8); ctx.lineTo(-8.0, 1.0); ctx.lineTo(-8.0, -0.8); ctx.lineTo(-1.1, -2.0);
      ctx.closePath();
      ctx.fill();
    } else {
      ctx.beginPath();
      ctx.moveTo(0, -9.0); ctx.lineTo(1.4, -2.6); ctx.lineTo(9.0, 2.0); ctx.lineTo(9.0, 3.6);
      ctx.lineTo(1.4, 1.2); ctx.lineTo(1.0, 5.6); ctx.lineTo(3.8, 7.6); ctx.lineTo(3.8, 8.9);
      ctx.lineTo(0, 7.6); ctx.lineTo(-3.8, 8.9); ctx.lineTo(-3.8, 7.6); ctx.lineTo(-1.0, 5.6);
      ctx.lineTo(-1.4, 1.2); ctx.lineTo(-9.0, 3.6); ctx.lineTo(-9.0, 2.0); ctx.lineTo(-1.4, -2.6);
      ctx.closePath();
      ctx.fill();
    }
    ctx.restore();
  }

  /* ---------- Radar Render Loop (capped at 24 fps & pauses off-slide to save Pi CPU) ---------- */
  function scheduleNextRadarFrame() {
    clearTimeout(state.radarFrameTimer);
    if (!isRadarSlide(state.activeSlide)) {
      state.radarRafActive = false;
      return;
    }
    state.radarFrameTimer = setTimeout(() => {
      if (!isRadarSlide(state.activeSlide)) {
        state.radarRafActive = false;
        return;
      }
      requestAnimationFrame(renderFrame);
    }, RADAR_FRAME_MS);
  }

  function startRadarLoop() {
    if (state.radarRafActive) return;
    state.radarRafActive = true;
    state.lastFrameTs = performance.now() - RADAR_FRAME_MS;
    requestAnimationFrame(renderFrame);
  }

  function drawWeatherRadar(cfg) {
    if (!cfg.show_weather_radar) {
      if (els.wxRadarStatus) els.wxRadarStatus.classList.add("hidden");
      return;
    }
    const frames = state.rainFrames || [];
    if (els.wxRadarStatus) els.wxRadarStatus.classList.remove("hidden");
    if (frames.length === 0) {
      if (els.wxRadarStatus) els.wxRadarStatus.textContent = "WX CLEAR";
      return;
    }
    const idx = state.rainFrameIdx % frames.length;
    const frame = frames[idx];
    // RainViewer free public tier serves real radar tiles up to z=7; scale smoothly above z=7.
    const rainZ = Math.min(7, state.mapZoom);
    const rainScale = state.pxPerWorldPx * Math.pow(2, state.mapZoom - rainZ);
    const rainTilePx = 256 * rainScale;
    const centerRain = latLonToMercator(cfg.lat, cfg.lon, rainZ);
    const maxTile = (1 << rainZ) - 1;
    const minX = Math.floor((centerRain.x - state.cx / rainScale) / 256);
    const maxX = Math.floor((centerRain.x + (state.width - state.cx) / rainScale) / 256);
    const minY = Math.max(0, Math.floor((centerRain.y - state.cy / rainScale) / 256));
    const maxY = Math.min(maxTile, Math.floor((centerRain.y + (state.height - state.cy) / rainScale) / 256));

    ctx.save();
    ctx.globalAlpha = isSurfaceView() ? 0.28 : 0.46;
    for (let tx = minX; tx <= maxX; tx++) {
      const wrappedX = ((tx % (maxTile + 1)) + (maxTile + 1)) % (maxTile + 1);
      for (let ty = minY; ty <= maxY; ty++) {
        const entry = getRainTileImage(frame.time, rainZ, wrappedX, ty);
        if (entry.loaded) {
          const dx = state.cx + (tx * 256 - centerRain.x) * rainScale;
          const dy = state.cy + (ty * 256 - centerRain.y) * rainScale;
          ctx.drawImage(entry.img, dx, dy, rainTilePx + 0.8, rainTilePx + 0.8);
        }
      }
    }
    ctx.restore();

    if (els.wxRadarStatus) {
      const d = new Date(frame.time * 1000);
      const tStr = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true });
      els.wxRadarStatus.textContent = `WX ${tStr} (${idx + 1}/${frames.length})`;
    }
  }

  function drawWaypoints(cfg, occupiedBoxes) {
    if (!cfg.show_waypoints) return;
    const list = state.data.waypoints || [];
    for (const wp of list) {
      const p = projectToCanvas(wp.lat, wp.lon, cfg);
      if (p.x < 10 || p.x > state.width - 10 || p.y < 10 || p.y > state.height - 10) continue;
      const isVor = wp.kind === "vor";
      ctx.save();
      if (isVor) {
        const r = 4;
        ctx.strokeStyle = "rgba(103, 232, 249, 0.56)";
        ctx.fillStyle = "rgba(103, 232, 249, 0.08)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(p.x, p.y - r);
        ctx.lineTo(p.x + r, p.y);
        ctx.lineTo(p.x, p.y + r);
        ctx.lineTo(p.x - r, p.y);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = "rgba(165, 243, 252, 0.72)";
        ctx.beginPath(); ctx.arc(p.x, p.y, 1.1, 0, Math.PI * 2); ctx.fill();
      } else {
        const r = 3.5;
        ctx.strokeStyle = "rgba(148, 163, 184, 0.52)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(p.x, p.y - r);
        ctx.lineTo(p.x + r, p.y + r * 0.8);
        ctx.lineTo(p.x - r, p.y + r * 0.8);
        ctx.closePath();
        ctx.stroke();
      }
      ctx.font = isVor ? "600 9px ui-monospace, Menlo, monospace" : "500 8.5px ui-monospace, Menlo, monospace";
      const tw = ctx.measureText(wp.code).width;
      const lx = p.x + 6;
      const ly = p.y + 3;
      const box = { x: lx - 1, y: ly - 9, w: tw + 2, h: 11 };
      const collides = occupiedBoxes.some((b) => !(box.x + box.w < b.x || box.x > b.x + b.w || box.y + box.h < b.y || box.y > b.y + b.h));
      if (!collides && lx + tw < state.width - 4) {
        occupiedBoxes.push(box);
        ctx.lineJoin = "round";
        ctx.lineWidth = 2.6;
        ctx.strokeStyle = "rgba(3, 8, 14, 0.88)";
        ctx.strokeText(wp.code, lx, ly);
        ctx.fillStyle = isVor ? "rgba(125, 240, 255, 0.86)" : "rgba(203, 213, 225, 0.8)";
        ctx.fillText(wp.code, lx, ly);
      }
      ctx.restore();
    }
  }

  function drawRunways(cfg, occupiedBoxes) {
    const twy = (state.data && state.data.taxiways) || { segments: [], labels: [] };
    if (cfg.radius_nm <= 4.0 && twy.segments && twy.segments.length) {
      ctx.save();
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      for (const seg of twy.segments) {
        const pts = seg.pts;
        if (!pts || pts.length < 2) continue;
        ctx.strokeStyle = seg.major
          ? (cfg.radius_nm <= 1.5 ? "rgba(250, 204, 21, 0.56)" : "rgba(250, 204, 21, 0.36)")
          : (cfg.radius_nm <= 1.5 ? "rgba(250, 204, 21, 0.36)" : "rgba(250, 204, 21, 0.2)");
        ctx.lineWidth = seg.major ? (cfg.radius_nm <= 0.6 ? 2.4 : 1.5) : (cfg.radius_nm <= 0.6 ? 1.5 : 0.9);
        ctx.beginPath();
        for (let i = 0; i < pts.length; i++) {
          const pt = projectToCanvas(pts[i][0], pts[i][1], cfg);
          if (i === 0) ctx.moveTo(pt.x, pt.y);
          else ctx.lineTo(pt.x, pt.y);
        }
        ctx.stroke();
      }
      ctx.restore();
    }

    const list = (state.data && state.data.runways) || [];
    if (!list.length) return;
    const pxPerNm = state.radiusPx / Math.max(0.25, cfg.radius_nm);
    const pxPerFt = pxPerNm / 6076.12;
    for (const rwy of list) {
      const p1 = projectToCanvas(rwy.lat1, rwy.lon1, cfg);
      const p2 = projectToCanvas(rwy.lat2, rwy.lon2, cfg);
      const wPx = Math.max(4, Math.min(34, (rwy.width_ft || 150) * pxPerFt * (cfg.radius_nm <= 0.8 ? 1.15 : 1.6)));
      const dx = p2.x - p1.x;
      const dy = p2.y - p1.y;
      const len = Math.hypot(dx, dy) || 1;
      const ux = dx / len;
      const uy = dy / len;
      const nxu = -uy;
      const nyu = ux;

      ctx.save();
      ctx.lineCap = "butt";
      // Dark outer shoulder outline
      ctx.strokeStyle = "rgba(3, 8, 16, 0.88)";
      ctx.lineWidth = wPx + 4;
      ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      // Runway surface
      ctx.strokeStyle = cfg.radius_nm <= 0.8 ? "rgba(15, 23, 36, 0.72)" : "rgba(30, 41, 59, 0.78)";
      ctx.lineWidth = wPx;
      ctx.beginPath(); ctx.moveTo(p1.x, p1.y); ctx.lineTo(p2.x, p2.y); ctx.stroke();
      // Painted edge lines at close zoom
      if (cfg.radius_nm <= 2.4 && wPx >= 8) {
        ctx.strokeStyle = "rgba(226, 232, 240, 0.5)";
        ctx.lineWidth = 1;
        const eo = wPx * 0.45;
        ctx.beginPath();
        ctx.moveTo(p1.x + nxu * eo, p1.y + nyu * eo); ctx.lineTo(p2.x + nxu * eo, p2.y + nyu * eo);
        ctx.moveTo(p1.x - nxu * eo, p1.y - nyu * eo); ctx.lineTo(p2.x - nxu * eo, p2.y - nyu * eo);
        ctx.stroke();
      }
      // Piano-key threshold stripes at close surface zoom
      if (wPx >= 11 && len >= 140) {
        const stripeLen = Math.min(18, len * 0.045);
        const nStripes = wPx >= 18 ? 6 : 4;
        ctx.strokeStyle = "rgba(241, 245, 249, 0.82)";
        ctx.lineWidth = 1.4;
        for (const [endP, dir] of [[p1, 1], [p2, -1]]) {
          for (let s = 0; s < nStripes; s++) {
            const frac = (s + 0.5) / nStripes - 0.5;
            const latOff = frac * wPx * 0.82;
            const sx = endP.x + nxu * latOff + ux * dir * 3;
            const sy = endP.y + nyu * latOff + uy * dir * 3;
            ctx.beginPath();
            ctx.moveTo(sx, sy);
            ctx.lineTo(sx + ux * dir * stripeLen, sy + uy * dir * stripeLen);
            ctx.stroke();
          }
        }
        // Aiming-point touchdown blocks (~1,000 ft from threshold)
        const aimDist = 1000 * pxPerFt;
        if (aimDist > 24 && aimDist * 2.6 < len) {
          ctx.fillStyle = "rgba(241, 245, 249, 0.72)";
          const bw = Math.max(2, wPx * 0.16);
          const bl = Math.max(6, Math.min(14, 150 * pxPerFt));
          for (const [endP, dir] of [[p1, 1], [p2, -1]]) {
            const ax = endP.x + ux * dir * aimDist;
            const ay = endP.y + uy * dir * aimDist;
            for (const side of [-1, 1]) {
              ctx.save();
              ctx.translate(ax + nxu * side * (wPx * 0.26), ay + nyu * side * (wPx * 0.26));
              ctx.rotate(Math.atan2(dy, dx));
              ctx.fillRect(-bl / 2, -bw / 2, bl, bw);
              ctx.restore();
            }
          }
        }
      } else {
        // Threshold end ticks when zoomed farther out
        const nx = nxu * (wPx * 0.46);
        const ny = nyu * (wPx * 0.46);
        ctx.strokeStyle = "rgba(34, 211, 238, 0.8)";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(p1.x + nx, p1.y + ny); ctx.lineTo(p1.x - nx, p1.y - ny);
        ctx.moveTo(p2.x + nx, p2.y + ny); ctx.lineTo(p2.x - nx, p2.y - ny);
        ctx.stroke();
      }
      // Dashed centerline
      ctx.strokeStyle = "rgba(226, 232, 240, 0.65)";
      ctx.lineWidth = cfg.radius_nm <= 0.8 ? 1.4 : 1.1;
      ctx.setLineDash([7, 7]);
      ctx.beginPath(); ctx.moveTo(p1.x + ux * 16, p1.y + uy * 16); ctx.lineTo(p2.x - ux * 16, p2.y - uy * 16); ctx.stroke();
      ctx.setLineDash([]);

      if (len >= 95) {
        ctx.font = "700 10px ui-monospace, Menlo, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        const off = 18;
        const pts = [[rwy.end1, p1.x - ux * off, p1.y - uy * off], [rwy.end2, p2.x + ux * off, p2.y + uy * off]];
        for (const [label, lx, ly] of pts) {
          if (lx < -20 || lx > state.width + 20 || ly < -20 || ly > state.height + 20) continue;
          const tw = ctx.measureText(label).width;
          const bx = lx - tw / 2 - 4;
          const by = ly - 7;
          ctx.fillStyle = "rgba(5, 12, 22, 0.9)";
          ctx.strokeStyle = "rgba(34, 211, 238, 0.72)";
          ctx.lineWidth = 1;
          ctx.fillRect(bx, by, tw + 8, 14);
          ctx.strokeRect(bx, by, tw + 8, 14);
          ctx.fillStyle = "rgba(207, 250, 254, 0.98)";
          ctx.fillText(label, lx, ly + 0.5);
          if (occupiedBoxes) occupiedBoxes.push({ x: bx - 2, y: by - 2, w: tw + 12, h: 18 });
        }
        // Subtle runway ID/width tag near midpoint at 0.5-1.5 NM
        if (cfg.radius_nm <= 1.5 && len >= 260) {
          const mx = (p1.x + p2.x) / 2;
          const my = (p1.y + p2.y) / 2;
          if (mx > 30 && mx < state.width - 30 && my > 30 && my < state.height - 30) {
            ctx.save();
            ctx.translate(mx, my);
            let ang = Math.atan2(dy, dx);
            if (ang > Math.PI / 2 || ang < -Math.PI / 2) ang += Math.PI;
            ctx.rotate(ang);
            ctx.font = "700 8.5px ui-monospace, Menlo, monospace";
            ctx.fillStyle = "rgba(207, 250, 254, 0.65)";
            ctx.fillText(`${rwy.name} · ${rwy.width_ft || 150}ft`, 0, -(wPx * 0.5 + 7));
            ctx.restore();
          }
        }
      }
      ctx.restore();
    }

    // FAA-style yellow taxiway designator badges (major <= 2.4 NM, connectors <= 1.5 NM).
    if (cfg.radius_nm <= 2.4 && twy.labels && twy.labels.length) {
      const placed = occupiedBoxes ? occupiedBoxes.slice() : [];
      const showSub = cfg.radius_nm <= 1.5;
      const barH = (els.atcBar && !els.atcBar.classList.contains("hidden")) ? (els.atcBar.offsetHeight || 72) + 54 : 62;
      const bottomGuard = Math.max(62, Math.min(200, barH));
      const ordered = twy.labels.slice().sort((a, b) => (b.major ? 1 : 0) - (a.major ? 1 : 0));
      ctx.save();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      for (const lbl of ordered) {
        if (!lbl.major && !showSub) continue;
        const p = projectToCanvas(lbl.lat, lbl.lon, cfg);
        if (p.x < 24 || p.x > state.width - 24 || p.y < 36 || p.y > state.height - bottomGuard) continue;
        ctx.font = lbl.major ? "800 9.5px ui-monospace, Menlo, monospace" : "700 8px ui-monospace, Menlo, monospace";
        const tw = ctx.measureText(lbl.ref).width;
        const bw = Math.max(lbl.major ? 14 : 13, tw + 6);
        const bh = lbl.major ? 13 : 11;
        const bx = p.x - bw / 2;
        const by = p.y - bh / 2;
        const hit = placed.some((b) => bx < b.x + b.w + 3 && bx + bw + 3 > b.x && by < b.y + b.h + 2 && by + bh + 2 > b.y);
        if (hit) continue;
        ctx.fillStyle = "rgba(12, 14, 18, 0.9)";
        ctx.strokeStyle = lbl.major ? "#facc15" : "rgba(250, 204, 21, 0.65)";
        ctx.lineWidth = lbl.major ? 1.2 : 0.9;
        ctx.fillRect(bx, by, bw, bh);
        ctx.strokeRect(bx, by, bw, bh);
        ctx.fillStyle = lbl.major ? "#fef08a" : "#fde68a";
        ctx.fillText(lbl.ref, p.x, p.y + 0.5);
        placed.push({ x: bx, y: by, w: bw, h: bh });
      }
      ctx.restore();
    }
  }

  function renderFrame(ts) {
    if (!isRadarSlide(state.activeSlide)) {
      state.radarRafActive = false;
      clearTimeout(state.radarFrameTimer);
      return;
    }

    const dt = Math.min(0.25, Math.max(0, (ts - state.lastFrameTs) / 1000));
    state.lastFrameTs = ts;
    state.sweepAngle = (state.sweepAngle + dt * 0.62) % (Math.PI * 2);
    state.atcPulsePhase = (state.atcPulsePhase + dt * 0.9) % 1;

    ctx.clearRect(0, 0, state.width, state.height);

    ctx.fillStyle = state.bgGrad || "#060d13";
    ctx.fillRect(0, 0, state.width, state.height);

    const cfg = getStationViewConfig();
    if (!cfg || !state.data) {
      drawIdleGrid();
      scheduleNextRadarFrame();
      return;
    }

    const surface = cfg.view === "dep";
    const nowSec = Date.now() / 1000;

    if (cfg.show_map) {
      const z = state.mapZoom;
      const scale = state.pxPerWorldPx;
      const tilePx = 256 * scale;
      const centerWorld = latLonToMercator(cfg.lat, cfg.lon, z);
      const maxTile = (1 << z) - 1;
      const minX = Math.floor((centerWorld.x - state.cx / scale) / 256);
      const maxX = Math.floor((centerWorld.x + (state.width - state.cx) / scale) / 256);
      const minY = Math.max(0, Math.floor((centerWorld.y - state.cy / scale) / 256));
      const maxY = Math.min(maxTile, Math.floor((centerWorld.y + (state.height - state.cy) / scale) / 256));

      ctx.save();
      ctx.globalAlpha = surface ? 0.84 : 0.88;
      for (let tx = minX; tx <= maxX; tx++) {
        const wrappedX = ((tx % (maxTile + 1)) + (maxTile + 1)) % (maxTile + 1);
        for (let ty = minY; ty <= maxY; ty++) {
          const entry = getTileImage(z, wrappedX, ty, null, cfg.map_layer);
          if (entry.loaded) {
            const dx = state.cx + (tx * 256 - centerWorld.x) * scale;
            const dy = state.cy + (ty * 256 - centerWorld.y) * scale;
            ctx.drawImage(entry.img, dx, dy, tilePx + 0.6, tilePx + 0.6);
          }
        }
      }
      ctx.restore();

      ctx.save();
      ctx.fillStyle = surface ? "rgba(4, 14, 24, 0.30)" : "rgba(4, 22, 34, 0.34)";
      ctx.fillRect(0, 0, state.width, state.height);
      ctx.restore();
    }

    drawWeatherRadar(cfg);
    const occupiedStatic = [];
    if (surface) {
      drawRunways(cfg, occupiedStatic);
      drawRadarRings(cfg);
      drawWaypoints(cfg, occupiedStatic);
    } else {
      drawRadarRings(cfg);
      if (cfg.show_sweep) drawSweep();

      for (const ap of state.data.airports || []) {
        const p = projectToCanvas(ap.lat, ap.lon, cfg);
        if (p.x < -30 || p.x > state.width + 30 || p.y < -30 || p.y > state.height + 30) continue;
        ctx.save();
        ctx.strokeStyle = ap.major ? "rgba(34, 211, 238, 0.55)" : "rgba(126, 160, 180, 0.35)";
        ctx.fillStyle = ap.major ? "rgba(34, 211, 238, 0.14)" : "rgba(126, 160, 180, 0.1)";
        ctx.lineWidth = 1;
        const r = ap.major ? 4.5 : 2.8;
        ctx.beginPath();
        ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.font = ap.major ? "600 10px ui-monospace, Menlo, monospace" : "500 9px ui-monospace, Menlo, monospace";
        const lx = p.x + r + 4;
        const ly = p.y + 3;
        ctx.lineJoin = "round";
        ctx.lineWidth = 2.8;
        ctx.strokeStyle = "rgba(3, 8, 14, 0.9)";
        ctx.strokeText(ap.code, lx, ly);
        ctx.fillStyle = ap.major ? "rgba(165, 243, 252, 0.88)" : "rgba(148, 163, 184, 0.72)";
        ctx.fillText(ap.code, lx, ly);
        occupiedStatic.push({ x: lx - 1, y: ly - 10, w: ctx.measureText(ap.code).width + 3, h: 12 });
        ctx.restore();
      }

      drawWaypoints(cfg, occupiedStatic);
    }

    const focus = getActiveFocusAircraft();
    if (focus && focus.ac.route) {
      const orig = focus.ac.route.origin;
      const dest = focus.ac.route.destination;
      const pos = deadReckon(focus.ac, nowSec);
      const pAc = projectToCanvas(pos.lat, pos.lon, cfg);
      ctx.save();
      ctx.setLineDash([5, 5]);
      ctx.lineWidth = 1.4;
      if (orig && orig.lat != null && orig.lon != null) {
        const pOrig = projectToCanvas(orig.lat, orig.lon, cfg);
        ctx.strokeStyle = "rgba(52, 211, 153, 0.42)";
        ctx.beginPath(); ctx.moveTo(pOrig.x, pOrig.y); ctx.lineTo(pAc.x, pAc.y); ctx.stroke();
      }
      if (dest && dest.lat != null && dest.lon != null) {
        const pDest = projectToCanvas(dest.lat, dest.lon, cfg);
        ctx.strokeStyle = "rgba(34, 211, 238, 0.52)";
        ctx.beginPath(); ctx.moveTo(pAc.x, pAc.y); ctx.lineTo(pDest.x, pDest.y); ctx.stroke();
      }
      ctx.restore();
    }

    if (cfg.show_trails) {
      for (const ac of state.filteredAircraft) {
        const trail = ac.trail;
        if (!trail || trail.length < 2) continue;
        const baseColor = altitudeColor(ac);
        const isSel = focus && focus.ac.hex === ac.hex;
        ctx.save();
        ctx.lineWidth = isSel ? 2.2 : 1.3;
        ctx.lineCap = "round";
        for (let i = 1; i < trail.length; i++) {
          const p0 = projectToCanvas(trail[i - 1][0], trail[i - 1][1], cfg);
          const p1 = projectToCanvas(trail[i][0], trail[i][1], cfg);
          ctx.strokeStyle = baseColor;
          ctx.globalAlpha = (i / trail.length) * (isSel ? 0.85 : 0.42);
          ctx.beginPath(); ctx.moveTo(p0.x, p0.y); ctx.lineTo(p1.x, p1.y); ctx.stroke();
        }
        ctx.restore();
      }
    }

    const hitList = [];
    const labelCandidates = [];
    const closestHex = focus && !focus.pinned ? focus.ac.hex : null;
    const selectedHex = focus && focus.pinned ? focus.ac.hex : null;
    const talkingHex = state.atcHighlight ? state.atcHighlight.hex : null;

    for (const ac of state.filteredAircraft) {
      const pos = deadReckon(ac, nowSec);
      const p = projectToCanvas(pos.lat, pos.lon, cfg);
      if (p.x < -40 || p.x > state.width + 40 || p.y < -40 || p.y > state.height + 40) continue;
      const isTalking = ac.hex === talkingHex;
      const color = isTalking ? "#34d399" : altitudeColor(ac);
      drawAircraftIcon(ac, p.x, p.y, color, ac.hex === selectedHex, ac.hex === closestHex, isTalking);
      hitList.push({ hex: ac.hex, x: p.x, y: p.y });
      const skipGateLabel = cfg.view === "dep" && ac.flight_phase === "GATE" && cfg.labels_mode === "auto" && ac.hex !== selectedHex && ac.hex !== closestHex && !isTalking;
      if (cfg.labels_mode !== "off" && !skipGateLabel) {
        labelCandidates.push({
          ac, x: p.x, y: p.y, color,
          priority: isTalking ? 1200 : ac.hex === selectedHex ? 1000 : ac.hex === closestHex ? 500 : ac.is_emergency ? 900 : (cfg.view === "dep" && ac.flight_phase === "T/O" ? 300 : -ac.dist_nm),
        });
      }
    }
    state.screenPositions = hitList;
    if (cfg.labels_mode !== "off") drawLabels(labelCandidates, cfg);

    if (!isSurfaceView()) {
      ctx.save();
      ctx.strokeStyle = "#22d3ee";
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(state.cx - 8, state.cy); ctx.lineTo(state.cx - 3, state.cy);
      ctx.moveTo(state.cx + 3, state.cy); ctx.lineTo(state.cx + 8, state.cy);
      ctx.moveTo(state.cx, state.cy - 8); ctx.lineTo(state.cx, state.cy - 3);
      ctx.moveTo(state.cx, state.cy + 3); ctx.lineTo(state.cx, state.cy + 8);
      ctx.stroke();
      ctx.fillStyle = "#22d3ee";
      ctx.beginPath(); ctx.arc(state.cx, state.cy, 2, 0, Math.PI * 2); ctx.fill();
      ctx.restore();
    }

    scheduleNextRadarFrame();
  }

  function drawIdleGrid() {
    ctx.save();
    ctx.strokeStyle = "rgba(34, 211, 238, 0.16)";
    ctx.lineWidth = 1;
    for (let i = 1; i <= 3; i++) {
      ctx.beginPath(); ctx.arc(state.cx, state.cy, (state.radiusPx * i) / 3, 0, Math.PI * 2); ctx.stroke();
    }
    ctx.restore();
  }

  function drawRadarRings(cfg) {
    const r = state.radiusPx;
    const rings = cfg.radius_nm <= 20 ? [0.25, 0.5, 0.75, 1] : [0.3333, 0.6666, 1];
    const unitLabel = cfg.units === "metric" ? "km" : "NM";

    ctx.save();
    ctx.strokeStyle = "rgba(34, 211, 238, 0.11)";
    ctx.lineWidth = 1;
    for (let deg = 0; deg < 360; deg += 30) {
      const a = toRad(deg - 90);
      ctx.beginPath(); ctx.moveTo(state.cx, state.cy);
      ctx.lineTo(state.cx + Math.cos(a) * r, state.cy + Math.sin(a) * r); ctx.stroke();
    }

    for (let i = 0; i < rings.length; i++) {
      const frac = rings[i];
      const rr = r * frac;
      ctx.beginPath(); ctx.arc(state.cx, state.cy, rr, 0, Math.PI * 2);
      ctx.strokeStyle = i === rings.length - 1 ? "rgba(34, 211, 238, 0.42)" : "rgba(34, 211, 238, 0.18)";
      ctx.lineWidth = i === rings.length - 1 ? 1.4 : 1;
      ctx.stroke();

      const val = cfg.radius_nm * frac * (cfg.units === "metric" ? NM_TO_KM : 1);
      const valStr = val < 5 ? val.toFixed(1) : String(Math.round(val));
      ctx.font = "600 10px ui-monospace, Menlo, monospace";
      ctx.fillStyle = "rgba(34, 211, 238, 0.68)";
      ctx.textAlign = "center";
      ctx.fillText(`${valStr} ${unitLabel}`, state.cx, state.cy - rr + 12);
    }

    for (let deg = 0; deg < 360; deg += 5) {
      const a = toRad(deg - 90);
      const major = deg % 30 === 0;
      const len = major ? 8 : 4;
      ctx.strokeStyle = major ? "rgba(34, 211, 238, 0.55)" : "rgba(34, 211, 238, 0.24)";
      ctx.lineWidth = major ? 1.2 : 0.8;
      ctx.beginPath();
      ctx.moveTo(state.cx + Math.cos(a) * (r - len), state.cy + Math.sin(a) * (r - len));
      ctx.lineTo(state.cx + Math.cos(a) * r, state.cy + Math.sin(a) * r);
      ctx.stroke();

      if (deg % 90 === 0 || (r > 180 && major)) {
        const tx = state.cx + Math.cos(a) * (r + 14);
        const ty = state.cy + Math.sin(a) * (r + 14) + 3.5;
        ctx.font = deg % 90 === 0 ? "700 11px ui-monospace, Menlo, monospace" : "500 9px ui-monospace, Menlo, monospace";
        ctx.fillStyle = deg % 90 === 0 ? "rgba(165, 243, 252, 0.82)" : "rgba(126, 160, 180, 0.55)";
        ctx.textAlign = "center";
        const lbl = deg === 0 ? "N" : deg === 90 ? "E" : deg === 180 ? "S" : deg === 270 ? "W" : String(deg).padStart(3, "0");
        ctx.fillText(lbl, tx, ty);
      }
    }
    ctx.restore();
  }

  function drawSweep() {
    const r = state.radiusPx;
    const sweepSpan = 0.58;
    const steps = 20;
    ctx.save();
    for (let i = 0; i < steps; i++) {
      const a0 = state.sweepAngle - (sweepSpan * (i + 1)) / steps;
      const a1 = state.sweepAngle - (sweepSpan * i) / steps;
      const alpha = ((steps - i) / steps) * 0.14;
      ctx.beginPath(); ctx.moveTo(state.cx, state.cy); ctx.arc(state.cx, state.cy, r, a0, a1); ctx.closePath();
      ctx.fillStyle = `rgba(34, 211, 238, ${alpha.toFixed(4)})`;
      ctx.fill();
    }
    ctx.strokeStyle = "rgba(52, 211, 153, 0.72)";
    ctx.lineWidth = 1.6;
    ctx.beginPath(); ctx.moveTo(state.cx, state.cy);
    ctx.lineTo(state.cx + Math.cos(state.sweepAngle) * r, state.cy + Math.sin(state.sweepAngle) * r);
    ctx.stroke();
    ctx.restore();
  }

  function drawLabels(candidates, cfg) {
    candidates.sort((a, b) => b.priority - a.priority);
    const maxLabels = cfg.labels_mode === "all" ? 80 : state.width < 700 ? 12 : 24;
    const placed = [];

    ctx.save();
    ctx.font = "700 10px ui-monospace, Menlo, monospace";

    for (const c of candidates) {
      if (placed.length >= maxLabels && c.priority < 500) break;
      const line1 = displayLabel(c.ac);
      const line2 = isSurfaceView() && c.ac.flight_phase
        ? `${c.ac.flight_phase} ${c.ac.gs_kt != null ? Math.round(c.ac.gs_kt) + "kt" : ""}`.trim()
        : `${fmtShortAlt(c.ac, cfg.units)} ${vrateArrow(c.ac.vrate_fpm)}`.trim();
      const boxW = Math.max(ctx.measureText(line1).width, ctx.measureText(line2).width) + 10;
      const boxH = 26;
      const ox = c.x + 12;
      const oy = c.y - 14;
      if (ox < 4 || ox + boxW > state.width - 4 || oy < 4 || oy + boxH > state.height - 4) continue;
      if (cfg.labels_mode === "auto" && c.priority < 500) {
        const collides = placed.some((b) => !(ox + boxW + 2 < b.x || ox > b.x + b.w + 2 || oy + boxH + 2 < b.y || oy > b.y + b.h + 2));
        if (collides) continue;
      }
      placed.push({ x: ox, y: oy, w: boxW, h: boxH });

      ctx.strokeStyle = c.color;
      ctx.globalAlpha = 0.5;
      ctx.lineWidth = 0.9;
      ctx.beginPath(); ctx.moveTo(c.x + 5, c.y - 4); ctx.lineTo(ox, oy + 7); ctx.stroke();

      ctx.globalAlpha = 0.84;
      ctx.fillStyle = "rgba(5, 11, 16, 0.86)";
      ctx.fillRect(ox, oy, boxW, boxH);
      ctx.strokeStyle = c.priority >= 500 ? c.color : "rgba(56, 189, 248, 0.25)";
      ctx.lineWidth = c.priority >= 500 ? 1.2 : 0.8;
      ctx.strokeRect(ox, oy, boxW, boxH);

      ctx.globalAlpha = 1;
      ctx.textAlign = "left";
      ctx.fillStyle = c.priority >= 500 ? "#ffffff" : "#e2f2fa";
      ctx.font = "700 10px ui-monospace, Menlo, monospace";
      ctx.fillText(line1, ox + 5, oy + 11);
      ctx.fillStyle = c.color;
      ctx.font = "500 9px ui-monospace, Menlo, monospace";
      ctx.fillText(line2, ox + 5, oy + 22);
    }
    ctx.restore();
  }

  /* ---------- DOM Updates ---------- */
  function updateClock() {
    const now = new Date();
    els.clockLocal.textContent = now.toLocaleTimeString([], { hour12: true, hour: "numeric", minute: "2-digit", second: "2-digit" });
    els.clockUtc.textContent = `${String(now.getUTCHours()).padStart(2, "0")}:${String(now.getUTCMinutes()).padStart(2, "0")} UTC`;
  }

  function syncControlButtons() {
    const cfg = getStationViewConfig();
    if (!cfg) return;
    els.btnMap.classList.toggle("active", !!cfg.show_map);
    els.btnSweep.classList.toggle("active", !!cfg.show_sweep);
    els.btnTrails.classList.toggle("active", !!cfg.show_trails);
    if (els.btnWxRadar) els.btnWxRadar.classList.toggle("active", !!cfg.show_weather_radar);
    if (els.btnWaypoints) els.btnWaypoints.classList.toggle("active", !!cfg.show_waypoints);
    els.btnLabels.textContent = `LBL: ${cfg.labels_mode.toUpperCase()}`;
    els.btnLabels.classList.toggle("active", cfg.labels_mode !== "off");
    const apCode = cfg.airport_code || "SFO";
    const filterTxt = cfg.filter_mode === "arrivals"
      ? `${apCode} ARR`
      : cfg.filter_mode === "departures"
      ? `${apCode} DEP`
      : cfg.filter_mode === "airport"
      ? `${apCode} ONLY`
      : (FILTER_LABELS[cfg.filter_mode] || "AIRBORNE");
    els.btnFilter.textContent = filterTxt;
    els.btnFilter.classList.toggle("active", cfg.filter_mode !== "all");

    const meta = currentRadarMeta();
    const presets = meta.ranges || [15, 35, 60, 100];
    els.rangeButtons.forEach((btn, i) => {
      if (i >= presets.length) {
        btn.classList.add("hidden");
        return;
      }
      btn.classList.remove("hidden");
      const r = presets[i];
      btn.dataset.range = String(r);
      btn.classList.toggle("active", Math.abs(r - Number(cfg.radius_nm)) < 0.05);
      if (cfg.units === "metric") {
        const km = r * NM_TO_KM;
        btn.textContent = km < 10 ? km.toFixed(1) : String(Math.round(km));
      } else {
        btn.textContent = r < 5 ? String(r) : String(Math.round(r));
      }
    });

    if (els.scopeLegend) {
      if (isSurfaceView()) {
        els.scopeLegend.innerHTML = [
          '<span class="legend-item"><i style="background:#94a3b8"></i>GATE</span>',
          '<span class="legend-item"><i style="background:#facc15"></i>TAXI</span>',
          '<span class="legend-item"><i style="background:#34d399"></i>T/O</span>',
          '<span class="legend-item"><i style="background:#22d3ee"></i>DEP</span>',
          '<span class="legend-item"><i style="background:#fb923c"></i>APP</span>',
        ].join("");
      } else {
        els.scopeLegend.innerHTML = [
          '<span class="legend-item"><i style="background:#fb923c"></i>GND</span>',
          '<span class="legend-item"><i style="background:#facc15"></i>&lt;8k</span>',
          '<span class="legend-item"><i style="background:#34d399"></i>8–18k</span>',
          '<span class="legend-item"><i style="background:#22d3ee"></i>18–30k</span>',
          '<span class="legend-item"><i style="background:#60a5fa"></i>30k+</span>',
        ].join("");
      }
    }
    if (els.metricLabelAirborne) {
      els.metricLabelAirborne.textContent = isSurfaceView() ? "ACTIVE" : "AIRBORNE";
    }
    if (els.listTitleEl) {
      els.listTitleEl.textContent = isSurfaceView() ? "ARRIVALS & DEPARTURES" : "INBOUND TRAFFIC";
    }

    const unitSuffix = cfg.units === "metric" ? "km" : "NM";
    const rangeVal = cfg.units === "metric" ? cfg.radius_nm * NM_TO_KM : cfg.radius_nm;
    const rangeDisp = rangeVal < 5 ? rangeVal.toFixed(1) : String(Math.round(rangeVal));
    els.rangeBadge.textContent = `${rangeDisp} ${unitSuffix}`;
    els.coordsBadge.textContent = fmtCoords(cfg.lat, cfg.lon);
    els.stationName.textContent = cfg.station_name;
    syncCarouselDock();
  }

  function renderUI() {
    const d = state.data;
    const cfg = getStationViewConfig();
    if (!cfg) return;
    syncControlButtons();
    if (!d) {
      els.statInRange.textContent = "—";
      els.statAirborne.textContent = "—";
      els.statCeiling.textContent = "—";
      els.statClosest.textContent = "—";
      els.feedStatus.className = "feed-pill";
      els.feedStatus.textContent = "SYNCING";
      els.flightList.innerHTML = "";
      els.listCount.textContent = "0";
      return;
    }

    const st = d.feed.status;
    els.statusDot.className = `pulse-dot ${st === "live" ? "live" : st === "error" ? "error" : ""}`;
    els.feedStatus.className = `feed-pill ${st === "live" ? "live" : st === "error" ? "error" : ""}`;
    if (st === "live") els.feedStatus.textContent = "LIVE";
    else if (st === "stale") els.feedStatus.textContent = `STALE ${d.feed.age_sec ? Math.round(d.feed.age_sec) + "s" : ""}`.trim();
    else if (st === "error") els.feedStatus.textContent = "OFFLINE";
    else els.feedStatus.textContent = "SYNCING";

    els.statInRange.textContent = String(d.stats.in_range);
    els.statAirborne.textContent = String(isSurfaceView() ? (d.stats.moving ?? d.stats.airborne) : d.stats.airborne);
    els.statCeiling.textContent = d.stats.max_alt_ft != null ? fmtShortAlt({ alt_ft: d.stats.max_alt_ft }, cfg.units) : "—";

    const emergencyList = d.aircraft.filter((ac) => ac.is_emergency);
    if (emergencyList.length > 0) {
      const em = emergencyList[0];
      els.emergencyBanner.classList.remove("hidden");
      els.emergencyBanner.textContent = `ALERT: ${displayLabel(em)} SQUAWK ${em.squawk} (${em.emergency.toUpperCase()})`;
      const emKey = `${em.hex}:${em.squawk}`;
      if (cfg.carousel && cfg.carousel.emergency_override && emKey !== state.lastEmergencyKey && !isRadarSlide(state.activeSlide)) {
        state.lastEmergencyKey = emKey;
        goToSlide("radar", -1);
      }
    } else {
      els.emergencyBanner.classList.add("hidden");
      state.lastEmergencyKey = null;
    }

    state.filteredAircraft = applyFilter(d.aircraft, cfg.filter_mode);
    if (isSurfaceView()) {
      els.statInRange.textContent = String(state.filteredAircraft.filter((ac) => ac.dist_nm <= cfg.radius_nm).length);
    }
    const closestAir = state.filteredAircraft.find((ac) => !ac.on_ground);
    els.statClosest.textContent = closestAir ? fmtDist(closestAir.dist_nm, cfg.units) : "—";

    const focus = getActiveFocusAircraft();
    if (focus) {
      const ac = focus.ac;
      els.focusEyebrow.textContent = focus.pinned ? "LOCKED TARGET" : ac.is_emergency ? "EMERGENCY TARGET" : "CLOSEST OVERHEAD";
      els.focusEyebrow.classList.toggle("pinned", focus.pinned);
      els.btnUnpin.classList.toggle("hidden", !focus.pinned);
      els.focusCallsign.textContent = displayLabel(ac);

      const airline = ac.route && ac.route.airline_name ? ac.route.airline_name : ac.operator || "";
      const acName = ac.desc || ac.type || "Unknown aircraft";
      els.focusSub.textContent = airline ? `${airline} · ${acName}` : acName;

      if (ac.route && ac.route.origin && ac.route.destination && (ac.route.origin.iata || ac.route.destination.iata)) {
        els.focusRoute.classList.remove("hidden");
        els.routeOrigCode.textContent = ac.route.origin.iata || "—";
        els.routeOrigCity.textContent = ac.route.origin.city || "";
        els.routeDestCode.textContent = ac.route.destination.iata || "—";
        els.routeDestCity.textContent = ac.route.destination.city || "";
        if (els.routeSrcBadge) {
          const rsrc = ac.route_source || ac.route.source || "";
          if (rsrc === "airlabs") {
            els.routeSrcBadge.textContent = "LIVE";
            els.routeSrcBadge.className = "route-src-badge live";
          } else if (rsrc) {
            els.routeSrcBadge.textContent = "DB";
            els.routeSrcBadge.className = "route-src-badge";
          } else {
            els.routeSrcBadge.className = "route-src-badge hidden";
          }
        }
      } else {
        els.focusRoute.classList.add("hidden");
        if (els.routeSrcBadge) els.routeSrcBadge.className = "route-src-badge hidden";
      }

      els.telAlt.textContent = fmtAlt(ac.alt_ft, ac.on_ground, cfg.units);
      els.telAlt.style.color = altitudeColor(ac);
      if (ac.vrate_fpm != null && !ac.on_ground) {
        const vr = cfg.units === "metric" ? `${Math.round(ac.vrate_fpm * FT_TO_M)} m/min` : `${ac.vrate_fpm > 0 ? "+" : ""}${ac.vrate_fpm} fpm`;
        els.telVrate.textContent = `${vrateArrow(ac.vrate_fpm)} ${vr}`;
      } else {
        els.telVrate.textContent = ac.on_ground ? "On surface" : "Level";
      }

      els.telGs.textContent = fmtSpeed(ac.gs_kt, cfg.units);
      els.telHdg.textContent = ac.track != null ? `HDG ${String(Math.round(ac.track)).padStart(3, "0")}° ${cardinal(ac.track)}` : "HDG —";
      els.telDist.textContent = fmtDist(ac.dist_nm, cfg.units);
      els.telBrg.textContent = `BRG ${String(Math.round(ac.bearing_deg)).padStart(3, "0")}° ${cardinal(ac.bearing_deg)}`;
      els.telSquawk.textContent = ac.squawk || "—";
      els.telReg.textContent = [ac.reg, ac.type].filter(Boolean).join(" · ") || ac.hex.toUpperCase();

      const metaParts = [];
      if (ac.year) metaParts.push(`YR ${ac.year}`);
      if (ac.rssi != null) metaParts.push(`SIG ${ac.rssi.toFixed(1)} dB`);
      metaParts.push(`HEX ${ac.hex.toUpperCase()}`);
      els.focusMeta.textContent = metaParts.join("  ·  ");
      refreshFocusRadioLog(ac.callsign || "");
    } else {
      els.focusEyebrow.textContent = "NO MATCHING TRAFFIC";
      els.focusCallsign.textContent = "CLEAR SKIES";
      refreshFocusRadioLog("");
      els.focusSub.textContent = "No aircraft in current filter";
      els.focusRoute.classList.add("hidden");
      els.btnUnpin.classList.add("hidden");
      els.telAlt.textContent = "—"; els.telAlt.style.color = "";
      els.telVrate.textContent = ""; els.telGs.textContent = "—"; els.telHdg.textContent = "";
      els.telDist.textContent = "—"; els.telBrg.textContent = "";
      els.telSquawk.textContent = "—"; els.telReg.textContent = ""; els.focusMeta.textContent = "";
    }

    const rows = state.filteredAircraft.slice(0, 30);
    els.listCount.textContent = String(state.filteredAircraft.length);
    const activeHex = focus ? focus.ac.hex : null;
    const talkingRowHex = state.atcHighlight ? state.atcHighlight.hex : null;

    els.flightList.innerHTML = "";
    for (const ac of rows) {
      const btn = document.createElement("div");
      const isTalkRow = ac.hex === talkingRowHex;
      btn.className = "flight-row" + (ac.hex === activeHex ? " selected" : "") + (ac.is_emergency ? " emergency" : "") + (isTalkRow ? " talking" : "");
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", ac.hex === activeHex ? "true" : "false");

      const bar = document.createElement("div");
      bar.className = "alt-bar";
      bar.style.background = altitudeColor(ac);

      const main = document.createElement("div");
      main.className = "row-main";
      const top = document.createElement("div");
      top.className = "row-top";
      const cs = document.createElement("span");
      cs.className = "row-cs";
      cs.textContent = displayLabel(ac);
      top.appendChild(cs);
      if (isTalkRow) {
        const rx = document.createElement("span");
        rx.className = "phase-badge phase-rx";
        rx.textContent = "RX";
        top.appendChild(rx);
      }
      if (ac.flight_phase && (isSurfaceView() || ac.flight_phase === "APP")) {
        const ph = document.createElement("span");
        const phKey = ac.flight_phase.toLowerCase().replace("/", "");
        ph.className = `phase-badge phase-${phKey}`;
        ph.textContent = ac.flight_phase;
        top.appendChild(ph);
      }
      if (ac.route && ac.route.origin && ac.route.destination && ac.route.origin.iata && ac.route.destination.iata) {
        const rt = document.createElement("span");
        rt.className = "row-route";
        rt.textContent = `${ac.route.origin.iata}→${ac.route.destination.iata}`;
        top.appendChild(rt);
      }
      const sub = document.createElement("div");
      sub.className = "row-sub";
      sub.textContent = [ac.type, ac.desc || ac.operator].filter(Boolean).join(" · ") || ac.hex.toUpperCase();
      main.appendChild(top);
      main.appendChild(sub);

      const right = document.createElement("div");
      right.className = "row-right";
      const alt = document.createElement("div");
      alt.className = "row-alt";
      alt.textContent = `${fmtShortAlt(ac, cfg.units)} ${vrateArrow(ac.vrate_fpm)}`.trim();
      const dist = document.createElement("div");
      dist.className = "row-dist";
      dist.textContent = `${fmtDist(ac.dist_nm, cfg.units)} ${cardinal(ac.bearing_deg)}`;
      right.appendChild(alt);
      right.appendChild(dist);

      btn.appendChild(bar);
      btn.appendChild(main);
      btn.appendChild(right);
      btn.addEventListener("click", () => selectAircraft(ac.hex));
      els.flightList.appendChild(btn);
    }
  }

  async function selectAircraft(hex) {
    state.selectedHex = state.selectedHex === hex ? null : hex;
    renderUI();
    if (state.selectedHex) {
      const sid = activeStationId();
      try { await fetch(`/api/aircraft/${encodeURIComponent(state.selectedHex)}?station=${encodeURIComponent(sid)}`); } catch (_err) { /* ignore */ }
    }
  }

  /* ---------- Network & Config Persistence ---------- */
  async function fetchState(requestedSlide) {
    const slideKey = isRadarSlide(requestedSlide) ? requestedSlide : (isRadarSlide(state.activeSlide) ? state.activeSlide : "radar");
    const meta = currentRadarMeta(slideKey);
    if (state.isFetching && !requestedSlide) return;
    state.isFetching = true;
    try {
      const resp = await fetch(`/api/state?station=${encodeURIComponent(meta.station)}&view=${encodeURIComponent(meta.view)}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      if (payload.asset_version) {
        if (!state.assetVersion) {
          state.assetVersion = payload.asset_version;
        } else if (state.assetVersion !== payload.asset_version) {
          window.location.reload();
          return;
        }
      }
      const prevCfg = state.config;
      state.viewData[slideKey] = payload;
      if (Array.isArray(payload.rain_frames)) {
        state.rainFrames = payload.rain_frames;
      }
      state.config = payload.config;
      state.presets = payload.presets || [];
      els.settingsHost.textContent = payload.hostname || "";
      const activeKey = isRadarSlide(state.activeSlide) ? state.activeSlide : "radar";
      if (slideKey === activeKey) {
        state.data = payload;
        updateProjectionScale();
        renderUI();
      }
      if (!prevCfg) {
        for (const cb of hub.onConfigChangeCallbacks) {
          try { cb(state.config); } catch (_e) { /* ignore */ }
        }
      }
    } catch (_err) {
      els.statusDot.className = "pulse-dot error";
      els.feedStatus.className = "feed-pill error";
      els.feedStatus.textContent = "OFFLINE";
    } finally {
      state.isFetching = false;
    }
  }

  function patchStation(patch) {
    const meta = currentRadarMeta();
    if (state.data && state.data.station) {
      Object.assign(state.data.station, patch);
    }
    if (meta.cfgKey) {
      return patchConfig({ [meta.cfgKey]: patch });
    }
    return patchConfig(patch);
  }

  async function patchConfig(patch) {
    if (state.config) {
      state.config = {
        ...state.config,
        ...patch,
        sfo_dep_radar: patch.sfo_dep_radar ? { ...(state.config.sfo_dep_radar || {}), ...patch.sfo_dep_radar } : state.config.sfo_dep_radar,
        hnl_radar: patch.hnl_radar ? { ...(state.config.hnl_radar || {}), ...patch.hnl_radar } : state.config.hnl_radar,
        hnl_dep_radar: patch.hnl_dep_radar ? { ...(state.config.hnl_dep_radar || {}), ...patch.hnl_dep_radar } : state.config.hnl_dep_radar,
        carousel: patch.carousel ? { ...(state.config.carousel || {}), ...patch.carousel } : state.config.carousel,
      };
      updateProjectionScale();
      renderUI();
    }
    try {
      const resp = await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      const result = await resp.json();
      if (!resp.ok) throw new Error(result.error || `HTTP ${resp.status}`);
      state.config = result.config;
      updateProjectionScale();
      syncCarouselDock();
      await fetchState(isRadarSlide(state.activeSlide) ? state.activeSlide : "radar");
      for (const cb of hub.onConfigChangeCallbacks) {
        try { cb(state.config); } catch (_e) { /* ignore */ }
      }
      return null;
    } catch (err) {
      return err.message || "Failed to save settings";
    }
  }

  /* ---------- Tabbed Settings Drawer ---------- */
  function setActiveSettingsTab(tabId) {
    for (const b of els.tabButtons) b.classList.toggle("active", b.dataset.tab === tabId);
    for (const p of els.tabPanes) p.classList.toggle("active", p.dataset.pane === tabId);
  }

  function openSettings() {
    if (!state.config) return;
    const cfg = state.config;
    const car = cfg.carousel || {};
    const uni = cfg.unifi || {};
    els.settingsError.textContent = "";
    els.presetSelect.innerHTML = '<option value="">— Select a preset —</option>';
    for (const p of state.presets) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.label;
      els.presetSelect.appendChild(opt);
    }
    els.inputStation.value = cfg.station_name;
    els.inputLat.value = cfg.lat;
    els.inputLon.value = cfg.lon;
    els.inputRadius.value = cfg.radius_nm;
    els.inputPoll.value = cfg.poll_interval_sec;
    els.inputUnits.value = cfg.units;
    const wl = cfg.weather_location || {};
    els.inputWxName.value = wl.name || "";
    els.inputWxLat.value = wl.lat != null ? wl.lat : "";
    els.inputWxLon.value = wl.lon != null ? wl.lon : "";

    els.chkCarEnabled.checked = car.enabled !== false;
    els.inputCarInterval.value = car.interval_sec || 40;
    const durs = car.screen_durations || {};
    if (els.inputDurSfo) els.inputDurSfo.value = durs.radar != null ? durs.radar : 300;
    if (els.inputDurSfoDep) els.inputDurSfoDep.value = durs.sfo_dep != null ? durs.sfo_dep : 300;
    if (els.inputDurHnl) els.inputDurHnl.value = durs.hnl != null ? durs.hnl : 300;
    if (els.inputDurHnlDep) els.inputDurHnlDep.value = durs.hnl_dep != null ? durs.hnl_dep : 300;
    els.chkEmergency.checked = car.emergency_override !== false;
    const chosen = new Set(car.screens || SLIDE_IDS);
    for (const chk of document.querySelectorAll('input[name="car-screen"]')) {
      chk.checked = chosen.has(chk.value);
    }

    els.chkNightSched.checked = !!car.night_schedule_enabled;
    els.inputNightStart.value = car.night_start || "22:30";
    els.inputNightEnd.value = car.night_end || "06:30";
    els.inputNightBright.value = car.night_brightness != null ? car.night_brightness : 45;
    els.nightBrightVal.textContent = `${els.inputNightBright.value}%`;

    els.chkUnifiEnabled.checked = !!uni.enabled;
    els.inputUnifiUrl.value = uni.url || "";
    els.inputUnifiSite.value = uni.site || "default";
    els.inputUnifiKey.value = "";
    els.unifiKeyHint.textContent = uni.has_api_key ? "(key saved)" : "";
    els.chkUnifiSsl.checked = !!uni.verify_ssl;

    const atc = cfg.atc || {};
    els.chkAtcEnabled.checked = atc.enabled !== false;
    els.inputAtcStt.value = atc.stt_url || "http://192.168.1.111:8090";
    if (els.inputAtcTap) els.inputAtcTap.value = atc.tap_target || "auto";
    els.inputAtcHl.value = atc.highlight_sec != null ? atc.highlight_sec : 10;
    const streams = atc.streams || {};
    for (const vid of ["radar", "sfo_dep", "hnl", "hnl_dep"]) {
      const lblEl = document.getElementById(`input-atc-lbl-${vid}`);
      const urlEl = document.getElementById(`input-atc-url-${vid}`);
      const info = streams[vid] || {};
      if (lblEl) lblEl.value = info.label || "";
      if (urlEl) urlEl.value = info.url || "";
    }
    const al = cfg.airlabs || {};
    if (els.chkAirlabsEnabled) els.chkAirlabsEnabled.checked = !!al.enabled;
    if (els.inputAirlabsKey) els.inputAirlabsKey.value = "";
    if (els.airlabsKeyHint) {
      els.airlabsKeyHint.textContent = al.has_api_key ? "(key saved)" : "(not set)";
      els.airlabsKeyHint.style.color = al.has_api_key ? "#34d399" : "#94a3b8";
    }
    if (els.chkAirlabsHnl) els.chkAirlabsHnl.checked = !!al.include_hnl;
    pollAirLabsStatus();

    pollAtcSttHealth();

    setActiveSettingsTab("radar");
    els.settingsBackdrop.classList.remove("hidden");
  }

  function closeSettings() {
    els.settingsBackdrop.classList.add("hidden");
  }

  /* ---------- Event Wiring ---------- */
  for (const btn of els.rangeButtons) {
    btn.addEventListener("click", () => {
      const r = Number(btn.dataset.range);
      if (isSurfaceView()) {
        state.surfaceAutoZoomPaused = true;
        state.surfaceZoomOverride = r;
        updateProjectionScale();
        renderUI();
        return;
      }
      patchStation({ radius_nm: r });
    });
  }
  els.btnMap.addEventListener("click", () => { if (state.config) patchConfig({ show_map: !state.config.show_map }); });
  els.btnSweep.addEventListener("click", () => { if (state.config) patchConfig({ show_sweep: !state.config.show_sweep }); });
  els.btnTrails.addEventListener("click", () => { if (state.config) patchConfig({ show_trails: !state.config.show_trails }); });
  if (els.btnWxRadar) {
    els.btnWxRadar.addEventListener("click", () => { if (state.config) patchConfig({ show_weather_radar: !state.config.show_weather_radar }); });
  }
  if (els.btnWaypoints) {
    els.btnWaypoints.addEventListener("click", () => { if (state.config) patchConfig({ show_waypoints: !state.config.show_waypoints }); });
  }
  els.btnLabels.addEventListener("click", () => {
    if (!state.config) return;
    const idx = LABEL_ORDER.indexOf(state.config.labels_mode);
    patchConfig({ labels_mode: LABEL_ORDER[(idx + 1) % LABEL_ORDER.length] });
  });
  els.btnFilter.addEventListener("click", () => {
    const cfg = getStationViewConfig();
    if (!cfg) return;
    const idx = FILTER_ORDER.indexOf(cfg.filter_mode);
    patchStation({ filter_mode: FILTER_ORDER[(idx + 1) % FILTER_ORDER.length] });
  });
  els.btnPanel.addEventListener("click", () => {
    els.sideRail.classList.toggle("collapsed");
    setTimeout(resizeCanvas, 20);
  });
  function setAtcMuted(muted) {
    state.atcMuted = !!muted;
    if (els.btnAtc) {
      els.btnAtc.textContent = state.atcMuted ? "ATC: MUTE" : "ATC: LIVE";
      els.btnAtc.classList.toggle("active", !state.atcMuted);
    }
    if (els.btnAtcMute) {
      els.btnAtcMute.textContent = state.atcMuted ? "MUTED" : "LIVE";
      els.btnAtcMute.classList.toggle("live", !state.atcMuted);
    }
    syncAtcAudio();
  }
  function syncAtcAudio() {
    const audio = els.atcAudio;
    if (!audio) return;
    const onRadar = isRadarSlide(state.activeSlide);
    const hasStream = !!(state.atcStatus && state.atcStatus.has_stream);
    const atcEnabled = !(state.config && state.config.atc && state.config.atc.enabled === false);
    if (!onRadar || !hasStream || !atcEnabled || state.atcMuted) {
      if (!audio.paused) audio.pause();
      if (state.atcActiveView) {
        audio.removeAttribute("src");
        audio.load();
        state.atcActiveView = null;
      }
      return;
    }
    audio.volume = Math.max(0, Math.min(1, state.atcVolume));
    audio.muted = false;
    if (state.atcActiveView !== state.activeSlide) {
      state.atcActiveView = state.activeSlide;
      audio.src = `/api/atc/stream/${encodeURIComponent(state.activeSlide)}?t=${Date.now()}`;
      audio.play().catch(() => { /* autoplay blocked until gesture */ });
    } else if (audio.paused) {
      audio.play().catch(() => {});
    }
  }
  function appendHighlightedText(container, text, phrase) {
    if (phrase) {
      const idx = text.toLowerCase().indexOf(phrase.toLowerCase());
      if (idx >= 0) {
        container.appendChild(document.createTextNode(text.slice(0, idx)));
        const mark = document.createElement("mark");
        mark.className = "atc-hit";
        mark.textContent = text.slice(idx, idx + phrase.length);
        container.appendChild(mark);
        container.appendChild(document.createTextNode(text.slice(idx + phrase.length)));
        return;
      }
    }
    container.appendChild(document.createTextNode(text));
  }
  let lastRadioCs = "";
  let lastRadioFetchMs = 0;
  async function refreshFocusRadioLog(callsign, force = false) {
    const box = els.focusRadioLog;
    if (!box) return;
    const cs = String(callsign || "").trim().toUpperCase();
    if (!cs) {
      lastRadioCs = "";
      box.classList.add("hidden");
      box.textContent = "";
      return;
    }
    const now = Date.now();
    if (!force && cs === lastRadioCs && now - lastRadioFetchMs < 4000) return;
    lastRadioCs = cs;
    lastRadioFetchMs = now;
    try {
      const resp = await fetch(`/api/atc/history?callsign=${encodeURIComponent(cs)}`, { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      if (cs !== lastRadioCs) return;
      const items = (data.items || []).slice(-4).reverse();
      if (!items.length) {
        box.classList.add("hidden");
        box.textContent = "";
        return;
      }
      box.classList.remove("hidden");
      box.textContent = "";
      const title = document.createElement("div");
      title.className = "focus-radio-title";
      title.textContent = `RADIO LOG (${data.count})`;
      box.appendChild(title);
      for (const it of items) {
        const row = document.createElement("div");
        row.className = "focus-radio-item";
        const d = new Date((it.ts || 0) * 1000);
        const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
        const meta = document.createElement("span");
        meta.className = "r-meta";
        const feed = (it.label || "").replace(/^SFO |^HNL /, "");
        meta.textContent = `${hm} ${feed}`;
        row.appendChild(meta);
        appendHighlightedText(row, it.text || "", it.matched_phrase);
        box.appendChild(row);
      }
    } catch (_e) { /* ignore */ }
  }

  function renderAtcBar() {
    const bar = els.atcBar;
    if (!bar) return;
    const st = state.atcStatus;
    const onRadar = isRadarSlide(state.activeSlide);
    const enabled = !(state.config && state.config.atc && state.config.atc.enabled === false);
    const caps = ((st && st.captions) || []).slice(-4);
    const latest = caps.length ? caps[caps.length - 1] : null;
    const flow = st && st.flow;
    const alertObj = st && st.alert;
    if (!onRadar || !enabled || (!latest && !flow && !alertObj && !(st && st.has_stream))) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    els.atcFreqLabel.textContent = (latest && latest.label) || (st && st.label) || state.activeSlide.toUpperCase();
    if (els.atcFlowPill) {
      const gaCnt = Number((st && st.go_around_today) || 0);
      if (flow && flow.label) {
        const rws = (flow.runways || []).slice(0, 2).join("/");
        const baseTxt = rws ? `${flow.label} · ${rws}` : flow.label;
        els.atcFlowPill.textContent = gaCnt > 0 ? `${baseTxt} · GA:${gaCnt}` : baseTxt;
        els.atcFlowPill.className = "atc-flow-pill" + (flow.unusual ? " unusual" : "");
      } else if (gaCnt > 0) {
        els.atcFlowPill.textContent = `GA:${gaCnt} TODAY`;
        els.atcFlowPill.className = "atc-flow-pill unusual";
      } else {
        els.atcFlowPill.className = "atc-flow-pill hidden";
      }
    }
    if (els.atcAlertPill) {
      if (alertObj && alertObj.badge) {
        els.atcAlertPill.textContent = alertObj.callsign ? `${alertObj.badge} · ${alertObj.callsign}` : alertObj.badge;
        els.atcAlertPill.className = "atc-alert-pill" + (alertObj.kind === "emergency" ? " emergency" : "");
      } else {
        els.atcAlertPill.className = "atc-alert-pill hidden";
      }
    }
    const isTalking = !!state.atcHighlight;
    if (els.atcAudioCtrls) {
      els.atcAudioCtrls.classList.toggle("hidden", !(st && st.has_stream));
    }
    els.atcRxDot.className = "atc-rx-dot" + (isTalking ? " rx" : (st && st.has_stream ? " live" : ""));
    if (isTalking && state.atcHighlight.callsign) {
      els.atcMatchPill.classList.remove("hidden");
      els.atcMatchPill.textContent = state.atcHighlight.callsign;
    } else {
      els.atcMatchPill.classList.add("hidden");
    }
    const sig = latest
      ? `${state.activeSlide}:${caps.map((c) => c.id || c.ts || "").join(",")}`
      : `${state.activeSlide}:idle:${st && st.has_stream ? 1 : 0}`;
    if (els.atcText.dataset.sig === sig) return;
    const prevLastId = els.atcText.dataset.lastId || "";
    const nextLastId = latest ? String(latest.id || latest.ts || "") : "";
    const hasNewLine = !!(nextLastId && prevLastId && nextLastId !== prevLastId && els.atcText.dataset.slide === state.activeSlide);
    els.atcText.dataset.sig = sig;
    els.atcText.dataset.lastId = nextLastId;
    els.atcText.dataset.slide = state.activeSlide;
    els.atcText.textContent = "";
    if (latest) {
      els.atcText.classList.toggle("has-fade", caps.length >= 3);
      caps.forEach((cap, i) => {
        const age = Math.min(3, caps.length - 1 - i);
        const line = document.createElement("div");
        line.className = `atc-line age-${age}` + (age === 0 && hasNewLine ? " atc-line-enter" : "");
        if (cap.matched_callsign && age > 0) {
          const isFuzzy = Number(cap.confidence || 0) < 0.9;
          const tag = document.createElement("span");
          tag.className = "atc-line-tag" + (isFuzzy ? " fuzzy" : "");
          tag.textContent = isFuzzy ? `${cap.matched_callsign}?` : cap.matched_callsign;
          line.appendChild(tag);
        }
        const body = document.createElement("span");
        body.className = "atc-line-body";
        appendHighlightedText(body, cap.text || "", cap.matched_phrase);
        line.appendChild(body);
        els.atcText.appendChild(line);
      });
    } else {
      els.atcText.classList.remove("has-fade");
      const empty = document.createElement("div");
      empty.className = "atc-line age-1";
      empty.textContent = st && st.has_stream ? "Listening for radio transmissions…" : "";
      els.atcText.appendChild(empty);
    }
  }
  async function pollAtcStatus() {
    if (!isRadarSlide(state.activeSlide)) return;
    try {
      const resp = await fetch(`/api/atc/status?view=${encodeURIComponent(state.activeSlide)}`, { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      const prevHl = state.atcHighlight ? state.atcHighlight.hex : null;
      state.atcStatus = data;
      state.atcHighlight = data.highlight || null;
      const nextHl = state.atcHighlight ? state.atcHighlight.hex : null;
      renderAtcBar();
      syncAtcAudio();
      if (prevHl !== nextHl) renderUI();
    } catch (_e) { /* ignore transient error */ }
  }
  async function pollAirLabsStatus() {
    if (!els.airlabsStatusLine) return;
    try {
      const resp = await fetch("/api/airlabs/status", { cache: "no-store" });
      if (!resp.ok) return;
      const s = await resp.json();
      if (s.last_error) {
        els.airlabsStatusLine.textContent = `${s.last_error}`;
        els.airlabsStatusLine.style.color = "#f87171";
      } else {
        els.airlabsStatusLine.textContent = `Today ${s.day_used}/${s.day_limit} · Month ${s.month_used}/${s.month_limit} · Cached today: ${s.cached_today}`;
        els.airlabsStatusLine.style.color = s.configured && s.enabled ? "#34d399" : "";
      }
    } catch (_e) { /* ignore */ }
  }
  if (els.btnAirlabsSync) {
    els.btnAirlabsSync.addEventListener("click", async () => {
      els.btnAirlabsSync.disabled = true;
      els.airlabsStatusLine.textContent = "Syncing KSFO board (2 calls)…";
      try {
        const resp = await fetch("/api/airlabs/sync", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ icao: "KSFO" }),
        });
        const data = await resp.json();
        if (data.ok) {
          els.airlabsStatusLine.textContent = `Synced ${data.stored} KSFO routes (${data.calls} calls).`;
          els.airlabsStatusLine.style.color = "#34d399";
          await pollAirLabsStatus();
          fetchState();
        } else {
          els.airlabsStatusLine.textContent = data.error || "Sync failed (save API key & enable first).";
          els.airlabsStatusLine.style.color = "#f87171";
        }
      } catch (_e) {
        els.airlabsStatusLine.textContent = "Sync failed.";
        els.airlabsStatusLine.style.color = "#f87171";
      } finally {
        els.btnAirlabsSync.disabled = false;
      }
    });
  }

  async function pollAtcSttHealth() {
    if (!els.atcSttStatus) return;
    try {
      const resp = await fetch("/api/atc/stt-health", { cache: "no-store" });
      if (!resp.ok) return;
      const h = await resp.json();
      if (h.ok) {
        els.atcSttStatus.textContent = `(Whisper ${h.model || "ready"})`;
        els.atcSttStatus.style.color = "#34d399";
      } else if (h.configured === false) {
        els.atcSttStatus.textContent = "(not set)";
        els.atcSttStatus.style.color = "#7ea0b4";
      } else {
        els.atcSttStatus.textContent = "(offline)";
        els.atcSttStatus.style.color = "#facc15";
      }
    } catch (_e) { /* ignore */ }
  }
  if (els.btnAtc) els.btnAtc.addEventListener("click", () => setAtcMuted(!state.atcMuted));
  if (els.btnAtcMute) els.btnAtcMute.addEventListener("click", () => setAtcMuted(!state.atcMuted));
  if (els.atcVolSlider) {
    els.atcVolSlider.addEventListener("input", () => {
      state.atcVolume = Number(els.atcVolSlider.value) / 100;
      if (els.atcAudio) els.atcAudio.volume = state.atcVolume;
    });
  }
  if (els.btnAtcTest) {
    els.btnAtcTest.addEventListener("click", async () => {
      const targetView = isRadarSlide(state.activeSlide) ? state.activeSlide : "radar";
      try {
        await fetch("/api/atc/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ view: targetView }),
        });
        await pollAtcStatus();
      } catch (_e) { /* ignore */ }
    });
  }
  els.btnUnpin.addEventListener("click", () => { state.selectedHex = null; renderUI(); });

  // Carousel dock controls
  els.btnPrevSlide.addEventListener("click", () => stepSlide(-1));
  els.btnNextSlide.addEventListener("click", () => stepSlide(1));
  els.btnPlayPause.addEventListener("click", () => {
    state.carouselPaused = !state.carouselPaused;
    syncCarouselDock();
  });
  for (const p of els.dockPills) {
    p.addEventListener("click", () => goToSlide(p.dataset.goto));
  }

  // Keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    if (!els.settingsBackdrop.classList.contains("hidden")) {
      if (e.key === "Escape") closeSettings();
      return;
    }
    if (e.key === "ArrowRight") stepSlide(1);
    else if (e.key === "ArrowLeft") stepSlide(-1);
    else if (e.key === " ") {
      e.preventDefault();
      state.carouselPaused = !state.carouselPaused;
      syncCarouselDock();
    } else if (e.key === "n" || e.key === "N") {
      goToSlide("clock");
    } else if (e.key >= "1" && e.key <= String(SLIDE_IDS.length)) {
      goToSlide(SLIDE_IDS[Number(e.key) - 1]);
    }
  });

  // Settings drawer wiring
  for (const b of els.tabButtons) b.addEventListener("click", () => setActiveSettingsTab(b.dataset.tab));
  els.inputNightBright.addEventListener("input", () => {
    els.nightBrightVal.textContent = `${els.inputNightBright.value}%`;
  });
  els.btnSettings.addEventListener("click", openSettings);
  els.btnCloseSettings.addEventListener("click", closeSettings);
  els.settingsBackdrop.addEventListener("click", (e) => { if (e.target === els.settingsBackdrop) closeSettings(); });
  els.presetSelect.addEventListener("change", () => {
    const preset = state.presets.find((p) => p.id === els.presetSelect.value);
    if (!preset) return;
    els.inputStation.value = preset.station;
    els.inputLat.value = preset.lat;
    els.inputLon.value = preset.lon;
    els.inputRadius.value = preset.radius_nm;
  });

  els.settingsForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const screens = Array.from(document.querySelectorAll('input[name="car-screen"]:checked')).map((el) => el.value);
    if (screens.length === 0) {
      els.settingsError.textContent = "Enable at least one carousel screen.";
      setActiveSettingsTab("carousel");
      return;
    }
    const patch = {
      station_name: els.inputStation.value.trim(),
      lat: Number(els.inputLat.value),
      lon: Number(els.inputLon.value),
      radius_nm: Number(els.inputRadius.value),
      poll_interval_sec: Number(els.inputPoll.value),
      units: els.inputUnits.value,
      weather_location: {
        name: els.inputWxName.value.trim(),
        lat: els.inputWxLat.value.trim() === "" ? null : Number(els.inputWxLat.value),
        lon: els.inputWxLon.value.trim() === "" ? null : Number(els.inputWxLon.value),
      },
      carousel: {
        enabled: els.chkCarEnabled.checked,
        interval_sec: Number(els.inputCarInterval.value),
        screen_durations: {
          ...((state.config && state.config.carousel && state.config.carousel.screen_durations) || {}),
          radar: Number(els.inputDurSfo ? els.inputDurSfo.value : 300),
          sfo_dep: Number(els.inputDurSfoDep ? els.inputDurSfoDep.value : 300),
          hnl: Number(els.inputDurHnl ? els.inputDurHnl.value : 300),
          hnl_dep: Number(els.inputDurHnlDep ? els.inputDurHnlDep.value : 300),
        },
        screens,
        emergency_override: els.chkEmergency.checked,
        night_schedule_enabled: els.chkNightSched.checked,
        night_start: els.inputNightStart.value || "22:30",
        night_end: els.inputNightEnd.value || "06:30",
        night_brightness: Number(els.inputNightBright.value),
      },
      unifi: {
        enabled: els.chkUnifiEnabled.checked,
        url: els.inputUnifiUrl.value.trim(),
        site: els.inputUnifiSite.value.trim() || "default",
        api_key: els.inputUnifiKey.value.trim(),
        verify_ssl: els.chkUnifiSsl.checked,
      },
      airlabs: {
        enabled: !!(els.chkAirlabsEnabled && els.chkAirlabsEnabled.checked),
        api_key: els.inputAirlabsKey ? els.inputAirlabsKey.value.trim() : "",
        include_hnl: !!(els.chkAirlabsHnl && els.chkAirlabsHnl.checked),
      },
      atc: {
        enabled: els.chkAtcEnabled.checked,
        stt_url: els.inputAtcStt.value.trim(),
        tap_target: els.inputAtcTap ? els.inputAtcTap.value : "auto",
        highlight_sec: Number(els.inputAtcHl.value || 10),
        streams: {
          radar: { label: (document.getElementById("input-atc-lbl-radar")?.value || "").trim(), url: (document.getElementById("input-atc-url-radar")?.value || "").trim() },
          sfo_dep: { label: (document.getElementById("input-atc-lbl-sfo_dep")?.value || "").trim(), url: (document.getElementById("input-atc-url-sfo_dep")?.value || "").trim() },
          hnl: { label: (document.getElementById("input-atc-lbl-hnl")?.value || "").trim(), url: (document.getElementById("input-atc-url-hnl")?.value || "").trim() },
          hnl_dep: { label: (document.getElementById("input-atc-lbl-hnl_dep")?.value || "").trim(), url: (document.getElementById("input-atc-url-hnl_dep")?.value || "").trim() },
        },
      },
    };
    const errMsg = await patchConfig(patch);
    if (errMsg) {
      els.settingsError.textContent = errMsg;
    } else {
      state.carouselElapsedMs = 0;
      closeSettings();
    }
  });

  els.btnFullscreen.addEventListener("click", () => {
    if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
    else document.exitFullscreen?.().catch(() => {});
  });

  els.canvas.addEventListener("click", (e) => {
    const rect = els.canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    let best = null;
    let bestD = 26;
    for (const p of state.screenPositions) {
      const d = Math.hypot(p.x - x, p.y - y);
      if (d < bestD) { bestD = d; best = p; }
    }
    if (best) selectAircraft(best.hex);
    else if (state.selectedHex) { state.selectedHex = null; renderUI(); }
  });

  els.canvas.addEventListener("wheel", (e) => {
    const cfg = getStationViewConfig();
    if (!cfg) return;
    e.preventDefault();
    const meta = currentRadarMeta();
    const isDep = meta.view === "dep";
    const step = isDep ? (cfg.radius_nm < 5 ? 0.4 : 1) : 5;
    const minR = isDep ? 1.0 : 10;
    const maxR = isDep ? 20 : 200;
    const delta = e.deltaY > 0 ? step : -step;
    const next = Number(Math.max(minR, Math.min(maxR, cfg.radius_nm + delta)).toFixed(1));
    if (Math.abs(next - cfg.radius_nm) > 0.01) {
      if (isDep) {
        state.surfaceAutoZoomPaused = true;
        state.surfaceZoomOverride = next;
        updateProjectionScale();
        renderUI();
        return;
      }
      if (meta.cfgKey) {
        state.config = { ...state.config, [meta.cfgKey]: { ...(state.config[meta.cfgKey] || {}), radius_nm: next } };
      } else {
        state.config = { ...state.config, radius_nm: next };
      }
      if (state.data && state.data.station) state.data.station.radius_nm = next;
      updateProjectionScale();
      renderUI();
      clearTimeout(state.zoomSaveTimer);
      state.zoomSaveTimer = setTimeout(() => { patchStation({ radius_nm: next }); }, 450);
    }
  }, { passive: false });

  // Subtle idle cursor hide for kiosk screens.
  let cursorTimer = null;
  window.addEventListener("pointermove", () => {
    els.canvas.style.cursor = "crosshair";
    clearTimeout(cursorTimer);
    cursorTimer = setTimeout(() => { els.canvas.style.cursor = "none"; }, 6000);
  });

  window.addEventListener("resize", resizeCanvas);
  resizeCanvas();
  updateClock();
  setInterval(updateClock, 1000);
  fetchState();
  pollAtcStatus();
  state.pollTimer = setInterval(() => fetchState(), 3000);
  setInterval(() => pollAtcStatus(), 2000);
  setInterval(() => {
    if (isRadarSlide(state.activeSlide) && state.rainFrames.length > 1) {
      state.rainFrameIdx = (state.rainFrameIdx + 1) % state.rainFrames.length;
    }
  }, 1600);
  startRadarLoop();
  state.carouselLastTick = performance.now();
  setInterval(tickCarousel, 250);
})();
