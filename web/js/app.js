/**
 * SIA TK Bina Fitrah - Safety AI Web Dashboard Client
 * Menghubungkan website terpisah dengan API safety-ai via REST, MJPEG stream, dan SSE.
 */

// Konfigurasi API Base URL
function getApiBaseUrl() {
  const saved = localStorage.getItem("safety_api_url");
  if (saved) return saved.replace(/\/+$/, "");
  const h = window.location.hostname;
  const isLocal = h === "localhost" || h === "127.0.0.1";
  if (isLocal && window.location.port !== "8000") {
    return `${window.location.protocol}//${h}:8000`;
  }
  return window.location.origin;
}

let API_BASE = getApiBaseUrl();
let eventSource = null;
let soundEnabled = true;
let currentFilter = "all";
let alertsData = [];
let currentUser = null;

const CAMERA_IDS = { kelas: "cam_kelas_a", gerbang: "cam_gerbang" };
const cameraStates = { kelas: null, gerbang: null };
const streamErrors = { kelas: false, gerbang: false };

function cameraSuffix(cameraId) {
  return cameraId === "cam_kelas_a" ? "kelas" : "gerbang";
}

function formatWibTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(d) + " WIB";
}

function scheduleTextOf(cam) {
  if (!cam || !cam.schedule) return "24 jam";
  return String(cam.schedule).replace("Asia/Jakarta", "WIB");
}

function modeLabelOf(mode) {
  const labels = { auto: "Ikuti jadwal", off: "Mati manual", on: "Aktif manual" };
  return labels[mode] || "—";
}

// ==========================================================================
// Autentikasi (cookie HttpOnly, sama untuk REST, MJPEG, dan SSE)
// ==========================================================================
async function apiFetch(url, options = {}) {
  return fetch(url, { credentials: "include", ...options });
}

function redirectToLogin() {
  const next = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.replace(`/login?next=${next}`);
}

function applyUserToNavbar() {
  if (!currentUser) return;
  const nameEl = document.getElementById("user-name");
  const roleEl = document.getElementById("user-role");
  const avatarEl = document.getElementById("user-avatar");
  if (nameEl) nameEl.textContent = currentUser.name || currentUser.email;
  if (roleEl) roleEl.textContent = currentUser.role === "admin" ? "Administrator" : "Guru";
  if (avatarEl) avatarEl.textContent = (currentUser.name || currentUser.email || "U").trim().charAt(0).toUpperCase();
  document.querySelectorAll(".cam-control").forEach((btn) => {
    btn.hidden = !["admin", "guru"].includes(currentUser.role);
  });
}

async function ensureAuthenticated() {
  try {
    const res = await apiFetch(`${API_BASE}/api/auth/me`);
    if (!res.ok) {
      redirectToLogin();
      return false;
    }
    const data = await res.json();
    currentUser = data.user || null;
    applyUserToNavbar();
    return true;
  } catch (e) {
    redirectToLogin();
    return false;
  }
}

async function logoutDashboard() {
  try {
    await apiFetch(`${API_BASE}/api/auth/logout`, { method: "POST" });
  } catch (e) {
    // Tetap arahkan ke halaman login meski server tidak merespons.
  }
  window.location.replace("/login");
}

// ==========================================================================
// Web Audio Synthesizer (Zero file external)
// ==========================================================================
class SoundFX {
  constructor() {
    this.ctx = null;
  }

  _init() {
    if (!this.ctx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (AudioCtx) this.ctx = new AudioCtx();
    }
    if (this.ctx && this.ctx.state === "suspended") {
      this.ctx.resume();
    }
  }

  playWarning() {
    if (!soundEnabled) return;
    try {
      this._init();
      if (!this.ctx) return;
      const now = this.ctx.currentTime;
      const osc = this.ctx.createOscillator();
      const gain = this.ctx.createGain();

      osc.type = "sine";
      osc.frequency.setValueAtTime(659.25, now); // E5
      osc.frequency.setValueAtTime(880.00, now + 0.12); // A5

      gain.gain.setValueAtTime(0.2, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);

      osc.connect(gain);
      gain.connect(this.ctx.destination);

      osc.start(now);
      osc.stop(now + 0.35);
    } catch (e) {
      console.warn("Audio play warning error:", e);
    }
  }

  playDanger() {
    if (!soundEnabled) return;
    try {
      this._init();
      if (!this.ctx) return;
      const now = this.ctx.currentTime;

      // Dua nada peringatan cepat bernada tinggi
      [0, 0.18].forEach((delay) => {
        const osc = this.ctx.createOscillator();
        const gain = this.ctx.createGain();

        osc.type = "sawtooth";
        osc.frequency.setValueAtTime(880, now + delay);
        osc.frequency.exponentialRampToValueAtTime(1174.66, now + delay + 0.14);

        gain.gain.setValueAtTime(0.3, now + delay);
        gain.gain.exponentialRampToValueAtTime(0.001, now + delay + 0.16);

        osc.connect(gain);
        gain.connect(this.ctx.destination);

        osc.start(now + delay);
        osc.stop(now + delay + 0.16);
      });
    } catch (e) {
      console.warn("Audio play danger error:", e);
    }
  }
}

const sfx = new SoundFX();

// ==========================================================================
// Inisialisasi Aliran Video Kamera
// ==========================================================================
function refreshCameraStream(cameraId) {
  const suffix = cameraSuffix(cameraId);
  const img = document.getElementById(`stream-${suffix}`);
  if (!img) return;
  const state = cameraStates[suffix];
  if (state && state.active === false) return;
  streamErrors[suffix] = false;
  delete img.dataset.stopped;
  img.src = `${API_BASE}/api/cameras/${cameraId}/stream?t=${Date.now()}`;
  renderCameraOverlay(suffix);
}

function initCameraStreams() {
  Object.entries(CAMERA_IDS).forEach(([suffix, cameraId]) => {
    const img = document.getElementById(`stream-${suffix}`);
    if (!img) return;

    // Kamera mati: jangan buka stream (403) berulang kali.
    const state = cameraStates[suffix];
    if (state && state.active === false) {
      img.dataset.stopped = "1";
      img.removeAttribute("src");
      renderCameraOverlay(suffix);
      return;
    }
    delete img.dataset.stopped;

    img.onerror = () => {
      streamErrors[suffix] = true;
      renderCameraOverlay(suffix);
    };
    img.onload = () => {
      streamErrors[suffix] = false;
      renderCameraOverlay(suffix);
    };

    const src = `${API_BASE}/api/cameras/${cameraId}/stream?t=${Date.now()}`;
    if (img.getAttribute("src") !== src) img.src = src;
  });
}

function syncStreamWithState(suffix, cam) {
  const img = document.getElementById(`stream-${suffix}`);
  if (!img) return;
  if (cam.active === false) {
    img.dataset.stopped = "1";
    img.removeAttribute("src");
    streamErrors[suffix] = false;
  } else if (img.dataset.stopped === "1" || !img.getAttribute("src")) {
    delete img.dataset.stopped;
    streamErrors[suffix] = false;
    img.src = `${API_BASE}/api/cameras/${CAMERA_IDS[suffix]}/stream?t=${Date.now()}`;
  }
}

// ==========================================================================
// Server-Sent Events (SSE) untuk Alert Real-Time
// ==========================================================================
function initSSE() {
  if (eventSource) {
    eventSource.close();
  }

  const sseUrl = `${API_BASE}/api/alerts/events`;
  console.log(`Menyambungkan SSE ke: ${sseUrl}`);
  // withCredentials diperlukan agar cookie sesi ikut terkirim saat API_BASE berbeda origin.
  eventSource = new EventSource(sseUrl, { withCredentials: true });

  const statusDot = document.getElementById("conn-dot");
  const statusText = document.getElementById("conn-text");

  eventSource.onopen = () => {
    console.log("SSE Terhubung ke server Safety AI!");
    if (statusDot) statusDot.classList.remove("disconnected");
    if (statusText) statusText.textContent = "TERHUBUNG KE AI";
  };

  eventSource.addEventListener("connected", (e) => {
    console.log("Handshake SSE diterima:", e.data);
  });

  eventSource.addEventListener("alert", (e) => {
    try {
      const alert = JSON.parse(e.data);
      console.log("[LIVE ALERT]", alert);
      onNewAlertReceived(alert);
    } catch (err) {
      console.error("Gagal parse alert SSE:", err);
    }
  });

  eventSource.addEventListener("alert_updated", (e) => {
    try {
      const updated = JSON.parse(e.data);
      updateAlertInDom(updated);
    } catch (err) {
      console.error("Gagal parse alert_updated:", err);
    }
  });

  eventSource.onerror = (err) => {
    console.warn("Koneksi SSE terputus, reconnect otomatis...", err);
    if (statusDot) statusDot.classList.add("disconnected");
    if (statusText) statusText.textContent = "MENGHUBUNGKAN ULANG...";
  };
}

// Tangani Alert baru yang masuk
function onNewAlertReceived(alert) {
  // Bunyikan audio sesuai level
  if (alert.level >= 2) {
    sfx.playDanger();
  } else if (alert.level === 1) {
    sfx.playWarning();
  }

  // Efek visual glow pada card kamera
  triggerCameraAlertEffect(alert.camera_id, alert.level);

  // Masukkan ke array data lokal
  alertsData.unshift(alert);
  if (alertsData.length > 200) alertsData.pop();

  renderAlerts();
  updateSummaryMetrics();
}

// Efek border merah berdenyut pada kamera saat ada deteksi kritis
function triggerCameraAlertEffect(cameraId, level) {
  const cardId = cameraId === "cam_kelas_a" ? "card-cam-kelas" : "card-cam-gerbang";
  const card = document.getElementById(cardId);
  if (card && level >= 1) {
    card.classList.add("alert-active");
    setTimeout(() => {
      card.classList.remove("alert-active");
    }, 6000);
  }
}

// ==========================================================================
// Pengambilan Data Awal & Telemetri
// ==========================================================================
async function fetchInitialAlerts() {
  try {
    const res = await apiFetch(`${API_BASE}/api/alerts?limit=50`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    alertsData = data.items || [];
    renderAlerts();
    updateSummaryMetrics();
  } catch (e) {
    console.warn("Gagal memuat alert awal:", e);
  }
}

async function updateTelemetry() {
  try {
    const res = await apiFetch(`${API_BASE}/api/cameras`);
    if (!res.ok) return;
    const cams = await res.json();

    cams.forEach((cam) => {
      if (cam.camera_id === "cam_kelas_a") {
        setText("fps-kelas", `${cam.fps.toFixed(1)} FPS`);
        setText("lat-kelas", `${cam.latency_ms.toFixed(0)} ms`);
        setText("tracks-kelas", `${cam.tracks_count} Orang`);
      } else if (cam.camera_id === "cam_gerbang") {
        setText("fps-gerbang", `${cam.fps.toFixed(1)} FPS`);
        setText("lat-gerbang", `${cam.latency_ms.toFixed(0)} ms`);
        setText("tracks-gerbang", `${cam.tracks_count} Orang`);
      }
      updateCameraControl(cam);
    });

    const liveEl = document.getElementById("status-live-label");
    if (liveEl) {
      const anyActive = cams.some((cam) => cam.active !== false);
      liveEl.classList.toggle("is-idle", !anyActive);
      liveEl.innerHTML = `<span class="rec-dot"></span> ${anyActive ? "LIVE" : "IDLE"}`;
    }
  } catch (e) {
    // Abaikan kegagalan sementara
  }
}

function updateCameraControl(cam) {
  const suffix = cameraSuffix(cam.camera_id);
  const cameraId = cam.camera_id;
  cameraStates[suffix] = cam;

  const mode = cam.mode || (cam.enabled === false ? "off" : "auto");
  const inSchedule = cam.in_schedule !== false;
  const active = cam.active !== false;
  const reason = cam.reason || "";
  const scheduleText = scheduleTextOf(cam);
  const canControl = Boolean(currentUser && ["admin", "guru"].includes(currentUser.role));
  const isAdmin = currentUser?.role === "admin";

  let statusText;
  if (mode === "off") {
    statusText = "MATI · manual";
  } else if (mode === "on") {
    statusText = "AKTIF · manual di luar jadwal";
  } else if (!active && reason === "jadwal") {
    statusText = `MATI · jadwal ${scheduleText}`.trim();
  } else {
    statusText = `AKTIF · ${scheduleText}`;
  }

  setText(`side-status-${suffix}`, statusText);
  setText(`mode-${suffix}`, modeLabelOf(mode));
  setText(`schedule-${suffix}`, scheduleText);
  const sideDot = document.getElementById(`side-dot-${suffix}`);
  if (sideDot) sideDot.className = `status-mark ${active ? "is-on" : "is-off"}`;

  // Di luar jadwal hanya admin yang boleh meng-override; guru melihat status saja.
  const needsOverride = !inSchedule && mode !== "on";
  document.querySelectorAll(`.cam-control[data-cam="${cameraId}"]`).forEach((btn) => {
    btn.hidden = !canControl || (needsOverride && !isAdmin);

    if (mode === "on") {
      btn.dataset.mode = "off";
      btn.textContent = "Matikan Kamera";
    } else if (!active || mode === "off") {
      btn.dataset.mode = needsOverride ? "on" : "auto";
      btn.textContent = needsOverride
        ? (isAdmin ? "Nyalakan (override)" : "Menunggu jadwal")
        : "Nyalakan Kamera";
    } else {
      btn.dataset.mode = "off";
      btn.textContent = "Matikan Kamera";
    }
    btn.dataset.enabled = String(mode !== "off");
  });

  syncStreamWithState(suffix, cam);
  renderCameraOverlay(suffix);
}

function renderCameraOverlay(suffix) {
  const cam = cameraStates[suffix];
  const pane = document.getElementById(`card-cam-${suffix}`);
  if (!pane) return;

  const titleEl = document.getElementById(`offline-title-${suffix}`);
  const detailEl = document.getElementById(`offline-detail-${suffix}`);
  const iconEl = pane.querySelector(".offline-icon use");
  const retryEl = document.getElementById(`offline-retry-${suffix}`);

  const active = cam ? cam.active !== false : true;
  const streamError = Boolean(streamErrors[suffix]);
  const show = !active || streamError;

  pane.classList.toggle("camera-off", show);
  pane.classList.toggle("is-manual", show && cam?.reason === "manual");
  pane.classList.toggle("is-schedule", show && cam?.reason === "jadwal");
  pane.classList.toggle("is-error", show && active);
  if (!show) return;

  let title = "Stream belum tersedia";
  let detail = "Kamera aktif, tetapi frame belum diterima. Periksa sumber video atau coba lagi.";
  let icon = "#i-refresh";

  if (!active) {
    if (cam?.reason === "manual") {
      title = "Kamera dimatikan manual";
      const by = cam.updated_by ? ` oleh ${cam.updated_by}` : "";
      const at = cam.updated_at ? ` (${formatWibTime(cam.updated_at)})` : "";
      detail = `Dimatikan${by}${at}. AI tidak membaca frame dan tidak menghasilkan alert sampai dinyalakan kembali.`;
      icon = "#i-ban";
    } else {
      title = "Di luar jadwal aktif";
      const schedule = scheduleTextOf(cam);
      const start = cam?.schedule_start ? ` pukul ${cam.schedule_start} WIB` : "";
      detail = `Jadwal ${schedule}. Frame tidak diproses otomatis; AI kembali aktif${start}.`;
      icon = "#i-calendar";
    }
  }

  if (titleEl) titleEl.textContent = title;
  if (detailEl) detailEl.textContent = detail;
  if (iconEl) iconEl.setAttribute("href", icon);
  if (retryEl) retryEl.hidden = !(active && streamError);
}

async function toggleCameraControl(cameraId, mode) {
  try {
    const res = await apiFetch(`${API_BASE}/api/cameras/${cameraId}/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      const detail = body.detail;
      const message = typeof detail === "string"
        ? detail
        : detail?.message || `HTTP ${res.status}`;
      throw new Error(message);
    }
    const labels = {
      auto: "Kamera kembali mengikuti jadwal.",
      off: "Kamera dimatikan.",
      on: "Kamera dinyalakan di luar jadwal.",
    };
    showToast(labels[mode] || "Status kamera diperbarui.");
    await updateTelemetry();
    initCameraStreams();
    renderCameraOverlay(cameraSuffix(cameraId));
  } catch (e) {
    showToast(`Gagal mengubah kamera: ${e.message}`);
  }
}

function updateSummaryMetrics() {
  const total = alertsData.length;
  const unresolved = alertsData.filter((a) => a.status === "Unresolved").length;
  const falls = alertsData.filter((a) => a.alert_type.includes("fall")).length;
  const zones = alertsData.filter((a) => a.alert_type.includes("zone")).length;

  setText("metric-total-alerts", total);
  setText("metric-unresolved", unresolved);
  setText("metric-falls", falls);
  setText("metric-zones", zones);
  setText("badge-unresolved-count", unresolved);
}

// ==========================================================================
// Rendering Alert Feed
// ==========================================================================
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function renderAlerts() {
  const container = document.getElementById("alert-feed");
  if (!container) return;

  const filtered = alertsData.filter((item) => {
    if (currentFilter === "all") return true;
    if (currentFilter === "fall") return item.alert_type.includes("fall");
    if (currentFilter === "safezone") return item.alert_type.includes("zone");
    if (currentFilter === "unresolved") return item.status === "Unresolved";
    return true;
  });

  if (filtered.length === 0) {
    container.innerHTML = `
      <div class="alert-empty">
        <svg class="ic" aria-hidden="true"><use href="#i-history" /></svg>
        <p>Belum ada insiden pada filter ini.</p>
        <span>Alert dibuat hanya saat AI mendeteksi jatuh atau pelanggaran zona.</span>
      </div>
    `;
    return;
  }

  container.innerHTML = filtered
    .map((alert) => {
      const isLevel2 = alert.level >= 2;
      const isLevel1 = alert.level === 1;
      const unresolved = (alert.status || "Unresolved") === "Unresolved";
      const cardClass = unresolved ? (isLevel2 ? "level-2" : isLevel1 ? "level-1" : "") : "resolved";
      const iconClass = unresolved ? (isLevel2 ? "danger" : "warning") : "safe";
      const icon = unresolved ? "#i-alert" : "#i-check";
      const titles = {
        fall_confirmed: "Jatuh terkonfirmasi",
        fall_suspected: "Terduga jatuh",
        zone_breach: "Keluar zona aman",
        zone_warning: "Mendekati batas aman",
      };
      const titleReadable = titles[alert.alert_type] || alert.alert_type.replaceAll("_", " ");
      const camName = alert.camera_id === "cam_kelas_a" ? "Kelas A" : "Gerbang";
      const status = alert.status || "Unresolved";
      const statusClass = status.replace(/\s+/g, "-");
      const eventId = escapeHtml(alert.event_id);
      const snapshotHtml = alert.snapshot_path
        ? `<img class="alert-snapshot-thumb" src="${API_BASE}/api/snapshots/${encodeURIComponent(alert.snapshot_path)}"
             alt="Snapshot insiden" onclick="openSnapshotModal('${eventId}')" onerror="this.style.display='none'">`
        : "";

      return `
        <div class="alert-card ${cardClass}" id="card-alert-${eventId}">
          <div class="alert-icon-box ${iconClass}"><svg class="ic" aria-hidden="true"><use href="${icon}" /></svg></div>
          <div class="alert-body">
            <div class="alert-title-row">
              <span class="alert-type-badge">${escapeHtml(titleReadable)}</span>
              <span class="alert-cam-tag">${camName}</span>
              <span class="alert-status-badge ${statusClass}">${escapeHtml(status)}</span>
            </div>
            <div class="alert-meta">
              <span>${formatTime(alert.timestamp)}</span>
              <span>Track ${escapeHtml(alert.track_id ?? "-")}</span>
              <span>Konfidensi ${Math.round((alert.confidence || 0) * 100)}%</span>
              ${formatMetaPills(alert.meta)}
            </div>
            <div class="alert-actions">
              ${snapshotHtml}
              ${unresolved ? `<button class="btn-sm btn-warning" onclick="openVerifyModal('${eventId}')">Periksa</button>` : ""}
            </div>
          </div>
        </div>
      `;
    })
    .join("");
}

function updateAlertInDom(updated) {
  const idx = alertsData.findIndex((a) => a.event_id === updated.event_id);
  if (idx !== -1) {
    alertsData[idx] = updated;
    renderAlerts();
    updateSummaryMetrics();
  }
}

function formatMetaPills(meta) {
  if (!meta) return "";
  const pills = [];
  if (meta.torso_angle) pills.push(`Sudut ${Math.round(meta.torso_angle)}°`);
  if (meta.hip_speed) pills.push(`Kecepatan ${Number(meta.hip_speed).toFixed(1)}x`);
  if (meta.mode) pills.push(`Mode ${escapeHtml(meta.mode)}`);
  if (meta.message) pills.push(escapeHtml(meta.message));
  return pills.map((p) => `<span>${p}</span>`).join("");
}

function formatTime(isoStr) {
  if (!isoStr) return "-";
  try {
    const d = new Date(isoStr);
    return new Intl.DateTimeFormat("id-ID", {
      timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    }).format(d) + " WIB";
  } catch (e) {
    return isoStr;
  }
}

// ==========================================================================
// Verifikasi & Acknowledge Modal
// ==========================================================================
let activeModalAlertId = null;

function openVerifyModal(eventId) {
  const alert = alertsData.find((a) => a.event_id === eventId);
  if (!alert) return;

  activeModalAlertId = eventId;
  setText("modal-alert-title", `Verifikasi: ${alert.alert_type}`);
  setText(
    "modal-alert-desc",
    `Kamera: ${alert.camera_id} | Track: ${alert.track_id} | Waktu: ${formatTime(alert.timestamp)}`
  );

  const imgEl = document.getElementById("modal-snapshot-img");
  if (alert.snapshot_path) {
    imgEl.src = `${API_BASE}/api/snapshots/${alert.snapshot_path}`;
    imgEl.style.display = "block";
  } else {
    imgEl.style.display = "none";
  }

  document.getElementById("verify-operator").value = alert.verified_by || "Guru Piket";
  document.getElementById("verify-note").value = alert.verification_note || "";

  document.getElementById("modal-verify").classList.add("open");
}

function openSnapshotModal(eventId) {
  openVerifyModal(eventId);
}

function closeVerifyModal() {
  document.getElementById("modal-verify").classList.remove("open");
  activeModalAlertId = null;
}

async function submitAlertVerification(newStatus) {
  if (!activeModalAlertId) return;

  const operator = document.getElementById("verify-operator").value.trim();
  const note = document.getElementById("verify-note").value.trim();

  try {
    const res = await apiFetch(`${API_BASE}/api/alerts/${activeModalAlertId}/acknowledge`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        status: newStatus,
        operator: operator || (currentUser && currentUser.name) || "Guru Piket",
        note: note || undefined,
      }),
    });

    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    updateAlertInDom(data.alert);
    closeVerifyModal();
  } catch (err) {
    alert(`Gagal memverifikasi alert: ${err.message}`);
  }
}

// ==========================================================================
// Pengaturan Koneksi API
// ==========================================================================
function openSettingsModal() {
  document.getElementById("setting-api-url").value = API_BASE;
  document.getElementById("modal-settings").classList.add("open");
}

function closeSettingsModal() {
  document.getElementById("modal-settings").classList.remove("open");
}

function saveApiSettings() {
  const input = document.getElementById("setting-api-url").value.trim();
  if (input) {
    API_BASE = input.replace(/\/+$/, "");
    localStorage.setItem("safety_api_url", API_BASE);
    closeSettingsModal();
    initCameraStreams();
    initSSE();
    fetchInitialAlerts();
    alert(`API Base URL diperbarui ke: ${API_BASE}`);
  }
}

// ==========================================================================
// Kontrol Sumber Kamera (file / browser webcam HP / RTSP)
// ==========================================================================
let activeSourceCameraId = null;
let browserCapture = { cameraId: null, stream: null, interval: null, sending: false };

function stopBrowserCapture(targetCameraId = null) {
  if (targetCameraId && browserCapture.cameraId && browserCapture.cameraId !== targetCameraId) return;
  if (browserCapture.interval) {
    clearInterval(browserCapture.interval);
    browserCapture.interval = null;
  }
  if (browserCapture.stream) {
    try { browserCapture.stream.getTracks().forEach((t) => t.stop()); } catch (e) {}
    browserCapture.stream = null;
  }
  browserCapture.cameraId = null;
  browserCapture.sending = false;
  const preview = document.getElementById("source-browser-preview");
  if (preview) {
    try { preview.srcObject = null; } catch (e) { preview.src = ""; }
  }
}

function onSourceTypeChange() {
  const type = (document.getElementById("source-type") || {}).value || "file";
  document.getElementById("source-panel-file").style.display = type === "file" ? "" : "none";
  document.getElementById("source-panel-browser").style.display = type === "browser" ? "" : "none";
  document.getElementById("source-panel-rtsp").style.display = type === "rtsp" ? "" : "none";
  if (type !== "browser") {
    // hentikan preview lokal bila ganti tipe, capture aktif background dikelola terpisah
    const preview = document.getElementById("source-browser-preview");
    if (preview && preview.srcObject && browserCapture.cameraId !== activeSourceCameraId) {
      // preview sementara dari modal lain tidak dipakai; biarkan capture global apa adanya
    }
  }
}

async function loadSourceVideos(selectedPath) {
  const sel = document.getElementById("source-file-select");
  if (!sel) return;
  sel.innerHTML = '<option value="">Memuat...</option>';
  try {
    const res = await apiFetch(`${API_BASE}/api/sources/videos`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const items = data.items || [];
    if (items.length === 0) {
      sel.innerHTML = '<option value="">Tidak ada file video ditemukan (data/raw)</option>';
      return;
    }
    sel.innerHTML = items.map((it) => `<option value="${it.path}">${it.name} — ${it.path}</option>`).join("");
    if (selectedPath) sel.value = selectedPath;
  } catch (e) {
    sel.innerHTML = '<option value="">Gagal memuat daftar video</option>';
  }
}

async function openSourceModal(cameraId) {
  activeSourceCameraId = cameraId;
  const camName = cameraId === "cam_kelas_a" ? "Kamera Kelas A" : "Kamera Gerbang";
  setText("source-modal-title", `Ganti Sumber - ${camName}`);
  setText("source-modal-desc", `Pilih sumber frame untuk ${camName}. Perubahan diterapkan ke server AI.`);
  setText("source-status-msg", "");

  // Reset fields
  const host = document.getElementById("rtsp-host"); if (host) host.value = "";
  const port = document.getElementById("rtsp-port"); if (port) port.value = "554";
  const path = document.getElementById("rtsp-path"); if (path) path.value = "stream1";
  const user = document.getElementById("rtsp-user"); if (user) user.value = "";
  const pass = document.getElementById("rtsp-pass"); if (pass) pass.value = "";
  const trans = document.getElementById("rtsp-transport"); if (trans) trans.value = "tcp";

  let curPath = null;
  let curType = "file";
  try {
    const res = await apiFetch(`${API_BASE}/api/cameras/${cameraId}/source`);
    if (res.ok) {
      const data = await res.json();
      const src = data.source || {};
      curType = src.type || "file";
      if (src.type === "file") curPath = src.path || null;
      if (src.type === "rtsp" && src.url) {
        try {
          const u = new URL(src.url);
          if (host) host.value = u.hostname || "";
          if (port) port.value = u.port || "554";
          if (path) path.value = (u.pathname || "/stream1").replace(/^\//, "");
          if (user) user.value = decodeURIComponent(u.username || "");
          if (pass) pass.value = decodeURIComponent(u.password || "");
        } catch (e) {}
        if (trans) trans.value = src.rtsp_transport || "tcp";
      }
    }
  } catch (e) {}

  const typeSel = document.getElementById("source-type");
  if (typeSel) typeSel.value = (curType === "webcam" ? "file" : curType); // webcam server lama -> tampilkan sebagai pilihan file/browser manual
  await loadSourceVideos(curPath);
  onSourceTypeChange();
  document.getElementById("modal-source").classList.add("open");
}

function closeSourceModal() {
  // jangan hentikan capture browser global di sini; hanya tutup preview modal
  const preview = document.getElementById("source-browser-preview");
  if (preview && browserCapture.cameraId !== activeSourceCameraId) {
    try { preview.srcObject = null; } catch (e) {}
  }
  document.getElementById("modal-source").classList.remove("open");
  activeSourceCameraId = null;
}

function buildRtspUrl() {
  const host = (document.getElementById("rtsp-host").value || "").trim();
  const port = (document.getElementById("rtsp-port").value || "").trim();
  let rpath = (document.getElementById("rtsp-path").value || "").trim();
  const user = (document.getElementById("rtsp-user").value || "").trim();
  const pass = document.getElementById("rtsp-pass").value || "";
  if (!host) throw new Error("IP/Host RTSP harus diisi");
  if (rpath.startsWith("/")) rpath = rpath.slice(1);
  const auth = user ? `${encodeURIComponent(user)}:${encodeURIComponent(pass)}@` : "";
  const portPart = port ? `:${port}` : "";
  const pathPart = rpath ? `/${rpath}` : "";
  return `rtsp://${auth}${host}${portPart}${pathPart}`;
}

// Kirim frame HP ke server secukupnya untuk inferensi (biasanya 3-6 FPS).
// Sebelumnya 100 ms + resolusi penuh: 10 upload/detik yang membebani server
// dan HP, tanpa menambah akurasi karena YOLO memakai imgsz 320.
const BROWSER_CAPTURE_MS = 350;
const BROWSER_CAPTURE_MAX_WIDTH = 640;

async function startBrowserCapture(cameraId, facingMode) {
  stopBrowserCapture(); // satu capture aktif
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    throw new Error("Browser tidak mendukung akses kamera (getUserMedia)");
  }
  const constraints = { video: { facingMode: { ideal: facingMode } }, audio: false };
  const stream = await navigator.mediaDevices.getUserMedia(constraints);
  browserCapture.cameraId = cameraId;
  browserCapture.stream = stream;
  browserCapture.sending = false;

  const preview = document.getElementById("source-browser-preview");
  if (preview) {
    preview.srcObject = stream;
    try { await preview.play(); } catch (e) {}
  }

  const video = document.createElement("video");
  video.autoplay = true; video.playsInline = true; video.muted = true; video.srcObject = stream;
  try { await video.play(); } catch (e) {}
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");

  browserCapture.interval = setInterval(async () => {
    if (browserCapture.sending) return;
    const vw = video.videoWidth, vh = video.videoHeight;
    if (!vw || !vh) return;
    const scale = Math.min(1, BROWSER_CAPTURE_MAX_WIDTH / vw);
    const w = Math.max(1, Math.round(vw * scale));
    const h = Math.max(1, Math.round(vh * scale));
    canvas.width = w; canvas.height = h;
    ctx.drawImage(video, 0, 0, w, h);
    browserCapture.sending = true;
    try {
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.6));
      if (blob) {
        await apiFetch(`${API_BASE}/api/cameras/${cameraId}/source/frame`, {
          method: "POST",
          headers: { "Content-Type": "image/jpeg" },
          body: blob,
        });
      }
    } catch (e) {
      // abaikan error kirim sesaat
    } finally {
      browserCapture.sending = false;
    }
  }, BROWSER_CAPTURE_MS);
}

async function applyCameraSource() {
  const cameraId = activeSourceCameraId;
  if (!cameraId) return;
  const type = document.getElementById("source-type").value;
  const statusEl = document.getElementById("source-status-msg");
  const setStatus = (msg) => { if (statusEl) statusEl.textContent = msg; };
  try {
    if (type === "file") {
      const path = document.getElementById("source-file-select").value;
      if (!path) throw new Error("Pilih file video terlebih dahulu");
      stopBrowserCapture(cameraId);
      setStatus("Menerapkan sumber file...");
      const res = await apiFetch(`${API_BASE}/api/cameras/${cameraId}/source`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ type: "file", path }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      refreshCameraStream(cameraId);
      closeSourceModal();
      showToast("Sumber video file diterapkan");
      return;
    }

    if (type === "browser") {
      const facing = document.getElementById("source-facing").value || "environment";
      setStatus("Mengaktifkan mode kamera browser di server...");
      const res = await apiFetch(`${API_BASE}/api/cameras/${cameraId}/source`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ type: "browser" }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setStatus("Meminta akses kamera perangkat...");
      await startBrowserCapture(cameraId, facing);
      refreshCameraStream(cameraId);
      closeSourceModal();
      showToast("Kamera perangkat aktif. Frame dikirim ke server untuk deteksi AI.");
      return;
    }

    if (type === "rtsp") {
      const url = buildRtspUrl();
      const rtsp_transport = document.getElementById("rtsp-transport").value || "tcp";
      stopBrowserCapture(cameraId);
      setStatus("Menerapkan sumber RTSP...");
      const res = await apiFetch(`${API_BASE}/api/cameras/${cameraId}/source`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ type: "rtsp", url, rtsp_transport }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      refreshCameraStream(cameraId);
      closeSourceModal();
      showToast("Sumber RTSP diterapkan");
      return;
    }
  } catch (err) {
    console.error(err);
    setStatus("");
    alert(`Gagal menerapkan sumber: ${err.message}`);
  }
}

// ==========================================================================
// ROI Zona Aman (Kamera Gerbang) - gambar poligon di website
// ==========================================================================
let activeRoiCameraId = null;
let roiPoints = []; // normalized [x,y]

function updateRoiPointCount() {
  const el = document.getElementById("roi-point-count");
  if (el) el.textContent = `${roiPoints.length} titik`;
}

function getRoiCanvasContext() {
  const canvas = document.getElementById("roi-canvas");
  const img = document.getElementById("roi-base-image");
  return { canvas, img, ctx: canvas ? canvas.getContext("2d") : null };
}

function syncRoiCanvasSize() {
  const { canvas, img } = getRoiCanvasContext();
  if (!canvas || !img) return;
  const w = img.clientWidth;
  const h = img.clientHeight;
  if (w && h) {
    canvas.width = w;
    canvas.height = h;
  }
}

function drawRoiPolygon() {
  const { canvas, ctx } = getRoiCanvasContext();
  if (!canvas || !ctx) return;
  syncRoiCanvasSize();
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  if (roiPoints.length === 0) { updateRoiPointCount(); return; }

  const pts = roiPoints.map((p) => ({ x: p[0] * w, y: p[1] * h }));
  if (pts.length >= 2) {
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
    if (pts.length >= 3) ctx.closePath();
    ctx.fillStyle = "rgba(46, 204, 113, 0.18)";
    ctx.strokeStyle = "rgba(46, 204, 113, 0.95)";
    ctx.lineWidth = 2;
    if (pts.length >= 3) ctx.fill();
    ctx.stroke();
  }
  pts.forEach((pt, i) => {
    ctx.beginPath();
    ctx.arc(pt.x, pt.y, 5, 0, Math.PI * 2);
    ctx.fillStyle = "#00d084";
    ctx.fill();
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.fillStyle = "#ffffff";
    ctx.font = "12px sans-serif";
    ctx.fillText(String(i + 1), pt.x + 7, pt.y - 7);
  });
  updateRoiPointCount();
}

function onRoiCanvasClick(e) {
  const canvas = document.getElementById("roi-canvas");
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  const x = (e.clientX - rect.left) / rect.width;
  const y = (e.clientY - rect.top) / rect.height;
  if (x >= 0 && x <= 1 && y >= 0 && y <= 1) {
    roiPoints.push([Math.round(x * 10000) / 10000, Math.round(y * 10000) / 10000]);
    drawRoiPolygon();
  }
}

async function reloadRoiFromServer() {
  if (!activeRoiCameraId) return;
  try {
    const res = await apiFetch(`${API_BASE}/api/cameras/${activeRoiCameraId}/roi`);
    if (res.ok) {
      const data = await res.json();
      roiPoints = Array.isArray(data.safe_polygon) ? data.safe_polygon.map((p) => [Number(p[0]), Number(p[1])]) : [];
    }
  } catch (e) {}
  drawRoiPolygon();
}

async function openRoiModal(cameraId) {
  activeRoiCameraId = cameraId;
  roiPoints = [];
  const img = document.getElementById("roi-base-image");
  const canvas = document.getElementById("roi-canvas");
  if (canvas) {
    canvas.onclick = onRoiCanvasClick;
  }
  document.getElementById("modal-roi").classList.add("open");
  if (img) {
    img.onload = () => {
      syncRoiCanvasSize();
      drawRoiPolygon();
    };
    img.src = `${API_BASE}/api/cameras/${cameraId}/frame?t=${Date.now()}`;
  }
  await reloadRoiFromServer();
  // redraw after modal layout
  setTimeout(() => { syncRoiCanvasSize(); drawRoiPolygon(); }, 50);
}

function closeRoiModal() {
  document.getElementById("modal-roi").classList.remove("open");
  activeRoiCameraId = null;
  roiPoints = [];
}

function undoRoiPoint() {
  if (roiPoints.length > 0) {
    roiPoints.pop();
    drawRoiPolygon();
  }
}

function clearRoiPoints() {
  roiPoints = [];
  drawRoiPolygon();
}

async function saveRoiPolygon() {
  if (!activeRoiCameraId) return;
  if (roiPoints.length < 3) {
    alert("Poligon ROI minimal membutuhkan 3 titik.");
    return;
  }
  try {
    const res = await apiFetch(`${API_BASE}/api/cameras/${activeRoiCameraId}/roi`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ safe_polygon: roiPoints }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    await res.json();
    showToast("ROI zona aman disimpan dan diterapkan");
    closeRoiModal();
    refreshCameraStream(activeRoiCameraId);
  } catch (err) {
    alert(`Gagal menyimpan ROI: ${err.message}`);
  }
}

// Redraw ROI canvas on resize while modal open
window.addEventListener("resize", () => {
  const modal = document.getElementById("modal-roi");
  if (modal && modal.classList.contains("open")) {
    syncRoiCanvasSize();
    drawRoiPolygon();
  }
});

// ==========================================================================
// Jadwal kamera (dipanggil dari tombol "Jadwal" di panel Kelola Kamera)
// ==========================================================================
let scheduleCameraId = null;

function scheduleCameraLabel(cameraId) {
  return cameraId === CAMERA_IDS.kelas ? "Kelas A" : "Gerbang";
}

function openScheduleModal(cameraId) {
  scheduleCameraId = cameraId;
  const cam = cameraStates[cameraSuffix(cameraId)] || {};
  const match = String(cam.schedule || "").match(/(\d{2}:\d{2})\s*[–-]\s*(\d{2}:\d{2})/);
  const startInput = document.getElementById("schedule-start");
  const endInput = document.getElementById("schedule-end");
  const resetInput = document.getElementById("schedule-reset");
  const always = !cam.schedule || cam.schedule_source === "24 jam";

  if (startInput) startInput.value = cam.schedule_start || match?.[1] || "06:00";
  if (endInput) endInput.value = cam.schedule_end || match?.[2] || "13:00";
  if (resetInput) resetInput.checked = false;

  document.querySelector(`input[name="schedule-mode"][value="${always ? "always" : "range"}"]`).checked = true;
  setText("schedule-title", `Atur Jadwal · ${scheduleCameraLabel(cameraId)}`);
  setText("schedule-camera", `${cameraId} · waktu WIB`);
  setText("schedule-status", "Jadwal disimpan di server dan berlaku untuk semua pengguna.");
  document.getElementById("schedule-status")?.classList.remove("is-error");
  toggleScheduleFields();
  document.getElementById("modal-schedule")?.classList.add("open");
}

function closeScheduleModal() {
  document.getElementById("modal-schedule")?.classList.remove("open");
  scheduleCameraId = null;
}

function toggleScheduleFields() {
  const reset = document.getElementById("schedule-reset")?.checked;
  const mode = document.querySelector('input[name="schedule-mode"]:checked')?.value || "range";
  const showRange = !reset && mode === "range";
  const range = document.getElementById("schedule-range");
  if (range) range.hidden = !showRange;
  ["schedule-start", "schedule-end"].forEach((id) => {
    const input = document.getElementById(id);
    if (input) input.required = showRange;
  });
  setText("schedule-save-btn", reset ? "Pakai Jadwal Bawaan" : "Simpan Jadwal");
}

async function saveSchedule(event) {
  if (event) event.preventDefault();
  if (!scheduleCameraId) return;

  const reset = document.getElementById("schedule-reset")?.checked;
  const mode = document.querySelector('input[name="schedule-mode"]:checked')?.value || "range";
  const start = document.getElementById("schedule-start")?.value || "";
  const end = document.getElementById("schedule-end")?.value || "";
  const statusEl = document.getElementById("schedule-status");

  if (!reset && mode === "range" && (!start || !end || start === end)) {
    if (statusEl) {
      statusEl.textContent = "Jam mulai dan selesai wajib diisi dan tidak boleh sama.";
      statusEl.classList.add("is-error");
    }
    return;
  }

  const payload = reset ? { reset: true } : mode === "always"
    ? { always: true }
    : { start, end };
  const button = document.getElementById("schedule-save-btn");
  if (button) button.disabled = true;

  try {
    const res = await apiFetch(`${API_BASE}/api/cameras/${scheduleCameraId}/schedule`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      const detail = body.detail;
      throw new Error(typeof detail === "string" ? detail : detail?.message || `HTTP ${res.status}`);
    }
    showToast(reset ? "Kamera kembali ke jadwal bawaan." : "Jadwal kamera berhasil disimpan.");
    const savedCameraId = scheduleCameraId;
    closeScheduleModal();
    await updateTelemetry();
    initCameraStreams();
    renderCameraOverlay(cameraSuffix(savedCameraId));
  } catch (e) {
    if (statusEl) {
      statusEl.textContent = `Gagal menyimpan jadwal: ${e.message}`;
      statusEl.classList.add("is-error");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

// ==========================================================================
// Playback rekaman (dipanggil dari panel Kelola Kamera)
// ==========================================================================
let playbackCameraId = null;

function openPlaybackModal(cameraId) {
  playbackCameraId = cameraId;
  const title = cameraId === CAMERA_IDS.kelas
    ? "Playback Kamera Kelas A"
    : "Playback Kamera Gerbang";
  setText("playback-title", title);
  setText("playback-camera", cameraId);

  const select = document.getElementById("playback-file");
  const video = document.getElementById("playback-video");
  if (select) select.innerHTML = '<option value="">Memuat daftar file...</option>';
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  setText("playback-status", "Memuat daftar file rekaman...");
  document.getElementById("modal-playback")?.classList.add("open");
  loadPlaybackFiles();
}

function closePlaybackModal() {
  const video = document.getElementById("playback-video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  document.getElementById("modal-playback")?.classList.remove("open");
  playbackCameraId = null;
}

async function loadPlaybackFiles() {
  const select = document.getElementById("playback-file");
  if (!select) return;
  try {
    const res = await apiFetch(`${API_BASE}/api/sources/videos`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      select.innerHTML = '<option value="">Tidak ada video di server</option>';
      setText("playback-status", "Belum ada file video di folder data/raw.");
      return;
    }
    select.innerHTML = items
      .map((item) => {
        const path = String(item.path || "");
        const name = String(item.name || path);
        return `<option value="${escapeHtml(path)}">${escapeHtml(name)}</option>`;
      })
      .join("");
    setText("playback-status", `${items.length} file tersedia. Video diputar otomatis saat dipilih.`);
    playSelectedVideo();
  } catch (e) {
    select.innerHTML = '<option value="">Gagal memuat daftar</option>';
    setText("playback-status", `Gagal memuat daftar video: ${e.message}`);
  }
}

function playSelectedVideo() {
  const select = document.getElementById("playback-file");
  const video = document.getElementById("playback-video");
  const path = select?.value;
  if (!video || !path) {
    setText("playback-status", "Pilih file rekaman untuk diputar.");
    return;
  }
  const encoded = path.split("/").map(encodeURIComponent).join("/");
  video.src = `${API_BASE}/api/playback/videos/${encoded}`;
  video.load();
  video.play().catch(() => {});
  setText("playback-status", `Memutar ${path.split("/").pop()}...`);
}

// ==========================================================================
// Helper Controls (Fullscreen, Snapshot, Audio)
// ==========================================================================
function toggleFullscreen(elementId) {
  const el = document.getElementById(elementId);
  if (!el) return;
  if (!document.fullscreenElement) {
    el.requestFullscreen().catch((err) => alert(err.message));
  } else {
    document.exitFullscreen();
  }
}

function downloadSnapshot(cameraId) {
  window.open(`${API_BASE}/api/cameras/${cameraId}/frame`, "_blank");
}

function toggleAudio() {
  soundEnabled = !soundEnabled;
  const icon = soundEnabled ? "i-bell" : "i-bell-off";
  const label = soundEnabled ? "Audio: Aktif" : "Audio: Senyap";
  document.getElementById("audio-icon")?.querySelector("use")?.setAttribute("href", `#${icon}`);
  setText("audio-label", label);
  document.getElementById("btn-toggle-audio")?.classList.toggle("is-muted", !soundEnabled);
}

function setText(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

// Jam digital Navbar
function updateClock() {
  const el = document.getElementById("digital-clock");
  if (!el) return;
  const now = new Date();
  el.textContent = now.toLocaleTimeString("id-ID", { hour12: false }) + " WIB";
}

// ==========================================================================
// DOM Ready
// ==========================================================================
document.addEventListener("DOMContentLoaded", async () => {
  // Pastikan sesi admin/guru sebelum membuka data & SSE.
  const authenticated = await ensureAuthenticated();
  if (!authenticated) return;

  // Update Jam
  setInterval(updateClock, 1000);
  updateClock();

  // Inisialisasi Aliran Video & SSE
  initCameraStreams();
  initSSE();
  fetchInitialAlerts();

  // Polling berkala telemetri FPS & Track count
  setInterval(updateTelemetry, 2000);
  updateTelemetry();

  // Filter Buttons
  document.querySelectorAll(".filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".filter-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      currentFilter = btn.getAttribute("data-filter");
      renderAlerts();
    });
  });

  document.querySelectorAll(".cam-control").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.mode || (btn.dataset.enabled === "true" ? "off" : "auto");
      toggleCameraControl(btn.dataset.cam, mode);
    });
  });

  document.querySelectorAll("[data-retry]").forEach((btn) => {
    btn.addEventListener("click", () => refreshCameraStream(btn.dataset.retry));
  });

  document.querySelectorAll("[data-playback]").forEach((btn) => {
    btn.addEventListener("click", () => openPlaybackModal(btn.dataset.playback));
  });
  document.querySelectorAll("[data-source]").forEach((btn) => {
    btn.addEventListener("click", () => openSourceModal(btn.dataset.source));
  });
  document.querySelectorAll("[data-schedule]").forEach((btn) => {
    btn.addEventListener("click", () => openScheduleModal(btn.dataset.schedule));
  });
  document.querySelectorAll("[data-roi]").forEach((btn) => {
    btn.addEventListener("click", () => openRoiModal(btn.dataset.roi));
  });

  // Tombol Audio Mute Toggle
  const btnAudio = document.getElementById("btn-toggle-audio");
  if (btnAudio) btnAudio.addEventListener("click", toggleAudio);

  const btnLogout = document.getElementById("btn-logout");
  if (btnLogout) btnLogout.addEventListener("click", logoutDashboard);
});
