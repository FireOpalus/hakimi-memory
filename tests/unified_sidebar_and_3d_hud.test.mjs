/**
 * Node-only unit & DOM/CSS contract tests for the Unified Left Glass Sidebar
 * (#hud-dock) and 2D/3D Constellation HUD integration.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { ConstellationGraph, paintStarStamp, starMarker, starStyle } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { Constellation3DView } from "../src/hakimi_memory/inspector_ui/constellation_3d.js";
import { createGraphHudController, KIND_META } from "../src/hakimi_memory/inspector_ui/graph_hud.js";
import { createStarLegend, starKind, STAR_TYPES } from "../src/hakimi_memory/inspector_ui/star_types.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const UI_DIR = path.resolve(__dirname, "../src/hakimi_memory/inspector_ui");
const INDEX_HTML_PATH = path.join(UI_DIR, "index.html");
const STYLES_CSS_PATH = path.join(UI_DIR, "styles.css");
const STUDIO_CSS_PATH = path.join(UI_DIR, "studio.css");
const APP_JS_PATH = path.join(UI_DIR, "app.js");
const HUD_JS_PATH = path.join(UI_DIR, "graph_hud.js");
const CONSTELLATION_JS_PATH = path.join(UI_DIR, "constellation.js");

function assertBalancedBraces(cssText, filename) {
  const stripped = cssText.replace(/\/\*[\s\S]*?\*\//g, "");
  let depth = 0;
  for (let i = 0; i < stripped.length; i += 1) {
    const ch = stripped[i];
    if (ch === "{") depth += 1;
    else if (ch === "}") depth -= 1;
    assert.ok(depth >= 0, `Unexpected closing brace in ${filename} near offset ${i}`);
  }
  assert.equal(depth, 0, `Unclosed CSS block in ${filename} (depth=${depth})`);
}

/* ---------- 1. index.html Structure, Legacy ID Preservation & Security ---------- */

test("index.html includes unified left sidebar, 3D canvas/modes, and preserves all legacy IDs", () => {
  const html = fs.readFileSync(INDEX_HTML_PATH, "utf8");

  // New unified dock & 3D controls
  const requiredNewFragments = [
    'id="hud-dock"',
    'id="hud-dock-toggle"',
    'id="constellation-3d-canvas"',
    'class="constellation-canvas constellation-3d-canvas"',
    'id="view-mode-group"',
    'id="view-mode-2d"',
    'id="view-mode-3d"',
    'id="z-mode-tools"',
    'data-zmode="semantic"',
    'data-zmode="timeline"',
    'data-zmode="layers"',
    "语义 3D",
    "时空隧道",
    "层级全息",
    'id="hud-slim-dim-btn"',
    'id="hud-slim-search-btn"',
    'id="hud-slim-xray-btn"',
    'id="hud-timeline"',
    'id="hud-camera-dock"',
  ];
  for (const frag of requiredNewFragments) {
    assert.ok(html.includes(frag), `Missing required unified sidebar / 3D HTML fragment: ${frag}`);
  }

  // Preserved legacy IDs, classes & attributes
  const requiredLegacyFragments = [
    'class="hud-topbar',
    'id="memory-mark"',
    'id="hud-graph-stats"',
    'id="spotlight-form"',
    'id="spotlight-input"',
    'id="spotlight-clear-btn"',
    'id="dialogue-toggle"',
    'id="dialogue-browser"',
    'id="spotlight-tray"',
    'id="btn-xray-toggle"',
    'id="health-dot"',
    'id="xray-score-text"',
    'data-overlay="overview"',
    'data-overlay="checkup"',
    'data-overlay="explorer"',
    'data-overlay="knowledge"',
    'data-overlay="benchmark"',
    'id="theme-toggle-btn"',
    'id="logout-btn"',
    'id="hud-more-btn"',
    'id="hud-more-menu"',
    'id="hud-more-theme"',
    'id="hud-more-logout"',
    'id="map-layout"',
    'id="layout-orbit"',
    'id="layout-topics"',
    'id="label-tools"',
    'id="labels-inline"',
    'id="labels-outer"',
    'id="nebula-more"',
    'id="topic-tools"',
    'id="topic-back"',
    'id="topic-picker"',
    'id="domain-tools"',
    'data-domain="all"',
    'data-domain="owner"',
    'data-domain="self"',
    'data-domain="sessions"',
    'data-domain="world"',
    "主人私有 (Z2)",
    "自身记忆 (Self)",
    "会话记忆 (Z1)",
    "公共世界 (Z0)",
    'id="hud-left-rail"',
    'id="hud-left-rail-toggle"',
    'id="hud-rail-body"',
    'class="hud-lens-btn',
    'id="hud-layer-filters"',
    'id="hud-scale-toggle"',
    'id="hud-scale-panel"',
    'id="scale-all"',
    'id="scale-custom"',
    'id="scale-max-facts"',
    'id="scale-max-events"',
    'id="scale-max-episodes"',
    'id="scale-max-notebook"',
    'id="scale-max-notes"',
    'id="scale-max-sessions"',
    'id="scale-include-superseded"',
    'id="hud-scale-reset"',
    'id="node-inspector"',
    'id="constellation-canvas"',
    'id="constellation-overlay-canvas"',
    'id="constellation-core-canvas"',
  ];
  for (const frag of requiredLegacyFragments) {
    assert.ok(html.includes(frag), `Missing preserved legacy HTML fragment: ${frag}`);
  }

  // Canvas stacking order: 2D -> 3D -> core -> overlay
  const idx2d = html.indexOf('id="constellation-canvas"');
  const idx3d = html.indexOf('id="constellation-3d-canvas"');
  const idxOverlay = html.indexOf('id="constellation-overlay-canvas"');
  assert.ok(idx2d < idx3d && idx3d < idxOverlay, "Expected canvas stack order: 2D -> 3D -> overlay");

  // Strict CSP / offline hygiene
  assert.equal(html.includes("https://"), false, "index.html must not contain external HTTPS URLs");
  for (const jsPath of [APP_JS_PATH, HUD_JS_PATH, CONSTELLATION_JS_PATH]) {
    const src = fs.readFileSync(jsPath, "utf8");
    assert.equal(/\binnerHTML\b/.test(src), false, `innerHTML forbidden in ${path.basename(jsPath)}`);
    assert.equal(/\bouterHTML\b/.test(src), false, `outerHTML forbidden in ${path.basename(jsPath)}`);
    assert.equal(/\binsertAdjacentHTML\b/.test(src), false, `insertAdjacentHTML forbidden in ${path.basename(jsPath)}`);
  }
});

/* ---------- 2. CSS Balance & Dual-Theme Rules ---------- */

test("styles.css and studio.css have balanced braces and dual-theme unified dock & 3D rules", () => {
  const stylesCss = fs.readFileSync(STYLES_CSS_PATH, "utf8");
  const studioCss = fs.readFileSync(STUDIO_CSS_PATH, "utf8");

  assertBalancedBraces(stylesCss, "styles.css");
  assertBalancedBraces(studioCss, "studio.css");

  const requiredSelectors = [
    "--hud-dock-right",
    ".constellation-3d-canvas",
    ".hud-dock",
    '[data-theme="dark"] .hud-dock',
    '[data-theme="light"] .hud-dock',
    ".hud-dock.collapsed",
    '[data-theme="dark"] .hud-dock.collapsed',
    '[data-theme="light"] .hud-dock.collapsed',
    ".hud-view-mode",
    '[data-theme="dark"] .hud-view-mode',
    '[data-theme="light"] .hud-view-mode',
    ".hud-zmode-group",
    '[data-theme="dark"] .hud-zmode-group',
    '[data-theme="light"] .hud-zmode-group',
    '[data-theme="light"] .hud-zmode-btn.active',
    ".hud-dock.mobile-open",
    '#app-shell[data-view-mode="3d"] :is(#topic-labels, #nebula-labels)',
    ".hud-dock.collapsed.mobile-open .hud-dock-footer",
    ".hud-dock.collapsed.mobile-open .hud-footer-btn",
    ".hud-dock.collapsed.mobile-open .hud-footer-btn--logout",
  ];
  for (const sel of requiredSelectors) {
    assert.ok(stylesCss.includes(sel), `Expected selector/rule in styles.css: ${sel}`);
  }

  assert.match(
    stylesCss,
    /\.constellation-overlay-canvas\s*\{[^}]*pointer-events:\s*none;[^}]*z-index:\s*2;/,
    "Overlay canvas must remain pointer-events: none; z-index: 2"
  );
  assert.match(
    stylesCss,
    /\.constellation-3d-canvas\s*\{[^}]*z-index:\s*1;/,
    "3D canvas must sit at z-index: 1 under overlay canvas"
  );
  assert.ok(studioCss.includes(".hud-dock"), "Expected .hud-dock harmonization in studio.css");
});

/* ---------- Headless DOM Harness for graph_hud.js ---------- */

function installMiniDom({ innerWidth = 1440, innerHeight = 900, search = "" } = {}) {
  class FakeNode {
    constructor(nodeName) {
      this.nodeName = nodeName;
      this.childNodes = [];
      this.parentNode = null;
      this._textContent = "";
    }
    get firstChild() {
      return this.childNodes[0] || null;
    }
    get children() {
      return this.childNodes.filter((c) => c instanceof FakeElement);
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === doc.body || cur === doc.documentElement) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    get textContent() {
      if (this.childNodes.length === 0) return this._textContent;
      return this.childNodes.map((c) => c.textContent).join("");
    }
    set textContent(v) {
      this.childNodes = [];
      this._textContent = String(v ?? "");
    }
    appendChild(child) {
      if (child.nodeName === "#document-fragment") {
        for (const sub of [...child.childNodes]) this.appendChild(sub);
        return child;
      }
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    append(...items) {
      for (const item of items) {
        if (item instanceof FakeNode) this.appendChild(item);
        else if (item !== null && item !== undefined) this.appendChild(doc.createTextNode(String(item)));
      }
    }
    prepend(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.unshift(child);
    }
    replaceChildren(...items) {
      for (const ch of this.childNodes) ch.parentNode = null;
      this.childNodes = [];
      this.append(...items);
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) {
        this.childNodes.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    remove() {
      if (this.parentNode) this.parentNode.removeChild(this);
    }
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    }
  }

  class FakeElement extends FakeNode {
    constructor(tag) {
      super(String(tag).toUpperCase());
      this.tagName = this.nodeName;
      this.attrs = new Map();
      this.dataset = {};
      this._styleProps = new Map();
      this.style = {
        setProperty: (k, v) => this._styleProps.set(k, String(v)),
        getPropertyValue: (k) => this._styleProps.get(k) || "",
      };
      this.listeners = new Map();
      this.value = "";
      this.checked = false;
      this.disabled = false;
      this.hidden = false;
      this.scrollTop = 0;
      this.offsetHeight = 0;
      this.offsetWidth = 0;
      this._rectFn = () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 });
      this.classList = {
        add: (...cls) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          cls.forEach((c) => set.add(c));
          this.className = [...set].join(" ");
        },
        remove: (...cls) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          cls.forEach((c) => set.delete(c));
          this.className = [...set].join(" ");
        },
        toggle: (cls, force) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          const shouldHave = force === undefined ? !set.has(cls) : Boolean(force);
          if (shouldHave) set.add(cls);
          else set.delete(cls);
          this.className = [...set].join(" ");
          return shouldHave;
        },
        contains: (cls) => this.className.split(/\s+/).includes(cls),
      };
    }
    get id() {
      return this.attrs.get("id") || "";
    }
    set id(v) {
      this.attrs.set("id", String(v));
    }
    get className() {
      return this.attrs.get("class") || "";
    }
    set className(v) {
      this.attrs.set("class", String(v));
    }
    setAttribute(k, v) {
      this.attrs.set(k, String(v));
      if (k === "hidden") this.hidden = true;
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        this.dataset[camel] = String(v);
      }
    }
    getAttribute(k) {
      return this.attrs.has(k) ? this.attrs.get(k) : null;
    }
    getBoundingClientRect() {
      return this._rectFn();
    }
    addEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      list.push(fn);
      this.listeners.set(type, list);
    }
    removeEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      this.listeners.set(type, list.filter((x) => x !== fn));
    }
    async dispatch(type, ev = {}) {
      const eventObj = { target: this, preventDefault() {}, stopPropagation() {}, ...ev };
      const list = this.listeners.get(type) || [];
      for (const fn of [...list]) {
        await fn(eventObj);
      }
    }
    focus() {}
    select() {}
    querySelectorAll(sel) {
      const out = [];
      const match = (el) => {
        if (sel.startsWith("#")) return el.id === sel.slice(1);
        if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
        return el.tagName.toLowerCase() === sel.toLowerCase();
      };
      const walk = (node) => {
        for (const ch of node.childNodes) {
          if (ch instanceof FakeElement) {
            if (match(ch)) out.push(ch);
            walk(ch);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    }
  }

  const docListeners = new Map();
  const doc = {
    hidden: false,
    documentElement: null,
    body: null,
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: (txt) => {
      const n = new FakeNode("#text");
      n._textContent = String(txt ?? "");
      return n;
    },
    createDocumentFragment: () => new FakeNode("#document-fragment"),
    getElementById: (id) => doc.body.querySelector(`#${id}`),
    querySelector: (sel) => doc.body.querySelector(sel),
    querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
    addEventListener: (type, fn) => {
      const list = docListeners.get(type) || [];
      list.push(fn);
      docListeners.set(type, list);
    },
    removeEventListener: () => {},
  };
  doc.documentElement = new FakeElement("html");
  doc.documentElement.setAttribute("data-theme", "dark");
  doc.body = new FakeElement("body");
  doc.documentElement.appendChild(doc.body);

  const storage = new Map();
  const winListeners = new Map();
  const win = {
    innerWidth,
    innerHeight,
    devicePixelRatio: 1,
    location: {
      href: `http://127.0.0.1:12151/${search ? `?${search.replace(/^\?/, "")}` : ""}#/`,
      search: search ? (search.startsWith("?") ? search : `?${search}`) : "",
      hash: "#/",
    },
    history: {
      state: null,
      replaceState(_st, _t, url) {
        const s = String(url);
        win.location.href = s;
        const u = new URL(s);
        win.location.search = u.search;
        win.location.hash = u.hash;
      },
    },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    addEventListener: (type, fn) => {
      const list = winListeners.get(type) || [];
      list.push(fn);
      winListeners.set(type, list);
    },
    removeEventListener: () => {},
    dispatchEvent: (type) => {
      for (const fn of winListeners.get(type) || []) fn({});
    },
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => setTimeout(() => fn(performance.now()), 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
  };

  const prev = {
    document: globalThis.document,
    window: globalThis.window,
    Node: globalThis.Node,
    Element: globalThis.Element,
    ResizeObserver: globalThis.ResizeObserver,
  };
  globalThis.document = doc;
  globalThis.window = win;
  globalThis.Node = FakeNode;
  globalThis.Element = FakeElement;
  globalThis.ResizeObserver = undefined;

  return {
    doc,
    win,
    storage,
    restore() {
      globalThis.document = prev.document;
      globalThis.window = prev.window;
      globalThis.Node = prev.Node;
      globalThis.Element = prev.Element;
      globalThis.ResizeObserver = prev.ResizeObserver;
    },
  };
}

function mountUnifiedHudDom(doc) {
  const appShell = doc.createElement("div");
  appShell.id = "app-shell";
  doc.body.appendChild(appShell);

  const mk = (tag, id, cls = "", parent = appShell) => {
    const node = doc.createElement(tag);
    if (id) node.id = id;
    if (cls) node.className = cls;
    parent.appendChild(node);
    return node;
  };

  const dom = {};
  dom.appShell = appShell;
  dom.canvas2d = mk("canvas", "constellation-canvas", "constellation-canvas");
  dom.canvas3d = mk("canvas", "constellation-3d-canvas", "constellation-canvas constellation-3d-canvas");
  dom.canvas3d.hidden = true;
  dom.canvasCore = mk("canvas", "constellation-core-canvas");
  dom.canvasCore.hidden = true;
  dom.canvasOverlay = mk("canvas", "constellation-overlay-canvas", "constellation-canvas constellation-overlay-canvas");
  dom.nebulaLabels = mk("div", "nebula-labels");
  dom.skyLabels = mk("div", "sky-labels");
  dom.skyLabels.hidden = true;
  dom.topicLabels = mk("div", "topic-labels");
  dom.topicInfo = mk("div", "topic-info");
  dom.topicInfo.hidden = true;
  dom.tooltip = mk("div", "graph-tooltip");
  dom.tooltip.hidden = true;
  dom.stateCard = mk("div", "graph-state-card");
  dom.stateCard.hidden = true;

  // Unified Left Glass Sidebar (#hud-dock)
  dom.hudDock = mk("aside", "hud-dock", "hud-island hud-dock");
  dom.hudDock._rectFn = () => {
    const collapsed = dom.hudDock.classList.contains("collapsed");
    const w = collapsed ? 52 : 288;
    return { left: 12, top: 12, right: 12 + w, bottom: 888, width: w, height: 876 };
  };
  dom.hudTopbar = mk("header", "", "hud-topbar hud-dock-header", dom.hudDock);
  dom.hudTopbar._rectFn = () => ({ left: 12, top: 12, right: 300, bottom: 68, width: 288, height: 56 });
  dom.graphStats = mk("span", "hud-graph-stats", "mono", dom.hudTopbar);
  dom.hudDockToggle = mk("button", "hud-dock-toggle", "hud-icon-btn", dom.hudTopbar);

  dom.slimDimBtn = mk("button", "hud-slim-dim-btn", "hud-slim-btn", dom.hudDock);
  dom.slimDimBadge = mk("span", "hud-slim-dim-badge", "mono", dom.slimDimBtn);
  dom.slimSearchBtn = mk("button", "hud-slim-search-btn", "hud-slim-btn", dom.hudDock);
  dom.slimXrayBtn = mk("button", "hud-slim-xray-btn", "hud-slim-btn", dom.hudDock);

  dom.spotlightForm = mk("form", "spotlight-form", "hud-spotlight", dom.hudDock);
  dom.spotlightInput = mk("input", "spotlight-input", "spotlight-input", dom.spotlightForm);
  dom.spotlightClear = mk("button", "spotlight-clear-btn", "spotlight-clear", dom.spotlightForm);
  dom.dialogueToggle = mk("button", "dialogue-toggle", "dialogue-toggle", dom.spotlightForm);

  // 2D/3D Switcher & Z-Axis Selector
  dom.viewModeGroup = mk("div", "view-mode-group", "hud-view-mode", dom.hudDock);
  dom.viewMode2d = mk("button", "view-mode-2d", "hud-view-mode-btn active", dom.viewModeGroup);
  dom.viewMode3d = mk("button", "view-mode-3d", "hud-view-mode-btn", dom.viewModeGroup);
  dom.zModeTools = mk("div", "z-mode-tools", "hud-zmode-group");
  dom.zModeTools.offsetHeight = 44;
  dom.zModeTools.hidden = true;
  dom.zModeBtns = {};
  for (const mode of ["semantic", "timeline", "layers"]) {
    const btn = mk("button", "", `hud-zmode-btn${mode === "semantic" ? " active" : ""}`, dom.zModeTools);
    btn.setAttribute("data-zmode", mode);
    btn.setAttribute("aria-pressed", String(mode === "semantic"));
    dom.zModeBtns[mode] = btn;
  }

  // Map layout inside #hud-dock
  dom.mapLayout = mk("div", "map-layout", "map-layout", dom.hudDock);
  dom.mapLayout.offsetHeight = 148;
  dom.layoutOrbit = mk("button", "layout-orbit", "", dom.mapLayout);
  dom.layoutTopics = mk("button", "layout-topics", "", dom.mapLayout);
  dom.labelTools = mk("div", "label-tools", "", dom.mapLayout);
  dom.labelsInline = mk("button", "labels-inline", "", dom.labelTools);
  dom.labelsOuter = mk("button", "labels-outer", "", dom.labelTools);
  dom.nebulaMore = mk("select", "nebula-more", "", dom.labelTools);
  dom.topicTools = mk("div", "topic-tools", "", dom.mapLayout);
  dom.topicTools.hidden = true;
  dom.topicBack = mk("button", "topic-back", "", dom.topicTools);
  dom.topicPicker = mk("select", "topic-picker", "", dom.topicTools);

  // X-Ray & Left Rail inside #hud-dock
  dom.xrayBtn = mk("button", "btn-xray-toggle", "hud-pill-btn hud-xray-btn", dom.hudDock);
  dom.xrayScore = mk("span", "xray-score-text", "", dom.xrayBtn);
  dom.leftRail = mk("section", "hud-left-rail", "hud-left-rail collapsed", dom.hudDock);
  dom.leftRailToggle = mk("button", "hud-left-rail-toggle", "hud-rail-head", dom.leftRail);
  dom.railBody = mk("div", "hud-rail-body", "hud-rail-body", dom.leftRail);
  dom.layerFilters = mk("div", "hud-layer-filters", "", dom.railBody);
  dom.railTip = mk("div", "", "hud-rail-tip", dom.railBody);
  dom.railTip.textContent = "拖动平移 · 滚轮缩放 · 双击固定";

  // Popouts & Free-sky elements
  dom.dialogueBrowser = mk("section", "dialogue-browser", "hud-island dialogue-browser");
  dom.dialogueBrowser.hidden = true;
  dom.dialogueCount = mk("span", "dialogue-count", "", dom.dialogueBrowser);
  dom.dialogueClose = mk("button", "dialogue-browser-close", "", dom.dialogueBrowser);
  dom.dialogueModes = mk("div", "dialogue-modes", "", dom.dialogueBrowser);
  dom.conversationMode = mk("button", "conversation-mode", "", dom.dialogueModes);
  dom.episodeMode = mk("button", "episode-mode", "", dom.dialogueModes);
  dom.followupMode = mk("button", "followup-mode", "", dom.dialogueModes);
  dom.dialogueFilter = mk("input", "dialogue-filter", "", dom.dialogueBrowser);
  dom.dialogueList = mk("div", "dialogue-list", "", dom.dialogueBrowser);

  dom.spotlightTray = mk("div", "spotlight-tray", "hud-island spotlight-tray");
  dom.spotlightTray.hidden = true;
  dom.spotlightTrayBody = mk("div", "spotlight-tray-body", "", dom.spotlightTray);
  dom.spotlightTrayClose = mk("button", "spotlight-tray-close", "", dom.spotlightTray);
  dom.spotlightOpenLab = mk("button", "spotlight-open-lab", "", dom.spotlightTray);

  dom.xrayBanner = mk("div", "hud-xray-banner", "hud-island hud-xray-banner");
  dom.xrayBanner.hidden = true;
  dom.xrayBanner._rectFn = () => ({ left: 500, top: 12, right: 980, bottom: 50, width: 480, height: 38 });
  dom.xrayBannerText = mk("span", "hud-xray-banner-text", "", dom.xrayBanner);
  dom.xrayOpenCheckup = mk("button", "hud-xray-open-checkup", "", dom.xrayBanner);

  dom.hudTimeline = mk("div", "hud-timeline", "hud-island hud-timeline");
  dom.hudTimeline._rectFn = () => ({ left: 420, top: 842, right: 940, bottom: 886, width: 520, height: 44 });
  dom.timelineLive = mk("button", "timeline-live-btn", "", dom.hudTimeline);
  dom.timelinePlay = mk("button", "timeline-play", "", dom.hudTimeline);
  dom.timelinePlay.appendChild(doc.createElement("path"));
  dom.timelineBars = mk("path", "timeline-bars", "", dom.hudTimeline);
  dom.timelineElapsed = mk("use", "timeline-elapsed", "", dom.hudTimeline);
  dom.timelineSlider = mk("input", "timeline-slider", "", dom.hudTimeline);
  dom.timelineReadout = mk("span", "timeline-readout", "", dom.hudTimeline);
  dom.timelineCount = mk("span", "timeline-count", "", dom.hudTimeline);

  dom.hudCameraDock = mk("div", "hud-camera-dock", "hud-island hud-camera-dock");
  dom.hudCameraDock._rectFn = () => ({ left: 1210, top: 842, right: 1426, bottom: 886, width: 216, height: 44 });
  dom.camLayers = mk("button", "cam-layers", "", dom.hudCameraDock);
  dom.camZoomIn = mk("button", "cam-zoom-in", "", dom.hudCameraDock);
  dom.camZoomOut = mk("button", "cam-zoom-out", "", dom.hudCameraDock);
  dom.camFit = mk("button", "cam-fit", "", dom.hudCameraDock);
  dom.camRelayout = mk("button", "cam-relayout", "", dom.hudCameraDock);
  dom.camPause = mk("button", "cam-pause", "", dom.hudCameraDock);
  dom.camRefresh = mk("button", "cam-refresh", "", dom.hudCameraDock);

  dom.dialogueStage = mk("div", "dialogue-stage");
  dom.dialogueStage.hidden = true;
  dom.inspector = mk("aside", "node-inspector", "hud-island node-inspector");
  dom.inspector.hidden = true;
  dom.inspector._rectFn = () => ({ left: 1032, top: 12, right: 1428, bottom: 828, width: 396, height: 816 });
  dom.inspectorBadges = mk("div", "node-inspector-badges", "", dom.inspector);
  dom.inspectorTitle = mk("h3", "node-inspector-title", "", dom.inspector);
  dom.inspectorPin = mk("button", "node-inspector-pin", "", dom.inspector);
  dom.inspectorClose = mk("button", "node-inspector-close", "", dom.inspector);
  dom.inspectorBody = mk("div", "node-inspector-body", "", dom.inspector);
  dom.toastContainer = mk("div", "toast-container");

  return dom;
}

function makeFakeGraph(nodes = []) {
  const nodeById = new Map(nodes.map((n) => [n.id, n]));
  const g = {
    width: 1440,
    height: 900,
    nodes,
    edges: [],
    nodeById,
    callbacks: {},
    atlas: { enabled: false, focus: null, index: null, contains: () => true, refresh() {} },
    searchHits: new Map(),
    timeRange: { now_ts: 1735689600 },
    viewportInsets: { top: 0, right: 0, bottom: 0, left: 0 },
    selectedId: null,
    onlyIssues: false,
    xrayMode: false,
    externalLabels: true,
    externalRendererActive: false,
    suspended: false,
    physicsPaused: false,
    _visibilityRev: 0,
    _searchVersion: 0,
    calls: [],
    setViewportInsets(v) {
      this.viewportInsets = v;
      this.calls.push(["setViewportInsets", v]);
    },
    setExternalRendererActive(flag) {
      this.externalRendererActive = Boolean(flag);
      this.calls.push(["setExternalRendererActive", Boolean(flag)]);
    },
    setOnlyIssues(v) { this.onlyIssues = Boolean(v); },
    setVisibleKinds() {},
    setXrayMode(v) { this.xrayMode = Boolean(v); },
    setAsOfTimestamp() {},
    setShowKnowledgeRing() {},
    setDomainView() {},
    setEpisodeFocus() {},
    setConversationFocus() {},
    fitToView(a) { this.calls.push(["fitToView", a]); },
    zoomBy(f) { this.calls.push(["zoomBy", f]); },
    resize() { this.calls.push(["resize"]); },
    relayout() { this.calls.push(["relayout"]); },
    setData(data) {
      this.nodes = Array.isArray(data?.nodes) ? data.nodes : [];
      this.edges = Array.isArray(data?.edges) ? data.edges : [];
      this.nodeById = new Map(this.nodes.map((n) => [n.id, n]));
      this.topicMap = data?.topic_map || null;
    },
    setSearchOverlay() {},
    clearSearchOverlay() {},
    invalidateScene() {},
    wakeAmbient() {},
    _requestRender() {},
    clearSelection() { this.selectedId = null; },
    selectNode(id, opts) {
      this.selectedId = id;
      const n = this.nodeById.get(id);
      if (n) this.callbacks.onNodeSelect?.(n);
      this.callbacks.onSceneSync?.({ reason: "select", nodeId: id, fly: Boolean(opts?.fly) });
    },
    isNodeVisible() { return true; },
    isNodeInLayer() { return true; },
    isEdgeVisible() { return true; },
    getNodeTemporalState() { return { visible: true, activeAtTime: true, historicalActive: false, supersededGhost: false }; },
    getVisibleCounts() { return { nodes: this.nodes.length, edges: this.edges.length, active: this.nodes.length, historical: 0 }; },
  };
  return g;
}

function makeMockView3D({ allowActivate = true } = {}) {
  let active = false;
  let zMode = "semantic";
  const calls = [];
  return {
    calls,
    activate() {
      calls.push(["activate"]);
      if (!allowActivate) return false;
      active = true;
      return true;
    },
    deactivate() {
      calls.push(["deactivate"]);
      active = false;
    },
    isActive: () => active,
    setZMode(m) {
      zMode = m;
      calls.push(["setZMode", m]);
    },
    getZMode: () => zMode,
    syncFromGraph(opts) {
      calls.push(["syncFromGraph", opts]);
    },
    setTheme(t) {
      calls.push(["setTheme", t]);
    },
    setSuspended(f) {
      calls.push(["setSuspended", f]);
    },
    resize() {
      calls.push(["resize"]);
    },
    fitToView() {
      calls.push(["fitToView"]);
    },
    zoomBy(factor) {
      calls.push(["zoomBy", factor]);
    },
    flyToNode(id) {
      calls.push(["flyToNode", id]);
    },
    wakeAmbient(ms) {
      calls.push(["wakeAmbient", ms]);
    },
  };
}

/* ---------- 3. Viewport Insets & Unified Sidebar Collapse ---------- */

test("The shared star key previews categories and clears missing pins", async () => {
  const env = installMiniDom();
  try {
    assert.deepEqual(Object.keys(STAR_TYPES).sort(), [...Object.keys(KIND_META), "knowledge_media"].sort());
    for (const [kind, type] of Object.entries(STAR_TYPES)) {
      for (const theme of ["dark", "light"]) assert.equal(type[theme], starStyle(theme, kind).fill);
    }
    assert.equal(STAR_TYPES.entity.dark, "#ffdab1");
    assert.equal(STAR_TYPES.fact.light, "#1e3557");
    assert.equal(STAR_TYPES.knowledge_media.dark, "#d8b4fe");
    assert.equal(starKind({ kind: "knowledge_doc", meta: { modality: "image" } }), "knowledge_media");
    const publicSelf = { kind: "self_fact", meta: { has_public_lens: true } };
    assert.equal(starKind(publicSelf, "world"), "public_experience");
    assert.equal(starKind(publicSelf, "self"), "self_fact");
    const root = env.doc.createElement("div");
    const previews = [];
    const update = createStarLegend(root, KIND_META, kind => previews.push(kind));
    update(new Map([["entity", 20], ["conversation", 7]]));
    const shown = () => root.children.filter(btn => !btn.hidden);
    const [entity, conversation] = shown();
    assert.deepEqual(shown().map(btn => btn.textContent), ["实体", "对话"]);
    assert.equal(entity.getAttribute("aria-label"), "突出显示实体枢纽");
    assert.equal(entity.querySelector(".sky-glyph").dataset.kind, "entity");
    assert.match(conversation.title, /7 个/);
    await entity.dispatch("pointerenter", { pointerType: "mouse" });
    await entity.dispatch("pointerleave");
    assert.deepEqual(previews, ["entity", null]);
    await entity.dispatch("click");
    await conversation.dispatch("focus");
    assert.equal(previews.at(-1), "conversation");
    assert.equal(entity.getAttribute("aria-pressed"), "true");
    await conversation.dispatch("blur");
    assert.equal(previews.at(-1), "entity");
    await entity.dispatch("keydown", { key: "Escape" });
    assert.equal(previews.at(-1), null);
    assert.equal(entity.getAttribute("aria-pressed"), "false");
    await entity.dispatch("click");
    update(new Map([["conversation", 1]]));
    assert.deepEqual(shown(), [conversation]);
    assert.equal(previews.at(-1), null);
    update(null);
    assert.equal(root.hidden, true);
  } finally {
    env.restore();
  }
});

test("The chart stamps keep the original rings, slash, and public lens only on eligible stars", () => {
  function draw(node, domain) {
    const kind = starKind(node, domain);
    const calls = [];
    const sprite = {};
    const ctx = {
      drawImage(image) { assert.equal(image, sprite); calls.push("star"); },
      save() {}, restore() {}, beginPath() {}, moveTo() {}, stroke() {}, fill() {},
      lineTo(x, y) { calls.push(x > 0 && y > 0 ? "slash" : "incorrect angle"); },
      setLineDash(dash) { calls.push(dash); },
      arc(x, y) { calls.push(x === 0 && y === 0 ? "ring" : "satellite"); },
    };
    paintStarStamp(ctx, sprite, kind, "dark", 4, starMarker(node, kind));
    return calls;
  }
  assert.deepEqual(draw({ kind: "session" }), ["star", [2.8, 2.8], "ring"]);
  assert.deepEqual(draw({ kind: "episode" }), ["star", "ring"]);
  assert.deepEqual(draw({ kind: "knowledge_doc", meta: { modality: "image" } }), ["star", "ring"]);
  assert.deepEqual(draw({ kind: "notebook", pinned: true }), ["star", "slash"]);
  for (const kind of ["notebook", "entity", "note", "public_experience", "event", "conversation", "fact"]) {
    assert.deepEqual(draw({ kind }), ["star"]);
  }
  const lens = { kind: "self_fact", meta: { has_public_lens: true } };
  assert.deepEqual(draw(lens, "self"), ["star", "ring", "satellite"]);
  assert.deepEqual(draw(lens, "world"), ["star"]);
});

test("3D captions reuse accessible targets, refresh counts and release focus when hidden", async () => {
  const env = installMiniDom();
  try {
    const { skyLabels } = mountUnifiedHudDom(env.doc);
    const view = new Constellation3DView(null, null, {}, { labelRoot: skyLabels });
    const ctx = {
      measureText: text => ({ width: text.length * 9 }),
      createLinearGradient: () => ({ addColorStop() {} }),
      save() {}, restore() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, arc() {}, fill() {},
    };
    view.width = 1440;
    view.height = 900;
    view._nebulae3D = [{ key: "t0", name: "星轨", memberCount: 14, x: 28, y: 0, z: 0, hue: 210, radius: 18 }];
    const draw = (zoom, left = 240) => view._drawCaptions(ctx, view.camera.getViewProjMatrix(1.6),
      { top: 80, bottom: 820, left, right: 1420 }, zoom, false);
    draw(1);
    const [btn] = skyLabels.children;
    assert.equal(skyLabels.hidden, false);
    assert.equal(btn.getAttribute("aria-label"), "放大 星轨 · 14 个节点");
    await btn.dispatch("focus");
    assert.equal(view._previewNebula.key, "t0");
    view._nebulae3D[0] = { ...view._nebulae3D[0], memberCount: 32, x: 40 };
    draw(1, 80);
    assert.equal(skyLabels.children[0], btn);
    assert.equal(btn.getAttribute("aria-label"), "放大 星轨 · 32 个节点");
    view.graph.externalLabels = false;
    view._nebulae3D[0].keywords = "相机 · 旋转";
    ctx.stroke = () => assert.fail("inline labels have no leaders");
    draw(1, 80);
    assert.equal(skyLabels.children[0], btn);
    assert.equal(btn.dataset.side, "inline");
    assert.equal(btn.children[1].textContent, "相机 · 旋转");
    await btn.dispatch("click");
    assert.equal(view._previewNebula, null);
    assert.deepEqual(view.camera._goalTarget, [40, 0, 0]);
    draw(view.camera.getEquivalentZoom());
    assert.equal(skyLabels.hidden, true);
    view._clearCaptions();
    assert.equal(skyLabels.children.length, 0);
  } finally {
    env.restore();
  }
});

test("syncViewportInsets keeps desktop top sky open (~16px) and tracks #hud-dock expanded vs collapsed width", async () => {
  const env = installMiniDom({ innerWidth: 1440, innerHeight: 900 });
  try {
    const dom = mountUnifiedHudDom(env.doc);
    const graph = makeFakeGraph([]);
    const ctrl = createGraphHudController({ api: {}, graph });

    // Desktop expanded: left = 12 + 288 + 12 = 312, top = 16 (free sky!), toggle a11y matches expanded state
    const expanded = ctrl.syncViewportInsets();
    assert.equal(expanded.top, 16, "Desktop top inset should be ~16px free sky, not topbar bottom");
    assert.equal(expanded.left, 312, "Desktop left inset should track expanded #hud-dock right + 12");
    assert.equal(dom.hudDockToggle.getAttribute("aria-label"), "收起左侧控制栏");
    assert.equal(dom.hudDockToggle.title, "收起左侧控制栏");
    assert.equal(dom.hudDockToggle.getAttribute("aria-expanded"), "true");
    assert.equal(env.doc.documentElement.style.getPropertyValue("--hud-dock-right"), "300px");
    assert.equal(env.doc.documentElement.style.getPropertyValue("--hud-top-h"), "16px");

    // Collapse sidebar via #hud-dock-toggle -> shrinks left to 12 + 52 + 12 = 76
    await dom.hudDockToggle.dispatch("click");
    assert.equal(dom.hudDock.classList.contains("collapsed"), true);
    assert.equal(dom.hudDockToggle.getAttribute("aria-expanded"), "false");
    assert.equal(dom.hudDockToggle.getAttribute("aria-label"), "展开左侧控制栏");
    assert.equal(dom.hudDockToggle.title, "展开左侧控制栏");
    assert.equal(ctrl.isDockCollapsed(), true);

    const collapsed = graph.viewportInsets;
    assert.equal(collapsed.top, 16, "Collapsed desktop top inset remains ~16px free sky");
    assert.equal(collapsed.left, 76, "Collapsed #hud-dock should shrink left inset to ~76px");
    assert.equal(env.doc.documentElement.style.getPropertyValue("--hud-dock-right"), "64px");

    // Showing X-Ray banner pushes top inset down cleanly and clamps maxWidth between dock & inspector
    dom.xrayBanner.hidden = false;
    dom.inspector.hidden = false;
    const withBannerAndInspector = ctrl.syncViewportInsets();
    assert.equal(withBannerAndInspector.top, 58, "Visible X-Ray banner should push top inset cleanly");
    const expectedMaxW = Math.max(
      220,
      Math.floor(1440 - withBannerAndInspector.left - withBannerAndInspector.right - 24)
    );
    assert.equal(dom.xrayBanner.style.maxWidth, `${expectedMaxW}px`);

    // Mobile breakpoint switches to drawer behavior with --hud-dock-right = 0px and clears banner maxWidth
    dom.xrayBanner.hidden = true;
    dom.inspector.hidden = true;
    env.win.innerWidth = 390;
    dom.hudDock._rectFn = () => ({ left: 10, top: 10, right: 380, bottom: 58, width: 370, height: 48 });
    const mobile = ctrl.syncViewportInsets();
    assert.equal(mobile.left, 16);
    assert.equal(mobile.top, 58);
    assert.equal(env.doc.documentElement.style.getPropertyValue("--hud-dock-right"), "0px");
    assert.equal(dom.xrayBanner.style.maxWidth, "");

    // Mobile drawer auto-closes when opening dialogue browser or spotlight search tray
    const apiMock = {
      async post(url) {
        if (url === "/api/debug/search") {
          return { results: [], query_analysis: { vector_mode: "semantic", timing_ms: { total: 4 } } };
        }
        return {};
      },
    };
    const mobileCtrl = createGraphHudController({ api: apiMock, graph });
    mobileCtrl.setMobileDockOpen(true);
    assert.equal(dom.hudDock.classList.contains("mobile-open"), true);
    await dom.dialogueToggle.dispatch("click");
    assert.equal(dom.hudDock.classList.contains("mobile-open"), false);

    mobileCtrl.setMobileDockOpen(true);
    assert.equal(dom.hudDock.classList.contains("mobile-open"), true);
    await mobileCtrl.runSpotlightSearch("测试检索");
    assert.equal(dom.spotlightTray.hidden, false);
    assert.equal(dom.hudDock.classList.contains("mobile-open"), false);
    assert.equal(dom.hudDockToggle.getAttribute("aria-label"), "展开控制侧栏");

    // Resizing back from mobile to desktop restores expanded desktop a11y label ("收起左侧控制栏")
    env.win.innerWidth = 1440;
    dom.hudDock._rectFn = () => ({ left: 12, top: 12, right: 300, bottom: 888, width: 288, height: 876 });
    mobileCtrl.setDockCollapsed(false, { persist: false });
    assert.equal(dom.hudDockToggle.getAttribute("aria-label"), "收起左侧控制栏");
    assert.equal(dom.hudDockToggle.title, "收起左侧控制栏");
    assert.equal(dom.hudDockToggle.getAttribute("aria-expanded"), "true");
  } finally {
    env.restore();
  }
});

/* ---------- 4. 2D <-> 3D Switching, Z-Mode Selector, Delegation & WebGL2 Fallback ---------- */

test("2D <-> 3D switcher, Z-mode selector, camera delegation, and URL deep params work cleanly", async () => {
  const env = installMiniDom({ innerWidth: 1440, innerHeight: 900, search: "?dim=3d&z=timeline" });
  try {
    const node = {
      id: "fact:f1",
      raw_id: "f1",
      kind: "fact",
      zone: 2,
      label: "测试记忆节点",
      text: "用于测试 3D 飞越与检查器",
      created_at: 1735680000,
      valid_from: 1735680000,
    };
    const dom = mountUnifiedHudDom(env.doc);
    const graph = makeFakeGraph([node]);
    const view3d = makeMockView3D({ allowActivate: true });

    const ctrl = createGraphHudController({ api: {}, graph, view3d });

    // Restored directly into 3D + timeline from URL params
    assert.equal(ctrl.getViewMode(), "3d");
    assert.equal(ctrl.getZMode(), "timeline");
    assert.equal(view3d.isActive(), true);
    assert.equal(graph.externalRendererActive, true);
    assert.equal(dom.canvas2d.hidden, true);
    assert.equal(dom.canvas3d.hidden, false);
    assert.equal(dom.zModeTools.hidden, false);
    assert.equal(dom.hudDock.contains(dom.zModeTools), false);
    const inset3D = ctrl.syncViewportInsets();
    assert.equal(inset3D.top, 72);
    assert.equal(dom.zModeTools.style.left, "868px");
    dom.xrayBanner.hidden = false;
    assert.equal(ctrl.syncViewportInsets().top, 114);
    assert.equal(dom.zModeTools.style.top, "64px");
    dom.xrayBanner.hidden = true;
    ctrl.syncViewportInsets();
    assert.equal(dom.labelTools.hidden, true);
    assert.equal(dom.railTip.textContent, "左键旋转 · 右键平移 · 滚轮缩放 · 双击飞越");
    assert.equal(dom.viewMode3d.getAttribute("aria-pressed"), "true");
    assert.equal(dom.viewMode2d.getAttribute("aria-pressed"), "false");
    assert.equal(dom.zModeBtns.timeline.getAttribute("aria-pressed"), "true");

    // Switch Z-modes via buttons
    await dom.zModeBtns.layers.dispatch("click");
    assert.equal(ctrl.getZMode(), "layers");
    assert.equal(dom.zModeBtns.layers.getAttribute("aria-pressed"), "true");
    assert.equal(dom.zModeBtns.timeline.getAttribute("aria-pressed"), "false");
    assert.ok(view3d.calls.some(([m, arg]) => m === "setZMode" && arg === "layers"));

    await dom.zModeBtns.semantic.dispatch("click");
    assert.equal(ctrl.getZMode(), "semantic");
    assert.equal(dom.zModeBtns.semantic.getAttribute("aria-pressed"), "true");

    assert.equal(dom.labelTools.hidden, false);
    const beforeLabels = view3d.calls.length;
    await dom.labelsInline.dispatch("click");
    assert.equal(graph.externalLabels, false);
    assert.equal(dom.labelsInline.getAttribute("aria-pressed"), "true");
    assert.equal(dom.labelsOuter.getAttribute("aria-pressed"), "false");
    assert.ok(view3d.calls.slice(beforeLabels).some(([m]) => m === "wakeAmbient"));
    assert.ok(!view3d.calls.slice(beforeLabels).some(([m]) => m === "fitToView"));
    assert.equal(JSON.parse(env.storage.get("hakimi.inspector.hud.v1")).externalLabels, false);

    // Camera dock & jumpToNode delegate to 3D when active
    await dom.camZoomIn.dispatch("click");
    await dom.camZoomOut.dispatch("click");
    await dom.camFit.dispatch("click");
    ctrl.jumpToNode("fact:f1");
    assert.ok(view3d.calls.some(([m, a]) => m === "zoomBy" && a === 1.24));
    assert.ok(view3d.calls.some(([m, a]) => m === "zoomBy" && a === 0.8));
    assert.ok(view3d.calls.some(([m]) => m === "fitToView"));
    assert.ok(view3d.calls.some(([m, id]) => m === "flyToNode" && id === "fact:f1"));

    // 3-arg hover signature from 3D renders tooltip, and onNodeSelect(null) closes inspector
    assert.equal(dom.inspector.hidden, false);
    graph.callbacks.onHover(node, 520, 320);
    assert.equal(dom.tooltip.hidden, false);
    graph.callbacks.onNodeSelect(null);
    assert.equal(dom.inspector.hidden, true);

    // Switch 3D -> 2D
    await dom.viewMode2d.dispatch("click");
    assert.equal(ctrl.getViewMode(), "2d");
    assert.equal(view3d.isActive(), false);
    assert.equal(graph.externalRendererActive, false);
    assert.equal(dom.canvas3d.hidden, true);
    assert.equal(dom.canvas2d.hidden, false);
    assert.equal(dom.zModeTools.hidden, true);
    assert.equal(dom.labelTools.hidden, false);
    assert.equal(dom.railTip.textContent, "拖动平移 · 滚轮缩放 · 双击固定");

    assert.equal(dom.labelsInline.getAttribute("aria-pressed"), "true");
    await dom.labelsOuter.dispatch("click");
    await dom.viewMode3d.dispatch("click");
    assert.equal(graph.externalLabels, true);
    assert.equal(dom.labelTools.hidden, false);
    assert.equal(dom.labelsOuter.getAttribute("aria-pressed"), "true");
    // Simulate the first rendered 3D frame owning the shared binary layer.
    dom.canvasCore.hidden = false;
    await dom.viewMode3d.dispatch("click");
    assert.equal(dom.canvasCore.hidden, false);
    const loadCtrl = createGraphHudController({
      api: {
        async get(url) {
          if (url === "/api/graph/constellation") {
            return {
              tier: "galaxy",
              nodes: [node],
              edges: [],
              time_range: { min_ts: 1735600000, max_ts: 1735690000, now_ts: 1735690000 },
              health_score: 96,
              health_status: "ok",
              counts: { by_kind: { fact: 1 } },
            };
          }
          return {};
        },
      },
      graph,
      view3d,
    });
    assert.equal(loadCtrl.getViewMode(), "3d");
    await loadCtrl.load({ preservePositions: false });
    assert.equal(dom.labelTools.hidden, false, "3D semantic labels stay available after loading");
    assert.equal(dom.topicLabels.hidden, true, "load() / topicHud.busy() must not unhide #topic-labels while in 3D");
    loadCtrl.reset();
    assert.equal(dom.labelTools.hidden, false, "3D semantic labels stay available after a topic reset");
    assert.equal(dom.topicLabels.hidden, true, "topicHud.reset() must not unhide #topic-labels while in 3D");

    // Persistence verified in localStorage
    await dom.viewMode2d.dispatch("click");
    const saved = JSON.parse(env.storage.get("hakimi.inspector.hud.v1"));
    assert.equal(saved.viewMode, "2d");
    assert.equal(saved.zMode, "semantic");
  } finally {
    env.restore();
  }
});

test("graceful fallback stays in 2D and shows warn toast when WebGL2 activate() returns false", async () => {
  const env = installMiniDom({ innerWidth: 1440, innerHeight: 900 });
  try {
    const dom = mountUnifiedHudDom(env.doc);
    const graph = makeFakeGraph([]);
    const view3d = makeMockView3D({ allowActivate: false });

    const ctrl = createGraphHudController({ api: {}, graph, view3d });
    assert.equal(ctrl.getViewMode(), "2d");

    await dom.viewMode3d.dispatch("click");
    assert.equal(ctrl.getViewMode(), "2d");
    assert.equal(graph.externalRendererActive, false);
    assert.equal(dom.canvas3d.hidden, true);
    assert.equal(dom.canvas2d.hidden, false);
    assert.equal(dom.zModeTools.hidden, true);
    assert.equal(dom.viewMode2d.getAttribute("aria-pressed"), "true");
    assert.equal(dom.viewMode3d.getAttribute("aria-pressed"), "false");
    assert.match(
      dom.toastContainer.textContent,
      /当前浏览器未启用 WebGL2，已保持 2D 星图视图/,
      "Expected WebGL2 fallback warning toast"
    );
  } finally {
    env.restore();
  }
});

/* ---------- 5. ConstellationGraph Minimal 3D Hooks ---------- */

test("ConstellationGraph exposes topicMap, externalRendererActive, and onSceneSync hooks cleanly", () => {
  const events = [];
  const overlayClearCalls = [];
  const hoverCalls = [];
  const overlayCanvas = { width: 800, height: 600, style: { clipPath: "inset(10px 20px 30px 40px)" } };
  const overlayCtx = {
    save() {},
    setTransform() {},
    clearRect(x, y, w, h) { overlayClearCalls.push([x, y, w, h]); },
    restore() {},
  };
  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    canvas: { style: {}, width: 800, height: 600, getBoundingClientRect: () => ({ width: 800, height: 600 }) },
    overlayCanvas,
    overlayCtx,
    _overlayDamage: { dirty: true },
    _coreLayer: { hidden: false, hide() { this.hidden = true; } },
    callbacks: {
      onSceneSync: (evt) => events.push(evt),
      onHover: (...args) => hoverCalls.push(args),
    },
    running: true,
    suspended: false,
    _docHidden: false,
    externalRendererActive: false,
    rafId: null,
    _ambientTimer: null,
    _coreRaf: null,
    _hoverMoveRaf: null,
    width: 800,
    height: 600,
    dpr: 1,
    cam: { x: 400, y: 300, scale: 1 },
    camAnim: null,
    autoFit: true,
    returnView: null,
    viewportInsets: { top: 16, right: 16, bottom: 16, left: 312 },
    chartRadius: 0,
    fitScale: 1,
    atlas: { key: "orbit", enabled: false, update() {}, reveal() {}, measure() { return false; } },
    topicMap: null,
    galaxyState: null,
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    coreAffinityAdjacency: new Map(),
    coreIds: new Set(),
    visibleKinds: new Set(["fact", "entity"]),
    domainView: "all",
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    physicsPaused: false,
    alpha: 0,
    hoveredId: null,
    hoveredEdge: null,
    selectedId: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    reducedMotion: true,
    pointer: { down: false },
    _requestRender() {},
    _seedLayout() {},
    _settlePhysicsSync() {},
    _refreshNebulaShownCounts() {},
    _clearNebulaSpriteCache() {},
  });
  g._onCanvasPointerLeave = () => {
    if (g.externalRendererActive) return;
    g._setHovered(null, null, 0, 0);
  };

  // 1. setData exposes topicMap including backend topic_z & node_z
  const topicMapPayload = {
    version: 1,
    group_count: 2,
    by_node: { "fact:1": [0] },
    topic_coords: [[0.1, 0.2], [-0.2, 0.4]],
    topic_z: [0.45, -0.45],
    node_z: { "fact:1": 0.42 },
  };
  g.setData(
    {
      tier: "galaxy",
      nodes: [{ id: "fact:1", kind: "fact", zone: 2, label: "A", created_at: 100 }],
      edges: [],
      time_range: { min_ts: 100, max_ts: 200, now_ts: 200 },
      topic_map: topicMapPayload,
    },
    { preservePositions: false }
  );
  assert.deepEqual(g.topicMap, topicMapPayload);
  assert.equal(events.at(-1)?.reason, "data");

  // 2. setExternalRendererActive suspends 2D loop, hides core layer, and clears overlay clipPath/damage
  assert.equal(g._isLoopActive(), true);
  g.setExternalRendererActive(true);
  assert.equal(g.externalRendererActive, true);
  assert.equal(g._isLoopActive(), false);
  assert.equal(g._coreLayer.hidden, true);
  assert.equal(overlayCanvas.style.clipPath, "");
  assert.equal(g._overlayDamage, null);
  assert.deepEqual(overlayClearCalls.at(-1), [0, 0, 800, 600]);
  const hoverCountAfterActivate = hoverCalls.length;
  g._onCanvasPointerLeave();
  assert.equal(hoverCalls.length, hoverCountAfterActivate);

  // Verify real constructor-bound _onCanvasPointerLeave guard exists in constellation.js source
  const constSrc = fs.readFileSync(CONSTELLATION_JS_PATH, "utf8");
  assert.match(
    constSrc,
    /_onCanvasPointerLeave\s*=\s*\(\)\s*=>\s*\{\s*if\s*\(this\.externalRendererActive\)\s*return;/,
    "Expected _onCanvasPointerLeave to short-circuit while externalRendererActive is true"
  );

  // 3. State mutations still notify onSceneSync while external renderer owns screen
  g.setXrayMode(true);
  assert.equal(events.at(-1)?.reason, "xray_mode");
  g.setAsOfTimestamp(150);
  assert.equal(events.at(-1)?.reason, "as_of");
  g.selectNode("fact:1", { fly: true });
  assert.equal(events.at(-1)?.reason, "select");
  assert.equal(events.at(-1)?.nodeId, "fact:1");
  g.clearSelection();
  assert.equal(events.at(-1)?.reason, "clear_selection");

  // 4. Releasing external renderer restores 2D loop
  g.setExternalRendererActive(false);
  assert.equal(g._isLoopActive(), true);
});
