"use strict";
/* Dog Tracking – Cockpit page.
 *
 * Talks to the dogtrack API on 127.0.0.1:8080 through cockpit.http (the request is made by the
 * Cockpit bridge on the server, as the logged-in user). No build step, no framework: Cockpit's CSP
 * allows only same-origin scripts and styles, and data: images (see manifest.json).
 * Everything that comes from the API is inserted as text (h() builds text nodes), never as HTML.
 *
 * The same files are also the read-only view the dogtrack server publishes to the LAN
 * (server/dogtrack/public.py). There a stand-in cockpit.js (public/cockpit.js) sets
 * cockpit.dogtrackReadOnly, which hides every control that changes something; the server only passes
 * GET requests through on that port.
 *
 * Sections, in order: settings & constants · state · API · DOM helpers · formatting · gateways, dogs and
 * colours · page frame (theme, banner, notices, tabs, refresh loop) · Overview (map, heatmap, layout
 * editing, calibration walk, collars, gateways, events) · Nodes tab (incl. adopting) · Alerts tab ·
 * Events tab · start-up. */

/* ================================================================================================
 * Settings & constants
 * ============================================================================================== */

const READ_ONLY = !!(window.cockpit && window.cockpit.dogtrackReadOnly);

const API_TIMEOUT_MS = 15000;            // a request that hangs longer fails, so polling carries on
const SLOW_API_TIMEOUT_MS = 30000;       // scanning, adopting and collar checks wait on a gateway

const TABS = READ_ONLY ? ["overview", "nodes", "events"] : ["overview", "nodes", "alerts", "events"];
const TAB_LABEL = { overview: "Overview", nodes: "Nodes", alerts: "Alerts", events: "Events" };
const INTERVAL_MS = { overview: 5000, nodes: 5000, alerts: 10000, events: 10000 };

const NOTICE_MS = { good: 8000, info: 10000, warning: 20000, critical: 20000 };

const COLLAR_INTERVAL_S = 1.65;          // Tractive DOG 6 advertising interval
const WALK_MINUTES = 120;
const DOG_SLOTS = 6;                     // colour slots (--series-1..6 in dogtrack.css); a 7th dog reuses slot 1

const DRAG_THRESHOLD_PX = 4;             // a press that moves less than this is a click, not a drag
const NUDGE_STEP = 0.005, NUDGE_STEP_BIG = 0.02;    // arrow keys move a gateway by this share of the map

// Heatmap: positions binned on a coarse grid, Gaussian-splatted, drawn in the dog's own hue.
// Wide on purpose: estimates are only good to a few metres, and most of them sit on or near a gateway,
// so a narrow blob ends up hidden under the gateway's icon.
const HEAT_GRID_W = 160;
const HEAT_SIGMA = 5.5;
const HEAT_KERNEL = (function () {
    const R = Math.ceil(2.5 * HEAT_SIGMA), k = [];
    for (let dy = -R; dy <= R; dy++)
        for (let dx = -R; dx <= R; dx++)
            if (dx * dx + dy * dy <= R * R)                 // circular, so blobs have no square corners
                k.push([dx, dy, Math.exp(-(dx * dx + dy * dy) / (2 * HEAT_SIGMA * HEAT_SIGMA))]);
    return k;
})();

const MODE_LABEL = { full: "Full", eco: "Eco", night: "Night", survival: "Battery low" };
const SLEEP_REASON = { survival: "Battery low: wakes once an hour to report",
                       eco: "Eco mode: saves the battery, checks in every few minutes",
                       night: "Night mode: wakes every few minutes to report" };
const HOLD_LABEL = { sleep_disabled: "sleep is off", boot: "just restarted (10 min)", stay_awake: "kept awake",
                     ota: "firmware update", gatt: "collar check running", setup_ap: "Wi-Fi setup open",
                     awake: "reporting", reporting: "reporting" };
const CHECK_REASONS = {
    timeout: "the collar didn't answer", connect_failed: "couldn't connect", disconnected: "the link dropped",
    not_heard: "the gateway couldn't hear it", busy: "the gateway was busy", no_answer: "no answer from the gateway",
    battery_not_read: "connected, but no battery reading", bad_request: "bad request", not_ready: "gateway not ready",
};

const ICON_PATHS = {
    good: "M8 1a7 7 0 1 0 0 14A7 7 0 0 0 8 1zm3.3 5.2-3.9 4.4a.8.8 0 0 1-1.2 0L4.7 8.9a.8.8 0 1 1 1.2-1.1l.9 1 3.3-3.7a.8.8 0 1 1 1.2 1.1z",
    warning: "M8.9 1.6a1 1 0 0 0-1.8 0L.6 13.4A1 1 0 0 0 1.5 15h13a1 1 0 0 0 .9-1.6L8.9 1.6zM8 5c.5 0 .8.4.8.8v3.6a.8.8 0 0 1-1.6 0V5.8c0-.4.3-.8.8-.8zm0 8.2a1 1 0 1 1 0-2 1 1 0 0 1 0 2z",
    critical: "M8 1a7 7 0 1 0 0 14A7 7 0 0 0 8 1zm2.8 8.7a.8.8 0 1 1-1.1 1.1L8 9.1l-1.7 1.7a.8.8 0 1 1-1.1-1.1L6.9 8 5.2 6.3a.8.8 0 1 1 1.1-1.1L8 6.9l1.7-1.7a.8.8 0 1 1 1.1 1.1L9.1 8l1.7 1.7z",
    info: "M8 1a7 7 0 1 0 0 14A7 7 0 0 0 8 1zm0 3a1 1 0 1 1 0 2 1 1 0 0 1 0-2zm1 8H7V7.5h2V12z",
    neutral: "M8 3a5 5 0 1 0 0 10A5 5 0 0 0 8 3zm0 1.6a3.4 3.4 0 1 1 0 6.8 3.4 3.4 0 0 1 0-6.8z",
};
const GATEWAY_GLYPH = "M5.2 4.6a.7.7 0 0 0-1-1 5.6 5.6 0 0 0 0 7.9.7.7 0 1 0 1-1 4.2 4.2 0 0 1 0-5.9zm6.6-1a.7.7 0 1 0-1 1 4.2 4.2 0 0 1 0 5.9.7.7 0 1 0 1 1 5.6 5.6 0 0 0 0-7.9zM8 6a1.6 1.6 0 0 0-.7 3v4.3a.7.7 0 0 0 1.4 0V9A1.6 1.6 0 0 0 8 6z";

/* ================================================================================================
 * State
 * ============================================================================================== */

const state = {
    // server
    health: null, nodes: [], nodesById: {}, prevRx: null, rate: null,
    // Overview
    site: null, siteImageUpdated: null, siteImageError: null,
    dogs: [], positions: {}, posFetchedAt: 0, posHours: null,
    heatDog: null, heatHours: 24, showHeat: true,
    editing: false, placing: null, moving: null, renaming: null,
    calibrating: false, calib: null, calibCollar: null, calibMsg: null, calibClockOffset: 0, calibEndPoll: 0,
    // Alerts tab: the form as last loaded from the server (JSON of alertsBody()), to tell unsaved edits
    alertsClean: null,
};

let tab = null;                          // the tab on screen
let pollTimer = null, busy = false, again = false;

/* ================================================================================================
 * API
 * ============================================================================================== */

const http = cockpit.http(8080, { address: "127.0.0.1" });

/** Call the dogtrack API. Rejects with an Error whose .api is true (server, network or timeout). */
function call(method, path, params, body, timeoutMs) {
    let url = "/api/v1" + path;
    if (params) {
        const q = new URLSearchParams();
        for (const [k, v] of Object.entries(params))
            if (v !== undefined && v !== null && v !== "") q.set(k, v);
        const qs = q.toString();
        if (qs) url += "?" + qs;
    }
    const opts = { method, path: url, headers: {}, body: "" };
    if (method !== "GET") {
        // Every write carries both, so the server can refuse a plain cross-site form post.
        opts.headers["Content-Type"] = "application/json";
        opts.headers["X-Requested-With"] = "dogtrack";
        if (body !== undefined) opts.body = JSON.stringify(body);
    }
    const ms = timeoutMs || API_TIMEOUT_MS;
    // Cockpit hands the response body of a failed request to the rejection handler as a second argument
    // (the stand-in puts it in the message): apiError pulls FastAPI's "detail" out of it.
    return new Promise((resolve, reject) => {
        const req = http.request(opts);
        const timer = setTimeout(() => {
            if (typeof req.close === "function") req.close("timeout");
            reject(markApi(new Error(`no answer from the server within ${ms / 1000} s`)));
        }, ms);
        req.then(text => { clearTimeout(timer); resolve(text); },
                 (ex, data) => { clearTimeout(timer); reject(apiError(ex, data)); });
    }).then(text => {
        try { return text ? JSON.parse(text) : null; } catch (_) {
            throw markApi(new Error("the server's answer wasn't JSON"));
        }
    });
}

function markApi(e) {
    e.api = true;
    return e;
}

function apiError(ex, data) {
    const raw = typeof data === "string" ? data : String((ex && ex.message) || "");
    const m = raw.match(/\{.*\}\s*$/s);
    let detail = null;
    try { detail = m ? JSON.parse(m[0]).detail : null; } catch (_) { /* not JSON */ }
    const e = new Error(typeof detail === "string" ? detail : ((ex && (ex.message || ex.problem)) || String(ex)));
    e.status = ex && ex.status;
    return markApi(e);
}

const api = (path, params) => call("GET", path, params);
const errText = e => (e && (e.message || e.problem)) || String(e);

/* ================================================================================================
 * DOM helpers
 * ============================================================================================== */

const $ = (sel, root) => (root || document).querySelector(sel);
const SVGNS = "http://www.w3.org/2000/svg";

/** Build an element. attrs: class, on<event> listeners, other attributes; kids: nodes or text. */
function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "class") el.className = v;
        else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
        else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat(Infinity)) {
        if (kid === null || kid === undefined || kid === false) continue;
        el.append(kid instanceof Node ? kid : String(kid));
    }
    return el;
}

function svgEl(tag, attrs, ...kids) {
    const el = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs || {}))
        if (v !== null && v !== undefined) el.setAttribute(k, v);
    for (const kid of kids.flat(Infinity)) if (kid) el.append(kid instanceof Node ? kid : String(kid));
    return el;
}

function icon(kind) {
    return svgEl("svg", { class: "icon", viewBox: "0 0 16 16", "aria-hidden": "true", focusable: "false" },
                 svgEl("path", { d: ICON_PATHS[kind] || ICON_PATHS.neutral }));
}

/** Status = icon + label (never colour alone). kind: good | warning | critical | info | neutral */
function status(kind, label, title) {
    return h("span", { class: "status s-" + kind, title: title || null }, icon(kind), h("span", null, label));
}

function emptyState(text) {
    return h("p", { class: "empty muted" }, text);
}

/** A table. headers: strings, or { text, cls } for a header cell with a class. */
function table(headers, rows, cls) {
    return h("table", { class: "table" + (cls ? " " + cls : "") },
        h("thead", null, h("tr", null, headers.map(c => typeof c === "string"
            ? h("th", { scope: "col" }, c) : h("th", { scope: "col", class: c.cls || null }, c.text)))),
        h("tbody", null, rows));
}

function focusByKey(root, key) {
    const el = key && root.querySelector(`[data-focus="${CSS.escape(key)}"]`);
    if (el) el.focus();
    return !!el;
}

/** Replace root's content without losing keyboard focus: the new element with the same data-focus
 *  key as the focused one gets the focus back. */
function rerender(root, ...kids) {
    const active = document.activeElement;
    const key = active && active !== document.body && root.contains(active) ? active.dataset.focus : null;
    root.replaceChildren(...kids);
    if (key) focusByKey(root, key);
}

/** Is the user typing in a field inside root? Then a refresh leaves root alone. */
function typingIn(root) {
    const a = document.activeElement;
    return !!a && root.contains(a) && (a.tagName === "INPUT" || a.tagName === "SELECT" || a.tagName === "TEXTAREA");
}

/** Set a live region's text only when it changes, so screen readers announce changes, not every poll. */
function setLive(sel, text) {
    const el = $(sel);
    if (el.textContent !== text) el.textContent = text;
}

const clamp01 = v => Math.min(1, Math.max(0, v));

/* ================================================================================================
 * Formatting
 * ============================================================================================== */

const tFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
const hmFmt = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const tTodayFmt = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });
const tShortFmt = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });

const fmtTime = ms => (ms ? tFmt.format(new Date(ms)) : "–");
// time only for today, otherwise day + hh:mm (for narrow tables)
const fmtTimeShort = ms => {
    if (!ms) return "–";
    const d = new Date(ms);
    return d.toDateString() === new Date().toDateString() ? tTodayFmt.format(d) : tShortFmt.format(d);
};
const num = (n, d) => (n === null || n === undefined ? "–"
    : Number(n).toLocaleString(undefined, { maximumFractionDigits: d === undefined ? 0 : d,
                                            minimumFractionDigits: d === undefined ? 0 : d }));
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function fmtAge(sec) {
    if (sec === null || sec === undefined) return "never";
    if (sec < 2) return "just now";
    if (sec < 60) return Math.round(sec) + " s ago";
    if (sec < 3600) return Math.round(sec / 60) + " min ago";
    if (sec < 86400) return Math.round(sec / 3600) + " h ago";
    return Math.round(sec / 86400) + " d ago";
}

function fmtDur(sec) {
    if (sec === null || sec === undefined) return "–";
    sec = Math.round(sec);
    const d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    if (d) return `${d} d ${hh} h`;
    if (hh) return `${hh} h ${m} min`;
    if (m) return `${m} min`;
    return `${sec} s`;
}

/** A calibration error: in metres when the yard width is known, else as a share of the map width. */
const fmtErr = (frac, metres) => metres !== null && metres !== undefined ? `${num(metres, 1)} m`
    : frac !== null && frac !== undefined ? `${num(frac * 100, 0)} % of the map width` : "–";

const titleCase = k => String(k || "").replace(/_/g, " ").replace(/^./, c => c.toUpperCase());
const isIPv4 = ip => /^(\d{1,3}\.){3}\d{1,3}$/.test(ip || "");

/* ================================================================================================
 * Gateways, dogs and colours
 * ============================================================================================== */

const nodeName = id => (state.nodesById[id] && state.nodesById[id].name) || id || "–";
const isPlaced = n => n.x !== null && n.x !== undefined && n.y !== null && n.y !== undefined;

/** good | info | warning | critical for a gateway's state. */
function nodeKind(n) {
    if (n.state === "online") return "good";
    if (n.state === "sleeping") return "info";
    if (n.state === "stale" && !(n.power && n.power.missed_wake)) return "warning";
    return "critical";
}

function nodeStatus(n) {
    const kind = nodeKind(n);
    if (n.state === "online") return status(kind, "Online");
    if (n.state === "sleeping") {
        const back = n.sleep_until ? " until " + hmFmt.format(new Date(n.sleep_until)) : "";
        return status(kind, "Asleep" + back, SLEEP_REASON[n.power_mode] || SLEEP_REASON.night);
    }
    if (n.state === "stale" && kind === "critical")
        return status(kind, "Didn't wake", n.sleep_until ? "Was due back by " + hmFmt.format(new Date(n.sleep_until)) : null);
    if (n.state === "stale") return status(kind, "Silent", "No message for over 2 minutes");
    return status(kind, "Offline");
}

/** Solar/battery gateways: "4.15 V · panel 5.10 V · Full", or null for one without power monitoring. */
function powerText(n) {
    const p = n.power || {};
    if (!n.power_mode || n.power_mode === "off") return null;
    const v = x => (typeof x === "number" && x > 0 ? x.toFixed(2) + " V" : null);
    return [v(p.batt_v), v(p.panel_v) ? "panel " + v(p.panel_v) : null, MODE_LABEL[n.power_mode] || n.power_mode]
        .filter(Boolean).join(" · ");
}

const isReporting = d => d.age_s !== null && d.age_s < 30 && d.sightings_60s > 0;

function presence(d) {
    const p = d.presence;
    if (p && p.state === "missing") return status("critical", "Missing · not heard " + fmtAge(d.age_s),
                                                  "No gateway has heard this collar for longer than the alert time");
    if (p && p.state === "walk" && !p.walk_until)
        return status("info", "Away since " + tShortFmt.format(new Date(p.away_since || p.since)),
                      "Alerts are off until the dog is heard back home");
    if (p && p.state === "walk")
        return status("info", "On a walk until " + hmFmt.format(new Date(p.walk_until)),
                      "Alerts are off until the dog is heard back home or the walk time runs out");
    if (isReporting(d)) return status("good", "Reporting");
    if (d.age_s !== null && d.age_s < 300) return status("warning", "Quiet · " + fmtAge(d.age_s));
    return status("critical", "Not heard · " + fmtAge(d.age_s));
}

/** Colour slot per dog: follows the collar (sorted by address), never its rank on screen. */
function dogSlot(addr) {
    const addrs = state.dogs.map(d => d.addr).sort();
    const i = addrs.indexOf(addr);
    return (i < 0 ? 0 : i % DOG_SLOTS) + 1;
}

/** Fill a dog <select> (rebuilt only when the dogs change) and return the chosen collar address. */
function syncDogSelect(sel, current) {
    const chosen = current && state.dogs.some(d => d.addr === current) ? current
        : state.dogs.length ? state.dogs[0].addr : null;
    const sig = state.dogs.map(d => d.addr + "|" + d.label).join(",");
    if (sel.dataset.sig !== sig) {
        sel.replaceChildren(...(state.dogs.length ? state.dogs.map(d => h("option", { value: d.addr }, d.label))
                                                  : [h("option", { value: "" }, "no collars yet")]));
        sel.dataset.sig = sig;
    }
    sel.value = chosen || "";
    sel.disabled = !state.dogs.length;
    return chosen;
}

const theme = () => document.documentElement.getAttribute("data-theme") || "light";

// The colour tokens are light-dark() values, so read the colour the browser resolves, per theme.
const colourCache = new Map();
function tokenRgb(name) {
    const key = theme() + name;
    if (!colourCache.has(key)) {
        const probe = h("span", { hidden: true });
        probe.style.color = `var(${name})`;
        document.body.append(probe);
        const m = getComputedStyle(probe).color.match(/[\d.]+/g) || ["37", "125", "224"];
        probe.remove();
        colourCache.set(key, m.slice(0, 3).map(Number));
    }
    return colourCache.get(key);
}

/* ================================================================================================
 * Page frame: theme, banner, notices, server status, tabs, refresh loop
 * ============================================================================================== */

/* Follow Cockpit's light/dark setting (it keeps it in localStorage "shell:style"). */
function followCockpitTheme() {
    const mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    function apply(style) {
        let st = style;
        if (!st) {
            try { st = window.localStorage.getItem("shell:style"); } catch (_) { st = null; }
        }
        st = st || "auto";
        const dark = st === "dark" || (st === "auto" && mq && mq.matches);
        const next = dark ? "dark" : "light";
        if (theme() === next && document.documentElement.hasAttribute("data-theme")) return;
        document.documentElement.setAttribute("data-theme", next);
        onThemeChange();
    }
    apply();
    window.addEventListener("storage", e => { if (e.key === "shell:style") apply(); });
    window.addEventListener("cockpit-style", e => { if (e.detail && e.detail.style) apply(e.detail.style); });
    if (mq && mq.addEventListener) mq.addEventListener("change", () => apply());
}

function onThemeChange() {
    if (tab !== "overview") return;      // (also: not before the first render)
    renderHeatLegend();
    drawHeat();
}

/* The banner shows what the refresh loop found (server unreachable, a tab that failed to load) and is
 * set only by it. The outcome of an action goes to the notice instead, which has its own timeout. */
let bannerText = null;
function setBanner(text) {
    if (text === bannerText) return;
    bannerText = text;
    const b = $("#banner");
    b.replaceChildren();
    if (text) b.append(icon("critical"), h("span", null, text));
    b.hidden = !text;
}

let noticeTimer = null;
function notify(kind, text) {
    clearTimeout(noticeTimer);
    $("#notice").replaceChildren(h("div", { class: "notice s-" + kind }, icon(kind), h("span", null, text),
        h("button", { type: "button", class: "btn btn-link small", onclick: clearNotice }, "Dismiss")));
    noticeTimer = setTimeout(clearNotice, NOTICE_MS[kind] || 10000);
}
function clearNotice() {
    clearTimeout(noticeTimer);
    $("#notice").replaceChildren();
}

function renderServerStatus(err) {
    const el = $("#server-status");
    if (err || !state.health) {
        el.replaceChildren(status("critical", "Server unreachable"));
        setLive("#conn-live", "Disconnected: the dogtrack server can't be reached.");
        return;
    }
    const hl = state.health;
    const parts = [hl.demo ? status("info", "Demo data", "Simulated gateways and dogs (server started with --demo)")
                   : hl.mqtt.connected ? status("good", "Receiving")
                   : status("critical", "MQTT disconnected", hl.mqtt.last_error)];
    const facts = [`Server ${hl.version}`, `up ${fmtDur(hl.uptime_s)}`];
    if (state.rate !== null) facts.push(`${num(state.rate, 1)} msg/s`);
    parts.push(h("span", { class: "muted" }, facts.join(" · ")));
    el.replaceChildren(...parts);
    setLive("#conn-live", "Connected to the dogtrack server.");
}

function currentTab() {
    const p = (cockpit.location.path || [])[0];
    return TABS.includes(p) ? p : "overview";
}

const goTab = t => cockpit.location.go(t === "overview" ? [] : [t]);

function showTab(t) {
    tab = t;
    for (const b of document.querySelectorAll(".tabs [data-tab]")) {
        const on = b.dataset.tab === t;
        b.setAttribute("aria-selected", on ? "true" : "false");
        b.tabIndex = on ? 0 : -1;
    }
    for (const name of TABS) $("#tab-" + name).hidden = name !== t;
    refresh();
}

function onTabKey(e) {
    const i = TABS.indexOf(e.currentTarget.dataset.tab);
    const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: TABS.length - 1 }[e.key];
    if (to === undefined) return;
    e.preventDefault();
    const next = TABS[(to + TABS.length) % TABS.length];
    goTab(next);
    $("#tab-btn-" + next).focus();
}

/** Poll: health and gateways for every tab, then the tab on screen. */
async function refresh() {
    if (busy) { again = true; return; }
    busy = true;
    clearTimeout(pollTimer);
    try {
        if (await loadServer()) await renderTab();
    } finally {
        busy = false;
        if (again) { again = false; pollTimer = setTimeout(refresh, 0); }
        else if (!document.hidden) pollTimer = setTimeout(refresh, INTERVAL_MS[tab] || 10000);
    }
}

async function loadServer() {
    try {
        const [health, nodes] = await Promise.all([api("/health"), api("/nodes")]);
        const now = Date.now();
        if (state.prevRx && health.mqtt.received >= state.prevRx.n && now > state.prevRx.t)
            state.rate = (health.mqtt.received - state.prevRx.n) / ((now - state.prevRx.t) / 1000);
        state.prevRx = { n: health.mqtt.received, t: now };
        state.health = health;
        state.nodes = nodes;
        state.nodesById = Object.fromEntries(nodes.map(n => [n.id, n]));
        renderServerStatus();
        return true;
    } catch (e) {
        if (!e.api) console.error(e);
        renderServerStatus(e);
        setBanner(READ_ONLY ? `Can't reach the dogtrack server (${errText(e)}).`
                            : `Can't reach the dogtrack server on port 8080 (${errText(e)}). Is the dogtrack container running?`);
        return false;
    }
}

async function renderTab() {
    try {
        await RENDER[tab]();
        setBanner(null);
    } catch (e) {
        if (!e.api) console.error(e);          // a bug in the page, not the server: keep the trace
        setBanner(`Couldn't load ${TAB_LABEL[tab]}: ${errText(e)}`);
    }
}

/* ================================================================================================
 * Overview: yard map
 * ============================================================================================== */

async function renderOverview() {
    const wantPositions = Date.now() - state.posFetchedAt > 60000 || state.posHours !== state.heatHours;
    const [site, dogs, events, positions, calib] = await Promise.all([
        api("/site"), api("/dogs"), api("/events", { limit: 10 }),
        wantPositions ? api("/positions", { hours: state.heatHours }) : null,
        state.calibrating ? api("/calibration") : null,
    ]);
    state.site = site;
    state.dogs = dogs;
    if (positions) {
        state.positions = positions;
        state.posFetchedAt = Date.now();
        state.posHours = state.heatHours;
    }
    if (calib) setCalib(calib);
    if (!site.has_image) {
        state.siteImageUpdated = state.siteImageError = null;
        showMapImage(false);
    } else if (site.updated !== state.siteImageUpdated) {
        await loadSiteImage(site.updated);
    }

    renderHeatDogSelect();
    renderMarkers();
    drawHeat();
    renderMapNote();
    renderCollars();
    renderGateways();
    if (state.editing) renderEditNodes();
    if (state.calibrating) renderCalibration();
    $("#ov-events").replaceChildren(eventsTable(events, true));
}

/** Fetch and show the yard picture. A picture that fails is not fetched again until it changes. */
async function loadSiteImage(updated) {
    state.siteImageUpdated = updated;
    state.siteImageError = null;
    try {
        const r = await api("/site/image");
        const img = $("#map-img");
        await new Promise((resolve, reject) => {
            img.onload = resolve;
            img.onerror = () => reject(new Error("the picture could not be decoded"));
            img.src = r.data_url;
        });
        $("#map-stage").style.aspectRatio = `${img.naturalWidth} / ${img.naturalHeight}`;
        showMapImage(true);
    } catch (e) {
        state.siteImageError = errText(e);
        showMapImage(false);
    }
}

function showMapImage(on) {
    $("#map-img").hidden = !on;
    $("#map-blank").hidden = on;
    if (!on) $("#map-stage").style.aspectRatio = "16 / 10";
}

function renderMapNote() {
    const placed = state.nodes.filter(isPlaced).length;
    const lines = [];
    if (state.siteImageError)
        lines.push(`The yard picture couldn't be shown (${state.siteImageError}). Reload the page to try again` +
                   (READ_ONLY ? "." : ", or choose another picture in Edit layout."));
    else if (!state.site.has_image)
        lines.push(READ_ONLY ? "No yard picture yet. It is added in Cockpit."
                             : "No yard picture yet. Choose Edit layout to add a photo, satellite view or plan.");
    if (!placed) lines.push(READ_ONLY ? "The gateways haven't been placed on the map yet, so there are no position estimates."
                                      : "Place the gateways on the map (Edit layout) to start position estimates.");
    const msg = $("#map-msg");
    msg.replaceChildren(...lines.map(t => h("p", null, t)));
    msg.hidden = !lines.length || ((state.editing || state.calibrating) && !state.siteImageError);

    let note = "";
    if (placed === 1) note = "With one gateway placed, every estimate sits on that gateway.";
    else if (placed === 2) note = "With two gateways placed, estimates can only fall on the line between them. " +
                                  "Add gateways around the yard for a 2-D picture.";
    else if (placed > 2) note = "Positions are estimated from signal strength, so expect a few metres of error.";
    const cal = state.site && state.site.calibration;
    if (state.calibrating) note = "Dimmed areas aren't covered by a recorded spot yet. The dog marker shows where the current estimate puts the collar.";
    else if (cal && cal.active) note = `Positions come from the calibration walk (${cal.points_done} spots` +
        (cal.typical_error !== null ? `, typically within ${fmtErr(cal.typical_error, cal.typical_error_m)})` : ")") + ".";
    $("#map-note").textContent = note;
}

function setMarkerPos(el, x, y) {
    el.style.left = (x * 100) + "%";
    el.style.top = (y * 100) + "%";
}

function renderMarkers() {
    const layer = $("#map-markers");
    const keep = new Set();
    for (const n of state.nodes) if (isPlaced(n)) keep.add(renderNodeMarker(layer, n));
    for (const d of state.dogs) if (d.position && d.position.age_s <= 3600) keep.add(renderDogMarker(layer, d));
    for (const el of [...layer.children]) if (!keep.has(el.dataset.key)) el.remove();
    $("#map-stage").classList.toggle("placing", !!state.placing);
}

/** The marker element for key, made with make() the first time. Markers are kept between refreshes. */
function markerEl(layer, key, make) {
    let el = layer.querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (!el) {
        el = make();
        el.dataset.key = key;
        layer.append(el);
    }
    return el;
}

function renderNodeMarker(layer, n) {
    const key = "node:" + n.id;
    const el = markerEl(layer, key, () => {
        const m = h("div", { class: "marker node-marker", "data-id": n.id },
                    h("span", { class: "node-pin" }, gatewayGlyph()), h("span", { class: "marker-label" }));
        if (!READ_ONLY) {
            m.addEventListener("pointerdown", startDrag);
            m.addEventListener("keydown", onMarkerKey);
            m.addEventListener("blur", onMarkerBlur);
        }
        return m;
    });
    const kind = nodeKind(n);
    const moving = state.moving && state.moving.id === n.id ? state.moving : null;
    el.className = `marker node-marker st-${kind}` + (state.editing ? " editable" : "") +
                   (moving && moving.drag ? " dragging" : "");
    el.querySelector(".marker-label").replaceChildren(icon(kind), h("span", null, nodeName(n.id)));
    el.title = `${nodeName(n.id)} (${n.id}) · ${titleCase(n.state)} · last message ${fmtAge(n.last_seen_age_s)}`;
    if (state.editing) {                 // movable by keyboard too, but only while editing
        el.tabIndex = 0;
        el.setAttribute("role", "button");
        el.setAttribute("aria-label", `${nodeName(n.id)}: drag, or move with the arrow keys and press Enter to save`);
    } else {
        el.removeAttribute("tabindex");
        el.removeAttribute("role");
        el.removeAttribute("aria-label");
    }
    setMarkerPos(el, moving ? moving.x : n.x, moving ? moving.y : n.y);
    return key;
}

function renderDogMarker(layer, d) {
    const key = "dog:" + d.addr, p = d.position;
    const el = markerEl(layer, key, () => h("div", { class: "marker dog-marker" },
                                            h("span", { class: "dog-pin" }), h("span", { class: "marker-label" })));
    const fresh = p.age_s < 60;
    el.className = `marker dog-marker slot-${dogSlot(d.addr)}` + (fresh ? "" : " stale");
    el.querySelector(".dog-pin").textContent = (d.label || "?").trim().charAt(0).toUpperCase();
    el.querySelector(".marker-label").textContent = fresh ? d.label : `${d.label} · ${fmtAge(p.age_s)}`;
    el.title = `${d.label}: estimated from ${plural(p.nodes, "gateway")}, ${fmtAge(p.age_s)}`;
    setMarkerPos(el, p.x, p.y);
    return key;
}

function gatewayGlyph() {
    return svgEl("svg", { viewBox: "0 0 16 16", "aria-hidden": "true", class: "glyph" }, svgEl("path", { d: GATEWAY_GLYPH }));
}

/* ================================================================================================
 * Overview: heatmap
 * ============================================================================================== */

function renderHeatDogSelect() {
    state.heatDog = syncDogSelect($("#heat-dog"), state.heatDog);
    $("#heat-legend").hidden = !state.showHeat || !state.heatDog || state.calibrating;
    renderHeatLegend();
}

/** Heatmap colour at intensity t (0..1): from a light tint of the dog's hue to a dark shade, and from
 *  clear to 85 % opaque. The legend uses the same function, so it matches the map. */
function heatRgba(hue, t) {
    const rgb = hue.map(c => {
        const light = c + (255 - c) * 0.6, dark = c * 0.62;
        return Math.round(light + (dark - light) * t);
    });
    return [...rgb, 0.85 * Math.min(1, t / 0.35)];
}

function renderHeatLegend() {
    if (!state.heatDog) return;
    const hue = tokenRgb(`--series-${dogSlot(state.heatDog)}`);
    const stops = [0.02, 0.15, 0.35, 0.6, 1].map(t => {
        const [r, g, b, a] = heatRgba(hue, t);
        return `rgba(${r}, ${g}, ${b}, ${a.toFixed(2)}) ${Math.round(t * 100)}%`;
    });
    $("#heat-ramp").style.background = `linear-gradient(90deg, ${stops.join(", ")})`;
}

// The heatmap at grid resolution, reused until the dog, the positions, the grid or the theme change
// (a resize only scales it again).
let heatCache = { key: null, canvas: null };

function heatLayer(dog, W, H) {
    const GW = HEAT_GRID_W, GH = Math.max(1, Math.round(GW * H / W));
    const key = [dog, state.posFetchedAt, GW, GH, theme()].join("|");
    if (heatCache.key === key) return heatCache.canvas;

    // bin the points per grid cell first, then spread each occupied cell once
    const counts = new Float32Array(GW * GH);
    for (const [, x, y] of state.positions[dog] || [])
        counts[Math.round(clamp01(y) * (GH - 1)) * GW + Math.round(clamp01(x) * (GW - 1))] += 1;
    const grid = new Float32Array(GW * GH);
    for (let i = 0; i < counts.length; i++) {
        const c = counts[i];
        if (!c) continue;
        const cx = i % GW, cy = (i - cx) / GW;
        for (const [dx, dy, w] of HEAT_KERNEL) {
            const gx = cx + dx, gy = cy + dy;
            if (gx >= 0 && gy >= 0 && gx < GW && gy < GH) grid[gy * GW + gx] += w * c;
        }
    }
    let max = 0;
    for (const v of grid) if (v > max) max = v;

    let canvas = null;
    if (max) {
        const hue = tokenRgb(`--series-${dogSlot(dog)}`);
        canvas = document.createElement("canvas");
        canvas.width = GW;
        canvas.height = GH;
        const sctx = canvas.getContext("2d");
        const img = sctx.createImageData(GW, GH);
        for (let i = 0; i < grid.length; i++) {
            const t = Math.sqrt(grid[i] / max);           // sqrt: brief visits stay visible next to the dog bed
            if (t < 0.01) continue;
            const [r, g, b, a] = heatRgba(hue, t);
            img.data.set([r, g, b, Math.round(255 * a)], i * 4);
        }
        sctx.putImageData(img, 0, 0);
    }
    heatCache = { key, canvas };
    return canvas;
}

function drawHeat() {
    const stage = $("#map-stage"), cv = $("#map-heat");
    const W = stage.clientWidth, H = stage.clientHeight;
    const dpr = window.devicePixelRatio || 1;
    cv.width = Math.max(1, Math.round(W * dpr));             // (also clears it)
    cv.height = Math.max(1, Math.round(H * dpr));
    if (!W || !H) return;
    const ctx = cv.getContext("2d");
    if (state.calibrating) { drawCoverage(ctx, W, H, dpr); return; }
    if (!state.showHeat || !state.heatDog) return;
    const layer = heatLayer(state.heatDog, W, H);
    if (!layer) return;
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(layer, 0, 0, cv.width, cv.height);
}

/* ================================================================================================
 * Overview: layout editing (yard picture, placing and moving gateways)
 * ============================================================================================== */

function stageFraction(ev) {
    const r = $("#map-stage").getBoundingClientRect();
    return [clamp01((ev.clientX - r.left) / r.width), clamp01((ev.clientY - r.top) / r.height)];
}

async function saveNode(id, patch) {
    try {
        const r = await call("PATCH", "/nodes/" + encodeURIComponent(id), null, patch);
        if (state.nodesById[id]) Object.assign(state.nodesById[id], r);
        return true;
    } catch (e) {
        notify("critical", `Couldn't save ${nodeName(id)}: ${errText(e)}`);
        return false;
    }
}

/** Save the position a gateway was dragged or nudged to (state.moving). */
async function commitMove() {
    const m = state.moving;
    if (!m || m.saving) return;
    m.saving = true;                     // (Enter, then a blur while it saves: save once)
    await saveNode(m.id, { x: m.x, y: m.y });
    if (state.moving === m) state.moving = null;
    refresh();
}

function startDrag(ev) {
    if (!state.editing || ev.button !== 0) return;
    const el = ev.currentTarget, id = el.dataset.id, n = state.nodesById[id];
    if (!n) return;
    ev.preventDefault();
    const x0 = ev.clientX, y0 = ev.clientY, home = { x: n.x, y: n.y };
    let moved = false;
    el.setPointerCapture(ev.pointerId);
    const move = e => {
        if (!moved && Math.hypot(e.clientX - x0, e.clientY - y0) <= DRAG_THRESHOLD_PX) return;
        moved = true;
        const [x, y] = stageFraction(e);
        state.moving = { id, x, y, drag: true };
        el.classList.add("dragging");
        setMarkerPos(el, x, y);
    };
    const end = (e, save) => {
        el.removeEventListener("pointermove", move);
        el.removeEventListener("pointerup", up);
        el.removeEventListener("pointercancel", cancel);
        el.classList.remove("dragging");
        if (save && moved) {
            const [x, y] = stageFraction(e);
            state.moving = { id, x, y, drag: true };
            setMarkerPos(el, x, y);
            commitMove();
        } else {                          // just a click, or the browser took the pointer away: put it back
            if (state.moving && state.moving.id === id) state.moving = null;
            setMarkerPos(el, home.x, home.y);
        }
    };
    const up = e => end(e, true);
    const cancel = e => end(e, false);
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
    el.addEventListener("pointercancel", cancel);
}

/** Keyboard moving while editing: arrow keys nudge (Shift: further), Enter saves, Escape puts it back. */
function onMarkerKey(ev) {
    if (!state.editing) return;
    const el = ev.currentTarget, id = el.dataset.id, n = state.nodesById[id];
    if (!n) return;
    const cur = state.moving && state.moving.id === id ? state.moving : null;
    const step = ev.shiftKey ? NUDGE_STEP_BIG : NUDGE_STEP;
    const d = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[ev.key];
    if (d) {
        ev.preventDefault();
        const from = cur || n;
        state.moving = { id, x: clamp01(from.x + d[0]), y: clamp01(from.y + d[1]) };
        setMarkerPos(el, state.moving.x, state.moving.y);
    } else if (ev.key === "Enter" && cur) {
        ev.preventDefault();
        commitMove();
    } else if (ev.key === "Escape" && cur) {
        ev.preventDefault();
        state.moving = null;
        setMarkerPos(el, n.x, n.y);
    }
}

function onMarkerBlur(ev) {
    const m = state.moving;
    if (m && !m.drag && m.id === ev.currentTarget.dataset.id) commitMove();     // tabbing away keeps the move
}

async function onStageClick(ev) {
    if (ev.target.closest(".marker")) return;          // the end of a drag, or a click on a gateway
    if (state.calibrating) { const [x, y] = stageFraction(ev); recordSpot(x, y); return; }
    if (!state.placing) return;
    const [x, y] = stageFraction(ev);
    const id = state.placing;
    state.placing = null;
    await saveNode(id, { x, y });
    refresh();
}

function setEditing(on) {
    if (on && state.calibrating) setCalibrating(false);
    if (!on && state.moving) commitMove();
    state.editing = on;
    state.placing = null;
    $("#edit-panel").hidden = !on;
    $("#edit-layout").hidden = on;
    $("#calibrate").hidden = on;
    $("#map-stage").classList.toggle("editing", on);
    $("#overview-grid").classList.toggle("editing", on);
    if (on) {
        $("#yard-width").value = state.site && state.site.width_m ? state.site.width_m : "";
        renderEditNodes();
    }
    renderMarkers();
    renderMapNote();
}

function renderEditNodes() {
    const box = $("#edit-nodes");
    if (typingIn(box)) return;                        // don't clobber a name being typed
    rerender(box, state.nodes.length
        ? table(["Name", "Node", "Map", ""], state.nodes.map(editNodeRow), "compact")
        : emptyState("No gateways have reported yet."));
}

function editNodeRow(n) {
    const placed = isPlaced(n);
    const nameIn = h("input", { type: "text", value: n.name || "", placeholder: n.id, maxlength: "40",
                                "aria-label": `Name for ${n.id}`, "data-focus": "name:" + n.id });
    nameIn.addEventListener("change", () => {
        const v = nameIn.value.trim();
        if ((v || null) !== (n.name || null)) saveNode(n.id, { name: v });
    });
    nameIn.addEventListener("keydown", e => { if (e.key === "Enter") nameIn.blur(); });
    return h("tr", null,
        h("td", null, nameIn),
        h("td", { class: "mono muted" }, n.id),
        h("td", null, placed ? status("good", "On the map") : status("neutral", "Not placed")),
        h("td", { class: "actions" },
          h("button", { type: "button", class: "btn btn-secondary", "data-focus": "place:" + n.id,
                        onclick: () => togglePlacing(n.id) },
            state.placing === n.id ? "Click the map…" : placed ? "Move" : "Place"),
          placed ? h("button", { type: "button", class: "btn btn-link", "data-focus": "remove:" + n.id,
                                 onclick: () => removeFromMap(n.id) }, "Remove from map") : null));
}

function togglePlacing(id) {
    state.placing = state.placing === id ? null : id;
    renderEditNodes();
    renderMarkers();
}

async function removeFromMap(id) {
    await saveNode(id, { clear_position: true });
    focusByKey($("#edit-nodes"), "place:" + id);       // its own button is about to go
    refresh();
}

async function uploadImage(file) {
    const st = $("#img-status");
    if (!file) return;
    if (!/^image\/(png|jpeg|webp)$/.test(file.type)) { st.textContent = "Use a PNG, JPEG or WebP image."; return; }
    st.textContent = "Preparing…";
    try {
        const dataUrl = await new Promise((resolve, reject) => {
            const fr = new FileReader();
            fr.onload = () => resolve(fr.result);
            fr.onerror = () => reject(fr.error);
            fr.readAsDataURL(file);
        });
        const img = await new Promise((resolve, reject) => {
            const i = new Image();
            i.onload = () => resolve(i);
            i.onerror = () => reject(new Error("that file could not be read as an image"));
            i.src = dataUrl;
        });
        const scale = Math.min(1, 2400 / Math.max(img.naturalWidth, img.naturalHeight));
        const w = Math.round(img.naturalWidth * scale), hh = Math.round(img.naturalHeight * scale);
        const cv = document.createElement("canvas");
        cv.width = w;
        cv.height = hh;
        cv.getContext("2d").drawImage(img, 0, 0, w, hh);
        const out = cv.toDataURL("image/jpeg", 0.85);
        st.textContent = `Uploading ${num(out.length * 0.75 / 1024)} KB…`;
        await call("PUT", "/site/image", null, { data_url: out, width: w, height: hh });
        st.textContent = `Saved (${w} × ${hh} px).`;
        state.siteImageUpdated = null;
        refresh();
    } catch (e) {
        st.textContent = "Upload failed: " + errText(e);
    }
}

async function saveYardWidth() {
    const v = Number($("#yard-width").value);
    try {
        await call("PATCH", "/site", null, { width_m: v > 0 ? v : null });
        $("#img-status").textContent = v > 0 ? `Width saved: ${num(v, 1)} m.` : "Width cleared.";
    } catch (e) { notify("critical", "Couldn't save the width: " + errText(e)); }
}

/* ================================================================================================
 * Overview: calibration walk (server: calibration.py)
 * Record the collar's fingerprint at spots clicked on the map.
 * ============================================================================================== */

let calibTicker = null;

function setCalib(c) {
    state.calib = c;
    state.calibClockOffset = c.now - Date.now();       // server time minus ours, for the countdown
}

async function loadCalibration() {
    setCalib(await api("/calibration"));
}

function setCalibrating(on) {
    if (on && state.editing) setEditing(false);
    state.calibrating = on;
    state.calibMsg = null;
    $("#calib-panel").hidden = !on;
    $("#calibrate").hidden = on;
    $("#edit-layout").hidden = on;
    $("#map-stage").classList.toggle("calibrating", on);
    $("#overview-grid").classList.toggle("editing", on);
    renderHeatDogSelect();
    if (!on) {
        syncCalibTicker();
        $("#calib-spots").replaceChildren();
        setLive("#calib-live", "");
        drawHeat();
        renderMapNote();
        return;
    }
    loadCalibration().then(() => { renderCalibration(); drawHeat(); renderMapNote(); },
                           e => notify("critical", "Couldn't load the calibration: " + errText(e)));
}

function calibRemaining() {
    const rec = state.calib && state.calib.recording;
    return rec ? Math.max(0, (rec.ends - (Date.now() + (state.calibClockOffset || 0))) / 1000) : 0;
}

/** Spot numbers as the user sees them (1 = first recorded). */
const spotNumbers = c => new Map(c.points.map((p, i) => [p.id, i + 1]));

function spotSummary(p) {
    const heard = Object.entries(p.rssi || {});
    if (p.status === "recording") return "recording…";
    if (!heard.length) return "not heard by any gateway";
    const best = heard.reduce((a, b) => (b[1].median > a[1].median ? b : a));
    return `${plural(heard.length, "gateway")} · loudest ${nodeName(best[0])} ${num(best[1].median)} dBm`;
}

function renderCalibration() {
    if (!state.calibrating || !state.calib) return;
    const c = state.calib, numbered = spotNumbers(c);
    state.calibCollar = syncDogSelect($("#calib-collar"), state.calibCollar);

    $("#calib-spots").replaceChildren(...c.points.map(p => {
        const el = h("div", { class: `calib-spot st-${p.status}`, title: `Spot ${numbered.get(p.id)}: ${spotSummary(p)}` },
                     String(numbered.get(p.id)));
        setMarkerPos(el, p.x, p.y);
        return el;
    }));
    renderCalibStatus();
    $("#calib-warnings").replaceChildren(...c.warnings.map(w =>
        h("div", { class: "small" }, status("warning", nodeName(w.node_id)), " ", w.text)));
    rerender($("#calib-list"), c.points.length
        ? h("div", { class: "table-scroll tall" },
            table(["#", "Recorded", "Heard by", "Check", ""], [...c.points].reverse().map(p => spotRow(p, numbered)), "compact"))
        : emptyState("No spots yet."));
    syncCalibTicker();
}

/** The status line. Redrawn every second while a spot records; the live region only announces changes. */
function renderCalibStatus() {
    const c = state.calib;
    if (!state.calibrating || !c) return;
    const st = $("#calib-status"), numbered = spotNumbers(c);
    const done = c.points.filter(p => p.status === "done").length;
    let live;
    if (c.recording) {
        const left = calibRemaining();
        const bar = h("span", { class: "meter wide", role: "progressbar", "aria-label": "Recording",
                                "aria-valuemin": "0", "aria-valuemax": String(c.record_s),
                                "aria-valuenow": String(Math.round(c.record_s - left)) }, h("span", { class: "meter-fill" }));
        bar.firstChild.style.width = (100 * (1 - left / c.record_s)) + "%";
        live = `Recording spot ${numbered.get(c.recording.id)}. Keep away from the collar.`;
        st.replaceChildren(status("info", `Recording spot ${numbered.get(c.recording.id)}`), bar,
                           h("span", null, `${Math.ceil(left)} s left. Keep away from the collar.`));
    } else if (state.calibMsg) {
        live = state.calibMsg.text;
        st.replaceChildren(status(state.calibMsg.kind, state.calibMsg.text));
    } else if (!state.dogs.length) {
        live = "No collar has been heard yet, so there's nothing to calibrate with.";
        st.replaceChildren(status("warning", live));
    } else {
        const need = Math.max(0, c.min_points - done);
        const head = need ? `${plural(done, "spot")} recorded. Positions switch to the calibration after ${need} more.`
                          : `${plural(done, "spot")} recorded. Positions use the calibration.`;
        const last = c.points[c.points.length - 1];
        live = (last && last.status === "failed" ? `Spot ${numbered.get(last.id)} wasn't heard by any gateway. ` : "") + head;
        const parts = [status(need ? "neutral" : "good", head)];
        if (c.typical_error !== null)
            parts.push(h("span", { class: "muted" }, ` Check: a spot left out is placed within about ${fmtErr(c.typical_error, c.typical_error_m)}.`));
        parts.push(h("span", { class: "muted" }, " Click the map where the collar is to record a spot."));
        st.replaceChildren(...parts);
    }
    setLive("#calib-live", live);
}

function spotRow(p, numbered) {
    return h("tr", { class: p.status === "failed" ? "dim" : null },
        h("td", null, String(numbered.get(p.id))),
        h("td", { class: "nowrap" }, fmtTimeShort(p.started)),
        h("td", null, p.status === "failed" ? status("critical", "Not heard", "No gateway heard the collar at least twice")
                                            : spotSummary(p)),
        h("td", { class: "nowrap", title: "Where the calibration puts this spot when it is left out" },
          p.error !== null && p.error !== undefined ? `${fmtErr(p.error, p.error_m)} off` : "–"),
        h("td", { class: "actions" }, p.status === "recording" ? null
            : h("button", { type: "button", class: "btn btn-link small", "data-focus": "spot:" + p.id,
                            onclick: () => deleteSpot(p.id) }, "Delete")));
}

/* While a spot records, a local 1 s ticker counts down in #calib-status (the poll keeps its own pace).
 * Once the time is up it reloads the calibration every 2 s until the server has the result. */
function syncCalibTicker() {
    const recording = state.calibrating && state.calib && state.calib.recording;
    if (recording && !calibTicker) calibTicker = setInterval(tickCalib, 1000);
    if (!recording && calibTicker) { clearInterval(calibTicker); calibTicker = null; }
}

function tickCalib() {
    if (!state.calibrating || !state.calib || !state.calib.recording) { syncCalibTicker(); return; }
    renderCalibStatus();
    if (calibRemaining() <= 0 && Date.now() - state.calibEndPoll > 2000) {
        state.calibEndPoll = Date.now();
        loadCalibration().then(() => { renderCalibration(); drawHeat(); }, () => {});
    }
}

async function recordSpot(x, y) {
    const addr = state.calibCollar;
    if (!addr) return;
    if (state.calib && state.calib.recording) {
        state.calibMsg = { kind: "warning", text: "Wait for the current spot to finish." };
        renderCalibStatus();
        return;
    }
    state.calibMsg = null;
    try {
        await call("POST", "/calibration/points", null, { addr, x, y });
    } catch (e) {
        state.calibMsg = { kind: "critical", text: errText(e) };
    }
    await loadCalibration().catch(() => {});
    renderCalibration();
    refresh();
}

async function deleteSpot(id) {
    try { await call("DELETE", "/calibration/points/" + id); } catch (e) { notify("critical", "Couldn't delete the spot: " + errText(e)); }
    await loadCalibration().catch(() => {});
    renderCalibration();
    drawHeat();
}

async function clearCalibration() {
    if (!window.confirm("Delete every calibration spot? Positions go back to the rough gateway-based estimate until you record new ones."))
        return;
    try { await call("DELETE", "/calibration"); } catch (e) { notify("critical", "Couldn't start over: " + errText(e)); }
    await loadCalibration().catch(() => {});
    renderCalibration();
    drawHeat();
}

/** While calibrating: dim the parts of the yard that no recorded spot covers yet. */
function drawCoverage(ctx, W, H, dpr) {
    const c = state.calib;
    const spots = c ? c.points.filter(p => p.status === "done") : [];
    ctx.fillStyle = "rgba(0, 0, 0, 0.35)";
    ctx.fillRect(0, 0, W * dpr, H * dpr);
    if (!spots.length || !c.coverage_radius) return;
    ctx.globalCompositeOperation = "destination-out";
    const r = c.coverage_radius * W * dpr;
    for (const p of spots) {
        const g = ctx.createRadialGradient(p.x * W * dpr, p.y * H * dpr, 0, p.x * W * dpr, p.y * H * dpr, r);
        g.addColorStop(0, "rgba(0,0,0,1)");
        g.addColorStop(0.7, "rgba(0,0,0,1)");
        g.addColorStop(1, "rgba(0,0,0,0)");
        ctx.fillStyle = g;
        ctx.beginPath();
        ctx.arc(p.x * W * dpr, p.y * H * dpr, r, 0, 2 * Math.PI);
        ctx.fill();
    }
    ctx.globalCompositeOperation = "source-over";
}

/* ================================================================================================
 * Overview: collars
 * ============================================================================================== */

// The outcome of a "Check now" stays on the collar's card for a minute.
const checkNotes = {};

function renderCollars() {
    const reporting = state.dogs.filter(isReporting).length;
    $("#collar-summary").textContent = state.dogs.length ? `${reporting} of ${state.dogs.length} reporting` : "";
    const list = $("#collars");
    if (state.renaming || typingIn(list)) return;      // don't clobber typing
    rerender(list, ...(state.dogs.length ? state.dogs.map(collarCard)
        : [emptyState("No collars heard yet. A collar appears here the first time a gateway hears it.")]));
}

function collarCard(d) {
    const recent = d.nodes.filter(n => n.age_s !== null && n.age_s < 60);
    const nameEl = h("span", { class: "dog-name" }, d.label);
    const renameBtn = READ_ONLY ? null
        : h("button", { type: "button", class: "btn btn-link small", "data-focus": "rename:" + d.addr },
            d.dog_name ? "Rename" : "Name this dog");
    if (renameBtn) renameBtn.addEventListener("click", () => startRename(d, nameEl, renameBtn));
    return h("div", { class: "collar" },
        h("div", { class: "collar-head" },
          h("span", { class: `dog-dot slot-${dogSlot(d.addr)}`, "aria-hidden": "true" }),
          h("div", { class: "collar-title" }, nameEl,
            h("span", { class: "muted small" }, [d.tracker_id ? `Tractive ${d.tracker_id}` : "Collar", d.addr].join(" · "))),
          renameBtn),
        h("div", { class: "collar-status" }, presence(d), walkButtons(d)),
        h("dl", { class: "facts" },
          h("dt", null, "Battery"),
          h("dd", null, batteryText(d), checkButton(d), checkNote(d)),
          h("dt", null, "Last minute"),
          h("dd", null, `${num(d.sightings_60s)} adverts heard, from ${plural(recent.length, "gateway")}`),
          h("dt", null, "Position"),
          h("dd", null, d.position ? `${fmtAge(d.position.age_s)}, from ${plural(d.position.nodes, "gateway")}`
                                   : "no estimate yet")),
        signalTable(d));
}

function signalBar(rssi) {
    // -100 dBm (nothing) .. -40 dBm (next to it)
    const t = rssi === null || rssi === undefined ? 0 : clamp01((rssi + 100) / 60);
    const bar = h("span", { class: "meter", role: "img", "aria-label": `${num(rssi)} dBm` }, h("span", { class: "meter-fill" }));
    bar.firstChild.style.width = (t * 100) + "%";
    return bar;
}

function signalTable(d) {
    if (!d.nodes.length) return null;
    const perMin = `The collar sends about ${num(60 / COLLAR_INTERVAL_S)} per minute`;
    return table(["Gateway", "Signal", { text: "Per min", cls: "num" }, { text: "Heard", cls: "num" }],
        d.nodes.map(n => h("tr", { class: n.age_s > 60 ? "dim" : null },
            h("td", null, nodeName(n.node_id)),
            h("td", { class: "signal" }, signalBar(n.rssi_avg), h("span", { class: "num" }, `${num(n.rssi_avg)} dBm`)),
            h("td", { class: "num", title: perMin }, num(n.rate_per_min)),
            h("td", { class: "num" }, fmtAge(n.age_s).replace(/ ago$/, "")))),
        "compact signal-table");
}

function batteryText(d) {
    const c = d.collar || {};
    const parts = [];
    const known = c.battery_pct !== null && c.battery_pct !== undefined;
    if (known) parts.push(`${c.battery_pct} % · ${fmtTimeShort(c.battery_at)}`);
    if (c.check && !c.check.ok)
        parts.push(`last check failed ${fmtTimeShort(c.check.at)}: ${CHECK_REASONS[c.check.reason] || c.check.reason}`);
    const text = parts.length ? parts.join(" · ") : "not checked yet";
    return known && c.battery_pct <= 20 ? status("warning", text)
        : h("span", { title: c.fw_rev ? "Collar firmware " + c.fw_rev : null }, text);
}

function checkNote(d) {
    const n = checkNotes[d.addr];
    if (!n || Date.now() > n.until) return null;
    return h("div", { class: "small" }, status(n.kind, n.text));
}

function checkButton(d) {
    if (READ_ONLY || !d.presence) return null;          // only named dogs
    const btn = h("button", { type: "button", class: "btn btn-link small", "data-focus": "check:" + d.addr,
                              title: "Connect to the collar now and read its battery. It goes quiet for a few seconds." },
                  "Check now");
    btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "Checking…";
        const note = (kind, text) => { checkNotes[d.addr] = { kind, text, until: Date.now() + 60000 }; };
        try {
            const r = await call("POST", `/dogs/${encodeURIComponent(d.addr)}/check`, null, undefined, SLOW_API_TIMEOUT_MS);
            if (r.ok) note("good", `Checked: ${r.battery_pct} %`);
            else note("warning", `Check failed: ${CHECK_REASONS[r.reason] || r.reason}`);
        } catch (e) { note("warning", `Not checked: ${errText(e)}`); }
        refresh();
    });
    return btn;
}

/** Mute a dog's alerts: a walk (a couple of hours) or away (no time limit; minutes: null). */
function walkButtons(d) {
    if (READ_ONLY || !d.presence) return null;          // only named dogs are watched
    const muted = d.presence.state === "walk", away = muted && !d.presence.walk_until;
    const path = `/dogs/${encodeURIComponent(d.addr)}/walk`;
    const button = (key, label, title, send) => {
        const btn = h("button", { type: "button", class: "btn btn-link small", "data-focus": key + ":" + d.addr, title }, label);
        btn.addEventListener("click", async () => {
            btn.disabled = true;
            try { await send(); }
            catch (e) { notify("critical", "Couldn't change it: " + errText(e)); }
            refresh();
        });
        return btn;
    };
    return [
        muted ? button("walk", away ? "End away" : "End walk", "Turn this dog's alerts back on now", () => call("DELETE", path))
              : button("walk", "Going for a walk", `No alerts for this dog for up to ${WALK_MINUTES / 60} hours, or until it's heard back home`,
                       () => call("POST", path, null, { minutes: WALK_MINUTES })),
        away ? null : button("away", "Away", "No alerts for this dog until it's heard back home, e.g. while it's away for days",
                             () => call("POST", path, null, { minutes: null })),
    ];
}

function startRename(d, nameEl, btn) {
    state.renaming = d.addr;
    const input = h("input", { type: "text", value: d.dog_name || "", maxlength: "40", placeholder: "Dog's name",
                               "aria-label": "Dog's name" });
    let done = false;
    const finish = async saveIt => {
        if (done) return;                      // Enter, then the blur it causes: save once
        done = true;
        if (document.activeElement === input) input.blur();
        if (saveIt && input.value.trim()) {
            try {
                await call("PUT", "/dogs/" + encodeURIComponent(d.addr), null, { name: input.value.trim() });
            } catch (e) { notify("critical", "Couldn't save the name: " + errText(e)); }
        }
        state.renaming = null;
        await refresh();
        focusByKey($("#collars"), "rename:" + d.addr);
    };
    input.addEventListener("keydown", e => {
        if (e.key === "Enter") finish(true);
        if (e.key === "Escape") finish(false);
    });
    input.addEventListener("blur", () => finish(true), { once: true });
    nameEl.replaceWith(input);
    btn.hidden = true;
    input.focus();
}

/* ================================================================================================
 * Overview: gateways and recent events
 * ============================================================================================== */

function renderGateways() {
    const online = state.nodes.filter(n => n.state === "online").length;
    const asleep = state.nodes.filter(n => n.state === "sleeping").length;
    $("#node-summary").textContent = state.nodes.length
        ? `${online} of ${state.nodes.length} online` + (asleep ? `, ${asleep} asleep` : "") : "";
    $("#gateways").replaceChildren(state.nodes.length
        ? h("ul", { class: "plain-list" }, state.nodes.map(gatewayItem))
        : emptyState("No gateways have reported yet."));
}

function gatewayItem(n) {
    const t = n.telemetry || {};
    return h("li", { class: "gw" },
        h("div", { class: "gw-main" }, h("span", { class: "gw-name" }, nodeName(n.id)), nodeStatus(n)),
        h("div", { class: "muted small" },
          [`fw ${n.fw || "?"}`, powerText(n), t.wifi_rssi !== undefined ? `Wi-Fi ${t.wifi_rssi} dBm` : null,
           `${num(n.devices_heard_60s)} devices`, isPlaced(n) ? null : "not on the map"].filter(Boolean).join(" · ")));
}

function sevKind(sev) {
    if (sev === "warning") return "warning";
    if (sev === "urgent" || sev === "critical" || sev === "error") return "critical";
    return "info";
}
const sevLabel = sev => (sevKind(sev) === "info" ? "Info" : titleCase(sev));

function eventDetail(e) {
    const p = e.payload;
    if (p && typeof p === "object" && (e.kind === "alert" || e.kind === "alert_failed"))
        return [p.title, p.message || (p.error ? "not delivered: " + p.error : "")].filter(Boolean).join(" — ");
    if (!p) return e.addr || "";
    if (typeof p !== "object") return String(p);
    return Object.entries(p).filter(([k]) => k !== "id")
        .map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", ");
}

/** Events table; compact is the narrow Overview version, with the severity as the icon (and tooltip). */
function eventsTable(events, compact) {
    if (!events.length) return emptyState("No events yet.");
    const node = e => (e.node_id ? nodeName(e.node_id) : "–");
    if (compact) {
        return table(["Time", "Event", "Node"], events.map(e => h("tr", null,
            h("td", { class: "nowrap" }, fmtTimeShort(e.ts)),
            h("td", null, status(sevKind(e.severity), titleCase(e.kind), "Severity: " + sevLabel(e.severity))),
            h("td", { class: "nowrap" }, node(e)))), "compact");
    }
    return table(["Time", "Severity", "Event", "Node", "Details"], events.map(e => h("tr", null,
        h("td", { class: "nowrap" }, fmtTime(e.ts)),
        h("td", null, status(sevKind(e.severity), sevLabel(e.severity))),
        h("td", null, titleCase(e.kind)),
        h("td", null, node(e)),
        h("td", { class: "details" }, eventDetail(e)))));
}

/* ================================================================================================
 * Nodes tab
 * ============================================================================================== */

const NODE_COLUMNS = ["Node", "State", "Access", "Power", "Firmware", "Config", "Address", "Uptime", "Wi-Fi",
                      "Free memory (lowest)", "Adverts/s", "Devices", "Batches lost", "Last message"];

function renderNodes() {
    const root = $("#nodes-body");
    if (!state.nodes.length) {
        root.replaceChildren(h("div", { class: "card" }, emptyState("No gateways have reported yet.")));
        return;
    }
    const cfgWanted = state.health ? state.health.node_config_version : null;
    const old = root.querySelector(".table-scroll");
    const scroll = h("div", { class: "table-scroll" }, table(NODE_COLUMNS, state.nodes.map(n => nodeRow(n, cfgWanted))));
    rerender(root, h("div", { class: "card" },
        h("div", { class: "card-head" }, h("h2", null, "Gateway nodes"),
          h("span", { class: "muted" }, READ_ONLY ? "" : "Firmware updates and Wi-Fi setup are on each node's own page (it asks for the access token).")),
        scroll));
    if (old) scroll.scrollLeft = old.scrollLeft;         // keep the wide table where it was scrolled to
}

function nodeRow(n, cfgWanted) {
    const t = n.telemetry || {};
    return h("tr", null,
        h("td", null, h("div", { class: "strong" }, nodeName(n.id)), n.name ? h("div", { class: "muted small mono" }, n.id) : null),
        h("td", null, nodeStatus(n)),
        h("td", { class: "access-cell" }, n.adopted ? status("good", "Adopted", "Has its own broker login and an access token")
            : status("warning", "Not adopted", "It can't connect to the broker until it is adopted (Add gateways, above)"),
          READ_ONLY ? null : h("div", { class: "nowrap" }, nodeActions(n))),
        h("td", { class: "power-cell" }, powerCell(n)),
        h("td", null, n.fw || "–"),
        h("td", null, cfgWanted === null ? status("neutral", "Not managed", "This server doesn't push node configs")
            : n.cfg_version === cfgWanted ? status("good", "In sync")
            : status("warning", "Pending", `Node runs ${n.cfg_version}, server wants ${cfgWanted}`)),
        h("td", null, isIPv4(n.ip) ? h("a", { href: `http://${n.ip}/`, target: "_blank", rel: "noopener noreferrer" }, n.ip) : (n.ip || "–")),
        h("td", { class: "nowrap" }, fmtDur(t.uptime_s)),
        h("td", { class: "num" }, t.wifi_rssi !== undefined ? `${t.wifi_rssi} dBm` : "–"),
        h("td", { class: "num nowrap" }, t.heap ? `${num(t.heap / 1024)} KB (${num(t.heap_min / 1024)} KB)` : "–"),
        h("td", { class: "num" }, num(t.adv_per_s)),
        h("td", { class: "num" }, num(n.devices_heard_60s)),
        h("td", { class: "num nowrap" }, `${num(n.adv_lost)} of ${num(n.adv_batches)}`),
        h("td", { class: "nowrap" }, fmtAge(n.last_seen_age_s)));
}

/** Power column: battery and panel voltage, power mode, why it isn't sleeping, keep-awake controls. */
function powerCell(n) {
    const text = powerText(n);
    if (!text) return "–";
    const p = n.power || {};
    const lines = [h("div", { class: "nowrap" }, text)];
    if (p.hold && n.state === "online")
        lines.push(h("div", { class: "muted small" }, "Not sleeping: " + (HOLD_LABEL[p.hold] || p.hold)));
    if (n.stay_awake_min !== null && n.stay_awake_min !== undefined)
        lines.push(h("div", { class: "muted small" }, n.stay_awake_min
            ? `Keep awake ${n.stay_awake_min} min: sent when it next wakes` : "Cancel keep-awake: sent when it next wakes"));
    else if (p.stay_awake_s)
        lines.push(h("div", { class: "muted small" }, `Kept awake for ${fmtDur(p.stay_awake_s)} more`));
    if (!READ_ONLY) {
        lines.push(h("div", { class: "nowrap" },
            h("button", { type: "button", class: "btn btn-link", "data-focus": "awake:" + n.id, onclick: () => stayAwake(n),
                          title: "Stop it sleeping, e.g. before a firmware update. Sent now if it's awake, otherwise when it next wakes." },
              "Keep awake…"),
            (p.stay_awake_s || n.stay_awake_min) ? h("button", { type: "button", class: "btn btn-link", "data-focus": "sleep:" + n.id,
                                                                onclick: () => stayAwake(n, 0) }, "Let it sleep") : null));
    }
    return lines;
}

async function stayAwake(n, minutes) {
    if (minutes === undefined) {
        const v = window.prompt(`Keep ${nodeName(n.id)} awake for how many minutes? (up to 720)`, "30");
        if (v === null) return;
        minutes = parseInt(v, 10);
        if (!(minutes > 0 && minutes <= 720)) { notify("warning", "Enter a number of minutes from 1 to 720."); return; }
    }
    try {
        const r = await call("POST", `/nodes/${encodeURIComponent(n.id)}/stay-awake`, null, { minutes });
        if (r.queued) notify("info", `${nodeName(n.id)} is asleep: the request goes out when it next wakes.`);
        else notify("good", minutes ? `${nodeName(n.id)} stays awake for ${minutes} min.` : `${nodeName(n.id)} may sleep again.`);
        refresh();
    } catch (e) { notify("critical", "Couldn't send it: " + errText(e)); }
}

/* ---------- adopting gateways (server: nodeadmin.py) ------------------------------------------ */

const revealed = new Map();          // node id -> access token, shown until hidden or 2 min pass

function nodeActions(n) {
    if (!n.adopted) {
        return h("span", null,
            isIPv4(n.ip) ? h("button", { type: "button", class: "btn btn-link", "data-focus": "adopt:" + n.id,
                                         onclick: () => adopt(n.ip) }, "Adopt") : null,
            n.state === "offline" || n.state === "stale"
                ? h("button", { type: "button", class: "btn btn-link", "data-focus": "delete:" + n.id,
                                onclick: () => deleteNode(n), title: "Take a gateway you no longer use off this list" }, "Delete") : null);
    }
    const tok = revealed.get(n.id);
    if (tok) {
        return h("span", { class: "token-reveal" },
            h("code", { class: "mono token" }, tok),
            h("button", { type: "button", class: "btn btn-link", "data-focus": "copy:" + n.id, onclick: () => copyText(tok) }, "Copy"),
            h("button", { type: "button", class: "btn btn-link", "data-focus": "hide:" + n.id, onclick: () => hideToken(n.id) }, "Hide"));
    }
    return h("span", null,
        h("button", { type: "button", class: "btn btn-link", "data-focus": "token:" + n.id, onclick: () => showToken(n.id),
                      title: "For the node's own web page and scripts/ota_push.py (BLEGW_TOKEN)" }, "Access token"),
        h("button", { type: "button", class: "btn btn-link", "data-focus": "revoke:" + n.id, onclick: () => revokeNode(n) }, "Revoke"));
}

async function showToken(id) {
    try {
        const r = await call("GET", `/nodes/${encodeURIComponent(id)}/token`);
        revealed.set(id, r.token);
        setTimeout(() => { if (revealed.delete(id) && tab === "nodes") renderNodes(); }, 120000);
        renderNodes();
        focusByKey($("#nodes-body"), "copy:" + id);
    } catch (e) { notify("critical", "Couldn't get the access token: " + errText(e)); }
}

function hideToken(id) {
    revealed.delete(id);
    renderNodes();
    focusByKey($("#nodes-body"), "token:" + id);
}

function copyText(text) {
    const failed = () => notify("warning", "Copy failed: select the token and copy it by hand.");
    if (navigator.clipboard && navigator.clipboard.writeText)
        navigator.clipboard.writeText(text).then(() => notify("good", "Copied."), failed);
    else failed();
}

async function revokeNode(n) {
    if (!window.confirm(`Revoke ${nodeName(n.id)}? Its broker login is deleted, so it stops reporting until it is adopted again.`)) return;
    try {
        await call("DELETE", `/nodes/${encodeURIComponent(n.id)}/access`);
        revealed.delete(n.id);
        notify("good", `${nodeName(n.id)} is revoked.`);
        refresh();
    } catch (e) { notify("critical", "Couldn't revoke: " + errText(e)); }
}

async function deleteNode(n) {
    if (!window.confirm(`Delete ${nodeName(n.id)} from the list? Its past readings and events are kept. To use it again, adopt it again.`)) return;
    try {
        await call("DELETE", `/nodes/${encodeURIComponent(n.id)}`);
        notify("good", `${nodeName(n.id)} is deleted.`);
        refresh();
    } catch (e) { notify("critical", "Couldn't delete it: " + errText(e)); }
}

function fwAtLeast(version, min) {
    const v = String(version || "").split(/[.-]/).map(Number);
    for (let i = 0; i < min.length; i++) {
        const x = v[i] || 0;
        if (x !== min[i]) return x > min[i];
    }
    return true;
}

function adoptMsg(kind, text) {
    $("#adopt-msg").replaceChildren(kind ? status(kind, text) : h("span", { class: "muted" }, text));
}

async function adopt(host) {
    host = (host || "").trim();
    if (!isIPv4(host)) { adoptMsg("warning", "Enter the gateway's IPv4 address."); return; }
    adoptMsg(null, `Adopting the gateway at ${host}…`);
    try {
        const r = await call("POST", "/gateways/adopt", null, { host }, SLOW_API_TIMEOUT_MS);
        adoptMsg("good", `${nodeName(r.node_id)} ${r.rekeyed ? "has new credentials" : "is adopted"}. It reconnects to the broker in a few seconds.`);
        $("#adopt-host").value = "";
        $("#scan-results").replaceChildren();
        refresh();
    } catch (e) {
        adoptMsg("critical", errText(e));
    }
}

async function scanGateways() {
    const btn = $("#scan-btn");
    btn.disabled = true;
    adoptMsg(null, "Looking for gateways on the network (takes about 10 seconds)…");
    try {
        const found = await call("GET", "/gateways/scan", null, undefined, SLOW_API_TIMEOUT_MS);
        adoptMsg(null, found.length ? `Found ${plural(found.length, "gateway")}.` : "No gateways answered.");
        $("#scan-results").replaceChildren(found.length
            ? h("div", { class: "table-scroll" }, table(["Gateway", "Address", "Firmware", "State", ""], found.map(scanRow)))
            : "");
    } catch (e) {
        adoptMsg("critical", errText(e));
    } finally {
        btn.disabled = false;
    }
}

function scanRow(f) {
    let st, action = null;
    const adoptBtn = (cls, label) => h("button", { type: "button", class: "btn " + cls, onclick: () => adopt(f.host) }, label);
    if (!fwAtLeast(f.fw, [0, 3, 0])) st = status("warning", "Needs firmware 0.3.0", "Update it on its own page first");
    else if (f.adopted && f.ours) { st = status("good", "Adopted"); action = adoptBtn("btn-link", "New credentials"); }
    else if (f.adopted) st = status("warning", "Adopted elsewhere", "Hold its BOOT button for 10 s to reset it, then adopt it");
    else { st = status("neutral", "Not adopted"); action = adoptBtn("btn-primary", "Adopt"); }
    return h("tr", null,
        h("td", null, h("div", { class: "strong" }, nodeName(f.node_id)), h("div", { class: "muted small mono" }, f.mac || "")),
        h("td", null, f.host), h("td", null, f.fw || "–"), h("td", null, st), h("td", null, action));
}

/* ================================================================================================
 * Alerts tab (server: presence.py, notify.py, collars.py)
 * ============================================================================================== */

async function renderAlerts() {
    const [r, ck] = await Promise.all([api("/alerts"), api("/collar-checks")]);
    const form = $("#alerts-form");
    if (state.alertsClean === null || (!form.contains(document.activeElement) && !alertsDirty()))
        fillAlertsForm(r.config);
    renderAlertsState(r);
    const cf = $("#checks-form");
    if (!cf.contains(document.activeElement) && !cf.dataset.dirty) fillChecksForm(ck.config);
    renderChecks(ck);
}

function alertsMsg(kind, text) {
    $("#alerts-msg").replaceChildren(kind ? status(kind, text) : h("span", { class: "muted" }, text || ""));
}

function fillAlertsForm(c) {
    $("#al-enabled").checked = !!c.enabled;
    $("#al-url").value = c.ntfy_url || "";
    $("#al-topic").value = c.topic || "";
    $("#al-click").value = c.click_url || "";
    $("#al-absent").value = Math.round(c.absent_after_s / 60);
    $("#al-remind").value = Math.round(c.remind_every_s / 60);
    $("#al-maxrem").value = c.max_reminders;
    $("#al-gw").value = Math.round(c.gateway_after_s / 60);
    showTokenState(c.has_token);
    renderSubscribeLink();
    state.alertsClean = JSON.stringify(alertsBody());
}

/** The token field: always empty (the token is never sent back), the placeholder says whether one is saved. */
function showTokenState(hasToken) {
    $("#al-token").value = "";
    $("#al-token").placeholder = hasToken ? "saved (type to replace)" : "optional";
    $("#al-token-clear").hidden = !hasToken;
}

function alertsBody() {
    const mins = id => Math.round(Number($(id).value) * 60);
    const body = {
        enabled: $("#al-enabled").checked,
        ntfy_url: $("#al-url").value.trim().replace(/\/+$/, ""),
        topic: $("#al-topic").value.trim(),
        click_url: $("#al-click").value.trim(),
        absent_after_s: mins("#al-absent"),
        remind_every_s: mins("#al-remind"),
        max_reminders: Number($("#al-maxrem").value),
        gateway_after_s: mins("#al-gw"),
    };
    const tok = $("#al-token").value.trim();
    if (tok) body.token = tok;
    return body;
}

/** Does the form differ from what the server last sent? */
const alertsDirty = () => state.alertsClean !== null && JSON.stringify(alertsBody()) !== state.alertsClean;

function renderSubscribeLink() {
    const topic = $("#al-topic").value.trim();
    let host = "";
    try { host = new URL($("#al-url").value.trim()).host; } catch (_) { host = ""; }
    $("#al-sublink").replaceChildren(topic && host
        ? h("span", null, " On the phone itself, this link opens it in ntfy: ",
            h("a", { href: `ntfy://${host}/${encodeURIComponent(topic)}` }, `ntfy://${host}/${topic}`))
        : "");
}

function renderAlertsState(r) {
    const c = r.config, dl = r.delivery || {};
    $("#alerts-state").replaceChildren(!c.topic ? status("warning", "Not set up")
        : c.enabled ? status("good", "On") : status("neutral", "Off", "Alerts are only listed here, not sent"));
    const bits = [];
    if (dl.last_ok) bits.push(`last sent ${fmtTimeShort(dl.last_ok)}`);
    if (dl.last_error && (!dl.last_ok || dl.last_error_at > dl.last_ok))
        bits.push(`last failure ${fmtTimeShort(dl.last_error_at)}: ${dl.last_error}`);
    $("#alerts-delivery").textContent = bits.join(" · ");
    $("#alerts-recent").replaceChildren(r.recent.length
        ? h("div", { class: "table-scroll" }, table(["Time", "Alert", "Details"], r.recent.map(alertRow)))
        : emptyState("No alerts yet."));
}

function alertRow(e) {
    const p = e.payload || {};
    const failed = e.kind === "alert_failed";
    return h("tr", null,
        h("td", { class: "nowrap" }, fmtTime(e.ts)),
        h("td", null, status(failed ? "warning" : sevKind(e.severity), failed ? "Not delivered" : (p.title || "Alert"))),
        h("td", { class: "details" }, failed ? `${p.title}: ${p.error}` : (p.message || "")));
}

async function saveAlerts(ev) {
    if (ev) ev.preventDefault();
    if (!$("#alerts-form").reportValidity()) return false;
    try {
        const r = await call("PUT", "/alerts", null, alertsBody());
        fillAlertsForm(r.config);
        renderAlertsState(r);
        alertsMsg("good", "Saved.");
        return true;
    } catch (e) {
        alertsMsg("critical", errText(e));
        return false;
    }
}

async function testAlert() {
    if (alertsDirty() && !(await saveAlerts())) return;
    alertsMsg(null, "Sending…");
    try {
        await call("POST", "/alerts/test");
        alertsMsg("good", "Sent. It should arrive on each subscribed phone within a few seconds.");
    } catch (e) { alertsMsg("critical", errText(e)); }
    refresh();
}

function newTopic() {
    if ($("#al-topic").value && !window.confirm("Replace the topic? Every phone will have to subscribe to the new one.")) return;
    const a = new Uint8Array(16);
    crypto.getRandomValues(a);
    $("#al-topic").value = "dogs-" + Array.from(a, b => (b % 36).toString(36)).join("");
    renderSubscribeLink();
    alertsMsg(null, "New topic made. Save to use it.");
}

/** Remove the saved ntfy token. Only the token changes: other unsaved edits in the form stay as they are. */
async function removeNtfyToken() {
    try {
        const r = await call("PUT", "/alerts", null, { token: "" });
        showTokenState(r.config.has_token);
        $("#al-token").focus();                          // its Remove button is hidden now
        renderAlertsState(r);
        alertsMsg("good", "Access token removed." + (alertsDirty() ? " Your other changes aren't saved yet." : ""));
    } catch (e) { alertsMsg("critical", errText(e)); }
}

/* ---------- collar checks ------------------------------------------------------------------- */

function fillChecksForm(c) {
    $("#ck-every").value = c.every_min;
    $("#ck-low").value = c.low_battery_pct;
}

function renderChecks(r) {
    $("#checks-state").replaceChildren(r.config.every_min > 0 ? status("good", `Every ${r.config.every_min} min`)
                                                              : status("neutral", "Off"));
    $("#checks-recent").replaceChildren(r.recent.length
        ? h("div", { class: "table-scroll" }, table(["Time", "Collar", "Gateway", "Result"], r.recent.map(checkRow), "compact"))
        : emptyState("No checks yet."));
}

function checkRow(j) {
    const res = j.result || {};
    const bat = (res.results || []).find(x => x.chr === "2a19" && x.ok);
    const pct = bat ? parseInt(bat.value.slice(0, 2), 16) : null;
    const ok = j.status === "done" && pct !== null;
    return h("tr", null,
        h("td", { class: "nowrap" }, fmtTimeShort(j.requested)),
        h("td", null, j.dog_name || j.addr),
        h("td", null, j.node_id ? nodeName(j.node_id) : "–"),
        h("td", null, j.status === "sent" ? status("info", "Running…")
            : ok ? status("good", `${pct} % in ${((res.duration_ms || 0) / 1000).toFixed(1)} s`)
            : status("warning", CHECK_REASONS[j.reason] || j.reason || "failed")));
}

async function saveChecks(ev) {
    ev.preventDefault();
    const form = $("#checks-form");
    if (!form.reportValidity()) return;
    const msg = (kind, text) => $("#checks-msg").replaceChildren(status(kind, text));
    try {
        const r = await call("PUT", "/collar-checks", null,
                             { every_min: Number($("#ck-every").value), low_battery_pct: Number($("#ck-low").value) });
        delete form.dataset.dirty;
        fillChecksForm(r.config);
        renderChecks(r);
        msg("good", "Saved.");
    } catch (e) { msg("critical", errText(e)); }
}

/* ================================================================================================
 * Events tab
 * ============================================================================================== */

async function renderEvents() {
    const events = await api("/events", { limit: 200 });
    $("#tab-events").replaceChildren(h("div", { class: "card" },
        h("div", { class: "card-head" }, h("h2", null, "Events"), h("span", { class: "muted" }, "Newest first, last 200")),
        h("div", { class: "table-scroll" }, eventsTable(events, false))));
}

/* ================================================================================================
 * Start-up
 * ============================================================================================== */

const RENDER = { overview: renderOverview, nodes: renderNodes, alerts: renderAlerts, events: renderEvents };

function initTabs() {
    for (const b of document.querySelectorAll(".tabs [data-tab]")) {
        b.addEventListener("click", () => goTab(b.dataset.tab));
        b.addEventListener("keydown", onTabKey);
    }
    cockpit.addEventListener("locationchanged", () => showTab(currentTab()));
}

function initMapTools() {
    $("#heat-dog").addEventListener("change", e => { state.heatDog = e.target.value; renderHeatDogSelect(); drawHeat(); });
    $("#heat-hours").addEventListener("change", e => { state.heatHours = Number(e.target.value); refresh(); });
    $("#heat-show").addEventListener("change", e => { state.showHeat = e.target.checked; renderHeatDogSelect(); drawHeat(); });

    // redraw the heatmap when the map changes size (a cached layer is only scaled again)
    let resizeTimer = null;
    const ro = new ResizeObserver(() => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => { if (tab === "overview") drawHeat(); }, 100);
    });
    ro.observe(document.body);
    ro.observe($("#map-stage"));     // also resizes on its own when edit mode widens the map
}

/** Read-only LAN view: no editing, and a pointer to where changes are made. */
function initReadOnly() {
    $("#edit-layout").hidden = true;
    $("#calibrate").hidden = true;
    $("#tab-btn-alerts").hidden = true;
    const cockpitUrl = `https://${window.location.hostname}:9090/dogtrack`;
    const note = $("#read-only-note");
    note.replaceChildren(status("info", "Read-only view"), h("span", { class: "muted" }, " · "),
                         h("a", { href: cockpitUrl, rel: "noopener" }, "Change settings in Cockpit"));
    note.hidden = false;
}

function initEditing() {
    // Overview: layout editing and calibration
    $("#edit-layout").addEventListener("click", () => setEditing(true));
    $("#edit-done").addEventListener("click", () => setEditing(false));
    $("#map-stage").addEventListener("click", onStageClick);
    $("#img-file").addEventListener("change", e => { uploadImage(e.target.files[0]); e.target.value = ""; });
    $("#yard-width-save").addEventListener("click", saveYardWidth);
    $("#calibrate").addEventListener("click", () => setCalibrating(true));
    $("#calib-done").addEventListener("click", () => setCalibrating(false));
    $("#calib-clear").addEventListener("click", clearCalibration);
    $("#calib-collar").addEventListener("change", e => { state.calibCollar = e.target.value; });

    // Nodes: adopting
    $("#adopt-card").hidden = false;
    $("#scan-btn").addEventListener("click", scanGateways);
    $("#adopt-btn").addEventListener("click", () => adopt($("#adopt-host").value));
    $("#adopt-host").addEventListener("keydown", e => { if (e.key === "Enter") adopt($("#adopt-host").value); });

    // Alerts
    const form = $("#alerts-form");
    form.addEventListener("submit", saveAlerts);
    form.addEventListener("input", renderSubscribeLink);
    $("#al-test").addEventListener("click", testAlert);
    $("#al-newtopic").addEventListener("click", newTopic);
    $("#al-token-clear").addEventListener("click", removeNtfyToken);
    const ckForm = $("#checks-form");
    ckForm.addEventListener("submit", saveChecks);
    ckForm.addEventListener("input", () => { ckForm.dataset.dirty = "1"; });
}

function init() {
    followCockpitTheme();
    initTabs();
    initMapTools();
    if (READ_ONLY) initReadOnly(); else initEditing();
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) clearTimeout(pollTimer);
        else refresh();
    });
    showTab(currentTab());
}

init();
