(() => {
  "use strict";

  const hub = window.RadarHub;
  if (!hub) return;

  const panelState = {
    weather: null,
    space: null,
    network: null,
    rainFrameIdx: 0,
    rainTiles: new Map(),
    rainTimer: null,
    rainRafPending: false,
    issRafPending: false,
    lastDriftMin: -1,
  };

  function scheduleRainRedraw() {
    if (panelState.rainRafPending) return;
    panelState.rainRafPending = true;
    requestAnimationFrame(() => {
      panelState.rainRafPending = false;
      renderRainMap();
    });
  }

  function scheduleIssRedraw() {
    if (panelState.issRafPending) return;
    panelState.issRafPending = true;
    requestAnimationFrame(() => {
      panelState.issRafPending = false;
      renderIssMap();
    });
  }

  /* ---------- WMO Weather Descriptions & Crisp SVG Icons ---------- */
  const WMO = {
    0: ["Clear Sky", "sun"],
    1: ["Mainly Clear", "sun"],
    2: ["Partly Cloudy", "partly"],
    3: ["Overcast", "cloud"],
    45: ["Fog", "fog"],
    48: ["Rime Fog", "fog"],
    51: ["Light Drizzle", "rain"],
    53: ["Drizzle", "rain"],
    55: ["Heavy Drizzle", "rain"],
    61: ["Light Rain", "rain"],
    63: ["Rain", "rain"],
    65: ["Heavy Rain", "rain"],
    66: ["Freezing Rain", "rain"],
    67: ["Freezing Rain", "rain"],
    71: ["Light Snow", "snow"],
    73: ["Snow", "snow"],
    75: ["Heavy Snow", "snow"],
    77: ["Snow Grains", "snow"],
    80: ["Rain Showers", "rain"],
    81: ["Showers", "rain"],
    82: ["Heavy Showers", "rain"],
    85: ["Snow Showers", "snow"],
    86: ["Heavy Snow", "snow"],
    95: ["Thunderstorm", "storm"],
    96: ["T-Storm w/ Hail", "storm"],
    99: ["Severe T-Storm", "storm"],
  };

  function weatherSvg(kind, isDay) {
    if (kind === "sun" && !isDay) {
      return '<svg viewBox="0 0 64 64"><path d="M40 16a18 18 0 1 0 10 31A15 15 0 0 1 40 16z" fill="#60a5fa" opacity=".9"/></svg>';
    }
    if (kind === "sun") {
      return '<svg viewBox="0 0 64 64"><circle cx="32" cy="32" r="13" fill="#facc15"/><g stroke="#facc15" stroke-width="3" stroke-linecap="round"><line x1="32" y1="6" x2="32" y2="13"/><line x1="32" y1="51" x2="32" y2="58"/><line x1="6" y1="32" x2="13" y2="32"/><line x1="51" y1="32" x2="58" y2="32"/><line x1="13" y1="13" x2="18" y2="18"/><line x1="46" y1="46" x2="51" y2="51"/><line x1="51" y1="13" x2="46" y2="18"/><line x1="18" y1="46" x2="13" y2="51"/></g></svg>';
    }
    if (kind === "partly") {
      return '<svg viewBox="0 0 64 64"><circle cx="24" cy="24" r="9" fill="' + (isDay ? '#facc15' : '#60a5fa') + '"/><path d="M22 46h24a9 9 0 0 0 0-18 12 12 0 0 0-23-2 8 8 0 0 0-1 20z" fill="#cbd5e1"/></svg>';
    }
    if (kind === "fog") {
      return '<svg viewBox="0 0 64 64"><g stroke="#94a3b8" stroke-width="4" stroke-linecap="round"><line x1="12" y1="24" x2="52" y2="24"/><line x1="8" y1="34" x2="48" y2="34"/><line x1="16" y1="44" x2="54" y2="44"/></g></svg>';
    }
    if (kind === "rain") {
      return '<svg viewBox="0 0 64 64"><path d="M18 36h28a8 8 0 0 0 0-16 12 12 0 0 0-23-2 7 7 0 0 0-5 18z" fill="#94a3b8"/><g stroke="#22d3ee" stroke-width="3" stroke-linecap="round"><line x1="22" y1="43" x2="18" y2="53"/><line x1="34" y1="43" x2="30" y2="53"/><line x1="46" y1="43" x2="42" y2="53"/></g></svg>';
    }
    if (kind === "snow") {
      return '<svg viewBox="0 0 64 64"><path d="M18 36h28a8 8 0 0 0 0-16 12 12 0 0 0-23-2 7 7 0 0 0-5 18z" fill="#cbd5e1"/><g fill="#e0f2fe"><circle cx="22" cy="46" r="2.8"/><circle cx="33" cy="51" r="2.8"/><circle cx="44" cy="46" r="2.8"/></g></svg>';
    }
    if (kind === "storm") {
      return '<svg viewBox="0 0 64 64"><path d="M18 35h28a8 8 0 0 0 0-16 12 12 0 0 0-23-2 7 7 0 0 0-5 18z" fill="#64748b"/><polygon points="34,36 24,50 32,50 28,60 42,45 34,45" fill="#facc15"/></svg>';
    }
    return '<svg viewBox="0 0 64 64"><path d="M18 44h28a9 9 0 0 0 0-18 12 12 0 0 0-23-2 8 8 0 0 0-5 20z" fill="#94a3b8"/></svg>';
  }

  function isMetric() {
    const cfg = hub.getConfig();
    return cfg && cfg.units === "metric";
  }

  function fmtTemp(c) {
    if (c == null) return "—";
    return isMetric() ? `${Math.round(c)}°C` : `${Math.round(c * 1.8 + 32)}°F`;
  }

  function fmtTempShort(c) {
    if (c == null) return "—";
    return isMetric() ? `${Math.round(c)}°` : `${Math.round(c * 1.8 + 32)}°`;
  }

  function fmtWind(kmh) {
    if (kmh == null) return "—";
    return isMetric() ? `${Math.round(kmh)} km/h` : `${Math.round(kmh * 0.621371)} mph`;
  }

  function fmtPressure(hpa) {
    if (hpa == null) return "—";
    return isMetric() ? `${Math.round(hpa)} hPa` : `${(hpa * 0.02953).toFixed(2)} inHg`;
  }

  function fmtKm(km) {
    if (km == null) return "—";
    return isMetric() ? `${Math.round(km).toLocaleString()} km` : `${Math.round(km * 0.621371).toLocaleString()} mi`;
  }

  function compassDir(deg) {
    if (deg == null) return "";
    const dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
    return dirs[Math.round((((deg % 360) + 360) % 360) / 45) % 8];
  }

  function moonSvg(phase) {
    const p = ((phase % 1) + 1) % 1;
    const r = 24;
    const cx = 30;
    const cy = 30;
    const light = "#e2e8f0";
    const dark = "#0c1926";
    // Compute illuminated limb sweep.
    const k = Math.cos(2 * Math.PI * p);
    const rx = Math.abs(k) * r;
    const waxing = p <= 0.5;
    const sweepTerm = p < 0.25 ? 0 : p < 0.5 ? 1 : p < 0.75 ? 0 : 1;
    const d = waxing
      ? `M ${cx} ${cy - r} A ${r} ${r} 0 0 1 ${cx} ${cy + r} A ${rx.toFixed(2)} ${r} 0 0 ${sweepTerm} ${cx} ${cy - r} Z`
      : `M ${cx} ${cy - r} A ${r} ${r} 0 0 0 ${cx} ${cy + r} A ${rx.toFixed(2)} ${r} 0 0 ${sweepTerm} ${cx} ${cy - r} Z`;
    return `<svg viewBox="0 0 60 60"><circle cx="${cx}" cy="${cy}" r="${r}" fill="${dark}" stroke="rgba(148,163,184,.35)" stroke-width="1"/><path d="${d}" fill="${light}"/></svg>`;
  }

  function fmtUptime(sec) {
    if (!sec) return "—";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}d ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function fmtTime12(iso) {
    if (!iso) return "—";
    const part = String(iso).split("T")[1];
    if (!part) return "—";
    const [hStr, mStr] = part.slice(0, 5).split(":");
    const h24 = Number(hStr);
    if (!Number.isFinite(h24)) return "—";
    const ampm = h24 >= 12 ? "PM" : "AM";
    const h12 = h24 % 12 || 12;
    return `${h12}:${mStr} ${ampm}`;
  }

  function fmtHour12(iso) {
    const part = String(iso || "").split("T")[1];
    if (!part) return "";
    const h24 = Number(part.slice(0, 2));
    if (!Number.isFinite(h24)) return "";
    return `${h24 % 12 || 12} ${h24 >= 12 ? "PM" : "AM"}`;
  }

  function fmtRateBps(bps) {
    if (bps == null) return "—";
    if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(1)} Mbps`;
    if (bps >= 1_000) return `${(bps / 1_000).toFixed(0)} Kbps`;
    return `${Math.round(bps)} bps`;
  }

  function escHtml(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }

  /* ---------- Weather Panel Renderer ---------- */
  function renderWeather() {
    const data = panelState.weather;
    if (!data || !data.weather) return;
    const wx = data.weather;
    const cur = wx.current || {};
    const today = (wx.daily || [])[0] || {};
    const [desc, iconKind] = WMO[cur.code] || ["Clear", "sun"];

    document.getElementById("wx-icon-box").innerHTML = weatherSvg(iconKind, cur.is_day);
    document.getElementById("wx-temp").textContent = fmtTempShort(cur.temp_c);
    document.getElementById("wx-cond").textContent = desc;
    document.getElementById("wx-feels").textContent = `Feels ${fmtTemp(cur.feels_c)}  ·  H ${fmtTempShort(today.max_c)} / L ${fmtTempShort(today.min_c)}`;
    const wxLocEl = document.getElementById("wx-updated");
    if (wxLocEl) wxLocEl.textContent = data.location_name ? `${data.location_name} · Open-Meteo` : "Open-Meteo";

    document.getElementById("wx-wind").textContent = `${fmtWind(cur.wind_kmh)} ${compassDir(cur.wind_dir)}`;
    document.getElementById("wx-gust").textContent = cur.wind_gust_kmh != null ? `Gusts ${fmtWind(cur.wind_gust_kmh)}` : "Steady";
    document.getElementById("wx-humidity").textContent = cur.humidity != null ? `${Math.round(cur.humidity)}%` : "—";
    document.getElementById("wx-cloud").textContent = cur.cloud_cover != null ? `Clouds ${Math.round(cur.cloud_cover)}%` : "";
    document.getElementById("wx-pressure").textContent = fmtPressure(cur.pressure_hpa);
    document.getElementById("wx-uv").textContent = today.uv_max != null ? `Peak UV ${today.uv_max.toFixed(1)}` : "";

    const aqi = data.aqi;
    const aqiEl = document.getElementById("wx-aqi");
    if (aqi && aqi.us_aqi != null) {
      const val = Math.round(aqi.us_aqi);
      const label = val <= 50 ? "Good" : val <= 100 ? "Mod" : val <= 150 ? "USG" : "Poor";
      aqiEl.textContent = `${val} ${label}`;
      aqiEl.style.color = val <= 50 ? "#34d399" : val <= 100 ? "#facc15" : val <= 150 ? "#fb923c" : "#f87171";
      document.getElementById("wx-pm25").textContent = aqi.pm2_5 != null ? `PM2.5 ${aqi.pm2_5.toFixed(1)} µg/m³` : "";
    } else {
      aqiEl.textContent = "—";
      aqiEl.style.color = "";
      document.getElementById("wx-pm25").textContent = "";
    }

    // Solar arc SVG.
    const riseStr = fmtTime12(today.sunrise);
    const setStr = fmtTime12(today.sunset);
    let frac = 0.5;
    if (today.sunrise && today.sunset) {
      const now = new Date();
      const parseLocalMin = (s) => {
        const part = String(s || "").split("T")[1] || "00:00";
        const hhmm = part.slice(0, 5).split(":");
        return Number(hhmm[0]) * 60 + Number(hhmm[1]);
      };
      const rm = parseLocalMin(today.sunrise);
      const sm = parseLocalMin(today.sunset);
      const cm = now.getHours() * 60 + now.getMinutes();
      const dur = Math.max(1, sm - rm);
      frac = Math.max(0, Math.min(1, (cm - rm) / dur));
      const dh = Math.floor(dur / 60);
      const dm = dur % 60;
      document.getElementById("wx-daylight").textContent = `${dh}h ${dm}m daylight`;
    }
    const ax = 40 + frac * 240;
    const ay = 78 - Math.sin(frac * Math.PI) * 56;
    const sunActive = cur.is_day;
    document.getElementById("wx-solar-svg").innerHTML = `
      <svg viewBox="0 0 320 105">
        <line x1="20" y1="78" x2="300" y2="78" stroke="rgba(56,189,248,.22)" stroke-width="1"/>
        <path d="M 40 78 Q 160 -34 280 78" fill="none" stroke="rgba(250,204,21,.28)" stroke-width="2" stroke-dasharray="4 4"/>
        ${sunActive ? `<circle cx="${ax.toFixed(1)}" cy="${ay.toFixed(1)}" r="10" fill="rgba(250,204,21,.22)"/><circle cx="${ax.toFixed(1)}" cy="${ay.toFixed(1)}" r="5" fill="#facc15"/>` : ""}
        <text x="40" y="96" fill="#7ea0b4" font-family="ui-monospace,Menlo,monospace" font-size="11" text-anchor="middle">↑ ${riseStr}</text>
        <text x="160" y="96" fill="#4b697c" font-family="ui-monospace,Menlo,monospace" font-size="10" text-anchor="middle">${sunActive ? "DAYLIGHT" : "NIGHT"}</text>
        <text x="280" y="96" fill="#7ea0b4" font-family="ui-monospace,Menlo,monospace" font-size="11" text-anchor="middle">↓ ${setStr}</text>
      </svg>
    `;

    // 18-hour temp + precip SVG.
    const hourly = wx.hourly || [];
    if (hourly.length >= 2) {
      const temps = hourly.map((h) => h.temp_c).filter((t) => t != null);
      const tMin = Math.min(...temps) - 2;
      const tMax = Math.max(...temps) + 2;
      const tSpan = Math.max(1, tMax - tMin);
      const W = 520;
      const H = 115;
      const padL = 22;
      const padR = 16;
      const padT = 18;
      const padB = 22;
      const xStep = (W - padL - padR) / (hourly.length - 1);
      const pts = [];
      const bars = [];
      const labels = [];

      hourly.forEach((h, i) => {
        const x = padL + i * xStep;
        if (h.temp_c != null) {
          const y = padT + (1 - (h.temp_c - tMin) / tSpan) * (H - padT - padB);
          pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
          if (i % 3 === 0) {
            labels.push(`<text x="${x.toFixed(1)}" y="${(y - 6).toFixed(1)}" fill="#e6f4fa" font-family="ui-monospace,Menlo,monospace" font-size="10" text-anchor="middle">${fmtTempShort(h.temp_c)}</text>`);
          }
        }
        const pop = Math.max(0, Math.min(100, h.pop_pct || 0));
        if (pop > 0) {
          const bh = (pop / 100) * (H - padT - padB) * 0.55;
          bars.push(`<rect x="${(x - 4).toFixed(1)}" y="${(H - padB - bh).toFixed(1)}" width="8" height="${bh.toFixed(1)}" rx="2" fill="rgba(34,211,238,.28)"/>`);
        }
        if (i % 3 === 0) {
          labels.push(`<text x="${x.toFixed(1)}" y="${H - 5}" fill="#7ea0b4" font-family="ui-monospace,Menlo,monospace" font-size="9" text-anchor="middle">${fmtHour12(h.time)}</text>`);
        }
      });

      const area = `M ${padL},${H - padB} L ${pts.join(" L ")} L ${(padL + (hourly.length - 1) * xStep).toFixed(1)},${H - padB} Z`;
      document.getElementById("wx-hourly-svg").innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
          <defs><linearGradient id="tempGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#facc15" stop-opacity=".28"/><stop offset="100%" stop-color="#facc15" stop-opacity="0"/></linearGradient></defs>
          ${bars.join("")}
          <path d="${area}" fill="url(#tempGrad)"/>
          <polyline points="${pts.join(" ")}" fill="none" stroke="#facc15" stroke-width="2.2" stroke-linejoin="round"/>
          ${labels.join("")}
        </svg>
      `;
    }

    // 5-day compact strip.
    const strip = document.getElementById("wx-daily-strip");
    strip.innerHTML = (wx.daily || []).slice(0, 5).map((d, idx) => {
      const dtObj = new Date(d.date + "T12:00:00");
      const name = idx === 0 ? "TODAY" : dtObj.toLocaleDateString([], { weekday: "short" }).toUpperCase();
      return `<div class="day-chip"><div class="d-name">${name}</div><div class="d-temp">${fmtTempShort(d.max_c)} <span class="d-low">${fmtTempShort(d.min_c)}</span></div><div class="d-pop">${d.pop_max ? Math.round(d.pop_max) + "%" : "0%"}</div></div>`;
    }).join("");

    renderRainMap();
  }

  function getRainTile(ts, z, x, y) {
    const key = `${ts}/${z}/${x}/${y}`;
    let entry = panelState.rainTiles.get(key);
    if (entry) return entry;
    const img = new Image();
    entry = { img, loaded: false };
    img.onload = () => { entry.loaded = true; };
    img.src = `/api/rain/${ts}/${z}/${x}/${y}.png`;
    if (panelState.rainTiles.size > 120) {
      panelState.rainTiles.delete(panelState.rainTiles.keys().next().value);
    }
    panelState.rainTiles.set(key, entry);
    return entry;
  }

  function renderRainMap() {
    if (hub.getActiveSlide() !== "weather") return;
    const canvas = document.getElementById("rain-canvas");
    const cfg = hub.getConfig();
    if (!canvas || !cfg) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    if (rect.width < 40 || rect.height < 40) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.floor(rect.width);
    const h = Math.floor(rect.height);
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
    }
    const c = canvas.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.fillStyle = "#061017";
    c.fillRect(0, 0, w, h);

    const wxData = panelState.weather;
    const mapLat = (wxData && wxData.lat != null) ? wxData.lat : cfg.lat;
    const mapLon = (wxData && wxData.lon != null) ? wxData.lon : cfg.lon;
    const z = 7;
    const maxTile = (1 << z) - 1;
    const center = hub.latLonToMercator(mapLat, mapLon, z);
    const cx = w / 2;
    const cy = h / 2;
    const minX = Math.floor((center.x - cx) / 256);
    const maxX = Math.floor((center.x + cx) / 256);
    const minY = Math.max(0, Math.floor((center.y - cy) / 256));
    const maxY = Math.min(maxTile, Math.floor((center.y + cy) / 256));

    for (let tx = minX; tx <= maxX; tx++) {
      const wx = ((tx % (maxTile + 1)) + (maxTile + 1)) % (maxTile + 1);
      for (let ty = minY; ty <= maxY; ty++) {
        const base = hub.getTileImage(z, wx, ty, scheduleRainRedraw);
        if (base.loaded) {
          c.drawImage(base.img, cx + tx * 256 - center.x, cy + ty * 256 - center.y, 256.5, 256.5);
        }
      }
    }

    const frames = (panelState.weather && panelState.weather.rain && panelState.weather.rain.frames) || [];
    const badge = document.getElementById("wx-rain-badge");
    if (frames.length > 0) {
      const frame = frames[panelState.rainFrameIdx % frames.length];
      c.save();
      c.globalAlpha = 0.78;
      for (let tx = minX; tx <= maxX; tx++) {
        const wx = ((tx % (maxTile + 1)) + (maxTile + 1)) % (maxTile + 1);
        for (let ty = minY; ty <= maxY; ty++) {
          const rTile = getRainTile(frame.time, z, wx, ty);
          if (rTile.loaded) {
            c.drawImage(rTile.img, cx + tx * 256 - center.x, cy + ty * 256 - center.y, 256.5, 256.5);
          }
        }
      }
      c.restore();
      const d = new Date(frame.time * 1000);
      badge.textContent = `RADAR ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true })}  (${(panelState.rainFrameIdx % frames.length) + 1}/${frames.length})`;
    } else {
      badge.textContent = "Clear / No precip frames";
    }

    // Home marker
    c.fillStyle = "#34d399";
    c.strokeStyle = "#040a10";
    c.lineWidth = 2;
    c.beginPath(); c.arc(cx, cy, 4.5, 0, Math.PI * 2); c.fill(); c.stroke();
  }

  /* ---------- ISS & Space Weather Renderer ---------- */
  function renderSpace() {
    const data = panelState.space;
    if (!data) return;
    const iss = data.iss;

    if (iss) {
      const sunlit = iss.visibility === "daylight";
      const pill = document.getElementById("iss-vis-pill");
      pill.textContent = sunlit ? "IN SUNLIGHT" : "EARTH ECLIPSE";
      pill.style.color = sunlit ? "#22d3ee" : "#fb923c";

      document.getElementById("iss-alt").textContent = fmtKm(iss.alt_km);
      document.getElementById("iss-vel").textContent = isMetric()
        ? `${Math.round(iss.vel_kmh).toLocaleString()} km/h`
        : `${Math.round(iss.vel_kmh * 0.621371).toLocaleString()} mph`;
      document.getElementById("iss-dist").textContent = fmtKm(data.distance_from_home_km);
      document.getElementById("iss-coords").textContent = `${Math.abs(iss.lat).toFixed(1)}°${iss.lat >= 0 ? "N" : "S"} ${Math.abs(iss.lon).toFixed(1)}°${iss.lon >= 0 ? "E" : "W"}`;
    }
    if (data.next_closest) {
      document.getElementById("iss-next-eta").textContent = data.next_closest.eta_min === 0 ? "NOW" : `in ${data.next_closest.eta_min}m`;
      document.getElementById("iss-next-dist").textContent = `${fmtKm(data.next_closest.dist_km)} away`;
    }

    const kp = data.kp_current;
    const kpBadge = document.getElementById("kp-status");
    kpBadge.textContent = data.kp_status || "QUIET";
    kpBadge.className = "kp-pill" + (kp >= 5 ? " storm" : kp >= 3.5 ? " warn" : "");
    document.getElementById("kp-val").textContent = kp != null ? kp.toFixed(1) : "—";

    const wind = data.solar_wind || {};
    document.getElementById("sw-speed").textContent = wind.speed_kms != null ? `${Math.round(wind.speed_kms)} km/s` : "—";
    document.getElementById("sw-bz").textContent = wind.bz_nt != null ? `${wind.bz_nt > 0 ? "+" : ""}${wind.bz_nt} / ${wind.bt_nt ?? "—"} nT` : "—";

    const bars = data.kp_history || [];
    document.getElementById("kp-bars").innerHTML = bars.map((b) => {
      const hPct = Math.max(6, Math.min(100, (b.kp / 9) * 100));
      const col = b.kp >= 6 ? "#ef4444" : b.kp >= 5 ? "#fb923c" : b.kp >= 4 ? "#facc15" : "#34d399";
      return `<div class="kp-bar-col" title="Kp ${b.kp} (${b.time})"><div class="kp-bar-fill" style="height:${hPct.toFixed(0)}%;background:${col}"></div></div>`;
    }).join("");

    if (data.moon) {
      document.getElementById("moon-svg").innerHTML = moonSvg(data.moon.phase);
      document.getElementById("moon-name").textContent = data.moon.name;
      document.getElementById("moon-sub").textContent = `${Math.round(data.moon.illumination_pct)}% lit · Day ${data.moon.age_days}`;
    }

    renderIssMap();
  }

  function worldToXY(lat, lon, w, h) {
    const x = ((lon + 180) / 360) * w;
    // Clamp Mercator nicely to +/- 72 deg for balanced world aspect ratio.
    const clamped = Math.max(-72, Math.min(72, lat));
    const rad = hub.toRad(clamped);
    const maxY = Math.log(Math.tan(Math.PI / 4 + hub.toRad(72) / 2));
    const yNorm = Math.log(Math.tan(Math.PI / 4 + rad / 2)) / maxY;
    const y = (1 - yNorm) * (h / 2);
    return { x, y };
  }

  function renderIssMap() {
    if (hub.getActiveSlide() !== "space") return;
    const canvas = document.getElementById("iss-canvas");
    const cfg = hub.getConfig();
    const data = panelState.space;
    if (!canvas || !cfg) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    if (rect.width < 60 || rect.height < 60) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.floor(rect.width);
    const h = Math.floor(rect.height);
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
    }
    const c = canvas.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.fillStyle = "#040a10";
    c.fillRect(0, 0, w, h);

    // Draw Esri z=2 world tiles mapped cleanly onto our ±72° Mercator canvas.
    const z = 2;
    const n = 4;
    const mercFull = 256 * n;
    const topWorld = hub.latLonToMercator(72, -180, z).y;
    const botWorld = hub.latLonToMercator(-72, -180, z).y;
    const spanY = botWorld - topWorld;
    c.save();
    c.globalAlpha = 0.85;
    for (let tx = 0; tx < n; tx++) {
      for (let ty = 0; ty < n; ty++) {
        const entry = hub.getTileImage(z, tx, ty, scheduleIssRedraw);
        if (entry.loaded) {
          const dx = (tx * 256 / mercFull) * w;
          const dw = (256 / mercFull) * w + 0.6;
          const dy = ((ty * 256 - topWorld) / spanY) * h;
          const dh = (256 / spanY) * h + 0.6;
          c.drawImage(entry.img, dx, dy, dw, dh);
        }
      }
    }
    c.restore();

    // Subtle dark-teal atmospheric overlay + graticule.
    c.fillStyle = "rgba(4, 18, 28, 0.28)";
    c.fillRect(0, 0, w, h);
    c.strokeStyle = "rgba(34, 211, 238, 0.1)";
    c.lineWidth = 1;
    for (const lat of [-60, -30, 0, 30, 60]) {
      const p0 = worldToXY(lat, -180, w, h);
      c.beginPath(); c.moveTo(0, p0.y); c.lineTo(w, p0.y); c.stroke();
    }
    for (let lon = -150; lon <= 150; lon += 30) {
      const p0 = worldToXY(0, lon, w, h);
      c.beginPath(); c.moveTo(p0.x, 0); c.lineTo(p0.x, h); c.stroke();
    }

    // Home marker
    const homePt = worldToXY(cfg.lat, cfg.lon, w, h);
    c.fillStyle = "#34d399";
    c.beginPath(); c.arc(homePt.x, homePt.y, 4.5, 0, Math.PI * 2); c.fill();
    c.font = "700 10px ui-monospace, Menlo, monospace";
    c.fillStyle = "#a7f3d0";
    c.fillText((cfg.station_name || "HOME").replace(" RADAR", ""), homePt.x + 8, homePt.y + 3);

    if (!data || !data.iss) return;
    const nowSec = Date.now() / 1000;
    const track = data.track || [];

    // Ground track split across antimeridian (±180°).
    if (track.length > 1) {
      c.save();
      c.lineWidth = 2;
      for (let i = 1; i < track.length; i++) {
        const a = track[i - 1];
        const b = track[i];
        if (Math.abs(b.lon - a.lon) > 180) continue;
        const pa = worldToXY(a.lat, a.lon, w, h);
        const pb = worldToXY(b.lat, b.lon, w, h);
        const isPast = b.ts < nowSec;
        c.strokeStyle = isPast ? "rgba(148, 163, 184, 0.45)" : "rgba(34, 211, 238, 0.85)";
        c.setLineDash(isPast ? [] : [5, 4]);
        c.beginPath(); c.moveTo(pa.x, pa.y); c.lineTo(pb.x, pb.y); c.stroke();
      }
      c.restore();
    }

    // ISS visibility footprint polygon (~radius km around sub-satellite point).
    const iss = data.iss;
    const rRad = (iss.footprint_km / 2) / 6371.0;
    const lat1 = hub.toRad(iss.lat);
    const lon1 = hub.toRad(iss.lon);
    c.save();
    c.fillStyle = iss.visibility === "daylight" ? "rgba(34, 211, 238, 0.14)" : "rgba(251, 146, 60, 0.14)";
    c.strokeStyle = iss.visibility === "daylight" ? "rgba(34, 211, 238, 0.55)" : "rgba(251, 146, 60, 0.55)";
    c.lineWidth = 1.3;
    c.beginPath();
    let prevLon = null;
    for (let deg = 0; deg <= 360; deg += 10) {
      const brg = hub.toRad(deg);
      const lat2 = Math.asin(Math.sin(lat1) * Math.cos(rRad) + Math.cos(lat1) * Math.sin(rRad) * Math.cos(brg));
      const lon2 = lon1 + Math.atan2(Math.sin(brg) * Math.sin(rRad) * Math.cos(lat1), Math.cos(rRad) - Math.sin(lat1) * Math.sin(lat2));
      const lonDeg = ((hub.toDeg(lon2) + 540) % 360) - 180;
      const pt = worldToXY(hub.toDeg(lat2), lonDeg, w, h);
      if (prevLon === null || Math.abs(lonDeg - prevLon) > 180) c.moveTo(pt.x, pt.y);
      else c.lineTo(pt.x, pt.y);
      prevLon = lonDeg;
    }
    c.stroke();
    c.restore();

    // Dashed range line from Home to ISS
    const issPt = worldToXY(iss.lat, iss.lon, w, h);
    if (Math.abs(iss.lon - cfg.lon) < 180) {
      c.save();
      c.strokeStyle = "rgba(52, 211, 153, 0.35)";
      c.setLineDash([3, 5]);
      c.lineWidth = 1;
      c.beginPath(); c.moveTo(homePt.x, homePt.y); c.lineTo(issPt.x, issPt.y); c.stroke();
      c.restore();
    }

    // Crisp vector ISS icon
    const issColor = iss.visibility === "daylight" ? "#22d3ee" : "#fb923c";
    c.save();
    c.translate(issPt.x, issPt.y);
    c.fillStyle = issColor;
    c.shadowColor = issColor;
    c.shadowBlur = 12;
    c.fillRect(-13, -6, 6, 12);
    c.fillRect(7, -6, 6, 12);
    c.fillRect(-6, -2, 12, 4);
    c.fillStyle = "#fff";
    c.beginPath(); c.arc(0, 0, 2.2, 0, Math.PI * 2); c.fill();
    c.restore();
    c.font = "700 10px ui-monospace, Menlo, monospace";
    c.fillStyle = "#fff";
    c.fillText("ISS", issPt.x + 16, issPt.y + 4);
  }

  /* ---------- Network & Pi Health Renderer ---------- */
  function sparklineSvg(seriesList, unitSuffix) {
    const valid = seriesList.flatMap((s) => s.values);
    if (valid.length === 0) {
      return '<svg viewBox="0 0 400 90"><text x="200" y="48" fill="#4b697c" font-family="ui-monospace,Menlo,monospace" font-size="11" text-anchor="middle">Collecting samples...</text></svg>';
    }
    const maxV = Math.max(1, ...valid) * 1.15;
    const W = 400;
    const H = 90;
    const padL = 32;
    const padR = 8;
    const padT = 8;
    const padB = 12;

    const lines = seriesList.map((s) => {
      const vals = s.values;
      if (vals.length < 2) return "";
      const xStep = (W - padL - padR) / Math.max(1, vals.length - 1);
      const pts = vals.map((v, i) => `${(padL + i * xStep).toFixed(1)},${(padT + (1 - v / maxV) * (H - padT - padB)).toFixed(1)}`);
      return `<polyline points="${pts.join(" ")}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round"/>`;
    }).join("");

    return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="rgba(56,189,248,.12)" stroke-dasharray="3 3"/>
      <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="rgba(56,189,248,.2)"/>
      <text x="${padL - 4}" y="${padT + 8}" fill="#4b697c" font-family="ui-monospace,Menlo,monospace" font-size="9" text-anchor="end">${Math.round(maxV)}${unitSuffix || ""}</text>
      <text x="${padL - 4}" y="${H - padB}" fill="#4b697c" font-family="ui-monospace,Menlo,monospace" font-size="9" text-anchor="end">0</text>
      ${lines}
    </svg>`;
  }

  function renderNetwork() {
    const d = panelState.network;
    if (!d) return;
    const net = d.network || {};

    document.getElementById("net-wan-rtt").textContent = net.wan_rtt_ms != null ? `${net.wan_rtt_ms.toFixed(1)} ms` : "—";
    document.getElementById("net-wan-sub").textContent = `Jitter ${net.jitter_ms != null ? net.jitter_ms + " ms" : "—"} · Loss ${net.loss_pct != null ? net.loss_pct + "%" : "—"}`;
    document.getElementById("net-gw-rtt").textContent = net.gw_rtt_ms != null ? `${net.gw_rtt_ms.toFixed(1)} ms` : "—";
    document.getElementById("net-gw-sub").textContent = `${net.local_ip || "—"} → ${net.gateway_ip || "—"}`;
    document.getElementById("net-dns").textContent = net.dns_ms != null ? `DNS ${net.dns_ms} ms` : "DNS —";

    const tempStr = d.temp_c != null ? (isMetric() ? `${d.temp_c.toFixed(1)}°C` : `${(d.temp_c * 1.8 + 32).toFixed(0)}°F`) : "—";
    document.getElementById("net-cpu-temp").textContent = `${Math.round(d.cpu.total_pct)}% · ${tempStr}`;
    const thrOk = !d.throttled || d.throttled === "0x0";
    const thrEl = document.getElementById("net-throttle");
    thrEl.textContent = thrOk ? `Power OK (${d.throttled || "0x0"})` : `Throttle: ${d.throttled}`;
    thrEl.style.color = thrOk ? "#34d399" : "#f87171";

    const mem = d.memory || {};
    const disk = d.disk || {};
    document.getElementById("net-mem-disk").textContent = `${mem.pct != null ? Math.round(mem.pct) + "%" : "—"} · ${Math.round(disk.pct || 0)}%`;
    document.getElementById("net-mem-sub").textContent = `Uptime ${fmtUptime(d.uptime_sec)} · Load ${(d.load || []).join("/")}`;
    document.getElementById("net-host-label").textContent = `${d.hostname || ""} (${d.platform || ""})`;

    document.getElementById("net-rtt-svg").innerHTML = sparklineSvg([
      { color: "#22d3ee", values: net.wan_rtt_history || [] },
      { color: "#34d399", values: net.gw_rtt_history || [] },
    ], "");
    document.getElementById("net-bw-svg").innerHTML = sparklineSvg([
      { color: "#22d3ee", values: net.rx_history || [] },
      { color: "#facc15", values: net.tx_history || [] },
    ], "");
    document.getElementById("net-rx").textContent = `${(net.rx_kbps || 0).toFixed(1)} KB/s`;
    document.getElementById("net-tx").textContent = `${(net.tx_kbps || 0).toFixed(1)} KB/s`;

    const wifi = net.wifi || {};
    document.getElementById("net-wifi-info").textContent = wifi.ssid
      ? `${wifi.ssid} · ${wifi.rssi_dbm ?? "?"} dBm`
      : net.iface || "—";

    // Cores & meters
    const cores = (d.cpu && d.cpu.cores) || [];
    document.getElementById("net-cores").innerHTML = cores.map((pct, i) => `
      <div class="core-col">
        <div class="core-track"><div class="core-fill" style="height:${Math.max(4, Math.round(pct))}%"></div></div>
        <span>C${i} ${Math.round(pct)}%</span>
      </div>
    `).join("");

    document.getElementById("meter-ram").style.width = `${mem.pct || 0}%`;
    document.getElementById("meter-ram-txt").textContent = mem.used_mb != null ? `${mem.used_mb}/${mem.total_mb}M` : "—";
    document.getElementById("meter-disk").style.width = `${disk.pct || 0}%`;
    document.getElementById("meter-disk-txt").textContent = `${disk.used_gb}/${disk.total_gb}G`;

    const svcs = d.services || {};
    document.getElementById("net-services").innerHTML = Object.entries(svcs).map(([k, v]) => {
      const ok = v === "active" || v === "preview";
      return `<span class="svc-pill ${ok ? "" : "down"}">${k}: ${v}</span>`;
    }).join("");

    // Optional UniFi card
    const u = d.unifi || {};
    const uBadge = document.getElementById("unifi-status");
    const uBody = document.getElementById("unifi-body");
    if (!u.configured) {
      uBadge.textContent = "LOCAL ONLY";
      uBadge.className = "kp-pill";
      uBody.innerHTML = '<div class="unifi-empty">Connect your UniFi OS Console in <strong>SET → Night &amp; UniFi</strong> to show live client &amp; device counts alongside Pi telemetry.</div>';
    } else if (u.ok) {
      uBadge.textContent = (u.site_name || "CONNECTED").toUpperCase();
      uBadge.className = "kp-pill";
      uBody.innerHTML = `<div class="unifi-stats">
        <div class="tel-cell"><span class="tel-label">CLIENTS</span><span class="tel-value" style="color:#22d3ee">${u.clients_total ?? "—"}</span></div>
        <div class="tel-cell"><span class="tel-label">DEVICES</span><span class="tel-value" style="color:#34d399">${u.devices_online ?? "—"}/${u.devices_total ?? "—"}</span></div>
        <div class="tel-cell"><span class="tel-label">STATUS</span><span class="tel-value" style="color:#34d399">ONLINE</span></div>
      </div>`;
    } else {
      uBadge.textContent = "ERROR";
      uBadge.className = "kp-pill storm";
      uBody.innerHTML = `<div class="unifi-empty">UniFi API error: ${escHtml(u.error || "unreachable")}</div>`;
    }
    renderUnifiPage();
  }

  /* ---------- Dedicated UniFi Fleet Renderer ---------- */
  function renderUnifiPage() {
    const d = panelState.network;
    const u = (d && d.unifi) || {};
    const statusEl = document.getElementById("uf-wan-status");
    const subEl = document.getElementById("uf-wan-sub");
    const bwEl = document.getElementById("uf-wan-bw");
    const bwSubEl = document.getElementById("uf-wan-bw-sub");
    const cliEl = document.getElementById("uf-clients");
    const cliSubEl = document.getElementById("uf-clients-sub");
    const devEl = document.getElementById("uf-devices");
    const updEl = document.getElementById("uf-updates");
    const siteEl = document.getElementById("uf-site-label");
    const uplinksEl = document.getElementById("uf-uplinks");
    const fleetEl = document.getElementById("uf-fleet-grid");
    const splitEl = document.getElementById("uf-client-split");
    const blockedEl = document.getElementById("uf-blocked");
    const blockedSubEl = document.getElementById("uf-blocked-sub");

    if (!u.configured) {
      statusEl.textContent = "NOT SET";
      statusEl.style.color = "#facc15";
      subEl.textContent = "Configure in SET → Night & UniFi";
      bwEl.textContent = "—"; cliEl.textContent = "—"; devEl.textContent = "—";
      if (blockedEl) blockedEl.textContent = "—";
      if (blockedSubEl) blockedSubEl.textContent = "Ad Block · FW";
      uplinksEl.innerHTML = '<div class="unifi-empty">No UniFi console connected yet.</div>';
      fleetEl.innerHTML = "";
      return;
    }
    if (!u.ok) {
      statusEl.textContent = "ERROR";
      statusEl.style.color = "#f87171";
      subEl.textContent = u.error || "Unreachable";
      return;
    }

    const wan = u.wan || {};
    const wanUp = !wan.status || wan.status === "OK";
    statusEl.textContent = wanUp ? "ONLINE" : wan.status;
    statusEl.style.color = wanUp ? "#34d399" : "#f87171";
    const latTxt = wan.latency_ms != null ? `${Math.round(wan.latency_ms)} ms` : "";
    const ispTxt = wan.isp_name || "WAN";
    subEl.textContent = [ispTxt, latTxt, wan.uptime_sec ? `up ${fmtUptime(wan.uptime_sec)}` : ""].filter(Boolean).join(" · ");

    const rxM = wan.rx_mbps != null ? wan.rx_mbps : 0;
    const txM = wan.tx_mbps != null ? wan.tx_mbps : 0;
    bwEl.textContent = `${rxM.toFixed(1)} ↓`;
    bwSubEl.textContent = `Up ${txM.toFixed(1)} Mbps`;
    document.getElementById("uf-rx").textContent = `${rxM.toFixed(1)} Mbps`;
    document.getElementById("uf-tx").textContent = `${txM.toFixed(1)} Mbps`;

    cliEl.textContent = String(u.clients_total ?? "—");
    cliSubEl.textContent = `${u.clients_wireless ?? 0} Wi-Fi · ${u.clients_wired ?? 0} Wired`;
    splitEl.textContent = `${u.clients_wireless ?? 0} wireless / ${u.clients_wired ?? 0} wired`;

    devEl.textContent = `${u.devices_online ?? 0}/${u.devices_total ?? 0}`;
    updEl.textContent = u.updates_available > 0 ? `${u.updates_available} firmware update${u.updates_available > 1 ? "s" : ""}` : "All firmware current";
    updEl.style.color = u.updates_available > 0 ? "#facc15" : "#34d399";
    siteEl.textContent = `Site: ${u.site_name || "Default"}`;

    const sec = u.security || {};
    if (blockedEl) {
      blockedEl.textContent = sec.blocked_24h != null ? Number(sec.blocked_24h).toLocaleString() : "—";
      blockedEl.className = "kpi-big " + ((sec.security_events_24h || 0) > 10 ? "amber" : "cyan");
    }
    if (blockedSubEl) {
      const parts = [];
      if (sec.adblock_pct != null) parts.push(`Ad ${sec.adblock_pct}%`);
      if (sec.firewall_pct != null) parts.push(`FW ${sec.firewall_pct}%`);
      if (sec.security_events_24h != null) parts.push(`${sec.security_events_24h} sec`);
      blockedSubEl.textContent = parts.length ? parts.join(" · ") : "Ad Block · FW";
    }

    document.getElementById("uf-bw-svg").innerHTML = sparklineSvg([
      { color: "#22d3ee", values: u.wan_rx_history || [] },
      { color: "#facc15", values: u.wan_tx_history || [] },
    ], "");

    const devs = u.devices || [];
    const maxCli = Math.max(1, ...devs.map((dv) => dv.clients || 0));
    const activeUplinks = devs.filter((dv) => dv.clients > 0 || (dv.features || []).includes("accessPoint"));
    uplinksEl.innerHTML = activeUplinks.map((dv) => {
      const pct = Math.round(((dv.clients || 0) / maxCli) * 100);
      const isAp = (dv.features || []).includes("accessPoint");
      return `<div class="uf-uplink-row">
        <span class="uf-uplink-name" title="${escHtml(dv.name)}">${escHtml(dv.name)}</span>
        <div class="meter-track"><div class="meter-fill" style="width:${Math.max(dv.clients ? 4 : 0, pct)}%;background:${isAp ? "linear-gradient(90deg,#22d3ee,#34d399)" : "#60a5fa"}"></div></div>
        <span class="uf-uplink-count">${dv.clients || 0}</span>
      </div>`;
    }).join("") || '<div class="unifi-empty">No uplink distribution data yet.</div>';

    fleetEl.innerHTML = devs.slice(0, 6).map((dv) => {
      const online = dv.state === "ONLINE" || dv.state === "CONNECTED";
      if (dv.ups) {
        const bp = dv.ups;
        const batt = bp.battery_pct != null ? Math.round(bp.battery_pct) : null;
        const loadW = bp.load_watts != null ? Math.round(bp.load_watts) : null;
        const budgetW = bp.budget_watts != null ? Math.round(bp.budget_watts) : null;
        const loadPct = (loadW != null && budgetW) ? Math.min(100, Math.round((loadW / budgetW) * 100)) : 0;
        const voltTxt = bp.voltage_v != null ? `${bp.voltage_v.toFixed(1)}V` : "";
        const remTxt = bp.runtime_min != null ? `~${bp.runtime_min}m rem` : "";
        const modeTxt = bp.on_battery ? "ON BATT" : [voltTxt, remTxt].filter(Boolean).join(" · ") || "AC OK";
        return `<div class="uf-dev-card ${online ? "" : "offline"} ${bp.on_battery ? "offline" : ""}">
          <div>
            <div class="uf-dev-head">
              <span class="uf-dev-name"><i class="uf-dot ${online && !bp.on_battery ? "" : "off"}"></i>${escHtml(dv.name)}</span>
              <span class="uf-fw ${dv.updatable ? "upd" : ""}">${dv.updatable ? "↑ " : ""}v${escHtml(dv.firmware || "?")}</span>
            </div>
            <div class="uf-dev-model">${escHtml(dv.model)} · ${bp.on_battery ? "Battery Power" : (bp.charging ? "AC · Charging" : "AC Online")}</div>
          </div>
          <div class="uf-dev-meters">
            <div class="uf-mini-meter">
              <div><span>BATT</span><span>${batt != null ? batt + "%" : "—"}</span></div>
              <div class="uf-mini-track"><div class="uf-mini-fill batt ${batt != null && batt < 40 ? "warn" : ""}" style="width:${batt != null ? Math.max(3, batt) : 0}%"></div></div>
            </div>
            <div class="uf-mini-meter">
              <div><span>LOAD</span><span>${loadW != null ? (budgetW ? `${loadW}/${budgetW}W` : `${loadW}W`) : "—"}</span></div>
              <div class="uf-mini-track"><div class="uf-mini-fill load ${loadPct >= 80 ? "warn" : ""}" style="width:${Math.max(3, loadPct)}%"></div></div>
            </div>
          </div>
          <div class="uf-dev-foot">
            <span>${escHtml(modeTxt)}</span>
            <span>${dv.uptime_sec ? "up " + fmtUptime(dv.uptime_sec) : dv.state}</span>
          </div>
        </div>`;
      }
      const cpu = dv.cpu_pct != null ? Math.round(dv.cpu_pct) : null;
      const mem = dv.mem_pct != null ? Math.round(dv.mem_pct) : null;
      return `<div class="uf-dev-card ${online ? "" : "offline"}">
        <div>
          <div class="uf-dev-head">
            <span class="uf-dev-name"><i class="uf-dot ${online ? "" : "off"}"></i>${escHtml(dv.name)}</span>
            <span class="uf-fw ${dv.updatable ? "upd" : ""}">${dv.updatable ? "↑ " : ""}v${escHtml(dv.firmware || "?")}</span>
          </div>
          <div class="uf-dev-model">${escHtml(dv.model)}</div>
        </div>
        <div class="uf-dev-meters">
          <div class="uf-mini-meter">
            <div><span>CPU</span><span>${cpu != null ? cpu + "%" : "—"}</span></div>
            <div class="uf-mini-track"><div class="uf-mini-fill ${cpu >= 80 ? "warn" : ""}" style="width:${cpu != null ? Math.max(3, cpu) : 0}%"></div></div>
          </div>
          <div class="uf-mini-meter">
            <div><span>RAM</span><span>${mem != null ? mem + "%" : "—"}</span></div>
            <div class="uf-mini-track"><div class="uf-mini-fill mem ${mem >= 85 ? "warn" : ""}" style="width:${mem != null ? Math.max(3, mem) : 0}%"></div></div>
          </div>
        </div>
        <div class="uf-dev-foot">
          <span>${dv.clients ? dv.clients + " cli" : "0 cli"} · ↓${fmtRateBps(dv.rx_bps)}</span>
          <span>${dv.uptime_sec ? "up " + fmtUptime(dv.uptime_sec) : dv.state}</span>
        </div>
      </div>`;
    }).join("");
  }

  /* ---------- Night Clock Renderer ---------- */
  function renderNightClock() {
    const now = new Date();
    const h24 = now.getHours();
    const h12 = h24 % 12 || 12;
    const ampm = h24 >= 12 ? "PM" : "AM";
    const mm = String(now.getMinutes()).padStart(2, "0");
    const ss = String(now.getSeconds()).padStart(2, "0");
    document.getElementById("night-hhmm").textContent = `${h12}:${mm}`;
    document.getElementById("night-ampm").textContent = ampm;
    document.getElementById("night-sec").textContent = ss;
    document.getElementById("night-date").textContent = now.toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" }).toUpperCase();

    const dayPct = ((now.getHours() * 3600 + now.getMinutes() * 60 + now.getSeconds()) / 86400) * 100;
    document.getElementById("night-day-fill").style.width = `${dayPct.toFixed(1)}%`;

    // Subtle anti-burn-in pixel shift once per minute.
    if (now.getMinutes() !== panelState.lastDriftMin) {
      panelState.lastDriftMin = now.getMinutes();
      const dx = Math.round(Math.sin(now.getMinutes() * 0.35) * 14);
      const dy = Math.round(Math.cos(now.getMinutes() * 0.25) * 9);
      document.getElementById("clock-drift").style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
    }

    const wx = panelState.weather && panelState.weather.weather;
    if (wx && wx.current) {
      const [desc] = WMO[wx.current.code] || [""];
      document.getElementById("night-wx").textContent = `${fmtTempShort(wx.current.temp_c)} ${desc}`.trim();
      const today = (wx.daily || [])[0];
      if (today) {
        document.getElementById("night-sun").textContent = `↑ ${fmtTime12(today.sunrise)}  ↓ ${fmtTime12(today.sunset)}`;
      }
    }
    const moon = (panelState.weather && panelState.weather.moon) || (panelState.space && panelState.space.moon);
    if (moon) {
      document.getElementById("night-moon").textContent = `${moon.name} ${Math.round(moon.illumination_pct)}%`;
    }
    const radar = hub.getRadarState();
    if (radar && radar.stats) {
      document.getElementById("night-flights").textContent = `${radar.stats.airborne} airborne nearby`;
    }
  }

  /* ---------- Polling ---------- */
  async function fetchJson(url) {
    try {
      const resp = await fetch(url, { cache: "no-store" });
      if (!resp.ok) return null;
      return await resp.json();
    } catch (_e) {
      return null;
    }
  }

  async function refreshWeather() {
    const data = await fetchJson("/api/weather");
    if (data) { panelState.weather = data; renderWeather(); renderNightClock(); }
  }

  async function refreshSpace() {
    const data = await fetchJson("/api/space");
    if (data) { panelState.space = data; renderSpace(); }
  }

  async function refreshNetwork() {
    const data = await fetchJson("/api/network");
    if (data) { panelState.network = data; renderNetwork(); }
  }

  hub.onSlideChangeCallbacks.push((slide) => {
    if (slide === "weather") { refreshWeather(); renderRainMap(); }
    else if (slide === "space") { refreshSpace(); renderIssMap(); }
    else if (slide === "network" || slide === "unifi") { refreshNetwork(); }
    else if (slide === "clock") { renderNightClock(); }
  });

  hub.onConfigChangeCallbacks.push(() => {
    renderWeather();
    renderSpace();
    renderNetwork();
    renderNightClock();
  });

  window.addEventListener("resize", () => {
    renderRainMap();
    renderIssMap();
  });

  // Initial load + gentle background intervals
  refreshWeather();
  refreshSpace();
  refreshNetwork();
  renderNightClock();

  setInterval(refreshWeather, 60000);
  setInterval(refreshSpace, 15000);
  setInterval(refreshNetwork, 5000);
  setInterval(renderNightClock, 1000);

  // Animate RainViewer loop only while Weather slide is active.
  panelState.rainTimer = setInterval(() => {
    if (hub.getActiveSlide() === "weather") {
      panelState.rainFrameIdx += 1;
      renderRainMap();
    }
  }, 950);

  /* ---------- Google Nest Camera Alert Popup & WebRTC Lifecycle ---------- */
  const nestState = {
    activeAlertId: null,
    deviceId: null,
    mediaSessionId: "",
    pc: null,
    deadlineMs: 0,
    durationMs: 20000,
    timer: null,
  };

  function nestEls() {
    return {
      overlay: document.getElementById("nest-overlay"),
      badge: document.getElementById("nest-badge"),
      name: document.getElementById("nest-cam-name"),
      time: document.getElementById("nest-time"),
      img: document.getElementById("nest-img"),
      video: document.getElementById("nest-video"),
      liveBtn: document.getElementById("btn-nest-live"),
      hint: document.getElementById("nest-foot-hint"),
      status: document.getElementById("nest-status-overlay"),
      progress: document.getElementById("nest-progress-fill"),
      connLabel: document.getElementById("nest-conn-status"),
      ringLabel: document.getElementById("ring-conn-status"),
    };
  }

  async function stopNestStream() {
    const devId = nestState.deviceId;
    const sessId = nestState.mediaSessionId;
    nestState.mediaSessionId = "";
    if (nestState.pc) {
      try { nestState.pc.close(); } catch (_e) { /* ignore */ }
      nestState.pc = null;
    }
    const v = document.getElementById("nest-video");
    if (v) v.srcObject = null;
    const im = document.getElementById("nest-img");
    if (im) {
      im.removeAttribute("src");
      im.classList.add("hidden");
    }
    if (devId && sessId) {
      try {
        await fetch("/api/nest/webrtc/stop", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ device_id: devId, media_session_id: sessId }),
        });
      } catch (_e) { /* ignore */ }
    }
  }

  async function closeNestOverlay(notifyServer) {
    const alertId = nestState.activeAlertId;
    nestState.activeAlertId = null;
    clearInterval(nestState.timer);
    nestState.timer = null;
    await stopNestStream();
    nestState.deviceId = null;
    const e = nestEls();
    if (e.overlay) e.overlay.classList.add("hidden");
    if (notifyServer && alertId != null) {
      try {
        await fetch("/api/nest/dismiss", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: alertId }),
        });
      } catch (_e) { /* ignore */ }
    }
  }

  async function startNestWebRtc(deviceId) {
    const e = nestEls();
    e.status.classList.remove("hidden");
    e.status.textContent = "Waking battery camera...";
    try {
      const pc = new RTCPeerConnection({ iceServers: [] });
      nestState.pc = pc;
      pc.ontrack = (ev) => {
        if (ev.streams && ev.streams[0]) {
          e.video.srcObject = ev.streams[0];
          e.status.classList.add("hidden");
        }
      };
      // Google SDM requires audio recvonly, video recvonly, and a data channel.
      pc.addTransceiver("audio", { direction: "recvonly" });
      pc.addTransceiver("video", { direction: "recvonly" });
      pc.createDataChannel("dataSendChannel");

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await new Promise((resolve) => {
        if (pc.iceGatheringState === "complete") { resolve(); return; }
        const onState = () => {
          if (pc.iceGatheringState === "complete") {
            pc.removeEventListener("icegatheringstatechange", onState);
            resolve();
          }
        };
        pc.addEventListener("icegatheringstatechange", onState);
        setTimeout(resolve, 2500);
      });

      const resp = await fetch("/api/nest/webrtc/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device_id: deviceId, offer_sdp: pc.localDescription.sdp }),
      });
      const res = await resp.json();
      if (!resp.ok || !res.answer_sdp) {
        throw new Error(res.error || "Stream failed");
      }
      nestState.mediaSessionId = res.media_session_id || "";
      await pc.setRemoteDescription(new RTCSessionDescription({ type: "answer", sdp: res.answer_sdp }));
    } catch (err) {
      e.status.classList.remove("hidden");
      e.status.textContent = `Camera stream unavailable: ${err.message || err}`;
    }
  }

  async function showNestAlert(alert) {
    const e = nestEls();
    if (!e.overlay) return;
    // Always close any prior active WebRTC stream first to avoid battery leaks.
    if (nestState.pc || nestState.mediaSessionId) {
      await stopNestStream();
    }
    nestState.activeAlertId = alert.id;
    nestState.deviceId = alert.device_id;
    nestState.durationMs = (alert.duration_sec || 20) * 1000;
    nestState.deadlineMs = Date.now() + nestState.durationMs;

    e.badge.textContent = alert.label || "CAMERA ALERT";
    e.badge.className = "nest-badge" + (alert.kind === "chime" || alert.kind === "ding" ? " chime" : "");
    const baseName = alert.room && alert.room !== alert.camera_name ? `${alert.camera_name} · ${alert.room}` : alert.camera_name;
    e.name.textContent = alert.battery_pct != null ? `${baseName}  ·  ${alert.battery_pct}%` : baseName;
    const d = new Date((alert.timestamp || Date.now() / 1000) * 1000);
    e.time.textContent = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit", hour12: true });
    e.overlay.classList.remove("hidden");

    const isKioskLocal = window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost";
    if (e.liveBtn) e.liveBtn.classList.add("hidden");
    e.video.classList.remove("hidden");
    if (e.img) e.img.classList.add("hidden");

    if (alert.source === "ring" && !alert.simulated) {
      e.video.classList.add("hidden");
      e.img.classList.remove("hidden");
      e.status.classList.remove("hidden");
      e.status.textContent = "Loading Ring preview...";
      const snapUrl = `/api/ring/snapshot/${encodeURIComponent(alert.device_id)}?t=${Date.now()}`;
      e.img.onload = () => { e.status.classList.add("hidden"); };
      e.img.onerror = () => { if (!alert.live_stream) e.status.textContent = "Ring snapshot unavailable"; };
      e.img.src = snapUrl;

      if (alert.live_stream && isKioskLocal) {
        if (e.hint) {
          e.hint.textContent = alert.kind === "ding"
            ? "Doorbell ring — live video auto-closes to save battery"
            : "Motion alert — live video auto-closes to save battery";
        }
        // Give instant snapshot ~0.6s head start, then upgrade straight to live MJPEG stream.
        const activeId = alert.id;
        setTimeout(() => {
          if (nestState.activeAlertId !== activeId) return;
          const liveUrl = `/api/ring/live/${encodeURIComponent(alert.device_id)}?t=${Date.now()}`;
          e.img.src = liveUrl;
        }, 650);
      } else {
        if (e.hint) e.hint.textContent = "Snapshot preview (saves Ring battery) — tap Live View to stream";
        if (e.liveBtn) {
          e.liveBtn.classList.remove("hidden");
          e.liveBtn.onclick = () => {
            e.liveBtn.classList.add("hidden");
            e.status.classList.remove("hidden");
            e.status.textContent = "Starting Ring live stream...";
            nestState.deadlineMs = Date.now() + 25000;
            nestState.durationMs = 25000;
            e.img.src = `/api/ring/live/${encodeURIComponent(alert.device_id)}?t=${Date.now()}`;
          };
        }
      }
    } else if (alert.webrtc && !alert.simulated && isKioskLocal) {
      if (e.hint) e.hint.textContent = "Auto-closes to save camera battery";
      startNestWebRtc(alert.device_id);
    } else if (alert.webrtc && !alert.simulated) {
      e.status.classList.remove("hidden");
      e.status.textContent = "Live stream active on Pi display (avoids double-waking battery camera)";
    } else {
      e.status.classList.remove("hidden");
      e.status.textContent = alert.simulated ? "Simulated Alert Preview (no battery wake)" : "Event logged — live WebRTC not available";
    }

    clearInterval(nestState.timer);
    nestState.timer = setInterval(() => {
      const rem = Math.max(0, nestState.deadlineMs - Date.now());
      e.progress.style.width = `${Math.min(100, (rem / nestState.durationMs) * 100).toFixed(1)}%`;
      if (rem <= 0) closeNestOverlay(true);
    }, 150);
  }

  async function pollNest() {
    const data = await fetchJson("/api/nest/status");
    if (!data) return;
    const e = nestEls();
    if (e.connLabel) {
      if (!data.configured) {
        e.connLabel.textContent = "Not linked yet";
        e.connLabel.style.color = "#7ea0b4";
      } else if (data.ok) {
        e.connLabel.textContent = `Live (${(data.cameras || []).length} cam)`;
        e.connLabel.style.color = "#34d399";
      } else {
        e.connLabel.textContent = data.error || "Auth error";
        e.connLabel.style.color = "#f87171";
      }
    }
    const alert = data.active_alert;
    if (alert && alert.id !== nestState.activeAlertId) {
      showNestAlert(alert);
    } else if (!alert && nestState.activeAlertId != null) {
      closeNestOverlay(false);
    }
  }

  async function pollRingStatus() {
    const data = await fetchJson("/api/ring/status");
    const e = nestEls();
    if (!data || !e.ringLabel) return;
    if (!data.configured) {
      e.ringLabel.textContent = "Not linked yet";
      e.ringLabel.style.color = "#7ea0b4";
    } else if (data.ok) {
      e.ringLabel.textContent = `Live (${(data.devices || []).length} cam)`;
      e.ringLabel.style.color = "#34d399";
    } else {
      e.ringLabel.textContent = data.error || "Auth error";
      e.ringLabel.style.color = "#f87171";
    }
  }

  const dismissBtn = document.getElementById("btn-nest-dismiss");
  const extendBtn = document.getElementById("btn-nest-extend");
  const testBtn = document.getElementById("btn-nest-test");
  const ringTestBtn = document.getElementById("btn-ring-test");
  if (dismissBtn) dismissBtn.addEventListener("click", () => closeNestOverlay(true));
  if (extendBtn) extendBtn.addEventListener("click", () => { nestState.deadlineMs += 20000; nestState.durationMs = Math.max(nestState.durationMs, nestState.deadlineMs - Date.now()); });
  if (testBtn) testBtn.addEventListener("click", async () => {
    await fetch("/api/nest/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    pollNest();
  });
  if (ringTestBtn) ringTestBtn.addEventListener("click", async () => {
    await fetch("/api/ring/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    pollNest();
  });
  window.addEventListener("beforeunload", () => { stopNestStream(); });

  pollNest();
  pollRingStatus();
  setInterval(pollNest, 2500);
  setInterval(pollRingStatus, 15000);
})();
