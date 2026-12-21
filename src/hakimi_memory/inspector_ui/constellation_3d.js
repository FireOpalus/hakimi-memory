/**
 * Hakimi Memory — Pure WebGL2 3D Constellation Renderer (Route A)
 * Batched WebGL passes with one projected overlay. Sleeps between interactions.
 *
 * Consumes `ConstellationGraph` (2D) as the single source of truth for nodes, edges,
 * visibility, temporal state, selection, search hits, X-Ray issues, nebulae, binary core,
 * topicMap (with backend 3rd SVD Z-axis `topic_z` / `node_z`), and viewport insets.
 */

import { computeAdaptiveDpr, ScreenOccupancyGrid } from "./spatial_index.js";
import { isKnowledgeNode } from "./knowledge_ring.js";
import {
  createNebulaCaptions, drawNebulaLeader, nebulaKeywords, nebulaTitle, placeInlineLabels, placeLabels, sideLabels,
} from "./nebula_labels.js";
import { nameTopics } from "./topic_map.js";
import { BinaryWeave, binaryOffset } from "./constellation_3d_binary.js";
import { FocusStreams } from "./constellation_3d_focus.js";
import { STAR_TYPES, starKind } from "./star_types.js";
import { computeStarProfile, paintStarStamp, SPRITE_DRAW_RATIO, starMarker } from "./constellation.js";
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
const STAR_STRIDE = 14;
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
  },
  light: {
    clearRgba: [0xf4 / 255, 0xef / 255, 0xe1 / 255, 1.0], // #f4efe1 archival paper
    labelText: "#1c2738",
    labelPriority: "#0a1220",
    labelMuted: "#4b596e",
    labelHalo: "rgba(244, 239, 225, 0.94)",
    reticleSelect: "#1b2e4b",
    reticleHover: "rgba(30, 52, 84, 0.56)",
    searchRing: "#0284c7",
    searchBadgeBg: "rgba(244, 239, 225, 0.96)",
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

// Degree also includes documents, conversations and display-only affinities.
// Count semantic facts, keeping size stable across filters and zoom tiers.
export function entityMagnitude(node, graph) {
  const meta = node.meta;
  let facts = meta?.fact_count ?? meta?.fact_ids?.length;
  if (!Number.isFinite(facts)) {
    const neighbors = graph?.adjacency?.get(node.id);
    if (neighbors && graph.nodeById) {
      facts = 0;
      for (const id of neighbors) if (graph.nodeById.get(id)?.kind === "fact") facts++;
    } else facts = node.degree || 0;
  }
  return Math.min(1, Math.log2(Math.max(1, facts)) / 8);
}

// Each layer is a copy of one cached Canvas star with its original chart
// markings. Upload a new stamp only on first use, never on camera motion.
class StarAtlas {
  constructor(gl, canvas, theme) {
    this.gl = gl;
    this.theme = theme;
    this.layers = new Map();
    this.texture = gl.createTexture();
    const tile = canvas.ownerDocument.createElement("canvas");
    tile.width = tile.height = 120;
    this.tile = tile;
    this.ctx = tile.getContext("2d");
    const target = gl.TEXTURE_2D_ARRAY;
    gl.bindTexture(target, this.texture);
    // Five magnitudes per type, plus the pinned and public-lens variants.
    const layers = 5 * (Object.keys(STAR_TYPES).length + 2);
    gl.texStorage3D(target, 5, gl.RGBA8, tile.width, tile.height, layers);
    gl.texParameteri(target, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(target, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(target, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(target, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  }

  layer(graph, node, kind, bucket) {
    const marker = starMarker(node, kind);
    const key = kind + ":" + bucket + marker;
    const cached = this.layers.get(key);
    if (cached !== undefined) return cached;
    const index = this.layers.size;
    const { gl, ctx, tile, theme } = this;
    const sprite = graph.getNodeSprite(theme, kind, bucket, "normal");
    const half = tile.width / 2;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, tile.width, tile.height);
    ctx.setTransform(2, 0, 0, 2, half, half);
    paintStarStamp(ctx, sprite, kind, theme, half / (2 * SPRITE_DRAW_RATIO), marker);
    gl.bindTexture(gl.TEXTURE_2D_ARRAY, this.texture);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
    gl.texSubImage3D(gl.TEXTURE_2D_ARRAY, 0, 0, 0, index, tile.width, tile.height, 1, gl.RGBA, gl.UNSIGNED_BYTE, tile);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    this.layers.set(key, index);
    this.dirty = true;
    return index;
  }

  bind() {
    const gl = this.gl;
    gl.bindTexture(gl.TEXTURE_2D_ARRAY, this.texture);
    if (this.dirty) gl.generateMipmap(gl.TEXTURE_2D_ARRAY);
    this.dirty = false;
  }

  destroy() {
    this.gl.deleteTexture(this.texture);
  }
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
  float soft = exp(-r2 * 4.5) * (1.0 - smoothstep(0.2, 1.0, sqrt(r2)));
  float tw = (uIsLight > 0.5 || uReducedMotion > 0.5)
    ? 1.0
    : (0.76 + 0.24 * sin(uTime * 1.15 + vPhase));
  float alpha = (uIsLight > 0.5 ? 0.12 : 0.81) * soft * tw * clamp(vSize * 0.52, 0.35, 1.0);
  vec3 col = uIsLight > 0.5 ? vec3(0.28, 0.37, 0.52) : vColor;
  fragColor = vec4(col, alpha);
}
`;

const LINE_VS = `#version 300 es
precision highp float;

in vec3 aPos;
in vec4 aColor;
in float aCore;

uniform mat4 uViewProj;
uniform float uDepthSpan;
uniform vec3 uBoiserPos;
uniform vec3 uHakimiPos;

out vec4 vColor;
out float vDepthFade;

void main() {
  vec3 pos = aCore < 0.5 ? aPos : aCore < 1.5 ? uBoiserPos : uHakimiPos;
  gl_Position = uViewProj * vec4(pos, 1.0);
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
  float gauss = exp(-r2 * 3.35) * (1.0 - smoothstep(0.16, 1.0, r)) * wisp;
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
in float aLayer;
in float aMinRadius;
in float aDust;
in float aMagnitude;

uniform mat4 uViewProj;
uniform float uFocalPx;
uniform float uDpr;
uniform float uDepthSpan;
uniform vec3 uBinaryScreen;
uniform float uSpriteRatio;

out vec3 vColor;
out float vAlpha;
out float vRingFlags;
out float vPhase;
out float vSizeCss;
out float vDepthTone;
out float vMagnitude;
flat out float vLayer;
out float vDust;

void main() {
  gl_Position = uViewProj * vec4(aPos, 1.0);
  float w = max(12.0, gl_Position.w);
  vLayer = aLayer;
  vDust = aDust;
  vMagnitude = aMagnitude;
  float spread = aMagnitude * aMagnitude;
  float radius = clamp(aSize * 0.078 * uFocalPx / w, aMinRadius, 4.5 + 2.5 * spread);
  gl_PointSize = radius * 2.0 * uSpriteRatio * uDpr;
  vSizeCss = gl_PointSize / max(1.0, uDpr);
  vDepthTone = clamp(1.12 - (w / max(10.0, uDepthSpan)) * 0.34, 0.64, 1.08);
  vColor = aColor;
  // Give the binary room to breathe only at overview scale. A star on a
  // different sightline, or one with a highlight, keeps its own luminance.
  float light = 1.0;
  if (uBinaryScreen.z > 0.0 && aRingFlags < 0.5) {
    vec4 center = uViewProj * vec4(0.0, 0.0, 0.0, 1.0);
    vec2 offset = gl_Position.xy / w - center.xy / max(12.0, center.w);
    float r = length(offset * uBinaryScreen.xy);
    light = mix(0.08, 1.0, smoothstep(0.35, 1.0, r / uBinaryScreen.z));
  }
  vAlpha = aAlpha * light;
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
in float vMagnitude;
flat in float vLayer;
in float vDust;

uniform highp sampler2DArray uAtlas;
uniform float uMoonMix;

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
  // A premultiplied sample preserves the needle filaments when minified.
  vec4 stamp = texture(uAtlas, vec3(gl_PointCoord, vLayer));
  float r = sqrt(r2);
  float aa = 1.15 / max(1.0, vSizeCss);
  if (vDust > 0.0 && uMoonMix < 1.0) {
    float dust = (1.0 - smoothstep(0.04 - aa, 0.04 + aa, r)) * vDust;
    stamp = mix(vec4(vColor * dust, dust), stamp, uMoonMix);
  }
  // A fact-rich hub spreads more light without bleaching the 2D hot core.
  if (uIsLight < 0.5 && vMagnitude > 0.0) {
    float halo = exp(-r2 * 7.5) * vMagnitude * 0.18 * (1.0 - stamp.a);
    stamp += vec4(vColor * halo, halo);
  }
  float tw = uReducedMotion > 0.5 || uIsLight > 0.5 ? 1.0 : 0.94 + 0.06 * sin(uTime * 1.9 + vPhase);
  vec3 col = stamp.rgb / max(0.001, stamp.a);
  if (uIsLight < 0.5) col *= 0.78 + 0.22 * vDepthTone;
  float alpha = stamp.a * vAlpha * tw;
  if (vRingFlags > 0.5) {
    float ringR = clamp(14.0 / vSizeCss, 0.39, 0.82);
    float ring = 1.0 - smoothstep(0.0, 1.7 * aa, abs(r - ringR));
    col = mix(col, ringAccentColor(vRingFlags, uIsLight), ring);
    alpha = max(alpha, ring * 0.92 * max(vAlpha, 0.85));
  }
  if (alpha < 0.005) discard;
  fragColor = vec4(col, alpha);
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
uniform float uCoreLimit;

out vec2 vUv;
out float vHoleType;
out float vAlpha;

void main() {
  vec3 center = aHoleType < 0.5 ? uBoiserPos : uHakimiPos;
  // Bound foreground discs in screen pixels during a close fly-by.
  float depth = (uViewProj * vec4(center, 1.0)).w;
  float radius = min(aRadius, max(0.0, depth) * uCoreLimit);
  vec3 worldPos = center + (uCamRight * aCorner.x + uCamUp * aCorner.y) * radius;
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
uniform float uPairAngle;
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
  float roll = uPairAngle + (isBoiser ? 0.41 : -0.12);
  float cr = cos(roll);
  float sr = sin(roll);
  vec2 q = vec2(p.x * cr - p.y * sr, p.x * sr + p.y * cr);

  // Palette: BOISER (amber) and Hakimi (violet)
  vec3 colHot = isBoiser ? vec3(1.0, 0.985, 0.91) : vec3(1.0, 0.96, 1.0);
  vec3 colMid = isBoiser ? vec3(1.0, 0.55, 0.17) : vec3(0.76, 0.37, 1.0);
  vec3 colRim = isBoiser ? vec3(0.98, 0.32, 0.10) : vec3(0.36, 0.25, 0.96);
  vec3 shadowCol = uIsLight > 0.5 ? vec3(0.06, 0.09, 0.16) : vec3(0.008, 0.012, 0.032);

  // Camera-responsive tilted accretion disk foreshortening
  float tiltFactor = mix(0.105, 0.245, clamp(abs(sin(uCamPitch)), 0.0, 1.0));
  vec2 dq = vec2(q.x, q.y / tiltFactor);
  float dr = length(dq);
  float dAng = dr > 1e-4 ? atan(dq.y, dq.x) : 0.0;

  float flowT = uReducedMotion > 0.5 ? 0.0 : uTime * spinSign * 0.95;
  float filaments = 0.67 + 0.33 * sin(dr * 11.0 - dAng * 2.0 + flowT * 2.2) * cos(dAng * 3.0 - flowT * 1.4);
  // Relativistic Doppler beaming (brighter approaching limb)
  float doppler = 0.76 + 0.36 * clamp((q.x * spinSign) / max(0.9, dr), -1.0, 1.0);

  // Tilted accretion disk ring [1.05 .. 2.75]
  float diskEnv = smoothstep(0.92, 1.24, dr) * (1.0 - smoothstep(1.62, 2.92, dr));
  float diskBand = diskEnv * filaments * doppler;
  vec3 diskCol = mix(colRim, colMid, (1.0 - smoothstep(1.55, 2.65, dr)));
  diskCol = mix(diskCol, colHot, (1.0 - smoothstep(1.10, 1.55, dr)) * clamp(doppler, 0.5, 1.15));

  // Upper & lower gravitationally lensed Einstein halo arcs over the shadow
  float lensR = length(vec2(q.x * 0.86, q.y * 0.98));
  float lensDelta = (lensR - 1.15) * 4.7;
  float lensHalo = exp(-(lensDelta * lensDelta)) * (0.20 + 0.48 * smoothstep(0.0, 0.65, abs(q.y)));
  float qAng = r > 1e-4 ? atan(q.y, q.x) : 0.0;
  float arc = lensR - 1.12 + 0.14 * sin(qAng * 2.0 + flowT);
  float lensSwirl = 0.75 + 0.25 * sin(qAng * 3.0 + flowT * 1.6);
  lensHalo += 0.5 * exp(-arc * arc * 360.0) * lensSwirl;
  vec3 lensCol = mix(colRim, colMid, 0.62) * lensHalo * lensSwirl;

  // Blazing razor-thin photon sphere ring right around horizon edge (r = 0.96)
  float photonDelta = (r - 0.98) * 19.0;
  float photonRing = exp(-(photonDelta * photonDelta)) * (0.85 + 0.25 * doppler);
  vec3 photonCol = mix(colMid, colHot, 0.72) * photonRing * 1.25;

  // Event horizon shadow mask (foreground disk passes in front of lower half!)
  float horizonMask = (1.0 - smoothstep(0.84, 0.95, r));
  float frontDiskMask = smoothstep(-0.08, 0.22, -q.y) * smoothstep(0.75, 1.15, dr);

  // Outer soft relativistic corona fading strictly to 0 before quad edges
  float outerGlow = exp(-r * r * 0.38) * (1.0 - smoothstep(1.15, 3.22, r)) * (uIsLight > 0.5 ? 0.22 : 0.42);
  vec3 glowCol = mix(colRim, colMid, 0.45) * outerGlow;

  // Composite rear lensing + outer glow -> occlude by dark horizon shadow -> overlay front disk + photon ring
  vec3 rearRgb = glowCol + lensCol + diskCol * diskBand * (1.0 - frontDiskMask) * 0.85;
  float rearAlpha = clamp(outerGlow + lensHalo * 0.72 + diskBand * 0.65, 0.0, 1.0);

  vec3 col = mix(rearRgb, shadowCol, horizonMask);
  float alpha = max(rearAlpha, horizonMask);

  // Foreground accretion stream & blazing photon ring sit crisp in front of the shadow
  float frontEnergy = clamp(diskBand * frontDiskMask, 0.0, 1.0);
  col = mix(col, diskCol, frontEnergy * 0.82);
  // A bright, thin inner stream crosses the near face. Lensing bends it
  // around the shadow, with a travelling highlight on the approaching limb.
  float edge = max(0.0, 1.0 - q.x * q.x / 6.25);
  float band = q.y + tiltFactor * edge * 0.78;
  float wave = 0.78 + 0.22 * sin(q.x * 2.4 - flowT * 3.6);
  float ribbon = exp(-band * band * 228.0) * sqrt(edge);
  float flare = exp(-band * band * 25.0) * edge;
  col += colMid * flare * 0.52 + colHot * ribbon * wave;
  col += photonCol * (uIsLight > 0.5 ? 0.70 : 0.92);
  alpha = max(alpha, max(ribbon, flare * 0.55));
  alpha = clamp(max(alpha, max(frontEnergy * 0.95, photonRing * 0.95)) * vAlpha, 0.0, 1.0);
  alpha = max(alpha, horizonMask);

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
    this._autoFit = true;
    this._focusNebulaKey = null;
    this._screenGrid = new ScreenOccupancyGrid(28);
    this._captionFrame = "";
    this._placements = [];
    this._previewNebula = null;
    this._captions = options.labelRoot && createNebulaCaptions(
      options.labelRoot,
      neb => this._previewCluster(neb),
      neb => this._flyToCluster(neb)
    );

    // 3D layout & Z-morph state
    this._layout = null;
    this._depthScale = 1;
    this._currentCoords = new Map();
    this._morphFrom = null;
    this._morphTo = null;
    this._morphElapsedMs = 0;
    this._morphActive = false;

    // CPU-side scene cache (rebuilt ONLY on syncFromGraph / focus change / morph)
    this._visibleNodes = [];
    this._visibleCoreNodes = [];
    this._visibleEdges = [];
    this._pickableEdges = [];
    this.kindCounts = new Map();
    this._streams = new FocusStreams();
    this._weave = new BinaryWeave();
    this._previewKind = null;
    this._neighborId = null;
    this._nebulae3D = [];
    this._nebulaByKey = new Map();
    this._strata = [];
    this._buffersDirty = true;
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
    this._effectSec = 0;
    this._screenShift = null;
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
    this.resize();
    this.syncFromGraph({ refit: true, reason: "activate" });
    this._lastFrameMs = null;
    this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    return true;
  }

  deactivate() {
    if (!this._active) return;
    this._active = false;
    this._cancelFrame();
    this._clearCaptions();
    this._weave.clear();
    this._streams.set(null, false, [], 0);
    this._screenShift = null;
    this._previewKind = null;
    this._neighborId = null;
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

  _planeSpacing() {
    if (this._zMode === "semantic") return 1;
    const { safeW, safeH } = computeViewportNdcOffset(this.width, this.height, this.graph.viewportInsets);
    // Avoid rebuilding buffers for every single pixel of a sidebar transition.
    const ratio = safeH / safeW;
    const layers = this._zMode === "layers";
    return clamp(Math.round(ratio * (layers ? 8 : 7)) / 5, 1, layers ? 2.8 : 2.4);
  }

  _computeLayout() {
    this._depthScale = this._planeSpacing();
    return computeNode3DCoords(this.graph, this._zMode, this._depthScale);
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
    const nextLayout = this._computeLayout();
    this._layout = nextLayout;
    this._strata = nextLayout.strata || [];
    if (this._autoFit || !this.graph.selectedId) {
      this._fitCameraInternal();
    } else {
      const node = nextLayout.coords.get(this.graph.selectedId);
      if (node) this.camera.flyTo(node.x, node.y, node.z, this.camera._goalDist);
    }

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
    if (!refit && reason === "viewport_insets" && this._layout &&
        (!this._autoFit || this._planeSpacing() === this._depthScale)) {
      if (this._autoFit) this._fitCameraInternal(!this._screenShift);
      this.wakeAmbient();
      return;
    }
    const prevEmpty = !this._layout || this._currentCoords.size === 0;
    const nextLayout = this._computeLayout();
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

    if (refit || prevEmpty || (this._autoFit && (reason === "data" || reason === "viewport_insets"))) {
      this._fitCameraInternal(prevEmpty || reason === "activate");
    } else if (reason === "data" && this._focusNebulaKey) {
      // The full tier can shift a cluster when its remaining members arrive.
      const neb = this._nebulaByKey.get(this._focusNebulaKey);
      if (neb) this.camera.flyTo(neb.x, neb.y, neb.z, this.camera._goalDist);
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

    if (dimsChanged && this._layout && this._autoFit) this.syncFromGraph({ reason: "viewport_insets" });

    if (this._active && !this._suspended && !this._docHidden) {
      this.wakeAmbient(IDLE_SLEEP_AFTER_MS);
    }
  }

  fitToView() {
    if (this._depthScale !== this._planeSpacing()) this.syncFromGraph({ refit: true });
    else this._fitCameraInternal(false);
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
    this._manualCamera();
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
    this._manualCamera();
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
        ["aPos", "aColor", "aCore"],
        ["uViewProj", "uDepthSpan", "uBoiserPos", "uHakimiPos"]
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
        ["aPos", "aColor", "aAlpha", "aSize", "aRingFlags", "aPhase", "aLayer", "aMagnitude", "aMinRadius", "aDust"],
        ["uViewProj", "uFocalPx", "uDpr", "uDepthSpan", "uBinaryScreen", "uSpriteRatio", "uAtlas", "uMoonMix",
          "uTime", "uIsLight", "uReducedMotion"]
      ),
      core: linkProgram(
        gl,
        CORE_VS,
        CORE_FS,
        ["aCorner", "aRadius", "aHoleType", "aAlpha"],
        ["uViewProj", "uBoiserPos", "uHakimiPos", "uCamRight", "uCamUp", "uCoreLimit", "uTime", "uCamPitch", "uPairAngle", "uIsLight", "uReducedMotion"]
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

    // Guides use the default 0 for aCore. Edge endpoints follow the same
    // two animated centers as the discs without uploading new buffers.
    const line = this._programs.line.attribs;
    bindVao(this._vaos.guides);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.guides);
    setAttrib(line.aPos, 3, 28, 0);
    setAttrib(line.aColor, 4, 28, 12);
    bindVao(this._vaos.edges);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.edges);
    setAttrib(line.aPos, 3, 32, 0);
    setAttrib(line.aColor, 4, 32, 12);
    setAttrib(line.aCore, 1, 32, 28);

    // 3. Volumetric Nebulae: pos(3), rgba(4), radius(1), seed(1) = 9 floats
    bindVao(this._vaos.nebulae);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.nebulae);
    setAttrib(this._programs.nebula.attribs.aPos, 3, 36, 0);
    setAttrib(this._programs.nebula.attribs.aColor, 4, 36, 12);
    setAttrib(this._programs.nebula.attribs.aRadius, 1, 36, 28);
    setAttrib(this._programs.nebula.attribs.aSeed, 1, 36, 32);

    // 4. Star identity stays independent of search, selection and X-Ray rings.
    bindVao(this._vaos.stars);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.stars);
    const star = this._programs.star.attribs;
    const stride = STAR_STRIDE * 4;
    setAttrib(star.aPos, 3, stride, 0);
    setAttrib(star.aColor, 3, stride, 12);
    setAttrib(star.aAlpha, 1, stride, 24);
    setAttrib(star.aSize, 1, stride, 28);
    setAttrib(star.aRingFlags, 1, stride, 32);
    setAttrib(star.aPhase, 1, stride, 36);
    setAttrib(star.aLayer, 1, stride, 40);
    setAttrib(star.aMagnitude, 1, stride, 44);
    setAttrib(star.aMinRadius, 1, stride, 48);
    setAttrib(star.aDust, 1, stride, 52);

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
    const count = 14800;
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
      data[o + 6] = 1.16 + mag * 1.94;
      data[o + 7] = rng() * TAU;
    }

    this._bgStarCount = count;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.bgStars);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
  }

  _releaseGLResources() {
    const gl = this.gl;
    if (!gl) return;
    this._starAtlas?.destroy();
    this._starAtlas = null;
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
    this._knowledgeCount = visibleNodes.filter(isKnowledgeNode).length;
    this.kindCounts.clear();
    for (const n of visibleNodes) {
      const key = starKind(n, this.graph.domainView);
      this.kindCounts.set(key, (this.kindCounts.get(key) || 0) + 1);
    }
    if (!this.kindCounts.has(this._previewKind)) this._previewKind = null;
    if (!this.graph.selectedId || !visibleIdSet.has(this._neighborId)) this._neighborId = null;
    this._rebuildClusters(visibleNodes);
  }

  _clusterKey(node) {
    return this.graph.atlas?.enabled
      ? node.topicHome || node.nebulaTopic
      : node.nebulaTopic || node.topicHome;
  }

  _rebuildClusters(visibleNodes) {
    const membersByKey = new Map();
    for (const node of visibleNodes) {
      const key = this._clusterKey(node);
      if (!key) continue;
      if (!membersByKey.has(key)) membersByKey.set(key, []);
      membersByKey.get(key).push(node);
    }

    const sources = this.graph.atlas?.enabled
      ? this.graph.atlas.index?.groups
      : this.graph.galaxyState?.nebulae;
    this._nebulae3D = [];
    this._nebulaByKey.clear();
    const historical = [];
    for (const neb of sources || []) {
      const members = membersByKey.get(neb?.key);
      if (!members?.length) continue;
      const isSelf = Boolean(neb.isSelfNebula || neb.isSelfSemanticGroup || neb.key === "self");
      const hue = isSelf && this.graph.domainView === "world" && Number.isFinite(neb.worldHue)
        ? neb.worldHue
        : Number.isFinite(neb.hue) ? neb.hue : isSelf ? 296 : 210;
      const cluster = {
        key: neb.key, name: String(neb.name || "").trim(), hue, isSelf, members,
        keywords: this.graph.asOfTs == null ? nebulaKeywords(neb) : "",
        memberCount: members.length,
        // The 2D layout radii use a different scale. Keep faint topics small
        // and let the area of the 3D glow grow with the visible population.
        radius: clamp(10 + 1.75 * Math.sqrt(members.length), 10, 42),
        seed: hashString(String(neb.key)),
      };
      this._nebulae3D.push(cluster);
      this._nebulaByKey.set(neb.key, cluster);
      if (this.graph.asOfTs != null) {
        historical.push({ key: neb.key, slot: historical.length, neb, members, facts: members.filter(n => n.kind === "fact") });
      }
    }
    // Follow 2D replay naming without modifying the live graph or its titles.
    if (historical.length) {
      nameTopics(historical, node => this._getNodeTemporal(node).activeAtTime);
      for (const item of historical) this._nebulaByKey.get(item.key).name = item.name;
    }
    this._updateClusterCenters();
  }

  _updateClusterCenters() {
    this._captionFrame = "";
    for (const neb of this._nebulae3D) {
      let x = 0, y = 0, z = 0;
      for (const node of neb.members) {
        const pt = this._currentCoords.get(node.id);
        x += pt.x;
        y += pt.y;
        z += pt.z;
      }
      neb.x = x / neb.memberCount;
      neb.y = y / neb.memberCount;
      neb.z = z / neb.memberCount;
    }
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
    const baseRingR = (this._zMode === "semantic" ? 0.972 : 1) * clamp(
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

    this._ringRadius = baseRingR;
    const segs = 224;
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
      if (isK && !this._knowledgeCount) continue;
      const ringR = isK ? baseRingR * 1.01 : baseRingR;
      const alpha = isK ? 0.32 : isLight ? 0.24 : 0.36;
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

      // Delicate inner orbital reference ring + graduated scale for non-tilted strata
      if (!isK) {
        const innerR = ringR * 0.645;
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
        const ticks = this._zMode === "semantic" ? 240 : 120;
        for (let k = 0; k < ticks; k += 1) {
          const a = k * TAU / ticks;
          const tick = k % 20 === 0 ? 1.65 : k % 5 === 0 ? 0.95 : 0.38;
          const ca = Math.cos(a), sa = Math.sin(a);
          pushSeg(
            ca * (ringR - tick), sa * (ringR - tick), s.z || 0,
            ca * (ringR + tick), sa * (ringR + tick), s.z || 0,
            rgb, alpha * 1.15
          );
        }
      }
    }

    // Subtle vertical Z-spine in timeline & layers modes for clear depth reading
    if (strata.length && this._zMode !== "semantic") {
      const levels = strata.map(s => s.z);
      const spineRgb = isLight ? [0.22, 0.33, 0.48] : [0.58, 0.72, 0.94];
      pushSeg(0, 0, Math.min(...levels), 0, 0, Math.max(...levels), spineRgb, isLight ? 0.30 : 0.20);
    }

    const arr = new Float32Array(verts);
    this._guideVertCount = arr.length / 7;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.guides);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  _uploadNebulaBuffer() {
    const gl = this.gl;
    const isLight = this._theme === "light";
    const focusId = this.graph?.selectedId || this._hoveredId || null;
    const hasSearch = Boolean(this.graph?.searchHits?.size);
    const dimMul = this._previewKind ? 0.23 : focusId || hasSearch ? 0.46 : 0.84;

    const verts = [];
    for (const neb of this._nebulae3D) {
      const baseRgb = hslToRgb01(neb.hue, isLight ? 48 : 74, isLight ? 46 : 56);
      const wispRgb = hslToRgb01(neb.hue + (neb.isSelf ? 18 : 14), isLight ? 44 : 72, isLight ? 50 : 58);
      const preview = this._previewNebula;
      const emphasis = !preview ? 1 : preview.key === neb.key ? 1.4 : 0.32;
      const baseAlpha = (isLight ? 0.105 : 0.235) * dimMul * emphasis;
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
    const focusId = this.graph?.selectedId || this._hoveredId || null;
    const searchHits = this.graph?.searchHits;
    const hasSearch = Boolean(searchHits && searchHits.size > 0);
    const searchPathEdges = this.graph?.searchPathEdges;
    const isLayers = this._zMode === "layers";
    const nodeById = this.graph?.nodeById;

    const verts = [];
    const coreTypes = new Map(this._visibleCoreNodes.map(n => [
      n.id, n.id === this.graph.galaxyState?.core?.boiserNode?.id || n.kind === "core_boiser" ? 1 : 2,
    ]));
    const pushSeg = (a, b, color, opacity = 1, src = 0, dst = 0) => {
      const [r, g, blue, alpha] = color;
      verts.push(a.x, a.y, a.z, r, g, blue, alpha * opacity, src);
      verts.push(b.x, b.y, b.z, r, g, blue, alpha * opacity, dst);
    };
    const inspect = this.graph.xrayMode || this.graph.onlyIssues;
    const links = [];
    this._pickableEdges = [];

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

      // Keep the complete neighbor set available. Focus links are drawn
      // once, on the overlay, after both moving endpoints are projected.
      if (isFocusEdge && !isDup) {
        const peer = srcId === focusId ? dstId : srcId;
        links.push({
          edge, peer, search: isSearchEdge, interactive: isInteractiveEdge(edge),
          seed: Number.isFinite(edge.idSeed) ? edge.idSeed : hashString(peer),
        });
        continue;
      }

      const context = !isDup && !isHoveredEdge && !isSearchEdge;
      if (context && (coreTypes.has(srcId) || coreTypes.has(dstId))) continue;
      const long = Math.abs(a.z - b.z) > 25 || Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z) > 46;
      // Mirror the 2D hierarchy. Reserve long spokes through the binary and
      // knowledge ring for explicit inspection, not the resting star map.
      if (context && !inspect && this._zMode === "semantic" &&
          (long || edge.kind === "core_affinity" || edge.kind?.startsWith("knowledge_"))) continue;
      if (isInteractiveEdge(edge)) this._pickableEdges.push(this._visibleEdges[i]);

      // X-Ray duplicate edges arch gracefully in 3D so they pop off the plane and are easy to inspect
      if (isDup) {
        const col = [...cfg.edgeDuplicate];
        if (isHoveredEdge) col[3] = 1.0;
        else if (focusId && !isFocusEdge) col[3] *= 0.45;
        const archPts = sampleDuplicateArchPoints(a, b, 6);
        for (let s = 1; s < archPts.length; s += 1) {
          const prevPt = archPts[s - 1];
          const nextPt = archPts[s];
          pushSeg(prevPt, nextPt, col);
        }
        continue;
      }

      let color = cfg.edgeBase;

      if (isSearchEdge) {
        color = cfg.edgeSearch;
      } else if (isHoveredEdge) {
        color = isSup ? cfg.edgeSupersedes : isProj ? cfg.edgeProjection : cfg.edgeFocus;
      } else if (isSup) {
        color = cfg.edgeSupersedes;
      } else if (isProj) {
        color = cfg.edgeProjection;
      } else if (isEp) {
        color = cfg.edgeEpisode;
      } else if (isLayers && Math.abs(a.z - b.z) > LAYER_Z_SPAN * 0.55) {
        // Highlight vertical cross-layer evidence/knowledge beams in Layers mode
        const srcNode = edge.srcNode || nodeById?.get?.(srcId);
        const dstNode = edge.dstNode || nodeById?.get?.(dstId);
        const touchesTop =
          (a.z > LAYER_Z_SPAN * 0.5) || (b.z > LAYER_Z_SPAN * 0.5) ||
          isKnowledgeNode(srcNode) || isKnowledgeNode(dstNode);
        color = touchesTop ? cfg.edgeCrossLayerTop : cfg.edgeCrossLayer;
      } else if (edge.kind === "knowledge_evidence" || edge.kind === "knowledge_entity" || edge.kind === "knowledge_memory") {
        color = cfg.edgeKnowledge;
      }

      let opacity = 1;
      if (context) {
        opacity = isLayers ? (long ? 0.11 : 0.28) : long ? 0.04 : 0.23;
        if (isProj || isEp || isSup) opacity *= 0.4;
        if (inspect) opacity = this.graph.onlyIssues ? 0.7 : 0.08;
        if (focusId || hasSearch || this._previewNebula || this._previewKind) opacity *= 0.25;
      }
      pushSeg(a, b, color, opacity, coreTypes.get(srcId), coreTypes.get(dstId));
    }

    const arr = new Float32Array(verts);
    this._streams.set(focusId, Boolean(this.graph.selectedId), links, this._effectSec, this._visibleEdges);
    this._edgeVertCount = arr.length / 8;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.edges);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.DYNAMIC_DRAW);
  }

  _uploadStarBuffer() {
    const gl = this.gl;
    const colors = new Map();
    const focusId = this.graph?.selectedId || this._hoveredId || null;
    const focusAdj = focusId ? this.graph?.adjacency?.get?.(focusId) : null;
    const searchHits = this.graph?.searchHits;
    const hasSearch = Boolean(searchHits && searchHits.size > 0);
    const xrayOn = Boolean(this.graph?.xrayMode || this.graph?.onlyIssues);
    const dupNodes = this.graph?.duplicateNodes;

    const count = this._visibleNodes.length;
    const data = new Float32Array(count * STAR_STRIDE);
    if (this._starAtlas?.theme !== this._theme) {
      this._starAtlas?.destroy();
      this._starAtlas = new StarAtlas(gl, this.canvas, this._theme);
    }
    const total = this.kindCounts.get(this._previewKind) || 0;
    const previewRadius = total < 110 ? 3.5 : total < 320 ? 2.4 : this._previewKind === "event" ? 1.3 : 1.8;

    for (let i = 0; i < count; i += 1) {
      const n = this._visibleNodes[i];
      const pt = this._currentCoords.get(n.id);
      if (!pt) continue;

      const temporal = this._getNodeTemporal(n);
      const isFocused = n.id === focusId || n.id === this._neighborId || n.id === this._hoveredId;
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

      const kind = starKind(n, this.graph.domainView);
      const type = STAR_TYPES[kind];
      if (!colors.has(kind)) colors.set(kind, hexToRgb01(type[this._theme]));
      const rgb = colors.get(kind);
      const highlighted = kind === this._previewKind;
      const marked = isFocused || isSelected || isSearchHit || isNeighbor || hasIssue;
      const preview = this._previewNebula;
      if (preview && this._clusterKey(n) !== preview.key) alpha *= 0.17;
      if (xrayOn && !marked && !this.graph.onlyIssues) alpha *= 0.32;
      if (this._previewKind) {
        if (highlighted) alpha = temporal.supersededGhost ? 0.54 : 1;
        else if (!isFocused && !isSelected) alpha *= 0.1;
      }
      const entity = kind === "entity";
      const profile = n.magBucket == null || !n.visualRadius ? computeStarProfile(n) : n;
      const bucket = clamp(Math.round(n.magBucket ?? profile.magBucket), 0, 4);
      const magnitude = entity ? entityMagnitude(n, this.graph) : 0;
      const quiet = !marked && !xrayOn && !highlighted;
      const moon = quiet && n.galaxyRole === "moon" && !this.graph.atlas?.enabled;
      const dust = moon ? (kind === "conversation" ? 0.24 : 0.16) + (this._theme === "light" ? 0.02 : 0) : 0;
      if (quiet && entity && !n.pinned) alpha *= Math.min(1, 0.69 + 0.52 * magnitude);
      const boost = isFocused || isSelected ? 1.24 : highlighted ? 1.36 : isSearchHit ? 1.16 : 1;
      const radius = n.visualRadius || profile.visualRadius;
      const size = radius * (1 + 0.56 * magnitude * magnitude) * boost;
      let floor = entity ? 1.1 + 2.2 * magnitude * magnitude : kind === "event" ? 0.68 : kind === "fact" ? 0.92 : 1.22;
      if (highlighted) floor = Math.max(floor, previewRadius);
      if (ringFlags) floor = Math.max(floor, ringFlags === 1 ? 2.85 : 1.65);
      const phase = Number.isFinite(n.twinklePhase) ? n.twinklePhase : hashString(n.id) * TAU;

      const o = i * STAR_STRIDE;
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
      data[o + 10] = this._starAtlas.layer(this.graph, n, kind, bucket);
      data[o + 11] = magnitude;
      data[o + 12] = floor;
      data[o + 13] = dust;
    }

    this._starData = data;
    this._starVertCount = count;
    gl.bindBuffer(gl.ARRAY_BUFFER, this._buffers.stars);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW);
  }

  // Derive both the shader uniforms and the CPU hit targets from one pose.
  _projectCores(vp, basis, focalPx, capPx) {
    const core = this.graph.galaxyState?.core;
    const paired = core && this._visibleCoreNodes.length === 2 && !this._visibleCoreNodes.some(n => n.pinnedPos);
    const pose = { gold: null, violet: null };
    const phase = (core?.baseAngle ?? -0.42) + this._clockSec * (core?.omega ?? 0.24);
    const focus = this.graph.selectedId || this._hoveredId;
    for (const node of this._visibleCoreNodes) {
      const gold = node.id === core?.boiserNode?.id || node.kind === "core_boiser" || /boiser/i.test(node.label || node.id);
      const base = this._currentCoords.get(node.id);
      let pos = base;
      if (paired) {
        const [x, y, z] = binaryOffset(basis, phase, base.z, focalPx, capPx);
        const s = gold ? -1 : 1;
        pos = { x: x * s, y: y * s, z: base.z + z * s };
      }
      const pr = this.camera.projectPoint(pos.x, pos.y, pos.z, this.width, this.height, null, vp);
      const radiusPx = Math.min((node.id === focus ? 13.8 : 12.4) * pr.scale, capPx) / 3.25;
      pose[gold ? "gold" : "violet"] = { ...pr, pos, node, radiusPx, isCore: true };
    }
    const { gold, violet } = pose;
    if (gold?.visible && violet?.visible) {
      const front = gold.depth < violet.depth ? gold : violet;
      const back = front === gold ? violet : gold;
      const dx = violet.sx - gold.sx, dy = violet.sy - gold.sy;
      const gap = Math.hypot(dx, dy);
      // A billboard's axis is undirected. Soften the roll near conjunction
      // so the discs don't spin through 180 degrees as the centers cross.
      pose.axis = dx * dy / Math.max(gap * gap, (gold.radiusPx + violet.radiusPx) ** 2, 1);
      pose.front = front;
      back.occluded = gap < front.radiusPx;
    }
    return pose;
  }

  _uploadCoreBuffer() {
    const gl = this.gl;
    if (!gl || !this._buffers?.core) return;
    if (!this._visibleCoreNodes.length) {
      this._coreVertCount = 0;
      return;
    }

    const core = this.graph?.galaxyState?.core;
    const focusId = this.graph?.selectedId || this._hoveredId || null;
    const coreIds = resolveCoreIds(this.graph);
    const alpha = this._previewKind && !coreIds.has(focusId) ? 0.3 : focusId && !coreIds.has(focusId) ? 0.56 : 1.0;

    this._coreAlpha = alpha;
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
      const radius = isHoveredOrSelected ? 13.8 : 12.4;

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
    this._weave.stop();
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

    this._updateClusterCenters();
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
    this._effectSec += rawDeltaMs * 0.001;

    if (!this.graph?.reducedMotion && !this.graph?.physicsPaused) {
      this._clockSec += dt;
    }

    const camMoving = this.camera.step(dt);
    const morphing = this._stepZMorph(rawDeltaMs);

    if (this._buffersDirty) {
      this._uploadAllBuffersIfReady();
    }

    this._cameraMoving = camMoving;
    this._renderFrame();

    if (this._ambientRemainingMs > 0) {
      this._ambientRemainingMs = Math.max(0, this._ambientRemainingMs - rawDeltaMs);
    }
    const ambientAwake = !this.graph?.reducedMotion && !this.graph?.physicsPaused && this._ambientRemainingMs > 0;
    const keepRunning = camMoving || morphing || this._pointer.down || ambientAwake;
    if (keepRunning) {
      this._idleSleeping = false;
      this._requestRender();
    } else {
      // Stop all WebGL work. Only the small, separate plasma layer can
      // keep animating while the rest of the galaxy is motionless.
      this._lastFrameMs = null;
      this._idleSleeping = true;
      if (this._weave.raf === null) this._weave.idle(now);
    }
  }

  // Move the camera's optical center with the inspector. Picking, halos,
  // links and stars use this same projection while the viewport changes.
  _easeViewport(off, width, height) {
    const prev = this._screenShift;
    if (!prev || prev.width !== width || prev.height !== height ||
        this.graph.reducedMotion || this.graph.physicsPaused) {
      this._screenShift = { width, height, x: off.ndcX, y: off.ndcY, targetX: off.ndcX, targetY: off.ndcY };
      return off;
    }
    if (prev.targetX !== off.ndcX || prev.targetY !== off.ndcY) {
      prev.start = this._effectSec;
      prev.fromX = prev.x;
      prev.fromY = prev.y;
      prev.targetX = off.ndcX;
      prev.targetY = off.ndcY;
    }
    if (prev.start == null) return off;
    const t = Math.min(1, (this._effectSec - prev.start) / 0.34);
    const k = t * t * (3 - 2 * t);
    prev.x = prev.fromX + (prev.targetX - prev.fromX) * k;
    prev.y = prev.fromY + (prev.targetY - prev.fromY) * k;
    if (t >= 1) prev.start = null;
    else this._cameraMoving = true;
    return { ndcX: prev.x, ndcY: prev.y };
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
    const center = this._easeViewport(off, w, h);
    const vp = this.camera.getViewProjMatrix(w / h, center.ndcX, center.ndcY);
    const basis = this.camera.getBasisVectors();
    const focalPx = (h * 0.5) / Math.tan((this.camera.fovDeg * Math.PI) / 360);
    const depthSpan = Math.max(180, this.camera.distance * 2.15);

    const bindVao = (vao) => {
      if (vao && typeof gl.bindVertexArray === "function") gl.bindVertexArray(vao);
    };

    const capPx = Math.min(86, off.safeW * 0.17);
    const { gold, violet, front, axis = -0.24 } = this._projectCores(vp, basis, focalPx, capPx);
    const boiserPos = gold?.pos || { x: 0, y: 0, z: 0 };
    const hakimiPos = violet?.pos || { x: 0, y: 0, z: 0 };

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
      gl.uniform3f(p.uniforms.uBoiserPos, boiserPos.x, boiserPos.y, boiserPos.z);
      gl.uniform3f(p.uniforms.uHakimiPos, hakimiPos.x, hakimiPos.y, hakimiPos.z);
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
      this._starAtlas.bind();
      gl.uniform1i(p.uniforms.uAtlas, 0);
      gl.uniform1f(p.uniforms.uSpriteRatio, SPRITE_DRAW_RATIO);
      const moon = clamp((this.camera.getEquivalentZoom() - 1.65) / 0.6, 0, 1);
      gl.uniform1f(p.uniforms.uMoonMix, moon * moon * (3 - 2 * moon));
      const overview = this._visibleCoreNodes.length === 2 && !this._hoveredId && !this._previewKind &&
        !this.graph.selectedId && !this.graph.searchHits?.size && !this.graph.xrayMode &&
        !this.graph.onlyIssues && !this._previewNebula && this.camera.getEquivalentZoom() < 1.75;
      const radius = Math.min(96, 21 * focalPx / this.camera.distance);
      gl.uniform3f(p.uniforms.uBinaryScreen, w / 2, h / 2, overview ? radius : 0);
      bindVao(this._vaos?.stars);
      gl.drawArrays(gl.POINTS, 0, this._starVertCount);
      drawCalls += 1;
    }

    // ---- Pass 5: 3D Binary Black Hole Core (BOISER x Hakimi) ----
    if (this._coreVertCount > 0) {
      gl.depthMask(false);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      const p = this._programs.core;
      gl.useProgram(p.program);
      gl.uniformMatrix4fv(p.uniforms.uViewProj, false, vp);
      gl.uniform3f(p.uniforms.uBoiserPos, boiserPos.x, boiserPos.y, boiserPos.z);
      gl.uniform3f(p.uniforms.uHakimiPos, hakimiPos.x, hakimiPos.y, hakimiPos.z);
      gl.uniform3f(p.uniforms.uCamRight, basis.right[0], basis.right[1], basis.right[2]);
      gl.uniform3f(p.uniforms.uCamUp, basis.up[0], basis.up[1], basis.up[2]);
      gl.uniform1f(p.uniforms.uCoreLimit, capPx / focalPx);
      gl.uniform1f(p.uniforms.uPairAngle, axis);
      gl.uniform1f(p.uniforms.uTime, this._clockSec);
      gl.uniform1f(p.uniforms.uCamPitch, this.camera.pitch);
      gl.uniform1f(p.uniforms.uIsLight, isLight);
      gl.uniform1f(p.uniforms.uReducedMotion, reduced);
      bindVao(this._vaos?.core);
      // Transparent accretion discs composite back-to-front. Reuse both
      // six-vertex quads and reverse the draw order only when needed.
      if (front && this._visibleCoreNodes[0] === front.node) {
        gl.drawArrays(gl.TRIANGLES, 6, 6);
        gl.drawArrays(gl.TRIANGLES, 0, 6);
        drawCalls += 1;
      } else {
        gl.drawArrays(gl.TRIANGLES, 0, this._coreVertCount);
      }
      drawCalls += 1;
    }

    if (typeof gl.bindVertexArray === "function") gl.bindVertexArray(null);
    this._lastDrawCalls = drawCalls;

    // ---- Pass 6: Crisp 2D Retina Overlay (Labels, Reticles, Projections for Picking) ----
    this._weave.update(this, gold, violet, this._coreAlpha);
    this._updateProjectionsAndOverlay(vp, w, h, insets, off, gold, violet);
  }

  /* ---------- Pass 6: Projection Cache + Crisp 2D Retina Overlay ---------- */

  _clearOverlay() {
    if (!this.overlayCtx || !this.overlayCanvas) return;
    this.overlayCtx.save();
    this.overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
    this.overlayCtx.clearRect(0, 0, this.overlayCanvas.width || 0, this.overlayCanvas.height || 0);
    this.overlayCtx.restore();
  }

  highlightKind(kind) {
    if (kind && !this.kindCounts.has(kind)) kind = null;
    if (this._previewKind === kind) return;
    this._previewKind = kind;
    this._buffersDirty = true;
    this.wakeAmbient();
  }

  previewNeighbor(id) {
    if (this._neighborId === id) return;
    this._neighborId = id;
    this._buffersDirty = true;
    this.wakeAmbient();
  }

  _previewCluster(neb) {
    if (this._previewNebula?.key === neb?.key) return;
    this._previewNebula = neb;
    this._buffersDirty = true;
    this.wakeAmbient();
  }

  _clearCaptions() {
    this._previewNebula = null;
    this._placements = [];
    this._captionFrame = "";
    this._captions?.reset();
    this.graph.callbacks?.onSkyCaptions?.();
  }

  _drawCaptions(ctx, vp, bounds, zoom, quiet, projected) {
    if (!this._captions) return;
    const root = this.options.labelRoot;
    const { left, right, top, bottom } = bounds;
    const width = right - left, height = bottom - top;
    const moving = this._cameraMoving || this._morphActive || (this._pointer.down && this._pointer.moved);
    const inline = this.graph.externalLabels === false && !this.graph.atlas?.enabled;
    const ceiling = inline ? 2.1 : 1.75;
    const hidden = moving || this._zMode !== "semantic" || zoom >= ceiling ||
      !this._nebulae3D.length || this.graph.selectedId || this.graph.xrayMode ||
      this.graph.onlyIssues || this.graph.atlas?.focus || this.graph.searchHits?.size ||
      width < 215 || height < 148;
    if (hidden) {
      if (!root.hidden) {
        root.hidden = true;
        this._captionFrame = "";
        this.graph.callbacks?.onSkyCaptions?.();
      }
      this._previewCluster(null);
      return;
    }

    // The binary keeps moving while the camera rests. Reuse title measurements,
    // DOM nodes and lane assignments until the projection or membership changes.
    const frame = [inline, left, right, top, bottom, ...vp].join("/");
    if (frame !== this._captionFrame) {
      this._captionFrame = frame;
      const items = [];
      for (const neb of this._nebulae3D) {
        if (!neb.name) continue;
        const pr = this.camera.projectPoint(neb.x, neb.y, neb.z, this.width, this.height, null, vp);
        if (!pr.visible) continue;
        const name = nebulaTitle(neb.name);
        const item = { neb, name, x: pr.sx, y: pr.sy, count: neb.memberCount, slot: items.length };
        if (inline) {
          // Estimate the projected footprint from visible members. A flattened
          // cloud viewed edge-on needs much less vertical room than a sphere.
          let dx = 0, dy = 0, n = 0;
          for (const member of neb.members || []) {
            const p = projected?.get(member.id);
            if (!p?.visible) continue;
            dx += Math.abs(p.sx - pr.sx);
            dy += Math.abs(p.sy - pr.sy);
            n++;
          }
          item.rx = clamp(9 + 1.6 * dx / Math.max(n, 1), 16, 72);
          item.ry = clamp(9 + 1.6 * dy / Math.max(n, 1), 14, 62);
          item.keywords = neb.keywords;
        }
        items.push(item);
      }
      const measure = (name, size) => {
        ctx.font = "600 " + size + "px " + FONT_SANS;
        return ctx.measureText(name).width;
      };
      if (inline) {
        this._placements = placeInlineLabels(items, bounds, measure,
          (x, y, w, h) => this._screenGrid.overlapsRect(x, y, w, h, 10, 7), projected?.values());
      } else {
        const sides = sideLabels(width, height);
        const pad = sides ? Math.min(height * 0.14, 96) : clamp((height - width) * 0.16, 8, 100);
        const rect = { left, right, top: top + pad, bottom: bottom - pad };
        const center = { x: (left + right) / 2, y: (top + bottom) / 2 };
        this._placements = placeLabels(items, rect, center, width * 0.267, measure, sides ? 4 : 2);
      }
      const shown = this._captions.update(this._placements, this._previewNebula);
      if (inline || this.graph.atlas?.enabled) this.graph.callbacks?.onSkyCaptions?.();
      else this.graph.callbacks?.onSkyCaptions?.(items, shown, neb => this._flyToCluster(neb));
    }
    if (root.hidden) root.hidden = false;
    const opacity = Math.min(1, (ceiling - zoom) / 0.4) * (quiet ? 0.45 : 1);
    if (root.style.opacity !== String(opacity)) root.style.opacity = String(opacity);
    root.classList.toggle("previewing", Boolean(this._previewNebula));
    for (const p of this._placements) {
      const active = this._previewNebula?.key === p.neb.key;
      if (!inline) drawNebulaLeader(ctx, p, this._theme === "dark", active, this._previewNebula && !active ? 0.23 : opacity);
      this._screenGrid.insertRect(p.left, p.top, p.w, p.h);
    }
  }

  _updateProjectionsAndOverlay(vp, width, height, insets, off, gold, violet) {
    // 1. Project visible stars & binary cores into cached arrays for instant magnetic picking
    const projectedNodes = [];
    const projById = new Map();

    for (const n of this._visibleCoreNodes) {
      const item = n === gold?.node ? gold : violet;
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
        radiusPx: clamp((this._starData?.[i * STAR_STRIDE + 7] || n.visualRadius || 4) * 0.078 * pr.scale, 2.4, 7),
        isCore: false,
        highlighted: Boolean(this._previewKind && starKind(n, this.graph.domainView) === this._previewKind),
      };
      projectedNodes.push(item);
      projById.set(n.id, item);
    }
    this._projectedNodes = projectedNodes;

    // Project interactive edges (duplicate / episode_thread / projected_conversation) for picking
    const projectedEdges = [];
    for (const { edge, srcId, dstId } of this._pickableEdges) {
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

    const drawReticle = (sx, sy, radius, color, primary, core = false) => {
      const r = clamp(radius, 9, core ? 36 : 26);
      const rot = primary && !this.graph?.reducedMotion ? this._clockSec * 0.45 : 0;
      ctx.save();
      ctx.translate(sx, sy);
      ctx.rotate(rot);
      ctx.strokeStyle = color;
      ctx.lineWidth = core ? 0.95 : primary ? 1.5 : 1.15;
      if (core) ctx.globalAlpha = primary ? 0.85 : 0.65;
      ctx.lineCap = "round";
      const arcHalf = primary ? 0.32 : 0.25;
      for (let i = 0; i < 4; i += 1) {
        const mid = Math.PI * 0.25 + i * Math.PI * 0.5;
        ctx.beginPath();
        ctx.arc(0, 0, r, mid - arcHalf, mid + arcHalf);
        ctx.stroke();
      }
      if (primary && !core) {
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

    const rect = { left: safeMinX, right: safeMaxX, top: safeMinY, bottom: safeMaxY };
    this._streams.draw(ctx, projById, projectedEdges, rect, this);

    // Priority 1: Hovered / Selected star magnetic reticle + label
    const selectedId = this.graph?.selectedId || null;
    const hoveredId = this._neighborId || this._hoveredId || null;

    const core = this.graph?.galaxyState?.core;
    const isGold = n => n.id === core?.boiserNode?.id || n.kind === "core_boiser" || /boiser/i.test(String(n.label || n.id));
    const coreAccent = n => isGold(n) ? (isLight ? "#b45309" : "#ffd392") : (isLight ? "#86198f" : "#edbcff");
    // A label on a nearby star must not cover a horizon or another reticle.
    const horizons = [];
    for (const node of this._visibleCoreNodes) {
      const p = projById.get(node.id);
      if (!p?.visible) continue;
      horizons.push(p);
      const r = p.radiusPx + 1;
      grid.insertRect(p.sx - r, p.sy - r, 2 * r, 2 * r);
    }
    // A list preview can refer to a star directly behind either horizon.
    // Point to the rim instead of drawing a reticle across the black disk.
    const rimLabel = (hole, text, hw, font, color) => {
      const other = horizons.find(h => h !== hole);
      const side = hole.sx < (other?.sx ?? width / 2) ? -1 : 1;
      const radius = hole.radiusPx + 3;
      for (const dir of [side, -side]) {
        const x = hole.sx + dir * (radius + 35);
        for (const offset of [1, -1, 0]) {
          const y = hole.sy + offset * (radius + 22);
          if (!tryPlaceLabel(text, x + dir * (hw + 8), y, font, cfg.labelPriority)) continue;
          const angle = Math.atan2(y - hole.sy, x - hole.sx);
          ctx.save();
          ctx.strokeStyle = ctx.fillStyle = color;
          ctx.lineWidth = 1.4;
          ctx.beginPath();
          ctx.arc(hole.sx, hole.sy, radius, angle - 0.34, angle + 0.34);
          ctx.stroke();
          ctx.beginPath();
          ctx.moveTo(hole.sx + radius * Math.cos(angle), hole.sy + radius * Math.sin(angle));
          ctx.quadraticCurveTo(x - 18 * dir, y, x, y);
          ctx.lineWidth = 0.9;
          ctx.stroke();
          ctx.beginPath();
          ctx.arc(x, y, 2, 0, TAU);
          ctx.fill();
          ctx.restore();
          return true;
        }
      }
      return false;
    };
    const focusLabel = (id, primary) => {
      const p = projById.get(id);
      if (!p?.visible || p.occluded) return;
      const { sx, sy, radiusPx, node, isCore } = p;
      const accent = isCore ? coreAccent(node) : primary ? cfg.reticleSelect : cfg.reticleHover;
      const r = Math.max(9, radiusPx + (primary ? 7 : 6));
      const kind = STAR_TYPES[starKind(node, this.graph.domainView)];
      const text = isCore ? (isGold(node) ? "BOISER" : "哈基米")
        : kind.label + " · " + shortLabel(node.label || node.raw_id || node.id, 18);
      const font = (primary ? "600 12px " : "550 11.5px ") + FONT_SANS;
      ctx.font = font;
      const hw = Math.ceil(ctx.measureText(text).width / 2) + 1;
      const hole = !isCore && horizons.find(h => Math.hypot(sx - h.sx, sy - h.sy) < h.radiusPx + r);
      if (hole && rimLabel(hole, text, hw, font, kind[this._theme])) return;
      // The rear reticle must also pass behind the nearer event horizon.
      const nearer = isCore && horizons.find(h => h.depth < p.depth && Math.hypot(sx - h.sx, sy - h.sy) < r + h.radiusPx + 1);
      if (nearer) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(0, 0, width, height);
        ctx.moveTo(nearer.sx + nearer.radiusPx, nearer.sy);
        ctx.arc(nearer.sx, nearer.sy, nearer.radiusPx, 0, TAU);
        ctx.clip("evenodd");
      }
      drawReticle(sx, sy, r, accent, primary, isCore);
      if (nearer) ctx.restore();
      const x = clamp(sx, safeMinX + hw, safeMaxX - hw);
      const color = isCore ? accent : cfg.labelPriority;
      const places = [[x, sy - r - 12], [x, sy + r + 12], [sx + hw + r + 9, sy], [sx - hw - r - 9, sy]];
      for (const [tx, ty] of places) {
        if (tryPlaceLabel(text, tx, ty, font, color)) break;
      }
      grid.insertRect(sx - r, sy - r, 2 * r, 2 * r);
    };
    if (selectedId) focusLabel(selectedId, true);
    if (hoveredId && hoveredId !== selectedId) focusLabel(hoveredId, false);

    // Keep the accretion discs unobstructed, especially when seen edge-on.
    const equivZoom = this.camera.getEquivalentZoom();
    for (const cp of horizons) {
      const { node, sx, sy, radiusPx } = cp;
      if (cp.occluded || node.id === selectedId || node.id === hoveredId) continue;
      if ((safeMaxX - safeMinX < 475 || safeMaxY - safeMinY < 235) && equivZoom < 1.75) continue;
      if (!inSafe(sx, sy, 32)) continue;
      // Reserve a separate lane for each name, including near-vertical views
      // where putting a caption under the upper disk would hide the lower one.
      const other = horizons.find(h => h !== cp && !h.occluded);
      const side = !other ? 0 : Math.sign(sx - other.sx) || (isGold(node) ? -1 : 1);
      const x = !other ? sx : (sx + other.sx) / 2 + side * Math.max(39, Math.abs(sx - other.sx) / 2 + 14);
      const offset = radiusPx + 16;
      const y = other && !isGold(node) ? -offset : offset;
      const label = isGold(node) ? "BOISER" : "哈基米";
      const font = "600 11.5px " + (isLight ? FONT_SERIF : FONT_SANS);
      for (const [tx, ty] of [[x, sy + y], [x, sy - y], [sx + side * (radiusPx + 40), sy]]) {
        if (tryPlaceLabel(label, tx, ty, font, coreAccent(node), this._previewKind ? 0.36 : 0.96)) break;
      }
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

    const quiet = Boolean(selectedId || hoveredId || this._previewKind || searchHits?.size);
    this._drawCaptions(ctx, vp, rect, equivZoom, quiet, projById);

    // Annotations follow the right-hand rim in the time and layer views.
    // In the semantic sky only the separate knowledge orbit needs a legend.
    const room = safeMaxX - safeMinX;
    const compact = room < 600;
    const { drawn, links } = this._streams;
    if (this._previewKind && safeMaxY - safeMinY > 148) {
      const type = STAR_TYPES[this._previewKind];
      const total = this.kindCounts.get(this._previewKind);
      const text = (type.detail || type.label) + " · " + total.toLocaleString("zh-CN") + " 个节点";
      tryPlaceLabel(text, (safeMinX + safeMaxX) / 2, safeMaxY - 16,
        "550 12px " + FONT_SANS, type[this._theme]);
    } else if (selectedId && drawn && drawn < links.length && safeMaxY - safeMinY > 210) {
      const count = "显示 " + drawn + " / " + links.length + " 条关联";
      tryPlaceLabel(count, (safeMinX + safeMaxX) / 2, safeMaxY - 16,
        "500 12px " + FONT_SANS, cfg.labelText, 0.86);
    }
    if (!this._morphActive && equivZoom < 1.75 && !quiet && !this.graph.xrayMode && this._zMode === "semantic") {
      if (this._knowledgeCount && !this.graph.atlas?.enabled && !compact && room > 700) {
        const text = "知识星环   ·   ZONE K   /   " + this._knowledgeCount;
        tryPlaceLabel(text, (safeMinX + safeMaxX) / 2, safeMaxY - (safeMaxY - safeMinY) * 0.085,
          "500 11px Menlo, " + FONT_SANS, isLight ? "#334e68" : "#a3c8e9", 0.85);
      }
    } else if (this._zMode !== "semantic" && !this._morphActive && !selectedId && equivZoom < 1.75) {
      const labels = {
        layer_top: compact ? "常青与知识" : "L1   常青与知识舱",
        layer_mid: compact ? "语义图谱" : "L2   语义图谱与四区",
        layer_bottom: compact ? "原话星尘" : "L0   原话星尘",
      };
      const { right } = this.camera.getBasisVectors();
      const r = this._ringRadius || WORLD_TARGET_RADIUS;
      const font = (compact ? "550 11px " : "550 12px ") + FONT_SANS;
      ctx.font = font;
      const maxW = Math.max(0, ...this._strata.map(s => ctx.measureText(labels[s.kind] || s.label).width));
      for (const s of this._strata) {
        const pr = this.camera.projectPoint(right[0] * r, right[1] * r, s.z, width, height, insets, vp);
        if (!pr.visible) continue;
        const color = isLight ? "#375372" : s.color || cfg.labelMuted;
        const x = Math.min(safeMaxX - maxW - 1, pr.sx + (compact ? 12 : 38));
        const y = pr.sy;
        if (!tryPlaceLabel(labels[s.kind] || s.label, x, y, font, color, quiet ? 0.6 : 0.94, "left")) continue;
        ctx.save();
        ctx.fillStyle = ctx.strokeStyle = color;
        ctx.beginPath();
        ctx.arc(x - 8, y, 2.1, 0, TAU);
        ctx.fill();
        if (x - pr.sx > 13) {
          ctx.globalAlpha = 0.45;
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(pr.sx, y);
          ctx.lineTo(x - 8, y);
          ctx.stroke();
        }
        ctx.restore();
      }
    }

    // For close inspection, show a few nearby topics and landmarks inline.
    const inline = !quiet && !this.graph.xrayMode && !this.graph.onlyIssues &&
      (equivZoom >= 1.75 || (!this._captions && this._zMode === "semantic"));
    if (inline) {
      const candidates = [];
      for (const neb of this._nebulae3D) {
        if (!neb.name) continue;
        const pr = this.camera.projectPoint(neb.x, neb.y, neb.z + neb.radius * 0.42, width, height, insets, vp);
        if (pr.visible && inSafe(pr.sx, pr.sy - 18)) candidates.push({ neb, pr });
      }
      candidates.sort((a, b) => a.pr.depth - b.pr.depth);
      for (const { neb, pr } of candidates.slice(0, compact ? 2 : 5)) {
        const color = "hsl(" + Math.round(neb.hue) + (isLight ? ", 46%, 32%)" : ", 78%, 78%)");
        tryPlaceLabel(shortLabel(neb.name, 14), pr.sx, pr.sy - 18, "600 12px " + FONT_SANS,
          color, depthAlpha(pr.depth) * 0.86);
      }
    }

    if (equivZoom >= 1.75 && !quiet) {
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

  _manualCamera() {
    this._autoFit = false;
    this._focusNebulaKey = null;
  }

  _flyToCluster(neb) {
    this._autoFit = false;
    this._focusNebulaKey = neb.key;
    const zoom = clamp(WORLD_TARGET_RADIUS / neb.radius, 2.1, 3.1);
    this.camera.flyTo(neb.x, neb.y, neb.z, this.camera.baseFitDistance / zoom);
    this._notifyZoomIfNeeded(true);
    this.wakeAmbient();
  }

  _fitCameraInternal(immediate = false) {
    this._autoFit = true;
    this._focusNebulaKey = null;
    const bounds = this._layout?.bounds || {
      cx: 0,
      cy: 0,
      cz: 0,
      radius: WORLD_TARGET_RADIUS,
    };
    this.camera.fitBounds(bounds, this.width, this.height, this.graph?.viewportInsets || null, {
      immediate: immediate || this.graph?.reducedMotion,
      mode: this._zMode,
      coords: this._layout?.coords,
    });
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
      this._manualCamera();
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
        this._manualCamera();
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
        this._cancelHoverRaf();
        this._setHovered(null, null, 0, 0, 0, 0);
        this._neighborId = null;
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
    this._weave.clear();
    this._clearCaptions();
    this._cancelFrame();
    this._cancelHoverRaf();
    this._idleSleeping = true;
    this._starAtlas = null;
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
