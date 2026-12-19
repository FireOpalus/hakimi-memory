/**
 * Hakimi Memory Inspector — Privacy-Safe Hash Router
 *
 * Strictly encodes only enumerated view names, explorer subtabs, and opaque IDs
 * (nodeId, factId, ev). Never encodes free-text search queries, filters, tokens,
 * as_of timestamps, or memory content.
 */

import { EPISODES } from "./utils.js";

export const EXPLORER_SUBTABS = Object.freeze([
  "events",
  "facts",
  ...(EPISODES ? ["episodes"] : []),
  "notebook_notes",
  "workspaces",
  "timeline",
  "triage",
  "sessions_world",
]);

const OVERLAY_ONLY_VIEWS = new Set([
  "overview",
  "checkup",
  "debugger",
  "benchmark",
]);

function safeDecode(segment) {
  try {
    return decodeURIComponent(segment);
  } catch {
    return null;
  }
}

function parseQueryEv(queryPart) {
  if (!queryPart) return null;
  const pairs = queryPart.split("&");
  for (const pair of pairs) {
    if (!pair) continue;
    const eqIdx = pair.indexOf("=");
    const rawKey = eqIdx >= 0 ? pair.slice(0, eqIdx) : pair;
    const key = safeDecode(rawKey);
    if (key !== "ev") continue;
    const rawVal = eqIdx >= 0 ? pair.slice(eqIdx + 1) : "";
    const val = safeDecode(rawVal);
    if (val && val.trim()) {
      return val.trim();
    }
    return null;
  }
  return null;
}

/**
 * Parse a location.hash string into a normalized route object.
 * Unknown or malformed hashes normalize cleanly to `{ view: "graph" }`.
 */
export function parseHash(hash) {
  const raw = String(hash || "");
  const stripped = raw.startsWith("#") ? raw.slice(1) : raw;
  const qIdx = stripped.indexOf("?");
  const pathPart = qIdx >= 0 ? stripped.slice(0, qIdx) : stripped;
  const queryPart = qIdx >= 0 ? stripped.slice(qIdx + 1) : "";
  const ev = parseQueryEv(queryPart);

  const withEv = (route) => (ev ? { ...route, ev } : route);

  if (pathPart === "" || pathPart === "/") {
    return withEv({ view: "graph" });
  }

  if (!pathPart.startsWith("/")) {
    return { view: "graph" };
  }

  const trimmed =
    pathPart.endsWith("/") && pathPart.length > 1
      ? pathPart.slice(1, -1)
      : pathPart.slice(1);
  const segments = trimmed.split("/");
  if (segments.some((s) => s.length === 0)) {
    return { view: "graph" };
  }

  const head = segments[0];

  if (head === "node") {
    if (segments.length !== 2) return { view: "graph" };
    const nodeId = safeDecode(segments[1]);
    if (!nodeId || !nodeId.trim()) return { view: "graph" };
    return withEv({ view: "graph", nodeId: nodeId.trim() });
  }

  if (OVERLAY_ONLY_VIEWS.has(head)) {
    if (segments.length !== 1) return { view: "graph" };
    return withEv({ view: head });
  }

  if (head === "knowledge") {
    if (segments.length === 1) {
      return withEv({ view: "knowledge" });
    }
    if (segments.length === 2) {
      const docId = safeDecode(segments[1]);
      if (!docId || !docId.trim()) return { view: "graph" };
      return withEv({ view: "knowledge", docId: docId.trim() });
    }
    return { view: "graph" };
  }

  if (head === "explorer") {
    if (segments.length === 1) {
      return withEv({ view: "explorer", subtab: "events" });
    }
    const subtab = segments[1];
    if (!EXPLORER_SUBTABS.includes(subtab)) {
      return { view: "graph" };
    }
    if (segments.length === 2) {
      return withEv({ view: "explorer", subtab });
    }
    if (segments.length === 3 && subtab === "facts") {
      const factId = safeDecode(segments[2]);
      if (!factId || !factId.trim()) return { view: "graph" };
      return withEv({ view: "explorer", subtab: "facts", factId: factId.trim() });
    }
    return { view: "graph" };
  }

  return { view: "graph" };
}

/**
 * Serialize a route object into a canonical hash string starting with `#/`.
 */
export function serializeRoute(route) {
  const r = route && typeof route === "object" ? route : { view: "graph" };
  let base = "#/";

  if (r.view === "graph") {
    const nodeId = typeof r.nodeId === "string" ? r.nodeId.trim() : "";
    base = nodeId ? `#/node/${encodeURIComponent(nodeId)}` : "#/";
  } else if (OVERLAY_ONLY_VIEWS.has(r.view)) {
    base = `#/${r.view}`;
  } else if (r.view === "knowledge") {
    const docId = typeof r.docId === "string" ? r.docId.trim() : "";
    base = docId ? `#/knowledge/${encodeURIComponent(docId)}` : "#/knowledge";
  } else if (r.view === "explorer") {
    const subtab = EXPLORER_SUBTABS.includes(r.subtab) ? r.subtab : "events";
    const factId = typeof r.factId === "string" ? r.factId.trim() : "";
    if (subtab === "facts" && factId) {
      base = `#/explorer/facts/${encodeURIComponent(factId)}`;
    } else {
      base = `#/explorer/${subtab}`;
    }
  } else {
    base = "#/";
  }

  const ev = typeof r.ev === "string" ? r.ev.trim() : "";
  if (ev) {
    return `${base}?ev=${encodeURIComponent(ev)}`;
  }
  return base;
}

/**
 * Create a hash-based history router with loop protection.
 */
export function createRouter({ onRoute } = {}) {
  let started = false;
  let lastSerialized = null;
  let currentRoute = parseHash(window.location.hash);

  function handleHashChange() {
    if (!started) return;
    const rawHash = window.location.hash || "";
    const parsed = parseHash(rawHash);
    const canonical = serializeRoute(parsed);

    if (rawHash !== canonical) {
      window.history.replaceState(null, "", canonical);
    }

    if (canonical === lastSerialized) {
      currentRoute = parsed;
      return;
    }

    lastSerialized = canonical;
    currentRoute = parsed;
    if (typeof onRoute === "function") {
      onRoute({ ...parsed }, { source: "hashchange" });
    }
  }

  function push(route) {
    const canonical = serializeRoute(route);
    const parsed = parseHash(canonical);
    currentRoute = parsed;
    if (canonical === lastSerialized && window.location.hash === canonical) {
      return canonical;
    }
    lastSerialized = canonical;
    if (window.location.hash !== canonical) {
      window.location.hash = canonical;
    }
    return canonical;
  }

  function replace(route) {
    const canonical = serializeRoute(route);
    const parsed = parseHash(canonical);
    currentRoute = parsed;
    if (canonical === lastSerialized && window.location.hash === canonical) {
      return canonical;
    }
    lastSerialized = canonical;
    if (window.location.hash !== canonical) {
      window.history.replaceState(null, "", canonical);
    }
    return canonical;
  }

  function current() {
    if (!started) {
      return parseHash(window.location.hash);
    }
    return { ...currentRoute };
  }

  function start() {
    if (!started) {
      started = true;
      window.addEventListener("hashchange", handleHashChange);
    }
    const rawHash = window.location.hash || "";
    const parsed = parseHash(rawHash);
    const canonical = serializeRoute(parsed);
    if (rawHash !== canonical) {
      window.history.replaceState(null, "", canonical);
    }
    lastSerialized = canonical;
    currentRoute = parsed;
    if (typeof onRoute === "function") {
      onRoute({ ...parsed }, { source: "start" });
    }
    return { ...parsed };
  }

  function stop() {
    if (started) {
      window.removeEventListener("hashchange", handleHashChange);
      started = false;
    }
    lastSerialized = null;
  }

  return {
    push,
    replace,
    current,
    start,
    stop,
  };
}
