/**
 * Hakimi Memory — Off-Main-Thread Galaxy Layout Engine & Web Worker Client.
 *
 * Pure ES module with ZERO DOM/document dependencies so `computeGalaxyLayoutSnapshot`
 * and `hydrateGalaxyLayoutSnapshot` run identically in Web Workers, browsers, and
 * Node.js (`node --test`). Uses transferable `Float32Array` buffers for zero-copy
 * coordinate handoff back to the main thread.
 */

import {
  applyGalaxyForces,
  seedSemanticGalaxy,
  shouldPreserveUnpinnedGalaxyPos,
  synthesizeBinaryCoreTidalEdges,
} from "./galaxy_layout.js";
import { isKnowledgeNode } from "./knowledge_ring.js";

/**
 * Packed Float32Array layout stride per node:
 *   [0] x
 *   [1] y
 *   [2] homeX
 *   [3] homeY
 *   [4] vx
 *   [5] vy
 *   [6] orbit
 *   [7] chargeScale
 *   [8] anchorStrength
 *   [9] radialStrength
 */
export const NODE_COORD_STRIDE = 10;

const IDX_X = 0;
const IDX_Y = 1;
const IDX_HOME_X = 2;
const IDX_HOME_Y = 3;
const IDX_VX = 4;
const IDX_VY = 5;
const IDX_ORBIT = 6;
const IDX_CHARGE_SCALE = 7;
const IDX_ANCHOR_STRENGTH = 8;
const IDX_RADIAL_STRENGTH = 9;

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

function computeDefaultRadius(node) {
  const heat = Number(node?.heat || 1);
  const deg = Number(node?.degree || 0);
  switch (node?.kind) {
    case "entity":
      return clamp(11 + Math.sqrt(Math.max(1, deg)) * 3.1, 11, 21);
    case "fact":
      return clamp(8.5 + Math.sqrt(Math.max(1, heat)) * 2.1 + Math.min(deg, 8) * 0.65, 9, 20);
    case "episode":
      return clamp(10.5 + Math.min(deg, 6) * 0.8, 10.5, 16);
    case "notebook":
      return node?.pinned ? 13.5 : 10.5;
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
      return node?.pinned || node?.meta?.pinned ? 14.5 : 12.5;
    case "knowledge_doc":
      return node?.pinned || node?.meta?.pinned ? 15.5 : 13.5;
    default:
      return 9.5;
  }
}

function clonePlainMeta(meta, { stripHeavyPreview = false } = {}) {
  if (!meta || typeof meta !== "object") return {};
  const out = {};
  for (const [k, v] of Object.entries(meta)) {
    if (stripHeavyPreview && k === "preview_data_url") continue;
    if (v === null || v === undefined) {
      out[k] = v;
    } else if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
      out[k] = v;
    } else if (Array.isArray(v)) {
      out[k] = v.filter(
        (item) =>
          item === null ||
          typeof item === "string" ||
          typeof item === "number" ||
          typeof item === "boolean"
      );
    }
  }
  return out;
}

function cloneLightNode(n, { stripHeavyPreview = false } = {}) {
  if (!n || typeof n !== "object") return null;
  const radius = Number.isFinite(n.radius) ? n.radius : computeDefaultRadius(n);
  const idSeed = Number.isFinite(n.idSeed) ? n.idSeed : hashString(n.id ?? "");
  return {
    id: n.id,
    raw_id: n.raw_id,
    kind: n.kind,
    zone: n.zone,
    label: n.label,
    subtitle: n.subtitle,
    text: n.text,
    preview: n.preview,
    category: n.category,
    source: n.source,
    tags: Array.isArray(n.tags) ? n.tags.slice() : [],
    entities: Array.isArray(n.entities) ? n.entities.slice() : [],
    evidence_event_ids: Array.isArray(n.evidence_event_ids) ? n.evidence_event_ids.slice() : undefined,
    heat: n.heat,
    pinned: Boolean(n.pinned),
    degree: Number.isFinite(Number(n.degree)) ? Number(n.degree) : 0,
    is_active: n.is_active,
    superseded_by: n.superseded_by,
    valid_from: n.valid_from,
    created_at: n.created_at,
    updated_at: n.updated_at,
    radius,
    visualRadius: Number.isFinite(n.visualRadius) ? n.visualRadius : radius,
    idSeed,
    x: Number.isFinite(n.x) ? n.x : 0,
    y: Number.isFinite(n.y) ? n.y : 0,
    vx: 0,
    vy: 0,
    fx: n.fx !== null && n.fx !== undefined && Number.isFinite(n.fx) ? n.fx : null,
    fy: n.fy !== null && n.fy !== undefined && Number.isFinite(n.fy) ? n.fy : null,
    pinnedPos: Boolean(n.pinnedPos),
    meta: clonePlainMeta(n.meta, { stripHeavyPreview }),
    has_public_lens: n.has_public_lens,
    domain_scope: n.domain_scope,
    visibility_tier: n.visibility_tier,
    lineage_id: n.lineage_id,
  };
}

function resolveRawEdgeIds(edge) {
  const srcId =
    typeof edge?.source === "string"
      ? edge.source
      : edge?.srcNode?.id ?? (typeof edge?.source === "object" ? edge.source?.id : undefined);
  const dstId =
    typeof edge?.target === "string"
      ? edge.target
      : edge?.dstNode?.id ?? (typeof edge?.target === "object" ? edge.target?.id : undefined);
  return [srcId, dstId];
}

function cloneWireEdge(e) {
  if (!e || typeof e !== "object") return null;
  const [srcId, dstId] = resolveRawEdgeIds(e);
  if (!srcId || !dstId) return null;
  return {
    id: e.id,
    source: srcId,
    target: dstId,
    kind: e.kind,
    relation: e.relation,
    weight: e.weight,
    directed: e.directed,
    xray_only: Boolean(e.xray_only),
    meta: e.meta ? clonePlainMeta(e.meta) : undefined,
  };
}

function normalizePrevPosMap(prevPosEntries) {
  const prevMap = new Map();
  const pack = (pos) => ({
    x: pos.x,
    y: pos.y,
    homeX: pos.homeX,
    homeY: pos.homeY,
    nebulaTopic: pos.nebulaTopic ?? null,
    fx: pos.fx,
    fy: pos.fy,
    pinnedPos: Boolean(pos.pinnedPos),
  });
  if (prevPosEntries instanceof Map) {
    for (const [id, pos] of prevPosEntries) {
      if (id != null && pos && typeof pos === "object") {
        prevMap.set(id, pack(pos));
      }
    }
  } else if (Array.isArray(prevPosEntries)) {
    for (const entry of prevPosEntries) {
      if (Array.isArray(entry) && entry.length >= 2 && entry[0] != null && entry[1]) {
        prevMap.set(entry[0], pack(entry[1]));
      }
    }
  }
  return prevMap;
}

function normalizeTopicHues(rawHues) {
  if (rawHues instanceof Map) return rawHues;
  if (Array.isArray(rawHues)) {
    const map = new Map();
    for (const pair of rawHues) {
      if (Array.isArray(pair) && pair.length >= 2) {
        map.set(pair[0], pair[1]);
      }
    }
    return map;
  }
  return null;
}

// Stage membership is constant throughout one solve. Settled stars still exert
// forces on newcomers, but neither fixed/fixed pairs nor springs between two
// fixed endpoints can affect any final coordinate.
function prewarmGalaxy(activeNodes, edges, galaxyState, alpha, steps) {
  if (!activeNodes.length || !steps || !(alpha > 0)) return;
  const coreIds = galaxyState?.core?.coreIds;
  const activeIndex = new Map();
  const moving = [];
  const fixed = [];
  const sweep = [];
  for (const n of activeNodes) {
    activeIndex.set(n.id, n);
    const locked = (Number.isFinite(n.fx) && Number.isFinite(n.fy)) || coreIds?.has(n.id);
    (locked ? fixed : moving).push(n);
    const charge = n.chargeScale ?? 1;
    if (charge !== 0) {
      sweep.push({
        node: n, index: sweep.length, locked, charge,
        moon: n.galaxyRole === "moon", sun: n.galaxyRole === "sun",
        radius: Number.isFinite(n.radius) ? n.radius : 10,
      });
    }
  }
  const dynamic = new Set(moving);
  const springs = edges.filter(e =>
    activeIndex.has(e.source) && activeIndex.has(e.target) &&
    (dynamic.has(e.srcNode) || dynamic.has(e.dstNode))
  );
  const rows = new Map();
  for (let step = 0; step < steps && alpha > 0; step += 1) {
    if (moving.length) {
      repelNearby(sweep, rows, alpha);
      applyGalaxyForces(moving, springs, galaxyState, alpha, activeIndex);
    }
    for (const n of fixed) {
      if (Number.isFinite(n.fx) && Number.isFinite(n.fy)) {
        n.x = n.fx;
        n.y = n.fy;
      }
      n.vx = 0;
      n.vy = 0;
    }
    if (!moving.length) break;
    for (const n of moving) {
      let vx = Number.isFinite(n.vx) ? n.vx * 0.84 : 0;
      let vy = Number.isFinite(n.vy) ? n.vy * 0.84 : 0;
      const speed = Math.hypot(vx, vy);
      if (speed > 18) {
        vx = (vx / speed) * 18;
        vy = (vy / speed) * 18;
      }
      n.vx = vx;
      n.vy = vy;
      const nextX = n.x + vx;
      const nextY = n.y + vy;
      n.x = Number.isFinite(nextX) ? nextX : Number.isFinite(n.homeX) ? n.homeX : 0;
      n.y = Number.isFinite(nextY) ? nextY : Number.isFinite(n.homeY) ? n.homeY : 0;
    }
    alpha *= 0.986;
  }
}

// Keep the original stable x-order, including the input-order tie break after
// stars cross. Each row holds prior stars in that same order. Visiting pairs by
// right endpoint preserves the sequence of additions to *each* velocity.
function repelNearby(sweep, rows, a) {
  const range = 132;
  const rangeSq = range * range;
  const rowHeight = 144; // > range, so only the two adjacent rows can overlap.
  sweep.sort((u, v) => u.node.x - v.node.x || u.index - v.index);
  for (const row of rows.values()) {
    row.items.length = 0;
    row.first = 0;
  }
  for (const right of sweep) {
    const nj = right.node;
    const band = Math.floor(nj.y / rowHeight);
    const row = rows.get(band);
    if (row) {
      const items = row.items;
      while (row.first < items.length && nj.x - items[row.first].node.x > range) row.first++;
      for (let i = row.first; i < items.length; i++) {
        const left = items[i];
        if (left.locked && right.locked) continue;
        const ni = left.node;
        let dx = nj.x - ni.x;
        let dy = nj.y - ni.y;
        const moons = left.moon && right.moon;
        if (moons ? dx > 38 || Math.abs(dy) > 38 : Math.abs(dy) > range) continue;
        let d2 = dx * dx + dy * dy;
        if (d2 > rangeSq) continue;
        if (d2 < 1) {
          dx = (hashString(`${ni.id}${nj.id}`) - 0.5) * 2;
          dy = (hashString(`${nj.id}${ni.id}`) - 0.5) * 2;
          d2 = dx * dx + dy * dy + 1;
        }
        const dist = Math.sqrt(d2);
        const ux = dx / dist;
        const uy = dy / dist;

        const chargeFactor = left.charge * right.charge;
        const force = (3900 / Math.max(520, d2)) * a * chargeFactor;
        ni.vx -= ux * force;
        ni.vy -= uy * force;
        nj.vx += ux * force;
        nj.vy += uy * force;

        const pad = moons ? 10 : left.moon || right.moon ? 14 : left.sun && right.sun ? 48 : 22;
        const minSep = left.radius + right.radius + pad;
        if (dist < minSep) {
          const push = (minSep - dist) * 0.16 * a * chargeFactor;
          ni.vx -= ux * push;
          ni.vy -= uy * push;
          nj.vx += ux * push;
          nj.vy += uy * push;
        }
      }
    }
    // Append to all rows a future partner could query. No per-pair grid
    // lookups, duplicate pairs or neighbor sorting inside the inner loop.
    for (let offset = -1; offset <= 1; offset++) {
      const key = band + offset;
      let dest = rows.get(key);
      if (!dest) rows.set(key, dest = { items: [], first: 0 });
      dest.items.push(right);
    }
  }
}

function cloneSpine(spine) {
  if (!spine || typeof spine !== "object") return null;
  if (!Array.isArray(spine.p0) || !Array.isArray(spine.p1) || !Array.isArray(spine.p2)) {
    return null;
  }
  return {
    p0: [Number(spine.p0[0]) || 0, Number(spine.p0[1]) || 0],
    p1: [Number(spine.p1[0]) || 0, Number(spine.p1[1]) || 0],
    p2: [Number(spine.p2[0]) || 0, Number(spine.p2[1]) || 0],
  };
}

function cloneSpur(spur) {
  if (!spur || typeof spur !== "object") return null;
  if (!Array.isArray(spur.p0) || !Array.isArray(spur.p1) || !Array.isArray(spur.p2)) {
    return null;
  }
  return {
    p0: [Number(spur.p0[0]) || 0, Number(spur.p0[1]) || 0],
    p1: [Number(spur.p1[0]) || 0, Number(spur.p1[1]) || 0],
    p2: [Number(spur.p2[0]) || 0, Number(spur.p2[1]) || 0],
    width: Number(spur.width) || 0,
    rot: Number(spur.rot) || 0,
  };
}

function cloneLobes(lobes) {
  if (!Array.isArray(lobes)) return [];
  return lobes.map((l) => ({
    dx: Number(l?.dx) || 0,
    dy: Number(l?.dy) || 0,
    rx: Number(l?.rx) || 0,
    ry: Number(l?.ry) || 0,
    rot: Number(l?.rot) || 0,
    alpha: Number.isFinite(l?.alpha) ? l.alpha : 0.7,
    hueShift: Number(l?.hueShift) || 0,
  }));
}

function cloneKnowledgeRing(ring) {
  if (!ring || typeof ring !== "object") return null;
  return {
    outerGalaxyRadius: Number(ring.outerGalaxyRadius) || 0,
    innerR: Number(ring.innerR) || 0,
    midR: Number(ring.midR) || 0,
    outerR: Number(ring.outerR) || 0,
    count: Number(ring.count) || 0,
    sectors: Array.isArray(ring.sectors)
      ? ring.sectors.map((s) => ({
          key: s.key,
          name: s.name,
          angle: Number(s.angle) || 0,
          hue: Number.isFinite(s.hue) ? s.hue : 210,
          count: Number(s.count) || 0,
        }))
      : [],
  };
}

function serializeSubCluster(sub) {
  let memberIds = [];
  if (sub?.memberIds && typeof sub.memberIds[Symbol.iterator] === "function") {
    memberIds = Array.from(sub.memberIds);
  } else if (Array.isArray(sub?.members)) {
    memberIds = sub.members.map((m) => m?.id).filter((id) => id != null);
  }
  return {
    key: sub.key,
    parentKey: sub.parentKey,
    parentName: sub.parentName,
    slot: sub.slot,
    name: sub.name,
    terms: Array.isArray(sub.terms) ? sub.terms.slice() : [],
    hue: sub.hue,
    x: sub.x,
    y: sub.y,
    rx: sub.rx,
    ry: sub.ry,
    count: sub.count,
    memberIds,
    ...(sub.shownCount !== undefined ? { shownCount: sub.shownCount } : {}),
    ...(sub.historicalTitle !== undefined ? { historicalTitle: sub.historicalTitle } : {}),
  };
}

function serializeGalaxyState(galaxyState, workNodes) {
  if (!galaxyState || typeof galaxyState !== "object") return null;

  // Group member node IDs by nebula key so wire nebulae preserve complete membership
  // even though seedSemanticGalaxy strips internal `neb.members` from Zone 2 nebulae.
  const membersByNebulaKey = new Map();
  for (const n of workNodes) {
    const k = n.nebulaTopic ?? galaxyState.nodeNebula?.get(n.id) ?? null;
    if (!k) continue;
    let arr = membersByNebulaKey.get(k);
    if (!arr) {
      arr = [];
      membersByNebulaKey.set(k, arr);
    }
    arr.push(n.id);
  }

  const core = galaxyState.core || {};
  const coreWire = {
    boiserId: core.boiserNode?.id ?? null,
    hakimiId: core.hakimiNode?.id ?? null,
    binaryRadius: Number.isFinite(core.binaryRadius) ? core.binaryRadius : 0,
    coreScale: Number.isFinite(core.coreScale) ? core.coreScale : 1,
    exclusionRadius: Number.isFinite(core.exclusionRadius) ? core.exclusionRadius : 220,
    coronaInner: Number.isFinite(core.coronaInner) ? core.coronaInner : 240,
    coronaOuter: Number.isFinite(core.coronaOuter) ? core.coronaOuter : 355,
    baseAngle: Number.isFinite(core.baseAngle) ? core.baseAngle : -0.42,
    omega: Number.isFinite(core.omega) ? core.omega : 0.048,
    currentAngle: Number.isFinite(core.currentAngle)
      ? core.currentAngle
      : Number.isFinite(core.baseAngle)
        ? core.baseAngle
        : -0.42,
    coreIds:
      core.coreIds && typeof core.coreIds[Symbol.iterator] === "function"
        ? Array.from(core.coreIds)
        : [],
  };

  const nebulaeWire = Array.isArray(galaxyState.nebulae)
    ? galaxyState.nebulae.map((neb) => {
        let memberIds;
        if (Array.isArray(neb.members) && neb.members.length > 0) {
          memberIds = neb.members.map((m) => m?.id).filter((id) => id != null);
        } else if (neb.memberIds && typeof neb.memberIds[Symbol.iterator] === "function") {
          memberIds = Array.from(neb.memberIds);
        } else {
          memberIds = membersByNebulaKey.get(neb.key) || [];
        }

        const wire = {
          key: neb.key,
          index: neb.index,
          name: neb.name,
          terms: Array.isArray(neb.terms) ? neb.terms.slice() : [],
          hue: neb.hue,
          x: neb.x,
          y: neb.y,
          rx: neb.rx,
          ry: neb.ry,
          rot: neb.rot,
          count: neb.count,
          primaryEntities: Array.isArray(neb.primaryEntities) ? neb.primaryEntities.slice() : [],
          spine: cloneSpine(neb.spine),
          spur: cloneSpur(neb.spur),
          lobes: cloneLobes(neb.lobes),
          subClusters: Array.isArray(neb.subClusters)
            ? neb.subClusters.map(serializeSubCluster)
            : [],
          memberIds,
        };
        if (Number.isFinite(neb.spineLen)) wire.spineLen = neb.spineLen;
        if (Number.isFinite(neb.crossWidth)) wire.crossWidth = neb.crossWidth;
        if (Number.isFinite(neb.baseHue)) wire.baseHue = neb.baseHue;
        if (Number.isFinite(neb.worldHue)) wire.worldHue = neb.worldHue;
        if (Number.isFinite(neb.selfCount)) wire.selfCount = neb.selfCount;
        if (Number.isInteger(neb.sourceTopic) || neb.sourceTopic === null) {
          wire.sourceTopic = neb.sourceTopic;
        }
        if (Array.isArray(neb.sourceTopics)) {
          wire.sourceTopics = neb.sourceTopics.filter(Number.isInteger);
        }
        if (Number.isInteger(neb.sourceIndex) || neb.sourceIndex === null) {
          wire.sourceIndex = neb.sourceIndex;
        }
        if (neb.isSelfNebula !== undefined) wire.isSelfNebula = Boolean(neb.isSelfNebula);
        if (neb.zone !== undefined) wire.zone = neb.zone;
        if (neb.shownCount !== undefined) wire.shownCount = neb.shownCount;
        if (neb.historicalTitle !== undefined) wire.historicalTitle = neb.historicalTitle;
        return wire;
      })
    : [];

  return {
    chartRadius: Number.isFinite(galaxyState.chartRadius) ? galaxyState.chartRadius : 900,
    core: coreWire,
    nebulae: nebulaeWire,
    nodeNebula:
      galaxyState.nodeNebula instanceof Map ? Array.from(galaxyState.nodeNebula.entries()) : [],
    entityAnchor:
      galaxyState.entityAnchor instanceof Map ? Array.from(galaxyState.entityAnchor.entries()) : [],
    knowledgeRing: cloneKnowledgeRing(galaxyState.knowledgeRing),
  };
}

/**
 * Pure, structured-clone-friendly Galaxy layout + physics pre-warm solver.
 * Never mutates caller input arrays, node objects, edge objects, or `topicMap`.
 *
 * @param {object} params
 * @param {Array<object>} params.nodes
 * @param {Array<object>} params.edges
 * @param {object|null} [params.topicMap=null]
 * @param {Array<[string, object]>|Map<string, object>} [params.prevPosEntries=[]]
 * @param {object} [params.options={}]
 * @returns {{
 *   coords: Float32Array,
 *   roles: Array<[string|null, string|null, string|null]>,
 *   nodeIds: Array<string>,
 *   knowledgeNodeMeta: Array<[string, number, string, string, number]>,
 *   galaxyStateWire: object,
 *   chartRadius: number,
 * }}
 */
export function computeGalaxyLayoutSnapshot({
  nodes = [],
  edges = [],
  topicMap = null,
  prevPosEntries = [],
  options = {},
} = {}) {
  const workNodes = [];
  const workNodeById = new Map();
  for (const rn of Array.isArray(nodes) ? nodes : []) {
    const cloned = cloneLightNode(rn);
    if (!cloned || cloned.id == null) continue;
    workNodes.push(cloned);
    workNodeById.set(cloned.id, cloned);
  }

  const prevMap = normalizePrevPosMap(prevPosEntries);
  const rawEdges = Array.isArray(edges) ? edges : [];
  let edgeInput = rawEdges;
  if (options?.synthesizeCoreTidalEdges) {
    const synthEdges = synthesizeBinaryCoreTidalEdges(workNodes, rawEdges);
    if (synthEdges.length > 0) edgeInput = [...rawEdges, ...synthEdges];
  }

  const workEdges = [];
  for (const re of edgeInput) {
    const base = cloneWireEdge(re);
    if (!base) continue;
    const srcNode = workNodeById.get(base.source);
    const dstNode = workNodeById.get(base.target);
    if (!srcNode || !dstNode) continue;
    base.srcNode = srcNode;
    base.dstNode = dstNode;
    workEdges.push(base);
  }

  const seedOptions = { driftAwarePreserve: true };
  if (Number.isFinite(Number(options?.expectedNodeCount)) && Number(options.expectedNodeCount) > 0) {
    seedOptions.expectedNodeCount = Number(options.expectedNodeCount);
  }
  const topicHues = normalizeTopicHues(options?.topicHues ?? options?.topicHueEntries);
  if (topicHues) seedOptions.topicHues = topicHues;
  if (Number.isFinite(options?.exclusionRadius)) seedOptions.exclusionRadius = options.exclusionRadius;
  if (Number.isFinite(options?.coronaInner)) seedOptions.coronaInner = options.coronaInner;
  if (Number.isFinite(options?.coronaOuter)) seedOptions.coronaOuter = options.coronaOuter;
  if (Number.isFinite(options?.baseAngle)) seedOptions.baseAngle = options.baseAngle;
  if (Number.isFinite(options?.omega)) seedOptions.omega = options.omega;

  const galaxyState = seedSemanticGalaxy(workNodes, workEdges, topicMap, prevMap, seedOptions);

  // Physics pre-warm mirroring ConstellationGraph._stepPhysics Galaxy branch
  if (workNodes.length > 0) {
    const isProgressiveMoons = Boolean(options?.isProgressiveMoons) && prevMap.size > 0;
    const preservePositions =
      options?.preservePositions !== undefined ? Boolean(options.preservePositions) : prevMap.size > 0;

    const visibleSet =
      options?.visibleNodeIds instanceof Set
        ? options.visibleNodeIds
        : Array.isArray(options?.visibleNodeIds)
          ? new Set(options.visibleNodeIds)
          : null;
    const activeNodes = visibleSet
      ? workNodes.filter((n) => visibleSet.has(n.id))
      : workNodes;

    const tempPinned = [];
    let existingUnpinnedCount = 0;
    let unpinnedMovedCount = 0;
    if (prevMap.size > 0) {
      for (const n of workNodes) {
        if (isKnowledgeNode(n) && !n.pinnedPos) continue;
        const old = prevMap.get(n.id);
        if (!old || !Number.isFinite(old.x) || !Number.isFinite(old.y)) continue;
        if (n.pinnedPos) {
          n.x = old.x;
          n.y = old.y;
          continue;
        }
        existingUnpinnedCount += 1;
        if (shouldPreserveUnpinnedGalaxyPos(n, old)) {
          if (isProgressiveMoons) {
            n.x = old.x;
            n.y = old.y;
            if (n.fx === null || n.fx === undefined) {
              n.fx = old.x;
              n.fy = old.y;
              tempPinned.push(n);
            }
          }
        } else {
          // Semantic home/nebula shifted across tiers or refresh: keep the fresh
          // `(n.homeX, n.homeY)` seed so the star settles cleanly to equilibrium
          // instead of freezing off-target once prewarm finishes (`alpha = 0`).
          unpinnedMovedCount += 1;
        }
      }
    }

    const movedRatio = existingUnpinnedCount > 0 ? unpinnedMovedCount / existingUnpinnedCount : 0;
    const baseDefaultAlpha = isProgressiveMoons ? 0.28 : preservePositions && prevMap.size > 0 ? 0.35 : 0.95;
    const boostedAlpha =
      unpinnedMovedCount > 0
        ? Math.max(baseDefaultAlpha, movedRatio > 0.12 ? 0.85 : 0.55)
        : baseDefaultAlpha;
    const requestedAlpha = Number.isFinite(options?.startAlpha) ? options.startAlpha : baseDefaultAlpha;
    const alpha =
      unpinnedMovedCount > 0 && !options?.strictPrewarmSteps
        ? Math.max(requestedAlpha, boostedAlpha)
        : requestedAlpha;

    const baseDefaultSteps = isProgressiveMoons ? 24 : preservePositions && prevMap.size > 0 ? 28 : 76;
    const boostedSteps =
      unpinnedMovedCount > 0
        ? Math.max(baseDefaultSteps, movedRatio > 0.12 ? 76 : 48)
        : baseDefaultSteps;
    const requestedSteps =
      Number.isFinite(options?.prewarmSteps) && options.prewarmSteps >= 0
        ? Math.floor(options.prewarmSteps)
        : baseDefaultSteps;
    const prewarmSteps =
      unpinnedMovedCount > 0 && !options?.strictPrewarmSteps
        ? Math.max(requestedSteps, boostedSteps)
        : requestedSteps;

    prewarmGalaxy(activeNodes, workEdges, galaxyState, alpha, prewarmSteps);

    for (const n of tempPinned) {
      n.fx = null;
      n.fy = null;
    }
  }

  // Pack coordinates into transferable Float32Array and compact role/knowledge tuples
  const coords = new Float32Array(workNodes.length * NODE_COORD_STRIDE);
  const roles = new Array(workNodes.length);
  const nodeIds = new Array(workNodes.length);
  const knowledgeNodeMeta = [];

  for (let i = 0; i < workNodes.length; i += 1) {
    const n = workNodes[i];
    const base = i * NODE_COORD_STRIDE;
    const homeX = Number.isFinite(n.homeX) ? n.homeX : 0;
    const homeY = Number.isFinite(n.homeY) ? n.homeY : 0;
    coords[base + IDX_X] = Number.isFinite(n.x) ? n.x : homeX;
    coords[base + IDX_Y] = Number.isFinite(n.y) ? n.y : homeY;
    coords[base + IDX_HOME_X] = homeX;
    coords[base + IDX_HOME_Y] = homeY;
    coords[base + IDX_VX] = Number.isFinite(n.vx) ? n.vx : 0;
    coords[base + IDX_VY] = Number.isFinite(n.vy) ? n.vy : 0;
    coords[base + IDX_ORBIT] = Number.isFinite(n.orbit) ? n.orbit : Math.hypot(homeX, homeY);
    coords[base + IDX_CHARGE_SCALE] = Number.isFinite(n.chargeScale) ? n.chargeScale : 1;
    coords[base + IDX_ANCHOR_STRENGTH] = Number.isFinite(n.anchorStrength) ? n.anchorStrength : 0;
    coords[base + IDX_RADIAL_STRENGTH] = Number.isFinite(n.radialStrength) ? n.radialStrength : 0;

    roles[i] = [
      n.galaxyRole ?? null,
      n.nebulaTopic ?? null,
      n.nebulaSubTopic ?? null,
      n.selfHomingMode ?? null,
    ];
    nodeIds[i] = n.id;

    if (n.galaxyRole === "knowledge_ring" || isKnowledgeNode(n)) {
      knowledgeNodeMeta.push([
        n.id,
        Number.isFinite(n.ringAngle) ? n.ringAngle : 0,
        typeof n.ringTrack === "string" ? n.ringTrack : "inner",
        typeof n.ringSectorLabel === "string" ? n.ringSectorLabel : "",
        Number.isFinite(n.ringAccentHue) ? n.ringAccentHue : 40,
      ]);
    }
  }

  const galaxyStateWire = serializeGalaxyState(galaxyState, workNodes);
  return {
    coords,
    roles,
    nodeIds,
    knowledgeNodeMeta,
    galaxyStateWire,
    chartRadius: galaxyState?.chartRadius || 900,
  };
}

/**
 * Hydrate a wire snapshot returned by `computeGalaxyLayoutSnapshot` (directly or
 * across a Web Worker boundary) onto live `ConstellationGraph` nodes and rebuild
 * the full live `galaxyState` object matching `seedSemanticGalaxy`'s exact shape.
 *
 * @param {Array<object>} liveNodes
 * @param {Map<string, object>|null} nodeById
 * @param {object} snapshot
 * @returns {object|null}
 */
export function hydrateGalaxyLayoutSnapshot(liveNodes, nodeById, snapshot) {
  if (!snapshot || typeof snapshot !== "object") return null;

  const nodesList = Array.isArray(liveNodes) ? liveNodes : [];
  let lookup = nodeById instanceof Map ? nodeById : null;
  if (!lookup) {
    lookup = new Map();
    for (const n of nodesList) {
      if (n && n.id != null) lookup.set(n.id, n);
    }
  }

  const coords = snapshot.coords;
  const roles = Array.isArray(snapshot.roles) ? snapshot.roles : [];
  const nodeIds = Array.isArray(snapshot.nodeIds) ? snapshot.nodeIds : [];
  const hasCoords = Boolean(coords && typeof coords.length === "number");

  for (let i = 0; i < nodeIds.length; i += 1) {
    const id = nodeIds[i];
    let target = nodesList[i];
    if (!target || target.id !== id) {
      target = lookup.get(id);
    }
    if (!target) continue;

    if (hasCoords) {
      const base = i * NODE_COORD_STRIDE;
      if (base + NODE_COORD_STRIDE <= coords.length) {
        target.x = coords[base + IDX_X];
        target.y = coords[base + IDX_Y];
        target.homeX = coords[base + IDX_HOME_X];
        target.homeY = coords[base + IDX_HOME_Y];
        target.vx = coords[base + IDX_VX];
        target.vy = coords[base + IDX_VY];
        target.orbit = coords[base + IDX_ORBIT];
        target.chargeScale = coords[base + IDX_CHARGE_SCALE];
        target.anchorStrength = coords[base + IDX_ANCHOR_STRENGTH];
        target.radialStrength = coords[base + IDX_RADIAL_STRENGTH];
      }
    }

    const role = roles[i];
    if (Array.isArray(role)) {
      target.galaxyRole = role[0] ?? null;
      target.nebulaTopic = role[1] ?? null;
      target.nebulaSubTopic = role[2] ?? null;
      if (role.length >= 4) {
        if (role[3] != null) target.selfHomingMode = role[3];
        else if ("selfHomingMode" in target) delete target.selfHomingMode;
      }
    }
  }

  if (Array.isArray(snapshot.knowledgeNodeMeta)) {
    for (const entry of snapshot.knowledgeNodeMeta) {
      if (!Array.isArray(entry) || entry.length < 5) continue;
      const target = lookup.get(entry[0]);
      if (!target) continue;
      target.ringAngle = entry[1];
      target.ringTrack = entry[2];
      target.ringSectorLabel = entry[3];
      target.ringAccentHue = entry[4];
    }
  }

  const wire = snapshot.galaxyStateWire;
  if (!wire || typeof wire !== "object") return null;

  const wireCore = wire.core || {};
  const boiserNode = wireCore.boiserId != null ? lookup.get(wireCore.boiserId) || null : null;
  const hakimiNode = wireCore.hakimiId != null ? lookup.get(wireCore.hakimiId) || null : null;
  const coreIds = new Set(Array.isArray(wireCore.coreIds) ? wireCore.coreIds : []);

  const nebulae = Array.isArray(wire.nebulae)
    ? wire.nebulae.map((nebWire) => {
        const memberIds = Array.isArray(nebWire.memberIds) ? nebWire.memberIds : [];
        const members = [];
        for (let i = 0; i < memberIds.length; i += 1) {
          const live = lookup.get(memberIds[i]);
          if (live) members.push(live);
        }

        const subClusters = Array.isArray(nebWire.subClusters)
          ? nebWire.subClusters.map((subWire) => {
              const subIds = Array.isArray(subWire.memberIds) ? subWire.memberIds : [];
              const subMembers = [];
              for (let i = 0; i < subIds.length; i += 1) {
                const live = lookup.get(subIds[i]);
                if (live) subMembers.push(live);
              }
              const hydratedSub = {
                key: subWire.key,
                parentKey: subWire.parentKey,
                parentName: subWire.parentName,
                slot: subWire.slot,
                name: subWire.name,
                terms: Array.isArray(subWire.terms) ? subWire.terms.slice() : [],
                hue: subWire.hue,
                x: subWire.x,
                y: subWire.y,
                rx: subWire.rx,
                ry: subWire.ry,
                count: subWire.count,
                memberIds: new Set(subIds),
                members: subMembers,
              };
              if (subWire.shownCount !== undefined) hydratedSub.shownCount = subWire.shownCount;
              if (subWire.historicalTitle !== undefined) {
                hydratedSub.historicalTitle = subWire.historicalTitle;
              }
              return hydratedSub;
            })
          : [];

        const hydratedNeb = {
          key: nebWire.key,
          index: nebWire.index,
          name: nebWire.name,
          terms: Array.isArray(nebWire.terms) ? nebWire.terms.slice() : [],
          hue: nebWire.hue,
          x: nebWire.x,
          y: nebWire.y,
          rx: nebWire.rx,
          ry: nebWire.ry,
          rot: nebWire.rot,
          count: nebWire.count,
          primaryEntities: Array.isArray(nebWire.primaryEntities)
            ? nebWire.primaryEntities.slice()
            : [],
          spine: cloneSpine(nebWire.spine),
          spur: cloneSpur(nebWire.spur),
          lobes: cloneLobes(nebWire.lobes),
          subClusters,
          members,
        };
        if (Number.isFinite(nebWire.spineLen)) hydratedNeb.spineLen = nebWire.spineLen;
        if (Number.isFinite(nebWire.crossWidth)) hydratedNeb.crossWidth = nebWire.crossWidth;
        if (Number.isFinite(nebWire.baseHue)) hydratedNeb.baseHue = nebWire.baseHue;
        if (Number.isFinite(nebWire.worldHue)) hydratedNeb.worldHue = nebWire.worldHue;
        if (Number.isFinite(nebWire.selfCount)) hydratedNeb.selfCount = nebWire.selfCount;
        if (Number.isInteger(nebWire.sourceTopic) || nebWire.sourceTopic === null) {
          hydratedNeb.sourceTopic = nebWire.sourceTopic;
        }
        if (Array.isArray(nebWire.sourceTopics)) {
          hydratedNeb.sourceTopics = nebWire.sourceTopics.filter(Number.isInteger);
        }
        if (Number.isInteger(nebWire.sourceIndex) || nebWire.sourceIndex === null) {
          hydratedNeb.sourceIndex = nebWire.sourceIndex;
        }
        if (nebWire.isSelfNebula !== undefined) {
          hydratedNeb.isSelfNebula = Boolean(nebWire.isSelfNebula);
        }
        if (nebWire.zone !== undefined) hydratedNeb.zone = nebWire.zone;
        if (nebWire.shownCount !== undefined) hydratedNeb.shownCount = nebWire.shownCount;
        if (nebWire.historicalTitle !== undefined) {
          hydratedNeb.historicalTitle = nebWire.historicalTitle;
        }
        return hydratedNeb;
      })
    : [];

  return {
    chartRadius: Number.isFinite(wire.chartRadius)
      ? wire.chartRadius
      : Number.isFinite(snapshot.chartRadius)
        ? snapshot.chartRadius
        : 900,
    core: {
      boiserNode,
      hakimiNode,
      binaryRadius: Number.isFinite(wireCore.binaryRadius) ? wireCore.binaryRadius : 0,
      coreScale: Number.isFinite(wireCore.coreScale) ? wireCore.coreScale : 1,
      exclusionRadius: Number.isFinite(wireCore.exclusionRadius) ? wireCore.exclusionRadius : 220,
      coronaInner: Number.isFinite(wireCore.coronaInner) ? wireCore.coronaInner : 240,
      coronaOuter: Number.isFinite(wireCore.coronaOuter) ? wireCore.coronaOuter : 355,
      baseAngle: Number.isFinite(wireCore.baseAngle) ? wireCore.baseAngle : -0.42,
      omega: Number.isFinite(wireCore.omega) ? wireCore.omega : 0.048,
      currentAngle: Number.isFinite(wireCore.currentAngle)
        ? wireCore.currentAngle
        : Number.isFinite(wireCore.baseAngle)
          ? wireCore.baseAngle
          : -0.42,
      coreIds,
    },
    nebulae,
    nodeNebula: new Map(Array.isArray(wire.nodeNebula) ? wire.nodeNebula : []),
    entityAnchor: new Map(Array.isArray(wire.entityAnchor) ? wire.entityAnchor : []),
    knowledgeRing: cloneKnowledgeRing(wire.knowledgeRing),
  };
}

function prepareWorkerParams(params = {}) {
  const cleanNodes = [];
  for (const n of Array.isArray(params.nodes) ? params.nodes : []) {
    const cloned = cloneLightNode(n, { stripHeavyPreview: true });
    if (cloned && cloned.id != null) cleanNodes.push(cloned);
  }

  const cleanEdges = [];
  for (const e of Array.isArray(params.edges) ? params.edges : []) {
    const cloned = cloneWireEdge(e);
    if (cloned) cleanEdges.push(cloned);
  }

  const prevMap = normalizePrevPosMap(params.prevPosEntries);
  const cleanPrevEntries = Array.from(prevMap.entries());

  const rawOpts = params.options || {};
  const cleanOpts = { ...rawOpts };
  if (rawOpts.topicHues instanceof Map) {
    cleanOpts.topicHueEntries = Array.from(rawOpts.topicHues.entries());
    delete cleanOpts.topicHues;
  }
  if (rawOpts.visibleNodeIds instanceof Set) {
    cleanOpts.visibleNodeIds = Array.from(rawOpts.visibleNodeIds);
  }

  return {
    nodes: cleanNodes,
    edges: cleanEdges,
    topicMap: params.topicMap ?? null,
    prevPosEntries: cleanPrevEntries,
    options: cleanOpts,
  };
}

/**
 * Lazy Web Worker client for off-main-thread Galaxy layout calculation.
 * Supersedes in-flight requests cleanly (resolving stale promises with `null`)
 * and falls back transparently to synchronous `computeGalaxyLayoutSnapshot`
 * whenever `Worker` is unavailable (e.g. Node.js) or fails to initialize/execute.
 */
export class GalaxyLayoutWorkerClient {
  /**
   * @param {{ workerFactory?: () => Worker }} [config]
   */
  constructor({ workerFactory = null } = {}) {
    this._workerFactory = typeof workerFactory === "function" ? workerFactory : null;
    this._worker = null;
    this._workerDisabled = false;
    this._destroyed = false;
    this._reqSeq = 0;
    this._pending = null;
  }

  _teardownWorker() {
    if (this._worker) {
      try {
        this._worker.onmessage = null;
        this._worker.onerror = null;
        this._worker.terminate?.();
      } catch {
        // Ignore teardown errors on already-terminated workers.
      }
      this._worker = null;
    }
  }

  _ensureWorker() {
    if (this._worker) return this._worker;
    if (this._workerDisabled || this._destroyed) return null;
    if (!this._workerFactory && typeof Worker !== "function") {
      this._workerDisabled = true;
      return null;
    }

    try {
      const worker = this._workerFactory
        ? this._workerFactory()
        : new Worker(new URL("./galaxy_worker.js", import.meta.url), { type: "module" });

      worker.onmessage = (ev) => {
        const msg = ev?.data;
        if (!msg || !this._pending || msg.reqId !== this._pending.reqId) return;
        const pending = this._pending;
        this._pending = null;
        if (msg.ok && msg.snapshot) {
          pending.resolve(msg.snapshot);
          return;
        }
        // Fallback transparently to synchronous compute on worker execution error.
        try {
          pending.resolve(computeGalaxyLayoutSnapshot(pending.params));
        } catch (err) {
          pending.reject(err);
        }
      };

      worker.onerror = () => {
        this._workerDisabled = true;
        this._teardownWorker();
        if (!this._pending) return;
        const pending = this._pending;
        this._pending = null;
        if (this._destroyed || pending.reqId !== this._reqSeq) {
          pending.resolve(null);
          return;
        }
        try {
          pending.resolve(computeGalaxyLayoutSnapshot(pending.params));
        } catch (err) {
          pending.reject(err);
        }
      };

      this._worker = worker;
      return worker;
    } catch {
      this._workerDisabled = true;
      this._teardownWorker();
      return null;
    }
  }

  /**
   * Dispatch a layout computation to the background Web Worker (or run synchronously
   * if Workers are unavailable). Any earlier in-flight request is superseded and
   * resolves cleanly with `null`.
   *
   * @param {object} params
   * @returns {Promise<object|null>}
   */
  async compute(params) {
    if (this._destroyed) return null;

    const reqId = (this._reqSeq += 1);
    if (this._pending) {
      const superseded = this._pending;
      this._pending = null;
      superseded.resolve(null);
    }

    const worker = this._ensureWorker();
    if (!worker) {
      if (this._destroyed || reqId !== this._reqSeq) return null;
      return computeGalaxyLayoutSnapshot(params);
    }

    let wireParams;
    try {
      wireParams = prepareWorkerParams(params);
    } catch {
      if (this._destroyed || reqId !== this._reqSeq) return null;
      return computeGalaxyLayoutSnapshot(params);
    }

    return new Promise((resolve, reject) => {
      this._pending = { reqId, resolve, reject, params };
      try {
        worker.postMessage({ reqId, params: wireParams });
      } catch {
        this._workerDisabled = true;
        this._teardownWorker();
        if (this._pending && this._pending.reqId === reqId) {
          this._pending = null;
        }
        if (this._destroyed || reqId !== this._reqSeq) {
          resolve(null);
          return;
        }
        try {
          resolve(computeGalaxyLayoutSnapshot(params));
        } catch (err) {
          reject(err);
        }
      }
    });
  }

  /**
   * Terminate the underlying Web Worker and settle any pending request with `null`.
   */
  destroy() {
    this._destroyed = true;
    this._teardownWorker();
    if (this._pending) {
      const pending = this._pending;
      this._pending = null;
      pending.resolve(null);
    }
  }
}
