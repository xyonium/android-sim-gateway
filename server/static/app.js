/* android-sim-gateway WebUI — vanilla JS, no build step. */
(() => {
  "use strict";

  // ---------------------------------------------------------------- state
  const state = {
    authed: false,
    status: null,
    slot: 0,
    profiles: { 0: null, 1: null },
    esimLoading: false,
    sms: { messages: [], total: 0, offset: 0, limit: 30, page: 0 },
    smsFilter: { search: "", direction: "", slot: "" },
    channels: [],
    keepalive: [],
    kaNewDraft: null,
    audit: [],
    call: { state: "idle", number: "", slot_index: null, sub_id: null, direction: "unknown", started_at: null, answered_at: null, log_id: null },
    callLogs: [],
    callTimer: null,
    audioConfig: { audio_backend: "disabled", input_device: "", output_device: "" },
    audioDevices: { available: false, inputs: [], outputs: [] },
    webrtc: { pc: null, localStream: null, state: "closed", muted: false },
    uiWs: null,
    uiRetry: 0,
    lastWsMsgAt: 0,
    wsPingTimer: null,
    secrets: {}, // elementId -> real value
    revealed: new Set(),
    pollTimer: null,
    renderedProfiles: null,
    // eSIM switch state machine -------------------------------------------
    esimBusy: false, // a switch/download is in flight → freeze slot buttons
    profileReqId: 0, // guards against out-of-order list_profiles replies
    lastProfiles: { 0: null, 1: null }, // last *successful* list per slot
    smsSyncBusy: false,
    smsReqId: 0, // guards against out-of-order /api/v1/sms replies
    smsBackfillCursor: null, // { before_ts, before_id } persisted to localStorage
    // VoWiFi egress (Phase 3) -----------------------------------------------
    egress: {
      status: null, // last /api/v1/egress/status payload
      config: {},   // gateway config (mode, bypass toggles, DNS …)
      proxies: [],  // PassWall SOCKS5 node pool
      rules: [],    // per-SIM rules: PLMN → proxy
      matches: [],  // current SIMs and the rule they hit
      presets: [],  // carrier quick-fill table from the server
      target: null, // resolved active target (which outbound, and why)
      label: "",    // human readable active egress
      loaded: false,
      busy: false,
    },
    adb: null,
    adbError: null,
    adbLastFetchAt: 0,
    adbReqId: 0,
    adbSteps: null,
    adbWindowBaseAt: 0,
    adbTickTimer: null,
    adbPollTimer: null,
    adbInFlight: false,
    adbUpdateBusy: false,
  };

  // API timeouts (ms). eSIM switch/download are long-running by design.
  const API_TIMEOUT = 35000;
  const API_TIMEOUT_SMS_SYNC = 60000;
  const API_TIMEOUT_SWITCH = 110000;
  const API_TIMEOUT_DOWNLOAD = 320000;
  const API_TIMEOUT_ADB_UPDATE = 620000;
  const ADB_WS_THROTTLE_MS = 10000;
  const ADB_WINDOW_REFRESH_MS = 5000;
  const SMS_BACKFILL_PAGE_LIMIT = 200;
  const SMS_BACKFILL_MAX_PAGES = 40;
  const SMS_BACKFILL_CURSOR_KEY = "asgw.smsBackfillCursor";
  const WS_PING_MS = 25000;
  const WS_SILENCE_MS = 60000;
  const UNKNOWN_SLOT = "未知卡槽";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // ------------------------------------------------------------- helpers
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const maskIccid = (iccid) => {
    if (!iccid) return "--";
    const s = String(iccid);
    return s.length <= 10 ? s : `${s.slice(0, 8)}••••••${s.slice(-4)}`;
  };

  /** "SIM1" / "SIM2" — never guess a slot number. */
  function slotName(idx) {
    if (idx === null || idx === undefined || idx === "" || Number.isNaN(Number(idx))) return UNKNOWN_SLOT;
    return `SIM${Number(idx) + 1}`;
  }

  function fmtTime(ms) {
    if (!ms) return "--";
    const d = new Date(Number(ms));
    if (Number.isNaN(d.getTime())) return "--";
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (d.toDateString() === now.toDateString()) return `今天 ${hhmm}`;
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}`;
  }

  function fmtRelative(ms) {
    if (!ms) return "--";
    const diff = Math.max(0, Date.now() - Number(ms)) / 1000;
    if (diff < 5) return "刚刚";
    if (diff < 60) return `${Math.floor(diff)} 秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return fmtTime(ms);
  }

  // ------------------------------------------------------------- toast
  let toastTimers = new Set();
  function toast(message, kind = "info", ms = 3600) {
    const root = $("#toast-root");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    el.style.setProperty("--toast-fade-at", `${Math.max(0, ms - 300) / 1000}s`);
    root.appendChild(el);
    const timer = setTimeout(() => { el.remove(); toastTimers.delete(timer); }, ms);
    toastTimers.add(timer);
    return el;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("已复制到剪贴板", "ok", 1800);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); toast("已复制到剪贴板", "ok", 1800); }
      catch { toast("复制失败，请手动复制", "error"); }
      ta.remove();
    }
  }

  function setBusy(btn, busy, label) {
    if (!btn) return;
    if (busy) {
      if (!btn.dataset.orig) btn.dataset.orig = btn.innerHTML;
      btn.disabled = true;
      btn.innerHTML = `<span class="spinner"></span><span>${esc(label || "处理中…")}</span>`;
      btn.setAttribute("aria-busy", "true");
    } else {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      if (btn.dataset.orig) { btn.innerHTML = btn.dataset.orig; delete btn.dataset.orig; }
    }
  }

  // ------------------------------------------------------------- api
  class ApiError extends Error {
    constructor(message, status, payload) { super(message); this.status = status; this.payload = payload; }
  }

  /** Timeout for a path: eSIM mutations legitimately take minutes. */
  function timeoutFor(path) {
    if (path.startsWith("/api/v1/esim/enable")) return API_TIMEOUT_SWITCH;
    if (path.startsWith("/api/v1/esim/download")) return API_TIMEOUT_DOWNLOAD;
    if (path.startsWith("/api/v1/keepalive/") && path.endsWith("/run")) return API_TIMEOUT_SWITCH * 2;
    if (path.startsWith("/api/v1/sms/send")) return API_TIMEOUT_SWITCH;
    if (path.startsWith("/api/v1/sms/sync")) return API_TIMEOUT_SMS_SYNC;
    if (path.startsWith("/api/v1/agent/update")) return API_TIMEOUT_ADB_UPDATE;
    return API_TIMEOUT;
  }

  async function api(path, { method = "GET", body, raw = false, timeout } = {}) {
    const opts = { method, headers: {}, credentials: "same-origin" };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const limit = timeout || timeoutFor(path);
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    let timer = null;
    if (controller) {
      opts.signal = controller.signal;
      timer = setTimeout(() => controller.abort(), limit);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new ApiError(
          `请求超时（${Math.round(limit / 1000)} 秒未响应）：手机可能已锁屏休眠或网络中断，请唤醒手机后重试`,
          0,
          { code: "CLIENT_TIMEOUT" }
        );
      }
      throw new ApiError("网络错误：无法连接服务器，请检查网络或服务是否在运行", 0, { code: "NETWORK_ERROR" });
    } finally {
      if (timer) clearTimeout(timer);
    }
    if (res.status === 401 && !raw) {
      showLogin();
      throw new ApiError("登录已过期，请重新登录", 401, null);
    }
    let data = null;
    const text = await res.text();
    if (text) { try { data = JSON.parse(text); } catch { data = { error: text }; } }
    if (!res.ok) {
      let msg = (data && (data.error || data.detail)) || `HTTP ${res.status}`;
      if (typeof msg !== "string") msg = JSON.stringify(msg);
      if (data && data.error) msg = data.error;
      throw new ApiError(msg, res.status, data);
    }
    return data;
  }

  // ------------------------------------------------------------- theme
  const THEME_COLORS = { dark: "#0b0f14", light: "#f4f6fa" };

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    // Keep the mobile browser chrome in sync (the inline <head> script does the
    // first run; this covers runtime toggles).
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", THEME_COLORS[theme] || THEME_COLORS.dark);
  }

  function initTheme() {
    let saved = null;
    try { saved = localStorage.getItem("asgw-theme"); } catch { /* private mode */ }
    const prefersLight = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches;
    applyTheme(saved || document.documentElement.getAttribute("data-theme") || (prefersLight ? "light" : "dark"));
  }
  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    applyTheme(cur);
    try { localStorage.setItem("asgw-theme", cur); } catch { /* private mode */ }
  }

  // ------------------------------------------------------------- auth
  function showLogin() {
    state.authed = false;
    disconnectUiWs();
    disconnectWebRtc({ quiet: true });
    clearInterval(state.pollTimer);
    clearInterval(state.callTimer);
    state.kaNewDraft = null;
    state.profiles = { 0: null, 1: null };
    state.lastProfiles = { 0: null, 1: null };
    state.adb = null;
    state.adbError = null;
    state.adbSteps = null;
    state.adbLastFetchAt = 0;
    state.adbWindowBaseAt = 0;
    stopAdbWindowTimers();
    $("#call-incoming-banner") && $("#call-incoming-banner").classList.add("hidden");
    $("#call-ring-dot") && $("#call-ring-dot").classList.add("hidden");
    $("#app-view").classList.add("hidden");
    $("#login-view").classList.remove("hidden");
    setTimeout(() => $("#login-password") && $("#login-password").focus(), 50);
  }

  function showApp() {
    state.authed = true;
    $("#login-view").classList.add("hidden");
    $("#app-view").classList.remove("hidden");
  }

  async function boot() {
    initTheme();
    try {
      const session = await api("/api/v1/auth/session", { raw: true });
      if (session && session.authenticated) {
        showApp();
        connectUiWs();
        await Promise.allSettled([loadStatus(), loadAdbStatus({ quiet: true }), loadChannels(), loadKeepalive(), loadSms(0), loadCallsStatus(), loadEgress({ quiet: true })]);
        startPolling();
        return;
      }
    } catch { /* fall through to login */ }
    showLogin();
  }

  $("#login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("#login-submit");
    const err = $("#login-error");
    err.textContent = "";
    setBusy(btn, true, "登录中…");
    try {
      await api("/api/v1/auth/login", { method: "POST", body: { password: $("#login-password").value }, raw: true });
      $("#login-password").value = "";
      showApp();
      connectUiWs();
      await Promise.allSettled([loadStatus(), loadAdbStatus({ quiet: true }), loadChannels(), loadKeepalive(), loadSms(0), loadCallsStatus(), loadEgress({ quiet: true })]);
      startPolling();
    } catch (e) {
      err.textContent = e.status === 401 ? "密码错误" : e.message;
    } finally {
      setBusy(btn, false);
    }
  });

  $("#logout-btn").addEventListener("click", async () => {
    try { await api("/api/v1/auth/logout", { method: "POST", raw: true }); } catch { /* ignore */ }
    showLogin();
  });

  $("#theme-toggle").addEventListener("click", toggleTheme);

  // ------------------------------------------------------------- tabs
  function switchTab(name) {
    $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
    $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
    if (name === "overview") { loadStatus(true); loadAdbStatus({ quiet: true }); }
    syncAdbWindowTimers();
    if (name === "esim" && !state.profiles[state.slot] && !state.esimLoading) loadProfiles(state.slot);
    if (name === "audit") loadAudit();
    if (name === "automation") { loadChannels(); loadKeepalive(); }
    if (name === "sms") loadSms(state.sms.page * state.sms.limit);
    if (name === "calls") { loadCallsStatus(); loadCallDevices(); }
    if (name === "egress") loadEgress();
    history.replaceState(null, "", `#${name}`);
  }
  $$(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));

  // ------------------------------------------------------------- live ws
  function connectUiWs() {
    disconnectUiWs();
    const proto = location.protocol === "https:" ? "wss" : "ws";
    let ws;
    try { ws = new WebSocket(`${proto}://${location.host}/ws/ui`); } catch { return scheduleWsRetry(); }
    state.uiWs = ws;
    state.lastWsMsgAt = Date.now();
    let gotMessage = false;
    ws.onopen = () => {
      state.uiRetry = 0;
      state.lastWsMsgAt = Date.now();
      startWsPing(ws);
      // A fresh socket may have missed events while we were offline: pull a
      // full status + drop cached profile lists so they get re-read.
      loadStatus(true);
      state.profiles[0] = null;
      state.profiles[1] = null;
      if ($("#tab-esim").classList.contains("active")) loadProfiles(state.slot);
    };
    ws.onmessage = (ev) => {
      gotMessage = true;
      state.lastWsMsgAt = Date.now();
      try { handleLiveEvent(JSON.parse(ev.data)); } catch { /* ignore */ }
    };
    ws.onclose = async (ev) => {
      stopWsPing();
      if (state.uiWs === ws) state.uiWs = null;
      // 4401 = server says "not authenticated" (explicitly accepted, then closed)
      if (ev.code === 4401) { showLogin(); return; }
      if (!gotMessage && (ev.code === 1006 || ev.code === 1008)) {
        // closed before any frame: most likely an unauthenticated handshake
        // (older servers close without accepting → 1006). Confirm via HTTP.
        try {
          const session = await api("/api/v1/auth/session", { raw: true });
          if (!session || !session.authenticated) { showLogin(); return; }
        } catch { /* network hiccup — retry below */ }
      }
      if (state.authed) scheduleWsRetry();
    };
    ws.onerror = () => { try { ws.close(); } catch { /* ignore */ } };
  }

  function startWsPing(ws) {
    stopWsPing();
    state.wsPingTimer = setInterval(() => {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      if (Date.now() - state.lastWsMsgAt > WS_SILENCE_MS) {
        // half-open socket (laptop sleep / NAT timeout): force a reconnect
        try { ws.close(); } catch { /* ignore */ }
        return;
      }
      try { ws.send(JSON.stringify({ type: "ping" })); } catch { /* ignore */ }
    }, WS_PING_MS);
  }

  function stopWsPing() {
    if (state.wsPingTimer) { clearInterval(state.wsPingTimer); state.wsPingTimer = null; }
  }

  function disconnectUiWs() {
    stopWsPing();
    if (state.uiWs) {
      const ws = state.uiWs;
      state.uiWs = null;
      ws.onclose = null;
      ws.onmessage = null;
      ws.onopen = null;
      try { ws.close(); } catch { /* ignore */ }
    }
  }
  function scheduleWsRetry() {
    state.uiRetry = Math.min(10, state.uiRetry + 1);
    setTimeout(() => { if (state.authed) connectUiWs(); }, state.uiRetry * 1500);
  }

  function handleLiveEvent(evt) {
    if (!evt || !evt.type) return;
    switch (evt.type) {
      case "status":
      case "agent":
        if (evt.type === "status" && evt.payload) {
          applyStatus({
            ...(state.status || {}),
            agent_online: evt.payload.agent_online,
            agent: evt.payload,
            battery_pct: evt.payload.battery_pct,
            charging: evt.payload.charging,
            slots: evt.payload.slots || [],
            signing_sha1: evt.payload.signing_sha1,
            device: evt.payload.device || {},
            adb_wifi: evt.payload.adb_wifi !== undefined ? evt.payload.adb_wifi : (state.status && state.status.adb_wifi),
          });
          if (evt.payload.adb_wifi) maybeRefreshAdbFromWs(evt.payload.adb_wifi);
        } else {
          loadStatus();
          if (evt.type === "agent") maybeRefreshAdbFromWs(null, true);
        }
        break;
      case "sms_received":
        toast(`📩 新短信来自 ${evt.payload.address}`, "ok", 5000);
        bumpUnread();
        if ($("#tab-sms").classList.contains("active")) {
          // newest message lives on page 1: reload there, keeping the scroll
          // position so reading is not interrupted by live traffic
          if (state.sms.page === 0 && !state.smsFilter.search) loadSms(0, { preserveScroll: true });
        }
        break;
      case "sms_sent":
        if ($("#tab-sms").classList.contains("active")) loadSms(state.sms.page * state.sms.limit);
        break;
      case "sms_synced":
        if ($("#tab-sms").classList.contains("active") && !state.smsSyncBusy) {
          loadSms(state.sms.page * state.sms.limit);
        }
        break;
      case "audit":
        if ($("#tab-audit").classList.contains("active")) loadAudit();
        break;
      case "keepalive":
        if ($("#tab-automation").classList.contains("active")) loadKeepalive();
        break;
      case "egress": {
        const payload = evt.payload || {};
        if (payload.event === "auto_switch") {
          toast(`🔀 检测到 SIM 切换（${payload.plmn || ""}），整机出口已自动切换到：${payload.label || payload.outbound || ""}`, "ok", 6000);
        } else if (payload.event === "auto_switch_failed") {
          toast(`⚠️ 出口配置自动切换失败：${payload.error || "未知错误"}`, "error", 6000);
        }
        if ($("#tab-egress").classList.contains("active")) loadEgress({ quiet: true });
        break;
      }
      case "call_state": {
        const prev = state.call ? state.call.state : "idle";
        applyCallState(evt.payload);
        if (evt.payload && evt.payload.state === "ringing" && prev !== "ringing") {
          toast(`📞 来电：${evt.payload.number || "未知号码"}`, "ok", 6000);
        }
        if (evt.payload && evt.payload.state === "idle" && $("#tab-calls").classList.contains("active")) {
          loadCallLogs();
        }
        break;
      }
      default:
        break;
    }
  }

  function bumpUnread() {
    // optimistic increment; the next /api/v1/status poll re-syncs the exact count
    state.sms.unread = (state.sms.unread || 0) + 1;
    setUnread(state.sms.unread);
  }

  function setUnread(count) {
    const dot = $("#sms-unread-dot");
    if (!dot) return;
    const n = Number(count) || 0;
    dot.classList.toggle("hidden", n <= 0);
  }

  function startPolling() {
    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(() => {
      if (document.hidden || !state.authed) return;
      if (!state.uiWs || state.uiWs.readyState !== WebSocket.OPEN) loadStatus(true);
    }, 30000);
  }

  // A sleeping laptop / phone keeps a stale socket: reconnect on wake instead
  // of waiting for the next ping round-trip to fail.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !state.authed) {
      syncAdbWindowTimers();
      return;
    }
    if (Date.now() - (state.lastWsMsgAt || 0) > WS_SILENCE_MS) {
      connectUiWs();
    }
    if (isAdbCardVisible() && getAdbRemainingSecs() > 0) {
      syncAdbWindowTimers();
      loadAdbStatus({ quiet: true });
    }
  });

  // ------------------------------------------------------------- overview
  async function loadStatus(quiet = false) {
    try {
      const data = await api("/api/v1/status");
      applyStatus(data);
    } catch (e) {
      if (!quiet) toast(e.message, "error");
    }
  }

  function applyStatus(data) {
    state.status = data;
    const agentSnap = data.agent || {};
    const online = !!data.agent_online;
    // Connected but silent > 45 s: amber "心跳超时" instead of a lying green dot
    const stale = !!data.agent_stale || !!agentSnap.agent_stale;
    const badge = $("#conn-badge");
    badge.className = `badge ${!online ? "badge-offline" : stale ? "badge-warn" : "badge-online"}`;
    const badgeText = !online ? "Agent 离线" : stale ? "心跳超时" : "Agent 在线";
    badge.querySelector("span").textContent = badgeText;
    badge.title = stale
      ? `已 ${Math.round((data.last_seen_age_ms || agentSnap.last_seen_age_ms || 0) / 1000)} 秒未收到手机心跳：手机可能已锁屏休眠，请在系统设置中把本 App 的电池策略设为「无限制」`
      : online ? "Agent 已连接" : "手机 Agent 未连接";
    if (stale) {
      $("#topbar-sub").textContent = "手机可能休眠中 · 心跳超时";
    }

    const device = data.device || {};
    const agent = data.agent || {};
    $("#ov-agent-state").innerHTML = !online
      ? `<span class="chip danger">○ 离线</span>`
      : stale
        ? `<span class="chip danger" title="手机可能已锁屏休眠">⚠ 心跳超时</span> <span class="muted">${esc(agent.client_host || "")}</span>`
        : `<span class="chip ok">● 已连接</span> <span class="muted">${esc(agent.client_host || "")}</span>`;
    $("#ov-market-name").textContent = device.market_name || device.model || "Redmi 设备";
    $("#ov-device-meta").textContent = [device.model, device.android_version && `Android ${device.android_version}`, device.device_id].filter(Boolean).join(" · ") || "等待 Agent 连接…";
    $("#ov-android").textContent = device.android_version || "--";
    $("#ov-sdk").textContent = device.sdk_int != null ? `API ${device.sdk_int}` : "--";
    $("#ov-app-version").textContent = device.app_version || "--";
    $("#ov-device-id").textContent = device.device_id || "--";

    const b = data.battery_pct;
    $("#ov-battery").textContent = b != null ? `${b}%` : "--";
    const fill = $("#ov-battery-fill");
    fill.style.width = `${Math.max(0, Math.min(100, b || 0))}%`;
    fill.style.background = b == null ? "var(--muted)" : b > 40 ? "var(--ok)" : b > 20 ? "var(--warn)" : "var(--danger)";
    $("#ov-charging").textContent = data.charging == null ? "--" : data.charging ? "⚡ 充电中" : "未充电";
    const seen = agent.last_seen || agent.status_at || agent.hello_at;
    $("#ov-last-seen").textContent = seen ? fmtRelative(seen) : "--";
    $("#ov-last-seen").title = seen ? fmtTime(seen) : "";
    $("#ov-ui-clients").textContent = (data.server && data.server.ui_clients) ?? "--";
    $("#ov-sms-count").textContent = (data.counts && data.counts.sms_total) ?? "--";
    if (data.counts) {
      state.sms.unread = Number(data.counts.sms_unread) || 0;
      setUnread(state.sms.unread);
    }
    if (data.server && data.server.version) $("#foot-version").textContent = `v${data.server.version}`;

    // secrets with eye toggle
    state.secrets["ov-token"] = (data.agent_endpoints && data.agent_endpoints.token) || "";
    state.secrets["ov-ws-url"] = (data.agent_endpoints && data.agent_endpoints.ws_url) || "";
    setSecretField("ov-ws-url");
    setSecretField("ov-token");
    $("#ov-sha1").textContent = data.signing_sha1 || "--";

    renderSlots(data.slots || []);
    if (data.call) applyCallState(data.call);
    if (!online) $("#topbar-sub").textContent = "等待手机连接";
    else if (!stale) $("#topbar-sub").textContent = `${device.market_name || "设备"} · ${(data.slots || []).length} 个卡槽`;
    if (!state.adb) renderAdbCard();
  }

  function setSecretField(id, maskFn) {
    const el = document.getElementById(id);
    const real = state.secrets[id] || "";
    if (!real) { el.textContent = "--"; el.classList.remove("masked"); return; }
    if (state.revealed.has(id)) { el.textContent = real; el.classList.remove("masked"); }
    else { el.textContent = maskFn ? maskFn(real) : maskSecretForDisplay(real); el.classList.add("masked"); }
  }

  function maskSecretForDisplay(secret) {
    if (secret.length <= 8) return "•".repeat(secret.length);
    if (secret.includes("token=")) return secret.replace(/token=([^&]+)/, (m, t) => `token=${t.slice(0, 4)}••••`);
    return secret.slice(0, 4) + "•".repeat(Math.max(4, secret.length - 4));
  }

  function networkChip(slot) {
    const net = (slot.network_type || "").toUpperCase();
    if (slot.is_vowifi || net === "IWLAN") {
      return `<span class="chip vowifi">📶 VoWiFi (IWLAN)</span>`;
    }
    if (net === "NR" || net.startsWith("5G")) return `<span class="chip nr">5G</span>`;
    if (net) return `<span class="chip lte">${esc(net)}</span>`;
    return `<span class="chip off">无网络</span>`;
  }

  function renderSlots(slots) {
    const root = $("#ov-slots");
    if (!slots.length) {
      root.innerHTML = `<div class="card sim-card"><div class="empty">暂无卡槽信息 —— 等待 Agent 上报 hello/status</div></div>`;
      return;
    }
    root.innerHTML = slots.map((slot) => {
      const idx = slot.slot_index;
      const label = idx == null ? UNKNOWN_SLOT : `SIM${Number(idx) + 1}`;
      const omapi = slot.has_omapi
        ? `<span class="chip ok">OMAPI 可用</span>`
        : `<span class="chip off">OMAPI 不可用</span>`;
      const mode = slot.has_omapi && slot.is_vowifi === false ? "" : "";
      // Phase 3: the raw PLMN is what the ePDG FQDN is derived from, so show it
      // exactly as the modem reports it (MNC "00" must stay "00", not "0").
      const plmn = slot.mcc && slot.mnc ? `${slot.mcc}-${slot.mnc}` : "";
      const plmnChip = plmn
        ? `<span class="chip" title="ePDG：${esc(slot.epdg_domain || "")}">MCC-MNC ${esc(plmn)}</span>`
        : `<span class="chip off" title="Agent 未上报 MCC/MNC">MCC-MNC 未知</span>`;
      return `
        <div class="card sim-card">
          <div class="sim-head" data-slot-label="${esc(label)}" title="${esc(label)}">
            <h3><span class="sim-icon">${idx == null ? "?" : `S${Number(idx) + 1}`}</span> ${esc(slot.carrier || "未插入")}</h3>
            <span class="chip ${slot.sim_state === "LOADED" ? "ok" : "off"}">${esc(slot.sim_state || "UNKNOWN")}</span>
          </div>
          <div class="chip-row">
            ${networkChip(slot)}
            ${plmnChip}
            ${omapi}
            ${mode}
            ${slot.iso ? `<span class="chip">${esc(String(slot.iso).toUpperCase())}</span>` : ""}
          </div>
          <div class="kv" style="margin-top:12px">
            <span>运营商</span><span>${esc(slot.carrier || "--")}</span>
            <span>MCC-MNC</span><span>${esc(plmn || "--")}</span>
            <span>ePDG 域名</span><span class="eg-domain">${esc(slot.epdg_domain || "--")}</span>
            <span>制式 / 接入</span><span>${esc(slot.network_type || "--")}${slot.is_vowifi ? " · VoWiFi" : ""}</span>
            <span>Sub ID</span><span>${esc(slot.sub_id ?? "--")}</span>
          </div>
        </div>`;
    }).join("");
  }

  $("#ov-refresh-status").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    setBusy(btn, true, "读取中…");
    try {
      await api("/api/v1/status/refresh", { method: "POST" });
      await Promise.allSettled([loadStatus(), loadAdbStatus({ quiet: true })]);
      toast("状态已刷新", "ok");
    } catch (e) { toast(e.message, "error"); }
    finally { setBusy(btn, false); }
  });

  // ------------------------------------------------------------- wireless ADB + remote APK update
  function formatBytes(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return "--";
    const n = Number(bytes);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fmtAdbCountdown(secs) {
    const s = Math.max(0, Math.floor(Number(secs) || 0));
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return `${mins}:${String(rem).padStart(2, "0")}`;
  }

  function getAdbRemainingSecs() {
    const adb = state.adb;
    if (!adb || adb.supported === false) return 0;
    const base = Math.max(0, Math.floor(Number(adb.window_remaining_secs) || 0));
    if (base <= 0 || !state.adbWindowBaseAt) return 0;
    const elapsed = Math.floor((Date.now() - state.adbWindowBaseAt) / 1000);
    return Math.max(0, base - elapsed);
  }

  function isAdbCardVisible() {
    const tab = $("#tab-overview");
    return !!(state.authed && !document.hidden && tab && tab.classList.contains("active"));
  }

  function stopAdbWindowTimers() {
    if (state.adbTickTimer) { clearInterval(state.adbTickTimer); state.adbTickTimer = null; }
    if (state.adbPollTimer) { clearInterval(state.adbPollTimer); state.adbPollTimer = null; }
  }

  function updateAdbWindowCountdownDom() {
    const el = $("#ov-adb-window-state");
    if (!el || !state.adb || state.adb.supported === false) return;
    const rem = getAdbRemainingSecs();
    if (rem > 0) {
      el.className = "chip ok";
      el.textContent = `按需窗口：剩余 ${fmtAdbCountdown(rem)}`;
    } else if (state.adb.enabled) {
      el.className = "chip ok";
      el.textContent = "已开启（手动常开）";
    } else {
      el.className = "chip off";
      el.textContent = "无线调试关闭（按需模式）";
    }
  }

  function syncAdbWindowTimers() {
    const rem = getAdbRemainingSecs();
    if (!isAdbCardVisible() || rem <= 0) {
      stopAdbWindowTimers();
      return;
    }
    if (!state.adbTickTimer) {
      state.adbTickTimer = setInterval(() => {
        if (!isAdbCardVisible()) {
          stopAdbWindowTimers();
          return;
        }
        const cur = getAdbRemainingSecs();
        if (cur <= 0) {
          stopAdbWindowTimers();
          if (state.adb) state.adb.window_remaining_secs = 0;
          updateAdbWindowCountdownDom();
          loadAdbStatus({ quiet: true });
          return;
        }
        updateAdbWindowCountdownDom();
      }, 1000);
    }
    if (!state.adbPollTimer) {
      state.adbPollTimer = setInterval(() => {
        if (!isAdbCardVisible() || getAdbRemainingSecs() <= 0) {
          stopAdbWindowTimers();
          return;
        }
        loadAdbStatus({ quiet: true });
      }, ADB_WINDOW_REFRESH_MS);
    }
  }

  function maybeRefreshAdbFromWs(adbWifi, force = false) {
    if (!state.authed) return;
    const now = Date.now();
    if (adbWifi && state.adb && state.adb.supported) {
      const ip = adbWifi.ip || null;
      const port = adbWifi.port != null ? adbWifi.port : null;
      state.adb = {
        ...state.adb,
        ...adbWifi,
        window_remaining_secs: adbWifi.window_remaining_secs !== undefined
          ? adbWifi.window_remaining_secs
          : (adbWifi.enabled ? state.adb.window_remaining_secs : 0),
        commands: {
          ...(state.adb.commands || {}),
          connect: ip && port != null ? `adb connect ${ip}:${port}` : null,
          grant: adbWifi.grant_command || (state.adb.commands && state.adb.commands.grant) || "",
        },
      };
      state.adbWindowBaseAt = Date.now();
      renderAdbCard();
    }
    if (now - (state.adbLastFetchAt || 0) >= ADB_WS_THROTTLE_MS) {
      loadAdbStatus({ quiet: true });
    } else if (force && !state.adb) {
      loadAdbStatus({ quiet: true });
    }
  }

  async function loadAdbStatus({ quiet = false, btn = null } = {}) {
    // One in-flight query at a time: the 5s window poll must not stack
    // freshSnapshot() calls on the phone while discovery is still running.
    if (quiet && (state.adbInFlight || state.adbUpdateBusy)) return;
    const reqId = ++state.adbReqId;
    state.adbInFlight = true;
    state.adbLastFetchAt = Date.now();
    if (btn) setBusy(btn, true, "刷新中…");
    try {
      const data = await api("/api/v1/agent/adb");
      if (reqId !== state.adbReqId) return;
      state.adb = data;
      state.adbError = null;
      state.adbWindowBaseAt = Date.now();
      renderAdbCard();
    } catch (e) {
      if (reqId !== state.adbReqId) return;
      state.adb = null;
      state.adbError = e.message || "无法读取手机无线调试状态";
      state.adbWindowBaseAt = 0;
      renderAdbCard();
      if (!quiet) toast(e.message, "error");
    } finally {
      state.adbInFlight = false;
      if (btn) setBusy(btn, false);
    }
  }

  function renderAdbSteps() {
    const root = $("#ov-adb-steps");
    if (!root) return;
    const info = state.adbSteps;
    if (!info || !Array.isArray(info.steps) || !info.steps.length) {
      root.classList.add("hidden");
      root.innerHTML = "";
      return;
    }
    root.classList.remove("hidden");
    const summary = `<div class="adb-step-head">
      <strong>执行结果：${info.ok ? '<span class="chip ok">安装成功</span>' : '<span class="chip danger">执行失败</span>'}</strong>
      ${info.duration_ms != null ? `<span class="muted">耗时 ${(Number(info.duration_ms) / 1000).toFixed(1)}s</span>` : ""}
    </div>`;
    const rows = info.steps.map((s) => {
      const out = [s.stdout, s.stderr].filter(Boolean).join("\n");
      const tail = out.length > 600 ? `…\n${out.slice(-600)}` : out;
      const rcOk = Number(s.exit_code) === 0;
      return `
        <div class="adb-step">
          <div class="adb-step-head">
            <code class="code">${esc(s.cmd || "")}</code>
            <span class="chip ${rcOk ? "ok" : "danger"}">exit ${esc(s.exit_code)}</span>
          </div>
          ${tail ? `<pre class="adb-step-out">${esc(tail)}</pre>` : `<div class="muted" style="font-size:12px">（无输出）</div>`}
        </div>`;
    }).join("");
    root.innerHTML = summary + rows;
  }

  function renderAdbCard() {
    const body = $("#ov-adb-body");
    const badge = $("#ov-adb-badge");
    if (!body || !badge) return;
    const adb = state.adb;
    const statusApk = (state.status && state.status.agent_apk) || null;

    if (!adb) {
      badge.className = "badge badge-offline";
      badge.querySelector("span").textContent = "未连接";
      const dlHtml = statusApk && statusApk.available
        ? `<a class="btn btn-ghost btn-sm" id="ov-adb-download" href="/api/v1/agent/apk" download="app-release.apk">下载 APK</a>`
        : "";
      body.innerHTML = `
        <div class="row-item">
          <div class="row-main">
            <div class="row-title">等待 Agent 连接</div>
            <div class="row-sub">${esc(state.adbError || "手机 Agent 连接后可查看无线调试状态与一键远程升级。")}</div>
          </div>
          ${dlHtml ? `<div class="row-actions">${dlHtml}</div>` : ""}
        </div>`;
      stopAdbWindowTimers();
      renderAdbSteps();
      return;
    }

    if (adb.supported === false) {
      badge.className = "badge badge-warn";
      badge.querySelector("span").textContent = "旧版 APK";
      const apkNote = adb.apk_available
        ? `服务端 APK 已就绪（${formatBytes(adb.apk_size)}${adb.apk_mtime ? ` · ${fmtTime(adb.apk_mtime)}` : ""}）`
        : "服务端未配置 APK（请放置 server/agent.apk 或设置 GATEWAY_AGENT_APK）";
      body.innerHTML = `
        <div class="row-item">
          <div class="row-main">
            <div class="row-title">手机端 Agent 为旧版 APK</div>
            <div class="row-sub">${esc(adb.reason || "当前手机端 Agent 不支持无线调试状态查询与远程开关")} · ${esc(apkNote)}</div>
          </div>
          <div class="row-actions">
            ${adb.apk_available ? `<a class="btn btn-primary btn-sm" id="ov-adb-download" href="/api/v1/agent/apk" download="app-release.apk">下载 APK</a>` : ""}
          </div>
        </div>`;
      stopAdbWindowTimers();
      renderAdbSteps();
      return;
    }

    const hasPort = !!(adb.ip && adb.port != null);
    const remainingSecs = getAdbRemainingSecs();
    if (adb.enabled && hasPort) {
      badge.className = "badge badge-online";
      badge.querySelector("span").textContent = "无线调试已开启";
    } else if (adb.enabled) {
      badge.className = "badge badge-warn";
      badge.querySelector("span").textContent = "等待端口";
    } else {
      badge.className = "badge badge-offline";
      badge.querySelector("span").textContent = "无线调试已关闭";
    }

    const grantCmd = adb.grant_command || (adb.commands && adb.commands.grant) || "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS";
    state.secrets["ov-adb-grant"] = grantCmd;
    const connectCmd = (adb.commands && adb.commands.connect) || (hasPort ? `adb connect ${adb.ip}:${adb.port}` : "");
    state.secrets["ov-adb-connect"] = connectCmd;

    const grantHtml = adb.granted
      ? `<span class="chip ok">✅ 已授权</span>`
      : `<div>
           <span class="chip danger">⚠️ 未授权</span>
           <div class="copy-row" style="margin-top:6px">
             <code class="code" id="ov-adb-grant">${esc(grantCmd)}</code>
             <button class="btn btn-ghost btn-sm" type="button" data-copy="ov-adb-grant">复制命令</button>
           </div>
           <p class="hint" style="margin-top:4px">${esc(adb.hint || "需通过 USB 授权 WRITE_SECURE_SETTINGS 后才能在手机端开关无线调试")}</p>
         </div>`;

    const windowChipClass = (remainingSecs > 0 || adb.enabled) ? "ok" : "off";
    const windowChipText = remainingSecs > 0
      ? `按需窗口：剩余 ${fmtAdbCountdown(remainingSecs)}`
      : adb.enabled
        ? "已开启（手动常开）"
        : "无线调试关闭（按需模式）";
    const toggleHtml = `
      <div class="adb-inline">
        <span class="chip ${windowChipClass}" id="ov-adb-window-state">${esc(windowChipText)}</span>
        <button class="btn btn-sm ${adb.enabled ? "btn-ghost" : "btn-primary"}" id="ov-adb-open-window" type="button">开启 5 分钟</button>
        ${(adb.enabled || getAdbRemainingSecs() > 0) ? `<button class="btn btn-sm btn-ghost" id="ov-adb-close-window" type="button">立即关闭</button>` : ""}
        ${adb.ssid ? `<span class="muted">Wi-Fi: ${esc(adb.ssid)}</span>` : ""}
      </div>
      ${adb.reason ? `<p class="hint">${esc(adb.reason)}</p>` : ""}`;

    const portHtml = hasPort
      ? `<div class="adb-inline">
           <code class="code" id="ov-adb-addr">${esc(adb.ip)}:${esc(adb.port)}</code>
           <button class="btn btn-ghost btn-sm" type="button" data-copy="ov-adb-connect">复制 adb connect 命令</button>
         </div>`
      : `<div><span>—</span> <span class="hint">端口每次重启都会变化，等待手机上报</span></div>`;

    const apkMetaText = adb.apk_available
      ? `已就绪 · ${formatBytes(adb.apk_size)}${adb.apk_mtime ? ` · ${fmtTime(adb.apk_mtime)}` : ""}`
      : "未找到服务端 APK";
    const apkHtml = `
      <div class="adb-inline">
        <span class="chip ${adb.apk_available ? "ok" : "off"}" title="${adb.apk_sha256 ? `SHA-256: ${esc(adb.apk_sha256)}` : ""}">${esc(apkMetaText)}</span>
        ${adb.apk_available ? `<a class="btn btn-ghost btn-sm" id="ov-adb-download" href="/api/v1/agent/apk" download="app-release.apk">下载 APK</a>` : ""}
      </div>`;

    const canUpdate = !!(adb.update_enabled && adb.apk_available && adb.granted);
    let updateHint = "";
    if (!adb.update_enabled) {
      updateHint = "需在服务端设置 GATEWAY_ALLOW_ADB_UPDATE=1";
    } else if (!adb.apk_available) {
      updateHint = "服务端未配置 APK（请放置 server/agent.apk 或设置 GATEWAY_AGENT_APK）";
    } else if (!adb.granted) {
      updateHint = adb.hint || "手机尚未授予 WRITE_SECURE_SETTINGS 权限，请通过 USB 连接电脑执行一次 pm grant";
    } else if (!adb.adb_binary) {
      updateHint = "未检测到服务端 adb 可执行文件，点击时将尝试调用 GATEWAY_ADB_PATH";
    }

    body.innerHTML = `
      <div class="adb-grid">
        <div class="adb-block">
          <div class="kv">
            <span>授权状态</span><div>${grantHtml}</div>
            <span>无线调试</span><div>${toggleHtml}</div>
            <span>当前端口</span><div>${portHtml}</div>
          </div>
        </div>
        <div class="adb-block">
          <div class="kv">
            <span>远程升级</span><div>${apkHtml}</div>
            <span>ADB 安装</span>
            <div>
              <div class="adb-inline">
                <button class="btn btn-primary btn-sm" id="ov-adb-update-btn" type="button" ${canUpdate ? "" : "disabled"}>一键安装到手机</button>
              </div>
              ${updateHint ? `<p class="hint" style="margin-top:6px" id="ov-adb-update-hint">${esc(updateHint)}</p>` : ""}
              <p class="hint" style="margin-top:4px">升级时服务端会自动开启 5 分钟调试窗口并在完成后立即关闭；HyperOS 需开启「通过 USB 安装」。</p>
            </div>
          </div>
        </div>
      </div>`;
    syncAdbWindowTimers();
    renderAdbSteps();
  }

  $("#ov-adb-refresh") && $("#ov-adb-refresh").addEventListener("click", (ev) => {
    loadAdbStatus({ btn: ev.currentTarget });
  });

  $("#ov-adb-card") && $("#ov-adb-card").addEventListener("click", async (ev) => {
    const openBtn = ev.target.closest("#ov-adb-open-window");
    if (openBtn) {
      setBusy(openBtn, true, "开启中…");
      try {
        const res = await api("/api/v1/agent/adb", {
          method: "POST",
          body: { enabled: true, rediscover: true, ttl_seconds: 300 },
        });
        state.adb = res;
        state.adbError = null;
        state.adbLastFetchAt = Date.now();
        state.adbWindowBaseAt = Date.now();
        renderAdbCard();
        if (res.supported === false) {
          toast(res.reason || "手机端 Agent 版本过旧", "info");
        } else if (res.hint && !res.granted) {
          toast(res.hint, "info", 6000);
        } else {
          toast("已开启 5 分钟无线调试窗口", "ok");
        }
      } catch (e) {
        toast(e.message, "error");
      } finally {
        setBusy(openBtn, false);
      }
      return;
    }

    const closeBtn = ev.target.closest("#ov-adb-close-window");
    if (closeBtn) {
      setBusy(closeBtn, true, "关闭中…");
      try {
        const res = await api("/api/v1/agent/adb", {
          method: "POST",
          body: { enabled: false },
        });
        state.adb = res;
        state.adbError = null;
        state.adbLastFetchAt = Date.now();
        state.adbWindowBaseAt = Date.now();
        renderAdbCard();
        if (res.supported === false) {
          toast(res.reason || "手机端 Agent 版本过旧", "info");
        } else {
          toast("已关闭无线调试窗口", "ok");
        }
      } catch (e) {
        toast(e.message, "error");
      } finally {
        setBusy(closeBtn, false);
      }
      return;
    }

    const updateBtn = ev.target.closest("#ov-adb-update-btn");
    if (updateBtn) {
      if (!window.confirm("确认通过无线 ADB 向手机安装/升级 Agent APK？")) return;
      setBusy(updateBtn, true, "安装中…");
      state.adbUpdateBusy = true;
      state.adbSteps = null;
      renderAdbSteps();
      try {
        const res = await api("/api/v1/agent/update", { method: "POST" });
        state.adbSteps = res;
        renderAdbSteps();
        toast(res.ok ? "✅ APK 已远程安装到手机" : "⚠️ 远程安装未全部成功，请查看步骤详情", res.ok ? "ok" : "error", 6000);
      } catch (e) {
        if (e.payload && Array.isArray(e.payload.steps)) {
          state.adbSteps = e.payload;
          renderAdbSteps();
        }
        toast(`远程升级失败：${e.message}`, "error", 7000);
      } finally {
        state.adbUpdateBusy = false;
        setBusy(updateBtn, false);
        loadAdbStatus({ quiet: true });
      }
    }
  });

  // ------------------------------------------------------------- copy / eye
  document.addEventListener("click", (ev) => {
    const copyBtn = ev.target.closest("[data-copy]");
    if (copyBtn) {
      const el = document.getElementById(copyBtn.dataset.copy);
      const real = state.secrets[copyBtn.dataset.copy];
      copyText(real || (el ? el.textContent : ""));
      return;
    }
    const eyeBtn = ev.target.closest("[data-eye]");
    if (eyeBtn) {
      const id = eyeBtn.dataset.eye;
      if (state.revealed.has(id)) state.revealed.delete(id); else state.revealed.add(id);
      // EID, ICCID and token fields all re-render in place
      if (id.startsWith("eid-") || id.startsWith("iccid-")) renderEsim();
      else setSecretField(id);
    }
  });

  // ------------------------------------------------------------- eSIM
  /** Enable/disable every control that can mutate the SIM or its views. */
  function setEsimBusy(busy) {
    state.esimBusy = !!busy;
    document.body.classList.toggle("esim-busy", state.esimBusy);
    $$("#tab-esim .section-actions .btn, #esim-slot-seg .seg-item").forEach((b) => {
      if (b.dataset.keepEnabled === "1") return;
      b.disabled = state.esimBusy;
    });
    $$("#esim-se-list .btn").forEach((b) => {
      if (state.esimBusy) {
        b.disabled = true;
      } else if (b.classList.contains("act-enable")) {
        // the rendered markup already marks the current profile as disabled
        const card = b.closest(".profile");
        b.disabled = !!(card && card.classList.contains("enabled"));
      }
    });
  }

  function showEsimBanner(text) {
    const el = $("#esim-status");
    if (!el) return;
    el.classList.remove("hidden");
    el.innerHTML = `<span class="banner-text"><span class="spinner"></span> ${esc(text)}</span>`;
  }

  function hideEsimBanner() {
    const el = $("#esim-status");
    if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
  }

  /** Persistent, actionable failure banner (a toast would vanish too fast). */
  function showEsimAlert(message, retry) {
    const el = $("#esim-alert");
    if (!el) return;
    el.classList.remove("hidden");
    el.innerHTML = `<span class="banner-text">⚠️ ${esc(message)}</span>${
      retry ? '<button class="btn btn-sm" type="button" id="esim-alert-retry">重试</button>' : ""
    }`;
    const btn = $("#esim-alert-retry");
    if (btn && retry) {
      btn.dataset.keepEnabled = "1";
      btn.addEventListener("click", () => { hideEsimAlert(); retry(); });
    }
  }

  function hideEsimAlert() {
    const el = $("#esim-alert");
    if (el) { el.classList.add("hidden"); el.innerHTML = ""; }
  }

  // Failure codes meaning "wait a moment / wake the phone, then retry". They
  // get the persistent, actionable banner (never just a vanishing toast).
  const ESIM_RETRY_CODES = new Set([
    "AGENT_OFFLINE", "AGENT_STALE", "AGENT_DISCONNECTED", "AGENT_TIMEOUT", "SIM_BUSY", "CLIENT_TIMEOUT", "NETWORK_ERROR",
  ]);

  /** Extra hint shown for codes that need the user to act on the phone. */
  function retryHint(code) {
    if (!ESIM_RETRY_CODES.has(code)) return "";
    if (code === "AGENT_STALE" || code === "AGENT_TIMEOUT") {
      return "（手机可能已锁屏休眠：请点亮屏幕，并在系统设置中把本 App 的电池策略设为「无限制」）";
    }
    if (code === "SIM_BUSY") return "（另一个切卡或保号操作正在进行，请稍候）";
    if (code === "AGENT_OFFLINE" || code === "AGENT_DISCONNECTED") return "（请检查手机上的 Agent 是否在运行、网络是否正常）";
    if (code === "CLIENT_TIMEOUT" || code === "NETWORK_ERROR") return "（请检查网络连接）";
    return "";
  }

  $("#esim-slot-seg").addEventListener("click", (ev) => {
    const item = ev.target.closest(".seg-item");
    if (!item) return;
    if (state.esimBusy) { toast("正在切卡中，请等待完成后再切换卡槽视图", "info", 2500); return; }
    state.slot = Number(item.dataset.slot);
    $$("#esim-slot-seg .seg-item").forEach((b) => b.classList.toggle("active", b === item));
    renderEsim();
    if (!state.profiles[state.slot]) loadProfiles(state.slot);
  });

  $("#esim-refresh").addEventListener("click", (ev) => {
    if (state.esimBusy) return;
    loadProfiles(state.slot, true, ev.currentTarget);
  });

  async function loadProfiles(slot, showToast = false, btn = null) {
    // Rapid slot toggles must not let a slow reply overwrite a newer one.
    const reqId = ++state.profileReqId;
    state.esimLoading = true;
    if (btn) setBusy(btn, true, "读取中…");
    const hasCache = !!(state.lastProfiles[slot] && (state.lastProfiles[slot].ses || []).length);
    if (!hasCache) {
      $("#esim-se-list").innerHTML = `<div class="se-group"><div class="se-head"><div class="se-title">读取 SE 中…</div></div><div class="profile-grid"><div class="skeleton"></div><div class="skeleton"></div></div></div>`;
    }
    try {
      const data = await api(`/api/v1/esim/profiles?slot_index=${slot}`);
      if (reqId !== state.profileReqId) return; // a newer request superseded this one
      state.profiles[slot] = data;
      if (!data.stale) {
        state.lastProfiles[slot] = data;
      } else {
        // server served its cache because the phone did not answer: keep it,
        // but tell the user the list may be out of date
        state.lastProfiles[slot] = state.lastProfiles[slot] || data;
        const err = (data.refresh_error && data.refresh_error.error) || "手机未响应";
        showEsimAlert(`读取失败，当前显示缓存数据：${err}`, () => loadProfiles(slot, true));
      }
      if (showToast && !data.stale) toast("eSIM 配置已刷新", "ok");
    } catch (e) {
      if (reqId !== state.profileReqId) return;
      // NEVER wipe a good list because of a transient refresh error
      const cached = state.lastProfiles[slot];
      if (cached) {
        state.profiles[slot] = { ...cached, stale: true };
        showEsimAlert(`读取失败：${e.message}（显示的是上次成功读取的数据）`, () => loadProfiles(slot, true));
      } else {
        state.profiles[slot] = { error: e.message, ses: [] };
        showEsimAlert(`读取失败：${e.message}`, () => loadProfiles(slot, true));
      }
    } finally {
      if (reqId === state.profileReqId) {
        state.esimLoading = false;
        if (btn) setBusy(btn, false);
        renderEsim();
        setEsimBusy(state.esimBusy);
      }
    }
  }

  function renderEsim() {
    const data = state.profiles[state.slot];
    const root = $("#esim-se-list");
    if (!data) return;
    if (data.error) { root.innerHTML = `<div class="empty">${esc(data.error)}</div>`; return; }
    const ses = data.ses || [];
    if (!ses.length) { root.innerHTML = `<div class="empty">该卡槽没有读取到 eSIM 配置</div>`; return; }
    root.innerHTML = ses.map((se) => {
      const seIdx = se.se_index ?? 0;
      const eidKey = `eid-${state.slot}-${seIdx}`;
      state.secrets[eidKey] = se.eid || "";
      const eidShown = state.revealed.has(eidKey) ? (se.eid || "--") : (se.eid ? maskSecretForDisplay(se.eid) : "--");
      const profiles = se.profiles || [];
      const cards = profiles.map((p) => renderProfile(state.slot, se, p)).join("");
      return `
        <div class="se-group">
          <div class="se-head">
            <div class="se-title">🛡️ ${data.is_estk_dual_se ? "ESTKme Max" : "eUICC"} · <span class="se-num">SE${seIdx}</span></div>
            <div class="copy-row" style="max-width:min(420px,100%)">
              <span class="muted" style="font-size:12px">EID</span>
              <code class="code ${state.revealed.has(eidKey) ? "" : "masked"}" style="font-size:12px">${esc(eidShown)}</code>
              <button class="icon-btn tiny" data-eye="${eidKey}" title="显示 / 隐藏">👁</button>
              <button class="icon-btn tiny" data-copy="${eidKey}" title="复制 EID">⧉</button>
            </div>
          </div>
          <div class="profile-grid">
            ${cards || `<div class="empty" style="grid-column:1/-1">SE${seIdx} 内暂无 eSIM 配置</div>`}
          </div>
        </div>`;
    }).join("");
    setEsimBusy(state.esimBusy);
  }

  function renderProfile(slot, se, p) {
    const seIdx = se.se_index ?? 0;
    const iccid = p.iccid || "";
    const enabled = String(p.state || "").toLowerCase() === "enabled";
    const key = `iccid-${slot}-${seIdx}-${iccid}`;
    state.secrets[key] = iccid;
    const shown = state.revealed.has(key) ? iccid : maskIccid(iccid);
    return `
      <div class="profile ${enabled ? "enabled" : ""}" data-iccid="${esc(iccid)}" data-slot="${slot}" data-se="${seIdx}">
        <div class="profile-top">
          <div>
            <div class="profile-name">${esc(p.nickname || p.profile_name || "未命名")}</div>
            <div class="profile-provider">${esc(p.provider_name || p.profile_class || "")}</div>
          </div>
          ${enabled ? `<span class="chip ok">已启用</span>` : `<span class="chip off">未启用</span>`}
        </div>
        <div class="profile-meta">
          <span class="copy-row">
            <span>ICCID</span>
            <code class="code" style="font-size:12px">${esc(shown)}</code>
            <button class="icon-btn tiny" data-eye="${key}" title="显示 / 隐藏">👁</button>
            <button class="icon-btn tiny" data-copy="${key}" title="复制 ICCID">⧉</button>
          </span>
        </div>
        <div class="profile-actions">
          <button class="btn btn-primary btn-sm act-enable" ${enabled ? "disabled" : ""} data-iccid="${esc(iccid)}" data-slot="${slot}" data-se="${seIdx}">
            ${enabled ? "当前使用中" : "一键切卡"}
          </button>
          <button class="btn btn-ghost btn-sm act-rename" data-iccid="${esc(iccid)}" data-slot="${slot}" data-se="${seIdx}" data-nick="${esc(p.nickname || "")}">改名</button>
        </div>
      </div>`;
  }

  $("#esim-se-list").addEventListener("click", async (ev) => {
    const enableBtn = ev.target.closest(".act-enable");
    if (enableBtn) {
      const { iccid, slot, se } = enableBtn.dataset;
      await confirmSwitch(enableBtn, Number(slot), Number(se), iccid);
      return;
    }
    const renameBtn = ev.target.closest(".act-rename");
    if (renameBtn) {
      const { iccid, slot, se, nick } = renameBtn.dataset;
      openModal({
        title: "重命名 eSIM",
        submitLabel: "保存",
        fields: [
          { name: "nickname", label: "新备注名", type: "text", value: nick, placeholder: "例如：Lucky HK", required: true, maxlength: 64 },
          { type: "note", text: `ICCID：${maskIccid(iccid)}（SE${se}）` },
        ],
        onSubmit: async (values) => {
          await api("/api/v1/esim/nickname", { method: "POST", body: { slot_index: Number(slot), se_index: Number(se), iccid, nickname: values.nickname } });
          toast("已改名", "ok");
          await loadProfiles(Number(slot));
        },
      });
    }
  });

  async function confirmSwitch(btn, slot, seIndex, iccid) {
    if (state.esimBusy) { toast("正在切卡中，请稍候…", "info", 2500); return; }
    const ok = window.confirm(
      `确认将 ${slotName(slot)} · SE${seIndex} 切换到该 eSIM？\n\nICCID: ${maskIccid(iccid)}\n\n切换期间网络会短暂中断（约 10–25 秒），Agent 会确保始终保留一个已启用配置。`
    );
    if (!ok) return;
    const body = { slot_index: Number(slot), se_index: Number(seIndex), iccid };
    const attempt = () => doSwitch(btn, body);
    await attempt();
  }

  async function doSwitch(btn, body) {
    const slot = Number(body.slot_index);
    hideEsimAlert();
    setEsimBusy(true);
    showEsimBanner("指令已下发 → 等待手机 SIM 重载（最长 25 秒）…");
    setBusy(btn, true, "切换中…");
    const t1 = setTimeout(() => showEsimBanner("手机正在重载 SIM 并重新注册网络（最长 25 秒）…"), 3000);
    try {
      const res = await api("/api/v1/esim/enable", { method: "POST", body });
      clearTimeout(t1);
      const reconnected = res.data && res.data.reconnected;
      hideEsimBanner();
      toast(reconnected ? "切卡成功，SIM 已重新联网" : "切卡指令已下发（未确认重连）", reconnected ? "ok" : "info", 5000);
      // The server already updated its cache: render it instantly, then refresh
      // in the background (never blocking on a phone that is still rebooting).
      applySwitchLocally(slot, Number(body.se_index), body.iccid);
      loadProfiles(slot).catch(() => { /* banner handled inside */ });
      loadStatus(true);
    } catch (e) {
      clearTimeout(t1);
      hideEsimBanner();
      const code = (e.payload && e.payload.code) || "";
      // every failure keeps a retry-able banner; the code just tunes the wording
      const prefix = code === "SIM_BUSY" ? "操作被占用" : "切卡失败";
      showEsimAlert(`${prefix}：${e.message}${retryHint(code)}`, () => doSwitch(null, body));
      toast(`${prefix}：${e.message}`, "error", 6000);
    } finally {
      clearTimeout(t1);
      setBusy(btn, false);
      setEsimBusy(false);
    }
  }

  /** Mark the switched profile enabled locally (server cache is authoritative). */
  function applySwitchLocally(slot, seIndex, iccid) {
    const data = state.profiles[slot] || state.lastProfiles[slot];
    if (!data || !data.ses) return;
    const next = JSON.parse(JSON.stringify(data));
    next.ses.forEach((se) => {
      (se.profiles || []).forEach((p) => {
        p.state = p.iccid === iccid && Number(se.se_index) === Number(seIndex) ? "enabled" : "disabled";
      });
    });
    state.profiles[slot] = next;
    state.lastProfiles[slot] = next;
    renderEsim();
  }

  /** Retry a failed download straight from the eSIM tab's alert banner. */
  async function doDownload(req) {
    if (state.esimBusy) return;
    switchTab("esim");
    hideEsimAlert();
    setEsimBusy(true);
    showEsimBanner("正在重新下载 eSIM 并写入 SIM 卡（最长约 5 分钟）…");
    try {
      const res = await api("/api/v1/esim/download", { method: "POST", body: req });
      hideEsimBanner();
      toast(res.data && res.data.iccid ? `下载成功：${maskIccid(res.data.iccid)}` : "下载成功", "ok", 5000);
      state.slot = req.slot_index;
      loadProfiles(req.slot_index);
    } catch (e) {
      hideEsimBanner();
      showEsimAlert(`下载失败：${e.message}${retryHint((e.payload && e.payload.code) || "")}`, () => doDownload(req));
    } finally {
      setEsimBusy(false);
    }
  }

  $("#esim-open-download").addEventListener("click", () => {
    const seOptions = (() => {
      const data = state.profiles[state.slot];
      const ses = (data && data.ses) || [];
      return ses.length === 2 ? [{ value: "0", label: "SE0" }, { value: "1", label: "SE1" }] : [{ value: "0", label: "SE0 (默认)" }, { value: "1", label: "SE1" }];
    })();
    openModal({
      title: "下载新 eSIM",
      submitLabel: "开始下载",
      fields: [
        { name: "slot_index", label: "卡槽", type: "select", options: [{ value: "0", label: "SIM1" }, { value: "1", label: "SIM2" }], value: String(state.slot) },
        { name: "se_index", label: "安全元件 SE", type: "select", options: seOptions, value: "0" },
        { name: "activation_code", label: "激活码 (LPA)", type: "text", placeholder: "LPA:1$smdp.example.com$MATCHING-ID", required: true },
        { name: "confirmation_code", label: "确认码 (可选)", type: "text", placeholder: "SM-DP+ 确认码，没有可留空" },
        { type: "note", text: "下载与安装通常需要 30–120 秒，请保持页面打开。需要 ESTKme 授权或运营商 ARA 规则包含 App 签名 SHA-1。" },
      ],
      onSubmit: async (values) => {
        if (state.esimBusy) throw new Error("另一个切卡或下载操作正在进行，请稍候");
        const req = {
          slot_index: Number(values.slot_index), se_index: Number(values.se_index),
          activation_code: String(values.activation_code || "").trim(),
          confirmation_code: String(values.confirmation_code || "").trim(),
        };
        hideEsimAlert();
        setEsimBusy(true);
        showEsimBanner("正在下载 eSIM 并写入 SIM 卡（最长约 5 分钟），请保持页面打开…");
        toast("正在下载 eSIM，可能需要 1–2 分钟…", "info", 4000);
        try {
          const res = await api("/api/v1/esim/download", { method: "POST", body: req });
          hideEsimBanner();
          toast(res.data && res.data.iccid ? `下载成功：${maskIccid(res.data.iccid)}` : "下载成功", "ok", 5000);
          state.slot = req.slot_index;
          $$("#esim-slot-seg .seg-item").forEach((b) => b.classList.toggle("active", Number(b.dataset.slot) === state.slot));
          loadProfiles(state.slot);
        } catch (e) {
          hideEsimBanner();
          showEsimAlert(`下载失败：${e.message}`, () => doDownload(req));
          throw e; // keep the modal open so the LPA code is not lost
        } finally {
          setEsimBusy(false);
        }
      },
    });
  });

  // ------------------------------------------------------------- SMS
  function loadSmsBackfillCursor() {
    try {
      const raw = localStorage.getItem(SMS_BACKFILL_CURSOR_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      const beforeTs = Number(parsed && parsed.before_ts);
      const beforeId = Number((parsed && parsed.before_id) || 0);
      if (Number.isFinite(beforeTs) && beforeTs > 0 && Number.isFinite(beforeId) && beforeId >= 0) {
        return { before_ts: Math.floor(beforeTs), before_id: Math.floor(beforeId) };
      }
    } catch { /* private mode / corrupt JSON */ }
    return null;
  }

  function updateBackfillButtonHint() {
    const btn = $("#sms-backfill");
    const resetBtn = $("#sms-backfill-reset");
    const cur = state.smsBackfillCursor;
    if (btn && !state.smsSyncBusy) {
      if (cur && cur.before_ts > 0) {
        btn.textContent = "继续回补历史";
        btn.title = `将从上次断点（${fmtTime(cur.before_ts)}）继续回补；按住 Shift 点击可清除回补进度`;
      } else {
        btn.textContent = "回补更早历史";
        btn.title = "逐页拉取手机中更早的历史短信";
      }
    }
    if (resetBtn) {
      resetBtn.classList.toggle("hidden", !(cur && cur.before_ts > 0));
    }
  }

  function saveSmsBackfillCursor(cursor) {
    state.smsBackfillCursor = cursor && cursor.before_ts > 0
      ? { before_ts: Math.floor(cursor.before_ts), before_id: Math.max(0, Math.floor(cursor.before_id || 0)) }
      : null;
    try {
      if (state.smsBackfillCursor) {
        localStorage.setItem(SMS_BACKFILL_CURSOR_KEY, JSON.stringify(state.smsBackfillCursor));
      } else {
        localStorage.removeItem(SMS_BACKFILL_CURSOR_KEY);
      }
    } catch { /* private mode */ }
    updateBackfillButtonHint();
  }

  function setSmsSyncBusy(busy, activeBtn, label) {
    state.smsSyncBusy = !!busy;
    const syncBtn = $("#sms-sync");
    const backfillBtn = $("#sms-backfill");
    const resetBtn = $("#sms-backfill-reset");
    if (busy) {
      if (activeBtn) setBusy(activeBtn, true, label);
      if (syncBtn && syncBtn !== activeBtn) syncBtn.disabled = true;
      if (backfillBtn && backfillBtn !== activeBtn) backfillBtn.disabled = true;
      if (resetBtn) resetBtn.disabled = true;
    } else {
      if (syncBtn) setBusy(syncBtn, false);
      if (backfillBtn) setBusy(backfillBtn, false);
      if (resetBtn) resetBtn.disabled = false;
      updateBackfillButtonHint();
    }
  }

  async function loadSms(offset = state.sms.page * state.sms.limit, { preserveScroll = false } = {}) {
    const reqId = ++state.smsReqId;
    const f = state.smsFilter;
    const params = new URLSearchParams({ limit: state.sms.limit, offset });
    if (f.search) params.set("search", f.search);
    if (f.direction) params.set("direction", f.direction);
    // slot filter: "unknown" → messages the agent could not attribute to a slot
    if (f.slot === "unknown") params.set("slot_unknown", "true");
    else if (f.slot !== "") params.set("slot_index", f.slot);
    const listEl = $("#sms-list");
    const scrollTop = listEl ? listEl.scrollTop : 0;
    try {
      const data = await api(`/api/v1/sms?${params.toString()}`);
      if (reqId !== state.smsReqId) return;
      state.sms.messages = data.messages || [];
      state.sms.total = data.total || 0;
      state.sms.offset = offset;
      state.sms.page = Math.floor(offset / state.sms.limit);
      renderSms();
      if (preserveScroll && listEl) listEl.scrollTop = scrollTop;
    } catch (e) {
      if (reqId === state.smsReqId) toast(e.message, "error");
    }
  }

  const slotChip = (idx) => (idx == null ? `<span class="chip">${UNKNOWN_SLOT}</span>` : `<span class="chip">SIM${Number(idx) + 1}</span>`);

  function renderSms() {
    const root = $("#sms-list");
    const msgs = state.sms.messages;
    if (!msgs.length) {
      root.innerHTML = `<div class="empty">暂无短信${state.smsFilter.search || state.smsFilter.direction || state.smsFilter.slot !== "" ? "（当前筛选条件下）" : "，可点击“同步手机历史短信”"}</div>`;
    } else {
      root.innerHTML = msgs.map((m) => `
        <div class="sms-item ${m.direction === "in" && !m.read ? "unread" : ""}" data-id="${m.id}">
          <div class="sms-head">
            <span class="sms-addr">${m.direction === "out" ? "→ " : ""}${esc(m.address)}</span>
            <span class="sms-ts">${esc(fmtTime(m.ts))}</span>
          </div>
          <div class="sms-body">${esc(m.body)}</div>
          <div class="sms-tags">
            <span class="chip">${m.direction === "in" ? "📥 收到" : "📤 发送"}</span>
            ${slotChip(m.slot_index)}
            ${m.profile_iccid ? `<span class="chip">${esc(maskIccid(m.profile_iccid))}</span>` : ""}
            ${m.source && m.source !== "agent" ? `<span class="chip">${esc(m.source)}</span>` : ""}
          </div>
        </div>`).join("");
    }
    const pages = Math.max(1, Math.ceil(state.sms.total / state.sms.limit));
    $("#sms-page-info").textContent = `${state.sms.page + 1} / ${pages} · 共 ${state.sms.total} 条`;
    $("#sms-prev").disabled = state.sms.page <= 0;
    $("#sms-next").disabled = state.sms.page >= pages - 1;
  }

  $("#sms-list").addEventListener("click", async (ev) => {
    const item = ev.target.closest(".sms-item");
    if (!item) return;
    if (!item.classList.contains("unread")) return;
    try {
      await api(`/api/v1/sms/${item.dataset.id}/read`, { method: "POST" });
      item.classList.remove("unread");
      // keep a local unread tally so the dot clears exactly at zero
      state.sms.unread = Math.max(0, (state.sms.unread || 1) - 1);
      setUnread(state.sms.unread);
    } catch { /* ignore */ }
  });

  let searchDebounce;
  $("#sms-search").addEventListener("input", (ev) => {
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => { state.smsFilter.search = ev.target.value.trim(); loadSms(0); }, 300);
  });
  $("#sms-direction").addEventListener("change", (ev) => { state.smsFilter.direction = ev.target.value; loadSms(0); });
  $("#sms-slot-filter").addEventListener("change", (ev) => { state.smsFilter.slot = ev.target.value; loadSms(0); });
  $("#sms-prev").addEventListener("click", () => loadSms(Math.max(0, (state.sms.page - 1) * state.sms.limit)));
  $("#sms-next").addEventListener("click", () => loadSms((state.sms.page + 1) * state.sms.limit));

  $("#sms-sync").addEventListener("click", async (ev) => {
    if (state.smsSyncBusy) return;
    const btn = ev.currentTarget;
    setSmsSyncBusy(true, btn, "同步中…");
    try {
      const res = await api("/api/v1/sms/sync", { method: "POST", body: { limit: 100, since_ts: 0 } });
      toast(`同步完成：新增 ${res.inserted} 条（拉取 ${res.fetched} 条）`, "ok", 4500);
      await loadSms(0);
      if (res.inserted > 0) loadStatus(true);
    } catch (e) { toast(`同步失败：${e.message}`, "error", 5000); }
    finally { setSmsSyncBusy(false); }
  });

  $("#sms-backfill-reset") && $("#sms-backfill-reset").addEventListener("click", () => {
    if (state.smsSyncBusy || !state.smsBackfillCursor) return;
    if (!window.confirm("确认清除已保存的回补进度？下次将从最新短信重新开始回补。")) return;
    saveSmsBackfillCursor(null);
    toast("已清除回补进度", "info", 2500);
  });

  $("#sms-backfill").addEventListener("click", async (ev) => {
    if (state.smsSyncBusy) return;
    const btn = ev.currentTarget;
    if (ev.shiftKey && state.smsBackfillCursor) {
      if (window.confirm("清除已保存的回补进度并从最新短信重新开始？")) {
        saveSmsBackfillCursor(null);
      } else {
        return;
      }
    }

    let cursor = state.smsBackfillCursor;
    let pages = 0;
    let totalInserted = 0;
    let totalFetched = 0;
    let hasMore = false;
    let lastErr = null;

    setSmsSyncBusy(true, btn, "回补中… 第 1 页 / 新增 0 条");
    try {
      for (let i = 0; i < SMS_BACKFILL_MAX_PAGES; i++) {
        setBusy(btn, true, `回补中… 第 ${i + 1} 页 / 新增 ${totalInserted} 条`);
        const beforeTs = cursor && cursor.before_ts > 0
          ? cursor.before_ts
          : Math.max(Date.now() + 86_400_000, 4_102_444_800_000);
        const beforeId = cursor && cursor.before_ts > 0 ? (cursor.before_id || 0) : 0;
        const res = await api("/api/v1/sms/sync", {
          method: "POST",
          body: {
            limit: SMS_BACKFILL_PAGE_LIMIT,
            since_ts: 0,
            before_ts: beforeTs,
            before_id: beforeId,
          },
        });
        pages += 1;
        totalInserted += Number(res.inserted || 0);
        totalFetched += Number(res.fetched || 0);
        hasMore = !!res.has_more;

        const nextTs = Number(res.next_before_ts || 0);
        const nextId = Number(res.next_before_id || 0);
        if (hasMore && nextTs > 0) {
          cursor = { before_ts: nextTs, before_id: nextId };
          saveSmsBackfillCursor(cursor);
        } else {
          hasMore = false;
          saveSmsBackfillCursor(null);
          break;
        }
      }
    } catch (e) {
      lastErr = e;
    } finally {
      setSmsSyncBusy(false);
    }

    if (lastErr) {
      if (totalInserted > 0) {
        await loadSms(0);
        loadStatus(true);
      }
      const partial = pages > 0 ? `（已完成 ${pages} 页，新增 ${totalInserted} 条，已保存断点可继续）` : "";
      toast(`回补中断：${lastErr.message}${partial}`, "error", 6500);
      return;
    }

    await loadSms(0);
    if (totalInserted > 0) loadStatus(true);
    const suffix = hasMore ? `（已达单次 ${SMS_BACKFILL_MAX_PAGES} 页上限，仍有更早短信，可再次点击继续回补）` : "";
    toast(`回补完成：新增 ${totalInserted} 条 / 拉取 ${totalFetched} 条（${pages} 页）${suffix}`, "ok", 5500);
  });

  $("#sms-send-body").addEventListener("input", (ev) => {
    const len = ev.target.value.length;
    $("#sms-send-count").textContent = `${len} 字 · ${Math.max(1, Math.ceil(len / 70))} 条`;
  });

  $("#sms-send-btn").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const to = $("#sms-send-to").value.trim();
    const body = $("#sms-send-body").value;
    if (!to) { toast("请填写收件人号码", "error"); return; }
    if (!body.trim()) { toast("请填写短信内容", "error"); return; }
    if (!window.confirm(`确认通过 ${slotName($("#sms-send-slot").value)} 向 ${to} 发送短信？`)) return;
    if (state.esimBusy) { toast("正在切卡中，请稍后再发送短信", "info", 3000); return; }
    setBusy(btn, true, "发送中…");
    try {
      await api("/api/v1/sms/send", { method: "POST", body: { slot_index: Number($("#sms-send-slot").value), to, body } });
      toast("短信已发送", "ok");
      $("#sms-send-body").value = "";
      $("#sms-send-count").textContent = "0 字";
      await loadSms(0);
    } catch (e) { toast(`发送失败：${e.message}`, "error", 6000); }
    finally { setBusy(btn, false); }
  });

  // ------------------------------------------------------------- calls (Phase 2B)
  function fmtDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
  }

  function updateCallTimer() {
    const el = $("#call-timer");
    if (!el) return;
    if (!state.call || state.call.state !== "offhook") {
      el.classList.add("hidden");
      el.textContent = "00:00";
      return;
    }
    const base = Number(state.call.answered_at || state.call.started_at || Date.now());
    const sec = Math.max(0, Math.floor((Date.now() - base) / 1000));
    el.textContent = fmtDuration(sec);
    el.classList.remove("hidden");
  }

  function applyCallState(call) {
    if (!call) return;
    state.call = { ...state.call, ...call };
    const st = state.call.state || "idle";
    const ringing = st === "ringing";
    const offhook = st === "offhook";

    const dot = $("#call-ring-dot");
    if (dot) dot.classList.toggle("hidden", !ringing);

    const banner = $("#call-incoming-banner");
    if (banner) {
      banner.classList.toggle("hidden", !ringing);
      if (ringing) {
        $("#call-banner-caller").textContent = state.call.number || "未知号码";
        $("#call-banner-slot").textContent = slotName(state.call.slot_index);
      }
    }

    const box = $("#call-status-box");
    if (box) {
      box.classList.toggle("ringing", ringing);
      box.classList.toggle("offhook", offhook);
    }
    const chip = $("#call-state-chip");
    if (chip) {
      chip.className = `chip ${ringing ? "ok" : offhook ? "lte" : "off"}`;
      chip.textContent = ringing ? "来电振铃" : offhook ? "通话中" : "空闲";
    }
    const callerEl = $("#call-state-caller");
    if (callerEl) {
      callerEl.textContent = st === "idle" ? "等待通话" : (state.call.number || "未知号码");
    }
    const slotEl = $("#call-state-slot");
    if (slotEl) slotEl.textContent = st === "idle" ? "--" : slotName(state.call.slot_index);
    const dirEl = $("#call-state-dir");
    if (dirEl) {
      const dirMap = { in: "呼入", out: "呼出", unknown: "未知方向" };
      dirEl.textContent = st === "idle" ? "--" : (dirMap[state.call.direction] || "未知方向");
    }

    const ansBtn = $("#call-answer-btn");
    const hangBtn = $("#call-hangup-btn");
    if (ansBtn) ansBtn.classList.toggle("hidden", !ringing);
    if (hangBtn) hangBtn.classList.toggle("hidden", st === "idle");

    const hintEl = $("#call-dialpad-hint");
    if (hintEl) {
      hintEl.textContent = offhook
        ? "当前通话中：点击按键将发送 DTMF 音（140ms 双音多频）。"
        : "空闲时点击按键输入号码；通话中点击将发送 DTMF 音。";
    }

    clearInterval(state.callTimer);
    if (offhook) {
      updateCallTimer();
      state.callTimer = setInterval(updateCallTimer, 1000);
    } else {
      updateCallTimer();
    }
  }

  async function loadCallsStatus(quiet = true) {
    try {
      const data = await api("/api/v1/calls/status");
      if (data.call) applyCallState(data.call);
      if (data.audio) {
        state.audioConfig = {
          audio_backend: data.audio.backend || data.audio.audio_backend || "disabled",
          input_device: data.audio.input_device || "",
          output_device: data.audio.output_device || "",
        };
        const sel = $("#call-audio-backend");
        if (sel) sel.value = state.audioConfig.audio_backend;
        renderAudioDeviceSelects();
      }
      if (Array.isArray(data.logs)) {
        state.callLogs = data.logs;
        renderCallLogs();
      }
      updateWebRtcBadge(state.webrtc.pc ? (state.webrtc.pc.connectionState || state.webrtc.state) : (data.webrtc_state || "closed"));
    } catch (e) {
      if (!quiet) toast(e.message, "error");
    }
  }

  async function loadCallDevices() {
    try {
      const data = await api("/api/v1/calls/devices");
      state.audioDevices = data || { available: false, inputs: [], outputs: [] };
      renderAudioDeviceSelects();
    } catch (e) {
      toast(`读取音频设备失败：${e.message}`, "error");
    }
  }

  function renderAudioDeviceSelects() {
    const inSel = $("#call-input-device");
    const outSel = $("#call-output-device");
    if (!inSel || !outSel) return;
    const devs = state.audioDevices || { available: false, inputs: [], outputs: [] };
    const curIn = state.audioConfig.input_device || "";
    const curOut = state.audioConfig.output_device || "";

    const fill = (sel, items, selected) => {
      const opts = [`<option value="">系统默认</option>`];
      (items || []).forEach((d) => {
        const val = d.id || d.name || String(d.index);
        const label = `${d.name}${d.hostapi ? ` (${d.hostapi})` : ""}${d.is_default ? " · 默认" : ""}`;
        opts.push(`<option value="${esc(val)}" ${val === selected ? "selected" : ""}>${esc(label)}</option>`);
      });
      if (selected && !(items || []).some((d) => (d.id || d.name || String(d.index)) === selected)) {
        opts.push(`<option value="${esc(selected)}" selected>${esc(selected)}（已保存）</option>`);
      }
      sel.innerHTML = opts.join("");
    };
    fill(inSel, devs.inputs, curIn);
    fill(outSel, devs.outputs, curOut);

    const warn = $("#call-device-warn");
    if (warn) {
      if (devs && devs.available === false) {
        warn.classList.remove("hidden");
        warn.textContent = `当前服务端环境未检测到宿主机声卡（${devs.error || "PortAudio 不可用"}）。若在 Windows 接对录线/USB 声卡，请使用原生 Windows 运行 server\\run-windows.ps1；Linux 宿主机请安装 libportaudio2。纯网页自测请先选「环回自测 (Loopback)」并保存。`;
      } else {
        warn.classList.add("hidden");
        warn.textContent = "";
      }
    }
  }

  async function loadCallLogs() {
    try {
      const data = await api("/api/v1/calls/logs?limit=30");
      state.callLogs = data.logs || [];
      renderCallLogs();
    } catch (e) { toast(e.message, "error"); }
  }

  function renderCallLogs() {
    const root = $("#call-logs-list");
    if (!root) return;
    if (!state.callLogs.length) {
      root.innerHTML = `<div class="empty">暂无通话记录</div>`;
      return;
    }
    const statusMap = {
      ringing: ["振铃中", "ok"],
      active: ["通话中", "lte"],
      answered: ["已接听", "ok"],
      missed: ["未接来电", "danger"],
      ended: ["已结束", "off"],
    };
    root.innerHTML = state.callLogs.map((row) => {
      const [sLabel, sCls] = statusMap[row.status] || [row.status || "未知", "off"];
      const dirLabel = row.direction === "in" ? "📥 呼入" : row.direction === "out" ? "📤 呼出" : "📞 通话";
      const dur = row.duration_sec ? ` · ${fmtDuration(row.duration_sec)}` : "";
      return `
        <div class="row-item call-log-item" data-number="${esc(row.number || "")}">
          <div class="row-main">
            <div class="row-title">
              <span class="chip">${dirLabel}</span>
              <span class="sms-addr">${esc(row.number || "未知号码")}</span>
              ${slotChip(row.slot_index)}
              <span class="chip ${sCls}">${sLabel}</span>
            </div>
            <div class="row-sub">${esc(fmtTime(row.started_at))}${dur}</div>
          </div>
        </div>`;
    }).join("");
  }

  async function doAnswerCall(btn) {
    if (btn) setBusy(btn, true, "接听中…");
    try {
      await api("/api/v1/calls/answer", { method: "POST" });
      toast("已发送接听指令", "ok");
    } catch (e) { toast(`接听失败：${e.message}`, "error", 5000); }
    finally { if (btn) setBusy(btn, false); }
  }

  async function doHangupCall(btn) {
    if (btn) setBusy(btn, true, "挂断中…");
    try {
      await api("/api/v1/calls/hangup", { method: "POST" });
      toast("已发送挂断指令", "ok");
    } catch (e) { toast(`挂断失败：${e.message}`, "error", 5000); }
    finally { if (btn) setBusy(btn, false); }
  }

  $("#call-dialpad") && $("#call-dialpad").addEventListener("click", async (ev) => {
    const key = ev.target.closest(".dial-key");
    if (!key) return;
    const digit = key.dataset.digit;
    if (!digit) return;
    const isOffhook = state.call && state.call.state === "offhook";
    const isLoopbackLive = state.audioConfig.audio_backend === "loopback" && state.webrtc.state === "connected";
    if (isOffhook || isLoopbackLive) {
      try {
        await api("/api/v1/calls/dtmf", { method: "POST", body: { digit } });
        if (isOffhook) {
          toast(`DTMF 已发送：${digit}`, "ok", 1400);
          return;
        }
      } catch (e) {
        if (isOffhook) { toast(`DTMF 失败：${e.message}`, "error"); return; }
      }
    }
    const input = $("#call-dial-number");
    if (input) {
      input.value += digit;
      input.focus();
    }
  });

  $("#call-backspace-btn") && $("#call-backspace-btn").addEventListener("click", () => {
    const input = $("#call-dial-number");
    if (input && input.value.length) input.value = input.value.slice(0, -1);
  });

  $("#call-dial-btn") && $("#call-dial-btn").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const to = ($("#call-dial-number").value || "").trim();
    const slot = Number($("#call-dial-slot").value || 0);
    if (!to) { toast("请输入拨打号码", "error"); return; }
    setBusy(btn, true, "拨号中…");
    try {
      await api("/api/v1/calls/dial", { method: "POST", body: { slot_index: slot, to } });
      toast(`正在通过 ${slotName(slot)} 拨打 ${to}`, "ok");
    } catch (e) { toast(`拨号失败：${e.message}`, "error", 6000); }
    finally { setBusy(btn, false); }
  });

  $("#call-answer-btn") && $("#call-answer-btn").addEventListener("click", (ev) => doAnswerCall(ev.currentTarget));
  $("#call-banner-answer") && $("#call-banner-answer").addEventListener("click", (ev) => doAnswerCall(ev.currentTarget));
  $("#call-hangup-btn") && $("#call-hangup-btn").addEventListener("click", (ev) => doHangupCall(ev.currentTarget));
  $("#call-banner-hangup") && $("#call-banner-hangup").addEventListener("click", (ev) => doHangupCall(ev.currentTarget));
  $("#call-banner-goto") && $("#call-banner-goto").addEventListener("click", () => switchTab("calls"));

  $("#call-devices-refresh") && $("#call-devices-refresh").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    setBusy(btn, true, "刷新中…");
    try { await loadCallDevices(); toast("音频设备列表已刷新", "ok", 2000); }
    finally { setBusy(btn, false); }
  });

  $("#call-config-save") && $("#call-config-save").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    setBusy(btn, true, "保存中…");
    try {
      const body = {
        audio_backend: $("#call-audio-backend").value,
        input_device: $("#call-input-device").value,
        output_device: $("#call-output-device").value,
      };
      const data = await api("/api/v1/calls/config", { method: "POST", body });
      if (data.audio) {
        state.audioConfig = {
          audio_backend: data.audio.backend || body.audio_backend,
          input_device: data.audio.input_device || "",
          output_device: data.audio.output_device || "",
        };
      }
      toast("音频配置已保存", "ok");
    } catch (e) { toast(`保存失败：${e.message}`, "error", 5000); }
    finally { setBusy(btn, false); }
  });

  $("#call-logs-refresh") && $("#call-logs-refresh").addEventListener("click", loadCallLogs);
  $("#call-logs-list") && $("#call-logs-list").addEventListener("click", (ev) => {
    const item = ev.target.closest(".call-log-item");
    if (!item || !item.dataset.number) return;
    const input = $("#call-dial-number");
    if (input) input.value = item.dataset.number;
  });

  // ----- WebRTC softphone
  function updateWebRtcBadge(connState) {
    state.webrtc.state = connState || "closed";
    const badge = $("#webrtc-badge");
    const toggle = $("#webrtc-toggle-btn");
    const muteBtn = $("#webrtc-mute-btn");
    const connected = connState === "connected";
    const connecting = connState === "connecting" || connState === "new";
    if (badge) {
      badge.className = `badge ${connected ? "badge-online" : connecting ? "badge-warn" : "badge-offline"}`;
      badge.querySelector("span").textContent = connected
        ? "语音已连接"
        : connecting
          ? "正在连接…"
          : connState === "failed"
            ? "连接失败"
            : "未连接";
    }
    if (toggle) {
      toggle.textContent = (connected || connecting) ? "断开语音" : "开启网页语音";
      toggle.className = `btn btn-sm ${(connected || connecting) ? "btn-danger" : "btn-primary"}`;
    }
    if (muteBtn) {
      muteBtn.disabled = !(state.webrtc.localStream && state.webrtc.localStream.getAudioTracks().length);
      muteBtn.textContent = state.webrtc.muted ? "取消静音" : "静音";
    }
  }

  async function startWebRtc() {
    if (typeof RTCPeerConnection === "undefined") {
      toast("当前浏览器不支持 WebRTC", "error");
      return;
    }
    await disconnectWebRtc({ quiet: true });
    updateWebRtcBadge("connecting");

    const pc = new RTCPeerConnection();
    state.webrtc.pc = pc;
    state.webrtc.muted = false;

    const remoteAudio = $("#call-remote-audio");
    pc.ontrack = (ev) => {
      if (!remoteAudio) return;
      const stream = (ev.streams && ev.streams[0]) || new MediaStream([ev.track]);
      remoteAudio.muted = false;
      remoteAudio.volume = 1.0;
      remoteAudio.srcObject = stream;
      remoteAudio.play().catch((err) => {
        toast(`浏览器拦截了音频自动播放（${err && err.message ? err.message : "请点击页面后重试"}）`, "info", 4000);
      });
    };
    pc.onconnectionstatechange = () => {
      if (state.webrtc.pc !== pc) return;
      updateWebRtcBadge(pc.connectionState);
      if (pc.connectionState === "failed" || pc.connectionState === "closed") {
        stopLocalMedia();
      }
    };

    try {
      const selectedBackend = ($("#call-audio-backend") && $("#call-audio-backend").value) || state.audioConfig.audio_backend;
      if (selectedBackend === "disabled") {
        toast("提示：当前音频后端为「禁用」，请先切换为「环回自测」或「宿主机声卡」并保存配置", "info", 5000);
      }
      if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
        try {
          const isLoopback = selectedBackend === "loopback";
          const audioConstraints = isLoopback
            ? { echoCancellation: false, noiseSuppression: false, autoGainControl: false }
            : { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
          const stream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraints });
          state.webrtc.localStream = stream;
          stream.getTracks().forEach((track) => pc.addTrack(track, stream));
        } catch (micErr) {
          toast(`未获取到麦克风（${micErr.message || "权限受限"}），将以只听 + DTMF 模式连接`, "info", 4500);
          pc.addTransceiver("audio", { direction: "recvonly" });
        }
      } else {
        toast("非 HTTPS/localhost 环境无法采集麦克风，将以只听 + DTMF 模式连接", "info", 4500);
        pc.addTransceiver("audio", { direction: "recvonly" });
      }

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await new Promise((resolve) => {
        if (pc.iceGatheringState === "complete") { resolve(); return; }
        const timer = setTimeout(resolve, 2500);
        pc.onicegatheringstatechange = () => {
          if (pc.iceGatheringState === "complete") { clearTimeout(timer); resolve(); }
        };
      });

      const ans = await api("/api/v1/calls/offer", {
        method: "POST",
        body: { sdp: pc.localDescription.sdp, type: pc.localDescription.type },
      });
      await pc.setRemoteDescription({ type: ans.type || "answer", sdp: ans.sdp });
      updateWebRtcBadge(pc.connectionState || "connecting");
      toast("网页语音软电话协商完成", "ok");
    } catch (e) {
      await disconnectWebRtc({ quiet: true });
      toast(`开启网页语音失败：${e.message}`, "error", 6000);
    }
  }

  function stopLocalMedia() {
    if (state.webrtc.localStream) {
      state.webrtc.localStream.getTracks().forEach((t) => { try { t.stop(); } catch { /* ignore */ } });
      state.webrtc.localStream = null;
    }
    const audio = $("#call-remote-audio");
    if (audio) audio.srcObject = null;
  }

  async function disconnectWebRtc({ quiet = false } = {}) {
    const hadPc = !!state.webrtc.pc;
    if (state.webrtc.pc) {
      try { state.webrtc.pc.close(); } catch { /* ignore */ }
      state.webrtc.pc = null;
    }
    stopLocalMedia();
    state.webrtc.muted = false;
    updateWebRtcBadge("closed");
    if (hadPc && state.authed) {
      try { await api("/api/v1/calls/webrtc", { method: "DELETE", raw: true }); } catch { /* ignore */ }
      if (!quiet) toast("网页语音已断开", "info", 2200);
    }
  }

  $("#webrtc-toggle-btn") && $("#webrtc-toggle-btn").addEventListener("click", async () => {
    if (state.webrtc.pc && ["connecting", "connected", "new"].includes(state.webrtc.state)) {
      await disconnectWebRtc();
    } else {
      await startWebRtc();
    }
  });

  $("#webrtc-mute-btn") && $("#webrtc-mute-btn").addEventListener("click", () => {
    if (!state.webrtc.localStream) return;
    state.webrtc.muted = !state.webrtc.muted;
    state.webrtc.localStream.getAudioTracks().forEach((t) => { t.enabled = !state.webrtc.muted; });
    updateWebRtcBadge(state.webrtc.state);
  });

  $("#webrtc-test-tone") && $("#webrtc-test-tone").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    if (state.webrtc.state !== "connected") {
      toast("请先点击「开启网页语音」建立 WebRTC 连接（后端选「环回自测」）", "info", 4000);
      return;
    }
    setBusy(btn, true, "发声中…");
    try {
      const res = await api("/api/v1/calls/dtmf", { method: "POST", body: { digit: "5" } });
      if (res && res.method === "disabled") {
        toast("当前后端为「禁用」，请切到「环回自测」并保存后再试", "info", 4500);
      } else {
        toast("已发送测试音（140ms DTMF '5'）", "ok", 2200);
      }
    } catch (e) { toast(`测试音失败：${e.message}`, "error"); }
    finally { setBusy(btn, false); }
  });

  // ------------------------------------------------------------- notifications
  const KIND_LABELS = { webhook: "Webhook", telegram: "Telegram", bark: "Bark", nextcloud_talk: "Nextcloud Talk" };
  const KIND_FIELDS = {
    webhook: [
      { name: "url", label: "Webhook URL", type: "text", placeholder: "https://example.com/hook", required: true },
      { name: "title_template", label: "自定义标题模板（可选）", type: "text", placeholder: "默认使用事件标题" },
    ],
    telegram: [
      { name: "bot_token", label: "Bot Token", type: "password", placeholder: "123456:ABC-DEF…", required: true },
      { name: "chat_id", label: "Chat ID", type: "text", placeholder: "例如 123456789 或 -100…", required: true },
    ],
    bark: [
      { name: "device_key", label: "设备 Key", type: "text", placeholder: "Bark App 中的设备 Key", required: true },
      { name: "server", label: "Bark 服务器", type: "text", placeholder: "https://api.day.app" },
      { name: "group", label: "分组（可选）", type: "text", placeholder: "SIM Gateway" },
    ],
    nextcloud_talk: [
      { name: "server_url", label: "Nextcloud 服务器", type: "text", placeholder: "https://cloud.example.com", required: true },
      { name: "username", label: "用户名", type: "text", placeholder: "admin", required: true },
      { name: "password", label: "应用密码", type: "password", placeholder: "App password", required: true },
      { name: "room_token", label: "会话 Token", type: "text", placeholder: "Talk 会话链接中的 token", required: true },
    ],
  };

  async function loadChannels() {
    try {
      const data = await api("/api/v1/notifications");
      state.channels = data.channels || [];
      renderChannels();
    } catch (e) { toast(e.message, "error"); }
  }

  function renderChannels() {
    const root = $("#notify-list");
    if (!state.channels.length) {
      root.innerHTML = `<div class="empty">尚未配置通知渠道，短信到达与保号结果将通过这些渠道推送。</div>`;
      return;
    }
    root.innerHTML = state.channels.map((c) => {
      const last = c.last_status
        ? `<span class="status-${c.last_status === "ok" ? "ok" : "error"}">最近：${c.last_status === "ok" ? "成功" : "失败"} ${esc(c.last_error || "")}</span>`
        : `<span class="muted">尚未发送</span>`;
      return `
        <div class="row-item" data-id="${c.id}">
          <div class="row-main">
            <div class="row-title">
              <span class="kind-tag">${esc(KIND_LABELS[c.kind] || c.kind)}</span>
              ${esc(c.name)}
              <span class="chip ${c.enabled ? "ok" : "off"}">${c.enabled ? "启用" : "停用"}</span>
            </div>
            <div class="row-sub">${last}${c.last_sent_at ? ` · ${esc(fmtTime(c.last_sent_at))}` : ""}</div>
          </div>
          <div class="row-actions">
            <button class="btn btn-ghost btn-sm act-test" data-id="${c.id}">测试</button>
            <button class="btn btn-ghost btn-sm act-toggle" data-id="${c.id}" data-enabled="${c.enabled ? "1" : "0"}">${c.enabled ? "停用" : "启用"}</button>
            <button class="btn btn-danger btn-sm act-del" data-id="${c.id}">删除</button>
          </div>
        </div>`;
    }).join("");
  }

  $("#notify-list").addEventListener("click", async (ev) => {
    const del = ev.target.closest(".act-del");
    if (del) {
      if (!window.confirm("确认删除该通知渠道？")) return;
      try { await api(`/api/v1/notifications/${del.dataset.id}`, { method: "DELETE" }); toast("已删除", "ok"); loadChannels(); }
      catch (e) { toast(e.message, "error"); }
      return;
    }
    const test = ev.target.closest(".act-test");
    if (test) {
      setBusy(test, true, "发送中…");
      try {
        await api(`/api/v1/notifications/${test.dataset.id}/test`, { method: "POST" });
        toast("测试通知已发送", "ok");
      } catch (e) { toast(`测试失败：${e.message}`, "error", 6000); }
      finally { setBusy(test, false); loadChannels(); }
      return;
    }
    const toggle = ev.target.closest(".act-toggle");
    if (toggle) {
      try {
        await api(`/api/v1/notifications/${toggle.dataset.id}`, { method: "PATCH", body: { enabled: toggle.dataset.enabled !== "1" } });
        loadChannels();
      } catch (e) { toast(e.message, "error"); }
    }
  });

  $("#notify-open").addEventListener("click", () => {
    let kind = "webhook";
    openModal({
      title: "添加通知渠道",
      submitLabel: "保存渠道",
      fields: [
        { name: "name", label: "名称", type: "text", placeholder: "例如：我的 Telegram", required: true },
        { name: "kind", label: "类型", type: "select", options: Object.entries(KIND_LABELS).map(([v, l]) => ({ value: v, label: l })), value: kind, onChange: (v) => {
          kind = v;
          $("#modal-body .kind-dynamic").innerHTML = renderFields(KIND_FIELDS[v] || [], {});
        } },
        { type: "html", className: "kind-dynamic", html: renderFields(KIND_FIELDS[kind], {}) },
        { type: "checkbox", name: "notify_sms", label: "短信到达时通知", checked: true },
        { type: "checkbox", name: "notify_keepalive", label: "保号执行后通知", checked: true },
        { type: "checkbox", name: "notify_call", label: "来电时通知", checked: true },
      ],
      collect(values) {
        const cfg = {};
        (KIND_FIELDS[values.kind] || []).forEach((f) => { if (values[f.name]) cfg[f.name] = values[f.name]; });
        cfg.notify_sms = !!values.notify_sms;
        cfg.notify_keepalive = !!values.notify_keepalive;
        cfg.notify_call = !!values.notify_call;
        return { name: values.name, kind: values.kind, config: cfg, enabled: true };
      },
      onSubmit: async (body) => {
        await api("/api/v1/notifications", { method: "POST", body });
        toast("通知渠道已添加", "ok");
        loadChannels();
      },
    });
  });

  // ------------------------------------------------------------- keepalive
  async function loadKeepalive() {
    try {
      const data = await api("/api/v1/keepalive");
      state.keepalive = data.tasks || [];
      renderKeepalive();
    } catch (e) { toast(e.message, "error"); }
  }

  function intervalLabel(t) {
    const parts = [];
    if (t.interval_days) parts.push(`${t.interval_days} 天`);
    if (t.interval_hours) parts.push(`${t.interval_hours} 小时`);
    return parts.join(" ") || "--";
  }

  /** Per-type copy for badges, subtitles and confirmation prompts. */
  const KA_TYPES = {
    reminder: {
      label: "仅通知提醒",
      chip: `<span class="chip vowifi">仅提醒</span>`,
      action: "立即提醒",
      runNow: "立即发送一次保号提醒通知？",
      subtitles: () => (t) => `每 ${esc(intervalLabel(t))} · ${esc(t.sim_label || "不绑定手机卡槽")} · 推送至 ${esc(channelTargetLabel(t))}`,
      namePlaceholder: "英国 Giffgaff 保号提醒",
    },
    sms: {
      label: "自动发短信",
      chip: `<span class="chip">自动发短信</span>`,
      action: "立即执行",
      runNow: "立即执行一次保号？（会切换 eSIM、发送短信并可能切回）",
      subtitles: () => (t) => `每 ${esc(intervalLabel(t))} · ${esc(slotName(t.slot_index))} · 保号卡 ${esc(maskIccid(t.keep_iccid))} · 发送至 ${esc(t.to)}`,
      namePlaceholder: "香港卡保号",
    },
    micro_data: {
      label: "微流量",
      chip: `<span class="chip">微流量</span>`,
      action: "立即执行",
      runNow: "立即执行一次微流量保号？（会切换 eSIM、在保号卡上发起一次蜂窝 HTTPS 探测并可能切回，约消耗 3–6 KB 流量）",
      subtitles: () => (t) => `每 ${esc(intervalLabel(t))} · ${esc(slotName(t.slot_index))} · 保号卡 ${esc(maskIccid(t.keep_iccid))} · 探测 ${esc(t.ping_url || KA_DEFAULT_PING_URL)}`,
      namePlaceholder: "微流量保号",
    },
    call: {
      label: "短拨号",
      chip: `<span class="chip">短拨号</span>`,
      action: "立即执行",
      runNow: "立即执行一次短拨号保号？（会切换 eSIM、拨打下方号码，响铃后自动挂断，可能产生少量通话费）",
      subtitles: () => (t) => `每 ${esc(intervalLabel(t))} · ${esc(slotName(t.slot_index))} · 保号卡 ${esc(maskIccid(t.keep_iccid))} · 拨打 ${esc(t.to)} · 振铃 ${Number(t.ring_secs) || 8}s`,
      namePlaceholder: "短拨号保号",
    },
  };
  const KA_DEFAULT_PING_URL = "https://connectivitycheck.gstatic.com/generate_204";

  function kaType(taskType) {
    return KA_TYPES[taskType] ? taskType : "sms";
  }

  function renderKeepalive() {
    const root = $("#keepalive-list");
    if (!state.keepalive.length) {
      root.innerHTML = `<div class="empty">暂无保号任务。可新建「自动切卡发短信」「自动切卡微流量」「自动切卡短拨号」任务，或为不在本机的卡新建「仅通知提醒」任务（自定义保号操作指南，到点推送到通知渠道，不切换 eSIM、不消耗流量与话费）。</div>`;
      return;
    }
    root.innerHTML = state.keepalive.map((t) => {
      const type = kaType(t.task_type);
      const isReminder = type === "reminder";
      const meta = KA_TYPES[type];
      const lastRun = t.history && t.history[0];
      const statusChip = t.last_status === "ok"
        ? `<span class="chip ok">上次成功</span>`
        : t.last_status === "failed" ? `<span class="chip danger" title="${esc(t.last_error || "")}">上次失败</span>` : `<span class="chip off">尚未运行</span>`;
      const typeChip = meta.chip;
      const hist = (t.history || []).slice(0, 3).map((r) =>
        `<span>· ${esc(fmtTime(r.started_at))} — <span class="status-${r.status === "ok" ? "ok" : "error"}">${r.status === "ok" ? "成功" : r.status === "running" ? "执行中" : "失败"}</span>${r.error ? ` · ${esc(r.error)}` : ""}</span>`).join("");
      const sub = meta.subtitles()(t);
      const guideText = t.message || "";
      const needsClamp = guideText.split("\n").length > 3 || guideText.length > 80;
      const guide = isReminder
        ? `<div class="ka-guide ${needsClamp ? "clamped" : ""}">
             <div class="ka-guide-head">
               <span>📋 保号操作指南</span>
               ${needsClamp ? `<button type="button" class="ka-guide-toggle">展开</button>` : ""}
             </div>
             <pre class="ka-guide-body">${esc(guideText)}</pre>
           </div>`
        : "";
      const lastText = isReminder ? "上次提醒" : "上次运行";
      const extraChip = !isReminder && t.restore_previous ? `<span class="chip">执行后切回</span>` : "";
      return `
        <div class="row-item ka-item ${isReminder ? "ka-reminder" : ""} ka-${type}" data-id="${t.id}">
          <div class="row-main">
            <div class="row-title">
              ${typeChip}
              ${esc(t.name)}
              ${extraChip}
              <span class="chip ${t.enabled ? "ok" : "off"}">${t.enabled ? "启用" : "停用"}</span>
              ${statusChip}
            </div>
            <div class="row-sub">${sub}</div>
            ${guide}
            <div class="runs">
              <span>下次${isReminder ? "提醒" : "运行"}：${t.enabled ? esc(fmtTime(t.next_run_at)) : "已停用"} · 已执行 ${t.run_count} 次${lastRun && lastRun.finished_at ? ` · ${lastText}用时 ${Math.max(1, Math.round((lastRun.finished_at - lastRun.started_at) / 1000))}s` : ""}</span>
              ${hist}
            </div>
          </div>
          <div class="row-actions">
            <button class="btn btn-primary btn-sm act-run" data-id="${t.id}" data-type="${esc(type)}">${meta.action}</button>
            <button class="btn btn-ghost btn-sm act-edit" data-id="${t.id}">编辑</button>
            <button class="btn btn-ghost btn-sm act-toggle" data-id="${t.id}" data-enabled="${t.enabled ? "1" : "0"}">${t.enabled ? "停用" : "启用"}</button>
            <button class="btn btn-danger btn-sm act-del" data-id="${t.id}">删除</button>
          </div>
        </div>`;
    }).join("");
  }

  /** Human label for where a reminder is pushed ("全部保号通知渠道" when unset). */
  function channelTargetLabel(t) {
    const ids = Array.isArray(t.channel_ids) ? t.channel_ids : [];
    if (!ids.length) return "全部保号渠道";
    const names = ids.map((id) => {
      const ch = (state.channels || []).find((c) => Number(c.id) === Number(id));
      return ch ? ch.name : `#${id}`;
    });
    return names.join("、");
  }

  const KA_GUIDE_PLACEHOLDER = "1. 切到该卡或插入备用机\n2. 向 +44… 发一条短信或产生 1KB 流量\n3. 确认余额/扣费成功后切回主力卡";

  /** Options for the notification-channel checkbox group. */
  function channelOptions() {
    return (state.channels || []).map((c) => ({
      value: String(c.id),
      label: `${c.name}（${KIND_LABELS[c.kind] || c.kind}）${c.enabled ? "" : " · 已停用"}`,
    }));
  }

  /** eSIM profiles of both slots, for the sms-mode "保号卡" select. */
  function iccidOptions() {
    const iccids = [];
    [0, 1].forEach((slot) => {
      const data = state.profiles[slot] || state.lastProfiles[slot];
      ((data && data.ses) || []).forEach((se) => (se.profiles || []).forEach((p) => {
        iccids.push({ value: p.iccid, label: `${slotName(slot)} · SE${se.se_index} · ${p.nickname || p.provider_name || "未命名"} (${maskIccid(p.iccid)})` });
      }));
    });
    return iccids;
  }

  /** The type picker options, in the order the spec defines them. */
  const KA_TYPE_OPTIONS = [
    { value: "reminder", label: "仅通知提醒（不绑定当前手机 eSIM，自定义操作指南）" },
    { value: "sms", label: "自动切卡发短信保号" },
    { value: "micro_data", label: "自动切卡微流量保号（蜂窝 HTTPS HEAD）" },
    { value: "call", label: "自动切卡短拨号振铃保号（响铃后自动挂断）" },
  ];

  /**
   * Keep-alive task dialog (shared by 新建 and 编辑) for all four types.
   * Every field of the *other* types is dropped from the payload, so switching
   * type never leaves a stale recipient, probe URL or ring time behind.
   */
  function openKeepaliveModal(existing) {
    const t = existing || null;
    // Draft cache applies ONLY to creating a new task; editing an existing task
    // always loads fresh from `existing` and never reads stale DOM/draft state.
    const draft = !t && state.kaNewDraft ? state.kaNewDraft : null;
    let taskType = t ? kaType(t.task_type) : (draft ? kaType(draft.taskType) : "reminder");
    const titleFor = () => (t ? "编辑保号任务" : "新建保号任务");
    const store = t && t.keep_iccid ? t.keep_iccid : (draft ? draft.keep_iccid || "" : "");
    // One value per *stored* field, shared by every type that uses it, so a
    // round-trip 新建 → 发短信 → 微流量 never loses what was typed.
    const vals = {
      name: t ? t.name || "" : (draft ? draft.name || "" : ""),
      sim_label: t ? (t.sim_label || "") : (draft ? draft.sim_label || "" : ""),
      guide: t ? (t.task_type === "reminder" ? t.message || "" : "") : (draft ? draft.guide || "" : ""),
      channel_ids: t
        ? (Array.isArray(t.channel_ids) ? t.channel_ids.map(String) : [])
        : (draft && Array.isArray(draft.channel_ids) ? draft.channel_ids.map(String) : []),
      slot_index: t && t.slot_index != null ? String(t.slot_index) : (draft && draft.slot_index != null ? String(draft.slot_index) : String(state.slot)),
      keep_iccid: store,
      to: t ? (t.to || "") : (draft ? draft.to || "" : ""),
      message: t ? (t.task_type === "sms" ? t.message || "" : "keepalive") : (draft ? draft.message || "keepalive" : "keepalive"),
      ping_url: t ? (t.ping_url || KA_DEFAULT_PING_URL) : (draft ? draft.ping_url || KA_DEFAULT_PING_URL : KA_DEFAULT_PING_URL),
      ring_secs: t && t.ring_secs ? String(t.ring_secs) : (draft && draft.ring_secs ? String(draft.ring_secs) : "8"),
      days: t ? String(t.interval_days || 0) : (draft ? String(draft.days ?? "30") : "30"),
      hours: t ? String(t.interval_hours || 0) : (draft ? String(draft.hours ?? "0") : "0"),
      restore_previous: t ? !!t.restore_previous : (draft ? !!draft.restore_previous : true),
    };

    const typeField = {
      name: "task_type",
      label: "保号类型",
      type: "select",
      value: taskType,
      options: KA_TYPE_OPTIONS,
      onChange: (v) => {
        taskType = kaType(v);
        drawBody(true);
      },
    };

    function bodyFields() {
      const common = [
        typeField,
        { name: "name", label: "任务名称", type: "text", value: vals.name, placeholder: `例如：${KA_TYPES[taskType].namePlaceholder}`, maxlength: 80 },
      ];
      const interval = { type: "grid", fields: [
        { name: "interval_days", label: "间隔（天）", type: "number", value: vals.days, min: "0" },
        { name: "interval_hours", label: "间隔（小时）", type: "number", value: vals.hours, min: "0" },
      ] };
      // The phone-bound types share the slot / keep-card pickers.
      const slotFields = [
        { name: "slot_index", label: "卡槽", type: "select", options: [{ value: "0", label: "SIM1" }, { value: "1", label: "SIM2" }], value: vals.slot_index },
        { name: "keep_iccid", label: "保号卡（eSIM）", type: "select", options: [{ value: "", label: "使用卡槽当前启用中的配置" }, ...iccidOptions()], value: vals.keep_iccid },
      ];
      if (taskType === "reminder") {
        return [
          ...common,
          { name: "sim_label", label: "卡名称 / 备注（可选，不要求在当前手机内）", type: "text", value: vals.sim_label, maxlength: 120, placeholder: "例如：Giffgaff +44 • 抽屉卡 / 备用机" },
          { name: "guide", label: "保号操作指南 / 提示内容", type: "textarea", rows: 6, required: true, value: vals.guide, maxlength: 4000, placeholder: KA_GUIDE_PLACEHOLDER, hint: "到点会把这段指南原样推送到通知渠道（保留换行）。" },
          { name: "channel_ids", label: "推送渠道", type: "multicheck", options: channelOptions(), value: vals.channel_ids, hint: "不勾选则推送给所有已启用的保号通知渠道。" },
          interval,
          { type: "note", text: "仅发送通知提醒：不会切换 eSIM、不会发送短信、不消耗流量与话费，手机离线时也能正常提醒。到期后服务端会推送一次包含上面操作指南的通知。" },
        ];
      }
      if (taskType === "sms") {
        return [
          ...common,
          ...slotFields,
          { name: "to", label: "收件人号码", type: "text", value: vals.to, placeholder: "+852…", required: true, maxlength: 64 },
          { name: "message", label: "保号短信内容", type: "text", value: vals.message || "keepalive", required: true, maxlength: 4000 },
          interval,
          { type: "checkbox", name: "restore_previous", label: "发送后切回原配置", checked: vals.restore_previous },
          { type: "note", text: "流程：切到保号卡 → 等待联网 → 发送短信 →（可选）切回原卡。服务端每 30 秒检查到期任务。" },
        ];
      }
      if (taskType === "micro_data") {
        return [
          ...common,
          ...slotFields,
          { name: "ping_url", label: "探测 URL（HTTPS HEAD）", type: "text", value: vals.ping_url || KA_DEFAULT_PING_URL, placeholder: KA_DEFAULT_PING_URL, maxlength: 512, hint: `留空即用默认 ${KA_DEFAULT_PING_URL}（返回 204，单次约 3–6 KB）。` },
          interval,
          { type: "checkbox", name: "restore_previous", label: "执行后切回原配置", checked: vals.restore_previous },
          { type: "note", text: "需要手机开启移动数据（漫游卡需开数据漫游），单次约 3–6 KB。流程：切到保号卡 → 等待联网 → 在蜂窝网络上发起一次 HTTPS HEAD 探测 →（可选）切回原卡。" },
        ];
      }
      return [
        ...common,
        ...slotFields,
        { name: "to", label: "拨打号码", type: "text", value: vals.to, placeholder: "如免费查询号 / 自家另一号码", required: true, maxlength: 64, hint: "建议使用免费查询号或自家另一号码，避免产生长途话费。" },
        { name: "ring_secs", label: "响铃秒数", type: "number", value: vals.ring_secs || "8", min: "3", hint: "默认 8 秒，范围 3–30 秒；响铃结束后自动挂断。" },
        interval,
        { type: "checkbox", name: "restore_previous", label: "执行后切回原配置", checked: vals.restore_previous },
        { type: "note", text: "需在手机端授予拨号与挂断权限。流程：切到保号卡 → 拨打该号码 → 振铃指定秒数后自动挂断 →（可选）切回原卡。响铃本身也可能产生极小额话费，请优先使用免费查询号。" },
      ];
    }

    function syncValsFromDom() {
      const cur = readForm();
      if (cur.name !== undefined) vals.name = cur.name;
      if (cur.guide !== undefined) vals.guide = cur.guide;
      if (cur.sim_label !== undefined) vals.sim_label = cur.sim_label;
      if (Array.isArray(cur.channel_ids)) vals.channel_ids = cur.channel_ids;
      if (cur.slot_index !== undefined) vals.slot_index = cur.slot_index;
      if (cur.keep_iccid !== undefined) vals.keep_iccid = cur.keep_iccid;
      if (cur.to !== undefined) vals.to = cur.to;
      if (cur.message !== undefined) vals.message = cur.message;
      if (cur.ping_url !== undefined) vals.ping_url = cur.ping_url;
      if (cur.ring_secs !== undefined) vals.ring_secs = cur.ring_secs;
      if (cur.interval_days !== undefined) vals.days = cur.interval_days;
      if (cur.interval_hours !== undefined) vals.hours = cur.interval_hours;
      if (cur.restore_previous !== undefined) vals.restore_previous = !!cur.restore_previous;
    }

    function drawBody(preserveCurrent = false) {
      // Only preserve what the user typed when switching task_type inside this
      // open dialog; initial open must NEVER read stale DOM from a prior modal.
      if (preserveCurrent) syncValsFromDom();
      const fields = bodyFields();
      $("#modal-body").innerHTML = renderFields(fields, {});
      $$("#modal-body select[data-onchange]").forEach((sel) => {
        const spec = fields.find((f) => f.name === sel.dataset.name);
        if (spec && spec.onChange) sel.addEventListener("change", () => spec.onChange(sel.value));
      });
      $("#modal-title").textContent = titleFor();
    }

    drawBody(false);
    $("#modal-submit").textContent = t ? "保存修改" : "创建任务";
    $("#modal-error").textContent = "";
    $("#modal-cancel").disabled = false;
    $("#modal-close").disabled = false;
    $("#modal-backdrop").classList.remove("hidden");
    document.body.classList.add("modal-open");
    setTimeout(() => { const first = $("#modal-body input[type=text], #modal-body select"); if (first) first.focus(); }, 60);

    modalBusy = false;
    modalHandler = {
      onClose() {
        if (!t) {
          syncValsFromDom();
          state.kaNewDraft = { ...vals, taskType };
        }
      },
      collect(values) {
        const days = Math.max(0, Number(values.interval_days || 0));
        const hours = Math.max(0, Number(values.interval_hours || 0));
        const chosen = (values.channel_ids || []).map(Number).filter((n) => Number.isInteger(n) && n > 0);
        const body = {
          task_type: taskType,
          name: String(values.name || "").trim(),
          interval_days: days,
          interval_hours: hours,
        };
        if (taskType === "reminder") {
          body.sim_label = String(values.sim_label || "").trim() || null;
          body.message = String(values.guide || values.message || "").trim();
          body.channel_ids = chosen.length ? Array.from(new Set(chosen)) : null;
          return body;
        }
        // Every phone-bound type switches the same SIM and may switch back.
        body.slot_index = Number(values.slot_index);
        body.keep_iccid = String(values.keep_iccid || "").trim() || null;
        body.restore_previous = !!values.restore_previous;
        body.channel_ids = null;
        body.sim_label = null;
        if (taskType === "sms") {
          body.to = String(values.to || "").trim();
          body.message = String(values.message || "").trim();
        } else if (taskType === "micro_data") {
          body.ping_url = String(values.ping_url || "").trim() || KA_DEFAULT_PING_URL;
          body.message = "";
        } else {
          // call: the number lives in `to`, the ring time in the task config.
          body.to = String(values.to || "").trim();
          body.ring_secs = Number(values.ring_secs || 8);
          body.message = "";
        }
        return body;
      },
      async onSubmit(body) {
        if (taskType === "reminder") {
          if (!body.message) throw new Error("请填写保号操作指南");
          if (body.channel_ids && !channelOptions().length) throw new Error("请先在「通知渠道」中添加并启用渠道");
        } else if (taskType === "sms" && !body.message) {
          throw new Error("请填写保号短信内容");
        }
        if (taskType === "micro_data") {
          if (!/^https?:\/\//i.test(body.ping_url)) throw new Error("探测 URL 必须以 http:// 或 https:// 开头");
        }
        if (taskType === "call" || taskType === "sms") {
          if (!body.to) throw new Error(taskType === "call" ? "请填写拨打号码" : "请填写收件人号码");
        }
        if (taskType === "call") {
          if (!Number.isInteger(body.ring_secs) || body.ring_secs < 3 || body.ring_secs > 30) {
            throw new Error("响铃秒数需在 3–30 秒之间");
          }
        }
        if (!body.interval_days && !body.interval_hours) throw new Error("保号间隔必须大于 0（天或小时至少填写一项）");
        if (t) {
          await api(`/api/v1/keepalive/${t.id}`, { method: "PATCH", body });
          toast("保号任务已更新", "ok");
        } else {
          await api("/api/v1/keepalive", { method: "POST", body: { ...body, enabled: true, start_now: false } });
          state.kaNewDraft = null;
          toast("保号任务已创建", "ok");
        }
        loadKeepalive();
      },
    };
  }

  $("#keepalive-list").addEventListener("click", async (ev) => {
    const guideToggle = ev.target.closest(".ka-guide-toggle");
    if (guideToggle) {
      const box = guideToggle.closest(".ka-guide");
      if (box) {
        const clamped = box.classList.toggle("clamped");
        guideToggle.textContent = clamped ? "展开" : "收起";
      }
      return;
    }
    const run = ev.target.closest(".act-run");
    if (run) {
      const type = kaType(run.dataset.type);
      const meta = KA_TYPES[type];
      const isReminder = type === "reminder";
      if (!window.confirm(meta.runNow)) return;
      setBusy(run, true, "执行中…");
      try {
        const res = await api(`/api/v1/keepalive/${run.dataset.id}/run`, { method: "POST" });
        if (isReminder) toast(res.run && res.run.status === "ok" ? "保号提醒已推送" : "保号提醒已触发", "ok", 5000);
        else if (res.run && res.run.error) toast(`${meta.label}已完成（${res.run.error}）`, "info", 6000);
        else toast(`${meta.label}保号执行成功`, "ok", 6000);
      } catch (e) { toast(`${isReminder ? "保号提醒失败" : `${meta.label}保号失败`}：${e.message}`, "error", 7000); }
      finally { setBusy(run, false); loadKeepalive(); loadAudit(); }
      return;
    }
    const edit = ev.target.closest(".act-edit");
    if (edit) {
      const task = state.keepalive.find((t) => String(t.id) === String(edit.dataset.id));
      if (!task) return;
      // channel names for the subtitle come from /notifications: make sure we have them
      if (!(state.channels || []).length) await loadChannels();
      openKeepaliveModal(task);
      return;
    }
    const toggle = ev.target.closest(".act-toggle");
    if (toggle) {
      try { await api(`/api/v1/keepalive/${toggle.dataset.id}`, { method: "PATCH", body: { enabled: toggle.dataset.enabled !== "1" } }); loadKeepalive(); }
      catch (e) { toast(e.message, "error"); }
      return;
    }
    const del = ev.target.closest(".act-del");
    if (del) {
      if (!window.confirm("确认删除该保号任务及其运行记录？")) return;
      try { await api(`/api/v1/keepalive/${del.dataset.id}`, { method: "DELETE" }); toast("已删除", "ok"); loadKeepalive(); }
      catch (e) { toast(e.message, "error"); }
    }
  });

  $("#keepalive-open").addEventListener("click", async () => {
    if (!(state.channels || []).length) await loadChannels();
    openKeepaliveModal(null);
  });

  // ------------------------------------------------------------- VoWiFi egress
  // Phase 3 (v7): a *dedicated single-phone* transparent gateway. The phone's
  // Static Wi-Fi gateway + DNS point at this Linux box; sing-box takes ALL of
  // that one handset's traffic (IKEv2 UDP 500/4500 included) and sends it to
  // the active SIM's OpenWrt PassWall SOCKS5 node. Nothing here guesses: the
  // server resolves the active target (auto / manual / direct / block) and
  // this tab only renders the decision and edits the inputs.

  /** ePDG FQDN preview (same rule as app/egress.py::epdg_domain_for). */
  function egEpdgPreview(mcc, mnc, override) {
    const ov = String(override || "").trim().toLowerCase();
    if (ov) return ov;
    const m = String(mcc || "").trim();
    const n = String(mnc || "").trim();
    if (!/^\d{3}$/.test(m) || !/^\d{1,3}$/.test(n)) return "";
    return `epdg.epc.mnc${n.padStart(3, "0")}.mcc${m}.pub.3gppnetwork.org`;
  }

  function egPreset(plmn) {
    return (state.egress.presets || []).find((p) => p.plmn === plmn) || null;
  }

  function egDomainOf(rule) {
    return rule.epdg_domain || egEpdgPreview(rule.mcc, rule.mnc, rule.epdg_override);
  }

  function egProxy(proxyId) {
    return (state.egress.proxies || []).find((p) => Number(p.id) === Number(proxyId)) || null;
  }

  /** "香港 HK · 192.168.1.10:1081" for one node id (or a friendly fallback). */
  function egProxyLabel(proxyId, fallback = "未绑定节点") {
    const p = egProxy(proxyId);
    if (!p) return proxyId ? `节点 #${proxyId}（已删除）` : fallback;
    return `${p.name} · ${p.host}:${p.port}`;
  }

  function egModeLabel(mode) {
    return { auto: "自动跟卡", manual: "手动指定节点", direct: "全部直连", block: "阻断" }[mode] || mode || "--";
  }

  /** Tri-state UDP badge: green / red / grey (never probed). */
  function egUdpBadge(proxy) {
    if (!proxy || proxy.last_probe_ok == null) {
      return `<span class="eg-badge unknown">未探测</span>`;
    }
    const ms = proxy.last_probe_ms != null ? ` · ${proxy.last_probe_ms}ms` : "";
    if (proxy.last_probe_ok) return `<span class="eg-badge ok">UDP 正常${ms}</span>`;
    if (proxy.last_udp_ok === false) return `<span class="eg-badge bad">UDP 失败</span>`;
    return `<span class="eg-badge bad">探活失败</span>`;
  }

  async function loadEgress({ quiet = false } = {}) {
    try {
      const data = await api("/api/v1/egress/status");
      state.egress.status = data;
      state.egress.config = data.config || {};
      state.egress.proxies = data.proxies || [];
      state.egress.rules = data.rules || [];
      state.egress.matches = data.active_matches || [];
      state.egress.presets = data.presets || [];
      state.egress.target = data.active_target || null;
      state.egress.label = data.active_label || "";
      state.egress.loaded = true;
      // The carrier hint table is also exposed on its own endpoint so the rule
      // dialog can be filled even when /status is served from a partial cache.
      if (!state.egress.presets.length) {
        try {
          const presets = await api("/api/v1/egress/presets");
          state.egress.presets = presets.presets || [];
        } catch { /* presets are a nicety, never block the tab */ }
      }
      renderEgress();
    } catch (e) {
      if (!quiet) toast(e.message, "error");
    }
  }

  // ---------------------------------------------------------------- render
  function renderEgress() {
    const cfg = state.egress.config || {};
    const badge = $("#egress-badge");
    if (badge) {
      const on = !!cfg.enabled;
      badge.className = `badge ${on ? "badge-online" : "badge-offline"}`;
      badge.querySelector("span").textContent = on ? `已启用 · ${egModeLabel(cfg.mode)}` : "未启用";
    }
    renderEgressActive();
    renderEgressProxies();
    renderEgressMatches();
    renderEgressRules();
    renderEgressBypass();
  }

  /** Top status bar: SIM → outbound, why, and the mode switch. */
  function renderEgressActive() {
    const cfg = state.egress.config || {};
    const target = state.egress.target || {};
    const matches = state.egress.matches || [];
    const liveSim = matches.find((m) => m.is_vowifi) || matches[0] || null;

    const simEl = $("#egress-active-sim");
    if (simEl) {
      if (liveSim) {
        const vowifi = liveSim.is_vowifi || String(liveSim.network_type || "").toUpperCase() === "IWLAN";
        simEl.textContent = `${slotName(liveSim.slot_index)} ${liveSim.plmn}${
          liveSim.carrier_label ? ` ${liveSim.carrier_label}` : (liveSim.carrier ? ` ${liveSim.carrier}` : "")
        }${vowifi ? " · VoWiFi" : ""}`;
      } else {
        simEl.textContent = "等待 Agent 上报 MCC / MNC";
      }
    }

    const box = $("#egress-active-target");
    if (box) {
      const outbound = target.outbound || "direct";
      const cls = outbound === "block" ? "eg-block" : outbound === "direct" ? "eg-direct" : "eg-proxy";
      box.className = `eg-node eg-node-target ${cls}`;
      box.querySelector(".eg-node-value").textContent = state.egress.label || "—";
    }

    const detail = $("#egress-active-detail");
    if (detail) {
      const follow = target.plmn && target.outbound && target.outbound.startsWith("socks-")
        ? `自动跟随 ${slotName(target.slot_index)} (${target.plmn}) → ` : "";
      detail.textContent = cfg.enabled
        ? `${follow}${target.detail || ""}`
        : "出口网关未启用：手机的流量仍走原来的家庭网络直连。启用后才会接管这台手机。";
    }

    // quick mode switch (block mode is surfaced as a chip, not a button)
    $("#egress-mode-auto") && $("#egress-mode-auto").classList.toggle("active", cfg.mode === "auto");
    $("#egress-mode-manual") && $("#egress-mode-manual").classList.toggle("active", cfg.mode === "manual");
    $("#egress-mode-direct") && $("#egress-mode-direct").classList.toggle("active", cfg.mode === "direct");
    const wrap = $("#egress-mode-manual-wrap");
    if (wrap) wrap.classList.toggle("hidden", cfg.mode !== "manual");
    const sel = $("#egress-manual-proxy");
    if (sel) {
      const proxis = state.egress.proxies || [];
      sel.innerHTML = proxis.length
        ? proxis.map((p) => `<option value="${p.id}" ${Number(p.id) === Number(cfg.manual_proxy_id) ? "selected" : ""}>${esc(p.name)} · ${esc(p.host)}:${p.port}${p.enabled ? "" : "（已停用）"}</option>`).join("")
        : `<option value="">（请先添加 SOCKS5 节点）</option>`;
    }

    const chips = $("#egress-active-chips");
    if (chips) {
      const out = [];
      if (cfg.mode === "block") out.push(`<span class="chip danger">手动阻断（Fail-Closed）</span>`);
      if (!cfg.enabled) out.push(`<span class="chip off">网关未启用</span>`);
      out.push(`<span class="chip">模式 ${egModeLabel(cfg.mode)}</span>`);
      out.push(`<span class="chip">入站 ${cfg.inbound_mode === "tun" ? "TUN" : `TPROXY :${cfg.tproxy_port}`}</span>`);
      if (cfg.default_action === "block") out.push(`<span class="chip danger">未匹配卡默认阻断</span>`);
      if (target.fail_closed && target.outbound === "block") {
        out.push(`<span class="chip danger">Fail-Closed 已阻断</span>`);
      }
      if (state.egress.status && state.egress.status.config_written_at) {
        out.push(`<span class="chip">配置已写入 ${esc(fmtTime(state.egress.status.config_written_at))}</span>`);
      }
      chips.innerHTML = out.join("");
    }
    const written = $("#egress-written-at");
    if (written) {
      const path = state.egress.status ? state.egress.status.config_output_path : "";
      written.innerHTML = path
        ? `配置文件：<code>${esc(path)}</code> —— 把它挂给 <code>egress</code> sidecar（<code>docker compose --profile egress up -d</code>）即可生效。`
        : "";
    }
  }

  /** SOCKS5 node pool: one card per PassWall listener, actions pinned bottom. */
  function renderEgressProxies() {
    const root = $("#egress-proxies");
    if (!root) return;
    const proxis = state.egress.proxies || [];
    const cfg = state.egress.config || {};
    const target = state.egress.target || {};
    if (!proxis.length) {
      root.innerHTML = `<div class="empty">还没有 SOCKS5 节点，点击右上角「＋ 添加 SOCKS5 节点」开始。</div>`;
      return;
    }
    root.innerHTML = proxis.map((p) => {
      const active = target.outbound === `socks-${p.id}`;
      const udpDetail = p.last_probe_detail
        ? `<div class="eg-probe-detail">${esc(p.last_probe_detail)}</div>` : "";
      return `
        <div class="row-item ka-item eg-item eg-proxy-card ${p.enabled ? "" : "eg-disabled"}"
             data-id="${p.id}" id="egress-proxy-${p.id}">
          <div class="row-main eg-main">
            <div class="eg-head">
              <span class="eg-name">${esc(p.name)}</span>
              ${p.region ? `<span class="chip">${esc(p.region)}</span>` : ""}
              ${p.enabled ? "" : `<span class="chip off">已停用</span>`}
              ${active ? `<span class="eg-badge active">当前出口</span>` : ""}
            </div>
            <div class="eg-addr">${esc(p.host)}:${p.port}</div>
            <div class="eg-badge-line">${egUdpBadge(p)}</div>
            ${udpDetail}
          </div>
          <div class="row-actions">
            <button class="btn btn-ghost btn-sm eg-proxy-probe" data-id="${p.id}" type="button">UDP 探活</button>
            <button class="btn btn-primary btn-sm eg-proxy-use" data-id="${p.id}" type="button">设为当前出口</button>
            <button class="btn btn-ghost btn-sm eg-proxy-edit" data-id="${p.id}" type="button">编辑</button>
            <button class="btn btn-danger btn-sm eg-proxy-del" data-id="${p.id}" type="button">删除</button>
          </div>
        </div>`;
    }).join("");
  }

  /** Current SIM(s) and whether a rule matches. */
  function renderEgressMatches() {
    const root = $("#egress-matches");
    if (!root) return;
    const matches = state.egress.matches || [];
    if (!matches.length) {
      root.innerHTML = "";
      return;
    }
    root.innerHTML = matches.map((m) => {
      const vowifi = m.is_vowifi || String(m.network_type || "").toUpperCase() === "IWLAN";
      const action = m.matched
        ? `<span class="chip ok">已命中规则「${esc(m.rule_name || "")}」</span>`
        : `<button class="btn btn-primary btn-sm eg-quick-rule" type="button" data-slot="${esc(m.slot_index ?? 0)}"
                   data-mcc="${esc(m.mcc)}" data-mnc="${esc(m.mnc)}">一键为当前卡建规则</button>`;
      const proxyBits = m.matched
        ? `<span class="chip">${esc(m.proxy_name || "未绑定节点")}${m.proxy_address ? ` · ${esc(m.proxy_address)}` : ""}</span>`
        : "";
      return `
        <div class="egress-match ${m.matched ? "matched" : ""}">
          <div class="eg-main">
            <div class="row-title">
              <span class="chip">${esc(slotName(m.slot_index))}</span>
              <span class="eg-plmn">${esc(m.plmn)}</span>
              ${esc(m.carrier_label || m.carrier || "未知运营商")}
              <span class="chip ${vowifi ? "vowifi" : "off"}">${vowifi ? "VoWiFi (IWLAN)" : String(m.network_type || "未知网络")}</span>
            </div>
            <div class="eg-domain">${esc(m.epdg_domain || "无法计算 ePDG（缺少 MCC/MNC）")}</div>
            <div class="chip-row">${action}${proxyBits}</div>
          </div>
        </div>`;
    }).join("");
  }

  /** Per-SIM rules: PLMN → SOCKS5 node, Fail-Closed, auto-follow. */
  function renderEgressRules() {
    const root = $("#egress-rules");
    if (!root) return;
    const rules = state.egress.rules || [];
    if (!rules.length) {
      root.innerHTML = `<div class="empty">暂无出口规则。可以为当前卡一键建规则，或从海外卡预设快速填充。</div>`;
      return;
    }
    root.innerHTML = rules.map((r) => {
      const domain = egDomainOf(r);
      const proxy = egProxy(r.proxy_id);
      const targetBits = r.proxy_id
        ? `<div class="eg-rule-target"><span class="eg-addr">${esc(egProxyLabel(r.proxy_id))}</span>${egUdpBadge(proxy)}</div>`
        : `<div class="eg-rule-target"><span class="muted">未绑定节点</span>${r.fail_closed
            ? `<span class="eg-badge bad">Fail-Closed 阻断</span>` : `<span class="eg-badge unknown">直连</span>`}</div>`;
      return `
        <div class="row-item ka-item eg-item eg-rule-card ${r.enabled ? "" : "eg-disabled"}" data-id="${r.id}">
          <div class="row-main eg-main">
            <div class="eg-head">
              <span class="eg-plmn">${esc(r.plmn || `${r.mcc}-${r.mnc}`)}</span>
              <span class="eg-name">${esc(r.name)}</span>
              ${r.enabled ? "" : `<span class="chip off">已停用</span>`}
              ${r.fail_closed ? `<span class="eg-badge eg-fail-closed" title="节点 UDP 不通时阻断，不回落直连">Fail-Closed</span>` : ""}
              ${r.auto_switch ? `<span class="chip">自动跟卡</span>` : `<span class="chip off">不跟卡</span>`}
            </div>
            ${targetBits}
            <div class="eg-domain">${esc(domain || "无法计算 ePDG 域名")}</div>
            ${r.iccid ? `<div class="row-sub">ICCID ${esc(maskIccid(r.iccid))}</div>` : ""}
          </div>
          <div class="row-actions">
            <button class="btn btn-ghost btn-sm eg-rule-probe" data-id="${r.id}" type="button">ePDG 探活</button>
            <button class="btn btn-ghost btn-sm eg-edit" data-id="${r.id}" type="button">编辑</button>
            <button class="btn btn-danger btn-sm eg-del" data-id="${r.id}" type="button">删除</button>
          </div>
        </div>`;
    }).join("");
  }

  /** Bypass switches + custom lists + DNS. */
  function renderEgressBypass() {
    const cfg = state.egress.config || {};
    const set = (id, value) => { const el = $(id); if (el && document.activeElement !== el) el.value = value; };
    const check = (id, value) => { const el = $(id); if (el) el.checked = !!value; };
    check("#egress-bypass-china", cfg.bypass_china);
    check("#egress-bypass-google", cfg.bypass_google);
    check("#egress-bypass-xiaomi-apple", cfg.bypass_xiaomi_apple);
    set("#egress-custom-domains", (cfg.custom_bypass_domains || []).join("\n"));
    set("#egress-custom-cidrs", (cfg.custom_bypass_cidrs || []).join("\n"));
    set("#egress-lan-dns", cfg.lan_dns || "");
    set("#egress-remote-dns", cfg.remote_dns || "");
  }

  // ------------------------------------------------------------- actions
  async function egSaveConfig(patch, message) {
    await api("/api/v1/egress/config", { method: "POST", body: patch });
    if (message) toast(message, "ok");
    await loadEgress({ quiet: true });
  }

  $("#egress-mode-seg") && $("#egress-mode-seg").addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".seg-item");
    if (!btn) return;
    const mode = btn.dataset.mode;
    if (mode === (state.egress.config || {}).mode) return;
    try {
      const cfg = state.egress.config || {};
      const patch = { mode };
      if (mode === "manual" && !cfg.manual_proxy_id && (state.egress.proxies || []).length) {
        patch.manual_proxy_id = state.egress.proxies[0].id;
      }
      await egSaveConfig(patch, `出口模式：${egModeLabel(mode)}`);
    } catch (e) { toast(e.message, "error"); }
  });

  $("#egress-manual-proxy") && $("#egress-manual-proxy").addEventListener("change", async (ev) => {
    const id = Number(ev.target.value);
    if (!id) return;
    try { await egSaveConfig({ mode: "manual", manual_proxy_id: id }, "已切换到手动出口节点"); }
    catch (e) { toast(e.message, "error"); }
  });

  $("#egress-apply") && $("#egress-apply").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    setBusy(btn, true, "应用中…");
    try {
      const res = await api("/api/v1/egress/apply", { method: "POST" });
      toast(`✅ 配置已写入（${res.meta && res.meta.label ? res.meta.label : "已更新"}）`, "ok", 6000);
      await loadEgress({ quiet: true });
    } catch (e) { toast(e.message, "error"); }
    finally { setBusy(btn, false); }
  });

  $("#egress-bypass-save") && $("#egress-bypass-save").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    setBusy(btn, true, "保存中…");
    try {
      const list = (sel) => ($(sel).value || "").split(/\r?\n/).map((v) => v.trim()).filter(Boolean);
      await egSaveConfig({
        bypass_china: $("#egress-bypass-china").checked,
        bypass_google: $("#egress-bypass-google").checked,
        bypass_xiaomi_apple: $("#egress-bypass-xiaomi-apple").checked,
        custom_bypass_domains: list("#egress-custom-domains"),
        custom_bypass_cidrs: list("#egress-custom-cidrs"),
        lan_dns: $("#egress-lan-dns").value.trim(),
        remote_dns: $("#egress-remote-dns").value.trim(),
      }, "黑名单已保存，配置已重新生成");
    } catch (e) { toast(e.message, "error"); }
    finally { setBusy(btn, false); }
  });

  // ---- SOCKS5 node dialog ------------------------------------------------
  function openEgressProxyModal(existing) {
    const p = existing || null;
    openModal({
      title: p ? "编辑 SOCKS5 节点" : "添加 PassWall SOCKS5 节点",
      fields: [
        { type: "html", className: "form-note", html: "在 OpenWrt <strong>PassWall</strong> 里为这个国家节点开一个 Socks 监听，并<strong>勾选 UDP</strong>（IKEv2 需要 UDP 500/4500）。" },
        { type: "grid", fields: [
          { name: "name", label: "名称", type: "text", placeholder: "香港 HK", value: p ? p.name : "", required: true },
          { name: "region", label: "地区标签（可选）", type: "text", placeholder: "HK", value: p ? p.region : "" },
        ] },
        { type: "grid", fields: [
          { name: "host", label: "Host", type: "text", placeholder: "192.168.1.10", value: p ? p.host : "192.168.1.10", required: true },
          { name: "port", label: "Port", type: "text", placeholder: "1081", value: p ? String(p.port) : "1081", required: true },
        ] },
        { type: "grid", fields: [
          { name: "username", label: "账号（可留空）", type: "text", value: p ? p.username : "", autocomplete: "off" },
          { name: "password", label: "密码（可留空）", type: "text", value: p ? (p.password_set ? p.password : "") : "", autocomplete: "off" },
        ] },
        { name: "enabled", label: "启用该节点", type: "checkbox", checked: p ? p.enabled : true },
      ],
      submitLabel: p ? "保存" : "添加",
      onSubmit: async (payload) => {
        const body = {
          name: String(payload.name || "").trim(),
          region: String(payload.region || "").trim(),
          host: String(payload.host || "").trim(),
          port: Number(payload.port),
          username: String(payload.username || "").trim(),
          password: String(payload.password || ""),
          enabled: !!payload.enabled,
        };
        if (!body.name) throw new Error("请填写节点名称");
        if (!body.host) throw new Error("请填写 Host");
        if (!Number.isFinite(body.port) || body.port < 1 || body.port > 65535) throw new Error("端口必须是 1–65535");
        if (p) {
          await api(`/api/v1/egress/proxies/${p.id}`, { method: "PATCH", body });
          toast("SOCKS5 节点已更新", "ok");
        } else {
          await api("/api/v1/egress/proxies", { method: "POST", body });
          toast("SOCKS5 节点已添加，建议立刻做一次 UDP 探活", "ok");
        }
        await loadEgress({ quiet: true });
      },
    });
  }

  $("#egress-proxy-open") && $("#egress-proxy-open").addEventListener("click", () => openEgressProxyModal(null));

  // ---- per-SIM rule dialog ----------------------------------------------
  function openEgressRuleModal(existing, presetSeed = null) {
    const r = existing || null;
    const seed = presetSeed || null;
    const mccVal = r ? r.mcc : (seed ? seed.mcc : "");
    const mncVal = r ? r.mnc : (seed ? seed.mnc : "");
    const presetOptions = [
      { value: "", label: "手动填写 / 不套用预设" },
      ...((state.egress.presets || []).map((p) => ({ value: p.plmn, label: `${p.label} · ${p.plmn}` }))),
    ];
    const proxis = state.egress.proxies || [];
    const proxyOptions = [
      { value: "", label: "（不绑定节点 → 直连 / Fail-Closed 阻断）" },
      ...proxis.map((p) => ({ value: String(p.id), label: `${p.name} · ${p.host}:${p.port}${p.enabled ? "" : "（已停用）"}` })),
    ];
    const fields = [];
    if (!r) {
      fields.push({ name: "preset", label: "海外卡预设（自动填 MCC / MNC）", type: "select", options: presetOptions });
    }
    fields.push({ type: "grid", fields: [
      { name: "mcc", label: "MCC（3 位）", type: "text", placeholder: "454", value: mccVal, required: true },
      { name: "mnc", label: "MNC（2–3 位，保留前导 0）", type: "text", placeholder: "00", value: mncVal, required: true },
    ] });
    fields.push({ type: "html", className: "form-note", html: `自动计算的 ePDG 域名：<code class="eg-domain" id="egress-rule-preview">${esc(egEpdgPreview(mccVal, mncVal, r ? r.epdg_override : "")) || "（填写 MCC / MNC 后显示）"}</code>` });
    fields.push({ name: "name", label: "规则名称", type: "text", placeholder: "例如 Lucky HK", value: r ? r.name : (seed ? seed.label : "") });
    fields.push({ name: "proxy_id", label: "出口节点（PassWall SOCKS5）", type: "select", options: proxyOptions, value: r && r.proxy_id ? String(r.proxy_id) : "" });
    fields.push({ type: "grid", fields: [
      { name: "auto_switch", label: "切换到此卡时自动跟卡", type: "checkbox", checked: r ? r.auto_switch : true },
      { name: "enabled", label: "启用该规则", type: "checkbox", checked: r ? r.enabled : true },
    ] });
    fields.push({ name: "fail_closed", label: "Fail-Closed：节点 UDP 探活失败时阻断（防止 VoWiFi 泄漏到错误国家）", type: "checkbox", checked: r ? r.fail_closed : true });
    fields.push({ name: "epdg_override", label: "自定义 ePDG 域名（可选，留空自动推导）", type: "text", placeholder: "epdg.example.com", value: r ? (r.epdg_override || "") : "" });
    fields.push({ name: "iccid", label: "绑定 ICCID（可选，多卡同 PLMN 时精确匹配）", type: "text", placeholder: "8901…", value: r ? (r.iccid || "") : "" });

    openModal({
      title: r ? "编辑出口规则" : "新增出口规则",
      fields,
      submitLabel: r ? "保存" : "创建",
      onSubmit: async (payload) => {
        const proxyId = payload.proxy_id ? Number(payload.proxy_id) : null;
        const body = {
          name: String(payload.name || "").trim(),
          enabled: !!payload.enabled,
          mcc: String(payload.mcc || "").trim(),
          mnc: String(payload.mnc || "").trim(),
          iccid: payload.iccid || null,
          epdg_override: payload.epdg_override || null,
          proxy_id: proxyId,
          fail_closed: !!payload.fail_closed,
          auto_switch: !!payload.auto_switch,
        };
        if (r) {
          delete body.mcc;
          delete body.mnc;
          await api(`/api/v1/egress/rules/${r.id}`, { method: "PATCH", body });
          toast("出口规则已更新", "ok");
        } else {
          await api("/api/v1/egress/rules", { method: "POST", body });
          toast("出口规则已创建", "ok");
        }
        await loadEgress({ quiet: true });
      },
    });

    // live ePDG preview + preset quick fill
    const form = $("#modal-body");
    const mccEl = form.querySelector('[data-name="mcc"]');
    const mncEl = form.querySelector('[data-name="mnc"]');
    const ovEl = form.querySelector('[data-name="epdg_override"]');
    const nameEl = form.querySelector('[data-name="name"]');
    const preview = $("#egress-rule-preview");
    const refreshPreview = () => {
      const text = egEpdgPreview(mccEl.value, mncEl.value, ovEl ? ovEl.value : "");
      if (preview) preview.textContent = text || "（填写 MCC / MNC 后显示）";
    };
    mccEl.addEventListener("input", refreshPreview);
    mncEl.addEventListener("input", refreshPreview);
    if (ovEl) ovEl.addEventListener("input", refreshPreview);
    const presetEl = form.querySelector('[data-name="preset"]');
    if (presetEl) presetEl.addEventListener("change", () => {
      const p = egPreset(presetEl.value);
      if (!p) { refreshPreview(); return; }
      mccEl.value = p.mcc;
      mncEl.value = p.mnc;
      if (nameEl && !nameEl.value.trim()) nameEl.value = p.label;
      refreshPreview();
    });
    refreshPreview();
  }

  $("#egress-rule-open") && $("#egress-rule-open").addEventListener("click", () => openEgressRuleModal(null));

  // ---- event delegation for both grids + the SIM strip -------------------
  document.addEventListener("click", async (ev) => {
    const quick = ev.target.closest(".eg-quick-rule");
    if (quick) {
      const plmn = `${quick.dataset.mcc}-${quick.dataset.mnc}`;
      const preset = egPreset(plmn) || { mcc: quick.dataset.mcc, mnc: quick.dataset.mnc, label: "" };
      openEgressRuleModal(null, preset);
      return;
    }

    // ---- SOCKS5 nodes ---------------------------------------------------
    const probeBtn = ev.target.closest(".eg-proxy-probe");
    if (probeBtn) {
      setBusy(probeBtn, true, "探活中…");
      try {
        const res = await api(`/api/v1/egress/proxies/${probeBtn.dataset.id}/probe`, { method: "POST" });
        toast(res.ok
          ? `✅ ${res.result.detail || "TCP + UDP 正常"}`
          : `✗ ${res.result.detail || res.result.error || "探活失败"}`,
          res.ok ? "ok" : "error", 8000);
        await loadEgress({ quiet: true });
      } catch (e) { toast(e.message, "error"); }
      finally { setBusy(probeBtn, false); }
      return;
    }
    const useBtn = ev.target.closest(".eg-proxy-use");
    if (useBtn) {
      setBusy(useBtn, true, "切换中…");
      try {
        await egSaveConfig({ mode: "manual", manual_proxy_id: Number(useBtn.dataset.id) }, "已设为当前出口节点");
      } catch (e) { toast(e.message, "error"); }
      finally { setBusy(useBtn, false); }
      return;
    }
    const proxyEdit = ev.target.closest(".eg-proxy-edit");
    if (proxyEdit) {
      const proxy = egProxy(proxyEdit.dataset.id);
      if (proxy) openEgressProxyModal(proxy);
      return;
    }
    const proxyDel = ev.target.closest(".eg-proxy-del");
    if (proxyDel) {
      const proxy = egProxy(proxyDel.dataset.id);
      if (!proxy) return;
      if (!confirm(`删除 SOCKS5 节点「${proxy.name}」？绑定它的规则会自动解绑。`)) return;
      setBusy(proxyDel, true, "删除中…");
      try {
        await api(`/api/v1/egress/proxies/${proxy.id}`, { method: "DELETE" });
        toast("SOCKS5 节点已删除", "ok");
        await loadEgress({ quiet: true });
      } catch (e) { toast(e.message, "error"); }
      finally { setBusy(proxyDel, false); }
      return;
    }

    // ---- per-SIM rules --------------------------------------------------
    const ruleProbe = ev.target.closest(".eg-rule-probe");
    if (ruleProbe) {
      setBusy(ruleProbe, true, "探活中…");
      try {
        const res = await api(`/api/v1/egress/rules/${ruleProbe.dataset.id}/probe`, { method: "POST" });
        const warns = (res.warnings || []).join("；");
        toast(res.ok ? "✅ ePDG DNS + UDP 4500 正常" : `✗ ${warns || res.error || "探活未通过"}`,
          res.ok ? "ok" : "error", 8000);
        await loadEgress({ quiet: true });
      } catch (e) { toast(e.message, "error"); }
      finally { setBusy(ruleProbe, false); }
      return;
    }
    const editBtn = ev.target.closest(".eg-edit");
    if (editBtn) {
      const rule = (state.egress.rules || []).find((r) => String(r.id) === String(editBtn.dataset.id));
      if (rule) openEgressRuleModal(rule);
      return;
    }
    const delBtn = ev.target.closest(".eg-del");
    if (delBtn) {
      const rule = (state.egress.rules || []).find((r) => String(r.id) === String(delBtn.dataset.id));
      if (!rule) return;
      if (!confirm(`删除出口规则「${rule.name}」（${rule.plmn}）？`)) return;
      setBusy(delBtn, true, "删除中…");
      try {
        await api(`/api/v1/egress/rules/${rule.id}`, { method: "DELETE" });
        toast("出口规则已删除", "ok");
        await loadEgress({ quiet: true });
      } catch (e) { toast(e.message, "error"); }
      finally { setBusy(delBtn, false); }
    }
  });

  // ---- export dialog -----------------------------------------------------
  let egExportFmt = "sing-box";
  const EG_EXPORT_FMTS = {
    "sing-box": "sing-box 透明网关配置 (JSON)",
    passwall: "PassWall 分流域名清单",
  };

  async function renderEgressExport(fmt) {
    const pre = $("#egress-export-preview");
    if (!pre) return;
    pre.value = "生成中…";
    try {
      const res = await fetch(`/api/v1/egress/export?format=${encodeURIComponent(fmt)}`, { credentials: "same-origin" });
      if (res.status === 401) { showLogin(); return; }
      pre.value = await res.text();
    } catch (e) {
      pre.value = `生成失败：${e.message}`;
    }
  }

  function openEgressExportModal(fmt = "sing-box") {
    egExportFmt = fmt;
    const note = fmt === "passwall"
      ? "把列出的 ePDG 域名逐行粘贴到 PassWall → 分流 → 域名列表。注意：节点必须支持 UDP 且关闭 Fake-IP，否则 IKEv2 无法注册。"
      : "这是服务器自动生成、并已原子写入 <code>/data/egress/sing-box.json</code> 的配置：零 Fake-IP、局域网直连、其余流量走当前 SIM 的 PassWall SOCKS5（<code>route.final</code>），Fail-Closed 时使用 <code>action: reject</code>。";
    openModal({
      title: "查看 / 导出 VoWiFi 出口配置",
      fields: [
        { type: "html", className: "form-note", html: note },
        { type: "html", className: "", html: `
          <div class="section-actions" style="margin-bottom:10px">
            <button class="btn btn-primary btn-sm eg-fmt" type="button" data-fmt="sing-box">${EG_EXPORT_FMTS["sing-box"]}</button>
            <button class="btn btn-ghost btn-sm eg-fmt" type="button" data-fmt="passwall">${EG_EXPORT_FMTS.passwall}</button>
            <button class="btn btn-ghost btn-sm" id="egress-export-copy" type="button">一键复制</button>
          </div>
          <label class="field"><span>配置预览</span>
            <textarea class="input textarea eg-export-preview" id="egress-export-preview" readonly spellcheck="false"></textarea>
          </label>` },
      ],
      submitLabel: "关闭",
      onSubmit: async () => true,
    });
    const mark = () => $$(".eg-fmt").forEach((b) => {
      const on = b.dataset.fmt === egExportFmt;
      b.className = `btn btn-sm eg-fmt ${on ? "btn-primary" : "btn-ghost"}`;
    });
    $$(".eg-fmt").forEach((b) => b.addEventListener("click", () => {
      egExportFmt = b.dataset.fmt;
      mark();
      renderEgressExport(egExportFmt);
    }));
    const copyBtn = $("#egress-export-copy");
    if (copyBtn) copyBtn.addEventListener("click", () => {
      const pre = $("#egress-export-preview");
      copyText(pre ? pre.value : "");
    });
    mark();
    renderEgressExport(egExportFmt);
  }

  $("#egress-export") && $("#egress-export").addEventListener("click", () => openEgressExportModal("sing-box"));
  $("#egress-passwall-export") && $("#egress-passwall-export").addEventListener("click", () => openEgressExportModal("passwall"));

  // ------------------------------------------------------------- audit
  async function loadAudit() {
    const cat = $("#audit-category").value;
    try {
      const data = await api(`/api/v1/audit?limit=150${cat ? `&category=${cat}` : ""}`);
      state.audit = data.events || [];
      renderAudit();
    } catch (e) { toast(e.message, "error"); }
  }

  const CAT_LABELS = { esim: "eSIM", sms: "短信", call: "通话", egress: "VoWiFi 出口", agent: "手机端", keepalive: "保号", notification: "通知", auth: "登录" };
  function renderAudit() {
    const root = $("#audit-list");
    if (!state.audit.length) { root.innerHTML = `<div class="empty">暂无记录</div>`; return; }
    root.innerHTML = state.audit.map((e) => {
      let detail = e.detail;
      try { const parsed = JSON.parse(e.detail); if (Array.isArray(parsed)) detail = parsed.join(" → "); } catch { /* plain */ }
      return `
        <div class="tl-item">
          <div class="tl-time">${esc(fmtTime(e.ts))}</div>
          <div class="tl-main">
            <div class="tl-title">
              <span class="cat-tag cat-${esc(e.category)}">${esc(CAT_LABELS[e.category] || e.category)}</span>
              ${esc(e.action)}
              <span class="chip ${e.status === "ok" ? "ok" : "danger"}">${e.status === "ok" ? "成功" : "失败"}</span>
              ${e.iccid ? `<span class="chip">${esc(maskIccid(e.iccid))}</span>` : ""}
              ${e.slot_index != null ? `<span class="chip">SIM${Number(e.slot_index) + 1}</span>` : ""}
            </div>
            <div class="tl-detail">${esc(e.message || "")}</div>
            ${detail ? `<div class="tl-detail">${esc(detail)}</div>` : ""}
          </div>
        </div>`;
    }).join("");
  }
  $("#audit-refresh").addEventListener("click", loadAudit);
  $("#audit-category").addEventListener("change", loadAudit);

  // ------------------------------------------------------------- modal
  function renderFields(fields, values) {
    return fields.map((f) => {
      const v = values[f.name] ?? f.value ?? "";
      const req = f.required ? "required" : "";
      const ph = f.placeholder ? `placeholder="${esc(f.placeholder)}"` : "";
      const common = `data-name="${esc(f.name)}" ${req}`;
      if (f.type === "select") {
        return `<label class="field"><span>${esc(f.label)}</span>
          <select class="input select" ${common} ${f.onChange ? "data-onchange=1" : ""}>
            ${f.options.map((o) => `<option value="${esc(o.value)}" ${String(o.value) === String(v) ? "selected" : ""}>${esc(o.label)}</option>`).join("")}
          </select></label>`;
      }
      if (f.type === "textarea") {
        return `<label class="field"><span>${esc(f.label)}</span>
          <textarea class="input textarea" ${common} ${ph} rows="${Number(f.rows) || 5}" ${f.maxlength ? `maxlength="${f.maxlength}"` : ""}>${esc(v)}</textarea>
          ${f.hint ? `<span class="field-hint">${esc(f.hint)}</span>` : ""}</label>`;
      }
      if (f.type === "multicheck") {
        // checkbox group; an empty selection is sent as "all" by `collect`
        const chosen = new Set((Array.isArray(v) ? v : v === "" || v == null ? [] : [v]).map(String));
        const boxes = (f.options || []).map((o) => `
          <label class="check-row"><input type="checkbox" data-group="${esc(f.name)}" value="${esc(o.value)}" ${chosen.has(String(o.value)) ? "checked" : ""}/>${esc(o.label)}</label>`).join("");
        return `<div class="field"><span>${esc(f.label)}</span>
          <div class="multicheck" data-name="${esc(f.name)}">${boxes || `<span class="muted">暂无可用选项</span>`}</div>
          ${f.hint ? `<span class="field-hint">${esc(f.hint)}</span>` : ""}</div>`;
      }
      if (f.type === "number") {
        return `<label class="field"><span>${esc(f.label)}</span>
          <input class="input" type="number" ${common} value="${esc(v)}" ${f.min != null ? `min="${f.min}"` : ""}/></label>`;
      }
      if (f.type === "checkbox") {
        return `<label class="check-row"><input type="checkbox" data-name="${esc(f.name)}" ${(values[f.name] ?? f.checked) ? "checked" : ""}/>${esc(f.label)}</label>`;
      }
      if (f.type === "note") return `<div class="form-note">${esc(f.text)}</div>`;
      if (f.type === "grid") return `<div class="form-grid">${renderFields(f.fields, values)}</div>`;
      if (f.type === "html") return `<div class="${esc(f.className || "")}">${f.html}</div>`;
      return `<label class="field"><span>${esc(f.label)}</span>
        <input class="input" type="${f.type === "password" ? "password" : "text"}" ${common} ${ph} value="${esc(v)}" ${f.maxlength ? `maxlength="${f.maxlength}"` : ""}/></label>`;
    }).join("");
  }

  let modalHandler = { onSubmit: null, collect: null, onClose: null };
  let modalBusy = false;

  function openModal({ title, fields, onSubmit, submitLabel = "确定", collect = null, onClose = null }) {
    modalBusy = false;
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = renderFields(fields, {});
    $("#modal-error").textContent = "";
    $("#modal-submit").textContent = submitLabel;
    $("#modal-cancel").disabled = false;
    $("#modal-close").disabled = false;
    $("#modal-backdrop").classList.remove("hidden");
    document.body.classList.add("modal-open");
    const form = $("#modal-form");
    // wire dynamic select handlers
    fields.filter((f) => f.type === "select" && f.onChange).forEach(() => {});
    $$("#modal-body select[data-onchange]", form).forEach((sel) => {
      const spec = fields.find((f) => f.name === sel.dataset.name);
      if (spec && spec.onChange) sel.addEventListener("change", () => spec.onChange(sel.value));
    });
    modalHandler = { onSubmit, collect, onClose };
    const first = $("#modal-body input, #modal-body select");
    if (first) setTimeout(() => first.focus(), 60);
  }

  function closeModal({ force = false, submitted = false } = {}) {
    if (modalBusy && !force) {
      // a submit is in flight (e.g. downloading an eSIM): closing now would
      // hide the progress and re-enable the button underneath
      toast("操作进行中，请等待完成…", "info", 2500);
      return;
    }
    if (!submitted && modalHandler && typeof modalHandler.onClose === "function") {
      try { modalHandler.onClose(); } catch { /* ignore */ }
    }
    modalBusy = false;
    $("#modal-backdrop").classList.add("hidden");
    $("#modal-body").innerHTML = "";
    $("#modal-error").textContent = "";
    document.body.classList.remove("modal-open");
    modalHandler = { onSubmit: null, collect: null, onClose: null };
    $("#modal-cancel").disabled = false;
    $("#modal-close").disabled = false;
  }

  function readForm() {
    const values = {};
    $$("#modal-body [data-name]").forEach((el) => {
      // multicheck groups live on the wrapper (data-name) and collect children
      if (el.classList && el.classList.contains("multicheck")) {
        values[el.dataset.name] = $$("input[type=checkbox]:checked", el).map((c) => c.value);
        return;
      }
      if (el.dataset.group) return; // a box inside a group, already collected
      values[el.dataset.name] = el.type === "checkbox" ? el.checked : el.value;
    });
    return values;
  }

  $("#modal-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (modalBusy || !modalHandler.onSubmit) return;
    const values = readForm();
    const payload = modalHandler.collect ? modalHandler.collect(values) : values;
    const btn = $("#modal-submit");
    modalBusy = true;
    $("#modal-cancel").disabled = true;
    $("#modal-close").disabled = true;
    setBusy(btn, true, "提交中…");
    $("#modal-error").textContent = "";
    try {
      const result = await modalHandler.onSubmit(payload, values);
      if (result === false) return; // handler wants the modal to stay open
      modalBusy = false;
      closeModal({ force: true, submitted: true });
    } catch (e) {
      $("#modal-error").textContent = e.message || "操作失败";
    } finally {
      modalBusy = false;
      $("#modal-cancel").disabled = false;
      $("#modal-close").disabled = false;
      setBusy(btn, false);
    }
  });
  $("#modal-close").addEventListener("click", () => closeModal());
  $("#modal-cancel").addEventListener("click", () => closeModal());
  $("#modal-backdrop").addEventListener("click", (ev) => { if (ev.target === $("#modal-backdrop")) closeModal(); });
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if ($("#modal-backdrop").classList.contains("hidden")) return;
    // Escape is ignored while a submit is in flight (no half-closed dialogs)
    closeModal();
  });

  // ------------------------------------------------------------- go
  state.smsBackfillCursor = loadSmsBackfillCursor();
  updateBackfillButtonHint();
  boot();
  const hash = (location.hash || "").replace("#", "");
  if (["overview", "esim", "sms", "calls", "egress", "automation", "audit"].includes(hash)) setTimeout(() => switchTab(hash), 0);
})();
