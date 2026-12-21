/**
 * Hakimi Memory — Pure 3D Constellation Math, Z-Axis Layout Modes, Orbit Camera & Picking.
 *
 * Pure ES module with ZERO DOM / window / document / WebGL dependencies so it runs
 * identically in browsers, Web Workers, and Node.js (`node --test`).
 *
 * Coordinate convention: right-handed Z-up world space.
 *   - `(x, y)` is the horizontal galactic disk (2D `+x` -> `+x`, 2D `-y` -> `+y`).
 *   - `+z` is vertical elevation / forward depth:
 *       * `semantic`: 3rd SVD semantic axis (`topic_z` / `node_z`), tilted Zone K ring, Core at `z=0`.
 *       * `timeline`: newest forward (`+z`), oldest deeper (`-z`) with chronological guide rings.
 *       * `layers`: Layer 1 Top (`+layerSpan`), Layer 2 Middle (`0`), Layer 0 Bottom (`-layerSpan`).
 */

import { isKnowledgeNode } from "./knowledge_ring.js";

export const Z_MODES = Object.freeze(["semantic", "timeline", "layers"]);

export const WORLD_TARGET_RADIUS = 100;
export const SEMANTIC_Z_HALF = 42;
export const TIMELINE_Z_HALF = 58;
export const LAYER_Z_SPAN = 48;

const DEFAULT_HERO_YAW = -0.42;
const DEFAULT_HERO_PITCH = 0.44;
const PITCH_MIN = -1.48;
const PITCH_MAX = 1.48;
const DEG_TO_RAD = Math.PI / 180;
const TAU = Math.PI * 2;

const TOP_LAYER_KINDS = new Set([
  "core_boiser",
  "core_hakimi",
  "notebook",
  "note",
  "knowledge_doc",
  "knowledge_card",
  "knowledge_media",
]);

const BOTTOM_LAYER_KINDS = new Set(["event", "conversation"]);

/* ---------- Pure Deterministic Helpers ---------- */

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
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

function isZoneK3D(node) {
  return Boolean(
    node &&
      (isKnowledgeNode(node) || node.kind === "knowledge_media")
  );
}

function isCoreNode(node, coreIds) {
  if (!node) return false;
  if (node.kind === "core_boiser" || node.kind === "core_hakimi") return true;
  if (coreIds && typeof coreIds.has === "function" && coreIds.has(node.id)) return true;
  return false;
}

function resolveCoreIds(graph) {
  const out = new Set();
  const gsCore = graph?.galaxyState?.core;
  if (gsCore?.coreIds) {
    for (const id of gsCore.coreIds) out.add(id);
  }
  if (gsCore?.boiserNode?.id) out.add(gsCore.boiserNode.id);
  if (gsCore?.hakimiNode?.id) out.add(gsCore.hakimiNode.id);
  if (graph?.coreIds) {
    for (const id of graph.coreIds) out.add(id);
  }
  return out;
}

function resolveTopicMap(graph) {
  return graph?.topicMap || graph?.atlas?.data || null;
}

function resolvePrimaryTopicId(node, topicMap) {
  const byNode = topicMap?.by_node;
  if (byNode && node?.id != null) {
    const raw = byNode[node.id];
    if (Array.isArray(raw) && raw.length > 0 && Number.isInteger(raw[0])) {
      return raw[0];
    }
    if (Number.isInteger(raw)) {
      return raw;
    }
  }
  const pid = node?.meta?.primary_topic_id;
  if (Number.isInteger(pid)) return pid;
  return null;
}

function resolveNodeTimestamp(node) {
  if (!node) return null;
  const candidates = [
    node.valid_from,
    node.created_at,
    node.updated_at,
    node.meta?.valid_from,
    node.meta?.created_at,
    node.meta?.updated_at,
    node.meta?.ts,
  ];
  for (const raw of candidates) {
    if (raw === null || raw === undefined || raw === "") continue;
    const num = Number(raw);
    if (Number.isFinite(num) && num > 0) {
      // Handle millisecond timestamps defensively if ever passed (> year 5138 in sec)
      return num > 1e11 ? num / 1000 : num;
    }
  }
  return null;
}

function formatYearMonthUTC(tsSeconds) {
  if (!Number.isFinite(tsSeconds) || tsSeconds <= 0) return "----/--";
  const d = new Date(tsSeconds * 1000);
  if (Number.isNaN(d.getTime())) return "----/--";
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  return `${y}-${m}`;
}

function formatMonthDayUTC(tsSeconds, includeYear = false) {
  if (!Number.isFinite(tsSeconds) || tsSeconds <= 0) return includeYear ? "----/--/--" : "--/--";
  const d = new Date(tsSeconds * 1000);
  if (Number.isNaN(d.getTime())) return includeYear ? "----/--/--" : "--/--";
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  const day = String(d.getUTCDate()).padStart(2, "0");
  return includeYear ? `${y}-${m}-${day}` : `${m}-${day}`;
}

function formatMonthDayTimeUTC(tsSeconds) {
  if (!Number.isFinite(tsSeconds) || tsSeconds <= 0) return "--/-- --:--";
  const d = new Date(tsSeconds * 1000);
  if (Number.isNaN(d.getTime())) return "--/-- --:--";
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  const day = String(d.getUTCDate()).padStart(2, "0");
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mm = String(d.getUTCMinutes()).padStart(2, "0");
  return `${m}-${day} ${hh}:${mm}`;
}

function buildNeighborLookup(graph) {
  const adj = new Map();
  const addLink = (a, b) => {
    if (!a || !b || a === b) return;
    let sa = adj.get(a);
    if (!sa) {
      sa = new Set();
      adj.set(a, sa);
    }
    sa.add(b);
  };

  if (graph?.adjacency instanceof Map && graph.adjacency.size > 0) {
    for (const [id, peers] of graph.adjacency.entries()) {
      if (!peers) continue;
      for (const peerId of peers) {
        addLink(id, peerId);
        addLink(peerId, id);
      }
    }
  }

  if (Array.isArray(graph?.edges)) {
    for (const e of graph.edges) {
      if (!e || e.kind === "core_affinity") continue;
      const src = typeof e.source === "string" ? e.source : e.srcNode?.id ?? e.source?.id;
      const dst = typeof e.target === "string" ? e.target : e.dstNode?.id ?? e.target?.id;
      addLink(src, dst);
      addLink(dst, src);
    }
  }
  return adj;
}

function buildNebulaSourceZMap(graph, topicZArr) {
  const map = new Map();
  if (!Array.isArray(topicZArr) || !topicZArr.length) return map;
  const nebulae = graph?.galaxyState?.nebulae;
  if (!Array.isArray(nebulae)) return map;
  for (const neb of nebulae) {
    if (!neb || !neb.key) continue;
    const idx = Number.isInteger(neb.sourceTopic)
      ? neb.sourceTopic
      : Number.isInteger(neb.sourceIndex)
        ? neb.sourceIndex
        : Array.isArray(neb.sourceTopics) && Number.isInteger(neb.sourceTopics[0])
          ? neb.sourceTopics[0]
          : null;
    if (idx !== null && Number.isFinite(Number(topicZArr[idx]))) {
      map.set(neb.key, clamp(Number(topicZArr[idx]), -1, 1) * SEMANTIC_Z_HALF);
    }
  }
  return map;
}

/* ---------- 3D Coordinate & Z-Mode Layout Engine ---------- */

/**
 * Compute 3D world coordinates `(x, y, z)`, bounding volume, and horizontal/tilted
 * stratum guides for ALL nodes in `graph.nodes` under the requested `zMode`.
 *
 * @param {object} graph - ConstellationGraph (or compatible plain object)
 * @param {"semantic"|"timeline"|"layers"} [zMode="semantic"]
 * @param {number} [depthScale=1] - spacing between timeline/layer planes on tall displays
 * @returns {{
 *   coords: Map<string, {x: number, y: number, z: number}>,
 *   bounds: { minX: number, maxX: number, minY: number, maxY: number, minZ: number, maxZ: number, cx: number, cy: number, cz: number, radius: number },
 *   strata: Array<{ z: number, label: string, color: string, kind?: string, tilt?: number, tiltPhase?: number }>,
 *   xyScale: number,
 *   originX: number,
 *   originY: number,
 *   zMode: string,
 * }}
 */
export function computeNode3DCoords(graph, zMode = "semantic", depthScale = 1) {
  const mode = Z_MODES.includes(zMode) ? zMode : "semantic";
  const spacing = mode === "semantic" || !Number.isFinite(depthScale) ? 1 : clamp(depthScale, 1, 3);
  const nodes = Array.isArray(graph?.nodes) ? graph.nodes : [];
  const coords = new Map();

  if (nodes.length === 0) {
    const emptyStrata =
      mode === "layers"
        ? [
            { z: LAYER_Z_SPAN, label: "Layer 1 常青 & 知识舱", color: "#fbbf24", kind: "layer_top" },
            { z: 0, label: "Layer 2 语义图谱 & 四区", color: "#60a5fa", kind: "layer_mid" },
            { z: -LAYER_Z_SPAN, label: "Layer 0 不可变原话星尘", color: "#2dd4bf", kind: "layer_bottom" },
          ]
        : [{ z: 0, label: "银河赤道面", color: "#64748b", kind: "equator" }];
    return {
      coords,
      bounds: {
        minX: -WORLD_TARGET_RADIUS,
        maxX: WORLD_TARGET_RADIUS,
        minY: -WORLD_TARGET_RADIUS,
        maxY: WORLD_TARGET_RADIUS,
        minZ: -SEMANTIC_Z_HALF,
        maxZ: SEMANTIC_Z_HALF,
        cx: 0,
        cy: 0,
        cz: 0,
        radius: 112,
      },
      strata: emptyStrata,
      xyScale: 1,
      originX: 0,
      originY: 0,
      zMode: mode,
    };
  }

  const coreIds = resolveCoreIds(graph);
  const topicMap = resolveTopicMap(graph);
  const nodeById =
    graph?.nodeById instanceof Map
      ? graph.nodeById
      : new Map(nodes.filter(Boolean).map((n) => [n.id, n]));

  // 1. Resolve raw 2D coordinates with finite deterministic fallbacks & galaxy origin
  let rawMinX = Infinity;
  let rawMaxX = -Infinity;
  let rawMinY = Infinity;
  let rawMaxY = -Infinity;
  const rawXY = new Map();

  for (let i = 0; i < nodes.length; i += 1) {
    const n = nodes[i];
    if (!n || n.id === undefined || n.id === null) continue;
    let rx = Number(n.x);
    let ry = Number(n.y);
    if (!Number.isFinite(rx) || !Number.isFinite(ry)) {
      const h1 = hashString(`${n.id}:fx`);
      const h2 = hashString(`${n.id}:fy`);
      const ang = h1 * TAU;
      const rad = 24 + Math.sqrt(h2) * 140;
      rx = Number.isFinite(rx) ? rx : Math.cos(ang) * rad;
      ry = Number.isFinite(ry) ? ry : Math.sin(ang) * rad;
    }
    rawXY.set(n.id, { x: rx, y: ry });
    if (rx < rawMinX) rawMinX = rx;
    if (rx > rawMaxX) rawMaxX = rx;
    if (ry < rawMinY) rawMinY = ry;
    if (ry > rawMaxY) rawMaxY = ry;
  }

  // Keep galaxy centered on (0, 0) when Binary Core / Galaxy layout is active so rings stay concentric
  const hasGalaxyCore = Boolean(
    !graph?.atlas?.enabled &&
      (graph?.galaxyState?.core?.coreIds?.size || coreIds.size > 0)
  );
  let originX = 0;
  let originY = 0;
  if (!hasGalaxyCore && Number.isFinite(rawMinX) && Number.isFinite(rawMaxX)) {
    originX = (rawMinX + rawMaxX) * 0.5;
    originY = (rawMinY + rawMaxY) * 0.5;
  } else if (hasGalaxyCore) {
    // If core nodes exist and are far off (0,0), center on them; otherwise exact (0,0)
    let cSumX = 0;
    let cSumY = 0;
    let cCount = 0;
    for (const cid of coreIds) {
      const p = rawXY.get(cid);
      if (p) {
        cSumX += p.x;
        cSumY += p.y;
        cCount += 1;
      }
    }
    if (cCount > 0) {
      const mx = cSumX / cCount;
      const my = cSumY / cCount;
      if (Math.hypot(mx, my) > 40) {
        originX = mx;
        originY = my;
      }
    }
  }

  let maxRawR = 0;
  for (const p of rawXY.values()) {
    const r = Math.hypot(p.x - originX, p.y - originY);
    if (r > maxRawR) maxRawR = r;
  }
  const chartR = Number(graph?.galaxyState?.chartRadius || graph?.chartRadius || 0);
  const refRadius = Math.max(100, maxRawR, Number.isFinite(chartR) && chartR > 0 ? chartR * 0.92 : 0);
  const xyScale = WORLD_TARGET_RADIUS / refRadius;
  // In a galaxy with an outer knowledge ring the inner disk often occupies
  // only 2/3 of the radius. Use the empty annulus without crossing the ring.
  let innerMax = 0, ringMin = Infinity;
  if (hasGalaxyCore) {
    for (const node of nodes) {
      const p = rawXY.get(node?.id);
      if (!p) continue;
      const radius = Math.hypot(p.x - originX, p.y - originY);
      if (isZoneK3D(node)) ringMin = Math.min(ringMin, radius);
      else innerMax = Math.max(innerMax, radius);
    }
  }
  const spread = innerMax && Number.isFinite(ringMin) ? clamp(0.94 * ringMin / innerMax, 1, 1.28) : 1;

  // Map every node to 3D horizontal plane `(wx, wy)`
  const planeXY = new Map();
  let hasKnowledgeNodes = false;
  for (const n of nodes) {
    if (!n || n.id === undefined || n.id === null) continue;
    const raw = rawXY.get(n.id) || { x: 0, y: 0 };
    const scale = isZoneK3D(n) || coreIds.has(n.id) ? xyScale : xyScale * spread;
    const wx = (raw.x - originX) * scale;
    const wy = -(raw.y - originY) * scale;
    planeXY.set(n.id, { x: wx, y: wy });
    if (isZoneK3D(n)) hasKnowledgeNodes = true;
  }

  // 2. Compute Z coordinate by mode
  const zById = new Map();
  let strata = [];

  if (mode === "semantic") {
    const nodeZMap = topicMap?.node_z && typeof topicMap.node_z === "object" ? topicMap.node_z : null;
    const topicZArr = Array.isArray(topicMap?.topic_z) ? topicMap.topic_z : null;
    const nebulaZByKey = buildNebulaSourceZMap(graph, topicZArr);
    const adj = buildNeighborLookup(graph);
    const ringTilt = SEMANTIC_Z_HALF * 0.42;
    const ringPhase = -0.45;
    const deferredPass2 = [];

    // Pass 1: Core, Zone K, explicit node_z, topic_z, Self clusters, standalone classes
    for (const n of nodes) {
      if (!n || n.id === undefined || n.id === null) continue;
      const p = planeXY.get(n.id) || { x: 0, y: 0 };

      if (isCoreNode(n, coreIds)) {
        zById.set(n.id, 0);
        continue;
      }

      if (isZoneK3D(n)) {
        const ang = Math.atan2(p.y, p.x);
        const trackOff =
          n.kind === "knowledge_doc" ? 1.8 : n.kind === "knowledge_media" ? 0.8 : -1.2;
        const micro = (hashString(`${n.id}:zk`) - 0.5) * 2.2;
        zById.set(n.id, Math.sin(ang + ringPhase) * ringTilt + trackOff + micro);
        continue;
      }

      // Direct backend SVD 3rd axis coordinate `node_z`
      const explicitRaw = nodeZMap ? nodeZMap[n.id] : undefined;
      if (explicitRaw !== undefined && explicitRaw !== null && Number.isFinite(Number(explicitRaw))) {
        zById.set(n.id, clamp(Number(explicitRaw), -1, 1) * SEMANTIC_Z_HALF);
        continue;
      }

      // Primary topic's `topic_z[gid]` + deterministic micro-spread
      const primaryGid = resolvePrimaryTopicId(n, topicMap);
      if (
        primaryGid !== null &&
        topicZArr &&
        Number.isFinite(Number(topicZArr[primaryGid])) &&
        n.kind !== "entity"
      ) {
        const baseZ = clamp(Number(topicZArr[primaryGid]), -1, 1) * SEMANTIC_Z_HALF;
        const spread = (hashString(`${n.id}:semz`) - 0.5) * (SEMANTIC_Z_HALF * 0.22);
        zById.set(n.id, clamp(baseZ + spread, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        continue;
      }

      // Self zone facts (homed or independent semantic clusters)
      if (n.kind === "self_fact" || n.zone === "self") {
        const meta = n.meta || {};
        const pid = meta.primary_topic_id;
        if (
          meta.homing_mode === "homed" &&
          Number.isInteger(pid) &&
          topicZArr &&
          Number.isFinite(Number(topicZArr[pid]))
        ) {
          const baseZ = clamp(Number(topicZArr[pid]), -1, 1) * SEMANTIC_Z_HALF;
          const lift = (hashString(`${n.id}:selfh`) - 0.35) * (SEMANTIC_Z_HALF * 0.24);
          zById.set(n.id, clamp(baseZ + lift, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        } else {
          const cid =
            (typeof meta.self_cluster_id === "string" && meta.self_cluster_id.trim()) ||
            (typeof n.nebulaTopic === "string" && n.nebulaTopic) ||
            "self:general";
          const clusterBase = (hashString(`self_cluster:${cid}`) - 0.5) * 2 * (SEMANTIC_Z_HALF * 0.62);
          const localSpread = (hashString(`${n.id}:sfz`) - 0.5) * (SEMANTIC_Z_HALF * 0.16);
          zById.set(n.id, clamp(clusterBase + localSpread, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        }
        continue;
      }

      // Sessions & Public experiences without explicit node_z
      if (n.kind === "session" || n.galaxyRole === "satellite_session") {
        const spread = (hashString(`${n.id}:sess`) - 0.5) * 8.0;
        zById.set(n.id, SEMANTIC_Z_HALF * 0.28 + spread);
        continue;
      }
      if (n.kind === "public_experience" || n.zone === 0 || n.kind === "world_fact") {
        const spread = (hashString(`${n.id}:world`) - 0.5) * 9.0;
        zById.set(n.id, -SEMANTIC_Z_HALF * 0.18 + spread);
        continue;
      }

      // Defer entities, episodes, events, conversations, notes/notebooks, and topic-less facts to Pass 2
      deferredPass2.push(n);
    }

    // Pass 2: Anchor entities to neighbor facts centroid Z; anchor evidence/notes/episodes smoothly
    for (const n of deferredPass2) {
      const p = planeXY.get(n.id) || { x: 0, y: 0 };
      const neighbors = adj.get(n.id);

      let factSum = 0;
      let factCount = 0;
      let anySum = 0;
      let anyCount = 0;

      if (neighbors) {
        for (const peerId of neighbors) {
          if (coreIds.has(peerId)) continue;
          const pz = zById.get(peerId);
          if (!Number.isFinite(pz)) continue;
          const peer = nodeById.get(peerId);
          if (peer?.kind === "fact" || peer?.kind === "self_fact") {
            factSum += pz;
            factCount += 1;
          }
          anySum += pz;
          anyCount += 1;
        }
      }

      if (n.kind === "entity") {
        if (factCount > 0) {
          const micro = (hashString(`${n.id}:entz`) - 0.5) * 2.0;
          zById.set(n.id, clamp(factSum / factCount + micro, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
          continue;
        }
        if (anyCount > 0) {
          const micro = (hashString(`${n.id}:entz`) - 0.5) * 2.5;
          zById.set(n.id, clamp(anySum / anyCount + micro, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
          continue;
        }
      } else if (factCount > 0 || anyCount > 0) {
        const base = factCount > 0 ? factSum / factCount : anySum / anyCount;
        const kindOffset =
          n.kind === "event" || n.kind === "conversation"
            ? -3.5
            : n.kind === "notebook" || n.kind === "note"
              ? 5.0
              : n.kind === "episode"
                ? 1.5
                : 0;
        const micro = (hashString(`${n.id}:nbrz`) - 0.5) * 3.6;
        zById.set(n.id, clamp(base + kindOffset + micro, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        continue;
      }

      // Fallback: nebula topic Z -> primary topic Z -> smooth harmonic wave around galactic disk
      const nebZ = n.nebulaTopic ? nebulaZByKey.get(n.nebulaTopic) : undefined;
      if (Number.isFinite(nebZ)) {
        const micro = (hashString(`${n.id}:nebz`) - 0.5) * 6.0;
        zById.set(n.id, clamp(nebZ + micro, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        continue;
      }

      const pid = resolvePrimaryTopicId(n, topicMap);
      if (pid !== null && topicZArr && Number.isFinite(Number(topicZArr[pid]))) {
        const baseZ = clamp(Number(topicZArr[pid]), -1, 1) * SEMANTIC_Z_HALF;
        const micro = (hashString(`${n.id}:pidz`) - 0.5) * 5.0;
        zById.set(n.id, clamp(baseZ + micro, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
        continue;
      }

      const ang = Math.atan2(p.y, p.x);
      const h = hashString(`${n.id}:wave`);
      const kindLift = n.kind === "notebook" || n.kind === "note" ? 9.0 : 0;
      const waveZ = Math.sin(ang * 2.0 + h * 1.4) * (SEMANTIC_Z_HALF * 0.34) + kindLift;
      zById.set(n.id, clamp(waveZ, -SEMANTIC_Z_HALF, SEMANTIC_Z_HALF));
    }

    strata = [
      { z: 0, label: "银河赤道面", color: "#64748b", kind: "equator" },
    ];
    if (hasKnowledgeNodes) {
      strata.push({
        z: 0,
        label: "外环知识星环 · Zone K",
        color: "#38bdf8",
        kind: "knowledge_ring",
        tilt: ringTilt,
        tiltPhase: ringPhase,
      });
    }
  } else if (mode === "timeline") {
    const tsById = new Map();
    let obsMin = Infinity;
    let obsMax = -Infinity;

    for (const n of nodes) {
      if (!n || n.id === undefined || n.id === null) continue;
      if (isCoreNode(n, coreIds)) continue;
      const ts = resolveNodeTimestamp(n);
      if (ts !== null) {
        tsById.set(n.id, ts);
        if (ts < obsMin) obsMin = ts;
        if (ts > obsMax) obsMax = ts;
      }
    }

    const trMin = Number(graph?.timeRange?.min_ts);
    const trMax = Number(graph?.timeRange?.max_ts);
    let minTs = Number.isFinite(trMin) && trMin > 0 ? trMin : obsMin;
    let maxTs = Number.isFinite(trMax) && trMax > 0 ? trMax : obsMax;
    if (!Number.isFinite(minTs) || !Number.isFinite(maxTs)) {
      const nowSec = Math.floor(Date.now() / 1000);
      minTs = nowSec - 86400 * 30;
      maxTs = nowSec;
    }
    if (maxTs < minTs) {
      const tmp = minTs;
      minTs = maxTs;
      maxTs = tmp;
    }
    const span = maxTs - minTs;
    const adj = buildNeighborLookup(graph);
    const timeless = [];

    for (const n of nodes) {
      if (!n || n.id === undefined || n.id === null) continue;
      if (isCoreNode(n, coreIds)) {
        zById.set(n.id, 0);
        continue;
      }
      const ts = tsById.get(n.id);
      if (ts !== undefined) {
        if (span > 1e-6) {
          const clamped = clamp(ts, minTs, maxTs);
          const u = (clamped - minTs) / span; // 0 oldest -> 1 newest
          zById.set(n.id, (u * 2 - 1) * TIMELINE_Z_HALF);
        } else {
          zById.set(n.id, (hashString(`${n.id}:tz`) - 0.5) * 4.0);
        }
      } else {
        timeless.push(n);
      }
    }

    for (const n of timeless) {
      let sum = 0;
      let count = 0;
      const peers = adj.get(n.id);
      if (peers) {
        for (const pid of peers) {
          if (coreIds.has(pid)) continue;
          const pz = zById.get(pid);
          if (Number.isFinite(pz)) {
            sum += pz;
            count += 1;
          }
        }
      }
      zById.set(n.id, count > 0 ? sum / count : 0);
    }

    // 5 chronological guide rings across [-TIMELINE_Z_HALF, +TIMELINE_Z_HALF]
    const ringColors = ["#6366f1", "#3b82f6", "#38bdf8", "#2dd4bf", "#fbbf24"];
    const ringCount = span > 0 ? 5 : 4;
    const ringTimestamps = [];
    for (let i = 0; i < ringCount; i += 1) {
      const u = ringCount > 1 ? i / (ringCount - 1) : 0.5;
      ringTimestamps.push(minTs + u * span);
    }

    const ymLabels = ringTimestamps.map((ts) => formatYearMonthUTC(ts));
    const hasRepeatedMonth = new Set(ymLabels).size < ymLabels.length;
    const shortSpanDays = span / 86400;
    const sameYear =
      new Date(minTs * 1000).getUTCFullYear() === new Date(maxTs * 1000).getUTCFullYear();

    let ringLabels = ymLabels;
    if (span > 0 && (shortSpanDays < 180 || hasRepeatedMonth)) {
      const dayLabels = ringTimestamps.map((ts) => formatMonthDayUTC(ts, !sameYear));
      if (new Set(dayLabels).size === dayLabels.length) {
        ringLabels = dayLabels;
      } else {
        ringLabels = ringTimestamps.map((ts) => formatMonthDayTimeUTC(ts));
      }
    }

    strata = [];
    for (let i = 0; i < ringCount; i += 1) {
      const u = ringCount > 1 ? i / (ringCount - 1) : 0.5;
      const ts = ringTimestamps[i];
      const z = (u * 2 - 1) * TIMELINE_Z_HALF;
      strata.push({
        z,
        label: ringLabels[i],
        color: ringColors[i % ringColors.length],
        kind: "timeline_ring",
        timestamp: ts,
      });
    }
  } else {
    // mode === "layers"
    const nodeZMap = topicMap?.node_z && typeof topicMap.node_z === "object" ? topicMap.node_z : null;
    for (const n of nodes) {
      if (!n || n.id === undefined || n.id === null) continue;
      if (isCoreNode(n, coreIds)) {
        zById.set(n.id, LAYER_Z_SPAN);
        continue;
      }
      const kind = String(n.kind || "fact");
      if (TOP_LAYER_KINDS.has(kind) || isZoneK3D(n)) {
        const micro = (hashString(`${n.id}:l1`) - 0.5) * 4.0;
        zById.set(n.id, LAYER_Z_SPAN + micro);
      } else if (BOTTOM_LAYER_KINDS.has(kind)) {
        const micro = (hashString(`${n.id}:l0`) - 0.5) * 5.0;
        zById.set(n.id, -LAYER_Z_SPAN + micro);
      } else {
        // Middle stratum: fact, entity, self_fact, episode, session, world_fact, public_experience, workspace
        const sem = nodeZMap && Number.isFinite(Number(nodeZMap[n.id]))
          ? clamp(Number(nodeZMap[n.id]), -1, 1) * 5.5
          : (hashString(`${n.id}:l2`) - 0.5) * 5.0;
        zById.set(n.id, sem);
      }
    }

    strata = [
      { z: LAYER_Z_SPAN, label: "Layer 1 常青 & 知识舱", color: "#fbbf24", kind: "layer_top" },
      { z: 0, label: "Layer 2 语义图谱 & 四区", color: "#60a5fa", kind: "layer_mid" },
      { z: -LAYER_Z_SPAN, label: "Layer 0 不可变原话星尘", color: "#2dd4bf", kind: "layer_bottom" },
    ];
  }

  // Stretch only the display axis, keeping raw times, topic depths and the
  // horizontal scale intact. Guides and picking use these same coordinates.
  for (const stratum of strata) stratum.z *= spacing;

  // 3. Assemble final coords Map and compute tight finite 3D bounds
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  let minZ = Infinity;
  let maxZ = -Infinity;

  for (const n of nodes) {
    if (!n || n.id === undefined || n.id === null) continue;
    const p = planeXY.get(n.id) || { x: 0, y: 0 };
    const zVal = zById.get(n.id);
    const x = Number.isFinite(p.x) ? p.x : 0;
    const y = Number.isFinite(p.y) ? p.y : 0;
    const z = Number.isFinite(zVal) ? zVal * spacing : 0;
    coords.set(n.id, { x, y, z });
    if (x < minX) minX = x;
    if (x > maxX) maxX = x;
    if (y < minY) minY = y;
    if (y > maxY) maxY = y;
    if (z < minZ) minZ = z;
    if (z > maxZ) maxZ = z;
  }

  if (!Number.isFinite(minX)) {
    minX = -WORLD_TARGET_RADIUS;
    maxX = WORLD_TARGET_RADIUS;
    minY = -WORLD_TARGET_RADIUS;
    maxY = WORLD_TARGET_RADIUS;
    minZ = -SEMANTIC_Z_HALF;
    maxZ = SEMANTIC_Z_HALF;
  }

  const cx = (minX + maxX) * 0.5;
  const cy = (minY + maxY) * 0.5;
  const cz = (minZ + maxZ) * 0.5;
  let maxDist = 0;
  for (const pt of coords.values()) {
    const d = Math.hypot(pt.x - cx, pt.y - cy, pt.z - cz);
    if (d > maxDist) maxDist = d;
  }
  const radius = Math.max(18, maxDist);

  return {
    coords,
    bounds: { minX, maxX, minY, maxY, minZ, maxZ, cx, cy, cz, radius },
    strata,
    xyScale,
    originX,
    originY,
    zMode: mode,
  };
}

/* ---------- Pure 4x4 Column-Major Matrix Math ---------- */

/**
 * Compute column-major OpenGL/WebGL2 perspective projection matrix.
 *
 * @param {number} fovRad - vertical field of view in radians
 * @param {number} aspect - viewport width / height
 * @param {number} near - positive near clip plane
 * @param {number} far - positive far clip plane (> near)
 * @param {Float32Array} [out]
 * @returns {Float32Array}
 */
export function perspectiveMat4(fovRad, aspect, near, far, out = new Float32Array(16)) {
  const safeAspect = Number.isFinite(aspect) && aspect > 1e-4 ? aspect : 1;
  const safeNear = Number.isFinite(near) && near > 1e-4 ? near : 0.5;
  const safeFar = Number.isFinite(far) && far > safeNear + 1e-3 ? far : safeNear + 5000;
  const halfFov = clamp(Number.isFinite(fovRad) ? fovRad * 0.5 : 0.4, 0.05, 1.48);
  const f = 1.0 / Math.tan(halfFov);
  const nf = 1.0 / (safeNear - safeFar);

  out.fill(0);
  out[0] = f / safeAspect;
  out[5] = f;
  out[10] = (safeFar + safeNear) * nf;
  out[11] = -1;
  out[14] = 2 * safeFar * safeNear * nf;
  return out;
}

/**
 * Compute column-major right-handed lookAt view matrix.
 *
 * @param {number[]} eye
 * @param {number[]} target
 * @param {number[]} [up=[0,0,1]]
 * @param {Float32Array} [out]
 * @returns {Float32Array}
 */
export function lookAtMat4(eye, target, up = [0, 0, 1], out = new Float32Array(16)) {
  const ex = eye[0] || 0;
  const ey = eye[1] || 0;
  const ez = eye[2] || 0;
  const tx = target[0] || 0;
  const ty = target[1] || 0;
  const tz = target[2] || 0;
  let ux = up[0] ?? 0;
  let uy = up[1] ?? 0;
  let uz = up[2] ?? 1;

  let zx = ex - tx;
  let zy = ey - ty;
  let zz = ez - tz;
  let zLen = Math.hypot(zx, zy, zz);
  if (zLen < 1e-6) {
    zx = 0;
    zy = -1;
    zz = 0;
    zLen = 1;
  }
  zx /= zLen;
  zy /= zLen;
  zz /= zLen;

  // xAxis = normalize(cross(up, zAxis))
  let xx = uy * zz - uz * zy;
  let xy = uz * zx - ux * zz;
  let xz = ux * zy - uy * zx;
  let xLen = Math.hypot(xx, xy, xz);
  if (xLen < 1e-6) {
    // Degenerate when view direction is collinear with up; fall back to +Y
    ux = 0;
    uy = 1;
    uz = 0;
    xx = uy * zz - uz * zy;
    xy = uz * zx - ux * zz;
    xz = ux * zy - uy * zx;
    xLen = Math.hypot(xx, xy, xz) || 1;
  }
  xx /= xLen;
  xy /= xLen;
  xz /= xLen;

  // yAxis = cross(zAxis, xAxis)
  const yx = zy * xz - zz * xy;
  const yy = zz * xx - zx * xz;
  const yz = zx * xy - zy * xx;

  out[0] = xx;
  out[1] = yx;
  out[2] = zx;
  out[3] = 0;

  out[4] = xy;
  out[5] = yy;
  out[6] = zy;
  out[7] = 0;

  out[8] = xz;
  out[9] = yz;
  out[10] = zz;
  out[11] = 0;

  out[12] = -(xx * ex + xy * ey + xz * ez);
  out[13] = -(yx * ex + yy * ey + yz * ez);
  out[14] = -(zx * ex + zy * ey + zz * ez);
  out[15] = 1;
  return out;
}

/**
 * Column-major 4x4 matrix multiplication: `out = a * b`.
 *
 * @param {Float32Array|number[]} a
 * @param {Float32Array|number[]} b
 * @param {Float32Array} [out]
 * @returns {Float32Array}
 */
export function multiplyMat4(a, b, out = new Float32Array(16)) {
  const a00 = a[0], a01 = a[1], a02 = a[2], a03 = a[3];
  const a10 = a[4], a11 = a[5], a12 = a[6], a13 = a[7];
  const a20 = a[8], a21 = a[9], a22 = a[10], a23 = a[11];
  const a30 = a[12], a31 = a[13], a32 = a[14], a33 = a[15];

  for (let col = 0; col < 4; col += 1) {
    const o = col * 4;
    const b0 = b[o];
    const b1 = b[o + 1];
    const b2 = b[o + 2];
    const b3 = b[o + 3];
    out[o] = a00 * b0 + a10 * b1 + a20 * b2 + a30 * b3;
    out[o + 1] = a01 * b0 + a11 * b1 + a21 * b2 + a31 * b3;
    out[o + 2] = a02 * b0 + a12 * b1 + a22 * b2 + a32 * b3;
    out[o + 3] = a03 * b0 + a13 * b1 + a23 * b2 + a33 * b3;
  }
  return out;
}

/**
 * Convert pixel viewport insets `{ top, right, bottom, left }` into NDC principal-point
 * offsets `(ndcX, ndcY)` so the 3D camera target centers cleanly in the unobstructed sky.
 */
export function computeViewportNdcOffset(width, height, insets) {
  const w = Math.max(1, Number(width) || 1);
  const h = Math.max(1, Number(height) || 1);
  if (!insets) {
    return { ndcX: 0, ndcY: 0, safeLeft: 0, safeRight: 0, safeTop: 0, safeBottom: 0, safeW: w, safeH: h };
  }
  const safeLeft = clamp(Number(insets.left) || 0, 0, Math.max(0, w - 80));
  const safeRight = clamp(Number(insets.right) || 0, 0, Math.max(0, w - safeLeft - 80));
  const safeTop = clamp(Number(insets.top) || 0, 0, Math.max(0, h - 80));
  const safeBottom = clamp(Number(insets.bottom) || 0, 0, Math.max(0, h - safeTop - 80));
  const safeW = Math.max(80, w - safeLeft - safeRight);
  const safeH = Math.max(80, h - safeTop - safeBottom);
  const centerX = safeLeft + safeW * 0.5;
  const centerY = safeTop + safeH * 0.5;
  const ndcX = (centerX / w) * 2 - 1;
  const ndcY = 1 - (centerY / h) * 2;
  return { ndcX, ndcY, safeLeft, safeRight, safeTop, safeBottom, safeW, safeH };
}

/* ---------- 3D Orbit Camera with Smooth Inertia & Oblique Inset Centering ---------- */

export class OrbitCamera3D {
  constructor(options = {}) {
    this.yaw = Number.isFinite(options.yaw) ? options.yaw : DEFAULT_HERO_YAW;
    this.pitch = clamp(Number.isFinite(options.pitch) ? options.pitch : DEFAULT_HERO_PITCH, PITCH_MIN, PITCH_MAX);
    this.minDist = Number.isFinite(options.minDist) && options.minDist > 1 ? options.minDist : 18;
    this.maxDist = Number.isFinite(options.maxDist) && options.maxDist > this.minDist ? options.maxDist : 2400;
    this.distance = clamp(Number.isFinite(options.distance) ? options.distance : 280, this.minDist, this.maxDist);
    this.target = Array.isArray(options.target)
      ? [Number(options.target[0]) || 0, Number(options.target[1]) || 0, Number(options.target[2]) || 0]
      : [0, 0, 0];
    this.fovDeg = clamp(Number.isFinite(options.fovDeg) ? options.fovDeg : 46, 15, 110);
    this.near = Number.isFinite(options.near) && options.near > 0 ? options.near : 0.5;
    this.far = Number.isFinite(options.far) && options.far > this.near ? options.far : 6000;
    this.damping = Number.isFinite(options.damping) && options.damping > 0 ? options.damping : 11.5;

    this._goalYaw = this.yaw;
    this._goalPitch = this.pitch;
    this._goalDist = this.distance;
    this._goalTarget = [this.target[0], this.target[1], this.target[2]];
    this.baseFitDistance = this.distance;

    this._projMat = new Float32Array(16);
    this._viewMat = new Float32Array(16);
    this._vpMat = new Float32Array(16);
  }

  getEyePosition() {
    const cp = Math.cos(this.pitch);
    const sp = Math.sin(this.pitch);
    const sy = Math.sin(this.yaw);
    const cy = Math.cos(this.yaw);
    return [
      this.target[0] + this.distance * cp * sy,
      this.target[1] - this.distance * cp * cy,
      this.target[2] + this.distance * sp,
    ];
  }

  getBasisVectors() {
    const eye = this.getEyePosition();
    let fx = this.target[0] - eye[0];
    let fy = this.target[1] - eye[1];
    let fz = this.target[2] - eye[2];
    const fLen = Math.hypot(fx, fy, fz) || 1;
    fx /= fLen;
    fy /= fLen;
    fz /= fLen;

    // right = normalize(cross(forward, worldUp[0,0,1])) = normalize([fy, -fx, 0])
    let rx = fy;
    let ry = -fx;
    let rz = 0;
    const rLen = Math.hypot(rx, ry, rz);
    if (rLen > 1e-6) {
      rx /= rLen;
      ry /= rLen;
    } else {
      rx = Math.cos(this.yaw);
      ry = Math.sin(this.yaw);
    }

    // camUp = cross(right, forward)
    const ux = ry * fz - rz * fy;
    const uy = rz * fx - rx * fz;
    const uz = rx * fy - ry * fx;

    return {
      eye,
      forward: [fx, fy, fz],
      right: [rx, ry, rz],
      up: [ux, uy, uz],
    };
  }

  /**
   * Build combined `Projection * View` matrix with oblique principal-point offset
   * `(viewportOffsetNdcX, viewportOffsetNdcY)` so the 3D origin centers cleanly inside
   * the unobstructed viewport area.
   */
  getViewProjMatrix(aspect, viewportOffsetNdcX = 0, viewportOffsetNdcY = 0) {
    const fovRad = this.fovDeg * DEG_TO_RAD;
    perspectiveMat4(fovRad, aspect, this.near, this.far, this._projMat);
    const ox = Number.isFinite(viewportOffsetNdcX) ? clamp(viewportOffsetNdcX, -0.85, 0.85) : 0;
    const oy = Number.isFinite(viewportOffsetNdcY) ? clamp(viewportOffsetNdcY, -0.85, 0.85) : 0;
    // Column 2 multiplies eyeZ = -depth; setting P[8] = -ox yields clipX = +ox * depth -> ndcX = +ox
    this._projMat[8] = -ox;
    this._projMat[9] = -oy;

    const eye = this.getEyePosition();
    lookAtMat4(eye, this.target, [0, 0, 1], this._viewMat);
    return multiplyMat4(this._projMat, this._viewMat, this._vpMat);
  }

  /**
   * Project a 3D world point `(x, y, z)` to CSS screen pixels `(sx, sy)` plus camera depth & scale.
   */
  projectPoint(x, y, z, width, height, insets = null, cachedVp = null) {
    const w = Math.max(1, Number(width) || 1);
    const h = Math.max(1, Number(height) || 1);
    let vp = cachedVp;
    if (!vp) {
      const off = computeViewportNdcOffset(w, h, insets);
      vp = this.getViewProjMatrix(w / h, off.ndcX, off.ndcY);
    }

    const clipX = vp[0] * x + vp[4] * y + vp[8] * z + vp[12];
    const clipY = vp[1] * x + vp[5] * y + vp[9] * z + vp[13];
    const clipZ = vp[2] * x + vp[6] * y + vp[10] * z + vp[14];
    const clipW = vp[3] * x + vp[7] * y + vp[11] * z + vp[15];

    if (!Number.isFinite(clipW) || clipW <= 1e-4) {
      return { sx: -9999, sy: -9999, depth: clipW || 0, ndcZ: 2, visible: false, scale: 0 };
    }

    const invW = 1 / clipW;
    const ndcX = clipX * invW;
    const ndcY = clipY * invW;
    const ndcZ = clipZ * invW;
    const sx = (ndcX * 0.5 + 0.5) * w;
    const sy = (0.5 - ndcY * 0.5) * h;
    const focalPx = (h * 0.5) / Math.tan(this.fovDeg * DEG_TO_RAD * 0.5);
    const scale = focalPx * invW;
    const visible =
      ndcZ >= -1 &&
      ndcZ <= 1 &&
      sx >= -96 &&
      sx <= w + 96 &&
      sy >= -96 &&
      sy <= h + 96;

    return { sx, sy, depth: clipW, ndcZ, visible, scale };
  }

  /** Fit a generic bounding sphere, or frame a star map with its actual projected extents. */
  fitBounds(bounds, width, height, insets = null, { immediate = false, mode, coords } = {}) {
    const w = Math.max(1, Number(width) || 1280);
    const h = Math.max(1, Number(height) || 720);
    const off = computeViewportNdcOffset(w, h, insets);
    const aspect = w / h;
    const halfFovY = this.fovDeg * DEG_TO_RAD * 0.5;
    const tanHalfY = Math.tan(halfFovY);
    const effTanY = tanHalfY * (off.safeH / h);
    const effTanX = tanHalfY * aspect * (off.safeW / w);

    const r = Math.max(18, Number(bounds?.radius) || WORLD_TARGET_RADIUS);
    const cx = Number.isFinite(bounds?.cx) ? bounds.cx : 0;
    const cy = Number.isFinite(bounds?.cy) ? bounds.cy : 0;
    let cz = Number.isFinite(bounds?.cz) ? bounds.cz : 0;
    let yaw = DEFAULT_HERO_YAW;
    let pitch = DEFAULT_HERO_PITCH;
    let distRaw = (r / Math.max(0.08, Math.min(effTanX, effTanY))) * 1.18;
    if (coords?.size && Z_MODES.includes(mode)) {
      const portrait = off.safeW < off.safeH * 0.98;
      const semantic = mode === "semantic";
      if (semantic) {
        // Look down into the disc on phones. On a wide display leave space
        // below the binary for the foreshortened near rim of the knowledge ring.
        yaw = portrait ? 0.30 : 0.37;
        pitch = portrait ? 1.20 : 0.56;
        if (!portrait) cz -= r * 0.145;
      } else {
        yaw = mode === "timeline" ? 0.10 : 0.31;
        pitch = portrait ? 0.35 : (mode === "timeline" ? 0.25 : 0.22);
      }

      const co = Math.cos(yaw), si = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const focal = h / (2 * tanHalfY);
      const pad = semantic ? 12 : Math.min(off.safeW * 0.12, mode === "layers" ? 132 : 88);
      const halfX = Math.max(24, off.safeW / 2 - pad);
      const halfY = Math.max(24, off.safeH / 2 - 15);
      // At distance d, a point projects to focal * (right, up) / (d - near).
      // Solve both inequalities, including depth, instead of fitting an empty
      // sphere around a thin disc. Keep the resulting zoom baseline at 1.
      distRaw = focal * WORLD_TARGET_RADIUS / Math.min(halfX, halfY * (semantic && !portrait ? 1.24 : 1));
      for (const point of coords.values()) {
        const x = point.x - cx, y = point.y - cy, z = point.z - cz;
        const forward = si * x - co * y;
        const near = cp * forward + sp * z;
        const right = co * x + si * y;
        const up = cp * z - sp * forward;
        distRaw = Math.max(distRaw, near + focal * Math.max(Math.abs(right) / halfX, Math.abs(up) / halfY));
      }
    }
    if (distRaw * 3.5 > this.maxDist) {
      this.maxDist = Math.ceil(distRaw * 3.5);
    }
    const dist = clamp(distRaw, this.minDist, this.maxDist);

    this._goalYaw = yaw;
    this._goalPitch = pitch;
    this._goalDist = dist;
    this._goalTarget = [cx, cy, cz];
    this.baseFitDistance = dist;

    if (immediate) {
      this.yaw = this._goalYaw;
      this.pitch = this._goalPitch;
      this.distance = this._goalDist;
      this.target[0] = cx;
      this.target[1] = cy;
      this.target[2] = cz;
    }
  }

  /**
   * Smoothly fly camera target to `(x, y, z)` and optional zoom `distance`.
   */
  flyTo(x, y, z, distance = null) {
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) return;
    this._goalTarget = [x, y, z];
    if (Number.isFinite(distance) && distance > 0) {
      this._goalDist = clamp(distance, this.minDist, this.maxDist);
    } else {
      const cozy = Math.min(this._goalDist, Math.max(this.minDist * 2.2, this.baseFitDistance * 0.36));
      this._goalDist = clamp(cozy, this.minDist, this.maxDist);
    }
  }

  /**
   * Spherical orbit rotation by pointer delta `(dxPx, dyPx)`.
   */
  orbit(dxPx, dyPx) {
    const dx = Number(dxPx) || 0;
    const dy = Number(dyPx) || 0;
    this._goalYaw -= dx * 0.0062;
    this._goalPitch = clamp(this._goalPitch + dy * 0.0058, PITCH_MIN, PITCH_MAX);
  }

  /**
   * Screen-plane camera pan by pointer delta `(dxPx, dyPx)`.
   */
  pan(dxPx, dyPx, width, height) {
    const dx = Number(dxPx) || 0;
    const dy = Number(dyPx) || 0;
    if (dx === 0 && dy === 0) return;
    const h = Math.max(1, Number(height) || Number(width) || 720);
    const worldPerPx = (2 * this._goalDist * Math.tan(this.fovDeg * DEG_TO_RAD * 0.5)) / h;
    const { right, up } = this.getBasisVectors();
    this._goalTarget[0] += (-right[0] * dx + up[0] * dy) * worldPerPx;
    this._goalTarget[1] += (-right[1] * dx + up[1] * dy) * worldPerPx;
    this._goalTarget[2] += (-right[2] * dx + up[2] * dy) * worldPerPx;
  }

  /**
   * Smooth dolly zoom scaling target distance by `factor` (`< 1` zooms in, `> 1` zooms out).
   */
  dolly(factor) {
    const f = Number(factor);
    if (!Number.isFinite(f) || f <= 0) return;
    this._goalDist = clamp(this._goalDist * f, this.minDist, this.maxDist);
  }

  /**
   * Equivalent zoom ratio relative to full-galaxy fit distance (`> 1.22` triggers full tier).
   */
  getEquivalentZoom() {
    const base = this.baseFitDistance > 1 ? this.baseFitDistance : 280;
    return base / Math.max(1e-3, this._goalDist);
  }

  /**
   * Advance inertia / goal interpolation by `dt` seconds.
   * Returns `true` while still moving, `false` once settled (enabling 0-FPS idle sleep).
   */
  step(dt) {
    const safeDt = clamp(Number(dt) || 0.016, 0.001, 0.1);
    const k = 1 - Math.exp(-this.damping * safeDt);

    const dYaw = this._goalYaw - this.yaw;
    const dPitch = this._goalPitch - this.pitch;
    const dDist = this._goalDist - this.distance;
    const dTx = this._goalTarget[0] - this.target[0];
    const dTy = this._goalTarget[1] - this.target[1];
    const dTz = this._goalTarget[2] - this.target[2];

    const settled =
      Math.abs(dYaw) < 1e-4 &&
      Math.abs(dPitch) < 1e-4 &&
      Math.abs(dDist) < 1e-2 &&
      Math.abs(dTx) < 1e-2 &&
      Math.abs(dTy) < 1e-2 &&
      Math.abs(dTz) < 1e-2;

    if (settled) {
      this.yaw = this._goalYaw;
      this.pitch = clamp(this._goalPitch, PITCH_MIN, PITCH_MAX);
      this.distance = clamp(this._goalDist, this.minDist, this.maxDist);
      this.target[0] = this._goalTarget[0];
      this.target[1] = this._goalTarget[1];
      this.target[2] = this._goalTarget[2];
      return false;
    }

    this.yaw += dYaw * k;
    this.pitch = clamp(this.pitch + dPitch * k, PITCH_MIN, PITCH_MAX);
    this.distance = clamp(this.distance + dDist * k, this.minDist, this.maxDist);
    this.target[0] += dTx * k;
    this.target[1] += dTy * k;
    this.target[2] += dTz * k;

    // Check post-step convergence so final frame snaps cleanly
    const stillMoving =
      Math.abs(this._goalYaw - this.yaw) >= 1e-4 ||
      Math.abs(this._goalPitch - this.pitch) >= 1e-4 ||
      Math.abs(this._goalDist - this.distance) >= 1e-2 ||
      Math.abs(this._goalTarget[0] - this.target[0]) >= 1e-2 ||
      Math.abs(this._goalTarget[1] - this.target[1]) >= 1e-2 ||
      Math.abs(this._goalTarget[2] - this.target[2]) >= 1e-2;

    if (!stillMoving) {
      this.yaw = this._goalYaw;
      this.pitch = clamp(this._goalPitch, PITCH_MIN, PITCH_MAX);
      this.distance = clamp(this._goalDist, this.minDist, this.maxDist);
      this.target[0] = this._goalTarget[0];
      this.target[1] = this._goalTarget[1];
      this.target[2] = this._goalTarget[2];
      return false;
    }
    return true;
  }
}

/* ---------- Screen-Space 3D Node & Edge Picking ---------- */

/**
 * Pick the best projected 3D node within `hitRadiusPx` of `(screenX, screenY)`,
 * preferring closer-to-camera depth and closer screen distance.
 *
 * @param {number} screenX
 * @param {number} screenY
 * @param {Array<{node?: object, sx: number, sy: number, depth: number, visible?: boolean, radiusPx?: number}>} projectedNodes
 * @param {number} [hitRadiusPx=14]
 * @returns {object|null}
 */
export function pickNode3D(screenX, screenY, projectedNodes, hitRadiusPx = 14) {
  if (
    !Number.isFinite(screenX) ||
    !Number.isFinite(screenY) ||
    !Array.isArray(projectedNodes) ||
    projectedNodes.length === 0
  ) {
    return null;
  }

  const baseR = Number.isFinite(hitRadiusPx) && hitRadiusPx > 0 ? hitRadiusPx : 14;
  let front = null;
  let bestItem = null;
  let bestScore = Infinity;

  for (let i = 0; i < projectedNodes.length; i += 1) {
    const item = projectedNodes[i];
    if (!item || item.visible === false) continue;
    const { sx, sy, depth } = item;
    if (!Number.isFinite(sx) || !Number.isFinite(sy) || !Number.isFinite(depth) || depth <= 0) {
      continue;
    }
    const effR = Math.max(baseR, (Number(item.radiusPx) || 0) + 4);
    const dx = screenX - sx;
    const dy = screenY - sy;
    if (Math.abs(dx) > effR || Math.abs(dy) > effR) continue;
    const distPx = Math.hypot(dx, dy);
    if (distPx > effR) continue;

    // The opaque horizons are painted last. A closer but obscured speck must
    // never steal a click inside a disc. Outside it use the usual hit radius.
    if (item.isCore && distPx <= item.radiusPx) {
      if (!front || depth < front.depth) front = item;
      continue;
    }
    if (item.occluded) continue;
    const sNorm = distPx / effR;
    const score = depth * (1 + (item.radiusPx ? 1.4 : 0.18) * sNorm) * (item.highlighted ? 0.22 : 1);
    if (score < bestScore) {
      bestScore = score;
      bestItem = item;
    }
  }

  const hit = front || bestItem;
  return hit ? (hit.node ?? hit) : null;
}

function pointToSegmentDistSq(px, py, x0, y0, x1, y1) {
  const dx = x1 - x0;
  const dy = y1 - y0;
  const lenSq = dx * dx + dy * dy;
  if (lenSq <= 1e-6) {
    const ex = px - x0;
    const ey = py - y0;
    return ex * ex + ey * ey;
  }
  const t = clamp(((px - x0) * dx + (py - y0) * dy) / lenSq, 0, 1);
  const cx = x0 + t * dx;
  const cy = y0 + t * dy;
  const ex = px - cx;
  const ey = py - cy;
  return ex * ex + ey * ey;
}

/**
 * Pick the closest interactive projected 3D edge within `hitRadiusPx` of `(screenX, screenY)`.
 *
 * @param {number} screenX
 * @param {number} screenY
 * @param {Array<{edge?: object, x0: number, y0: number, x1: number, y1: number, depth?: number, interactive?: boolean}>} projectedEdges
 * @param {number} [hitRadiusPx=9]
 * @returns {object|null}
 */
export function pickEdge3D(screenX, screenY, projectedEdges, hitRadiusPx = 9) {
  if (
    !Number.isFinite(screenX) ||
    !Number.isFinite(screenY) ||
    !Array.isArray(projectedEdges) ||
    projectedEdges.length === 0
  ) {
    return null;
  }

  const maxR = Number.isFinite(hitRadiusPx) && hitRadiusPx > 0 ? hitRadiusPx : 9;
  const maxRSq = maxR * maxR;
  let bestItem = null;
  let bestScore = Infinity;

  for (let i = 0; i < projectedEdges.length; i += 1) {
    const item = projectedEdges[i];
    if (!item || item.interactive === false) continue;
    const { x0, y0, x1, y1 } = item;
    if (!Number.isFinite(x0) || !Number.isFinite(y0) || !Number.isFinite(x1) || !Number.isFinite(y1)) {
      continue;
    }
    const minX = Math.min(x0, x1) - maxR;
    const maxX = Math.max(x0, x1) + maxR;
    const minY = Math.min(y0, y1) - maxR;
    const maxY = Math.max(y0, y1) + maxR;
    if (screenX < minX || screenX > maxX || screenY < minY || screenY > maxY) continue;

    const dSq = pointToSegmentDistSq(screenX, screenY, x0, y0, x1, y1);
    if (dSq > maxRSq) continue;

    const dist = Math.sqrt(dSq);
    const depthBias = Number.isFinite(item.depth) && item.depth > 0 ? item.depth * 0.0015 : 0;
    const score = dist + depthBias;
    if (score < bestScore) {
      bestScore = score;
      bestItem = item;
    }
  }

  return bestItem ? (bestItem.edge ?? bestItem) : null;
}
