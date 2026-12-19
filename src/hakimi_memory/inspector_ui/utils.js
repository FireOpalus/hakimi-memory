export const EPISODES = globalThis.document?.documentElement?.dataset?.episodes === "on";
export const RECALL_LAYERS = ["facts", ...(EPISODES ? ["episodes"] : []), "events", "notebook", "notes"];

/**
 * Hakimi Memory Inspector — Core Utilities, XSS-Safe DOM Builders & API Client
 * Security invariant: ZERO raw HTML string parsing with untrusted data; ZERO token storage in Web Storage.
 */

export const THEME_STORAGE_KEY = "hakimi_inspector_theme";

/**
 * Safely create a DOM element using textContent and explicit attributes/listeners.
 * Never interprets strings as HTML.
 */
export function el(tag, attrs = null, ...children) {
  const node = document.createElement(tag);
  if (attrs && typeof attrs === "object") {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "className") {
        node.className = String(v);
      } else if (k === "text") {
        node.textContent = String(v);
      } else if (k === "dataset" && typeof v === "object") {
        for (const [dk, dv] of Object.entries(v)) {
          if (dv !== null && dv !== undefined) node.dataset[dk] = String(dv);
        }
      } else if (k === "style" && typeof v === "object") {
        for (const [sk, sv] of Object.entries(v)) {
          if (sv !== null && sv !== undefined) node.style[sk] = String(sv);
        }
      } else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else if (v === true) {
        node.setAttribute(k, "");
      } else {
        node.setAttribute(k, String(v));
      }
    }
  }
  appendChildren(node, children);
  return node;
}

export function appendChildren(parent, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) {
      appendChildren(parent, child);
    } else if (child instanceof Node) {
      parent.appendChild(child);
    } else {
      parent.appendChild(document.createTextNode(String(child)));
    }
  }
  return parent;
}

export function clear(node) {
  if (!node) return node;
  while (node.firstChild) {
    node.removeChild(node.firstChild);
  }
  return node;
}

export function svgEl(tag, attrs = null, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  if (attrs && typeof attrs === "object") {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else {
        node.setAttribute(k, String(v));
      }
    }
  }
  appendChildren(node, children);
  return node;
}

export function makeIconSvg(paths, size = 14) {
  const svg = svgEl("svg", {
    width: size,
    height: size,
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true",
  });
  for (const d of paths) {
    svg.appendChild(svgEl("path", { d }));
  }
  return svg;
}

/* ---------- Formatters ---------- */

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "--";
  if (n === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = n;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(val >= 10 ? 1 : 2)} ${units[idx]}`;
}

export function formatInt(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "--";
  return Math.round(n).toLocaleString("zh-CN");
}

export function formatScore(v, digits = 4) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "--";
  return n.toFixed(digits);
}

export function formatPct(ratio, digits = 1) {
  const n = Number(ratio);
  if (!Number.isFinite(n)) return "--";
  return `${(n * 100).toFixed(digits)}%`;
}

export function formatMs(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n)) return "--";
  if (n < 1) return `${n.toFixed(2)} ms`;
  if (n < 100) return `${n.toFixed(1)} ms`;
  return `${Math.round(n)} ms`;
}

export function formatUptime(seconds) {
  const s = Number(seconds);
  if (!Number.isFinite(s) || s < 0) return "--";
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${Math.floor(s % 60)}s`;
  return `${Math.floor(s)}s`;
}

export function formatTimestamp(value) {
  if (value === null || value === undefined || value === "") return "--";
  let date;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) return "--";
    date = new Date(value > 1e12 ? value : value * 1000);
  } else if (typeof value === "string") {
    const asNum = Number(value);
    if (Number.isFinite(asNum) && /^\d+(\.\d+)?$/.test(value.trim())) {
      date = new Date(asNum > 1e12 ? asNum : asNum * 1000);
    } else {
      date = new Date(value);
    }
  } else {
    return "--";
  }
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (x) => String(x).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

export function formatRelativeTime(value) {
  if (value === null || value === undefined || value === "") return "从未";
  let ms;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) return "从未";
    ms = value > 1e12 ? value : value * 1000;
  } else {
    ms = Date.parse(String(value));
    if (Number.isNaN(ms)) return String(value);
  }
  const diffSec = Math.round((Date.now() - ms) / 1000);
  if (diffSec < 0) return "刚刚";
  if (diffSec < 60) return `${diffSec}秒前`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前`;
  return `${Math.floor(diffSec / 86400)}天前`;
}

export function truncateText(str, maxLen = 180) {
  const s = String(str ?? "");
  if (s.length <= maxLen) return s;
  return `${s.slice(0, maxLen)}…`;
}

export function statusToBadgeClass(status) {
  const s = String(status || "").toLowerCase();
  if (["ok", "healthy", "active", "passed", "pass", "semantic", "enabled", "true"].includes(s)) {
    return "badge-ok";
  }
  if (["warn", "warning", "summarized", "legacy_hash", "hash", "pending"].includes(s)) {
    return "badge-warn";
  }
  if (["critical", "error", "failed", "superseded", "expired", "none", "unconfigured"].includes(s)) {
    return "badge-error";
  }
  if (["archived", "info"].includes(s)) {
    return "badge-info";
  }
  return "";
}

export function layerLabel(layer) {
  const map = {
    facts: "语义事实 Facts",
    episodes: "情景摘要 Episodes",
    events: "原话 Events",
    notebook: "小本本 Notebook",
    notes: "笔记 Notes",
  };
  return map[layer] || String(layer || "--");
}

export function badge(text, variant = "", title = "") {
  const cls = variant ? `badge ${variant}` : "badge";
  const attrs = { className: cls, text: String(text ?? "--") };
  if (title) attrs.title = String(title);
  return el("span", attrs);
}

/* ---------- Bi-Temporal Fact Status Helpers ---------- */

function parseTemporalTimestamp(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return null;
    return value > 1e12 ? value / 1000 : value;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return null;
    if (/^-?\d+(\.\d+)?$/.test(trimmed)) {
      const asNum = Number(trimmed);
      if (!Number.isFinite(asNum)) return null;
      return asNum > 1e12 ? asNum / 1000 : asNum;
    }
    const parsedMs = Date.parse(trimmed);
    if (!Number.isFinite(parsedMs)) return null;
    return parsedMs / 1000;
  }
  return null;
}

export function factTemporalStatus(fact, nowTs = Date.now() / 1000) {
  const rawSuperseded = fact?.superseded_by;
  const isSupersededBy =
    typeof rawSuperseded === "string" ? rawSuperseded.trim().length > 0 : Boolean(rawSuperseded);
  if (isSupersededBy) return "superseded";

  const parsedNow = parseTemporalTimestamp(nowTs);
  const effectiveNow = parsedNow !== null ? parsedNow : Date.now() / 1000;

  const validUntil = parseTemporalTimestamp(fact?.valid_until);
  if (validUntil !== null && validUntil <= effectiveNow) return "superseded";

  const validFrom = parseTemporalTimestamp(fact?.valid_from);
  if (validFrom !== null && validFrom > effectiveNow) return "pending";

  if (fact?.is_active === false) return "superseded";

  return "active";
}

export function temporalBadgeMeta(status) {
  const s = String(status || "").toLowerCase();
  if (s === "pending") {
    return {
      label: "PENDING",
      cls: "badge-pending",
      title: "尚未生效：valid_from 晚于当前时间",
    };
  }
  if (s === "superseded") {
    return {
      label: "SUPERSEDED",
      cls: "badge-error",
      title: "",
    };
  }
  return {
    label: "ACTIVE",
    cls: "badge-ok",
    title: "",
  };
}

/* ---------- Modal / Overlay Focus Trap Stack ---------- */

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(", ");

const activeFocusTraps = [];
let focusTrapListenerAttached = false;

function isNodeDisabled(node) {
  if ("disabled" in node && node.disabled) return true;
  try {
    if (node.matches(":disabled")) return true;
  } catch {
    // Ignore unsupported selector errors
  }
  return false;
}

function isElementVisibleForFocus(node) {
  if (!(node instanceof Element)) return false;
  if (node.hidden) return false;
  if (isNodeDisabled(node)) return false;
  if (node.closest("[hidden], [inert], [aria-hidden='true']")) return false;
  const style = window.getComputedStyle(node);
  if (
    style.display === "none" ||
    style.visibility === "hidden" ||
    style.visibility === "collapse"
  ) {
    return false;
  }
  if (node.offsetParent === null && style.position !== "fixed") {
    if (node.getClientRects().length === 0) return false;
  }
  return node.getClientRects().length > 0;
}

function getFocusableDescendants(container) {
  if (!container) return [];
  const candidates = container.querySelectorAll(FOCUSABLE_SELECTOR);
  const out = [];
  for (const node of candidates) {
    if (node.tabIndex < 0) continue;
    if (isElementVisibleForFocus(node)) out.push(node);
  }
  return out;
}

function focusElementSafely(node) {
  if (!node || typeof node.focus !== "function") return;
  try {
    node.focus({ preventScroll: true });
  } catch {
    try {
      node.focus();
    } catch {
      // Ignore focus errors
    }
  }
}

function focusContainerFallback(container) {
  if (!container) return;
  if (!container.hasAttribute("tabindex") && container.tabIndex < 0) {
    container.setAttribute("tabindex", "-1");
  }
  focusElementSafely(container);
}

function handleFocusTrapKeydown(ev) {
  if (ev.key !== "Tab" || ev.altKey || ev.ctrlKey || ev.metaKey || ev.defaultPrevented) {
    return;
  }
  const topTrap = activeFocusTraps[activeFocusTraps.length - 1];
  if (!topTrap || !topTrap.container || !topTrap.container.isConnected) return;

  const container = topTrap.container;
  const focusables = getFocusableDescendants(container);
  if (focusables.length === 0) {
    ev.preventDefault();
    focusContainerFallback(container);
    return;
  }

  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;
  const inside = Boolean(active && container.contains(active));

  if (!inside) {
    ev.preventDefault();
    focusElementSafely(ev.shiftKey ? last : first);
    return;
  }

  if (ev.shiftKey) {
    if (
      active === first ||
      active === container ||
      Boolean(first.compareDocumentPosition(active) & Node.DOCUMENT_POSITION_PRECEDING)
    ) {
      ev.preventDefault();
      focusElementSafely(last);
    }
  } else if (
    active === last ||
    Boolean(last.compareDocumentPosition(active) & Node.DOCUMENT_POSITION_FOLLOWING)
  ) {
    ev.preventDefault();
    focusElementSafely(first);
  }
}

function syncFocusTrapListener() {
  if (activeFocusTraps.length > 0 && !focusTrapListenerAttached) {
    document.addEventListener("keydown", handleFocusTrapKeydown);
    focusTrapListenerAttached = true;
  } else if (activeFocusTraps.length === 0 && focusTrapListenerAttached) {
    document.removeEventListener("keydown", handleFocusTrapKeydown);
    focusTrapListenerAttached = false;
  }
}

export function createFocusTrap(container, { initialFocus = null, returnFocus = true } = {}) {
  let active = false;
  let previousFocus = null;
  const entry = { container };

  function resolveInitialTarget(targetSpec) {
    if (!container || !targetSpec) return null;
    let candidate = null;
    if (typeof targetSpec === "function") {
      try {
        candidate = targetSpec(container);
      } catch {
        candidate = null;
      }
    } else if (typeof targetSpec === "string") {
      try {
        candidate = container.querySelector(targetSpec);
      } catch {
        candidate = null;
      }
      if (!candidate) {
        try {
          const fromDoc = document.querySelector(targetSpec);
          if (fromDoc && container.contains(fromDoc)) candidate = fromDoc;
        } catch {
          candidate = null;
        }
      }
    } else if (targetSpec instanceof Element) {
      candidate = targetSpec;
    }

    if (!candidate || !container.contains(candidate) || !isElementVisibleForFocus(candidate)) {
      return null;
    }
    return candidate;
  }

  function activate() {
    if (!container || active) return;
    active = true;
    const current = document.activeElement;
    previousFocus = current instanceof Element ? current : null;
    activeFocusTraps.push(entry);
    syncFocusTrapListener();

    const preferred = resolveInitialTarget(initialFocus);
    if (preferred) {
      if (!preferred.hasAttribute("tabindex") && preferred.tabIndex < 0) {
        preferred.setAttribute("tabindex", "-1");
      }
      focusElementSafely(preferred);
      return;
    }

    const focusables = getFocusableDescendants(container);
    if (focusables.length > 0) {
      focusElementSafely(focusables[0]);
    } else {
      focusContainerFallback(container);
    }
  }

  function deactivate() {
    if (!active) return;
    active = false;
    const idx = activeFocusTraps.indexOf(entry);
    const wasTop = idx === activeFocusTraps.length - 1;
    if (idx !== -1) {
      activeFocusTraps.splice(idx, 1);
    }
    syncFocusTrapListener();

    const toRestore = previousFocus;
    previousFocus = null;
    if (wasTop && returnFocus && toRestore && toRestore.isConnected) {
      focusElementSafely(toRestore);
    }
  }

  return { activate, deactivate };
}

export function evidenceChip(eventId, onOpen) {
  const idStr = String(eventId || "").trim();
  const shortId = idStr.length > 18 ? `${idStr.slice(0, 14)}…` : idStr;
  return el(
    "button",
    {
      type: "button",
      className: "evidence-chip",
      title: `查看 Layer 0 原话证据: ${idStr}`,
      onClick: (e) => {
        e.stopPropagation();
        if (typeof onOpen === "function") onOpen(idStr);
      },
    },
    makeIconSvg(["M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z", "M14 2v6h6"], 12),
    shortId
  );
}

/* ---------- Theme Persistence (ONLY theme preference in localStorage) ---------- */

let systemThemeMql = null;
let systemThemeListener = null;

function readSavedTheme() {
  try {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Ignore storage access errors in restricted contexts
  }
  return null;
}

function detachSystemThemeListener() {
  if (!systemThemeMql || !systemThemeListener) return;
  try {
    if (typeof systemThemeMql.removeEventListener === "function") {
      systemThemeMql.removeEventListener("change", systemThemeListener);
    } else if (typeof systemThemeMql.removeListener === "function") {
      systemThemeMql.removeListener(systemThemeListener);
    }
  } catch {
    // Ignore listener teardown errors
  }
  systemThemeMql = null;
  systemThemeListener = null;
}

function attachSystemThemeListener(mql) {
  detachSystemThemeListener();
  if (!mql) return;
  const handler = (ev) => {
    if (readSavedTheme() !== null) {
      detachSystemThemeListener();
      return;
    }
    applyTheme(ev.matches ? "light" : "dark", { persist: false });
  };
  try {
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", handler);
      systemThemeMql = mql;
      systemThemeListener = handler;
    } else if (typeof mql.addListener === "function") {
      mql.addListener(handler);
      systemThemeMql = mql;
      systemThemeListener = handler;
    }
  } catch {
    // Ignore unsupported matchMedia listener APIs
  }
}

export function initTheme() {
  const saved = readSavedTheme();
  if (saved) {
    detachSystemThemeListener();
    return applyTheme(saved, { persist: false });
  }
  let mql = null;
  let theme = "dark";
  try {
    if (typeof window.matchMedia === "function") {
      mql = window.matchMedia("(prefers-color-scheme: light)");
      theme = mql.matches ? "light" : "dark";
    }
  } catch {
    // Fallback to dark when matchMedia is unavailable
  }
  applyTheme(theme, { persist: false });
  if (mql) {
    attachSystemThemeListener(mql);
  }
  return theme;
}

export function applyTheme(theme, { persist = true } = {}) {
  const resolved = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", resolved);
  const sun = document.getElementById("theme-icon-sun");
  const moon = document.getElementById("theme-icon-moon");
  if (sun && moon) {
    sun.hidden = resolved === "light";
    moon.hidden = resolved === "dark";
  }
  if (persist) {
    detachSystemThemeListener();
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, resolved);
    } catch {
      // Ignore storage quota / privacy mode errors
    }
  }
  return resolved;
}

export function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  return applyTheme(current === "light" ? "dark" : "light", { persist: true });
}

/* ---------- Toasts ---------- */

export function showToast(message, variant = "info", durationMs = 4200) {
  const container = document.getElementById("toast-container");
  if (!container) return;
  const closeBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    style: { padding: "0 4px", lineHeight: "1" },
    "aria-label": "关闭通知",
    text: "×",
  });
  const toast = el(
    "div",
    { className: `toast ${variant}` },
    el("span", { text: String(message) }),
    closeBtn
  );
  const dismiss = () => {
    if (toast.parentNode) toast.parentNode.removeChild(toast);
  };
  closeBtn.addEventListener("click", dismiss);
  container.appendChild(toast);
  if (durationMs > 0) {
    window.setTimeout(dismiss, durationMs);
  }
}

/* ---------- API Client (HttpOnly Cookie Auth, Zero Token Storage) ---------- */

export class ApiClientError extends Error {
  constructor(status, code, message, requestId = null) {
    super(message || `HTTP ${status}`);
    this.name = "ApiClientError";
    this.status = status;
    this.code = code || "http_error";
    this.requestId = requestId;
  }
}

export function isAbortError(err) {
  return Boolean(
    err && (err.aborted === true || err.code === "aborted" || err.name === "AbortError")
  );
}

export function createLatestRequest() {
  let seq = 0;
  let controller = null;

  function cancel() {
    seq += 1;
    if (controller) {
      const prev = controller;
      controller = null;
      try {
        prev.abort();
      } catch {
        // Ignore abort errors
      }
    }
  }

  function begin() {
    cancel();
    const mySeq = seq;
    const nextController = typeof AbortController !== "undefined" ? new AbortController() : null;
    controller = nextController;
    const signal = nextController ? nextController.signal : undefined;
    return {
      signal,
      isStale: () => mySeq !== seq || Boolean(signal && signal.aborted),
    };
  }

  return { begin, cancel };
}

function makeAbortError() {
  const err = new ApiClientError(0, "aborted", "请求已取消");
  err.aborted = true;
  return err;
}

export class ApiClient {
  constructor({ onUnauthorized = null } = {}) {
    this.onUnauthorized = onUnauthorized;
  }

  async request(
    path,
    {
      method = "GET",
      body = undefined,
      skipAuthHandler = false,
      signal = undefined,
      timeoutMs = undefined,
    } = {}
  ) {
    const upperMethod = String(method || "GET").toUpperCase();
    const defaultTimeout = upperMethod === "GET" ? 30000 : 0;
    const rawTimeout = timeoutMs === undefined ? defaultTimeout : Number(timeoutMs);
    const effectiveTimeout = Number.isFinite(rawTimeout) && rawTimeout > 0 ? rawTimeout : 0;

    if (signal && signal.aborted) {
      throw makeAbortError();
    }

    const headers = { Accept: "application/json" };
    if (upperMethod !== "GET" && upperMethod !== "HEAD") {
      headers["X-Hakimi-Inspector"] = "1";
    }
    const opts = {
      method: upperMethod,
      credentials: "same-origin",
      headers,
    };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }

    const internalController = typeof AbortController !== "undefined" ? new AbortController() : null;
    let abortedByCaller = false;
    let timedOut = false;
    let timeoutId = null;

    const onCallerAbort = () => {
      abortedByCaller = true;
      if (internalController) {
        try {
          internalController.abort();
        } catch {
          // Ignore abort errors
        }
      }
    };

    if (signal) {
      signal.addEventListener("abort", onCallerAbort, { once: true });
    }
    if (effectiveTimeout > 0 && internalController) {
      timeoutId = setTimeout(() => {
        if (!abortedByCaller) {
          timedOut = true;
          try {
            internalController.abort();
          } catch {
            // Ignore abort errors
          }
        }
      }, effectiveTimeout);
    }
    if (internalController) {
      opts.signal = internalController.signal;
    }

    try {
      let resp;
      try {
        resp = await fetch(path, opts);
      } catch (err) {
        if (abortedByCaller || (signal && signal.aborted)) {
          throw makeAbortError();
        }
        if (timedOut) {
          throw new ApiClientError(0, "timeout", "请求超时，请稍后重试");
        }
        if (err && err.name === "AbortError") {
          throw makeAbortError();
        }
        throw new ApiClientError(
          0,
          "network_error",
          `网络请求失败：${err?.message || "无法连接服务"}`
        );
      }

      let data = null;
      const contentType = resp.headers.get("content-type") || "";
      if (contentType.includes("application/json")) {
        try {
          data = await resp.json();
        } catch {
          if (abortedByCaller || (signal && signal.aborted)) {
            throw makeAbortError();
          }
          if (timedOut) {
            throw new ApiClientError(0, "timeout", "请求超时，请稍后重试");
          }
          data = null;
        }
      }

      if (abortedByCaller || (signal && signal.aborted)) {
        throw makeAbortError();
      }
      if (timedOut) {
        throw new ApiClientError(0, "timeout", "请求超时，请稍后重试");
      }

      if (!resp.ok) {
        const errObj = data && typeof data === "object" && data.error ? data.error : null;
        const code = errObj?.code || (resp.status === 503 ? "service_unavailable" : "http_error");
        const msg =
          errObj?.message ||
          (typeof data?.detail === "string" ? data.detail : null) ||
          `请求失败 (HTTP ${resp.status})`;
        const reqId = errObj?.request_id || null;

        if (resp.status === 401 && !skipAuthHandler && typeof this.onUnauthorized === "function") {
          this.onUnauthorized(code, msg);
        }
        throw new ApiClientError(resp.status, code, msg, reqId);
      }

      return data;
    } finally {
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
      }
      if (signal) {
        signal.removeEventListener("abort", onCallerAbort);
      }
    }
  }

  get(path, params = null, opts = {}) {
    let url = path;
    if (params && typeof params === "object") {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params)) {
        if (v !== null && v !== undefined && v !== "") {
          qs.set(k, String(v));
        }
      }
      const encoded = qs.toString();
      if (encoded) url = `${path}?${encoded}`;
    }
    return this.request(url, { ...opts, method: "GET" });
  }

  post(path, body = undefined, opts = {}) {
    return this.request(path, { ...opts, method: "POST", body });
  }
}

/* ---------- Safe Markdown Renderer (Pure DOM Nodes, Zero <a>) ---------- */

function findClosingDoubleStar(text, startIdx) {
  let i = startIdx;
  while (i < text.length - 1) {
    if (text[i] === "`") {
      const closeTick = text.indexOf("`", i + 1);
      if (closeTick > i + 1) {
        i = closeTick + 1;
        continue;
      }
    }
    if (text[i] === "*" && text[i + 1] === "*") {
      return i;
    }
    i += 1;
  }
  return -1;
}

function appendSafeMarkdownInline(parent, text, allowBold = true) {
  let i = 0;
  let buf = "";

  const flush = () => {
    if (!buf) return;
    parent.appendChild(document.createTextNode(buf));
    buf = "";
  };

  while (i < text.length) {
    const ch = text[i];

    // Inline code: `code`
    if (ch === "`") {
      const end = text.indexOf("`", i + 1);
      if (end > i + 1) {
        flush();
        const code = document.createElement("code");
        code.className = "md-inline-code";
        code.textContent = text.slice(i + 1, end);
        parent.appendChild(code);
        i = end + 1;
        continue;
      }
    }

    // Bold: **text**
    if (allowBold && ch === "*" && text[i + 1] === "*") {
      const end = findClosingDoubleStar(text, i + 2);
      if (end > i + 2) {
        flush();
        const strong = document.createElement("strong");
        appendSafeMarkdownInline(strong, text.slice(i + 2, end), false);
        parent.appendChild(strong);
        i = end + 2;
        continue;
      }
    }

    // Markdown links [text](url) and images ![alt](url) -> plain text "text (url)", NEVER <a>/<img>
    if (ch === "[" || (ch === "!" && text[i + 1] === "[")) {
      const isImage = ch === "!";
      const labelStart = isImage ? i + 2 : i + 1;
      const closeBracket = text.indexOf("]", labelStart);
      const nestedOpen = text.indexOf("[", labelStart);
      if (
        closeBracket !== -1 &&
        (nestedOpen === -1 || nestedOpen > closeBracket) &&
        text[closeBracket + 1] === "("
      ) {
        let depth = 1;
        let j = closeBracket + 2;
        while (j < text.length && depth > 0) {
          if (text[j] === "(") depth += 1;
          else if (text[j] === ")") depth -= 1;
          if (depth > 0) j += 1;
        }
        if (depth === 0) {
          const label = text.slice(labelStart, closeBracket).trim();
          const url = text.slice(closeBracket + 2, j).trim();
          if (url) {
            buf += label ? `${label} (${url})` : `(${url})`;
            i = j + 1;
            continue;
          }
        }
      }
    }

    buf += ch;
    i += 1;
  }

  flush();
}

const MD_FENCE_RE = /^\s{0,3}```/;
const MD_FENCE_CLOSE_RE = /^\s{0,3}```\s*$/;
const MD_HR_RE = /^\s{0,3}(?:-{3,}|\*{3,}|_{3,})\s*$/;
const MD_HEADING_RE = /^\s{0,3}(#{1,6})\s+(.+?)(?:\s+#+\s*)?$/;
const MD_QUOTE_RE = /^\s{0,3}>/;
const MD_UL_RE = /^\s{0,3}[-*]\s+/;
const MD_OL_RE = /^\s{0,3}\d+\.\s+/;

function isBlockStartLine(line) {
  return (
    MD_FENCE_RE.test(line) ||
    MD_HR_RE.test(line) ||
    MD_HEADING_RE.test(line) ||
    MD_QUOTE_RE.test(line) ||
    MD_UL_RE.test(line) ||
    MD_OL_RE.test(line)
  );
}

function renderSafeMarkdownBlocks(target, lines, depth = 0) {
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    if (/^\s*$/.test(line)) {
      i += 1;
      continue;
    }

    // Fenced code block
    if (MD_FENCE_RE.test(line)) {
      i += 1;
      const codeLines = [];
      while (i < lines.length && !MD_FENCE_CLOSE_RE.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const pre = document.createElement("pre");
      pre.className = "md-code-block";
      const code = document.createElement("code");
      code.textContent = codeLines.join("\n");
      pre.appendChild(code);
      target.appendChild(pre);
      continue;
    }

    // Horizontal rule
    if (MD_HR_RE.test(line)) {
      const hr = document.createElement("hr");
      hr.className = "md-hr";
      target.appendChild(hr);
      i += 1;
      continue;
    }

    // Headings (#, ##, ### ...)
    const hMatch = line.match(MD_HEADING_RE);
    if (hMatch) {
      const level = Math.min(hMatch[1].length, 4);
      const heading = document.createElement(`h${level}`);
      heading.className = `md-h${level}`;
      appendSafeMarkdownInline(heading, hMatch[2]);
      target.appendChild(heading);
      i += 1;
      continue;
    }

    // Blockquote
    if (MD_QUOTE_RE.test(line)) {
      const quoteLines = [];
      while (i < lines.length && MD_QUOTE_RE.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s{0,3}>\s?/, ""));
        i += 1;
      }
      const bq = document.createElement("blockquote");
      bq.className = "md-blockquote";
      if (depth < 3) {
        renderSafeMarkdownBlocks(bq, quoteLines, depth + 1);
      } else {
        const p = document.createElement("p");
        p.className = "md-p";
        p.textContent = quoteLines.join("\n");
        bq.appendChild(p);
      }
      target.appendChild(bq);
      continue;
    }

    // Unordered list (- or *)
    if (MD_UL_RE.test(line)) {
      const ul = document.createElement("ul");
      ul.className = "md-list";
      while (i < lines.length && MD_UL_RE.test(lines[i]) && !MD_HR_RE.test(lines[i])) {
        const li = document.createElement("li");
        appendSafeMarkdownInline(li, lines[i].replace(MD_UL_RE, ""));
        ul.appendChild(li);
        i += 1;
      }
      target.appendChild(ul);
      continue;
    }

    // Ordered list (1. 2. ...)
    if (MD_OL_RE.test(line)) {
      const ol = document.createElement("ol");
      ol.className = "md-list md-olist";
      while (i < lines.length && MD_OL_RE.test(lines[i])) {
        const li = document.createElement("li");
        appendSafeMarkdownInline(li, lines[i].replace(MD_OL_RE, ""));
        ol.appendChild(li);
        i += 1;
      }
      target.appendChild(ol);
      continue;
    }

    // Paragraph
    const paraLines = [];
    while (i < lines.length && !/^\s*$/.test(lines[i]) && (paraLines.length === 0 || !isBlockStartLine(lines[i]))) {
      paraLines.push(lines[i]);
      i += 1;
    }
    const p = document.createElement("p");
    p.className = "md-p";
    for (let idx = 0; idx < paraLines.length; idx += 1) {
      if (idx > 0) p.appendChild(document.createElement("br"));
      appendSafeMarkdownInline(p, paraLines[idx]);
    }
    target.appendChild(p);
  }
}

export function renderSafeMarkdown(md, { maxChars = 20000 } = {}) {
  const frag = document.createDocumentFragment();
  const limit =
    Number.isFinite(Number(maxChars)) && Number(maxChars) > 0 ? Math.floor(Number(maxChars)) : 20000;
  let source = md === null || md === undefined ? "" : String(md);
  source = source.replace(/\r\n?/g, "\n");
  let truncated = false;
  if (source.length > limit) {
    source = source.slice(0, limit);
    truncated = true;
  }

  if (source.trim()) {
    renderSafeMarkdownBlocks(frag, source.split("\n"), 0);
  }

  if (truncated) {
    const notice = document.createElement("p");
    notice.className = "md-truncated";
    notice.textContent = "…（已截断）";
    frag.appendChild(notice);
  }

  return frag;
}
