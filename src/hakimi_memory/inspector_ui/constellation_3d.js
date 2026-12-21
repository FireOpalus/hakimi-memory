/**
 * Hakimi Memory — Pure WebGL2 3D Constellation Renderer (Route A)
 * Zero external libraries · 100% offline · 6 batched GPU/Overlay passes (<2ms/frame) ·
 * Strict 0-FPS idle sleep for fanless MacBook Air.
 *
 * Consumes `ConstellationGraph` (2D) as the single source of truth for nodes, edges,
 * visibility, temporal state, selection, search hits, X-Ray issues, nebulae, binary core,
 * topicMap (with backend 3rd SVD Z-axis `topic_z` / `node_z`), and viewport insets.
 */

import { computeAdaptiveDpr, ScreenOccupancyGrid } from "./spatial_index.js";
import { isKnowledgeNode } from "./knowledge_ring.js";
import {
  computeNode3DCoords,
  computeViewportNdcOffset,
  LAYER_Z_SPAN,
  OrbitCamera3D,
  pickEdge3D,
  pickNode3D,
  SEMANTIC_Z_HALF,
  WORLD_TARGET_RADIUS,
  Z_MODES,
} from "./constellation_3d_math.js";

const TAU = Math.PI * 2;
const MORPH_DURATION_MS = 480;
const IDLE_SLEEP_AFTER_MS = 1800;
const MAX_PHYSICAL_PIXELS = 4_200_000;
const FONT_SANS = '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", sans-serif';
const FONT_SERIF = '"Songti SC", "STSong", Georgia, "Times New Roman", serif';

const WEBGL2_CONTEXT_ATTRS = Object.freeze({
  antialias: true,
  alpha: false,
  depth: true,
  stencil: false,
  powerPreference: "default",
  preserveDrawingBuffer: false,
});

/* ---------- Theme Palettes (Aligned with constellation.js + 3D Clear Colors) ---------- */

const THEME_CONFIG = {
  dark: {
    clearRgba: [0x05 / 255, 0x08 / 255, 0x14 / 255, 1.0], // #050814 deep cosmic
    labelText: "#d2ddf0",
    labelPriority: "#f4f8ff",
    labelMuted: "#94a3b8",
    labelHalo: "rgba(5, 8, 20, 0.78)",
    reticleSelect: "#dce9ff",
    reticleHover: "rgba(205, 224, 250, 0.68)",
    searchRing: "#38bdf8",
    searchBadgeBg: "rgba(7, 16, 34, 0.90)",
    searchBadgeBorder: "#38bdf8",
    searchBadgeText: "#cceeff",
    edgeBase: [0.54, 0.65, 0.82, 0.24],
    edgeFocus: [0.78, 0.88, 1.0, 0.86],
    edgeSearch: [0.22, 0.74, 0.97, 0.92],
    edgeDuplicate: [0.99, 0.56, 0.24, 0.92],
    edgeSupersedes: [0.98, 0.44, 0.52, 0.76],
    edgeProjection: [0.37, 0.92, 0.83, 0.78],
    edgeEpisode: [0.38, 0.65, 0.98, 0.74],
    edgeCrossLayer: [0.34, 0.86, 0.82, 0.44],
    edgeCrossLayerTop: [0.98, 0.78, 0.34, 0.46],
    edgeKnowledge: [0.49, 0.83, 0.99, 0.34],
    kinds: {
      fact: "#d4e2ff",
      entity: "#ffdab1",
      conversation: "#76dfce",
      episode: "#82bdff",
      event: "#d8d4c8",
      notebook: "#d1e5cc",
      note: "#efa69f",
      session: "#b3aaf2",
      self_fact: "#e49cff",
      public_experience: "#34d399",
      world_fact: "#34d399",
      workspace: "#67e8f9",
      knowledge_card: "#fcd34d",
      knowledge_doc: "#7dd3fc",
      knowledge_media: "#d8b4fe",
      core_boiser: "#fbbf24",
      core_hakimi: "#d946ef",
    },
  },
  light: {
    clearRgba: [0xf5 / 255, 0xf7 / 255, 0xfc / 255, 1.0], // #f5f7fc crisp porcelain observatory
    labelText: "#1c2738",
    labelPriority: "#0a1220",
    labelMuted: "#4b596e",
    labelHalo: "rgba(245, 247, 252, 0.92)",
    reticleSelect: "#1b2e4b",
    reticleHover: "rgba(30, 52, 84, 0.56)",
    searchRing: "#0284c7",
    searchBadgeBg: "rgba(245, 247, 252, 0.96)",
    searchBadgeBorder: "#0284c7",
    searchBadgeText: "#03537d",
    edgeBase: [0.32, 0.42, 0.56, 0.25],
    edgeFocus: [0.11, 0.20, 0.34, 0.86],
    edgeSearch: [0.01, 0.52, 0.78, 0.92],
    edgeDuplicate: [0.83, 0.31, 0.05, 0.92],
    edgeSupersedes: [0.75, 0.11, 0.26, 0.74],
    edgeProjection: [0.06, 0.46, 0.43, 0.78],
    edgeEpisode: [0.14, 0.43, 0.57, 0.74],
    edgeCrossLayer: [0.05, 0.52, 0.48, 0.44],
    edgeCrossLayerTop: [0.72, 0.42, 0.06, 0.46],
    edgeKnowledge: [0.02, 0.42, 0.64, 0.34],
    kinds: {
      fact: "#1e3557",
      entity: "#b45d14",
      conversation: "#09695e",
      episode: "#236e91",
      event: "#6e6a60",
      notebook: "#4e7037",
      note: "#96342c",
      session: "#58488a",
      self_fact: "#86198f",
      public_experience: "#047857",
      world_fact: "#047857",
      workspace: "#0e7490",
      knowledge_card: "#b45309",
      knowledge_doc: "#0369a1",
      knowledge_media: "#6d28d9",
      core_boiser: "#b45d14",
      core_hakimi: "#86198f",
    },
  },
};

/* ---------- Pure Helpers ---------- */

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function nowMs() {
  if (typeof performance !== "undefined" && typeof performance.now === "function") {
    return performance.now();
  }
  return Date.now();
}

function hashString(str) {
  let h = 2166136261;
  const s = String(str ?? "");
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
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

function hexToRgb01(hex) {
  const clean = String(hex || "").replace("#", "");
  if (clean.length !== 6) return [0.82, 0.88, 1.0];
  return [
    parseInt(clean.slice(0, 2), 16) / 255,
    parseInt(clean.slice(2, 4), 16) / 255,
    parseInt(clean.slice(4, 6), 16) / 255,
  ];
}

function hslToRgb01(hDeg, sPct, lPct) {
  const h = (((Number(hDeg) || 0) % 360) + 360) % 360;
  const s = clamp((Number(sPct) || 0) / 100, 0, 1);
  const l = clamp((Number(lPct) || 0) / 100, 0, 1);
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c * 0.5;
  let r = 0, g = 0, b = 0;
  if (h < 60) { r = c; g = x; }
  else if (h < 120) { r = x; g = c; }
  else if (h < 180) { g = c; b = x; }
  else if (h < 240) { g = x; b = c; }
  else if (h < 300) { r = x; b = c; }
  else { r = c; b = x; }
  return [r + m, g + m, b + m];
}

function shortLabel(str, maxChars = 16) {
  const s = String(str || "").trim();
  if (s.length <= maxChars) return s;
  return `${s.slice(0, maxChars - 1)}…`;
}

function getDocumentThemeFallback() {
  if (typeof document !== "undefined" && document.documentElement) {
    return document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
  }
  return "dark";
}

function computeStarSize(node) {
  if (Number.isFinite(node?.visualRadius) && node.visualRadius > 0) {
    return node.visualRadius;
  }
  const kind = node?.kind || "fact";
  const heat = Number(node?.heat || 1);
  const deg = Number(node?.degree || 0);
  if (kind === "entity") return clamp(4.2 + Math.log2(1 + deg) * 1.32, 4.8, 10.4);
  if (kind === "fact") return clamp(3.3 + Math.min(1, (heat - 1) / 8) * 1.8 + Math.min(1, deg / 6) * 1.2, 3.3, 6.4);
  if (kind === "knowledge_doc" || kind === "knowledge_card") return node?.pinned ? 6.2 : 5.3;
  if (kind === "self_fact") return clamp(4.2 + Math.min(heat, 8) * 0.22, 4.2, 5.8);
  if (kind === "episode" || kind === "conversation") return 4.9;
  if (kind === "notebook" || kind === "note") return node?.pinned ? 5.6 : 4.5;
  if (kind === "event") return clamp(2.5 + Math.min(deg, 4) * 0.24, 2.5, 3.6);
  return 4.0;
}

function isInteractiveEdge(edge) {
  if (!edge) return false;
  return Boolean(
    edge.kind === "duplicate" ||
      edge.kind === "episode_thread" ||
      edge.meta?.projected_conversation ||
      edge.meta?.conversation_key
  );
}

/**
 * Sample points along the 3D quadratic Bezier arch used for X-Ray `duplicate` edges.
 * Shared by both GPU edge rendering and 3D screen-space edge picking so hits match visually.
 */
function sampleDuplicateArchPoints(a, b, steps = 6) {
  const dist = Math.hypot(b.x - a.x, b.y - a.y, b.z - a.z);
  const archH = clamp(dist * 0.24, 5, 22);
  const mx = (a.x + b.x) * 0.5;
  const my = (a.y + b.y) * 0.5;
  const mz = (a.z + b.z) * 0.5 + archH;
  const pts = [{ x: a.x, y: a.y, z: a.z }];
  for (let s = 1; s <= steps; s += 1) {
    const t = s / steps;
    const mt = 1 - t;
    pts.push({
      x: mt * mt * a.x + 2 * mt * t * mx + t * t * b.x,
      y: mt * mt * a.y + 2 * mt * t * my + t * t * b.y,
      z: mt * mt * a.z + 2 * mt * t * mz + t * t * b.z,
    });
  }
  return pts;
}

function resolveCoreIds(graph) {
  const out = new Set();
  const c = graph?.galaxyState?.core;
  if (c?.coreIds) for (const id of c.coreIds) out.add(id);
  if (c?.boiserNode?.id) out.add(c.boiserNode.id);
  if (c?.hakimiNode?.id) out.add(c.hakimiNode.id);
  if (graph?.coreIds) for (const id of graph.coreIds) out.add(id);
  return out;
}

function drawRoundedRect(ctx, x, y, w, h, r) {
  const rr = Math.min(r, w * 0.5, h * 0.5);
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

/* ---------- GLSL 300 es Shaders (5 Batched Programs) ---------- */

const BG_STAR_VS = `#version 300 es
precision highp float;

in vec3 aPos;
in vec3 aColor;
in float aSize;
in float aPhase;

uniform mat4 uViewProj;
uniform vec3 uCamTarget;
uniform float uDpr;

out vec3 vColor;
out float vPhase;
out float vSize;

void main() {
  vec3 worldPos = uCamTarget + aPos;
  gl_Position = uViewProj * vec4(worldPos, 1.0);
  gl_PointSize = clamp(aSize * uDpr, 1.0, 4.4 * uDpr);
  vColor = aColor;
  vPhase = aPhase;
  vSize = aSize;
}
`;

const BG_STAR_FS = `#version 300 es
precision highp float;

in vec3 vColor;
in float vPhase;
in float vSize;

uniform float uTime;
uniform float uIsLight;
uniform float uReducedMotion;

out vec4 fragColor;

void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float r2 = dot(p, p);
  if (r2 > 1.0) discard;
  float soft = exp(-r2 * 4.5) * smoothstep(1.0, 0.2, sqrt(r2));
  float tw = (uIsLight > 0.5 || uReducedMotion > 0.5)
    ? 1.0
    : (0.76 + 0.24 * sin(uTime * 1.15 + vPhase));
  float alpha = (uIsLight > 0.5 ? 0.24 : 0.62) * soft * tw * clamp(vSize * 0.52, 0.35, 1.0);
  vec3 col = uIsLight > 0.5 ? vec3(0.28, 0.37, 0.52) : vColor;
  fragColor = vec4(col, alpha);
}
`;

const LINE_VS = `#version 300 es
precision highp float;

in vec3 aPos;
in vec4 aColor;

uniform mat4 uViewProj;
uniform float uDepthSpan;

out vec4 vColor;
out float vDepthFade;

void main() {
  gl_Position = uViewProj * vec4(aPos, 1.0);
  float w = max(1.0, gl_Position.w);
  vDepthFade = clamp(1.22 - (w / max(10.0, uDepthSpan)) * 0.62, 0.30, 1.0);
  vColor = aColor;
}
`;

const LINE_FS = `#version 300 es
precision highp float;

in vec4 vColor;
in float vDepthFade;

out vec4 fragColor;

void main() {
  float preserve = smoothstep(0.55, 0.90, vColor.a);
  float a = vColor.a * mix(vDepthFade, 1.0, preserve);
  if (a < 0.004) discard;
  fragColor = vec4(vColor.rgb, a);
}
`;

const NEBULA_VS = `#version 300 es
precision highp float;

in vec3 aPos;
in vec4 aColor;
in float aRadius;
in float aSeed;

uniform mat4 uViewProj;
uniform float uFocalPx;
uniform float uDpr;

out vec4 vColor;
out float vSeed;
out float vNearFade;

void main() {
  gl_Position = uViewProj * vec4(aPos, 1.0);
  float w = max(12.0, gl_Position.w);
  float px = (aRadius * uFocalPx * uDpr) / w;
  gl_PointSize = clamp(px, 24.0 * uDpr, 420.0 * uDpr);
  vColor = aColor;
  vSeed = aSeed;
  vNearFade = smoothstep(10.0, 56.0, gl_Position.w);
}
`;

const NEBULA_FS = `#version 300 es
precision highp float;

in vec4 vColor;
in float vSeed;
in float vNearFade;

out vec4 fragColor;

void main() {
  vec2 uv = gl_PointCoord * 2.0 - 1.0;
  float r2 = dot(uv, uv);
  if (r2 > 1.0) discard;
  float r = sqrt(r2);
  float ang = r > 1e-4 ? atan(uv.y, uv.x) : 0.0;
  float wisp = 0.87 + 0.13 * sin(ang * 3.0 + vSeed * 6.28318) * cos(ang * 2.0 - vSeed * 4.1);
  float gauss = exp(-r2 * 3.35) * smoothstep(1.0, 0.16, r) * wisp;
  float a = vColor.a * gauss * vNearFade;
  if (a < 0.002) discard;
  fragColor = vec4(vColor.rgb, a);
}
`;

const STAR_VS = `#version 300 es
precision highp float;

in vec3 aPos;
in vec3 aColor;
in float aAlpha;
in float aSize;
in float aRingFlags;
in float aPhase;

uniform mat4 uViewProj;
uniform float uFocalPx;
uniform float uDpr;
uniform float uDepthSpan;

out vec3 vColor;
out float vAlpha;
out float vRingFlags;
out float vPhase;
out float vSizeCss;
out float vDepthTone;

void main() {
  gl_Position = uViewProj * vec4(aPos, 1.0);
  float w = max(12.0, gl_Position.w);
  float worldR = aSize * 0.56;
  float boost = aRingFlags > 0.5 ? 1.38 : 1.0;
  float sz = (worldR * uFocalPx * uDpr * boost) / w;
  gl_PointSize = clamp(sz, 2.2 * uDpr, 28.0 * uDpr);
  vSizeCss = gl_PointSize / max(1.0, uDpr);
  vDepthTone = clamp(1.12 - (w / max(10.0, uDepthSpan)) * 0.34, 0.64, 1.08);
  vColor = aColor;
  vAlpha = aAlpha;
  vRingFlags = aRingFlags;
  vPhase = aPhase;
}
`;

const STAR_FS = `#version 300 es
precision highp float;

in vec3 vColor;
in float vAlpha;
in float vRingFlags;
in float vPhase;
in float vSizeCss;
in float vDepthTone;

uniform float uTime;
uniform float uIsLight;
uniform float uReducedMotion;

out vec4 fragColor;

vec3 ringAccentColor(float flag, float isLight) {
  if (flag < 1.5) return isLight > 0.5 ? vec3(0.11, 0.18, 0.30) : vec3(0.88, 0.94, 1.0);
  if (flag < 2.5) return isLight > 0.5 ? vec3(0.01, 0.52, 0.78) : vec3(0.22, 0.74, 0.97);
  if (flag < 3.5) return isLight > 0.5 ? vec3(0.80, 0.30, 0.08) : vec3(0.99, 0.57, 0.24);
  return isLight > 0.5 ? vec3(0.08, 0.50, 0.24) : vec3(0.20, 0.83, 0.60);
}

void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float r2 = dot(p, p);
  if (r2 > 1.0) discard;
  float r = sqrt(r2);

  if (uIsLight > 0.5) {
    // Crisp porcelain observatory archival ink star with knockout halo
    float discR = vRingFlags > 0.5 ? 0.44 : 0.54;
    float body = smoothstep(discR + 0.12, discR - 0.08, r);
    float knockout = smoothstep(discR + 0.32, discR + 0.06, r) * (1.0 - body);
    vec3 porcelain = vec3(0.961, 0.969, 0.988);
    vec3 col = mix(porcelain, vColor * vDepthTone, body);
    float alpha = max(body, knockout * 0.82) * vAlpha;

    if (vRingFlags > 0.5) {
      float rdLight = (r - 0.82) * 14.0;
      float ring = exp(-(rdLight * rdLight));
      vec3 rCol = ringAccentColor(vRingFlags, 1.0);
      col = mix(col, rCol, ring);
      alpha = max(alpha, ring * 0.94 * max(vAlpha, 0.85));
    }
    if (alpha < 0.01) discard;
    fragColor = vec4(col, alpha);
    return;
  }

  // Dark cosmic mode: incandescent pinpoint core + glowing spectral corona + diffraction glint
  float tw = uReducedMotion > 0.5 ? 1.0 : (0.91 + 0.09 * sin(uTime * 1.9 + vPhase));
  float core = exp(-r2 * 40.0);
  float body = exp(-r2 * 10.8);
  float corona = exp(-r2 * 3.1) * 0.56 * smoothstep(1.0, 0.24, r);
  float spikeScale = smoothstep(7.5, 16.0, vSizeCss) * 0.38;
  float spikeH = exp(-abs(p.y) * 18.0) * exp(-abs(p.x) * 3.0);
  float spikeV = exp(-abs(p.x) * 18.0) * exp(-abs(p.y) * 3.0);
  float glint = (spikeH + spikeV) * spikeScale * smoothstep(1.0, 0.12, r);

  vec3 starCol = vColor * (body * 0.95 + corona + glint) * vDepthTone + vec3(1.0) * core * 0.92;
  float alpha = clamp((core + body * 0.90 + corona * 0.72 + glint) * tw * vAlpha, 0.0, 1.0);

  if (vRingFlags > 0.5) {
    float ringPulse = uReducedMotion > 0.5 ? 0.82 : (0.80 + 0.04 * sin(uTime * 3.0 + vPhase));
    float rdDark = (r - ringPulse) * 14.0;
    float ring = exp(-(rdDark * rdDark));
    vec3 rCol = ringAccentColor(vRingFlags, 0.0);
    starCol = mix(starCol, rCol * 1.15, clamp(ring * 0.92, 0.0, 1.0));
    alpha = max(alpha, ring * 0.92 * max(vAlpha, 0.85));
  }

  if (alpha < 0.008) discard;
  fragColor = vec4(min(starCol, vec3(1.4)), alpha);
}
`;

const CORE_VS = `#version 300 es
precision highp float;

in vec2 aCorner;
in float aRadius;
in float aHoleType;
in float aAlpha;

uniform mat4 uViewProj;
uniform vec3 uBoiserPos;
uniform vec3 uHakimiPos;
uniform vec3 uCamRight;
uniform vec3 uCamUp;

out vec2 vUv;
out float vHoleType;
out float vAlpha;

void main() {
  vec3 center = aHoleType < 0.5 ? uBoiserPos : uHakimiPos;
  vec3 worldPos = center + (uCamRight * aCorner.x + uCamUp * aCorner.y) * aRadius;
  gl_Position = uViewProj * vec4(worldPos, 1.0);
  vUv = aCorner;
  vHoleType = aHoleType;
  vAlpha = aAlpha;
}
`;

const CORE_FS = `#version 300 es
precision highp float;

in vec2 vUv;
in float vHoleType;
in float vAlpha;

uniform float uTime;
uniform float uCamPitch;
uniform float uIsLight;
uniform float uReducedMotion;

out vec4 fragColor;

void main() {
  // Normalized black-hole space: event horizon radius = 1.0, outer glow fades cleanly by 3.25
  vec2 p = vUv * 3.25;
  float r = length(p);
  if (r > 3.24) discard;

  bool isBoiser = vHoleType < 0.5;
  float spinSign = isBoiser ? 1.0 : -1.0;
  float roll = isBoiser ? 0.24 : -0.24;
  float cr = cos(roll);
  float sr = sin(roll);
  vec2 q = vec2(p.x * cr - p.y * sr, p.x * sr + p.y * cr);

  // Palette: BOISER (cyan-gold) vs Hakimi (violet-rose)
  vec3 colHot = isBoiser ? vec3(1.0, 0.985, 0.91) : vec3(1.0, 0.96, 1.0);
  vec3 colMid = isBoiser ? vec3(1.0, 0.72, 0.24) : vec3(0.79, 0.48, 1.0);
  vec3 colRim = isBoiser ? vec3(0.22, 0.76, 0.99) : vec3(0.98, 0.44, 0.58);
  vec3 shadowCol = uIsLight > 0.5 ? vec3(0.06, 0.09, 0.16) : vec3(0.008, 0.012, 0.032);

  // Camera-responsive tilted accretion disk foreshortening
  float tiltFactor = mix(0.23, 0.52, clamp(abs(sin(uCamPitch)), 0.0, 1.0));
  vec2 dq = vec2(q.x, q.y / tiltFactor);
  float dr = length(dq);
  float dAng = dr > 1e-4 ? atan(dq.y, dq.x) : 0.0;

  float flowT = uReducedMotion > 0.5 ? 0.0 : uTime * spinSign * 0.95;
  float filaments = 0.66 + 0.34 * sin(dr * 9.5 - dAng * 2.0 + flowT * 2.2) * cos(dAng * 3.0 - flowT * 1.4);
  // Relativistic Doppler beaming (brighter approaching limb)
  float doppler = 0.76 + 0.36 * clamp((q.x * spinSign) / max(0.9, dr), -1.0, 1.0);

  // Tilted accretion disk ring [1.05 .. 2.75]
  float diskEnv = smoothstep(0.92, 1.24, dr) * smoothstep(2.92, 1.62, dr);
  float diskBand = diskEnv * filaments * doppler;
  vec3 diskCol = mix(colRim, colMid, smoothstep(2.65, 1.55, dr));
  diskCol = mix(diskCol, colHot, smoothstep(1.55, 1.10, dr) * clamp(doppler, 0.5, 1.15));

  // Upper & lower gravitationally lensed Einstein halo arcs over the shadow
  float lensR = length(vec2(q.x * 0.90, q.y * 0.96));
  float lensDelta = (lensR - 1.18) * 3.6;
  float lensHalo = exp(-(lensDelta * lensDelta)) * (0.45 + 0.55 * smoothstep(0.0, 0.65, abs(q.y)));
  float qAng = r > 1e-4 ? atan(q.y, q.x) : 0.0;
  float lensSwirl = 0.80 + 0.20 * sin(qAng * 3.0 + flowT * 1.6);
  vec3 lensCol = mix(colRim, colMid, 0.62) * lensHalo * lensSwirl;

  // Blazing razor-thin photon sphere ring right around horizon edge (r = 0.96)
  float photonDelta = (r - 0.98) * 14.5;
  float photonRing = exp(-(photonDelta * photonDelta)) * (0.85 + 0.25 * doppler);
  vec3 photonCol = mix(colMid, colHot, 0.72) * photonRing * 1.25;

  // Event horizon shadow mask (foreground disk passes in front of lower half!)
  float horizonMask = smoothstep(0.95, 0.84, r);
  float frontDiskMask = smoothstep(-0.08, 0.22, -q.y) * smoothstep(0.75, 1.15, dr);

  // Outer soft relativistic corona fading strictly to 0 before quad edges
  float outerGlow = exp(-r * r * 0.38) * smoothstep(3.22, 1.15, r) * (uIsLight > 0.5 ? 0.22 : 0.42);
  vec3 glowCol = mix(colRim, colMid, 0.45) * outerGlow;

  // Composite rear lensing + outer glow -> occlude by dark horizon shadow -> overlay front disk + photon ring
  vec3 rearRgb = glowCol + lensCol + diskCol * diskBand * (1.0 - frontDiskMask) * 0.85;
  float rearAlpha = clamp(outerGlow + lensHalo * 0.72 + diskBand * 0.65, 0.0, 1.0);

  vec3 col = mix(rearRgb, shadowCol, horizonMask);
  float alpha = max(rearAlpha, horizonMask);

  // Foreground accretion stream & blazing photon ring sit crisp in front of the shadow
  float frontEnergy = clamp(diskBand * frontDiskMask * 1.12, 0.0, 1.0);
  col = mix(col, diskCol * 1.18, frontEnergy * 0.88);
  col += photonCol * (uIsLight > 0.5 ? 0.72 : 1.0);
  alpha = clamp(max(alpha, max(frontEnergy * 0.95, photonRing * 0.95)) * vAlpha, 0.0, 1.0);

  if (alpha < 0.008) discard;
  fragColor = vec4(min(col, vec3(1.5)), alpha);
}
`;

/* ---------- WebGL2 Capability & Shader Compilation Helpers ---------- */

/**
 * Safely test WebGL2 capability without throwing in headless/Node environments.
 *
 * @param {HTMLCanvasElement|object|null} [canvas]
 * @returns {boolean}
 */
export function isWebGL2Supported(canvas = null) {
  try {
    if (canvas && typeof canvas.getContext === "function") {
      const gl = canvas.getContext("webgl2", WEBGL2_CONTEXT_ATTRS);
      return Boolean(gl && typeof gl.createShader === "function" && typeof gl.drawArrays === "function");
    }
    if (typeof document === "undefined" || typeof document.createElement !== "function") {
      return false;
    }
    const probe = document.createElement("canvas");
    if (!probe || typeof probe.getContext !== "function") return false;
    const gl = probe.getContext("webgl2", WEBGL2_CONTEXT_ATTRS);
    const ok = Boolean(gl && typeof gl.createShader === "function" && typeof gl.drawArrays === "function");
    try {
      probe.width = 0;
      probe.height = 0;
    } catch {
      // Ignore read-only mock canvas dimensions
    }
    return ok;
  } catch {
    return false;
  }
}

function compileShader(gl, type, source) {
  const sh = gl.createShader(type);
  if (!sh) return null;
  gl.shaderSource(sh, source);
  gl.compileShader(sh);
  const ok = gl.getShaderParameter ? gl.getShaderParameter(sh, gl.COMPILE_STATUS) : true;
  if (!ok) {
    const log = gl.getShaderInfoLog ? gl.getShaderInfoLog(sh) : "compile failed";
    gl.deleteShader?.(sh);
    throw new Error(`WebGL2 shader compile error: ${log}`);
  }
  return sh;
}

function linkProgram(gl, vsSrc, fsSrc, attribs, uniforms) {
  const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
  const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
  const prog = gl.createProgram();
  if (!vs || !fs || !prog) {
    gl.deleteShader?.(vs);
    gl.deleteShader?.(fs);
    gl.deleteProgram?.(prog);
    throw new Error("WebGL2 program creation failed");
  }
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  const ok = gl.getProgramParameter ? gl.getProgramParameter(prog, gl.LINK_STATUS) : true;
  gl.deleteShader?.(vs);
  gl.deleteShader?.(fs);
  if (!ok) {
    const log = gl.getProgramInfoLog ? gl.getProgramInfoLog(prog) : "link failed";
    gl.deleteProgram?.(prog);
    throw new Error(`WebGL2 program link error: ${log}`);
  }

  const attribLocs = {};
  for (const name of attribs) {
    attribLocs[name] = gl.getAttribLocation ? gl.getAttribLocation(prog, name) : 0;
  }
  const uniformLocs = {};
  for (const name of uniforms) {
    uniformLocs[name] = gl.getUniformLocation ? gl.getUniformLocation(prog, name) : null;
  }
  return { program: prog, attribs: attribLocs, uniforms: uniformLocs };
}

/* ---------- Constellation3DView ---------- */

export class Constellation3DView {
  /**
   * @param {HTMLCanvasElement|object} canvas3d
   * @param {HTMLCanvasElement|object|null} overlayCanvas
   * @param {object} graph - ConstellationGraph instance (single source of truth)
   * @param {object} [options]
   */
  constructor(canvas3d, overlayCanvas, graph, options = {}) {
    this.canvas = canvas3d || null;
    this.overlayCanvas = overlayCanvas || null;
    this.overlayCtx = overlayCanvas?.getContext?.("2d") || null;
    this.graph = graph || {};
    this.options = options || {};

    this.gl = null;
    this._programs = null;
    this._buffers = null;
    this._vaos = null;

    this._active = false;
    this._webgl2 = false;
    this._destroyed = false;
    this._suspended = false;
    this._contextLost = false;
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;

    this._zMode = Z_MODES.includes(options.zMode) ? options.zMode : "semantic";
    this._theme = options.theme === "light" || options.theme === "dark"
      ? options.theme
      : getDocumentThemeFallback();

    this.width = 1;
    this.height = 1;
    this.dpr = 1;

    this.camera = new OrbitCamera3D({ fovDeg: options.fovDeg || 46 });
    this._screenGrid = new ScreenOccupancyGrid(28);

    // 3D layout & Z-morph state
    this._layout = null;
    this._currentCoords = new Map();
    this._morphFrom = null;
    this._morphTo = null;
    this._morphElapsedMs = 0;
    this._morphActive = false;

    // CPU-side scene cache (rebuilt ONLY on syncFromGraph / focus change / morph)
    this._visibleNodes = [];
    this._visibleCoreNodes = [];
    this._visibleEdges = [];
    this._nebulae3D = [];
    this._strata = [];
    this._buffersDirty = true;
    this._hasFittedRealViewport = false;
    this._resizeObserver = null;

    // Buffer vertex counts & stats
    this._bgStarCount = 0;
    this._guideVertCount = 0;
    this._nebulaVertCount = 0;
    this._edgeVertCount = 0;
    this._starVertCount = 0;
    this._coreVertCount = 0;
    this._lastDrawCalls = 0;

    // Projection caches for magnetic picking & 2D Retina overlay
    this._projectedNodes = [];
    this._projectedEdges = [];
    this._hoveredId = null;
    this._hoveredEdge = null;
    this._lastReportedZoom = 1;

    // Animation & strict 0-FPS idle sleep state
    this._rafId = null;
    this._rafIsTimeout = false;
    this._lastFrameMs = null;
    this._clockSec = 0;
    this._ambientRemainingMs = 0;
    this._idleSleeping = true;
    this._hoverMoveRaf = null;
    this._pendingHover = null;

    // Pointer / Touch interaction state
    this._activePointers = new Map();
    this._pointer = {
      down: false,
      pointerId: null,
      mode: null, // "orbit" | "pan" | "pinch"
      startX: 0,
      startY: 0,
      lastX: 0,
      lastY: 0,
      moved: false,
      pinchDist: 0,
      pinchMidX: 0,
      pinchMidY: 0,
    };

    // Bound listeners for deterministic cleanup
    this._boundTick = (ts) => this._tick(ts);
    this._onPointerDown = (ev) => this._handlePointerDown(ev);
    this._onPointerMove = (ev) => this._handlePointerMove(ev);
    this._onPointerUp = (ev) => this._handlePointerUp(ev);
    this._onPointerLeave = () => this._handlePointerLeave();
    this._onWheel = (ev) => this._handleWheel(ev);
    this._onDblClick = (ev) => this._handleDblClick(ev);
    this._onContextMenu = (ev) => ev.preventDefault();
    this._onContextLost = (ev) => this._handleContextLost(ev);
    this._onContextRestored = () => this._handleContextRestored();
    this._onVisibilityChange = () => this._handleVisibilityChange();
    this._listenersBound = false;
    this._contextListenersBound = false;
  }

  /* ---------- Public Lifecycle & Control API ---------- */

  activate() {
    if (this._destroyed || !this.canvas) return false;
    if (this.gl && typeof this.gl.isContextLost === "function" && this.gl.isContextLost()) {
      this._contextLost = true;
      this._programs = null;
      this._buffers = null;
      this._vaos = null;
      this._active = false;
      this._bindContextEvents();
      return false;
    }
    if (this._active && this._webgl2 && this.gl && !this._contextLost && this._programs && this._buffers) {
      if (this.overlayCanvas?.style) this.overlayCanvas.style.clipPath = "";
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      return true;
    }

    if (!this.gl) {
      let gl = null;
      try {
        if (typeof this.canvas.getContext === "function") {
          const attrs = {
            ...WEBGL2_CONTEXT_ATTRS,
            powerPreference: this.options.powerPreference || WEBGL2_CONTEXT_ATTRS.powerPreference,
          };
          gl = this.canvas.getContext("webgl2", attrs);
        }
      } catch {
        gl = null;
      }
      if (
        !gl ||
        typeof gl.createShader !== "function" ||
        typeof gl.drawArrays !== "function" ||
        (typeof gl.isContextLost === "function" && gl.isContextLost())
      ) {
        this._webgl2 = false;
        this._active = false;
        return false;
      }
      this.gl = gl;
      this._bindContextEvents();
    }

    if (!this._programs || !this._buffers || this._contextLost) {
      this._contextLost = false;
      try {
        this._initGLResources();
      } catch {
        this._releaseGLResources();
        this.gl = null;
        this._webgl2 = false;
        this._active = false;
        return false;
      }
    }

    this._webgl2 = true;
    this._active = true;
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    if (!this.overlayCtx && this.overlayCanvas?.getContext) {
      this.overlayCtx = this.overlayCanvas.getContext("2d");
    }
    if (this.overlayCanvas?.style) {
      this.overlayCanvas.style.clipPath = "";
    }

    this._bindContextEvents();
    this._bindEvents();
    this._hasFittedRealViewport = false;
    this.resize();
    this.syncFromGraph({ refit: true, reason: "activate" });
    this._fitCameraInternal(true);
    this._lastFrameMs = null;
    this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    return true;
  }

  deactivate() {
    if (!this._active) return;
    this._active = false;
    this._cancelFrame();
    this._cancelHoverRaf();
    this._unbindEvents();
    this._activePointers.clear();
    this._pointer.down = false;
    this._pointer.pointerId = null;
    this._pointer.mode = null;
    this._ambientRemainingMs = 0;
    this._idleSleeping = true;
    if (this._hoveredId || this._hoveredEdge) {
      this._hoveredId = null;
      this._hoveredEdge = null;
      this.graph?.callbacks?.onHover?.(null, null, 0, 0, 0, 0);
    }
    this._clearOverlay();
  }

  isActive() {
    return Boolean(this._active);
  }

  setZMode(mode) {
    if (!Z_MODES.includes(mode)) return false;
    if (this._zMode === mode) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      return true;
    }

    // Snapshot current live 3D positions so we smoothly cubic-ease morph into the new Z-mode
    const fromMap = new Map();
    for (const [id, pt] of this._currentCoords.entries()) {
      fromMap.set(id, { x: pt.x, y: pt.y, z: pt.z });
    }

    this._zMode = mode;
    const nextLayout = computeNode3DCoords(this.graph, this._zMode);
    this._layout = nextLayout;
    this._strata = nextLayout.strata || [];

    if (fromMap.size > 0 && !this.graph?.reducedMotion) {
      this._morphFrom = fromMap;
      this._morphTo = nextLayout.coords;
      this._morphElapsedMs = 0;
      this._morphActive = true;
    } else {
      this._morphFrom = null;
      this._morphTo = null;
      this._morphElapsedMs = 0;
      this._morphActive = false;
      this._currentCoords = new Map();
      for (const [id, pt] of nextLayout.coords.entries()) {
        this._currentCoords.set(id, { x: pt.x, y: pt.y, z: pt.z });
      }
    }

    this._rebuildSceneLists();
    this._buffersDirty = true;
    this._uploadAllBuffersIfReady();
    if (this._active) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS + MORPH_DURATION_MS);
    }
    return true;
  }

  getZMode() {
    return this._zMode;
  }

  syncFromGraph({ refit = false, reason = "" } = {}) {
    void reason;
    const prevEmpty = !this._layout || this._currentCoords.size === 0;
    const nextLayout = computeNode3DCoords(this.graph, this._zMode);
    this._layout = nextLayout;
    this._strata = nextLayout.strata || [];

    if (this._morphActive && this._morphFrom) {
      // Update morph target seamlessly if graph refreshed mid-morph
      this._morphTo = nextLayout.coords;
    } else {
      this._currentCoords = new Map();
      for (const [id, pt] of nextLayout.coords.entries()) {
        this._currentCoords.set(id, { x: pt.x, y: pt.y, z: pt.z });
      }
    }

    this._rebuildSceneLists();
    this._buffersDirty = true;

    if (refit || prevEmpty) {
      this._fitCameraInternal(prevEmpty);
    }

    if (this._active) {
      this._uploadAllBuffersIfReady();
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  setTheme(theme) {
    const next = theme === "light" ? "light" : "dark";
    if (this._theme === next) return;
    this._theme = next;
    this._buffersDirty = true;
    if (this._active) {
      this._uploadAllBuffersIfReady();
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  setSuspended(flag) {
    const next = Boolean(flag);
    if (this._suspended === next) return;
    this._suspended = next;
    if (next) {
      this._cancelFrame();
      this._cancelHoverRaf();
      this._ambientRemainingMs = 0;
      this._idleSleeping = true;
    } else if (this._active && !this._docHidden && !this._contextLost) {
      this._lastFrameMs = null;
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  resize() {
    if (!this.canvas) return;
    const rect =
      typeof this.canvas.getBoundingClientRect === "function"
        ? this.canvas.getBoundingClientRect()
        : { width: this.canvas.clientWidth || 0, height: this.canvas.clientHeight || 0 };

    const hasRealRect = Number(rect.width) > 1 && Number(rect.height) > 1;
    let rawW = hasRealRect ? Number(rect.width) : 0;
    let rawH = hasRealRect ? Number(rect.height) : 0;

    if (!hasRealRect) {
      if (Number(this.graph?.width) > 1 && Number(this.graph?.height) > 1) {
        rawW = Number(this.graph.width);
        rawH = Number(this.graph.height);
      } else if (typeof this.overlayCanvas?.getBoundingClientRect === "function") {
        const oRect = this.overlayCanvas.getBoundingClientRect();
        if (Number(oRect.width) > 1 && Number(oRect.height) > 1) {
          rawW = Number(oRect.width);
          rawH = Number(oRect.height);
        }
      }
      if (rawW <= 1 || rawH <= 1) {
        rawW = typeof window !== "undefined" && window.innerWidth > 1 ? window.innerWidth : 800;
        rawH = typeof window !== "undefined" && window.innerHeight > 1 ? window.innerHeight : 600;
      }
    }

    const cssW = Math.max(1, Math.round(rawW));
    const cssH = Math.max(1, Math.round(rawH));
    const rawDpr = typeof window !== "undefined" ? Number(window.devicePixelRatio) || 1 : 1;
    const dpr = computeAdaptiveDpr(cssW, cssH, rawDpr, MAX_PHYSICAL_PIXELS, 2);

    const dimsChanged = cssW !== this.width || cssH !== this.height;
    this.width = cssW;
    this.height = cssH;
    this.dpr = dpr;

    const physW = Math.max(1, Math.round(cssW * dpr));
    const physH = Math.max(1, Math.round(cssH * dpr));

    if (this.canvas.width !== physW) this.canvas.width = physW;
    if (this.canvas.height !== physH) this.canvas.height = physH;

    if (this.overlayCanvas) {
      if (this.overlayCanvas.width !== physW) this.overlayCanvas.width = physW;
      if (this.overlayCanvas.height !== physH) this.overlayCanvas.height = physH;
      if (this._active && this.overlayCanvas.style) {
        this.overlayCanvas.style.clipPath = "";
      }
    }

    if (this.gl && !this._contextLost) {
      this.gl.viewport(0, 0, physW, physH);
    }

    if (hasRealRect && !this._hasFittedRealViewport && this._layout) {
      this._hasFittedRealViewport = true;
      if (dimsChanged) this._fitCameraInternal(true);
    }

    if (this._active && !this._suspended && !this._docHidden) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  fitToView() {
    this._fitCameraInternal(false);
    this._notifyZoomIfNeeded();
    if (this._active) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  /**
   * Smoothly zoom camera in (`factor > 1`) or out (`factor < 1`), matching 2D `zoomBy`.
   * Notifies `graph.callbacks.onZoomChange(equivZoom)` when zooming past `1.22` so
   * `tier=galaxy` automatically upgrades to `tier=full`.
   */
  zoomBy(factor) {
    const f = Number(factor);
    if (!Number.isFinite(f) || f <= 0) return;
    this.camera.dolly(1 / f);
    this._notifyZoomIfNeeded(true);
    if (this._active) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  flyToNode(nodeId) {
    if (!nodeId) return false;
    const pt = this._currentCoords.get(nodeId) || this._layout?.coords?.get(nodeId);
    if (!pt) return false;
    const coreIds = resolveCoreIds(this.graph);
    const isCore = coreIds.has(nodeId);
    const focusDist = isCore
      ? Math.max(this.camera.minDist * 3.0, this.camera.baseFitDistance * 0.52)
      : Math.max(this.camera.minDist * 2.1, Math.min(this.camera.distance * 0.65, this.camera.baseFitDistance * 0.34));
    this.camera.flyTo(pt.x, pt.y, pt.z, focusDist);
    this._notifyZoomIfNeeded();
    if (this._active) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
    return true;
  }

  wakeAmbient(durationMs = IDLE_SLEEP_AFTER_MS) {
    if (!this._active || this._destroyed || this._suspended || this._docHidden || this._contextLost) {
      return;
    }
    const dur = Number.isFinite(Number(durationMs)) ? Math.max(0, Number(durationMs)) : IDLE_SLEEP_AFTER_MS;
    if (dur > this._ambientRemainingMs) {
      this._ambientRemainingMs = dur;
    }
    this._idleSleeping = false;
    this._requestRender();
  }

  getStats() {
    return {
      active: this._active,
      webgl2: this._webgl2,
      zMode: this._zMode,
      nodeCount: this._visibleNodes.length + this._visibleCoreNodes.length,
      edgeCount: this._visibleEdges.length,
      nebulaCount: this._nebulae3D.length,
      drawCalls: this._lastDrawCalls,
      idleSleeping: this._idleSleeping,
    };
  }

  destroy() {
    if (this._destroyed) return;
    this.deactivate();
    this._unbindContextEvents();
    this._destroyed = true;
    this._releaseGLResources();
    this.gl = null;
    this._webgl2 = false;
    this._visibleNodes = [];
    this._visibleCoreNodes = [];
    this._visibleEdges = [];
    this._nebulae3D = [];
    this._projectedNodes = [];
    this._projectedEdges = [];
    this._currentCoords.clear();
    this._layout = null;
  }

  /* ---------- WebGL2 Resource Initialization & Cleanup ---------- */

  _initGLResources() {
    const gl = this.gl;
    this._programs = {
      bgStar: linkProgram(
        gl,
        BG_STAR_VS,
        BG_STAR_FS,
        ["aPos", "aColor", "aSize", "aPhase"],
        ["uViewProj", "uCamTarget", "uDpr", "uTime", "uIsLight", "uReducedMotion"]
      ),
      line: linkProgram(
        gl,
        LINE_VS,
        LINE_FS,
        ["aPos", "aColor"],
        ["uViewProj", "uDepthSpan"]
      ),
      nebula: linkProgram(
        gl,
        NEBULA_VS,
        NEBULA_FS,
        ["aPos", "aColor", "aRadius", "aSeed"],
        ["uViewProj", "uFocalPx", "uDpr"]
      ),
      star: linkProgram(
        gl,
        STAR_VS,
        STAR_FS,
        ["aPos", "aColor", "aAlpha", "aSize", "aRingFlags", "aPhase"],
        ["uViewProj", "uFocalPx", "uDpr", "uDepthSpan", "uTime", "uIsLight", "uReducedMotion"]
      ),
      core: linkProgram(
        gl,
        CORE_VS,
        CORE_FS,
        ["aCorner", "aRadius", "aHoleType", "aAlpha"],
        ["uViewProj", "uBoiserPos", "uHakimiPos", "uCamRight", "uCamUp", "uTime", "uCamPitch", "uIsLight", "uReducedMotion"]
      ),
    };

    this._buffers = {
      bgStars: gl.createBuffer(),
      guides: gl.createBuffer(),
      nebulae: gl.createBuffer(),
      edges: gl.createBuffer(),
      stars: gl.createBuffer(),
      core: gl.createBuffer(),
    };

    this._vaos = {};
    if (typeof gl.createVertexArray === "function") {
      this._vaos.bgStars = gl.createVertexArray();
      this._vaos.guides = gl.createVertexArray();
      this._vaos.nebulae = gl.createVertexArray();
      this._vaos.edges = gl.createVertexArray();
      this._vaos.stars = gl.createVertexArray();
      this._vaos.core = gl.createVertexArray();
    }

    this._buildStaticBackgroundStars();
    this._configureVertexLayouts();
    this._buffersDirty = true;
  }

  _configureVertexLayouts() {
    const gl = this.gl;
    if (!gl || !this._programs || !this._buffers) return;
    const bindVao = (vao) => {
      if (vao && typeof gl.bindVertexArray === "function") gl.bindVertexArray(vao);
    };
    const setAttrib = (loc, size, stride, offset) => {
      if (loc === undefined || loc === null || loc < 0) return;
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, size, gl.FLOAT, false, stride, offset);
    };

    // 1. Background stars: pos(3), color(3), size(1), phase(1) = 8 floats
    bindVao(this._vaos.bgStars);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.bgStars);
    setAttrib(this._programs.bgStar.attribs.aPos, 3, 32, 0);
    setAttrib(this._programs.bgStar.attribs.aColor, 3, 32, 12);
    setAttrib(this._programs.bgStar.attribs.aSize, 1, 32, 24);
    setAttrib(this._programs.bgStar.attribs.aPhase, 1, 32, 28);

    // 2. Guides & Edges: pos(3), rgba(4) = 7 floats
    for (const [vao, buf] of [
      [this._vaos.guides, this._buffers.guides],
      [this._vaos.edges, this._buffers.edges],
    ]) {
      bindVao(vao);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      setAttrib(this._programs.line.attribs.aPos, 3, 28, 0);
      setAttrib(this._programs.line.attribs.aColor, 4, 28, 12);
    }

    // 3. Volumetric Nebulae: pos(3), rgba(4), radius(1), seed(1) = 9 floats
    bindVao(this._vaos.nebulae);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.nebulae);
    setAttrib(this._programs.nebula.attribs.aPos, 3, 36, 0);
    setAttrib(this._programs.nebula.attribs.aColor, 4, 36, 12);
    setAttrib(this._programs.nebula.attribs.aRadius, 1, 36, 28);
    setAttrib(this._programs.nebula.attribs.aSeed, 1, 36, 32);

    // 4. 3D Star Nodes: pos(3), rgb(3), alpha(1), size(1), ringFlags(1), phase(1) = 10 floats
    bindVao(this._vaos.stars);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.stars);
    setAttrib(this._programs.star.attribs.aPos, 3, 40, 0);
    setAttrib(this._programs.star.attribs.aColor, 3, 40, 12);
    setAttrib(this._programs.star.attribs.aAlpha, 1, 40, 24);
    setAttrib(this._programs.star.attribs.aSize, 1, 40, 28);
    setAttrib(this._programs.star.attribs.aRingFlags, 1, 40, 32);
    setAttrib(this._programs.star.attribs.aPhase, 1, 40, 36);

    // 5. 3D Binary Black Hole Core quads: corner(2), radius(1), holeType(1), alpha(1) = 5 floats (positions via uniforms -> 0 VBO churn!)
    bindVao(this._vaos.core);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.core);
    setAttrib(this._programs.core.attribs.aCorner, 2, 20, 0);
    setAttrib(this._programs.core.attribs.aRadius, 1, 20, 8);
    setAttrib(this._programs.core.attribs.aHoleType, 1, 20, 12);
    setAttrib(this._programs.core.attribs.aAlpha, 1, 20, 16);

    if (typeof gl.bindVertexArray === "function") gl.bindVertexArray(null);
  }

  _buildStaticBackgroundStars() {
    const gl = this.gl;
    if (!gl || !this._buffers?.bgStars) return;
    const count = 640;
    const data = new Float32Array(count * 8);
    const rng = mulberry32(0x33445354);
    const palette = [
      [0.75, 0.85, 1.0],
      [0.86, 0.91, 1.0],
      [0.95, 0.96, 0.98],
      [1.0, 0.94, 0.82],
      [1.0, 0.85, 0.65],
      [0.78, 0.88, 1.0],
    ];

    for (let i = 0; i < count; i += 1) {
      const inBand = rng() < 0.45;
      const theta = rng() * TAU;
      let zDir;
      if (inBand) {
        // Gentle galactic inclination band
        const spread = ((rng() + rng() + rng()) / 3 - 0.5) * 0.55;
        zDir = clamp(Math.sin(theta + 0.6) * 0.34 + spread, -0.96, 0.96);
      } else {
        zDir = rng() * 2 - 1;
      }
      const xyR = Math.sqrt(Math.max(0, 1 - zDir * zDir));
      const radius = 1400 + rng() * 600;
      const col = palette[Math.floor(rng() * palette.length)];
      const mag = rng() ** 2.6;

      const o = i * 8;
      data[o] = Math.cos(theta) * xyR * radius;
      data[o + 1] = Math.sin(theta) * xyR * radius;
      data[o + 2] = zDir * radius;
      data[o + 3] = col[0];
      data[o + 4] = col[1];
      data[o + 5] = col[2];
      data[o + 6] = 1.05 + mag * 2.2;
      data[o + 7] = rng() * TAU;
    }

    this._bgStarCount = count;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.bgStars);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
  }

  _releaseGLResources() {
    const gl = this.gl;
    if (!gl) return;
    if (this._programs) {
      for (const p of Object.values(this._programs)) {
        if (p?.program) gl.deleteProgram?.(p.program);
      }
      this._programs = null;
    }
    if (this._buffers) {
      for (const b of Object.values(this._buffers)) {
        if (b) gl.deleteBuffer?.(b);
      }
      this._buffers = null;
    }
    if (this._vaos && typeof gl.deleteVertexArray === "function") {
      for (const v of Object.values(this._vaos)) {
        if (v) gl.deleteVertexArray(v);
      }
      this._vaos = null;
    }
  }

  /* ---------- Scene Extraction & GPU VBO Builders ---------- */

  _isNodeVisible(node) {
    if (!node) return false;
    if (typeof this.graph?.isNodeVisible === "function") {
      return Boolean(this.graph.isNodeVisible(node));
    }
    return true;
  }

  _isEdgeVisible(edge) {
    if (!edge) return false;
    if (typeof this.graph?.isEdgeVisible === "function") {
      return Boolean(this.graph.isEdgeVisible(edge));
    }
    return true;
  }

  _getNodeTemporal(node) {
    if (typeof this.graph?.getNodeTemporalState === "function") {
      return this.graph.getNodeTemporalState(node);
    }
    return { visible: true, activeAtTime: true, historicalActive: false, supersededGhost: false };
  }

  _rebuildSceneLists() {
    const nodes = Array.isArray(this.graph?.nodes) ? this.graph.nodes : [];
    const edges = Array.isArray(this.graph?.edges) ? this.graph.edges : [];
    const coreIds = resolveCoreIds(this.graph);
    const hasBinaryCore = !this.graph?.atlas?.enabled && coreIds.size > 0;

    const visibleNodes = [];
    const visibleCoreNodes = [];
    const visibleIdSet = new Set();

    for (let i = 0; i < nodes.length; i += 1) {
      const n = nodes[i];
      if (!n || !this._isNodeVisible(n)) continue;
      if (!this._currentCoords.has(n.id)) continue;
      visibleIdSet.add(n.id);
      if (hasBinaryCore && coreIds.has(n.id)) {
        visibleCoreNodes.push(n);
      } else {
        visibleNodes.push(n);
      }
    }

    const visibleEdges = [];
    for (let i = 0; i < edges.length; i += 1) {
      const e = edges[i];
      if (!e || !this._isEdgeVisible(e)) continue;
      const srcId = typeof e.source === "string" ? e.source : e.srcNode?.id ?? e.source?.id;
      const dstId = typeof e.target === "string" ? e.target : e.dstNode?.id ?? e.target?.id;
      if (!visibleIdSet.has(srcId) || !visibleIdSet.has(dstId)) continue;
      if (!this._currentCoords.has(srcId) || !this._currentCoords.has(dstId)) continue;
      visibleEdges.push({ edge: e, srcId, dstId });
    }

    this._visibleNodes = visibleNodes;
    this._visibleCoreNodes = visibleCoreNodes;
    this._visibleEdges = visibleEdges;
    this._nebulae3D = this._extractNebulae3D(visibleNodes);
  }

  _extractNebulae3D(visibleNodes) {
    const out = [];
    const layout = this._layout;
    if (!layout) return out;
    const xyScale = layout.xyScale || 1;
    const ox = layout.originX || 0;
    const oy = layout.originY || 0;

    // Group visible nodes by active layout key (Topics atlas `topicHome` vs Galaxy `nebulaTopic`)
    const isTopics = Boolean(this.graph?.atlas?.enabled);
    const membersByKey = new Map();
    for (const n of visibleNodes) {
      const key = isTopics ? (n.topicHome || n.nebulaTopic) : (n.nebulaTopic || n.topicHome);
      if (!key) continue;
      let arr = membersByKey.get(key);
      if (!arr) {
        arr = [];
        membersByKey.set(key, arr);
      }
      arr.push(n);
    }

    const sourceList = Array.isArray(this.graph?.galaxyState?.nebulae) && !this.graph?.atlas?.enabled
      ? this.graph.galaxyState.nebulae
      : Array.isArray(this.graph?.atlas?.index?.groups)
        ? this.graph.atlas.index.groups.map((g) => ({
            key: g.key,
            name: g.name,
            hue: g.hue,
            x: g.place?.x ?? 0,
            y: g.place?.y ?? 0,
            rx: g.place?.r ?? 180,
            ry: g.place?.r ?? 180,
            isSelfNebula: Boolean(g.isSelfSemanticGroup || g.key === "self"),
          }))
        : [];

    for (let i = 0; i < sourceList.length; i += 1) {
      const neb = sourceList[i];
      if (!neb) continue;
      const members = membersByKey.get(neb.key) || [];
      if (members.length === 0 && (neb.shown === 0 || neb.visible === 0)) continue;

      let cx = ((Number(neb.x) || 0) - ox) * xyScale;
      let cy = -((Number(neb.y) || 0) - oy) * xyScale;
      let cz = 0;
      if (members.length > 0) {
        let sx = 0, sy = 0, sz = 0;
        for (const m of members) {
          const p = this._currentCoords.get(m.id);
          if (!p) continue;
          sx += p.x;
          sy += p.y;
          sz += p.z;
        }
        cx = sx / members.length;
        cy = sy / members.length;
        cz = sz / members.length;
      }

      const rawR = Math.max(Number(neb.rx) || 0, Number(neb.ry) || 0, 110);
      const radius = clamp(rawR * xyScale * 0.92, 16, 48);
      const isSelf = Boolean(neb.isSelfNebula);
      const hue = isSelf && this.graph?.domainView === "world" && Number.isFinite(neb.worldHue)
        ? neb.worldHue
        : Number.isFinite(neb.hue)
          ? neb.hue
          : isSelf
            ? 296
            : 210;

      out.push({
        key: String(neb.key || `neb:${i}`),
        name: String(neb.name || "").trim(),
        hue,
        isSelf,
        x: cx,
        y: cy,
        z: cz,
        radius,
        memberCount: members.length,
        seed: hashString(String(neb.key || neb.name || i)),
      });
    }
    return out;
  }

  _uploadAllBuffersIfReady() {
    if (!this.gl || this._contextLost || !this._buffers || !this._buffersDirty) return;
    this._uploadGuideBuffer();
    this._uploadNebulaBuffer();
    this._uploadEdgeBuffer();
    this._uploadStarBuffer();
    this._uploadCoreBuffer();
    this._buffersDirty = false;
  }

  _uploadGuideBuffer() {
    const gl = this.gl;
    const isLight = this._theme === "light";
    const strata = this._strata || [];
    const bounds = this._layout?.bounds || { radius: WORLD_TARGET_RADIUS, minZ: -SEMANTIC_Z_HALF, maxZ: SEMANTIC_Z_HALF };
    const baseRingR = clamp(
      Math.max(
        Math.abs(bounds.minX || 0),
        Math.abs(bounds.maxX || 0),
        Math.abs(bounds.minY || 0),
        Math.abs(bounds.maxY || 0),
        76
      ) * 1.04,
      72,
      148
    );

    const segs = 96;
    const verts = [];
    const pushSeg = (x0, y0, z0, x1, y1, z1, rgb, alpha) => {
      verts.push(x0, y0, z0, rgb[0], rgb[1], rgb[2], alpha);
      verts.push(x1, y1, z1, rgb[0], rgb[1], rgb[2], alpha);
    };

    for (const s of strata) {
      const ringHex =
        isLight && s.kind === "equator"
          ? "#475569"
          : s.color || (isLight ? "#475569" : "#94a3b8");
      const rgb = hexToRgb01(ringHex);
      const isK = s.kind === "knowledge_ring";
      const ringR = isK ? baseRingR * 1.02 : baseRingR;
      const alpha = isK ? (isLight ? 0.42 : 0.36) : isLight ? 0.33 : 0.22;
      const tilt = Number(s.tilt) || 0;
      const phase = Number(s.tiltPhase) || 0;

      for (let i = 0; i < segs; i += 1) {
        const a0 = (i / segs) * TAU;
        const a1 = ((i + 1) / segs) * TAU;
        const z0 = (s.z || 0) + (tilt ? Math.sin(a0 + phase) * tilt : 0);
        const z1 = (s.z || 0) + (tilt ? Math.sin(a1 + phase) * tilt : 0);
        pushSeg(
          Math.cos(a0) * ringR, Math.sin(a0) * ringR, z0,
          Math.cos(a1) * ringR, Math.sin(a1) * ringR, z1,
          rgb, alpha
        );
      }

      // Delicate inner orbital reference ring + cardinal compass ticks for non-tilted strata
      if (!isK) {
        const innerR = ringR * 0.52;
        const innerAlpha = alpha * (isLight ? 0.54 : 0.45);
        for (let i = 0; i < 64; i += 1) {
          const a0 = (i / 64) * TAU;
          const a1 = ((i + 1) / 64) * TAU;
          pushSeg(
            Math.cos(a0) * innerR, Math.sin(a0) * innerR, s.z || 0,
            Math.cos(a1) * innerR, Math.sin(a1) * innerR, s.z || 0,
            rgb, innerAlpha
          );
        }
        for (let k = 0; k < 4; k += 1) {
          const a = (k * Math.PI) / 2;
          const ca = Math.cos(a), sa = Math.sin(a);
          pushSeg(
            ca * (ringR - 4.5), sa * (ringR - 4.5), s.z || 0,
            ca * (ringR + 4.5), sa * (ringR + 4.5), s.z || 0,
            rgb, alpha * 1.15
          );
        }
      }
    }

    // Subtle vertical Z-spine in timeline & layers modes for clear depth reading
    if (this._zMode === "timeline" || this._zMode === "layers") {
      const zMin = this._zMode === "layers" ? -LAYER_Z_SPAN : -58;
      const zMax = this._zMode === "layers" ? LAYER_Z_SPAN : 58;
      const spineRgb = isLight ? [0.22, 0.33, 0.48] : [0.58, 0.72, 0.94];
      pushSeg(0, 0, zMin, 0, 0, zMax, spineRgb, isLight ? 0.30 : 0.20);
    }

    const arr = new Float32Array(verts);
    this._guideVertCount = arr.length / 7;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.guides);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  _uploadNebulaBuffer() {
    const gl = this.gl;
    const isLight = this._theme === "light";
    const focusId = this._hoveredId || this.graph?.selectedId || null;
    const hasSearch = Boolean(this.graph?.searchHits?.size);
    const dimMul = focusId || hasSearch ? 0.45 : 1.0;

    const verts = [];
    for (const neb of this._nebulae3D) {
      const baseRgb = hslToRgb01(neb.hue, isLight ? 48 : 74, isLight ? 46 : 56);
      const wispRgb = hslToRgb01(neb.hue + (neb.isSelf ? 18 : 14), isLight ? 44 : 72, isLight ? 50 : 58);
      const baseAlpha = (isLight ? 0.14 : 0.165) * dimMul;
      const puffs = [
        { dx: 0, dy: 0, dz: 0, rMul: 1.45, aMul: 1.0, rgb: baseRgb, seed: neb.seed },
        { dx: Math.cos(neb.seed * TAU) * neb.radius * 0.46, dy: Math.sin(neb.seed * TAU) * neb.radius * 0.46, dz: neb.radius * 0.16, rMul: 1.08, aMul: 0.72, rgb: wispRgb, seed: neb.seed + 0.31 },
        { dx: -Math.cos(neb.seed * TAU + 0.7) * neb.radius * 0.42, dy: -Math.sin(neb.seed * TAU + 0.7) * neb.radius * 0.42, dz: -neb.radius * 0.16, rMul: 0.98, aMul: 0.66, rgb: baseRgb, seed: neb.seed + 0.67 },
      ];
      for (const pf of puffs) {
        verts.push(
          neb.x + pf.dx,
          neb.y + pf.dy,
          neb.z + pf.dz,
          pf.rgb[0],
          pf.rgb[1],
          pf.rgb[2],
          baseAlpha * pf.aMul,
          neb.radius * pf.rMul,
          pf.seed
        );
      }
    }

    const arr = new Float32Array(verts);
    this._nebulaVertCount = arr.length / 9;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.nebulae);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  _uploadEdgeBuffer() {
    const gl = this.gl;
    const cfg = THEME_CONFIG[this._theme] || THEME_CONFIG.dark;
    const focusId = this._hoveredId || this.graph?.selectedId || null;
    const searchHits = this.graph?.searchHits;
    const hasSearch = Boolean(searchHits && searchHits.size > 0);
    const searchPathEdges = this.graph?.searchPathEdges;
    const isLayers = this._zMode === "layers";
    const nodeById = this.graph?.nodeById;

    const verts = [];
    const pushSeg = (ax, ay, az, bx, by, bz, rgba0, rgba1 = rgba0) => {
      verts.push(ax, ay, az, rgba0[0], rgba0[1], rgba0[2], rgba0[3]);
      verts.push(bx, by, bz, rgba1[0], rgba1[1], rgba1[2], rgba1[3]);
    };

    for (let i = 0; i < this._visibleEdges.length; i += 1) {
      const { edge, srcId, dstId } = this._visibleEdges[i];
      const a = this._currentCoords.get(srcId);
      const b = this._currentCoords.get(dstId);
      if (!a || !b) continue;

      const isFocusEdge = Boolean(focusId && (srcId === focusId || dstId === focusId));
      const isSearchEdge = Boolean(
        searchPathEdges?.has?.(edge.id) ||
          (hasSearch && searchHits.has(srcId) && searchHits.has(dstId))
      );
      const isDup = edge.kind === "duplicate";
      const isSup = edge.kind === "supersedes";
      const isProj = edge.kind === "projection" || Boolean(edge.meta?.projected_conversation);
      const isEp = edge.kind === "episode_thread";
      const isHoveredEdge = Boolean(this._hoveredEdge && this._hoveredEdge.id === edge.id);

      // X-Ray duplicate edges arch gracefully in 3D so they pop off the plane and are easy to inspect
      if (isDup) {
        const col = [...cfg.edgeDuplicate];
        if (isHoveredEdge) col[3] = 1.0;
        else if (focusId && !isFocusEdge) col[3] *= 0.45;
        const archPts = sampleDuplicateArchPoints(a, b, 6);
        for (let s = 1; s < archPts.length; s += 1) {
          const prevPt = archPts[s - 1];
          const nextPt = archPts[s];
          pushSeg(prevPt.x, prevPt.y, prevPt.z, nextPt.x, nextPt.y, nextPt.z, col);
        }
        continue;
      }

      let c0 = cfg.edgeBase;
      let c1 = c0;

      if (isSearchEdge) {
        c0 = c1 = cfg.edgeSearch;
      } else if (isFocusEdge || isHoveredEdge) {
        c0 = c1 = isSup ? cfg.edgeSupersedes : isProj ? cfg.edgeProjection : cfg.edgeFocus;
      } else if (isSup) {
        c0 = c1 = cfg.edgeSupersedes;
      } else if (isProj) {
        c0 = c1 = cfg.edgeProjection;
      } else if (isEp) {
        c0 = c1 = cfg.edgeEpisode;
      } else if (isLayers && Math.abs(a.z - b.z) > LAYER_Z_SPAN * 0.55) {
        // Highlight vertical cross-layer evidence/knowledge beams in Layers mode
        const srcNode = edge.srcNode || nodeById?.get?.(srcId);
        const dstNode = edge.dstNode || nodeById?.get?.(dstId);
        const touchesTop =
          (a.z > LAYER_Z_SPAN * 0.5) || (b.z > LAYER_Z_SPAN * 0.5) ||
          isKnowledgeNode(srcNode) || isKnowledgeNode(dstNode);
        c0 = c1 = touchesTop ? cfg.edgeCrossLayerTop : cfg.edgeCrossLayer;
      } else if (edge.kind === "knowledge_evidence" || edge.kind === "knowledge_entity" || edge.kind === "knowledge_memory") {
        c0 = c1 = cfg.edgeKnowledge;
      }

      // Dim non-ego / non-search edges cleanly
      let alphaMul = 1.0;
      if (focusId && !isFocusEdge && !isHoveredEdge) {
        alphaMul = 0.24;
      } else if (hasSearch && !isSearchEdge && !isFocusEdge) {
        alphaMul = 0.26;
      }

      pushSeg(
        a.x, a.y, a.z,
        b.x, b.y, b.z,
        [c0[0], c0[1], c0[2], c0[3] * alphaMul],
        [c1[0], c1[1], c1[2], c1[3] * alphaMul]
      );
    }

    const arr = new Float32Array(verts);
    this._edgeVertCount = arr.length / 7;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.edges);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  _uploadStarBuffer() {
    const gl = this.gl;
    const cfg = THEME_CONFIG[this._theme] || THEME_CONFIG.dark;
    const focusId = this._hoveredId || this.graph?.selectedId || null;
    const focusAdj = focusId ? this.graph?.adjacency?.get?.(focusId) : null;
    const searchHits = this.graph?.searchHits;
    const hasSearch = Boolean(searchHits && searchHits.size > 0);
    const xrayOn = Boolean(this.graph?.xrayMode || this.graph?.onlyIssues);
    const dupNodes = this.graph?.duplicateNodes;

    const count = this._visibleNodes.length;
    const data = new Float32Array(count * 10);

    for (let i = 0; i < count; i += 1) {
      const n = this._visibleNodes[i];
      const pt = this._currentCoords.get(n.id);
      if (!pt) continue;

      const temporal = this._getNodeTemporal(n);
      const isFocused = Boolean(focusId && n.id === focusId);
      const isSelected = Boolean(this.graph?.selectedId && n.id === this.graph.selectedId);
      const isNeighbor = Boolean(focusAdj && focusAdj.has(n.id));
      const isSearchHit = Boolean(hasSearch && searchHits.has(n.id));
      const hasIssue = Boolean(
        xrayOn && ((n.issues && n.issues.length > 0) || dupNodes?.has?.(n.id))
      );

      let alpha = temporal.supersededGhost ? 0.36 : 1.0;
      if (focusId && !isFocused && !isSelected && !isNeighbor) {
        alpha *= 0.28;
      } else if (hasSearch && !isSearchHit && !isFocused && !isSelected) {
        alpha *= 0.28;
      }

      let ringFlags = 0;
      if (isFocused || isSelected) ringFlags = 1;
      else if (isSearchHit) ringFlags = 2;
      else if (hasIssue) ringFlags = 3;
      else if (temporal.historicalActive) ringFlags = 4;

      const hex = cfg.kinds[n.kind] || cfg.kinds.fact;
      const rgb = hexToRgb01(hex);
      const baseSize = computeStarSize(n);
      const size = isFocused || isSelected ? baseSize * 1.24 : isSearchHit ? baseSize * 1.16 : baseSize;
      const phase = Number.isFinite(n.twinklePhase) ? n.twinklePhase : hashString(n.id) * TAU;

      const o = i * 10;
      data[o] = pt.x;
      data[o + 1] = pt.y;
      data[o + 2] = pt.z;
      data[o + 3] = rgb[0];
      data[o + 4] = rgb[1];
      data[o + 5] = rgb[2];
      data[o + 6] = alpha;
      data[o + 7] = size;
      data[o + 8] = ringFlags;
      data[o + 9] = phase;
    }

    this._starVertCount = count;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.stars);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW);
  }

  _getLiveCorePos(node) {
    const base = this._currentCoords.get(node.id) || { x: 0, y: 0, z: 0 };
    const core = this.graph?.galaxyState?.core;
    if (!core || this._visibleCoreNodes.length < 2 || node.pinnedPos) {
      return base;
    }
    const isBoiser = node.id === core.boiserNode?.id || node.kind === "core_boiser";
    const xyScale = this._layout?.xyScale || 1;
    const rawR = Math.max(24, Number(core.binaryRadius) || 68);
    const orbitR = clamp(rawR * xyScale * 1.25, 6.8, 16.5);
    const omega = Number.isFinite(core.omega) ? core.omega : 0.24;
    const baseAng = Number.isFinite(core.baseAngle) ? core.baseAngle : 0.4;
    const moving = !this.graph?.reducedMotion && !this.graph?.physicsPaused;
    const theta = baseAng + (moving ? this._clockSec * omega : 0);
    const sign = isBoiser ? -1 : 1;
    const zTilt = this._zMode === "semantic" ? Math.sin(theta) * orbitR * 0.22 * sign : 0;

    return {
      x: Math.cos(theta) * orbitR * sign,
      y: Math.sin(theta) * orbitR * sign,
      z: base.z + zTilt,
    };
  }

  _uploadCoreBuffer() {
    const gl = this.gl;
    if (!gl || !this._buffers?.core) return;
    if (!this._visibleCoreNodes.length) {
      this._coreVertCount = 0;
      return;
    }

    const core = this.graph?.galaxyState?.core;
    const focusId = this._hoveredId || this.graph?.selectedId || null;
    const coreIds = resolveCoreIds(this.graph);
    const alpha = focusId && !coreIds.has(focusId) ? 0.56 : 1.0;

    // 2 triangles (6 vertices) per black hole quad; live 3D centers uploaded via uniforms (0 VBO churn!)
    const corners = [
      [-1, -1], [1, -1], [1, 1],
      [-1, -1], [1, 1], [-1, 1],
    ];
    const verts = [];

    for (const node of this._visibleCoreNodes) {
      const isBoiser =
        node.id === core?.boiserNode?.id ||
        node.kind === "core_boiser" ||
        /boiser/i.test(String(node.label || node.id || ""));
      const holeType = isBoiser ? 0.0 : 1.0;
      const isHoveredOrSelected = focusId === node.id || this.graph?.selectedId === node.id;
      const radius = isHoveredOrSelected ? 12.6 : 11.2;

      for (const [cx, cy] of corners) {
        verts.push(cx, cy, radius, holeType, alpha);
      }
    }

    const arr = new Float32Array(verts);
    this._coreVertCount = arr.length / 5;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.core);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  /* ---------- Render Loop & Strict 0-FPS Idle Sleep ---------- */

  _requestRender() {
    if (!this._active || this._destroyed || this._suspended || this._docHidden || this._contextLost) {
      return;
    }
    if (this._rafId !== null) return;
    if (typeof globalThis.requestAnimationFrame === "function") {
      this._rafIsTimeout = false;
      this._rafId = globalThis.requestAnimationFrame(this._boundTick);
    } else {
      this._rafIsTimeout = true;
      this._rafId = setTimeout(() => this._boundTick(nowMs()), 16);
    }
  }

  _cancelFrame() {
    if (this._rafId === null) return;
    if (this._rafIsTimeout) {
      clearTimeout(this._rafId);
    } else if (typeof globalThis.cancelAnimationFrame === "function") {
      globalThis.cancelAnimationFrame(this._rafId);
    }
    this._rafId = null;
    this._rafIsTimeout = false;
  }

  _cancelHoverRaf() {
    if (this._hoverMoveRaf !== null) {
      if (typeof globalThis.cancelAnimationFrame === "function") {
        globalThis.cancelAnimationFrame(this._hoverMoveRaf);
      } else {
        clearTimeout(this._hoverMoveRaf);
      }
      this._hoverMoveRaf = null;
    }
    this._pendingHover = null;
  }

  _stepZMorph(deltaMs) {
    if (!this._morphActive || !this._morphFrom || !this._morphTo) return false;
    this._morphElapsedMs += Math.max(0, deltaMs);
    const rawT = clamp(this._morphElapsedMs / MORPH_DURATION_MS, 0, 1);
    // Cubic ease-out: crisp, tactile deceleration
    const ease = 1 - (1 - rawT) ** 3;

    for (const [id, toPt] of this._morphTo.entries()) {
      const fromPt = this._morphFrom.get(id) || toPt;
      let cur = this._currentCoords.get(id);
      if (!cur) {
        cur = { x: toPt.x, y: toPt.y, z: toPt.z };
        this._currentCoords.set(id, cur);
      }
      cur.x = fromPt.x + (toPt.x - fromPt.x) * ease;
      cur.y = fromPt.y + (toPt.y - fromPt.y) * ease;
      cur.z = fromPt.z + (toPt.z - fromPt.z) * ease;
    }

    this._nebulae3D = this._extractNebulae3D(this._visibleNodes);
    this._buffersDirty = true;

    if (rawT >= 1) {
      this._morphActive = false;
      this._morphFrom = null;
      this._morphTo = null;
      return false;
    }
    return true;
  }

  _tick(timestamp) {
    this._rafId = null;
    this._rafIsTimeout = false;
    if (!this._active || this._destroyed || this._suspended || this._docHidden || this._contextLost) {
      this._idleSleeping = true;
      return;
    }

    const now = Number.isFinite(timestamp) ? timestamp : nowMs();
    const rawDeltaMs = this._lastFrameMs === null ? 16 : Math.max(1, now - this._lastFrameMs);
    this._lastFrameMs = now;
    const dt = clamp(rawDeltaMs * 0.001, 0.001, 0.08);

    if (!this.graph?.reducedMotion && !this.graph?.physicsPaused) {
      this._clockSec += dt;
    }

    const camMoving = this.camera.step(dt);
    const morphing = this._stepZMorph(rawDeltaMs);

    if (this._buffersDirty) {
      this._uploadAllBuffersIfReady();
    }

    this._renderFrame();

    if (this._ambientRemainingMs > 0) {
      this._ambientRemainingMs = Math.max(0, this._ambientRemainingMs - rawDeltaMs);
    }
    const ambientAwake = !this.graph?.reducedMotion && this._ambientRemainingMs > 0;
    const keepRunning = camMoving || morphing || this._pointer.down || ambientAwake;
    if (keepRunning) {
      this._idleSleeping = false;
      this._requestRender();
    } else {
      // Strict 0-FPS idle sleep — zero GPU wakeups on fanless MacBook Air!
      this._lastFrameMs = null;
      this._idleSleeping = true;
    }
  }

  _renderFrame() {
    const gl = this.gl;
    if (!gl || !this._programs || !this._buffers || this._contextLost) return;

    const cfg = THEME_CONFIG[this._theme] || THEME_CONFIG.dark;
    const isLight = this._theme === "light" ? 1.0 : 0.0;
    const reduced = this.graph?.reducedMotion ? 1.0 : 0.0;
    const w = Math.max(1, this.width);
    const h = Math.max(1, this.height);
    const insets = this.graph?.viewportInsets || null;
    const off = computeViewportNdcOffset(w, h, insets);
    const vp = this.camera.getViewProjMatrix(w / h, off.ndcX, off.ndcY);
    const basis = this.camera.getBasisVectors();
    const focalPx = (h * 0.5) / Math.tan((this.camera.fovDeg * Math.PI) / 360);
    const depthSpan = Math.max(180, this.camera.distance * 2.15);

    const bindVao = (vao) => {
      if (vao && typeof gl.bindVertexArray === "function") gl.bindVertexArray(vao);
    };

    let drawCalls = 0;

    // Clear cosmic dark sky / porcelain observatory canvas
    const [cr, cg, cb, ca] = cfg.clearRgba;
    gl.clearColor(cr, cg, cb, ca);
    gl.depthMask(true);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.BLEND);

    // ---- Pass 1a: 3D Celestial Sphere Background Parallax Starfield ----
    if (this._bgStarCount > 0) {
      gl.disable(gl.DEPTH_TEST);
      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, isLight > 0.5 ? gl.ONE_MINUS_SRC_ALPHA : gl.ONE);
      const p = this._programs.bgStar;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform3f(p.uniforms.uCamTarget, this.camera.target[0], this.camera.target[1], this.camera.target[2]);
      gl.uniform1f(p.uniforms.uDpr, this.dpr);
      gl.uniform1f(p.uniforms.uTime, this._clockSec);
      gl.uniform1f(p.uniforms.uIsLight, isLight);
      gl.uniform1f(p.uniforms.uReducedMotion, reduced);
      bindVao(this._vaos?.bgStars);
      gl.drawArrays(gl.POINTS, 0, this._bgStarCount);
      drawCalls += 1;
    }

    // ---- Pass 1b: 3D Depth / Stratum / Tilted Zone K Guide Rings ----
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
    gl.depthMask(false);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

    if (this._guideVertCount > 0) {
      const p = this._programs.line;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform1f(p.uniforms.uDepthSpan, depthSpan);
      bindVao(this._vaos?.guides);
      gl.drawArrays(gl.LINES, 0, this._guideVertCount);
      drawCalls += 1;
    }

    // ---- Pass 2: Volumetric 3D Nebulae ----
    if (this._nebulaVertCount > 0) {
      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, isLight > 0.5 ? gl.ONE_MINUS_SRC_ALPHA : gl.ONE);
      const p = this._programs.nebula;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform1f(p.uniforms.uFocalPx, focalPx);
      gl.uniform1f(p.uniforms.uDpr, this.dpr);
      bindVao(this._vaos?.nebulae);
      gl.drawArrays(gl.POINTS, 0, this._nebulaVertCount);
      drawCalls += 1;
    }

    // ---- Pass 3: 3D Luminous Edges ----
    if (this._edgeVertCount > 0) {
      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      const p = this._programs.line;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform1f(p.uniforms.uDepthSpan, depthSpan);
      bindVao(this._vaos?.edges);
      gl.drawArrays(gl.LINES, 0, this._edgeVertCount);
      drawCalls += 1;
    }

    // ---- Pass 4: 3D Glowing Star Nodes ----
    if (this._starVertCount > 0) {
      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      const p = this._programs.star;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform1f(p.uniforms.uFocalPx, focalPx);
      gl.uniform1f(p.uniforms.uDpr, this.dpr);
      gl.uniform1f(p.uniforms.uDepthSpan, depthSpan);
      gl.uniform1f(p.uniforms.uTime, this._clockSec);
      gl.uniform1f(p.uniforms.uIsLight, isLight);
      gl.uniform1f(p.uniforms.uReducedMotion, reduced);
      bindVao(this._vaos?.stars);
      gl.drawArrays(gl.POINTS, 0, this._starVertCount);
      drawCalls += 1;
    }

    // ---- Pass 5: 3D Binary Black Hole Core (BOISER x Hakimi) ----
    if (this._coreVertCount > 0) {
      const core = this.graph?.galaxyState?.core;
      let boiserPos = { x: 0, y: 0, z: 0 };
      let hakimiPos = { x: 0, y: 0, z: 0 };
      for (const node of this._visibleCoreNodes) {
        const pos = this._getLiveCorePos(node);
        const isBoiser =
          node.id === core?.boiserNode?.id ||
          node.kind === "core_boiser" ||
          /boiser/i.test(String(node.label || node.id || ""));
        if (isBoiser) boiserPos = pos;
        else hakimiPos = pos;
      }

      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      const p = this._programs.core;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform3f(p.uniforms.uBoiserPos, boiserPos.x, boiserPos.y, boiserPos.z);
      gl.uniform3f(p.uniforms.uHakimiPos, hakimiPos.x, hakimiPos.y, hakimiPos.z);
      gl.uniform3f(p.uniforms.uCamRight, basis.right[0], basis.right[1], basis.right[2]);
      gl.uniform3f(p.uniforms.uCamUp, basis.up[0], basis.up[1], basis.up[2]);
      gl.uniform1f(p.uniforms.uTime, this._clockSec);
      gl.uniform1f(p.uniforms.uCamPitch, this.camera.pitch);
      gl.uniform1f(p.uniforms.uIsLight, isLight);
      gl.uniform1f(p.uniforms.uReducedMotion, reduced);
      bindVao(this._vaos?.core);
      gl.drawArrays(gl.TRIANGLES, 0, this._coreVertCount);
      drawCalls += 1;
    }

    if (typeof gl.bindVertexArray === "function") gl.bindVertexArray(null);
    this._lastDrawCalls = drawCalls;

    // ---- Pass 6: Crisp 2D Retina Overlay (Labels, Reticles, Projections for Picking) ----
    this._updateProjectionsAndOverlay(vp, w, h, insets, off);
  }

  /* ---------- Pass 6: Projection Cache + Crisp 2D Retina Overlay ---------- */

  _clearOverlay() {
    if (!this.overlayCtx || !this.overlayCanvas) return;
    this.overlayCtx.save();
    this.overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
    this.overlayCtx.clearRect(0, 0, this.overlayCanvas.width || 0, this.overlayCanvas.height || 0);
    this.overlayCtx.restore();
  }

  _updateProjectionsAndOverlay(vp, width, height, insets, off) {
    // 1. Project visible stars & binary cores into cached arrays for instant magnetic picking
    const projectedNodes = [];
    const projById = new Map();

    for (let i = 0; i < this._visibleCoreNodes.length; i += 1) {
      const n = this._visibleCoreNodes[i];
      const pos = this._getLiveCorePos(n);
      const pr = this.camera.projectPoint(pos.x, pos.y, pos.z, width, height, insets, vp);
      const item = {
        node: n,
        sx: pr.sx,
        sy: pr.sy,
        depth: pr.depth,
        visible: pr.visible,
        radiusPx: clamp(11.5 * pr.scale * 0.42, 12, 30),
        isCore: true,
      };
      projectedNodes.push(item);
      projById.set(n.id, item);
    }

    for (let i = 0; i < this._visibleNodes.length; i += 1) {
      const n = this._visibleNodes[i];
      const pt = this._currentCoords.get(n.id);
      if (!pt) continue;
      const pr = this.camera.projectPoint(pt.x, pt.y, pt.z, width, height, insets, vp);
      const item = {
        node: n,
        sx: pr.sx,
        sy: pr.sy,
        depth: pr.depth,
        visible: pr.visible,
        radiusPx: clamp(computeStarSize(n) * 0.56 * pr.scale * 0.5, 2.4, 15),
        isCore: false,
      };
      projectedNodes.push(item);
      projById.set(n.id, item);
    }
    this._projectedNodes = projectedNodes;

    // Project interactive edges (duplicate / episode_thread / projected_conversation) for picking
    const projectedEdges = [];
    for (let i = 0; i < this._visibleEdges.length; i += 1) {
      const { edge, srcId, dstId } = this._visibleEdges[i];
      if (!isInteractiveEdge(edge)) continue;
      if (edge.kind === "duplicate") {
        // Project the exact same 6-segment 3D Bezier arch drawn by `_uploadEdgeBuffer`
        const a = this._currentCoords.get(srcId);
        const b = this._currentCoords.get(dstId);
        if (!a || !b) continue;
        const archPts = sampleDuplicateArchPoints(a, b, 6);
        let prevPr = this.camera.projectPoint(archPts[0].x, archPts[0].y, archPts[0].z, width, height, insets, vp);
        for (let s = 1; s < archPts.length; s += 1) {
          const pt = archPts[s];
          const nextPr = this.camera.projectPoint(pt.x, pt.y, pt.z, width, height, insets, vp);
          if (prevPr.visible || nextPr.visible) {
            projectedEdges.push({
              edge,
              x0: prevPr.sx,
              y0: prevPr.sy,
              x1: nextPr.sx,
              y1: nextPr.sy,
              depth: (prevPr.depth + nextPr.depth) * 0.5,
              interactive: true,
            });
          }
          prevPr = nextPr;
        }
        continue;
      }
      const pa = projById.get(srcId);
      const pb = projById.get(dstId);
      if (!pa || !pb || (!pa.visible && !pb.visible)) continue;
      projectedEdges.push({
        edge,
        x0: pa.sx,
        y0: pa.sy,
        x1: pb.sx,
        y1: pb.sy,
        depth: (pa.depth + pb.depth) * 0.5,
        interactive: true,
      });
    }
    this._projectedEdges = projectedEdges;

    // 2. Paint 2D Retina Overlay with ScreenOccupancyGrid de-collision
    const ctx = this.overlayCtx;
    if (!ctx) return;

    const cfg = THEME_CONFIG[this._theme] || THEME_CONFIG.dark;
    const isLight = this._theme === "light";
    const grid = this._screenGrid;
    grid.reset(width, height);

    ctx.save();
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const safeMinX = (off?.safeLeft || 0) + 6;
    const safeMaxX = width - (off?.safeRight || 0) - 6;
    const safeMinY = (off?.safeTop || 0) + 6;
    const safeMaxY = height - (off?.safeBottom || 0) - 6;

    const inSafe = (x, y, pad = 0) =>
      x >= safeMinX - pad && x <= safeMaxX + pad && y >= safeMinY - pad && y <= safeMaxY + pad;

    const depthAlpha = (depth) => {
      const ratio = depth / Math.max(40, this.camera.distance);
      return clamp(1.38 - ratio * 0.44, 0.36, 1.0);
    };

    const drawReticle = (sx, sy, radius, color, primary) => {
      const r = clamp(radius, 9, 26);
      const rot = primary && !this.graph?.reducedMotion ? this._clockSec * 0.45 : 0;
      ctx.save();
      ctx.translate(sx, sy);
      ctx.rotate(rot);
      ctx.strokeStyle = color;
      ctx.lineWidth = primary ? 1.5 : 1.15;
      ctx.lineCap = "round";
      const arcHalf = primary ? 0.32 : 0.25;
      for (let i = 0; i < 4; i += 1) {
        const mid = Math.PI * 0.25 + i * Math.PI * 0.5;
        ctx.beginPath();
        ctx.arc(0, 0, r, mid - arcHalf, mid + arcHalf);
        ctx.stroke();
      }
      if (primary) {
        ctx.beginPath();
        for (let i = 0; i < 4; i += 1) {
          const ang = i * Math.PI * 0.5;
          ctx.moveTo(Math.cos(ang) * r * 0.72, Math.sin(ang) * r * 0.72);
          ctx.lineTo(Math.cos(ang) * r * 1.16, Math.sin(ang) * r * 1.16);
        }
        ctx.stroke();
      }
      ctx.restore();
    };

    const drawOutlinedText = (text, x, y, font, fillColor, alpha = 1, align = "center") => {
      ctx.save();
      ctx.font = font;
      ctx.textAlign = align;
      ctx.textBaseline = "middle";
      ctx.globalAlpha = clamp(alpha, 0, 1);
      ctx.lineJoin = "round";
      ctx.lineWidth = isLight ? 3.2 : 3.6;
      ctx.strokeStyle = cfg.labelHalo;
      ctx.strokeText(text, x, y);
      ctx.fillStyle = fillColor;
      ctx.fillText(text, x, y);
      ctx.restore();
    };

    const tryPlaceLabel = (text, x, y, font, fillColor, alpha = 1, align = "center", force = false) => {
      if (!text) return false;
      ctx.font = font;
      const tw = Math.ceil(ctx.measureText(text).width);
      const th = 15;
      const bx = align === "left" ? x : align === "right" ? x - tw : x - tw * 0.5;
      const by = y - th * 0.5;
      if (!force) {
        if (bx < safeMinX || bx + tw > safeMaxX || by < safeMinY || by + th > safeMaxY) return false;
        if (grid.overlapsRect(bx, by, tw, th, 6, 4)) return false;
      }
      grid.insertRect(bx, by, tw, th);
      drawOutlinedText(text, x, y, font, fillColor, alpha, align);
      return true;
    };

    // Priority 1: Hovered / Selected star magnetic reticle + label
    const selectedId = this.graph?.selectedId || null;
    const hoveredId = this._hoveredId || null;

    if (selectedId) {
      const sp = projById.get(selectedId);
      if (sp?.visible) {
        drawReticle(sp.sx, sp.sy, sp.radiusPx + 7, cfg.reticleSelect, true);
        const lbl = shortLabel(sp.node.label || sp.node.raw_id || sp.node.id, 22);
        tryPlaceLabel(
          lbl,
          sp.sx,
          sp.sy - sp.radiusPx - 16,
          `600 12px ${FONT_SANS}`,
          cfg.labelPriority,
          1,
          "center",
          true
        );
      }
    }

    if (hoveredId && hoveredId !== selectedId) {
      const hp = projById.get(hoveredId);
      if (hp?.visible) {
        drawReticle(hp.sx, hp.sy, hp.radiusPx + 6, cfg.reticleHover, false);
        const lbl = shortLabel(hp.node.label || hp.node.raw_id || hp.node.id, 22);
        tryPlaceLabel(
          lbl,
          hp.sx,
          hp.sy - hp.radiusPx - 14,
          `550 11.5px ${FONT_SANS}`,
          cfg.labelPriority,
          0.96,
          "center",
          true
        );
      }
    }

    // Priority 2: Binary Black Hole Core Nameplates (BOISER & 哈基米) + subtle tidal arc
    const core = this.graph?.galaxyState?.core;
    if (this._visibleCoreNodes.length === 2) {
      const pa = projById.get(this._visibleCoreNodes[0].id);
      const pb = projById.get(this._visibleCoreNodes[1].id);
      if (pa?.visible && pb?.visible) {
        ctx.save();
        let strokeStyle = isLight ? "rgba(134, 25, 143, 0.40)" : "rgba(240, 171, 252, 0.42)";
        if (typeof ctx.createLinearGradient === "function") {
          const grad = ctx.createLinearGradient(pa.sx, pa.sy, pb.sx, pb.sy);
          grad.addColorStop(0, isLight ? "rgba(180, 83, 9, 0.40)" : "rgba(252, 211, 77, 0.42)");
          grad.addColorStop(0.5, isLight ? "rgba(2, 132, 199, 0.26)" : "rgba(147, 197, 253, 0.28)");
          grad.addColorStop(1, isLight ? "rgba(134, 25, 143, 0.42)" : "rgba(240, 171, 252, 0.42)");
          strokeStyle = grad;
        }
        ctx.strokeStyle = strokeStyle;
        ctx.lineWidth = 1.25;
        ctx.setLineDash?.([4, 4]);
        ctx.beginPath();
        ctx.moveTo(pa.sx, pa.sy);
        ctx.lineTo(pb.sx, pb.sy);
        ctx.stroke();
        ctx.restore();
      }
    }
    const coreLabelEntries = [];
    for (const cNode of this._visibleCoreNodes) {
      const cp = projById.get(cNode.id);
      if (!cp?.visible || !inSafe(cp.sx, cp.sy, 32)) continue;
      const isBoiser =
        cNode.id === core?.boiserNode?.id ||
        cNode.kind === "core_boiser" ||
        /boiser/i.test(String(cNode.label || cNode.id || ""));
      coreLabelEntries.push({
        isBoiser,
        label: isBoiser ? "BOISER" : "哈基米",
        accent: isBoiser
          ? isLight ? "#b45309" : "#fcd34d"
          : isLight ? "#86198f" : "#f0abfc",
        font: isLight ? `600 11.5px ${FONT_SERIF}` : `600 11.5px ${FONT_SANS}`,
        x: cp.sx,
        y: cp.sy + cp.radiusPx + 14,
      });
    }
    // Separate BOISER / 哈基米 labels cleanly at edge-on angles so they never overlap
    if (coreLabelEntries.length === 2) {
      const [e0, e1] = coreLabelEntries;
      const dx = e1.x - e0.x;
      const dy = e1.y - e0.y;
      if (Math.abs(dx) < 68 && Math.abs(dy) < 22) {
        const leftFirst = Math.abs(dx) >= 2 ? e0.x <= e1.x : e0.isBoiser;
        const leftEntry = leftFirst ? e0 : e1;
        const rightEntry = leftFirst ? e1 : e0;
        const midX = (leftEntry.x + rightEntry.x) * 0.5;
        leftEntry.x = midX - 38;
        rightEntry.x = midX + 38;
        if (Math.abs(dx) < 24) {
          leftEntry.y -= 4;
          rightEntry.y += 4;
        }
      }
    }
    for (const entry of coreLabelEntries) {
      tryPlaceLabel(entry.label, entry.x, entry.y, entry.font, entry.accent, 0.96, "center", true);
    }

    // Priority 3: Search Hit Badges & Labels
    const searchHits = this.graph?.searchHits;
    if (searchHits && searchHits.size > 0) {
      const hits = [];
      for (const [nid, info] of searchHits.entries()) {
        const sp = projById.get(nid);
        if (!sp?.visible || !inSafe(sp.sx, sp.sy, 12)) continue;
        hits.push({ sp, rank: Number(info?.rank || 99) });
      }
      hits.sort((a, b) => a.rank - b.rank);
      for (const { sp, rank } of hits.slice(0, 12)) {
        drawReticle(sp.sx, sp.sy, sp.radiusPx + 6, cfg.searchRing, false);
        const text = `#${rank} ${shortLabel(sp.node.label || sp.node.id, 14)}`;
        const font = `600 11px ${FONT_SANS}`;
        ctx.font = font;
        const tw = Math.ceil(ctx.measureText(text).width) + 12;
        const th = 19;
        const bx = sp.sx - tw * 0.5;
        const by = sp.sy - sp.radiusPx - 24;
        if (bx >= safeMinX && bx + tw <= safeMaxX && by >= safeMinY && by + th <= safeMaxY && !grid.overlapsRect(bx, by, tw, th, 4, 3)) {
          grid.insertRect(bx, by, tw, th);
          ctx.save();
          drawRoundedRect(ctx, bx, by, tw, th, 6);
          ctx.fillStyle = cfg.searchBadgeBg;
          ctx.fill();
          ctx.strokeStyle = cfg.searchBadgeBorder;
          ctx.lineWidth = 1;
          ctx.stroke();
          ctx.fillStyle = cfg.searchBadgeText;
          ctx.font = font;
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(text, sp.sx, by + th * 0.5 + 0.5);
          ctx.restore();
        }
      }
    }

    // Priority 4: Stratum / Timeline / Zone K Guide Ring Labels
    const bounds = this._layout?.bounds || { maxX: WORLD_TARGET_RADIUS };
    const ringLabelR = clamp(
      Math.max(Math.abs(bounds.minX || 0), Math.abs(bounds.maxX || 0), 76) * 1.06,
      74,
      152
    );
    const camBasis = this.camera.getBasisVectors();
    for (const s of this._strata) {
      if (!s?.label) continue;
      // Place ring label on the camera-right outer edge of the ring so it stays neatly anchored
      const lx = camBasis.right[0] * ringLabelR;
      const ly = camBasis.right[1] * ringLabelR;
      const ang = Math.atan2(ly, lx);
      const lz = (s.z || 0) + (s.tilt ? Math.sin(ang + (s.tiltPhase || 0)) * s.tilt : 0);
      const pr = this.camera.projectPoint(lx, ly, lz, width, height, insets, vp);
      if (!pr.visible) continue;
      const col = isLight ? cfg.labelMuted : s.color || cfg.labelMuted;
      const font = `550 10.5px ${FONT_SANS}`;
      tryPlaceLabel(s.label, pr.sx + 6, pr.sy, font, col, depthAlpha(pr.depth) * 0.88, "left", false);
    }

    // Priority 5: 3D Nebula / Topic Cluster Labels (depth-sorted nearest-first, floated above cluster stars)
    const quiet = Boolean(selectedId || hoveredId || (searchHits && searchHits.size > 0));
    const nebCandidates = [];
    for (const neb of this._nebulae3D) {
      if (!neb.name) continue;
      const pr = this.camera.projectPoint(neb.x, neb.y, neb.z + neb.radius * 0.42, width, height, insets, vp);
      const labelY = pr.sy - 18;
      if (!pr.visible || !inSafe(pr.sx, labelY, 10)) continue;
      nebCandidates.push({ neb, pr, labelY });
    }
    nebCandidates.sort((a, b) => a.pr.depth - b.pr.depth);
    for (const { neb, pr, labelY } of nebCandidates) {
      const col = isLight
        ? `hsl(${Math.round(neb.hue)}, 46%, 32%)`
        : `hsl(${Math.round(neb.hue)}, 78%, 78%)`;
      const alpha = depthAlpha(pr.depth) * (quiet ? 0.42 : 0.86);
      const font = isLight ? `600 11.5px ${FONT_SERIF}` : `600 11.5px ${FONT_SANS}`;
      tryPlaceLabel(shortLabel(neb.name, 14), pr.sx, labelY, font, col, alpha, "center", false);
    }

    // Priority 6: Prominent Entity / Landmark Star Labels when zoomed in
    const equivZoom = this.camera.getEquivalentZoom();
    if (equivZoom >= 1.15 && !quiet) {
      const landmarks = [];
      for (let i = 0; i < projectedNodes.length; i += 1) {
        const item = projectedNodes[i];
        if (item.isCore || !item.visible || !inSafe(item.sx, item.sy)) continue;
        const n = item.node;
        const isLandmark = n.kind === "entity" || n.pinned || n.kind === "knowledge_doc" || (n.degree || 0) >= 4;
        if (!isLandmark || !n.label) continue;
        landmarks.push(item);
      }
      landmarks.sort((a, b) => a.depth - b.depth);
      const cap = equivZoom >= 2.0 ? 22 : 12;
      let placed = 0;
      for (const item of landmarks) {
        if (placed >= cap) break;
        const ok = tryPlaceLabel(
          shortLabel(item.node.label, 14),
          item.sx,
          item.sy - item.radiusPx - 10,
          `500 10.5px ${FONT_SANS}`,
          cfg.labelText,
          depthAlpha(item.depth) * 0.82,
          "center",
          false
        );
        if (ok) placed += 1;
      }
    }

    ctx.restore();
  }

  /* ---------- Camera Fit & Zoom Upgrade Hook ---------- */

  _fitCameraInternal(immediate = false) {
    const bounds = this._layout?.bounds || {
      cx: 0,
      cy: 0,
      cz: 0,
      radius: WORLD_TARGET_RADIUS,
    };
    this.camera.fitBounds(bounds, this.width, this.height, this.graph?.viewportInsets || null, { immediate });
    this._lastReportedZoom = this.camera.getEquivalentZoom();
  }

  _notifyZoomIfNeeded(forceCheck = false) {
    const equivZoom = this.camera.getEquivalentZoom();
    const crossedFullThreshold = equivZoom >= 1.22 && this._lastReportedZoom < 1.22;
    const significantDelta = Math.abs(equivZoom - this._lastReportedZoom) >= 0.04;
    if (crossedFullThreshold || (forceCheck && equivZoom >= 1.22) || significantDelta) {
      this._lastReportedZoom = equivZoom;
      this.graph?.callbacks?.onZoomChange?.(equivZoom, 1 / Math.max(1e-3, this.camera._goalDist));
    }
  }

  /* ---------- Pointer, Wheel, Touch & Context Event Handling ---------- */

  _bindContextEvents() {
    if (this._contextListenersBound || !this.canvas) return;
    this.canvas.addEventListener?.("webglcontextlost", this._onContextLost, false);
    this.canvas.addEventListener?.("webglcontextrestored", this._onContextRestored, false);
    this._contextListenersBound = true;
  }

  _unbindContextEvents() {
    if (!this._contextListenersBound || !this.canvas) return;
    this.canvas.removeEventListener?.("webglcontextlost", this._onContextLost);
    this.canvas.removeEventListener?.("webglcontextrestored", this._onContextRestored);
    this._contextListenersBound = false;
  }

  _bindEvents() {
    if (this._listenersBound || !this.canvas) return;
    const c = this.canvas;
    c.addEventListener?.("pointerdown", this._onPointerDown);
    c.addEventListener?.("pointerleave", this._onPointerLeave);
    c.addEventListener?.("wheel", this._onWheel, { passive: false });
    c.addEventListener?.("dblclick", this._onDblClick);
    c.addEventListener?.("contextmenu", this._onContextMenu);

    if (typeof window !== "undefined") {
      window.addEventListener?.("pointermove", this._onPointerMove);
      window.addEventListener?.("pointerup", this._onPointerUp);
      window.addEventListener?.("pointercancel", this._onPointerUp);
    }
    if (typeof document !== "undefined") {
      document.addEventListener?.("visibilitychange", this._onVisibilityChange);
    }
    if (typeof ResizeObserver !== "undefined" && c && !this._resizeObserver) {
      try {
        this._resizeObserver = new ResizeObserver(() => this.resize());
        this._resizeObserver.observe(c);
      } catch {
        this._resizeObserver = null;
      }
    }
    if (c.style) c.style.cursor = "grab";
    this._listenersBound = true;
  }

  _unbindEvents() {
    if (!this._listenersBound || !this.canvas) return;
    const c = this.canvas;
    c.removeEventListener?.("pointerdown", this._onPointerDown);
    c.removeEventListener?.("pointerleave", this._onPointerLeave);
    c.removeEventListener?.("wheel", this._onWheel);
    c.removeEventListener?.("dblclick", this._onDblClick);
    c.removeEventListener?.("contextmenu", this._onContextMenu);

    if (typeof window !== "undefined") {
      window.removeEventListener?.("pointermove", this._onPointerMove);
      window.removeEventListener?.("pointerup", this._onPointerUp);
      window.removeEventListener?.("pointercancel", this._onPointerUp);
    }
    if (typeof document !== "undefined") {
      document.removeEventListener?.("visibilitychange", this._onVisibilityChange);
    }
    if (this._resizeObserver) {
      try {
        this._resizeObserver.disconnect();
      } catch {
        // Ignore observer disconnect errors
      }
      this._resizeObserver = null;
    }
    this._listenersBound = false;
  }

  _getLocalPos(ev) {
    const rect =
      typeof this.canvas?.getBoundingClientRect === "function"
        ? this.canvas.getBoundingClientRect()
        : { left: 0, top: 0 };
    return {
      sx: (ev.clientX || 0) - (rect.left || 0),
      sy: (ev.clientY || 0) - (rect.top || 0),
    };
  }

  _handlePointerDown(ev) {
    if (!this._active || this._suspended) return;
    const { sx, sy } = this._getLocalPos(ev);
    const pid = ev.pointerId ?? 0;
    this._activePointers.set(pid, { x: sx, y: sy });

    if (this._activePointers.size === 2) {
      // Transition cleanly into 2-finger pinch + pan gesture
      const pts = [...this._activePointers.values()];
      this._pointer.down = true;
      this._pointer.mode = "pinch";
      this._pointer.moved = true;
      this._pointer.pinchDist = Math.max(1, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
      this._pointer.pinchMidX = (pts[0].x + pts[1].x) * 0.5;
      this._pointer.pinchMidY = (pts[0].y + pts[1].y) * 0.5;
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      return;
    }

    const isPan = ev.button === 2 || ev.button === 1 || (ev.button === 0 && Boolean(ev.shiftKey));
    if (ev.button !== 0 && !isPan) return;

    this._pointer.down = true;
    this._pointer.pointerId = pid;
    this._pointer.mode = isPan ? "pan" : "orbit";
    this._pointer.startX = sx;
    this._pointer.startY = sy;
    this._pointer.lastX = sx;
    this._pointer.lastY = sy;
    this._pointer.moved = false;

    if (this.canvas?.style) this.canvas.style.cursor = "grabbing";
    this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
  }

  _handlePointerMove(ev) {
    if (!this._active || this._suspended) return;
    const { sx, sy } = this._getLocalPos(ev);
    const pid = ev.pointerId ?? 0;

    if (this._activePointers.has(pid)) {
      this._activePointers.set(pid, { x: sx, y: sy });
    }

    if (this._pointer.down && this._pointer.mode === "pinch" && this._activePointers.size >= 2) {
      const pts = [...this._activePointers.values()];
      const dist = Math.max(1, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
      const midX = (pts[0].x + pts[1].x) * 0.5;
      const midY = (pts[0].y + pts[1].y) * 0.5;
      const panDx = midX - this._pointer.pinchMidX;
      const panDy = midY - this._pointer.pinchMidY;
      if (panDx || panDy) this.camera.pan(panDx, panDy, this.width, this.height);
      const ratio = this._pointer.pinchDist / dist;
      if (Number.isFinite(ratio) && Math.abs(ratio - 1) > 0.002) {
        this.camera.dolly(ratio);
        this._notifyZoomIfNeeded();
      }
      this._pointer.pinchDist = dist;
      this._pointer.pinchMidX = midX;
      this._pointer.pinchMidY = midY;
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      return;
    }

    if (this._pointer.down && pid === this._pointer.pointerId) {
      const dx = sx - this._pointer.lastX;
      const dy = sy - this._pointer.lastY;
      if (!this._pointer.moved && Math.hypot(sx - this._pointer.startX, sy - this._pointer.startY) >= 5) {
        this._pointer.moved = true;
        if (this._hoveredId || this._hoveredEdge) {
          this._setHovered(null, null, sx, sy, ev.clientX || 0, ev.clientY || 0);
        }
      }
      if (this._pointer.moved && (dx || dy)) {
        if (this._pointer.mode === "pan") {
          this.camera.pan(dx, dy, this.width, this.height);
        } else {
          this.camera.orbit(dx, dy);
        }
        this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      }
      this._pointer.lastX = sx;
      this._pointer.lastY = sy;
      return;
    }

    // Hover picking (rAF-throttled)
    this._pendingHover = {
      sx,
      sy,
      clientX: ev.clientX || 0,
      clientY: ev.clientY || 0,
      target: ev.target,
    };
    if (this._hoverMoveRaf === null) {
      const flush = () => {
        this._hoverMoveRaf = null;
        const p = this._pendingHover;
        this._pendingHover = null;
        if (p && this._active && !this._suspended && !this._pointer.down) {
          this._processHover(p);
        }
      };
      if (typeof globalThis.requestAnimationFrame === "function") {
        this._hoverMoveRaf = globalThis.requestAnimationFrame(flush);
      } else {
        flush();
      }
    }
  }

  _processHover(p) {
    const overHud = Boolean(p.target && typeof p.target.closest === "function" && p.target.closest(".hud-island"));
    if (
      overHud ||
      (p.target && p.target !== this.canvas) ||
      p.sx < 0 ||
      p.sy < 0 ||
      p.sx > this.width ||
      p.sy > this.height
    ) {
      if (this._hoveredId || this._hoveredEdge) {
        this._setHovered(null, null, 0, 0, 0, 0);
      }
      return;
    }

    const hitNode = pickNode3D(p.sx, p.sy, this._projectedNodes, 14);
    const hitEdge = hitNode ? null : pickEdge3D(p.sx, p.sy, this._projectedEdges, 9);
    this._setHovered(hitNode, hitEdge, p.sx, p.sy, p.clientX, p.clientY);
  }

  _setHovered(node, edge, sx, sy, clientX, clientY) {
    const nextNodeId = node ? node.id : null;
    const nextEdgeId = edge ? edge.id : null;
    const prevEdgeId = this._hoveredEdge ? this._hoveredEdge.id : null;

    if (nextNodeId !== this._hoveredId || nextEdgeId !== prevEdgeId) {
      this._hoveredId = nextNodeId;
      this._hoveredEdge = edge || null;
      if (this.canvas?.style) {
        this.canvas.style.cursor = node || edge ? "pointer" : this._pointer.down ? "grabbing" : "grab";
      }
      this._buffersDirty = true;
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }

    // Match ConstellationGraph's exact `onHover(node, edge, sx, sy, clientX, clientY)` contract
    if (typeof this.graph?.callbacks?.onHover === "function") {
      this.graph.callbacks.onHover(node || null, edge || null, sx, sy, clientX, clientY);
    }
  }

  _handlePointerUp(ev) {
    const pid = ev?.pointerId ?? 0;
    this._activePointers.delete(pid);
    if (!this._pointer.down) return;
    if (this._pointer.mode === "pinch") {
      if (this._activePointers.size === 0) {
        this._pointer.down = false;
        this._pointer.mode = null;
      }
      return;
    }
    if (ev && pid !== this._pointer.pointerId) return;

    const { moved, startX, startY } = this._pointer;
    const cancelled = ev?.type === "pointercancel";
    this._pointer.down = false;
    this._pointer.pointerId = null;
    this._pointer.mode = null;

    if (this.canvas?.style) {
      this.canvas.style.cursor = this._hoveredId || this._hoveredEdge ? "pointer" : "grab";
    }

    if (!cancelled && !moved && ev && (ev.button === 0 || ev.button === undefined)) {
      const { sx, sy } = this._getLocalPos(ev);
      const clickX = Number.isFinite(sx) ? sx : startX;
      const clickY = Number.isFinite(sy) ? sy : startY;
      const hitNode = pickNode3D(clickX, clickY, this._projectedNodes, 14);
      if (hitNode) {
        this.graph.selectedId = hitNode.id;
        this.graph.callbacks?.onNodeSelect?.(hitNode);
        this._buffersDirty = true;
        this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
        return;
      }
      const hitEdge = pickEdge3D(clickX, clickY, this._projectedEdges, 9);
      if (hitEdge) {
        this.graph.callbacks?.onEdgeClick?.(hitEdge);
        this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
        return;
      }
      // Clicked empty sky -> clear selection
      if (this.graph.selectedId !== null && this.graph.selectedId !== undefined) {
        if (typeof this.graph.clearSelection === "function") {
          this.graph.clearSelection();
        } else {
          this.graph.selectedId = null;
        }
        this.graph.callbacks?.onNodeSelect?.(null);
        this.graph.callbacks?.onCanvasClick?.();
        this._buffersDirty = true;
        this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      }
    }
  }

  _handlePointerLeave() {
    this._cancelHoverRaf();
    if (!this._pointer.down && (this._hoveredId || this._hoveredEdge)) {
      this._setHovered(null, null, 0, 0, 0, 0);
    }
  }

  _handleWheel(ev) {
    if (!this._active || this._suspended) return;
    ev.preventDefault?.();
    const delta = Number(ev.deltaY) || 0;
    if (delta === 0) return;
    const factor = delta < 0 ? 1.12 : 1 / 1.12;
    this.zoomBy(factor);
  }

  _handleDblClick(ev) {
    if (!this._active || this._suspended) return;
    const { sx, sy } = this._getLocalPos(ev);
    const hitNode = pickNode3D(sx, sy, this._projectedNodes, 16);
    if (hitNode) {
      this.graph.selectedId = hitNode.id;
      this.graph.callbacks?.onNodeSelect?.(hitNode);
      this.flyToNode(hitNode.id);
      this._buffersDirty = true;
    }
  }

  _handleContextLost(ev) {
    ev?.preventDefault?.();
    this._contextLost = true;
    this._cancelFrame();
    this._cancelHoverRaf();
    this._idleSleeping = true;
    this._programs = null;
    this._buffers = null;
    this._vaos = null;
  }

  _handleContextRestored() {
    if (this._destroyed || !this.gl) return;
    this._contextLost = false;
    if (!this._active) {
      // Remain lazy while dormant in 2D; next activate() will rebuild GL resources
      return;
    }
    try {
      this._initGLResources();
      this.resize();
      this.syncFromGraph({ refit: false, reason: "context_restored" });
      if (this._active && !this._suspended && !this._docHidden) {
        this._lastFrameMs = null;
        this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
      }
    } catch {
      this._contextLost = true;
    }
  }

  _handleVisibilityChange() {
    this._docHidden = typeof document !== "undefined" ? Boolean(document.hidden) : false;
    if (this._docHidden) {
      this._cancelFrame();
      this._idleSleeping = true;
    } else if (this._active && !this._suspended && !this._contextLost) {
      this._lastFrameMs = nowMs();
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }
}
