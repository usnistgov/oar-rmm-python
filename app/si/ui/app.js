(function () {
  "use strict";

  // The admin key lives only in this closure: never in storage, cookies or the URL.
  const BASE = location.pathname.replace(/\/ui(\/.*)?$/, "");
  const IDLE_MS = 15 * 60 * 1000;
  const REFRESH_MS = 15 * 1000;
  const app = document.getElementById("app");
  const SVGNS = "http://www.w3.org/2000/svg";

  const S = { key: null, view: "overview", window: "24h", token: 0, idle: null, refresh: null, toast: null, status: null };
  const logsState = { fallback: "", q: "", prompt: "", zero: "", cache: "", since: "", until: "", client: "", items: [], cursor: null };

  const OUTCOMES = {
    none: "Understood", disabled: "Switched off", rate_limited: "Rate limited", budget_exceeded: "Over budget",
    llm_unavailable: "Model unavailable", invalid_json: "Not understood", no_results: "No matches",
  };
  const OFF_REASONS = {
    env_disabled: "Turned off in the environment (SI_ENABLED).",
    ip_hash_salt_missing: "IP_HASH_SALT is not configured.",
    control_state_unreadable: "The control state could not be read, so search is held off for safety.",
  };
  const LIMITS = [
    ["rate_limit_per_min", "Requests per client, per minute"],
    ["refine_rate_limit_per_min", "Paging and filter clicks per client, per minute"],
    ["global_rate_limit_per_min", "Requests overall, per minute"],
    ["max_query_length", "Maximum query length"],
    ["daily_token_budget", "Daily token budget"],
    ["daily_cost_budget_usd", "Daily cost budget (USD)"],
    ["monthly_token_budget", "Monthly token budget"],
    ["monthly_cost_budget_usd", "Monthly cost budget (USD)"],
    ["breaker_error_rate_pct", "Breaker: error rate (%)"],
    ["breaker_window_minutes", "Breaker: window (minutes)"],
    ["breaker_min_samples", "Breaker: minimum calls"],
    ["breaker_rate_anomaly_rpm", "Breaker: request-rate ceiling (per minute)"],
    ["breaker_trip_on_budget", "Switch off when a budget runs out"],
  ];
  const TABS = [["overview", "Overview"], ["logs", "Logs"], ["blocklist", "Blocklist"], ["limits", "Limits"], ["activity", "Activity"]];

  // ---------- DOM helpers (text only, never HTML) ----------
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  function s(tag, attrs, ...kids) {
    const el = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
    for (const kid of kids) el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    return el;
  }

  // ---------- Formatting ----------
  const fmtInt = (n) => Number(n || 0).toLocaleString();
  const fmtMs = (n) => (n == null ? "–" : n >= 1000 ? (n / 1000).toFixed(1) + " s" : Math.round(n) + " ms");
  const fmtUsd = (n) => "$" + Number(n || 0).toFixed(n >= 1 ? 2 : 4);
  const pct = (n) => (Number.isFinite(n) ? Math.round(n * 100) : 0) + "%";

  function parseTime(value) {
    if (!value) return null;
    let text = String(value).replace(/(\.\d{3})\d+/, "$1");
    if (!/[zZ]$|[+-]\d\d:?\d\d$/.test(text)) text += "Z";
    const d = new Date(text);
    return isNaN(d) ? null : d;
  }
  function when(value) {
    const d = parseTime(value);
    return d ? d.toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" }) : "–";
  }
  function ago(value) {
    const d = parseTime(value);
    if (!d) return "";
    const sec = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
    if (sec < 60) return "just now";
    if (sec < 3600) return Math.floor(sec / 60) + " min ago";
    if (sec < 86400) return Math.floor(sec / 3600) + " h ago";
    return Math.floor(sec / 86400) + " d ago";
  }
  const windowLabel = () => ({ "1h": "Last hour", "24h": "Last 24 hours", "7d": "Last 7 days" })[S.window];

  // ---------- API ----------
  class ApiError extends Error {
    constructor(status, message) { super(message); this.status = status; }
  }

  function messageOf(data, status) {
    const raw = data && (typeof data.detail === "string" ? data.detail : data.message);
    if (!raw) return "Request failed (" + status + ").";
    return String(raw).split("\n").slice(0, 2).join(" ").slice(0, 160);
  }

  async function api(path, opts) {
    const o = opts || {};
    const url = new URL(BASE + path, location.origin);
    for (const [k, v] of Object.entries(o.query || {})) if (v !== "" && v != null) url.searchParams.set(k, v);
    const headers = { "X-Admin-Key": S.key || "" };
    if (o.body) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = await fetch(url, {
        method: o.method || "GET", headers, body: o.body ? JSON.stringify(o.body) : undefined,
        cache: "no-store", credentials: "omit", redirect: "error", referrerPolicy: "no-referrer",
      });
    } catch (e) {
      throw new ApiError(0, "Could not reach the server.");
    }
    if (res.status === 401 && !o.noLock) { lock("Session ended. Enter the key again."); throw new ApiError(401, "Unauthorized"); }
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON body */ }
    if (!res.ok) throw new ApiError(res.status, messageOf(data, res.status));
    return data;
  }

  // ---------- Feedback ----------
  function toast(message) {
    if (S.toast) S.toast.remove();
    clearTimeout(toast.timer);
    S.toast = h("div", { class: "toast", role: "status" }, message);
    document.body.append(S.toast);
    toast.timer = setTimeout(() => { if (S.toast) S.toast.remove(); S.toast = null; }, 3600);
  }

  function ask(cfg) {
    return new Promise((resolve) => {
      const inputs = {};
      const fields = (cfg.fields || []).map((f) => {
        let control;
        if (f.options) {
          control = h("select", { name: f.name }, f.options.map(([v, l]) => h("option", { value: v }, l)));
        } else {
          control = h("input", { name: f.name, type: f.type || "text", placeholder: f.placeholder, required: f.required, minlength: f.minlength, maxlength: f.maxlength, autocomplete: "off", spellcheck: "false" });
        }
        inputs[f.name] = control;
        return h("label", {}, f.label, f.options ? h("span", { class: "sel" }, control) : control);
      });
      let done = false;
      const finish = (value) => { if (done) return; done = true; dlg.close(); dlg.remove(); resolve(value); };
      const form = h("form", { novalidate: true, onsubmit: (e) => {
        e.preventDefault();
        if (!form.reportValidity()) return;
        const out = {};
        for (const [k, el] of Object.entries(inputs)) out[k] = el.value.trim();
        finish(out);
      } },
        h("h2", {}, cfg.title),
        cfg.body ? h("p", { class: "sub" }, cfg.body) : null,
        fields,
        h("div", { class: "actions" },
          h("button", { type: "button", class: "btn quiet", onclick: () => finish(null) }, "Cancel"),
          h("button", { type: "submit", class: "btn" }, cfg.confirm || "Confirm")));
      const dlg = h("dialog", {}, form);
      dlg.addEventListener("cancel", (e) => { e.preventDefault(); finish(null); });
      document.body.append(dlg);
      dlg.showModal();
      const first = dlg.querySelector("input, select");
      if (first) first.focus();
    });
  }

  // ---------- Session ----------
  function bumpIdle() {
    if (!S.key) return;
    clearTimeout(S.idle);
    S.idle = setTimeout(() => lock("Locked after 15 minutes of inactivity."), IDLE_MS);
  }
  ["pointerdown", "keydown", "scroll", "touchstart"].forEach((ev) => window.addEventListener(ev, bumpIdle, { passive: true }));

  function lock(message) {
    S.key = null;
    S.token++;
    clearTimeout(S.idle);
    clearInterval(S.refresh);
    logsState.items = []; logsState.cursor = null;
    if (drawer) closeDrawer();
    S.status = null;
    renderLogin(message || "");
  }

  function renderLogin(message) {
    const input = h("input", { type: "password", name: "password", autocomplete: "current-password", placeholder: "Admin key", "aria-label": "Admin key", required: true, spellcheck: "false", autocapitalize: "off", autocorrect: "off" });
    const error = h("p", { class: "error", role: "alert" }, message);
    const button = h("button", { class: "btn", type: "submit" }, "Unlock");
    const form = h("form", { onsubmit: async (e) => {
      e.preventDefault();
      if (!input.value) return;
      button.disabled = true; error.textContent = "";
      S.key = input.value;
      try {
        S.status = await api("/status", { noLock: true });
        input.value = "";
        startSession();
      } catch (err) {
        S.key = null;
        error.textContent = ({ 401: "That key was not accepted.", 404: "The admin console is not available from here.", 429: "Too many requests. Try again shortly.", 503: "Service unavailable. Try again shortly." })[err.status] || err.message;
        input.select();
      } finally { button.disabled = false; }
    } },
      h("input", { type: "text", name: "username", value: "si-admin", autocomplete: "username", class: "sr", tabindex: "-1", "aria-hidden": "true" }),
      h("h1", {}, "Super Intelligence"),
      h("p", { class: "sub" }, ""),
      input, button, error);
    app.replaceChildren(h("div", { class: "login" }, form));
    input.focus();
  }

  // Polls the visible view; also runs the moment the tab becomes visible again,
  // because browsers throttle timers in background tabs.
  function autoRefresh() {
    if (!S.key || document.hidden || document.querySelector("dialog[open]")) return;
    if (S.view === "overview") renderView(true);
    else if (S.view === "logs") { checkNewLogs(); refreshPill(); }
    else refreshPill();
  }
  document.addEventListener("visibilitychange", autoRefresh);
  window.addEventListener("focus", autoRefresh);

  function startSession() {
    S.view = "overview";
    bumpIdle();
    clearInterval(S.refresh);
    S.refresh = setInterval(autoRefresh, REFRESH_MS);
    renderShell();
    renderView();
  }

  // ---------- Shell ----------
  let pill = null;
  let updatedEl = null;
  function markUpdated() {
    if (updatedEl) updatedEl.textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
  }
  function renderShell() {
    updatedEl = h("span", { class: "sub updated", "aria-live": "off" });
    pill = h("div", { class: "status-pill" }, h("span", { class: "dot idle" }), h("span", {}, "…"));
    const tabs = h("nav", { class: "tabs", "aria-label": "Sections" }, TABS.map(([id, label]) =>
      h("button", { class: "tab", type: "button", "data-view": id, "aria-current": id === S.view ? "page" : null, onclick: () => navigate(id) }, label)));
    app.replaceChildren(h("div", { class: "shell" },
      h("header", { class: "top" }, h("div", { class: "brand" }, "SI ", h("span", {}, "Admin")), tabs, h("div", { class: "spacer" }), updatedEl, pill,
        h("button", { class: "btn quiet small", type: "button", onclick: () => renderView() }, "Refresh"),
        h("button", { class: "btn quiet small", type: "button", onclick: () => lock("") }, "Lock")),
      h("main", { id: "view" })));
  }

  function navigate(view) {
    if (drawer) closeDrawer();
    S.view = view;
    app.querySelectorAll(".tab").forEach((t) => t.setAttribute("aria-current", t.dataset.view === view ? "page" : "false"));
    renderView();
  }

  function setPill(status) {
    S.status = status;
    if (!pill) return;
    const on = status.enabled;
    pill.replaceChildren(h("span", { class: "dot " + (on ? "on" : "off") }), h("span", {}, on ? "Search on" : "Search off"));
  }
  async function refreshPill() {
    try { setPill(await api("/status")); } catch (e) { /* shown elsewhere */ }
  }

  async function renderView(silent) {
    const token = ++S.token;
    const root = document.getElementById("view");
    if (!root || !S.key) return;
    try {
      const views = { overview: viewOverview, logs: viewLogs, blocklist: viewBlocklist, limits: viewLimits, activity: viewActivity };
      await views[S.view](root, () => token !== S.token || !S.key, silent);
      if (token === S.token) markUpdated();
    } catch (err) {
      if (token !== S.token || !S.key || err.status === 401) return;
      if (silent) return;
      root.replaceChildren(h("div", { class: "card" }, h("p", {}, err.message), h("p", {}, h("button", { class: "btn small", type: "button", onclick: () => renderView() }, "Try again"))));
    }
  }

  // ---------- Building blocks ----------
  function tile(label, value, note) {
    return h("div", { class: "card tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), h("div", { class: "note" }, note || "\u00a0"));
  }

  function segmented(options, current, onPick) {
    return h("div", { class: "seg", role: "group" }, options.map(([value, label]) =>
      h("button", { type: "button", "aria-pressed": String(value === current), onclick: () => onPick(value) }, label)));
  }

  function niceMax(v) {
    const value = Math.max(4, v);
    const pow = Math.pow(10, Math.floor(Math.log10(value)));
    const f = value / pow;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * pow;
  }

  // Monotone cubic interpolation: smooth curves that never overshoot the data.
  function curve(pts) {
    const n = pts.length;
    if (!n) return "";
    if (n === 1) return "M" + pts[0][0] + "," + pts[0][1];
    const dx = [], sl = [], t = new Array(n);
    for (let i = 0; i < n - 1; i++) { dx[i] = pts[i + 1][0] - pts[i][0]; sl[i] = (pts[i + 1][1] - pts[i][1]) / dx[i]; }
    t[0] = sl[0]; t[n - 1] = sl[n - 2];
    for (let i = 1; i < n - 1; i++) t[i] = sl[i - 1] * sl[i] <= 0 ? 0 : (sl[i - 1] + sl[i]) / 2;
    for (let i = 0; i < n - 1; i++) {
      if (sl[i] === 0) { t[i] = 0; t[i + 1] = 0; continue; }
      const a = t[i] / sl[i], b = t[i + 1] / sl[i], q = a * a + b * b;
      if (q > 9) { const k = 3 / Math.sqrt(q); t[i] = k * a * sl[i]; t[i + 1] = k * b * sl[i]; }
    }
    let d = "M" + pts[0][0] + "," + pts[0][1];
    for (let i = 0; i < n - 1; i++) {
      const w = dx[i] / 3;
      d += " C" + (pts[i][0] + w) + "," + (pts[i][1] + t[i] * w) + " " + (pts[i + 1][0] - w) + "," + (pts[i + 1][1] - t[i + 1] * w) + " " + pts[i + 1][0] + "," + pts[i + 1][1];
    }
    return d;
  }

  function lineChart(buckets) {
    const W = 720, H = 240, L = 40, R = 14, T = 16, B = 30, n = buckets.length;
    const max = niceMax(Math.max(0, ...buckets.map((b) => b.requests)));
    const px = (i) => L + (W - L - R) * (n > 1 ? i / (n - 1) : 0.5);
    const py = (v) => T + (H - T - B) * (1 - v / max);
    const svg = s("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Requests over time" });
    [0, 0.5, 1].forEach((f) => {
      const y = py(max * f);
      svg.append(s("line", { class: "grid-line", x1: L, x2: W - R, y1: y, y2: y }), s("text", { class: "axis-text", x: L - 12, y: y + 4, "text-anchor": "end" }, fmtInt(Math.round(max * f))));
    });
    const label = (b) => {
      const d = parseTime(b.t);
      if (!d) return "";
      if (S.window === "7d") return d.toLocaleDateString([], { weekday: "short" });
      return d.toLocaleTimeString([], S.window === "1h" ? { hour: "numeric", minute: "2-digit" } : { hour: "numeric" });
    };
    [0, Math.floor((n - 1) / 2), n - 1].forEach((i, k) => {
      if (k && i === 0) return;
      svg.append(s("text", { class: "axis-text", x: px(i), y: H - 6, "text-anchor": k === 0 ? "start" : k === 2 ? "end" : "middle" }, label(buckets[i])));
    });
    const series = [
      { key: "fallbacks", soft: true }, { key: "requests", soft: false },
    ].map((def) => {
      const pts = buckets.map((b, i) => [px(i), py(b[def.key])]);
      svg.append(s("path", { class: "line" + (def.soft ? " soft" : ""), d: curve(pts) }));
      const dots = pts.map((p) => { const c = s("circle", { class: "pt" + (def.soft ? " soft" : ""), cx: p[0], cy: p[1], r: 3.5 }); svg.append(c); return c; });
      return dots;
    });
    const hair = s("line", { class: "hair", x1: 0, x2: 0, y1: T, y2: H - B, visibility: "hidden" });
    svg.insertBefore(hair, svg.firstChild.nextSibling);
    const tip = h("div", { class: "tip", hidden: true });
    let active = -1;
    const clear = () => { tip.hidden = true; hair.setAttribute("visibility", "hidden"); series.forEach((dots) => dots.forEach((c) => c.classList.remove("active"))); active = -1; };
    svg.addEventListener("pointermove", (ev) => {
      const r = svg.getBoundingClientRect();
      const vx = ((ev.clientX - r.left) / r.width) * W;
      const i = Math.max(0, Math.min(n - 1, Math.round(((vx - L) / (W - L - R)) * (n - 1))));
      if (i === active) return;
      clear(); active = i;
      series.forEach((dots) => dots[i].classList.add("active"));
      hair.setAttribute("x1", px(i)); hair.setAttribute("x2", px(i)); hair.setAttribute("visibility", "visible");
      tip.textContent = label(buckets[i]) + " · " + fmtInt(buckets[i].requests) + " requests · " + fmtInt(buckets[i].fallbacks) + " fell back";
      tip.style.left = (px(i) / W) * 100 + "%";
      tip.style.top = (py(buckets[i].requests) / H) * 100 + "%";
      tip.hidden = false;
    });
    svg.addEventListener("pointerleave", clear);
    return h("div", { class: "chart" }, svg, tip);
  }

  function ring(label, used, cap, format, instant) {
    const R = 48, C = 2 * Math.PI * R, ratio = cap > 0 ? used / cap : 0;
    const value = s("circle", { class: "value", cx: 60, cy: 60, r: R, transform: "rotate(-90 60 60)", "stroke-dasharray": "0 " + C });
    const svg = s("svg", { viewBox: "0 0 120 120", role: "img", "aria-label": label + " " + pct(ratio) },
      s("circle", { class: "track", cx: 60, cy: 60, r: R }), value,
      s("text", { class: "center", x: 60, y: 67, "text-anchor": "middle" }, pct(ratio)));
    const fill = Math.min(ratio, 1) * C + " " + C;
    if (instant) value.setAttribute("stroke-dasharray", fill);
    else requestAnimationFrame(() => value.setAttribute("stroke-dasharray", fill));
    return h("div", { class: "ring" }, svg,
      h("div", { class: "cap" }, h("span", { class: "dot " + (ratio >= 1 ? "off" : ratio >= 0.8 ? "warn" : "on") }), label),
      h("div", { class: "detail num" }, format(used) + " of " + format(cap)));
  }

  function bars(entries, total) {
    if (!entries.length) return h("p", { class: "empty" }, "No natural-language searches in this window. Only requests to POST /search/nl appear here.");
    return h("div", { class: "bars" }, entries.map(([name, count]) =>
      h("div", { class: "bar-row" },
        h("div", { class: "meta" }, h("span", {}, OUTCOMES[name] || name), h("span", { class: "faint num" }, fmtInt(count))),
        h("div", { class: "bar-track" }, h("div", { class: "bar-fill", "data-w": total ? count / total : 0 })))));
  }
  function sizeBars(root) {
    root.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = Math.max(1, Number(el.dataset.w) * 100) + "%"; });
  }

  // ---------- Overview ----------
  async function viewOverview(root, stale, silent) {
    const [status, stats, series] = await Promise.all([
      api("/status"), api("/stats", { query: { window: S.window } }), api("/timeseries", { query: { window: S.window } }),
    ]);
    if (stale()) return;
    setPill(status);

    const on = status.enabled;
    let sub;
    if (on) sub = "Natural-language search is serving requests.";
    else if (status.tripped_by === "auto") sub = "Switched off automatically: " + (status.reason || "no reason recorded") + ".";
    else if (status.disabled_reason === "db_disabled") sub = [status.reason || "Switched off", status.changed_by && "by " + status.changed_by, status.changed_at && ago(status.changed_at)].filter(Boolean).join(" · ");
    else sub = OFF_REASONS[status.disabled_reason] || "Switched off.";

    const envBlocked = !on && status.db_enabled && !status.env_enabled;
    const toggle = on
      ? h("button", { class: "btn", type: "button", onclick: onTurnOff }, "Turn off…")
      : h("button", { class: "btn", type: "button", disabled: envBlocked, title: envBlocked ? "SI_ENABLED=false in the environment overrides this switch." : null, onclick: onTurnOn }, "Turn on");

    const total = stats.requests;
    const understood = stats.fallbacks.none || 0;
    const fellBack = total - understood;
    const lat = stats.latency_ms;
    const budget = status.budget, used = budget.used;
    const usd = (n) => fmtUsd(n);
    const br = status.breaker;
    const errRate = br.calls ? (100 * br.errors) / br.calls : 0;
    const brDot = br.tripped ? "off" : errRate >= br.error_rate_threshold_pct / 2 ? "warn" : "on";
    const entries = Object.entries(stats.fallbacks).filter(([, c]) => c > 0).sort((a, b) => b[1] - a[1]);

    const breakdown = h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Outcomes")), bars(entries, total));
    root.replaceChildren(
      h("div", { class: "hero" },
        h("div", {}, h("div", { class: "hero-title" }, h("span", { class: "dot lg " + (on ? "on" : "off") }), h("h1", {}, on ? "Search is on" : "Search is off")), h("p", { class: "sub" }, sub)),
        h("div", { class: "actions" }, toggle)),
      h("div", { class: "toolbar" }, h("span", { class: "sub" }, windowLabel()), segmented([["1h", "1 h"], ["24h", "24 h"], ["7d", "7 d"]], S.window, (w) => { S.window = w; renderView(); })),
      h("div", { class: "grid g5" },
        tile("Requests", fmtInt(total), stats.truncated ? "first 50,000 only" : "natural-language"),
        tile("Fell back", total ? pct(fellBack / total) : "–", fmtInt(fellBack) + " of " + fmtInt(total)),
        tile("Model latency", fmtMs(lat.llm_p50), "p95 " + fmtMs(lat.llm_p95)),
        tile("Tokens", fmtInt(stats.tokens.in + stats.tokens.out), fmtInt(stats.tokens.in) + " in · " + fmtInt(stats.tokens.out) + " out"),
        tile("Estimated cost", usd(stats.est_cost_usd), windowLabel())),
      h("div", { class: "card" },
        h("div", { class: "card-head" }, h("h2", {}, "Requests"), h("div", { class: "legend" }, h("span", {}, h("i"), "Requests"), h("span", {}, h("i", { class: "soft" }), "Fell back"))),
        lineChart(series.buckets)),
      h("div", { class: "grid cols-even" },
        h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Budget")),
          used ? h("div", { class: "rings" },
            ring("Daily tokens", used.day.tokens, budget.daily_token_budget, fmtInt, silent),
            ring("Daily cost", used.day.cost_usd, budget.daily_cost_budget_usd, usd, silent),
            ring("Monthly cost", used.month.cost_usd, budget.monthly_cost_budget_usd, usd, silent)) : h("p", { class: "empty" }, "Usage is unavailable right now.")),
        breakdown),
      h("div", { class: "grid cols-even" },
        h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Circuit breaker"), h("span", { class: "outcome" }, h("span", { class: "dot " + brDot }), br.tripped ? "Tripped" : "Closed")),
          h("p", {}, br.calls == null ? "Unavailable right now." : fmtInt(br.errors) + " model errors in " + fmtInt(br.calls) + " calls over " + br.window_minutes + " min (" + errRate.toFixed(0) + "%)."),
          h("p", { class: "sub" }, "Trips at " + br.error_rate_threshold_pct + "% and stays off until someone turns it back on.")),
        h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Most blocked clients")),
          stats.top_blocked_clients.length
            ? h("ul", { class: "plain-list" }, stats.top_blocked_clients.map((c) => h("li", {}, h("span", { class: "mono" }, c.client_ip_hash.slice(0, 12)), h("span", { class: "faint num" }, fmtInt(c.count) + " blocked"))))
            : h("p", { class: "empty" }, "No blocked requests.")))
    );
    sizeBars(root);
  }

  async function onTurnOff() {
    const v = await ask({ title: "Turn search off?", body: "Everyone keeps getting normal full-text results. This takes effect everywhere within a few seconds.", confirm: "Turn off", fields: [{ name: "reason", label: "Reason", required: true, minlength: 3, maxlength: 500, placeholder: "Why is it being turned off?" }] });
    if (!v) return;
    try { await api("/disable", { method: "POST", body: { reason: v.reason } }); toast("Search turned off"); renderView(); } catch (e) { toast(e.message); }
  }
  async function onTurnOn() {
    const v = await ask({ title: "Turn search on?", body: "Natural-language search will start serving requests again.", confirm: "Turn on" });
    if (!v) return;
    try { const st = await api("/enable", { method: "POST" }); toast(st.note || "Search turned on"); renderView(); } catch (e) { toast(e.message); }
  }

  // ---------- Logs ----------
  function outcomeOf(item) {
    if (!item.fallback) return item.relaxed && item.relaxed.length ? ["warn", "Partly understood"] : ["on", OUTCOMES.none];
    if (item.blocked_reason === "blocklist") return ["off", "Blocked"];
    return ["warn", OUTCOMES[item.fallback] || item.fallback];
  }

  // Clipboard API where available (HTTPS, localhost); a hidden textarea otherwise.
  async function copyText(text, what) {
    const value = String(text == null ? "" : text);
    try {
      if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(value);
      else {
        const area = h("textarea", { class: "sr", readonly: true, "aria-hidden": "true" });
        area.value = value;
        document.body.append(area);
        area.select();
        const ok = document.execCommand("copy");
        area.remove();
        if (!ok) throw new Error("copy failed");
      }
      toast((what || "Text") + " copied");
    } catch (e) {
      toast("Could not copy. Select the text and copy it manually.");
    }
  }
  const copyBtn = (text, what, label) => h("button", { class: "btn quiet small", type: "button", onclick: (e) => { e.stopPropagation(); copyText(text, what); } }, label || "Copy");
  const json = (v) => JSON.stringify(v, null, 2);

  function portalLink(query) {
    const tpl = S.status && S.status.portal_search_url;
    if (!tpl || !query) return null;
    return h("a", { class: "btn quiet small", href: tpl.split("{q}").join(encodeURIComponent(query)), target: "_blank", rel: "noopener noreferrer" }, "Open in portal ↗");
  }

  function testCase(item) {
    return json({ query: item.query_text, prompt_version: item.prompt_version, expected_filter: item.generated_filter || null,
      result_count: item.result_count, outcome: item.fallback || "none", request_id: item.request_id });
  }

  // ---- Export (the rows loaded so far, as shown) ----
  const EXPORT_COLUMNS = ["timestamp", "request_id", "query_text", "fallback", "blocked_reason", "result_count", "cache_hit",
    "prompt_version", "model", "tokens_in", "tokens_out", "est_cost_usd", "llm_latency_ms", "total_latency_ms", "client_ip_hash",
    "error_class", "relaxed", "generated_filter"];
  function csvCell(v) {
    if (v == null) return "";
    let text = typeof v === "object" ? JSON.stringify(v) : String(v);
    if (/^[=+\-@\t\r]/.test(text)) text = "'" + text; // keep spreadsheets from running it as a formula
    return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }
  function download(name, type, text) {
    const url = URL.createObjectURL(new Blob([text], { type }));
    const a = h("a", { href: url, download: name, hidden: true });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function exportLogs(kind) {
    const items = logsState.items;
    if (!items.length) { toast("Nothing to export"); return; }
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    if (kind === "json") download("si-logs-" + stamp + ".json", "application/json", json(items));
    else download("si-logs-" + stamp + ".csv", "text/csv", [EXPORT_COLUMNS.join(",")].concat(items.map((it) => EXPORT_COLUMNS.map((c) => csvCell(it[c])).join(","))).join("\r\n"));
    toast("Exported " + items.length + (items.length === 1 ? " request" : " requests"));
  }

  // ---- Row ----
  function logRow(item, index) {
    const [dot, label] = outcomeOf(item);
    const row = h("tr", { class: "row", tabindex: "0", "data-index": String(index) },
      h("td", { class: "num faint when" }, when(item.timestamp)),
      h("td", {}, h("span", { class: "outcome" }, h("span", { class: "dot " + dot }), label)),
      h("td", { class: "q" }, item.query_text || "–",
        item.cache_hit ? h("span", { class: "badge" }, "cache") : null),
      h("td", { class: "r num" }, item.fallback && item.fallback !== "no_results" ? "–" : fmtInt(item.result_count)),
      h("td", { class: "r num" }, fmtMs(item.total_latency_ms)),
      h("td", { class: "mono faint" }, (item.client_ip_hash || "").slice(0, 8)));
    row.addEventListener("click", () => openDrawer(index));
    row.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openDrawer(index); } });
    return row;
  }

  // ---- Drawer ----
  let drawer = null;
  function closeDrawer() {
    if (!drawer) return;
    const index = drawer.index;
    drawer.el.remove();
    drawer = null;
    document.querySelectorAll("tr.row[aria-selected='true']").forEach((r) => r.removeAttribute("aria-selected"));
    const row = document.querySelector("tr.row[data-index='" + index + "']");
    if (row) row.focus();
  }

  function section(title, actions, ...content) {
    return h("section", { class: "dsec" }, h("div", { class: "dsec-head" }, h("h3", {}, title), h("div", { class: "actions" }, actions)), content);
  }

  function drawerBody(item) {
    const facts = [
      ["Time", when(item.timestamp)], ["Results", item.result_count], ["Prompt", item.prompt_version],
      ["Model", [item.provider, item.model].filter(Boolean).join(" · ")],
      ["Model latency", item.llm_latency_ms ? fmtMs(item.llm_latency_ms) : null], ["Total", fmtMs(item.total_latency_ms)],
      ["Tokens", fmtInt(item.tokens_in) + " in · " + fmtInt(item.tokens_out) + " out"],
      ["Estimated cost", item.est_cost_usd ? fmtUsd(item.est_cost_usd) : null], ["Error", item.error_class],
      ["Stopped by", item.blocked_reason], ["Answered from cache", item.cache_hit ? "yes, no model call" : null],
      ["Facet counting", item.facet_latency_ms ? fmtMs(item.facet_latency_ms) : null],
    ].filter(([, v]) => v != null && v !== "");
    const out = [
      section("Query", [copyBtn(item.query_text, "Query"), portalLink(item.query_text), copyBtn(testCase(item), "Test case", "Copy as test case")],
        h("p", { class: "query-text" }, item.query_text || "–")),
      h("dl", { class: "kv" }, facts.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, String(v))))),
    ];
    if (item.relaxed && item.relaxed.length) out.push(section("Ignored (no matching records)", null, h("p", {}, item.relaxed.join(", "))));
    if (item.suggestions && item.suggestions.length) out.push(section("Suggested to the user", null,
      h("ul", { class: "plain" }, item.suggestions.map((sg) => h("li", {}, sg.term + " instead of " + sg.replaces + " · " + fmtInt(sg.count) + " records")))));
    if (item.error_detail) out.push(section("What went wrong", [copyBtn(item.error_detail, "Error")], h("pre", {}, item.error_detail)));
    if (item.generated_filter) out.push(section("Understood as", [copyBtn(json(item.generated_filter), "Filter")], h("pre", {}, json(item.generated_filter))));
    if (item.validation_errors && item.validation_errors.length) out.push(section("Rejected because", null, h("pre", {}, item.validation_errors.join("\n"))));
    if (item.raw_llm_output) out.push(section("Model output", [copyBtn(item.raw_llm_output, "Model output")], h("pre", {}, item.raw_llm_output)));
    if (item.refine) out.push(section("Refinements", null, h("pre", {}, json(item.refine))));
    out.push(section("Identifiers", null, h("dl", { class: "kv one" },
      h("div", {}, h("dt", {}, "Request"), h("dd", { class: "mono copyable" }, item.request_id || "–", item.request_id ? copyBtn(item.request_id, "Request id") : null)),
      item.client_ip_hash ? h("div", {}, h("dt", {}, "Client"), h("dd", { class: "mono copyable" }, item.client_ip_hash, copyBtn(item.client_ip_hash, "Client hash"))) : null)));
    if (item.client_ip_hash) out.push(h("div", { class: "actions" },
      h("button", { class: "btn quiet small", type: "button", onclick: () => { logsState.client = item.client_ip_hash; closeDrawer(); renderView(); } }, "Show this client’s requests"),
      h("button", { class: "btn small", type: "button", onclick: () => blockClient(item.client_ip_hash) }, "Block this client…")));
    return out;
  }

  function openDrawer(index) {
    const item = logsState.items[index];
    if (!item) return;
    if (drawer) drawer.el.remove();
    document.querySelectorAll("tr.row[aria-selected='true']").forEach((r) => r.removeAttribute("aria-selected"));
    const row = document.querySelector("tr.row[data-index='" + index + "']");
    if (row) { row.setAttribute("aria-selected", "true"); row.scrollIntoView({ block: "nearest" }); }
    const [dot, label] = outcomeOf(item);
    const prev = h("button", { class: "btn quiet small", type: "button", disabled: index <= 0, onclick: () => openDrawer(index - 1), title: "Previous (k)" }, "↑");
    const next = h("button", { class: "btn quiet small", type: "button", disabled: index >= logsState.items.length - 1, onclick: () => openDrawer(index + 1), title: "Next (j)" }, "↓");
    const el = h("aside", { class: "drawer", role: "dialog", "aria-label": "Request details", tabindex: "-1" },
      h("header", { class: "drawer-head" },
        h("span", { class: "outcome" }, h("span", { class: "dot " + dot }), label),
        h("span", { class: "faint num" }, (index + 1) + " of " + logsState.items.length),
        h("div", { class: "spacer" }), prev, next,
        h("button", { class: "btn quiet small", type: "button", onclick: closeDrawer, title: "Close (Esc)" }, "Close")),
      h("div", { class: "drawer-body" }, drawerBody(item)),
      h("footer", { class: "drawer-foot faint" }, "j / k next and previous · c copy query · Esc close"));
    document.body.append(el);
    drawer = { el, index };
    el.focus();
  }

  document.addEventListener("keydown", (e) => {
    if (!drawer || document.querySelector("dialog[open]")) return;
    if (e.target && /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const item = logsState.items[drawer.index];
    if (e.key === "Escape") { e.preventDefault(); closeDrawer(); }
    else if ((e.key === "j" || e.key === "ArrowDown") && drawer.index < logsState.items.length - 1) { e.preventDefault(); openDrawer(drawer.index + 1); }
    else if ((e.key === "k" || e.key === "ArrowUp") && drawer.index > 0) { e.preventDefault(); openDrawer(drawer.index - 1); }
    else if (e.key === "c" && item) { e.preventDefault(); copyText(item.query_text, "Query"); }
  });

  async function blockClient(hash) {
    const v = await ask({ title: "Block this client?", body: "They will get normal full-text search only.", confirm: "Block", fields: [
      { name: "reason", label: "Reason", required: true, maxlength: 300 },
      { name: "expires", label: "For", options: [["", "Until removed"], ["1", "1 hour"], ["24", "24 hours"], ["168", "7 days"], ["720", "30 days"]] }] });
    if (!v) return;
    try { await addBlock(hash, v.reason, v.expires); toast("Client blocked"); } catch (e) { toast(e.message); }
  }
  function addBlock(hash, reason, hours) {
    const body = { client_ip_hash: hash, reason };
    if (hours) body.expires_at = new Date(Date.now() + Number(hours) * 3600 * 1000).toISOString();
    return api("/blocklist", { method: "POST", body });
  }

  // datetime-local values are local time; the API wants UTC.
  const toUtc = (local) => (local ? new Date(local).toISOString() : "");
  const logQuery = (extra) => {
    const f = logsState;
    return Object.assign({ fallback: f.fallback, q: f.q, prompt_version: f.prompt, client_ip_hash: f.client,
      zero_results: f.zero, cache_hit: f.cache, since: toUtc(f.since), until: toUtc(f.until) }, extra);
  };

  // Polling never rebuilds the list under the reader: it only offers to show newer requests.
  async function checkNewLogs() {
    const pillEl = document.getElementById("new-logs");
    if (!pillEl || !logsState.items.length) return;
    try {
      const data = await api("/logs", { query: logQuery({ limit: 1 }) });
      const top = data.items[0];
      pillEl.hidden = !top || top.request_id === logsState.items[0].request_id;
    } catch (e) { /* the next poll will retry */ }
  }

  async function viewLogs(root, stale) {
    if (drawer) closeDrawer();
    const body = h("tbody");
    const more = h("button", { class: "btn quiet", type: "button", hidden: true }, "Load more");
    const count = h("span", { class: "sub num" });
    const empty = h("p", { class: "empty", hidden: true }, "No natural-language searches match. Only requests to POST /search/nl are logged.");
    let seq = 0;
    const load = async (reset) => {
      const mine = ++seq; // a newer load (e.g. another filter change) supersedes this one
      const data = await api("/logs", { query: logQuery({ cursor: reset ? null : logsState.cursor, limit: 50 }) });
      if (stale() || mine !== seq) return;
      if (reset) { if (drawer) closeDrawer(); logsState.items = []; body.replaceChildren(); }
      const start = logsState.items.length;
      logsState.cursor = data.next_cursor;
      logsState.items = logsState.items.concat(data.items);
      data.items.forEach((item, i) => body.append(logRow(item, start + i)));
      more.hidden = !data.next_cursor;
      empty.hidden = logsState.items.length > 0;
      const n = logsState.items.length;
      count.textContent = n ? fmtInt(n) + (data.next_cursor ? "+" : "") + (n === 1 && !data.next_cursor ? " request" : " requests") : "";
      newer.hidden = true;
      const known = new Set(Array.from(prompt.options).map((o) => o.value));
      logsState.items.forEach((it) => {
        if (it.prompt_version && !known.has(it.prompt_version)) { known.add(it.prompt_version); prompt.append(h("option", { value: it.prompt_version }, it.prompt_version)); }
      });
    };
    const newer = h("button", { id: "new-logs", class: "btn small", type: "button", hidden: true, onclick: () => { if (drawer) closeDrawer(); load(true).catch((err) => toast(err.message)); } }, "New requests · Show");

    const opt = (pairs, current) => pairs.map(([v, l]) => h("option", { value: v, selected: v === (current || "") }, l));
    const outcome = h("select", { "aria-label": "Outcome" }, opt([["", "All outcomes"], ["none", "Understood"], ...Object.entries(OUTCOMES).filter(([k]) => k !== "none")], logsState.fallback));
    const search = h("input", { type: "search", placeholder: "Search query text", "aria-label": "Search query text", value: logsState.q, maxlength: 200 });
    const current = S.status && S.status.prompt_version;
    const versions = Array.from(new Set([current, logsState.prompt, ...logsState.items.map((i) => i.prompt_version)].filter(Boolean))).sort().reverse();
    const prompt = h("select", { "aria-label": "Prompt version" }, opt([["", "All prompts"], ...versions.map((v) => [v, v === current ? v + " (current)" : v])], logsState.prompt));
    const zero = h("select", { "aria-label": "Results" }, opt([["", "Any results"], ["true", "Zero results"], ["false", "Some results"]], logsState.zero));
    const cache = h("select", { "aria-label": "Cache" }, opt([["", "Cached or not"], ["true", "From cache"], ["false", "Model call"]], logsState.cache));
    const since = h("input", { type: "datetime-local", "aria-label": "From", value: logsState.since });
    const until = h("input", { type: "datetime-local", "aria-label": "To", value: logsState.until });
    const client = h("input", { type: "search", placeholder: "Client hash", "aria-label": "Client hash", value: logsState.client, pattern: "[0-9a-f]{32}", maxlength: 32, spellcheck: "false", class: "mono" });

    const apply = async () => {
      if (!client.reportValidity()) return;
      Object.assign(logsState, { fallback: outcome.value, q: search.value.trim(), prompt: prompt.value, zero: zero.value, cache: cache.value,
        since: since.value, until: until.value, client: client.value.trim().toLowerCase() });
      try { await load(true); } catch (err) { toast(err.message); }
    };
    const reset = () => {
      Object.assign(logsState, { fallback: "", q: "", prompt: "", zero: "", cache: "", since: "", until: "", client: "" });
      renderView();
    };
    const form = h("form", { class: "filters", onsubmit: (e) => { e.preventDefault(); apply(); } },
      h("div", { class: "field-row" }, search, h("button", { class: "btn", type: "submit" }, "Apply"), h("button", { class: "btn quiet", type: "button", onclick: reset }, "Reset")),
      h("div", { class: "field-row compact" },
        h("span", { class: "sel" }, outcome), h("span", { class: "sel" }, prompt), h("span", { class: "sel" }, zero), h("span", { class: "sel" }, cache),
        h("label", {}, "From", since), h("label", {}, "To", until), client));
    [outcome, prompt, zero, cache].forEach((el) => el.addEventListener("change", apply));
    more.addEventListener("click", async () => { try { await load(false); } catch (err) { toast(err.message); } });

    root.replaceChildren(
      h("div", { class: "card" },
        h("div", { class: "card-head" }, h("div", { class: "row-gap" }, h("h2", {}, "Requests"), count, newer),
          h("div", { class: "actions" },
            h("button", { class: "btn quiet small", type: "button", onclick: () => exportLogs("csv") }, "Export CSV"),
            h("button", { class: "btn quiet small", type: "button", onclick: () => exportLogs("json") }, "Export JSON"))),
        form,
        h("div", { class: "tbl-wrap" }, h("table", { class: "tbl logs" },
          h("thead", {}, h("tr", {}, h("th", {}, "Time"), h("th", {}, "Outcome"), h("th", {}, "Query"), h("th", { class: "r" }, "Results"), h("th", { class: "r" }, "Latency"), h("th", {}, "Client"))), body)),
        empty, h("div", { class: "actions" }, more)));
    refreshPill();
    await load(true);
  }

  // ---------- Blocklist ----------
  async function viewBlocklist(root, stale) {
    const data = await api("/blocklist");
    if (stale()) return;
    const hash = h("input", { name: "hash", placeholder: "Client hash (32 characters)", required: true, pattern: "[0-9a-f]{32}", class: "mono", autocomplete: "off", spellcheck: "false", "aria-label": "Client hash" });
    const reason = h("input", { name: "reason", placeholder: "Reason", required: true, maxlength: 300, "aria-label": "Reason" });
    const hours = h("select", { "aria-label": "Duration" }, [["", "Until removed"], ["1", "1 hour"], ["24", "24 hours"], ["168", "7 days"], ["720", "30 days"]].map(([v, l]) => h("option", { value: v }, l)));
    const form = h("form", { class: "field-row", onsubmit: async (e) => {
      e.preventDefault();
      try { await addBlock(hash.value.trim().toLowerCase(), reason.value.trim(), hours.value); toast("Client blocked"); renderView(); } catch (err) { toast(err.message); }
    } }, hash, reason, h("span", { class: "sel" }, hours), h("button", { class: "btn", type: "submit" }, "Block"));
    const list = data.items.length
      ? h("ul", { class: "plain-list" }, data.items.map((it) => h("li", {},
        h("div", { class: "main" }, h("div", { class: "mono" }, it.client_ip_hash), h("div", { class: "sub" }, [it.reason, it.created_by && "by " + it.created_by, it.created_at && ago(it.created_at), it.expires_at ? "until " + when(it.expires_at) : "no expiry"].filter(Boolean).join(" · "))),
        h("button", { class: "btn small", type: "button", onclick: async () => {
          const ok = await ask({ title: "Remove this block?", body: it.client_ip_hash, confirm: "Remove" });
          if (!ok) return;
          try { await api("/blocklist", { method: "DELETE", query: { client_ip_hash: it.client_ip_hash } }); toast("Block removed"); renderView(); } catch (err) { toast(err.message); }
        } }, "Remove"))))
      : h("p", { class: "empty" }, "No one is blocked.");
    root.replaceChildren(h("div", { class: "stack" },
      h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Block a client"), h("span", { class: "sub" }, "Hashes appear in the logs.")), form),
      h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Blocked")), list)));
    refreshPill();
  }

  // ---------- Limits ----------
  async function viewLimits(root, stale) {
    const current = await api("/limits");
    if (stale()) return;
    const draft = Object.assign({}, current);
    const save = h("button", { class: "btn", type: "submit", disabled: true }, "Save changes");
    const dirty = () => Object.keys(current).filter((k) => String(draft[k]) !== String(current[k]));
    const sync = () => { save.disabled = dirty().length === 0; };
    const fields = LIMITS.map(([key, label]) => {
      if (typeof current[key] === "boolean") {
        const group = h("div", {});
        const draw = () => group.replaceChildren(segmented([["true", "On"], ["false", "Off"]], String(draft[key]), (v) => { draft[key] = v === "true"; draw(); sync(); }));
        draw();
        return h("div", { class: "field" }, h("label", {}, label), group);
      }
      const input = h("input", { type: "number", step: "any", value: current[key], inputmode: "decimal", "aria-label": label });
      input.addEventListener("input", () => { draft[key] = input.value === "" ? current[key] : Number(input.value); sync(); });
      return h("label", {}, label, input);
    });
    const form = h("form", { onsubmit: async (e) => {
      e.preventDefault();
      const body = {};
      dirty().forEach((k) => { body[k] = draft[k]; });
      try { await api("/limits", { method: "PATCH", body }); toast("Limits saved"); renderView(); } catch (err) { toast(err.message); }
    } }, h("div", { class: "form-grid" }, fields), h("div", { class: "actions" }, save));
    root.replaceChildren(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Limits"), h("span", { class: "sub" }, "Applied everywhere within a few seconds.")), form));
    refreshPill();
  }

  // ---------- Activity ----------
  const ACTIONS = { disable: "Turned off", enable: "Turned on", limits_update: "Changed limits", blocklist_add: "Blocked a client", blocklist_remove: "Removed a block" };
  function summarize(e) {
    const n = e.new || {}, o = e.old || {};
    if (e.action === "disable") return n.reason || "";
    if (e.action === "limits_update") return Object.keys(n).filter((k) => String(n[k]) !== String(o[k])).map((k) => k + ": " + o[k] + " → " + n[k]).join(", ");
    if (e.action === "blocklist_add") return (n.client_ip_hash || "").slice(0, 12) + (n.reason ? " · " + n.reason : "");
    if (e.action === "blocklist_remove") return (o.client_ip_hash || "").slice(0, 12);
    return "";
  }
  async function viewActivity(root, stale) {
    const data = await api("/audit", { query: { limit: 50 } });
    if (stale()) return;
    root.replaceChildren(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "Activity"), h("span", { class: "sub" }, "Changes made through the admin API.")),
      data.items.length
        ? h("ul", { class: "plain-list" }, data.items.map((e) => h("li", {},
          h("div", { class: "main" }, h("div", {}, ACTIONS[e.action] || e.action, h("span", { class: "faint" }, " · " + e.who)), h("div", { class: "sub" }, summarize(e))),
          h("div", { class: "sub num" }, when(e.timestamp)))))
        : h("p", { class: "empty" }, "No changes yet.")));
    refreshPill();
  }

  renderLogin("");
})();
