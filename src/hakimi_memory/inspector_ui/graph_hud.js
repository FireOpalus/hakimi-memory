/**
 * Hakimi Memory Inspector — Graph-First Floating Glass HUD Controller
 * Manages: Node Inspector slide-in panel, Hover Tooltip, Spotlight Search tray,
 * Left Layer Filter rail, Bottom Bi-Temporal Time-Travel scrubber, and Camera dock.
 * Security: 100% XSS-safe DOM builders (safe DOM API only).
 */

import { renderScoreBreakdownBar } from "./charts.js";
import { createStarLegend, starIcon, starKind } from "./star_types.js";
import { CHECKUP_CHECK_IDS, extractCheckupOverlay, starMarker } from "./constellation.js";
import { createConversationController } from "./conversations.js";
import { createDialogueController } from "./dialogues.js";
import { createEpisodeController } from "./episode_threads.js";
import { resolveBinaryCore } from "./galaxy_layout.js";
import { isKnowledgeNode, sanitizePreviewDataUrl } from "./knowledge_ring.js";
import { mountNebulaLabels } from "./nebula_labels.js";
import { createTopicHud } from "./topic_hud.js";
import {
  EPISODES,
  RECALL_LAYERS,
  badge,
  clear,
  createLatestRequest,
  el,
  evidenceChip,
  factTemporalStatus,
  formatMs,
  formatScore,
  formatTimestamp,
  isAbortError,
  makeIconSvg,
  showToast,
  statusToBadgeClass,
  temporalBadgeMeta,
  truncateText,
} from "./utils.js";

export const KIND_META = {
  fact: { label: "语义事实", color: "var(--kind-fact)", desc: "Layer 2 双时态知识" },
  entity: { label: "实体枢纽", color: "var(--kind-entity)", desc: "1-Hop 共享实体" },
  conversation: { label: "原话会话", color: "var(--kind-conversation)", desc: "Zone 2 同会话原话" },
  episode: { label: "情景归档", color: "var(--kind-episode)", desc: "Layer 2 阶段摘要" },
  event: { label: "原话证据", color: "var(--kind-event)", desc: "Layer 0 不可变原话" },
  notebook: { label: "小本本", color: "var(--kind-notebook)", desc: "Layer 1 常青契约" },
  note: { label: "笔记文档", color: "var(--kind-note)", desc: "Layer 1 Markdown" },
  self_fact: { label: "自身记忆", color: "var(--kind-self-fact, #e49cff)", desc: "Self 独立自身经历" },
  session: { label: "会话记忆", color: "var(--kind-session)", desc: "Zone 1 物理隔离会话" },
  public_experience: { label: "公共经历", color: "var(--kind-public-experience, #34d399)", desc: "Zone 0 脱敏公共经历" },
  knowledge_card: { label: "Zone K 蒸馏卡", color: "var(--kind-knowledge-card, #fbbf24)", desc: "Zone K 严格蒸馏/手动知识卡" },
  knowledge_doc: { label: "Zone K 文献图表", color: "var(--kind-knowledge-doc, #38bdf8)", desc: "Zone K 导入多模态文献与图表" },
};

const KNOWLEDGE_ORIGIN_META = {
  auto_distilled: { label: "⚡ 严格自动蒸馏", cls: "kv-badge-origin-distilled" },
  imported_file: { label: "📄 导入文献", cls: "kv-badge-origin-imported" },
  manual_note: { label: "✍️ 手动卡片", cls: "kv-badge-origin-manual" },
};

const KNOWLEDGE_CATEGORY_META = {
  thesis: { label: "🎓 Thesis", cls: "kv-badge-cat-thesis" },
  research: { label: "🔬 Research", cls: "kv-badge-cat-research" },
  engineering_pitfall: { label: "🛡️ 工程避坑", cls: "kv-badge-cat-pitfall" },
  architecture: { label: "🏗️ 架构原理", cls: "kv-badge-cat-architecture" },
  concept: { label: "💡 核心概念", cls: "kv-badge-cat-concept" },
  idea: { label: "✨ 灵感构想", cls: "kv-badge-cat-idea" },
};

const KNOWLEDGE_MODALITY_META = {
  pdf: { label: "PDF", cls: "badge-mono kv-badge-mod-pdf" },
  latex: { label: "LaTeX", cls: "badge-mono kv-badge-mod-latex" },
  image: { label: "Image 图表", cls: "badge-mono kv-badge-mod-image" },
  markdown: { label: "Markdown", cls: "badge-mono kv-badge-mod-markdown" },
  code: { label: "Code", cls: "badge-mono kv-badge-mod-code" },
};

const ALL_KINDS = Object.keys(KIND_META).filter(k => EPISODES || k !== "episode");
const ZONE_K_KINDS = ["knowledge_card", "knowledge_doc"];
const OWNER_Z2_KINDS = [
  "fact",
  "entity",
  "conversation",
  ...(EPISODES ? ["episode"] : []),
  "event",
  "notebook",
  "note",
];
const HUD_PREFS_STORAGE_KEY = "hakimi.inspector.hud.v1";
const VALID_LENSES = ["all", "kg", "issues"];
const VALID_DOMAINS = ["all", "owner", "self", "sessions", "world"];
const VALID_VIEW_MODES = ["2d", "3d"];
const VALID_Z_MODES = ["semantic", "timeline", "layers"];
const RAIL_TIP_2D = "拖动平移 · 滚轮缩放 · 双击固定";
const RAIL_TIP_3D = "左键旋转 · 右键平移 · 滚轮缩放 · 双击飞越";
const SCALE_KEYS = [
  "max_facts", "max_events", ...(EPISODES ? ["max_episodes"] : []), "max_notebook", "max_notes", "max_sessions",
];
const DEFAULT_GRAPH_SCALE = { mode: "all", include_superseded: true };

function selfHasPublicLens(node) {
  return Boolean(node && (node.has_public_lens || node.meta?.has_public_lens));
}

function selfPublicSummary(node) {
  return String(node?.public_summary || node?.meta?.public_summary || "").trim();
}

export function describeSelfHoming(node, graph) {
  if (!node || node.kind !== "self_fact") return null;
  const m = node.meta || {};
  const neb =
    node.nebulaTopic && Array.isArray(graph?.galaxyState?.nebulae)
      ? graph.galaxyState.nebulae.find((g) => g.key === node.nebulaTopic) || null
      : null;
  const mode =
    node.selfHomingMode ||
    (neb
      ? neb.isSelfNebula
        ? "independent"
        : "homed"
      : m.homing_mode === "homed" || m.homing_mode === "independent"
        ? m.homing_mode
        : "independent");
  if (mode === "homed") {
    const src = String(m.homing_source || "").toLowerCase();
    const rawScore = Number(m.topic_affinity_score);
    const pct =
      Number.isFinite(rawScore) && rawScore > 0
        ? Math.round(Math.max(0, Math.min(1, rawScore)) * 100)
        : null;
    const label =
      src === "lineage"
        ? "跨区投影归巢"
        : pct !== null
          ? `话题归巢 · 相关度 ${pct}%`
          : "话题归巢";
    const topicName = neb && !neb.isSelfNebula && neb.name ? neb.name : "";
    return {
      mode: "homed",
      label,
      cls: "badge-info",
      topicName,
      detail: topicName ? `${label} · ${topicName}` : label,
    };
  }
  const rawClusterLabel =
    typeof m.self_cluster_label === "string" ? m.self_cluster_label.trim() : "";
  const nebClusterName =
    neb && neb.isSelfNebula && typeof neb.name === "string" ? neb.name.trim() : "";
  const isGenericSelfLabel = (s) => !s || s === "哈基米自身记忆" || s === "自身记忆";
  const semanticLabel = !isGenericSelfLabel(rawClusterLabel)
    ? rawClusterLabel
    : !isGenericSelfLabel(nebClusterName)
      ? nebClusterName
      : "";
  const clusterName = semanticLabel || nebClusterName || rawClusterLabel;
  if (semanticLabel) {
    return {
      mode: "independent",
      label: `独立主题 · ${semanticLabel}`,
      cls: "badge-mono",
      topicName: semanticLabel,
      detail: `独立主题 · ${semanticLabel}`,
    };
  }
  return {
    mode: "independent",
    label: "独立伴星云",
    cls: "badge-mono",
    topicName: clusterName,
    detail: clusterName ? `独立伴星云 · ${clusterName}` : "独立伴星云",
  };
}

export function formatKnowledgeMemoryRelation(edge) {
  const rel = String(edge?.relation || "").trim();
  if (rel && rel !== "knowledge_memory") return rel;
  const src = String(edge?.meta?.link_source || "").toLowerCase();
  const sim = Number(edge?.meta?.similarity);
  const pct =
    Number.isFinite(sim) && sim > 0
      ? `${Math.round(Math.max(0, Math.min(1, sim)) * 100)}%`
      : "";
  if (src === "manual") return "手动关联";
  if (src === "cross_modal") return pct ? `跨模态关联 ${pct}` : "跨模态关联";
  if (src === "semantic") return pct ? `语义关联 ${pct}` : "语义关联";
  return "记忆关联";
}

function sessionKindTag(node) {
  const m = node?.meta || {};
  const sk = String(node?.session_kind || m.session_kind || "").toLowerCase();
  const rawPlat = String(node?.platform || m.platform || node?.source || "").toLowerCase();
  const platLabel =
    m.platform_label ||
    (rawPlat === "onebot" || rawPlat === "qq"
      ? "QQ"
      : rawPlat === "telegram" || rawPlat === "tg"
        ? "TG"
        : rawPlat
          ? rawPlat
          : "");
  const isPrivate = sk === "private" || /私聊/i.test(String(node?.label || ""));
  const kindText = isPrivate ? "私聊" : "群";
  return platLabel ? `${platLabel} ${kindText}` : isPrivate ? "私聊会话" : "群聊会话";
}

function sanitizeGraphScale(raw) {
  const src = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  // Older HUDs persisted numeric defaults even when untouched. Only restore
  // explicit choices made in the new, opt-in layer controls.
  const scale = {
    mode: src.mode === "custom" ? "custom" : "all",
    include_superseded: src.include_superseded !== false,
  };
  for (const key of SCALE_KEYS) {
    const value = src[key];
    if (src.mode && Number.isSafeInteger(value) && value > 0) scale[key] = value;
  }
  return scale;
}
export function createGraphHudController({
  api,
  graph,
  view3d = null,
  onOpenEvidence,
  onOpenSupersede,
  onDismissDuplicate,
  onDataMutated,
  onGraphReady,
  onOpenOverlay,
  onOpenKnowledgeDoc,
  onHealthUpdate,
  onSendQueryToDebugger,
  onNodeSelectionChange,
  onFactNotInGraph,
}) {
  // DOM references
  const appShellEl = document.getElementById("app-shell");
  const canvas2d = document.getElementById("constellation-canvas");
  const canvas3d = document.getElementById("constellation-3d-canvas");
  const nebulaLabelsEl = document.getElementById("nebula-labels");
  const topicLabelsEl = document.getElementById("topic-labels");
  const topicInfoEl = document.getElementById("topic-info");
  const mapLayoutEl = document.getElementById("map-layout");
  const labelToolsEl = document.getElementById("label-tools");

  const tooltipEl = document.getElementById("graph-tooltip");
  const graphStateCard = document.getElementById("graph-state-card");
  const inspectorEl = document.getElementById("node-inspector");
  const inspectorBody = document.getElementById("node-inspector-body");
  const inspectorTitle = document.getElementById("node-inspector-title");
  const inspectorBadges = document.getElementById("node-inspector-badges");
  const inspectorCloseBtn = document.getElementById("node-inspector-close");
  const inspectorPinBtn = document.getElementById("node-inspector-pin");

  const hudDock = document.getElementById("hud-dock");
  const hudDockToggle = document.getElementById("hud-dock-toggle");
  const hudSlimDimBtn = document.getElementById("hud-slim-dim-btn");
  const hudSlimDimBadge = document.getElementById("hud-slim-dim-badge");
  const hudSlimSearchBtn = document.getElementById("hud-slim-search-btn");
  const hudSlimXrayBtn = document.getElementById("hud-slim-xray-btn");
  const viewMode2dBtn = document.getElementById("view-mode-2d");
  const viewMode3dBtn = document.getElementById("view-mode-3d");
  const zModeTools = document.getElementById("z-mode-tools");
  function nodeIcon(node) {
    const kind = starKind(node, activeDomain);
    return starIcon(kind, starMarker(node, kind));
  }

  const skyLegend = document.getElementById("sky-legend");
  let legendKind = null;
  const previewKind = kind => {
    legendKind = kind;
    (is3DActive() ? view3d : graph).highlightKind?.(kind);
  };
  const updateLegend = skyLegend && createStarLegend(skyLegend, KIND_META, previewKind);
  const zModeBtns = Array.from(document.querySelectorAll(".hud-zmode-btn"));
  const railTipEl = document.querySelector(".hud-rail-tip");

  const hudTopbar = document.querySelector(".hud-topbar");
  const hudTimeline = document.getElementById("hud-timeline") || document.querySelector(".hud-timeline");
  const hudCameraDock = document.getElementById("hud-camera-dock") || document.querySelector(".hud-camera-dock");

  const filterListEl = document.getElementById("hud-layer-filters");
  const lensBtns = Array.from(document.querySelectorAll(".hud-lens-btn"));
  const domainBtns = Array.from(document.querySelectorAll(".hud-domain-btn"));
  const leftRail = document.getElementById("hud-left-rail");
  const leftRailToggle = document.getElementById("hud-left-rail-toggle");
  const graphStatPill = document.getElementById("hud-graph-stats");

  const scaleToggle = document.getElementById("hud-scale-toggle");
  const scalePanel = document.getElementById("hud-scale-panel");
  const scaleCaret = document.getElementById("hud-scale-caret");
  const scaleIndicator = document.getElementById("hud-scale-indicator");
  const scaleIncludeSupersededCb = document.getElementById("scale-include-superseded");
  const scaleResetBtn = document.getElementById("hud-scale-reset");
  const scaleAll = document.getElementById("scale-all");
  const scaleCustom = document.getElementById("scale-custom");
  const scaleFields = document.getElementById("scale-fields");
  const scaleStatus = document.getElementById("scale-status");
  const scaleControls = SCALE_KEYS.map(key => ({
    key, input: document.getElementById("scale-" + key.replace("_", "-")),
  }));
  const xrayBtn = document.getElementById("btn-xray-toggle");
  const xrayScoreText = document.getElementById("xray-score-text");
  const xrayBanner = document.getElementById("hud-xray-banner");
  const xrayBannerText = document.getElementById("hud-xray-banner-text");
  const xrayOpenCheckupBtn = document.getElementById("hud-xray-open-checkup");

  const spotlightForm = document.getElementById("spotlight-form");
  const spotlightInput = document.getElementById("spotlight-input");
  const spotlightSubmitBtn = spotlightForm ? spotlightForm.querySelector(".spotlight-go") : null;
  const spotlightClearBtn = document.getElementById("spotlight-clear-btn");
  const spotlightTray = document.getElementById("spotlight-tray");
  const spotlightTrayBody = document.getElementById("spotlight-tray-body");
  const spotlightTrayClose = document.getElementById("spotlight-tray-close");
  const spotlightOpenLabBtn = document.getElementById("spotlight-open-lab");
  const dialogueToggleBtn = document.getElementById("dialogue-toggle");

  const timelineSlider = document.getElementById("timeline-slider");
  const timelineBars = document.getElementById("timeline-bars");
  const timelineElapsed = document.getElementById("timeline-elapsed");
  const timelinePlay = document.getElementById("timeline-play");
  let playbackFrame = null;
  const timelineLiveBtn = document.getElementById("timeline-live-btn");
  const timelineReadout = document.getElementById("timeline-readout");
  const timelineCount = document.getElementById("timeline-count");

  const camZoomIn = document.getElementById("cam-zoom-in");
  const camZoomOut = document.getElementById("cam-zoom-out");
  const camFit = document.getElementById("cam-fit");
  const camRelayout = document.getElementById("cam-relayout");
  const camPause = document.getElementById("cam-pause");
  const camRefresh = document.getElementById("cam-refresh");

  let constellationData = null;
  let visibleKinds = new Set(ALL_KINDS);
  let activeLens = "all"; // "all" | "kg" | "issues"
  let activeDomain = "all"; // "all" | "owner" | "self" | "sessions" | "world" | "custom"
  let savedKnowledgeKinds = new Set(ZONE_K_KINDS);
  let xrayActive = false;
  let graphScale = { ...DEFAULT_GRAPH_SCALE };
  let useTopics = false;
  let loadingTopics = false;
  let orbitLoading = false;
  let loadInFlight = false;
  let stage2InFlight = false;
  let activeLoadGen = 0;
  let lastCheckupReport = null;
  let fullUpgradePromise = null;
  const fullUpgradeReq = createLatestRequest();
  const topicHud = createTopicHud(graph, chooseTopics);
  const nebulaLabels = mountNebulaLabels(graph,
    document.getElementById("nebula-labels"), document.getElementById("nebula-more"));
  let scaleReloadTimer = null;
  let lensFitTimer = null;
  const constellationReq = createLatestRequest();
  let lastSearchQuery = "";
  let lastSearchResponse = null;
  let searchSeq = 0;
  let focusNodeSeq = 0;
  let currentNode = null;
  let asOfTs = null;
  let hudTopBottom = 16;
  let hudDockRight = 300;
  let hudDockCollapsed = false;
  let viewMode = "2d"; // "2d" | "3d"
  let activeZMode = "semantic"; // "semantic" | "timeline" | "layers"
  let tooltipCache = null;

  function is3DActive() {
    return (
      viewMode === "3d" &&
      Boolean(view3d && (typeof view3d.isActive !== "function" || view3d.isActive()))
    );
  }

  function getCurrentTheme() {
    return document.documentElement?.getAttribute?.("data-theme") === "light" ? "light" : "dark";
  }

  function cancelLensFitTimer() {
    if (lensFitTimer !== null) {
      window.clearTimeout(lensFitTimer);
      lensFitTimer = null;
    }
  }
  const eventReq = createLatestRequest();
  const detailReq = createLatestRequest();
  const readerOptions = {
    graph, api, detailReq, select: jumpToNode,
    body: inspectorBody, title: inspectorTitle, badges: inspectorBadges,
  };
  const episodes = createEpisodeController(readerOptions);
  const conversations = createConversationController(readerOptions);
  const dialogues = createDialogueController({
    episodes, conversations,
    select: jumpToNode,
    inspector: inspectorEl,
    body: inspectorBody,
    onLayoutChange: () => {
      syncViewportInsets();
      if (graph.selectedId && graph.returnView) graph.flyToNode(graph.selectedId);
    },
    hideSearch: () => {
      // A late search response must not reopen the tray over the dialogue list.
      if (spotlightSubmitBtn?.disabled) {
        searchSeq += 1;
        spotlightSubmitBtn.disabled = false;
      }
      showSearchTray(false);
      hideTooltip();
    },
  });

  /* ---------- HUD Preferences Persistence (Privacy-Safe Enumerated Only) ---------- */

  function syncScaleControls() {
    const custom = graphScale.mode === "custom";
    scaleAll?.setAttribute("aria-pressed", String(!custom));
    scaleCustom?.setAttribute("aria-pressed", String(custom));
    if (scaleFields) scaleFields.hidden = !custom;
    if (scaleIndicator) scaleIndicator.textContent = custom ? "按层" : "不限";
    for (const { key, input } of scaleControls) {
      if (input) {
        input.value = String(graphScale[key] ?? "");
        input.setCustomValidity("");
      }
    }
    if (scaleIncludeSupersededCb) {
      scaleIncludeSupersededCb.checked = graphScale.include_superseded;
    }
  }
  function scheduleScaleReload() {
    if (scaleReloadTimer !== null) {
      window.clearTimeout(scaleReloadTimer);
    }
    scaleReloadTimer = window.setTimeout(() => {
      scaleReloadTimer = null;
      load({ preservePositions: true, silent: true });
    }, 400);
  }

  function readHudPrefs() {
    try {
      const raw = window.localStorage.getItem(HUD_PREFS_STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;

      let kinds = [...ALL_KINDS];
      if (Array.isArray(parsed.visibleKinds)) {
        const filtered = [];
        const seen = new Set();
        for (const item of parsed.visibleKinds) {
          if (typeof item === "string" && ALL_KINDS.includes(item) && !seen.has(item)) {
            seen.add(item);
            filtered.push(item);
          }
        }
        // A saved all-layer preset from before conversation or Zone K knowledge nodes existed.
        if (!parsed.conversationLayer && parsed.lens === "all" && !seen.has("conversation")) {
          filtered.push("conversation");
          seen.add("conversation");
        }
        if (!parsed.knowledgeLayer && parsed.lens === "all") {
          for (const kk of ["knowledge_card", "knowledge_doc"]) {
            if (ALL_KINDS.includes(kk) && !seen.has(kk)) {
              filtered.push(kk);
              seen.add(kk);
            }
          }
        }
        if (!parsed.selfWorldLayer && parsed.lens === "all") {
          for (const swk of ["self_fact", "public_experience"]) {
            if (ALL_KINDS.includes(swk) && !seen.has(swk)) {
              filtered.push(swk);
              seen.add(swk);
            }
          }
        }
        if (filtered.length > 0) {
          kinds = filtered;
        }
      }

      const lens =
        typeof parsed.lens === "string" && VALID_LENSES.includes(parsed.lens)
          ? parsed.lens
          : "all";
      const domain =
        typeof parsed.domain === "string" && VALID_DOMAINS.includes(parsed.domain)
          ? parsed.domain
          : "all";
      const railCollapsed = parsed.railCollapsed === undefined ? true : Boolean(parsed.railCollapsed);
      const dockCollapsed = Boolean(parsed.dockCollapsed);
      const savedViewMode =
        typeof parsed.viewMode === "string" && VALID_VIEW_MODES.includes(parsed.viewMode)
          ? parsed.viewMode
          : "2d";
      const savedZMode =
        typeof parsed.zMode === "string" && VALID_Z_MODES.includes(parsed.zMode)
          ? parsed.zMode
          : "semantic";
      const xray = Boolean(parsed.xray);
      const scale = sanitizeGraphScale(parsed.scale);

      return {
        visibleKinds: kinds,
        lens,
        domain,
        railCollapsed,
        dockCollapsed,
        viewMode: savedViewMode,
        zMode: savedZMode,
        xray,
        scale,
        topics: parsed.topics === true,
        externalLabels: parsed.externalLabels !== false,
      };
    } catch {
      return null;
    }
  }

  function saveHudPrefs() {
    try {
      const existing = readHudPrefs();
      const storedLens = VALID_LENSES.includes(activeLens) ? activeLens : "all";
      const storedDomain = VALID_DOMAINS.includes(activeDomain) ? activeDomain : "all";
      const payload = {
        conversationLayer: true,
        knowledgeLayer: true,
        selfWorldLayer: true,
        topics: useTopics,
        externalLabels: graph.externalLabels,
        visibleKinds: ALL_KINDS.filter((k) => visibleKinds.has(k)),
        lens: storedLens,
        domain: storedDomain,
        railCollapsed: Boolean(leftRail && leftRail.classList.contains("collapsed")),
        dockCollapsed: Boolean(hudDockCollapsed),
        viewMode: VALID_VIEW_MODES.includes(viewMode) ? viewMode : "2d",
        zMode: VALID_Z_MODES.includes(activeZMode) ? activeZMode : "semantic",
        xray: Boolean(xrayActive),
        scale: sanitizeGraphScale(graphScale || existing?.scale),
      };
      window.localStorage.setItem(HUD_PREFS_STORAGE_KEY, JSON.stringify(payload));
    } catch {
      // Ignore storage quota or private-mode errors
    }
  }

  function rememberViewParams() {
    if (typeof window === "undefined" || !window.location?.href || !window.history?.replaceState) {
      return;
    }
    try {
      const url = new URL(window.location.href);
      let changed = false;
      if (url.searchParams.has("dim") && url.searchParams.get("dim") !== viewMode) {
        url.searchParams.set("dim", viewMode);
        changed = true;
      }
      if (url.searchParams.has("z") && url.searchParams.get("z") !== activeZMode) {
        url.searchParams.set("z", activeZMode);
        changed = true;
      }
      if (changed) {
        window.history.replaceState(window.history.state, "", url);
      }
    } catch {
      // Ignore invalid URL environments in headless tests
    }
  }

  function syncViewModeChrome() {
    const in3d = viewMode === "3d";
    if (appShellEl) {
      appShellEl.dataset.viewMode = viewMode;
    }
    if (viewMode2dBtn) {
      viewMode2dBtn.classList.toggle("active", !in3d);
      viewMode2dBtn.setAttribute("aria-pressed", String(!in3d));
    }
    if (viewMode3dBtn) {
      viewMode3dBtn.classList.toggle("active", in3d);
      viewMode3dBtn.setAttribute("aria-pressed", String(in3d));
    }
    if (hudSlimDimBadge) {
      hudSlimDimBadge.textContent = in3d ? "3D" : "2D";
    }
    if (hudSlimDimBtn) {
      hudSlimDimBtn.classList.toggle("is-3d", in3d);
      const label = in3d ? "切换回 2D 平面星图 (3)" : "切换 3D 记忆星海 (3)";
      hudSlimDimBtn.title = label;
      hudSlimDimBtn.setAttribute("aria-label", label);
    }
    if (zModeTools) {
      zModeTools.hidden = !in3d;
    }
    for (const btn of zModeBtns) {
      const active = btn.dataset.zmode === activeZMode;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
    if (labelToolsEl) {
      labelToolsEl.hidden = Boolean(graph.atlas?.enabled || loadingTopics || (in3d && activeZMode !== "semantic"));
    }
    if (in3d) {
      if (nebulaLabelsEl) nebulaLabelsEl.hidden = true;
      if (topicLabelsEl) topicLabelsEl.hidden = true;
    }
    if (railTipEl) {
      railTipEl.textContent = in3d ? RAIL_TIP_3D : RAIL_TIP_2D;
    }
  }

  function setZMode(mode, { persist = true } = {}) {
    const target = VALID_Z_MODES.includes(mode) ? mode : "semantic";
    activeZMode = target;
    syncViewModeChrome();
    if (is3DActive()) {
      view3d.setZMode?.(target);
      view3d.wakeAmbient?.(1800);
    }
    if (persist) {
      saveHudPrefs();
      rememberViewParams();
    }
    return activeZMode;
  }

  function setViewMode(mode, { persist = true, silentFallback = false } = {}) {
    const target = mode === "3d" ? "3d" : "2d";
    if (target === "3d") {
      if (!view3d || typeof view3d.activate !== "function") {
        viewMode = "2d";
        syncViewModeChrome();
        if (!silentFallback) {
          showToast("当前浏览器未启用 WebGL2，已保持 2D 星图视图", "warn", 4500);
        }
        return false;
      }
      if (canvas3d) canvas3d.hidden = false;
      const activated = Boolean(view3d.activate());
      if (!activated) {
        if (canvas3d) canvas3d.hidden = true;
        viewMode = "2d";
        syncViewModeChrome();
        if (!silentFallback) {
          showToast("当前浏览器未启用 WebGL2，已保持 2D 星图视图", "warn", 4500);
        }
        return false;
      }
      viewMode = "3d";
      hideTooltip();
      nebulaLabels.reset();
      // The renderers hand off their shared orbit layer. Hiding it here
      // would blank the live binary when the 3D button is clicked twice.
      graph.setExternalRendererActive?.(true);
      if (canvas2d) canvas2d.hidden = true;
      if (nebulaLabelsEl) nebulaLabelsEl.hidden = true;
      if (topicLabelsEl) topicLabelsEl.hidden = true;
      if (canvas3d) canvas3d.hidden = false;
      syncViewModeChrome();
      view3d.setTheme?.(getCurrentTheme());
      view3d.setZMode?.(activeZMode);
      view3d.setSuspended?.(Boolean(graph.suspended));
      syncViewportInsets();
      view3d.resize?.();
      view3d.syncFromGraph?.({ refit: true, reason: "activate_3d" });
      updateGraphStats();
      view3d.wakeAmbient?.(1800);
      if (persist) {
        saveHudPrefs();
        rememberViewParams();
      }
      return true;
    }

    const was3D = viewMode === "3d" || Boolean(view3d?.isActive?.());
    viewMode = "2d";
    hideTooltip();
    if (was3D) {
      view3d?.deactivate?.();
    }
    if (canvas3d) canvas3d.hidden = true;
    if (canvas2d) canvas2d.hidden = false;
    graph.setExternalRendererActive?.(false);
    syncViewModeChrome();
    if (was3D) {
      graph.resize?.();
      syncViewportInsets();
      updateGraphStats();
      graph.invalidateScene?.();
      graph.wakeAmbient?.();
      graph._requestRender?.();
    }
    if (persist) {
      saveHudPrefs();
      rememberViewParams();
    }
    return true;
  }

  function toggleViewMode() {
    return setViewMode(viewMode === "3d" ? "2d" : "3d");
  }

  function syncDockToggleA11y() {
    if (!hudDockToggle) return;
    if (window.innerWidth <= 760) {
      const open = Boolean(hudDock && hudDock.classList.contains("mobile-open"));
      hudDockToggle.setAttribute("aria-expanded", String(open));
      const label = open ? "收起左侧控制栏" : "展开控制侧栏";
      hudDockToggle.title = label;
      hudDockToggle.setAttribute("aria-label", label);
    } else {
      hudDockToggle.setAttribute("aria-expanded", String(!hudDockCollapsed));
      const label = hudDockCollapsed ? "展开左侧控制栏" : "收起左侧控制栏";
      hudDockToggle.title = label;
      hudDockToggle.setAttribute("aria-label", label);
    }
  }

  function setDockCollapsed(collapsed, { persist = true } = {}) {
    hudDockCollapsed = Boolean(collapsed);
    if (hudDock) {
      hudDock.classList.toggle("collapsed", hudDockCollapsed);
    }
    syncDockToggleA11y();
    if (persist) saveHudPrefs();
    syncViewportInsets();
    return hudDockCollapsed;
  }

  function isDockCollapsed() {
    return hudDockCollapsed;
  }

  function setMobileDockOpen(open) {
    if (!hudDock) return false;
    const next = Boolean(open);
    hudDock.classList.toggle("mobile-open", next);
    syncDockToggleA11y();
    const camLayers = document.getElementById("cam-layers");
    if (camLayers) {
      camLayers.setAttribute("aria-expanded", String(next));
      camLayers.classList.toggle("active", next);
    }
    if (next) hideTooltip();
    syncViewportInsets();
    return next;
  }

  if (hudDockToggle && hudDock) {
    hudDockToggle.addEventListener("click", () => {
      if (window.innerWidth <= 760) {
        setMobileDockOpen(!hudDock.classList.contains("mobile-open"));
        return;
      }
      setDockCollapsed(!hudDockCollapsed);
    });
  }
  if (hudSlimDimBtn) {
    hudSlimDimBtn.addEventListener("click", () => toggleViewMode());
  }
  if (hudSlimSearchBtn) {
    hudSlimSearchBtn.addEventListener("click", () => focusSpotlightInput());
  }
  if (hudSlimXrayBtn) {
    hudSlimXrayBtn.addEventListener("click", () => {
      xrayActive = !xrayActive;
      if (!xrayActive && activeLens === "issues") {
        applyLens("all");
      }
      syncXrayUI();
      saveHudPrefs();
    });
  }
  if (viewMode2dBtn) {
    viewMode2dBtn.addEventListener("click", () => setViewMode("2d"));
  }
  if (viewMode3dBtn) {
    viewMode3dBtn.addEventListener("click", () => setViewMode("3d"));
  }
  for (const btn of zModeBtns) {
    btn.addEventListener("click", () => setZMode(btn.dataset.zmode));
  }

  const inlineLabels = document.getElementById("labels-inline");
  const outerLabels = document.getElementById("labels-outer");

  function setLabelMode(external) {
    graph.externalLabels = external;
    graph.hoveredNebula = null;
    graph.nebulaHitTargets = [];
    graph.invalidateScene?.();
    if (is3DActive()) view3d.wakeAmbient?.();
    else graph.wakeAmbient?.();
    inlineLabels?.setAttribute("aria-pressed", String(!external));
    outerLabels?.setAttribute("aria-pressed", String(external));
    graph._requestRender();
  }
  inlineLabels?.addEventListener("click", () => { setLabelMode(false); saveHudPrefs(); });
  outerLabels?.addEventListener("click", () => { setLabelMode(true); saveHudPrefs(); });

  function inferDomainFromKinds(kindsSet) {
    const nonK = [...kindsSet].filter((k) => !ZONE_K_KINDS.includes(k));
    if (nonK.length === 1 && nonK[0] === "self_fact") return "self";
    if (nonK.length === 1 && nonK[0] === "session") return "sessions";
    if (nonK.length === 1 && nonK[0] === "public_experience") return "world";
    const ownerOnly =
      nonK.length > 0 &&
      nonK.every((k) => OWNER_Z2_KINDS.includes(k)) &&
      OWNER_Z2_KINDS.every((k) => kindsSet.has(k));
    if (ownerOnly) return "owner";
    const nonKAll = ALL_KINDS.filter((k) => !ZONE_K_KINDS.includes(k));
    if (nonKAll.every((k) => kindsSet.has(k))) return "all";
    return "custom";
  }

  function syncDomainButtons() {
    for (const btn of domainBtns) {
      const isActive = btn.dataset.domain === activeDomain;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", String(isActive));
    }
  }

  function restorePreferences() {
    const prefs = readHudPrefs();
    if (!prefs) {
      visibleKinds = new Set(ALL_KINDS);
      activeLens = "all";
      activeDomain = "all";
      savedKnowledgeKinds = new Set(ZONE_K_KINDS);
      xrayActive = false;
      graphScale = { ...DEFAULT_GRAPH_SCALE };
    } else {
      visibleKinds = new Set(prefs.visibleKinds);
      const restoredK = ZONE_K_KINDS.filter((k) => visibleKinds.has(k));
      savedKnowledgeKinds = new Set(
        restoredK.length > 0 || prefs.domain === "all" || prefs.domain === "owner"
          ? restoredK
          : ZONE_K_KINDS
      );
      if (prefs.lens === "issues") {
        activeLens = "issues";
        xrayActive = true;
      } else if (prefs.lens === "kg") {
        const isKgSet =
          visibleKinds.size === 2 && visibleKinds.has("fact") && visibleKinds.has("entity");
        activeLens = isKgSet ? "kg" : "custom";
        xrayActive = prefs.xray;
      } else {
        activeLens = visibleKinds.size === ALL_KINDS.length ? "all" : "custom";
        xrayActive = prefs.xray;
      }
      activeDomain = prefs.domain === "world" ? "world" : inferDomainFromKinds(visibleKinds);
      graphScale = sanitizeGraphScale(prefs.scale);
    }

    const searchParams = new URLSearchParams(window.location?.search || "");
    const layout = searchParams.get("layout");
    useTopics = layout === "topics" || (layout !== "orbit" && Boolean(prefs?.topics));
    setLabelMode(prefs?.externalLabels !== false);
    setRailCollapsed(prefs?.railCollapsed ?? true);
    setDockCollapsed(Boolean(prefs?.dockCollapsed), { persist: false });
    const dimParam = String(searchParams.get("dim") || "").toLowerCase();
    const zParam = String(searchParams.get("z") || "").toLowerCase();
    const desiredZMode = VALID_Z_MODES.includes(zParam)
      ? zParam
      : prefs?.zMode || "semantic";
    const desiredViewMode = VALID_VIEW_MODES.includes(dimParam)
      ? dimParam
      : prefs?.viewMode || "2d";
    setZMode(desiredZMode, { persist: false });
    if (desiredViewMode === "3d" && appShellEl && appShellEl.hidden) {
      viewMode = "3d";
      syncViewModeChrome();
    } else {
      setViewMode(desiredViewMode, {
        persist: false,
        silentFallback: !view3d && !VALID_VIEW_MODES.includes(dimParam),
      });
    }
    syncScaleControls();
    syncLensButtons();
    syncDomainButtons();
    graph.setOnlyIssues(activeLens === "issues");
    graph.setShowKnowledgeRing?.(true);
    graph.setDomainView?.(activeDomain);
    graph.setVisibleKinds(visibleKinds);
    syncXrayUI();
    if (constellationData) {
      renderLayerFilters();
      updateGraphStats();
    }
    syncViewportInsets();
  }

  /* ---------- On-Canvas Empty / Error Glass State Card ---------- */

  function hideGraphStateCard() {
    if (!graphStateCard) return;
    graphStateCard.hidden = true;
    graphStateCard.classList.remove("is-error", "is-empty");
    clear(graphStateCard);
  }

  function showGraphErrorCard(errorMessage) {
    if (!graphStateCard) return;
    clear(graphStateCard);
    graphStateCard.setAttribute("role", "alert");
    graphStateCard.classList.add("is-error");
    graphStateCard.classList.remove("is-empty");

    const retryBtn = el("button", {
      type: "button",
      className: "btn btn-primary btn-sm",
      text: "重试",
      onClick: async () => {
        retryBtn.disabled = true;
        try {
          await load({ preservePositions: false });
        } finally {
          retryBtn.disabled = false;
        }
      },
    });

    graphStateCard.appendChild(
      el(
        "div",
        { className: "graph-state-icon", "aria-hidden": "true" },
        makeIconSvg(["M12 9v4", "M12 17h.01", "M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z"], 18)
      )
    );
    graphStateCard.appendChild(el("h3", { className: "graph-state-title", text: "记忆星图加载失败" }));
    graphStateCard.appendChild(
      el("p", {
        className: "graph-state-desc",
        text: errorMessage || "无法从记忆中枢获取星图数据，请检查服务连接后重试。",
      })
    );
    graphStateCard.appendChild(el("div", { className: "graph-state-actions" }, retryBtn));
    graphStateCard.hidden = false;
  }

  function showGraphEmptyCard() {
    if (!graphStateCard) return;
    clear(graphStateCard);
    graphStateCard.setAttribute("role", "status");
    graphStateCard.classList.add("is-empty");
    graphStateCard.classList.remove("is-error");

    const refreshBtn = el("button", {
      type: "button",
      className: "btn btn-sm",
      text: "刷新星图",
      onClick: async () => {
        refreshBtn.disabled = true;
        try {
          await load({ preservePositions: false });
        } finally {
          refreshBtn.disabled = false;
        }
      },
    });

    graphStateCard.appendChild(
      el(
        "div",
        { className: "graph-state-icon", "aria-hidden": "true" },
        makeIconSvg(["M12 3v3", "M12 18v3", "M3 12h3", "M18 12h3", "M5.64 5.64l2.12 2.12", "M16.24 16.24l2.12 2.12", "M5.64 18.36l2.12-2.12", "M16.24 7.76l2.12-2.12"], 18)
      )
    );
    graphStateCard.appendChild(el("h3", { className: "graph-state-title", text: "星图暂无记忆节点" }));
    graphStateCard.appendChild(
      el("p", {
        className: "graph-state-desc",
        text: "记忆库当前还没有可绘制的语义事实、情景摘要或原话节点。写入新记忆后可点击刷新。",
      })
    );
    graphStateCard.appendChild(el("div", { className: "graph-state-actions" }, refreshBtn));
    graphStateCard.hidden = false;
  }

  /* ---------- Dynamic HUD Metrics & Safe Viewport Insets ---------- */

  function updateTopbarHeight() {
    const desktop = window.innerWidth > 760;
    if (hudDock && desktop && !hudDock.hidden) {
      const rect = hudDock.getBoundingClientRect();
      if (rect.right > 0) {
        const rightPx = Math.ceil(rect.right);
        hudDockRight = rightPx;
        document.documentElement.style.setProperty("--hud-dock-right", `${rightPx}px`);
      } else {
        const fallbackRight = hudDockCollapsed ? 64 : 300;
        hudDockRight = fallbackRight;
        document.documentElement.style.setProperty("--hud-dock-right", `${fallbackRight}px`);
      }
      hudTopBottom = 16;
      document.documentElement.style.setProperty("--hud-top-h", "16px");
      return hudTopBottom;
    }

    hudDockRight = 0;
    document.documentElement.style.setProperty("--hud-dock-right", "0px");
    const topEl =
      !desktop && hudDock && !hudDock.hidden && !hudDock.classList.contains("mobile-open")
        ? hudDock
        : hudTopbar;
    if (!topEl) return hudTopBottom;
    const rect = topEl.getBoundingClientRect();
    if (rect.bottom > 0) {
      const bottomPx = Math.ceil(rect.bottom);
      hudTopBottom = bottomPx;
      document.documentElement.style.setProperty("--hud-top-h", `${bottomPx}px`);
    }
    return hudTopBottom;
  }

  function syncViewportInsets() {
    const docked = window.innerWidth > 760;
    const hasUnifiedDock = Boolean(hudDock && !hudDock.hidden);
    syncDockToggleA11y();
    const top = updateTopbarHeight();
    let left = 16;

    if (hasUnifiedDock && docked) {
      left = Math.max(16, Math.ceil(hudDockRight + 12));
    } else if (
      !hasUnifiedDock &&
      leftRail &&
      !leftRail.hidden &&
      !leftRail.classList.contains("collapsed") &&
      docked
    ) {
      const rr = leftRail.getBoundingClientRect();
      if (rr.width > 0 && rr.height > 0 && rr.right > 0) {
        left = Math.ceil(rr.right + 12);
      }
    }

    const vh = window.innerHeight || graph.height || 0;
    let minBottomTop = Infinity;
    for (const elRef of [hudTimeline, hudCameraDock]) {
      if (!elRef || elRef.hidden) continue;
      const r = elRef.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && r.top > 0) {
        minBottomTop = Math.min(minBottomTop, r.top);
      }
    }
    let bottom =
      Number.isFinite(minBottomTop) && vh > 0
        ? Math.max(16, Math.ceil(vh - minBottomTop + 12))
        : 16;

    let right = 16;
    if (inspectorEl && !inspectorEl.hidden) {
      const rect = inspectorEl.getBoundingClientRect();
      if (!docked && rect.left < 30) {
        bottom = Math.max(bottom, Math.ceil(vh - rect.top + 10));
      } else if (rect.width > 0 || rect.left > 0) {
        right = Math.max(16, Math.ceil(window.innerWidth - rect.left + 10));
      }
    }
    left = dialogues.layout({ top, right, bottom, left });
    const tray = spotlightTray && !spotlightTray.hidden ? spotlightTray.getBoundingClientRect() : null;
    if (docked && tray && tray.right > 0) {
      left = Math.max(left, Math.ceil(tray.right + 12));
    }

    let layoutTop = top;
    if (hasUnifiedDock) {
      if (mapLayoutEl && hudDock.contains(mapLayoutEl)) {
        mapLayoutEl.style.left = "";
        mapLayoutEl.style.top = "";
      }
      const skyCenter = Math.max(0, (window.innerWidth + left - right) / 2);
      if (xrayBanner && docked) {
        xrayBanner.style.left = `${Math.round(skyCenter)}px`;
        xrayBanner.style.maxWidth = `${Math.max(220, Math.floor(window.innerWidth - left - right - 24))}px`;
      } else if (xrayBanner && !docked) {
        xrayBanner.style.left = "";
        xrayBanner.style.maxWidth = "";
      }
      let edge = top;
      if (xrayBanner && !xrayBanner.hidden) {
        const br = xrayBanner.getBoundingClientRect();
        const bannerBottom = br.bottom > 0 ? Math.ceil(br.bottom) : top + 40;
        edge = Math.max(edge, bannerBottom);
        layoutTop = Math.max(layoutTop, edge + 8);
      }
      if (topicInfoEl) {
        topicInfoEl.style.left = `${Math.round(skyCenter)}px`;
        topicInfoEl.style.top = `${edge + 8}px`;
        if (!topicInfoEl.hidden) {
          const infoH = topicInfoEl.offsetHeight || 22;
          layoutTop = Math.max(layoutTop, Math.ceil(edge + 8 + infoH + 6));
        }
      }
      if (zModeTools && !zModeTools.hidden) {
        // In short landscape windows the dock becomes a compact wordmark.
        // Use the space beside it instead of spending a second row on tabs.
        const shareRow = !docked && window.innerWidth >= 500 && vh <= 520 &&
          layoutTop === top && !hudDock.classList.contains("mobile-open");
        const start = shareRow ? hudDock.getBoundingClientRect().right + 10 : left;
        const room = Math.max(0, window.innerWidth - start - right);
        zModeTools.style.left = Math.round(start + room / 2) + "px";
        zModeTools.style.top = (shareRow ? Math.max(0, top - 46) : layoutTop + 6) + "px";
        zModeTools.style.width = Math.min(368, room) + "px";
        zModeTools.classList.toggle("compact", room < 320);
        zModeTools.style.visibility = room < 144 ? "hidden" : "";
        if (room >= 144) layoutTop += shareRow ? 6 : (zModeTools.offsetHeight || 44) + 12;
      }
      if (skyLegend && !skyLegend.hidden) {
        const room = Math.max(0, window.innerWidth - left - right);
        const show = room >= 230 && vh - bottom - layoutTop > 230 && (docked || right <= 16);
        skyLegend.style.visibility = show ? "" : "hidden";
        skyLegend.style.top = layoutTop + "px";
        skyLegend.style.left = Math.round(left + room / 2) + "px";
        skyLegend.style.width = room + "px";
        if (show) layoutTop += skyLegend.offsetHeight;
      }
    } else {
      layoutTop = topicHud.inset({ top, left, right }, xrayBanner);
    }

    const sideReader = !docked && right > 16;
    const mapTop = !docked && tray ? Math.max(layoutTop, tray.bottom + 8) :
      sideReader && !is3DActive() ? top + 6 : layoutTop;
    graph.setViewportInsets({ top: mapTop, right, bottom, left });
    return { top: mapTop, right, bottom, left };
  }

  function syncLayout() {
    updateTopbarHeight();
    return syncViewportInsets();
  }

  if (typeof ResizeObserver !== "undefined") {
    const hudResizeObserver = new ResizeObserver(() => {
      const before = graph.viewportInsets;
      const after = syncViewportInsets();
      if (currentNode?.kind === "conversation" && graph.returnView &&
          Object.keys(after).some(k => before[k] !== after[k])) {
        if (is3DActive()) view3d.flyToNode?.(currentNode.id);
        else graph.flyToNode(currentNode.id);
      }
    });
    if (hudDock) hudResizeObserver.observe(hudDock);
    if (skyLegend) hudResizeObserver.observe(skyLegend);
    if (inspectorEl) hudResizeObserver.observe(inspectorEl);
    if (!hudDock && hudTopbar) hudResizeObserver.observe(hudTopbar);
    if (!hudDock && leftRail) hudResizeObserver.observe(leftRail);
    if (xrayBanner) hudResizeObserver.observe(xrayBanner);
    if (hudTimeline) hudResizeObserver.observe(hudTimeline);
    if (hudCameraDock) hudResizeObserver.observe(hudCameraDock);
  }
  window.addEventListener("resize", () => {
    if (window.innerWidth > 760 && hudDock?.classList.contains("mobile-open")) {
      setMobileDockOpen(false);
    }
    syncViewportInsets();
    if (is3DActive()) {
      view3d.resize?.();
    }
  });
  syncLayout();

  /* ---------- Graph Callbacks ---------- */

  graph.callbacks.onHover = renderTooltip;

  graph.callbacks.onZoomChange = (zoom) => {
    if (zoom >= 1.22 && constellationData?.tier === "galaxy") {
      void ensureFullEventsLoaded("zoom");
    }
  };

  graph.callbacks.onNodeSelect = (node) => {
    cancelLensFitTimer();
    showSearchTray(false);
    eventReq.cancel();
    if (!node) {
      closeNodeInspector();
      return;
    }
    if (node?.kind === "conversation" && constellationData?.tier === "galaxy") {
      void ensureFullEventsLoaded("conversation");
    }
    if (graph.atlas.focus) updateGraphStats();
    openNodeInspector(node);
  };

  graph.callbacks.onSceneSync = ({
    reason = "",
    refit = false,
    nodeId = null,
    fly = false,
    theme = null,
  } = {}) => {
    if (!is3DActive()) return;
    if (reason === "theme") {
      view3d.setTheme?.(theme || getCurrentTheme());
      view3d.wakeAmbient?.(1200);
      return;
    }
    view3d.syncFromGraph?.({ refit: Boolean(refit), reason });
    if (reason !== "viewport_insets") updateLegend?.(view3d.kindCounts);
    if (reason === "select" && fly && nodeId) {
      view3d.flyToNode?.(nodeId);
    }
  };

  graph.callbacks.onNodePinToggle = (node) => {
    showToast(
      node.pinnedPos ? `已固定节点「${truncateText(node.label, 18)}」位置` : `已释放节点「${truncateText(node.label, 18)}」`,
      "info",
      2000
    );
    if (currentNode && currentNode.id === node.id) {
      updatePinButton(node);
    }
  };

  graph.callbacks.onCanvasClick = () => {
    closeNodeInspector();
  };

  graph.callbacks.onEdgeClick = (edge) => {
    if (edge.meta?.conversation_key) {
      hideTooltip();
      if (constellationData?.tier === "galaxy") {
        void ensureFullEventsLoaded("conversation_edge");
      }
      conversations.openEdge(edge);
      return;
    }
    if (edge.meta?.projected_conversation) {
      hideTooltip();
      if (constellationData?.tier === "galaxy") {
        void ensureFullEventsLoaded("conversation_edge");
      }
      const convId = String(edge.target || "").startsWith("conversation:")
        ? edge.target
        : String(edge.source || "").startsWith("conversation:")
          ? edge.source
          : null;
      if (convId) jumpToNode(convId);
      return;
    }
    if (edge.kind === "episode_thread") {
      hideTooltip();
      episodes.openEdge(edge);
      return;
    }
    if (edge.kind === "duplicate" && edge.meta?.duplicate_fact_id && edge.meta?.canonical_fact_id) {
      if (typeof onOpenSupersede === "function") {
        onOpenSupersede(edge.meta.duplicate_fact_id, edge.meta.canonical_fact_id);
      }
    }
  };

  if (dialogueToggleBtn) {
    dialogueToggleBtn.addEventListener("click", () => {
      if (window.innerWidth <= 760 && hudDock?.classList.contains("mobile-open")) {
        setMobileDockOpen(false);
      }
      if (constellationData?.tier === "galaxy") {
        void ensureFullEventsLoaded("dialogue_toggle");
      }
    });
  }

  /* ---------- Loading Constellation Data ---------- */

  function rememberLayout() {
    saveHudPrefs();
    const url = new URL(window.location.href);
    const layout = useTopics ? "topics" : "orbit";
    // Preserve hash routing and keep an explicit deep link in sync on refresh.
    if (url.searchParams.has("layout") && url.searchParams.get("layout") !== layout) {
      url.searchParams.set("layout", layout);
      window.history.replaceState(window.history.state, "", url);
    }
  }

  function setTierLoading(active) {
    const flag = Boolean(active);
    scaleStatus?.classList.toggle("is-loading-tier", flag);
    graphStatPill?.classList.toggle("is-loading-tier", flag);
  }

  function showScaleStatus(data) {
    if (!scaleStatus || !data) return;
    const count = data.nodes?.length || 0;
    const deferredEvents = Number(data.counts?.deferred_events) || 0;
    if (data.tier === "galaxy" && deferredEvents > 0) {
      scaleStatus.textContent = `总计 ${(count + deferredEvents).toLocaleString()} 个节点（${deferredEvents.toLocaleString()} 原话星尘缩放按需渲染）`;
      return;
    }
    const limited = Object.values(data.truncated || {}).some(Boolean);
    scaleStatus.textContent = `已载入 ${count.toLocaleString()} 个节点${limited ? " · 部分图层限量" : ""}`;
  }

  function buildBaseQuery(scaleParams) {
    const query = {
      include_superseded: String(scaleParams.include_superseded),
      compact_events: "true",
      include_topics: "true",
      include_knowledge: "true",
    };
    if (scaleParams.mode === "custom") {
      for (const key of SCALE_KEYS) {
        if (scaleParams[key]) query[key] = scaleParams[key];
      }
    }
    return query;
  }

  function routeTargetsEvent() {
    try {
      const rawHash = decodeURIComponent(String(window.location?.hash || ""));
      if (/^#\/node\/event:/i.test(rawHash)) return true;
    } catch {
      // Ignore malformed URI sequences
    }
    return Boolean(
      currentNode?.id?.startsWith("event:") ||
        graph.selectedId?.startsWith("event:")
    );
  }

  async function applyGraphData(data, opts) {
    if (typeof graph.setDataAsync === "function") {
      return await graph.setDataAsync(data, opts);
    }
    graph.setData(data, opts);
    return true;
  }

  function patchConstellationWithCheckup(data, checkup) {
    if (!data || !checkup || typeof checkup !== "object") return;
    const { issuesByNode, duplicatePairs, duplicateEdgeSpecs } = extractCheckupOverlay(checkup);

    data.checkup_pending = false;
    data.checkup_failed = false;
    data.health_score = checkup.health_score ?? null;
    data.health_status = checkup.status || "healthy";
    data.summary_counts = checkup.summary_counts || {};
    data.duplicate_pairs = duplicatePairs;

    const nodeIds = new Set();
    let issueNodes = 0;
    for (const node of data.nodes || []) {
      if (!node || !node.id) continue;
      nodeIds.add(node.id);
      const kept = Array.isArray(node.issues) && node.issues.length > 0
        ? node.issues.filter((iss) => !CHECKUP_CHECK_IDS.has(iss?.check))
        : [];
      const incoming = issuesByNode.get(node.id);
      if (incoming?.length) {
        const room = Math.max(0, 8 - kept.length);
        node.issues = room > 0 ? kept.concat(incoming.slice(0, room)) : kept;
      } else {
        node.issues = kept;
      }
      if (node.issues.length > 0) {
        issueNodes += 1;
      }
    }

    const baseEdges = Array.isArray(data.edges)
      ? data.edges.filter((e) => !(e && e.kind === "duplicate" && e.xray_only))
      : [];
    for (const spec of duplicateEdgeSpecs) {
      if (!nodeIds.has(spec.source) || !nodeIds.has(spec.target)) continue;
      baseEdges.push({ ...spec });
    }
    data.edges = baseEdges;
    if (!data.counts || typeof data.counts !== "object") data.counts = {};
    data.counts.edges = baseEdges.length;
    data.counts.issue_nodes = issueNodes;
    data.counts.duplicate_pairs = duplicatePairs.length;
  }

  function applyHealthUI(data) {
    if (!data) return;
    const score = data.health_score;
    if (score !== null && score !== undefined) {
      if (typeof onHealthUpdate === "function") {
        onHealthUpdate({
          health_score: score,
          status: data.health_status,
        });
      }
      if (xrayScoreText) {
        xrayScoreText.textContent = `${score}分`;
      }
    }
    updateXrayBanner();
  }

  async function runBackgroundCheckup(req, loadGen, delayMs) {
    try {
      if (delayMs > 0) {
        await new Promise((resolve) => window.setTimeout(resolve, delayMs));
        if (req.isStale() || loadGen !== activeLoadGen) return;
      }
      const checkup = await api.get("/api/checkup", null, {
        signal: req.signal,
        timeoutMs: 120000,
      });
      if (req.isStale() || loadGen !== activeLoadGen || !constellationData) return;

      lastCheckupReport = checkup;
      patchConstellationWithCheckup(constellationData, checkup);
      graph.applyCheckupOverlay?.(checkup);
      applyHealthUI(constellationData);
      respectSelectionFilters();
      updateGraphStats();
      if (currentNode) {
        const refreshed = graph.nodeById.get(currentNode.id);
        if (refreshed) openNodeInspector(refreshed);
      }
      if (!fullUpgradePromise) setTierLoading(false);
      showScaleStatus(constellationData);
    } catch (err) {
      if (req.isStale() || loadGen !== activeLoadGen || isAbortError(err)) return;
      if (!fullUpgradePromise) setTierLoading(false);
      if (constellationData) {
        constellationData.checkup_pending = false;
        constellationData.checkup_failed = true;
        updateXrayBanner();
        showScaleStatus(constellationData);
      }
      showToast(`后台健康体检暂未完成：${err?.message || "请稍后重试"}`, "info", 2600);
    }
  }

  function ensureFullEventsLoaded(reason = "lod") {
    if (constellationData?.tier !== "galaxy") {
      return Promise.resolve(constellationData);
    }
    if (fullUpgradePromise) {
      return fullUpgradePromise;
    }
    const myLoadGen = activeLoadGen;
    const upgradeReq = fullUpgradeReq.begin();
    const scaleParams = sanitizeGraphScale(graphScale);
    const fullQuery = {
      ...buildBaseQuery(scaleParams),
      tier: "full",
      include_checkup: "false",
    };

    const task = (async () => {
      setTierLoading(true);
      if (scaleStatus) {
        scaleStatus.textContent = "正在按需唤醒原话星尘…";
      }
      try {
        const fullData = await api.get("/api/graph/constellation", fullQuery, {
          signal: upgradeReq.signal,
          timeoutMs: 120000,
        });
        if (
          upgradeReq.isStale() ||
          myLoadGen !== activeLoadGen ||
          constellationData?.tier !== "galaxy"
        ) {
          return null;
        }

        const prevData = constellationData;
        if (lastCheckupReport) {
          patchConstellationWithCheckup(fullData, lastCheckupReport);
        } else if (prevData) {
          fullData.checkup_pending = prevData.checkup_pending;
          fullData.checkup_failed = prevData.checkup_failed;
          if (prevData.health_score !== null && prevData.health_score !== undefined) {
            fullData.health_score = prevData.health_score;
            fullData.health_status = prevData.health_status;
          }
        }

        constellationData = fullData;
        syncViewportInsets();
        const applied = await applyGraphData(fullData, {
          preservePositions: true,
          topics: useTopics,
          progressiveStage: "moons",
        });
        if (upgradeReq.isStale() || myLoadGen !== activeLoadGen || applied === false) {
          return null;
        }

        if (lastCheckupReport) {
          graph.applyCheckupOverlay?.(lastCheckupReport);
          applyHealthUI(fullData);
        } else {
          updateXrayBanner();
        }
        if (lastSearchResponse) {
          graph.setSearchOverlay(lastSearchResponse, { fly: false });
        }
        conversations.update(fullData.conversations, asOfTs);
        episodes.update(fullData.episode_threads, asOfTs);
        dialogues.update(fullData.dialogue_turns, asOfTs);
        graph.invalidateScene?.();
        renderLayerFilters();
        syncTimelineBounds();
        updateGraphStats();
        showScaleStatus(fullData);

        if (currentNode) {
          const refreshed = graph.nodeById.get(currentNode.id);
          if (refreshed) {
            if (currentNode.external) graph.selectNode(refreshed.id, { fly: false });
            else openNodeInspector(refreshed);
          }
        }
        return fullData;
      } catch (err) {
        if (upgradeReq.isStale() || myLoadGen !== activeLoadGen || isAbortError(err)) {
          return null;
        }
        if (constellationData) showScaleStatus(constellationData);
        if (reason !== "zoom") {
          showToast(`原话层按需唤醒失败：${err?.message || "请稍后重试"}`, "error");
        }
        return null;
      } finally {
        if (fullUpgradePromise === task) {
          fullUpgradePromise = null;
        }
        if (myLoadGen === activeLoadGen && !loadInFlight && !constellationData?.checkup_pending) {
          setTierLoading(false);
        }
      }
    })();

    fullUpgradePromise = task;
    return task;
  }

  function chooseTopics(enabled, key = null) {
    if (enabled && loadingTopics) return;
    cancelLensFitTimer();
    if (loadingTopics) {
      // NEVER cancel an in-flight Stage-2 `full` upgrade (or Stage-1 fetch that already
      // requests topic_map) just to toggle layout — switch target layout cleanly instead.
      loadingTopics = false;
      topicHud.busy(false);
      syncViewModeChrome();
      if (!constellationData && !loadInFlight) {
        useTopics = false;
        load({ preservePositions: false });
        return;
      }
      if (constellationData && !stage2InFlight && !loadInFlight) {
        setTierLoading(false);
        showScaleStatus(constellationData);
      }
    }
    useTopics = enabled;
    if (enabled && !constellationData?.topic_map && !graph.atlas.index) {
      if (!loadInFlight) {
        load({ preservePositions: true, silent: true });
      }
      return;
    }
    if (!constellationData && loadInFlight) {
      // Stage-1 fetch is still in flight; it reads live `useTopics` upon arrival.
      return;
    }
    if (enabled && !graph.atlas.index) {
      useTopics = false;
      showToast("当前窗口没有可用于分组的有效事实向量", "info");
      return;
    }
    const layoutChanged = graph.atlas.enabled !== enabled;
    const focusChanged = (graph.atlas.focus?.key || null) !== key;
    if (!layoutChanged && !focusChanged) {
      if (constellationData?.tier === "core" && !loadInFlight) {
        void load({ preservePositions: true, silent: true, startAtFull: true });
      } else if (enabled && constellationData?.tier === "galaxy") {
        void ensureFullEventsLoaded("topics");
      }
      return;
    }
    graph.clearSelection();
    closeNodeInspector();
    hideTooltip();
    if (key) clearSpotlight();
    graph.setTopicView(enabled, key);
    updateGraphStats();
    renderTimelineDensity();
    fitToView(false);
    rememberLayout();
    if (constellationData?.tier === "core" && !loadInFlight) {
      void load({ preservePositions: true, silent: true, startAtFull: true });
    } else if (enabled && constellationData?.tier === "galaxy") {
      void ensureFullEventsLoaded("topics");
    }
  }

  async function load({
    preservePositions = true,
    silent = false,
    forceRefresh = false,
    startAtFull = false,
  } = {}) {
    stopPlayback();
    fullUpgradeReq.cancel();
    fullUpgradePromise = null;
    activeLoadGen += 1;
    const myLoadGen = activeLoadGen;
    if (forceRefresh || !preservePositions) {
      lastCheckupReport = null;
    }
    const req = constellationReq.begin();
    loadInFlight = true;
    stage2InFlight = false;
    // A complete map is a better placeholder than throwing the conversation
    // layer away on every refresh. Keep its positions until the new frame arrives.
    const isResumeFull = Boolean(startAtFull && constellationData?.tier === "core");
    const refreshing =
      preservePositions &&
      (constellationData?.tier === "full" || constellationData?.tier === "galaxy");
    const scaleParams = sanitizeGraphScale(graphScale);
    const wantImmediateFull = Boolean(
      (scaleParams.mode === "custom" && scaleParams.max_events) || routeTargetsEvent()
    );
    const stage2Tier = wantImmediateFull ? "full" : "galaxy";
    const refreshTier =
      constellationData?.tier === "full" || wantImmediateFull ? "full" : "galaxy";
    const stage1Tier = refreshing
      ? refreshTier
      : stage2Tier === "galaxy"
        ? "galaxy"
        : "core";
    const baseQuery = buildBaseQuery(scaleParams);
    loadingTopics = !isResumeFull && useTopics && !graph.atlas.enabled && !graph.atlas.index;
    orbitLoading = !isResumeFull && !useTopics && !constellationData?.topic_map;
    topicHud.busy(loadingTopics);
    syncViewModeChrome();
    setTierLoading(true);
    if (scaleStatus) {
      scaleStatus.textContent = isResumeFull
        ? stage2Tier === "full"
          ? "第 2/3 层 · 核心星系已就绪，正在渐进载入原话星尘…"
          : "第 2/3 层 · 核心星系已就绪，正在载入星系全貌…"
        : refreshing
          ? "同步星图中…"
          : stage1Tier === "galaxy"
            ? "正在点亮星系全貌…"
            : "正在点亮核心星系…";
    }

    let stage1Rendered = isResumeFull;
    let coreData = constellationData;
    let coreNodeCount = Array.isArray(coreData?.nodes) ? coreData.nodes.length : 0;
    try {
      // Stage 1: Load Galaxy LOD directly on default open (avoids redundant core -> galaxy double-layout),
      // or Core Galaxy first when an immediate full archive with raw events was explicitly requested.
      if (!isResumeFull) {
        const coreQuery = {
          ...baseQuery,
          tier: stage1Tier,
          include_checkup: "false",
          ...(forceRefresh ? { refresh: "1" } : {}),
        };
        coreData = await api.get("/api/graph/constellation", coreQuery, {
          signal: req.signal,
          timeoutMs: refreshing ? 120000 : stage1Tier === "galaxy" ? 90000 : 60000,
        });
        if (req.isStale() || myLoadGen !== activeLoadGen) return null;

        coreNodeCount = Array.isArray(coreData?.nodes) ? coreData.nodes.length : 0;
        const prevAtlasEnabled = graph.atlas.enabled;
        constellationData = coreData;
        syncViewportInsets();
        const applied1 = await applyGraphData(coreData, {
          preservePositions,
          topics: useTopics,
          progressiveStage: refreshing ? "refresh" : null,
        });
        if (req.isStale() || myLoadGen !== activeLoadGen || applied1 === false) return null;
        stage1Rendered = true;
        // Clear Topic busy indicator immediately once Stage 1 populates graph.atlas.index
        if (graph.atlas.index) {
          loadingTopics = false;
          topicHud.busy(false);
          syncViewModeChrome();
        }
        if (coreData?.topic_map || graph.atlas.index) {
          orbitLoading = false;
        }
        if (coreNodeCount > 0) {
          hideGraphStateCard();
        }
        renderLayerFilters();
        updateGraphStats();
        updateXrayBanner();
        if (
          coreNodeCount > 0 &&
          (graph.atlas.enabled !== prevAtlasEnabled || (!silent && !preservePositions))
        ) {
          fitToView(false);
        }
      }

      // Stage 2: Galaxy Constellation (default LOD) or Full Constellation (when explicitly requested)
      let fullData = coreData;
      if (isResumeFull || coreData?.tier === "core") {
        stage2InFlight = true;
        if (scaleStatus) {
          scaleStatus.textContent =
            stage2Tier === "full"
              ? "第 2/3 层 · 核心星系已就绪，正在渐进载入原话星尘…"
              : "第 2/3 层 · 核心星系已就绪，正在载入星系全貌…";
        }
        const fullQuery = {
          ...baseQuery,
          tier: stage2Tier,
          include_checkup: "false",
          ...(forceRefresh ? { refresh: "1" } : {}),
        };
        fullData = await api.get("/api/graph/constellation", fullQuery, {
          signal: req.signal,
          timeoutMs: 120000, // Full archives can outlast the ordinary GET timeout on a remote link.
        });
        if (req.isStale() || myLoadGen !== activeLoadGen) return null;

        stage2InFlight = false;
        const prevAtlasEnabled2 = graph.atlas.enabled;
        constellationData = fullData;
        syncViewportInsets();
        const applied2 = await applyGraphData(fullData, {
          preservePositions: true,
          topics: useTopics,
          progressiveStage: "moons",
        });
        if (req.isStale() || myLoadGen !== activeLoadGen || applied2 === false) return null;
        if (graph.atlas.enabled !== prevAtlasEnabled2) {
          fitToView(false);
        }
      }

      if (useTopics && !graph.atlas.enabled) {
        useTopics = false;
        showToast("当前窗口没有可用于分组的有效事实向量，已显示星系", "info");
      }
      loadInFlight = false;
      stage2InFlight = false;
      loadingTopics = false;
      orbitLoading = false;
      topicHud.busy(false);
      syncViewModeChrome();
      rememberLayout();
      if (lastSearchResponse) graph.setSearchOverlay(lastSearchResponse, { fly: false });
      conversations.update(fullData.conversations, asOfTs);
      episodes.update(fullData.episode_threads, asOfTs);
      dialogues.update(fullData.dialogue_turns, asOfTs);
      graph.invalidateScene?.();
      const totalNodes = Array.isArray(fullData?.nodes) ? fullData.nodes.length : 0;
      if (totalNodes === 0) {
        showGraphEmptyCard();
      } else {
        hideGraphStateCard();
      }
      renderLayerFilters();
      syncTimelineBounds();
      updateGraphStats();

      onGraphReady?.();

      // If a node is currently selected, refresh its inspector card with fresh data
      if (currentNode) {
        const refreshed = graph.nodeById.get(currentNode.id);
        if (refreshed) {
          if (currentNode.external) graph.selectNode(refreshed.id, { fly: false });
          else openNodeInspector(refreshed);
        } else if (currentNode.kind === "event") {
          openNodeInspector({ ...currentNode, external: true });
        } else {
          closeNodeInspector();
        }
      }
      if (!silent && !preservePositions && coreNodeCount === 0 && totalNodes > 0) {
        fitToView(false);
      }

      // Stage 3: Health Checkup & X-Ray Overlay (inline if present, else non-blocking background)
      const hasInlineHealth =
        fullData?.checkup_pending !== true &&
        fullData?.health_score !== null &&
        fullData?.health_score !== undefined;

      if (hasInlineHealth) {
        applyHealthUI(fullData);
        setTierLoading(false);
        showScaleStatus(fullData);
      } else {
        updateXrayBanner();
        if (scaleStatus) {
          scaleStatus.textContent = "第 3/3 层 · 星图已载入，后台同步健康体检…";
        }
        const yieldMs = forceRefresh || xrayActive || activeLens === "issues" ? 0 : 950;
        void runBackgroundCheckup(req, myLoadGen, yieldMs);
      }

      return fullData;
    } catch (err) {
      if (req.isStale() || myLoadGen !== activeLoadGen || isAbortError(err)) return null;
      loadInFlight = false;
      stage2InFlight = false;
      loadingTopics = false;
      orbitLoading = false;
      useTopics = graph.atlas.enabled;
      topicHud.busy(false);
      syncViewModeChrome();
      setTierLoading(false);
      if (refreshing && constellationData) {
        if (scaleStatus) scaleStatus.textContent = "同步失败，仍在显示上次的星图";
        showToast("星图同步失败，已保留当前视图", "error");
        return constellationData;
      }
      if (stage1Rendered && constellationData) {
        if (scaleStatus) scaleStatus.textContent = "原话层加载失败，已保留核心星系";
        showToast(`完整星图加载失败：${err.message}`, "error");
        return constellationData;
      }
      if (scaleStatus) scaleStatus.textContent = "加载失败，请刷新重试";
      showToast(`星图加载失败：${err.message}`, "error");
      showGraphErrorCard(err?.message);
      return null;
    }
  }

  function updateGraphStats({ skipNebulaRefresh = false } = {}) {
    if (!constellationData) return;
    topicHud.update();
    syncViewModeChrome();
    if (!skipNebulaRefresh && !is3DActive()) nebulaLabels.refresh();
    const vis = graph.getVisibleCounts({ legend: Boolean(skyLegend && !is3DActive()) });
    updateLegend?.(is3DActive() ? view3d.kindCounts : vis.kindCounts);
    if (skyLegend) previewKind(legendKind);
    if (graphStatPill) {
      if (constellationData.tier === "core") {
        graphStatPill.textContent = `${vis.nodes} 核心节点 · 载入原话中`;
      } else {
        graphStatPill.textContent = `${vis.nodes.toLocaleString("zh-CN")} 节点 · ${vis.edges.toLocaleString("zh-CN")} 条关联`;
      }
    }
    if (timelineCount) {
      if (asOfTs === null) {
        const loaded = (is3DActive() ? view3d.getStats?.().nodeCount : vis.loaded) ?? vis.nodes;
        timelineCount.textContent = "已载入 " + loaded.toLocaleString("zh-CN");
        timelineCount.title = `当前筛选下已载入 ${loaded} 个节点`;
      } else {
        const shortExtra = vis.historical > 0 ? ` · 旧${vis.historical}` : "";
        const fullExtra = vis.historical > 0 ? ` · 重现历史 ${vis.historical}` : "";
        timelineCount.textContent = `${vis.nodes} 节点${shortExtra}`;
        timelineCount.title = `${vis.nodes} 节点${fullExtra}`;
      }
    }
  }

  /* ---------- Binary Core Detection Helper ---------- */

  function isBinaryCoreNode(node) {
    if (!node || node.kind !== "entity") return false;
    const coreIds = graph.galaxyState?.core?.coreIds || graph.coreIds;
    if (coreIds?.size) return coreIds.has(node.id);
    return resolveBinaryCore(graph.nodes || []).coreIds.has(node.id);
  }

  /* ---------- Hover Tooltip ---------- */

  function hideTooltip() {
    tooltipCache = null;
    if (tooltipEl && !tooltipEl.hidden) {
      tooltipEl.hidden = true;
      clear(tooltipEl);
    }
  }

  function formatTooltipSubtitle(metaLabel, subtitle) {
    const label = String(metaLabel || "").trim();
    const sub = String(subtitle || "").trim();
    if (!sub || sub === label) return label;
    if (label && (sub.startsWith(`${label} ·`) || sub.startsWith(`${label}·`))) {
      return sub;
    }
    return label ? `${label} · ${sub}` : sub;
  }

  function dedupeIssues(issues) {
    if (!Array.isArray(issues) || issues.length === 0) return [];
    const seen = new Set();
    const out = [];
    for (const iss of issues) {
      if (!iss) continue;
      const key = [
        iss.check || "",
        iss.label || "",
        iss.detail || "",
        iss.duplicate_fact_id || "",
        iss.canonical_fact_id || "",
      ].join("|");
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(iss);
    }
    return out;
  }

  function populateTooltip(node, edge) {
    clear(tooltipEl);
    if (edge?.meta?.conversation_key) {
      tooltipEl.append(el("strong", { text: edge.relation }),
        el("div", { className: "tooltip-body", text: "点击查看会话原话" }));
    } else if (edge?.kind === "episode_thread") {
      tooltipEl.append(
        el("strong", { text: edge.directed ? "原始步骤可核对" : "同一会话，顺序待确认" }),
        el("div", { className: "tooltip-body",
          text: `点击查看会话原话 · ${graph.visibleThreadIds(edge).length} 个会话` })
      );
    } else if (edge && edge.kind === "duplicate") {
      tooltipEl.appendChild(
        el(
          "div",
          { className: "tooltip-header" },
          el("span", { className: "kind-dot", style: { background: "var(--edge-duplicate)" } }),
          el("strong", { text: `重复事实告警 · ${edge.relation}` })
        )
      );
      tooltipEl.appendChild(
        el("div", {
          className: "tooltip-body",
          text: `点击这条连线即可预览安全的双时态合并（不删除 Layer 0 原话）`,
        })
      );
    } else if (edge && edge.kind === "knowledge_memory") {
      tooltipEl.appendChild(
        el(
          "div",
          { className: "tooltip-header" },
          el("span", { className: "kind-dot", style: { background: "var(--kind-knowledge-doc, #38bdf8)" } }),
          el("strong", { text: `记忆关联 · ${formatKnowledgeMemoryRelation(edge)}` })
        )
      );
      tooltipEl.appendChild(
        el("div", {
          className: "tooltip-body",
          text: "Zone K 知识星环与记忆节点关联，点击任一端点可在右侧面板双向跳转",
        })
      );
    } else if (node) {
      const meta = KIND_META[node.kind] || KIND_META.fact;
      const hit = graph.searchHits.get(node.id);
      const temporal = graph.getNodeTemporalState(node);
      const isCore = isBinaryCoreNode(node);
      const isKnowledge = isKnowledgeNode(node);
      const km = node.meta || {};
      const originMeta = isKnowledge ? KNOWLEDGE_ORIGIN_META[km.origin] || null : null;
      const modMeta = isKnowledge ? KNOWLEDGE_MODALITY_META[km.modality] || null : null;
      const modLabel = modMeta ? modMeta.label : isKnowledge ? km.modality || "" : "";
      const hasSelfPub = node.kind === "self_fact" && selfHasPublicLens(node);
      const isSelfWorldLens = hasSelfPub && activeDomain === "world";
      const pubSum = hasSelfPub ? selfPublicSummary(node) : "";
      tooltipEl.appendChild(
        el(
          "div",
          { className: "tooltip-header" },
          !isCore ? nodeIcon(node) : el("span", {
            className: "kind-dot", style: { background: isSelfWorldLens ? KIND_META.public_experience.color : meta.color },
          }),
          el("strong", { text: truncateText(node.label, 30) }),
          isCore ? badge("双生视界核心", "badge-binary-core") : null,
          isKnowledge ? badge("Zone K", "kv-badge-zone") : null,
          isSelfWorldLens
            ? badge("Zone 0 公开切面", "badge-ok")
            : node.kind === "self_fact"
              ? badge(
                  node.visibility_tier === "self_social" ? "场域社交" : "个人阅历",
                  node.visibility_tier === "self_social" ? "badge-self-social" : "badge-self-personal"
                )
              : null,
          node.kind === "self_fact" && hasSelfPub && !isSelfWorldLens
            ? badge("🌐 可公开", "badge-ok")
            : null,
          node.kind === "public_experience" ? badge("Zone 0", "badge-ok") : null,
          node.kind === "session" ? badge(sessionKindTag(node), "badge-info") : null,
          node.kind === "session" && node.archived_owner_legacy ? badge("归档", "badge-warn") : null,
          originMeta ? badge(originMeta.label, originMeta.cls) : null,
          isKnowledge && modLabel ? badge(String(modLabel).toUpperCase(), modMeta?.cls || "badge-mono") : null,
          hit ? badge(`#${hit.rank}`, "badge-accent") : null,
          temporal.historicalActive ? badge("历史有效", "badge-ok") : null,
          temporal.supersededGhost ? badge("已过时", "badge-error") : null
        )
      );
      let subText = isSelfWorldLens
        ? "公共世界 (Zone 0) · 对外公开切面"
        : formatTooltipSubtitle(meta.label, node.subtitle);
      if (isKnowledge) {
        const catMeta = KNOWLEDGE_CATEGORY_META[km.category];
        const catText = catMeta ? catMeta.label : km.category || "知识条目";
        const chunks = Number(km.chunk_count || 0);
        subText = `Zone K 知识星环 · ${catText}${chunks > 0 ? ` · ${chunks} 切片` : ""}`;
      }
      tooltipEl.appendChild(el("div", { className: "tooltip-sub", text: subText }));
      const previewTxt = isSelfWorldLens
        ? pubSum || node.preview || ""
        : isKnowledge
          ? node.text || node.preview || km.summary || ""
          : node.preview;
      if (previewTxt && !partialEpisode(node)) {
        tooltipEl.appendChild(
          el("div", { className: "tooltip-body", text: truncateText(previewTxt, 96) })
        );
      }
      const uniqueIssues = dedupeIssues(node.issues);
      if (uniqueIssues.length > 0) {
        const seenLabels = new Set();
        const tooltipBadges = [];
        for (const iss of uniqueIssues) {
          const lbl = String(iss.label || "").trim();
          if (!lbl || seenLabels.has(lbl)) continue;
          seenLabels.add(lbl);
          tooltipBadges.push(badge(`! ${lbl}`, "badge-warn"));
          if (tooltipBadges.length >= 2) break;
        }
        if (tooltipBadges.length > 0) {
          tooltipEl.appendChild(el("div", { className: "tooltip-issues" }, ...tooltipBadges));
        }
      }
    }
  }

  function renderTooltip(node, edgeOrX, sxOrY, syArg) {
    if (!tooltipEl) return;
    let edge = edgeOrX;
    let sx = sxOrY;
    let sy = syArg;
    if (typeof edgeOrX === "number" && typeof sxOrY === "number" && syArg === undefined) {
      edge = null;
      sx = edgeOrX;
      sy = sxOrY;
    }
    const inset = graph.viewportInsets;
    const viewW = graph.width > 1 ? graph.width : window.innerWidth;
    const viewH = graph.height > 1 ? graph.height : window.innerHeight;
    if ((!node && !edge) || (spotlightTray && !spotlightTray.hidden) ||
        sx < inset.left || sx > viewW - inset.right || sy < inset.top || sy > viewH - inset.bottom ||
        (currentNode && viewW <= 760)) {
      hideTooltip();
      return;
    }

    // Keep just the visible tooltip. A data reload replaces the target object;
    // checkup, time travel and search can change badges on that same object.
    const target = edge || node;
    const visibility = graph._visibilityRev;
    const search = graph._searchVersion;
    const theme = document.documentElement.dataset.theme;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const prev = tooltipCache;
    if (!prev || prev.target !== target || prev.visibility !== visibility ||
        prev.search !== search || prev.domain !== activeDomain || prev.time !== asOfTs ||
        prev.theme !== theme || prev.vw !== vw || prev.vh !== vh || prev.dpr !== window.devicePixelRatio) {
      populateTooltip(node, edge);
      tooltipEl.hidden = false;
      // Measure from a fixed origin so the cursor's position cannot change
      // the shrink-to-fit width. Movement only changes the composited offset.
      tooltipEl.style.left = "0px";
      tooltipEl.style.top = "0px";
      const { width, height } = tooltipEl.getBoundingClientRect();
      tooltipCache = { target, visibility, search, domain: activeDomain, time: asOfTs,
        theme, vw, vh, dpr: window.devicePixelRatio, width, height };
    }
    const rect = tooltipCache;
    const pad = 16;
    const minLeft = Math.max(pad, window.innerWidth > 760 && hudDockRight > 0 ? hudDockRight + 10 : pad);
    const minTop = Math.max(pad, hudTopBottom + 8);
    let left = sx + 18;
    let top = sy + 16;
    if (left + rect.width + pad > vw) left = sx - rect.width - 18;
    left = Math.max(minLeft, Math.min(left, Math.max(minLeft, vw - rect.width - pad)));
    if (top + rect.height + pad > vh) top = sy - rect.height - 16;
    top = Math.max(minTop, Math.min(top, Math.max(minTop, vh - rect.height - pad)));
    const dpr = rect.dpr || 1;
    const x = Math.round(left * dpr) / dpr;
    const y = Math.round(top * dpr) / dpr;
    tooltipEl.style.transform = `translate3d(${x}px, ${y}px, 0)`;
  }

  /* ---------- Left Layer Filter Rail & Lens Presets ---------- */

  function renderLayerFilters() {
    if (!filterListEl || !constellationData) return;
    renderTimelineDensity();
    clear(filterListEl);
    const byKind = { ...(constellationData.counts?.by_kind || {}) };
    let foldedPublicCount = 0;
    if (Array.isArray(graph.nodes) && graph.nodes.length > 0) {
      const liveCounts = {};
      for (const n of graph.nodes) {
        if (n?.kind) liveCounts[n.kind] = (liveCounts[n.kind] || 0) + 1;
        if (n?.kind === "self_fact" && selfHasPublicLens(n)) foldedPublicCount += 1;
      }
      for (const kk of ["knowledge_card", "knowledge_doc"]) {
        if (byKind[kk] === undefined && liveCounts[kk] !== undefined) {
          byKind[kk] = liveCounts[kk];
        }
      }
    } else if (Number.isFinite(constellationData.stats?.self_with_public_lens)) {
      foldedPublicCount = Number(constellationData.stats.self_with_public_lens) || 0;
    }

    let insertedKnowledgeHeader = false;
    for (const kind of ALL_KINDS) {
      const isKnowledgeKind = kind === "knowledge_card" || kind === "knowledge_doc";
      if (isKnowledgeKind && !insertedKnowledgeHeader) {
        insertedKnowledgeHeader = true;
        filterListEl.appendChild(
          el("div", {
            className: "layer-section-label text-xs muted",
            text: "Zone K 知识星环",
          })
        );
      }
      const meta = KIND_META[kind];
      const deferredEvents =
        kind === "event" && constellationData.tier === "galaxy"
          ? Number(constellationData.counts?.deferred_events) || 0
          : 0;
      const count =
        kind === "public_experience"
          ? (byKind[kind] || 0) + foldedPublicCount
          : (byKind[kind] || 0) + deferredEvents;
      const isOn = visibleKinds.has(kind);
      const chip = el(
        "button",
        {
          type: "button",
          className: `layer-chip${isOn ? " active" : ""}`,
          "aria-pressed": String(isOn),
          title: `${meta.label} (${meta.desc})`,
          onClick: () => {
            let enablingEvents = false;
            if (visibleKinds.has(kind)) {
              if (visibleKinds.size === 1) {
                showToast("至少保留一个可见层级", "info", 1800);
                return;
              }
              visibleKinds.delete(kind);
              if (isKnowledgeKind) savedKnowledgeKinds.delete(kind);
            } else {
              visibleKinds.add(kind);
              if (isKnowledgeKind) savedKnowledgeKinds.add(kind);
              if (kind === "event") enablingEvents = true;
            }
            activeLens = "custom";
            activeDomain = inferDomainFromKinds(visibleKinds);
            syncLensButtons();
            syncDomainButtons();
            graph.setOnlyIssues(false);
            graph.setDomainView?.(activeDomain);
            graph.setVisibleKinds(visibleKinds);
            respectSelectionFilters();
            saveHudPrefs();
            renderLayerFilters();
            updateGraphStats();
            if (enablingEvents && constellationData?.tier === "galaxy") {
              void ensureFullEventsLoaded("event_layer");
            }
          },
        },
        el("span", { className: "kind-dot sky-key", style: { background: meta.color } }, starIcon(kind)),
        el("span", { className: "layer-chip-name", text: meta.label }),
        el("span", { className: "layer-chip-count mono", text: String(count) })
      );
      filterListEl.appendChild(chip);
    }
  }

  function syncLensButtons() {
    for (const btn of lensBtns) {
      const isActive = btn.dataset.lens === activeLens;
      btn.classList.toggle("active", isActive);
      btn.setAttribute("aria-pressed", String(isActive));
    }
  }

  function applyLens(lens) {
    activeLens = lens;
    syncLensButtons();
    if (lens === "all") {
      visibleKinds = new Set(ALL_KINDS);
      savedKnowledgeKinds = new Set(ZONE_K_KINDS);
      activeDomain = "all";
      graph.setOnlyIssues(false);
      graph.setDomainView?.(activeDomain);
      graph.setVisibleKinds(visibleKinds);
    } else if (lens === "kg") {
      visibleKinds = new Set(["fact", "entity"]);
      activeDomain = "custom";
      graph.setOnlyIssues(false);
      graph.setDomainView?.(activeDomain);
      graph.setVisibleKinds(visibleKinds);
    } else if (lens === "issues") {
      visibleKinds = new Set(ALL_KINDS);
      activeDomain = "all";
      xrayActive = true;
      syncXrayUI();
      graph.setDomainView?.(activeDomain);
      graph.setVisibleKinds(visibleKinds);
      graph.setOnlyIssues(true);
    }
    syncDomainButtons();
    respectSelectionFilters();
    saveHudPrefs();
    renderLayerFilters();
    updateGraphStats();
    cancelLensFitTimer();
    lensFitTimer = window.setTimeout(() => {
      lensFitTimer = null;
      fitToView(true);
    }, 120);
  }

  function applyDomainFilter(domain) {
    const target = VALID_DOMAINS.includes(domain) ? domain : "all";
    activeDomain = target;
    const keptK = [...savedKnowledgeKinds].filter((k) => ALL_KINDS.includes(k));
    if (target === "all") {
      visibleKinds = new Set([
        ...OWNER_Z2_KINDS,
        "self_fact",
        "session",
        "public_experience",
        ...keptK,
      ]);
      activeLens = visibleKinds.size === ALL_KINDS.length ? "all" : "custom";
    } else if (target === "owner") {
      visibleKinds = new Set([...OWNER_Z2_KINDS, ...keptK]);
      activeLens = "custom";
    } else if (target === "self") {
      visibleKinds = new Set(["self_fact"]);
      activeLens = "custom";
    } else if (target === "sessions") {
      visibleKinds = new Set(["session"]);
      activeLens = "custom";
    } else if (target === "world") {
      visibleKinds = new Set(["public_experience"]);
      activeLens = "custom";
    }
    syncLensButtons();
    syncDomainButtons();
    graph.setOnlyIssues(false);
    graph.setDomainView?.(target);
    graph.setVisibleKinds(visibleKinds);
    respectSelectionFilters();
    saveHudPrefs();
    renderLayerFilters();
    updateGraphStats();
    cancelLensFitTimer();
    lensFitTimer = window.setTimeout(() => {
      lensFitTimer = null;
      fitToView(true);
    }, 120);
  }

  for (const btn of lensBtns) {
    btn.addEventListener("click", () => applyLens(btn.dataset.lens));
  }
  for (const btn of domainBtns) {
    btn.addEventListener("click", () => applyDomainFilter(btn.dataset.domain));
  }

  function setRailCollapsed(collapsed) {
    leftRail?.classList.toggle("collapsed", collapsed);
    leftRailToggle?.setAttribute("aria-expanded", String(!collapsed));
  }

  if (leftRailToggle && leftRail) {
    leftRailToggle.addEventListener("click", () => {
      if (window.innerWidth <= 760 && leftRail.classList.contains("mobile-open")) {
        leftRail.classList.remove("mobile-open");
        const camLayers = document.getElementById("cam-layers");
        if (camLayers) {
          camLayers.setAttribute("aria-expanded", "false");
          camLayers.classList.remove("active");
        }
        syncViewportInsets();
        return;
      }
      setRailCollapsed(!leftRail.classList.contains("collapsed"));
      saveHudPrefs();
      syncViewportInsets();
    });
  }

  /* ---------- Collapsible Graph Scale Controls ---------- */

  if (scaleToggle && scalePanel) {
    scaleToggle.addEventListener("click", () => {
      const opening = scalePanel.hidden;
      scalePanel.hidden = !opening;
      scaleToggle.setAttribute("aria-expanded", opening ? "true" : "false");
      if (scaleCaret) scaleCaret.textContent = opening ? "▲" : "▼";
      syncViewportInsets();
    });
  }

  function chooseScale(mode) {
    if (graphScale.mode === mode) return;
    graphScale.mode = mode;
    syncScaleControls();
    saveHudPrefs();
    if (SCALE_KEYS.some(key => graphScale[key])) scheduleScaleReload();
    syncViewportInsets();
  }

  scaleAll?.addEventListener("click", () => chooseScale("all"));
  scaleCustom?.addEventListener("click", () => chooseScale("custom"));

  for (const { key, input } of scaleControls) {
    if (!input) continue;
    input.addEventListener("input", () => {
      const value = input.valueAsNumber;
      const invalid = input.validity.badInput ||
        (input.value !== "" && (!Number.isSafeInteger(value) || value < 1));
      input.setCustomValidity(invalid ? "请输入正整数，或留空加载全部" : "");
      if (invalid || graphScale.mode !== "custom") return;
      if (input.value === "") delete graphScale[key];
      else graphScale[key] = value;
      saveHudPrefs();
      scheduleScaleReload();
    });
    input.addEventListener("change", () => input.reportValidity());
  }

  if (scaleIncludeSupersededCb) {
    scaleIncludeSupersededCb.addEventListener("change", () => {
      graphScale.include_superseded = scaleIncludeSupersededCb.checked;
      saveHudPrefs();
      scheduleScaleReload();
    });
  }
  if (scaleResetBtn) {
    scaleResetBtn.addEventListener("click", () => {
      if (scaleReloadTimer !== null) {
        window.clearTimeout(scaleReloadTimer);
        scaleReloadTimer = null;
      }
      graphScale = { ...DEFAULT_GRAPH_SCALE };
      syncScaleControls();
      saveHudPrefs();
      load({ preservePositions: true, silent: true });
    });
  }

  /* ---------- Checkup X-Ray Mode ---------- */

  function syncXrayUI() {
    if (xrayBtn) xrayBtn.classList.toggle("active", xrayActive);
    if (hudSlimXrayBtn) hudSlimXrayBtn.classList.toggle("active", xrayActive);
    graph.setXrayMode(xrayActive);
    updateXrayBanner();
    syncViewportInsets();
    updateGraphStats();
  }

  function updateXrayBanner() {
    if (!xrayBanner || !xrayBannerText) return;
    if (!xrayActive || !constellationData) {
      xrayBanner.hidden = true;
      return;
    }
    if (
      constellationData.checkup_pending ||
      constellationData.health_score === null ||
      constellationData.health_score === undefined
    ) {
      xrayBannerText.textContent = constellationData.checkup_failed
        ? "体检透视已开启：后台健康体检暂未完成，可点击刷新重试"
        : "体检透视已开启：正在后台同步健康分与重复事实告警…";
      xrayBanner.hidden = false;
      return;
    }
    const issNodes = constellationData.counts?.issue_nodes ?? 0;
    const dupPairs = constellationData.counts?.duplicate_pairs ?? 0;
    xrayBannerText.textContent =
      `体检透视已开启：健康分 ${constellationData.health_score} · ` +
      `异常节点 ${issNodes} 个 · 重复事实连线 ${dupPairs} 组（点击橙色「重复」连线可直接 Dry-Run 合并）`;
    xrayBanner.hidden = false;
  }

  if (xrayBtn) {
    xrayBtn.addEventListener("click", () => {
      xrayActive = !xrayActive;
      if (!xrayActive && activeLens === "issues") {
        applyLens("all");
      }
      syncXrayUI();
      saveHudPrefs();
    });
  }

  if (xrayOpenCheckupBtn) {
    xrayOpenCheckupBtn.addEventListener("click", () => {
      if (typeof onOpenOverlay === "function") onOpenOverlay("checkup");
    });
  }

  /* ---------- Spotlight Semantic Search on the Live Starfield ---------- */

  function showSearchTray(open) {
    if (!spotlightTray || spotlightTray.hidden === !open) return;
    if (open && window.innerWidth <= 760 && hudDock?.classList.contains("mobile-open")) {
      setMobileDockOpen(false);
    }
    spotlightTray.hidden = !open;
    syncViewportInsets();
  }

  async function runSpotlightSearch(query) {
    dialogues.closeBrowser();
    const q = String(query || "").trim();
    lastSearchQuery = q;
    if (!q) {
      clearSpotlight();
      return;
    }
    if (graph.atlas.focus) chooseTopics(true);
    if (spotlightClearBtn) spotlightClearBtn.hidden = false;

    const mySeq = ++searchSeq;
    if (spotlightSubmitBtn) spotlightSubmitBtn.disabled = true;

    try {
      const payload = {
        query: q,
        top_k: 10,
        layers: RECALL_LAYERS,
        include_superseded: false,
        enable_fts: true,
        enable_vector: true,
        enable_graph: true,
        enable_recency: true,
        expand_hops: 1,
      };
      if (asOfTs !== null) {
        payload.as_of = asOfTs;
      }
      const res = await api.post("/api/debug/search", payload);
      if (mySeq !== searchSeq) return;
      lastSearchResponse = res;
      // Ensure matched layers are visible on the graph
      const layerToKind = {
        facts: "fact",
        episodes: "episode",
        events: "event",
        notebook: "notebook",
        notes: "note",
      };
      let changedKinds = false;
      for (const r of res.results || []) {
        const k = layerToKind[r.layer];
        if (k && !visibleKinds.has(k)) {
          visibleKinds.add(k);
          changedKinds = true;
        }
      }
      if (changedKinds) {
        graph.setVisibleKinds(visibleKinds);
        renderLayerFilters();
        updateGraphStats();
      }

      if (currentNode) {
        graph.clearSelection();
        closeNodeInspector();
      }
      renderSpotlightTray(res);
      graph.setSearchOverlay(res);
      if (is3DActive()) {
        const first = (res.results || [])[0];
        if (first) {
          const pfx = { facts: "fact", episodes: "episode", events: "event", notebook: "notebook", notes: "note", knowledge: "knowledge" }[first.layer] || first.layer;
          const firstId = `${pfx}:${first.id}`;
          if (graph.nodeById.has(firstId)) {
            view3d.flyToNode?.(firstId);
          }
        }
      }
      if (constellationData?.tier === "galaxy") {
        const hasMissingEventHit = (res.results || []).some(
          (r) => r.layer === "events" && !graph.nodeById.has(`event:${r.id}`)
        );
        if (hasMissingEventHit) {
          void ensureFullEventsLoaded("search_event");
        }
      }
    } catch (err) {
      if (mySeq !== searchSeq) return;
      showToast(`星图检索失败：${err.message}`, "error");
    } finally {
      if (mySeq === searchSeq && spotlightSubmitBtn) {
        spotlightSubmitBtn.disabled = false;
      }
    }
  }

  function clearSpotlight() {
    searchSeq += 1;
    lastSearchQuery = "";
    lastSearchResponse = null;
    if (spotlightSubmitBtn) spotlightSubmitBtn.disabled = false;
    if (spotlightInput) spotlightInput.value = "";
    if (spotlightClearBtn) spotlightClearBtn.hidden = true;
    showSearchTray(false);
    graph.clearSearchOverlay();
    if (currentNode) openNodeInspector(currentNode);
  }

  function renderSpotlightTray(res) {
    if (!spotlightTray || !spotlightTrayBody) return;
    clear(spotlightTrayBody);
    const qa = res.query_analysis || {};
    const timing = qa.timing_ms || {};
    const results = res.results || [];

    spotlightTrayBody.appendChild(
      el(
        "div",
        { className: "spotlight-meta" },
        badge(`命中 ${results.length} 条`, results.length ? "badge-ok" : "badge-warn"),
        badge(qa.vector_mode === "semantic" ? "语义检索" : "向量 " + (qa.vector_mode || "未启用")),
        badge(`总耗时 ${formatMs(timing.total)}`, "badge-mono"),
        asOfTs !== null ? badge(`历史回溯 @ ${formatTimestamp(asOfTs).slice(0, 10)}`, "badge-accent") : null
      )
    );

    if (!results.length) {
      spotlightTrayBody.appendChild(
        el("div", { className: "empty-state", style: { padding: "14px" }, text: "当前条件未命中任何记忆节点。" })
      );
    } else {
      const layerToPrefix = {
        facts: "fact",
        episodes: "episode",
        events: "event",
        notebook: "notebook",
        notes: "note",
      };
      const list = el("div", { className: "spotlight-hit-list" });
      for (const r of results) {
        const nid = `${layerToPrefix[r.layer] || r.layer}:${r.id}`;
        const node = graph.nodeById.get(nid);
        const kind = starKind(node || { kind: layerToPrefix[r.layer] || r.layer }, activeDomain);
        const row = el(
          "button",
          {
            type: "button",
            className: "spotlight-hit-item",
            onClick: () => {
              if (node || r.layer === "events") {
                showSearchTray(false);
                jumpToNode(nid);
              } else {
                showToast("该命中项不在当前星图截断窗口内，可在检索实验室查看完整细节", "info");
              }
            },
          },
          el("span", { className: "spotlight-rank mono", text: `#${r.rank}` }),
          node ? nodeIcon(node) : starIcon(kind),
          el(
            "div",
            { className: "spotlight-hit-main" },
            el(
              "div",
              { className: "spotlight-hit-title" },
              el("span", { text: truncateText(r.topic || r.text || r.id, 32) }),
              r.layer === "events" && (conversations.connected(r.id) || dialogues.connected(r.id)) ? badge("对话链", "badge-accent") : null,
              r.via_hop > 0 ? badge("1-Hop 扩展", "badge-info") : null
            ),
            el("div", { className: "spotlight-hit-sub", text: truncateText(r.event_context?.excerpt || r.text || "", 58) })
          ),
          el("span", { className: "spotlight-hit-score mono", text: formatScore(r.score, 3) })
        );
        list.appendChild(row);
      }
      spotlightTrayBody.appendChild(list);
    }
    showSearchTray(true);
    hideTooltip();
  }

  if (spotlightForm) {
    spotlightForm.addEventListener("submit", (e) => {
      e.preventDefault();
      runSpotlightSearch(spotlightInput?.value || "");
    });
  }
  if (spotlightInput) {
    spotlightInput.addEventListener("focus", () => {
      if (lastSearchResponse && spotlightTray) {
        showSearchTray(true);
        hideTooltip();
      }
    });
    spotlightInput.addEventListener("input", () => {
      if (spotlightClearBtn) {
        spotlightClearBtn.hidden = !spotlightInput.value.trim();
      }
      if (!spotlightInput.value.trim() && lastSearchResponse) {
        clearSpotlight();
      }
    });
  }
  if (spotlightClearBtn) {
    spotlightClearBtn.addEventListener("click", () => clearSpotlight());
  }
  if (spotlightTrayClose) {
    spotlightTrayClose.addEventListener("click", () => {
      showSearchTray(false);
    });
  }
  if (spotlightOpenLabBtn) {
    spotlightOpenLabBtn.addEventListener("click", () => {
      if (typeof onSendQueryToDebugger === "function") {
        onSendQueryToDebugger(lastSearchQuery || spotlightInput?.value || "");
      } else if (typeof onOpenOverlay === "function") {
        onOpenOverlay("debugger");
      }
    });
  }

  /* ---------- Bottom Dual-Temporal Time-Travel Scrubber ---------- */

  function renderTimelineDensity() {
    if (!timelineBars) return;
    const tr = constellationData?.time_range;
    const start = Number(tr?.min_ts);
    const duration = Number(tr?.now_ts || tr?.max_ts) - start;
    const bins = new Array(64).fill(0);
    // Keep the full histogram in view while scrubbing. Use the same birth
    // timestamp as getNodeTemporalState, including historical fact revisions.
    for (const node of graph.nodes) {
      if (!graph.isNodeInLayer(node)) continue;
      const birth = Number(node.valid_from || node.created_at);
      if (!Number.isFinite(birth) || !(duration > 0)) continue;
      const fraction = (birth - start) / duration;
      if (fraction >= 0 && fraction <= 1) bins[Math.min(63, Math.floor(fraction * 64))]++;
    }
    if (
      graph.dataTier === "galaxy" &&
      Array.isArray(graph.deferredTelemetry?.event_births) &&
      !graph.onlyIssues &&
      graph.isNodeInLayer({ id: "__deferred_event__", kind: "event", zone: 2 }) &&
      duration > 0
    ) {
      for (const rawBirth of graph.deferredTelemetry.event_births) {
        const birth = Number(rawBirth);
        if (!Number.isFinite(birth)) continue;
        const fraction = (birth - start) / duration;
        if (fraction >= 0 && fraction <= 1) bins[Math.min(63, Math.floor(fraction * 64))]++;
      }
    }
    const peak = Math.max(1, ...bins);
    const bars = bins.map((count, i) => count ? `M${4 * i + 2} 24v-${22 * count / peak}` : "");
    timelineBars.setAttribute("d", bars.join(""));
  }

  function syncTimelineBounds() {
    if (!timelineSlider || !constellationData) return;
    const range = constellationData.time_range;
    const end = range?.now_ts || range?.max_ts;
    timelinePlay.disabled = !(end > range?.min_ts);
    if (asOfTs === null) {
      timelineSlider.value = "1000";
      if (timelineLiveBtn) timelineLiveBtn.classList.add("active");
      if (timelineReadout) {
        timelineReadout.textContent = "实时最新";
        timelineReadout.classList.add("is-live");
      }
      timelineSlider.setAttribute("aria-valuetext", "实时");
    } else if (!timelinePlay.disabled) {
      const clampedVal = Math.min(
        999,
        Math.max(0, Math.round(1000 * (asOfTs - range.min_ts) / (end - range.min_ts)))
      );
      timelineSlider.value = String(clampedVal);
      if (timelineReadout) timelineReadout.classList.remove("is-live");
    }
    syncProgress();
    updateGraphStats();
  }

  function syncProgress() {
    timelineElapsed.style.clipPath = "inset(0 " + (100 - Number(timelineSlider.value) / 10) + "% 0 0)";
  }

  function applySliderValue(val, { skipNebulaRefresh = false, skipInspectorRefresh = false } = {}) {
    const tr = constellationData?.time_range;
    if (!tr) return;
    const v = Number(val);
    syncProgress();
    if (v >= 1000) {
      asOfTs = null;
      graph.setAsOfTimestamp(null);
      if (timelineLiveBtn) timelineLiveBtn.classList.add("active");
      if (timelineReadout) {
        timelineReadout.textContent = "实时最新";
        timelineReadout.classList.add("is-live");
      }
      timelineSlider.setAttribute("aria-valuetext", "实时");
    } else {
      const minTs = Number(tr.min_ts || 0);
      const maxTs = Number(tr.now_ts || tr.max_ts || Date.now() / 1000);
      const ratio = Math.max(0, Math.min(1, v / 1000));
      asOfTs = minTs + (maxTs - minTs) * ratio;
      graph.setAsOfTimestamp(asOfTs);
      if (timelineLiveBtn) timelineLiveBtn.classList.remove("active");
      const date = formatTimestamp(asOfTs).slice(0, 16);
      if (timelineReadout) {
        timelineReadout.textContent = date;
        timelineReadout.classList.remove("is-live");
      }
      timelineSlider.setAttribute("aria-valuetext", date);
    }
    eventReq.cancel();
    hideTooltip();
    conversations.update(constellationData.conversations, asOfTs);
    episodes.update(constellationData.episode_threads, asOfTs);
    dialogues.update(constellationData.dialogue_turns, asOfTs);
    graph.invalidateScene?.();
    // Never leave a previous query's future matches in a historical view.
    if (lastSearchResponse || spotlightSubmitBtn?.disabled) {
      searchSeq += 1;
      lastSearchResponse = null;
      if (spotlightSubmitBtn) spotlightSubmitBtn.disabled = false;
      showSearchTray(false);
      clear(spotlightTrayBody);
      graph.clearSearchOverlay();
    }
    respectSelectionFilters();
    updateGraphStats({ skipNebulaRefresh });
    if (currentNode && !skipInspectorRefresh) {
      openNodeInspector(currentNode);
    }
  }

  function playState(playing) {
    const label = playing ? "暂停回放" : "播放记忆形成过程";
    timelinePlay.title = label;
    timelinePlay.setAttribute("aria-label", label);
    timelinePlay.classList.toggle("active", playing);
    timelinePlay.querySelector("path").setAttribute("d", playing ? "M5 4h3v12H5zM12 4h3v12h-3z" : "M5 3.5 16 10 5 16.5Z");
  }

  function stopPlayback() {
    if (playbackFrame === null) return;
    window.cancelAnimationFrame(playbackFrame);
    playbackFrame = null;
    playState(false);
    if (!is3DActive()) nebulaLabels.refresh();
  }

  timelinePlay.addEventListener("click", () => {
    if (playbackFrame !== null) return stopPlayback();
    if (!constellationData || timelinePlay.disabled) return;
    // Play strictly from already-loaded data. Close readers to avoid any
    // per-frame requests or displaying a detail from a later time.
    if (currentNode) {
      graph.clearSelection();
      closeNodeInspector();
    }
    dialogues.closeBrowser();
    if (lastSearchQuery || lastSearchResponse) clearSpotlight();
    const from = asOfTs === null ? 0 : Number(timelineSlider.value);
    const start = performance.now();
    let last = -Infinity;
    let lastNebula = -Infinity;
    const advance = now => {
      if (graph.suspended || document.hidden || !constellationData || currentNode) return stopPlayback();
      const value = Math.min(1000, from + Math.floor(Math.max(0, now - start) / 24));
      if (now - last >= (graph.reducedMotion ? 320 : 33) || value === 1000) {
        const refreshNebula = value === 1000 || now - lastNebula >= 160;
        if (refreshNebula) lastNebula = now;
        timelineSlider.value = String(value);
        applySliderValue(value, { skipNebulaRefresh: !refreshNebula });
        last = now;
      }
      if (value === 1000) return stopPlayback();
      playbackFrame = window.requestAnimationFrame(advance);
    };
    playState(true);
    playbackFrame = window.requestAnimationFrame(advance);
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden) stopPlayback(); });
  document.addEventListener("pointerdown", e => {
    if (!timelinePlay.contains(e.target)) stopPlayback();
  }, true);
  document.addEventListener("keydown", e => {
    if (e.target !== timelinePlay || e.key === "Escape") stopPlayback();
  });

  if (timelineSlider) {
    timelineSlider.addEventListener("input", (e) => {
      stopPlayback();
      applySliderValue(e.target.value);
    });
    timelineSlider.addEventListener("change", () => {
      if (lastSearchQuery) {
        runSpotlightSearch(lastSearchQuery);
      }
    });
  }

  if (timelineLiveBtn) {
    timelineLiveBtn.addEventListener("click", () => {
      stopPlayback();
      if (timelineSlider) timelineSlider.value = "1000";
      applySliderValue(1000);
      if (lastSearchQuery) runSpotlightSearch(lastSearchQuery);
    });
  }

  /* ---------- Bottom-Right Camera & Physics Dock ---------- */

  function zoomBy(factor) {
    if (is3DActive()) {
      view3d.zoomBy?.(factor);
      return;
    }
    graph.zoomBy?.(factor);
  }

  if (camZoomIn) camZoomIn.addEventListener("click", () => zoomBy(1.24));
  if (camZoomOut) camZoomOut.addEventListener("click", () => zoomBy(0.8));
  if (camFit) {
    camFit.addEventListener("click", () => {
      fitToView(true);
    });
  }
  if (camRelayout) {
    camRelayout.addEventListener("click", () => {
      syncViewportInsets();
      graph.relayout();
      if (is3DActive()) {
        view3d.syncFromGraph?.({ refit: true, reason: "relayout" });
      }
      showToast("已重新排布记忆星图力学布局", "info", 1800);
    });
  }
  if (camPause) {
    camPause.addEventListener("click", () => {
      const nextPaused = !graph.physicsPaused;
      graph.setPhysicsPaused(nextPaused);
      if (is3DActive()) {
        view3d.syncFromGraph?.({ refit: false, reason: "physics_pause" });
      }
      camPause.classList.toggle("active", nextPaused);
      const label = nextPaused ? "恢复物理模拟" : "暂停物理模拟";
      camPause.title = label;
      camPause.setAttribute("aria-label", label);
      showToast(nextPaused ? "已暂停物理模拟" : "已恢复物理模拟", "info", 1600);
    });
  }
  if (camRefresh) {
    camRefresh.addEventListener("click", async () => {
      const refreshed = await load({ preservePositions: true, forceRefresh: true });
      if (refreshed) showToast("星图数据已刷新", "ok", 1800);
    });
  }

  /* ---------- Right Floating Glass Node Inspector ---------- */

  function updatePinButton(node) {
    if (!inspectorPinBtn) return;
    inspectorPinBtn.classList.toggle("active", Boolean(node?.pinnedPos));
    const label = node?.pinnedPos ? "释放固定位置" : "固定节点位置";
    inspectorPinBtn.title = label;
    inspectorPinBtn.setAttribute("aria-label", label);
  }

  function closeNodeInspector() {
    view3d?.previewNeighbor?.(null);
    eventReq.cancel();
    detailReq.cancel();
    currentNode = null;
    episodes.reset();
    conversations.reset();
    dialogues.renderSelection(null);
    if (inspectorEl) inspectorEl.hidden = true;
    if (inspectorTitle) inspectorTitle.textContent = "";
    if (inspectorBadges) clear(inspectorBadges);
    clear(inspectorBody);
    if (graph.atlas.focus) updateGraphStats();
    syncViewportInsets();
    if (typeof onNodeSelectionChange === "function") {
      onNodeSelectionChange(null);
    }
  }

  if (inspectorCloseBtn) {
    inspectorCloseBtn.addEventListener("click", () => {
      graph.clearSelection();
      closeNodeInspector();
    });
  }

  if (inspectorPinBtn) {
    inspectorPinBtn.addEventListener("click", () => {
      if (!currentNode) return;
      currentNode.pinnedPos = !currentNode.pinnedPos;
      currentNode.fx = currentNode.pinnedPos ? currentNode.x : null;
      currentNode.fy = currentNode.pinnedPos ? currentNode.y : null;
      updatePinButton(currentNode);
      graph.invalidateScene?.();
      graph._requestRender();
    });
  }

  function partialEpisode(node) {
    return node.kind === "episode" && asOfTs !== null && node.updated_at > asOfTs;
  }

  function openNodeInspector(node) {
    if (!inspectorEl || !inspectorBody || !node) return;
    detailReq.cancel();
    if (window.innerWidth <= 760 && hudDock && hudDock.classList.contains("mobile-open")) {
      setMobileDockOpen(false);
    } else if (window.innerWidth <= 760 && leftRail && leftRail.classList.contains("mobile-open")) {
      leftRail.classList.remove("mobile-open");
      const camLayers = document.getElementById("cam-layers");
      if (camLayers) {
        camLayers.setAttribute("aria-expanded", "false");
        camLayers.classList.remove("active");
      }
    }
    const changed = node.id !== currentNode?.id;
    if (changed) view3d?.previewNeighbor?.(null);
    currentNode = node;
    const meta = KIND_META[node.kind] || KIND_META.fact;
    const temporal = graph.getNodeTemporalState(node);
    const searchHit = graph.searchHits.get(node.id) || (node.external && {
      result: lastSearchResponse?.results?.find(r => r.layer === "events" && r.id === node.raw_id),
    });

    if (inspectorTitle) inspectorTitle.textContent = node.label || node.raw_id;
    if (inspectorPinBtn) inspectorPinBtn.hidden = Boolean(node.external);
    updatePinButton(node);

    if (inspectorBadges) {
      clear(inspectorBadges);
      inspectorBadges.appendChild(
        el(
          "span",
          { className: "badge" },
          el("span", { className: "kind-dot sky-key", style: { background: meta.color } }, nodeIcon(node)),
          meta.label
        )
      );
      if (isBinaryCoreNode(node)) {
        inspectorBadges.appendChild(
          badge("双生视界核心", "badge-binary-core", "星系引力中心 · 双生视界实体核心")
        );
      }
      if (isKnowledgeNode(node)) {
        const km = node.meta || {};
        inspectorBadges.appendChild(badge("Zone K", "kv-badge-zone"));
        const originMeta = KNOWLEDGE_ORIGIN_META[km.origin];
        if (originMeta) inspectorBadges.appendChild(badge(originMeta.label, originMeta.cls));
        const catMeta = KNOWLEDGE_CATEGORY_META[km.category];
        if (catMeta) {
          inspectorBadges.appendChild(badge(catMeta.label, catMeta.cls));
        } else if (km.category) {
          inspectorBadges.appendChild(badge(km.category, "kv-badge-cat-default"));
        }
        const modMeta = KNOWLEDGE_MODALITY_META[km.modality];
        if (modMeta) {
          inspectorBadges.appendChild(badge(modMeta.label, modMeta.cls));
        } else if (km.modality) {
          inspectorBadges.appendChild(badge(km.modality, "badge-mono"));
        }
      } else if (node.kind === "self_fact") {
        const tier = node.visibility_tier || node.meta?.visibility_tier || "self_personal";
        inspectorBadges.appendChild(badge("Self", "badge-self-zone"));
        inspectorBadges.appendChild(
          badge(
            tier === "self_social" ? "场域社交" : "个人阅历",
            tier === "self_social" ? "badge-self-social" : "badge-self-personal"
          )
        );
        if (node.domain_scope || node.meta?.domain_scope) {
          inspectorBadges.appendChild(
            badge(node.domain_scope || node.meta.domain_scope, "badge-mono")
          );
        }
        inspectorBadges.appendChild(
          selfHasPublicLens(node)
            ? badge("🌐 公开切面", "badge-ok")
            : badge("🔒 仅自身", "badge-mono")
        );
        const homing = describeSelfHoming(node, graph);
        if (homing) {
          inspectorBadges.appendChild(
            badge(homing.label, homing.cls, homing.topicName ? `星云归属：${homing.topicName}` : "")
          );
        }
      } else if (node.kind === "public_experience") {
        inspectorBadges.appendChild(badge("Zone 0 · 公共经历", "badge-ok"));
      } else if (node.kind === "session") {
        inspectorBadges.appendChild(badge("Zone 1", "badge-info"));
        inspectorBadges.appendChild(badge(sessionKindTag(node), "badge-mono"));
        if (node.archived_owner_legacy || node.meta?.archived_owner_legacy) {
          inspectorBadges.appendChild(badge("已归档旧私有", "badge-warn"));
        }
      } else {
        inspectorBadges.appendChild(
          badge(`Zone ${node.zone ?? 2}`, node.zone === 1 ? "badge-info" : "badge-accent")
        );
      }
      if (node.external) inspectorBadges.appendChild(badge("窗口外原话", "badge-info"));
      if (node.kind === "fact") {
        if (asOfTs !== null && temporal.historicalActive) {
          inspectorBadges.appendChild(badge("ACTIVE @ as_of", "badge-ok"));
        } else {
          const refNow =
            graph.timeRange?.now_ts > 0 ? graph.timeRange.now_ts : Date.now() / 1000;
          const st = factTemporalStatus(node, refNow);
          const tMeta = temporalBadgeMeta(st);
          inspectorBadges.appendChild(badge(tMeta.label, tMeta.cls, tMeta.title));
        }
      }
      if (node.pinned || node.meta?.pinned) inspectorBadges.appendChild(badge("PINNED", "badge-ok"));
      if (node.vector_kind && node.vector_kind !== "none") {
        inspectorBadges.appendChild(badge(node.vector_kind, statusToBadgeClass(node.vector_kind)));
      }
      if (node.heat) inspectorBadges.appendChild(badge(`heat:${node.heat}`, "badge-mono"));
    }

    clear(inspectorBody);

    inspectorEl.hidden = false;
    const reading = episodes.render(node) || conversations.render(node);
    topicHud.badges(node, inspectorBadges);
    if (graph.atlas.focus) updateGraphStats();
    if (reading || partialEpisode(node)) {
      if (!reading) {
        inspectorBody.append(el("p", { className: "et-note",
          text: "当前时间早于归档结束时间，仅显示当时已有的会话原话。回到实时可查看完整摘要。" }));
      }
      dialogues.renderSelection(null);
      syncViewportInsets();
      onNodeSelectionChange?.(node.id);
      return;
    }

    // 1. Active Spotlight Search Score Breakdown (if matched!)
    if (searchHit && searchHit.result) {
      const r = searchHit.result;
      const b = r.score_breakdown || {};
      const sec = el("div", { className: "ni-section ni-search-box" });
      sec.appendChild(
        el(
          "div",
          { className: "flex items-center justify-between mb-2" },
          el(
            "div",
            { className: "flex items-center gap-2" },
            badge(`检索命中 #${r.rank}`, "badge-accent"),
            r.via_hop > 0 ? badge("1-Hop 扩展", "badge-info") : null
          ),
          el("span", { className: "mono text-sm font-bold", text: `score ${formatScore(r.score, 4)}` })
        )
      );
      sec.appendChild(renderScoreBreakdownBar(b));
      const paths = b.graph_paths || [];
      if (paths.length) {
        const pathWrap = el("div", { className: "flex flex-wrap gap-1 mt-2" });
        for (const p of paths) {
          pathWrap.appendChild(
            badge(
              `${p.seed_fact_id} → ${p.via_entity ? `@${p.via_entity}` : p.relation} (+${formatScore(p.hop_score, 3)})`,
              "badge-accent badge-mono"
            )
          );
        }
        sec.appendChild(pathWrap);
      }
      inspectorBody.appendChild(sec);
    }

    // 2. Checkup Issues on this node (with one-click safe supersede!)
    const uniqueIssues = dedupeIssues(node.issues);
    if (uniqueIssues.length > 0) {
      const issSec = el("div", { className: "ni-section ni-issue-box" });
      issSec.appendChild(el("div", { className: "ni-label", text: `体检告警 (${uniqueIssues.length})` }));
      for (const iss of uniqueIssues) {
        const row = el(
          "div",
          { className: "ni-issue-row" },
          el(
            "div",
            { className: "flex items-center gap-2" },
            badge(iss.label, statusToBadgeClass(iss.severity)),
            el("span", { className: "text-xs muted", text: iss.detail || "" })
          )
        );
        if (iss.check === "duplicate_facts" && iss.duplicate_fact_id && iss.canonical_fact_id) {
          const dupId = iss.duplicate_fact_id;
          const canonId = iss.canonical_fact_id;
          const supersedeBtn = el("button", {
            type: "button",
            className: "btn btn-primary btn-sm",
            text: "预览安全合并 (Dry-Run)",
            onClick: () => {
              if (typeof onOpenSupersede === "function") {
                onOpenSupersede(dupId, canonId);
              }
            },
          });
          const keepBothBtn = el("button", {
            type: "button",
            className: "btn btn-keep-both btn-sm",
            text: "均有效 · 非重复",
            title: "两条事实均不过时、互不替代：永久保留双活跃状态并忽略此重复告警（可在体检页随时撤销）",
            onClick: async () => {
              keepBothBtn.disabled = true;
              supersedeBtn.disabled = true;
              keepBothBtn.textContent = "正在标记...";
              try {
                await handleDismissDuplicateIssue(dupId, canonId);
              } catch (err) {
                showToast(`标记均有效失败：${err?.message || "请稍后重试"}`, "error", 5500);
                if (keepBothBtn.isConnected) {
                  keepBothBtn.disabled = false;
                  keepBothBtn.textContent = "均有效 · 非重复";
                }
                if (supersedeBtn.isConnected) {
                  supersedeBtn.disabled = false;
                }
              }
            },
          });
          row.appendChild(
            el(
              "div",
              { className: "flex flex-wrap gap-2 mt-2 ni-issue-actions" },
              supersedeBtn,
              keepBothBtn,
              iss.partner_id
                ? el("button", {
                    type: "button",
                    className: "btn btn-sm",
                    text: "跳转主事实 →",
                    onClick: () => jumpToNode(iss.partner_id),
                  })
                : null
            )
          );
        }
        issSec.appendChild(row);
      }
      inspectorBody.appendChild(issSec);
    }

    // 3. Kind-Specific Rich Content
    if (node.kind === "event") {
      renderEventInspectorSection(node, inspectorBody);
    } else if (node.kind === "entity") {
      renderEntityInspectorSection(node, inspectorBody);
    } else if (node.kind === "episode") {
      renderEpisodeInspectorSection(node, inspectorBody);
    } else if (node.kind === "notebook") {
      renderNotebookInspectorSection(node, inspectorBody);
    } else if (node.kind === "note") {
      inspectorBody.appendChild(
        el(
          "div",
          { className: "ni-section" },
          el("div", { className: "ni-label", text: `Markdown 笔记 · ${node.category}` }),
          el("pre", { className: "ni-code-content", text: node.text || node.preview || "" })
        )
      );
    } else if (node.kind === "session") {
      renderSessionInspectorSection(node, inspectorBody);
    } else if (node.kind === "self_fact") {
      renderSelfFactInspectorSection(node, inspectorBody);
    } else if (node.kind === "public_experience") {
      renderPublicExperienceInspectorSection(node, inspectorBody);
    } else if (isKnowledgeNode(node)) {
      renderKnowledgeInspectorSection(node, inspectorBody);
    } else {
      // Fact
      inspectorBody.appendChild(
        el(
          "div",
          { className: "ni-section" },
          el("div", { className: "ni-label", text: "语义事实内容" }),
          el("div", { className: "ni-content-text", text: node.text || node.preview || "" })
        )
      );
      const tGrid = el(
        "div",
        { className: "ni-meta-grid" },
        el("div", { className: "ni-meta-cell" }, el("span", { text: "valid_from" }), el("strong", { className: "mono", text: formatTimestamp(node.valid_from).slice(0, 16) })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "valid_until" }), el("strong", { className: "mono", text: node.valid_until ? formatTimestamp(node.valid_until).slice(0, 16) : "∞ 现行" })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "来源" }), el("strong", { className: "mono", text: `${node.source_badge} ${node.source}` })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "fact_id" }), el("strong", { className: "mono", text: node.raw_id }))
      );
      inspectorBody.appendChild(tGrid);
      if (node.superseded_by) {
        inspectorBody.appendChild(
          el(
            "div",
            { className: "ni-section" },
            el("button", {
              type: "button",
              className: "btn btn-sm w-full",
              text: `已被取代 → 跳转至 ${node.superseded_by}`,
              onClick: () => jumpToNode(`fact:${node.superseded_by}`),
            })
          )
        );
      }
    }

    // 4. Tags & Entities
    if ((node.tags && node.tags.length) || (node.entities && node.entities.length && node.kind !== "entity")) {
      const chipWrap = el("div", { className: "flex flex-wrap gap-1 mb-3" });
      for (const t of node.tags || []) chipWrap.appendChild(badge(`#${t}`));
      for (const ent of node.entities || []) {
        const rawEnt = String(ent || "").trim();
        if (!rawEnt) continue;
        const shownEnt = rawEnt === "哈基米" ? "Hakimi" : rawEnt;
        chipWrap.appendChild(
          el("button", {
            type: "button",
            className: "badge badge-warn ni-click-badge",
            text: `@${shownEnt}`,
            onClick: () => {
              const target = graph.nodes.find(
                (x) =>
                  x.kind === "entity" &&
                  (x.label.toLowerCase() === `@${rawEnt.toLowerCase()}` ||
                    x.label.toLowerCase() === `@${shownEnt.toLowerCase()}` ||
                    String(x.meta?.entity_name || "").toLowerCase() === rawEnt.toLowerCase())
              );
              if (target) jumpToNode(target.id);
            },
          })
        );
      }
      inspectorBody.appendChild(chipWrap);
    }

    // 5. Layer 0 Evidence Chips (supports both top-level and Zone K meta.evidence_event_ids)
    const mergedEvidenceIds = Array.from(
      new Set([
        ...(Array.isArray(node.evidence_event_ids) ? node.evidence_event_ids : []),
        ...(Array.isArray(node.meta?.evidence_event_ids) ? node.meta.evidence_event_ids : []),
      ].filter(Boolean))
    );
    if (mergedEvidenceIds.length && node.kind !== "event") {
      const evSec = el("div", { className: "ni-section" });
      evSec.appendChild(el("div", { className: "ni-label", text: `Layer 0 原话证据 (${mergedEvidenceIds.length})` }));
      const row = el("div", { className: "flex flex-wrap gap-2" });
      for (const evId of mergedEvidenceIds) {
        row.appendChild(evidenceChip(evId, (id) => onOpenEvidence?.(id)));
      }
      evSec.appendChild(row);
      inspectorBody.appendChild(evSec);
    }

    // 6. Connected 1-Hop Neighbors (click to fly across the starfield!)
    const neighbors = collectNeighbors(node.id);
    if (neighbors.length > 0) {
      const nbSec = el("div", { className: "ni-section" });
      nbSec.appendChild(el("div", { className: "ni-label", text: `星图关联节点 (${neighbors.length})` }));
      const list = el("div", { className: "ni-neighbor-list" });
      let shown = 0;
      const more = el("button", { type: "button", className: "btn btn-xs w-full" });
      function appendPage() {
        const page = neighbors.slice(shown, shown + 24);
        for (const item of page) {
          const km = KIND_META[item.node.kind] || KIND_META.fact;
          list.appendChild(
            el(
              "button",
              {
                type: "button",
                className: "ni-neighbor-btn",
                onPointerEnter: e => { if (is3DActive() && e.pointerType === "mouse") view3d.previewNeighbor(item.node.id); },
                onPointerLeave: () => view3d?.previewNeighbor?.(null),
                onFocus: () => { if (is3DActive()) view3d.previewNeighbor(item.node.id); },
                onBlur: () => view3d?.previewNeighbor?.(null),
                onClick: () => jumpToNode(item.node.id),
              },
              el("span", { className: "kind-dot sky-key", style: { background: km.color } }, nodeIcon(item.node)),
              el("span", { className: "ni-neighbor-title", text: truncateText(item.node.label, 24) }),
              el("span", { className: "ni-neighbor-rel mono", text: item.relation })
            )
          );
        }
        shown += page.length;
        more.hidden = shown === neighbors.length;
        more.textContent = `显示更多关联（还剩 ${neighbors.length - shown} 条）`;
      }
      more.addEventListener("click", appendPage);
      appendPage();
      nbSec.append(list, more);
      inspectorBody.appendChild(nbSec);
    }

    inspectorEl.hidden = false;
    if (changed) inspectorBody.scrollTop = 0;
    dialogues.renderSelection(node.kind === "event" ? node.raw_id : null);
    syncViewportInsets();
    if (typeof onNodeSelectionChange === "function") {
      onNodeSelectionChange(node.id);
    }
  }

  function renderEventInspectorSection(node, container) {
    if (node.meta?.compact) {
      // Never retain a full transcript on every star. Request it only while selected.
      const detail = el("div", { className: "ni-section" });
      const notice = el("span", { className: "text-xs muted", role: "status" });
      const retry = el("button", { type: "button", className: "btn btn-xs", text: "重试" });
      detail.append(el("div", { className: "ni-content-text", text: node.preview }), notice, retry);
      container.appendChild(detail);
      const loadDetail = async () => {
        const req = detailReq.begin();
        notice.textContent = "正在加载完整原话…";
        retry.hidden = true;
        try {
          const ev = await api.get(`/api/explore/events/${encodeURIComponent(node.raw_id)}`, null, {
            signal: req.signal,
          });
          if (req.isStale() || currentNode !== node || !detail.isConnected) return;
          if (ev.id !== node.raw_id || !ev.dialogue) throw new Error("未找到对应原话");
          const fragment = document.createDocumentFragment();
          renderEventInspectorSection({
            ...node, meta: { ...node.meta, compact: false, dialogue: ev.dialogue },
          }, fragment);
          detail.replaceWith(fragment);
          syncViewportInsets();
        } catch (err) {
          if (req.isStale() || isAbortError(err) || currentNode !== node) return;
          notice.textContent = "完整原话暂未加载";
          retry.hidden = false;
        }
      };
      retry.addEventListener("click", loadDetail);
      loadDetail();
      return;
    }
    const dlg = node.meta?.dialogue || {};
    const wrap = el("div", { className: "ni-section" });
    wrap.appendChild(
      el(
        "div",
        { className: "flex items-center justify-between mb-2" },
        el("span", { className: "ni-label", text: `不可变原话 · #${node.meta?.seq ?? "?"}` }),
        el("button", {
          type: "button",
          className: "btn btn-sm btn-primary",
          text: "完整证据与修订抽屉 →",
          onClick: () => onOpenEvidence?.(node.raw_id),
        })
      )
    );
    wrap.appendChild(
      el(
        "div",
        { className: "ni-chat-bubble user" },
        el("div", { className: "ni-chat-role", text: "BOISER" }),
        el("div", { className: "ni-chat-text", text: dlg.user || node.text || "" })
      )
    );
    if (dlg.assistant) {
      wrap.appendChild(
        el(
          "div",
          { className: "ni-chat-bubble assistant" },
          el("div", { className: "ni-chat-role", text: "哈基米" }),
          el("div", { className: "ni-chat-text", text: dlg.assistant })
        )
      );
    }
    if (node.meta?.amendments_count > 0) {
      wrap.appendChild(
        el("div", {
          className: "text-xs muted mt-2",
          text: `含 ${node.meta.amendments_count} 条 append-only 修订记录，点击上方按钮查看完整时间线。`,
        })
      );
    }
    container.appendChild(wrap);
  }

  function renderEntityInspectorSection(node, container) {
    const fids = node.meta?.fact_ids || [];
    const isCore = isBinaryCoreNode(node);
    const nbCount = Number(node.meta?.tidal_notebook_count) || 0;
    const explicitCount = Number(node.meta?.explicit_fact_count ?? fids.length);
    const tidalFactCount = Number(node.meta?.tidal_fact_count) || 0;
    const hasTidalBridge = isCore && (tidalFactCount > 0 || nbCount > 0);
    const sec = el(
      "div",
      { className: isCore ? "ni-section ni-binary-core-note" : "ni-section" },
      el("div", {
        className: "ni-label",
        text: isCore
          ? `双生视界引力核心 · 关联 ${fids.length} 条语义事实${nbCount > 0 ? ` · ${nbCount} 则常青小本本` : ""}`
          : `1-Hop 实体枢纽 · 关联 ${fids.length} 条语义事实`,
      }),
      el("div", {
        className: "text-xs muted",
        text: isCore && is3DActive()
          ? (hasTidalBridge ? `其中 ${explicitCount} 条直接提及该实体，${tidalFactCount} 条按偏好、决策等归入。\n` : "") +
            "星图优先显示直接关联。悬停下方条目可单独查看连线，点击可定位节点。"
          : hasTidalBridge
          ? `含 ${explicitCount} 条显式实体绑定、${tidalFactCount} 条偏好/决策/协同潮汐归属${
              nbCount > 0 ? `与 ${nbCount} 则随身小本本` : ""
            }（星图展示层引力桥接，零改库且不稀释 1-Hop 检索精度；悬停或选中时点亮主次分层潮汐流线）。`
          : isCore
            ? "星系中心的双生黑洞视界实体。默认隐藏海量星系连线以保持语义星云清澈，悬停或选中时将点亮潮汐引力弧线，并完整保留 1-Hop 图谱检索扩散。"
            : "检索命中任一关联事实时，1-Hop 图谱会通过此实体枢纽自动扩散加权给其他同实体事实。",
      })
    );
    container.appendChild(sec);
  }

  function renderEpisodeInspectorSection(node, container) {
    const bullets = node.meta?.bullets || [];
    const sec = el(
      "div",
      { className: "ni-section" },
      el("div", { className: "ni-label", text: `情景周期 · ${node.meta?.period || node.label}` }),
      el("div", { className: "ni-content-text mb-2", text: node.text || node.preview || "" })
    );
    if (bullets.length) {
      const ul = el("ul", { className: "ni-bullets" });
      for (const b of bullets) ul.appendChild(el("li", { text: String(b) }));
      sec.appendChild(ul);
    }
    container.appendChild(sec);
  }

  function renderNotebookInspectorSection(node, container) {
    const revs = node.meta?.revisions || [];
    const sec = el(
      "div",
      { className: "ni-section" },
      el("div", { className: "ni-label", text: `常青小本本 · ${node.meta?.section || ""}` }),
      el("pre", { className: "ni-code-content", text: node.text || node.preview || "" })
    );
    if (revs.length) {
      sec.appendChild(
        el("div", { className: "text-xs muted mt-2", text: `修订历史：共 ${revs.length} 个版本` })
      );
    }
    container.appendChild(sec);
  }

  function renderKnowledgeInspectorSection(node, container) {
    const m = node.meta || {};
    const docId = String(m.doc_id || node.raw_id || String(node.id || "").replace(/^knowledge:/, ""));
    const originMeta = KNOWLEDGE_ORIGIN_META[m.origin] || {
      label: node.kind === "knowledge_doc" ? "📄 导入文献" : "⚡ 知识卡片",
    };
    const catMeta = KNOWLEDGE_CATEGORY_META[m.category];
    const catLabel = catMeta ? catMeta.label : m.category || "--";
    const modMeta = KNOWLEDGE_MODALITY_META[m.modality];
    const modLabel = modMeta ? modMeta.label : m.modality || "--";
    const chunkCount = Number.isFinite(Number(m.chunk_count)) ? Number(m.chunk_count) : 1;

    container.appendChild(
      el(
        "div",
        { className: "ni-section ni-knowledge-actions" },
        el("button", {
          type: "button",
          className: "btn btn-primary w-full",
          text: "📚 在知识舱中查看全文与切片",
          onClick: () => {
            if (typeof onOpenKnowledgeDoc === "function") {
              onOpenKnowledgeDoc(docId);
            } else if (typeof onOpenOverlay === "function") {
              onOpenOverlay("knowledge");
            }
          },
        })
      )
    );

    const safePreviewUrl = sanitizePreviewDataUrl(m.preview_data_url);
    if (safePreviewUrl) {
      const img = document.createElement("img");
      img.className = "ni-knowledge-preview-img";
      img.src = safePreviewUrl;
      img.alt = node.label || "知识图表预览";
      img.loading = "lazy";
      container.appendChild(
        el(
          "div",
          { className: "ni-section ni-knowledge-preview" },
          img,
          el("div", { className: "ni-knowledge-preview-caption", text: truncateText(node.label || "", 42) })
        )
      );
    }

    container.appendChild(
      el(
        "div",
        { className: "ni-section" },
        el("div", { className: "ni-label", text: `核心摘要 · ${originMeta.label}` }),
        el("div", {
          className: "ni-content-text",
          text: node.text || node.preview || m.summary || "（暂无摘要，点击上方按钮在知识舱阅读全文）",
        })
      )
    );

    container.appendChild(
      el(
        "div",
        { className: "ni-meta-grid" },
        el("div", { className: "ni-meta-cell" }, el("span", { text: "切片数量" }), el("strong", { className: "mono", text: `${chunkCount} 切片` })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "模态" }), el("strong", { className: "mono", text: modLabel })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "分类" }), el("strong", { text: catLabel })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "doc_id" }), el("strong", { className: "mono", text: truncateText(docId, 20) }))
      )
    );

    if (m.source_uri) {
      container.appendChild(
        el(
          "div",
          { className: "ni-section mt-2" },
          el("div", { className: "ni-label", text: "来源 URI / 文件路径" }),
          el("div", { className: "mono text-xs muted", style: { wordBreak: "break-all" }, text: String(m.source_uri) })
        )
      );
    }
  }

  function renderSelfFactInspectorSection(node, container) {
    const m = node.meta || {};
    const vtier = node.visibility_tier || m.visibility_tier || "self_personal";
    const isSocial = vtier === "self_social";
    const dscope = node.domain_scope || m.domain_scope || "";
    const lid = node.lineage_id || m.lineage_id || "";
    const participants = Array.isArray(m.participants)
      ? m.participants.filter(Boolean)
      : Array.isArray(node.participants)
        ? node.participants.filter(Boolean)
        : [];
    const hasPublicLens = selfHasPublicLens(node);
    const pubSummary = selfPublicSummary(node);
    const pubExpId = node.public_experience_id || m.public_experience_id || "";

    const tierLabel = isSocial
      ? dscope
        ? `场域社交 · ${dscope}`
        : "场域社交"
      : "个人阅历";

    const dualWrap = el("div", { className: "ni-section ni-dual-lens" });

    // Top Card: Full Self Memory
    const selfCard = el(
      "div",
      { className: "ni-dual-lens-card is-self" },
      el(
        "div",
        { className: "ni-dual-lens-head" },
        el("span", { className: "ni-dual-lens-title", text: "🐾 自身完整记忆 (Self)" }),
        el(
          "div",
          { className: "flex flex-wrap gap-1" },
          badge(tierLabel, isSocial ? "badge-self-social" : "badge-self-personal"),
          badge(`${node.source_badge || "[Self]"} ${node.source || "self"}`, "badge-mono")
        )
      ),
      el("div", { className: "ni-dual-lens-body", text: node.text || node.preview || "" })
    );
    if (participants.length > 0) {
      selfCard.appendChild(
        el(
          "div",
          { className: "ni-dual-lens-pills" },
          el("span", { className: "ni-dual-lens-pill-label", text: "同场伙伴" }),
          ...participants.map((p) => badge(String(p), "badge-mono"))
        )
      );
    }
    const homing = describeSelfHoming(node, graph);
    if (homing) {
      selfCard.appendChild(
        el(
          "div",
          { className: "ni-dual-lens-pills" },
          el("span", { className: "ni-dual-lens-pill-label", text: "星图归巢" }),
          badge(homing.label, homing.cls),
          homing.topicName && !homing.label.includes(homing.topicName)
            ? badge(homing.topicName, "badge-mono")
            : null
        )
      );
    }
    dualWrap.appendChild(selfCard);

    // Bottom Card: Zone 0 Public Visibility Lens
    if (hasPublicLens && pubSummary) {
      const pubCard = el(
        "div",
        { className: "ni-dual-lens-card is-public" },
        el(
          "div",
          { className: "ni-dual-lens-head" },
          el("span", { className: "ni-dual-lens-title", text: "🌐 对外公开切面 (Zone 0 群聊可见)" }),
          badge("群聊可召回", "badge-ok")
        ),
        el("div", { className: "ni-dual-lens-body", text: pubSummary }),
        el(
          "div",
          { className: "ni-dual-lens-note" },
          el("span", { text: "QQ 群聊与公共世界仅召回该脱敏切面，不暴露私域细节。" }),
          pubExpId ? badge(`pubexp:${truncateText(pubExpId, 16)}`, "badge-mono") : null
        )
      );
      dualWrap.appendChild(pubCard);
    } else {
      dualWrap.appendChild(
        el(
          "div",
          { className: "ni-dual-lens-card is-private-lock" },
          el(
            "div",
            { className: "ni-dual-lens-head" },
            el("span", { className: "ni-dual-lens-title", text: "🌐 对外公开切面 (Zone 0 群聊可见)" }),
            badge("未公开", "badge-mono")
          ),
          el("div", {
            className: "ni-dual-lens-lock-text",
            text: "🔒 仅自身/场域留存 · 未向公共世界公开",
          })
        )
      );
    }

    container.appendChild(dualWrap);

    container.appendChild(
      el(
        "div",
        { className: "ni-meta-grid" },
        el("div", { className: "ni-meta-cell" }, el("span", { text: "层级" }), el("strong", { text: isSocial ? "场域社交" : "个人阅历" })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "场域 (domain_scope)" }), el("strong", { className: "mono", text: dscope || "--" })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "更新时间" }), el("strong", { className: "mono", text: formatTimestamp(node.updated_at || node.created_at).slice(0, 16) })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "lineage_id" }), el("strong", { className: "mono", text: lid ? truncateText(lid, 18) : "--" }))
      )
    );
    container.appendChild(
      el(
        "div",
        { className: "ni-section mt-2" },
        el("button", {
          type: "button",
          className: "btn btn-sm w-full",
          text: "在列表中浏览全部自身记忆 →",
          onClick: () => onOpenOverlay?.("explorer", "sessions_world"),
        })
      )
    );
  }

  function renderPublicExperienceInspectorSection(node, container) {
    const m = node.meta || {};
    const lid = node.lineage_id || m.lineage_id || "";
    container.appendChild(
      el(
        "div",
        { className: "ni-section" },
        el("div", { className: "ni-label", text: "Zone 0 脱敏公开经历" }),
        el("div", { className: "ni-content-text", text: node.text || node.preview || "" })
      )
    );
    container.appendChild(
      el(
        "div",
        { className: "ni-meta-grid" },
        el("div", { className: "ni-meta-cell" }, el("span", { text: "来源" }), el("strong", { className: "mono", text: `${node.source_badge || "[Z0]"} ${node.source || "world"}` })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "lineage_id" }), el("strong", { className: "mono", text: lid ? truncateText(lid, 18) : "--" })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "更新时间" }), el("strong", { className: "mono", text: formatTimestamp(node.updated_at).slice(0, 16) })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "id" }), el("strong", { className: "mono", text: truncateText(node.raw_id || "", 18) }))
      )
    );
    container.appendChild(
      el(
        "div",
        { className: "ni-section mt-2" },
        el("button", {
          type: "button",
          className: "btn btn-sm w-full",
          text: "在列表中浏览全部公共世界经历 →",
          onClick: () => onOpenOverlay?.("explorer", "sessions_world"),
        })
      )
    );
  }

  function renderSessionInspectorSection(node, container) {
    const m = node.meta || {};
    const kindLabel = sessionKindTag(node);
    const isArchived = Boolean(node.archived_owner_legacy || m.archived_owner_legacy);
    const sec = el(
      "div",
      { className: "ni-section" },
      el(
        "div",
        { className: "ni-label", text: `Zone 1 独立会话 · ${kindLabel}${isArchived ? " (已归档)" : ""}` }
      ),
      el("div", { className: "mono text-xs mb-2", style: { wordBreak: "break-all" }, text: m.scope || node.raw_id }),
      el(
        "div",
        { className: "ni-meta-grid" },
        el("div", { className: "ni-meta-cell" }, el("span", { text: "会话类型" }), el("strong", { text: kindLabel })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "DualMemory" }), el("strong", { className: "mono", text: `${m.dual_entries_count ?? 0} 条 / ${m.dual_chars ?? 0} 字符` })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "Epoch / Ver" }), el("strong", { className: "mono", text: `E${m.epoch ?? 0} / V${m.version ?? 0}` })),
        el("div", { className: "ni-meta-cell" }, el("span", { text: "切片告警" }), el("strong", { className: "mono", text: `失败 ${m.archive_failed_slices ?? 0} / 待确认 ${m.archive_unconfirmed_slices ?? 0}` }))
      ),
      el("button", {
        type: "button",
        className: "btn btn-sm w-full mt-3",
        text: "在列表中检视全部会话与公共世界 →",
        onClick: () => onOpenOverlay?.("explorer", "sessions_world"),
      })
    );
    container.appendChild(sec);
  }

  function collectNeighbors(nodeId) {
    const out = [];
    const seen = new Set();
    const isCoreFocus = isBinaryCoreNode(graph.nodeById.get(nodeId));
    for (const e of graph.edges) {
      let peerId = null;
      if (e.source === nodeId) peerId = e.target;
      else if (e.target === nodeId) peerId = e.source;
      if (!peerId || seen.has(peerId)) continue;
      if (!graph.isEdgeVisible(e)) continue;
      const peer = graph.nodeById.get(peerId);
      if (!peer) continue;
      seen.add(peerId);
      let relation = e.relation || e.kind;
      if (e.kind === "next_turn") {
        const prev = e.target === nodeId;
        relation = e.meta?.archived ? (prev ? "前次存档" : "后续存档") : (prev ? "上一轮" : "下一轮");
      }
      if (e.kind === "reply_version") relation = e.target === nodeId ? "同轮最新回复" : "同轮较早回复";
      if (e.kind === "followup") {
        const prev = e.target === nodeId;
        relation = e.meta?.archived ? (prev ? "前次存档" : "后续存档") : (prev ? "上轮对话" : "后续对话");
      }
      if (e.kind === "knowledge_evidence") {
        relation = e.source === nodeId ? "引用原话证据" : "知识蒸馏溯源";
      } else if (e.kind === "knowledge_entity") {
        relation = e.source === nodeId ? "关联知识实体" : "关联星环知识";
      } else if (e.kind === "knowledge_memory") {
        relation = formatKnowledgeMemoryRelation(e);
      } else if (e.kind === "core_affinity") {
        relation = e.relation || "潮汐归属";
      } else if (e.kind === "projection") {
        relation = e.relation || (e.source === nodeId ? "脱敏投影至" : "跨区溯源自");
      } else if (e.meta?.projected_conversation) {
        relation = e.source === nodeId ? "引用原话会话" : "关联语义事实";
      }
      let rank = 2;
      if (isCoreFocus) {
        if (peer.kind === "notebook") {
          rank = peer.pinned ? 0 : 1;
        } else if (
          (e.kind === "has_entity" && peer.category !== "turn_recap") ||
          (e.kind === "core_affinity" && e.meta?.salience === "primary")
        ) {
          rank = 1;
        } else if (e.kind === "core_affinity") {
          rank = 2;
        } else {
          rank = 3;
        }
      }
      out.push({ node: peer, relation, _rank: rank });
    }
    if (isCoreFocus && out.length > 1) {
      out.sort((a, b) => a._rank - b._rank || (Number(b.node.heat) || 0) - (Number(a.node.heat) || 0));
    }
    return out;
  }

  function clearDismissedDuplicateLocally(dupId, canonId) {
    const aId = String(dupId || "");
    const bId = String(canonId || "");
    if (!aId || !bId) return;
    const pairMatches = (x, y) =>
      (x === aId && y === bId) || (x === bId && y === aId);

    const stripIssues = (nodes) => {
      let issueCount = 0;
      for (const n of nodes || []) {
        if (!n || !Array.isArray(n.issues)) continue;
        n.issues = n.issues.filter(
          (iss) =>
            !(
              iss?.check === "duplicate_facts" &&
              pairMatches(
                String(iss.duplicate_fact_id || ""),
                String(iss.canonical_fact_id || "")
              )
            )
        );
        if (n.issues.length > 0) issueCount += 1;
      }
      return issueCount;
    };

    const stripEdges = (edges) =>
      (edges || []).filter(
        (e) =>
          !(
            e &&
            e.kind === "duplicate" &&
            (pairMatches(
              String(e.meta?.duplicate_fact_id || ""),
              String(e.meta?.canonical_fact_id || "")
            ) ||
              pairMatches(
                String(e.source || "").replace(/^fact:/, ""),
                String(e.target || "").replace(/^fact:/, "")
              ))
          )
      );

    if (constellationData) {
      const issueNodes = stripIssues(constellationData.nodes);
      constellationData.edges = stripEdges(constellationData.edges);
      if (Array.isArray(constellationData.duplicate_pairs)) {
        constellationData.duplicate_pairs = constellationData.duplicate_pairs.filter(
          (p) =>
            !pairMatches(
              String(p?.duplicate_fact_id || ""),
              String(p?.canonical_fact_id || "")
            )
        );
      }
      if (!constellationData.counts || typeof constellationData.counts !== "object") {
        constellationData.counts = {};
      }
      constellationData.counts.issue_nodes = issueNodes;
      constellationData.counts.edges = constellationData.edges.length;
      constellationData.counts.duplicate_pairs = Array.isArray(constellationData.duplicate_pairs)
        ? constellationData.duplicate_pairs.length
        : constellationData.edges.filter((e) => e.kind === "duplicate").length;
    }

    if (Array.isArray(graph.nodes)) {
      stripIssues(graph.nodes);
    }
    if (Array.isArray(graph.edges)) {
      graph.edges = stripEdges(graph.edges);
      if (graph.duplicateNodes instanceof Set) {
        graph.duplicateNodes.clear();
        for (const e of graph.edges) {
          if (e?.kind === "duplicate") {
            graph.duplicateNodes.add(e.source);
            graph.duplicateNodes.add(e.target);
          }
        }
      }
      if ("_edgeIndex" in graph) graph._edgeIndex = null;
      if (graph.hoveredEdge?.kind === "duplicate") graph.hoveredEdge = null;
      if (graph.pointer?.clickedEdge?.kind === "duplicate") graph.pointer.clickedEdge = null;
    }
    graph._bumpVisibilityRev?.();
    graph.invalidateScene?.();
    graph._requestRender?.();
    if (is3DActive()) {
      view3d.syncFromGraph?.({ refit: false, reason: "dismiss_duplicate" });
    }
    updateXrayBanner();
    updateGraphStats();
    if (currentNode && !constellationData?.checkup_pending) {
      const refreshed = graph.nodeById?.get(currentNode.id) || currentNode;
      if (typeof graph.isNodeVisible === "function" && !graph.isNodeVisible(refreshed)) {
        graph.clearSelection?.();
        closeNodeInspector();
      } else {
        openNodeInspector(refreshed);
      }
    }
  }

  async function handleDismissDuplicateIssue(dupId, canonId) {
    if (typeof onDismissDuplicate === "function") {
      await onDismissDuplicate(dupId, canonId);
      clearDismissedDuplicateLocally(dupId, canonId);
      return;
    }
    await api.post("/api/checkup/dismiss-duplicate", {
      fact_id_a: dupId,
      fact_id_b: canonId,
      reason: "user_keep_both",
    });
    showToast("已确认两条事实均有效（非重复），保持双活跃并清除此告警", "ok", 5000);
    clearDismissedDuplicateLocally(dupId, canonId);
    if (typeof onDataMutated === "function") onDataMutated();
    if (constellationData) {
      await load({ preservePositions: true, silent: true, forceRefresh: true });
    }
  }

  function respectSelectionFilters() {
    if (!visibleKinds.has("event") || graph.onlyIssues) eventReq.cancel();
    if (currentNode && !graph.isNodeVisible(currentNode)) {
      graph.clearSelection();
      closeNodeInspector();
    }
  }

  async function openOutsideEvent(nodeId) {
    const eventId = nodeId.slice("event:".length);
    if (!eventId) return;
    const req = eventReq.begin();
    try {
      const ev = await api.get(`/api/explore/events/${encodeURIComponent(eventId)}`, null, {
        signal: req.signal,
      });
      if (req.isStale() || ev.id !== eventId) return;
      if (asOfTs !== null && ev.timestamp_epoch > asOfTs) {
        showToast("该轮对话晚于当前回溯时间", "info");
        return;
      }
      if (graph.nodeById.has(nodeId)) return jumpToNode(nodeId);
      graph.clearSelection();
      openNodeInspector({
        id: nodeId, raw_id: ev.id, external: true, kind: "event", zone: 2,
        label: truncateText(ev.dialogue.user || ev.tag, 22),
        created_at: ev.timestamp_epoch, valid_from: ev.timestamp_epoch,
        vector_kind: ev.vector_kind, tags: ev.tag ? [ev.tag] : [],
        meta: { seq: ev.seq, dialogue: ev.dialogue, amendments_count: ev.amendments?.length || 0 },
      });
    } catch (err) {
      if (!req.isStale() && !isAbortError(err)) showToast(`无法打开原话：${err.message}`, "error");
    }
  }

  function jumpToNode(nodeId) {
    cancelLensFitTimer();
    eventReq.cancel();
    const node = graph.nodeById.get(nodeId);
    if ((nodeId.startsWith("event:") || nodeId.startsWith("episode:") || nodeId.startsWith("conversation:")) && graph.onlyIssues) {
      graph.setOnlyIssues(false);
      activeLens = "custom";
      syncLensButtons();
      updateGraphStats();
    }
    if (!node && nodeId.startsWith("event:")) {
      if (!visibleKinds.has("event")) {
        visibleKinds.add("event");
        graph.setVisibleKinds(visibleKinds);
        renderLayerFilters();
        updateGraphStats();
      }
      if (constellationData?.tier === "galaxy") {
        void ensureFullEventsLoaded("jump_event");
      }
      return openOutsideEvent(nodeId);
    }
    if (!node) {
      showToast("未在当前星图中找到该节点", "info", 2000);
      return;
    }
    if (isKnowledgeNode(node)) {
      if (useTopics) chooseTopics(false);
      graph.setShowKnowledgeRing?.(true);
      if (graph.onlyIssues) {
        graph.setOnlyIssues(false);
        activeLens = "custom";
        syncLensButtons();
      }
    }
    if (asOfTs !== null && !graph.getNodeTemporalState(node).visible) {
      stopPlayback();
      if (timelineSlider) timelineSlider.value = "1000";
      if (constellationData?.time_range) {
        applySliderValue(1000, { skipInspectorRefresh: true });
      } else {
        asOfTs = null;
        graph.setAsOfTimestamp(null);
        syncTimelineBounds();
      }
      showToast("目标节点晚于当前回溯时间，已切回实时最新视图", "info", 2400);
    }
    if (!visibleKinds.has(node.kind) || (node.kind === "conversation" && !visibleKinds.has("event"))) {
      visibleKinds.add(node.kind);
      if (node.kind === "conversation") visibleKinds.add("event");
      graph.setVisibleKinds(visibleKinds);
      renderLayerFilters();
      updateGraphStats();
    }
    if (graph.atlas.focus && !graph.atlas.contains(nodeId)) chooseTopics(true);
    let synced3d = false;
    const prevSceneSync = graph.callbacks.onSceneSync;
    if (is3DActive() && typeof prevSceneSync === "function") {
      graph.callbacks.onSceneSync = (evt) => {
        if (evt?.reason === "select") synced3d = true;
        prevSceneSync(evt);
      };
    }
    try {
      graph.selectNode(nodeId, { fly: true });
    } finally {
      graph.callbacks.onSceneSync = prevSceneSync;
    }
    if (is3DActive() && !synced3d) {
      view3d.syncFromGraph?.({ refit: false, reason: "jump_to_node" });
      view3d.flyToNode?.(nodeId);
    }
  }

  async function focusNodeById(nodeId) {
    const id = String(nodeId || "").trim();
    if (!id) return false;
    const mySeq = ++focusNodeSeq;
    if (id.startsWith("knowledge:")) {
      if (useTopics) chooseTopics(false);
      graph.setShowKnowledgeRing?.(true);
      if (!graph.nodeById.has(id)) {
        await load({ preservePositions: true, silent: true });
        if (mySeq !== focusNodeSeq) return false;
      }
    }
    if (!graph.nodeById.has(id) && !id.startsWith("event:")) {
      showToast("未在当前星图中找到该节点", "info", 2000);
      return false;
    }
    if (mySeq !== focusNodeSeq) return false;
    jumpToNode(id);
    return true;
  }

  function focusFactById(factId) {
    const nodeId = `fact:${factId}`;
    if (!graph.nodeById.has(nodeId)) {
      if (typeof onFactNotInGraph === "function") {
        onFactNotInGraph(factId);
        return;
      }
      showToast("未在当前星图中找到该节点", "info", 2000);
      return;
    }
    jumpToNode(nodeId);
  }

  function focusSpotlightInput() {
    if (window.innerWidth > 760 && hudDockCollapsed) {
      setDockCollapsed(false);
    } else if (window.innerWidth <= 760 && hudDock && !hudDock.classList.contains("mobile-open")) {
      setMobileDockOpen(true);
    }
    if (spotlightInput) {
      spotlightInput.focus();
      spotlightInput.select();
    }
  }

  function getSelectedNodeId() {
    return currentNode ? currentNode.id : null;
  }

  function fitToView(animate = true) {
    syncViewportInsets();
    if (is3DActive()) {
      view3d.fitToView?.();
      return;
    }
    graph.fitToView(animate);
  }

  function resize() {
    syncViewportInsets();
    if (is3DActive()) {
      view3d.resize?.();
    }
  }

  // Restore persisted HUD preferences before first graph load
  restorePreferences();

  return {
    load,
    ensureFullEventsLoaded,
    jumpToNode,
    // Routes can open a drawer while keeping the same node selected. Its
    // transcript is cancelled by changing or closing the node inspector.
    cancelPendingEvent: () => eventReq.cancel(),
    closeDialogueBrowser: () => dialogues.closeBrowser(true),
    closeTopic() {
      if (currentNode || !graph.atlas.focus) return false;
      chooseTopics(true);
      return true;
    },
    focusFactById,
    focusNodeById,
    clearDismissedDuplicateLocally,
    closeNodeInspector,
    clearSpotlight,
    focusSpotlightInput,
    runSpotlightSearch,
    hideTooltip,
    syncLayout,
    syncViewportInsets,
    resize,
    zoomBy,
    setViewMode,
    getViewMode: () => viewMode,
    toggleViewMode,
    setZMode,
    getZMode: () => activeZMode,
    setDockCollapsed,
    isDockCollapsed,
    setMobileDockOpen,
    getSelectedNodeId,
    fitToView,
    restorePreferences,
    reset() {
      stopPlayback();
      cancelLensFitTimer();
      focusNodeSeq += 1;
      timelinePlay.disabled = true;
      if (scaleReloadTimer !== null) {
        window.clearTimeout(scaleReloadTimer);
        scaleReloadTimer = null;
      }
      constellationReq.cancel();
      fullUpgradeReq.cancel();
      fullUpgradePromise = null;
      activeLoadGen += 1;
      lastCheckupReport = null;
      loadInFlight = false;
      stage2InFlight = false;
      setTierLoading(false);
      conversations.update([], null);
      episodes.update([], null);
      dialogues.reset();
      constellationData = null;
      graph.clearSelection();
      hideTooltip();
      hideGraphStateCard();
      closeNodeInspector();
      clearSpotlight();
      clear(spotlightTrayBody);
      graph.setData({ nodes: [], edges: [] }, { preservePositions: false });
      loadingTopics = false;
      orbitLoading = false;
      topicHud.reset();
      nebulaLabels.reset();
      syncViewModeChrome();
      graph.setAsOfTimestamp(null);
      graph.setShowKnowledgeRing?.(true);
      xrayActive = false;
      asOfTs = null;
      syncXrayUI();
      if (timelineSlider) timelineSlider.value = "1000";
      syncTimelineBounds();
    },
  };
}
