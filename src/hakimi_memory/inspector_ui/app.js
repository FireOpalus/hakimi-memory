/**
 * Hakimi Memory Constellation — Graph-First Standalone SPA Entrypoint
 * Zero external CDNs · Zero build step · Strict HttpOnly cookie auth · XSS-safe DOM rendering.
 * Primary stage: Full-viewport 60FPS interactive force-directed memory starfield with floating
 * frosted-glass HUD, Spotlight Search path ignition, Checkup X-Ray, and Bi-Temporal Time-Travel.
 */

import { AmbientStarfield, ConstellationGraph } from "./constellation.js";
import { Constellation3DView } from "./constellation_3d.js";
import { createGraphHudController } from "./graph_hud.js";
import { createRouter, serializeRoute } from "./router.js";
import {
  ApiClient,
  createFocusTrap,
  formatUptime,
  initTheme,
  showToast,
  toggleTheme,
} from "./utils.js";
import {
  createCheckupController,
  createOverviewController,
} from "./views_overview_checkup.js";
import {
  createBenchmarkController,
  createDebuggerController,
} from "./views_debugger_benchmark.js";
import {
  createEvidenceDrawer,
  createExplorerController,
} from "./views_explorer.js";
import { createKnowledgeController } from "./views_knowledge.js";

const OVERLAY_META = {
  overview: { title: "记忆总览", subtitle: "近期变化与分区存储" },
  debugger: { title: "检索实验室", subtitle: "比较召回通道和证据" },
  checkup: { title: "记忆体检", subtitle: "诊断与修复建议" },
  explorer: { title: "记忆列表", subtitle: "浏览原话、事实和笔记" },
  knowledge: {
    title: "Zone K 独立知识舱",
    subtitle: "严格精品自动蒸馏卡 · 多模态 PDF / LaTeX / 图表导入 · 768d 混合检索",
  },
  benchmark: { title: "召回评测", subtitle: "离线对照与用例分析" },
};

const bootScreen = document.getElementById("boot-screen");
const loginGate = document.getElementById("login-gate");
const loginAmbientCanvas = document.getElementById("login-ambient-canvas");
const loginForm = document.getElementById("login-form");
const loginTokenInput = document.getElementById("login-token-input");
const loginSubmitBtn = document.getElementById("login-submit-btn");
const loginAlert = document.getElementById("login-alert");
const toggleTokenBtn = document.getElementById("toggle-token-visibility");
const loginThemeToggle = document.getElementById("login-theme-toggle");

const appShell = document.getElementById("app-shell");
const constellationCanvas = document.getElementById("constellation-canvas");
const constellation3dCanvas = document.getElementById("constellation-3d-canvas");
const constellationOverlayCanvas = document.getElementById("constellation-overlay-canvas");

const badgeVersion = document.getElementById("badge-version");
const badgePort = document.getElementById("badge-port");
const hudUptime = document.getElementById("hud-uptime");
const healthDot = document.getElementById("health-dot");
const slimHealthDot = document.getElementById("hud-slim-health-dot");
const xrayScoreText = document.getElementById("xray-score-text");
const themeToggleBtn = document.getElementById("theme-toggle-btn");
const themeToggleLabel = document.getElementById("theme-toggle-label");
const logoutBtn = document.getElementById("logout-btn");
const hudMoreBtn = document.getElementById("hud-more-btn");
const hudMoreMenu = document.getElementById("hud-more-menu");
const hudMoreTheme = document.getElementById("hud-more-theme");
const hudMoreLogout = document.getElementById("hud-more-logout");
const camLayersBtn = document.getElementById("cam-layers");
const hudDock = document.getElementById("hud-dock");
const hudLeftRail = document.getElementById("hud-left-rail");

const studioOverlay = document.getElementById("studio-overlay");
const overlaySheet = studioOverlay ? studioOverlay.querySelector(".studio-overlay-sheet") : null;
const overlayTitle = document.getElementById("overlay-title");
const overlaySubtitle = document.getElementById("overlay-subtitle");
const overlayCloseBtn = document.getElementById("studio-overlay-close");
const overlayTriggers = Array.from(document.querySelectorAll(".overlay-trigger"));
const overlayTabBtns = Array.from(document.querySelectorAll(".overlay-tab-btn"));
const viewPanels = Array.from(document.querySelectorAll("#studio-overlay .view-panel"));

const overlayFocusTrap = overlaySheet
  ? createFocusTrap(overlaySheet, {
      initialFocus: () => overlaySheet.querySelector(".overlay-tab-btn.active"),
      returnFocus: true,
    })
  : null;

let activeOverlay = null;
let activeExplorerSubtab = "events";
let activeExplorerFactId = null;
let activeKnowledgeDocId = null;
let activeEvidenceId = null;
let evidenceOpen = false;
let supersedeOpen = false;
let overlayPushedFromHash = null;
let isAuthenticated = false;
let authSessionSeq = 0;
let routeApplySeq = 0;
let suppressRouteSync = 0;
let initialGraphLoadPromise = null;
const loadedOverlays = new Set();

const ambientStarfield = new AmbientStarfield(loginAmbientCanvas);
const graph = new ConstellationGraph(constellationCanvas);
const view3d =
  constellation3dCanvas && typeof Constellation3DView === "function"
    ? new Constellation3DView(constellation3dCanvas, constellationOverlayCanvas, graph, {
        theme: document.documentElement.getAttribute("data-theme") || "dark",
        labelRoot: document.getElementById("sky-labels"),
      })
    : null;

function setGraphSuspended(flag) {
  const next = Boolean(flag);
  if (typeof graph.setSuspended === "function") {
    graph.setSuspended(next);
  }
  if (view3d && typeof view3d.setSuspended === "function") {
    view3d.setSuspended(next);
  }
}

function syncGraphSuspended() {
  if (!isAuthenticated) return;
  const evDrawer = document.getElementById("evidence-drawer");
  const supModal = document.getElementById("supersede-modal");
  const isEvOpen = evidenceOpen || Boolean(evDrawer && !evDrawer.hidden);
  const isSupOpen = supersedeOpen || Boolean(supModal && !supModal.hidden);
  setGraphSuspended(Boolean(activeOverlay || isEvOpen || isSupOpen));
}

function withRouteSyncSuppressed(fn) {
  suppressRouteSync += 1;
  try {
    return fn();
  } finally {
    suppressRouteSync -= 1;
  }
}

const api = new ApiClient({
  onUnauthorized: (_code, msg) => {
    showLoginGate(msg || "会话已过期或未授权，请重新验证访问令牌。");
  },
});

const evidenceDrawer = createEvidenceDrawer({
  api,
  onJumpToFact: (factId) => {
    evidenceDrawer.close();
    closeOverlay({ updateHistory: false });
    graphHud.focusFactById(factId);
    if (!activeOverlay) syncRoute("replace");
  },
  onOpenChange: (eventId) => {
    activeEvidenceId = eventId || null;
    evidenceOpen = Boolean(eventId);
    syncGraphSuspended();
    syncRoute("replace");
  },
});

const overviewCtrl = createOverviewController({
  api, graph,
  onJumpToFact: (id) => {
    closeOverlay({ updateHistory: false });
    graphHud.focusFactById(id);
    if (!activeOverlay) syncRoute("replace");
  },
  onMetadataUpdate: (data) => {
    if (data.version && badgeVersion) badgeVersion.textContent = `v${data.version}`;
    const port = data.ports?.inspector_port;
    if (port && badgePort) {
      const modeLabel = data.ports?.standalone === false ? "Dual-Port" : "Standalone";
      badgePort.textContent = `${modeLabel} :${port}`;
    }
    if (hudUptime && data.uptime_seconds !== undefined) {
      hudUptime.textContent = `UP ${formatUptime(data.uptime_seconds)}`;
    }
  },
  onDataMutated: () => {
    graphHud.load({ preservePositions: true, silent: true });
  },
});

const checkupCtrl = createCheckupController({
  api,
  onOpenEvidence: (eventId) => evidenceDrawer.open(eventId),
  onHealthUpdate: (report) => {
    updateHealthIndicator(report.status, report.health_score);
  },
  onModalOpenChange: (isOpen) => {
    supersedeOpen = Boolean(isOpen);
    syncGraphSuspended();
  },
  onDataMutated: () => {
    loadedOverlays.delete("overview");
    loadedOverlays.delete("explorer");
    graphHud.load({ preservePositions: true, silent: true, forceRefresh: true });
  },
});

const explorerCtrl = createExplorerController({
  api,
  onOpenEvidence: (eventId) => evidenceDrawer.open(eventId),
  onSubtabChange: (subtab) => {
    activeExplorerSubtab = subtab || "events";
    if (activeExplorerSubtab !== "facts") {
      activeExplorerFactId = null;
    }
    if (activeOverlay === "explorer") {
      syncRoute("replace");
    }
  },
  onFactSelect: (factId) => {
    activeExplorerFactId = factId || null;
    if (activeOverlay === "explorer") {
      syncRoute("replace");
    }
  },
  onDataMutated: () => {
    loadedOverlays.delete("overview");
    loadedOverlays.delete("checkup");
    graphHud.load({ preservePositions: true, silent: true });
  },
});

const debuggerCtrl = createDebuggerController({
  api,
  onOpenEvidence: (eventId) => evidenceDrawer.open(eventId),
  onJumpToFact: (factId) => {
    closeOverlay({ updateHistory: false });
    graphHud.focusFactById(factId);
    if (!activeOverlay) syncRoute("replace");
  },
});

const benchmarkCtrl = createBenchmarkController({ api });

const knowledgeCtrl = createKnowledgeController({
  container: document.getElementById("knowledge-content"),
  api,
  onOpenEvidence: (eventId) => evidenceDrawer.open(eventId),
  onLocateInGalaxy: async (nodeId) => {
    closeOverlay({ updateHistory: false });
    await graphHud.focusNodeById(nodeId);
    if (!activeOverlay) syncRoute("replace");
  },
  onDocSelect: (docId) => {
    activeKnowledgeDocId = docId || null;
    if (activeOverlay === "knowledge") {
      syncRoute("replace");
    }
  },
  onDataMutated: () => {
    loadedOverlays.delete("overview");
    loadedOverlays.delete("checkup");
    graphHud.load({ preservePositions: true, silent: true });
  },
});

const graphHud = createGraphHudController({
  api,
  graph,
  view3d,
  onOpenEvidence: (eventId) => evidenceDrawer.open(eventId),
  onGraphReady: () => overviewCtrl.updateActivity(),
  onOpenSupersede: (dupId, canonId) => checkupCtrl.openSupersedeDryRun(dupId, canonId),
  onDismissDuplicate: async (dupId, canonId) => {
    await api.post("/api/checkup/dismiss-duplicate", {
      fact_id_a: dupId,
      fact_id_b: canonId,
      reason: "user_keep_both",
    });
    loadedOverlays.delete("overview");
    loadedOverlays.delete("checkup");
    showToast("已确认两条事实均有效（非重复），保持双活跃并清除此告警", "ok", 5000);
    graphHud.clearDismissedDuplicateLocally?.(dupId, canonId);
    await graphHud.load({ preservePositions: true, silent: true, forceRefresh: true });
  },
  onOpenOverlay: (name, subtab = null) => openOverlay(name, { subtab }),
  onOpenKnowledgeDoc: (docId) => openOverlay("knowledge", { docId }),
  onHealthUpdate: (report) => updateHealthIndicator(report.status, report.health_score),
  onNodeSelectionChange: () => {
    if (!activeOverlay) {
      syncRoute("replace");
    }
  },
  onFactNotInGraph: (factId) => {
    openOverlay("explorer", { subtab: "facts", factId });
  },
  onSendQueryToDebugger: (query) => {
    openOverlay("debugger");
    const dbgInput = document.getElementById("debug-query-input");
    if (dbgInput && query) {
      dbgInput.value = query;
      debuggerCtrl.runSearch();
    }
  },
});

const router = createRouter({
  onRoute: (route, meta) => {
    applyRoute(route, meta);
  },
});

/* ---------- Router Synchronization Helpers ---------- */

function getActiveExplorerSubtab() {
  if (typeof explorerCtrl.getActiveSubtab === "function") {
    return explorerCtrl.getActiveSubtab() || activeExplorerSubtab || "events";
  }
  return activeExplorerSubtab || "events";
}

function buildCurrentRoute() {
  const ev = activeEvidenceId || null;
  if (activeOverlay) {
    if (activeOverlay === "explorer") {
      const subtab = getActiveExplorerSubtab();
      const route = { view: "explorer", subtab };
      if (subtab === "facts" && activeExplorerFactId) {
        route.factId = activeExplorerFactId;
      }
      if (ev) route.ev = ev;
      return route;
    }
    if (activeOverlay === "knowledge") {
      const route = { view: "knowledge" };
      if (activeKnowledgeDocId) route.docId = activeKnowledgeDocId;
      if (ev) route.ev = ev;
      return route;
    }
    const route = { view: activeOverlay };
    if (ev) route.ev = ev;
    return route;
  }
  const selectedNodeId =
    typeof graphHud.getSelectedNodeId === "function" ? graphHud.getSelectedNodeId() : null;
  const route = { view: "graph" };
  if (selectedNodeId) route.nodeId = selectedNodeId;
  if (ev) route.ev = ev;
  return route;
}

function syncRoute(mode = "replace") {
  if (!isAuthenticated || suppressRouteSync > 0) return;
  const route = buildCurrentRoute();
  if (mode === "push") {
    router.push(route);
  } else {
    router.replace(route);
  }
}

async function applyRoute(route, _meta = {}) {
  if (!isAuthenticated || !route) return;
  const mySeq = ++routeApplySeq;
  const mySession = authSessionSeq;
  overlayPushedFromHash = null;
  graphHud.cancelPendingEvent();

  withRouteSyncSuppressed(() => {
    const desiredEv = route.ev || null;
    if (!desiredEv && evidenceDrawer.isOpen()) {
      activeEvidenceId = null;
      evidenceDrawer.close();
    } else if (!desiredEv) {
      activeEvidenceId = null;
    }

    if (route.view === "graph") {
      closeOverlay({ updateHistory: false });
    } else {
      openOverlay(route.view, {
        subtab: route.subtab || null,
        factId: route.factId || null,
        docId: route.docId || null,
        updateHistory: false,
      });
    }

    if (desiredEv) {
      if (!evidenceDrawer.isOpen() || activeEvidenceId !== desiredEv) {
        activeEvidenceId = desiredEv;
        evidenceDrawer.open(desiredEv);
      }
    }
  });

  if (route.view === "graph") {
    if (route.nodeId) {
      if (!graph.nodeById.has(route.nodeId) && initialGraphLoadPromise) {
        await initialGraphLoadPromise;
        if (!isAuthenticated || mySession !== authSessionSeq || mySeq !== routeApplySeq) {
          return;
        }
      }
      if (graph.nodeById.has(route.nodeId) || route.nodeId.startsWith("event:")) {
        withRouteSyncSuppressed(() => {
          graphHud.jumpToNode(route.nodeId);
        });
      } else if (route.nodeId.startsWith("knowledge:")) {
        const focused = await graphHud.focusNodeById(route.nodeId);
        if (!isAuthenticated || mySession !== authSessionSeq || mySeq !== routeApplySeq) {
          return;
        }
        if (
          !focused &&
          ((typeof graphHud.getSelectedNodeId === "function" && graphHud.getSelectedNodeId()) ||
            graph.selectedId)
        ) {
          withRouteSyncSuppressed(() => {
            graph.clearSelection();
            graphHud.closeNodeInspector();
          });
        }
      } else {
        withRouteSyncSuppressed(() => {
          if (
            (typeof graphHud.getSelectedNodeId === "function" && graphHud.getSelectedNodeId()) ||
            graph.selectedId
          ) {
            graph.clearSelection();
            graphHud.closeNodeInspector();
          }
        });
      }
    } else {
      withRouteSyncSuppressed(() => {
        if (
          (typeof graphHud.getSelectedNodeId === "function" && graphHud.getSelectedNodeId()) ||
          graph.selectedId
        ) {
          graph.clearSelection();
          graphHud.closeNodeInspector();
        }
      });
    }
  }
}

/* ---------- Chrome & Overlay Helpers ---------- */

function isMoreMenuOpen() {
  return Boolean(hudMoreMenu && !hudMoreMenu.hidden);
}

function setMoreMenuOpen(open) {
  if (!hudMoreMenu || !hudMoreBtn) return;
  const next = Boolean(open);
  hudMoreMenu.hidden = !next;
  hudMoreBtn.setAttribute("aria-expanded", String(next));
  hudMoreBtn.classList.toggle("active", next);
  if (next) graphHud.hideTooltip();
}

function closeMoreMenu() {
  setMoreMenuOpen(false);
}

function isMobileLeftRailOpen() {
  const target = hudDock || hudLeftRail;
  return Boolean(target && target.classList.contains("mobile-open"));
}

function setMobileLeftRailOpen(open) {
  const target = hudDock || hudLeftRail;
  if (!target) return;
  const next = Boolean(open);
  if (hudDock && typeof graphHud.setMobileDockOpen === "function") {
    graphHud.setMobileDockOpen(next);
  } else {
    target.classList.toggle("mobile-open", next);
    if (camLayersBtn) {
      camLayersBtn.setAttribute("aria-expanded", String(next));
      camLayersBtn.classList.toggle("active", next);
    }
  }
  if (next) {
    graphHud.hideTooltip();
    if (window.innerWidth <= 760) {
      graph.clearSelection();
      graphHud.closeNodeInspector();
    }
  }
}

function closeMobileLeftRail() {
  setMobileLeftRailOpen(false);
}

function updateHealthIndicator(status, score = null) {
  const s = String(status || "").toLowerCase();
  const statusCls =
    s === "ok" || s === "healthy"
      ? "ok"
      : s === "warn" || s === "degraded"
        ? "warn"
        : s === "critical" || s === "error"
          ? "error"
          : "";
  for (const dot of [healthDot, slimHealthDot]) {
    if (!dot) continue;
    dot.className = statusCls ? `status-dot ${statusCls}` : "status-dot";
  }
  if (xrayScoreText && score !== null && score !== undefined) {
    xrayScoreText.textContent = `${score}分`;
  }
}

function showLoginError(message) {
  if (!loginAlert) return;
  if (!message) {
    loginAlert.hidden = true;
    loginAlert.textContent = "";
    return;
  }
  loginAlert.textContent = String(message);
  loginAlert.hidden = false;
}

function showLoginGate(errorMessage = "") {
  isAuthenticated = false;
  authSessionSeq += 1;
  initialGraphLoadPromise = null;
  router.stop();
  if (bootScreen) bootScreen.hidden = true;
  if (appShell) appShell.hidden = true;
  if (loginGate) loginGate.hidden = false;
  closeMoreMenu();
  closeMobileLeftRail();
  view3d?.setSuspended?.(true);
  view3d?.deactivate?.();
  graph.setExternalRendererActive?.(false);
  withRouteSyncSuppressed(() => {
    overviewCtrl.reset();
    checkupCtrl.reset();
    explorerCtrl.reset();
    debuggerCtrl.reset();
    benchmarkCtrl.reset();
    knowledgeCtrl.reset();
    evidenceDrawer.close();
    closeOverlay({ updateHistory: false });
    graphHud.reset();
    updateHealthIndicator("pending");
    if (xrayScoreText) xrayScoreText.textContent = "--分";
  });
  activeEvidenceId = null;
  activeExplorerSubtab = "events";
  activeExplorerFactId = null;
  activeKnowledgeDocId = null;
  evidenceOpen = false;
  supersedeOpen = false;
  overlayPushedFromHash = null;
  graph.stop();
  loadedOverlays.clear();
  ambientStarfield.start();
  showLoginError(errorMessage);
  if (loginTokenInput) {
    loginTokenInput.value = "";
    loginTokenInput.focus();
  }
}

function enterAppShell() {
  isAuthenticated = true;
  authSessionSeq += 1;
  ambientStarfield.stop();
  if (bootScreen) bootScreen.hidden = true;
  if (loginGate) loginGate.hidden = true;
  if (appShell) appShell.hidden = false;
  closeMoreMenu();
  closeMobileLeftRail();
  showLoginError("");
  if (typeof graphHud.restorePreferences === "function") {
    graphHud.restorePreferences();
  }
  graph.resize();
  graphHud.resize?.();
  graphHud.syncLayout();
  window.requestAnimationFrame(() => {
    graphHud.syncLayout();
    graphHud.resize?.();
  });
  graph.start();
  syncGraphSuspended();
  // Load full constellation immediately + refresh overview metadata silently
  initialGraphLoadPromise = graphHud.load({ preservePositions: false });
  overviewCtrl.load(false).catch(() => {});
  loadedOverlays.add("overview");
  // Start router and apply deep-link route only after entering the authenticated shell
  router.start();
}

function openOverlay(
  name,
  { forceLoad = false, subtab = null, factId = null, docId = null, updateHistory = true } = {}
) {
  if (!OVERLAY_META[name] || !studioOverlay) return;
  const wasOverlayOpen = Boolean(activeOverlay);
  closeMoreMenu();
  closeMobileLeftRail();
  graphHud.hideTooltip();
  if (activeOverlay !== name) {
    studioOverlay.querySelector(".filter-sheet[open]")?.close();
    studioOverlay.querySelector(".overlay-body").scrollTop = 0;
  }
  activeOverlay = name;
  studioOverlay.hidden = false;
  syncGraphSuspended();

  const meta = OVERLAY_META[name];
  if (overlayTitle) overlayTitle.textContent = meta.title;
  if (overlaySubtitle) overlaySubtitle.textContent = meta.subtitle;

  for (const btn of overlayTriggers) {
    btn.classList.toggle("active", btn.dataset.overlay === name);
  }
  for (const btn of overlayTabBtns) {
    const isActive = btn.dataset.overlayTab === name;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-selected", String(isActive));
  }
  for (const panel of viewPanels) {
    panel.classList.toggle("active", panel.id === `view-${name}`);
  }

  if (name === "overview") overviewCtrl.updateActivity();
  overlayFocusTrap?.activate();

  withRouteSyncSuppressed(() => {
    const shouldLoad = forceLoad || !loadedOverlays.has(name);
    if (name === "overview" && shouldLoad) {
      loadedOverlays.add("overview");
      overviewCtrl.load(false);
    } else if (name === "checkup" && shouldLoad) {
      loadedOverlays.add("checkup");
      checkupCtrl.load(false);
    } else if (name === "explorer") {
      const targetSubtab = subtab || getActiveExplorerSubtab();
      const alreadyLoaded = loadedOverlays.has("explorer");
      loadedOverlays.add("explorer");
      if (factId) {
        const sameFact =
          alreadyLoaded &&
          getActiveExplorerSubtab() === "facts" &&
          activeExplorerFactId === factId;
        activeExplorerSubtab = "facts";
        activeExplorerFactId = factId;
        if (!sameFact || forceLoad) {
          explorerCtrl.jumpToFact(factId);
        }
      } else if (
        subtab &&
        (!alreadyLoaded || getActiveExplorerSubtab() !== subtab || activeExplorerFactId !== null)
      ) {
        activeExplorerSubtab = subtab;
        activeExplorerFactId = null;
        explorerCtrl.switchSubtab(subtab);
      } else if (!alreadyLoaded || forceLoad) {
        activeExplorerSubtab = targetSubtab;
        explorerCtrl.loadCurrent();
      }
    } else if (name === "knowledge") {
      const alreadyLoaded = loadedOverlays.has("knowledge");
      loadedOverlays.add("knowledge");
      activeKnowledgeDocId = docId || null;
      if (!alreadyLoaded || forceLoad) {
        knowledgeCtrl.load(docId || null);
      } else if (docId) {
        knowledgeCtrl.selectDoc(docId);
      } else if (typeof knowledgeCtrl.refresh === "function") {
        knowledgeCtrl.refresh({ keepSelection: false, notifySelection: false });
      }
    }
  });

  if (updateHistory) {
    if (!wasOverlayOpen) {
      const prevHash = window.location.hash || "#/";
      syncRoute("push");
      const nextHash = window.location.hash || "#/";
      if (nextHash !== prevHash) {
        overlayPushedFromHash = prevHash;
      }
    } else {
      syncRoute("replace");
    }
  }
}

function closeOverlay({ updateHistory = true } = {}) {
  const wasOpen = Boolean(activeOverlay);
  activeOverlay = null;
  studioOverlay?.querySelector(".filter-sheet[open]")?.close();
  if (studioOverlay) studioOverlay.hidden = true;
  for (const btn of overlayTriggers) btn.classList.remove("active");
  for (const btn of overlayTabBtns) {
    btn.classList.remove("active");
    btn.setAttribute("aria-selected", "false");
  }
  overlayFocusTrap?.deactivate();
  syncGraphSuspended();
  const pushedFrom = overlayPushedFromHash;
  overlayPushedFromHash = null;
  if (wasOpen && updateHistory) {
    const targetHash = serializeRoute(buildCurrentRoute());
    if (
      pushedFrom &&
      pushedFrom === targetHash &&
      typeof window.history.back === "function"
    ) {
      window.history.back();
    } else {
      syncRoute("replace");
    }
  }
}

/* ---------- Event Listeners ---------- */

function syncThemeButtonCopy(theme) {
  if (!themeToggleLabel) return;
  themeToggleLabel.textContent = theme === "light" ? "瓷白 · 切星夜" : "星夜 · 切瓷白";
}

function handleThemeToggle() {
  const nextTheme = toggleTheme();
  syncThemeButtonCopy(nextTheme);
  view3d?.setTheme?.(nextTheme);
  return nextTheme;
}

syncThemeButtonCopy(initTheme());

if (themeToggleBtn) {
  themeToggleBtn.addEventListener("click", () => handleThemeToggle());
}
if (loginThemeToggle) {
  loginThemeToggle.addEventListener("click", () => handleThemeToggle());
}

for (const btn of overlayTriggers) {
  btn.addEventListener("click", () => {
    const target = btn.dataset.overlay;
    if (activeOverlay === target) closeOverlay();
    else openOverlay(target);
  });
}

for (const btn of overlayTabBtns) {
  btn.addEventListener("click", () => {
    openOverlay(btn.dataset.overlayTab);
  });
}

if (overlayCloseBtn) {
  overlayCloseBtn.addEventListener("click", () => closeOverlay());
}

if (studioOverlay) {
  studioOverlay.addEventListener("click", (ev) => {
    if (ev.target === studioOverlay) closeOverlay();
  });
}

if (toggleTokenBtn && loginTokenInput) {
  toggleTokenBtn.addEventListener("click", () => {
    loginTokenInput.type = loginTokenInput.type === "password" ? "text" : "password";
  });
}

if (loginForm) {
  loginForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const token = (loginTokenInput?.value || "").trim();
    if (!token) {
      showLoginError("请输入 Inspector 或 Admin 访问令牌。");
      return;
    }

    showLoginError("");
    if (loginSubmitBtn) loginSubmitBtn.disabled = true;

    try {
      await api.post("/api/auth/login", { token }, { skipAuthHandler: true });
      if (loginTokenInput) loginTokenInput.value = "";
      showToast("身份验证通过，欢迎进入记忆星图", "ok", 2600);
      enterAppShell();
    } catch (err) {
      if (err.status === 503 || err.code === "inspector_unconfigured") {
        showLoginError(
          "服务端未配置 HAKIMI_INSPECTOR_TOKEN 或 HAKIMI_TOKEN_ADMIN（Fail-Closed 503）。请先在服务端环境变量中配置访问令牌后重试。"
        );
      } else if (err.status === 401 || err.code === "invalid_token") {
        showLoginError("访问令牌无效，请检查后重新输入。");
      } else {
        showLoginError(err.message || "登录失败，请稍后重试。");
      }
      if (loginTokenInput) {
        loginTokenInput.select();
        loginTokenInput.focus();
      }
    } finally {
      if (loginSubmitBtn) loginSubmitBtn.disabled = false;
    }
  });
}

async function handleLogout() {
  closeMoreMenu();
  closeMobileLeftRail();
  try {
    await api.post("/api/auth/logout", undefined, { skipAuthHandler: true });
  } catch {
    // Proceed to login gate even if logout fails
  }
  isAuthenticated = false;
  router.stop();
  router.replace({ view: "graph" });
  showToast("已安全退出 Inspector 会话", "info", 2200);
  showLoginGate("");
}

if (logoutBtn) {
  logoutBtn.addEventListener("click", handleLogout);
}

if (hudMoreBtn && hudMoreMenu) {
  hudMoreBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    setMoreMenuOpen(!isMoreMenuOpen());
  });
}

if (hudMoreTheme) {
  hudMoreTheme.addEventListener("click", () => {
    handleThemeToggle();
    closeMoreMenu();
  });
}

if (hudMoreLogout) {
  hudMoreLogout.addEventListener("click", handleLogout);
}

document.addEventListener("click", (ev) => {
  if (!isMoreMenuOpen()) return;
  const target = ev.target;
  if (
    hudMoreMenu.contains(target) ||
    (hudMoreBtn && hudMoreBtn.contains(target))
  ) {
    return;
  }
  closeMoreMenu();
});

if (camLayersBtn && (hudDock || hudLeftRail)) {
  camLayersBtn.addEventListener("click", () => {
    const next = !isMobileLeftRailOpen();
    if (next) closeMoreMenu();
    setMobileLeftRailOpen(next);
  });
}

window.addEventListener("resize", () => {
  if (window.innerWidth > 760) {
    if (isMobileLeftRailOpen()) closeMobileLeftRail();
    if (isMoreMenuOpen()) closeMoreMenu();
  }
});

function isEditableTarget(target) {
  if (!target || !(target instanceof Element)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  if (typeof target.closest === "function" && target.closest("[contenteditable]")) return true;
  return false;
}

function isGraphShortcutContext() {
  if (!isAuthenticated || !appShell || appShell.hidden) return false;
  if (loginGate && !loginGate.hidden) return false;
  if (activeOverlay || (studioOverlay && !studioOverlay.hidden)) return false;
  const evDrawer = document.getElementById("evidence-drawer");
  if (evDrawer && !evDrawer.hidden) return false;
  const supModal = document.getElementById("supersede-modal");
  if (supModal && !supModal.hidden) return false;
  return true;
}

document.addEventListener("keydown", (ev) => {
  if (document.querySelector(".filter-sheet[open]")) return;
  // Cmd+K / Ctrl+K focuses Spotlight search on the starfield
  if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
    if (appShell && !appShell.hidden) {
      ev.preventDefault();
      closeMoreMenu();
      closeMobileLeftRail();
      closeOverlay();
      graphHud.focusSpotlightInput();
    }
    return;
  }
  if (ev.key === "Escape") {
    const evDrawer = document.getElementById("evidence-drawer");
    const supModal = document.getElementById("supersede-modal");
    if (supModal && !supModal.hidden) {
      checkupCtrl.closeSupersedeModal();
    } else if (evDrawer && !evDrawer.hidden) {
      evidenceDrawer.close();
    } else if (activeOverlay) {
      closeOverlay();
    } else if (isMoreMenuOpen()) {
      closeMoreMenu();
      hudMoreBtn?.focus();
    } else if (isMobileLeftRailOpen()) {
      closeMobileLeftRail();
      camLayersBtn?.focus();
    } else if (graphHud.closeDialogueBrowser() || graphHud.closeTopic()) {
      ev.preventDefault();
    } else {
      graph.clearSelection();
      graphHud.closeNodeInspector();
    }
    return;
  }

  // Graph-only single-key shortcuts (ignored in form inputs or while overlays/modals are open)
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
  if (isEditableTarget(ev.target) || isEditableTarget(document.activeElement)) return;
  if (!isGraphShortcutContext()) return;

  if (ev.key === "/") {
    ev.preventDefault();
    closeMoreMenu();
    closeMobileLeftRail();
    graphHud.focusSpotlightInput();
  } else if (ev.key === "3") {
    ev.preventDefault();
    closeMoreMenu();
    graphHud.toggleViewMode?.();
  } else if (ev.key === "+" || ev.key === "=") {
    ev.preventDefault();
    if (typeof graphHud.zoomBy === "function") graphHud.zoomBy(1.24);
    else graph.zoomBy(1.24);
  } else if (ev.key === "-") {
    ev.preventDefault();
    if (typeof graphHud.zoomBy === "function") graphHud.zoomBy(0.8);
    else graph.zoomBy(0.8);
  } else if (ev.key === "f" || ev.key === "F") {
    ev.preventDefault();
    if (typeof graphHud.fitToView === "function") {
      graphHud.fitToView(true);
    } else {
      graphHud.syncLayout();
      graph.fitToView(true);
    }
  }
});

/* ---------- Boot Sequence ---------- */

async function boot() {
  const healthPromise = api
    .get("/api/healthz", null, { skipAuthHandler: true })
    .then((h) => {
      if (h?.version && badgeVersion) badgeVersion.textContent = `v${h.version}`;
      if (h?.inspector_port && badgePort) {
        badgePort.textContent = `Standalone :${h.inspector_port}`;
      }
      if (hudUptime && h?.uptime_seconds !== undefined) {
        hudUptime.textContent = `UP ${formatUptime(h.uptime_seconds)}`;
      }
      // Service reachability is independent of the memory checkup score.
    })
    .catch(() => {
      updateHealthIndicator("error");
    });

  const authPromise = api
    .get("/api/auth/status", null, { skipAuthHandler: true })
    .then((status) => {
      if (status?.authenticated) {
        enterAppShell();
      } else if (status && status.configured === false) {
        showLoginGate(
          "服务端当前未配置 HAKIMI_INSPECTOR_TOKEN 或 HAKIMI_TOKEN_ADMIN（Fail-Closed 503），所有受保护接口已锁定。"
        );
      } else {
        showLoginGate("");
      }
    })
    .catch((err) => {
      showLoginGate(`无法检查鉴权状态：${err.message}`);
    });

  await Promise.allSettled([healthPromise, authPromise]);
}

boot();
