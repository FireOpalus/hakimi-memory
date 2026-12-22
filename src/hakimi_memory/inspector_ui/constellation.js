/**
 * Hakimi Memory Inspector — HiDPI Canvas 2D Celestial Star-Chart Engine
 * Zero external dependencies · 100% offline · Dark Planetarium & Light Printed Star Atlas themes.
 * Supports: cached Milky Way + paper grain + realistic magnitude parallax starfield,
 * world-locked RA/Dec celestial graticule, offscreen magnitude-bucketed star sprites with
 * diffraction spikes (dark) and knockout archival ink discs (light), desaturated constellation
 * lines with star gaps, plain star-name typography, planetarium target reticles, staggered
 * entrance bloom, full-speed interaction, 30fps idle binary orbit and reduced-motion scheduling,
 * drag-to-pan & cursor-centered zoom, Spotlight Search path
 * ignition with meteor streaks, Checkup X-Ray duplicate arcs, and bi-temporal playback.
 */

import {
  applyGalaxyForces,
  resolveBinaryCore,
  seedSemanticGalaxy,
  shouldPreserveUnpinnedGalaxyPos,
  stepBinaryCoreOrbit,
  synthesizeBinaryCoreTidalEdges,
} from "./galaxy_layout.js";
import { isKnowledgeEdge, isKnowledgeNode } from "./knowledge_ring.js";
import { TopicAtlas, indexTopics, nameTopics } from "./topic_map.js";
import { fitName, nebulaKeywords, nebulaTitle, sideLabels } from "./nebula_labels.js";
import { activityLift, paintFlight, searchTrace, startFlight } from "./sky_motion.js";
import { SpatialNodeGrid, ScreenOccupancyGrid, computeAdaptiveDpr } from "./spatial_index.js";
import { GalaxyLayoutWorkerClient, hydrateGalaxyLayoutSnapshot } from "./galaxy_worker_client.js";
import { GalaxyEdgeIndex, labelsByPriority, OverlayDamage } from "./constellation_render.js";
import { BinaryCoreLayer, CORE_NAMES, DISK_EXTENT, drawDiskFlow, drawEngravedLensing, paintDiskTexture } from "./constellation_core.js";

const KIND_ORDER = [
  "entity",
  "fact",
  "self_fact",
  "conversation",
  "episode",
  "notebook",
  "note",
  "event",
  "session",
  "public_experience",
  "knowledge_card",
  "knowledge_doc",
];

function nodeHasPublicLens(node) {
  return Boolean(node && (node.has_public_lens || node.meta?.has_public_lens));
}

function isZoneKEdge(edge) {
  return Boolean(edge) && (isKnowledgeEdge(edge) || edge.kind === "knowledge_memory");
}

function nodePublicSummary(node) {
  return String(node?.public_summary || node?.meta?.public_summary || "").trim();
}

const FONT_SANS = '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", sans-serif';
const FONT_SERIF = '"Songti SC", "STSong", Georgia, "Times New Roman", serif';
const FONT_MONO = 'ui-monospace, "SF Mono", SFMono-Regular, Menlo, Monaco, Consolas, monospace';

const PALETTES = {
  dark: {
    bgCore: "#101e36",
    bgMid: "#050a15",
    bgEdge: "#02050c",
    bgCenter: "#070e1e",
    paperKnockout: "#050b18",
    graticuleLine: "rgba(128, 162, 212, 0.115)",
    graticuleMajor: "rgba(146, 178, 224, 0.165)",
    graticuleMinor: "rgba(120, 152, 200, 0.062)",
    graticuleLabel: "rgba(154, 182, 224, 0.42)",
    labelText: "#c9d3e6",
    labelPriorityText: "#f2f6ff",
    labelMuted: "#94a3b8",
    labelHalo: "rgba(4, 8, 18, 0.56)",
    edgeBase: "rgba(138, 166, 208, 0.30)",
    edgeEntity: "rgba(138, 166, 208, 0.27)",
    edgeFactLink: "rgba(148, 178, 222, 0.46)",
    edgeEvidence: "rgba(134, 162, 204, 0.24)",
    edgeTag: "rgba(130, 156, 198, 0.14)",
    edgeFocus: "rgba(196, 218, 248, 0.80)",
    edgeSupersedes: "rgba(251, 113, 133, 0.66)",
    edgeProjection: "rgba(94, 234, 212, 0.72)",
    edgeDuplicate: "#fb923c",
    edgeSearchPath: "#38bdf8",
    edgeLabelText: "#a9bddb",
    edgeLabelSearchText: "#7dd3fc",
    edgeLabelSupersedeText: "#fda4af",
    searchRing: "#38bdf8",
    searchBadgeBg: "rgba(7, 16, 34, 0.90)",
    searchBadgeBorder: "#38bdf8",
    searchBadgeHopBorder: "#22d3ee",
    searchBadgeText: "#cceeff",
    xrayWarn: "#f59e0b",
    xrayCrit: "#fb7185",
    selectReticle: "#dce9ff",
    selectEntityReticle: "#daeaff",
    hoverReticle: "rgba(205, 224, 250, 0.56)",
    historicalRing: "#34d399",
    ghostFill: "rgba(251, 113, 133, 0.12)",
    starColors: ["#bfd8ff", "#dce9ff", "#f3f4f6", "#fff0d2", "#ffd8a6", "#ffbaa0"],
    kinds: {
      fact: { fill: "#d4e2ff", core: "#ffffff", rim: "#6888c8", glow: "rgba(182, 206, 255, 0.44)", ring: "#e6efff" },
      entity: { fill: "#ffdab1", core: "#fffbf2", rim: "#b88758", glow: "rgba(255, 218, 177, 0.44)", ring: "#ffe2bf" },
      conversation: { fill: "#76dfce", core: "#e9fffd", rim: "#18766c", glow: "rgba(95, 223, 207, 0.46)", ring: "#90f2df" },
      episode: { fill: "#82bdff", core: "#eef6ff", rim: "#2666b8", glow: "rgba(102, 178, 255, 0.48)", ring: "#99ccff" },
      event: { fill: "#d8d4c8", core: "#f5f3ec", rim: "#7c776b", glow: "rgba(216, 212, 200, 0.28)", ring: "#e8e4da" },
      notebook: { fill: "#d1e5cc", core: "#fffde8", rim: "#9e9028", glow: "rgba(244, 236, 138, 0.44)", ring: "#faf4b8" },
      note: { fill: "#efa69f", core: "#fff0ec", rim: "#a83824", glow: "rgba(255, 126, 102, 0.46)", ring: "#ffab99" },
      session: { fill: "#b3aaf2", core: "#f4f1ff", rim: "#5644b5", glow: "rgba(167, 150, 255, 0.44)", ring: "#c7bcff" },
      self_fact: { fill: "#e49cff", core: "#fff7fe", rim: "#9333ea", glow: "rgba(232, 121, 249, 0.50)", ring: "#f5d0fe" },
      public_experience: { fill: "#34d399", core: "#ecfdf5", rim: "#059669", glow: "rgba(52, 211, 153, 0.46)", ring: "#6ee7b7" },
      knowledge_card: { fill: "#fcd34d", core: "#fffef0", rim: "#d97706", glow: "rgba(252, 211, 77, 0.46)", ring: "#fef08a" },
      knowledge_doc: { fill: "#7dd3fc", core: "#f8fdff", rim: "#0284c7", glow: "rgba(125, 211, 252, 0.46)", ring: "#bae6fd" },
      knowledge_media: { fill: "#d8b4fe", core: "#fdf4ff", rim: "#9333ea", glow: "rgba(216, 180, 254, 0.46)", ring: "#f3e8ff" },
    },
  },
  light: {
    bgCore: "#f6f1e4",
    bgMid: "#f3ecdc",
    bgEdge: "#efe7d4",
    bgCenter: "#f5f0e2",
    paperKnockout: "#f4efe1",
    graticuleLine: "rgba(38, 58, 92, 0.16)",
    graticuleMajor: "rgba(32, 50, 82, 0.23)",
    graticuleMinor: "rgba(44, 64, 98, 0.085)",
    graticuleLabel: "rgba(36, 56, 88, 0.54)",
    labelText: "#1c2738",
    labelPriorityText: "#0a1220",
    labelMuted: "#4b596e",
    labelHalo: "rgba(244, 239, 225, 0.94)",
    edgeBase: "rgba(74, 96, 126, 0.34)",
    edgeEntity: "rgba(78, 99, 128, 0.30)",
    edgeFactLink: "rgba(56, 78, 110, 0.52)",
    edgeEvidence: "rgba(82, 102, 130, 0.28)",
    edgeTag: "rgba(92, 110, 136, 0.17)",
    edgeFocus: "rgba(28, 50, 84, 0.84)",
    edgeSupersedes: "rgba(190, 28, 66, 0.64)",
    edgeProjection: "rgba(15, 118, 110, 0.74)",
    edgeDuplicate: "#d4500e",
    edgeSearchPath: "#0284c7",
    edgeLabelText: "#3f536e",
    edgeLabelSearchText: "#0369a1",
    edgeLabelSupersedeText: "#be123c",
    searchRing: "#0284c7",
    searchBadgeBg: "rgba(246, 241, 228, 0.96)",
    searchBadgeBorder: "#0284c7",
    searchBadgeHopBorder: "#0891b2",
    searchBadgeText: "#03537d",
    xrayWarn: "#b45309",
    xrayCrit: "#be123c",
    selectReticle: "#1b2e4b",
    selectEntityReticle: "#7c3b0a",
    hoverReticle: "rgba(30, 52, 84, 0.50)",
    historicalRing: "#15803d",
    ghostFill: "rgba(190, 28, 66, 0.08)",
    starColors: ["#1f2e46", "#2b3b54", "#3b4b63", "#4c5a70", "#5b554b", "#31425c"],
    kinds: {
      fact: { fill: "#1e3557", core: "#f6f1e4", rim: "#0f1e36", glow: "rgba(30, 53, 87, 0)", ring: "#1e3557" },
      entity: { fill: "#b45d14", core: "#f6f1e4", rim: "#733707", glow: "rgba(180, 93, 20, 0)", ring: "#b45d14" },
      conversation: { fill: "#09695e", core: "#f6f1e4", rim: "#04463d", glow: "rgba(9, 105, 94, 0)", ring: "#09695e" },
      episode: { fill: "#236e91", core: "#f6f1e4", rim: "#124661", glow: "rgba(35, 110, 145, 0)", ring: "#236e91" },
      event: { fill: "#6e6a60", core: "#f6f1e4", rim: "#46423a", glow: "rgba(110, 106, 96, 0)", ring: "#6e6a60" },
      notebook: { fill: "#4e7037", core: "#f6f1e4", rim: "#2f471f", glow: "rgba(78, 112, 55, 0)", ring: "#4e7037" },
      note: { fill: "#96342c", core: "#f6f1e4", rim: "#5e1c17", glow: "rgba(150, 52, 44, 0)", ring: "#96342c" },
      session: { fill: "#58488a", core: "#f6f1e4", rim: "#362a5c", glow: "rgba(88, 72, 138, 0)", ring: "#58488a" },
      self_fact: { fill: "#86198f", core: "#f6f1e4", rim: "#581c87", glow: "rgba(134, 25, 143, 0)", ring: "#86198f" },
      public_experience: { fill: "#047857", core: "#f6f1e4", rim: "#065f46", glow: "rgba(4, 120, 87, 0)", ring: "#047857" },
      knowledge_card: { fill: "#b45309", core: "#f6f1e4", rim: "#78350f", glow: "rgba(180, 83, 9, 0)", ring: "#b45309" },
      knowledge_doc: { fill: "#0369a1", core: "#f6f1e4", rim: "#0c4a6e", glow: "rgba(3, 105, 161, 0)", ring: "#0369a1" },
      knowledge_media: { fill: "#6d28d9", core: "#f6f1e4", rim: "#4c1d95", glow: "rgba(109, 40, 217, 0)", ring: "#6d28d9" },
    },
  },
};

const SPRITE_BODY_R = 24;
const SPRITE_HALF = 180;
const SPRITE_SIZE = SPRITE_HALF * 2;
export const SPRITE_DRAW_RATIO = SPRITE_HALF / SPRITE_BODY_R; // 7.5

const HALO_BODY_R = 24;
const HALO_HALF = 96;
const HALO_SIZE = HALO_HALF * 2;
const HALO_DRAW_RATIO = HALO_HALF / HALO_BODY_R; // 4.0

const NEBULA_SPRITE_MAX_SIDE = 360;
const NEBULA_HOVER_BOOST = 1.34;
const MAX_NEBULA_SPRITES = 28;
const MAX_CORE_GLOW_SPRITES = 12;
export const CHECKUP_CHECK_IDS = new Set([
  "duplicate_facts",
  "fragmented_facts",
  "orphan_evidence",
  "graph_hygiene",
  "bitemporal_hygiene",
  "embedding_coverage",
]);

const EMBEDDING_LAYER_PREFIX = {
  facts: "fact",
  episodes: "episode",
  events: "event",
  notebook: "notebook",
  notes: "note",
  knowledge: "knowledge",
};

/**
 * Single source of truth for parsing a `/api/checkup` report into node-level
 * issue badges and X-Ray duplicate edge specifications with consistent edge IDs.
 */
export function extractCheckupOverlay(checkupReport) {
  const issuesByNode = new Map();
  const duplicatePairs = [];
  const duplicateEdgeSpecs = [];
  if (!checkupReport || !Array.isArray(checkupReport.checks)) {
    return { issuesByNode, duplicatePairs, duplicateEdgeSpecs };
  }

  const pushIssue = (nodeId, issue) => {
    let bucket = issuesByNode.get(nodeId);
    if (!bucket) {
      bucket = [];
      issuesByNode.set(nodeId, bucket);
    }
    if (bucket.length < 8) bucket.push(issue);
  };

  for (const chk of checkupReport.checks) {
    const cid = String(chk?.id || "");
    const sev = String(chk?.severity || "warn");
    const items = Array.isArray(chk?.items) ? chk.items : [];
    if (cid === "duplicate_facts") {
      for (const it of items) {
        const dupId = String(it?.duplicate_fact_id || "");
        const canonId = String(it?.canonical_fact_id || "");
        const sim = Number(it?.similarity || 0);
        const mtype = String(it?.match_type || "semantic");
        if (dupId && canonId) {
          duplicatePairs.push({ ...it });
          pushIssue(`fact:${dupId}`, {
            check: cid,
            severity: "warn",
            label: `重复事实 (${Math.round(sim * 100)}%)`,
            detail: `与主事实 ${canonId} 高度重复 (${mtype})`,
            partner_id: `fact:${canonId}`,
            duplicate_fact_id: dupId,
            canonical_fact_id: canonId,
            similarity: sim,
            match_type: mtype,
          });
        }
      }
    } else if (cid === "fragmented_facts") {
      for (const it of items) {
        const fid = String(it?.fact_id || "");
        if (fid) {
          const reasons = Array.isArray(it?.reasons) ? it.reasons : [];
          pushIssue(`fact:${fid}`, {
            check: cid,
            severity: sev,
            label: "碎片/低信息量",
            detail: reasons.join(", "),
          });
        }
      }
    } else if (cid === "orphan_evidence") {
      for (const it of items) {
        const fid = String(it?.fact_id || "");
        const epId = String(it?.episode_id || "");
        if (fid) {
          pushIssue(`fact:${fid}`, {
            check: cid,
            severity: sev,
            label: "断链/缺失证据",
            detail: String(it?.detail || ""),
          });
        } else if (epId) {
          pushIssue(`episode:${epId}`, {
            check: cid,
            severity: sev,
            label: "情景证据断链",
            detail: String(it?.detail || ""),
          });
        }
      }
    } else if (cid === "graph_hygiene" || cid === "bitemporal_hygiene") {
      for (const it of items) {
        const fid = String(it?.fact_id || it?.src_id || "");
        if (fid) {
          pushIssue(`fact:${fid}`, {
            check: cid,
            severity: sev,
            label: cid === "graph_hygiene" ? "图谱异常" : "双时态异常",
            detail: String(it?.detail || ""),
          });
        }
      }
    } else if (cid === "embedding_coverage") {
      for (const it of items) {
        const layer = String(it?.layer || "");
        const iid = String(it?.item_id || "");
        const prefix = EMBEDDING_LAYER_PREFIX[layer];
        const nodeKey = String(it?.node_id || "").trim() || (prefix && iid ? `${prefix}:${iid}` : "");
        if (nodeKey) {
          pushIssue(nodeKey, {
            check: cid,
            severity: "warn",
            label: "待补齐语义向量",
            detail: String(it?.detail || ""),
          });
        }
      }
    }
  }

  const seenDup = new Set();
  for (const dp of duplicatePairs) {
    const dupId = String(dp.duplicate_fact_id || "");
    const canonId = String(dp.canonical_fact_id || "");
    if (!dupId || !canonId || dupId === canonId) continue;
    const src = `fact:${dupId}`;
    const dst = `fact:${canonId}`;
    const edgeKey = `${src}|${dst}`;
    if (seenDup.has(edgeKey)) continue;
    seenDup.add(edgeKey);
    const sim = Number(dp.similarity || 0);
    duplicateEdgeSpecs.push({
      id: `e:dup:${dupId}:${canonId}`,
      source: src,
      target: dst,
      kind: "duplicate",
      relation: `重复 ${Math.round(sim * 100)}%`,
      weight: Math.round(sim * 1000) / 1000,
      directed: true,
      xray_only: true,
      meta: dp,
    });
  }

  return { issuesByNode, duplicatePairs, duplicateEdgeSpecs };
}

const PARALLAX_LAYERS = [
  { factor: 0.014, share: 0.56, rMin: 0.45, rMax: 0.85, darkAlphaMin: 0.20, darkAlphaMax: 0.48, lightAlphaMin: 0.16, lightAlphaMax: 0.34 },
  { factor: 0.034, share: 0.31, rMin: 0.65, rMax: 1.25, darkAlphaMin: 0.36, darkAlphaMax: 0.72, lightAlphaMin: 0.24, lightAlphaMax: 0.48 },
  { factor: 0.065, share: 0.13, rMin: 1.00, rMax: 1.80, darkAlphaMin: 0.56, darkAlphaMax: 0.92, lightAlphaMin: 0.36, lightAlphaMax: 0.68 },
];

const AMBIENT_DELAY_MS = 42; // ~24fps ambient pacing
const IDLE_SLEEP_AFTER_MS = 1800; // Ordinary ambient accents sleep after a brief interaction window.
const CORE_FRAME_MS = 1000 / 30;
const MAX_SECONDARY_CORE_RAYS = 64;

function releaseCanvasBackingStore(canvas) {
  if (!canvas) return;
  try {
    canvas.width = 0;
    canvas.height = 0;
  } catch {
    // Ignore read-only or mock canvases in headless tests
  }
}

let _cachedPaperTile = null;

/* ---------- Deterministic Math, Noise & Geometry Helpers ---------- */

function hashString(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function mulberry32(seed) {
  let a = seed >>> 0;
  return function next() {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function smoothstep(edge0, edge1, x) {
  const t = clamp((x - edge0) / (edge1 - edge0), 0, 1);
  return t * t * (3 - 2 * t);
}

function getBinaryCoreScale(core) {
  if (!core) return 1;
  return clamp(Number(core.coreScale) || (core.binaryRadius > 0 ? core.binaryRadius / 68 : 1), 1.0, 2.2);
}

function hash2i(ix, iy, seed) {
  let h = Math.imul(ix, 374761393) ^ Math.imul(iy, 668265263) ^ Math.imul(seed, 1442695041);
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  return ((h ^ (h >>> 16)) >>> 0) / 4294967295;
}

function valueNoise2D(x, y, seed) {
  const ix = Math.floor(x);
  const iy = Math.floor(y);
  const fx = x - ix;
  const fy = y - iy;
  const ux = fx * fx * (3 - 2 * fx);
  const uy = fy * fy * (3 - 2 * fy);
  const a = hash2i(ix, iy, seed);
  const b = hash2i(ix + 1, iy, seed);
  const c = hash2i(ix, iy + 1, seed);
  const d = hash2i(ix + 1, iy + 1, seed);
  return a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy;
}

function fbm2D(x, y, seed, octaves = 4) {
  let val = 0;
  let amp = 0.5;
  let freq = 1;
  let norm = 0;
  for (let i = 0; i < octaves; i += 1) {
    val += amp * valueNoise2D(x * freq, y * freq, seed + i * 97);
    norm += amp;
    freq *= 2.04;
    amp *= 0.5;
  }
  return val / norm;
}

/**
 * Shared galactic band coordinate system across normalized viewport [0,1]x[0,1].
 * Sweeps gently from lower-left (0, 0.84) to upper-right (1, 0.16) with natural warp.
 */
function galacticCoord(u, v) {
  // Unit axis along (1.0, -0.68) normalized
  const dx = u - 0.5;
  const dy = v - 0.5;
  const len = Math.hypot(1.0, -0.68);
  const ax = 1.0 / len;
  const ay = -0.68 / len;
  const along = clamp((dx * ax + dy * ay) / len + 0.5, -0.2, 1.2);
  const warp = 0.032 * Math.sin(along * 4.7 + 0.55) + 0.014 * Math.cos(along * 9.2 - 0.4);
  const perp = -dx * ay + dy * ax - warp;
  return { along, perp };
}

function shortLabel(str, maxChars = 15) {
  const s = String(str || "").trim();
  if (s.length <= maxChars) return s;
  return `${s.slice(0, maxChars - 1)}…`;
}

function hexToRgba(hex, alpha) {
  const clean = String(hex || "").replace("#", "");
  if (clean.length !== 6) return `rgba(180, 200, 235, ${alpha})`;
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function getDocumentTheme() {
  if (typeof document === "undefined" || !document.documentElement) return "dark";
  return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
}

function addMqlListener(mql, fn) {
  if (!mql || !fn) return;
  if (typeof mql.addEventListener === "function") mql.addEventListener("change", fn);
  else if (typeof mql.addListener === "function") mql.addListener(fn);
}

function removeMqlListener(mql, fn) {
  if (!mql || !fn) return;
  if (typeof mql.removeEventListener === "function") mql.removeEventListener("change", fn);
  else if (typeof mql.removeListener === "function") mql.removeListener(fn);
}

function drawRoundedRect(ctx, x, y, w, h, r) {
  const rr = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rr, y);
  ctx.lineTo(x + w - rr, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
  ctx.lineTo(x + w, y + h - rr);
  ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
  ctx.lineTo(x + rr, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
  ctx.lineTo(x, y + rr);
  ctx.quadraticCurveTo(x, y, x + rr, y);
  ctx.closePath();
}

function quadPoint(x0, y0, cx, cy, x1, y1, t) {
  const mt = 1 - t;
  return {
    x: mt * mt * x0 + 2 * mt * t * cx + t * t * x1,
    y: mt * mt * y0 + 2 * mt * t * cy + t * t * y1,
  };
}

function quadTangentAngle(x0, y0, cx, cy, x1, y1, t) {
  const dx = 2 * (1 - t) * (cx - x0) + 2 * t * (x1 - cx);
  const dy = 2 * (1 - t) * (cy - y0) + 2 * t * (y1 - cy);
  return Math.atan2(dy, dx);
}

/**
 * Exact de Casteljau blossom sub-segment of quadratic Bezier (x0,y0)-(cx,cy)-(x1,y1) over [t0, t1].
 * Trims constellation lines cleanly to leave a gap around each star.
 */
function subdivideQuad(x0, y0, cx, cy, x1, y1, t0, t1) {
  const p0 = quadPoint(x0, y0, cx, cy, x1, y1, t0);
  const p2 = quadPoint(x0, y0, cx, cy, x1, y1, t1);
  const m0 = 1 - t0;
  const m1 = 1 - t1;
  const w0 = m0 * m1;
  const w1 = m0 * t1 + t0 * m1;
  const w2 = t0 * t1;
  const qcx = w0 * x0 + w1 * cx + w2 * x1;
  const qcy = w0 * y0 + w1 * cy + w2 * y1;
  return { x0: p0.x, y0: p0.y, cx: qcx, cy: qcy, x1: p2.x, y1: p2.y };
}

function setCtxLetterSpacing(ctx, spacing) {
  if ("letterSpacing" in ctx) {
    ctx.letterSpacing = spacing;
  }
}

/* ---------- Star Magnitude & Visual Sizing Profile ---------- */

export function computeStarProfile(node) {
  const kind = node.kind || "fact";
  const heat = Number(node.heat || 1);
  const deg = Number(node.degree || 0);
  const pinned = Boolean(node.pinned);

  switch (kind) {
    case "entity": {
      // Reserve the longest diffraction spikes for genuinely shared entities.
      const magBucket = deg >= 7 ? 0 : deg >= 4 ? 1 : 2;
      const visualRadius = clamp(3.8 + Math.log2(1 + deg) * 1.32, 4.6, 10.4);
      return { magBucket, visualRadius, isHub: true };
    }
    case "fact": {
      const heatScore = clamp((heat - 1) / 8, 0, 1);
      const degScore = clamp(deg / 6, 0, 1);
      const score = heatScore * 0.58 + degScore * 0.42;
      const magBucket = score >= 0.76 ? 1 : score >= 0.38 ? 2 : 3;
      const visualRadius = 3.2 + score * 2.8;
      return { magBucket, visualRadius, isHub: false };
    }
    case "conversation": {
      const count = Number(node.meta?.turn_count || 1);
      return { magBucket: count >= 8 ? 1 : 2, visualRadius: 4.6 + Math.min(2.4, Math.log2(count) * 0.4), isHub: false };
    }
    case "episode": {
      const magBucket = deg >= 3 ? 1 : 2;
      const visualRadius = clamp(4.4 + Math.min(deg, 5) * 0.26, 4.4, 5.7);
      return { magBucket, visualRadius, isHub: false };
    }
    case "notebook": {
      const magBucket = pinned ? 1 : 2;
      const visualRadius = pinned ? 5.5 : 4.2;
      return { magBucket, visualRadius, isHub: false };
    }
    case "note": {
      const magBucket = deg >= 4 ? 1 : 2;
      const visualRadius = clamp(4.1 + Math.min(deg, 5) * 0.2, 4.1, 5.1);
      return { magBucket, visualRadius, isHub: false };
    }
    case "session": {
      return { magBucket: 2, visualRadius: 4.6, isHub: false };
    }
    case "self_fact": {
      const magBucket = node.visibility_tier === "self_personal" ? 1 : 2;
      const visualRadius = clamp(4.2 + Math.min(heat, 8) * 0.22, 4.2, 5.8);
      return { magBucket, visualRadius, isHub: false };
    }
    case "public_experience": {
      return { magBucket: 2, visualRadius: 4.5, isHub: false };
    }
    case "knowledge_card": {
      const isPin = Boolean(pinned || node.meta?.pinned);
      return { magBucket: 1, visualRadius: isPin ? 5.8 : 5.0, isHub: false };
    }
    case "knowledge_doc": {
      const isPin = Boolean(pinned || node.meta?.pinned);
      return { magBucket: 1, visualRadius: isPin ? 6.1 : 5.3, isHub: false };
    }
    case "event": {
      const magBucket = deg >= 3 ? 3 : 4;
      const visualRadius = clamp(2.4 + Math.min(deg, 4) * 0.24, 2.4, 3.4);
      return { magBucket, visualRadius, isHub: false };
    }
    default:
      return { magBucket: 3, visualRadius: 3.8, isHub: false };
  }
}

/* ---------- Circular star chart ---------- */

// Sort existing sunflower positions along a Hilbert curve. Adjacent original turns
// then start near one another while the overall circular density stays unchanged.
function spatialOrder(x, y, radius) {
  const size = 4096;
  let a = Math.floor((x / radius + 1) * (size - 1) / 2);
  let b = Math.floor((y / radius + 1) * (size - 1) / 2);
  let order = 0;
  for (let side = size >> 1; side; side >>= 1) {
    const rx = (a & side) ? 1 : 0, ry = (b & side) ? 1 : 0;
    order += side * side * ((3 * rx) ^ ry);
    if (!ry) {
      if (rx) { a = size - 1 - a; b = size - 1 - b; }
      [a, b] = [b, a];
    }
  }
  return order;
}

function placeConversations(layer, previous, outer) {
  if (!layer.some(n => n.kind === "conversation" || n.meta?.conversation_key)) return;
  const slots = layer.map(n => ({ x: n.homeX, y: n.homeY, orbit: n.orbit,
    order: spatialOrder(n.homeX, n.homeY, outer) })).sort((a, b) => a.order - b.order);
  const key = n => n.kind === "conversation" ? n.raw_id : n.meta?.conversation_key || n.id;
  const rank = n => n.meta?.conversation_index ?? -1;
  layer.sort((a, b) => key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : rank(a) - rank(b));
  layer.forEach((n, i) => {
    const slot = slots[i];
    const prior = previous.get(n.id);
    n.homeX = prior?.x ?? slot.x;
    n.homeY = prior?.y ?? slot.y;
    n.orbit = prior ? Math.hypot(n.homeX, n.homeY) : slot.orbit;
    if (n.kind === "conversation" || n.meta?.conversation_key) n.anchorStrength = 0.085;
    if (!prior) { n.x = n.homeX; n.y = n.homeY; }
  });
}

// Give each layer an annulus proportional to its population. Facts start near a
// connected entity, and springs can then refine the angle without stretching
// the circle to the aspect ratio of the screen.
function seedStarChart(nodes, previous, adjacency, nodeById) {
  const radiusAt = count => 44 * Math.sqrt(count);
  const order = ["entity", "fact", "self_fact", "event", "notebook", "note", "episode", "session", "public_experience"];
  const goldenAngle = Math.PI * (3 - Math.sqrt(5));
  const layers = new Map(order.map(kind => [kind, []]));
  for (const n of nodes) {
    const kind = n.kind === "conversation" ? "event" : n.kind;
    if (!layers.has(kind)) layers.set(kind, []);
    layers.get(kind).push(n);
  }
  let offset = 0;
  for (const [kind, layer] of layers) {
    layer.sort((a, b) => (b.degree || 0) - (a.degree || 0) || a.idSeed - b.idSeed);
    const inner = radiusAt(offset);
    const outer = radiusAt(offset + layer.length);
    const rim = (kind === "episode" || kind === "session") && outer - inner < 60 && inner > 0;
    layer.forEach((n, i) => {
      let angle = i * goldenAngle + (n.idSeed - 0.5) * 0.35;
      n.orbit = radiusAt(offset + i) * (n.isHub ? 0.87 : 1);
      if (rim) {
        angle = (i + (n.idSeed - 0.5) * 0.16) * Math.PI * 2 / layer.length + (kind === "session" ? 0.55 : 0);
        n.orbit = (inner + outer) / 2;
      } else if (kind === "fact") {
        let hub;
        for (const id of adjacency.get(n.id) || []) {
          const peer = nodeById.get(id);
          if (peer?.kind === "entity" && (!hub || peer.degree < hub.degree)) hub = peer;
        }
        // Prefer the most specific entity. A very common one has no natural
        // direction, so distribute its facts around the whole circle.
        if (hub && hub.degree <= Math.sqrt(layer.length)) {
          angle = Math.atan2(hub.y, hub.x) + (n.idSeed - 0.5) * 0.9;
        }
      }
      n.radialStrength = rim ? 0.14 : n.isHub ? 0.105 : 0.045;
      n.anchorStrength = rim ? 0.18 : n.isHub ? 0.066 : 0;
      if (n.isHub && n.orbit === 0) n.anchorStrength = 0.68;
      n.homeX = n.orbit * Math.cos(angle);
      n.homeY = n.orbit * Math.sin(angle);
      if (previous.has(n.id)) return;
      n.x = n.homeX;
      n.y = n.homeY;
    });
    if (kind === "event") placeConversations(layer, previous, outer);
    offset += layer.length;
  }
  return radiusAt(nodes.length);
}

/* ---------- Cached Paper Grain, Milky Way & Sky Backdrop ---------- */

function getPaperGrainTile() {
  if (_cachedPaperTile) return _cachedPaperTile;
  const sz = 128;
  const tile = document.createElement("canvas");
  tile.width = sz;
  tile.height = sz;
  const tctx = tile.getContext("2d");
  if (!tctx) return tile;

  const img = tctx.createImageData(sz, sz);
  const data = img.data;
  const rng = mulberry32(0x50415052);

  for (let y = 0; y < sz; y += 1) {
    // Subtle laid-paper horizontal fiber modulation
    const rowFiber = (Math.sin(y * 0.9) * 0.5 + (rng() - 0.5)) * 4;
    for (let x = 0; x < sz; x += 1) {
      const idx = (y * sz + x) * 4;
      const n = (rng() - 0.5) * 26 + rowFiber;
      if (n >= 0) {
        data[idx] = 255;
        data[idx + 1] = 250;
        data[idx + 2] = 236;
        data[idx + 3] = Math.round(clamp(n * 0.65, 0, 14));
      } else {
        data[idx] = 112;
        data[idx + 1] = 92;
        data[idx + 2] = 62;
        data[idx + 3] = Math.round(clamp(-n * 0.95, 0, 18));
      }
    }
  }
  tctx.putImageData(img, 0, 0);
  _cachedPaperTile = tile;
  return tile;
}

/**
 * Lightweight marching-squares iso-contour stroke on a low-res density grid
 * for printed star atlas Milky Way boundary contours.
 */
function strokeIsoContours(ctx, grid, gw, gh, level, w, h, strokeStyle, lineWidth, dash = null) {
  const sx = w / (gw - 1);
  const sy = h / (gh - 1);
  ctx.save();
  ctx.strokeStyle = strokeStyle;
  ctx.lineWidth = lineWidth;
  if (dash) ctx.setLineDash(dash);
  ctx.beginPath();

  const interp = (a, b, va, vb) => {
    const denom = vb - va;
    if (Math.abs(denom) < 1e-6) return 0.5;
    return clamp((level - va) / denom, 0, 1);
  };

  for (let y = 0; y < gh - 1; y += 1) {
    const row0 = y * gw;
    const row1 = (y + 1) * gw;
    for (let x = 0; x < gw - 1; x += 1) {
      const v0 = grid[row0 + x]; // top-left
      const v1 = grid[row0 + x + 1]; // top-right
      const v2 = grid[row1 + x + 1]; // bottom-right
      const v3 = grid[row1 + x]; // bottom-left

      const idx =
        (v0 >= level ? 8 : 0) |
        (v1 >= level ? 4 : 0) |
        (v2 >= level ? 2 : 0) |
        (v3 >= level ? 1 : 0);
      if (idx === 0 || idx === 15) continue;

      const pts = [];
      // Top edge (0-1)
      if ((v0 >= level) !== (v1 >= level)) {
        pts.push([(x + interp(0, 1, v0, v1)) * sx, y * sy]);
      }
      // Right edge (1-2)
      if ((v1 >= level) !== (v2 >= level)) {
        pts.push([(x + 1) * sx, (y + interp(0, 1, v1, v2)) * sy]);
      }
      // Bottom edge (3-2)
      if ((v3 >= level) !== (v2 >= level)) {
        pts.push([(x + interp(0, 1, v3, v2)) * sx, (y + 1) * sy]);
      }
      // Left edge (0-3)
      if ((v0 >= level) !== (v3 >= level)) {
        pts.push([x * sx, (y + interp(0, 1, v0, v3)) * sy]);
      }

      if (pts.length === 2) {
        ctx.moveTo(pts[0][0], pts[0][1]);
        ctx.lineTo(pts[1][0], pts[1][1]);
      } else if (pts.length === 4) {
        ctx.moveTo(pts[0][0], pts[0][1]);
        ctx.lineTo(pts[1][0], pts[1][1]);
        ctx.moveTo(pts[2][0], pts[2][1]);
        ctx.lineTo(pts[3][0], pts[3][1]);
      }
    }
  }
  ctx.stroke();
  ctx.restore();
}

function drawMilkyWayBackdrop(ctx, theme, w, h) {
  const isLight = theme === "light";
  const gw = isLight ? 220 : clamp(Math.round(w / 3), 170, 480);
  const gh = clamp(Math.round((gw * h) / Math.max(1, w)), 90, 420);
  const mwCanvas = document.createElement("canvas");
  mwCanvas.width = gw;
  mwCanvas.height = gh;
  const mctx = mwCanvas.getContext("2d");
  if (!mctx) return;

  const img = mctx.createImageData(gw, gh);
  const data = img.data;
  const densityGrid = isLight ? new Float32Array(gw * gh) : null;

  for (let py = 0; py < gh; py += 1) {
    const v = py / Math.max(1, gh - 1);
    for (let px = 0; px < gw; px += 1) {
      const u = px / Math.max(1, gw - 1);
      const { along, perp } = galacticCoord(u, v);

      const bandSigma = 0.14 + 0.025 * Math.sin(along * Math.PI);
      const env = Math.exp(-(perp * perp) / (2 * bandSigma * bandSigma));
      if (env < 0.012) continue;

      // Multi-octave star-cloud density & Great Rift filamentary dust lane
      const nCloud = fbm2D(u * 4.6 + 1.2, v * 4.6 + 2.7, 0x31a7, 4);
      const nFine = fbm2D(u * 9.8 - 3.4, v * 9.8 + 5.1, 0x79b3, 3);
      const nDust = fbm2D(u * 7.4 + 11.3, v * 7.4 - 4.2, 0x52c1, 4);

      // Slight offset for dust lane core (Great Rift)
      const riftPerp = perp - (nCloud - 0.5) * 0.045;
      const riftEnv = Math.exp(-(riftPerp * riftPerp) / (2 * 0.027 * 0.027));
      const riftCarve = riftEnv * smoothstep(0.38, 0.72, nDust);

      // Galactic core bulge bias (subtle warmer brightness toward lower-left-center)
      const bulge = 0.76 + 0.44 * Math.exp(-((along - 0.40) ** 2) / 0.13);

      const rawDensity = env * bulge * (0.36 + 0.72 * nCloud + 0.24 * nFine) * (1 - 0.72 * riftCarve);
      const d = clamp(rawDensity, 0, 1);

      const idx = (py * gw + px) * 4;
      if (isLight) {
        densityGrid[py * gw + px] = d;
        // Printed star atlas: pale muted blue-grey wash
        const alpha = clamp(d * 0.25, 0, 0.26);
        data[idx] = 112;
        data[idx + 1] = 142;
        data[idx + 2] = 174;
        data[idx + 3] = Math.round(alpha * 255);
      } else {
        // A narrow, turbulent inner band inside a diffuse blue envelope.
        // This texture is baked once per viewport, independent of graph motion.
        const lane = perp + 0.11 * (nCloud - 0.5) + 0.06 * (nFine - 0.5);
        const dust = fbm2D(along * 29, lane * 53, 0x4103, 4);
        const spine = Math.exp(-90 * lane * lane);
        const knots = smoothstep(0.24, 0.78, 0.48 * dust + 0.32 * nFine + 0.2 * nCloud);
        const light = d * (0.46 + spine * (0.1 + knots));
        const amber = smoothstep(0.97, 1.2, bulge) * knots;
        data[idx] = 72 + 42 * knots + 84 * amber;
        data[idx + 1] = 128 + 38 * knots + 16 * amber;
        data[idx + 2] = 203 + 32 * knots - 35 * amber;
        data[idx + 3] = Math.round(255 * Math.min(0.24, light * 0.127));
      }
    }
  }

  mctx.putImageData(img, 0, 0);

  ctx.save();
  ctx.imageSmoothingEnabled = true;
  ctx.drawImage(mwCanvas, 0, 0, w, h);

  // Light theme: soft engraved star-atlas iso-contour outlines on a box-smoothed copy of the density grid
  if (isLight && densityGrid) {
    const sm = new Float32Array(gw * gh);
    // 2 passes of 3x3 box blur so printed contours flow gracefully
    let src = densityGrid;
    let dst = sm;
    for (let pass = 0; pass < 2; pass += 1) {
      for (let y = 1; y < gh - 1; y += 1) {
        const ym = (y - 1) * gw;
        const y0 = y * gw;
        const yp = (y + 1) * gw;
        for (let x = 1; x < gw - 1; x += 1) {
          dst[y0 + x] =
            (src[ym + x - 1] + src[ym + x] + src[ym + x + 1] +
              src[y0 + x - 1] + src[y0 + x] * 2 + src[y0 + x + 1] +
              src[yp + x - 1] + src[yp + x] + src[yp + x + 1]) /
            10;
        }
      }
      if (pass === 0) {
        const tmp = src;
        src = dst;
        dst = tmp;
      }
    }
    const finalGrid = dst;
    // Downsample grid by 2x for clean cartographic curves
    const cw = Math.max(24, Math.floor(gw / 2));
    const ch = Math.max(16, Math.floor(gh / 2));
    const cGrid = new Float32Array(cw * ch);
    for (let cy = 0; cy < ch; cy += 1) {
      const sy = Math.min(gh - 1, cy * 2);
      for (let cx = 0; cx < cw; cx += 1) {
        const sx = Math.min(gw - 1, cx * 2);
        cGrid[cy * cw + cx] = finalGrid[sy * gw + sx];
      }
    }
    strokeIsoContours(ctx, cGrid, cw, ch, 0.22, w, h, "rgba(84, 110, 140, 0.22)", 0.8, [3, 3]);
    strokeIsoContours(ctx, cGrid, cw, ch, 0.44, w, h, "rgba(74, 100, 132, 0.16)", 0.65);
  }
  ctx.restore();
}

function drawBakedMicroStars(ctx, theme, w, h) {
  const isLight = theme === "light";
  const area = w * h;
  const count = clamp(Math.round(area / (isLight ? 1200 : 225)), 320, isLight ? 1150 : 7200);
  const rng = mulberry32(0x4d494c4b);
  const pal = PALETTES[theme] || PALETTES.dark;
  const colors = pal.starColors;

  ctx.save();
  for (let i = 0; i < count; i += 1) {
    let u;
    let v;
    const inBand = rng() < 0.72;
    if (inBand) {
      // Sample preferentially along the Milky Way diagonal
      const along = rng() * 1.15 - 0.075;
      // Box-Muller approximate Gaussian via sum of 3 uniforms
      const g = ((rng() + rng() + rng()) / 3 - 0.5) * 0.44;
      const len = Math.hypot(1.0, -0.68);
      const ax = 1.0 / len;
      const ay = -0.68 / len;
      const warp = 0.032 * Math.sin(along * 4.7 + 0.55) + 0.014 * Math.cos(along * 9.2 - 0.4);
      const perp = g + warp;
      const sAlong = (along - 0.5) * len;
      u = 0.5 + sAlong * ax - perp * ay;
      v = 0.5 + sAlong * ay + perp * ax;
      if (u < 0 || u > 1 || v < 0 || v > 1) continue;

      // Subtly thin out the Great Rift dark dust core in dark mode
      if (!isLight && Math.abs(g) < 0.026) {
        const dust = fbm2D(u * 7.4 + 11.3, v * 7.4 - 4.2, 0x52c1, 3);
        if (dust > 0.54 && rng() < 0.78) continue;
      }
    } else {
      u = rng();
      v = rng();
    }

    // Power-law faint magnitude distribution
    const mag = rng() ** 3.0;
    const r = isLight ? 0.32 + mag * 0.55 : 0.22 + mag * 0.49;
    const alpha = isLight
      ? 0.09 + mag * 0.24
      : (inBand ? 0.09 : 0.07) + mag * (inBand ? 0.34 : 0.24);

    ctx.globalAlpha = alpha;
    ctx.fillStyle = colors[Math.floor(rng() * colors.length)];
    const x = u * w;
    const y = v * h;
    if (r <= 0.65) {
      const sz = r * 1.75;
      ctx.fillRect(x - sz * 0.5, y - sz * 0.5, sz, sz);
    } else {
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.restore();
}

function buildBackgroundCanvas(theme, width, height, dpr) {
  const w = Math.max(1, width);
  const h = Math.max(1, height);
  const scale = Math.max(1, dpr || 1);
  const off = document.createElement("canvas");
  off.width = Math.max(1, Math.round(w * scale));
  off.height = Math.max(1, Math.round(h * scale));
  const ctx = off.getContext("2d");
  if (!ctx) return off;

  const pal = PALETTES[theme] || PALETTES.dark;
  const isLight = theme === "light";

  ctx.save();
  ctx.scale(scale, scale);

  const maxDim = Math.max(w, h, 2);
  const minDim = Math.max(2, Math.min(w, h));
  const diagHalf = Math.max(2, Math.hypot(w, h) * 0.56);

  // 1. Sky / Archival Cream Paper base gradient
  const baseGrad = ctx.createRadialGradient(
    w * 0.5,
    h * 0.45,
    Math.max(1, minDim * 0.05),
    w * 0.5,
    h * 0.5,
    maxDim * 0.76
  );
  baseGrad.addColorStop(0, pal.bgCore);
  baseGrad.addColorStop(0.55, pal.bgMid);
  baseGrad.addColorStop(1, pal.bgEdge);
  ctx.fillStyle = baseGrad;
  ctx.fillRect(0, 0, w, h);

  if (w > 4 && h > 4) {
    // 2. Light theme archival laid-paper grain texture
    if (isLight) {
      const pat = ctx.createPattern(getPaperGrainTile(), "repeat");
      if (pat) {
        ctx.fillStyle = pat;
        ctx.fillRect(0, 0, w, h);
      }
    } else {
      // Barely perceptible deep-navy zenith/horizon airglow (no purple/neon blobs)
      const airglow = ctx.createLinearGradient(0, h, 0, 0);
      airglow.addColorStop(0, "rgba(18, 36, 66, 0.14)");
      airglow.addColorStop(0.32, "rgba(12, 24, 48, 0.04)");
      airglow.addColorStop(1, "rgba(4, 9, 20, 0)");
      ctx.fillStyle = airglow;
      ctx.fillRect(0, 0, w, h);
    }

    // 3. Procedural Milky Way band (dark star clouds + dust rift; light pale blue-grey + soft contours)
    drawMilkyWayBackdrop(ctx, theme, w, h);

    // 4. Baked static unresolved field micro-stars
    drawBakedMicroStars(ctx, theme, w, h);
  }

  // 5. Soft edge vignette (dark sky depth / printed archival plate edge)
  const vig = ctx.createRadialGradient(
    w * 0.5,
    h * 0.5,
    Math.max(1, Math.min(w, h) * 0.36),
    w * 0.5,
    h * 0.5,
    diagHalf
  );
  if (isLight) {
    vig.addColorStop(0, "rgba(116, 94, 60, 0)");
    vig.addColorStop(0.76, "rgba(116, 94, 60, 0.025)");
    vig.addColorStop(1, "rgba(104, 82, 50, 0.095)");
  } else {
    vig.addColorStop(0, "rgba(1, 3, 8, 0)");
    vig.addColorStop(0.72, "rgba(1, 3, 8, 0.18)");
    vig.addColorStop(1, "rgba(1, 2, 6, 0.52)");
  }
  ctx.fillStyle = vig;
  ctx.fillRect(0, 0, w, h);

  // Subtle engraved hairline atlas frame on light paper
  if (isLight && w > 80 && h > 80) {
    ctx.strokeStyle = "rgba(42, 60, 90, 0.10)";
    ctx.lineWidth = 1;
    ctx.strokeRect(8.5, 8.5, w - 17, h - 17);
  }

  ctx.restore();
  return off;
}

/* ---------- Realistic Magnitude Parallax Starfield ---------- */

function buildParallaxStars(width, height) {
  const area = Math.max(1, width) * Math.max(1, height);
  const total = clamp(Math.round(area / 3600), 110, 380);
  const rng = mulberry32(0x48414b49);
  const stars = [];

  for (let layerIdx = 0; layerIdx < PARALLAX_LAYERS.length; layerIdx += 1) {
    const layer = PARALLAX_LAYERS[layerIdx];
    const count =
      layerIdx === PARALLAX_LAYERS.length - 1
        ? Math.max(14, total - stars.length)
        : Math.round(total * layer.share);
    for (let i = 0; i < count; i += 1) {
      let u;
      let v;
      // 52% concentrated along Milky Way band, 48% across full sky
      if (rng() < 0.52) {
        const along = rng();
        const g = ((rng() + rng() + rng()) / 3 - 0.5) * 0.56;
        const len = Math.hypot(1.0, -0.68);
        const ax = 1.0 / len;
        const ay = -0.68 / len;
        const warp = 0.032 * Math.sin(along * 4.7 + 0.55) + 0.014 * Math.cos(along * 9.2 - 0.4);
        const perp = g + warp;
        const sAlong = (along - 0.5) * len;
        u = ((0.5 + sAlong * ax - perp * ay) % 1 + 1) % 1;
        v = ((0.5 + sAlong * ay + perp * ax) % 1 + 1) % 1;
      } else {
        u = rng();
        v = rng();
      }

      // Realistic steep magnitude power-law distribution (many faint, few bright)
      const magT = rng() ** 2.7;
      const r = layer.rMin + magT * (layer.rMax - layer.rMin);
      stars.push({
        u,
        v,
        r,
        parallax: layer.factor,
        darkAlpha: layer.darkAlphaMin + magT * (layer.darkAlphaMax - layer.darkAlphaMin),
        lightAlpha: layer.lightAlphaMin + magT * (layer.lightAlphaMax - layer.lightAlphaMin),
        colorIdx: Math.floor(rng() * 6),
        phase: rng() * Math.PI * 2,
        speed: 0.75 + rng() * 1.45,
        scintAmp: 0.14 + (1 - magT) * 0.14,
        sparkle: layerIdx === 2 && magT > 0.68,
      });
    }
  }
  return stars;
}

function drawParallaxStars(ctx, stars, theme, width, height, camX, camY, t, reducedMotion) {
  if (!stars || !stars.length || width <= 1 || height <= 1) return;
  const pal = PALETTES[theme] || PALETTES.dark;
  const colors = pal.starColors;
  const isLight = theme === "light";

  ctx.save();
  for (let i = 0; i < stars.length; i += 1) {
    const s = stars[i];
    const sx = (((s.u * width + camX * s.parallax) % width) + width) % width;
    const sy = (((s.v * height + camY * s.parallax) % height) + height) % height;

    // Gentle scintillation in dark night sky (off under reduced motion; printed ink stays steady in light)
    const tw =
      isLight || reducedMotion
        ? 1.0
        : 1.0 - s.scintAmp + s.scintAmp * (0.5 + 0.5 * Math.sin(t * s.speed + s.phase));
    const a = (isLight ? s.lightAlpha : s.darkAlpha) * tw;

    ctx.globalAlpha = a;
    ctx.fillStyle = colors[s.colorIdx % colors.length];

    if (s.r <= 0.85) {
      const sz = s.r * 1.7;
      ctx.fillRect(sx - sz * 0.5, sy - sz * 0.5, sz, sz);
    } else {
      ctx.beginPath();
      ctx.arc(sx, sy, s.r, 0, Math.PI * 2);
      ctx.fill();

      // Rare brightest dark background stars: pinpoint hot core + delicate tapered 4-pt glint
      if (!isLight && s.sparkle) {
        const arm = s.r * (2.6 + (reducedMotion ? 0.2 : 0.4 * tw));
        ctx.globalAlpha = a * 0.45;
        ctx.beginPath();
        ctx.moveTo(sx - arm, sy);
        ctx.lineTo(sx, sy - 0.55);
        ctx.lineTo(sx + arm, sy);
        ctx.lineTo(sx, sy + 0.55);
        ctx.closePath();
        ctx.moveTo(sx, sy - arm);
        ctx.lineTo(sx + 0.55, sy);
        ctx.lineTo(sx, sy + arm);
        ctx.lineTo(sx - 0.55, sy);
        ctx.closePath();
        ctx.fill();

        ctx.globalAlpha = a * 0.88;
        ctx.fillStyle = "#ffffff";
        ctx.beginPath();
        ctx.arc(sx, sy, s.r * 0.46, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }
  ctx.restore();
}

/* ---------- Offscreen Pre-Rendered Star & Halo Sprites ---------- */

function drawTaperedSpike(ctx, cx, cy, angle, length, halfW, colorHex, peakAlpha, withFilament = true) {
  ctx.save();
  ctx.translate(cx, cy);
  ctx.rotate(angle);

  const grad = ctx.createLinearGradient(-length, 0, length, 0);
  grad.addColorStop(0, hexToRgba(colorHex, 0));
  grad.addColorStop(0.22, hexToRgba(colorHex, peakAlpha * 0.34));
  grad.addColorStop(0.42, hexToRgba(colorHex, peakAlpha * 0.82));
  grad.addColorStop(0.5, hexToRgba("#ffffff", Math.min(1, peakAlpha * 1.05)));
  grad.addColorStop(0.58, hexToRgba(colorHex, peakAlpha * 0.82));
  grad.addColorStop(0.78, hexToRgba(colorHex, peakAlpha * 0.34));
  grad.addColorStop(1, hexToRgba(colorHex, 0));

  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.moveTo(-length, 0);
  ctx.quadraticCurveTo(-length * 0.22, -halfW * 0.42, 0, -halfW);
  ctx.quadraticCurveTo(length * 0.22, -halfW * 0.42, length, 0);
  ctx.quadraticCurveTo(length * 0.22, halfW * 0.42, 0, halfW);
  ctx.quadraticCurveTo(-length * 0.22, halfW * 0.42, -length, 0);
  ctx.closePath();
  ctx.fill();

  // Razor-sharp incandescent white inner needle filament for crisp optical spikes
  if (withFilament) {
    const fLen = length * 0.82;
    const fHw = Math.max(1.2, halfW * 0.38);
    const fGrad = ctx.createLinearGradient(-fLen, 0, fLen, 0);
    fGrad.addColorStop(0, "rgba(255, 255, 255, 0)");
    fGrad.addColorStop(0.32, `rgba(255, 255, 255, ${(peakAlpha * 0.48).toFixed(3)})`);
    fGrad.addColorStop(0.5, `rgba(255, 255, 255, ${Math.min(1, peakAlpha * 0.98).toFixed(3)})`);
    fGrad.addColorStop(0.68, `rgba(255, 255, 255, ${(peakAlpha * 0.48).toFixed(3)})`);
    fGrad.addColorStop(1, "rgba(255, 255, 255, 0)");
    ctx.fillStyle = fGrad;
    ctx.beginPath();
    ctx.moveTo(-fLen, 0);
    ctx.lineTo(0, -fHw);
    ctx.lineTo(fLen, 0);
    ctx.lineTo(0, fHw);
    ctx.closePath();
    ctx.fill();
  }
  ctx.restore();
}

export function buildNodeSprite(theme, kind, magBucket = 2, variant = "normal") {
  const off = document.createElement("canvas");
  off.width = SPRITE_SIZE;
  off.height = SPRITE_SIZE;
  const ctx = off.getContext("2d");
  if (!ctx) return off;

  const pal = PALETTES[theme] || PALETTES.dark;
  const style = pal.kinds[kind] || pal.kinds.fact;
  const isLight = theme === "light";
  const cx = SPRITE_HALF;
  const cy = SPRITE_HALF;
  const R = SPRITE_BODY_R;
  const bucket = clamp(Math.round(magBucket), 0, 4);

  if (isLight) {
    // PRINTED STAR ATLAS: solid ink disc + paper-coloured knockout halo; ZERO glow
    const knockoutR = R * (bucket <= 1 ? 1.56 : 1.66);
    ctx.fillStyle = pal.paperKnockout;
    ctx.beginPath();
    ctx.arc(cx, cy, knockoutR, 0, Math.PI * 2);
    ctx.fill();

    // Brightest entity hubs and Zone K guide stars (mag 0/1) get delicate engraved 4-point compass/star ticks in ink
    if ((kind === "entity" || String(kind).startsWith("knowledge_")) && bucket <= 1) {
      const tickLen = R * (bucket === 0 ? 2.25 : 1.9);
      const tickHalfW = R * 0.14;
      // Paper knockout behind ticks so constellation lines don't clash
      ctx.fillStyle = pal.paperKnockout;
      for (const ang of [0, Math.PI / 2]) {
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate(ang);
        ctx.beginPath();
        ctx.moveTo(-tickLen - 3, 0);
        ctx.lineTo(0, -tickHalfW - 3);
        ctx.lineTo(tickLen + 3, 0);
        ctx.lineTo(0, tickHalfW + 3);
        ctx.closePath();
        ctx.fill();
        ctx.restore();
      }
      ctx.fillStyle = style.fill;
      for (const ang of [0, Math.PI / 2]) {
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate(ang);
        ctx.beginPath();
        ctx.moveTo(-tickLen, 0);
        ctx.lineTo(0, -tickHalfW);
        ctx.lineTo(tickLen, 0);
        ctx.lineTo(0, tickHalfW);
        ctx.closePath();
        ctx.fill();
        ctx.restore();
      }
    }

    // Crisp solid archival ink disc
    ctx.fillStyle = style.fill;
    ctx.beginPath();
    ctx.arc(cx, cy, R, 0, Math.PI * 2);
    ctx.fill();

    // Fine engraved rim edge for plate sharpness
    ctx.strokeStyle = hexToRgba(style.rim, 0.55);
    ctx.lineWidth = Math.max(1.2, R * 0.08);
    ctx.stroke();

    return off;
  }

  // DARK PLANETARIUM: realistic optical point star (Airy/Gaussian glow + spikes + hot core)
  const glowMultByBucket = [4.7, 3.8, 3.1, 2.5, 2.1];
  const glowAlphaByBucket = [0.48, 0.41, 0.35, 0.29, 0.22];
  const baseGlowR = R * glowMultByBucket[bucket];
  const baseGlowA = glowAlphaByBucket[bucket];

  // 1. Optional diagnostic/search tint outer aura
  if (variant === "search" || variant === "xray") {
    const auraColor = variant === "search" ? pal.searchRing : pal.xrayWarn;
    const auraR = Math.min(SPRITE_HALF - 4, baseGlowR * 1.22);
    const auraGrad = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, auraR);
    auraGrad.addColorStop(0, hexToRgba(auraColor, 0.44));
    auraGrad.addColorStop(0.38, hexToRgba(auraColor, 0.15));
    auraGrad.addColorStop(0.75, hexToRgba(auraColor, 0.035));
    auraGrad.addColorStop(1, hexToRgba(auraColor, 0));
    ctx.fillStyle = auraGrad;
    ctx.beginPath();
    ctx.arc(cx, cy, auraR, 0, Math.PI * 2);
    ctx.fill();
  }

  // 2. Soft Gaussian / Airy optical halo in spectral color
  const glowR = Math.min(SPRITE_HALF - 4, baseGlowR);
  const glowGrad = ctx.createRadialGradient(cx, cy, R * 0.10, cx, cy, glowR);
  glowGrad.addColorStop(0, hexToRgba(style.fill, baseGlowA));
  glowGrad.addColorStop(0.22, hexToRgba(style.fill, baseGlowA * 0.50));
  glowGrad.addColorStop(0.50, hexToRgba(style.fill, baseGlowA * 0.16));
  glowGrad.addColorStop(0.78, hexToRgba(style.fill, baseGlowA * 0.035));
  glowGrad.addColorStop(1, hexToRgba(style.fill, 0));
  ctx.fillStyle = glowGrad;
  ctx.beginPath();
  ctx.arc(cx, cy, glowR, 0, Math.PI * 2);
  ctx.fill();

  // 3. Tapered 4-point diffraction spikes (plus faint 45° secondary pair on mag 0 hubs)
  if (bucket <= 3) {
    const spikeSpecs = [
      { len: R * 6.8, hw: R * 0.29, alpha: 0.96, diagLen: R * 3.2, diagAlpha: 0.42, fil: true }, // mag 0: entity hubs
      { len: R * 5.0, hw: R * 0.23, alpha: 0.86, diagLen: R * 2.1, diagAlpha: 0.22, fil: true }, // mag 1: bright stars
      { len: R * 3.1, hw: R * 0.16, alpha: 0.62, diagLen: 0, diagAlpha: 0, fil: false },          // mag 2: medium stars
      { len: R * 1.9, hw: R * 0.12, alpha: 0.34, diagLen: 0, diagAlpha: 0, fil: false },          // mag 3: faint glint
    ];
    const sp = spikeSpecs[bucket];
    if (sp.diagLen > 0) {
      drawTaperedSpike(ctx, cx, cy, Math.PI / 4, sp.diagLen, sp.hw * 0.62, style.fill, sp.diagAlpha, false);
      drawTaperedSpike(ctx, cx, cy, (3 * Math.PI) / 4, sp.diagLen, sp.hw * 0.62, style.fill, sp.diagAlpha, false);
    }
    drawTaperedSpike(ctx, cx, cy, 0, sp.len, sp.hw, style.fill, sp.alpha, sp.fil);
    drawTaperedSpike(ctx, cx, cy, Math.PI / 2, sp.len, sp.hw, style.fill, sp.alpha, sp.fil);
  }

  // 4. Tight luminous spectral chromosphere disc + incandescent hot white core
  const bodyR = R * (bucket === 0 ? 1.12 : bucket === 1 ? 1.04 : bucket === 4 ? 0.88 : 0.96);
  const coreGrad = ctx.createRadialGradient(cx, cy, 0, cx, cy, bodyR);
  coreGrad.addColorStop(0, "#ffffff");
  coreGrad.addColorStop(bucket <= 1 ? 0.34 : 0.26, style.core);
  coreGrad.addColorStop(0.60, style.fill);
  coreGrad.addColorStop(0.86, hexToRgba(style.fill, 0.42));
  coreGrad.addColorStop(1, hexToRgba(style.fill, 0));
  ctx.fillStyle = coreGrad;
  ctx.beginPath();
  ctx.arc(cx, cy, bodyR, 0, Math.PI * 2);
  ctx.fill();

  // Crisp incandescent pinpoint center
  const pinR = R * (bucket === 0 ? 0.42 : bucket === 1 ? 0.38 : bucket === 4 ? 0.30 : 0.34);
  ctx.fillStyle = "#ffffff";
  ctx.globalAlpha = bucket === 4 ? 0.82 : 0.98;
  ctx.beginPath();
  ctx.arc(cx, cy, pinR, 0, Math.PI * 2);
  ctx.fill();

  return off;
}

// Keep the original star atlas authoritative for Canvas, WebGL and the key.
export function starKind(node, domain) {
  if (node.kind === "self_fact" && domain === "world" && nodeHasPublicLens(node)) return "public_experience";
  if (node.kind === "knowledge_doc" && String(node.meta?.modality || "").toLowerCase() === "image") return "knowledge_media";
  return Object.hasOwn(PALETTES.dark.kinds, node.kind) ? node.kind : "fact";
}

export function starMarker(node, kind) {
  if (kind === "notebook" && node.pinned) return "pin";
  if (kind === "self_fact" && nodeHasPublicLens(node)) return "lens";
  return "";
}

export function starStyle(theme, kind) {
  const kinds = PALETTES[theme].kinds;
  return kinds[kind] || kinds.fact;
}

function drawStarMarker(ctx, n, vr, scaleSqrt, alpha, pal, style, isDark, publicLens) {
  // Atlas-standard secondary markers (distinguish kind even in monochrome!)
  if (n.kind === "episode") {
    // Variable star symbol: fine concentric outer ring
    const varR = vr * 1.95 + 2.2;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = isDark ? hexToRgba(style.ring, 0.72) : hexToRgba(style.fill, 0.74);
    ctx.lineWidth = 0.95 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(n.x, n.y, varR, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  } else if (n.kind === "notebook" && n.pinned) {
    // Double-star symbol: short crisp bisecting tick line tilted at 26°
    const barLen = vr * 2.15 + 3.0;
    const ang = 0.45;
    const ca = Math.cos(ang);
    const sa = Math.sin(ang);
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = isDark ? hexToRgba(style.ring, 0.85) : hexToRgba(style.fill, 0.85);
    ctx.lineWidth = 1.15 / scaleSqrt;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(n.x - ca * barLen, n.y - sa * barLen);
    ctx.lineTo(n.x + ca * barLen, n.y + sa * barLen);
    ctx.stroke();
    ctx.restore();
  } else if (n.kind === "session") {
    // Isolated Zone 1 open-cluster symbol: faint fine dashed circle
    const sesR = vr * 2.05 + 2.6;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = isDark ? hexToRgba(style.ring, 0.64) : hexToRgba(style.fill, 0.66);
    ctx.lineWidth = 0.95 / scaleSqrt;
    ctx.setLineDash([2.8, 2.8]);
    ctx.beginPath();
    ctx.arc(n.x, n.y, sesR, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  } else if (n.kind === "knowledge_doc") {
    // Whisper-delicate concentric astrolabe halo ring around literature/figure guide stars
    const kRingR = vr * 1.88 + 2.0;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = isDark ? hexToRgba(style.ring, 0.44) : hexToRgba(style.fill, 0.48);
    ctx.lineWidth = 0.85 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(n.x, n.y, kRingR, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  } else if (publicLens) {
    // Subtle emerald halo ring + pinpoint accent distinguishing public-shareable Self stars
    const pubStyle = pal.kinds.public_experience;
    const pubRingR = vr * 1.78 + 2.1;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = isDark ? hexToRgba(pubStyle.ring, 0.72) : hexToRgba(pubStyle.fill, 0.72);
    ctx.lineWidth = 0.92 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(n.x, n.y, pubRingR, 0, Math.PI * 2);
    ctx.stroke();
    const dotAng = -Math.PI * 0.25;
    ctx.fillStyle = pubStyle.fill;
    ctx.beginPath();
    ctx.arc(
      n.x + Math.cos(dotAng) * pubRingR,
      n.y + Math.sin(dotAng) * pubRingR,
      Math.max(1.4, 2.0 / scaleSqrt),
      0,
      Math.PI * 2
    );
    ctx.fill();
    ctx.restore();
  }
}

// Rasterize at a representative chart scale for projected WebGL points and
// the small legend swatches. The live 2D chart keeps drawing at its own zoom.
export function paintStarStamp(ctx, sprite, kind, theme, radius, marker) {
  const pal = PALETTES[theme];
  const half = radius * SPRITE_DRAW_RATIO;
  ctx.drawImage(sprite, -half, -half, half * 2, half * 2);
  const n = { kind: kind === "knowledge_media" ? "knowledge_doc" : kind, x: 0, y: 0, pinned: marker === "pin" };
  drawStarMarker(ctx, n, radius, 1, 1, pal, pal.kinds[kind], theme === "dark", marker === "lens");
}

function buildHaloSprite(theme, kind) {
  const off = document.createElement("canvas");
  off.width = HALO_SIZE;
  off.height = HALO_SIZE;
  const ctx = off.getContext("2d");
  if (!ctx || theme === "light") return off;

  const pal = PALETTES[theme] || PALETTES.dark;
  const style = pal.kinds[kind] || pal.kinds.fact;
  const cx = HALO_HALF;
  const cy = HALO_HALF;

  const grad = ctx.createRadialGradient(cx, cy, HALO_BODY_R * 0.35, cx, cy, HALO_HALF);
  grad.addColorStop(0, hexToRgba(style.ring, 0.44));
  grad.addColorStop(0.45, hexToRgba(style.fill, 0.16));
  grad.addColorStop(1, hexToRgba(style.fill, 0));
  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.arc(cx, cy, HALO_HALF, 0, Math.PI * 2);
  ctx.fill();
  return off;
}

function resolveNebulaLobes(neb) {
  const keyStr = String(neb.key ?? neb.name ?? neb.index ?? 0);
  const s1 = hashString(keyStr);
  const s2 = hashString(`${keyStr}:lobe`);
  const fallbackRot = Number.isFinite(neb.rot)
    ? neb.rot
    : Math.atan2(Number.isFinite(neb.y) ? neb.y : 0, Number.isFinite(neb.x) ? neb.x : 1) +
      Math.PI * 0.5 -
      (0.30 + (s1 - 0.5) * 0.36);

  if (Array.isArray(neb.lobes) && neb.lobes.length > 0) {
    const clean = [];
    for (let i = 0; i < neb.lobes.length && clean.length < 6; i += 1) {
      const l = neb.lobes[i];
      if (!l) continue;
      const rx = Number(l.rx);
      const ry = Number(l.ry);
      if (!Number.isFinite(rx) || !Number.isFinite(ry) || rx <= 0 || ry <= 0) continue;
      clean.push({
        dx: Number.isFinite(l.dx) ? l.dx : 0,
        dy: Number.isFinite(l.dy) ? l.dy : 0,
        rx: Math.max(28, rx),
        ry: Math.max(22, ry),
        rot: Number.isFinite(l.rot) ? l.rot : fallbackRot,
        alpha: Number.isFinite(l.alpha) ? l.alpha : 0.72,
        hueShift: Number.isFinite(l.hueShift) ? l.hueShift : 0,
      });
    }
    if (clean.length > 0) return clean;
  }

  // Graceful 4-lobe curved-spine fallback when neb.lobes is absent
  const baseRx = Math.max(110, Number(neb.rx) || 165);
  const baseRy = Math.max(90, Number(neb.ry) || 135);
  const halfLen = Math.max(baseRx, baseRy) * (0.82 + 0.16 * s1);
  const crossW = Math.min(baseRx, baseRy) * (0.52 + 0.12 * s2);
  const tx = Math.cos(fallbackRot);
  const ty = Math.sin(fallbackRot);
  let nx = -ty;
  let ny = tx;
  if ((neb.x || 0) * nx + (neb.y || 0) * ny > 0) {
    nx = -nx;
    ny = -ny;
  }
  const bend = halfLen * (0.18 + 0.14 * s2);
  const specs = [
    { s: -0.68, cross: -0.18, rMul: 0.74, yMul: 0.78, rotOff: -0.22, alpha: 0.64, hueShift: -16 },
    { s: -0.18, cross: 0.10, rMul: 0.96, yMul: 1.02, rotOff: -0.06, alpha: 0.96, hueShift: 0 },
    { s: 0.30, cross: -0.08, rMul: 0.88, yMul: 0.92, rotOff: 0.08, alpha: 0.86, hueShift: 14 },
    { s: 0.76, cross: 0.16, rMul: 0.66, yMul: 0.72, rotOff: 0.24, alpha: 0.54, hueShift: 24 },
  ];
  return specs.map((sp) => {
    const curveOff = (1 - sp.s * sp.s) * bend + sp.cross * crossW;
    const along = sp.s * halfLen;
    return {
      dx: tx * along + nx * curveOff,
      dy: ty * along + ny * curveOff,
      rx: Math.max(48, halfLen * 0.56 * sp.rMul),
      ry: Math.max(38, crossW * 0.95 * sp.yMul),
      rot: fallbackRot + sp.rotOff,
      alpha: sp.alpha,
      hueShift: sp.hueShift,
    };
  });
}

function buildNebulaSprite(theme, neb, domainView = "all") {
  const isDark = theme === "dark";
  const isSelfNeb = Boolean(neb?.isSelfNebula);
  const isSelfWorldLens = isSelfNeb && domainView === "world";
  const hue = isSelfWorldLens
    ? Number.isFinite(neb.worldHue)
      ? neb.worldHue
      : 162
    : Number.isFinite(neb.hue)
      ? neb.hue
      : isSelfNeb
        ? 296
        : 210;
  const lobes = resolveNebulaLobes(neb);
  const puffScale = isDark ? 1.70 : 1.60;
  const envScale = 0.92;

  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  let envMinX = Infinity;
  let envMaxX = -Infinity;
  let envMinY = Infinity;
  let envMaxY = -Infinity;

  for (const l of lobes) {
    const cr = Math.cos(l.rot);
    const sr = Math.sin(l.rot);
    const pRx = l.rx * puffScale;
    const pRy = l.ry * puffScale;
    const pEx = Math.hypot(pRx * cr, pRy * sr);
    const pEy = Math.hypot(pRx * sr, pRy * cr);
    minX = Math.min(minX, l.dx - pEx);
    maxX = Math.max(maxX, l.dx + pEx);
    minY = Math.min(minY, l.dy - pEy);
    maxY = Math.max(maxY, l.dy + pEy);

    const eRx = l.rx * envScale;
    const eRy = l.ry * envScale;
    const eEx = Math.hypot(eRx * cr, eRy * sr);
    const eEy = Math.hypot(eRx * sr, eRy * cr);
    envMinX = Math.min(envMinX, l.dx - eEx);
    envMaxX = Math.max(envMaxX, l.dx + eEx);
    envMinY = Math.min(envMinY, l.dy - eEy);
    envMaxY = Math.max(envMaxY, l.dy + eEy);
  }

  // Incorporate explicit spine control points into the header envelope & hover hairline
  let spineRel = null;
  if (
    neb.spine &&
    Array.isArray(neb.spine.p0) &&
    Array.isArray(neb.spine.p1) &&
    Array.isArray(neb.spine.p2) &&
    Number.isFinite(neb.spine.p0[0]) &&
    Number.isFinite(neb.spine.p0[1]) &&
    Number.isFinite(neb.spine.p1[0]) &&
    Number.isFinite(neb.spine.p1[1]) &&
    Number.isFinite(neb.spine.p2[0]) &&
    Number.isFinite(neb.spine.p2[1])
  ) {
    const p0 = [neb.spine.p0[0] - neb.x, neb.spine.p0[1] - neb.y];
    const p1 = [neb.spine.p1[0] - neb.x, neb.spine.p1[1] - neb.y];
    const p2 = [neb.spine.p2[0] - neb.x, neb.spine.p2[1] - neb.y];
    spineRel = { p0, p1, p2 };
    for (const pt of [p0, p1, p2]) {
      envMinX = Math.min(envMinX, pt[0] - 32);
      envMaxX = Math.max(envMaxX, pt[0] + 32);
      envMinY = Math.min(envMinY, pt[1] - 32);
      envMaxY = Math.max(envMaxY, pt[1] + 32);
    }
  } else if (lobes.length >= 2) {
    const first = lobes[0];
    const mid = lobes[Math.floor(lobes.length / 2)];
    const last = lobes[lobes.length - 1];
    spineRel = {
      p0: [first.dx, first.dy],
      p1: [mid.dx, mid.dy],
      p2: [last.dx, last.dy],
    };
  }

  // Respect rotated base envelope as a minimum floor for sparse clouds
  const baseRx = Math.max(90, Number(neb.rx) || 140);
  const baseRy = Math.max(80, Number(neb.ry) || 120);
  const baseRot = Number.isFinite(neb.rot) ? neb.rot : 0;
  const rotBaseRx = Math.hypot(baseRx * Math.cos(baseRot), baseRy * Math.sin(baseRot)) * 0.78;
  const rotBaseRy = Math.hypot(baseRx * Math.sin(baseRot), baseRy * Math.cos(baseRot)) * 0.78;
  const effRx = Math.max(rotBaseRx, Math.abs(envMinX), Math.abs(envMaxX));
  const effRy = Math.max(rotBaseRy, Math.abs(envMinY), Math.abs(envMaxY));
  if (!Number.isFinite(envMinY)) envMinY = -effRy;
  if (!Number.isFinite(envMaxY)) envMaxY = effRy;

  const padW = 14;
  const worldW = Math.max(48, maxX - minX + padW * 2);
  const worldH = Math.max(48, maxY - minY + padW * 2);
  const offsetX = minX - padW;
  const offsetY = minY - padW;
  const pxScale = Math.min(1.0, NEBULA_SPRITE_MAX_SIDE / Math.max(worldW, worldH));
  const cw = clamp(Math.ceil(worldW * pxScale), 32, NEBULA_SPRITE_MAX_SIDE);
  const ch = clamp(Math.ceil(worldH * pxScale), 32, NEBULA_SPRITE_MAX_SIDE);

  const off = document.createElement("canvas");
  off.width = cw;
  off.height = ch;
  const ctx = off.getContext("2d");
  if (!ctx) {
    return { canvas: off, offsetX, offsetY, worldW, worldH, effRx, effRy, envMinY, envMaxY, spineRel };
  }

  let maxLobeAlpha = 0;
  for (const l of lobes) {
    if (l.alpha > maxLobeAlpha) maxLobeAlpha = l.alpha;
  }
  const isRawOpacity = maxLobeAlpha > 0 && maxLobeAlpha <= 0.24;

  ctx.save();
  ctx.scale(cw / worldW, ch / worldH);
  ctx.translate(-offsetX, -offsetY);

  // Pre-bake at NEBULA_HOVER_BOOST intensity so per-frame globalAlpha stays strictly in [0, 1]
  for (let i = 0; i < lobes.length; i += 1) {
    const l = lobes[i];
    const weight = isRawOpacity ? clamp(l.alpha / 0.14, 0.22, 1.25) : clamp(l.alpha, 0.22, 1.25);
    const lHue = (((hue + (isDark ? l.hueShift : l.hueShift * 0.85)) % 360) + 360) % 360;

    ctx.save();
    ctx.translate(l.dx, l.dy);
    ctx.rotate(l.rot);

    if (isDark) {
      const basePeak = isSelfNeb ? (isSelfWorldLens ? 0.194 : 0.184) : 0.198;
      const peak = basePeak * weight * NEBULA_HOVER_BOOST;
      const mainSat = isSelfNeb ? (isSelfWorldLens ? 74 : 74) : 76;
      const mainLight = isSelfNeb ? (isSelfWorldLens ? 54 : 58) : 57;
      const midLight = isSelfNeb ? (isSelfWorldLens ? 48 : 53) : 52;
      const tailHueShift = isSelfNeb ? (isSelfWorldLens ? 14 : 18) : 8;
      ctx.save();
      ctx.scale(l.rx * puffScale, l.ry * puffScale);
      const gMain = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
      gMain.addColorStop(0, `hsla(${lHue}, ${mainSat}%, ${mainLight}%, ${peak.toFixed(4)})`);
      gMain.addColorStop(0.38, `hsla(${lHue}, ${mainSat - 2}%, ${midLight}%, ${(peak * 0.58).toFixed(4)})`);
      gMain.addColorStop(0.70, `hsla(${(lHue + tailHueShift) % 360}, 68%, 46%, ${(peak * 0.19).toFixed(4)})`);
      gMain.addColorStop(1, `hsla(${lHue}, 62%, 40%, 0)`);
      ctx.fillStyle = gMain;
      ctx.beginPath();
      ctx.arc(0, 0, 1, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      if (weight >= 0.60) {
        const sign = i % 2 === 0 ? 1 : -1;
        const wHue = isSelfNeb
          ? isSelfWorldLens
            ? (lHue + 18 * sign + 360) % 360
            : (lHue + (sign > 0 ? 22 : -14) + 360) % 360
          : (lHue + 16 * sign + 360) % 360;
        const wPeak = peak * (isSelfNeb ? 0.44 : 0.40);
        ctx.save();
        ctx.translate(l.rx * 0.15 * sign, -l.ry * 0.12 * sign);
        ctx.scale(l.rx * 0.66, l.ry * 0.50);
        const gWisp = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
        gWisp.addColorStop(0, `hsla(${wHue}, ${isSelfNeb ? 76 : 72}%, ${isSelfNeb ? 59 : 55}%, ${wPeak.toFixed(4)})`);
        gWisp.addColorStop(0.54, `hsla(${wHue}, 68%, 47%, ${(wPeak * 0.36).toFixed(4)})`);
        gWisp.addColorStop(1, `hsla(${wHue}, 62%, 41%, 0)`);
        ctx.fillStyle = gWisp;
        ctx.beginPath();
        ctx.arc(0, 0, 1, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    } else {
      // Light Printed Star Atlas: irregular multi-lobe archival watercolor washes (zero ring outlines)
      const peak = (isSelfNeb ? 0.132 : 0.128) * weight * NEBULA_HOVER_BOOST;
      const washSat = isSelfNeb ? (isSelfWorldLens ? 48 : 46) : 44;
      const washLight = isSelfNeb ? (isSelfWorldLens ? 39 : 44) : 46;
      ctx.save();
      ctx.scale(l.rx * puffScale, l.ry * puffScale);
      const gWash = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
      gWash.addColorStop(0, `hsla(${lHue}, ${washSat}%, ${washLight}%, ${peak.toFixed(4)})`);
      gWash.addColorStop(0.48, `hsla(${lHue}, ${washSat - 4}%, ${washLight + 3}%, ${(peak * 0.54).toFixed(4)})`);
      gWash.addColorStop(0.80, `hsla(${(lHue + (isSelfNeb ? 12 : 6)) % 360}, 36%, 52%, ${(peak * 0.16).toFixed(4)})`);
      gWash.addColorStop(1, `hsla(${lHue}, 34%, 54%, 0)`);
      ctx.fillStyle = gWash;
      ctx.beginPath();
      ctx.arc(0, 0, 1, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      if (weight >= 0.62) {
        const sign = i % 2 === 0 ? 1 : -1;
        const wHue = (lHue + (isSelfNeb ? 16 : 12) * sign + 360) % 360;
        const wPeak = peak * 0.34;
        ctx.save();
        ctx.translate(-l.rx * 0.14 * sign, l.ry * 0.11 * sign);
        ctx.scale(l.rx * 0.68, l.ry * 0.54);
        const gTint = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
        gTint.addColorStop(0, `hsla(${wHue}, ${washSat - 2}%, ${washLight + 1}%, ${wPeak.toFixed(4)})`);
        gTint.addColorStop(0.58, `hsla(${wHue}, 36%, 50%, ${(wPeak * 0.34).toFixed(4)})`);
        gTint.addColorStop(1, `hsla(${wHue}, 34%, 54%, 0)`);
        ctx.fillStyle = gTint;
        ctx.beginPath();
        ctx.arc(0, 0, 1, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }
    }

    ctx.restore();
  }

  ctx.restore();
  return { canvas: off, offsetX, offsetY, worldW, worldH, effRx, effRy, envMinY, envMaxY, spineRel };
}

/* ---------- Planetarium & Star-Atlas Target Reticles ---------- */

function drawTargetReticle(ctx, x, y, radius, color, lineWidth, t, reduced, isPrimary, damage) {
  const pulse = reduced || !isPrimary ? 1.0 : 1.0 + 0.045 * Math.sin(t * 2.4);
  const rot = reduced || !isPrimary ? 0 : t * 0.38;
  const r = radius * pulse;
  const tickOut = isPrimary ? r * 1.18 : r;
  damage?.circle(x, y, tickOut + lineWidth / 2);

  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(rot);
  ctx.strokeStyle = color;
  ctx.lineWidth = lineWidth;
  ctx.lineCap = "round";

  // 4 curved planetarium corner bracket arcs
  const arcHalf = isPrimary ? 0.31 : 0.24;
  for (let i = 0; i < 4; i += 1) {
    const mid = (Math.PI / 4) + (i * Math.PI) / 2;
    ctx.beginPath();
    ctx.arc(0, 0, r, mid - arcHalf, mid + arcHalf);
    ctx.stroke();
  }

  // 4 delicate cardinal crosshair ticks (primary selection only)
  if (isPrimary) {
    const tickIn = r * 0.72;
    ctx.lineWidth = lineWidth * 0.85;
    ctx.beginPath();
    for (let i = 0; i < 4; i += 1) {
      const ang = (i * Math.PI) / 2;
      const ca = Math.cos(ang);
      const sa = Math.sin(ang);
      ctx.moveTo(ca * tickIn, sa * tickIn);
      ctx.lineTo(ca * tickOut, sa * tickOut);
    }
    ctx.stroke();
  }
  ctx.restore();
}

function drawSearchReticle(ctx, x, y, radius, color, lineWidth, t, reduced, rank, damage) {
  ctx.save();
  ctx.strokeStyle = color;
  ctx.lineWidth = lineWidth;
  ctx.lineCap = "round";

  // Crisp static / gently breathing inner reticle brackets
  const rInner = radius * (reduced ? 1.0 : 1.0 + 0.04 * Math.sin(t * 3.0 + rank));
  let extent = rInner;
  const arcHalf = 0.28;
  for (let i = 0; i < 4; i += 1) {
    const mid = (Math.PI / 4) + (i * Math.PI) / 2;
    ctx.beginPath();
    ctx.arc(x, y, rInner, mid - arcHalf, mid + arcHalf);
    ctx.stroke();
  }

  // Inward-focusing soft search lock ring (disabled in reduced motion)
  if (!reduced) {
    const pulse = (t * 0.78 + rank * 0.22) % 1;
    const inv = 1 - pulse;
    ctx.globalAlpha *= Math.sin(pulse * Math.PI) * 0.72;
    ctx.lineWidth = lineWidth * 0.85;
    ctx.beginPath();
    const outer = radius + inv * 14;
    extent = Math.max(extent, outer);
    ctx.arc(x, y, outer, 0, Math.PI * 2);
    ctx.stroke();
  }
  damage?.circle(x, y, extent + lineWidth / 2);
  ctx.restore();
}

/**
 * Purely synthetic decorative starfield rendered behind the unauthenticated Login Gate
 * (ZERO real memory data!).
 * Reuses the cached Milky Way / cream star-atlas backdrop + realistic magnitude parallax
 * starfield + faint desaturated constellation lines.
 */
export class AmbientStarfield {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas ? canvas.getContext("2d") : null;
    this.width = 1;
    this.height = 1;
    this.dpr = 1;
    this.running = false;
    this.rafId = null;
    this._ambientTimer = null;
    this._lastFrameTime = 0;
    this.clock = 0;

    this._bgCanvas = null;
    this._bgKey = "";
    this._parallaxStars = [];
    this._parallaxKey = "";
    this._orbSprites = new Map();
    this._cachedTheme = null;

    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    this._reducedMql =
      typeof window !== "undefined" && typeof window.matchMedia === "function"
        ? window.matchMedia("(prefers-reduced-motion: reduce)")
        : null;
    this.reducedMotion = Boolean(this._reducedMql && this._reducedMql.matches);
    this._dprMql = null;
    this._themeObserver = null;

    this.stars = [];
    this._initStars();

    this._onResize = () => this.resize();
    this._onVisibilityChange = () => this._handleVisibilityChange();
    this._onReducedMotionChange = (ev) => {
      this.reducedMotion = Boolean(ev.matches);
      this._cancelScheduledFrame();
      if (this.running && !this._docHidden) {
        this._lastFrameTime = performance.now();
        this._requestRender();
      }
    };
    this._onDprChange = () => {
      this._watchDpr();
      this.resize();
    };
    this._boundTick = (now) => this._tick(now);
  }

  _initStars() {
    const rng = mulberry32(0x4c4f4749);
    const count = 46;
    const kinds = ["entity", "fact", "fact", "fact", "episode", "notebook", "note", "event"];
    this.stars = [];
    for (let i = 0; i < count; i += 1) {
      const kind = kinds[i % kinds.length];
      const magT = rng() ** 2.1;
      const magBucket = kind === "entity" ? (magT > 0.45 ? 0 : 1) : magT > 0.72 ? 1 : magT > 0.34 ? 2 : 3;
      const r =
        magBucket === 0
          ? 5.2 + rng() * 1.4
          : magBucket === 1
            ? 3.8 + rng() * 1.1
            : magBucket === 2
              ? 2.8 + rng() * 0.9
              : 1.9 + rng() * 0.7;
      const angle = rng() * Math.PI * 2;
      const radius = 0.08 + Math.sqrt(rng()) * 0.68;
      this.stars.push({
        x: 0.5 + Math.cos(angle) * radius,
        y: 0.5 + Math.sin(angle) * radius,
        angle,
        radius,
        radialSpeed: 0.00045 + rng() * 0.00055,
        angularSpeed: 0.00024 + rng() * 0.00038,
        r,
        kind,
        magBucket,
        phase: rng() * Math.PI * 2,
      });
    }
  }

  _unwatchDpr() {
    if (this._dprMql) {
      removeMqlListener(this._dprMql, this._onDprChange);
      this._dprMql = null;
    }
  }

  _watchDpr() {
    this._unwatchDpr();
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const dpr = window.devicePixelRatio || 1;
    this._dprMql = window.matchMedia(`(resolution: ${dpr}dppx)`);
    addMqlListener(this._dprMql, this._onDprChange);
  }

  _invalidateThemeCaches(theme) {
    this._cachedTheme = theme;
    this._bgCanvas = null;
    this._bgKey = "";
    this._orbSprites.clear();
  }

  _cancelScheduledFrame() {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    if (this._ambientTimer !== null) {
      window.clearTimeout(this._ambientTimer);
      this._ambientTimer = null;
    }
  }

  _handleVisibilityChange() {
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    if (this._docHidden) {
      this._cancelScheduledFrame();
    } else if (this.running) {
      this._lastFrameTime = performance.now();
      this._requestRender();
    }
  }

  _requestRender() {
    if (!this.running || this._docHidden) return;
    if (this._ambientTimer !== null) {
      window.clearTimeout(this._ambientTimer);
      this._ambientTimer = null;
    }
    if (this.rafId === null) {
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }
  }

  _scheduleNextFrame() {
    if (!this.running || this._docHidden || this.reducedMotion) return;
    if (this.rafId !== null || this._ambientTimer !== null) return;
    this._ambientTimer = window.setTimeout(() => {
      this._ambientTimer = null;
      if (!this.running || this._docHidden || this.rafId !== null) return;
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }, AMBIENT_DELAY_MS);
  }

  resize() {
    if (!this.canvas) return;
    const rect = this.canvas.getBoundingClientRect();
    this.width = Math.max(1, rect.width);
    this.height = Math.max(1, rect.height);
    this.dpr = computeAdaptiveDpr(
      this.width,
      this.height,
      typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1
    );
    this.canvas.width = Math.round(this.width * this.dpr);
    this.canvas.height = Math.round(this.height * this.dpr);
    this._bgCanvas = null;
    this._bgKey = "";
    this._requestRender();
  }

  start() {
    if (!this.canvas || !this.ctx || this.running) return;
    this.running = true;
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    this.reducedMotion = Boolean(this._reducedMql && this._reducedMql.matches);
    this._lastFrameTime = performance.now();
    this.resize();
    window.addEventListener("resize", this._onResize);
    document.addEventListener("visibilitychange", this._onVisibilityChange);
    addMqlListener(this._reducedMql, this._onReducedMotionChange);
    this._watchDpr();

    if (typeof MutationObserver !== "undefined" && document.documentElement) {
      this._themeObserver = new MutationObserver(() => {
        const nextTheme = getDocumentTheme();
        if (nextTheme !== this._cachedTheme) {
          this._invalidateThemeCaches(nextTheme);
          this._requestRender();
        }
      });
      this._themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });
    }

    this._requestRender();
  }

  stop() {
    this.running = false;
    this._cancelScheduledFrame();
    window.removeEventListener("resize", this._onResize);
    document.removeEventListener("visibilitychange", this._onVisibilityChange);
    removeMqlListener(this._reducedMql, this._onReducedMotionChange);
    this._unwatchDpr();
    if (this._themeObserver) {
      this._themeObserver.disconnect();
      this._themeObserver = null;
    }
  }

  _tick(now) {
    this.rafId = null;
    if (!this.running || this._docHidden) return;
    const prev = this._lastFrameTime || now;
    const dt = clamp((now - prev) * 0.001, 0.001, 0.08);
    this._lastFrameTime = now;
    if (!this.reducedMotion) {
      this.clock += dt;
    }
    this._draw(this.clock, dt);
    this._scheduleNextFrame();
  }

  _ensureBackdrop(theme) {
    const w = this.width;
    const h = this.height;
    const bgKey = `${theme}:${Math.round(w * this.dpr)}:${Math.round(h * this.dpr)}:${this.dpr}`;
    if (!this._bgCanvas || this._bgKey !== bgKey) {
      this._bgCanvas = buildBackgroundCanvas(theme, w, h, this.dpr);
      this._bgKey = bgKey;
    }
    const pKey = `${Math.round(w / 80)}:${Math.round(h / 80)}`;
    if (!this._parallaxStars.length || this._parallaxKey !== pKey) {
      this._parallaxStars = buildParallaxStars(w, h);
      this._parallaxKey = pKey;
    }
  }

  _getOrbSprite(theme, kind, magBucket) {
    const key = `${theme}:${kind}:${magBucket}`;
    let sp = this._orbSprites.get(key);
    if (!sp) {
      sp = buildNodeSprite(theme, kind, magBucket, "normal");
      this._orbSprites.set(key, sp);
    }
    return sp;
  }

  _draw(t, dt) {
    const ctx = this.ctx;
    if (!ctx) return;
    const theme = getDocumentTheme();
    if (theme !== this._cachedTheme) {
      this._invalidateThemeCaches(theme);
    }
    this._ensureBackdrop(theme);

    const pal = PALETTES[theme] || PALETTES.dark;
    const w = this.width;
    const h = this.height;
    const isLight = theme === "light";

    ctx.save();
    ctx.scale(this.dpr, this.dpr);

    // 1. Cached Milky Way sky / cream paper atlas backdrop
    if (this._bgCanvas) {
      ctx.drawImage(this._bgCanvas, 0, 0, w, h);
    }

    // 2. Subtle decorative polar graticule arcs on login sky
    if (w > 120 && h > 120) {
      const gx = w * 0.5;
      const gy = h * 0.5;
      const maxR = Math.hypot(w, h) * 0.6;
      const step = Math.max(120, Math.min(w, h) * 0.2);
      ctx.save();
      ctx.strokeStyle = pal.graticuleLine;
      ctx.lineWidth = 0.75;
      ctx.beginPath();
      for (let rad = step; rad < maxR; rad += step) {
        ctx.moveTo(gx + rad, gy);
        ctx.arc(gx, gy, rad, 0, Math.PI * 2);
      }
      for (let i = 0; i < 12; i += 1) {
        const ang = (i * Math.PI) / 6;
        ctx.moveTo(gx + Math.cos(ang) * (step * 0.55), gy + Math.sin(ang) * (step * 0.55));
        ctx.lineTo(gx + Math.cos(ang) * maxR, gy + Math.sin(ang) * maxR);
      }
      ctx.stroke();
      ctx.restore();
    }

    // 3. Realistic magnitude parallax background starfield
    const driftX = this.reducedMotion ? 0 : t * 10;
    const driftY = this.reducedMotion ? 0 : t * 5;
    drawParallaxStars(ctx, this._parallaxStars, theme, w, h, driftX, driftY, t, this.reducedMotion);

    // 4. Gently spiraling outside-inward synthetic constellation stars
    if (!this.reducedMotion) {
      const stepScale = dt * 60;
      for (const s of this.stars) {
        s.radius -= s.radialSpeed * stepScale;
        s.angle += s.angularSpeed * stepScale;
        if (s.radius < 0.045) {
          s.radius = 0.78;
        }
        s.x = 0.5 + Math.cos(s.angle) * s.radius;
        s.y = 0.5 + Math.sin(s.angle) * s.radius;
      }
    }

    const starFade = (s) =>
      smoothstep(0.045, 0.14, s.radius) * (1 - smoothstep(0.68, 0.78, s.radius));

    // 5. Faint desaturated constellation lines with gaps near each star
    const maxDist = Math.min(w, h) * 0.21;
    ctx.lineWidth = 0.85;
    for (let i = 0; i < this.stars.length; i += 1) {
      const a = this.stars[i];
      const fadeA = starFade(a);
      if (fadeA <= 0.02) continue;
      const ax = a.x * w;
      const ay = a.y * h;
      for (let j = i + 1; j < this.stars.length; j += 1) {
        const b = this.stars[j];
        const fadeB = starFade(b);
        if (fadeB <= 0.02) continue;
        const bx = b.x * w;
        const by = b.y * h;
        const dx = bx - ax;
        const dy = by - ay;
        const dist = Math.hypot(dx, dy);
        const gapA = a.r + 5;
        const gapB = b.r + 5;
        if (dist < maxDist && dist > gapA + gapB + 6) {
          const ux = dx / dist;
          const uy = dy / dist;
          const alpha = (1 - dist / maxDist) * (isLight ? 0.22 : 0.24) * Math.min(fadeA, fadeB);
          ctx.strokeStyle = isLight
            ? `rgba(74, 96, 126, ${alpha.toFixed(3)})`
            : `rgba(142, 170, 212, ${alpha.toFixed(3)})`;
          ctx.beginPath();
          ctx.moveTo(ax + ux * gapA, ay + uy * gapA);
          ctx.lineTo(bx - ux * gapB, by - uy * gapB);
          ctx.stroke();
        }
      }
    }

    // 6. Render synthetic magnitude-sized star sprites
    for (const s of this.stars) {
      const fade = starFade(s);
      if (fade <= 0.01) continue;
      const sx = s.x * w;
      const sy = s.y * h;
      const pulse = isLight || this.reducedMotion ? 1.0 : 0.86 + 0.14 * Math.sin(t * 1.4 + s.phase);
      const sp = this._getOrbSprite(theme, s.kind, s.magBucket);
      const drawHalf = s.r * SPRITE_DRAW_RATIO;
      ctx.globalAlpha = (isLight ? 0.84 : 0.92) * pulse * fade;
      ctx.drawImage(sp, sx - drawHalf, sy - drawHalf, drawHalf * 2, drawHalf * 2);
    }

    ctx.restore();
  }
}

/**
 * Interactive Force-Directed Constellation Canvas Engine.
 */
export class ConstellationGraph {
  constructor(canvas, callbacks = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.overlayCanvas =
      this.canvas?.id === "constellation-canvas" && typeof document !== "undefined"
        ? document.getElementById("constellation-overlay-canvas")
        : null;
    this.overlayCtx = this.overlayCanvas?.getContext?.("2d") || null;
    this._coreLayer = new BinaryCoreLayer(
      this.overlayCtx ? document.getElementById("constellation-core-canvas") : null
    );
    this._coreLabels = [];
    this._coreDisks = null;
    this._coreRaf = null;
    this._coreClock = 0;
    this._boundCoreFrame = (now) => this._onCoreFrame(now);
    this.callbacks = callbacks;

    this.width = 1;
    this.height = 1;
    this.dpr = 1;

    // World camera (world -> screen: sx = wx * scale + tx)
    this.cam = { x: 0, y: 0, scale: 1 };
    this.camAnim = null;
    this.autoFit = true;
    this.returnView = null;
    this.viewportInsets = { top: 0, right: 0, bottom: 0, left: 0 };

    this.chartRadius = 0;
    this.fitScale = 1;
    this.atlas = new TopicAtlas();
    this.topicMap = null;
    this.galaxyState = null;
    this.externalRendererActive = false;
    this.externalLabels = true;
    this.flight = null;
    this.traceLight = null;
    this.searchStart = 0;

    // Graph data
    this.nodes = [];
    this.nodeById = new Map();
    this.edges = [];
    this._edgeIndex = null;
    this.adjacency = new Map();
    this.coreAffinityAdjacency = new Map();
    this.coreIds = new Set();
    this.dataTier = null;
    this.dataTruncated = null;
    this.timeRange = { min_ts: 0, max_ts: 0, now_ts: 0 };

    // View state
    this.visibleKinds = new Set(KIND_ORDER);
    this.domainView = "all";
    this.showKnowledgeRing = true;
    this.onlyIssues = false;
    this.xrayMode = false;
    this.asOfTs = null; // null => LIVE
    this.physicsPaused = false;
    this.alpha = 0;

    // Highlight / interaction state
    this.hoveredId = null;
    this.hoveredEdge = null;
    this.selectedId = null;
    this.episodeFocus = null;
    this.threadLines = [];
    this.searchHits = new Map(); // nodeId -> { rank, score, viaHop, result }
    this.searchPathEdges = new Set(); // edge.id highlighted by 1-hop graph paths
    this.clickableEdgePills = []; // populated during render for X-Ray duplicate clicks
    this.atlasLabels = [];
    this.nebulaHitTargets = [];
    this.hoveredNebula = null;

    // Pointer interaction
    this.pointer = {
      down: false,
      pointerId: null,
      mode: null, // "pan" | "node" | "label" | "edge_pill"
      clickedNode: null,
      clickedEdge: null,
      clickedNebula: null,
      lastX: 0,
      lastY: 0,
      moved: false,
      lastClickTime: 0,
      lastClickNodeId: null,
    };

    // Lifecycle & adaptive render scheduling
    this.running = false;
    this.suspended = false;
    this.rafId = null;
    this.clock = 0;
    this._ambientTimer = null;
    this._lastFrameTime = 0;
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;

    // Reduced motion preference
    this._reducedMql =
      typeof window !== "undefined" && typeof window.matchMedia === "function"
        ? window.matchMedia("(prefers-reduced-motion: reduce)")
        : null;
    this.reducedMotion = Boolean(this._reducedMql && this._reducedMql.matches);
    this._dprMql = null;
    this._themeObserver = null;

    // Entrance outside-inward inflow & per-frame activity flags
    this.inflowActive = false;
    this._inflowClockMs = 0;
    this._expectedNodeCount = 0;
    this._lerpsActive = false;
    this._hasActiveXrayVisuals = false;
    this._hasActiveFlowOrbs = false;
    this._frameVisibleSessions = null;
    this._frameHasVisibleSession = undefined;
    this._frameVisibleKnowledgeCount = undefined;
    this._frameHasVisibleKnowledge = undefined;

    // Offscreen render caches & spatial/worker/dual-canvas state
    this._cachedTheme = null;
    this._bgCanvas = null;
    this._bgKey = "";
    this._parallaxStars = [];
    this._parallaxKey = "";
    this._nodeSpriteCache = new Map();
    this._haloSpriteCache = new Map();
    this._nebulaSpriteCache = new Map();
    this._coreGlowSpriteCache = new Map();
    this._textWidthCache = new Map();
    this._ambientWakeUntil = 0;
    this._visibilityRev = 0;
    this._dataRev = 0;
    this._searchVersion = 0;
    this._layoutSeq = 0;
    this._positionsDirty = true;
    this._spatialGrid = null;
    this._screenGrid = null;
    this._layoutWorker = null;
    this._cachedCanvasRect = null;
    this._hoverMoveRaf = null;
    this._pendingHoverEvent = null;
    this._lastBaseSceneSig = null;
    this._forceBaseRedraw = false;
    this._overlayDamage = null;
    this._overlayAccents = {
      reticles: [],
      searchReticles: [],
      flowOrbs: [],
      searchStreaks: [],
      xrayRings: [],
      tidalEdges: [],
    };
    this._visibleLayerCache = null;
    this._labelLayoutCache = null;
    this._lastNotifiedZoom = undefined;
    this._lastNotifiedScale = undefined;

    // Bound handlers for clean teardown in destroy()
    this._boundTick = (now) => this._tick(now);
    this._onCanvasPointerDown = (e) => this._onPointerDown(e);
    this._onWindowPointerMove = (e) => this._onPointerMove(e);
    this._onWindowPointerUp = (e) => this._onPointerUp(e);
    this._onWindowScroll = () => {
      this._cachedCanvasRect = null;
    };
    this._onCanvasWheel = (e) => this._onWheel(e);
    this._onCanvasPointerLeave = () => {
      if (this.externalRendererActive) return;
      this._cancelHoverMoveRaf();
      if (!this.pointer.down) {
        if (this.hoveredNebula) {
          this.hoveredNebula = null;
          this.wakeAmbient();
          this._requestRender();
        }
        this._setHovered(null, null, 0, 0);
      }
    };
    this._onVisibilityChange = () => this._handleVisibilityChange();
    this._onReducedMotionChange = (ev) => this._handleReducedMotionChange(ev);
    this._onDprChange = () => {
      this._watchDpr();
      this.resize();
    };

    this._bindEvents();
    this._resizeObserver = new ResizeObserver(() => this.resize());
    this._resizeObserver.observe(canvas);
    this.resize();
  }

  _bindEvents() {
    const c = this.canvas;
    c.addEventListener("pointerdown", this._onCanvasPointerDown);
    window.addEventListener("pointermove", this._onWindowPointerMove);
    window.addEventListener("pointerup", this._onWindowPointerUp);
    window.addEventListener("pointercancel", this._onWindowPointerUp);
    window.addEventListener("scroll", this._onWindowScroll, { passive: true, capture: true });
    c.addEventListener("wheel", this._onCanvasWheel, { passive: false });
    c.addEventListener("pointerleave", this._onCanvasPointerLeave);

    document.addEventListener("visibilitychange", this._onVisibilityChange);
    addMqlListener(this._reducedMql, this._onReducedMotionChange);
    this._watchDpr();

    if (typeof MutationObserver !== "undefined" && document.documentElement) {
      this._themeObserver = new MutationObserver(() => {
        const nextTheme = getDocumentTheme();
        if (nextTheme !== this._cachedTheme) {
          this._invalidateThemeCaches(nextTheme);
          this.wakeAmbient();
          this._requestRender();
          this._notifySceneSync("theme", { theme: nextTheme });
        }
      });
      this._themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });
    }
  }

  _unwatchDpr() {
    if (this._dprMql) {
      removeMqlListener(this._dprMql, this._onDprChange);
      this._dprMql = null;
    }
  }

  _watchDpr() {
    this._unwatchDpr();
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const dpr = window.devicePixelRatio || 1;
    this._dprMql = window.matchMedia(`(resolution: ${dpr}dppx)`);
    addMqlListener(this._dprMql, this._onDprChange);
  }

  _getSpatialGrid() {
    if (!this._spatialGrid) this._spatialGrid = new SpatialNodeGrid(96);
    return this._spatialGrid;
  }

  _getScreenGrid() {
    if (!this._screenGrid) this._screenGrid = new ScreenOccupancyGrid(28);
    return this._screenGrid;
  }

  _getLayoutWorker() {
    if (!this._layoutWorker) this._layoutWorker = new GalaxyLayoutWorkerClient();
    return this._layoutWorker;
  }

  _bumpVisibilityRev() {
    this._visibilityRev = (this._visibilityRev || 0) + 1;
    this._visibleLayerCache = null;
    this._labelLayoutCache = null;
    this._lastBaseSceneSig = null;
  }

  _bumpDataRev() {
    this._dataRev = (this._dataRev || 0) + 1;
    this._positionsDirty = true;
    this._bumpVisibilityRev();
  }

  _notifySceneSync(reason = "", opts = {}) {
    if (typeof this.callbacks?.onSceneSync === "function") {
      this.callbacks.onSceneSync({ reason, ...opts });
    }
  }

  invalidateScene() {
    this._lastBaseSceneSig = null;
    this._visibleLayerCache = null;
    this._labelLayoutCache = null;
  }

  wakeAmbient(durationMs = IDLE_SLEEP_AFTER_MS) {
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    const dur = Math.max(0, Number(durationMs) || 0);
    this._ambientWakeUntil = Math.max(this._ambientWakeUntil || 0, now + dur);
  }

  _clearNebulaSpriteCache() {
    if (!this._nebulaSpriteCache) return;
    for (const entry of this._nebulaSpriteCache.values()) {
      releaseCanvasBackingStore(entry?.canvas);
    }
    this._nebulaSpriteCache.clear();
  }

  _clearCoreGlowSpriteCache() {
    if (!this._coreGlowSpriteCache) return;
    for (const canvas of this._coreGlowSpriteCache.values()) {
      releaseCanvasBackingStore(canvas);
    }
    this._coreGlowSpriteCache.clear();
  }

  _getCoreGlowSprite(key, size, painter) {
    if (typeof document === "undefined") return null;
    if (!this._coreGlowSpriteCache) this._coreGlowSpriteCache = new Map();
    const existing = this._coreGlowSpriteCache.get(key);
    if (existing) {
      this._coreGlowSpriteCache.delete(key);
      this._coreGlowSpriteCache.set(key, existing);
      return existing;
    }
    const off = document.createElement("canvas");
    off.width = size;
    off.height = size;
    const octx = off.getContext("2d");
    if (!octx) return null;
    painter(octx, size);
    this._coreGlowSpriteCache.set(key, off);
    while (this._coreGlowSpriteCache.size > MAX_CORE_GLOW_SPRITES) {
      const oldestKey = this._coreGlowSpriteCache.keys().next().value;
      const oldCanvas = this._coreGlowSpriteCache.get(oldestKey);
      this._coreGlowSpriteCache.delete(oldestKey);
      releaseCanvasBackingStore(oldCanvas);
    }
    return off;
  }

  _getCanvasRect() {
    if (!this._cachedCanvasRect && this.canvas?.getBoundingClientRect) {
      this._cachedCanvasRect = this.canvas.getBoundingClientRect();
    }
    return this._cachedCanvasRect || { left: 0, top: 0, width: this.width || 1, height: this.height || 1 };
  }

  _cancelHoverMoveRaf() {
    if (this._hoverMoveRaf !== null && this._hoverMoveRaf !== undefined && typeof window !== "undefined") {
      window.cancelAnimationFrame(this._hoverMoveRaf);
    }
    this._hoverMoveRaf = null;
    this._pendingHoverEvent = null;
  }

  _notifyZoomChange(force = false) {
    const scale = this.cam?.scale || 1;
    const zoom = scale / Math.max(this.fitScale || 1, 0.01);
    if (
      !force &&
      this._lastNotifiedZoom !== undefined &&
      Math.abs(zoom - this._lastNotifiedZoom) < 0.002 &&
      Math.abs(scale - (this._lastNotifiedScale || 0)) < 0.0005
    ) {
      return;
    }
    this._lastNotifiedZoom = zoom;
    this._lastNotifiedScale = scale;
    this.callbacks?.onZoomChange?.(zoom, scale);
  }

  _queueOverlayAccent(bucket, item) {
    if (!this._overlayAccents) {
      this._overlayAccents = {
        reticles: [],
        searchReticles: [],
        flowOrbs: [],
        searchStreaks: [],
        xrayRings: [],
        tidalEdges: [],
      };
    }
    this._overlayAccents[bucket].push(item);
  }

  _invalidateThemeCaches(theme) {
    this._cachedTheme = theme;
    releaseCanvasBackingStore(this._bgCanvas);
    this._bgCanvas = null;
    this._bgKey = "";
    this._nodeSpriteCache?.clear();
    this._haloSpriteCache?.clear();
    this._clearNebulaSpriteCache();
    this._clearCoreGlowSpriteCache();
    this._textWidthCache?.clear();
    this._lastBaseSceneSig = null;
    this._visibleLayerCache = null;
    this._labelLayoutCache = null;
    this.wakeAmbient();
  }

  _cancelScheduledFrame() {
    this._cancelCoreFrame();
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    if (this._ambientTimer !== null) {
      window.clearTimeout(this._ambientTimer);
      this._ambientTimer = null;
    }
  }

  _isLoopActive() {
    return this.running && !this.suspended && !this._docHidden && !this.externalRendererActive;
  }

  _cancelCoreFrame() {
    if (this._coreRaf != null) {
      window.cancelAnimationFrame(this._coreRaf);
      this._coreRaf = null;
    }
  }

  _onCoreFrame(now) {
    this._coreRaf = null;
    if (!this._isLoopActive() || this.reducedMotion || this.physicsPaused || !this._coreLayer.visible) return;
    // The main scheduler hands off to this loop only when the scene settles.
    // Idle orbit frames do not visit the node list, label layout or base canvas.
    const elapsed = now - this._lastFrameTime;
    if (elapsed >= CORE_FRAME_MS - 1) {
      const dt = Math.min(elapsed * 0.001, 0.08);
      this._lastFrameTime = now;
      this._coreClock = (this._coreClock || 0) + dt;
      this.clock += dt;
      this._paintCoreLayer();
      const accents = this._overlayAccents;
      const ambient = this._coreView?.isDark && now < this._ambientWakeUntil &&
        (accents?.flowOrbs?.length || accents?.reticles?.some(r => r.isPrimary));
      if (accents?.tidalEdges?.length || ambient) {
        this._renderOverlayAccents(this.overlayCtx, now, this.clock, false);
      }
    }
    if (this._coreLayer.visible && this.rafId === null) {
      this._coreRaf = window.requestAnimationFrame(this._boundCoreFrame);
    }
  }

  _needsHighFps() {
    if (this.reducedMotion) {
      return Boolean(this.pointer?.down || this.camAnim);
    }
    return Boolean(
      (!this.physicsPaused && this.alpha > 0.0025) ||
        this.camAnim ||
        this.pointer?.down ||
        this.inflowActive ||
        this.flight ||
        this._lerpsActive ||
        (this.searchHits?.size || 0) > 0 ||
        this._hasActiveXrayVisuals
    );
  }

  _requestRender() {
    if (!this._isLoopActive()) return;
    this._cancelCoreFrame();
    if (this._ambientTimer !== null) {
      window.clearTimeout(this._ambientTimer);
      this._ambientTimer = null;
    }
    if (this.rafId === null) {
      this.rafId = window.requestAnimationFrame(this._boundTick);
    }
  }

  _scheduleNextFrame() {
    if (!this._isLoopActive()) return;
    if (this.rafId !== null || this._ambientTimer !== null) return;

    if (this._needsHighFps()) {
      this.rafId = window.requestAnimationFrame(this._boundTick);
      return;
    }

    if (this.reducedMotion) {
      return;
    }

    // Only one animation loop owns the clock at a time. An interaction
    // immediately hands it back to the normal full-speed frame scheduler.
    if (!this.physicsPaused && this._coreLayer?.visible) {
      if (this._coreRaf == null) this._coreRaf = window.requestAnimationFrame(this._boundCoreFrame);
      return;
    }

    // Without a visible core the scene can still go completely to sleep.
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    if (!this.physicsPaused && getDocumentTheme() === "dark" && now < (this._ambientWakeUntil || 0)) {
      this._ambientTimer = window.setTimeout(() => {
        this._ambientTimer = null;
        if (!this._isLoopActive() || this.rafId !== null) return;
        this.rafId = window.requestAnimationFrame(this._boundTick);
      }, AMBIENT_DELAY_MS);
    }
  }

  _handleVisibilityChange() {
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    if (this._docHidden) {
      this._cancelScheduledFrame();
      this._cancelHoverMoveRaf();
    } else if (this._isLoopActive()) {
      this._lastFrameTime = performance.now();
      this.wakeAmbient();
      this._requestRender();
    }
  }

  _handleReducedMotionChange(ev) {
    this.reducedMotion = Boolean(ev.matches);
    this._labelLayoutCache = null;
    if (this.reducedMotion) {
      if (this.camAnim) {
        this.cam = { ...this.camAnim.to };
        this.camAnim = null;
      }
      this.inflowActive = false;
      for (const n of this.nodes) {
        n._inflow = null;
        n.bloomAlpha = 1;
        n._bloomScale = 1;
      }
      this._settlePhysicsSync();
      this._cancelScheduledFrame();
    } else {
      this._lastFrameTime = performance.now();
    }
    this._requestRender();
    this._notifySceneSync("reduced_motion");
  }

  // Keep the initial layout and reduced-motion redraws responsive as the map
  // grows. This limits synchronous work, never the set of stars or links.
  _layoutSteps(requested) {
    const work = this.nodes.length + this.edges.length / 2;
    if (work <= 1200) return requested;
    return Math.min(requested, Math.max(1, Math.floor(70000 / work)));
  }

  _settlePhysicsSync(maxSteps = 220) {
    const budget = this._layoutSteps(maxSteps);
    let steps = 0;
    while (!this.physicsPaused && this.alpha > 0.0025 && steps < budget) {
      this._stepPhysics();
      steps += 1;
    }
    this.alpha = 0;
  }

  setSuspended(flag) {
    const next = Boolean(flag);
    if (this.suspended === next) return;
    this.suspended = next;
    if (next) {
      this._cancelScheduledFrame();
      this._cancelHoverMoveRaf();
    } else if (this._isLoopActive()) {
      this._lastFrameTime = performance.now();
      this.wakeAmbient();
      this._requestRender();
    }
  }

  setExternalRendererActive(flag) {
    const next = Boolean(flag);
    if (this.externalRendererActive === next) return;
    this.externalRendererActive = next;
    if (next) {
      this._cancelScheduledFrame();
      this._cancelHoverMoveRaf();
      this._coreLayer?.hide();
      this._setHovered(null, null, 0, 0);
      if (this.overlayCtx && this.overlayCanvas) {
        this.overlayCtx.save();
        this.overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
        this.overlayCtx.clearRect(0, 0, this.overlayCanvas.width, this.overlayCanvas.height);
        this.overlayCtx.restore();
      }
      if (this.overlayCanvas?.style) {
        this.overlayCanvas.style.clipPath = "";
      }
      this._overlayDamage = null;
    } else if (this._isLoopActive()) {
      this._lastFrameTime = performance.now();
      this.invalidateScene();
      this.wakeAmbient();
      this._requestRender();
    }
  }

  destroy() {
    this.stop();
    this._cancelHoverMoveRaf();
    const c = this.canvas;
    if (c && typeof c.removeEventListener === "function") {
      c.removeEventListener("pointerdown", this._onCanvasPointerDown);
      c.removeEventListener("wheel", this._onCanvasWheel);
      c.removeEventListener("pointerleave", this._onCanvasPointerLeave);
    }
    if (typeof window !== "undefined") {
      window.removeEventListener("pointermove", this._onWindowPointerMove);
      window.removeEventListener("pointerup", this._onWindowPointerUp);
      window.removeEventListener("pointercancel", this._onWindowPointerUp);
      if (this._onWindowScroll) {
        window.removeEventListener("scroll", this._onWindowScroll, { capture: true });
      }
    }
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", this._onVisibilityChange);
    }
    removeMqlListener(this._reducedMql, this._onReducedMotionChange);
    this._unwatchDpr();
    if (this._themeObserver) {
      this._themeObserver.disconnect();
      this._themeObserver = null;
    }
    if (this._resizeObserver) {
      this._resizeObserver.disconnect();
    }
    if (this._layoutWorker) {
      this._layoutWorker.destroy();
      this._layoutWorker = null;
    }
    this._coreLayer?.destroy();
    this._coreView = null;
    if (this.overlayCtx && this.overlayCanvas) {
      this.overlayCtx.save();
      this.overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
      this.overlayCtx.clearRect(0, 0, this.overlayCanvas.width, this.overlayCanvas.height);
      this.overlayCtx.restore();
      if (this.overlayCanvas.style) this.overlayCanvas.style.clipPath = "";
      this._overlayDamage = null;
    }
    releaseCanvasBackingStore(this._bgCanvas);
    this._bgCanvas = null;
    this._nodeSpriteCache?.clear();
    this._haloSpriteCache?.clear();
    this._clearNebulaSpriteCache();
    this._clearCoreGlowSpriteCache();
    this._textWidthCache?.clear();
    this._spatialGrid?.clear();
    this._spatialGrid = null;
    this._edgeIndex = null;
    this._screenGrid = null;
    this._cachedCanvasRect = null;
    this._visibleLayerCache = null;
    this._labelLayoutCache = null;
  }

  resize() {
    if (this.externalRendererActive) {
      if (typeof window !== "undefined") {
        this.width = Math.max(1, window.innerWidth || this.width || 1);
        this.height = Math.max(1, window.innerHeight || this.height || 1);
      }
      return;
    }
    const rect = this.canvas.getBoundingClientRect();
    this._cachedCanvasRect = rect;
    const prevW = this.width;
    const prevH = this.height;
    this.width = Math.max(1, rect.width);
    this.height = Math.max(1, rect.height);
    this.dpr = computeAdaptiveDpr(
      this.width,
      this.height,
      typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1
    );
    this.canvas.width = Math.round(this.width * this.dpr);
    this.canvas.height = Math.round(this.height * this.dpr);
    this._coreLayer?.hide();
    this._coreDisks = null;
    if (this._coreLabels) this._coreLabels.length = 0;
    if (this.overlayCanvas) {
      this.overlayCanvas.width = this.canvas.width;
      this.overlayCanvas.height = this.canvas.height;
      if (this.overlayCanvas.style) this.overlayCanvas.style.clipPath = "";
      this._overlayDamage = null;
    }
    if (this.autoFit && this.nodes.length && this.width > 1 && this.height > 1) {
      this.fitToView(false);
    } else if (this.returnView && this.selectedId) {
      this.flyToNode(this.selectedId);
    } else if (prevW <= 1 && prevH <= 1) {
      this.cam.x = this.width / 2;
      this.cam.y = this.height / 2;
    } else {
      this.cam.x += (this.width - prevW) / 2;
      this.cam.y += (this.height - prevH) / 2;
    }
    releaseCanvasBackingStore(this._bgCanvas);
    this._bgCanvas = null;
    this._bgKey = "";
    this._lastBaseSceneSig = null;
    this._labelLayoutCache = null;
    this.wakeAmbient();
    this._requestRender();
  }

  start() {
    if (this.running) return;
    this.running = true;
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    this.reducedMotion = Boolean(this._reducedMql && this._reducedMql.matches);
    this._lastFrameTime = performance.now();
    this.wakeAmbient();
    this._requestRender();
  }

  stop() {
    this.running = false;
    this._cancelScheduledFrame();
    this._cancelHoverMoveRaf();
  }

  _tick(now) {
    this.rafId = null;
    if (!this._isLoopActive()) return;

    const prev = this._lastFrameTime || now;
    const dt = clamp((now - prev) * 0.001, 0.001, 0.08);
    const inflowDt = clamp((now - prev) * 0.001, 0.001, 0.034);
    this._inflowClockMs = (this._inflowClockMs || 0) + inflowDt * 1000;
    this._lastFrameTime = now;
    if (!this.reducedMotion) {
      this.clock += dt;
      if (!this.physicsPaused) this._coreClock = (this._coreClock || 0) + dt;
    }

    const camStepped = Boolean(this.camAnim);
    this._stepCamera(now);
    let physicsStepped = false;
    if (!this.physicsPaused && this.alpha > 0.0025) {
      if (this.reducedMotion) {
        if (this.pointer?.down) {
          this._stepPhysics();
          physicsStepped = true;
        } else {
          this._settlePhysicsSync();
          physicsStepped = true;
        }
      } else {
        this._stepPhysics();
        physicsStepped = true;
      }
    }

    if (physicsStepped || camStepped || this.inflowActive || this.flight) {
      this._forceBaseRedraw = true;
    }
    const renderFrame = () => this._render(now, dt);
    const renderWithInflow = () =>
      this.inflowActive ? this._paintWithInflow(this._inflowClockMs, renderFrame) : renderFrame();
    if (this.flight) paintFlight(this, now, renderWithInflow);
    else renderWithInflow();
    this._scheduleNextFrame();
  }

  _attachOutsideInflow(
    targetNodes,
    {
      outerRim = 960,
      maxDist = 960,
      radialMul = 1.36,
      radialAdd = 220,
      swirlRad = 0.22,
      inwardSweepMs = 170,
      maxDelayMs = 110,
      durationMs = 680,
      startMs = null,
    } = {}
  ) {
    if (!Array.isArray(targetNodes) || targetNodes.length === 0) return;
    const coreIds = !this.atlas?.enabled ? this.galaxyState?.core?.coreIds : null;
    const safeMaxDist = Math.max(1, maxDist);
    let attached = false;

    for (const n of targetNodes) {
      if (!n) continue;
      if (coreIds?.has(n.id)) {
        n._inflow = null;
        n.bloomAlpha = 1;
        n._bloomScale = 1;
        continue;
      }
      const x = Number.isFinite(n.x) ? n.x : 0;
      const y = Number.isFinite(n.y) ? n.y : 0;
      const rDest = Math.hypot(x, y);
      const seed = Number.isFinite(n.idSeed) ? n.idSeed : hashString(String(n.id || ""));
      const angDest = rDest > 1e-3 ? Math.atan2(y, x) : seed * Math.PI * 2;
      const rStart = Math.max(
        rDest * radialMul + radialAdd,
        outerRim * (0.94 + 0.24 * seed)
      );
      const angStart = angDest - (swirlRad + 0.10 * seed);
      const sweep =
        inwardSweepMs > 0
          ? (1 - clamp(rDest / safeMaxDist, 0, 1)) * inwardSweepMs
          : 0;

      n._inflow = {
        startMs,
        delayMs: sweep + seed * maxDelayMs,
        durationMs,
        fromX: Math.cos(angStart) * rStart,
        fromY: Math.sin(angStart) * rStart,
      };
      n.bloomAlpha = 0;
      n._bloomScale = 0.58;
      attached = true;
    }

    if (attached) {
      this.inflowActive = true;
    }
  }

  _paintWithInflow(now, paint) {
    if (!this.inflowActive || this.reducedMotion || this.physicsPaused) {
      this.inflowActive = false;
      for (const n of this.nodes) {
        if (n._inflow) {
          n._inflow = null;
          n._inflowU = null;
          n.bloomAlpha = 1;
          n._bloomScale = 1;
        }
      }
      return paint();
    }

    const saved = [];
    let stillActive = false;
    for (const n of this.nodes) {
      const inf = n._inflow;
      if (!inf) continue;
      if (inf.startMs === null || inf.startMs === undefined) {
        inf.startMs = now;
      }
      const elapsed = now - inf.startMs - (inf.delayMs || 0);
      if (elapsed >= inf.durationMs) {
        n._inflow = null;
        n._inflowU = null;
        n.bloomAlpha = 1;
        n._bloomScale = 1;
        continue;
      }
      stillActive = true;
      const origX = n.x;
      const origY = n.y;
      saved.push({ node: n, x: origX, y: origY });
      if (elapsed <= 0) {
        n.x = inf.fromX;
        n.y = inf.fromY;
        n.bloomAlpha = inf.keepVisible ? 1 : (inf.fromAlpha ?? 0);
        n._bloomScale = inf.keepVisible ? 1 : (inf.fromScale ?? 0.58);
        n._inflowU = 0;
      } else {
        const u = elapsed / inf.durationMs;
        const ease = 1 - (1 - u) ** 2.35;
        n.x = inf.fromX + (origX - inf.fromX) * ease;
        n.y = inf.fromY + (origY - inf.fromY) * ease;
        if (inf.keepVisible) {
          n.bloomAlpha = 1;
          n._bloomScale = 1;
        } else {
          const baseA = inf.fromAlpha ?? 0;
          const baseS = inf.fromScale ?? 0.62;
          n.bloomAlpha = baseA > 0 ? baseA + (1 - baseA) * smoothstep(0, 0.5, u) : smoothstep(0, 0.38, u);
          n._bloomScale = baseS + (1 - baseS) * ease;
        }
        n._inflowU = u;
      }
    }

    this.inflowActive = stillActive;
    if (!stillActive) {
      this._positionsDirty = true;
      this._labelLayoutCache = null;
    }
    try {
      return paint();
    } finally {
      for (let i = 0; i < saved.length; i += 1) {
        const s = saved[i];
        s.node.x = s.x;
        s.node.y = s.y;
        s.node._inflowU = null;
      }
    }
  }

  /* ---------- Data Loading & Initial Layout ---------- */

  _evalPrevVisualState(prev, clockMs) {
    if (!prev) {
      return { x: 0, y: 0, bloomAlpha: 1, bloomScale: 1, active: false, started: true, remainingMs: 0, keepVisible: true, raw: null };
    }
    const inf = prev._inflow;
    if (!inf) {
      return {
        x: prev.x,
        y: prev.y,
        bloomAlpha: prev.bloomAlpha ?? 1,
        bloomScale: prev._bloomScale ?? 1,
        active: false,
        started: true,
        remainingMs: 0,
        keepVisible: true,
        raw: null,
      };
    }
    if (inf.startMs === null || inf.startMs === undefined) {
      return {
        x: inf.fromX,
        y: inf.fromY,
        bloomAlpha: inf.keepVisible ? 1 : (inf.fromAlpha ?? 0),
        bloomScale: inf.keepVisible ? 1 : (inf.fromScale ?? 0.58),
        active: true,
        started: false,
        remainingMs: inf.durationMs || 420,
        keepVisible: Boolean(inf.keepVisible),
        raw: inf,
      };
    }
    const elapsed = clockMs - inf.startMs - (inf.delayMs || 0);
    if (elapsed >= inf.durationMs) {
      return {
        x: prev.x,
        y: prev.y,
        bloomAlpha: 1,
        bloomScale: 1,
        active: false,
        started: true,
        remainingMs: 0,
        keepVisible: true,
        raw: null,
      };
    }
    if (elapsed <= 0) {
      return {
        x: inf.fromX,
        y: inf.fromY,
        bloomAlpha: inf.keepVisible ? 1 : (inf.fromAlpha ?? 0),
        bloomScale: inf.keepVisible ? 1 : (inf.fromScale ?? 0.58),
        active: true,
        started: false,
        remainingMs: Math.max(0, inf.durationMs - elapsed),
        keepVisible: Boolean(inf.keepVisible),
        raw: inf,
      };
    }
    const u = elapsed / inf.durationMs;
    const ease = 1 - (1 - u) ** 2.35;
    const baseA = inf.fromAlpha ?? 0;
    const baseS = inf.fromScale ?? 0.62;
    const visAlpha = inf.keepVisible
      ? 1
      : baseA > 0
        ? baseA + (1 - baseA) * smoothstep(0, 0.5, u)
        : smoothstep(0, 0.38, u);
    const visScale = inf.keepVisible ? 1 : baseS + (1 - baseS) * ease;
    return {
      x: inf.fromX + (prev.x - inf.fromX) * ease,
      y: inf.fromY + (prev.y - inf.fromY) * ease,
      bloomAlpha: visAlpha,
      bloomScale: visScale,
      active: true,
      started: true,
      remainingMs: Math.max(0, inf.durationMs - elapsed),
      keepVisible: Boolean(inf.keepVisible),
      raw: inf,
    };
  }

  _positions() {
    const result = new Map();
    for (const n of this.nodes) {
      if (this.atlas.focus && !this.atlas.focus.members.has(n.id)) continue;
      const { x, y, homeX, homeY, topicHome, nebulaTopic, pinnedPos, fx, fy, renderAlpha, renderScale, labelAlpha, _inflow, bloomAlpha, _bloomScale } = n;
      result.set(n.id, { x, y, homeX, homeY, topicHome, nebulaTopic, pinnedPos, fx, fy, renderAlpha, renderScale, labelAlpha, _inflow, bloomAlpha, _bloomScale });
    }
    return result;
  }

  _seedLayout(previous) {
    this._clearNebulaSpriteCache();
    this._positionsDirty = true;
    if (this.atlas?.enabled) {
      this.galaxyState = null;
      this.atlas.place(this, previous, seedStarChart);
      this.atlas.reveal(this);
    } else if (!this.nodes.length) {
      this.galaxyState = null;
      this.chartRadius = 0;
    } else {
      this.galaxyState = seedSemanticGalaxy(
        this.nodes,
        this.edges,
        this.atlas?.data || null,
        previous,
        {
          expectedNodeCount: this._expectedNodeCount || 0,
          topicHues: new Map(this.atlas.index?.groups.map(g => [g.sourceIndex, g.hue])),
          driftAwarePreserve: true,
        }
      );
      this.chartRadius = this.galaxyState?.chartRadius || 0;
      this._syncSelfNebulaPalette();
      this._refreshNebulaShownCounts();
    }
  }

  _syncSelfNebulaPalette() {
    const nebulae = this.galaxyState?.nebulae;
    if (!Array.isArray(nebulae)) return;
    const isWorldLens = this.domainView === "world";
    for (const neb of nebulae) {
      if (!neb?.isSelfNebula) continue;
      const baseHue = Number.isFinite(neb.baseHue)
        ? neb.baseHue
        : Number.isFinite(neb.hue)
          ? neb.hue
          : 296;
      const worldHue = Number.isFinite(neb.worldHue) ? neb.worldHue : 162;
      neb.hue = isWorldLens ? worldHue : baseHue;
    }
  }

  _refreshNebulaShownCounts() {
    const nebulae = this.galaxyState?.nebulae;
    if (!Array.isArray(nebulae) || !nebulae.length) return;
    const counts = new Map();
    for (const n of this.nodes) {
      if (!n.nebulaTopic || !this.isNodeVisible(n)) continue;
      counts.set(n.nebulaTopic, (counts.get(n.nebulaTopic) || 0) + 1);
    }
    for (const neb of nebulae) {
      neb.shownCount = counts.get(neb.key) || 0;
    }
  }

  setTopicView(enabled, key = null) {
    const atlas = this.atlas;
    const old = atlas.key;
    const positions = this._positions();
    const flight = startFlight(this);
    atlas.change(enabled, key);
    if (atlas.key === old) return;
    this.flight = flight;
    // Pins, the manual arrangement and the physical coordinates are local to
    // a layout. Switching back restores the other layout, including its pins.
    atlas.saved.set(old, positions);
    const previous = atlas.saved.get(atlas.key) || new Map();
    for (const n of this.nodes) {
      const pos = previous.get(n.id);
      n.x = pos?.x ?? 0;
      n.y = pos?.y ?? 0;
      n.vx = n.vy = 0;
      n.pinnedPos = Boolean(pos?.pinnedPos);
      n.fx = pos?.fx ?? null;
      n.fy = pos?.fy ?? null;
    }
    this._setHovered(null, null, 0, 0);
    this.hoveredNebula = null;
    this.nebulaHitTargets = [];
    this._seedLayout(previous);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    this.alpha = previous.size ? 0.03 : 0.35;
    this.inflowActive = false;
    for (const n of this.nodes) {
      n._inflow = null;
      n.bloomAlpha = 1;
      n._bloomScale = 1;
    }
    if (this.reducedMotion) this._settlePhysicsSync();
    this.fitToView(false);
    this._notifySceneSync("topic_view", { refit: true });
  }

  async setDataAsync(payload, opts = {}) {
    const safePayload = payload && typeof payload === "object" ? payload : { nodes: [], edges: [] };
    this._layoutSeq = (this._layoutSeq || 0) + 1;
    const mySeq = this._layoutSeq;
    const rawNodes = Array.isArray(safePayload.nodes) ? safePayload.nodes : [];
    const rawEdges = Array.isArray(safePayload.edges) ? safePayload.edges : [];
    const wantTopics = opts.topics !== undefined ? Boolean(opts.topics) : Boolean(this.atlas?.enabled);

    if (wantTopics || rawNodes.length < 80) {
      this.setData(safePayload, { ...opts, _layoutSeq: mySeq });
      return true;
    }

    const preservePositions = opts.preservePositions !== undefined ? Boolean(opts.preservePositions) : true;
    const progressiveStage = opts.progressiveStage ?? null;
    const prevPos = preservePositions && !this.atlas?.enabled ? this._positions() : new Map();
    const prevPosEntries = [];
    for (const [id, pos] of prevPos.entries()) {
      if (!pos) continue;
      prevPosEntries.push([
        id,
        {
          x: pos.x,
          y: pos.y,
          homeX: pos.homeX,
          homeY: pos.homeY,
          nebulaTopic: pos.nebulaTopic ?? null,
          pinnedPos: Boolean(pos.pinnedPos),
          fx: pos.fx ?? null,
          fy: pos.fy ?? null,
        },
      ]);
    }

    const innerRawNodes = rawNodes.filter((rn) => !isKnowledgeNode(rn));
    const innerRawCount = innerRawNodes.length;
    const knowledgeCount = rawNodes.length - innerRawCount;
    const rawExpected = Number(safePayload.expected_node_count) || 0;
    const expectedNodeCount =
      rawExpected > 0 ? Math.max(innerRawCount, rawExpected - knowledgeCount) : innerRawCount;
    const isProgressiveMoons =
      (progressiveStage === "moons" || progressiveStage === "refresh") &&
      prevPosEntries.length > 0 &&
      rawNodes.length > 0;
    const prewarmSteps = isProgressiveMoons
      ? 24
      : preservePositions && prevPosEntries.length > 0
        ? 28
        : 76;
    const previewIndex = safePayload.topic_map
      ? indexTopics(
          safePayload.topic_map,
          innerRawNodes,
          preservePositions ? this.atlas?.index || null : null
        )
      : this.atlas?.index || null;
    const topicHues = previewIndex?.groups
      ? new Map(previewIndex.groups.map((g) => [g.sourceIndex, g.hue]))
      : null;

    let precomputedLayout = null;
    try {
      precomputedLayout = await this._getLayoutWorker().compute({
        nodes: rawNodes,
        edges: rawEdges,
        topicMap: safePayload.topic_map || null,
        prevPosEntries,
        options: {
          expectedNodeCount,
          isProgressiveMoons,
          prewarmSteps,
          preservePositions,
          synthesizeCoreTidalEdges: true,
          topicHues,
        },
      });
    } catch {
      precomputedLayout = null;
    }

    if (mySeq !== this._layoutSeq) {
      return false;
    }
    this.setData(safePayload, { ...opts, precomputedLayout, _layoutSeq: mySeq });
    return true;
  }

  setData(
    payload,
    {
      preservePositions = true,
      topics = this.atlas.enabled,
      progressiveStage = null,
      precomputedLayout = null,
      _layoutSeq = null,
    } = {}
  ) {
    if (_layoutSeq === null || _layoutSeq !== this._layoutSeq) {
      this._layoutSeq = (this._layoutSeq || 0) + 1;
    }
    const flightVisualPos = new Map();
    if (this.flight && !this.reducedMotion && !this.physicsPaused && this.cam?.scale) {
      const nowMs = typeof performance !== "undefined" ? performance.now() : Date.now();
      const fStart = this.flight.start ?? nowMs;
      const frac = clamp((nowMs - fStart) / 640, 0, 1);
      if (frac < 1) {
        const ease = frac * frac * (3 - 2 * frac);
        const cam = this.cam;
        for (const p of this.flight.points || []) {
          const fn = p?.node;
          if (!fn || !fn.id) continue;
          const vx = fn.x + ((p.fromX - cam.x) / cam.scale - fn.x) * (1 - ease);
          const vy = fn.y + ((p.fromY - cam.y) / cam.scale - fn.y) * (1 - ease);
          if (Number.isFinite(vx) && Number.isFinite(vy)) {
            flightVisualPos.set(fn.id, { x: vx, y: vy });
          }
        }
      }
    }
    this.flight = null;
    const prevPos = preservePositions ? this._positions() : new Map();

    this.dataTier = payload.tier;
    this.topicMap = payload?.topic_map || null;
    this.deferredTelemetry =
      payload?.tier === "galaxy" && payload?.deferred_telemetry
        ? payload.deferred_telemetry
        : null;
    this.timeRange = payload.time_range || { min_ts: 0, max_ts: 0, now_ts: Date.now() / 1000 };
    if (payload.truncated) {
      this.dataTruncated = { ...payload.truncated };
      this.truncatedEvents = Boolean(payload.truncated.events);
    }
    const rawNodes = Array.isArray(payload.nodes) ? payload.nodes : [];
    const rawEdges = Array.isArray(payload.edges) ? payload.edges : [];
    const knowledgeCount = rawNodes.reduce((acc, rn) => acc + (isKnowledgeNode(rn) ? 1 : 0), 0);
    const innerRawCount = rawNodes.length - knowledgeCount;
    const rawExpected = Number(payload.expected_node_count) || 0;
    this._expectedNodeCount =
      rawExpected > 0 ? Math.max(innerRawCount, rawExpected - knowledgeCount) : innerRawCount;
    this._clearNebulaSpriteCache();

    this.nodes = [];
    this.nodeById.clear();
    if (!preservePositions || !rawNodes.length) {
      this._setHovered(null, null, 0, 0);
      this.atlasLabels = [];
      this._coreDisks = null;
      if (this._coreLabels) this._coreLabels.length = 0;
      this.nebulaHitTargets = [];
      this.hoveredNebula = null;
    }
    if (!rawNodes.length) {
      this.galaxyState = null;
      this._coreLayer?.hide();
    }

    for (const rn of rawNodes) {
      const old = prevPos.get(rn.id);
      const seed = hashString(rn.id);
      const twSeed = hashString(`${rn.id}:tw`);
      const radius = this._computeRadius(rn);
      const star = computeStarProfile(rn);
      const node = {
        ...rn,
        x: old?.x ?? 0,
        y: old?.y ?? 0,
        vx: 0,
        vy: 0,
        fx: old?.pinnedPos ? old.fx : null,
        fy: old?.pinnedPos ? old.fy : null,
        pinnedPos: Boolean(old?.pinnedPos),
        radius,
        visualRadius: star.visualRadius,
        magBucket: star.magBucket,
        isHub: star.isHub,
        renderAlpha: old?.renderAlpha ?? 1,
        renderScale: old?.renderScale ?? 1,
        labelAlpha: old?.labelAlpha ?? 0,
        idSeed: seed,
        twinklePhase: seed * Math.PI * 2,
        twinkleSpeed: 1.1 + twSeed * 1.0,
        activity: activityLift(rn, this.asOfTs ?? this.timeRange.now_ts),
        bloomAlpha: 1,
        _bloomScale: 1,
        _inflow: null,
        _inflowU: null,
      };
      this.nodes.push(node);
      this.nodeById.set(node.id, node);
    }

    this.coreIds = rawNodes.length ? resolveBinaryCore(this.nodes).coreIds : new Set();

    this.edges = [];
    this._edgeIndex = null;
    this.adjacency.clear();
    if (!this.coreAffinityAdjacency) this.coreAffinityAdjacency = new Map();
    else this.coreAffinityAdjacency.clear();
    this.duplicateNodes = new Set();
    const synthCoreEdges = synthesizeBinaryCoreTidalEdges(this.nodes, rawEdges);
    const allRawEdges = synthCoreEdges.length ? [...rawEdges, ...synthCoreEdges] : rawEdges;
    for (const re of allRawEdges) {
      const src = this.nodeById.get(re.source);
      const dst = this.nodeById.get(re.target);
      if (!src || !dst) continue;
      const edgeSeed = hashString(re.id || `${re.source}:${re.target}`);
      const edge = {
        ...re,
        srcNode: src,
        dstNode: dst,
        idSeed: edgeSeed,
        curveSign: edgeSeed > 0.5 ? 1 : -1,
      };
      this.edges.push(edge);
      if (edge.kind === "duplicate") {
        this.duplicateNodes.add(edge.source);
        this.duplicateNodes.add(edge.target);
      }
      // Session links are a projection, not additional springs or retrieval neighbors.
      // Synthetic `core_affinity` and `projected_conversation` edges stay OUT of `this.adjacency`
      // so TopicAtlas and onlyIssues mode never inherit synthetic/projected links.
      if (!edge.xray_only && edge.kind !== "episode_thread") {
        const targetAdj =
          edge.kind === "core_affinity" || edge.meta?.projected_conversation
            ? this.coreAffinityAdjacency
            : this.adjacency;
        if (!targetAdj.has(src.id)) targetAdj.set(src.id, new Set());
        if (!targetAdj.has(dst.id)) targetAdj.set(dst.id, new Set());
        targetAdj.get(src.id).add(dst.id);
        targetAdj.get(dst.id).add(src.id);
      }
    }

    const oldLayout = this.atlas.key;
    const innerNodesForAtlas = this.nodes.filter((n) => !isKnowledgeNode(n));
    this.atlas.update(payload.topic_map, innerNodesForAtlas, topics, preservePositions);
    if (this.atlas.key !== oldLayout) {
      if (preservePositions && oldLayout === "orbit") this.atlas.saved.set(oldLayout, new Map(prevPos));
      prevPos.clear();
      for (const n of this.nodes) {
        n.fx = n.fy = null;
        n.pinnedPos = false;
      }
    }
    const canUsePrecomputed = Boolean(
      precomputedLayout &&
        !this.atlas?.enabled &&
        this.nodes.length > 0 &&
        precomputedLayout.coords &&
        precomputedLayout.galaxyStateWire &&
        (!Array.isArray(precomputedLayout.nodeIds) ||
          precomputedLayout.nodeIds.length === this.nodes.length)
    );

    if (canUsePrecomputed) {
      this.galaxyState = hydrateGalaxyLayoutSnapshot(this.nodes, this.nodeById, precomputedLayout);
      this.chartRadius = this.galaxyState?.chartRadius || precomputedLayout.chartRadius || 0;
      this._syncSelfNebulaPalette();
      this._refreshNebulaShownCounts();
    } else {
      this._seedLayout(prevPos);
    }

    // Re-sync selected node reference
    if (this.selectedId && !this.nodeById.has(this.selectedId)) {
      this.clearSelection();
    }

    const isGalaxyLayout = !this.atlas?.enabled && Boolean(this.galaxyState);
    const isProgressiveMoons = (progressiveStage === "moons" || progressiveStage === "refresh")
      && prevPos.size > 0 && rawNodes.length > 0;
    const willBloom =
      !isProgressiveMoons && (!preservePositions || prevPos.size === 0) && rawNodes.length > 0 && !this.reducedMotion;

    if (canUsePrecomputed) {
      this.alpha = 0;
    } else if (isProgressiveMoons) {
      // Lock stationary Stage-1 stars at their exact positions while settling newly arrived moons
      // AND allowing any unpinned star whose semantic home/nebula shifted to settle cleanly to equilibrium.
      const tempPinned = [];
      let existingUnpinnedCount = 0;
      let unpinnedMovedCount = 0;
      for (const n of this.nodes) {
        if (isKnowledgeNode(n) && !n.pinnedPos) continue;
        const old = prevPos.get(n.id);
        if (!old || !Number.isFinite(old.x) || !Number.isFinite(old.y)) continue;
        if (n.pinnedPos) {
          n.x = old.x;
          n.y = old.y;
          continue;
        }
        existingUnpinnedCount += 1;
        const canKeepOld = isGalaxyLayout
          ? shouldPreserveUnpinnedGalaxyPos(n, old)
          : old.topicHome === n.topicHome &&
            Math.hypot((Number.isFinite(n.homeX) ? n.homeX : old.x) - old.x, (Number.isFinite(n.homeY) ? n.homeY : old.y) - old.y) <= 120;
        if (canKeepOld) {
          n.x = old.x;
          n.y = old.y;
          if (n.fx === null || n.fx === undefined) {
            n.fx = old.x;
            n.fy = old.y;
            tempPinned.push(n);
          }
        } else {
          unpinnedMovedCount += 1;
        }
      }
      const movedRatio = existingUnpinnedCount > 0 ? unpinnedMovedCount / existingUnpinnedCount : 0;
      this.alpha =
        isGalaxyLayout && unpinnedMovedCount > 0
          ? movedRatio > 0.12
            ? 0.85
            : 0.55
          : 0.28;
      const prewarmSteps = isGalaxyLayout
        ? unpinnedMovedCount > 0
          ? movedRatio > 0.12
            ? 76
            : 48
          : 24
        : Math.min(8, this._layoutSteps(12));
      for (let i = 0; i < prewarmSteps; i += 1) {
        this._stepPhysics();
      }
      for (const n of tempPinned) {
        n.fx = null;
        n.fy = null;
      }
      this.alpha = isGalaxyLayout ? 0 : 0.14;
    } else {
      // Pre-warm physics synchronously to equilibrium so galaxy stars NEVER drift outward on screen
      let unpinnedMovedCount = 0;
      let existingUnpinnedCount = 0;
      if (isGalaxyLayout && preservePositions && prevPos.size > 0) {
        for (const n of this.nodes) {
          if (n.pinnedPos || isKnowledgeNode(n)) continue;
          const old = prevPos.get(n.id);
          if (!old || !Number.isFinite(old.x) || !Number.isFinite(old.y)) continue;
          existingUnpinnedCount += 1;
          if (!shouldPreserveUnpinnedGalaxyPos(n, old)) unpinnedMovedCount += 1;
        }
      }
      const movedRatio = existingUnpinnedCount > 0 ? unpinnedMovedCount / existingUnpinnedCount : 0;
      this.alpha =
        preservePositions && prevPos.size > 0
          ? unpinnedMovedCount > 0
            ? movedRatio > 0.12
              ? 0.85
              : 0.55
            : 0.35
          : 0.95;
      const prewarmSteps = isGalaxyLayout
        ? preservePositions && prevPos.size > 0
          ? unpinnedMovedCount > 0
            ? movedRatio > 0.12
              ? 76
              : 48
            : 28
          : 76
        : this._layoutSteps(preservePositions && prevPos.size > 0 ? 24 : 95);
      for (let i = 0; i < prewarmSteps; i += 1) {
        this._stepPhysics();
      }
      this.alpha = isGalaxyLayout ? 0 : 0.22;
    }

    if (this.reducedMotion) {
      this._settlePhysicsSync();
    }

    // Outside-inward gravitational star inflow (never spawn inside & push outward!)
    this.inflowActive = false;

    let maxDist = 1;
    for (const n of this.nodes) {
      const d = Math.hypot(n.x, n.y);
      if (d > maxDist) maxDist = d;
    }
    const outerRim = Math.max(
      this.chartRadius || 900,
      this.galaxyState?.knowledgeRing?.outerR || 0,
      maxDist
    );

    const activeCoreIds = !this.atlas?.enabled ? this.galaxyState?.core?.coreIds || this.coreIds : null;
    if (
      (isProgressiveMoons || flightVisualPos.size > 0) &&
      !this.reducedMotion &&
      !this.physicsPaused
    ) {
      const newlyArrived = [];
      const clockMs = this._inflowClockMs || 0;
      for (const n of this.nodes) {
        if (activeCoreIds?.has(n.id)) {
          n._inflow = null;
          n.bloomAlpha = 1;
          n._bloomScale = 1;
          continue;
        }
        const flightPos = flightVisualPos.get(n.id);
        if (flightPos && !n.pinnedPos && Math.hypot(n.x - flightPos.x, n.y - flightPos.y) > 2) {
          n._inflow = {
            startMs: null,
            delayMs: 0,
            durationMs: 460,
            fromX: flightPos.x,
            fromY: flightPos.y,
            keepVisible: true,
          };
          n.bloomAlpha = 1;
          n._bloomScale = 1;
          this.inflowActive = true;
        } else if (prevPos.has(n.id)) {
          const prev = prevPos.get(n.id);
          const vis = this._evalPrevVisualState(prev, clockMs);
          if (vis.active) {
            if (!vis.started && !vis.keepVisible && vis.raw) {
              // Entrance hasn't started yet: keep outer-rim bloom smoothly targeting new `(n.x, n.y)`
              n._inflow = { ...vis.raw };
              n.bloomAlpha = vis.bloomAlpha;
              n._bloomScale = vis.bloomScale;
              this.inflowActive = true;
            } else if (
              !n.pinnedPos &&
              Number.isFinite(vis.x) &&
              Number.isFinite(vis.y) &&
              (Math.hypot(n.x - vis.x, n.y - vis.y) > 2 || vis.bloomAlpha < 0.99)
            ) {
              const keepVis = vis.keepVisible || vis.bloomAlpha >= 0.94;
              n._inflow = {
                startMs: null,
                delayMs: 0,
                durationMs: Math.max(vis.remainingMs, 420),
                fromX: vis.x,
                fromY: vis.y,
                keepVisible: keepVis,
                fromAlpha: keepVis ? 1 : vis.bloomAlpha,
                fromScale: keepVis ? 1 : vis.bloomScale,
              };
              n.bloomAlpha = keepVis ? 1 : vis.bloomAlpha;
              n._bloomScale = keepVis ? 1 : vis.bloomScale;
              this.inflowActive = true;
            } else {
              n._inflow = null;
              n.bloomAlpha = 1;
              n._bloomScale = 1;
            }
          } else if (
            !n.pinnedPos &&
            Number.isFinite(prev?.x) &&
            Number.isFinite(prev?.y) &&
            Math.hypot(n.x - prev.x, n.y - prev.y) > 2
          ) {
            n._inflow = {
              startMs: null,
              delayMs: 0,
              durationMs: 420,
              fromX: prev.x,
              fromY: prev.y,
              keepVisible: true,
            };
            n.bloomAlpha = 1;
            n._bloomScale = 1;
            this.inflowActive = true;
          } else {
            n._inflow = null;
            n.bloomAlpha = 1;
            n._bloomScale = 1;
          }
        } else {
          newlyArrived.push(n);
        }
      }
      this._attachOutsideInflow(newlyArrived, {
        outerRim,
        maxDist,
        radialMul: 1.28,
        radialAdd: 180,
        swirlRad: 0.18,
        inwardSweepMs: 0,
        maxDelayMs: 170,
        durationMs: 580,
      });
    } else if (willBloom && !this.physicsPaused) {
      this._attachOutsideInflow(this.nodes, {
        outerRim,
        maxDist,
        radialMul: 1.36,
        radialAdd: 220,
        swirlRad: 0.22,
        inwardSweepMs: 170,
        maxDelayMs: 110,
        durationMs: 680,
      });
    } else {
      for (const n of this.nodes) {
        n._inflow = null;
        n.bloomAlpha = 1;
        n._bloomScale = 1;
      }
    }

    // Re-bind active pointer / hover references to the new node and edge instances by ID
    if (this.pointer || this.hoveredEdge || this.hoveredId) {
      const edgeById = new Map();
      for (const e of this.edges) {
        if (e?.id) edgeById.set(e.id, e);
      }
      if (this.pointer) {
        if (this.pointer.clickedNode) {
          this.pointer.clickedNode = this.nodeById.get(this.pointer.clickedNode.id) || null;
        }
        if (this.pointer.clickedEdge) {
          this.pointer.clickedEdge = this.pointer.clickedEdge.id
            ? edgeById.get(this.pointer.clickedEdge.id) || null
            : null;
        }
      }
      if (this.hoveredEdge) {
        this.hoveredEdge = this.hoveredEdge.id ? edgeById.get(this.hoveredEdge.id) || null : null;
      }
      if (this.hoveredId && !this.nodeById.has(this.hoveredId)) {
        this.hoveredId = null;
      }
    }

    this._bumpDataRev();
    this.wakeAmbient();
    if (this.atlas.key !== oldLayout) {
      this.fitToView(false);
    } else if (isProgressiveMoons) {
      if (this.autoFit && !this.pointer?.down && !this.selectedId) {
        this.fitToView(false);
      }
    } else if (!preservePositions || prevPos.size === 0 || this.autoFit) {
      this.fitToView(false);
    }
    this._requestRender();
    this._notifySceneSync("data", {
      refit: this.atlas.key !== oldLayout || !preservePositions || prevPos.size === 0,
    });
  }

  _computeRadius(node) {
    const heat = Number(node.heat || 1);
    const deg = Number(node.degree || 0);
    switch (node.kind) {
      case "entity":
        return clamp(11 + Math.sqrt(Math.max(1, deg)) * 3.1, 11, 21);
      case "fact":
        return clamp(8.5 + Math.sqrt(Math.max(1, heat)) * 2.1 + Math.min(deg, 8) * 0.65, 9, 20);
      case "episode":
        return clamp(10.5 + Math.min(deg, 6) * 0.8, 10.5, 16);
      case "notebook":
        return node.pinned ? 13.5 : 10.5;
      case "note":
        return 10;
      case "event":
        return clamp(6.8 + Math.min(deg, 5) * 0.7, 6.8, 11.5);
      case "conversation":
      case "session":
        return 12;
      case "self_fact":
        return clamp(10 + Math.sqrt(Math.max(1, heat)) * 1.4, 10, 15.5);
      case "public_experience":
        return 11.5;
      case "knowledge_card":
        return node.pinned || node.meta?.pinned ? 14.5 : 12.5;
      case "knowledge_doc":
        return node.pinned || node.meta?.pinned ? 15.5 : 13.5;
      default:
        return 9.5;
    }
  }

  /* ---------- Visibility & Bi-Temporal State ---------- */

  getNodeTemporalState(node, ts = this.asOfTs) {
    if (ts === null || ts === undefined) {
      const isSup = (node.kind === "fact" || node.kind === "self_fact") && Boolean(node.superseded_by);
      return {
        visible: true,
        activeAtTime: !isSup && node.is_active !== false,
        historicalActive: false,
        supersededGhost: isSup,
      };
    }
    const t = ts;
    const birth = Number(node.valid_from || node.created_at || 0);
    // Evidence and the dialogue directory must share the same exact cutoff.
    if (birth > (node.kind === "event" || node.kind === "episode" || node.kind === "conversation" ? t : t + 1)) {
      return { visible: false, activeAtTime: false, historicalActive: false, supersededGhost: false };
    }
    if (node.kind === "fact" || node.kind === "self_fact") {
      const vUntil = node.valid_until !== null && node.valid_until !== undefined ? Number(node.valid_until) : null;
      const activeAtT = vUntil === null || vUntil > t;
      return {
        visible: true,
        activeAtTime: activeAtT,
        historicalActive: activeAtT && Boolean(node.superseded_by),
        supersededGhost: !activeAtT,
      };
    }
    return { visible: true, activeAtTime: true, historicalActive: false, supersededGhost: false };
  }

  isNodeVisible(node) {
    return this.isNodeInLayer(node) && this.getNodeTemporalState(node).visible;
  }

  // A camera change affects projection, never membership or the time cutoff.
  // Keep live node references in painter order so inflow, physics and the
  // binary orbit still use this frame's coordinates, scales and opacity.
  _galaxyLayers() {
    const cached = this._visibleLayerCache;
    if (cached && cached.focus === this.atlas?.focus) return cached;
    const stars = [];
    const sessions = [];
    const coreIds = this.galaxyState?.core?.coreIds;
    let knowledgeCount = 0;
    for (const node of this.nodes) {
      const temporal = this.isNodeInLayer(node) && this.getNodeTemporalState(node);
      if (!temporal?.visible) {
        node.labelAlpha = 0;
        continue;
      }
      stars.push({
        node, temporal, core: Boolean(coreIds?.has(node.id)),
        sprite: null, labelText: null, labelWidth: 0,
        index: stars.length, score: -Infinity, candidate: null,
      });
      if (node.kind === "session" || node.galaxyRole === "satellite_session") sessions.push(node);
      else if (isKnowledgeNode(node)) knowledgeCount++;
    }
    this._visibleLayerCache = { stars, sessions, knowledgeCount, focus: this.atlas?.focus };
    return this._visibleLayerCache;
  }

  isNodeInLayer(node) {
    if (this.atlas?.focus && !this.atlas.contains(node.id)) return false;
    return this.inBaseLayer(node);
  }

  inBaseLayer(node) {
    if (isKnowledgeNode(node)) {
      if (!this.showKnowledgeRing || this.atlas?.enabled) return false;
    }
    if (this.domainView === "world") {
      const isPublicStar =
        node.kind === "public_experience" ||
        node.zone === 0 ||
        (node.kind === "self_fact" && nodeHasPublicLens(node));
      if (!isPublicStar) return false;
    } else if (!this.visibleKinds.has(node.kind)) {
      return false;
    }
    if (this.onlyIssues) {
      if (node.issues && node.issues.length > 0) return true;
      const coreIds = this.galaxyState?.core?.coreIds || this.coreIds;
      if (coreIds?.has(node.id)) return false;
      // Keep direct partner/canonical facts of duplicate issues visible too
      const adj = this.adjacency.get(node.id);
      if (adj) {
        for (const nid of adj) {
          if (coreIds?.has(nid)) continue;
          const peer = this.nodeById.get(nid);
          if (peer?.issues?.length > 0) return true;
        }
      }
      return this.duplicateNodes?.has(node.id) || false;
    }
    return true;
  }

  _renderEdges(focusId, focusConvKey, illumination) {
    // Conversation traces and episode readers can light up an entire chain.
    if (this.atlas.enabled || !this.galaxyState || this.episodeFocus || focusConvKey !== null) {
      return this.edges;
    }
    if (!this._edgeIndex) this._edgeIndex = new GalaxyEdgeIndex(this.edges);
    return this._edgeIndex.candidates(this, focusId, illumination);
  }

  isEdgeVisible(edge) {
    if (edge.xray_only && !this.xrayMode && !this.onlyIssues) return false;
    if (edge.kind === "core_affinity" && (this.atlas?.enabled || this.onlyIssues)) return false;
    if (isZoneKEdge(edge) && (!this.showKnowledgeRing || this.atlas?.enabled)) return false;
    const src = edge.srcNode || this.nodeById?.get(edge.source);
    const dst = edge.dstNode || this.nodeById?.get(edge.target);
    if (!src || !dst || !this.isNodeVisible(src) || !this.isNodeVisible(dst)) return false;
    if (edge.meta?.conversation_key && !this.visibleKinds.has("conversation")) return false;
    if (edge.kind === "episode_thread" && !this.visibleThreadIds(edge).length) return false;
    return true;
  }

  visibleThreadIds(edge) {
    const times = edge.meta?.threads || {};
    return Object.keys(times).filter(id => this.asOfTs === null || times[id] <= this.asOfTs);
  }

  setEpisodeFocus(focus) {
    this.episodeFocus = focus;
    this.atlas?.reveal(this);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    this._requestRender();
    this._notifySceneSync("episode_focus");
  }

  /* ---------- Public Controls ---------- */

  setVisibleKinds(kindsSet) {
    this.visibleKinds = new Set(kindsSet);
    this._refreshNebulaShownCounts();
    this.atlas?.reveal(this);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    if (this.searchHits?.size) this._traceSearch();
    if (!this.atlas?.enabled && this.galaxyState) {
      this._requestRender();
    } else {
      this.reheat(0.32);
    }
    this._notifySceneSync("visible_kinds");
  }

  setDomainView(view) {
    const next = typeof view === "string" && view ? view : "all";
    if (this.domainView === next) {
      this._syncSelfNebulaPalette();
      this._refreshNebulaShownCounts();
      return;
    }
    this.domainView = next;
    this._syncSelfNebulaPalette();
    this._clearNebulaSpriteCache();
    this._refreshNebulaShownCounts();
    this.atlas?.reveal(this);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    if (this.searchHits?.size) this._traceSearch();
    this._requestRender();
    this._notifySceneSync("domain_view");
  }

  setShowKnowledgeRing(flag) {
    const next = Boolean(flag);
    if (this.showKnowledgeRing === next) return;
    this.showKnowledgeRing = next;
    if (!next && this.selectedId) {
      const sel = this.nodeById.get(this.selectedId);
      if (isKnowledgeNode(sel)) this.clearSelection();
    }
    this._bumpVisibilityRev();
    this.wakeAmbient();
    this._requestRender();
    this._notifySceneSync("knowledge_ring");
  }

  getKnowledgeCount() {
    let count = 0;
    for (const n of this.nodes) {
      if (isKnowledgeNode(n)) count += 1;
    }
    return count;
  }

  focusNodeById(nodeId, { fly = true } = {}) {
    const node = this.nodeById.get(nodeId);
    if (!node) return false;
    if (isKnowledgeNode(node)) {
      if (!this.showKnowledgeRing) this.showKnowledgeRing = true;
      if (this.atlas?.enabled) this.setTopicView(false);
      if (!this.visibleKinds.has(node.kind)) this.visibleKinds.add(node.kind);
      if (this.onlyIssues) this.onlyIssues = false;
      this._bumpVisibilityRev();
    }
    this.selectNode(nodeId, { fly });
    return true;
  }

  setOnlyIssues(flag) {
    this.onlyIssues = Boolean(flag);
    if (this.onlyIssues) this.xrayMode = true;
    this._refreshNebulaShownCounts();
    this._bumpVisibilityRev();
    this.wakeAmbient();
    if (!this.atlas?.enabled && this.galaxyState) {
      this._requestRender();
    } else {
      this.reheat(0.28);
    }
    this._notifySceneSync("only_issues");
  }

  setXrayMode(flag) {
    this.xrayMode = Boolean(flag);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    this._requestRender();
    this._notifySceneSync("xray_mode");
  }

  setAsOfTimestamp(tsOrNull) {
    const before = this.asOfTs;
    this.asOfTs = tsOrNull === null || tsOrNull === undefined ? null : Number(tsOrNull);
    if (before !== this.asOfTs) {
      const newlyBorn = [];
      let maxDist = 1;
      for (const n of this.nodes) {
        n.activity = activityLift(n, this.asOfTs ?? this.timeRange.now_ts);
        if (!this.getNodeTemporalState(n).visible) {
          n._inflow = null;
          n._inflowU = null;
          n.bloomAlpha = 1;
          n._bloomScale = 1;
        } else if (
          before !== null &&
          !this.getNodeTemporalState(n, before).visible &&
          !this.reducedMotion &&
          !this.physicsPaused
        ) {
          newlyBorn.push(n);
          const d = Math.hypot(n.x, n.y);
          if (d > maxDist) maxDist = d;
        }
      }
      if (newlyBorn.length > 0) {
        const outerRim = Math.max(
          this.chartRadius || 900,
          this.galaxyState?.knowledgeRing?.outerR || 0,
          maxDist
        );
        this._attachOutsideInflow(newlyBorn, {
          outerRim,
          maxDist,
          radialMul: 1.24,
          radialAdd: 140,
          swirlRad: 0.15,
          inwardSweepMs: 0,
          maxDelayMs: 75,
          durationMs: 440,
          startMs: null,
        });
      }
      this.traceLight = null;
    }
    this._refreshNebulaShownCounts();
    this.atlas?.reveal(this);
    this._bumpVisibilityRev();
    this.wakeAmbient();
    this._requestRender();
    this._notifySceneSync("as_of");
  }

  setPhysicsPaused(paused) {
    this.physicsPaused = Boolean(paused);
    this._labelLayoutCache = null;
    // A settled galaxy only needs its two orbiting cores to wake up.
    if (!this.physicsPaused && this.alpha < 0.08 && (this.atlas?.enabled || !this.galaxyState)) {
      this.alpha = 0.25;
    }
    this.wakeAmbient();
    this._requestRender();
  }

  reheat(amount = 0.6) {
    this.alpha = Math.max(this.alpha, amount);
    this.wakeAmbient();
    this._requestRender();
  }

  relayout() {
    for (const n of this.nodes) {
      n.pinnedPos = false;
      n.fx = null;
      n.fy = null;
    }
    if (this.atlas.enabled) {
      this._seedLayout(new Map());
      this.reheat();
      this.fitToView(false);
      this._notifySceneSync("relayout", { refit: true });
      return;
    }
    this.setData(
      {
        nodes: this.nodes,
        edges: this.edges.filter((e) => e.kind !== "core_affinity"),
        tier: this.dataTier,
        truncated: this.dataTruncated,
        time_range: this.timeRange,
        topic_map: this.topicMap || this.atlas.data,
        expected_node_count: this._expectedNodeCount,
      },
      { preservePositions: false }
    );
  }

  selectNode(nodeId, { fly = true } = {}) {
    const node = this.nodeById.get(nodeId);
    if (!node) return this.clearSelection();
    if (fly && !this.returnView) {
      this.returnView = { ...this.cam, autoFit: this.autoFit, width: this.width, height: this.height };
      this.autoFit = false;
    }
    this._setHovered(null, null, 0, 0);
    this.selectedId = nodeId;
    this.atlas.reveal(this);
    this.wakeAmbient();
    // Show the inspector first so the camera can use its actual dimensions.
    this.callbacks.onNodeSelect?.(node);
    if (fly) this.flyToNode(nodeId);
    this._requestRender();
    this._notifySceneSync("select", { nodeId, fly });
  }

  clearSelection() {
    this.selectedId = null;
    this.episodeFocus = null;
    this.atlas?.reveal(this);
    const view = this.returnView;
    this.returnView = null;
    this.wakeAmbient();
    if (view) {
      this.autoFit = view.autoFit;
      const tx = view.x + (this.width - view.width) / 2;
      const ty = view.y + (this.height - view.height) / 2;
      this._animateCamera(tx, ty, view.scale, 520);
    }
    this._requestRender();
    this._notifySceneSync("clear_selection");
  }

  _traceSearch() {
    this.traceLight = searchTrace(this.edges, this.searchHits, this.searchPathEdges, e => this.isEdgeVisible(e));
  }

  setSearchOverlay(searchResponse, { fly = true } = {}) {
    this.searchHits.clear();
    this.traceLight = null;
    this.searchPathEdges.clear();
    this._searchVersion = (this._searchVersion || 0) + 1;
    this._labelLayoutCache = null;
    this.wakeAmbient();
    if (!searchResponse || !Array.isArray(searchResponse.results)) {
      this._requestRender();
      return;
    }

    const layerToPrefix = {
      facts: "fact",
      episodes: "episode",
      events: "event",
      notebook: "notebook",
      notes: "note",
      knowledge: "knowledge",
    };

    const hitPairs = new Set();
    for (const r of searchResponse.results) {
      const prefix = layerToPrefix[r.layer] || r.layer;
      const nid = `${prefix}:${r.id}`;
      if (this.nodeById.has(nid)) {
        this.searchHits.set(nid, {
          rank: Number(r.rank || 1),
          score: Number(r.score || 0),
          viaHop: Number(r.via_hop || 0),
          result: r,
        });
      }
      const paths = r.score_breakdown?.graph_paths || [];
      for (const p of paths) {
        const seedId = `fact:${p.seed_fact_id}`;
        if (!p.via_entity && nid && seedId) {
          hitPairs.add(`${seedId}|${nid}`);
          hitPairs.add(`${nid}|${seedId}`);
        }
        // Highlight entity bridge edges too (matching both display label and canonical entity_name)
        if (p.via_entity) {
          const entNeedle = String(p.via_entity).replace(/^@/, "").trim().toLowerCase();
          for (const node of this.nodes) {
            if (node.kind !== "entity") continue;
            const labelNorm = String(node.label || "").replace(/^@/, "").trim().toLowerCase();
            const entityNameNorm = String(node.meta?.entity_name || "").replace(/^@/, "").trim().toLowerCase();
            if (entNeedle && (labelNorm === entNeedle || entityNameNorm === entNeedle)) {
              hitPairs.add(`${seedId}|${node.id}`);
              hitPairs.add(`${node.id}|${seedId}`);
              hitPairs.add(`${node.id}|${nid}`);
              hitPairs.add(`${nid}|${node.id}`);
            }
          }
        }
      }
    }

    for (const e of this.edges) {
      if (!e.xray_only && (e.kind === "has_entity" || e.kind === "fact_link")
        && e.srcNode.zone === e.dstNode.zone && hitPairs.has(`${e.source}|${e.target}`)) {
        this.searchPathEdges.add(e.id);
      }
    }

    this._traceSearch();
    this.searchStart = performance.now();
    // Frame the hit together with its direct provenance.
    const first = fly && searchResponse.results[0];
    if (first) {
      const prefix = layerToPrefix[first.layer] || first.layer;
      const firstId = `${prefix}:${first.id}`;
      if (this.nodeById.has(firstId)) {
        this.flyToNode(firstId);
      }
    }
    this._requestRender();
    this._notifySceneSync("search");
  }

  clearSearchOverlay() {
    this.traceLight = null;
    this.searchHits.clear();
    this.searchPathEdges.clear();
    this._searchVersion = (this._searchVersion || 0) + 1;
    this._labelLayoutCache = null;
    this.wakeAmbient();
    this._requestRender();
    this._notifySceneSync("search_clear");
  }

  /**
   * Apply a `/api/checkup` health report in-place onto existing graph nodes and
   * X-Ray duplicate edges without re-seeding layout or reheating physics.
   */
  applyCheckupOverlay(checkupReport) {
    if (!checkupReport || !Array.isArray(checkupReport.checks)) {
      return { issueNodes: 0, duplicateEdges: 0, duplicatePairs: [] };
    }

    const { issuesByNode, duplicatePairs, duplicateEdgeSpecs } = extractCheckupOverlay(checkupReport);

    // Preserve non-checkup issues (e.g. session archive_backlog) and clear stale checkup issues
    for (const n of this.nodes) {
      const kept = Array.isArray(n.issues) && n.issues.length > 0
        ? n.issues.filter((iss) => !CHECKUP_CHECK_IDS.has(iss?.check))
        : [];
      const incoming = issuesByNode.get(n.id);
      if (incoming?.length) {
        const room = Math.max(0, 8 - kept.length);
        n.issues = room > 0 ? kept.concat(incoming.slice(0, room)) : kept;
      } else {
        n.issues = kept;
      }
    }

    // Rebuild X-Ray duplicate edges & duplicateNodes set in-place without touching physics or adjacency
    if (this.hoveredEdge?.kind === "duplicate") {
      this.hoveredEdge = null;
    }
    if (this.pointer?.clickedEdge?.kind === "duplicate") {
      this.pointer.clickedEdge = null;
    }
    this.edges = this.edges.filter((e) => e.kind !== "duplicate");
    this._edgeIndex = null;
    this.duplicateNodes = new Set();

    let duplicateEdges = 0;
    for (const spec of duplicateEdgeSpecs) {
      const src = this.nodeById.get(spec.source);
      const dst = this.nodeById.get(spec.target);
      if (!src || !dst) continue;
      const edgeSeed = hashString(spec.id);
      this.edges.push({
        ...spec,
        srcNode: src,
        dstNode: dst,
        idSeed: edgeSeed,
        curveSign: edgeSeed > 0.5 ? 1 : -1,
      });
      this.duplicateNodes.add(spec.source);
      this.duplicateNodes.add(spec.target);
      duplicateEdges += 1;
    }

    let issueNodes = 0;
    for (const n of this.nodes) {
      if (n.issues && n.issues.length > 0) issueNodes += 1;
    }

    this._bumpVisibilityRev();
    this.wakeAmbient();
    if (this.onlyIssues && this.autoFit && issueNodes > 0) {
      this.fitToView(false);
    } else {
      this._requestRender();
    }
    this._notifySceneSync("checkup");
    return { issueNodes, duplicateEdges, duplicatePairs };
  }

  highlightKind(kind) {
    if (this._previewKind === kind) return;
    this._previewKind = kind;
    this.wakeAmbient();
    this._requestRender();
  }

  getVisibleCounts({ legend = false } = {}) {
    let nodes = 0;
    let edges = 0;
    let active = 0;
    let historical = 0;
    const kindCounts = legend ? new Map() : null;
    const coreIds = this.galaxyState?.core?.coreIds;
    const hasDeferred = this.dataTier === "galaxy" && Boolean(this.deferredTelemetry);
    for (const n of this.nodes) {
      if (!this.isNodeVisible(n)) continue;
      nodes += 1;
      if (kindCounts && !coreIds?.has(n.id)) {
        const kind = starKind(n, this.domainView);
        kindCounts.set(kind, (kindCounts.get(kind) || 0) + 1);
      }
      const st = this.getNodeTemporalState(n);
      if (st.activeAtTime) active += 1;
      if (st.historicalActive) historical += 1;
    }
    const loaded = nodes;
    for (const e of this.edges) {
      if (hasDeferred && e.meta?.projected_conversation) continue;
      if (this.isEdgeVisible(e)) edges += 1;
    }
    if (hasDeferred) {
      const eventLayerOk =
        this.domainView !== "world" &&
        Boolean(this.visibleKinds?.has?.("event")) &&
        !this.atlas?.focus;
      if (eventLayerOk) {
        const dt = this.deferredTelemetry;
        const births = Array.isArray(dt.event_births) ? dt.event_births : [];
        const eo = Array.isArray(dt.event_only_edges) ? dt.event_only_edges : [];
        const ke = Array.isArray(dt.kept_to_event_edges) ? dt.kept_to_event_edges : [];
        const selfIssues = Array.isArray(dt.event_issue_indices) ? dt.event_issue_indices : [];
        const M = births.length;
        const ts = this.asOfTs;
        const onlyIss = Boolean(this.onlyIssues);
        const xray = Boolean(this.xrayMode);
        let hasIssuePeer = null;
        if (onlyIss) {
          hasIssuePeer = new Uint8Array(M);
          for (let i = 0; i < selfIssues.length; i += 1) {
            const idx = selfIssues[i];
            if (idx >= 0 && idx < M) hasIssuePeer[idx] = 1;
          }
          const coreIds = this.galaxyState?.core?.coreIds || this.coreIds;
          for (let k = 0; k < ke.length; k += 1) {
            const [keptId, ie, flags] = ke[k];
            if ((flags & 4) || ie < 0 || ie >= M || hasIssuePeer[ie]) continue;
            if (coreIds?.has?.(keptId)) continue;
            const peer = this.nodeById?.get(keptId);
            if (peer?.issues?.length > 0) hasIssuePeer[ie] = 1;
          }
        }
        const evVis = new Uint8Array(M);
        for (let i = 0; i < M; i += 1) {
          if (onlyIss && !hasIssuePeer[i]) continue;
          if (ts !== null && ts !== undefined && births[i] > ts) continue;
          evVis[i] = 1;
          nodes += 1;
          active += 1;
        }
        const convVis = Boolean(this.visibleKinds?.has?.("conversation"));
        const zkVis = Boolean(this.showKnowledgeRing && !this.atlas?.enabled);
        for (let k = 0; k < eo.length; k += 1) {
          const [ia, ib, flags] = eo[k];
          if (ia < 0 || ia >= M || ib < 0 || ib >= M) continue;
          if (!evVis[ia] || !evVis[ib]) continue;
          if ((flags & 1) && !convVis) continue;
          if ((flags & 2) && !zkVis) continue;
          if ((flags & 4) && !xray && !onlyIss) continue;
          edges += 1;
        }
        const keptVisCache = new Map();
        for (let k = 0; k < ke.length; k += 1) {
          const [keptId, ie, flags] = ke[k];
          if (ie < 0 || ie >= M || !evVis[ie]) continue;
          if ((flags & 1) && !convVis) continue;
          if ((flags & 2) && !zkVis) continue;
          if ((flags & 4) && !xray && !onlyIss) continue;
          let kv = keptVisCache.get(keptId);
          if (kv === undefined) {
            const kn = this.nodeById?.get(keptId);
            kv = Boolean(kn && this.isNodeVisible(kn));
            keptVisCache.set(keptId, kv);
          }
          if (kv) edges += 1;
        }
      }
    }
    const counts = { nodes, edges, active, historical };
    if (legend) Object.assign(counts, { loaded, kindCounts });
    return counts;
  }

  /* ---------- Camera Animations ---------- */

  zoomBy(factor, screenX = this.width / 2, screenY = this.height / 2) {
    this.flight = null;
    this.autoFit = false;
    this.returnView = null;
    const minScale = Math.min(0.08, this.fitScale * 0.85);
    const newScale = clamp(this.cam.scale * factor, minScale, 3.6);
    const wx = (screenX - this.cam.x) / this.cam.scale;
    const wy = (screenY - this.cam.y) / this.cam.scale;
    this.cam.scale = newScale;
    this.cam.x = screenX - wx * newScale;
    this.cam.y = screenY - wy * newScale;
    this.camAnim = null;
    this.wakeAmbient();
    this._notifyZoomChange();
    this._requestRender();
  }

  flyToNode(nodeId, { targetScale = null } = {}) {
    const node = this.nodeById.get(nodeId);
    if (!node) return;
    this.autoFit = false;
    this.wakeAmbient();
    const { left, top, bottom, right } = this.viewportInsets;
    // Frame direct connections around the selection in the area left by the
    // inspector. Bound the zoom so one distant node cannot shrink the whole view.
    const w = Math.max(80, this.width - left - right);
    const h = Math.max(80, this.height - top - bottom);
    if (this.episodeFocus?.nodes.has(nodeId) && this.episodeFocus.nodes.size > 1 && !targetScale) {
      let x0 = node.x, y0 = node.y, x1 = node.x, y1 = node.y;
      for (const id of this.episodeFocus.nodes) {
        const n = this.nodeById.get(id);
        if (!n || !this.isNodeVisible(n)) continue;
        x0 = Math.min(x0, n.x); x1 = Math.max(x1, n.x);
        y0 = Math.min(y0, n.y); y1 = Math.max(y1, n.y);
      }
      const scale = Math.min(1.55, Math.max(48, w - 120) / Math.max(x1 - x0, 1),
        Math.max(48, h - 88) / Math.max(y1 - y0, 1));
      this._animateCamera(left + (w - (x0 + x1) * scale) / 2,
        top + (h - (y0 + y1) * scale) / 2, scale, 540);
      return;
    }
    const isKNode = isKnowledgeNode(node);
    const coreIds = !this.atlas?.enabled ? this.galaxyState?.core?.coreIds : null;
    const isCoreTarget = Boolean(coreIds?.has(node.id));
    let dx = isKNode ? 220 : 150;
    let dy = isKNode ? 220 : 150;
    for (const id of this.adjacency.get(nodeId) || []) {
      if (!isCoreTarget && coreIds?.has(id)) continue;
      const peer = this.nodeById.get(id);
      if (!this.isNodeVisible(peer)) continue;
      const adx = Math.abs(peer.x - node.x);
      const ady = Math.abs(peer.y - node.y);
      dx = Math.max(dx, isKNode ? Math.min(adx, 420) : adx);
      dy = Math.max(dy, isKNode ? Math.min(ady, 420) : ady);
    }
    const minScale = isCoreTarget
      ? Math.max(0.18, (this.fitScale || 0.32) * 0.94)
      : isKNode
        ? Math.max(Math.min(0.68, Math.min(w, h) / 1100), (this.fitScale || 0.35) * 1.45)
        : Math.min(0.6, Math.min(w, h) / 1200);
    const focusScale = clamp(Math.min((w - 80) / (2 * dx), (h - 78) / (2 * dy)), minScale, 1.25);
    const desiredScale = targetScale ?? (isCoreTarget ? focusScale : Math.max(this.cam.scale, focusScale));
    const targetScreenX = (left + this.width - right) / 2;
    const targetScreenY = (top + this.height - bottom) / 2;
    this._animateCamera(
      targetScreenX - node.x * desiredScale,
      targetScreenY - node.y * desiredScale,
      desiredScale,
      540
    );
  }

  _nodeMatchesNebula(node, target) {
    if (!node || !target) return false;
    if (target.parentKey || target.isSubCluster) {
      if (node.nebulaSubTopic != null) return node.nebulaSubTopic === target.key;
      if (target.memberIds && typeof target.memberIds.has === "function") {
        return target.memberIds.has(node.id);
      }
      return false;
    }
    return node.nebulaTopic === target.key;
  }

  _resolveNebulaBounds(target) {
    if (!target || !Array.isArray(this.nodes) || !this.nodes.length) return null;
    const xs = [];
    const ys = [];
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const n of this.nodes) {
      if (!this.isNodeVisible(n) || !this._nodeMatchesNebula(n, target)) continue;
      if (!Number.isFinite(n.x) || !Number.isFinite(n.y)) continue;
      xs.push(n.x);
      ys.push(n.y);
      if (n.x < minX) minX = n.x;
      if (n.x > maxX) maxX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.y > maxY) maxY = n.y;
    }
    if (!xs.length) return null;
    xs.sort((a, b) => a - b);
    ys.sort((a, b) => a - b);
    return {
      x: xs[Math.floor(xs.length / 2)],
      y: ys[Math.floor(ys.length / 2)],
      rx: Math.max(60, (maxX - minX) * 0.5),
      ry: Math.max(55, (maxY - minY) * 0.5),
    };
  }

  flyToNebula(neb) {
    if (!neb) return;
    const isSub = Boolean(neb.parentKey || neb.isSubCluster);
    let tx = Number(neb.x);
    let ty = Number(neb.y);
    let rx = Number(neb.rx);
    let ry = Number(neb.ry);
    if (!Number.isFinite(tx) || !Number.isFinite(ty) || !Number.isFinite(rx) || rx <= 0 || !Number.isFinite(ry) || ry <= 0) {
      const live = this._resolveNebulaBounds(neb);
      if (live) {
        if (!Number.isFinite(tx)) tx = live.x;
        if (!Number.isFinite(ty)) ty = live.y;
        if (!Number.isFinite(rx) || rx <= 0) rx = live.rx;
        if (!Number.isFinite(ry) || ry <= 0) ry = live.ry;
      }
    }
    if ((!Number.isFinite(tx) || !Number.isFinite(ty)) && neb.parentKey && this.galaxyState?.nebulae?.length) {
      const parent = this.galaxyState.nebulae.find((item) => item.key === neb.parentKey);
      if (parent) {
        if (!Number.isFinite(tx)) tx = Number(parent.x);
        if (!Number.isFinite(ty)) ty = Number(parent.y);
        if (!Number.isFinite(rx) || rx <= 0) rx = (Number(parent.rx) || 180) * 0.55;
        if (!Number.isFinite(ry) || ry <= 0) ry = (Number(parent.ry) || 160) * 0.55;
      }
    }
    if (!Number.isFinite(tx) || !Number.isFinite(ty)) return;

    this.autoFit = false;
    this.returnView = null;
    this.wakeAmbient();
    const ins = this.viewportInsets || { top: 0, right: 0, bottom: 0, left: 0 };
    const safeW = Math.max(120, this.width - ins.left - ins.right);
    const safeH = Math.max(120, this.height - ins.top - ins.bottom);
    const spanX = isSub
      ? Math.max(170, (Number.isFinite(rx) && rx > 0 ? rx : 115) * 2.55)
      : Math.max(240, (Number.isFinite(rx) && rx > 0 ? rx : 180) * 2.45);
    const spanY = isSub
      ? Math.max(155, (Number.isFinite(ry) && ry > 0 ? ry : 105) * 2.55)
      : Math.max(220, (Number.isFinite(ry) && ry > 0 ? ry : 160) * 2.45);
    const minZoom = isSub
      ? Math.max(0.55, (this.fitScale || 0.4) * 1.65)
      : Math.max(0.45, (this.fitScale || 0.4) * 1.35);
    const maxZoom = isSub ? 2.65 : 2.2;
    const targetScale = clamp(
      Math.min((safeW - 64) / spanX, (safeH - 64) / spanY),
      minZoom,
      maxZoom
    );
    const centerX = ins.left + safeW / 2;
    const centerY = ins.top + safeH / 2;
    this._animateCamera(
      centerX - tx * targetScale,
      centerY - ty * targetScale,
      targetScale,
      540
    );
  }

  setViewportInsets({ top = 0, right = 0, bottom = 0, left = 0 } = {}) {
    const prev = this.viewportInsets;
    this.viewportInsets = {
      top: Math.max(0, Number(top) || 0),
      right: Math.max(0, Number(right) || 0),
      bottom: Math.max(0, Number(bottom) || 0),
      left: Math.max(0, Number(left) || 0),
    };
    if (prev.left !== left || prev.right !== right || prev.top !== top || prev.bottom !== bottom) {
      if (this.nodes.length && this.autoFit && !this.camAnim) this.fitToView(false);
      else this._requestRender();
      this._notifySceneSync("viewport_insets");
    }
  }

  fitToView(animate = true) {
    this.autoFit = true;
    this.returnView = null;
    const ins = this.viewportInsets || { top: 0, right: 0, bottom: 0, left: 0 };
    const safeLeft = clamp(ins.left, 0, Math.max(0, this.width - 80));
    const safeRight = clamp(ins.right, 0, Math.max(0, this.width - safeLeft - 80));
    const safeTop = clamp(ins.top, 0, Math.max(0, this.height - 80));
    const safeBottom = clamp(ins.bottom, 0, Math.max(0, this.height - safeTop - 80));

    const safeW = Math.max(80, this.width - safeLeft - safeRight);
    const safeH = Math.max(80, this.height - safeTop - safeBottom);
    const safeCenterX = safeLeft + safeW / 2;
    const safeCenterY = safeTop + safeH / 2;

    if (this.atlas?.measure(this)) {
      this.atlas.place(this, this._positions(), seedStarChart, true);
      this.alpha = 0.24;
    }

    const visible = this.nodes.filter((n) => this.isNodeVisible(n));
    if (!visible.length) {
      this.cam = { x: safeCenterX, y: safeCenterY, scale: 1 };
      this.camAnim = null;
      this._requestRender();
      return;
    }
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const n of visible) {
      const r = n.radius || 12;
      minX = Math.min(minX, n.x - (r + 36));
      maxX = Math.max(maxX, n.x + (r + 36));
      minY = Math.min(minY, n.y - (r + 24));
      maxY = Math.max(maxY, n.y + (r + 36));
    }
    // Keep a complete map exactly concentric with the declination circles.
    // Subsets and user-pinned outliers still fit to their individual bounds.
    if (this.atlas?.overview) {
      const seen = new Set(visible.map(n => n.topicHome));
      for (const g of this.atlas.index.groups) {
        if (!seen.has(g.key)) continue;
        const { x, y, r } = g.place;
        minX = Math.min(minX, x - r);
        maxX = Math.max(maxX, x + r);
        minY = Math.min(minY, y - r);
        maxY = Math.max(maxY, y + r);
      }
    } else if (!this.atlas?.enabled && !this.onlyIssues && !visible.some((n) => n.pinnedPos)) {
      if (this.galaxyState?.nebulae?.length) {
        const z2Nodes = [];
        const z2Radii = [];
        const z1Sessions = [];
        const kNodes = [];
        const visibleNebKeys = new Set();
        for (const n of visible) {
          if (isKnowledgeNode(n)) {
            kNodes.push(n);
          } else if (
            n.kind === "session" ||
            n.galaxyRole === "satellite_session" ||
            n.zone === 1 ||
            n.kind === "public_experience" ||
            n.zone === 0
          ) {
            z1Sessions.push(n);
          } else {
            z2Nodes.push(n);
            z2Radii.push(Math.hypot(n.x, n.y));
            if (n.nebulaTopic) visibleNebKeys.add(n.nebulaTopic);
          }
        }
        if (z2Nodes.length > 0 && visibleNebKeys.size > 0) {
          const activeNebulae = this.galaxyState.nebulae.filter((neb) => visibleNebKeys.has(neb.key));
          const frameNebulae = activeNebulae.length ? activeNebulae : this.galaxyState.nebulae;
          let gMinX = Infinity;
          let gMaxX = -Infinity;
          let gMinY = Infinity;
          let gMaxY = -Infinity;
          let nebulaExtent = 0;

          for (const neb of frameNebulae) {
            const rx = Math.max(110, neb.rx || 160);
            const ry = Math.max(95, neb.ry || 140);
            gMinX = Math.min(gMinX, neb.x - (rx + 46));
            gMaxX = Math.max(gMaxX, neb.x + (rx + 46));
            gMinY = Math.min(gMinY, neb.y - (ry + 72));
            gMaxY = Math.max(gMaxY, neb.y + (ry + 72));
            const ext = Math.hypot(neb.x, neb.y) + Math.max(rx, ry);
            if (ext > nebulaExtent) nebulaExtent = ext;
          }

          z2Radii.sort((a, b) => a - b);
          const pickPct = (sorted, p) => {
            if (!sorted.length) return 0;
            return sorted[clamp(Math.floor((sorted.length - 1) * p), 0, sorted.length - 1)];
          };
          const p97Zone2R = pickPct(z2Radii, 0.97);
          const p98Zone2R = pickPct(z2Radii, 0.98);

          for (const n of z2Nodes) {
            if (Math.hypot(n.x, n.y) > p97Zone2R + 1e-6) continue;
            const pad = (n.radius || 12) + 24;
            gMinX = Math.min(gMinX, n.x - pad);
            gMaxX = Math.max(gMaxX, n.x + pad);
            gMinY = Math.min(gMinY, n.y - pad);
            gMaxY = Math.max(gMaxY, n.y + pad);
          }

          const core = this.galaxyState.core;
          const hasVisibleCore = Boolean(
            core?.coreIds?.size &&
              ((core.boiserNode && this.isNodeVisible(core.boiserNode)) ||
                (core.hakimiNode && this.isNodeVisible(core.hakimiNode)))
          );
          if (hasVisibleCore) {
            const corePad = (core.exclusionRadius || 220) * 1.05;
            gMinX = Math.min(gMinX, -corePad);
            gMaxX = Math.max(gMaxX, corePad);
            gMinY = Math.min(gMinY, -corePad);
            gMaxY = Math.max(gMaxY, corePad);
          }

          const tightChartR = Math.max(480, Math.round(Math.max(nebulaExtent, p98Zone2R) + 45));
          this.chartRadius = tightChartR;

          if (z1Sessions.length > 0) {
            const maxSessionPull = Math.max(180, tightChartR * 0.22);
            const baseMinX = gMinX;
            const baseMaxX = gMaxX;
            const baseMinY = gMinY;
            const baseMaxY = gMaxY;
            for (const s of z1Sessions) {
              const pad = (s.radius || 12) + 36;
              gMinX = Math.min(gMinX, Math.max(baseMinX - maxSessionPull, s.x - pad));
              gMaxX = Math.max(gMaxX, Math.min(baseMaxX + maxSessionPull, s.x + pad));
              gMinY = Math.min(gMinY, Math.max(baseMinY - maxSessionPull, s.y - pad));
              gMaxY = Math.max(gMaxY, Math.min(baseMaxY + maxSessionPull, s.y + pad));
            }
          }

          if (this.showKnowledgeRing && kNodes.length > 0 && this.galaxyState.knowledgeRing) {
            const ringExtent = (this.galaxyState.knowledgeRing.outerR || tightChartR * 1.44) + 64;
            gMinX = Math.min(gMinX, -ringExtent);
            gMaxX = Math.max(gMaxX, ringExtent);
            gMinY = Math.min(gMinY, -ringExtent);
            gMaxY = Math.max(gMaxY, ringExtent);
          }

          if (Number.isFinite(gMinX) && Number.isFinite(gMaxX) && Number.isFinite(gMinY) && Number.isFinite(gMaxY)) {
            minX = gMinX;
            maxX = gMaxX;
            minY = gMinY;
            maxY = gMaxY;
          }
        }
      } else if (visible.length === this.nodes.length) {
        const extent = Math.max((this.chartRadius || 0) * 1.07, -minX, maxX, -minY, maxY);
        minX = minY = -extent;
        maxX = maxY = extent;
      }
    }
    const spanX = Math.max(120, maxX - minX);
    const spanY = Math.max(120, maxY - minY);
    const marginX = this.atlas?.overview ? Math.min(44, safeW * 0.09) : Math.min(24, Math.floor(safeW * 0.06));
    const marginY = this.atlas?.overview ? 30 : Math.min(24, Math.floor(safeH * 0.06));
    const labels = this.galaxyState?.nebulae?.length && !this.onlyIssues;
    const sides = labels && sideLabels(safeW, safeH - 10);
    const padX = sides ? Math.min(185, safeW * .173) : marginX;
    const padY = labels && !sides ? clamp(safeH * .135, Math.min(65, safeH * .22), 76) : marginY;
    const availW = Math.max(60, safeW - padX * 2);
    const availH = Math.max(60, safeH - padY * 2);
    const scale = Math.min(availW / spanX, availH / spanY, 1.45);
    this.fitScale = scale;
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const tx = safeCenterX - cx * scale;
    const ty = safeCenterY - cy * scale;
    if (animate && !this.reducedMotion) {
      this._animateCamera(tx, ty, scale, 480);
    } else {
      this.cam = { x: tx, y: ty, scale };
      this.camAnim = null;
      this.wakeAmbient();
      this._notifyZoomChange();
      this._requestRender();
    }
  }

  _animateCamera(tx, ty, scale, durationMs = 420) {
    this.wakeAmbient();
    if (this.reducedMotion) {
      this.cam = { x: tx, y: ty, scale };
      this.camAnim = null;
      this._notifyZoomChange();
      this._requestRender();
      return;
    }
    this.camAnim = {
      startTime: performance.now(),
      duration: durationMs,
      from: { ...this.cam },
      to: { x: tx, y: ty, scale },
    };
    this._requestRender();
  }

  _stepCamera(now) {
    if (!this.camAnim) return;
    const t = clamp((now - this.camAnim.startTime) / this.camAnim.duration, 0, 1);
    const ease = smoothstep(0, 1, t);
    const prevScale = this.cam.scale;
    this.cam.x = this.camAnim.from.x + (this.camAnim.to.x - this.camAnim.from.x) * ease;
    this.cam.y = this.camAnim.from.y + (this.camAnim.to.y - this.camAnim.from.y) * ease;
    this.cam.scale = this.camAnim.from.scale + (this.camAnim.to.scale - this.camAnim.from.scale) * ease;
    if (Math.abs(this.cam.scale - prevScale) > 1e-5 || t >= 1) {
      this._notifyZoomChange();
    }
    if (t >= 1) this.camAnim = null;
  }

  /* ---------- Physics Step ---------- */

  _stepPhysics() {
    const activeNodes = this.nodes.filter((n) => this.isNodeVisible(n));
    const nLen = activeNodes.length;
    if (nLen === 0) {
      this.alpha = 0;
      return;
    }

    const a = this.alpha;
    const repulseBase = 3900;
    const isGalaxy = !this.atlas?.enabled && Boolean(this.galaxyState);
    const coreIds = isGalaxy ? this.galaxyState?.core?.coreIds : null;

    // Sweep along x so distant stars never enter the pair loop.
    // Only the filtered array is sorted. Drawing and hit-test order stay intact.
    activeNodes.sort((na, nb) => na.x - nb.x);
    const range = isGalaxy ? 132 : 360;
    const rangeSq = range * range;
    for (let i = 0; i < nLen; i += 1) {
      const ni = activeNodes[i];
      const ci = isGalaxy ? (ni.chargeScale ?? 1) : 1;
      if (isGalaxy && ci === 0) continue;
      const iMoon = isGalaxy && ni.galaxyRole === "moon";
      const iSun = isGalaxy && ni.galaxyRole === "sun";
      for (let j = i + 1; j < nLen; j += 1) {
        const nj = activeNodes[j];
        let dx = nj.x - ni.x;
        if (dx > range) break;
        let dy = nj.y - ni.y;
        if (Math.abs(dy) > range) continue;
        const cj = isGalaxy ? (nj.chargeScale ?? 1) : 1;
        if (isGalaxy && cj === 0) continue;
        const jMoon = isGalaxy && nj.galaxyRole === "moon";
        if (iMoon && jMoon && (dx > 38 || Math.abs(dy) > 38)) continue;
        let d2 = dx * dx + dy * dy;
        if (d2 > rangeSq) continue;
        if (d2 < 1) {
          dx = (hashString(ni.id + nj.id) - 0.5) * 2;
          dy = (hashString(nj.id + ni.id) - 0.5) * 2;
          d2 = dx * dx + dy * dy + 1;
        }
        const dist = Math.sqrt(d2);
        const ux = dx / dist;
        const uy = dy / dist;

        const chargeFactor = isGalaxy ? ci * cj : 1;
        // Coulomb repulsion
        const force = (repulseBase / Math.max(520, d2)) * a * chargeFactor;
        ni.vx -= ux * force;
        ni.vy -= uy * force;
        nj.vx += ux * force;
        nj.vy += uy * force;

        // Minimum breathing separation so labels never pile up
        let minSep;
        if (isGalaxy) {
          const jSun = nj.galaxyRole === "sun";
          const pad = iMoon && jMoon ? 10 : iMoon || jMoon ? 14 : iSun && jSun ? 48 : 22;
          minSep = ni.radius + nj.radius + pad;
        } else {
          minSep = ni.radius + nj.radius + (ni.isHub || nj.isHub ? 52 : 42);
        }
        if (dist < minSep) {
          const push = (minSep - dist) * 0.16 * a * chargeFactor;
          ni.vx -= ux * push;
          ni.vy -= uy * push;
          nj.vx += ux * push;
          nj.vy += uy * push;
        }
      }
    }

    if (isGalaxy) {
      // 2 & 3. Semantic Galaxy force engine (horizon barrier, asymmetric springs, zero radial rings)
      applyGalaxyForces(activeNodes, this.edges, this.galaxyState, a);
    } else {
      // 2. Spring attraction along visible non-xray edges (TopicAtlas / fallback)
      const restByKind = {
        has_entity: 110,
        fact_link: 155,
        supersedes: 130,
        evidence: 142,
        next_turn: 70, conversation_start: 84, reply_version: 44,
        tag_affinity: 175,
      };
      const stiffByKind = {
        has_entity: 0.042,
        fact_link: 0.032,
        supersedes: 0.038,
        evidence: 0.026,
        next_turn: 0.05, conversation_start: 0.035, reply_version: 0.028,
        tag_affinity: 0.015,
      };

      const activeSet = new Set(activeNodes);
      for (const e of this.edges) {
        if (e.xray_only || e.kind === "episode_thread" || e.kind === "core_affinity") continue;
        const src = e.srcNode;
        const dst = e.dstNode;
        if (!activeSet.has(src) || !activeSet.has(dst)) continue;
        if (this.atlas?.enabled && src.topicHome !== dst.topicHome) continue;
        const dx = dst.x - src.x;
        const dy = dst.y - src.y;
        const dist = Math.hypot(dx, dy) || 1;
        const rest = restByKind[e.kind] || 140;
        const k = (stiffByKind[e.kind] || 0.032) * a;
        // A long connection may change a star's angle without collapsing its orbit.
        const disp = Math.min(dist - rest, 115) * k;
        const fx = (dx / dist) * disp;
        const fy = (dy / dist) * disp;
        src.vx += fx;
        src.vy += fy;
        dst.vx -= fx;
        dst.vy -= fy;
      }

      // 3. Keep the central cluster loose, and let outer stars follow tighter arcs.
      for (const n of activeNodes) {
        const r = Math.hypot(n.x, n.y) || 1;
        const pull = (n.orbit - r) * (n.radialStrength || 0) * a / r;
        n.vx += n.x * pull + (n.homeX - n.x) * (n.anchorStrength || 0) * a;
        n.vy += n.y * pull + (n.homeY - n.y) * (n.anchorStrength || 0) * a;
      }
    }

    // 4. Integrate velocities (strictly honoring pinned fx/fy and damping 0.84 / clamp 18)
    for (const n of activeNodes) {
      if (n.fx !== null && n.fx !== undefined) {
        n.x = n.fx;
        n.y = n.fy;
        n.vx = 0;
        n.vy = 0;
      } else if (coreIds?.has(n.id)) {
        n.vx = 0;
        n.vy = 0;
      } else {
        n.vx *= 0.84;
        n.vy *= 0.84;
        const speed = Math.hypot(n.vx, n.vy);
        if (speed > 18) {
          n.vx = (n.vx / speed) * 18;
          n.vy = (n.vy / speed) * 18;
        }
        n.x += n.vx;
        n.y += n.vy;
      }
    }

    this._positionsDirty = true;
    if (this._visibleLayerCache) this._visibleLayerCache.clusters = null;
    this.alpha *= 0.986;
  }

  /* ---------- Coordinate Conversion & Hit Testing ---------- */

  screenToWorld(sx, sy) {
    return {
      x: (sx - this.cam.x) / this.cam.scale,
      y: (sy - this.cam.y) / this.cam.scale,
    };
  }

  worldToScreen(wx, wy) {
    return {
      x: wx * this.cam.scale + this.cam.x,
      y: wy * this.cam.scale + this.cam.y,
    };
  }

  _hitTestNode(sx, sy) {
    const { x: wx, y: wy } = this.screenToWorld(sx, sy);
    const core = !this.atlas?.enabled ? this.galaxyState?.core : null;
    const coreIds = core?.coreIds || null;
    const coreScale = coreIds?.size ? getBinaryCoreScale(core) : 1;
    const coreRH = coreIds?.size
      ? Math.max(23 * coreScale, 13 / Math.max(0.05, this.cam.scale))
      : 23;
    const grid = this._getSpatialGrid();
    if (this._positionsDirty !== false || grid.nodes !== this.nodes || grid.coreIds !== coreIds) {
      grid.rebuild(this.nodes, coreIds);
      this._positionsDirty = false;
    }
    return grid.hitTest(
      wx,
      wy,
      this.cam.scale,
      (n) => this.isNodeVisible(n),
      coreIds?.size
        ? (n) => Math.max(28 * coreScale, (this._coreDisks?.find(disk => disk.node === n)?.rH ?? coreRH) * 1.35, n.radius || 22)
        : null
    );
  }

  _hitTestEdgePill(sx, sy) {
    const pad = 5;
    for (let i = this.clickableEdgePills.length - 1; i >= 0; i -= 1) {
      const pill = this.clickableEdgePills[i];
      if (
        sx >= pill.x - pad &&
        sx <= pill.x + pill.w + pad &&
        sy >= pill.y - pad &&
        sy <= pill.y + pill.h + pad
      ) {
        return pill.edge;
      }
    }
    return null;
  }

  _hitTestThread(sx, sy) {
    // Nodes and labels win. A drag starting on a thin path can still pan normally.
    const p = this.screenToWorld(sx, sy);
    let best = null, distance = 5 / this.cam.scale;
    for (const { edge, seg } of this.threadLines) {
      const { x0, y0, cx, cy, x1, y1 } = seg;
      if (p.x < Math.min(x0, cx, x1) - distance || p.x > Math.max(x0, cx, x1) + distance ||
          p.y < Math.min(y0, cy, y1) - distance || p.y > Math.max(y0, cy, y1) + distance) continue;
      let a = { x: x0, y: y0 };
      const isCurved = Math.abs(cx - (x0 + x1) * 0.5) > 0.5 || Math.abs(cy - (y0 + y1) * 0.5) > 0.5;
      const steps = isCurved || !edge.directed ? 10 : 1;
      for (let i = 1; i <= steps; i++) {
        const b = quadPoint(x0, y0, cx, cy, x1, y1, i / steps);
        const dx = b.x - a.x, dy = b.y - a.y;
        const t = clamp(((p.x - a.x) * dx + (p.y - a.y) * dy) / (dx * dx + dy * dy || 1), 0, 1);
        const d = Math.hypot(p.x - a.x - t * dx, p.y - a.y - t * dy);
        if (d < distance) { distance = d; best = edge; }
        a = b;
      }
    }
    return best;
  }

  _hitTestLabel(sx, sy) {
    const contains = r => sx >= r.bx && sx <= r.bx + r.bw && sy >= r.by - 3 && sy <= r.by + r.bh + 3;
    return this._coreLabels?.find(contains)?.node || this.atlasLabels?.find(contains)?.node;
  }

  _hitTestNebula(sx, sy) {
    if (this.atlas?.enabled || !this.nebulaHitTargets?.length) return null;
    for (let i = this.nebulaHitTargets.length - 1; i >= 0; i -= 1) {
      const t = this.nebulaHitTargets[i];
      if (sx >= t.x && sx <= t.x + t.w && sy >= t.y && sy <= t.y + t.h) {
        return t.nebula;
      }
    }
    return null;
  }

  _setHovered(node, edge, sx, sy, clientX = null, clientY = null) {
    const nextNodeId = node ? node.id : null;
    const nextEdgeId = edge ? edge.id : null;
    const prevEdgeId = this.hoveredEdge ? this.hoveredEdge.id : null;

    if (nextNodeId !== this.hoveredId || nextEdgeId !== prevEdgeId) {
      this.hoveredId = nextNodeId;
      this.hoveredEdge = edge || null;
      if (this.canvas?.style) {
        this.canvas.style.cursor = node || edge ? "pointer" : this.pointer?.down ? "grabbing" : "grab";
      }
      this.wakeAmbient();
      this._requestRender();
    }
    if (typeof this.callbacks.onHover === "function") {
      this.callbacks.onHover(node || null, edge || null, sx, sy, clientX, clientY);
    }
  }

  _onPointerDown(ev) {
    if (this.externalRendererActive) return;
    const pointer = this.pointer;
    if (ev.button !== 0 || pointer.down) return;
    this._cancelHoverMoveRaf();
    this.flight = null;
    this.camAnim = null;
    this.wakeAmbient();
    const rect = this._getCanvasRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;

    pointer.down = true;
    pointer.pointerId = ev.pointerId;
    pointer.lastX = sx;
    pointer.lastY = sy;
    pointer.moved = false;

    // Remember the click target without moving or temporarily pinning any star.
    const pillEdge = this._hitTestEdgePill(sx, sy);
    if (pillEdge) {
      pointer.mode = "edge_pill";
      pointer.clickedEdge = pillEdge;
    } else {
      const label = this._hitTestLabel(sx, sy);
      pointer.clickedNode = label || this._hitTestNode(sx, sy);
      pointer.mode = label ? "label" : pointer.clickedNode ? "node" : "pan";
      if (!pointer.clickedNode) {
        pointer.clickedNebula = this._hitTestNebula(sx, sy);
        pointer.clickedEdge = pointer.clickedNebula ? null : this._hitTestThread(sx, sy);
      }
      this.canvas.style.cursor = "grabbing";
    }
    this._requestRender();
  }

  _processHoverPointerMove(ev) {
    const rect = this._getCanvasRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;

    if (sx < 0 || sy < 0 || sx > this.width || sy > this.height) {
      if (this.hoveredNebula) {
        this.hoveredNebula = null;
        this.wakeAmbient();
        this._requestRender();
      }
      if (this.hoveredId || this.hoveredEdge) this._setHovered(null, null, 0, 0);
      return;
    }

    const overHudIsland = Boolean(
      ev.target && typeof ev.target.closest === "function" && ev.target.closest(".hud-island")
    );
    if (ev.target !== this.canvas || overHudIsland) {
      if ((!this.externalLabels || this.nebulaHitTargets?.length > 0) && this.hoveredNebula) {
        this.hoveredNebula = null;
        this.wakeAmbient();
        this._requestRender();
      }
      if (this.hoveredId || this.hoveredEdge) {
        this._setHovered(null, null, 0, 0);
      } else if (typeof this.callbacks.onHover === "function") {
        this.callbacks.onHover(null, null, 0, 0);
      }
      return;
    }

    const pillEdge = this._hitTestEdgePill(sx, sy);
    if (pillEdge) {
      if (this.hoveredNebula) {
        this.hoveredNebula = null;
        this.wakeAmbient();
      }
      this._setHovered(null, pillEdge, sx, sy, ev.clientX, ev.clientY);
      return;
    }
    const label = this._hitTestLabel(sx, sy);
    const hit = label ? null : this._hitTestNode(sx, sy);
    const nebHit = !label && !hit ? this._hitTestNebula(sx, sy) : null;
    const thread = !label && !hit && !nebHit ? this._hitTestThread(sx, sy) : null;
    const sameNeb =
      nebHit === this.hoveredNebula ||
      Boolean(
        nebHit &&
          this.hoveredNebula &&
          nebHit.key === this.hoveredNebula.key &&
          Boolean(nebHit.isSubCluster) === Boolean(this.hoveredNebula.isSubCluster) &&
          (nebHit.parentKey || null) === (this.hoveredNebula.parentKey || null)
      );
    if (!sameNeb) {
      this.hoveredNebula = nebHit || null;
      this.wakeAmbient();
      this._requestRender();
    }
    this._setHovered(hit, thread, sx, sy, ev.clientX, ev.clientY);
    if (!hit && this.canvas?.style) {
      this.canvas.style.cursor = label || nebHit || thread ? "pointer" : "grab";
    }
  }

  _onPointerMove(ev) {
    if (this.externalRendererActive) return;
    if (!this.pointer.down) {
      this._pendingHoverEvent = {
        clientX: ev.clientX,
        clientY: ev.clientY,
        target: ev.target,
      };
      if (this._hoverMoveRaf === null || this._hoverMoveRaf === undefined) {
        if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
          this._hoverMoveRaf = window.requestAnimationFrame(() => {
            this._hoverMoveRaf = null;
            const pending = this._pendingHoverEvent;
            this._pendingHoverEvent = null;
            if (pending && !this.pointer?.down && !this.suspended && !this._docHidden) {
              this._processHoverPointerMove(pending);
            }
          });
        } else {
          const pending = this._pendingHoverEvent;
          this._pendingHoverEvent = null;
          this._processHoverPointerMove(pending);
        }
      }
      return;
    }

    if (ev.pointerId === this.pointer.pointerId) this._panToPointer(ev);
  }

  _panToPointer(ev) {
    const pointer = this.pointer;
    const rect = this._getCanvasRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    const dx = sx - pointer.lastX;
    const dy = sy - pointer.lastY;
    if (!pointer.moved) {
      // Keep the camera still for a tap, then pan by the full displacement.
      if (Math.hypot(dx, dy) <= 4) return;
      pointer.moved = true;
      if (pointer.mode !== "edge_pill") {
        this.autoFit = false;
        this.returnView = null;
        this.hoveredNebula = null;
        if (this.hoveredId || this.hoveredEdge) this._setHovered(null, null, 0, 0);
      }
    }
    if (pointer.mode === "edge_pill" || (!dx && !dy)) return;
    this.cam.x += dx;
    this.cam.y += dy;
    pointer.lastX = sx;
    pointer.lastY = sy;
    this.wakeAmbient();
    this._requestRender();
  }

  _onPointerUp(ev) {
    if (this.externalRendererActive) return;
    const pointer = this.pointer;
    if (!pointer.down || (ev && ev.pointerId !== pointer.pointerId)) return;
    const cancelled = ev?.type === "pointercancel";
    if (!cancelled && ev) this._panToPointer(ev);
    const { mode, moved, clickedNode, clickedEdge, clickedNebula } = pointer;
    pointer.down = false;
    pointer.pointerId = null;
    pointer.mode = null;
    pointer.clickedNode = null;
    pointer.clickedEdge = null;
    pointer.clickedNebula = null;
    this.canvas.style.cursor = this.hoveredId || this.hoveredEdge || this.hoveredNebula ? "pointer" : "grab";
    this.wakeAmbient();

    if (cancelled || moved) {
      pointer.lastClickNodeId = null;
    } else if (clickedEdge) {
      this.callbacks.onEdgeClick?.(clickedEdge);
    } else if (clickedNebula) {
      this.flyToNebula(clickedNebula);
    } else if (clickedNode) {
      if (mode === "node") {
        const now = performance.now();
        const isDbl = pointer.lastClickNodeId === clickedNode.id && now - pointer.lastClickTime < 340;
        pointer.lastClickTime = now;
        pointer.lastClickNodeId = clickedNode.id;

        if (isDbl) {
          clickedNode.pinnedPos = !clickedNode.pinnedPos;
          if (clickedNode.pinnedPos && !this.atlas?.enabled && this.galaxyState?.core?.coreIds?.has(clickedNode.id)) {
            const coreR = this.galaxyState.core.binaryRadius;
            if (coreR > 0) {
              const d = Math.hypot(clickedNode.x, clickedNode.y);
              if (d > 1e-3) {
                const k = coreR / d;
                clickedNode.x *= k;
                clickedNode.y *= k;
              }
            }
          }
          clickedNode.fx = clickedNode.pinnedPos ? clickedNode.x : null;
          clickedNode.fy = clickedNode.pinnedPos ? clickedNode.y : null;
          this.invalidateScene();
          this.callbacks.onNodePinToggle?.(clickedNode);
        }
      }
      this.selectNode(clickedNode.id);
    } else if (mode === "pan" && this.selectedId !== null) {
      this.clearSelection();
      this.callbacks.onCanvasClick?.();
    }

    this._requestRender();
  }

  _onWheel(ev) {
    if (this.externalRendererActive) return;
    ev.preventDefault();
    this.wakeAmbient();
    const rect = this._getCanvasRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    const factor = ev.deltaY < 0 ? 1.11 : 0.9;
    this.zoomBy(factor, sx, sy);
  }

  /* ---------- Offscreen Cache Accessors ---------- */

  _ensureBackdrop(theme) {
    const w = this.width;
    const h = this.height;
    const bgKey = `${theme}:${Math.round(w * this.dpr)}:${Math.round(h * this.dpr)}:${this.dpr}`;
    if (!this._bgCanvas || this._bgKey !== bgKey) {
      releaseCanvasBackingStore(this._bgCanvas);
      this._bgCanvas = buildBackgroundCanvas(theme, w, h, this.dpr);
      this._bgKey = bgKey;
    }
    const pKey = `${Math.round(w / 80)}:${Math.round(h / 80)}`;
    if (!this._parallaxStars.length || this._parallaxKey !== pKey) {
      this._parallaxStars = buildParallaxStars(w, h);
      this._parallaxKey = pKey;
    }
  }

  getNodeSprite(theme, kind, magBucket, variant) {
    if (!this._nodeSpriteCache) this._nodeSpriteCache = new Map();
    const key = `${theme}:${kind}:${magBucket}:${variant}`;
    let sp = this._nodeSpriteCache.get(key);
    if (!sp) {
      sp = buildNodeSprite(theme, kind, magBucket, variant);
      this._nodeSpriteCache.set(key, sp);
    }
    return sp;
  }

  _getHaloSprite(theme, kind) {
    if (!this._haloSpriteCache) this._haloSpriteCache = new Map();
    const key = `${theme}:${kind}`;
    let sp = this._haloSpriteCache.get(key);
    if (!sp) {
      sp = buildHaloSprite(theme, kind);
      this._haloSpriteCache.set(key, sp);
    }
    return sp;
  }

  _getNebulaSprite(theme, neb) {
    if (!this._nebulaSpriteCache) this._nebulaSpriteCache = new Map();
    const idPart = neb.key ?? neb.name ?? neb.index ?? "";
    const lobeSig = Array.isArray(neb.lobes) ? neb.lobes.length : 0;
    const lensTag = neb.isSelfNebula && this.domainView === "world" ? "world" : "std";
    const rotSig = Math.round((neb.rot || 0) * 100);
    const key = `${theme}:${lensTag}:${idPart}:${Math.round(neb.rx || 0)}:${Math.round(neb.ry || 0)}:${lobeSig}:${rotSig}`;
    let entry = this._nebulaSpriteCache.get(key);
    if (entry) {
      // Refresh LRU order on cache hit
      this._nebulaSpriteCache.delete(key);
      this._nebulaSpriteCache.set(key, entry);
      return entry;
    }
    entry = buildNebulaSprite(theme, neb, this.domainView);
    this._nebulaSpriteCache.set(key, entry);
    while (this._nebulaSpriteCache.size > MAX_NEBULA_SPRITES) {
      const oldestKey = this._nebulaSpriteCache.keys().next().value;
      const old = this._nebulaSpriteCache.get(oldestKey);
      this._nebulaSpriteCache.delete(oldestKey);
      releaseCanvasBackingStore(old?.canvas);
    }
    return entry;
  }

  _measureTextWidth(ctx, font, text, letterSpacing = "0px") {
    if (!this._textWidthCache) this._textWidthCache = new Map();
    const key = `${font}\0${letterSpacing}\0${text}`;
    const cached = this._textWidthCache.get(key);
    if (cached !== undefined) return cached;
    ctx.font = font;
    setCtxLetterSpacing(ctx, letterSpacing);
    const width = ctx.measureText(text).width;
    setCtxLetterSpacing(ctx, "0px");
    if (this._textWidthCache.size > 2400) {
      this._textWidthCache.clear();
    }
    this._textWidthCache.set(key, width);
    return width;
  }

  /* ---------- World-Locked Celestial RA/Dec Graticule ---------- */

  _drawCelestialGraticule(ctx, pal, theme, w, h, layers) {
    const scale = this.cam.scale;
    const poleRadius = Math.max(200, this.chartRadius * 1.06);
    const rim = poleRadius * scale;
    const lowFade = smoothstep(45, 128, rim);
    const highFade = clamp(1 - (scale - 2.45) / 1.15, 0.22, 1);
    const masterAlpha = lowFade * highFade;
    if (masterAlpha <= 0.02 || w < 80 || h < 80) return;

    const origin = this.worldToScreen(0, 0);
    const ox = origin.x;
    const oy = origin.y;

    // Max & min distance from origin to viewport rectangle
    const corners = [
      Math.hypot(0 - ox, 0 - oy),
      Math.hypot(w - ox, 0 - oy),
      Math.hypot(0 - ox, h - oy),
      Math.hypot(w - ox, h - oy),
    ];
    const maxScreenDist = Math.max(...corners) + 32;
    const nearestX = clamp(ox, 0, w);
    const nearestY = clamp(oy, 0, h);
    const minScreenDist = Math.hypot(nearestX - ox, nearestY - oy);

    // Use the 0° declination circle as the outer scale for the full map.
    const worldStep = poleRadius / 6;
    const screenStep = worldStep * scale;
    const minorAlpha = smoothstep(100, 180, screenStep);
    const isLight = theme === "light";

    const firstRing = Math.max(1, Math.floor((minScreenDist - 12) / Math.max(1, screenStep)));
    const lastRing = Math.min(40, Math.ceil(maxScreenDist / Math.max(1, screenStep)));

    ctx.save();
    // Subtle graduations run around the equator, independent of screen DPI.
    const rimAlpha = masterAlpha * (1 - smoothstep(1.1, 1.7, scale / this.fitScale));
    if (this.nodes.length && rimAlpha > 0.01 && rim > 88) {
      ctx.globalAlpha = rimAlpha;
      ctx.strokeStyle = isLight ? "rgba(64,75,90,0.40)" : "rgba(167,197,231,0.36)";
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      const marks = rim < 200 ? 96 : 192;
      for (let i = 0; i < marks; i++) {
        const theta = Math.PI * 2 * i / marks;
        const dx = Math.cos(theta);
        const dy = Math.sin(theta);
        const len = i % (marks / 12) === 0 ? 9 : i % (marks / 24) === 0 ? 5 : 2;
        ctx.moveTo(ox + rim * dx, oy + rim * dy);
        ctx.lineTo(ox + (rim + len) * dx, oy + (rim + len) * dy);
      }
      ctx.stroke();
      ctx.beginPath();
      ctx.lineWidth = 0.8;
      ctx.arc(ox, oy, rim, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.globalAlpha = masterAlpha * 0.65;
    if (this.nodes.length && rimAlpha > 0.01) {
      // The full-field grid recedes into the sky past the chart edge.
      const fade = ctx.createRadialGradient(ox, oy, rim * 0.86, ox, oy, rim * 1.45);
      fade.addColorStop(0, pal.graticuleLine);
      fade.addColorStop(1, pal.graticuleMinor);
      pal = { ...pal, graticuleLine: fade, graticuleMajor: fade };
    }

    // 1. Minor intermediate declination circles (7.5° steps at close zoom)
    if (minorAlpha > 0.04) {
      ctx.save();
      ctx.globalAlpha = masterAlpha * minorAlpha;
      ctx.strokeStyle = pal.graticuleMinor;
      ctx.lineWidth = 0.6;
      ctx.beginPath();
      for (let i = Math.max(0, firstRing - 1); i <= lastRing; i += 1) {
        const r = (i + 0.5) * screenStep;
        if (r > 18 && r <= maxScreenDist) {
          ctx.moveTo(ox + r, oy);
          ctx.arc(ox, oy, r, 0, Math.PI * 2);
        }
      }
      ctx.stroke();
      ctx.restore();
    }

    // 2. Primary concentric declination circles (+75°, +60°, +45°, +30°, +15°, 0°, ...)
    ctx.beginPath();
    ctx.strokeStyle = pal.graticuleLine;
    ctx.lineWidth = 0.75;
    for (let i = firstRing; i <= lastRing; i += 1) {
      if (i % 2 === 0) continue; // draw major even rings separately
      const r = i * screenStep;
      ctx.moveTo(ox + r, oy);
      ctx.arc(ox, oy, r, 0, Math.PI * 2);
    }
    ctx.stroke();

    ctx.beginPath();
    ctx.strokeStyle = pal.graticuleMajor;
    ctx.lineWidth = 0.85;
    for (let i = firstRing; i <= lastRing; i += 1) {
      if (i % 2 !== 0) continue;
      const r = i * screenStep;
      ctx.moveTo(ox + r, oy);
      ctx.arc(ox, oy, r, 0, Math.PI * 2);
    }
    ctx.stroke();

    // 3. Radial Right Ascension meridians (every 2h = 30°; odd hours fade in at close zoom)
    const innerGap = Math.max(18, screenStep * 0.42);
    const outerLen = maxScreenDist;

    if (minorAlpha > 0.04) {
      ctx.save();
      ctx.globalAlpha = masterAlpha * minorAlpha;
      ctx.strokeStyle = pal.graticuleMinor;
      ctx.lineWidth = 0.6;
      ctx.beginPath();
      for (let hIdx = 1; hIdx < 24; hIdx += 2) {
        const ang = (hIdx * Math.PI) / 12 - Math.PI / 2;
        const ca = Math.cos(ang);
        const sa = Math.sin(ang);
        ctx.moveTo(ox + ca * innerGap, oy + sa * innerGap);
        ctx.lineTo(ox + ca * outerLen, oy + sa * outerLen);
      }
      ctx.stroke();
      ctx.restore();
    }

    ctx.beginPath();
    ctx.strokeStyle = pal.graticuleLine;
    ctx.lineWidth = 0.52;
    for (let hIdx = 0; hIdx < 24; hIdx += 2) {
      const ang = (hIdx * Math.PI) / 12 - Math.PI / 2;
      const ca = Math.cos(ang);
      const sa = Math.sin(ang);
      ctx.moveTo(ox + ca * innerGap, oy + sa * innerGap);
      ctx.lineTo(ox + ca * outerLen, oy + sa * outerLen);
    }
    ctx.stroke();

    // Delicate celestial pole crosshair at origin (omitted when Binary Black Hole occupies origin)
    const hasBinaryCore = !this.atlas?.enabled && Boolean(this.galaxyState?.core?.coreIds?.size);
    if (!hasBinaryCore && ox >= -20 && ox <= w + 20 && oy >= -20 && oy <= h + 20) {
      ctx.strokeStyle = pal.graticuleMajor;
      ctx.lineWidth = 0.85;
      ctx.beginPath();
      ctx.moveTo(ox - 5, oy);
      ctx.lineTo(ox + 5, oy);
      ctx.moveTo(ox, oy - 5);
      ctx.lineTo(ox, oy + 5);
      ctx.stroke();
    }

    // 4. Tiny faint RA hour & Dec degree labels tucked quietly along safe viewport edges
    const ins = this.viewportInsets || { top: 0, right: 0, bottom: 0, left: 0 };
    const mLeft = Math.max(16, Math.min(w * 0.28, ins.left > 0 ? 16 : 16));
    const mRight = w - Math.max(18, Math.min(w * 0.24, ins.right > 0 ? ins.right + 10 : 18));
    const mTop = Math.max(76, Math.min(h * 0.25, ins.top + 10));
    const mBottom = h - Math.max(78, Math.min(h * 0.25, ins.bottom + 10));

    if (rimAlpha < 0.1 && screenStep >= 44 && mRight > mLeft + 80 && mBottom > mTop + 80) {
      const labelFont = isLight ? `500 9.5px ${FONT_SERIF}` : `500 9.5px ${FONT_MONO}`;
      ctx.font = labelFont;
      ctx.fillStyle = pal.graticuleLabel;
      ctx.textBaseline = "middle";

      const placed = [];
      const canPlace = (px, py) => {
        for (const pt of placed) {
          if (Math.hypot(px - pt.x, py - pt.y) < 46) return false;
        }
        placed.push({ x: px, y: py });
        return true;
      };

      // RA hour labels (0h, 2h, ..., 22h) where each meridian exits the safe frame
      for (let hIdx = 0; hIdx < 24; hIdx += 2) {
        const ang = (hIdx * Math.PI) / 12 - Math.PI / 2;
        const ca = Math.cos(ang);
        const sa = Math.sin(ang);
        let bestT = Infinity;
        let edge = null;

        if (ca > 1e-4) {
          const t = (mRight - ox) / ca;
          const py = oy + sa * t;
          if (t > innerGap && py >= mTop && py <= mBottom && t < bestT) {
            bestT = t;
            edge = "right";
          }
        } else if (ca < -1e-4) {
          const t = (mLeft - ox) / ca;
          const py = oy + sa * t;
          if (t > innerGap && py >= mTop && py <= mBottom && t < bestT) {
            bestT = t;
            edge = "left";
          }
        }
        if (sa > 1e-4) {
          const t = (mBottom - oy) / sa;
          const px = ox + ca * t;
          if (t > innerGap && px >= mLeft && px <= mRight && t < bestT) {
            bestT = t;
            edge = "bottom";
          }
        } else if (sa < -1e-4) {
          const t = (mTop - oy) / sa;
          const px = ox + ca * t;
          if (t > innerGap && px >= mLeft && px <= mRight && t < bestT) {
            bestT = t;
            edge = "top";
          }
        }

        if (!edge || !Number.isFinite(bestT)) continue;
        let lx = ox + ca * bestT;
        let ly = oy + sa * bestT;
        // Avoid left HUD legend card on desktop viewports
        if (w > 920 && lx < 224 && ly < 470) continue;
        // Avoid bottom-right zoom controls
        if (lx > w - 215 && ly > h - 88) continue;

        if (edge === "right") {
          ctx.textAlign = "right";
          lx -= 4;
        } else if (edge === "left") {
          ctx.textAlign = "left";
          lx += 4;
        } else if (edge === "top") {
          ctx.textAlign = "center";
          ly += 6;
        } else {
          ctx.textAlign = "center";
          ly -= 6;
        }

        if (canPlace(lx, ly)) {
          ctx.fillText(`${hIdx}h`, lx, ly);
        }
      }

      // Declination degree labels (+75°, +60°, +45°, +30°, +15°, 0°, -15°...)
      const decCandidateAngles = [-0.56, -0.95, 0.46, -2.32];
      const starScreenCoords = [];
      const camScale = this.cam.scale;
      const camX = this.cam.x;
      const camY = this.cam.y;
      const starPadMinX = mLeft - 42;
      const starPadMaxX = mRight + 42;
      const starPadMinY = mTop - 42;
      const starPadMaxY = mBottom + 42;
      for (const star of layers?.stars ?? this.nodes) {
        const nd = layers ? star.node : star;
        if (!layers && !this.isNodeVisible(nd)) continue;
        const sx = nd.x * camScale + camX;
        const sy = nd.y * camScale + camY;
        if (sx >= starPadMinX && sx <= starPadMaxX && sy >= starPadMinY && sy <= starPadMaxY) {
          starScreenCoords.push(sx, sy);
        }
      }
      const clearDistSq = 38 * 38;
      const isClearOfStars = (px, py) => {
        for (let si = 0; si < starScreenCoords.length; si += 2) {
          const ddx = px - starScreenCoords[si];
          const ddy = py - starScreenCoords[si + 1];
          if (ddx * ddx + ddy * ddy < clearDistSq) return false;
        }
        return true;
      };

      for (let i = firstRing; i <= lastRing; i += 1) {
        const deg = 90 - i * 15;
        if (deg < -75) break;
        const r = i * screenStep;
        if (r < 62) continue;
        const txt = deg > 0 ? `+${deg}°` : `${deg}°`;

        let lx = null;
        let ly = null;
        let align = "left";

        for (const candAng of decCandidateAngles) {
          const tx = ox + r * Math.cos(candAng);
          const ty = oy + r * Math.sin(candAng);
          const inSafe =
            tx >= mLeft + 12 &&
            tx <= mRight - 28 &&
            ty >= mTop + 8 &&
            ty <= mBottom - 8 &&
            !(w > 920 && tx < 224 && ty < 470) &&
            !(tx > w - 215 && ty > h - 88);
          if (inSafe && isClearOfStars(tx, ty)) {
            lx = tx;
            ly = ty;
            align = Math.cos(candAng) >= 0 ? "left" : "right";
            break;
          }
        }

        if (lx === null) {
          // Fallback: intersection with right margin x = mRight - 6
          const rx = mRight - 6;
          const dx = rx - ox;
          if (Math.abs(dx) < r) {
            const dy = Math.sqrt(r * r - dx * dx);
            const candY = oy - dy >= mTop + 12 && oy - dy <= mBottom - 12 ? oy - dy : oy + dy;
            if (
              candY >= mTop + 12 &&
              candY <= mBottom - 12 &&
              !(candY > h - 88 && rx > w - 215) &&
              isClearOfStars(rx, candY)
            ) {
              lx = rx;
              ly = candY;
              align = "right";
            }
          }
        }

        if (lx !== null && canPlace(lx, ly)) {
          ctx.textAlign = align;
          ctx.fillText(txt, lx + (align === "left" ? 4 : -4), ly);
        }
      }
    }

    ctx.restore();
  }

  /* ---------- Semantic Galaxy: Nebulae, Binary Black Hole Core & Tidal Rays ---------- */

  _drawSemanticNebulae(ctx, pal, isDark, zoomRatio, focusId, hasSearch, scaleSqrt) {
    const nebulae = !this.atlas?.enabled ? this.galaxyState?.nebulae : null;
    const nebulaHeaders = [];
    let sessionCaption = null;

    if (nebulae?.length) {
      const theme = isDark ? "dark" : "light";
      const quietFactor = focusId || hasSearch ? 0.52 : 1.0;
      const viewPad = 240;
      const hasCompositeSubClusters = nebulae.some(
        (neb) => neb.shownCount !== 0 && neb.subClusters?.length >= 2
      );
      const externalHandoffZoom = hasCompositeSubClusters ? 2.05 : 1.7;
      const wantInlineHeaders = !this.externalLabels || zoomRatio > externalHandoffZoom;

      for (const neb of nebulae) {
        if (neb.shownCount === 0) continue;
        const hue =
          neb.isSelfNebula && this.domainView === "world"
            ? Number.isFinite(neb.worldHue)
              ? neb.worldHue
              : 162
            : Number.isFinite(neb.hue)
              ? neb.hue
              : 210;
        const entry = this._getNebulaSprite(theme, neb);
        const tl = this.worldToScreen(neb.x + entry.offsetX, neb.y + entry.offsetY);
        const br = this.worldToScreen(
          neb.x + entry.offsetX + entry.worldW,
          neb.y + entry.offsetY + entry.worldH
        );
        if (
          br.x < -viewPad ||
          tl.x > this.width + viewPad ||
          br.y < -viewPad ||
          tl.y > this.height + viewPad
        ) {
          continue;
        }

        const isHov =
          this.hoveredNebula === neb ||
          Boolean(this.hoveredNebula?.parentKey && this.hoveredNebula.parentKey === neb.key);

        // Single pre-baked multi-lobe volumetric mist / archival watercolor drawImage (zero per-frame gradients or ring outlines)
        const isContextualHostBackdrop =
          !neb.isSelfNebula && (this.domainView === "self" || this.domainView === "world");
        const contextualAlphaMul = isContextualHostBackdrop && !isHov ? 0.78 : 1.0;
        ctx.save();
        ctx.globalAlpha = clamp(
          quietFactor *
            contextualAlphaMul *
            (isHov ? 1 : this.hoveredNebula ? .17 : 1 / NEBULA_HOVER_BOOST) *
            (isDark && !this.reducedMotion && !this.physicsPaused && !isHov
              ? .96 + .095 * Math.sin(this.clock * .39 + neb.index * 2.4) : 1),
          0,
          1
        );
        ctx.drawImage(
          entry.canvas,
          neb.x + entry.offsetX,
          neb.y + entry.offsetY,
          entry.worldW,
          entry.worldH
        );
        ctx.restore();

        // Light mode hover only: subtle open curved spine hairline + end-ticks (never a closed ellipse ring)
        if (!isDark && isHov && entry.spineRel) {
          const { p0, p1, p2 } = entry.spineRel;
          const seg = subdivideQuad(
            neb.x + p0[0],
            neb.y + p0[1],
            neb.x + p1[0],
            neb.y + p1[1],
            neb.x + p2[0],
            neb.y + p2[1],
            0.14,
            0.86
          );
          ctx.save();
          ctx.globalAlpha = quietFactor;
          ctx.strokeStyle = `hsla(${hue}, 46%, 32%, 0.36)`;
          ctx.lineWidth = 0.9 / scaleSqrt;
          ctx.setLineDash([4.2 / scaleSqrt, 4.2 / scaleSqrt]);
          ctx.beginPath();
          ctx.moveTo(seg.x0, seg.y0);
          ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
          ctx.stroke();

          ctx.setLineDash([]);
          ctx.strokeStyle = `hsla(${hue}, 50%, 28%, 0.50)`;
          ctx.lineWidth = 1.05 / scaleSqrt;
          const tickHalf = 5.5 / scaleSqrt;
          const ang0 = quadTangentAngle(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 0) + Math.PI / 2;
          const ang1 = quadTangentAngle(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 1) + Math.PI / 2;
          ctx.beginPath();
          ctx.moveTo(seg.x0 - Math.cos(ang0) * tickHalf, seg.y0 - Math.sin(ang0) * tickHalf);
          ctx.lineTo(seg.x0 + Math.cos(ang0) * tickHalf, seg.y0 + Math.sin(ang0) * tickHalf);
          ctx.moveTo(seg.x1 - Math.cos(ang1) * tickHalf, seg.y1 - Math.sin(ang1) * tickHalf);
          ctx.lineTo(seg.x1 + Math.cos(ang1) * tickHalf, seg.y1 + Math.sin(ang1) * tickHalf);
          ctx.stroke();
          ctx.restore();
        }

        if (wantInlineHeaders && neb.name) {
          nebulaHeaders.push({
            nebula: neb,
            wx: neb.x,
            wy: neb.y,
            effRx: entry.effRx,
            effRy: entry.effRy,
            topWy: neb.y + entry.envMinY - 12,
            bottomWy: neb.y + entry.envMaxY + 12,
            hue,
            isHov,
          });
        }
      }
    }

    // Subtle Inner Corona Orbit Ring behind corona stars & edges
    const core = !this.atlas?.enabled ? this.galaxyState?.core : null;
    if (core?.coreIds?.size) {
      const hasVisibleCore =
        (core.boiserNode && this.isNodeVisible(core.boiserNode)) ||
        (core.hakimiNode && this.isNodeVisible(core.hakimiNode));
      if (hasVisibleCore) {
        const coreScale = getBinaryCoreScale(core);
        const coronaInner = core.coronaInner || 240;
        const coronaOuter = core.coronaOuter || 355;
        const coronaR = (coronaInner + coronaOuter) * 0.5;
        const coronaAlpha = focusId && !core.coreIds.has(focusId) ? 0.32 : 1.0;
        ctx.save();
        ctx.globalAlpha = coronaAlpha;
        if (isDark) {
          const mist = ctx.createRadialGradient(0, 0, coronaInner * 0.9, 0, 0, coronaOuter * 1.06);
          mist.addColorStop(0, "rgba(147, 197, 253, 0)");
          mist.addColorStop(0.45, "rgba(167, 139, 250, 0.028)");
          mist.addColorStop(0.72, "rgba(251, 191, 36, 0.018)");
          mist.addColorStop(1, "rgba(147, 197, 253, 0)");
          ctx.fillStyle = mist;
          ctx.beginPath();
          ctx.arc(0, 0, coronaOuter * 1.06, 0, Math.PI * 2);
          ctx.fill();

          ctx.strokeStyle = "rgba(196, 181, 253, 0.14)";
          ctx.lineWidth = (0.85 * Math.sqrt(coreScale)) / scaleSqrt;
          ctx.setLineDash([(5 * coreScale) / scaleSqrt, (7 * coreScale) / scaleSqrt]);
          ctx.beginPath();
          ctx.arc(0, 0, coronaR, 0, Math.PI * 2);
          ctx.stroke();
        } else {
          ctx.strokeStyle = "rgba(82, 66, 44, 0.19)";
          ctx.lineWidth = (0.78 * Math.sqrt(coreScale)) / scaleSqrt;
          ctx.setLineDash([(3.5 * coreScale) / scaleSqrt, (5.5 * coreScale) / scaleSqrt]);
          ctx.beginPath();
          ctx.arc(0, 0, coronaR, 0, Math.PI * 2);
          ctx.stroke();
        }
        ctx.restore();
      }
    }

    // Subtle "社交会话星团" faint arc around visible Zone 1 session cluster
    const orbitCaptions = [];
    const drawClusterArc = (clusterNodes, darkStroke, lightStroke, darkFill, lightFill, text, minR = 68, maxR = 240) => {
      if (!clusterNodes.length) return;
      let sumX = 0;
      let sumY = 0;
      for (const s of clusterNodes) {
        sumX += s.x;
        sumY += s.y;
      }
      const cx = sumX / clusterNodes.length;
      const cy = sumY / clusterNodes.length;
      let spread = 42;
      for (const s of clusterNodes) {
        spread = Math.max(spread, Math.hypot(s.x - cx, s.y - cy) + 34);
      }
      const arcR = clamp(spread, minR, maxR);
      const satAlpha = (1 - smoothstep(1.85, 2.75, zoomRatio)) * (focusId || hasSearch ? 0.30 : 0.86);
      if (satAlpha > 0.04) {
        ctx.save();
        ctx.globalAlpha = satAlpha;
        ctx.strokeStyle = isDark ? darkStroke : lightStroke;
        ctx.lineWidth = 0.9 / scaleSqrt;
        ctx.setLineDash([4 / scaleSqrt, 5 / scaleSqrt]);
        ctx.beginPath();
        ctx.arc(cx, cy, arcR, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
        orbitCaptions.push({
          wx: cx,
          wy: cy - arcR - 10,
          alpha: satAlpha,
          text,
          darkFill,
          lightFill,
        });
      }
    };

    if (!this.atlas?.enabled && this.galaxyState) {
      if (this._frameHasVisibleSession !== false) {
        const visibleSessions = Array.isArray(this._frameVisibleSessions)
          ? this._frameVisibleSessions
          : this.nodes.filter(
              (n) => (n.kind === "session" || n.galaxyRole === "satellite_session") && this.isNodeVisible(n)
            );
        drawClusterArc(
          visibleSessions,
          "rgba(179, 170, 242, 0.24)",
          "rgba(88, 72, 138, 0.28)",
          "rgba(199, 188, 255, 0.82)",
          "rgba(88, 72, 138, 0.84)",
          "社交会话星团"
        );
      }
      if (orbitCaptions.length > 0) {
        sessionCaption = { ...orbitCaptions[0], list: orbitCaptions };
      }
    }

    return { nebulaHeaders, sessionCaption };
  }

  _advanceCoreOrbit() {
    const core = this.galaxyState.core;
    const radius = core.binaryRadius || 0;
    // Leave room between the two silhouettes at fit-to-view. Fade back to
    // the unmodified layout radius as soon as each disk has enough pixels.
    const boost = 1 + 0.4 * (1 - smoothstep(14, 42, radius * this.cam.scale));
    stepBinaryCoreOrbit(this.galaxyState, this._coreClock, false, false, radius * boost);
    return radius * boost;
  }

  _coreStarplateStyle(isDark) {
    const compact = this.width < 600;
    const font = isDark
      ? `550 ${compact ? 10 : 11}px ${FONT_SANS}`
      : `600 ${compact ? 10.5 : 11.5}px ${FONT_SERIF}`;
    const spacing = "0.07em";
    const ph = compact ? 18 : 20;
    return { compact, font, spacing, ph };
  }

  _hasAnimatedCoreReticle() {
    if (this.reducedMotion || this.atlas?.enabled) return false;
    const core = this.galaxyState?.core;
    if (!core) return false;
    for (const n of [core.boiserNode, core.hakimiNode]) {
      if (!n || !this.isNodeVisible(n)) continue;
      if (this.selectedId === n.id || this.searchHits?.has(n.id)) return true;
    }
    return false;
  }

  _paintCoreLayer(placedLabelRects = null, starBounds = null) {
    const layer = this._coreLayer;
    this._coreDisks = null;
    (this._coreLabels ??= []).length = 0;
    if (!this._coreView || this.atlas?.enabled || !this.galaxyState?.core?.coreIds?.size) {
      layer.hide();
      return;
    }
    const { pal, isDark, scaleSqrt, focusId, hasSearch } = this._coreView;
    const core = this.galaxyState.core;
    const orbit = this._advanceCoreOrbit();
    const { x, y, scale } = this.cam;
    const coreScale = getBinaryCoreScale(core);
    const { compact, font, spacing } = this._coreStarplateStyle(isDark);
    const measureCtx = this.ctx || layer.ctx;
    let reach = orbit;
    let visible = 0;
    let unpinnedVisible = 0;
    let pinned = false;
    let magnification = 1;
    let maxTw = 0;
    for (const [n, label] of [[core.boiserNode, CORE_NAMES.boiser], [core.hakimiNode, CORE_NAMES.hakimi]]) {
      if (!n || !this.isNodeVisible(n)) continue;
      visible++;
      magnification = Math.max(magnification, n.renderScale || 1);
      if (n.pinnedPos || n.fx != null) {
        pinned = true;
        reach = Math.max(reach, Math.hypot(n.x, n.y));
      } else {
        unpinnedVisible++;
      }
      if (n.id !== this.hoveredId && n.id !== this.selectedId) continue;
      const tw = measureCtx ? this._measureTextWidth(measureCtx, font, label, spacing) : 60;
      if (tw > maxTw) maxTw = tw;
    }
    // Bound the glow, any active nameplates and the central
    // collar for all angles. A pinned or filtered pair need not be symmetric.
    const r = reach * scale;
    const centered = visible === 2 && !pinned;
    const unit = coreScale * scale;
    const horizon = Math.min(centered ? r * 0.68 : Infinity, Math.max(14, 23 * unit)) * magnification;
    const collar = (centered ? 0 : r) + Math.max(162 * unit, 2.25 * r);
    const glow = r + Math.max(1.35 * r, 90 * unit, DISK_EXTENT * horizon);
    const nameplateReach = maxTw ? r + 2.4 * horizon + (compact ? 4 : 7) + maxTw + 16 : 0;
    const extent = Math.max(collar, glow, nameplateReach) + 3;
    if (!visible || x + extent < 0 || y + extent < 0 || x - extent > this.width || y - extent > this.height) {
      layer.hide();
      return;
    }
    const ctx = layer.begin(this.cam, this.width, this.height, this.dpr, extent);
    ctx.save();
    ctx.translate(x, y);
    ctx.scale(scale, scale);
    const plates = this._drawBinaryBlackHoleCore(
      ctx, pal, isDark, this._coreClock || 0, this.reducedMotion, scaleSqrt, focusId, hasSearch, this.clock || 0
    );
    ctx.restore();
    if (!plates.length) {
      layer.hide();
      return;
    }
    // Reserve the sweep of the moving names once in the static label layout.
    // This avoids rerunning label placement as the pair changes orientation.
    const moving = unpinnedVisible > 0 && !this.reducedMotion && !this.physicsPaused;
    this._drawCoreStarplates(ctx, pal, isDark, plates, moving ? null : placedLabelRects, starBounds);
    if (moving && placedLabelRects) {
      const radius = r + 2.4 * horizon;
      const halfWidth = radius + Math.max(0, ...this._coreLabels.map(l => l.bw)) + 14;
      const halfHeight = radius + 38;
      placedLabelRects.push({ x: x - halfWidth, y: y - halfHeight, w: halfWidth * 2, h: halfHeight * 2 });
    }
  }

  _drawBinaryBlackHoleCore(ctx, pal, isDark, t, reduced, scaleSqrt, focusId, hasSearch, reticleClock = t) {
    const core = !this.atlas?.enabled ? this.galaxyState?.core : null;
    if (!core?.coreIds?.size) return [];

    const boiser = core.boiserNode && this.isNodeVisible(core.boiserNode) ? core.boiserNode : null;
    const hakimi = core.hakimiNode && this.isNodeVisible(core.hakimiNode) ? core.hakimiNode : null;
    if (!boiser && !hakimi) return [];

    const hasBoth = Boolean(boiser && hakimi);
    const coreBloom = Math.max(boiser ? (boiser.bloomAlpha ?? 1) : 0, hakimi ? (hakimi.bloomAlpha ?? 1) : 0);
    if (coreBloom <= 0.01) return [];

    const boiserActive = Boolean(
      boiser && (this.hoveredId === boiser.id || this.selectedId === boiser.id || this.searchHits?.has(boiser.id))
    );
    const hakimiActive = Boolean(
      hakimi && (this.hoveredId === hakimi.id || this.selectedId === hakimi.id || this.searchHits?.has(hakimi.id))
    );
    const anyCoreActive = boiserActive || hakimiActive;
    const useCoreAffinity = !this.atlas?.enabled && !this.onlyIssues;
    const isFocusCoreNeighbor = (coreNode) =>
      Boolean(
        focusId &&
          coreNode &&
          (this.adjacency.get(focusId)?.has(coreNode.id) ||
            (useCoreAffinity && this.coreAffinityAdjacency?.get(focusId)?.has(coreNode.id)))
      );
    const anyCoreNeighbor = isFocusCoreNeighbor(boiser) || isFocusCoreNeighbor(hakimi);
    const masterAlpha =
      (focusId && !anyCoreActive && !anyCoreNeighbor ? 0.34 : hasSearch && !anyCoreActive ? 0.48 : 1.0) * coreBloom;

    const coreScale = getBinaryCoreScale(core);
    const exclR =
      Number.isFinite(core.exclusionRadius) && core.exclusionRadius > 0
        ? core.exclusionRadius
        : 220 * coreScale;

    const mx = hasBoth ? (boiser.x + hakimi.x) * 0.5 : (boiser || hakimi).x;
    const my = hasBoth ? (boiser.y + hakimi.y) * 0.5 : (boiser || hakimi).y;
    const axisAngle = hasBoth
      ? Math.atan2(hakimi.y - boiser.y, hakimi.x - boiser.x)
      : core.currentAngle ?? core.baseAngle ?? -0.42;
    const halfSep = hasBoth
      ? Math.max(24 * coreScale, Math.hypot(hakimi.x - boiser.x, hakimi.y - boiser.y) * 0.5)
      : 0;
    const safeMaxRH = hasBoth ? halfSep * 0.68 : Infinity;
    const baseHorizonR = Math.min(safeMaxRH, Math.max(23 * coreScale, 14 / this.cam.scale));

    // Viewport-cull the entire Binary Black Hole centerpiece when completely off-screen
    const vigR = Math.min(exclR * 1.12, Math.max(160 * coreScale, halfSep * 2.25));
    const lobeGlowR = Math.max(halfSep * 1.35, 90 * coreScale);
    const maxCoreVisualR = Math.max(
      vigR, 158 * coreScale,
      halfSep + lobeGlowR,
      halfSep + baseHorizonR * DISK_EXTENT * 1.3
    );
    const scCore = this.worldToScreen(mx, my);
    const screenCoreR = maxCoreVisualR * this.cam.scale;
    const coreCullMargin = 96;
    if (
      scCore.x + screenCoreR < -coreCullMargin ||
      scCore.x - screenCoreR > this.width + coreCullMargin ||
      scCore.y + screenCoreR < -coreCullMargin ||
      scCore.y - screenCoreR > this.height + coreCullMargin
    ) {
      return [];
    }

    // 0. Event Horizon Gravitational Vignette Collar (Dark mode) for high-contrast central depth
    if (isDark) {
      const innerStop = 0.69;
      ctx.save();
      ctx.translate(mx, my);
      ctx.globalAlpha = masterAlpha;
      const vigSprite = this._getCoreGlowSprite("dark:vignette", 256, (octx, sz) => {
        const half = sz * 0.5;
        const g = octx.createRadialGradient(half, half, 0, half, half, half);
        g.addColorStop(0, "rgba(2, 5, 13, 0.56)");
        g.addColorStop(innerStop, "rgba(2, 5, 13, 0.56)");
        g.addColorStop(0.88, "rgba(2, 5, 13, 0.22)");
        g.addColorStop(1, "rgba(2, 5, 13, 0)");
        octx.fillStyle = g;
        octx.fillRect(0, 0, sz, sz);
      });
      if (vigSprite) {
        ctx.drawImage(vigSprite, -vigR, -vigR, vigR * 2, vigR * 2);
      } else {
        const vigGrad = ctx.createRadialGradient(0, 0, 0, 0, 0, vigR);
        vigGrad.addColorStop(0, "rgba(2, 5, 13, 0.56)");
        vigGrad.addColorStop(innerStop, "rgba(2, 5, 13, 0.56)");
        vigGrad.addColorStop(0.88, "rgba(2, 5, 13, 0.22)");
        vigGrad.addColorStop(1, "rgba(2, 5, 13, 0)");
        ctx.fillStyle = vigGrad;
        ctx.beginPath();
        ctx.arc(0, 0, vigR, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();
    }

    // 1. Einstein Gravitational Lensing Ring (scale-adaptive) & Engraved Astrolabe Ring (Light)
    const einsteinR = 148 * coreScale;
    ctx.save();
    ctx.translate(mx, my);
    ctx.globalAlpha = masterAlpha;

    if (isDark) {
      // Faint orbital path connecting the binary pair
      if (hasBoth && halfSep > 26 * coreScale) {
        ctx.save();
        ctx.strokeStyle = "rgba(226, 232, 240, 0.11)";
        ctx.lineWidth = (0.85 * coreScale) / scaleSqrt;
        ctx.setLineDash([(2.5 * coreScale) / scaleSqrt, (5 * coreScale) / scaleSqrt]);
        ctx.beginPath();
        ctx.arc(0, 0, halfSep, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }

      // Full delicate Einstein lensing ring
      ctx.strokeStyle = "rgba(186, 214, 255, 0.12)";
      ctx.lineWidth = (1.05 * coreScale) / scaleSqrt;
      ctx.beginPath();
      ctx.arc(0, 0, einsteinR, 0, Math.PI * 2);
      ctx.stroke();

      // Distorted relativistic Einstein lensing caustics along the binary axis
      const breathe = reduced ? 1.0 : 0.88 + 0.08 * Math.sin(t * 1.1) + 0.04 * Math.sin(t * 0.43);
      const arcs = [
        { ang: axisAngle + Math.PI, span: 0.62, glow: "rgba(251, 191, 36, 0.16)", core: "rgba(254, 243, 199, 0.44)" },
        { ang: axisAngle, span: 0.62, glow: "rgba(192, 132, 252, 0.16)", core: "rgba(245, 208, 254, 0.44)" },
        { ang: axisAngle + Math.PI * 0.5, span: 0.34, glow: "rgba(56, 189, 248, 0.10)", core: "rgba(186, 230, 253, 0.26)" },
        { ang: axisAngle - Math.PI * 0.5, span: 0.34, glow: "rgba(244, 114, 182, 0.10)", core: "rgba(251, 207, 232, 0.26)" },
      ];
      ctx.lineCap = "round";
      for (const a of arcs) {
        ctx.strokeStyle = a.glow;
        ctx.lineWidth = (4.6 * coreScale) / scaleSqrt;
        ctx.globalAlpha = masterAlpha * breathe;
        ctx.beginPath();
        ctx.arc(0, 0, einsteinR, a.ang - a.span * 0.5, a.ang + a.span * 0.5);
        ctx.stroke();

        ctx.strokeStyle = a.core;
        ctx.lineWidth = (1.15 * coreScale) / scaleSqrt;
        ctx.beginPath();
        ctx.arc(0, 0, einsteinR, a.ang - a.span * 0.36, a.ang + a.span * 0.36);
        ctx.stroke();
      }
    } else {
      // Light Printed Star Atlas: Museum-grade Engraved Astrolabe Ring + degree ticks
      const astroR = 150 * coreScale;
      ctx.strokeStyle = "rgba(44, 56, 76, 0.26)";
      ctx.lineWidth = (0.8 * coreScale) / scaleSqrt;
      ctx.beginPath();
      ctx.arc(0, 0, astroR, 0, Math.PI * 2);
      ctx.stroke();

      ctx.strokeStyle = "rgba(44, 56, 76, 0.15)";
      ctx.lineWidth = (0.65 * coreScale) / scaleSqrt;
      ctx.beginPath();
      ctx.arc(0, 0, astroR + 4.5 * coreScale, 0, Math.PI * 2);
      ctx.stroke();

      ctx.strokeStyle = "rgba(52, 62, 82, 0.34)";
      ctx.lineWidth = (0.72 * coreScale) / scaleSqrt;
      ctx.beginPath();
      for (let i = 0; i < 72; i += 1) {
        const ang = (i * Math.PI * 2) / 72;
        const ca = Math.cos(ang);
        const sa = Math.sin(ang);
        const len = (i % 6 === 0 ? 7.5 : i % 3 === 0 ? 4.5 : 2.2) * coreScale;
        ctx.moveTo(ca * astroR, sa * astroR);
        ctx.lineTo(ca * (astroR + len), sa * (astroR + len));
      }
      ctx.stroke();

      if (hasBoth && halfSep > 26 * coreScale) {
        ctx.strokeStyle = "rgba(92, 76, 52, 0.24)";
        ctx.lineWidth = (0.7 * coreScale) / scaleSqrt;
        ctx.setLineDash([(2.5 * coreScale) / scaleSqrt, (3.5 * coreScale) / scaleSqrt]);
        ctx.beginPath();
        ctx.arc(0, 0, halfSep, 0, Math.PI * 2);
        ctx.stroke();
        ctx.setLineDash([]);
      }
    }
    ctx.restore();

    // 2. Shared Figure-Eight Roche-Lobe Accretion Nebula & L1 Tidal Plasma Bridge (rotated to binary axis)
    if (hasBoth) {
      const traceFigureEight = (c, a, b) => {
        c.beginPath();
        c.moveTo(0, 0);
        for (const side of [1, -1]) {
          const x = a * side;
          c.bezierCurveTo(x * 0.49, b * side * 0.49, x, b * side * 0.86, x, 0);
          c.bezierCurveTo(x, -b * side * 0.86, x * 0.49, -b * side * 0.49, 0, 0);
        }
        c.closePath();
      };

      const aBase = halfSep * 1.58;
      const bBase = halfSep * 1.40;

      ctx.save();
      ctx.translate(mx, my);
      ctx.rotate(axisAngle);
      ctx.globalAlpha = masterAlpha;

      if (isDark) {
        // Soft dual-color volumetric Roche-lobe plasma halos (pre-baked radial glow sprites)
        ctx.save();
        ctx.globalCompositeOperation = "lighter";

        const boiserLobeSprite = this._getCoreGlowSprite("dark:lobe_boiser", 256, (octx, sz) => {
          const half = sz * 0.5;
          const g = octx.createRadialGradient(half, half, half * 0.10, half, half, half);
          g.addColorStop(0, "rgba(251, 191, 36, 0.24)");
          g.addColorStop(0.36, "rgba(56, 189, 248, 0.13)");
          g.addColorStop(0.72, "rgba(56, 189, 248, 0.032)");
          g.addColorStop(1, "rgba(56, 189, 248, 0)");
          octx.fillStyle = g;
          octx.fillRect(0, 0, sz, sz);
        });
        if (boiserLobeSprite) {
          ctx.drawImage(boiserLobeSprite, -halfSep - lobeGlowR, -lobeGlowR, lobeGlowR * 2, lobeGlowR * 2);
        } else {
          const gBoiser = ctx.createRadialGradient(-halfSep, 0, 12 * coreScale, -halfSep, 0, lobeGlowR);
          gBoiser.addColorStop(0, "rgba(251, 191, 36, 0.24)");
          gBoiser.addColorStop(0.36, "rgba(56, 189, 248, 0.13)");
          gBoiser.addColorStop(0.72, "rgba(56, 189, 248, 0.032)");
          gBoiser.addColorStop(1, "rgba(56, 189, 248, 0)");
          ctx.fillStyle = gBoiser;
          ctx.beginPath();
          ctx.arc(-halfSep, 0, lobeGlowR, 0, Math.PI * 2);
          ctx.fill();
        }

        const hakimiLobeSprite = this._getCoreGlowSprite("dark:lobe_hakimi", 256, (octx, sz) => {
          const half = sz * 0.5;
          const g = octx.createRadialGradient(half, half, half * 0.10, half, half, half);
          g.addColorStop(0, "rgba(192, 132, 252, 0.24)");
          g.addColorStop(0.35, "rgba(244, 114, 182, 0.13)");
          g.addColorStop(0.68, "rgba(253, 230, 138, 0.040)");
          g.addColorStop(1, "rgba(192, 132, 252, 0)");
          octx.fillStyle = g;
          octx.fillRect(0, 0, sz, sz);
        });
        if (hakimiLobeSprite) {
          ctx.drawImage(hakimiLobeSprite, halfSep - lobeGlowR, -lobeGlowR, lobeGlowR * 2, lobeGlowR * 2);
        } else {
          const gHakimi = ctx.createRadialGradient(halfSep, 0, 12 * coreScale, halfSep, 0, lobeGlowR);
          gHakimi.addColorStop(0, "rgba(192, 132, 252, 0.24)");
          gHakimi.addColorStop(0.35, "rgba(244, 114, 182, 0.13)");
          gHakimi.addColorStop(0.68, "rgba(253, 230, 138, 0.040)");
          gHakimi.addColorStop(1, "rgba(192, 132, 252, 0)");
          ctx.fillStyle = gHakimi;
          ctx.beginPath();
          ctx.arc(halfSep, 0, lobeGlowR, 0, Math.PI * 2);
          ctx.fill();
        }

        // Shared ∞ figure-eight Roche-lobe plasma ribbons
        const figGrad = ctx.createLinearGradient(-aBase, 0, aBase, 0);
        figGrad.addColorStop(0, "rgba(56, 189, 248, 0.78)");
        figGrad.addColorStop(0.24, "rgba(251, 191, 36, 0.86)");
        figGrad.addColorStop(0.50, "rgba(254, 240, 188, 0.94)");
        figGrad.addColorStop(0.76, "rgba(244, 114, 182, 0.86)");
        figGrad.addColorStop(1, "rgba(192, 132, 252, 0.80)");

        // Outer soft plasma sheath
        ctx.save();
        ctx.globalAlpha = masterAlpha * 0.08;
        ctx.strokeStyle = figGrad;
        ctx.lineWidth = (8.5 * coreScale) / scaleSqrt;
        traceFigureEight(ctx, aBase * 1.04, bBase * 1.04);
        ctx.stroke();
        ctx.restore();

        // Mid glowing Roche ribbon
        ctx.save();
        ctx.globalAlpha = masterAlpha * 0.19;
        ctx.strokeStyle = figGrad;
        ctx.lineWidth = (2.6 * coreScale) / scaleSqrt;
        traceFigureEight(ctx, aBase, bBase);
        ctx.stroke();
        ctx.restore();

        // Fine, faint inner filament. Keep the moving highlights in the bridge.
        ctx.save();
        ctx.globalAlpha = masterAlpha * 0.22;
        ctx.strokeStyle = figGrad;
        ctx.lineWidth = (0.82 * coreScale) / scaleSqrt;
        traceFigureEight(ctx, aBase * 0.93, bBase * 0.92);
        ctx.stroke();
        ctx.restore();

        // L1 Tidal Plasma Bridge: twin intertwined streams exchanging light through (0, 0)
        const bridgeSpan = Math.max(8 * coreScale, halfSep - Math.max(21 * coreScale, baseHorizonR * 0.92));
        const bridgeGrad1 = ctx.createLinearGradient(-bridgeSpan, 0, bridgeSpan, 0);
        bridgeGrad1.addColorStop(0, "rgba(251, 191, 36, 0.86)");
        bridgeGrad1.addColorStop(0.5, "rgba(254, 243, 199, 0.96)");
        bridgeGrad1.addColorStop(1, "rgba(244, 114, 182, 0.86)");

        const bridgeGrad2 = ctx.createLinearGradient(-bridgeSpan, 0, bridgeSpan, 0);
        bridgeGrad2.addColorStop(0, "rgba(56, 189, 248, 0.78)");
        bridgeGrad2.addColorStop(0.5, "rgba(245, 208, 254, 0.92)");
        bridgeGrad2.addColorStop(1, "rgba(192, 132, 252, 0.86)");

        ctx.lineCap = "round";
        for (const [grad, amp, lwMul] of [
          [bridgeGrad1, 10 * coreScale, 1.0],
          [bridgeGrad2, -10 * coreScale, 0.92],
        ]) {
          ctx.save();
          ctx.strokeStyle = grad;
          ctx.globalAlpha = masterAlpha * 0.16;
          ctx.lineWidth = (5.4 * lwMul * coreScale) / scaleSqrt;
          ctx.beginPath();
          ctx.moveTo(-bridgeSpan, -amp * 0.45);
          ctx.bezierCurveTo(-bridgeSpan * 0.35, -amp, bridgeSpan * 0.35, amp, bridgeSpan, amp * 0.45);
          ctx.stroke();

          ctx.globalAlpha = masterAlpha * 0.52;
          ctx.lineWidth = (1.12 * lwMul * coreScale) / scaleSqrt;
          ctx.stroke();
          if (!reduced) {
            ctx.setLineDash([2.5 * coreScale, 19 * coreScale]);
            ctx.lineDashOffset = (amp > 0 ? -1 : 1) * t * 8 * coreScale;
            ctx.lineWidth = 1.55 * coreScale / scaleSqrt;
            ctx.strokeStyle = "#fff6e7";
            ctx.stroke();
          }
          ctx.restore();
        }

        // L1 Saddle Point luminous pinch flare (pre-baked radial glow sprite)
        const l1Pulse = reduced ? 1.0 : 0.86 + 0.14 * Math.sin(t * 2.1);
        const l1R = 14 * coreScale * l1Pulse;
        const l1Sprite = this._getCoreGlowSprite("dark:l1_flare", 128, (octx, sz) => {
          const half = sz * 0.5;
          const g = octx.createRadialGradient(half, half, 0, half, half, half);
          g.addColorStop(0, "rgba(255, 251, 235, 0.68)");
          g.addColorStop(0.42, "rgba(245, 208, 254, 0.28)");
          g.addColorStop(1, "rgba(192, 132, 252, 0)");
          octx.fillStyle = g;
          octx.fillRect(0, 0, sz, sz);
        });
        if (l1Sprite) {
          ctx.drawImage(l1Sprite, -l1R, -l1R, l1R * 2, l1R * 2);
        } else {
          const l1Grad = ctx.createRadialGradient(0, 0, 0, 0, 0, l1R);
          l1Grad.addColorStop(0, "rgba(255, 251, 235, 0.68)");
          l1Grad.addColorStop(0.42, "rgba(245, 208, 254, 0.28)");
          l1Grad.addColorStop(1, "rgba(192, 132, 252, 0)");
          ctx.fillStyle = l1Grad;
          ctx.beginPath();
          ctx.arc(0, 0, l1R, 0, Math.PI * 2);
          ctx.fill();
        }

        ctx.restore();
      } else {
        // Light Printed Star Atlas: Copper-Gold & Royal-Plum Engraved Roche Equipotential Curves
        const printGrad = ctx.createLinearGradient(-aBase, 0, aBase, 0);
        printGrad.addColorStop(0, "#b45d14");
        printGrad.addColorStop(0.5, "#6b385f");
        printGrad.addColorStop(1, "#7e22ce");
        const washR = lobeGlowR;

        // Delicate archival wash inside lobes (pre-baked radial wash sprites)
        const washBSprite = this._getCoreGlowSprite("light:wash_boiser", 192, (octx, sz) => {
          const half = sz * 0.5;
          const g = octx.createRadialGradient(half, half, half * 0.08, half, half, half);
          g.addColorStop(0, "rgba(180, 93, 20, 0.075)");
          g.addColorStop(1, "rgba(180, 93, 20, 0)");
          octx.fillStyle = g;
          octx.fillRect(0, 0, sz, sz);
        });
        if (washBSprite) {
          ctx.drawImage(washBSprite, -halfSep - washR, -washR, washR * 2, washR * 2);
        } else {
          const wB = ctx.createRadialGradient(-halfSep, 0, 8 * coreScale, -halfSep, 0, washR);
          wB.addColorStop(0, "rgba(180, 93, 20, 0.075)");
          wB.addColorStop(1, "rgba(180, 93, 20, 0)");
          ctx.fillStyle = wB;
          ctx.beginPath();
          ctx.arc(-halfSep, 0, washR, 0, Math.PI * 2);
          ctx.fill();
        }

        const washHSprite = this._getCoreGlowSprite("light:wash_hakimi", 192, (octx, sz) => {
          const half = sz * 0.5;
          const g = octx.createRadialGradient(half, half, half * 0.08, half, half, half);
          g.addColorStop(0, "rgba(126, 34, 206, 0.075)");
          g.addColorStop(1, "rgba(126, 34, 206, 0)");
          octx.fillStyle = g;
          octx.fillRect(0, 0, sz, sz);
        });
        if (washHSprite) {
          ctx.drawImage(washHSprite, halfSep - washR, -washR, washR * 2, washR * 2);
        } else {
          const wH = ctx.createRadialGradient(halfSep, 0, 8 * coreScale, halfSep, 0, washR);
          wH.addColorStop(0, "rgba(126, 34, 206, 0.075)");
          wH.addColorStop(1, "rgba(126, 34, 206, 0)");
          ctx.fillStyle = wH;
          ctx.beginPath();
          ctx.arc(halfSep, 0, washR, 0, Math.PI * 2);
          ctx.fill();
        }

        // Outer solid engraved Roche contour
        ctx.strokeStyle = printGrad;
        ctx.globalAlpha = masterAlpha * 0.56;
        ctx.lineWidth = (1.1 * coreScale) / scaleSqrt;
        traceFigureEight(ctx, aBase * 1.06, bBase * 1.06);
        ctx.stroke();

        // Inner dashed equipotential contour
        ctx.globalAlpha = masterAlpha * 0.42;
        ctx.lineWidth = (0.82 * coreScale) / scaleSqrt;
        ctx.setLineDash([(3.8 * coreScale) / scaleSqrt, (3.6 * coreScale) / scaleSqrt]);
        traceFigureEight(ctx, aBase * 0.93, bBase * 0.93);
        ctx.stroke();
        ctx.setLineDash([]);

        // Engraved L1 tidal axis hairline + L1 tick mark
        const bridgeSpan = Math.max(8 * coreScale, halfSep - Math.max(24 * coreScale, baseHorizonR * 1.02));
        ctx.strokeStyle = printGrad;
        ctx.globalAlpha = masterAlpha * 0.46;
        ctx.lineWidth = (0.85 * coreScale) / scaleSqrt;
        ctx.beginPath();
        ctx.moveTo(-bridgeSpan, 0);
        ctx.lineTo(bridgeSpan, 0);
        ctx.moveTo(0, (-5 * coreScale) / scaleSqrt);
        ctx.lineTo(0, (5 * coreScale) / scaleSqrt);
        ctx.stroke();
      }
      ctx.restore();
    }

    // 3. Individual Supermassive Black Holes (Gargantua Dark / Engraved Eclipse Light)
    const starplates = [];
    const members = [
      boiser ? { node: boiser, isBoiser: true, label: CORE_NAMES.boiser } : null,
      hakimi ? { node: hakimi, isBoiser: false, label: CORE_NAMES.hakimi } : null,
    ].filter(Boolean);

    for (const m of members) {
      const n = m.node;
      const isHovered = this.hoveredId === n.id;
      const isSelected = this.selectedId === n.id;
      const searchHit = this.searchHits?.get(n.id);
      const scaleMul = (n.renderScale || 1) * (n._bloomScale || 1);
      const rH = baseHorizonR * scaleMul;
      const rScale = rH / 23;
      const nodeAlpha =
        (focusId && !isHovered && !isSelected && !anyCoreActive && !isFocusCoreNeighbor(n)
          ? 0.36
          : hasSearch && !anyCoreActive && !searchHit
            ? 0.45
            : 1.0) * (n.bloomAlpha ?? 1);
      // Mild precession keeps each disk legible through a full revolution.
      const diskTilt = m.isBoiser
        ? 0.16 + 0.14 * Math.sin(axisAngle + 0.5)
        : -0.2 + 0.12 * Math.sin(axisAngle - 0.6);
      const diskRx = rH * 2.18;
      const diskRy = rH * 0.56;

      ctx.save();
      ctx.translate(n.x, n.y);
      ctx.globalAlpha = nodeAlpha;

      if (isDark) {
        const size = rH * this.cam.scale * this.dpr > 20 ? 512 : 128;
        const texture = this._getCoreGlowSprite("disk:" + m.isBoiser + ":" + size, size,
          (c, dim) => paintDiskTexture(c, dim, m.isBoiser));
        ctx.save();
        ctx.rotate(diskTilt);
        ctx.scale(rH, rH);
        if (texture) {
          ctx.drawImage(texture, -DISK_EXTENT, -DISK_EXTENT, DISK_EXTENT * 2, DISK_EXTENT * 2);
        } else {
          ctx.save();
          ctx.translate(-DISK_EXTENT, -DISK_EXTENT);
          paintDiskTexture(ctx, DISK_EXTENT * 2, m.isBoiser);
          ctx.restore();
        }
        if (!reduced) drawDiskFlow(ctx, t, m.isBoiser, false, nodeAlpha);
        ctx.restore();
      } else {
        // Light Printed Star Atlas: Museum-grade Engraved Binary Eclipse Astrolabe
        const accent = m.isBoiser ? "#b45d14" : "#7e22ce";

        // Parchment knockout halo
        ctx.fillStyle = pal.paperKnockout;
        ctx.beginPath();
        ctx.arc(0, 0, rH * 1.38, 0, Math.PI * 2);
        ctx.fill();

        // Lensed rear disk seen above and below the shadow
        ctx.save();
        ctx.rotate(diskTilt);
        ctx.scale(rH, rH);
        drawEngravedLensing(ctx, accent, nodeAlpha);
        ctx.restore();

        // Deep archival ink-black eclipse disc (#101828)
        ctx.fillStyle = "#101828";
        ctx.beginPath();
        ctx.arc(0, 0, rH, 0, Math.PI * 2);
        ctx.fill();

        // Crisp parchment knockout photon ring
        ctx.strokeStyle = pal.paperKnockout;
        ctx.lineWidth = (2.4 * rScale) / scaleSqrt;
        ctx.beginPath();
        ctx.arc(0, 0, rH * 1.07, 0, Math.PI * 2);
        ctx.stroke();

        // Fine engraved copper-gold / royal-plum astrolabe rim + Doppler crescent
        ctx.strokeStyle = accent;
        ctx.lineWidth = (1.1 * rScale) / scaleSqrt;
        ctx.beginPath();
        ctx.arc(0, 0, rH * 1.15, 0, Math.PI * 2);
        ctx.stroke();

        const dopplerAngle = diskTilt + (m.isBoiser ? -0.45 : Math.PI - 0.45);
        ctx.lineCap = "round";
        ctx.lineWidth = (2.3 * rScale) / scaleSqrt;
        ctx.beginPath();
        ctx.arc(0, 0, rH * 1.15, dopplerAngle - 0.78, dopplerAngle + 0.78);
        ctx.stroke();

        // Front orbital disk arc crossing over the eclipse disc (with crisp parchment knockout)
        ctx.save();
        ctx.rotate(diskTilt);
        ctx.strokeStyle = pal.paperKnockout;
        ctx.lineWidth = (3.2 * rScale) / scaleSqrt;
        ctx.beginPath();
        ctx.ellipse(0, 0, diskRx, diskRy, 0, 0.05 * Math.PI, 0.95 * Math.PI);
        ctx.stroke();

        ctx.strokeStyle = accent;
        ctx.lineWidth = (1.25 * rScale) / scaleSqrt;
        ctx.beginPath();
        ctx.ellipse(0, 0, diskRx, diskRy, 0, 0.05 * Math.PI, 0.95 * Math.PI);
        ctx.stroke();
        ctx.restore();

        if (!reduced) {
          ctx.save();
          ctx.rotate(diskTilt);
          ctx.scale(rH, rH);
          drawDiskFlow(ctx, t, m.isBoiser, true, nodeAlpha);
          ctx.restore();
        }
      }

      // These targets move with the hole; never enqueue frozen coordinates
      // on the full-screen effects layer or append them on every idle frame.
      const ringLw = 1.35 * rScale / Math.sqrt(clamp(this.cam.scale, 0.6, 1.6));
      if (searchHit) {
        drawSearchReticle(ctx, 0, 0, rH * 1.86, pal.searchRing, ringLw, reticleClock, reduced, searchHit.rank);
      }
      if (isHovered || isSelected) {
        const color = isDark ? (m.isBoiser ? "#fbbf24" : "#dfacff") : (m.isBoiser ? "#b45d14" : "#7e22ce");
        drawTargetReticle(ctx, 0, 0, rH * 1.72, color, ringLw, reticleClock, reduced || !isSelected, isSelected);
      }

      if (n.pinnedPos) {
        const px = -rH * 1.25;
        const py = -rH * 1.25;
        const d = 3.0 * rScale;
        ctx.fillStyle = isDark ? "#fb7185" : "#be123c";
        ctx.beginPath();
        ctx.moveTo(px, py - d);
        ctx.lineTo(px + d, py);
        ctx.lineTo(px, py + d);
        ctx.lineTo(px - d, py);
        ctx.closePath();
        ctx.fill();
      }

      ctx.restore();

      // Separate a selected nameplate from a hovered one on the opposite side.
      let ux = hasBoth ? n.x - mx : 0;
      let uy = hasBoth ? n.y - my : 1;
      const uLen = Math.hypot(ux, uy) || 1;
      ux /= uLen;
      uy /= uLen;
      starplates.push({
        node: n,
        label: m.label,
        isBoiser: m.isBoiser,
        rH,
        ux,
        uy,
        alpha: nodeAlpha,
        isHovered,
        isSelected,
      });
    }

    return starplates;
  }

  _drawTidalCoreEdge(ctx, e, coreEnd, starEnd, isBoiserCore, isDark, scaleSqrt, alpha, t, reduced, viewBounds = null, damage = null) {
    const dx = starEnd.x - coreEnd.x;
    const dy = starEnd.y - coreEnd.y;
    const dist = Math.hypot(dx, dy) || 1;
    const coreScale = getBinaryCoreScale(this.galaxyState?.core);
    const rH = this._coreDisks?.find(disk => disk.node === coreEnd)?.rH
      ?? Math.max(23 * coreScale, 13 / Math.max(0.05, this.cam.scale));
    const startGap = rH * 1.14;
    const endGap = (starEnd.visualRadius || 4.5) * 1.35 + 5.5;
    if (dist <= startGap + endGap + 6) return false;

    const swirlSign = isBoiserCore ? 1 : -1;
    const bend = clamp(dist * 0.17, 24, 118) * (0.72 + 0.48 * (e.idSeed || 0.5)) * swirlSign;
    const mx = (coreEnd.x + starEnd.x) * 0.5;
    const my = (coreEnd.y + starEnd.y) * 0.5;
    const cx = mx + (-dy / dist) * bend;
    const cy = my + (dx / dist) * bend;

    if (viewBounds) {
      const minX = Math.min(coreEnd.x, cx, starEnd.x);
      const maxX = Math.max(coreEnd.x, cx, starEnd.x);
      const minY = Math.min(coreEnd.y, cy, starEnd.y);
      const maxY = Math.max(coreEnd.y, cy, starEnd.y);
      if (
        maxX < viewBounds.minX ||
        minX > viewBounds.maxX ||
        maxY < viewBounds.minY ||
        minY > viewBounds.maxY
      ) {
        return false;
      }
    }

    const t0 = clamp(startGap / dist, 0, 0.35);
    const t1 = clamp(1 - endGap / dist, 0.65, 1);
    if (t1 <= t0 + 0.04) return false;
    const seg = subdivideQuad(coreEnd.x, coreEnd.y, cx, cy, starEnd.x, starEnd.y, t0, t1);
    const padding = 2.2 / scaleSqrt;
    damage?.cover(
      Math.min(seg.x0, seg.x1, seg.cx) - padding, Math.min(seg.y0, seg.y1, seg.cy) - padding,
      Math.max(seg.x0, seg.x1, seg.cx) + padding, Math.max(seg.y0, seg.y1, seg.cy) + padding
    );

    const grad = ctx.createLinearGradient(seg.x0, seg.y0, seg.x1, seg.y1);
    if (isDark) {
      if (isBoiserCore) {
        grad.addColorStop(0, "rgba(251, 191, 36, 0.92)");
        grad.addColorStop(0.45, "rgba(56, 189, 248, 0.58)");
        grad.addColorStop(1, "rgba(56, 189, 248, 0.16)");
      } else {
        grad.addColorStop(0, "rgba(192, 132, 252, 0.92)");
        grad.addColorStop(0.45, "rgba(244, 114, 182, 0.58)");
        grad.addColorStop(1, "rgba(253, 230, 138, 0.18)");
      }
    } else if (isBoiserCore) {
      grad.addColorStop(0, "rgba(180, 93, 20, 0.76)");
      grad.addColorStop(0.5, "rgba(2, 132, 199, 0.42)");
      grad.addColorStop(1, "rgba(2, 132, 199, 0.14)");
    } else {
      grad.addColorStop(0, "rgba(126, 34, 206, 0.76)");
      grad.addColorStop(0.5, "rgba(190, 24, 93, 0.42)");
      grad.addColorStop(1, "rgba(190, 24, 93, 0.14)");
    }

    const isStarFocused =
      starEnd.id === this.hoveredId ||
      starEnd.id === this.selectedId ||
      Boolean(this.searchHits?.has(starEnd.id));
    const isPrimary =
      isStarFocused ||
      e.kind === "has_entity" ||
      starEnd.kind === "notebook" ||
      e.meta?.salience === "primary";
    const coreDeg = Math.max(1, Number(coreEnd.degree) || 1);
    const seedBucket = Math.floor((e.idSeed || 0) * 97);

    ctx.save();
    ctx.lineCap = "round";
    if (isDark && (isPrimary || coreDeg <= 30)) {
      ctx.globalAlpha = isPrimary
        ? alpha * (isStarFocused ? 0.28 : coreDeg > 45 ? 0.14 : 0.24)
        : alpha * 0.12;
      ctx.strokeStyle = grad;
      ctx.lineWidth = (isPrimary ? (isStarFocused ? 3.8 : 3.0) : 2.4) / scaleSqrt;
      ctx.beginPath();
      ctx.moveTo(seg.x0, seg.y0);
      ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
      ctx.stroke();
    }

    ctx.globalAlpha = isPrimary
      ? alpha * (isStarFocused ? 0.95 : coreDeg > 45 ? 0.8 : 0.92)
      : alpha * (coreDeg > 90 ? 0.34 : 0.44);
    ctx.strokeStyle = grad;
    ctx.lineWidth = (isPrimary ? (isDark ? 1.42 : 1.28) : isDark ? 0.94 : 0.86) / scaleSqrt;
    ctx.beginPath();
    ctx.moveTo(seg.x0, seg.y0);
    ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
    ctx.stroke();

    // Subtle flowing tidal pulse bead falling INWARD from outer star toward the black hole
    const showBead = isPrimary
      ? isStarFocused || coreDeg <= 36 || seedBucket % 2 === 0
      : seedBucket % 5 === 0;
    if (isDark && !reduced && showBead && alpha > 0.35) {
      const u = 1 - ((t * 0.36 + (e.idSeed || 0)) % 1);
      const pt = quadPoint(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, u);
      ctx.fillStyle = isBoiserCore ? "#fef3c7" : "#fae8ff";
      ctx.globalAlpha = Math.max(0, alpha * (1 - Math.abs(u - 0.45) * 1.4) * (isPrimary ? 0.75 : 0.52));
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, (isPrimary ? 1.55 : 1.2) / scaleSqrt, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
    return true;
  }

  _drawKnowledgeAstrolabeRing(ctx, pal, isDark, zoomRatio, focusId, hasSearch, scaleSqrt) {
    if (!this.showKnowledgeRing || this.atlas?.enabled) return null;
    const ring = this.galaxyState?.knowledgeRing;
    if (!ring || !Number.isFinite(ring.innerR) || !Number.isFinite(ring.outerR)) return null;
    if (this._frameHasVisibleKnowledge === false) return null;

    let visibleCount = 0;
    if (typeof this._frameVisibleKnowledgeCount === "number") {
      visibleCount = this._frameVisibleKnowledgeCount;
    } else {
      for (const n of this.nodes) {
        if (isKnowledgeNode(n) && this.isNodeVisible(n)) visibleCount += 1;
      }
    }
    if (visibleCount === 0) return null;

    const focusNode = focusId ? this.nodeById.get(focusId) : null;
    const focusIsKnowledge = Boolean(focusNode && isKnowledgeNode(focusNode));
    const zoomFade = 1 - smoothstep(2.4, 3.8, zoomRatio) * 0.55;
    const quietMul = focusId && !focusIsKnowledge ? 0.34 : hasSearch ? 0.54 : 1.0;
    const masterAlpha = clamp(zoomFade * quietMul, 0.08, 1.0);

    const innerR = ring.innerR;
    const midR = ring.midR || (ring.innerR + ring.outerR) * 0.5;
    const outerR = ring.outerR;

    ctx.save();
    ctx.globalAlpha = masterAlpha;

    // 1. Subtle luminous astrolabe band wash between innerR and outerR
    const bandGrad = ctx.createRadialGradient(0, 0, Math.max(10, innerR - 24), 0, 0, outerR + 36);
    if (isDark) {
      bandGrad.addColorStop(0, "rgba(251, 191, 36, 0)");
      bandGrad.addColorStop(0.18, "rgba(251, 191, 36, 0.028)");
      bandGrad.addColorStop(0.55, "rgba(56, 189, 248, 0.024)");
      bandGrad.addColorStop(0.84, "rgba(168, 85, 247, 0.020)");
      bandGrad.addColorStop(1, "rgba(56, 189, 248, 0)");
    } else {
      bandGrad.addColorStop(0, "rgba(160, 120, 52, 0)");
      bandGrad.addColorStop(0.24, "rgba(160, 120, 52, 0.032)");
      bandGrad.addColorStop(0.76, "rgba(3, 105, 161, 0.022)");
      bandGrad.addColorStop(1, "rgba(3, 105, 161, 0)");
    }
    ctx.fillStyle = bandGrad;
    ctx.beginPath();
    ctx.arc(0, 0, outerR + 36, 0, Math.PI * 2);
    ctx.arc(0, 0, Math.max(10, innerR - 24), 0, Math.PI * 2, true);
    ctx.fill();

    // 2. Inner concentric astrolabe guide circle + fine twin bezel
    ctx.strokeStyle = isDark ? "rgba(251, 191, 36, 0.24)" : "rgba(146, 98, 34, 0.28)";
    ctx.lineWidth = 1.05 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(0, 0, innerR, 0, Math.PI * 2);
    ctx.stroke();

    ctx.strokeStyle = isDark ? "rgba(148, 197, 255, 0.11)" : "rgba(74, 96, 126, 0.14)";
    ctx.lineWidth = 0.65 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(0, 0, innerR + 6, 0, Math.PI * 2);
    ctx.stroke();

    // 3. Middle dashed track divider (distilled cards inner track vs imported archive outer track)
    ctx.save();
    ctx.strokeStyle = isDark ? "rgba(148, 197, 255, 0.16)" : "rgba(62, 86, 118, 0.20)";
    ctx.lineWidth = 0.75 / scaleSqrt;
    ctx.setLineDash([5 / scaleSqrt, 7 / scaleSqrt]);
    ctx.beginPath();
    ctx.arc(0, 0, midR, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();

    // 4. Outer astrolabe rim circle + fine astronomical degree tick marks (72 ticks = 5° steps)
    ctx.strokeStyle = isDark ? "rgba(125, 211, 252, 0.30)" : "rgba(32, 68, 108, 0.44)";
    ctx.lineWidth = (isDark ? 1.15 : 1.35) / scaleSqrt;
    ctx.beginPath();
    ctx.arc(0, 0, outerR, 0, Math.PI * 2);
    ctx.stroke();

    ctx.strokeStyle = isDark ? "rgba(125, 211, 252, 0.14)" : "rgba(32, 68, 108, 0.22)";
    ctx.lineWidth = 0.7 / scaleSqrt;
    ctx.beginPath();
    ctx.arc(0, 0, outerR + 7, 0, Math.PI * 2);
    ctx.stroke();

    ctx.strokeStyle = isDark ? "rgba(186, 224, 255, 0.36)" : "rgba(44, 66, 98, 0.48)";
    ctx.lineWidth = (isDark ? 0.85 : 1.0) / scaleSqrt;
    ctx.beginPath();
    const tickCount = 72;
    for (let i = 0; i < tickCount; i += 1) {
      const ang = (i * Math.PI * 2) / tickCount;
      const ca = Math.cos(ang);
      const sa = Math.sin(ang);
      const isMajor = i % 6 === 0;
      const isMed = i % 3 === 0;
      const len = (isMajor ? 14 : isMed ? 8.5 : 4.5) / Math.max(0.65, scaleSqrt * 0.75);
      ctx.moveTo(ca * outerR, sa * outerR);
      ctx.lineTo(ca * (outerR + len), sa * (outerR + len));
    }
    ctx.stroke();

    // Cardinal diamond brass markers at 0° / 90° / 180° / 270°
    const markerSize = 4.2 / Math.max(0.7, scaleSqrt * 0.8);
    ctx.fillStyle = isDark ? "rgba(251, 191, 36, 0.62)" : "rgba(146, 98, 34, 0.62)";
    for (let k = 0; k < 4; k += 1) {
      const ang = (k * Math.PI) / 2;
      const mx = Math.cos(ang) * (outerR + 7);
      const my = Math.sin(ang) * (outerR + 7);
      ctx.beginPath();
      ctx.moveTo(mx, my - markerSize);
      ctx.lineTo(mx + markerSize, my);
      ctx.lineTo(mx, my + markerSize);
      ctx.lineTo(mx - markerSize, my);
      ctx.closePath();
      ctx.fill();
    }

    // 5. Delicate inner nebula sector alignment ticks along innerR
    if (Array.isArray(ring.sectors) && ring.sectors.length > 0) {
      for (const sec of ring.sectors) {
        if (!sec || !Number.isFinite(sec.angle) || sec.count <= 0) continue;
        const ca = Math.cos(sec.angle);
        const sa = Math.sin(sec.angle);
        const hue = Number.isFinite(sec.hue) ? sec.hue : 42;
        ctx.strokeStyle = isDark
          ? `hsla(${hue}, 76%, 72%, 0.34)`
          : `hsla(${hue}, 52%, 34%, 0.34)`;
        ctx.lineWidth = 1.25 / scaleSqrt;
        ctx.beginPath();
        ctx.moveTo(ca * (innerR - 14), sa * (innerR - 14));
        ctx.lineTo(ca * (innerR + 5), sa * (innerR + 5));
        ctx.stroke();
      }
    }

    ctx.restore();
    return { ring, visibleCount, alpha: masterAlpha };
  }

  _drawKnowledgeRingLegend(ctx, pal, isDark, ringVisual, bounds) {
    if (!ringVisual?.ring || ringVisual.alpha <= 0.06) return;
    const { ring, visibleCount, alpha } = ringVisual;
    const topPos = this.worldToScreen(0, -(ring.outerR + 26));
    const botPos = this.worldToScreen(0, ring.outerR + 26);
    const titleFont = isDark ? `600 10.5px ${FONT_MONO}` : `600 11px ${FONT_SERIF}`;
    const subFont = `500 9.5px ${FONT_MONO}`;
    const letterSpacing = "0.14em";

    const drawArcTag = (pos, text, font, fillColor, tagAlpha) => {
      if (
        pos.x < bounds.left - 80 ||
        pos.x > bounds.right + 80 ||
        pos.y < bounds.top - 16 ||
        pos.y > bounds.bottom + 16
      ) {
        return;
      }
      ctx.save();
      ctx.globalAlpha = clamp(tagAlpha, 0, 1);
      ctx.font = font;
      setCtxLetterSpacing(ctx, letterSpacing);
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.lineJoin = "round";
      ctx.lineWidth = 3.0;
      ctx.strokeStyle = pal.labelHalo;
      ctx.strokeText(text, pos.x, pos.y);
      ctx.fillStyle = fillColor;
      ctx.fillText(text, pos.x, pos.y);
      setCtxLetterSpacing(ctx, "0px");
      ctx.restore();
    };

    const topColor = isDark ? "rgba(253, 230, 138, 0.86)" : "rgba(110, 62, 12, 0.94)";
    const botColor = isDark ? "rgba(147, 197, 253, 0.64)" : "rgba(30, 58, 94, 0.78)";
    drawArcTag(topPos, `星环图书馆 · ZONE K (${visibleCount})`, titleFont, topColor, alpha * 0.96);
    drawArcTag(botPos, "OUTER ASTROLABE ARCHIVE · ZONE K", subFont, botColor, alpha * 0.80);
  }

  _drawKnowledgeProvenanceEdge(ctx, e, kNode, innerNode, isDark, scaleSqrt, alpha, t, reduced) {
    const dx = innerNode.x - kNode.x;
    const dy = innerNode.y - kNode.y;
    const dist = Math.hypot(dx, dy) || 1;
    const startGap = (kNode.visualRadius || 6) * 1.55 + 6.5;
    const endGap = (innerNode.visualRadius || 4.5) * 1.35 + 5.5;
    if (dist <= startGap + endGap + 6) return;

    // Graceful tangential arcuate curve bending smoothly around the binary black hole core
    const mx = (kNode.x + innerNode.x) * 0.5;
    const my = (kNode.y + innerNode.y) * 0.5;
    const coreExcl = this.galaxyState?.core?.exclusionRadius || 220;
    const tNear = clamp(-(kNode.x * dx + kNode.y * dy) / Math.max(dist * dist, 1), 0, 1);
    const nearX = kNode.x + dx * tNear;
    const nearY = kNode.y + dy * tNear;
    const nearDist = Math.hypot(nearX, nearY);
    const refX = nearDist > 1e-3 ? nearX : mx;
    const refY = nearDist > 1e-3 ? nearY : my;
    const cross = refX * (-dy) + refY * dx;
    const curveDir = Math.abs(cross) > 1e-3 ? (cross > 0 ? 1 : -1) : (e.curveSign || 1);
    let bend = clamp(dist * 0.22, 36, Math.max(260, (this.chartRadius || 1200) * 0.34));
    if (nearDist < coreExcl * 1.35 && dist > coreExcl) {
      bend = Math.max(bend, (coreExcl * 1.45 - nearDist) * 2.1);
    }

    const cx = mx + (-dy / dist) * bend * curveDir;
    const cy = my + (dx / dist) * bend * curveDir;

    const t0 = clamp(startGap / dist, 0, 0.32);
    const t1 = clamp(1 - endGap / dist, 0.68, 1);
    if (t1 <= t0 + 0.04) return;
    const seg = subdivideQuad(kNode.x, kNode.y, cx, cy, innerNode.x, innerNode.y, t0, t1);

    const isEvidence = e.kind === "knowledge_evidence";
    const isMemory = e.kind === "knowledge_memory";
    const isManualMemory = isMemory && e.meta?.link_source === "manual";
    const grad = ctx.createLinearGradient(seg.x0, seg.y0, seg.x1, seg.y1);
    if (isDark) {
      if (isEvidence) {
        grad.addColorStop(0, "rgba(251, 191, 36, 0.94)");
        grad.addColorStop(0.52, "rgba(56, 189, 248, 0.72)");
        grad.addColorStop(1, "rgba(245, 243, 236, 0.55)");
      } else if (isMemory) {
        grad.addColorStop(0, isManualMemory ? "rgba(56, 189, 248, 0.98)" : "rgba(56, 189, 248, 0.92)");
        grad.addColorStop(0.52, isManualMemory ? "rgba(244, 162, 184, 0.94)" : "rgba(244, 162, 184, 0.84)");
        grad.addColorStop(1, isManualMemory ? "rgba(251, 191, 36, 0.96)" : "rgba(251, 191, 36, 0.88)");
      } else {
        grad.addColorStop(0, "rgba(192, 132, 252, 0.90)");
        grad.addColorStop(0.55, "rgba(56, 189, 248, 0.65)");
        grad.addColorStop(1, "rgba(255, 218, 177, 0.78)");
      }
    } else if (isEvidence) {
      grad.addColorStop(0, "rgba(180, 83, 9, 0.84)");
      grad.addColorStop(0.55, "rgba(3, 105, 161, 0.66)");
      grad.addColorStop(1, "rgba(70, 66, 58, 0.54)");
    } else if (isMemory) {
      grad.addColorStop(0, isManualMemory ? "rgba(2, 132, 199, 0.92)" : "rgba(2, 132, 199, 0.82)");
      grad.addColorStop(0.52, isManualMemory ? "rgba(190, 24, 93, 0.82)" : "rgba(190, 24, 93, 0.70)");
      grad.addColorStop(1, isManualMemory ? "rgba(180, 83, 9, 0.90)" : "rgba(180, 83, 9, 0.80)");
    } else {
      grad.addColorStop(0, "rgba(126, 34, 206, 0.80)");
      grad.addColorStop(0.55, "rgba(3, 105, 161, 0.60)");
      grad.addColorStop(1, "rgba(180, 93, 20, 0.72)");
    }

    ctx.save();
    ctx.lineCap = "round";
    if (isDark) {
      ctx.globalAlpha = alpha * (isManualMemory ? 0.32 : isMemory ? 0.27 : 0.24);
      ctx.strokeStyle = grad;
      ctx.lineWidth = (isManualMemory ? 5.0 : isMemory ? 4.5 : 4.2) / scaleSqrt;
      ctx.beginPath();
      ctx.moveTo(seg.x0, seg.y0);
      ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
      ctx.stroke();
    }

    ctx.globalAlpha = alpha * (isManualMemory ? 0.98 : 0.92);
    ctx.strokeStyle = grad;
    ctx.lineWidth = (
      isManualMemory
        ? isDark ? 1.98 : 1.72
        : isMemory
          ? isDark ? 1.68 : 1.48
          : isDark ? 1.55 : 1.38
    ) / scaleSqrt;
    if (isEvidence) {
      ctx.setLineDash([5.5 / scaleSqrt, 3.2 / scaleSqrt]);
    }
    ctx.beginPath();
    ctx.moveTo(seg.x0, seg.y0);
    ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
    ctx.stroke();
    ctx.setLineDash([]);

    // Delicate provenance arrowhead pointing toward inner star
    const ang = quadTangentAngle(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 1);
    const arrSize = (isManualMemory ? 6.8 : 6.2) / Math.sqrt(clamp(this.cam.scale, 0.55, 1.4));
    ctx.fillStyle = isDark
      ? isMemory ? (isManualMemory ? "#fde68a" : "#f9a8d4") : isEvidence ? "#7dd3fc" : "#ffdab1"
      : isMemory ? "#be185d" : isEvidence ? "#0369a1" : "#b45d14";
    ctx.beginPath();
    ctx.moveTo(seg.x1, seg.y1);
    ctx.lineTo(seg.x1 - arrSize * Math.cos(ang - 0.36), seg.y1 - arrSize * Math.sin(ang - 0.36));
    ctx.lineTo(seg.x1 - arrSize * Math.cos(ang + 0.36), seg.y1 - arrSize * Math.sin(ang + 0.36));
    ctx.closePath();
    ctx.fill();

    // Flowing provenance light bead along active filament (dark mode, non-reduced-motion)
    if (isDark && !reduced && alpha > 0.35) {
      this._hasActiveFlowOrbs = true;
      this._queueOverlayAccent("flowOrbs", {
        kind: "knowledge",
        x0: seg.x0,
        y0: seg.y0,
        cx: seg.cx,
        cy: seg.cy,
        x1: seg.x1,
        y1: seg.y1,
        seed: e.idSeed || 0,
        color: isMemory ? (isManualMemory ? "#fde68a" : "#bae6fd") : isEvidence ? "#fef3c7" : "#f5d0fe",
        alpha,
        radius: (isManualMemory ? 2.15 : isMemory ? 1.88 : 1.75) / scaleSqrt,
        peakMul: isManualMemory ? 0.94 : 0.85,
      });
    }
    ctx.restore();
  }

  _collectVisibleSubClusters(nebulaHeaders) {
    // Medians and extents are in world space. Reproject them as the camera
    // moves, recomputing only for a different set of parents or new positions.
    const layers = this._visibleLayerCache;
    const stable = !this.inflowActive && !this.flight && (this.physicsPaused || this.alpha <= 0.0025);
    const cached = layers?.clusters;
    if (stable && cached && cached.parents.length === nebulaHeaders.length &&
        nebulaHeaders.every((item, i) => item.nebula === cached.parents[i])) {
      return cached.result;
    }
    if (layers) layers.clusters = null;
    const parentBuckets = new Map();
    const globalById = new Map();
    for (const item of nebulaHeaders) {
      const neb = item?.nebula;
      if (!neb || !Array.isArray(neb.subClusters) || neb.subClusters.length < 2) continue;
      const entries = [];
      const byKey = new Map();
      const byId = new Map();
      for (const [idx, sub] of neb.subClusters.entries()) {
        if (!sub) continue;
        const entry = {
          sub,
          neb,
          parentItem: item,
          key: sub.key,
          slot: Number.isInteger(sub.slot) ? sub.slot : idx,
          name: sub.name || "",
          hue: Number.isFinite(sub.hue) ? sub.hue : item.hue,
          count: 0,
          facts: [],
          xs: [],
          ys: [],
          minX: Infinity,
          maxX: -Infinity,
          minY: Infinity,
          maxY: -Infinity,
        };
        entries.push(entry);
        if (sub.key != null) byKey.set(sub.key, entry);
        if (sub.memberIds && typeof sub.memberIds[Symbol.iterator] === "function") {
          for (const id of sub.memberIds) {
            byId.set(id, entry);
            globalById.set(id, entry);
          }
        } else if (Array.isArray(sub.members)) {
          for (const m of sub.members) {
            if (m?.id != null) {
              byId.set(m.id, entry);
              globalById.set(m.id, entry);
            }
          }
        }
      }
      if (entries.length >= 2) {
        parentBuckets.set(neb.key, { neb, item, entries, byKey, byId });
      }
    }
    if (!parentBuckets.size) return new Map();

    for (const n of this.nodes || []) {
      if (!this.isNodeVisible(n)) continue;
      const bucket = parentBuckets.get(n.nebulaTopic);
      let entry = null;
      if (bucket) {
        entry = (n.nebulaSubTopic != null ? bucket.byKey.get(n.nebulaSubTopic) : null) || bucket.byId.get(n.id);
      } else {
        entry = globalById.get(n.id) || null;
      }
      if (!entry) continue;
      entry.count += 1;
      if (n.kind === "fact") entry.facts.push(n);
      if (Number.isFinite(n.x) && Number.isFinite(n.y)) {
        entry.xs.push(n.x);
        entry.ys.push(n.y);
        if (n.x < entry.minX) entry.minX = n.x;
        if (n.x > entry.maxX) entry.maxX = n.x;
        if (n.y < entry.minY) entry.minY = n.y;
        if (n.y > entry.maxY) entry.maxY = n.y;
      }
    }

    const medianOf = (arr) => {
      if (!arr.length) return undefined;
      const sorted = arr.slice().sort((a, b) => a - b);
      return sorted[Math.floor(sorted.length / 2)];
    };

    const result = new Map();
    for (const { neb, item, entries } of parentBuckets.values()) {
      const visibleSubs = entries.filter((e) => e.count > 0);
      if (visibleSubs.length < 2) continue;
      if (this.asOfTs !== null) {
        nameTopics(visibleSubs, (n) => this.getNodeTemporalState(n).activeAtTime);
      }
      for (const entry of visibleSubs) {
        const sub = entry.sub;
        const wx = medianOf(entry.xs) ?? (Number.isFinite(sub.x) ? sub.x : item.wx);
        const wy = medianOf(entry.ys) ?? (Number.isFinite(sub.y) ? sub.y : item.wy);
        const baseRx = Number.isFinite(sub.rx) && sub.rx > 0 ? sub.rx : Math.max(65, item.effRx * 0.48);
        const baseRy = Number.isFinite(sub.ry) && sub.ry > 0 ? sub.ry : Math.max(55, item.effRy * 0.48);
        const effRx = entry.xs.length
          ? clamp(Math.max((entry.maxX - entry.minX) * 0.5, baseRx * 0.72), 38, Math.max(baseRx * 1.35, 180))
          : baseRx;
        const effRy = entry.ys.length
          ? clamp(Math.max((entry.maxY - entry.minY) * 0.5, baseRy * 0.72), 32, Math.max(baseRy * 1.35, 160))
          : baseRy;
        const maxSpanY = Math.max(baseRy, 60) * 1.4;
        const topSpan = entry.ys.length ? Math.min(Math.max(18, wy - entry.minY), maxSpanY) : effRy;
        const botSpan = entry.ys.length ? Math.min(Math.max(18, entry.maxY - wy), maxSpanY) : effRy;
        entry.wx = wx;
        entry.wy = wy;
        entry.effRx = effRx;
        entry.effRy = effRy;
        entry.topWy = wy - topSpan - 12;
        entry.bottomWy = wy + botSpan + 12;
      }
      result.set(neb, visibleSubs);
    }
    if (stable && layers) {
      layers.clusters = { parents: nebulaHeaders.map(item => item.nebula), result };
    }
    return result;
  }

  _drawNebulaHeaders(ctx, pal, isDark, nebulaHeaders, sessionCaption, zoomRatio, focusId, hasSearch, bounds, placedLabelRects) {
    this.nebulaHitTargets = [];
    const nebFade = 1 - smoothstep(1.75, 2.65, zoomRatio);
    const headerAlpha = nebFade * (focusId || hasSearch ? 0.34 : 0.94);
    const subReveal = smoothstep(1.18, 1.40, zoomRatio);
    const subFade = 1 - smoothstep(1.98, 2.50, zoomRatio);
    const subHeaderAlpha = subReveal * subFade * (focusId || hasSearch ? 0.36 : 0.92);
    const wantsSubHeaders = subReveal > 0.04 && zoomRatio < 2.50 && subHeaderAlpha > 0.03;

    if (nebulaHeaders?.length && (headerAlpha > 0.03 || wantsSubHeaders)) {
      const titleFont = isDark ? `600 12.5px ${FONT_SANS}` : `600 13px ${FONT_SERIF}`;
      const subFont = `400 10.5px ${FONT_SANS}`;
      const subTitleFont = isDark ? `600 11.5px ${FONT_SANS}` : `600 12px ${FONT_SERIF}`;
      const subBreadFont = `400 10px ${FONT_SANS}`;
      const placedHeaders = [];
      const blockedRects = placedLabelRects ? placedLabelRects.slice() : [];
      const overlapsRects = (bx, by, bw, bh) => {
        for (const r of placedHeaders) {
          if (bx < r.x + r.w + 8 && bx + bw + 8 > r.x && by < r.y + r.h + 6 && by + bh + 6 > r.y) {
            return true;
          }
        }
        for (const r of blockedRects) {
          if (bx < r.x + r.w + 8 && bx + bw + 8 > r.x && by < r.y + r.h + 6 && by + bh + 6 > r.y) {
            return true;
          }
        }
        return false;
      };
      const placeHeaderBox = (topSc, botSc, sideDir, latOutSc, boxW, boxH) => {
        const latOutCx = sideDir > 0 ? latOutSc.x + boxW * 0.5 + 4 : latOutSc.x - boxW * 0.5 - 4;
        const shiftX = boxW * 0.55 + 16;
        // Candidate slots strictly outside the nebula/sub-cluster rim (top-rim first, then clean fallbacks)
        const candidates = [
          { cx: topSc.x, by: topSc.y - boxH - 4, kind: "top" },
          { cx: topSc.x, by: topSc.y - boxH - 18, kind: "top" },
          { cx: botSc.x, by: botSc.y + 4, kind: "bottom" },
          { cx: topSc.x + sideDir * shiftX, by: topSc.y - boxH - 4, kind: "top" },
          { cx: topSc.x - sideDir * shiftX, by: topSc.y - boxH - 4, kind: "top" },
          { cx: botSc.x, by: botSc.y + 18, kind: "bottom" },
          { cx: botSc.x + sideDir * shiftX, by: botSc.y + 4, kind: "bottom" },
          { cx: botSc.x - sideDir * shiftX, by: botSc.y + 4, kind: "bottom" },
          { cx: latOutCx, by: latOutSc.y - boxH * 0.5, kind: "side" },
          { cx: latOutCx, by: latOutSc.y - boxH - 14, kind: "side" },
          { cx: latOutCx, by: latOutSc.y + 14, kind: "side" },
        ];
        for (let pass = 0; pass < 2; pass += 1) {
          for (const cand of candidates) {
            if (pass === 0) {
              if (cand.kind === "top" && cand.by < bounds.top + 2) continue;
              if (cand.kind === "bottom" && cand.by + boxH > bounds.bottom - 2) continue;
            }
            const cx = clamp(cand.cx, bounds.left + boxW * 0.5 + 6, bounds.right - boxW * 0.5 - 6);
            const bx = cx - boxW * 0.5;
            const by = clamp(cand.by, bounds.top + 4, bounds.bottom - boxH - 4);
            if (!overlapsRects(bx, by, boxW, boxH)) {
              return { cx, bx, by, cy: by + boxH * 0.5 };
            }
          }
        }
        return null;
      };

      const visibleSubMap = subReveal > 0.04 ? this._collectVisibleSubClusters(nebulaHeaders) : new Map();

      const drawParentHeader = (item, alpha) => {
        if (alpha < 0.04 && visibleSubMap.has(item.nebula)) return;
        if (alpha <= 0.03) return;
        const neb = item.nebula;
        const midSc = this.worldToScreen(item.wx, item.wy);
        const topSc = this.worldToScreen(item.wx, item.topWy);
        const botSc = this.worldToScreen(item.wx, item.bottomWy);
        if (
          midSc.x < bounds.left - 140 ||
          midSc.x > bounds.right + 140 ||
          (topSc.y > bounds.bottom + 80 && botSc.y > bounds.bottom + 80) ||
          (topSc.y < bounds.top - 80 && botSc.y < bounds.top - 80)
        ) {
          return;
        }
        const titleTxt = fitName(this.asOfTs === null ? nebulaTitle(neb.name) : neb.historicalTitle || "星云",
          Math.min(155, bounds.right - bounds.left - 28), text => this._measureTextWidth(ctx, titleFont, text));
        const subTxt = this.asOfTs === null && zoomRatio < 2.15 ? shortLabel(nebulaKeywords(neb), 22) : "";

        const titleW = this._measureTextWidth(ctx, titleFont, titleTxt);
        const subW = subTxt ? this._measureTextWidth(ctx, subFont, subTxt) : 0;
        const boxW = Math.max(titleW + 24, subW + 16);
        const boxH = subTxt ? 34 : 21;

        const sideDir = item.wx >= 0 ? 1 : -1;
        const latOutSc = this.worldToScreen(item.wx + sideDir * (item.effRx * 1.06 + 12), item.wy);
        const chosen = placeHeaderBox(topSc, botSc, sideDir, latOutSc, boxW, boxH);
        if (!chosen) return;
        const { cx, bx, by, cy } = chosen;
        placedHeaders.push({ x: bx, y: by, w: boxW, h: boxH });

        const hue = item.hue;
        ctx.save();
        ctx.globalAlpha = alpha;

        const titleY = subTxt ? by + 11 : cy;
        const dotX = cx - titleW * 0.5 - 6;
        ctx.fillStyle = isDark ? `hsl(${hue}, 82%, 74%)` : `hsl(${hue}, 56%, 36%)`;
        ctx.beginPath();
        ctx.arc(dotX, titleY, 3.0, 0, Math.PI * 2);
        ctx.fill();

        ctx.font = titleFont;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.lineJoin = "round";
        ctx.miterLimit = 2;
        ctx.lineWidth = 3.2;
        ctx.strokeStyle = pal.labelHalo;
        ctx.strokeText(titleTxt, cx + 4, titleY);
        ctx.fillStyle = isDark ? `hsla(${hue}, 70%, 84%, 0.92)` : `hsla(${hue}, 46%, 28%, 0.90)`;
        ctx.fillText(titleTxt, cx + 4, titleY);

        if (subTxt) {
          ctx.font = subFont;
          ctx.lineWidth = 2.6;
          ctx.strokeStyle = pal.labelHalo;
          ctx.strokeText(subTxt, cx, by + 26);
          ctx.fillStyle = isDark ? `hsla(${hue}, 48%, 76%, 0.70)` : `hsla(${hue}, 34%, 36%, 0.72)`;
          ctx.fillText(subTxt, cx, by + 26);
        }
        ctx.restore();

        if (alpha > 0.2) {
          this.nebulaHitTargets.push({ x: bx - 4, y: by - 3, w: boxW + 8, h: boxH + 6, nebula: neb });
        }
        if (alpha > 0.35 && placedLabelRects) {
          placedLabelRects.push({ x: bx, y: by, w: boxW, h: boxH });
        }
      };

      const drawSubHeader = (entry) => {
        const midSc = this.worldToScreen(entry.wx, entry.wy);
        const topSc = this.worldToScreen(entry.wx, entry.topWy);
        const botSc = this.worldToScreen(entry.wx, entry.bottomWy);
        if (
          midSc.x < bounds.left - 120 ||
          midSc.x > bounds.right + 120 ||
          (topSc.y > bounds.bottom + 70 && botSc.y > bounds.bottom + 70) ||
          (topSc.y < bounds.top - 70 && botSc.y < bounds.top - 70)
        ) {
          return;
        }
        const titleTxt = fitName(
          entry.name || "子星团",
          Math.min(138, bounds.right - bounds.left - 28),
          (text) => this._measureTextWidth(ctx, subTitleFont, text)
        );
        const parentTitle = this.asOfTs === null ? entry.neb.name : entry.neb.historicalTitle || "星云";
        const subNameLower = String(entry.name || "").toLowerCase();
        const parentLower = String(parentTitle || "").toLowerCase();
        let extraTerm = "";
        if (this.asOfTs === null && zoomRatio < 2.25 && Array.isArray(entry.sub.terms)) {
          extraTerm =
            entry.sub.terms.find((term) => {
              const clean = String(term || "").trim();
              if (!clean) return false;
              const low = clean.toLowerCase();
              return low !== subNameLower && low !== parentLower;
            }) || "";
        }
        let rawBread = parentTitle || "";
        if (rawBread && extraTerm && rawBread.length <= 14) {
          rawBread = `${rawBread} · ${extraTerm}`;
        } else if (!rawBread && extraTerm) {
          rawBread = extraTerm;
        }
        const breadTxt = rawBread ? shortLabel(rawBread, 22) : "";

        const titleW = this._measureTextWidth(ctx, subTitleFont, titleTxt);
        const breadW = breadTxt ? this._measureTextWidth(ctx, subBreadFont, breadTxt) : 0;
        const boxW = Math.max(titleW + 22, breadW + 14);
        const boxH = breadTxt ? 31 : 20;

        const sideDir = entry.wx >= entry.parentItem.wx ? 1 : -1;
        const latOutSc = this.worldToScreen(entry.wx + sideDir * (entry.effRx * 1.05 + 10), entry.wy);
        const chosen = placeHeaderBox(topSc, botSc, sideDir, latOutSc, boxW, boxH);
        if (!chosen) return;
        const { cx, bx, by, cy } = chosen;
        placedHeaders.push({ x: bx, y: by, w: boxW, h: boxH });

        const subHue = entry.hue;
        ctx.save();
        ctx.globalAlpha = subHeaderAlpha;

        const titleY = breadTxt ? by + 10 : cy;
        const markX = cx - titleW * 0.5 - 6;
        const markR = 3.1;
        ctx.beginPath();
        ctx.moveTo(markX, titleY - markR);
        ctx.lineTo(markX + markR, titleY);
        ctx.lineTo(markX, titleY + markR);
        ctx.lineTo(markX - markR, titleY);
        ctx.closePath();
        ctx.fillStyle = isDark ? "rgba(7, 14, 30, 0.88)" : "rgba(244, 239, 225, 0.94)";
        ctx.fill();
        ctx.lineWidth = 1.35;
        ctx.strokeStyle = isDark ? `hsl(${subHue}, 84%, 76%)` : `hsl(${subHue}, 58%, 36%)`;
        ctx.stroke();

        ctx.font = subTitleFont;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.lineJoin = "round";
        ctx.miterLimit = 2;
        ctx.lineWidth = 2.8;
        ctx.strokeStyle = pal.labelHalo;
        ctx.strokeText(titleTxt, cx + 4, titleY);
        ctx.fillStyle = isDark ? `hsla(${subHue}, 72%, 86%, 0.92)` : `hsla(${subHue}, 48%, 28%, 0.90)`;
        ctx.fillText(titleTxt, cx + 4, titleY);

        if (breadTxt) {
          ctx.font = subBreadFont;
          ctx.lineWidth = 2.4;
          ctx.strokeStyle = pal.labelHalo;
          ctx.strokeText(breadTxt, cx, by + 24);
          ctx.fillStyle = isDark ? `hsla(${subHue}, 44%, 76%, 0.68)` : `hsla(${subHue}, 32%, 38%, 0.70)`;
          ctx.fillText(breadTxt, cx, by + 24);
        }
        ctx.restore();

        if (subHeaderAlpha > 0.2) {
          this.nebulaHitTargets.push({
            x: bx - 4,
            y: by - 3,
            w: boxW + 8,
            h: boxH + 6,
            nebula: { ...entry.sub, parentKey: entry.neb.key, isSubCluster: true },
          });
        }
        if (subHeaderAlpha > 0.35 && placedLabelRects) {
          placedLabelRects.push({ x: bx, y: by, w: boxW, h: boxH });
        }
      };

      const standaloneParents = [];
      const compositeParents = [];
      const allVisibleSubs = [];
      for (const item of nebulaHeaders) {
        const subs = visibleSubMap.get(item.nebula);
        if (subs) {
          compositeParents.push(item);
          if (wantsSubHeaders) allVisibleSubs.push(...subs);
        } else {
          standaloneParents.push(item);
        }
      }
      allVisibleSubs.sort((a, b) => b.count - a.count || a.slot - b.slot);

      // Standalone nebulae always keep single-level priority
      for (const item of standaloneParents) {
        drawParentHeader(item, headerAlpha);
      }

      // Cross-fade composite parents <-> sub-clusters without slot jumps or overlaps
      if (subReveal < 0.5) {
        for (const item of compositeParents) {
          drawParentHeader(item, headerAlpha * (1 - subReveal));
        }
        for (const entry of allVisibleSubs) {
          drawSubHeader(entry);
        }
      } else {
        for (const entry of allVisibleSubs) {
          drawSubHeader(entry);
        }
        for (const item of compositeParents) {
          drawParentHeader(item, headerAlpha * (1 - subReveal));
        }
      }
    }

    if (sessionCaption) {
      const captionItems = Array.isArray(sessionCaption.list) ? sessionCaption.list : [sessionCaption];
      const capFont = isDark ? `500 10.5px ${FONT_SANS}` : `500 10.5px ${FONT_SERIF}`;
      for (const cap of captionItems) {
        if (!cap || cap.alpha <= 0.04) continue;
        const sc = this.worldToScreen(cap.wx, cap.wy);
        if (sc.x < bounds.left || sc.x > bounds.right || sc.y < bounds.top || sc.y > bounds.bottom) {
          continue;
        }
        const capText = cap.text || "社交会话星团";
        ctx.save();
        ctx.globalAlpha = cap.alpha * 0.82;
        ctx.font = capFont;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.lineJoin = "round";
        ctx.lineWidth = 2.8;
        ctx.strokeStyle = pal.labelHalo;
        ctx.strokeText(capText, sc.x, sc.y);
        ctx.fillStyle = isDark
          ? cap.darkFill || "rgba(199, 188, 255, 0.80)"
          : cap.lightFill || "rgba(88, 72, 138, 0.82)";
        ctx.fillText(capText, sc.x, sc.y);
        ctx.restore();
      }
    }
  }

  _drawCoreStarplates(ctx, pal, isDark, starplates, placedLabelRects, starBounds) {
    // Picking and the ends of tidal rays need the live horizon even when
    // its name is hidden. Only drawn names should have clickable rectangles.
    this._coreDisks = starplates;
    if (!starplates?.length) return;
    const labels = this._coreLabels ??= [];
    const { compact, font, spacing, ph } = this._coreStarplateStyle(isDark);
    for (const sp of starplates) {
      const sc = this.worldToScreen(sp.node.x, sp.node.y);
      const r = sp.rH * this.cam.scale;
      if (starBounds) starBounds.push(sc.x, sc.y, r + 10);
      if (!sp.isHovered && !sp.isSelected) continue;
      const tw = this._measureTextWidth(ctx, font, sp.label, spacing);
      const pw = tw + 14;
      // Distance to the edge of a horizontal rectangle along the radial
      // normal. The names remain upright, separated even on a diagonal.
      const clearance = r * (1.6 + 0.8 * Math.abs(sp.ux)) + (compact ? 4 : 7);
      const offset = clearance + Math.abs(sp.ux) * pw * 0.5 + Math.abs(sp.uy) * ph * 0.5;
      const cx = sc.x + sp.ux * offset;
      const cy = sc.y + sp.uy * offset;
      const bx = cx - pw * 0.5;
      const by = cy - ph * 0.5;
      const accent = isDark ? (sp.isBoiser ? "#ffcb80" : "#d8afff") : (sp.isBoiser ? "#913f10" : "#6b2da5");

      ctx.save();
      ctx.globalAlpha = clamp(sp.alpha, 0.25, 1);
      drawRoundedRect(ctx, bx, by, pw, ph, ph * 0.5);
      ctx.fillStyle = isDark ? "rgba(7,12,27,0.95)" : "rgba(255,251,241,0.98)";
      ctx.fill();
      ctx.strokeStyle = hexToRgba(accent, 0.82);
      ctx.lineWidth = 1.15;
      ctx.stroke();
      ctx.font = font;
      setCtxLetterSpacing(ctx, spacing);
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = isDark ? (sp.isBoiser ? "#ffe3ac" : "#e6d2ff") : accent;
      ctx.fillText(sp.label, cx, cy + 0.5);
      ctx.restore();

      labels.push({ node: sp.node, bx, by, bw: pw, bh: ph });
      if (placedLabelRects) placedLabelRects.push({ x: bx - 4, y: by - 4, w: pw + 8, h: ph + 8 });
    }
  }

  /* ---------- Rendering ---------- */

  _renderOverlayAccents(targetCtx, now, t, reduced, { clear = true } = {}) {
    if (!targetCtx) return;
    const accents = this._overlayAccents;
    const hasAny = Boolean(
      accents &&
        (accents.reticles.length > 0 ||
          accents.searchReticles.length > 0 ||
          accents.flowOrbs.length > 0 ||
          accents.tidalEdges?.length > 0 ||
          accents.searchStreaks.length > 0 ||
          accents.xrayRings.length > 0)
    );
    let damage = null;
    if (clear) {
      if (!hasAny && !this._overlayDamage) return;
      const cw = this.overlayCanvas?.width || Math.round(this.width * this.dpr);
      const ch = this.overlayCanvas?.height || Math.round(this.height * this.dpr);
      targetCtx.save();
      targetCtx.setTransform(1, 0, 0, 1, 0, 0);
      damage = this._overlayDamage ??= new OverlayDamage();
      damage.begin(targetCtx, cw, ch, this.cam, this.dpr);
      if (!hasAny) {
        targetCtx.restore();
        if (this.overlayCanvas?.style) this.overlayCanvas.style.clipPath = "";
        this._overlayDamage = null;
        return;
      }
      targetCtx.scale(this.dpr, this.dpr);
    } else {
      if (!hasAny) return;
      targetCtx.save();
    }

    targetCtx.translate(this.cam.x, this.cam.y);
    targetCtx.scale(this.cam.scale, this.cam.scale);

    // Only active links follow the moving horizons outside the small canvas.
    // Their endpoints stay live; the ordinary edge index remains untouched.
    if (accents.tidalEdges?.length) {
      let secondary = 0;
      for (const ray of accents.tidalEdges) {
        if (ray.secondary && secondary >= MAX_SECONDARY_CORE_RAYS) continue;
        const drawn = this._drawTidalCoreEdge(
          targetCtx, ray.edge, ray.core, ray.star, ray.gold, ray.dark, ray.scaleSqrt,
          ray.alpha, this._coreClock || 0, reduced, ray.bounds, damage
        );
        if (drawn && ray.secondary) secondary++;
      }
    }

    // 1. Search path meteor streaks
    if (!reduced && !this.physicsPaused && accents.searchStreaks.length > 0) {
      const searchElapsed = now - (this.searchStart || 0);
      for (let i = 0; i < accents.searchStreaks.length; i += 1) {
        const st = accents.searchStreaks[i];
        const phase = Math.max(0, searchElapsed - st.delay) / 1650;
        const pT = phase % 1;
        if (pT <= 0.02) continue;
        const tailStartT = Math.max(0, pT - 0.14);
        const tailSeg = st.reverse
          ? subdivideQuad(st.x1, st.y1, st.cx, st.cy, st.x0, st.y0, tailStartT, pT)
          : subdivideQuad(st.x0, st.y0, st.cx, st.cy, st.x1, st.y1, tailStartT, pT);
        // A quadratic stays inside the hull of its endpoints and control point.
        const pad = Math.max(st.headRadius, st.lineWidth / 2);
        damage?.cover(
          Math.min(tailSeg.x0, tailSeg.cx, tailSeg.x1) - pad,
          Math.min(tailSeg.y0, tailSeg.cy, tailSeg.y1) - pad,
          Math.max(tailSeg.x0, tailSeg.cx, tailSeg.x1) + pad,
          Math.max(tailSeg.y0, tailSeg.cy, tailSeg.y1) + pad
        );
        const g = targetCtx.createLinearGradient(tailSeg.x0, tailSeg.y0, tailSeg.x1, tailSeg.y1);
        g.addColorStop(0, hexToRgba(st.streakColor, 0));
        g.addColorStop(0.65, hexToRgba(st.streakColor, st.isDark ? 0.52 : 0.42));
        g.addColorStop(1, hexToRgba(st.headColor, 0.95));
        targetCtx.save();
        targetCtx.lineCap = "round";
        targetCtx.globalAlpha = st.alpha;
        targetCtx.strokeStyle = g;
        targetCtx.lineWidth = st.lineWidth;
        targetCtx.beginPath();
        targetCtx.moveTo(tailSeg.x0, tailSeg.y0);
        targetCtx.quadraticCurveTo(tailSeg.cx, tailSeg.cy, tailSeg.x1, tailSeg.y1);
        targetCtx.stroke();
        targetCtx.fillStyle = st.headColor;
        targetCtx.beginPath();
        targetCtx.arc(tailSeg.x1, tailSeg.y1, st.headRadius, 0, Math.PI * 2);
        targetCtx.fill();
        targetCtx.restore();
      }
    }

    // 2. Flowing knowledge provenance beads
    if (!reduced && accents.flowOrbs.length > 0) {
      for (let i = 0; i < accents.flowOrbs.length; i++) {
        const orb = accents.flowOrbs[i];
        if (orb.kind === "knowledge") {
          const pT = (t * 0.36 + orb.seed) % 1;
          const pt = quadPoint(orb.x0, orb.y0, orb.cx, orb.cy, orb.x1, orb.y1, pT);
          damage?.circle(pt.x, pt.y, orb.radius);
          targetCtx.save();
          targetCtx.fillStyle = orb.color;
          targetCtx.globalAlpha = Math.max(0, orb.alpha * (1 - Math.abs(pT - 0.5) * 1.5) * orb.peakMul);
          targetCtx.beginPath();
          targetCtx.arc(pt.x, pt.y, orb.radius, 0, Math.PI * 2);
          targetCtx.fill();
          targetCtx.restore();
        }
      }
    }

    // 3. X-Ray diagnostic pulsing rings
    if (accents.xrayRings.length > 0) {
      for (let i = 0; i < accents.xrayRings.length; i += 1) {
        const xr = accents.xrayRings[i];
        damage?.circle(xr.x, xr.y, xr.radius + xr.lineWidth / 2);
        const pulse = reduced ? 0.92 : 0.56 + 0.44 * Math.sin(t * 4.0 + xr.seed * 6);
        targetCtx.save();
        targetCtx.strokeStyle = xr.color;
        targetCtx.lineWidth = xr.lineWidth;
        targetCtx.globalAlpha = xr.alpha * pulse;
        targetCtx.beginPath();
        targetCtx.arc(xr.x, xr.y, xr.radius, 0, Math.PI * 2);
        targetCtx.stroke();
        targetCtx.restore();
      }
    }

    // 4. Search lock reticles
    if (accents.searchReticles.length > 0) {
      for (let i = 0; i < accents.searchReticles.length; i += 1) {
        const sr = accents.searchReticles[i];
        targetCtx.save();
        targetCtx.globalAlpha = sr.alpha;
        drawSearchReticle(targetCtx, sr.x, sr.y, sr.radius, sr.color, sr.lineWidth, t, reduced, sr.rank, damage);
        targetCtx.restore();
      }
    }

    // 5. Target selection / hover reticles
    if (accents.reticles.length > 0) {
      for (let i = 0; i < accents.reticles.length; i += 1) {
        const rt = accents.reticles[i];
        targetCtx.save();
        targetCtx.globalAlpha = rt.alpha;
        drawTargetReticle(
          targetCtx,
          rt.x,
          rt.y,
          rt.radius,
          rt.color,
          rt.lineWidth,
          t,
          rt.isPrimary ? reduced : true,
          rt.isPrimary,
          damage
        );
        targetCtx.restore();
      }
    }

    targetCtx.restore();
    damage?.present(this.overlayCanvas);
  }

  _render(now = performance.now(), dt = 0.016) {
    const ctx = this.ctx;
    if (!ctx) return;

    // Cheaply verify theme each frame; invalidate caches immediately on change
    const theme = getDocumentTheme();
    if (theme !== this._cachedTheme) {
      this._invalidateThemeCaches(theme);
    }

    const pal = PALETTES[theme];
    const isDark = theme === "dark";
    const w = this.width;
    const h = this.height;
    const t = this.clock || 0;
    const reduced = this.reducedMotion;
    const paths = this.episodeFocus;
    const focusId = paths ? this.selectedId : this.hoveredId || this.selectedId;
    const hoveredNebulaKey = this.hoveredNebula
      ? `${this.hoveredNebula.key ?? ""}|${Boolean(this.hoveredNebula.isSubCluster)}|${this.hoveredNebula.parentKey ?? ""}`
      : "";
    const ins = this.viewportInsets || { top: 0, right: 0, bottom: 0, left: 0 };
    const epSig = paths
      ? `${paths.current || ""}|${paths.nodes?.size || 0}|${paths.raw ? 1 : 0}`
      : "";
    const baseSig = [
      this.cam.x.toFixed(3),
      this.cam.y.toFixed(3),
      this.cam.scale.toFixed(5),
      w,
      h,
      this.dpr,
      theme,
      focusId || "",
      this.selectedId || "",
      this.hoveredId || "",
      this.hoveredEdge?.id || "",
      hoveredNebulaKey,
      this._previewKind || "",
      this.domainView || "all",
      this.showKnowledgeRing ? 1 : 0,
      this.xrayMode ? 1 : 0,
      this.onlyIssues ? 1 : 0,
      this.asOfTs ?? "live",
      this._visibilityRev || 0,
      this._dataRev || 0,
      this._searchVersion || 0,
      this.atlas?.key || "",
      this.atlas?.focus?.key || "",
      this.externalLabels ? 1 : 0,
      ins.top,
      ins.right,
      ins.bottom,
      ins.left,
      epSig,
      reduced ? 1 : 0,
      this.physicsPaused ? 1 : 0,
    ].join("|");

    const searchIlluminating = Boolean(
      (this.searchHits?.size || 0) > 0 &&
        !focusId &&
        this.traceLight &&
        !reduced &&
        !this.physicsPaused &&
        now - (this.searchStart || 0) < 2200
    );
    const baseAnimating = Boolean(
      (!this.physicsPaused && this.alpha > 0.0025) ||
        this.inflowActive ||
        this.flight ||
        this._lerpsActive ||
        this.camAnim ||
        searchIlluminating
    );
    const needsBaseRedraw = Boolean(
      this._forceBaseRedraw ||
        baseAnimating ||
        baseSig !== this._lastBaseSceneSig ||
        !this.overlayCtx
    );

    if (!needsBaseRedraw) {
      if (this._coreLayer?.ctx && !reduced && (!this.physicsPaused || this._hasAnimatedCoreReticle())) {
        this._paintCoreLayer();
      }
      this._renderOverlayAccents(this.overlayCtx, now, t, reduced, { clear: true });
      return;
    }

    this._forceBaseRedraw = false;
    this._overlayAccents = {
      reticles: [],
      searchReticles: [],
      flowOrbs: [],
      searchStreaks: [],
      xrayRings: [],
      tidalEdges: [],
    };
    this._ensureBackdrop(theme);

    const isGalaxy = !this.atlas?.enabled && Boolean(this.galaxyState);
    const separateCore = Boolean(this._coreLayer?.ctx);
    this._coreDisks = null;
    if (this._coreLabels) this._coreLabels.length = 0;
    if (!separateCore && isGalaxy && this.galaxyState.core?.coreIds?.size) this._advanceCoreOrbit();

    this.clickableEdgePills = [];
    this.threadLines = [];
    this.atlasLabels = [];
    this.nebulaHitTargets = [];
    this._lerpsActive = false;
    this._hasActiveXrayVisuals = false;
    this._hasActiveFlowOrbs = false;

    ctx.save();
    ctx.scale(this.dpr, this.dpr);

    // 1. Cached offscreen Milky Way sky / printed cream atlas backdrop
    if (this._bgCanvas) {
      ctx.drawImage(this._bgCanvas, 0, 0, w, h);
    }

    // 2. Realistic magnitude parallax starfield (dark scintillates; light crisp ink dots)
    drawParallaxStars(ctx, this._parallaxStars, theme, w, h, this.cam.x, this.cam.y, t, reduced);

    // 3. World-locked RA/Dec celestial graticule
    const layers = isGalaxy ? this._galaxyLayers() : null;
    if (this.atlas.overview) this.atlas.draw(ctx, this, isDark);
    else this._drawCelestialGraticule(ctx, pal, theme, w, h, layers);

    // Determine focus set (hover takes preview precedence; otherwise selected; otherwise search)
    const focusNode = focusId ? this.nodeById.get(focusId) : null;
    const focusNeighbors = paths?.nodes || (focusId ? this.adjacency.get(focusId) : null);
    const focusCoreNeighbors =
      !paths && focusId && isGalaxy && !this.onlyIssues
        ? this.coreAffinityAdjacency?.get(focusId) || null
        : null;
    const trace = this.selectedId === focusId ? this.atlas.trace : null;
    const evidence = paths?.raw && paths.current ? this.adjacency.get(paths.current) : null;
    const hasSearch = this.searchHits.size > 0;
    const illumination = hasSearch && !focusId ? this.traceLight : null;
    const searchElapsed = reduced || this.physicsPaused ? Infinity : now - this.searchStart;
    const scaleSqrt = Math.sqrt(clamp(this.cam.scale, 0.55, 1.5));
    const overview = !focusId && !hasSearch && !this.xrayMode;
    this._coreView = separateCore && isGalaxy ? { pal, isDark, scaleSqrt, focusId, hasSearch } : null;
    const zoom = this.cam.scale / Math.max(this.fitScale || 1, 0.01);
    const bounds = { left: ins.left, right: w - ins.right, top: ins.top + 10, bottom: h - ins.bottom };
    const area = Math.max(0, bounds.right - bounds.left) * Math.max(0, bounds.bottom - bounds.top);
    // The fitted view is a quiet map, even for small data sets that fit at high scale.
    const detail = smoothstep(1.1, 2.8, zoom);
    const coreIds = isGalaxy ? this.galaxyState?.core?.coreIds : null;
    const focusIsEntitySun = Boolean(
      isGalaxy && focusNode && focusNode.kind === "entity" && !coreIds?.has(focusNode.id)
    );
    const focusConvKey =
      isGalaxy && !paths && focusNode && this.visibleKinds.has("conversation")
        ? focusNode.kind === "conversation"
          ? focusNode.raw_id
          : focusNode.kind === "event"
            ? focusNode.meta?.conversation_key || null
            : null
        : null;
    const isInFocusConv = (node) =>
      Boolean(
        focusConvKey &&
          (node.id === `conversation:${focusConvKey}` ||
            (node.kind === "event" && node.meta?.conversation_key === focusConvKey))
      );
    const moonLod = smoothstep(1.2, 2.4, zoom);
    const moonDustBlend = smoothstep(1.65, 2.25, zoom);
    const focusLabels = this.atlas.focus && overview && this.autoFit;
    let labelBudget;
    if (isGalaxy) {
      if (overview) {
        labelBudget =
          clamp(Math.round(area / 46000), 10, 24) +
          Math.round((area / 32000) * smoothstep(1.35, 2.55, zoom));
      } else if (focusIsEntitySun) {
        labelBudget = clamp(Math.round(area / 55000), 8, 18);
      } else {
        labelBudget = clamp(Math.round(area / 85000), 4, 14);
      }
    } else {
      labelBudget = focusLabels ? clamp(Math.round(area / 95000), 2, 7) : overview
        ? Math.round(area / 52000 * detail)
        : clamp(Math.round(area / 90000), 3, 12);
    }
    // Keep even the smallest evidence dots legible in a phone-sized overview.
    const opticalScale = Math.max(Math.sqrt(clamp(0.51 / this.cam.scale, 1, 3)), 0.165 / this.cam.scale);

    const frameVisibleSessions = layers?.sessions ?? [];
    const frameVisibleKnowledgeCount = layers?.knowledgeCount ?? 0;
    this._frameVisibleSessions = frameVisibleSessions;
    this._frameHasVisibleSession = frameVisibleSessions.length > 0;
    this._frameVisibleKnowledgeCount = frameVisibleKnowledgeCount;
    this._frameHasVisibleKnowledge = frameVisibleKnowledgeCount > 0;

    // 4. Draw Semantic Nebulae, Constellation Lines & Binary Core in world space
    ctx.save();
    ctx.translate(this.cam.x, this.cam.y);
    ctx.scale(this.cam.scale, this.cam.scale);

    const { nebulaHeaders, sessionCaption } = isGalaxy
      ? this._drawSemanticNebulae(ctx, pal, isDark, zoom, focusId, hasSearch, scaleSqrt)
      : { nebulaHeaders: [], sessionCaption: null };

    const knowledgeRingVisual = isGalaxy
      ? this._drawKnowledgeAstrolabeRing(ctx, pal, isDark, zoom, focusId, hasSearch, scaleSqrt)
      : null;

    const edgeLabelsToDraw = [];
    const skipAllEdges =
      isGalaxy && !paths && !focusId && !this.hoveredEdge && !hasSearch && !this.xrayMode && !this.onlyIssues;
    const edgeCullPad = 140 / Math.max(0.08, this.cam.scale);
    const edgeViewBounds = {
      minX: -this.cam.x / this.cam.scale - edgeCullPad,
      maxX: (w - this.cam.x) / this.cam.scale + edgeCullPad,
      minY: -this.cam.y / this.cam.scale - edgeCullPad,
      maxY: (h - this.cam.y) / this.cam.scale + edgeCullPad,
    };
    let secondaryCoreRaysDrawn = 0;

    const renderEdges = skipAllEdges ? [] : this._renderEdges(focusId, focusConvKey, illumination);
    for (const e of renderEdges) {
      if (!this.isEdgeVisible(e)) continue;
      const src = e.srcNode;
      const dst = e.dstNode;
      const light = illumination?.links.get(e.id);
      const isSearchPath = this.searchPathEdges.has(e.id) || Boolean(light);
      const lightRamp = light ? smoothstep(light.delay, light.delay + 280, searchElapsed) : 1;

      // Binary Core edge decluttering & tidal gravitational ray ignition in Galaxy mode
      if (coreIds && (coreIds.has(e.source) || coreIds.has(e.target))) {
        const bothCore = coreIds.has(e.source) && coreIds.has(e.target);
        if (bothCore) continue;
        const coreEdgeActive =
          e.source === this.hoveredId ||
          e.target === this.hoveredId ||
          e.source === this.selectedId ||
          e.target === this.selectedId ||
          isSearchPath ||
          this.searchHits.has(e.source) ||
          this.searchHits.has(e.target);
        if (!coreEdgeActive) continue;
        const coreEnd = coreIds.has(e.source) ? src : dst;
        const starEnd = coreEnd === src ? dst : src;
        const isStarFocused =
          starEnd.id === this.hoveredId ||
          starEnd.id === this.selectedId ||
          Boolean(this.searchHits.has(starEnd.id));
        const isSecondaryCoreAffinity =
          e.kind === "core_affinity" &&
          !isStarFocused &&
          starEnd.kind !== "notebook" &&
          e.meta?.salience !== "primary";
        if (isSecondaryCoreAffinity && secondaryCoreRaysDrawn >= MAX_SECONDARY_CORE_RAYS) {
          continue;
        }
        const isBoiserCore = coreEnd.id === this.galaxyState?.core?.boiserNode?.id;
        const edgeBloom = Math.min(src.bloomAlpha ?? 1, dst.bloomAlpha ?? 1) * lightRamp;
        if (edgeBloom > 0.01) {
          if (separateCore) {
            this._overlayAccents.tidalEdges.push({
              edge: e, core: coreEnd, star: starEnd, gold: isBoiserCore, dark: isDark,
              scaleSqrt, alpha: edgeBloom, bounds: edgeViewBounds, secondary: isSecondaryCoreAffinity,
            });
            continue;
          }
          const drew = this._drawTidalCoreEdge(
            ctx,
            e,
            coreEnd,
            starEnd,
            isBoiserCore,
            isDark,
            scaleSqrt,
            edgeBloom,
            t,
            reduced,
            edgeViewBounds
          );
          if (drew && isSecondaryCoreAffinity) {
            secondaryCoreRaysDrawn += 1;
          }
        }
        continue;
      }

      // Zone K Outer Knowledge Ring provenance & entity filaments:
      // ZERO hairball in idle overview; illuminate graceful arcuate filaments on hover/selection/search!
      if (isZoneKEdge(e) || isKnowledgeNode(src) || isKnowledgeNode(dst)) {
        const kEdgeActive =
          e.source === this.hoveredId ||
          e.target === this.hoveredId ||
          e.source === this.selectedId ||
          e.target === this.selectedId ||
          e.id === this.hoveredEdge?.id ||
          isSearchPath ||
          this.searchHits.has(e.source) ||
          this.searchHits.has(e.target);
        if (!kEdgeActive) continue;
        const kEnd = isKnowledgeNode(src) ? src : dst;
        const innerEnd = kEnd === src ? dst : src;
        const edgeBloom = Math.min(src.bloomAlpha ?? 1, dst.bloomAlpha ?? 1);
        if (edgeBloom > 0.01) {
          this._drawKnowledgeProvenanceEdge(
            ctx,
            e,
            kEnd,
            innerEnd,
            isDark,
            scaleSqrt,
            edgeBloom,
            t,
            reduced
          );
        }
        continue;
      }

      const isThread = e.kind === "episode_thread";
      const isVersion = e.kind === "reply_version";
      const isTurn = e.kind === "next_turn" || e.kind === "conversation_start" || isVersion;
      const isDup = e.kind === "duplicate";
      const isSupersede = e.kind === "supersedes";
      const isProjection = e.kind === "projection";
      const isProjectedConv = Boolean(e.meta?.projected_conversation);
      const isFollowup = e.kind === "followup";
      const isConvOrThread = isTurn || isFollowup || isThread;
      const isHoveredEdge = e.id === this.hoveredEdge?.id;
      const isFocusEdge = paths
        ? paths.raw
          ? (isTurn && paths.nodes.has(e.source) && paths.nodes.has(e.target)) ||
            ((this.atlas.enabled || isGalaxy) && e.kind === "evidence" && paths.current === e.target) ||
            (isGalaxy && isProjectedConv && (e.target === this.selectedId || e.source === this.selectedId || paths.nodes.has(e.target)))
          : isThread && this.visibleThreadIds(e).some(id => paths.ids.has(id))
        : (focusId !== null && (e.source === focusId || e.target === focusId)) ||
          (isTurn && trace?.has(e.source) && trace.has(e.target)) ||
          (isTurn && focusConvKey !== null && (e.meta?.conversation_key === focusConvKey || (isInFocusConv(src) && isInFocusConv(dst))));
      if (paths?.exclusive && (isThread || isTurn) && !isFocusEdge) continue;
      if (paths?.raw && e.kind === "followup") continue;
      if (this.atlas.overview && src.topicHome !== dst.topicHome &&
          !isFocusEdge && !isSearchPath && !isDup) continue;

      const isConvFocused = isFocusEdge || isSearchPath || isHoveredEdge;

      if (isGalaxy) {
        const activeSearchEdge =
          isSearchPath ||
          (hasSearch && this.searchHits.has(e.source) && this.searchHits.has(e.target));
        const activeXrayDup = isDup && (this.xrayMode || this.onlyIssues);
        if (!isFocusEdge && !isHoveredEdge && !activeSearchEdge && !activeXrayDup) {
          continue;
        }
      } else if (
        this.cam.scale < 0.5 &&
        !isFocusEdge &&
        !isSearchPath &&
        (e.kind === "tag_affinity" || e.kind === "evidence")
      ) {
        continue;
      }

      const edgeBloom = Math.min(src.bloomAlpha ?? 1, dst.bloomAlpha ?? 1) * lightRamp;
      if (edgeBloom <= 0.01) continue;

      const dx = dst.x - src.x;
      const dy = dst.y - src.y;
      const dist = Math.hypot(dx, dy) || 1;

      if (isDup && (this.xrayMode || this.onlyIssues)) {
        this._hasActiveXrayVisuals = true;
      }

      let alpha = 1.0;
      if (focusId !== null) {
        alpha = isFocusEdge ? 0.80 : isDup && this.xrayMode ? 0.45 : 0.06;
      } else if (hasSearch) {
        const bothHit = this.searchHits.has(e.source) || this.searchHits.has(e.target);
        alpha = isSearchPath ? 0.98 : bothHit ? 0.42 : isDup && this.xrayMode ? 0.55 : 0.11;
      } else if (this.xrayMode) {
        alpha = isDup ? 0.98 : e.kind === "fact_link" ? 0.45 : 0.16;
      }
      alpha *= edgeBloom;
      if (light && !this.searchPathEdges.has(e.id)) alpha *= .73;
      if (this.flight) alpha *= .32 + .68 * smoothstep(300, 640, now - this.flight.start);
      if (
        overview &&
        this.hoveredNebula &&
        (!this._nodeMatchesNebula(src, this.hoveredNebula) || !this._nodeMatchesNebula(dst, this.hoveredNebula))
      ) {
        alpha *= 0.18;
      }

      if (!isGalaxy && overview && !isSupersede && !isDup && !isThread) {
        const fade = smoothstep(125, 425, dist);
        const degree = Math.max(12, src.degree || 0, dst.degree || 0);
        alpha *= (0.92 + 0.08 * detail) * (1 - fade * (0.97 - 0.35 * detail)) * Math.sqrt(12 / degree);
      }
      const isWarpArc = isGalaxy && isConvOrThread && isConvFocused;
      if (isFocusEdge && this.selectedId === focusId && this.camAnim && !reduced && !isDup && !isSearchPath && !isWarpArc) {
        const progress = (now - this.camAnim.startTime) / this.camAnim.duration;
        const delay = 0.24 * e.idSeed;
        alpha *= 0.23 + 0.77 * smoothstep(delay, delay + 0.6, progress);
      }
      const mx = (src.x + dst.x) / 2;
      const my = (src.y + dst.y) / 2;

      // Crisp straight constellation lines for normal edges; graceful Celestial Warp-Route Arcs on focus
      let bend;
      let curveDir = e.curveSign || 1;
      if (isWarpArc) {
        const coreExcl = this.galaxyState?.core?.exclusionRadius || 220;
        const maxWarpBend = Math.max(180, (this.chartRadius || 1200) * 0.36);
        const tNear = clamp(-(src.x * dx + src.y * dy) / Math.max(dist * dist, 1), 0, 1);
        const nearX = src.x + dx * tNear;
        const nearY = src.y + dy * tNear;
        const nearDist = Math.hypot(nearX, nearY);
        const refX = nearDist > 1e-3 ? nearX : mx;
        const refY = nearDist > 1e-3 ? nearY : my;
        const cross = refX * (-dy) + refY * dx;
        bend = clamp(dist * 0.24, 18, maxWarpBend);
        if (coreIds?.size && nearDist < coreExcl * 1.2 && dist > coreExcl) {
          bend = Math.min(
            Math.max(maxWarpBend, coreExcl * 2.4),
            Math.max(bend, (coreExcl * 1.28 - nearDist) * 2.15)
          );
        }
        curveDir = Math.abs(cross) > 1e-3 ? (cross > 0 ? 1 : -1) : (e.curveSign || 1);
      } else {
        bend = isThread && !e.directed ? Math.min(24, dist * 0.14) : isDup
          ? Math.min(68, dist * 0.24)
          : isProjection
            ? Math.min(44, dist * 0.16)
            : isProjectedConv && isGalaxy
              ? Math.min(34, dist * 0.14)
              : isSupersede
                ? Math.min(18, dist * 0.08)
                : 0;
      }
      const nx = (-dy / dist) * bend * curveDir;
      const ny = (dx / dist) * bend * curveDir;
      const cx = mx + nx;
      const cy = my + ny;

      // Leave a clean gap near each star so constellation lines never pierce the star core
      const srcVisR = src.visualRadius || 4.5;
      const dstVisR = dst.visualRadius || 4.5;
      const gapPad = isDark ? 5.2 : 4.6;
      const srcGap = srcVisR * (src.kind === "episode" || src.kind === "session" ? 1.8 : 1.25) + gapPad;
      const dstGap = dstVisR * (dst.kind === "episode" || dst.kind === "session" ? 1.8 : 1.25) + gapPad;
      const t0 = clamp(srcGap / Math.max(dist, 1), 0, 0.38);
      const t1 = clamp(1 - dstGap / Math.max(dist, 1), 0.62, 1);
      if (t1 <= t0 + 0.04) continue;
      const seg = subdivideQuad(src.x, src.y, cx, cy, dst.x, dst.y, t0, t1);

      // Uniform desaturated Stellarium blue-grey / archival ink; functional colors preserved
      let stroke = pal.edgeBase;
      let arrowColor = pal.edgeBase;
      let lw = 0.95;
      let dash = null;

      if (isWarpArc) {
        if (isSearchPath) {
          stroke = arrowColor = pal.edgeSearchPath;
        } else if (isVersion) {
          stroke = arrowColor = isDark ? "#7dd3fc" : "#0f766e";
          if (!e.directed) dash = [2 / this.cam.scale, 3 / this.cam.scale];
        } else if (isFollowup && e.meta?.archived) {
          stroke = arrowColor = isDark ? "#efc084" : "#976221";
          dash = [5 / this.cam.scale, 4 / this.cam.scale];
        } else if (isThread && !e.directed) {
          stroke = arrowColor = isDark ? "#f1bf80" : "#915915";
          dash = [5 / this.cam.scale, 4 / this.cam.scale];
        } else if (isDark) {
          const warpGrad = ctx.createLinearGradient(seg.x0, seg.y0, seg.x1, seg.y1);
          warpGrad.addColorStop(0, "#5eead4");
          warpGrad.addColorStop(1, "#38bdf8");
          stroke = warpGrad;
          arrowColor = "#38bdf8";
        } else {
          stroke = arrowColor = "#0f766e";
        }
        if (!e.directed && !dash) dash = [3.5 / this.cam.scale, 3 / this.cam.scale];
        alpha = (isHoveredEdge ? 1.0 : 0.94) * edgeBloom;
        if (isFocusEdge && this.selectedId === focusId && this.camAnim && !reduced && !isSearchPath) {
          const progress = (now - this.camAnim.startTime) / this.camAnim.duration;
          const delay = 0.24 * e.idSeed;
          alpha *= 0.23 + 0.77 * smoothstep(delay, delay + 0.6, progress);
        }
        lw = (isHoveredEdge ? 2.4 : 1.95) * scaleSqrt / this.cam.scale;
        this.threadLines.push({ edge: e, seg });
      } else if (isTurn && !isSearchPath) {
        const hovered = isHoveredEdge;
        stroke = arrowColor = isVersion ? pal.edgeEvidence : isDark ? "#76dfce" : "#09695e";
        if (!e.directed) dash = [(isVersion ? 1.5 : 3) / this.cam.scale, 3 / this.cam.scale];
        if (hovered) alpha = 1;
        else if (isFocusEdge) alpha = 0.95;
        else alpha *= overview ? 0.48 : 0.68;
        lw = (hovered ? 2.2 : isFocusEdge ? 1.8 : 0.68) * scaleSqrt / this.cam.scale;
        if (isFocusEdge || (overview && zoom > 1.6)) this.threadLines.push({ edge: e, seg });
      } else if (isThread) {
        const hovered = isHoveredEdge;
        stroke = arrowColor = e.directed
          ? (isDark ? "#82cdff" : "#17648f") : (isDark ? "#f1bf80" : "#915915");
        alpha = hovered ? 1 : isFocusEdge ? alpha * 1.2 : overview ? 0.29 * edgeBloom : alpha;
        lw = (hovered ? 2.8 : isFocusEdge ? 2.05 : 0.85) * scaleSqrt / this.cam.scale;
        if (!e.directed) dash = [5 / this.cam.scale, 4 / this.cam.scale];
        if (isFocusEdge || overview || hovered) this.threadLines.push({ edge: e, seg });
      } else if (isFollowup) {
        stroke = arrowColor = e.meta?.archived
          ? (isDark ? "#efc084" : "#976221")
          : (isDark ? "#88d7cf" : "#126b70");
        lw = isFocusEdge ? 2.1 : 1.35;
        if (e.meta?.archived) dash = [5, 4];
      } else if (isSearchPath) {
        stroke = pal.edgeSearchPath;
        arrowColor = pal.edgeSearchPath;
        lw = 1.75;
      } else if (isDup) {
        stroke = pal.edgeDuplicate;
        arrowColor = pal.edgeDuplicate;
        lw = 1.95;
        dash = [6, 4];
      } else if (isProjection) {
        stroke = pal.edgeProjection;
        arrowColor = pal.edgeProjection;
        lw = isFocusEdge ? 1.7 : 1.3;
        dash = [5, 4];
      } else if (isSupersede) {
        stroke = pal.edgeSupersedes;
        arrowColor = pal.edgeSupersedes;
        lw = isFocusEdge ? 1.55 : 1.25;
        dash = [5, 4];
      } else if (isProjectedConv && isGalaxy && (isFocusEdge || isHoveredEdge)) {
        stroke = arrowColor = isDark ? "rgba(118, 223, 206, 0.86)" : "rgba(9, 105, 94, 0.84)";
        lw = isHoveredEdge ? 1.8 : 1.38;
        dash = [3.5, 4];
        alpha = (isHoveredEdge ? 0.98 : 0.88) * edgeBloom;
      } else if (isFocusEdge) {
        stroke = pal.edgeFocus;
        arrowColor = pal.edgeFocus;
        lw = e.kind === "fact_link" ? 1.45 : e.kind === "has_entity" ? 1.25 : 1.1;
        if (e.kind === "evidence") dash = [2.5, 4];
        else if (e.kind === "tag_affinity") dash = [1.8, 4.5];
      } else if (e.kind === "fact_link") {
        stroke = pal.edgeFactLink;
        arrowColor = pal.edgeFactLink;
        lw = 1.05;
      } else if (e.kind === "has_entity") {
        stroke = pal.edgeEntity;
        arrowColor = pal.edgeEntity;
        lw = 0.85;
      } else if (e.kind === "evidence") {
        stroke = pal.edgeEvidence;
        arrowColor = pal.edgeEvidence;
        lw = 0.80;
        dash = [2, 4];
      } else if (e.kind === "tag_affinity") {
        stroke = pal.edgeTag;
        arrowColor = pal.edgeTag;
        lw = 0.72;
        dash = [1.5, 5];
      }

      if (paths?.raw && paths.current && isTurn) {
        const selectedTurn = e.source === paths.current || e.target === paths.current;
        if (!selectedTurn) alpha *= .38;
        else lw *= 1.24;
      }
      const scaledLw = lw / scaleSqrt;

      ctx.save();
      ctx.strokeStyle = stroke;
      if (dash) {
        ctx.setLineDash(dash);
        if (isDup && !reduced) ctx.lineDashOffset = -t * 22;
      }

      // Subtle soft aurora/cyan glow on active search paths and focused Celestial Warp-Route Arcs in dark mode
      if ((isSearchPath || isWarpArc) && isDark) {
        ctx.save();
        ctx.globalAlpha = alpha * (isSearchPath ? 0.24 : 0.22);
        ctx.lineWidth = scaledLw * (isSearchPath ? 2.4 : 2.8);
        ctx.beginPath();
        ctx.moveTo(seg.x0, seg.y0);
        ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
        ctx.stroke();
        ctx.restore();
      }

      ctx.globalAlpha = alpha;
      ctx.lineWidth = scaledLw;
      ctx.beginPath();
      ctx.moveTo(seg.x0, seg.y0);
      ctx.quadraticCurveTo(seg.cx, seg.cy, seg.x1, seg.y1);
      ctx.stroke();

      // Delicate arrowhead for directed functional / focused links
      if (e.directed && (isFocusEdge || isSearchPath || isDup || isSupersede || (isFollowup && !isGalaxy) || e.kind === "fact_link")) {
        const pt = { x: seg.x1, y: seg.y1 };
        const ang = quadTangentAngle(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 1);
        const arrSize = isWarpArc
          ? Math.min(7.0 / this.cam.scale, dist * 0.38)
          : isThread || isTurn
            ? 6 / this.cam.scale
            : (isDup || isSearchPath ? 6.5 : 5.0) / Math.sqrt(clamp(this.cam.scale, 0.65, 1.4));
        ctx.setLineDash([]);
        ctx.fillStyle = arrowColor;
        ctx.beginPath();
        ctx.moveTo(pt.x, pt.y);
        ctx.lineTo(pt.x - arrSize * Math.cos(ang - 0.38), pt.y - arrSize * Math.sin(ang - 0.38));
        ctx.lineTo(pt.x - arrSize * Math.cos(ang + 0.38), pt.y - arrSize * Math.sin(ang + 0.38));
        ctx.closePath();
        ctx.fill();
      }

      // Faint meteor streaks along Search Path only (queued to overlay layer; disabled in reduced motion)
      if (!reduced && !this.physicsPaused && isSearchPath && alpha > 0.35) {
        this._hasActiveFlowOrbs = true;
        this._queueOverlayAccent("searchStreaks", {
          x0: seg.x0,
          y0: seg.y0,
          cx: seg.cx,
          cy: seg.cy,
          x1: seg.x1,
          y1: seg.y1,
          delay: light?.delay || 0,
          reverse: Boolean(light?.reverse),
          alpha,
          streakColor: isDark ? "#7dd3fc" : "#0284c7",
          headColor: isDark ? "#f0f9ff" : "#0369a1",
          lineWidth: (isDark ? 2.1 : 1.9) / scaleSqrt,
          headRadius: (isDark ? 1.9 : 1.7) / scaleSqrt,
          isDark,
        });
      }
      ctx.restore();

      // Queue edge labels
      const showRelation = (isFocusEdge && this.selectedId === focusId) || (overview && zoom > 1.5);
      const showLabel =
        isDup ||
        (isSearchPath && isFocusEdge) ||
        (isFocusEdge && isFollowup) ||
        (showRelation && e.kind === "fact_link" && (isFocusEdge || this.cam.scale >= 1.38)) ||
        (showRelation && isSupersede && (isFocusEdge || this.cam.scale >= 1.25));
      if (showLabel && e.relation) {
        const mid = quadPoint(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 0.5);
        const angle = quadTangentAngle(seg.x0, seg.y0, seg.cx, seg.cy, seg.x1, seg.y1, 0.5);
        edgeLabelsToDraw.push({
          edge: e,
          wx: mid.x,
          wy: mid.y,
          angle,
          isDup,
          isSearchPath,
          isSupersede,
          alpha,
        });
      }
    }

    // 4b. Draw Binary Supermassive Black Hole Centerpiece in world space
    const coreStarplates = isGalaxy && !separateCore
      ? this._drawBinaryBlackHoleCore(ctx, pal, isDark, this._coreClock || 0, reduced, scaleSqrt, focusId, hasSearch, this.clock || 0)
      : [];

    // 5. Draw Nodes as Magnitude-Sized Spectral Stars in world space
    const alphaLerpK = 1 - Math.exp(-14 * dt);
    const scaleLerpK = 1 - Math.exp(-14 * dt);
    const labelLerpK = 1 - Math.exp(-12 * dt);
    const labelCandidates = [];
    // Flat triples avoid allocating a point and a circle per visible star.
    const starBounds = [];
    const quietGalaxy = layers && overview && !paths && !trace;
    const cullPad = 110 / Math.max(0.08, this.cam.scale);
    const wMinX = -this.cam.x / this.cam.scale - cullPad;
    const wMaxX = (w - this.cam.x) / this.cam.scale + cullPad;
    const wMinY = -this.cam.y / this.cam.scale - cullPad;
    const wMaxY = (h - this.cam.y) / this.cam.scale + cullPad;
    const ringLw = 1.35 / Math.sqrt(clamp(this.cam.scale, 0.6, 1.6));
    const sunBoost = 1 + 0.22 * (1 - smoothstep(1.0, 1.9, zoom));

    for (const star of layers?.stars ?? this.nodes) {
      const n = layers ? star.node : star;
      const temporal = layers ? star.temporal : this.isNodeInLayer(n) && this.getNodeTemporalState(n);
      if (!temporal?.visible) {
        n.labelAlpha = 0;
        continue;
      }

      const isCoreNode = layers && star.core;
      const searchHit = hasSearch ? this.searchHits.get(n.id) : undefined;
      const litAt = illumination?.nodes.get(n.id);
      const isHovered = this.hoveredId === n.id;
      const isSelected = this.selectedId === n.id || paths?.current === n.id;
      const isNeighbor = !quietGalaxy && Boolean(
        focusNeighbors?.has(n.id) ||
          focusCoreNeighbors?.has(n.id) ||
          trace?.has(n.id) ||
          isInFocusConv(n) ||
          ((this.atlas.enabled || isGalaxy) && n.kind === "fact" && evidence?.has(n.id)) ||
          (isGalaxy && paths?.raw && this.selectedId && n.kind === "fact" && this.adjacency?.get(this.selectedId)?.has(n.id))
      );
      const hasIssues = Boolean(n.issues && n.issues.length > 0);
      const spriteKind = starKind(n, this.domainView);
      const highlighted = this._previewKind === spriteKind && !isCoreNode;
      const isUnfocusedGalaxyMoon =
        isGalaxy &&
        n.galaxyRole === "moon" &&
        !highlighted &&
        !isHovered &&
        !isSelected &&
        !isNeighbor &&
        !searchHit && litAt == null &&
        !(this.xrayMode && hasIssues);

      let targetAlpha = 1.0;
      if (focusId !== null) {
        targetAlpha = isHovered || isSelected || isNeighbor ? 1.0 : 0.12;
      } else if (hasSearch) {
        targetAlpha = litAt != null ? .2 + .8 * smoothstep(litAt, litAt + 220, searchElapsed)
          : searchHit ? 1 : .17;
      } else if (this.xrayMode) {
        targetAlpha = hasIssues ? 1.0 : 0.30;
      } else if (isGalaxy && this.hoveredNebula && !isCoreNode) {
        targetAlpha = this._nodeMatchesNebula(n, this.hoveredNebula) ? 1 : 0.18;
      } else if (isDark && isGalaxy && !isCoreNode && n.kind !== "entity") {
        targetAlpha = .84 + .16 * n.activity;
      }
      if (temporal.supersededGhost && !isHovered && !isSelected && !searchHit) {
        targetAlpha *= 0.52;
      }
      if (this._previewKind && !isCoreNode && !isHovered && !isSelected) {
        targetAlpha = highlighted ? 1 : targetAlpha * 0.13;
      }
      const targetScale = isHovered ? 1.18 : isSelected ? 1.12 : highlighted ? 1.42 : 1.0;

      // World-space viewport culling: snap & skip off-screen non-priority stars before sprite/twinkle work
      if (
        !isCoreNode &&
        !isSelected &&
        !isHovered &&
        !searchHit &&
        (n.x < wMinX || n.x > wMaxX || n.y < wMinY || n.y > wMaxY)
      ) {
        n.renderAlpha = targetAlpha;
        n.renderScale = targetScale;
        n.labelAlpha = 0;
        continue;
      }

      if (reduced) {
        n.renderAlpha = targetAlpha;
      } else if (Math.abs(targetAlpha - n.renderAlpha) < 0.005) {
        n.renderAlpha = targetAlpha;
      } else {
        n.renderAlpha += (targetAlpha - n.renderAlpha) * alphaLerpK;
        this._lerpsActive = true;
      }

      if (reduced) {
        n.renderScale = targetScale;
      } else if (Math.abs(targetScale - n.renderScale) < 0.003) {
        n.renderScale = targetScale;
      } else {
        n.renderScale += (targetScale - n.renderScale) * scaleLerpK;
        this._lerpsActive = true;
      }

      // Binary core nodes and their names have their own rendering pass.
      if (isCoreNode) {
        n.labelAlpha = 0;
        continue;
      }

      const bloomA = n.bloomAlpha ?? 1;
      const bloomS = n._bloomScale ?? 1;
      const alpha = n.renderAlpha * bloomA;
      const isSelfPublicLens = n.kind === "self_fact" && nodeHasPublicLens(n);
      const isWorldLensSelfStar = isSelfPublicLens && this.domainView === "world";
      const style = pal.kinds[spriteKind] || pal.kinds[n.kind] || pal.kinds.fact;
      const emphasis = !isGalaxy && n.orbit === 0 && n.isHub && n.magBucket === 0 ? 1 + 0.48 * (1 - detail) : 1;
      const sunMacroBoost = isGalaxy && n.galaxyRole === "sun" ? sunBoost : 1;
      const moonSizeLod = isGalaxy && n.galaxyRole === "moon" ? 0.84 + 0.16 * moonLod : 1;
      const lift = isGalaxy && overview ? 1 + .17 * n.activity : 1;
      const vr = (n.visualRadius || 4.5) * n.renderScale * bloomS * opticalScale * emphasis * sunMacroBoost * moonSizeLod * lift;
      const useMoonDust = isUnfocusedGalaxyMoon && zoom < 2.25;
      const canScintillate = isDark && !reduced && !temporal.supersededGhost;

      if (alpha > 0.005) {
        // The enclosing world transform already saves the canvas state. Each
        // body writes its own alpha / fill; only special markers need a stack.
        // Soft optical lift halo under selected or hovered star in dark planetarium mode ONLY
        if (isDark && (isSelected || isHovered)) {
          const halo = this._getHaloSprite(theme, spriteKind);
          const haloHalf = vr * HALO_DRAW_RATIO * (isSelected ? 1.25 : 1.05);
          ctx.save();
          ctx.globalAlpha = alpha * (isSelected ? 0.58 : 0.38);
          ctx.drawImage(halo, n.x - haloHalf, n.y - haloHalf, haloHalf * 2, haloHalf * 2);
          ctx.restore();
        }

        // Main star body, pinpoint star-dust LOD moon, or Superseded Ghost
        if (temporal.supersededGhost) {
          ctx.globalAlpha = alpha;
          this._drawGhostNode(ctx, n, Math.max(vr, 4.8), pal, isDark);
        } else if (useMoonDust) {
          const inflowBoost =
            n._inflowU !== null && n._inflowU !== undefined ? 1 - n._inflowU : 0;
          const dustR = Math.max(1.05, vr * 0.45) * (1 + 0.35 * inflowBoost);
          const dustBaseA =
            (n.kind === "conversation"
              ? (isDark ? 0.24 : 0.26)
              : (isDark ? 0.16 : 0.18)) +
            0.24 * inflowBoost;
          const dustAlpha = alpha * dustBaseA;

          // Far-View Star-Dust Sparse Wink: ~13.5% deterministic slow variable dust stars
          let finalDustAlpha = dustAlpha;
          let finalDustR = dustR;
          if (canScintillate && (n.idSeed ?? 1) < 0.135) {
            const p1 = n.twinklePhase || 0;
            const slowWave =
              0.5 + 0.5 * Math.sin(t * (0.55 + ((n.idSeed || 0) / 0.135) * 0.75) + p1 * 2.3);
            const wink = slowWave * slowWave * slowWave;
            finalDustAlpha = Math.min(alpha * 0.44, dustAlpha * (0.72 + 1.55 * wink));
            if (wink > 0.72) {
              finalDustR = dustR * (1 + 0.22 * wink);
            }
          }

          if (moonDustBlend < 0.08) {
            ctx.fillStyle = style.fill;
            ctx.globalAlpha = finalDustAlpha;
            ctx.beginPath();
            ctx.arc(n.x, n.y, finalDustR, 0, Math.PI * 2);
            ctx.fill();
          } else {
            const dotA = finalDustAlpha * (1 - moonDustBlend);
            if (dotA > 0.004) {
              ctx.fillStyle = style.fill;
              ctx.globalAlpha = dotA;
              ctx.beginPath();
              ctx.arc(n.x, n.y, finalDustR, 0, Math.PI * 2);
              ctx.fill();
            }
            const spriteA = alpha * moonDustBlend;
            if (spriteA > 0.005) {
              const sprite = star.sprite ??= this.getNodeSprite(theme, n.kind, n.magBucket ?? 2, "normal");
              const drawHalf = vr * SPRITE_DRAW_RATIO;
              let tw = 0.5;
              if (canScintillate) {
                const w1 = n.twinkleSpeed || 1.35;
                const p1 = n.twinklePhase || 0;
                const rawWave =
                  0.64 * Math.sin(t * w1 + p1) +
                  0.36 * Math.sin(t * (w1 * 1.73 + 0.31) + p1 * 1.9 + 1.7);
                tw = 0.5 + 0.5 * rawWave;
              }
              ctx.globalAlpha = canScintillate ? spriteA * (0.89 + 0.11 * tw) : spriteA;
              ctx.drawImage(sprite, n.x - drawHalf, n.y - drawHalf, drawHalf * 2, drawHalf * 2);
              if (canScintillate && (n.magBucket ?? 2) <= 2) {
                const pinR = Math.max(0.85, vr * (0.31 + tw * 0.13));
                ctx.fillStyle = "#ffffff";
                ctx.globalAlpha = spriteA * (0.20 + tw * 0.40);
                ctx.beginPath();
                ctx.arc(n.x, n.y, pinR, 0, Math.PI * 2);
                ctx.fill();
              }
            }
          }
        } else {
          const variant = searchHit
            ? "search"
            : (this.xrayMode || this.onlyIssues) && hasIssues
              ? "xray"
              : "normal";
          const magBucket = n.magBucket ?? 2;
          const sprite = layers && variant === "normal"
            ? (star.sprite ??= this.getNodeSprite(theme, spriteKind, magBucket, variant))
            : this.getNodeSprite(theme, spriteKind, magBucket, variant);
          const isSunOrBright = n.galaxyRole === "sun" || magBucket <= 1;
          const isPlanetOrCorona =
            n.kind === "fact" ||
            n.kind === "self_fact" ||
            n.kind === "notebook" ||
            n.kind === "note" ||
            n.galaxyRole === "corona";

          let tw = 0.5;
          let spriteAlpha = alpha;
          let drawHalf = vr * SPRITE_DRAW_RATIO;
          if (canScintillate) {
            const w1 = n.twinkleSpeed || 1.35;
            const p1 = n.twinklePhase || 0;
            const rawWave =
              0.64 * Math.sin(t * w1 + p1) +
              0.36 * Math.sin(t * (w1 * 1.73 + 0.31) + p1 * 1.9 + 1.7);
            tw = 0.5 + 0.5 * rawWave;
            if (isSunOrBright) {
              spriteAlpha = alpha * (0.87 + 0.13 * tw);
              drawHalf *= 1 + (tw - 0.5) * 0.065;
            } else if (isPlanetOrCorona) {
              spriteAlpha = alpha * (0.89 + 0.11 * tw);
            } else {
              spriteAlpha = alpha * (0.90 + 0.10 * tw);
            }
          }

          ctx.globalAlpha = spriteAlpha;
          ctx.drawImage(sprite, n.x - drawHalf, n.y - drawHalf, drawHalf * 2, drawHalf * 2);
          drawStarMarker(ctx, n, vr, scaleSqrt, alpha, pal, style, isDark, isSelfPublicLens && !isWorldLensSelfStar);

          // Restrained Observatory Micro-Scintillation glints (dark mode only; off under reduced motion & light theme)
          if (canScintillate) {
            if (isSunOrBright) {
              if (n.isNebulaLandmark || magBucket === 0) {
                const arm = vr * (1.85 + 0.55 * tw);
                const halfW = Math.max(0.38 / scaleSqrt, vr * 0.11);
                ctx.fillStyle = "#f8fbff";
                ctx.globalAlpha = alpha * (0.14 + 0.24 * tw * tw);
                ctx.beginPath();
                ctx.moveTo(n.x - arm, n.y);
                ctx.lineTo(n.x, n.y - halfW);
                ctx.lineTo(n.x + arm, n.y);
                ctx.lineTo(n.x, n.y + halfW);
                ctx.closePath();
                ctx.moveTo(n.x, n.y - arm);
                ctx.lineTo(n.x + halfW, n.y);
                ctx.lineTo(n.x, n.y + arm);
                ctx.lineTo(n.x - halfW, n.y);
                ctx.closePath();
                ctx.fill();
              }
              const pinR = Math.max(0.95, vr * (0.34 + tw * 0.14));
              ctx.fillStyle = "#ffffff";
              ctx.globalAlpha = alpha * (0.24 + tw * 0.46);
              ctx.beginPath();
              ctx.arc(n.x, n.y, pinR, 0, Math.PI * 2);
              ctx.fill();
            } else if (magBucket <= 2) {
              const pinR = Math.max(0.85, vr * (0.31 + tw * 0.13));
              ctx.fillStyle = "#ffffff";
              ctx.globalAlpha = alpha * (0.20 + tw * 0.40);
              ctx.beginPath();
              ctx.arc(n.x, n.y, pinR, 0, Math.PI * 2);
              ctx.fill();
            }
          }
        }

        // Diagnostic & temporal rings (Search reticle & X-Ray pulse queued to overlay; Historical static ring on base)
        const reticleR = Math.max(vr * 2.0 + 6.5, 13.5 / scaleSqrt);
        if (searchHit) {
          this._queueOverlayAccent("searchReticles", {
            x: n.x,
            y: n.y,
            radius: reticleR,
            color: pal.searchRing,
            lineWidth: ringLw * 1.1,
            alpha,
            rank: searchHit.rank,
          });
        } else if ((this.xrayMode || this.onlyIssues) && hasIssues) {
          this._hasActiveXrayVisuals = true;
          const isCrit = n.issues.some((x) => x.severity === "critical");
          this._queueOverlayAccent("xrayRings", {
            x: n.x,
            y: n.y,
            radius: Math.max(vr + 5.5, 10.5),
            color: isCrit ? pal.xrayCrit : pal.xrayWarn,
            lineWidth: 1.85 / scaleSqrt,
            alpha,
            seed: n.idSeed || 0,
          });
        } else if (temporal.historicalActive) {
          ctx.save();
          ctx.globalAlpha = alpha;
          ctx.strokeStyle = pal.historicalRing;
          ctx.lineWidth = 1.65 / scaleSqrt;
          ctx.beginPath();
          ctx.arc(n.x, n.y, Math.max(vr + 5.0, 9.5), 0, Math.PI * 2);
          ctx.stroke();
          ctx.restore();
        }

        // Planetarium / Atlas Target Reticle for Selected or Hovered star (queued to overlay)
        if (isSelected) {
          const selColor = n.kind === "entity" ? pal.selectEntityReticle : pal.selectReticle;
          this._queueOverlayAccent("reticles", {
            x: n.x,
            y: n.y,
            radius: reticleR,
            color: selColor,
            lineWidth: ringLw * 1.05,
            alpha,
            isPrimary: true,
          });
        } else if (isHovered) {
          this._queueOverlayAccent("reticles", {
            x: n.x,
            y: n.y,
            radius: reticleR * 0.92,
            color: pal.hoverReticle,
            lineWidth: ringLw * 0.9,
            alpha,
            isPrimary: false,
          });
        }

        // User double-click pinned position tiny diamond marker
        if (n.pinnedPos) {
          const px = n.x - vr - 4.5;
          const py = n.y - vr - 4.5;
          const d = 2.6;
          ctx.save();
          ctx.globalAlpha = alpha;
          ctx.fillStyle = isDark ? "#fb7185" : "#be123c";
          ctx.beginPath();
          ctx.moveTo(px, py - d);
          ctx.lineTo(px + d, py);
          ctx.lineTo(px, py + d);
          ctx.lineTo(px - d, py);
          ctx.closePath();
          ctx.fill();
          ctx.restore();
        }
      }

      // Reserve the bright points before deciding which names fit around them.
      const sr = vr * this.cam.scale;
      const effectiveVisualAlpha = useMoonDust ? alpha * moonDustBlend : alpha;
      if (effectiveVisualAlpha > 0.5 && labelBudget > 0 && (!focusLabels || (n.isHub && n.magBucket <= 1))) {
        const sx = n.x * this.cam.scale + this.cam.x;
        const sy = n.y * this.cam.scale + this.cam.y;
        if (sx >= 0 && sx <= w && sy >= 0 && sy <= h) starBounds.push(sx, sy, sr + 3);
      }
      // Idle event dust never requests a label below 2.45x. A fading label
      // must still reach the regular placement/animation pass.
      if (useMoonDust && n.kind === "event" && n.labelAlpha <= 0.015) {
        n.labelAlpha = 0;
        continue;
      }
      const isKnowledge = isKnowledgeNode(n);
      const isImportant =
        n.kind === "entity" ||
        n.pinned ||
        n.meta?.pinned ||
        isKnowledge ||
        n.kind === "episode" || n.kind === "conversation" ||
        (n.kind === "fact" && (n.heat >= 5 || n.degree >= 3)) ||
        (this.xrayMode && hasIssues);
      const priority = isHovered || isSelected || Boolean(searchHit);
      const isGalaxySun = isGalaxy && (n.galaxyRole === "sun" || n.kind === "entity");
      const isGalaxyConversation = isGalaxy && n.kind === "conversation";
      const isGalaxyMoon = isGalaxy && !isGalaxyConversation && (n.galaxyRole === "moon" || n.kind === "event");
      const isGalaxyPlanet = isGalaxy && !isGalaxySun && !isGalaxyMoon && !isGalaxyConversation && !isKnowledge;
      const convTurns = isGalaxyConversation ? Number(n.meta?.turn_count || 1) : 0;
      const nodeDeg = Number(n.degree || 0);
      const isSunLandmark =
        isGalaxySun &&
        (n.isNebulaLandmark === true || (n.isNebulaLandmark === undefined && nodeDeg >= 5));
      const sunWantsOverviewLabel =
        isGalaxySun &&
        ((isSunLandmark && (!this.externalLabels || zoom >= 1.35)) || (zoom >= 1.60 && nodeDeg >= 2) || zoom >= 2.10);
      const planetWantsOverviewLabel =
        isGalaxyPlanet &&
        ((n.kind === "self_fact" && (this.domainView === "self" || this.domainView === "world") && zoom >= 1.35) ||
          (this.externalLabels ? zoom >= 2.1 || (zoom >= 1.8 && (n.heat >= 4 || nodeDeg >= 4 || n.pinned)) :
            zoom >= 1.65 ||
            (zoom >= 1.38 && (Number(n.heat || 0) >= 4 || nodeDeg >= 4)) ||
            (n.galaxyRole === "corona" && n.pinned && zoom >= 1.15)));
      const knowledgeWantsOverviewLabel =
        isGalaxy &&
        isKnowledge &&
        (Boolean(n.pinned || n.meta?.pinned) || zoom >= 1.15);
      const conversationWantsOverviewLabel =
        isGalaxyConversation &&
        (convTurns >= 4
          ? zoom >= (this.externalLabels ? 2.05 : 1.85)
          : convTurns >= 2
            ? zoom >= (this.externalLabels ? 2.30 : 2.10)
            : zoom >= (this.externalLabels ? 2.75 : 2.45));
      const moonWantsOverviewLabel = isGalaxyMoon && zoom >= (this.externalLabels ? 2.75 : 2.45);
      const wantsLabel = isGalaxy
        ? alpha > 0.16 && (
            priority ||
            (isNeighbor && (this.selectedId === focusId || focusIsEntitySun)) ||
            (this.xrayMode && hasIssues) ||
            (overview && labelBudget > 0 && (
              sunWantsOverviewLabel ||
              planetWantsOverviewLabel ||
              knowledgeWantsOverviewLabel ||
              conversationWantsOverviewLabel ||
              moonWantsOverviewLabel
            ))
          )
        : alpha > 0.18 && (
            priority ||
            (isNeighbor && this.selectedId === focusId) ||
            (this.xrayMode && hasIssues) ||
            (focusLabels && n.kind === "entity" && n.degree > 1 &&
              this.atlas.focus.highlights?.has(String(n.text || "").normalize("NFKC").trim().toLowerCase())) ||
            (overview && !this.autoFit && labelBudget > 0 && (isImportant || detail > 0.5))
          );
      if (!wantsLabel && n.labelAlpha <= 0.015) {
        n.labelAlpha = 0;
        continue;
      }

      const sc = this.worldToScreen(n.x, n.y);
      const onScreen = sc.x >= -140 && sc.x <= w + 140 && sc.y >= -70 && sc.y <= h + 70;
      if (!onScreen && n.labelAlpha === 0) continue;
      const segment = paths?.numbers.get(n.id);
      const worldLensSummary = isWorldLensSelfStar ? nodePublicSummary(n) : "";
      const displayName = segment
        ? `第 ${segment} ${paths.raw ? "轮" : "段"}`
        : worldLensSummary
          ? worldLensSummary
          : n.kind === "entity"
            ? String(n.label || "").replace(/^@/, "")
            : n.label;
      let labelTxt = shortLabel(displayName, priority ? 24 : 15);
      const fontSize = priority ? 13 : 12;
      const font = `${priority ? 500 : 400} ${fontSize}px ${FONT_SANS}`;
      const letterSpacing = "0px";
      const reticleScreenR = Math.max(vr * 2.0 + 6.5, 13.5 / scaleSqrt) * this.cam.scale;
      let gapX = sr + (n.kind === "entity" ? 9.5 : 6.5);
      let gapY = Math.max(4.0, sr * 0.48 + 3.0);
      if (isSelected || Boolean(searchHit)) {
        gapX = Math.max(gapX, reticleScreenR * 0.92 + 5);
        gapY = Math.max(gapY, reticleScreenR * 0.52 + 2);
      }
      if (priority) {
        const room = Math.max(bounds.right - sc.x, sc.x - bounds.left) - gapX - 4;
        labelTxt = fitName(labelTxt, Math.max(56, room), s => this._measureTextWidth(ctx, font, s, letterSpacing));
      }
      // Normal names use a single font. Remember the width alongside each
      // visible star so a dense view cannot thrash the shared text cache.
      // Selected names depend on the free space at this particular zoom.
      let tw;
      if (layers && !priority && star.labelText === labelTxt) {
        tw = star.labelWidth;
      } else {
        tw = this._measureTextWidth(ctx, font, labelTxt, letterSpacing);
        if (layers && !priority) {
          star.labelText = labelTxt;
          star.labelWidth = tw;
        }
      }
      const bh = fontSize + 3;
      const bw = tw + 4;

      // Leave space for the open details panel (fan outer-ring knowledge labels radially outward).
      const preferLeft = isKnowledge && Math.cos(n.ringAngle ?? Math.atan2(n.y, n.x)) < 0;
      let lx = sc.x + gapX;
      let textAlign = "left";
      if (
        (preferLeft || lx + tw > bounds.right || (focusLabels && n.x < 0)) &&
        sc.x - gapX - tw > bounds.left
      ) {
        lx = sc.x - gapX;
        textAlign = "right";
      }
      const ly = sc.y - gapY;
      const bx = textAlign === "left" ? lx - 2 : lx - tw - 2;
      const by = ly - bh;
      if (!priority && n.labelAlpha === 0 &&
          (bx < bounds.left || bx + bw > bounds.right || by < bounds.top || by + bh > bounds.bottom)) {
        continue;
      }

      const placeScore =
        (isHovered ? 1000 : 0) +
        (isSelected ? 500 : 0) +
        (searchHit ? 300 - searchHit.rank : 0) +
        (isNeighbor ? (focusIsEntitySun ? 210 : 150) : 0) +
        (isGalaxySun ? 140 : 0) +
        (isSunLandmark ? 60 : 0) +
        (isGalaxy && n.galaxyRole === "corona" && n.pinned ? 28 : 0) +
        (isGalaxyConversation ? (convTurns >= 3 ? 12 : -10) : 0) +
        (isGalaxyMoon ? -30 : 0) +
        (n.isHub ? 35 : 0) +
        (n.pinned ? 20 : 0) +
        (temporal.supersededGhost ? -80 : 0) +
        (isImportant ? 50 : 0) +
        Number(n.degree || 0) * (isGalaxySun ? 2.2 : 0.5) +
        (n.idSeed || 0) * 0.1;

      labelCandidates.push({
        star,
        node: n,
        style,
        sc,
        sr,
        reticleScreenR,
        alpha,
        isHovered,
        isSelected,
        searchHit,
        priority,
        supersededGhost: temporal.supersededGhost,
        wantsLabel: wantsLabel && onScreen,
        onScreen,
        labelTxt,
        font,
        letterSpacing,
        lx,
        ly,
        textAlign,
        bw,
        bh,
        bx,
        by,
        placeScore,
        slotAllowed: false,
      });
    }

    ctx.restore(); // exit world transform -> draw crisp screen-space labels & pills

    const placedLabelRects = [];
    if (separateCore) this._paintCoreLayer(placedLabelRects, starBounds);
    if (isGalaxy) {
      // 5b. Binary Core Dignified Starplates (always crisp, never culled by budget)
      if (!separateCore) this._drawCoreStarplates(ctx, pal, isDark, coreStarplates, placedLabelRects, starBounds);
      const hasCompositeSubClusters = Boolean(
        this.galaxyState?.nebulae?.some((neb) => neb.shownCount !== 0 && neb.subClusters?.length >= 2)
      );
      const externalHandoffZoom = hasCompositeSubClusters ? 2.05 : 1.7;
      const showInlineNebulaHeaders = !this.externalLabels || zoom > externalHandoffZoom;
      if (showInlineNebulaHeaders || sessionCaption) {
        this._drawNebulaHeaders(
          ctx,
          pal,
          isDark,
          showInlineNebulaHeaders ? nebulaHeaders : [],
          sessionCaption,
          zoom,
          focusId,
          hasSearch,
          bounds,
          placedLabelRects
        );
      }
      if (knowledgeRingVisual) {
        this._drawKnowledgeRingLegend(ctx, pal, isDark, knowledgeRingVisual, bounds);
      }
    }
    this.callbacks.onNebulaFrame?.(ctx, bounds, zoom, isDark, !overview || !!this._previewKind, placedLabelRects);
    this._frameVisibleSessions = null;
    this._frameHasVisibleSession = undefined;
    this._frameVisibleKnowledgeCount = undefined;
    this._frameHasVisibleKnowledge = undefined;

    // 6. Screen-space Edge Relation Labels (tiny italic text directly along the line; NO pill boxes)
    const dupEdgeLabels = [];
    const edgeItalicFont = isDark ? `italic 400 10px ${FONT_SANS}` : `italic 400 10.5px ${FONT_SERIF}`;
    for (const item of edgeLabelsToDraw) {
      if (item.isDup) {
        dupEdgeLabels.push(item);
        continue;
      }
      const pos = this.worldToScreen(item.wx, item.wy);
      if (pos.x < -80 || pos.x > w + 80 || pos.y < -40 || pos.y > h + 40) continue;
      let rot = item.angle;
      if (rot > Math.PI / 2) rot -= Math.PI;
      else if (rot < -Math.PI / 2) rot += Math.PI;

      ctx.save();
      ctx.globalAlpha = clamp(item.alpha, 0.35, 0.96);
      ctx.translate(pos.x, pos.y);
      ctx.rotate(rot);
      ctx.font = edgeItalicFont;
      ctx.textAlign = "center";
      ctx.textBaseline = "bottom";
      ctx.lineJoin = "round";
      ctx.miterLimit = 2;
      ctx.lineWidth = 3.0;
      ctx.strokeStyle = pal.labelHalo;
      ctx.strokeText(item.edge.relation, 0, -2.5);
      ctx.fillStyle = item.isSearchPath
        ? pal.edgeLabelSearchText
        : item.isSupersede
          ? pal.edgeLabelSupersedeText
          : pal.edgeLabelText;
      ctx.fillText(item.edge.relation, 0, -2.5);
      ctx.restore();
    }

    // 7. Screen-space Star-Name Labels & Monospace Search Rank Tags
    // Reserve overlap slots in descending priority order using O(1) ScreenOccupancyGrid + stationary cache
    const byPlacePriority = labelsByPriority(labelCandidates, overview ? layers : null);
    const isStationaryForLabels =
      !this.inflowActive && !this.flight && (this.physicsPaused || this.alpha <= 0.0025);
    const labelCacheSig = [
      this.cam.x.toFixed(3),
      this.cam.y.toFixed(3),
      this.cam.scale.toFixed(5),
      w,
      h,
      focusId || "",
      hoveredNebulaKey,
      this._searchVersion || 0,
      this._visibilityRev || 0,
      this._dataRev || 0,
      this.atlas?.key || "",
      this.atlas?.focus?.key || "",
      this.externalLabels ? 1 : 0,
      bounds.left,
      bounds.right,
      bounds.top,
      bounds.bottom,
      reduced ? 1 : 0,
      this.physicsPaused ? 1 : 0,
    ].join("|");

    const canReuseLabels =
      isStationaryForLabels &&
      this._labelLayoutCache &&
      this._labelLayoutCache.sig === labelCacheSig;

    if (canReuseLabels) {
      const { allowedIds, atlasIds } = this._labelLayoutCache;
      for (const item of byPlacePriority) {
        if (item.wantsLabel && allowedIds.has(item.node.id)) {
          item.slotAllowed = true;
          if (overview && atlasIds.has(item.node.id)) {
            this.atlasLabels.push(item);
          }
        }
      }
    } else {
      const screenGrid = this._getScreenGrid();
      screenGrid.reset(w, h);
      for (let i = 0; i < placedLabelRects.length; i += 1) {
        const r = placedLabelRects[i];
        screenGrid.insertRect(r.x, r.y, r.w, r.h);
      }
      for (let i = 0; i < starBounds.length; i += 3) {
        screenGrid.insertCircle(starBounds[i], starBounds[i + 1], starBounds[i + 2]);
      }

      const allowedIds = new Set();
      const atlasIds = new Set();
      let starLabelSlots = 0;
      for (const item of byPlacePriority) {
        if (item.wantsLabel) {
          if (item.isHovered || item.isSelected || item.searchHit?.rank === 1) {
            item.slotAllowed = true;
            allowedIds.add(item.node.id);
            screenGrid.insertRect(item.bx, item.by, item.bw, item.bh);
            placedLabelRects.push({ x: item.bx, y: item.by, w: item.bw, h: item.bh });
          } else if (
            starLabelSlots < labelBudget &&
            item.bx >= bounds.left &&
            item.bx + item.bw <= bounds.right &&
            item.by >= bounds.top &&
            item.by + item.bh <= bounds.bottom
          ) {
            if (!screenGrid.coversCircle(item.bx, item.by, item.bw, item.bh) &&
                !screenGrid.overlapsRect(item.bx, item.by, item.bw, item.bh, 8, 5)) {
              item.slotAllowed = true;
              allowedIds.add(item.node.id);
              starLabelSlots += 1;
              if (overview) {
                this.atlasLabels.push(item);
                atlasIds.add(item.node.id);
              }
              screenGrid.insertRect(item.bx, item.by, item.bw, item.bh);
              placedLabelRects.push({ x: item.bx, y: item.by, w: item.bw, h: item.bh });
            }
          }
        }
      }
      if (isStationaryForLabels) {
        this._labelLayoutCache = { sig: labelCacheSig, allowedIds, atlasIds };
      } else {
        this._labelLayoutCache = null;
      }
    }

    for (const item of byPlacePriority) {
      const n = item.node;
      const targetLabelAlpha = item.slotAllowed
        ? clamp(item.alpha * (item.priority ? 1.0 : 0.92), 0, 1)
        : 0;

      if (reduced) {
        n.labelAlpha = targetLabelAlpha;
      } else if (Math.abs(targetLabelAlpha - n.labelAlpha) < 0.008) {
        n.labelAlpha = targetLabelAlpha;
      } else {
        n.labelAlpha += (targetLabelAlpha - n.labelAlpha) * labelLerpK;
        this._lerpsActive = true;
      }
    }

    // Draw labels in ascending priority order so hovered/selected/search render on top
    const toDrawLabels = labelCandidates
      .filter((item) => item.onScreen && (item.node.labelAlpha > 0.015 || item.searchHit))
      .sort((a, b) => {
        const pa = (a.isHovered ? 4 : 0) + (a.isSelected ? 3 : 0) + (a.searchHit ? 2 : 0);
        const pb = (b.isHovered ? 4 : 0) + (b.isSelected ? 3 : 0) + (b.searchHit ? 2 : 0);
        return pa - pb;
      });

    const rankFont = `700 9.5px ${FONT_MONO}`;

    for (const item of toDrawLabels) {
      const n = item.node;
      const sc = item.sc;
      const sr = item.sr;

      // Match a flipped label by moving its rank to the other side.
      // At the edge of the viewport there may only be room below the star.
      if (item.searchHit && item.slotAllowed && item.alpha > 0.15) {
        const rankTxt = item.searchHit.viaHop > 0 ? `#${item.searchHit.rank}·1H` : `#${item.searchHit.rank}`;
        ctx.save();
        ctx.globalAlpha = clamp(item.alpha, 0, 1);
        const rtw = this._measureTextWidth(ctx, rankFont, rankTxt) + 9;
        const rth = 16;
        const rankGapX = Math.max(sr + 6, (item.reticleScreenR || sr) * 0.92 + 5);
        const rankGapY = Math.max(sr + 10, (item.reticleScreenR || sr) * 0.72 + 8);
        const x = item.textAlign === "right" ? sc.x + rankGapX : sc.x - rankGapX - rtw;
        const below = x < bounds.left || x + rtw > bounds.right || sc.y - rankGapY < bounds.top;
        const rx = clamp(below ? sc.x - rtw / 2 : x, bounds.left, bounds.right - rtw);
        const ry = below ? sc.y + rankGapY : sc.y - rankGapY;
        drawRoundedRect(ctx, rx, ry, rtw, rth, 4);
        ctx.fillStyle = pal.searchBadgeBg;
        ctx.fill();
        ctx.strokeStyle = item.searchHit.viaHop > 0 ? pal.searchBadgeHopBorder : pal.searchBadgeBorder;
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.font = rankFont;
        ctx.fillStyle = pal.searchBadgeText;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(rankTxt, rx + rtw / 2, ry + rth / 2 + 0.5);
        ctx.restore();
      }

      if (n.labelAlpha <= 0.015) continue;

      const la = clamp(n.labelAlpha, 0, 1);
      const glideY = reduced ? 0 : (1 - la) * 2.5;
      const lx = item.lx;
      const ly = item.ly + glideY;

      let textColor;
      if (item.priority) {
        textColor = pal.labelPriorityText;
      } else if (item.supersededGhost) {
        textColor = pal.labelMuted;
      } else {
        textColor = pal.labelText;
      }

      ctx.save();
      ctx.globalAlpha = la;
      ctx.font = item.font;
      setCtxLetterSpacing(ctx, item.letterSpacing);
      ctx.textAlign = item.textAlign;
      ctx.textBaseline = "bottom";
      ctx.lineJoin = "round";
      ctx.miterLimit = 2;
      ctx.lineWidth = 2;
      ctx.strokeStyle = pal.labelHalo;
      ctx.strokeText(item.labelTxt, lx, ly);
      ctx.fillStyle = textColor;
      ctx.fillText(item.labelTxt, lx, ly);
      setCtxLetterSpacing(ctx, "0px");
      ctx.restore();
    }

    // 8. Topmost Layer: Clickable X-Ray Duplicate Arc Pills (always unobscured & actionable!)
    const dupFont = `600 11px ${FONT_SANS}`;
    for (const item of dupEdgeLabels) {
      const pos = this.worldToScreen(item.wx, item.wy);
      if (pos.x < -80 || pos.x > w + 80 || pos.y < -40 || pos.y > h + 40) continue;
      ctx.save();
      ctx.globalAlpha = 1.0;
      const txt = item.edge.relation;
      const tw = this._measureTextWidth(ctx, dupFont, txt);
      const pw = tw + 16;
      const ph = 22;
      const px = pos.x - pw / 2;
      const py = pos.y - ph / 2;
      const isHovEdge = this.hoveredEdge && this.hoveredEdge.id === item.edge.id;
      drawRoundedRect(ctx, px, py, pw, ph, ph / 2);
      ctx.fillStyle = isHovEdge
        ? isDark
          ? "#c2410c"
          : "#9a3412"
        : isDark
          ? "rgba(234, 88, 12, 0.94)"
          : "rgba(212, 80, 14, 0.95)";
      ctx.fill();
      ctx.strokeStyle = isDark ? "#fed7aa" : "#ffedd5";
      ctx.lineWidth = isHovEdge ? 1.8 : 1.2;
      ctx.stroke();
      ctx.font = dupFont;
      ctx.fillStyle = "#ffffff";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(txt, pos.x, pos.y + 0.5);
      this.clickableEdgePills.push({ x: px, y: py, w: pw, h: ph, edge: item.edge });
      ctx.restore();
    }

    this._lastBaseSceneSig = baseSig;
    if (this.overlayCtx) {
      ctx.restore();
      this._renderOverlayAccents(this.overlayCtx, now, t, reduced, { clear: true });
    } else {
      this._renderOverlayAccents(ctx, now, t, reduced, { clear: false });
      ctx.restore();
    }
  }

  _drawGhostNode(ctx, n, r, pal, isDark) {
    ctx.save();
    // Dim dashed outer ring (extinguished/superseded star marker)
    ctx.setLineDash([3.2, 2.8]);
    ctx.strokeStyle = pal.edgeSupersedes;
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.arc(n.x, n.y, r + 3.2, 0, Math.PI * 2);
    ctx.stroke();

    // Faint hollow inner star disc (paper/sky cutout center + rose hairline rim)
    ctx.setLineDash([]);
    ctx.fillStyle = isDark ? pal.ghostFill : pal.paperKnockout;
    ctx.beginPath();
    ctx.arc(n.x, n.y, Math.max(2.6, r * 0.72), 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = pal.edgeSupersedes;
    ctx.lineWidth = 1.1;
    ctx.stroke();

    // Subtle 4-point hollow ghost crosshair
    const arm = r * 1.15;
    ctx.globalAlpha *= 0.65;
    ctx.lineWidth = 0.85;
    ctx.beginPath();
    ctx.moveTo(n.x - arm, n.y);
    ctx.lineTo(n.x - r * 0.65, n.y);
    ctx.moveTo(n.x + r * 0.65, n.y);
    ctx.lineTo(n.x + arm, n.y);
    ctx.moveTo(n.x, n.y - arm);
    ctx.lineTo(n.x, n.y - r * 0.65);
    ctx.moveTo(n.x, n.y + r * 0.65);
    ctx.lineTo(n.x, n.y + arm);
    ctx.stroke();
    ctx.restore();
  }
}
