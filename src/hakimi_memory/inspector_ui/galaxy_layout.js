/**
 * Hakimi Memory — Binary Supermassive Black Hole & Continuous Semantic Galaxy Layout Engine.
 *
 * Pure ES module with ZERO DOM/window/document dependencies so it runs identically
 * in browsers and Node.js (`node --test`). Never mutates `topicMap` or input arrays.
 */

import {
  isKnowledgeEdge,
  isKnowledgeNode,
  layoutKnowledgeRing,
  partitionKnowledgeGraph,
} from "./knowledge_ring.js";

const TAU = Math.PI * 2;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));

const NEBULA_HUES = [196, 268, 33, 158, 338, 218, 48, 294, 178, 12, 86, 312, 140, 244];

const CORE_BOISER_PRIMARY = "boiser";
const CORE_BOISER_ALIASES = new Set(["主人"]);
const CORE_HAKIMI_PRIMARY = "哈基米";
const CORE_HAKIMI_ALIASES = new Set(["hakimi", "geminy", "咕咕噜·吉米尼·吉米奈", "吉米奈"]);

const TOPIC_STOPWORDS = new Set([
  "boiser",
  "哈基米",
  "hakimi",
  "主人",
  "咕咕噜·吉米尼·吉米奈",
  "吉米奈",
  "owner",
  "用户",
  "项目",
  "配置",
  "偏好",
  "决策",
  "开发",
  "系统",
  "me",
  "event",
]);

/* ---------- Deterministic Pure Helpers ---------- */

function hashString(str) {
  let h = 2166136261;
  const s = String(str ?? "");
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function nodeSeed(node) {
  if (node && Number.isFinite(node.idSeed)) return node.idSeed;
  return hashString(node?.id ?? "");
}

function compareId(a, b) {
  const sa = String(a ?? "");
  const sb = String(b ?? "");
  return sa < sb ? -1 : sa > sb ? 1 : 0;
}

function normalizeEntityToken(raw) {
  if (raw === null || raw === undefined) return "";
  return String(raw)
    .normalize("NFKC")
    .trim()
    .replace(/^[@#]+/, "")
    .trim()
    .toLowerCase();
}

function cleanDisplayName(raw) {
  if (raw === null || raw === undefined) return "";
  return String(raw)
    .normalize("NFKC")
    .trim()
    .replace(/^[@#]+/, "")
    .trim();
}

function isSelfNode(node) {
  return Boolean(node) && (node.kind === "self_fact" || node.zone === "self");
}

function isPublicExperienceNode(node) {
  return Boolean(node) && (node.kind === "public_experience" || node.zone === 0);
}

function hasPublicLensFlag(node) {
  return Boolean(node && (node.has_public_lens || node.meta?.has_public_lens));
}

function selfNodeBrightness(node) {
  const heat = Number(node?.heat) || 1;
  const deg = Number(node?.degree) || 0;
  const pubBonus = hasPublicLensFlag(node) ? 2.5 : 0;
  const tierBonus =
    (node?.visibility_tier || node?.meta?.visibility_tier) === "self_personal" ? 0.35 : 0;
  return heat * 1.6 + deg * 1.1 + pubBonus + tierBonus;
}

const SELF_FALLBACK_NAME = "哈基米自身记忆";
const SELF_FALLBACK_TERMS = ["个人阅历", "独立记忆"];
const MAX_SELF_CLUSTERS = 12;

function normalizeSelfClusterId(raw) {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("self:") && trimmed.length > 5) return trimmed.slice(5);
  if (trimmed.startsWith("self_") && trimmed.length > 5) return trimmed.slice(5);
  return trimmed;
}

function groupSelfNodesIntoClusters(selfNodes) {
  if (!Array.isArray(selfNodes) || selfNodes.length === 0) return [];
  const orderedNodes = selfNodes.filter(Boolean).sort((a, b) => compareId(a.id, b.id));
  if (orderedNodes.length === 0) return [];

  const buckets = new Map();
  const ensureBucket = (id) => {
    let b = buckets.get(id);
    if (!b) {
      b = {
        id,
        name: SELF_FALLBACK_NAME,
        terms: [],
        _termSet: new Set(),
        _angleCos: 0,
        _angleSin: 0,
        _angleCount: 0,
        _firstAngle: null,
        members: [],
      };
      buckets.set(id, b);
    }
    return b;
  };

  for (const sf of orderedNodes) {
    const m = sf.meta || {};
    const rawCid = typeof m.self_cluster_id === "string" ? m.self_cluster_id.trim() : "";
    const normCid = normalizeSelfClusterId(rawCid);
    const bucketId = !normCid || normCid === "general" ? "general" : normCid;
    const b = ensureBucket(bucketId);
    b.members.push(sf);

    const rawLabel = typeof m.self_cluster_label === "string" ? m.self_cluster_label.trim() : "";
    if (rawLabel && b.name === SELF_FALLBACK_NAME) {
      b.name = rawLabel;
    }

    if (Array.isArray(m.self_cluster_terms)) {
      for (const rawTerm of m.self_cluster_terms) {
        if (typeof rawTerm !== "string") continue;
        const t = rawTerm.trim();
        if (!t) continue;
        const tk = t.toLowerCase();
        if (!b._termSet.has(tk)) {
          b._termSet.add(tk);
          b.terms.push(t);
        }
      }
    }

    const rawAng = m.self_cluster_angle;
    if (typeof rawAng === "number" && Number.isFinite(rawAng)) {
      if (b._firstAngle === null) b._firstAngle = rawAng;
      b._angleCos += Math.cos(rawAng);
      b._angleSin += Math.sin(rawAng);
      b._angleCount += 1;
    }
  }

  let list = [...buckets.values()].map((b) => {
    let preferredAngle = null;
    if (b._angleCount === 1) {
      preferredAngle = wrapAngleDiff(b._firstAngle, 0);
    } else if (b._angleCount > 1) {
      const mag = Math.hypot(b._angleCos, b._angleSin);
      preferredAngle =
        mag > 1e-4 ? Math.atan2(b._angleSin, b._angleCos) : wrapAngleDiff(b._firstAngle, 0);
    }
    const terms =
      b.terms.length > 0 ? b.terms : b.id === "general" ? SELF_FALLBACK_TERMS.slice() : [];
    return {
      id: b.id,
      name: b.name || SELF_FALLBACK_NAME,
      terms,
      preferredAngle,
      members: b.members,
    };
  });

  const sortBucketList = (arr) =>
    arr.sort((a, b) => b.members.length - a.members.length || compareId(a.id, b.id));

  list = sortBucketList(list);

  // Support up to 12 independent semantic Self thematic clusters; only fold overflow (> 12) into "general"
  if (list.length > MAX_SELF_CLUSTERS) {
    const nonGeneral = list.filter((b) => b.id !== "general");
    const existingGeneral = list.find((b) => b.id === "general");
    const kept = nonGeneral.slice(0, MAX_SELF_CLUSTERS - 1);
    const overflow = nonGeneral.slice(MAX_SELF_CLUSTERS - 1);
    const gen = existingGeneral || {
      id: "general",
      name: SELF_FALLBACK_NAME,
      terms: SELF_FALLBACK_TERMS.slice(),
      preferredAngle: null,
      members: [],
    };
    for (const b of overflow) {
      for (const m of b.members) gen.members.push(m);
    }
    if (gen.members.length > 0) kept.push(gen);
    list = sortBucketList(kept);
  }

  for (const c of list) {
    c.members.sort((a, b) => selfNodeBrightness(b) - selfNodeBrightness(a) || compareId(a.id, b.id));
  }
  return list;
}

function wrapAngleDiff(a, b) {
  let d = a - b;
  while (d > Math.PI) d -= TAU;
  while (d < -Math.PI) d += TAU;
  return d;
}

function collectNonCoreNodeTokens(node) {
  const out = new Set();
  if (!node) return out;
  const push = (raw) => {
    const tok = normalizeEntityToken(raw);
    if (
      !tok ||
      tok.length > 32 ||
      TOPIC_STOPWORDS.has(tok) ||
      CORE_BOISER_ALIASES.has(tok) ||
      CORE_HAKIMI_ALIASES.has(tok) ||
      tok === CORE_BOISER_PRIMARY ||
      tok === CORE_HAKIMI_PRIMARY
    ) {
      return;
    }
    out.add(tok);
  };
  if (node.kind === "entity") {
    push(node.meta?.entity_name);
    push(node.label);
    push(node.raw_id);
  }
  for (const ent of Array.isArray(node.entities) ? node.entities : []) push(ent);
  for (const tag of Array.isArray(node.tags) ? node.tags : []) push(tag);
  return out;
}

function nebulaMatchesSourceTopic(neb, topicId) {
  if (!neb || !Number.isInteger(topicId)) return false;
  if (Array.isArray(neb.sourceTopics) && neb.sourceTopics.includes(topicId)) return true;
  if (Number.isInteger(neb.sourceTopic) && neb.sourceTopic === topicId) return true;
  if (Number.isInteger(neb.sourceIndex) && neb.sourceIndex === topicId) return true;
  if (Number.isInteger(neb._sourceIndex) && neb._sourceIndex === topicId) return true;
  return false;
}

/**
 * Plan A Hybrid Topic Homing resolver: decides whether a `self_fact` star should
 * home into a placed Zone-2 nebula or stay in an independent Self companion cloud.
 *
 * Returns `{ targetNeb, anchorFact, homingSource }` when homed, or `null` when
 * the star should fall back to an independent Self companion cloud.
 */
export function resolveTargetNebulaForSelf(sf, z2Nebulae, ctx = {}) {
  if (!sf || !Array.isArray(z2Nebulae) || z2Nebulae.length === 0) return null;

  const meta = sf.meta || {};
  const rawMode = meta.homing_mode;
  if (rawMode === "independent") return null;

  const z2NebulaByKey =
    ctx.z2NebulaByKey instanceof Map
      ? ctx.z2NebulaByKey
      : new Map(z2Nebulae.map((neb) => [neb.key, neb]));
  const nodeNebula = ctx.nodeNebula instanceof Map ? ctx.nodeNebula : null;
  const nodeById = ctx.nodeById instanceof Map ? ctx.nodeById : null;
  const effDegreeFn = typeof ctx.effDegree === "function" ? ctx.effDegree : (n) => Number(n?.degree) || 0;

  const pickBestFactInZ2Nebula = (factIds) => {
    if (!factIds || !nodeById) return null;
    const candidates = [];
    for (const fid of factIds) {
      const fNode = nodeById.get(fid);
      if (!fNode || !Number.isFinite(fNode.homeX) || !Number.isFinite(fNode.homeY)) continue;
      const nebKey = nodeNebula?.get(fid) || fNode.nebulaTopic;
      const neb = nebKey ? z2NebulaByKey.get(nebKey) : null;
      if (!neb) continue;
      candidates.push({ fact: fNode, neb });
    }
    if (candidates.length === 0) return null;
    candidates.sort((a, b) => {
      const actA = a.fact.is_active === false || a.fact.superseded_by ? 1 : 0;
      const actB = b.fact.is_active === false || b.fact.superseded_by ? 1 : 0;
      return actA - actB || effDegreeFn(b.fact) - effDegreeFn(a.fact) || compareId(a.fact.id, b.fact.id);
    });
    return candidates[0];
  };

  // 1) Check direct `projection` edge to a Zone-2 fact inside a placed Zone-2 nebula
  const projMatch = pickBestFactInZ2Nebula(ctx.selfToProjectionFacts?.get(sf.id));

  const explicitHomed = rawMode === "homed";
  if (!explicitHomed) {
    // Graceful fallback when `homing_mode` is absent: home ONLY when projection-linked to a placed Z2 nebula fact
    if ((rawMode === undefined || rawMode === null || rawMode === "") && projMatch) {
      return { targetNeb: projMatch.neb, anchorFact: projMatch.fact, homingSource: "lineage" };
    }
    return null;
  }

  // 2) Explicit `homing_mode === "homed"`: prefer projection / lineage-linked Zone-2 fact nebula first
  if (projMatch) {
    return { targetNeb: projMatch.neb, anchorFact: projMatch.fact, homingSource: "lineage" };
  }
  const lid = sf.lineage_id || meta.lineage_id;
  if (lid && ctx.lineageToZ2Facts instanceof Map) {
    const lineageMatch = pickBestFactInZ2Nebula(ctx.lineageToZ2Facts.get(String(lid)));
    if (lineageMatch) {
      return { targetNeb: lineageMatch.neb, anchorFact: lineageMatch.fact, homingSource: "lineage" };
    }
  }

  // 3) Match `meta.primary_topic_id` against Zone-2 nebulae (`sourceTopics` / `sourceTopic` / `sourceIndex`)
  const primaryTopicId = meta.primary_topic_id;
  if (!Number.isInteger(primaryTopicId)) return null;

  const matchingNebulae = z2Nebulae.filter((neb) => nebulaMatchesSourceTopic(neb, primaryTopicId));
  if (matchingNebulae.length === 0) return null;
  const homingSource = typeof meta.homing_source === "string" && meta.homing_source ? meta.homing_source : "semantic";
  if (matchingNebulae.length === 1) {
    return { targetNeb: matchingNebulae[0], anchorFact: null, homingSource };
  }

  // Disambiguate purity-split sibling nebulae: shared non-core entities -> closest semantic_coord -> largest nebula
  const sfEntIds = ctx.nodeToDomainEntities?.get(sf.id) || null;
  const sfTokens = collectNonCoreNodeTokens(sf);
  const sfCoord =
    Array.isArray(meta.semantic_coord) &&
    meta.semantic_coord.length >= 2 &&
    Number.isFinite(meta.semantic_coord[0]) &&
    Number.isFinite(meta.semantic_coord[1])
      ? meta.semantic_coord
      : null;

  const scored = matchingNebulae.map((neb) => {
    let sharedEntityScore = 0;
    const nebEntIds = ctx.z2EntityIdsByKey?.get(neb.key);
    if (sfEntIds && nebEntIds) {
      for (const eid of sfEntIds) {
        if (nebEntIds.has(eid)) sharedEntityScore += 2;
      }
    }
    let nebTokens = ctx.z2EntityTokensByKey?.get(neb.key);
    if (!nebTokens) {
      nebTokens = new Set();
      for (const raw of [...(neb.primaryEntities || []), ...(neb.terms || [])]) {
        const tok = normalizeEntityToken(raw);
        if (tok && !TOPIC_STOPWORDS.has(tok)) nebTokens.add(tok);
      }
      if (Array.isArray(neb.members)) {
        for (const m of neb.members) {
          for (const tok of collectNonCoreNodeTokens(m)) nebTokens.add(tok);
        }
      }
    }
    if (sfTokens.size > 0 && nebTokens.size > 0) {
      for (const tok of sfTokens) {
        if (nebTokens.has(tok)) sharedEntityScore += 1;
      }
    }

    const tc = ctx.z2TopicCoordByKey?.get(neb.key) ?? neb._topicCoord ?? neb.topicCoord ?? null;
    const coordDist =
      sfCoord &&
      Array.isArray(tc) &&
      tc.length >= 2 &&
      Number.isFinite(tc[0]) &&
      Number.isFinite(tc[1])
        ? Math.hypot(sfCoord[0] - tc[0], sfCoord[1] - tc[1])
        : Infinity;

    return { neb, sharedEntityScore, coordDist, count: Number(neb.count) || 0 };
  });

  scored.sort((a, b) => {
    if (b.sharedEntityScore !== a.sharedEntityScore) return b.sharedEntityScore - a.sharedEntityScore;
    const aFin = Number.isFinite(a.coordDist);
    const bFin = Number.isFinite(b.coordDist);
    if (aFin !== bFin) return aFin ? -1 : 1;
    if (aFin && bFin && Math.abs(a.coordDist - b.coordDist) > 1e-9) return a.coordDist - b.coordDist;
    if (b.count !== a.count) return b.count - a.count;
    return compareId(a.neb.key, b.neb.key);
  });

  return { targetNeb: scored[0].neb, anchorFact: null, homingSource };
}

function computePreferredIndependentSelfAngle(cluster, placedSelfSpecs, fallbackBaseAngle, nebKey) {
  if (typeof cluster?.preferredAngle === "number" && Number.isFinite(cluster.preferredAngle)) {
    return {
      angle: wrapAngleDiff(cluster.preferredAngle, 0),
      explicit: true,
    };
  }

  let sumCos = 0;
  let sumSin = 0;
  let count = 0;
  let firstFiniteAngle = null;
  for (const m of cluster.members || []) {
    const a = m?.meta?.topic_affinity_angle;
    if (typeof a === "number" && Number.isFinite(a)) {
      if (firstFiniteAngle === null) firstFiniteAngle = a;
      const w = clamp(Number(m?.meta?.topic_affinity_score) || 0.5, 0.2, 1.5);
      sumCos += Math.cos(a) * w;
      sumSin += Math.sin(a) * w;
      count += 1;
    }
  }
  if (count > 0) {
    const mag = Math.hypot(sumCos, sumSin);
    return {
      angle: mag > 1e-4 ? Math.atan2(sumSin, sumCos) : firstFiniteAngle,
      explicit: true,
    };
  }

  // No explicit affinity angle: distribute deterministically into the widest open angular gap across full 360°
  if (placedSelfSpecs.length === 0) {
    const offset = (hashString(`${nebKey}:a0`) - 0.5) * 0.45;
    return { angle: wrapAngleDiff(fallbackBaseAngle + offset, 0), explicit: false };
  }
  if (placedSelfSpecs.length === 1) {
    return { angle: wrapAngleDiff(placedSelfSpecs[0].ang + Math.PI, 0), explicit: false };
  }
  const sorted = placedSelfSpecs
    .map((s) => wrapAngleDiff(s.ang, 0))
    .sort((a, b) => a - b);
  let bestGap = -1;
  let bestMid = fallbackBaseAngle;
  for (let i = 0; i < sorted.length; i += 1) {
    const a = sorted[i];
    const b = i + 1 < sorted.length ? sorted[i + 1] : sorted[0] + TAU;
    const gap = b - a;
    if (gap > bestGap + 1e-9) {
      bestGap = gap;
      bestMid = wrapAngleDiff(a + gap * 0.5, 0);
    }
  }
  return { angle: bestMid, explicit: false };
}

function buildSelfNebulaSpineGeom(cx, cy, estRadius, key) {
  const seedKey = String(key ?? "self:general");
  const seedA = hashString(`${seedKey}:slen`);
  const seedB = hashString(`${seedKey}:swid`);
  const seedC = hashString(`${seedKey}:sbend`);
  const seedP = hashString(`${seedKey}:spitch`);
  const seedJ = hashString(`${seedKey}:sjit`);

  const spineHalfLen = clamp(estRadius * (1.06 + 0.22 * seedA), 92, 245);
  const aspectTarget = 1.85 + 0.55 * seedB;
  const crossWidth = clamp(spineHalfLen / aspectTarget, 48, 122);
  const bend = (0.15 + 0.15 * seedC) * spineHalfLen;

  const radialAng = Math.atan2(cy || 0, cx || 1);
  const pitch = 0.18 + 0.22 * seedP;
  const inclJitter = (seedJ - 0.5) * 0.44;
  const rot = radialAng + Math.PI * 0.5 - pitch + inclJitter;

  const tx = Math.cos(rot);
  const ty = Math.sin(rot);
  let nx = -ty;
  let ny = tx;
  if (nx * -cx + ny * -cy < 0) {
    nx = -nx;
    ny = -ny;
  }

  const twoThirdsBend = (2 / 3) * bend;
  const fourThirdsBend = (4 / 3) * bend;
  const p0 = [cx - spineHalfLen * tx + twoThirdsBend * nx, cy - spineHalfLen * ty + twoThirdsBend * ny];
  const p1 = [cx - fourThirdsBend * nx, cy - fourThirdsBend * ny];
  const p2 = [cx + spineHalfLen * tx + twoThirdsBend * nx, cy + spineHalfLen * ty + twoThirdsBend * ny];

  return {
    cx,
    cy,
    rot,
    spineHalfLen,
    crossWidth,
    bend,
    tx,
    ty,
    nx,
    ny,
    p0,
    p1,
    p2,
    spur: null,
  };
}

function isZone2(node) {
  return (
    Boolean(node) &&
    node.kind !== "session" &&
    !isSelfNode(node) &&
    !isPublicExperienceNode(node) &&
    (node.zone === undefined || node.zone === 2)
  );
}

function resolveEdgeEndpointIds(edge) {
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

function addMapSet(map, key, value) {
  let set = map.get(key);
  if (!set) {
    set = new Set();
    map.set(key, set);
  }
  set.add(value);
}

function pushOutsideRadius(x, y, minR, fallbackAngle) {
  const r = Math.hypot(x, y);
  if (r >= minR) return [x, y];
  if (r > 1e-4) {
    const scale = minR / r;
    return [x * scale, y * scale];
  }
  return [Math.cos(fallbackAngle) * minR, Math.sin(fallbackAngle) * minR];
}

/* ---------- 1. Binary Core Protagonist Resolution ---------- */

/**
 * Identify up to 2 canonical Zone 2 entity protagonists (`BOISER` and `哈基米`)
 * by normalized `label` or `raw_id`.
 *
 * @param {Array<object>} nodes
 * @returns {{ boiserNode: object|null, hakimiNode: object|null, coreIds: Set<string> }}
 */
export function resolveBinaryCore(nodes) {
  if (!Array.isArray(nodes) || nodes.length === 0) {
    return { boiserNode: null, hakimiNode: null, coreIds: new Set() };
  }

  const boiserCandidates = [];
  const hakimiCandidates = [];

  for (const n of nodes) {
    if (!n || n.kind !== "entity") continue;
    if (n.zone !== undefined && n.zone !== 2) continue;

    const tokens = [
      normalizeEntityToken(n.label),
      normalizeEntityToken(n.raw_id),
      normalizeEntityToken(n.meta?.entity_name),
    ].filter(Boolean);

    if (tokens.length === 0) continue;

    let boiserRank = 0;
    if (tokens.includes(CORE_BOISER_PRIMARY)) {
      boiserRank = 2;
    } else if (tokens.some((t) => CORE_BOISER_ALIASES.has(t))) {
      boiserRank = 1;
    }
    if (boiserRank > 0) {
      boiserCandidates.push({ node: n, rank: boiserRank, degree: Number(n.degree) || 0 });
    }

    let hakimiRank = 0;
    if (tokens.includes(CORE_HAKIMI_PRIMARY)) {
      hakimiRank = 2;
    } else if (tokens.some((t) => CORE_HAKIMI_ALIASES.has(t))) {
      hakimiRank = 1;
    }
    if (hakimiRank > 0) {
      hakimiCandidates.push({ node: n, rank: hakimiRank, degree: Number(n.degree) || 0 });
    }
  }

  const sortCand = (a, b) =>
    b.rank - a.rank || b.degree - a.degree || compareId(a.node.id, b.node.id);
  boiserCandidates.sort(sortCand);
  hakimiCandidates.sort(sortCand);

  const boiserNode = boiserCandidates[0]?.node || null;
  let hakimiNode = null;
  for (const cand of hakimiCandidates) {
    if (!boiserNode || cand.node.id !== boiserNode.id) {
      hakimiNode = cand.node;
      break;
    }
  }

  const coreIds = new Set();
  if (boiserNode) coreIds.add(boiserNode.id);
  if (hakimiNode) coreIds.add(hakimiNode.id);

  return { boiserNode, hakimiNode, coreIds };
}

/* ---------- 1b. Pure Display-Layer Binary Core Tidal Affinity Bridge ---------- */

const BOISER_MENTION_RE = /(?:^|[^A-Za-z0-9_./\\@-])boiser(?![A-Za-z0-9_./\\-])/i;
const USER_SUBJECT_RE =
  /(?:^|[，,。；;：:\s（(])(?:应|经|针对)?用户(?:明确|主动|偏好|喜欢|不喜欢|习惯|希望|决定|认为|要求|选择|倾向|担心|提出|确认|同意|表示|坦言|自述|本机|想|不想|打算|计划|约定|反映|发现|询问|发送|看过|以[“"])/;
const HAKIMI_AVATAR_ALIASES = new Set(["吉米奈", "咕咕噜·吉米尼·吉米奈"]);
const HAKIMI_PERSONA_RE =
  /吉米奈|咕咕噜|本喵|猫耳|小小姐|暖光猫|安全岛|灵魂契约|永恒契约|双形态|重力展开|人设规范|人设与平台/;
const HAKIMI_NAME_RE = /(?:^|[^/\\])哈基米(?!记忆中枢)/;
const ASST_COLLAB_RE =
  /(?:^|[，,。；;：:\s（(])(?:经|由|让)?助手(?:提议|建议|核查|排查|分析|指出|提醒|回应|陪伴|约定|承诺|守护|说明|告知|协助|据此|随后|已将|已完成|完成|在|按|为|拉起|观看)|(?:与|和|及|跟|让)(?:当前)?助手/;

function isLogOrRecapFact(node) {
  const cat = String(node?.category || "").trim().toLowerCase();
  const src = String(node?.source || "").trim().toLowerCase();
  return cat === "turn_recap" || src === "minecraft" || src.startsWith("chat:");
}

/**
 * Synthesize pure display-layer `core_affinity` tidal edges linking distilled
 * personal preference/decision/persona/collaboration facts and Layer 1 notebooks
 * to the binary black hole protagonists (`@BOISER` and `@哈基米`), without
 * mutating `rawEdges` or touching backend storage / 1-Hop retrieval indices.
 *
 * Updates summary metadata (`meta`, `degree`, `subtitle`, `preview`) only on
 * the cloned protagonist node objects passed in `nodes` when synthetic edges
 * are added.
 *
 * @param {Array<object>} nodes
 * @param {Array<object>} rawEdges
 * @returns {Array<object>}
 */
export function synthesizeBinaryCoreTidalEdges(nodes, rawEdges) {
  if (!Array.isArray(nodes) || nodes.length === 0) return [];
  const { boiserNode, hakimiNode } = resolveBinaryCore(nodes);
  if (!boiserNode && !hakimiNode) return [];

  if (hakimiNode) {
    const rawEntName =
      hakimiNode.meta?.entity_name || cleanDisplayName(hakimiNode.label) || "哈基米";
    hakimiNode.meta = {
      ...(hakimiNode.meta || {}),
      entity_name: rawEntName,
      display_name: "Hakimi",
    };
    hakimiNode.label = "@Hakimi";
  }

  const nodeById = new Map();
  const eventById = new Map();
  for (const n of nodes) {
    if (!n || !n.id) continue;
    nodeById.set(n.id, n);
    if (n.kind === "event") {
      eventById.set(n.id, n);
      if (n.raw_id) eventById.set(String(n.raw_id), n);
    }
  }

  const boiserConnected = new Set();
  const hakimiConnected = new Set();
  const isSupersededFactId = (fid) => {
    const fNode = nodeById.get(`fact:${fid}`) || nodeById.get(String(fid));
    return Boolean(fNode && fNode.kind === "fact" && fNode.superseded_by);
  };
  const boiserRawExplicit = Array.isArray(boiserNode?.meta?.explicit_fact_ids)
    ? boiserNode.meta.explicit_fact_ids
    : Array.isArray(boiserNode?.meta?.fact_ids)
      ? boiserNode.meta.fact_ids
      : [];
  const hakimiRawExplicit = Array.isArray(hakimiNode?.meta?.explicit_fact_ids)
    ? hakimiNode.meta.explicit_fact_ids
    : Array.isArray(hakimiNode?.meta?.fact_ids)
      ? hakimiNode.meta.fact_ids
      : [];
  const boiserExplicitFactIds = new Set(boiserRawExplicit.filter((fid) => !isSupersededFactId(fid)));
  const hakimiExplicitFactIds = new Set(hakimiRawExplicit.filter((fid) => !isSupersededFactId(fid)));
  const boiserDroppedSuperseded = boiserExplicitFactIds.size !== boiserRawExplicit.length;
  const hakimiDroppedSuperseded = hakimiExplicitFactIds.size !== hakimiRawExplicit.length;

  for (const e of Array.isArray(rawEdges) ? rawEdges : []) {
    if (!e || e.xray_only || e.kind === "episode_thread") continue;
    const [srcId, dstId] = resolveEdgeEndpointIds(e);
    if (!srcId || !dstId || srcId === dstId) continue;

    if (boiserNode && (srcId === boiserNode.id || dstId === boiserNode.id)) {
      const peerId = srcId === boiserNode.id ? dstId : srcId;
      boiserConnected.add(peerId);
      if (e.kind === "has_entity") {
        const peer = nodeById.get(peerId);
        if (peer?.kind === "fact" && !peer.superseded_by) {
          boiserExplicitFactIds.add(String(peer.raw_id || peer.id.replace(/^fact:/, "")));
        }
      }
    }
    if (hakimiNode && (srcId === hakimiNode.id || dstId === hakimiNode.id)) {
      const peerId = srcId === hakimiNode.id ? dstId : srcId;
      hakimiConnected.add(peerId);
      if (e.kind === "has_entity") {
        const peer = nodeById.get(peerId);
        if (peer?.kind === "fact" && !peer.superseded_by) {
          hakimiExplicitFactIds.add(String(peer.raw_id || peer.id.replace(/^fact:/, "")));
        }
      }
    }
  }

  const isAllQqGroupEvidence = (fact) => {
    if (fact?.meta?.all_qq_group_evidence === true) return true;
    if (String(fact?.source || "").trim().toLowerCase() === "qq_group") return true;
    const evIds = Array.isArray(fact?.evidence_event_ids) ? fact.evidence_event_ids : [];
    if (evIds.length === 0) return false;
    let found = 0;
    for (const eid of evIds) {
      const ev = eventById.get(String(eid)) || eventById.get(`event:${eid}`);
      if (!ev) continue;
      found += 1;
      if (String(ev.source || "").trim().toLowerCase() !== "qq_group") return false;
    }
    return found > 0;
  };

  const synthEdges = [];
  const boiserAddedFacts = [];
  const hakimiAddedFacts = [];
  let boiserSynthFactEdges = 0;
  let hakimiSynthFactEdges = 0;
  let boiserAddedNotebooks = 0;
  let hakimiAddedNotebooks = 0;

  const pushCoreEdge = (sourceId, targetNode, relation, salience, weight) => {
    const idx = synthEdges.length;
    synthEdges.push({
      id: `e:core:${idx}`,
      source: sourceId,
      target: targetNode.id,
      kind: "core_affinity",
      relation,
      weight,
      directed: false,
      xray_only: false,
      meta: { salience, origin: "tidal_bridge" },
    });
  };

  for (const n of nodes) {
    if (!n || !n.id || !isZone2(n)) continue;

    if (n.kind === "fact") {
      if (isLogOrRecapFact(n)) continue;
      const lbl = String(n.label || "");
      const txt = String(n.text || n.preview || "");
      const doc = `${lbl}\n${txt}`;
      const cat = String(n.category || "").trim().toLowerCase();
      const entsNorm = Array.isArray(n.entities)
        ? n.entities.map((x) => normalizeEntityToken(x)).filter(Boolean)
        : [];
      const factRawId = String(n.raw_id || n.id.replace(/^fact:/, ""));
      const allQqGroup = isAllQqGroupEvidence(n);

      if (boiserNode && !boiserConnected.has(n.id)) {
        let match = null;
        if (!allQqGroup && cat === "preference") {
          match = { relation: "偏好归属", salience: "primary", weight: 0.72 };
        } else if (BOISER_MENTION_RE.test(doc)) {
          match = { relation: "核心主语", salience: "primary", weight: 0.76 };
        } else if (!allQqGroup && cat === "decision") {
          match = { relation: "决策归属", salience: "secondary", weight: 0.54 };
        } else if (!allQqGroup && (lbl.startsWith("用户") || USER_SUBJECT_RE.test(doc))) {
          match = { relation: "用户主体", salience: "secondary", weight: 0.48 };
        }
        if (match) {
          boiserConnected.add(n.id);
          boiserSynthFactEdges += 1;
          if (!n.superseded_by) boiserAddedFacts.push(factRawId);
          pushCoreEdge(n.id, boiserNode, match.relation, match.salience, match.weight);
        }
      }

      if (hakimiNode && !hakimiConnected.has(n.id)) {
        let match = null;
        if (entsNorm.some((ent) => HAKIMI_AVATAR_ALIASES.has(ent))) {
          match = { relation: "化身归属", salience: "primary", weight: 0.78 };
        } else if (HAKIMI_PERSONA_RE.test(doc) || HAKIMI_NAME_RE.test(doc)) {
          match = { relation: "人设与羁绊", salience: "primary", weight: 0.74 };
        } else if (!allQqGroup && (lbl.startsWith("助手") || ASST_COLLAB_RE.test(doc))) {
          match = { relation: "助手协同", salience: "secondary", weight: 0.48 };
        }
        if (match) {
          hakimiConnected.add(n.id);
          hakimiSynthFactEdges += 1;
          if (!n.superseded_by) hakimiAddedFacts.push(factRawId);
          pushCoreEdge(n.id, hakimiNode, match.relation, match.salience, match.weight);
        }
      }
    } else if (n.kind === "notebook") {
      if (String(n.label || "").trim() === "legacy_index_row") continue;
      if (hakimiNode && !hakimiConnected.has(n.id)) {
        hakimiConnected.add(n.id);
        hakimiAddedNotebooks += 1;
        pushCoreEdge(n.id, hakimiNode, "随身小本本", "primary", 0.8);
      }
      if (boiserNode && !boiserConnected.has(n.id)) {
        boiserConnected.add(n.id);
        boiserAddedNotebooks += 1;
        pushCoreEdge(n.id, boiserNode, n.pinned ? "常青契约" : "手工备忘", "primary", 0.8);
      }
    }
  }

  // Synthesize gentle core_affinity tidal edges from top 1-2 brightest stars of each independent Self cluster to @Hakimi
  if (hakimiNode) {
    const selfNodes = nodes.filter(
      (n) => n && n.id && isSelfNode(n) && n.meta?.homing_mode !== "homed"
    );
    if (selfNodes.length > 0) {
      const selfClusters = groupSelfNodesIntoClusters(selfNodes);
      for (const cluster of selfClusters) {
        const topStars = cluster.members.slice(0, 2);
        for (const sf of topStars) {
          if (!hakimiConnected.has(sf.id)) {
            hakimiConnected.add(sf.id);
            pushCoreEdge(sf.id, hakimiNode, "自身经历", "secondary", 0.55);
          }
        }
      }
    }
  }

  const updateCoreSummary = (
    coreNode,
    explicitFactSet,
    addedFactIds,
    synthFactEdgeCount,
    addedNbCount,
    connectedSet,
    droppedSuperseded
  ) => {
    if (
      !coreNode ||
      (addedFactIds.length === 0 &&
        synthFactEdgeCount === 0 &&
        addedNbCount === 0 &&
        !droppedSuperseded)
    ) {
      return;
    }
    const explicitIds = [...explicitFactSet];
    const mergedSet = new Set(explicitIds);
    for (const fid of addedFactIds) mergedSet.add(fid);
    const mergedFactIds = [...mergedSet];
    const explicitCount = explicitIds.length;
    const tidalFactCount = Math.max(0, mergedFactIds.length - explicitCount);

    coreNode.meta = {
      ...(coreNode.meta || {}),
      explicit_fact_ids: explicitIds,
      explicit_fact_count: explicitCount,
      tidal_fact_count: tidalFactCount,
      tidal_notebook_count: addedNbCount,
      fact_ids: mergedFactIds,
      fact_count: mergedFactIds.length,
    };
    coreNode.degree = Math.max(Number(coreNode.degree) || 0, connectedSet.size);
    coreNode.subtitle = `双生视界核心 · 关联 ${mergedFactIds.length} 条事实${
      addedNbCount > 0 ? ` · ${addedNbCount} 则小本本` : ""
    }`;
    coreNode.preview = `双生视界核心 ${coreNode.label}：显式绑定 ${explicitCount} 条事实，潮汐归属 ${tidalFactCount} 条偏好/决策/协同事实${
      addedNbCount > 0 ? `与 ${addedNbCount} 则常青小本本` : ""
    }。`;
  };

  updateCoreSummary(
    boiserNode,
    boiserExplicitFactIds,
    boiserAddedFacts,
    boiserSynthFactEdges,
    boiserAddedNotebooks,
    boiserConnected,
    boiserDroppedSuperseded
  );
  updateCoreSummary(
    hakimiNode,
    hakimiExplicitFactIds,
    hakimiAddedFacts,
    hakimiSynthFactEdges,
    hakimiAddedNotebooks,
    hakimiConnected,
    hakimiDroppedSuperseded
  );

  return synthEdges;
}

/* ---------- Internal Topic Extraction, Naming & Manifold Placement ---------- */

function detectFallbackCommunities(zoneCNodes, structuralEdges, nodeById, coreIds, effDegree) {
  const nLen = zoneCNodes.length;
  if (nLen === 0) return { groupCount: 0, nodeTopics: new Map() };

  const zoneCSet = new Set(zoneCNodes.map((n) => n.id));
  const weights = new Map();
  const addW = (a, b, w) => {
    let ma = weights.get(a);
    if (!ma) {
      ma = new Map();
      weights.set(a, ma);
    }
    ma.set(b, (ma.get(b) || 0) + w);
  };

  const edgeWeightByKind = {
    has_entity: 3.2,
    fact_link: 2.6,
    supersedes: 2.4,
    tag_affinity: 1.6,
    evidence: 1.3,
    conversation_start: 0.9,
    next_turn: 0.85,
    reply_version: 0.85,
    followup: 0.85,
  };

  for (const e of structuralEdges) {
    const [srcId, dstId] = resolveEdgeEndpointIds(e);
    if (!srcId || !dstId || srcId === dstId) continue;
    if (coreIds.has(srcId) || coreIds.has(dstId)) continue;
    if (!zoneCSet.has(srcId) || !zoneCSet.has(dstId)) continue;
    const w = edgeWeightByKind[e.kind] || 0.7;
    addW(srcId, dstId, w);
    addW(dstId, srcId, w);
  }

  // Deterministic node order: non-core entities first, then facts, then by degree & id
  const ordered = [...zoneCNodes].sort((a, b) => {
    const ka = a.kind === "entity" ? 0 : a.kind === "fact" ? 1 : 2;
    const kb = b.kind === "entity" ? 0 : b.kind === "fact" ? 1 : 2;
    return ka - kb || effDegree(b) - effDegree(a) || compareId(a.id, b.id);
  });

  const labelOf = new Map();
  ordered.forEach((n, idx) => labelOf.set(n.id, idx));

  for (let iter = 0; iter < 16; iter += 1) {
    let changed = 0;
    const forward = iter % 2 === 0;
    for (let k = 0; k < ordered.length; k += 1) {
      const node = ordered[forward ? k : ordered.length - 1 - k];
      const nbrs = weights.get(node.id);
      if (!nbrs || nbrs.size === 0) continue;

      const scores = new Map();
      const curLabel = labelOf.get(node.id);
      // Small inertia stabilizes deterministic convergence
      scores.set(curLabel, 0.35);

      for (const [nid, w] of nbrs) {
        const lbl = labelOf.get(nid);
        const peer = nodeById.get(nid);
        const bonus = peer?.kind === "entity" ? 1.15 : 1.0;
        scores.set(lbl, (scores.get(lbl) || 0) + w * bonus);
      }

      let bestLbl = curLabel;
      let bestScore = -1;
      for (const [lbl, sc] of scores) {
        if (sc > bestScore + 1e-9 || (Math.abs(sc - bestScore) <= 1e-9 && lbl < bestLbl)) {
          bestScore = sc;
          bestLbl = lbl;
        }
      }
      if (bestLbl !== curLabel) {
        labelOf.set(node.id, bestLbl);
        changed += 1;
      }
    }
    if (changed === 0) break;
  }

  // Group into clusters
  const byLabel = new Map();
  for (const n of ordered) {
    const lbl = labelOf.get(n.id);
    let arr = byLabel.get(lbl);
    if (!arr) {
      arr = [];
      byLabel.set(lbl, arr);
    }
    arr.push(n);
  }

  let clusters = [...byLabel.values()].sort(
    (a, b) => b.length - a.length || compareId(a[0]?.id, b[0]?.id)
  );

  // If everything collapsed into 1 cluster and we have enough nodes, split around 2 farthest seeds
  if (clusters.length === 1 && ordered.length >= 6) {
    const entities = ordered.filter((n) => n.kind === "entity");
    const pool = entities.length >= 2 ? entities : ordered;
    const seedA = pool[0];
    let seedB = pool[pool.length - 1];
    // Pick a seedB that shares fewest direct neighbors with seedA
    const adjA = weights.get(seedA.id) || new Map();
    for (let i = 1; i < pool.length; i += 1) {
      const cand = pool[i];
      if (!adjA.has(cand.id)) {
        seedB = cand;
        break;
      }
    }
    const groupA = [];
    const groupB = [];
    const distFrom = (startId) => {
      const d = new Map([[startId, 0]]);
      const q = [startId];
      for (let qi = 0; qi < q.length; qi += 1) {
        const u = q[qi];
        const du = d.get(u);
        if (du >= 6) continue;
        const nbrs = weights.get(u);
        if (!nbrs) continue;
        for (const v of nbrs.keys()) {
          if (!d.has(v)) {
            d.set(v, du + 1);
            q.push(v);
          }
        }
      }
      return d;
    };
    const dA = distFrom(seedA.id);
    const dB = distFrom(seedB.id);
    for (const n of ordered) {
      const da = dA.has(n.id) ? dA.get(n.id) : 99;
      const db = dB.has(n.id) ? dB.get(n.id) : 99;
      if (da < db || (da === db && nodeSeed(n) < 0.5)) {
        groupA.push(n);
      } else {
        groupB.push(n);
      }
    }
    if (groupA.length > 0 && groupB.length > 0) {
      clusters = [groupA, groupB];
    }
  }

  // Merge excess clusters beyond 8 into the most strongly connected of top-7 (or 8th bucket)
  const MAX_FALLBACK_CLUSTERS = 8;
  if (clusters.length > MAX_FALLBACK_CLUSTERS) {
    const kept = clusters.slice(0, MAX_FALLBACK_CLUSTERS - 1).map((c) => [...c]);
    const overflow = [];
    const memberToKept = new Map();
    kept.forEach((arr, idx) => {
      for (const n of arr) memberToKept.set(n.id, idx);
    });

    for (let ci = MAX_FALLBACK_CLUSTERS - 1; ci < clusters.length; ci += 1) {
      const small = clusters[ci];
      const connScore = new Float64Array(kept.length);
      for (const n of small) {
        const nbrs = weights.get(n.id);
        if (!nbrs) continue;
        for (const [nid, w] of nbrs) {
          const ki = memberToKept.get(nid);
          if (ki !== undefined) connScore[ki] += w;
        }
      }
      let bestK = -1;
      let bestW = 0;
      for (let ki = 0; ki < kept.length; ki += 1) {
        if (connScore[ki] > bestW) {
          bestW = connScore[ki];
          bestK = ki;
        }
      }
      if (bestK >= 0) {
        for (const n of small) {
          kept[bestK].push(n);
          memberToKept.set(n.id, bestK);
        }
      } else {
        overflow.push(...small);
      }
    }
    if (overflow.length > 0) kept.push(overflow);
    clusters = kept;
  }

  const nodeTopics = new Map();
  clusters.forEach((arr, idx) => {
    for (const n of arr) {
      nodeTopics.set(n.id, [idx]);
    }
  });
  return { groupCount: clusters.length, nodeTopics };
}

function extractTermCandidates(node, nodeToDomainEntities, nodeById) {
  const terms = new Map();
  const pushTerm = (raw, isEntity) => {
    const name = cleanDisplayName(raw);
    if (!name || name.length > 24) return;
    if (/\d{6}/.test(name) || /[\/\\]/.test(name)) return;
    const key = name.toLowerCase();
    if (!key || key.startsWith("http") || TOPIC_STOPWORDS.has(key)) return;
    const prev = terms.get(key);
    if (!prev || (isEntity && !prev.isEntity)) {
      terms.set(key, { key, name, isEntity });
    }
  };

  for (const ent of node.entities || []) pushTerm(ent, true);
  const linkedEnts = nodeToDomainEntities.get(node.id);
  if (linkedEnts) {
    for (const eid of linkedEnts) {
      const en = nodeById.get(eid);
      if (en) pushTerm(en.meta?.entity_name || en.label, true);
    }
  }
  for (const tag of node.tags || []) pushTerm(tag, false);
  return terms;
}

function disambiguateDuplicateNames(items) {
  const sameName = new Map();
  for (const item of items) {
    const nameKey = String(item.name || "").toLowerCase();
    if (!nameKey) continue;
    let list = sameName.get(nameKey);
    if (!list) {
      list = [];
      sameName.set(nameKey, list);
    }
    list.push(item);
  }

  for (const [baseKey, group] of sameName.entries()) {
    if (group.length < 2) continue;

    const candLists = group.map((item) => {
      const seen = new Set([baseKey]);
      const cands = [];
      for (const raw of (item.terms || []).slice(1)) {
        const name = String(raw || "").trim();
        const key = name.toLowerCase();
        if (!key || seen.has(key)) continue;
        seen.add(key);
        cands.push({ key, name });
      }
      return cands;
    });

    const candFreq = new Map();
    for (const cands of candLists) {
      for (const c of cands) {
        candFreq.set(c.key, (candFreq.get(c.key) || 0) + 1);
      }
    }

    const chosen = new Array(group.length).fill(null);
    const usedDist = new Set();

    // Pass 1: prefer top secondary term unique within this collision group
    for (let i = 0; i < group.length; i += 1) {
      const pick = candLists[i].find((c) => candFreq.get(c.key) === 1 && !usedDist.has(c.key));
      if (pick) {
        chosen[i] = pick;
        usedDist.add(pick.key);
      }
    }

    // Pass 2: assign remaining siblings only when the secondary term genuinely distinguishes them
    const remaining = [];
    for (let i = 0; i < group.length; i += 1) {
      if (!chosen[i]) remaining.push(i);
    }
    for (const idx of remaining) {
      const pick = candLists[idx].find((c) => {
        if (usedDist.has(c.key)) return false;
        if (remaining.length === 1) return true;
        return !remaining.some(
          (other) =>
            other !== idx &&
            !chosen[other] &&
            candLists[other].some((oc) => oc.key === c.key) &&
            candLists[other].every((oc) => usedDist.has(oc.key) || oc.key === c.key)
        );
      });
      if (pick) {
        chosen[idx] = pick;
        usedDist.add(pick.key);
      }
    }

    const fallback = [];
    for (let i = 0; i < group.length; i += 1) {
      if (chosen[i]) {
        group[i].name = `${group[i].name} · ${chosen[i].name}`;
      } else {
        fallback.push(group[i]);
      }
    }
    if (fallback.length >= 2) {
      fallback.forEach((item, i) => {
        item.name = `${item.name} ${i + 1}`;
      });
    }
  }

  // Final safety pass if a disambiguated name collided with an unrelated existing name
  const finalSame = new Map();
  for (const item of items) {
    const k = String(item.name || "").toLowerCase();
    if (!k) continue;
    let list = finalSame.get(k);
    if (!list) {
      list = [];
      finalSame.set(k, list);
    }
    list.push(item);
  }
  for (const group of finalSame.values()) {
    if (group.length < 2) continue;
    group.forEach((item, i) => {
      item.name = `${item.name} ${i + 1}`;
    });
  }
}

function computeNebulaTitles(nebulae, nodeToDomainEntities, nodeById) {
  const globalDf = new Map();
  const perNebula = new Map();
  let totalDocs = 0;

  for (const neb of nebulae) {
    const activeFacts = neb.members.filter(
      (n) => n.kind === "fact" && n.is_active !== false && !n.superseded_by
    );
    const docs =
      activeFacts.length > 0
        ? activeFacts
        : neb.members.filter((n) => n.kind === "fact" || n.kind === "entity" || n.kind === "note" || n.kind === "notebook");

    const table = new Map();
    perNebula.set(neb, table);

    for (const doc of docs) {
      totalDocs += 1;
      const terms =
        doc.kind === "entity"
          ? (() => {
              const m = new Map();
              const name = cleanDisplayName(doc.meta?.entity_name || doc.label);
              const key = name.toLowerCase();
              if (name && name.length <= 24 && !/\d{6}/.test(name) && !TOPIC_STOPWORDS.has(key)) {
                m.set(key, { key, name, isEntity: true });
              }
              return m;
            })()
          : extractTermCandidates(doc, nodeToDomainEntities, nodeById);

      for (const [key, item] of terms) {
        let entry = table.get(key);
        if (!entry) {
          entry = { key, name: item.name, count: 0, isEntity: item.isEntity };
          table.set(key, entry);
        }
        entry.count += 1;
        if (item.isEntity) entry.isEntity = true;
        globalDf.set(key, (globalDf.get(key) || 0) + 1);
      }
    }
  }

  for (const neb of nebulae) {
    const entries = [...(perNebula.get(neb)?.values() || [])];
    const umbrellaSpan = new Map();
    const rawSubs = Array.isArray(neb._rawSubBuckets) ? neb._rawSubBuckets : [];
    if (rawSubs.length >= 2) {
      for (const rb of rawSubs) {
        const rbActive = (rb.members || []).filter(
          (n) => n.kind === "fact" && n.is_active !== false && !n.superseded_by
        );
        const rbDocs =
          rbActive.length > 0
            ? rbActive
            : (rb.members || []).filter(
                (n) => n.kind === "fact" || n.kind === "entity" || n.kind === "note" || n.kind === "notebook"
              );
        const rbLen = Math.max(1, rbDocs.length);
        const subTermCounts = new Map();
        for (const doc of rbDocs) {
          for (const key of extractDocTerms(doc, nodeToDomainEntities, nodeById).keys()) {
            subTermCounts.set(key, (subTermCounts.get(key) || 0) + 1);
          }
        }
        for (const [key, cnt] of subTermCounts) {
          if (cnt >= 2 || cnt / rbLen >= 0.15) {
            umbrellaSpan.set(key, (umbrellaSpan.get(key) || 0) + 1);
          }
        }
      }
    }
    const maxSpanDenom = Math.max(1, rawSubs.length - 1);
    const score = (t) => {
      const span = umbrellaSpan.get(t.key) || 0;
      const umbrellaBoost = span >= 2 ? 1.0 + 0.38 * ((span - 1) / maxSpanDenom) : 1.0;
      return (
        t.count *
        Math.log(1 + Math.max(1, totalDocs) / Math.max(1, globalDf.get(t.key) || 1)) *
        (t.isEntity ? 1.15 : 1.0) *
        umbrellaBoost
      );
    };
    entries.sort((a, b) => score(b) - score(a) || compareId(a.key, b.key));
    neb.terms = entries.slice(0, 4).map((t) => t.name);
    neb.name = neb.terms[0] || `星云 ${neb.slot + 1}`;
  }

  disambiguateDuplicateNames(nebulae);
}

/* ---------- Mixed-Topic Sub-Community Purity Fission ---------- */

const FISSION_EDGE_WEIGHTS = {
  has_entity: 3.5,
  fact_link: 2.6,
  supersedes: 2.4,
  evidence: 1.8,
  tag_affinity: 1.6,
  conversation_start: 1.1,
  next_turn: 0.75,
  reply_version: 0.75,
  followup: 0.75,
};

function trySplitMixedTopic(
  bucket,
  { coreIds, nodeToDomainEntities, structuralAdj, effDegree, rawNodeCoords }
) {
  const members = bucket.members;
  if (!Array.isArray(members) || members.length < 12) return null;

  const activeFacts = [];
  const topicEntities = [];
  for (const n of members) {
    if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) {
      activeFacts.push(n);
    } else if (n.kind === "entity" && !coreIds.has(n.id)) {
      topicEntities.push(n);
    }
  }
  if (activeFacts.length < 8 || topicEntities.length < 3) return null;

  const topicEntitySet = new Set(topicEntities.map((e) => e.id));

  // Build internal entity <-> entity co-occurrence graph induced by shared active facts inside this topic
  const entActiveFacts = new Map();
  const cooc = new Map();
  const incCooc = (a, b) => {
    let ma = cooc.get(a);
    if (!ma) {
      ma = new Map();
      cooc.set(a, ma);
    }
    ma.set(b, (ma.get(b) || 0) + 1);
  };

  for (const f of activeFacts) {
    const domEnts = nodeToDomainEntities.get(f.id);
    if (!domEnts || domEnts.size === 0) continue;
    const localEnts = [];
    for (const eid of domEnts) {
      if (topicEntitySet.has(eid)) {
        localEnts.push(eid);
        addMapSet(entActiveFacts, eid, f.id);
      }
    }
    for (let i = 0; i < localEnts.length; i += 1) {
      for (let j = i + 1; j < localEnts.length; j += 1) {
        incCooc(localEnts[i], localEnts[j]);
        incCooc(localEnts[j], localEnts[i]);
      }
    }
  }

  // Rank topic entities by local active-fact degree (seedA >= 4, seedB >= 3)
  const localFactDeg = (e) => entActiveFacts.get(e.id)?.size || 0;
  const rankedEntities = topicEntities
    .filter((e) => localFactDeg(e) >= 3)
    .sort((a, b) => localFactDeg(b) - localFactDeg(a) || effDegree(b) - effDegree(a) || compareId(a.id, b.id));

  if (rankedEntities.length < 2) return null;

  // Find the 2 highest-degree entities (eA, eB) with degA >= 4, degB >= 3, cooc(eA, eB) === 0 and neighbor Jaccard < 0.06
  const scanLimit = Math.min(rankedEntities.length, 40);
  let seedA = null;
  let seedB = null;
  let bestPairScore = -1;
  let bestMinDeg = -1;

  for (let i = 0; i < scanLimit; i += 1) {
    const eA = rankedEntities[i];
    const degA = localFactDeg(eA);
    if (degA < 4) break;
    const nbrA = cooc.get(eA.id);
    for (let j = i + 1; j < scanLimit; j += 1) {
      const eB = rankedEntities[j];
      const degB = localFactDeg(eB);
      if (degB < 3) break;
      if (nbrA && (nbrA.get(eB.id) || 0) > 0) continue;

      const nbrB = cooc.get(eB.id);
      let inter = 0;
      const sizeA = nbrA ? nbrA.size : 0;
      const sizeB = nbrB ? nbrB.size : 0;
      if (sizeA > 0 && sizeB > 0) {
        const [smaller, larger] = sizeA <= sizeB ? [nbrA, nbrB] : [nbrB, nbrA];
        for (const k of smaller.keys()) {
          if (larger.has(k)) inter += 1;
        }
      }
      const union = sizeA + sizeB - inter;
      const jaccard = union > 0 ? inter / union : 0;
      if (jaccard >= 0.06) continue;

      const pairScore = degA + degB;
      const minDeg = Math.min(degA, degB);
      if (
        pairScore > bestPairScore ||
        (pairScore === bestPairScore && minDeg > bestMinDeg)
      ) {
        bestPairScore = pairScore;
        bestMinDeg = minDeg;
        seedA = eA;
        seedB = eB;
      }
    }
  }

  if (!seedA || !seedB) return null;

  // Build deterministic internal weighted adjacency strictly over this topic's members
  const sortedMembers = [...members].sort((a, b) => compareId(a.id, b.id));
  const mLen = sortedMembers.length;
  const idxOf = new Map();
  for (let i = 0; i < mLen; i += 1) idxOf.set(sortedMembers[i].id, i);

  const adj = new Array(mLen);
  for (let u = 0; u < mLen; u += 1) {
    const uid = sortedMembers[u].id;
    const raw = structuralAdj.get(uid);
    if (!raw || raw.length === 0) {
      adj[u] = [];
      continue;
    }
    const list = [];
    for (let k = 0; k < raw.length; k += 2) {
      const vIdx = idxOf.get(raw[k]);
      if (vIdx !== undefined && vIdx !== u) {
        list.push(vIdx, raw[k + 1]);
      }
    }
    adj[u] = list;
  }

  const idxA = idxOf.get(seedA.id);
  const idxB = idxOf.get(seedB.id);

  // Run 10 steps of deterministic weighted affinity propagation seeded from (eA, eB)
  let sA = new Float64Array(mLen);
  let sB = new Float64Array(mLen);
  let nextA = new Float64Array(mLen);
  let nextB = new Float64Array(mLen);
  sA[idxA] = 1.0;
  sB[idxB] = 1.0;

  for (let step = 0; step < 10; step += 1) {
    for (let u = 0; u < mLen; u += 1) {
      if (u === idxA) {
        nextA[u] = 1.0;
        nextB[u] = 0.0;
        continue;
      }
      if (u === idxB) {
        nextA[u] = 0.0;
        nextB[u] = 1.0;
        continue;
      }
      const nbrs = adj[u];
      const nLen = nbrs.length;
      if (nLen === 0) {
        nextA[u] = sA[u];
        nextB[u] = sB[u];
        continue;
      }
      let sumW = 0;
      let sumA = 0;
      let sumB = 0;
      for (let k = 0; k < nLen; k += 2) {
        const v = nbrs[k];
        const w = nbrs[k + 1];
        sumW += w;
        sumA += w * sA[v];
        sumB += w * sB[v];
      }
      nextA[u] = 0.2 * sA[u] + 0.8 * (sumA / sumW);
      nextB[u] = 0.2 * sB[u] + 0.8 * (sumB / sumW);
    }
    const tmpA = sA;
    sA = nextA;
    nextA = tmpA;
    const tmpB = sB;
    sB = nextB;
    nextB = tmpB;
  }

  // Assign clearly reached nodes first; collect unreachable isolates for semantic/tag fallback
  const sideOfIdx = new Int8Array(mLen).fill(-1);
  const tagCountsA = new Map();
  const tagCountsB = new Map();
  let coordSumAx = 0;
  let coordSumAy = 0;
  let coordCntA = 0;
  let coordSumBx = 0;
  let coordSumBy = 0;
  let coordCntB = 0;
  const unresolved = [];

  const recordSideSignals = (node, side) => {
    const tagMap = side === 0 ? tagCountsA : tagCountsB;
    for (const rawTag of node.tags || []) {
      const tk = normalizeEntityToken(rawTag);
      if (tk && !TOPIC_STOPWORDS.has(tk)) {
        tagMap.set(tk, (tagMap.get(tk) || 0) + 1);
      }
    }
    const nc = rawNodeCoords?.[node.id];
    if (Array.isArray(nc) && nc.length >= 2 && Number.isFinite(nc[0]) && Number.isFinite(nc[1])) {
      if (side === 0) {
        coordSumAx += nc[0];
        coordSumAy += nc[1];
        coordCntA += 1;
      } else {
        coordSumBx += nc[0];
        coordSumBy += nc[1];
        coordCntB += 1;
      }
    }
  };

  for (let u = 0; u < mLen; u += 1) {
    const tot = sA[u] + sB[u];
    if (tot > 0 && Math.abs(sA[u] - sB[u]) > tot * 1e-9) {
      const side = sA[u] > sB[u] ? 0 : 1;
      sideOfIdx[u] = side;
      recordSideSignals(sortedMembers[u], side);
    } else {
      unresolved.push(u);
    }
  }

  const hasCoordCentroids = coordCntA > 0 && coordCntB > 0;
  const meanAx = hasCoordCentroids ? coordSumAx / coordCntA : 0;
  const meanAy = hasCoordCentroids ? coordSumAy / coordCntA : 0;
  const meanBx = hasCoordCentroids ? coordSumBx / coordCntB : 0;
  const meanBy = hasCoordCentroids ? coordSumBy / coordCntB : 0;

  // Pass 1 on unresolved: assign nodes with direct distinctive tag or semantic coordinate signal
  const stillUnresolved = [];
  for (const u of unresolved) {
    const node = sortedMembers[u];
    let side = -1;

    // 1) Shared distinctive tag vote
    let tagVoteA = 0;
    let tagVoteB = 0;
    for (const rawTag of node.tags || []) {
      const tk = normalizeEntityToken(rawTag);
      if (!tk || TOPIC_STOPWORDS.has(tk)) continue;
      tagVoteA += tagCountsA.get(tk) || 0;
      tagVoteB += tagCountsB.get(tk) || 0;
    }
    if (tagVoteA !== tagVoteB) {
      side = tagVoteA > tagVoteB ? 0 : 1;
    }

    // 2) Semantic coordinate proximity fallback
    if (side === -1 && hasCoordCentroids) {
      const nc = rawNodeCoords?.[node.id];
      if (Array.isArray(nc) && nc.length >= 2 && Number.isFinite(nc[0]) && Number.isFinite(nc[1])) {
        const dA = Math.hypot(nc[0] - meanAx, nc[1] - meanAy);
        const dB = Math.hypot(nc[0] - meanBx, nc[1] - meanBy);
        if (Math.abs(dA - dB) > 1e-9) side = dA < dB ? 0 : 1;
      }
    }

    if (side !== -1) {
      sideOfIdx[u] = side;
    } else {
      stillUnresolved.push(u);
    }
  }

  // Pass 2 on remaining unresolved: inherit side from already-resolved internal neighbors (keeps entities & facts together)
  if (stillUnresolved.length > 0) {
    for (let pass = 0; pass < 2; pass += 1) {
      let progress = false;
      for (const u of stillUnresolved) {
        if (sideOfIdx[u] !== -1) continue;
        let wA = 0;
        let wB = 0;
        for (let k = 0; k < adj[u].length; k += 2) {
          const v = adj[u][k];
          const w = adj[u][k + 1];
          if (sideOfIdx[v] === 0) wA += w;
          else if (sideOfIdx[v] === 1) wB += w;
        }
        if (wA !== wB) {
          sideOfIdx[u] = wA > wB ? 0 : 1;
          progress = true;
        }
      }
      if (!progress) break;
    }
    // Pass 3: keep connected components of still-unresolved nodes intact so an unreached 3rd sub-project
    // stays together on one side for clean recursive fission at the next splitDepth
    for (const u of stillUnresolved) {
      if (sideOfIdx[u] !== -1) continue;
      const comp = [u];
      const visited = new Set([u]);
      for (let qi = 0; qi < comp.length; qi += 1) {
        const cur = comp[qi];
        for (let k = 0; k < adj[cur].length; k += 2) {
          const v = adj[cur][k];
          if (sideOfIdx[v] === -1 && !visited.has(v)) {
            visited.add(v);
            comp.push(v);
          }
        }
      }
      let minIdx = comp[0];
      for (let ci = 1; ci < comp.length; ci += 1) {
        if (comp[ci] < minIdx) minIdx = comp[ci];
      }
      const chosenSide = nodeSeed(sortedMembers[minIdx]) < 0.5 ? 0 : 1;
      for (const v of comp) sideOfIdx[v] = chosenSide;
    }
  }

  // Evaluate sub-group sizes & fact-entity cross-cut purity
  const groupA = [];
  const groupB = [];
  let activeFactsA = 0;
  let activeFactsB = 0;
  const sideById = new Map();

  for (let u = 0; u < mLen; u += 1) {
    const n = sortedMembers[u];
    const side = sideOfIdx[u];
    sideById.set(n.id, side);
    if (side === 0) {
      groupA.push(n);
      if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) activeFactsA += 1;
    } else {
      groupB.push(n);
      if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) activeFactsB += 1;
    }
  }

  if (activeFactsA < 3 || activeFactsB < 3 || Math.max(activeFactsA, activeFactsB) < 4) return null;

  let totalEdgesA = 0;
  let totalEdgesB = 0;
  let crossFactEntityEdges = 0;

  for (const f of activeFacts) {
    const sideF = sideById.get(f.id);
    const domEnts = nodeToDomainEntities.get(f.id);
    if (!domEnts) continue;
    for (const eid of domEnts) {
      if (!topicEntitySet.has(eid)) continue;
      const sideE = sideById.get(eid);
      if (sideF === 0 && sideE === 0) {
        totalEdgesA += 1;
      } else if (sideF === 1 && sideE === 1) {
        totalEdgesB += 1;
      } else {
        crossFactEntityEdges += 1;
      }
    }
  }

  const minSideEdges = Math.min(totalEdgesA, totalEdgesB);
  if (minSideEdges <= 0) return null;
  if (crossFactEntityEdges / minSideEdges >= 0.14) return null;

  // Offset sibling semantic coordinates cleanly if topic_coords exist (without mutating topicMap)
  let coordA = null;
  let coordB = null;
  if (Array.isArray(bucket.coord) && bucket.coord.length >= 2) {
    const [cx, cy] = bucket.coord;
    let ux = 0;
    let uy = 0;
    if (hasCoordCentroids) {
      const dx = meanBx - meanAx;
      const dy = meanBy - meanAy;
      const len = Math.hypot(dx, dy);
      if (len > 1e-4) {
        ux = dx / len;
        uy = dy / len;
      }
    }
    if (ux === 0 && uy === 0) {
      const radLen = Math.hypot(cx, cy);
      if (radLen > 1e-4) {
        ux = -cy / radLen;
        uy = cx / radLen;
      } else {
        ux = 1;
        uy = 0;
      }
    }
    const delta = 0.14;
    coordA = [cx - ux * delta, cy - uy * delta];
    coordB = [cx + ux * delta, cy + uy * delta];
  }

  return [
    {
      key: `${bucket.key}a`,
      origIndex: bucket.origIndex,
      coord: coordA,
      members: groupA,
      splitDepth: (bucket.splitDepth || 0) + 1,
    },
    {
      key: `${bucket.key}b`,
      origIndex: bucket.origIndex,
      coord: coordB,
      members: groupB,
      splitDepth: (bucket.splitDepth || 0) + 1,
    },
  ];
}

/* ---------- Project-Anchor & Same-Hub Nebula Coalescence ---------- */

function normalizeSubClusterNameKey(raw) {
  return String(raw || "")
    .normalize("NFKC")
    .trim()
    .toLowerCase()
    .replace(/\s+/g, "");
}

function isHyphenatedRepoSlug(raw) {
  return typeof raw === "string" && /^[a-z0-9]+(?:-[a-z0-9]+)+$/i.test(raw);
}

function isDistinctSiblingRepoPair(slugA, slugB) {
  const a = String(slugA || "").trim().toLowerCase();
  const b = String(slugB || "").trim().toLowerCase();
  if (!a || !b || a === b) return false;
  if (!isHyphenatedRepoSlug(a) || !isHyphenatedRepoSlug(b)) return false;
  if (a.startsWith(`${b}-`) || b.startsWith(`${a}-`)) return false;
  const segA = a.split("-");
  const segB = b.split("-");
  return segA[0].length >= 2 && segA[0] === segB[0] && segA[1] !== segB[1];
}

function extractDocTerms(doc, nodeToDomainEntities, nodeById) {
  if (doc.kind === "entity") {
    const m = new Map();
    const name = cleanDisplayName(doc.meta?.entity_name || doc.label);
    const key = name.toLowerCase();
    if (name && name.length <= 24 && !/\d{6}/.test(name) && !TOPIC_STOPWORDS.has(key)) {
      m.set(key, { key, name, isEntity: true });
    }
    return m;
  }
  return extractTermCandidates(doc, nodeToDomainEntities, nodeById);
}

function coreMemberWeight(members) {
  let core = 0;
  for (const n of members) {
    if (n.kind !== "event" && n.kind !== "conversation") core += 1;
  }
  return core > 0 ? core : Math.max(1, members.length);
}

function countActiveFactsIn(members) {
  let cnt = 0;
  for (const n of members) {
    if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) cnt += 1;
  }
  return cnt;
}

function collectTermSetOfMembers(members, nodeToDomainEntities, nodeById) {
  const set = new Set();
  for (const n of members) {
    if (n.kind !== "fact" && n.kind !== "entity" && n.kind !== "note" && n.kind !== "notebook") continue;
    for (const key of extractDocTerms(n, nodeToDomainEntities, nodeById).keys()) {
      set.add(key);
    }
  }
  return set;
}

function flattenRawSubBuckets(rawList, nodeToDomainEntities, nodeById, maxSubs = 4) {
  const items = rawList
    .filter((rb) => Array.isArray(rb.members) && rb.members.length > 0)
    .map((rb) => ({
      key: rb.key,
      origIndex: rb.origIndex,
      members: [...rb.members],
    }));

  const sortSubs = () => {
    items.sort(
      (a, b) =>
        countActiveFactsIn(b.members) - countActiveFactsIn(a.members) ||
        b.members.length - a.members.length ||
        compareId(a.key, b.key)
    );
  };

  sortSubs();
  while (items.length > maxSubs) {
    const smallest = items.pop();
    const smallTerms = collectTermSetOfMembers(smallest.members, nodeToDomainEntities, nodeById);
    let bestIdx = 0;
    let bestOverlap = -1;
    for (let i = 0; i < items.length; i += 1) {
      const candTerms = collectTermSetOfMembers(items[i].members, nodeToDomainEntities, nodeById);
      let ov = 0;
      for (const k of smallTerms) {
        if (candTerms.has(k)) ov += 1;
      }
      if (ov > bestOverlap) {
        bestOverlap = ov;
        bestIdx = i;
      }
    }
    const existingIds = new Set(items[bestIdx].members.map((m) => m.id));
    for (const m of smallest.members) {
      if (!existingIds.has(m.id)) {
        items[bestIdx].members.push(m);
        existingIds.add(m.id);
      }
    }
    sortSubs();
  }
  return items;
}

function coalesceRelatedNebulae(
  rawBuckets,
  { coreIds, nodeTopicKeyList, nodeToDomainEntities, entityToFacts, structuralEdges, nodeById, topicMap }
) {
  if (!Array.isArray(rawBuckets) || rawBuckets.length <= 1) {
    return (rawBuckets || []).map((b) => ({
      ...b,
      sourceIndices: new Set(Number.isInteger(b.origIndex) ? [b.origIndex] : []),
      _rawSubBuckets: [{ key: b.key, origIndex: b.origIndex, members: [...b.members] }],
    }));
  }

  const buckets = rawBuckets.map((b) => ({
    key: b.key,
    origIndex: b.origIndex,
    sourceIndices: new Set(Number.isInteger(b.origIndex) ? [b.origIndex] : []),
    coord:
      Array.isArray(b.coord) && b.coord.length >= 2 && Number.isFinite(b.coord[0]) && Number.isFinite(b.coord[1])
        ? [b.coord[0], b.coord[1]]
        : null,
    members: [...b.members],
    splitDepth: b.splitDepth || 0,
    _rawSubBuckets: [{ key: b.key, origIndex: b.origIndex, members: [...b.members] }],
  }));

  const computeBucketProfiles = () => {
    const m = buckets.length;
    const globalDf = new Map();
    const profiles = new Array(m);
    let totalDocs = 0;

    for (let i = 0; i < m; i += 1) {
      const b = buckets[i];
      const activeFacts = [];
      const domainEntityIds = new Set();
      const entNodeFactCounts = new Map();

      for (const n of b.members) {
        if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) {
          activeFacts.push(n);
        } else if (n.kind === "entity" && !coreIds.has(n.id)) {
          domainEntityIds.add(n.id);
          entNodeFactCounts.set(n.id, (entNodeFactCounts.get(n.id) || 0) + 0.5);
        }
      }

      const docs =
        activeFacts.length > 0
          ? activeFacts
          : b.members.filter(
              (n) => n.kind === "fact" || n.kind === "entity" || n.kind === "note" || n.kind === "notebook"
            );

      const activeFactSet = new Set(activeFacts.map((f) => f.id));
      const termTable = new Map();
      const activeFactTermCounts = new Map();
      const allTerms = new Set();
      const entityKeys = new Set();

      for (const f of activeFacts) {
        const linked = nodeToDomainEntities.get(f.id);
        if (linked) {
          for (const eid of linked) {
            if (!coreIds.has(eid)) {
              domainEntityIds.add(eid);
              entNodeFactCounts.set(eid, (entNodeFactCounts.get(eid) || 0) + 1);
            }
          }
        }
      }

      for (const doc of docs) {
        totalDocs += 1;
        const isActiveFact = activeFactSet.has(doc.id);
        const terms = extractDocTerms(doc, nodeToDomainEntities, nodeById);
        for (const [key, item] of terms) {
          let entry = termTable.get(key);
          if (!entry) {
            entry = { key, name: item.name, count: 0, isEntity: item.isEntity };
            termTable.set(key, entry);
          }
          entry.count += 1;
          if (item.isEntity) {
            entry.isEntity = true;
            entityKeys.add(key);
          }
          allTerms.add(key);
          if (isActiveFact) {
            activeFactTermCounts.set(key, (activeFactTermCounts.get(key) || 0) + 1);
          }
          globalDf.set(key, (globalDf.get(key) || 0) + 1);
        }
      }

      let topEntityNodeId = null;
      let bestEntCnt = -1;
      for (const [eid, cnt] of entNodeFactCounts) {
        if (cnt > bestEntCnt || (cnt === bestEntCnt && compareId(eid, topEntityNodeId) < 0)) {
          bestEntCnt = cnt;
          topEntityNodeId = eid;
        }
      }

      profiles[i] = {
        bucket: b,
        activeFacts,
        docsLen: docs.length,
        termTable,
        activeFactTermCounts,
        allTerms,
        entityKeys,
        domainEntityIds,
        topEntityNodeId,
        prelimTerms: [],
        prelimTermKeys: new Set(),
        topTermKey: "",
        top2TermKeys: [],
        topEntityKey: "",
        primaryRepoSlug: "",
      };
    }

    const rawBucketDf = new Map();
    const sigBucketDf = new Map();
    for (let i = 0; i < m; i += 1) {
      const p = profiles[i];
      const docsLen = Math.max(1, p.docsLen);
      for (const [tk, entry] of p.termTable) {
        rawBucketDf.set(tk, (rawBucketDf.get(tk) || 0) + 1);
        const ratio = entry.count / docsLen;
        if (ratio >= 0.15 || (entry.count >= 4 && ratio >= 0.08)) {
          sigBucketDf.set(tk, (sigBucketDf.get(tk) || 0) + 1);
        }
      }

      const entries = [...p.termTable.values()];
      const score = (t) =>
        t.count *
        Math.log(1 + Math.max(1, totalDocs) / Math.max(1, globalDf.get(t.key) || 1)) *
        (t.isEntity ? 1.15 : 1.0);
      entries.sort((a, b) => score(b) - score(a) || compareId(a.key, b.key));
      p.prelimTerms = entries.slice(0, 4);
      p.prelimTermKeys = new Set(p.prelimTerms.map((t) => t.key));
      p.topTermKey = p.prelimTerms[0]?.key || "";
      p.top2TermKeys = p.prelimTerms.slice(0, 2).map((t) => t.key);
      p.topEntityKey = entries.find((t) => t.isEntity)?.key || "";
      const factDenom = Math.max(1, p.activeFacts.length);
      const repoCand = entries
        .filter(
          (t) =>
            t.isEntity &&
            isHyphenatedRepoSlug(t.key) &&
            (p.activeFacts.length === 0 || (p.activeFactTermCounts.get(t.key) || 0) / factDenom >= 0.40)
        )
        .sort(
          (a, b) =>
            (p.activeFactTermCounts.get(b.key) || 0) - (p.activeFactTermCounts.get(a.key) || 0) ||
            score(b) - score(a) ||
            compareId(a.key, b.key)
        )[0];
      p.primaryRepoSlug = repoCand?.key || "";
    }

    // Pairwise inter-bucket cosine & normalized structural affinity (no fake same-source-index bonus!)
    const keyToIdx = new Map();
    for (let i = 0; i < m; i += 1) keyToIdx.set(buckets[i].key, i);

    const cosineMat = Array.from({ length: m }, () => new Float64Array(m));
    const rawAff = Array.from({ length: m }, () => new Float64Array(m));
    const addSym = (i, j, w) => {
      if (i === j || i < 0 || j < 0 || i >= m || j >= m || !Number.isFinite(w) || w <= 0) return;
      rawAff[i][j] += w;
      rawAff[j][i] += w;
    };

    if (Array.isArray(topicMap?.topic_affinity)) {
      for (let i = 0; i < m; i += 1) {
        for (let j = i + 1; j < m; j += 1) {
          let bestCos = 0;
          for (const si of buckets[i].sourceIndices) {
            const row = topicMap.topic_affinity[si];
            if (!Array.isArray(row)) continue;
            for (const sj of buckets[j].sourceIndices) {
              if (si === sj) continue;
              const val = Number(row[sj]);
              if (Number.isFinite(val) && val > bestCos) bestCos = val;
            }
          }
          if (bestCos > 0) {
            cosineMat[i][j] = bestCos;
            cosineMat[j][i] = bestCos;
            addSym(i, j, bestCos * 4.0);
          }
        }
      }
    }

    for (const [nid, list] of nodeTopicKeyList) {
      if (!list || list.length < 2) continue;
      const node = nodeById.get(nid);
      const w = node?.kind === "fact" || node?.kind === "entity" ? 2.2 : 1.1;
      const localSet = [];
      for (const tKey of list) {
        const li = keyToIdx.get(tKey);
        if (li !== undefined && !localSet.includes(li)) localSet.push(li);
      }
      for (let a = 0; a < localSet.length; a += 1) {
        for (let b = a + 1; b < localSet.length; b += 1) {
          addSym(localSet[a], localSet[b], w);
        }
      }
    }

    for (const [, factIds] of entityToFacts) {
      if (factIds.size < 2) continue;
      const bucketCounts = new Map();
      let total = 0;
      for (const fid of factIds) {
        const list = nodeTopicKeyList.get(fid);
        if (!list || list.length === 0) continue;
        const li = keyToIdx.get(list[0]);
        if (li === undefined) continue;
        bucketCounts.set(li, (bucketCounts.get(li) || 0) + 1);
        total += 1;
      }
      if (bucketCounts.size < 2) continue;
      const entries = [...bucketCounts.entries()];
      const denom = Math.sqrt(Math.max(1, total));
      for (let a = 0; a < entries.length; a += 1) {
        for (let b = a + 1; b < entries.length; b += 1) {
          const [li, ci] = entries[a];
          const [lj, cj] = entries[b];
          addSym(li, lj, (3.2 * Math.min(ci, cj)) / denom);
        }
      }
    }

    for (const e of structuralEdges) {
      if (e.kind !== "evidence" && e.kind !== "fact_link" && e.kind !== "supersedes") continue;
      const [srcId, dstId] = resolveEdgeEndpointIds(e);
      const listA = nodeTopicKeyList.get(srcId);
      const listB = nodeTopicKeyList.get(dstId);
      if (!listA?.length || !listB?.length) continue;
      const li = keyToIdx.get(listA[0]);
      const lj = keyToIdx.get(listB[0]);
      if (li === undefined || lj === undefined || li === lj) continue;
      addSym(li, lj, e.kind === "evidence" ? 1.5 : 2.5);
    }

    const normAff = Array.from({ length: m }, () => new Float64Array(m));
    let maxVal = 0;
    for (let i = 0; i < m; i += 1) {
      for (let j = i + 1; j < m; j += 1) {
        const sizeNorm = Math.sqrt(Math.max(1, buckets[i].members.length * buckets[j].members.length));
        const v = rawAff[i][j] + (1.5 * rawAff[i][j]) / Math.sqrt(sizeNorm);
        normAff[i][j] = v;
        normAff[j][i] = v;
        if (v > maxVal) maxVal = v;
      }
    }
    const normDenom = Math.max(maxVal, 3.0);
    for (let i = 0; i < m; i += 1) {
      for (let j = 0; j < m; j += 1) {
        normAff[i][j] /= normDenom;
      }
    }

    return { profiles, cosineMat, normAff, rawBucketDf, sigBucketDf };
  };

  while (buckets.length > 1) {
    const { profiles, cosineMat, normAff, rawBucketDf, sigBucketDf } = computeBucketProfiles();
    const maxRawBucketDf = Math.max(4, Math.floor(buckets.length * 0.35));
    const isBucketSpecificTerm = (tk) =>
      Boolean(tk) &&
      !TOPIC_STOPWORDS.has(tk) &&
      (sigBucketDf.get(tk) || 0) <= 2 &&
      (rawBucketDf.get(tk) || 0) <= maxRawBucketDf;
    let bestMerge = null;

    for (let i = 0; i < buckets.length; i += 1) {
      for (let j = i + 1; j < buckets.length; j += 1) {
        const pi = profiles[i];
        const pj = profiles[j];

        // Order (A, B) so A is the larger/primary bucket and B is the smaller/subordinate bucket
        const cmpOrder =
          pj.activeFacts.length - pi.activeFacts.length ||
          pj.bucket.members.length - pi.bucket.members.length ||
          compareId(pi.bucket.key, pj.bucket.key);
        const idxA = cmpOrder <= 0 ? i : j;
        const idxB = cmpOrder <= 0 ? j : i;
        const pA = profiles[idxA];
        const pB = profiles[idxB];

        // Hard guard 1: never merge buckets with zero entity/tag overlap
        let sharedTermCount = 0;
        for (const k of pB.allTerms) {
          if (pA.allTerms.has(k)) sharedTermCount += 1;
        }
        let sharedEntKeyCount = 0;
        for (const k of pB.entityKeys) {
          if (pA.entityKeys.has(k)) sharedEntKeyCount += 1;
        }
        let sharedEntIdCount = 0;
        for (const eid of pB.domainEntityIds) {
          if (pA.domainEntityIds.has(eid)) sharedEntIdCount += 1;
        }
        if (sharedTermCount === 0 && sharedEntIdCount === 0) continue;

        // Hard guard 2: protect distinct hyphenated sibling projects/repos (e.g. hakimi-memory vs hakimi-surf)
        if (
          isDistinctSiblingRepoPair(pA.topTermKey, pB.topTermKey) ||
          isDistinctSiblingRepoPair(pA.topEntityKey, pB.topEntityKey) ||
          isDistinctSiblingRepoPair(pA.primaryRepoSlug, pB.primaryRepoSlug)
        ) {
          continue;
        }

        let sameSourceTopic = false;
        for (const si of pA.bucket.sourceIndices) {
          if (pB.bucket.sourceIndices.has(si)) {
            sameSourceTopic = true;
            break;
          }
        }
        const topicCosine = cosineMat[idxA][idxB];
        const interAffinityNorm = normAff[idxA][idxB];
        const minEntKeys = Math.min(pA.entityKeys.size, pB.entityKeys.size);
        const minEntIds = Math.min(pA.domainEntityIds.size, pB.domainEntityIds.size);
        const sharedEntityRatio = Math.max(
          minEntKeys > 0 ? sharedEntKeyCount / minEntKeys : 0,
          minEntIds > 0 ? sharedEntIdCount / minEntIds : 0
        );
        const sameTopEntityNode = Boolean(pA.topEntityNodeId && pA.topEntityNodeId === pB.topEntityNodeId);
        const topEntNode = sameTopEntityNode ? nodeById.get(pA.topEntityNodeId) : null;
        const topEntNodeKey = topEntNode
          ? cleanDisplayName(topEntNode.meta?.entity_name || topEntNode.label).toLowerCase()
          : "";
        const entityTagOverlapB =
          pB.allTerms.size > 0
            ? sharedTermCount / pB.allTerms.size
            : pB.domainEntityIds.size > 0
              ? sharedEntIdCount / pB.domainEntityIds.size
              : 0;

        const aFactCnt = pA.activeFacts.length;
        const bFactCnt = pB.activeFacts.length;
        // Gate Rule (b) ratios strictly on bucket-specific domain terms so cross-cutting infra hubs
        // (e.g. DX4600, Antigravity) never cause unrelated projects (Codex, Hermes, GPT, Gemini) to merge
        let aInBRatio = 0;
        if (bFactCnt > 0) {
          for (const tk of pA.top2TermKeys) {
            if (!isBucketSpecificTerm(tk)) continue;
            const ratio = (pB.activeFactTermCounts.get(tk) || 0) / bFactCnt;
            if (ratio > aInBRatio) aInBRatio = ratio;
          }
        }
        const bInARatio =
          pB.topTermKey && aFactCnt > 0 && isBucketSpecificTerm(pB.topTermKey)
            ? (pA.activeFactTermCounts.get(pB.topTermKey) || 0) / aFactCnt
            : 0;
        const sameDominantHub =
          sameTopEntityNode &&
          Boolean(topEntNodeKey) &&
          !TOPIC_STOPWORDS.has(topEntNodeKey) &&
          (sigBucketDf.get(topEntNodeKey) || 0) <= 3 &&
          aFactCnt > 0 &&
          bFactCnt > 0 &&
          (pA.activeFactTermCounts.get(topEntNodeKey) || 0) / aFactCnt >= 0.55 &&
          (pB.activeFactTermCounts.get(topEntNodeKey) || 0) / bFactCnt >= 0.55;

        // Same-source umbrella re-coalescence: if purity fission split two facets of one semantic topic
        // (e.g. WDC & InSituAVE sharing 硕士论文, or win-pc & Blender sharing 3D Blocking), re-unify them
        // into one parent nebula with [A, B] preserved as subClusters when they share a bucket-specific domain term
        let sameSourceUmbrellaCov = 0;
        if (sameSourceTopic && aFactCnt > 0 && bFactCnt > 0) {
          for (const tk of pB.allTerms) {
            if (!pA.allTerms.has(tk) || !isBucketSpecificTerm(tk)) continue;
            const covA = (pA.activeFactTermCounts.get(tk) || 0) / aFactCnt;
            const covB = (pB.activeFactTermCounts.get(tk) || 0) / bFactCnt;
            const inBothTop4 = pA.prelimTermKeys.has(tk) && pB.prelimTermKeys.has(tk);
            if ((covA >= 0.15 && covB >= 0.15) || inBothTop4) {
              const scoreCov = Math.max(Math.min(covA, covB), inBothTop4 ? 0.15 : 0);
              if (scoreCov > sameSourceUmbrellaCov) sameSourceUmbrellaCov = scoreCov;
            }
          }
        }

        let mergeScore = -1;
        // (a) Identical Top-1 Term or Same Dominant Split-Hub Entity
        if (
          ((pA.topTermKey && pA.topTermKey === pB.topTermKey) || sameDominantHub) &&
          (sameSourceTopic || topicCosine >= 0.22 || sharedEntityRatio >= 0.10 || sameTopEntityNode)
        ) {
          mergeScore = 3.0 + topicCosine + sharedEntityRatio + (sameTopEntityNode ? 0.5 : 0);
        }
        // (d) Same-Source Umbrella Re-Coalescence (preserves split facets as subClusters)
        else if (sameSourceUmbrellaCov > 0) {
          mergeScore = 2.4 + sameSourceUmbrellaCov;
        }
        // (b) Subordinate Dataset / Component Absorption (bucket-specific terms + semantic affinity)
        else if (
          aFactCnt >= 15 &&
          bFactCnt > 0 &&
          bFactCnt <= aFactCnt * 0.72 &&
          ((aInBRatio >= 0.26 && (sameSourceTopic || topicCosine >= 0.30 || interAffinityNorm >= 0.32)) ||
            (bInARatio >= 0.20 && (topicCosine >= 0.35 || interAffinityNorm >= 0.35)))
        ) {
          mergeScore = 2.0 + Math.max(aInBRatio, bInARatio) + topicCosine * 0.5 + interAffinityNorm * 0.5;
        }
        // (c) Tiny Fragment Absorption
        else if (
          bFactCnt <= 2 &&
          pB.bucket.members.length <= 5 &&
          (entityTagOverlapB >= 0.35 || topicCosine >= 0.52)
        ) {
          mergeScore = 1.0 + entityTagOverlapB + topicCosine;
        }

        if (mergeScore > 0) {
          const better =
            !bestMerge ||
            mergeScore > bestMerge.score + 1e-9 ||
            (Math.abs(mergeScore - bestMerge.score) <= 1e-9 &&
              (compareId(pA.bucket.key, bestMerge.keyA) || compareId(pB.bucket.key, bestMerge.keyB)) < 0);
          if (better) {
            bestMerge = { idxA, idxB, score: mergeScore, keyA: pA.bucket.key, keyB: pB.bucket.key };
          }
        }
      }
    }

    if (!bestMerge) break;

    const bA = buckets[bestMerge.idxA];
    const bB = buckets[bestMerge.idxB];

    // Combine _topicCoord by member-weighted average (using core weight for Tier-1/Tier-2 stability)
    if (bA.coord && bB.coord) {
      const wA = coreMemberWeight(bA.members);
      const wB = coreMemberWeight(bB.members);
      bA.coord = [
        (bA.coord[0] * wA + bB.coord[0] * wB) / (wA + wB),
        (bA.coord[1] * wA + bB.coord[1] * wB) / (wA + wB),
      ];
    } else if (!bA.coord && bB.coord) {
      bA.coord = [bB.coord[0], bB.coord[1]];
    }

    for (const si of bB.sourceIndices) bA.sourceIndices.add(si);

    const existingMemberIds = new Set(bA.members.map((m) => m.id));
    for (const m of bB.members) {
      if (!existingMemberIds.has(m.id)) {
        bA.members.push(m);
        existingMemberIds.add(m.id);
      }
    }

    bA._rawSubBuckets = flattenRawSubBuckets(
      [...bA._rawSubBuckets, ...bB._rawSubBuckets],
      nodeToDomainEntities,
      nodeById,
      4
    );

    // Remap B.key -> A.key across nodeTopicKeyList (deduplicating order-preservingly)
    for (const [nid, list] of nodeTopicKeyList) {
      if (!list || !list.includes(bB.key)) continue;
      const mapped = [];
      for (const tk of list) {
        const nk = tk === bB.key ? bA.key : tk;
        if (!mapped.includes(nk)) mapped.push(nk);
      }
      nodeTopicKeyList.set(nid, mapped);
    }

    buckets.splice(bestMerge.idxB, 1);
  }

  return buckets;
}

/* ---------- Hierarchical Sub-Cluster Finalization (2-Level Zoom LOD) ---------- */

const SUB_CLUSTER_HUE_OFFSETS = [-16, 18, -32, 34];
const SUB_CLUSTER_FALLBACK_ROLES = ["核心脉络", "延伸分支", "专题子群", "次级星团"];

function buildNebulaSubClusters(neb, members, { coreIds, nodeToDomainEntities, eventToFacts, nodeById, effDegree }) {
  if (!Array.isArray(members) || members.length === 0) return [];

  const parentNameKeys = new Set();
  const rawParentName = String(neb.name || "").trim();
  const fullParentKey = normalizeSubClusterNameKey(rawParentName);
  if (fullParentKey) {
    parentNameKeys.add(fullParentKey);
    if (rawParentName.includes(" · ")) {
      const basePart = normalizeSubClusterNameKey(rawParentName.split(" · ")[0]);
      if (basePart) parentNameKeys.add(basePart);
    }
  }

  const placedById = new Map(members.map((m) => [m.id, m]));
  let subGroups = [];

  if (Array.isArray(neb._rawSubBuckets) && neb._rawSubBuckets.length >= 2) {
    const rawMatched = neb._rawSubBuckets.map((rb) => {
      const list = [];
      const seen = new Set();
      for (const m of rb.members || []) {
        const placed = placedById.get(m.id);
        if (placed && !seen.has(placed.id)) {
          seen.add(placed.id);
          list.push(placed);
        }
      }
      return { key: rb.key, members: list, seen };
    });

    const assignedIds = new Set();
    for (const g of rawMatched) {
      for (const id of g.seen) assignedIds.add(id);
    }

    const nonEmpty = rawMatched.filter((g) => g.members.length > 0);
    if (nonEmpty.length >= 2) {
      // Assign any placed members that drifted into this nebula to the nearest sub-group centroid
      const centroids = nonEmpty.map((g) => {
        let sx = 0;
        let sy = 0;
        let cnt = 0;
        for (const m of g.members) {
          if (Number.isFinite(m.homeX) && Number.isFinite(m.homeY)) {
            sx += m.homeX;
            sy += m.homeY;
            cnt += 1;
          }
        }
        return cnt > 0 ? [sx / cnt, sy / cnt] : [neb.x, neb.y];
      });

      for (const m of members) {
        if (assignedIds.has(m.id)) continue;
        let bestIdx = 0;
        let bestD = Infinity;
        if (Number.isFinite(m.homeX) && Number.isFinite(m.homeY)) {
          for (let i = 0; i < centroids.length; i += 1) {
            const d = Math.hypot(m.homeX - centroids[i][0], m.homeY - centroids[i][1]);
            if (d < bestD) {
              bestD = d;
              bestIdx = i;
            }
          }
        }
        nonEmpty[bestIdx].members.push(m);
        assignedIds.add(m.id);
      }

      // Fold any tiny fragment (< 3 active facts) that has zero distinguishing non-parent terms
      const kept = nonEmpty.map((g) => ({ key: g.key, members: g.members }));
      for (let idx = kept.length - 1; idx >= 0 && kept.length >= 2; idx -= 1) {
        const g = kept[idx];
        const af = countActiveFactsIn(g.members);
        if (af >= 3) continue;
        const terms = collectTermSetOfMembers(g.members, nodeToDomainEntities, nodeById);
        let hasDistinct = false;
        for (const tk of terms) {
          if (!parentNameKeys.has(normalizeSubClusterNameKey(tk))) {
            hasDistinct = true;
            break;
          }
        }
        if (!hasDistinct) {
          const [removed] = kept.splice(idx, 1);
          kept[0].members.push(...removed.members);
        }
      }
      subGroups = kept;
    }
  } else {
    // Large monolithic single-bucket nebula: discover 2..4 distinct secondary landmark sub-knots
    const activeFacts = members.filter((n) => n.kind === "fact" && n.is_active !== false && !n.superseded_by);
    if (activeFacts.length >= 24 && members.length >= 36) {
      const localEntities = members.filter((n) => n.kind === "entity" && !coreIds.has(n.id));
      const entFacts = new Map();
      const entNameKeyById = new Map();
      for (const e of localEntities) {
        const name = cleanDisplayName(e.meta?.entity_name || e.label);
        const lowerKey = name.toLowerCase();
        const normKey = normalizeSubClusterNameKey(name);
        if (!normKey || parentNameKeys.has(normKey) || TOPIC_STOPWORDS.has(lowerKey) || /\d{6}/.test(name)) continue;
        entNameKeyById.set(e.id, normKey);
      }
      for (const f of activeFacts) {
        const linked = nodeToDomainEntities.get(f.id);
        if (!linked) continue;
        for (const eid of linked) {
          if (entNameKeyById.has(eid)) addMapSet(entFacts, eid, f.id);
        }
      }

      const rankedSeeds = localEntities
        .filter((e) => (entFacts.get(e.id)?.size || 0) >= 4)
        .sort(
          (a, b) =>
            (entFacts.get(b.id)?.size || 0) - (entFacts.get(a.id)?.size || 0) ||
            effDegree(b) - effDegree(a) ||
            compareId(a.id, b.id)
        );

      const chosenSeeds = [];
      const chosenNameKeys = new Set();
      for (const cand of rankedSeeds) {
        const nk = entNameKeyById.get(cand.id);
        if (chosenNameKeys.has(nk)) continue;
        const setC = entFacts.get(cand.id);
        let tooClose = false;
        for (const prev of chosenSeeds) {
          const setP = entFacts.get(prev.id);
          let inter = 0;
          for (const fid of setC) {
            if (setP.has(fid)) inter += 1;
          }
          const union = setC.size + setP.size - inter;
          if (union > 0 && inter / union >= 0.35) {
            tooClose = true;
            break;
          }
        }
        if (!tooClose) {
          chosenSeeds.push(cand);
          chosenNameKeys.add(nk);
          if (chosenSeeds.length >= 4) break;
        }
      }

      if (chosenSeeds.length >= 2) {
        const seedIdToSlot = new Map(chosenSeeds.map((e, i) => [e.id, i]));
        const seedKeyToSlot = new Map(chosenSeeds.map((e, i) => [entNameKeyById.get(e.id), i]));
        // Map whitespace-equivalent alias entity nodes (e.g. "B 站" -> "B站") onto the same seed slot
        for (const [eid, nk] of entNameKeyById) {
          if (!seedIdToSlot.has(eid) && seedKeyToSlot.has(nk)) {
            seedIdToSlot.set(eid, seedKeyToSlot.get(nk));
          }
        }
        const seedDeg = chosenSeeds.map((e) => entFacts.get(e.id)?.size || 1);
        const groups = chosenSeeds.map((e) => ({ key: e.id, members: [] }));
        const nodeSlot = new Map();

        const nearestSeedSlot = (n) => {
          if (!Number.isFinite(n.homeX) || !Number.isFinite(n.homeY)) return 0;
          let best = 0;
          let bestD = Infinity;
          for (let i = 0; i < chosenSeeds.length; i += 1) {
            const s = chosenSeeds[i];
            const d = Math.hypot(n.homeX - (s.homeX || 0), n.homeY - (s.homeY || 0));
            if (d < bestD) {
              bestD = d;
              best = i;
            }
          }
          return best;
        };

        // Assign seed entities first
        for (let i = 0; i < chosenSeeds.length; i += 1) {
          nodeSlot.set(chosenSeeds[i].id, i);
          groups[i].members.push(chosenSeeds[i]);
        }

        // Assign facts / notes / notebooks
        for (const n of members) {
          if (nodeSlot.has(n.id)) continue;
          if (n.kind !== "fact" && n.kind !== "note" && n.kind !== "notebook") continue;
          let pick = -1;
          let bestSpecificity = Infinity;
          const linked = nodeToDomainEntities.get(n.id);
          if (linked) {
            for (const eid of linked) {
              const sl = seedIdToSlot.get(eid);
              if (sl !== undefined && seedDeg[sl] < bestSpecificity) {
                bestSpecificity = seedDeg[sl];
                pick = sl;
              }
            }
          }
          if (pick === -1) {
            for (const rawTerm of [...(n.entities || []), ...(n.tags || [])]) {
              const tk = normalizeSubClusterNameKey(cleanDisplayName(rawTerm));
              const sl = seedKeyToSlot.get(tk);
              if (sl !== undefined && seedDeg[sl] < bestSpecificity) {
                bestSpecificity = seedDeg[sl];
                pick = sl;
              }
            }
          }
          if (pick === -1) pick = nearestSeedSlot(n);
          nodeSlot.set(n.id, pick);
          groups[pick].members.push(n);
        }

        // Assign remaining members (events, conversations, secondary entities, episodes)
        for (const n of members) {
          if (nodeSlot.has(n.id)) continue;
          let pick = -1;
          if (n.kind === "event") {
            const cited = eventToFacts.get(n.id);
            if (cited) {
              for (const fid of cited) {
                if (nodeSlot.has(fid)) {
                  pick = nodeSlot.get(fid);
                  break;
                }
              }
            }
          }
          if (pick === -1) pick = nearestSeedSlot(n);
          nodeSlot.set(n.id, pick);
          groups[pick].members.push(n);
        }

        // Prune undersized sub-knots (< 4 members or < 3 active facts)
        const surviving = [];
        const dropped = [];
        for (const g of groups) {
          if (g.members.length >= 4 && countActiveFactsIn(g.members) >= 3) surviving.push(g);
          else dropped.push(g);
        }
        if (surviving.length >= 2) {
          for (const dg of dropped) {
            for (const m of dg.members) {
              let best = 0;
              let bestD = Infinity;
              for (let i = 0; i < surviving.length; i += 1) {
                const ref = surviving[i].members[0];
                const d = Math.hypot((m.homeX || 0) - (ref.homeX || 0), (m.homeY || 0) - (ref.homeY || 0));
                if (d < bestD) {
                  bestD = d;
                  best = i;
                }
              }
              surviving[best].members.push(m);
            }
          }
          subGroups = surviving;
        }
      }
    }
  }

  if (subGroups.length < 2) return [];

  // Sort sub-groups deterministically (largest active-fact count first)
  subGroups.sort(
    (a, b) =>
      countActiveFactsIn(b.members) - countActiveFactsIn(a.members) ||
      b.members.length - a.members.length ||
      compareId(a.key, b.key)
  );

  // Local TF-IDF across sibling sub-groups inside this nebula
  const subDf = new Map();
  const perSubTables = new Array(subGroups.length);
  let subTotalDocs = 0;

  for (let i = 0; i < subGroups.length; i += 1) {
    const sg = subGroups[i];
    const activeFacts = sg.members.filter((n) => n.kind === "fact" && n.is_active !== false && !n.superseded_by);
    const docs =
      activeFacts.length > 0
        ? activeFacts
        : sg.members.filter((n) => n.kind === "fact" || n.kind === "entity" || n.kind === "note" || n.kind === "notebook");
    const table = new Map();
    perSubTables[i] = table;

    for (const doc of docs) {
      subTotalDocs += 1;
      const seenDocNormKeys = new Set();
      for (const [, item] of extractDocTerms(doc, nodeToDomainEntities, nodeById)) {
        const normKey = normalizeSubClusterNameKey(item.name);
        if (!normKey || seenDocNormKeys.has(normKey)) continue;
        seenDocNormKeys.add(normKey);
        let entry = table.get(normKey);
        if (!entry) {
          entry = { key: normKey, name: item.name, count: 0, isEntity: item.isEntity };
          table.set(normKey, entry);
        } else if (item.name.length < entry.name.length) {
          // Prefer compact display form (e.g. "B站" over "B 站")
          entry.name = item.name;
        }
        entry.count += 1;
        if (item.isEntity) entry.isEntity = true;
        subDf.set(normKey, (subDf.get(normKey) || 0) + 1);
      }
    }
  }

  const rankedPerSub = perSubTables.map((table) => {
    const entries = [...table.values()];
    const score = (t) =>
      t.count *
      Math.log(1 + Math.max(1, subTotalDocs) / Math.max(1, subDf.get(t.key) || 1)) *
      (t.isEntity ? 1.2 : 1.0);
    entries.sort((a, b) => score(b) - score(a) || compareId(a.key, b.key));
    return entries;
  });

  const distLists = rankedPerSub.map((entries) => entries.filter((t) => !parentNameKeys.has(t.key)));
  const distFreq = new Map();
  for (const list of distLists) {
    for (const t of list.slice(0, 6)) {
      distFreq.set(t.key, (distFreq.get(t.key) || 0) + 1);
    }
  }

  const usedNames = new Set(parentNameKeys);
  const pickedNames = new Array(subGroups.length).fill(null);

  // Pass 1: unique top distinguishing local term
  for (let i = 0; i < subGroups.length; i += 1) {
    const pick = distLists[i].find((t) => distFreq.get(t.key) === 1 && !usedNames.has(t.key));
    if (pick) {
      pickedNames[i] = pick.name;
      usedNames.add(pick.key);
    }
  }
  // Pass 2: any unused distinguishing local term
  for (let i = 0; i < subGroups.length; i += 1) {
    if (pickedNames[i]) continue;
    const pick = distLists[i].find((t) => !usedNames.has(t.key));
    if (pick) {
      pickedNames[i] = pick.name;
      usedNames.add(pick.key);
    }
  }
  // Pass 3: scan any non-parent entity label or tag across all sub-group members
  for (let i = 0; i < subGroups.length; i += 1) {
    if (pickedNames[i]) continue;
    for (const m of subGroups[i].members) {
      const rawCandidates =
        m.kind === "entity"
          ? [m.meta?.entity_name || m.label]
          : [...(m.entities || []), ...(m.tags || [])];
      for (const raw of rawCandidates) {
        const name = cleanDisplayName(raw);
        const lowerKey = name.toLowerCase();
        const normKey = normalizeSubClusterNameKey(name);
        if (!name || !normKey || name.length > 24 || /\d{6}/.test(name) || TOPIC_STOPWORDS.has(lowerKey) || usedNames.has(normKey)) {
          continue;
        }
        pickedNames[i] = name;
        usedNames.add(normKey);
        break;
      }
      if (pickedNames[i]) break;
    }
  }
  // Pass 4: guaranteed non-numbered, non-parent fallback role label
  for (let i = 0; i < subGroups.length; i += 1) {
    if (pickedNames[i]) continue;
    const role =
      SUB_CLUSTER_FALLBACK_ROLES.find((r) => !usedNames.has(normalizeSubClusterNameKey(r))) ||
      SUB_CLUSTER_FALLBACK_ROLES[i % SUB_CLUSTER_FALLBACK_ROLES.length];
    pickedNames[i] = role;
    usedNames.add(normalizeSubClusterNameKey(role));
  }

  const maxSubRx = Math.max(95, neb.rx * 0.72);
  const maxSubRy = Math.max(75, neb.ry * 0.85);
  const subClusters = [];

  for (let slot = 0; slot < subGroups.length; slot += 1) {
    const subMembers = subGroups[slot].members;
    const subKey = `${neb.key}:sub${slot}`;
    const subName = pickedNames[slot];

    const termNames = [];
    const seenTermKeys = new Set();
    const pushTermName = (nm) => {
      const k = normalizeSubClusterNameKey(nm);
      if (!k || seenTermKeys.has(k) || termNames.length >= 3) return;
      seenTermKeys.add(k);
      termNames.push(nm);
    };
    pushTermName(subName);
    for (const t of distLists[slot]) pushTermName(t.name);
    for (const t of rankedPerSub[slot]) pushTermName(t.name);

    // Core-weighted centroid of placed members
    let sumX = 0;
    let sumY = 0;
    let sumW = 0;
    for (const m of subMembers) {
      if (!Number.isFinite(m.homeX) || !Number.isFinite(m.homeY)) continue;
      const w = m.galaxyRole === "sun" ? 2.4 : m.galaxyRole === "planet" ? 1.4 : 0.25;
      sumX += m.homeX * w;
      sumY += m.homeY * w;
      sumW += w;
    }
    const sx = sumW > 0 ? sumX / sumW : neb.x;
    const sy = sumW > 0 ? sumY / sumW : neb.y;

    let varX = 0;
    let varY = 0;
    let maxDx = 0;
    let maxDy = 0;
    let validCnt = 0;
    for (const m of subMembers) {
      if (!Number.isFinite(m.homeX) || !Number.isFinite(m.homeY)) continue;
      const dx = Math.abs(m.homeX - sx);
      const dy = Math.abs(m.homeY - sy);
      varX += dx * dx;
      varY += dy * dy;
      if (dx > maxDx) maxDx = dx;
      if (dy > maxDy) maxDy = dy;
      validCnt += 1;
    }
    const stdX = validCnt > 0 ? Math.sqrt(varX / validCnt) : 60;
    const stdY = validCnt > 0 ? Math.sqrt(varY / validCnt) : 50;
    const rx = Math.round(clamp(Math.max(stdX * 1.55 + 42, maxDx * 0.85 + 24), 95, maxSubRx));
    const ry = Math.round(clamp(Math.max(stdY * 1.55 + 34, maxDy * 0.85 + 20), 75, maxSubRy));
    const hueOffset = SUB_CLUSTER_HUE_OFFSETS[slot % SUB_CLUSTER_HUE_OFFSETS.length];
    const hue = Math.round((((neb.hue + hueOffset) % 360) + 360) % 360);

    const memberIds = new Set();
    for (const m of subMembers) {
      memberIds.add(m.id);
      m.nebulaSubTopic = subKey;
    }

    subClusters.push({
      key: subKey,
      parentKey: neb.key,
      parentName: neb.name,
      slot,
      name: subName,
      terms: termNames,
      hue,
      x: sx,
      y: sy,
      rx,
      ry,
      count: subMembers.length,
      memberIds,
      members: subMembers,
    });
  }

  return subClusters;
}

function buildInterTopicAffinity(nebulae, topicKeyToLocal, nodeTopicKeyList, entityToFacts, structuralEdges, nodeById, topicMap) {
  const m = nebulae.length;
  const mat = Array.from({ length: m }, () => new Float64Array(m));

  const addSym = (i, j, w) => {
    if (i === j || i < 0 || j < 0 || i >= m || j >= m || !Number.isFinite(w) || w <= 0) return;
    mat[i][j] += w;
    mat[j][i] += w;
  };

  // (0) Optional backend topic_affinity cosine matrix if provided
  if (Array.isArray(topicMap?.topic_affinity)) {
    for (let i = 0; i < m; i += 1) {
      const si = nebulae[i]._sourceIndex;
      const row = Number.isInteger(si) ? topicMap.topic_affinity[si] : null;
      if (!Array.isArray(row)) continue;
      for (let j = i + 1; j < m; j += 1) {
        const sj = nebulae[j]._sourceIndex;
        if (!Number.isInteger(sj)) continue;
        if (si === sj) {
          // Split sibling nebulae from the same original bucket get mild neighbor affinity
          addSym(i, j, 0.28 * 4.0);
          continue;
        }
        const val = Number(row[sj]);
        if (Number.isFinite(val) && val > 0) {
          addSym(i, j, val * 4.0);
        }
      }
    }
  }

  // (i) by_node primary + secondary topic co-occurrences
  for (const [nid, list] of nodeTopicKeyList) {
    if (!list || list.length < 2) continue;
    const node = nodeById.get(nid);
    const w = node?.kind === "fact" || node?.kind === "entity" ? 2.2 : 1.1;
    const localSet = [];
    for (const tKey of list) {
      const li = topicKeyToLocal.get(tKey);
      if (li !== undefined && !localSet.includes(li)) localSet.push(li);
    }
    for (let a = 0; a < localSet.length; a += 1) {
      for (let b = a + 1; b < localSet.length; b += 1) {
        addSym(localSet[a], localSet[b], w);
      }
    }
  }

  // (ii) shared non-core entity counts across topics
  for (const [, factIds] of entityToFacts) {
    if (factIds.size < 2) continue;
    const topicCounts = new Map();
    let total = 0;
    for (const fid of factIds) {
      const list = nodeTopicKeyList.get(fid);
      if (!list || list.length === 0) continue;
      const li = topicKeyToLocal.get(list[0]);
      if (li === undefined) continue;
      topicCounts.set(li, (topicCounts.get(li) || 0) + 1);
      total += 1;
    }
    if (topicCounts.size < 2) continue;
    const entries = [...topicCounts.entries()];
    const denom = Math.sqrt(Math.max(1, total));
    for (let a = 0; a < entries.length; a += 1) {
      for (let b = a + 1; b < entries.length; b += 1) {
        const [li, ci] = entries[a];
        const [lj, cj] = entries[b];
        addSym(li, lj, (3.2 * Math.min(ci, cj)) / denom);
      }
    }
  }

  // (iii) cross-topic evidence / fact_link / supersedes counts
  for (const e of structuralEdges) {
    if (e.kind !== "evidence" && e.kind !== "fact_link" && e.kind !== "supersedes") continue;
    const [srcId, dstId] = resolveEdgeEndpointIds(e);
    const listA = nodeTopicKeyList.get(srcId);
    const listB = nodeTopicKeyList.get(dstId);
    if (!listA?.length || !listB?.length) continue;
    const li = topicKeyToLocal.get(listA[0]);
    const lj = topicKeyToLocal.get(listB[0]);
    if (li === undefined || lj === undefined || li === lj) continue;
    const w = e.kind === "evidence" ? 1.5 : 2.5;
    addSym(li, lj, w);
  }

  // Normalized affinity matrix in [0, 1] relative to max entry
  const norm = Array.from({ length: m }, () => new Float64Array(m));
  let maxVal = 0;
  for (let i = 0; i < m; i += 1) {
    for (let j = i + 1; j < m; j += 1) {
      const sizeNorm = Math.sqrt(Math.max(1, nebulae[i].members.length * nebulae[j].members.length));
      const v = mat[i][j] + (1.5 * mat[i][j]) / Math.sqrt(sizeNorm);
      norm[i][j] = v;
      norm[j][i] = v;
      if (v > maxVal) maxVal = v;
    }
  }
  if (maxVal > 0) {
    for (let i = 0; i < m; i += 1) {
      for (let j = 0; j < m; j += 1) {
        norm[i][j] /= maxVal;
      }
    }
  }
  return { raw: mat, norm };
}

function seriateTopicsCircular(nebulae, affinity) {
  const m = nebulae.length;
  if (m <= 2) return nebulae.map((_, i) => i);

  // Pick initial strongest-affinity pair (tie-break by cluster size then index)
  let bestI = 0;
  let bestJ = 1;
  let bestW = -1;
  for (let i = 0; i < m; i += 1) {
    for (let j = i + 1; j < m; j += 1) {
      const w = affinity[i][j];
      const tie =
        Math.abs(w - bestW) <= 1e-9 &&
        nebulae[i].members.length + nebulae[j].members.length >
          nebulae[bestI].members.length + nebulae[bestJ].members.length;
      if (w > bestW + 1e-9 || tie) {
        bestW = w;
        bestI = i;
        bestJ = j;
      }
    }
  }

  const order = [bestI, bestJ];
  const used = new Set(order);

  // Double-ended greedy maximum-affinity extension
  while (order.length < m) {
    const head = order[0];
    const tail = order[order.length - 1];
    let bestCand = -1;
    let bestSide = "tail";
    let bestScore = -1;

    for (let c = 0; c < m; c += 1) {
      if (used.has(c)) continue;
      const sh = affinity[head][c];
      const st = affinity[tail][c];
      if (sh > bestScore + 1e-9) {
        bestScore = sh;
        bestCand = c;
        bestSide = "head";
      }
      if (st > bestScore + 1e-9) {
        bestScore = st;
        bestCand = c;
        bestSide = "tail";
      }
      if (bestCand === -1) {
        bestCand = c;
        bestScore = Math.max(sh, st);
        bestSide = sh > st ? "head" : "tail";
      }
    }

    if (bestSide === "head") order.unshift(bestCand);
    else order.push(bestCand);
    used.add(bestCand);
  }

  // Deterministic circular 2-opt refinement (maximizes total adjacent affinity on ring)
  const ringScore = (arr) => {
    let s = 0;
    for (let i = 0; i < arr.length; i += 1) {
      s += affinity[arr[i]][arr[(i + 1) % arr.length]];
    }
    return s;
  };

  let curScore = ringScore(order);
  for (let pass = 0; pass < 12; pass += 1) {
    let improved = false;
    for (let i = 0; i < m - 1; i += 1) {
      for (let j = i + 2; j < m; j += 1) {
        if (i === 0 && j === m - 1) continue;
        const candidate = order.slice();
        let l = i + 1;
        let r = j;
        while (l < r) {
          const tmp = candidate[l];
          candidate[l] = candidate[r];
          candidate[r] = tmp;
          l += 1;
          r -= 1;
        }
        const sc = ringScore(candidate);
        if (sc > curScore + 1e-9) {
          for (let k = 0; k < m; k += 1) order[k] = candidate[k];
          curScore = sc;
          improved = true;
        }
      }
    }
    if (!improved) break;
  }

  return order;
}

/* ---------- Curved Spiral-Arm Spine Geometry & Capsule Clearance ---------- */

function buildNebulaSpineGeom(cx, cy, estRadius, key, hasSpur) {
  const seedKey = String(key ?? "t0");
  const seedA = hashString(`${seedKey}:len`);
  const seedB = hashString(`${seedKey}:wid`);
  const seedC = hashString(`${seedKey}:bend`);
  const seedP = hashString(`${seedKey}:pitch`);
  const seedJ = hashString(`${seedKey}:jit`);

  const spineHalfLen = clamp(estRadius * (1.24 + 0.32 * seedA), 180, 520);
  const aspectTarget = 2.15 + 0.65 * seedB; // [2.15, 2.80]
  const crossWidth = clamp(spineHalfLen / aspectTarget, 78, 208);
  const bend = (0.16 + 0.16 * seedC) * spineHalfLen;

  const radialAng = Math.atan2(cy || 0, cx || 1);
  const pitch = 0.22 + 0.24 * seedP; // [0.22, 0.46]
  const inclJitter = (seedJ - 0.5) * 0.52; // [-0.26, +0.26]
  const rot = radialAng + Math.PI * 0.5 - pitch + inclJitter;

  const tx = Math.cos(rot);
  const ty = Math.sin(rot);
  let nx = -ty;
  let ny = tx;
  // Orient normal inward toward (0, 0) so the curved spine arches concavely around the binary core
  if (nx * -cx + ny * -cy < 0) {
    nx = -nx;
    ny = -ny;
  }

  const twoThirdsBend = (2 / 3) * bend;
  const fourThirdsBend = (4 / 3) * bend;
  const p0 = [cx - spineHalfLen * tx + twoThirdsBend * nx, cy - spineHalfLen * ty + twoThirdsBend * ny];
  const p1 = [cx - fourThirdsBend * nx, cy - fourThirdsBend * ny];
  const p2 = [cx + spineHalfLen * tx + twoThirdsBend * nx, cy + spineHalfLen * ty + twoThirdsBend * ny];

  const geom = {
    cx,
    cy,
    rot,
    spineHalfLen,
    crossWidth,
    bend,
    tx,
    ty,
    nx,
    ny,
    p0,
    p1,
    p2,
    spur: null,
  };

  if (hasSpur) {
    const dirSign = hashString(`${seedKey}:sdir`) < 0.5 ? -1 : 1;
    const sRoot = dirSign * (0.14 + 0.28 * hashString(`${seedKey}:sroot`));
    const rootPt = evalSpinePoint(geom, sRoot);
    const forkAngle = 0.44 + 0.30 * hashString(`${seedKey}:sang`);
    // Branch outward away from (0, 0) along -rootPt.n so spurs break bilateral symmetry without dipping toward core
    const cosF = Math.cos(forkAngle);
    const sinF = Math.sin(forkAngle);
    const baseTx = rootPt.tx * dirSign;
    const baseTy = rootPt.ty * dirSign;
    const stx = baseTx * cosF - rootPt.nx * sinF;
    const sty = baseTy * cosF - rootPt.ny * sinF;
    const sNorm = Math.hypot(stx, sty) || 1;
    const utx = stx / sNorm;
    const uty = sty / sNorm;
    let snx = -uty;
    let sny = utx;
    if (snx * nx + sny * ny < 0) {
      snx = -snx;
      sny = -sny;
    }
    const spurLen = spineHalfLen * (0.44 + 0.20 * hashString(`${seedKey}:slen`));
    const spurWidth = crossWidth * 0.62;
    const spurBend = 0.14 * spurLen;
    const sp0 = [rootPt.x, rootPt.y];
    const sp1 = [
      rootPt.x + utx * spurLen * 0.52 - snx * spurBend,
      rootPt.y + uty * spurLen * 0.52 - sny * spurBend,
    ];
    const sp2 = [
      rootPt.x + utx * spurLen + snx * spurBend * 0.35,
      rootPt.y + uty * spurLen + sny * spurBend * 0.35,
    ];
    geom.spur = {
      sRoot,
      len: spurLen,
      width: spurWidth,
      rot: Math.atan2(uty, utx),
      tx: utx,
      ty: uty,
      nx: snx,
      ny: sny,
      p0: sp0,
      p1: sp1,
      p2: sp2,
    };
  }

  return geom;
}

function evalSpinePoint(geom, s) {
  const absS = Math.abs(s);
  let quad;
  let dQuad;
  if (absS <= 1) {
    quad = s * s - 1 / 3;
    dQuad = 2 * s;
  } else {
    // C1-continuous damped curvature extension along galactic differential rotation for tidal stream tails
    const ex = absS - 1;
    const denom = 1 + 1.15 * ex;
    quad = 2 / 3 + (2 * ex) / denom;
    dQuad = (s < 0 ? -1 : 1) * (2 / (denom * denom));
  }

  const x = geom.cx + geom.spineHalfLen * s * geom.tx + geom.bend * quad * geom.nx;
  const y = geom.cy + geom.spineHalfLen * s * geom.ty + geom.bend * quad * geom.ny;

  const dtx = geom.spineHalfLen * geom.tx + geom.bend * dQuad * geom.nx;
  const dty = geom.spineHalfLen * geom.ty + geom.bend * dQuad * geom.ny;
  const tLen = Math.hypot(dtx, dty) || 1;
  const tx = dtx / tLen;
  const ty = dty / tLen;
  let nx = -ty;
  let ny = tx;
  if (nx * geom.nx + ny * geom.ny < 0) {
    nx = -nx;
    ny = -ny;
  }

  let width;
  if (absS <= 0.84) {
    width = geom.crossWidth * (1 - 0.48 * s * s);
  } else if (absS <= 1.0) {
    const baseW = geom.crossWidth * (1 - 0.48 * s * s);
    const tailFrac = (absS - 0.84) / 0.16;
    const tailW = geom.crossWidth * (0.48 - 0.10 * tailFrac);
    width = baseW * (1 - 0.35 * tailFrac) + tailW * (0.35 * tailFrac);
  } else {
    const tailFrac = clamp((absS - 0.84) / 0.61, 0, 1);
    width = geom.crossWidth * (0.48 - 0.26 * tailFrac); // tapers smoothly into [0.22..0.48] * crossWidth
  }

  return { x, y, tx, ty, nx, ny, width };
}

function evalSpurPoint(spur, u) {
  const uc = clamp(u, 0, 1.25);
  const om = 1 - uc;
  const x = om * om * spur.p0[0] + 2 * om * uc * spur.p1[0] + uc * uc * spur.p2[0];
  const y = om * om * spur.p0[1] + 2 * om * uc * spur.p1[1] + uc * uc * spur.p2[1];
  const dtx = 2 * om * (spur.p1[0] - spur.p0[0]) + 2 * uc * (spur.p2[0] - spur.p1[0]);
  const dty = 2 * om * (spur.p1[1] - spur.p0[1]) + 2 * uc * (spur.p2[1] - spur.p1[1]);
  const tLen = Math.hypot(dtx, dty) || 1;
  const tx = dtx / tLen;
  const ty = dty / tLen;
  let nx = -ty;
  let ny = tx;
  if (nx * spur.nx + ny * spur.ny < 0) {
    nx = -nx;
    ny = -ny;
  }
  const width = spur.width * (1 - 0.42 * Math.min(1, uc * uc));
  return { x, y, tx, ty, nx, ny, width };
}

function projectOntoSpine(geom, x, y) {
  const dx = x - geom.cx;
  const dy = y - geom.cy;
  const u = dx * geom.tx + dy * geom.ty;
  let s = u / Math.max(1, geom.spineHalfLen);
  const sClamped = clamp(s, -1.55, 1.55);
  let pt = evalSpinePoint(geom, sClamped);
  const ex0 = x - pt.x;
  const ey0 = y - pt.y;
  const dAlong0 = ex0 * pt.tx + ey0 * pt.ty;
  const speed = Math.hypot(geom.spineHalfLen, geom.bend * 2 * clamp(sClamped, -1.1, 1.1));
  if (speed > 1e-4) {
    s = sClamped + dAlong0 / speed;
    pt = evalSpinePoint(geom, clamp(s, -1.65, 1.65));
  }
  const ex = x - pt.x;
  const ey = y - pt.y;
  const dPerp = ex * pt.nx + ey * pt.ny;
  return {
    s,
    dPerp,
    x: pt.x,
    y: pt.y,
    px: pt.x,
    py: pt.y,
    tx: pt.tx,
    ty: pt.ty,
    nx: pt.nx,
    ny: pt.ny,
    width: pt.width,
  };
}

function projectOntoSpur(spur, x, y) {
  const dx = x - spur.p0[0];
  const dy = y - spur.p0[1];
  const u = (dx * spur.tx + dy * spur.ty) / Math.max(1, spur.len);
  const pt = evalSpurPoint(spur, clamp(u, 0, 1.2));
  const ex = x - pt.x;
  const ey = y - pt.y;
  const dPerp = ex * pt.nx + ey * pt.ny;
  return { u, dPerp, x: pt.x, y: pt.y, px: pt.x, py: pt.y, tx: pt.tx, ty: pt.ty, nx: pt.nx, ny: pt.ny, width: pt.width };
}

const SPINE_CAPSULE_S = [-0.92, -0.46, 0, 0.46, 0.92];

function sampleSpineCapsules(geom) {
  const out = new Array(SPINE_CAPSULE_S.length);
  for (let k = 0; k < SPINE_CAPSULE_S.length; k += 1) {
    const s = SPINE_CAPSULE_S[k];
    const pt = evalSpinePoint(geom, s);
    out[k] = { x: pt.x, y: pt.y, r: geom.crossWidth * (1 - 0.34 * s * s) };
  }
  return out;
}

function positionNebulaCenters(nebulae, topicMap, affinityNorm, rNebula, baseAngle, minNebulaR = 500, coreScale = 1.0) {
  const m = nebulae.length;
  if (m === 0) return;

  // Drive estRadii primarily from coreCount (entity, fact, notebook, note, episode) so Tier-1 (core-only)
  // and Tier-2 (full with moons) place nebula centers consistently without jumping!
  const memberStats = nebulae.map((g) => {
    let coreCount = 0;
    let moonCount = 0;
    for (const n of g.members) {
      if (n.kind === "event" || n.kind === "conversation") moonCount += 1;
      else coreCount += 1;
    }
    const effCore = coreCount > 0 ? coreCount : Math.max(1, moonCount * 0.25);
    const hasSpur = coreCount >= 8 || g.members.length >= 16;
    return { coreCount, moonCount, effCore, hasSpur };
  });

  const estRadii = memberStats.map(({ effCore }) => clamp(142 + Math.sqrt(effCore) * 26, 155, 410));

  const dustLane = Math.round(175 * coreScale);
  const affinityPad = Math.round(68 * coreScale);
  const minTipR = Math.max(Math.round(380 * coreScale), minNebulaR - Math.round(95 * coreScale));

  const hasTopicCoords =
    Boolean(topicMap) &&
    nebulae.every((g) => {
      const c = g._topicCoord;
      return Array.isArray(c) && c.length >= 2 && Number.isFinite(c[0]) && Number.isFinite(c[1]);
    });

  const targetPos = nebulae.map(() => ({ x: 0, y: 0 }));

  if (hasTopicCoords) {
    const norms = nebulae.map((g) => {
      const [ux, uy] = g._topicCoord;
      return Math.hypot(ux, uy);
    });
    const maxU = Math.max(...norms, 1e-6);
    const outerTarget = Math.max(minNebulaR + 140, rNebula * 0.86);

    for (let i = 0; i < m; i += 1) {
      const [ux, uy] = nebulae[i]._topicCoord;
      const uNorm = norms[i];
      if (m === 1 || uNorm < 1e-6) {
        const ang = baseAngle + Math.PI * 0.5 + i * GOLDEN_ANGLE;
        const r = Math.max(minNebulaR + 20, (minNebulaR + outerTarget) * 0.5);
        nebulae[i].x = Math.cos(ang) * r;
        nebulae[i].y = Math.sin(ang) * r;
      } else {
        const uFrac = clamp((uNorm - 0.38) / Math.max(0.62, maxU - 0.38), 0, 1);
        const r = minNebulaR + uFrac * Math.max(120, outerTarget - minNebulaR);
        nebulae[i].x = (ux / uNorm) * r;
        nebulae[i].y = (uy / uNorm) * r;
      }
      targetPos[i].x = nebulae[i].x;
      targetPos[i].y = nebulae[i].y;
    }
  } else {
    // Live DX4600 v1 topic_map or fallback communities: circular seriation + organic multi-depth spiral arms
    const order = seriateTopicsCircular(nebulae, affinityNorm);
    const sizes = memberStats.map((s) => s.effCore);
    const minSize = Math.min(...sizes);
    const maxSize = Math.max(...sizes);

    const wedges = order.map((idx) => estRadii[idx] + Math.round(75 * coreScale));
    const totalWedge = wedges.reduce((s, w) => s + w, 0) || 1;
    let cursor = baseAngle + 0.35;
    const spiralMods = [0.84, 1.04, 1.22];

    for (let pos = 0; pos < m; pos += 1) {
      const idx = order[pos];
      const span = (wedges[pos] / totalWedge) * TAU;
      const ang = cursor + span * 0.5;
      cursor += span;

      const sizeFrac = maxSize > minSize ? (sizes[idx] - minSize) / (maxSize - minSize) : 0.5;
      const spiralMod = m >= 3 ? spiralMods[pos % 3] : 1.0;
      const baseR = minNebulaR + (0.28 + sizeFrac * 0.42) * Math.max(120, rNebula - minNebulaR);
      const r = Math.max(minNebulaR, baseR * spiralMod);
      nebulae[idx].x = Math.cos(ang) * r;
      nebulae[idx].y = Math.sin(ang) * r;
      targetPos[idx].x = nebulae[idx].x;
      targetPos[idx].y = nebulae[idx].y;
    }
  }

  // Build curved spines and run multi-point spine capsule clearance relaxation
  const geoms = new Array(m);
  const capsules = new Array(m);
  const refreshGeoms = () => {
    for (let i = 0; i < m; i += 1) {
      geoms[i] = buildNebulaSpineGeom(
        nebulae[i].x,
        nebulae[i].y,
        estRadii[i],
        nebulae[i].key,
        memberStats[i].hasSpur
      );
      capsules[i] = sampleSpineCapsules(geoms[i]);
    }
  };
  refreshGeoms();

  for (let iter = 0; iter < 95; iter += 1) {
    if (iter > 0 && iter % 4 === 0) refreshGeoms();
    const dxArr = new Float64Array(m);
    const dyArr = new Float64Array(m);

    for (let i = 0; i < m; i += 1) {
      const capsI = capsules[i];
      const gi = geoms[i];
      for (let j = i + 1; j < m; j += 1) {
        const capsJ = capsules[j];
        const gj = geoms[j];

        // Find maximum spine-to-spine capsule overlap (curved segment clearance)
        let worstPen = 0;
        let pushUx = 0;
        let pushUy = 0;
        let minSurfGap = Infinity;

        for (let a = 0; a < capsI.length; a += 1) {
          const ca = capsI[a];
          for (let b = 0; b < capsJ.length; b += 1) {
            const cb = capsJ[b];
            let dx = cb.x - ca.x;
            let dy = cb.y - ca.y;
            let d = Math.hypot(dx, dy);
            const req = ca.r + cb.r + dustLane;
            const gap = d - (ca.r + cb.r);
            if (gap < minSurfGap) minSurfGap = gap;
            const pen = req - d;
            if (pen > worstPen) {
              worstPen = pen;
              if (d < 1e-4) {
                const ang = (i * 1.6180339 + j * 0.731 + a * 0.37) * TAU;
                pushUx = Math.cos(ang);
                pushUy = Math.sin(ang);
              } else {
                pushUx = dx / d;
                pushUy = dy / d;
              }
            }
          }
        }

        if (worstPen > 0) {
          const push = worstPen * 0.42;
          dxArr[i] -= pushUx * push;
          dyArr[i] -= pushUy * push;
          dxArr[j] += pushUx * push;
          dyArr[j] += pushUy * push;
        } else if (!hasTopicCoords) {
          const aff = affinityNorm[i][j];
          let cdx = nebulae[j].x - nebulae[i].x;
          let cdy = nebulae[j].y - nebulae[i].y;
          const cdist = Math.hypot(cdx, cdy) || 1;
          const refSpan = gi.crossWidth + gj.crossWidth + dustLane;
          if (iter < 60 && aff > 0.05) {
            const desiredGap = dustLane + affinityPad;
            if (minSurfGap > desiredGap) {
              const pull = ((minSurfGap - desiredGap) * 0.085 * aff) / cdist;
              dxArr[i] += cdx * pull;
              dyArr[i] += cdy * pull;
              dxArr[j] -= cdx * pull;
              dyArr[j] -= cdy * pull;
            }
          } else if (iter < 55 && aff <= 0.02) {
            const orthoFloor = refSpan * 1.48;
            if (cdist < orthoFloor) {
              const push = ((orthoFloor - cdist) * 0.14) / cdist;
              dxArr[i] -= cdx * push;
              dyArr[i] -= cdy * push;
              dxArr[j] += cdx * push;
              dyArr[j] += cdy * push;
            }
          }
        }
      }
    }

    const loyalty = hasTopicCoords && iter < 50 ? 0.045 * (1 - iter / 50) : 0;
    for (let i = 0; i < m; i += 1) {
      nebulae[i].x += dxArr[i] + (targetPos[i].x - nebulae[i].x) * loyalty;
      nebulae[i].y += dyArr[i] + (targetPos[i].y - nebulae[i].y) * loyalty;

      const [px, py] = pushOutsideRadius(
        nebulae[i].x,
        nebulae[i].y,
        minNebulaR,
        baseAngle + (i * TAU) / Math.max(1, m)
      );
      nebulae[i].x = px;
      nebulae[i].y = py;

      // Also push outward if either curved spine tip dips inside minTipR
      const capsI = capsules[i];
      const dCx = nebulae[i].x - geoms[i].cx;
      const dCy = nebulae[i].y - geoms[i].cy;
      let maxInwardTipPen = 0;
      for (let k = 0; k < capsI.length; k += 1) {
        const tipR = Math.hypot(capsI[k].x + dCx, capsI[k].y + dCy);
        if (tipR < minTipR && minTipR - tipR > maxInwardTipPen) {
          maxInwardTipPen = minTipR - tipR;
        }
      }
      if (maxInwardTipPen > 0) {
        const curR = Math.hypot(nebulae[i].x, nebulae[i].y) || 1;
        const scale = (curR + maxInwardTipPen * 0.65) / curR;
        nebulae[i].x *= scale;
        nebulae[i].y *= scale;
      }
    }
  }

  refreshGeoms();
  for (let i = 0; i < m; i += 1) {
    const g = geoms[i];
    nebulae[i]._geom = g;
    nebulae[i].rot = g.rot;
    nebulae[i].spineLen = Math.round(g.spineHalfLen * 2);
    nebulae[i].crossWidth = Math.round(g.crossWidth);
    nebulae[i].spine = { p0: g.p0, p1: g.p1, p2: g.p2 };
    nebulae[i].spur = g.spur
      ? { p0: g.spur.p0, p1: g.spur.p1, p2: g.spur.p2, width: Math.round(g.spur.width), rot: g.spur.rot }
      : null;
    nebulae[i].rx = Math.round(g.spineHalfLen);
    nebulae[i].ry = Math.round(g.crossWidth);
  }
}

/**
 * Smooth spine-local Math.tanh halo damping (replaces circular clampToNebula):
 * zero sharp circular rim, naturally following the curved spiral-arm spine, tapering width w(s), and optional fork spur.
 */
function softDampToSpine(x, y, neb, allowTail = false) {
  const geom = neb?._geom;
  if (!geom) return [x, y];

  const proj = projectOntoSpine(geom, x, y);
  if (geom.spur) {
    const sp = projectOntoSpur(geom.spur, x, y);
    if (Math.abs(sp.dPerp) < Math.abs(proj.dPerp) && sp.u >= -0.04 && sp.u <= 1.28) {
      let u = sp.u;
      if (u > 1.02) {
        u = 1.02 + 0.16 * Math.tanh((u - 1.02) / 0.35);
      }
      const pt = evalSpurPoint(geom.spur, Math.max(0, u));
      const softW = pt.width * 0.92;
      const hardW = pt.width * 1.42;
      let dPerp = sp.dPerp;
      if (Math.abs(dPerp) > softW) {
        dPerp = Math.sign(dPerp) * (softW + (hardW - softW) * Math.tanh((Math.abs(dPerp) - softW) / Math.max(20, pt.width * 0.6)));
      }
      return [pt.x + pt.nx * dPerp, pt.y + pt.ny * dPerp];
    }
  }

  const softS = allowTail ? 1.42 : 1.02;
  const hardS = allowTail ? 1.47 : 1.18;
  let s = proj.s;
  let pt = proj;
  let sChanged = false;
  if (Math.abs(s) > softS) {
    s = Math.sign(s) * (softS + (hardS - softS) * Math.tanh((Math.abs(s) - softS) / 0.42));
    pt = evalSpinePoint(geom, s);
    sChanged = true;
  }

  const wLocal = pt.width;
  const softW = wLocal * 0.92;
  const hardW = wLocal * 1.42;
  let dPerp = proj.dPerp;
  if (Math.abs(dPerp) > softW) {
    dPerp = Math.sign(dPerp) * (softW + (hardW - softW) * Math.tanh((Math.abs(dPerp) - softW) / Math.max(22, wLocal * 0.62)));
    return [pt.x + pt.nx * dPerp, pt.y + pt.ny * dPerp];
  }
  if (sChanged) {
    return [pt.x + pt.nx * dPerp, pt.y + pt.ny * dPerp];
  }
  return [x, y];
}

/**
 * Deterministic curved tidal stream tail placement beyond the spine tips
 * (`s in [-1.42, -0.84]` and `[+0.84, +1.45]`) with narrowing cross-width (`0.22..0.48 * crossWidth`).
 */
function sampleTidalTailPoint(neb, id, minR) {
  const geom = neb?._geom;
  if (!geom) return pushOutsideRadius(neb.x, neb.y, minR, Math.atan2(neb.y || 1, neb.x || 1));

  const side = hashString(`${id}:tside`) < 0.5 ? -1 : 1;
  const uTail = hashString(`${id}:tu`);
  const s =
    side > 0
      ? 0.84 + (1.45 - 0.84) * Math.pow(uTail, 1.35)
      : -(0.84 + (1.42 - 0.84) * Math.pow(uTail, 1.35));

  const pt = evalSpinePoint(geom, s);
  const tailFrac = clamp((Math.abs(s) - 0.84) / 0.61, 0, 1);
  const tailWidth = geom.crossWidth * (0.48 - 0.26 * tailFrac);
  const uCross = hashString(`${id}:tc`);
  const crossSign = hashString(`${id}:tcs`) < 0.5 ? -1 : 1;
  const crossOff = crossSign * tailWidth * Math.pow(uCross, 1.65);

  const tx = pt.x + pt.nx * crossOff;
  const ty = pt.y + pt.ny * crossOff;
  return pushOutsideRadius(tx, ty, minR, Math.atan2(neb.y || 1, neb.x || 1));
}

/**
 * Pleiades core-dense / edge-feathered power-law sampler (`r = maxSpread * Math.pow(u, 1.95)`)
 * anchored to local sun knots & curved spine coordinates with tapering width `w(s) = crossWidth * (1 - 0.48 * s^2)`.
 */
function samplePleiadesPoint(neb, id, sunsInNeb, minR) {
  const geom = neb?._geom;
  if (!geom) return pushOutsideRadius(neb.x, neb.y, minR, Math.atan2(neb.y || 1, neb.x || 1));

  const uMode = hashString(`${id}:pm`);
  const uRad = hashString(`${id}:pr`);
  const uAng = hashString(`${id}:pa`);
  const uAlong = hashString(`${id}:ps`);

  let px;
  let py;

  if (Array.isArray(sunsInNeb) && sunsInNeb.length > 0 && uMode < 0.62) {
    // Anchor tightly around top degree-weighted Pleiades sun knots with power-law radial falloff
    const poolLen = Math.min(6, sunsInNeb.length);
    let totW = 0;
    for (let i = 0; i < poolLen; i += 1) totW += Math.max(1, (sunsInNeb[i].deg || 1) + 1.5);
    let pick = hashString(`${id}:psun`) * totW;
    let chosen = sunsInNeb[0];
    for (let i = 0; i < poolLen; i += 1) {
      pick -= Math.max(1, (sunsInNeb[i].deg || 1) + 1.5);
      if (pick <= 0) {
        chosen = sunsInNeb[i];
        break;
      }
    }
    const sp = projectOntoSpine(geom, chosen.x, chosen.y);
    const maxSpread = clamp(geom.crossWidth * 1.15, 72, 185);
    const r = maxSpread * Math.pow(uRad, 1.95);
    const ang = uAng * TAU;
    const dAlong = Math.cos(ang) * r * 1.36;
    const dCross = Math.sin(ang) * r * 0.72;
    px = chosen.x + sp.tx * dAlong + sp.nx * dCross;
    py = chosen.y + sp.ty * dAlong + sp.ny * dCross;
  } else if (geom.spur && uMode >= 0.86) {
    // Organic feathering along optional fork spur
    const uSpur = 0.08 + 0.90 * Math.pow(uAlong, 1.25);
    const sp = evalSpurPoint(geom.spur, uSpur);
    const cSign = hashString(`${id}:pcs`) < 0.5 ? -1 : 1;
    const crossOff = cSign * sp.width * 1.12 * Math.pow(uRad, 1.95);
    px = sp.x + sp.nx * crossOff;
    py = sp.y + sp.ny * crossOff;
  } else {
    // Curved spiral-arm spine coordinates with core-dense along-arm & cross-arm power-law concentration
    const sSign = hashString(`${id}:pss`) < 0.5 ? -1 : 1;
    const s = sSign * 0.94 * Math.pow(uAlong, 1.38);
    const pt = evalSpinePoint(geom, s);
    const cSign = hashString(`${id}:pcs`) < 0.5 ? -1 : 1;
    const crossOff = cSign * pt.width * 1.15 * Math.pow(uRad, 1.95);
    px = pt.x + pt.nx * crossOff;
    py = pt.y + pt.ny * crossOff;
  }

  [px, py] = softDampToSpine(px, py, neb, false);
  return pushOutsideRadius(px, py, minR, Math.atan2(neb.y || 1, neb.x || 1));
}

/**
 * Fit 4 to 6 irregular volumetric mist lobes along actual placed star sub-clusters,
 * curved spine segments, optional fork spur, and tidal tail roots.
 * Each lobe uses `{ dx, dy, rx, ry, rot, alpha, hueShift }` with `(dx, dy)` relative to `(neb.x, neb.y)`.
 */
function fitNebulaLobes(neb, members, geom) {
  if (!geom) return [];
  const key = String(neb.key || "t0");
  const round1 = (v) => Math.round(v * 10) / 10;
  const round3 = (v) => Math.round(v * 1000) / 1000;

  const makeBin = () => ({ sx: 0, sy: 0, sw: 0, cnt: 0, pts: [] });
  const binLead = makeBin(); // s in [-0.88, -0.26]
  const binCore = makeBin(); // s in [-0.34, +0.34]
  const binTrail = makeBin(); // s in [+0.26, +0.88]
  const binTailPos = makeBin(); // s > 0.72
  const binTailNeg = makeBin(); // s < -0.72
  const binSpur = makeBin();

  for (const n of members) {
    const x = n.homeX;
    const y = n.homeY;
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const w = n.galaxyRole === "sun" ? 2.4 : n.galaxyRole === "planet" ? 1.25 : 0.6;
    const proj = projectOntoSpine(geom, x, y);

    if (geom.spur) {
      const sp = projectOntoSpur(geom.spur, x, y);
      if (Math.abs(sp.dPerp) < Math.abs(proj.dPerp) * 0.85 && sp.u >= 0.08 && sp.u <= 1.15) {
        binSpur.sx += x * w;
        binSpur.sy += y * w;
        binSpur.sw += w;
        binSpur.cnt += 1;
        binSpur.pts.push([x, y]);
      }
    }

    const s = proj.s;
    if (s >= -0.34 && s <= 0.34) {
      binCore.sx += x * w;
      binCore.sy += y * w;
      binCore.sw += w;
      binCore.cnt += 1;
      binCore.pts.push([x, y]);
    }
    if (s >= -0.88 && s < -0.26) {
      binLead.sx += x * w;
      binLead.sy += y * w;
      binLead.sw += w;
      binLead.cnt += 1;
      binLead.pts.push([x, y]);
    }
    if (s > 0.26 && s <= 0.88) {
      binTrail.sx += x * w;
      binTrail.sy += y * w;
      binTrail.sw += w;
      binTrail.cnt += 1;
      binTrail.pts.push([x, y]);
    }
    if (s > 0.72) {
      binTailPos.sx += x * w;
      binTailPos.sy += y * w;
      binTailPos.sw += w;
      binTailPos.cnt += 1;
      binTailPos.pts.push([x, y]);
    } else if (s < -0.72) {
      binTailNeg.sx += x * w;
      binTailNeg.sy += y * w;
      binTailNeg.sw += w;
      binTailNeg.cnt += 1;
      binTailNeg.pts.push([x, y]);
    }
  }

  const buildLobe = (bin, anchorPt, baseRx, baseRy, alpha, hueShift, jitKey) => {
    const blend = bin.sw > 0 ? Math.min(0.72, bin.cnt / (bin.cnt + 4)) : 0;
    const meanX = bin.sw > 0 ? bin.sx / bin.sw : anchorPt.x;
    const meanY = bin.sw > 0 ? bin.sy / bin.sw : anchorPt.y;
    const wx = anchorPt.x * (1 - blend) + meanX * blend;
    const wy = anchorPt.y * (1 - blend) + meanY * blend;

    const ltx = anchorPt.tx;
    const lty = anchorPt.ty;
    const lnx = anchorPt.nx;
    const lny = anchorPt.ny;
    let rx = baseRx;
    let ry = baseRy;
    if (bin.pts.length >= 3) {
      let va = 0;
      let vc = 0;
      for (const [px, py] of bin.pts) {
        const ddx = px - wx;
        const ddy = py - wy;
        const a = ddx * ltx + ddy * lty;
        const c = ddx * lnx + ddy * lny;
        va += a * a;
        vc += c * c;
      }
      const stdA = Math.sqrt(va / bin.pts.length);
      const stdC = Math.sqrt(vc / bin.pts.length);
      rx = clamp(baseRx * 0.45 + (stdA * 1.48 + 48) * 0.55, baseRx * 0.65, baseRx * 1.38);
      ry = clamp(baseRy * 0.45 + (stdC * 1.42 + 38) * 0.55, baseRy * 0.65, baseRy * 1.35);
    }

    const rotJitter = (hashString(`${key}:${jitKey}`) - 0.5) * 0.24;
    const lobeRot = Math.atan2(lty, ltx) + rotJitter;
    return {
      dx: round1(wx - neb.x),
      dy: round1(wy - neb.y),
      rx: Math.round(Math.max(42, rx)),
      ry: Math.round(Math.max(32, ry)),
      rot: round3(lobeRot),
      alpha: round3(clamp(alpha, 0.28, 1.0)),
      hueShift: Math.round(hueShift),
    };
  };

  const lobes = [];
  const ptCore = evalSpinePoint(geom, (hashString(`${key}:lc`) - 0.5) * 0.14);
  const ptLead = evalSpinePoint(geom, -0.54 - 0.08 * hashString(`${key}:ll`));
  const ptTrail = evalSpinePoint(geom, 0.54 + 0.08 * hashString(`${key}:lt`));
  const ptTailPos = evalSpinePoint(geom, 0.96 + 0.08 * hashString(`${key}:ltp`));
  const ptTailNeg = evalSpinePoint(geom, -0.96 - 0.08 * hashString(`${key}:ltn`));

  // 1. Dense Pleiades Heart lobe
  lobes.push(
    buildLobe(
      binCore,
      ptCore,
      geom.spineHalfLen * 0.46,
      geom.crossWidth * 0.98,
      0.94,
      (hashString(`${key}:hc`) - 0.5) * 8,
      "rc"
    )
  );
  // 2. Leading spiral-arm segment lobe
  lobes.push(
    buildLobe(
      binLead,
      ptLead,
      geom.spineHalfLen * 0.44,
      ptLead.width * 0.94,
      0.78,
      -10 - hashString(`${key}:hl`) * 8,
      "rl"
    )
  );
  // 3. Trailing spiral-arm segment lobe
  lobes.push(
    buildLobe(
      binTrail,
      ptTrail,
      geom.spineHalfLen * 0.44,
      ptTrail.width * 0.94,
      0.78,
      10 + hashString(`${key}:ht`) * 10,
      "rt"
    )
  );
  // 4. Primary tidal tail root lobe
  const preferPosTail = binTailPos.cnt >= binTailNeg.cnt;
  lobes.push(
    buildLobe(
      preferPosTail ? binTailPos : binTailNeg,
      preferPosTail ? ptTailPos : ptTailNeg,
      geom.spineHalfLen * 0.34,
      geom.crossWidth * 0.46,
      0.48,
      preferPosTail ? 20 : -18,
      "rtp"
    )
  );
  // 5. Opposite tidal tail root lobe (for populated nebulae or when tail stars exist on both sides)
  if (members.length >= 12 || (preferPosTail ? binTailNeg.cnt > 0 : binTailPos.cnt > 0)) {
    lobes.push(
      buildLobe(
        preferPosTail ? binTailNeg : binTailPos,
        preferPosTail ? ptTailNeg : ptTailPos,
        geom.spineHalfLen * 0.32,
        geom.crossWidth * 0.44,
        0.44,
        preferPosTail ? -20 : 20,
        "rtn"
      )
    );
  }
  // 6. Optional fork spur mist lobe (breaks bilateral symmetry on larger nebulae)
  if (geom.spur && lobes.length < 6) {
    const ptSpur = evalSpurPoint(geom.spur, 0.54);
    lobes.push(
      buildLobe(
        binSpur,
        ptSpur,
        geom.spur.len * 0.54,
        geom.spur.width * 0.92,
        0.64,
        hashString(`${key}:hs`) < 0.5 ? 15 : -15,
        "rsp"
      )
    );
  }

  return lobes;
}

/* ---------- 2. Full 4-Zone Semantic Galaxy Seeding ---------- */

/**
 * Seed the 4-zone Semantic Galaxy & Binary Supermassive Black Hole layout.
 * Assigns layout properties on `nodes` with ZERO concentric type rings (`radialStrength = 0`).
 * Never mutates `topicMap` or `edges`.
 *
 * @param {Array<object>} nodes
 * @param {Array<object>} edges
 * @param {object|null} topicMap
 * @param {Map<string, object>} [previous]
 * @param {object} [options]
 */
function applyKnowledgeRingNodes(result, knowledgeNodes, knowledgeEdges, innerNodes, prevMap) {
  if (!Array.isArray(knowledgeNodes) || knowledgeNodes.length === 0) {
    result.knowledgeRing = null;
    return result;
  }
  const { positions, ringMeta } = layoutKnowledgeRing(
    knowledgeNodes,
    knowledgeEdges,
    result,
    { innerNodes }
  );
  for (const kn of knowledgeNodes) {
    const pos = positions.get(kn.id);
    kn.homeX = pos ? pos.x : 0;
    kn.homeY = pos ? pos.y : 0;
    kn.x = kn.homeX;
    kn.y = kn.homeY;
    kn.orbit = pos ? pos.radius : ringMeta.midR;
    kn.ringAngle = pos ? pos.angle : 0;
    kn.ringTrack = pos ? pos.track : "inner";
    kn.ringSectorLabel = pos ? pos.sectorLabel : "";
    kn.ringAccentHue = pos ? pos.accentHue : 40;
    kn.galaxyRole = "knowledge_ring";
    kn.nebulaTopic = null;
    kn.nebulaSubTopic = null;
    kn.anchorStrength = 0.24;
    kn.chargeScale = 0;
    kn.radialStrength = 0;
    if (!Number.isFinite(kn.vx)) kn.vx = 0;
    if (!Number.isFinite(kn.vy)) kn.vy = 0;
    const prev = prevMap.get(kn.id);
    if (prev?.pinnedPos === true) {
      if (Number.isFinite(prev.x)) kn.x = prev.x;
      if (Number.isFinite(prev.y)) kn.y = prev.y;
      kn.pinnedPos = true;
      kn.fx = Number.isFinite(prev.fx) ? prev.fx : kn.x;
      kn.fy = Number.isFinite(prev.fy) ? prev.fy : kn.y;
    }
  }
  result.knowledgeRing = ringMeta;
  return result;
}

export function seedSemanticGalaxy(rawNodes, rawEdges, topicMap, previous = new Map(), options = {}) {
  const prevMap = previous instanceof Map ? previous : new Map();
  const {
    innerNodes: nodes,
    knowledgeNodes,
    innerEdges: edges,
    knowledgeEdges,
  } = partitionKnowledgeGraph(rawNodes, rawEdges);
  const nodeCount = nodes.length;
  const scaleBasisCount = Math.max(nodeCount, Number(options?.expectedNodeCount) || 0);
  const coreScale = clamp(Math.pow(Math.max(1, scaleBasisCount) / 260, 0.30), 1.0, 2.05);
  const exclusionRadius = Number.isFinite(options.exclusionRadius)
    ? options.exclusionRadius
    : Math.round(220 * coreScale);
  const coronaInner = Number.isFinite(options.coronaInner)
    ? options.coronaInner
    : Math.round(240 * coreScale);
  const coronaOuter = Number.isFinite(options.coronaOuter)
    ? options.coronaOuter
    : Math.round(355 * coreScale);
  const baseAngle = Number.isFinite(options.baseAngle) ? options.baseAngle : -0.42;
  const omega = Number.isFinite(options.omega) ? options.omega : 0.048;

  if (nodes.length === 0) {
    const emptyResult = {
      chartRadius: 620,
      core: {
        boiserNode: null,
        hakimiNode: null,
        binaryRadius: 0,
        coreScale,
        exclusionRadius,
        coronaInner,
        coronaOuter,
        baseAngle,
        omega,
        currentAngle: baseAngle,
        coreIds: new Set(),
      },
      nebulae: [],
      nodeNebula: new Map(),
      entityAnchor: new Map(),
      knowledgeRing: null,
    };
    return applyKnowledgeRingNodes(emptyResult, knowledgeNodes, knowledgeEdges, nodes, prevMap);
  }

  const nodeById = new Map();
  for (const n of nodes) nodeById.set(n.id, n);

  // Step 1: Identify Binary Core (Zone A)
  const { boiserNode, hakimiNode, coreIds } = resolveBinaryCore(nodes);
  const binaryRadius = boiserNode && hakimiNode ? Math.round(68 * coreScale) : 0;

  // Step 2: Index structural edges (read-only)
  const structuralEdges = [];
  const structuralAdj = new Map();
  const allAdj = new Map();
  const nodeToDomainEntities = new Map();
  const nodeToCoreEntities = new Map();
  const entityToFacts = new Map();
  const entityToDomainNodes = new Map();
  const eventToFacts = new Map();
  const factToEvents = new Map();
  const episodeToEvents = new Map();
  const convToEvents = new Map();
  const eventToConv = new Map();
  const tagFactLinks = new Map();
  const eventSeqAdj = new Map();
  const selfToProjectionFacts = new Map();
  const lineageToZ2Facts = new Map();

  for (const e of Array.isArray(edges) ? edges : []) {
    if (!e || e.kind === "episode_thread") continue;
    const [srcId, dstId] = resolveEdgeEndpointIds(e);
    const src = nodeById.get(srcId);
    const dst = nodeById.get(dstId);
    if (!src || !dst || src === dst) continue;

    if (e.kind === "projection") {
      if (isSelfNode(src) && isZone2(dst) && dst.kind === "fact") {
        addMapSet(selfToProjectionFacts, srcId, dstId);
      } else if (isSelfNode(dst) && isZone2(src) && src.kind === "fact") {
        addMapSet(selfToProjectionFacts, dstId, srcId);
      }
    }
    if (e.xray_only) continue;

    structuralEdges.push(e);
    const fw = FISSION_EDGE_WEIGHTS[e.kind] || 0.6;
    let sa = structuralAdj.get(srcId);
    if (!sa) {
      sa = [];
      structuralAdj.set(srcId, sa);
    }
    sa.push(dstId, fw);
    let sb = structuralAdj.get(dstId);
    if (!sb) {
      sb = [];
      structuralAdj.set(dstId, sb);
    }
    sb.push(srcId, fw);
    addMapSet(allAdj, srcId, dstId);
    addMapSet(allAdj, dstId, srcId);

    // Entity connections (has_entity, tag_affinity, or primary display-layer core_affinity)
    if (
      e.kind === "has_entity" ||
      e.kind === "tag_affinity" ||
      (e.kind === "core_affinity" && e.meta?.salience === "primary")
    ) {
      let ent = null;
      let other = null;
      if (dst.kind === "entity" && src.kind !== "entity") {
        ent = dst;
        other = src;
      } else if (src.kind === "entity" && dst.kind !== "entity") {
        ent = src;
        other = dst;
      }
      if (ent && other) {
        if (coreIds.has(ent.id)) {
          addMapSet(nodeToCoreEntities, other.id, ent.id);
        } else {
          addMapSet(nodeToDomainEntities, other.id, ent.id);
          addMapSet(entityToDomainNodes, ent.id, other.id);
          if (other.kind === "fact") {
            addMapSet(entityToFacts, ent.id, other.id);
          }
        }
      } else if (e.kind === "tag_affinity") {
        if (dst.kind === "fact") addMapSet(tagFactLinks, srcId, dstId);
        if (src.kind === "fact") addMapSet(tagFactLinks, dstId, srcId);
      }
    }

    // Evidence connections (fact/episode <-> event)
    if (e.kind === "evidence") {
      if (src.kind === "fact" && dst.kind === "event") {
        addMapSet(eventToFacts, dstId, srcId);
        addMapSet(factToEvents, srcId, dstId);
      } else if (dst.kind === "fact" && src.kind === "event") {
        addMapSet(eventToFacts, srcId, dstId);
        addMapSet(factToEvents, dstId, srcId);
      } else if (src.kind === "episode" && dst.kind === "event") {
        addMapSet(episodeToEvents, srcId, dstId);
      } else if (dst.kind === "episode" && src.kind === "event") {
        addMapSet(episodeToEvents, dstId, srcId);
      }
    }

    // Conversation & sequential turn links
    if (e.kind === "conversation_start") {
      if (src.kind === "conversation" && dst.kind === "event") {
        addMapSet(convToEvents, srcId, dstId);
        eventToConv.set(dstId, srcId);
        addMapSet(eventSeqAdj, srcId, dstId);
        addMapSet(eventSeqAdj, dstId, srcId);
      } else if (dst.kind === "conversation" && src.kind === "event") {
        addMapSet(convToEvents, dstId, srcId);
        eventToConv.set(srcId, dstId);
        addMapSet(eventSeqAdj, srcId, dstId);
        addMapSet(eventSeqAdj, dstId, srcId);
      }
    } else if (e.kind === "next_turn" || e.kind === "reply_version" || e.kind === "followup") {
      addMapSet(eventSeqAdj, srcId, dstId);
      addMapSet(eventSeqAdj, dstId, srcId);
    }
  }

  // Also index conversation membership via meta.conversation_key & Zone-2 fact lineage IDs
  for (const n of nodes) {
    if (n.kind === "event" && n.meta?.conversation_key) {
      const cid = `conversation:${n.meta.conversation_key}`;
      if (nodeById.has(cid)) {
        addMapSet(convToEvents, cid, n.id);
        if (!eventToConv.has(n.id)) eventToConv.set(n.id, cid);
      }
    } else if (isZone2(n) && n.kind === "fact") {
      const lid = n.lineage_id || n.meta?.lineage_id;
      if (lid) addMapSet(lineageToZ2Facts, String(lid), n.id);
    }
  }

  const effDegree = (n) => Math.max(Number(n?.degree) || 0, allAdj.get(n?.id)?.size || 0);

  // Step 3: Partition into Zones A, B, C, Self, World (Z0), and Sessions (Z1)
  const selfNodes = [];
  const worldNodes = [];
  const sessionNodes = [];
  const coronaSet = new Set();
  const coronaNodes = [];
  const zoneCNodes = [];

  // Pass 1 for Zone B: notebooks without domain entity + facts connecting ONLY to coreIds
  for (const n of nodes) {
    if (coreIds.has(n.id)) continue;
    if (isSelfNode(n)) {
      selfNodes.push(n);
      continue;
    }
    if (isPublicExperienceNode(n)) {
      worldNodes.push(n);
      continue;
    }
    if (!isZone2(n)) {
      sessionNodes.push(n);
      continue;
    }
    const domainEnts = nodeToDomainEntities.get(n.id);
    const hasDomainEnt = Boolean(domainEnts && domainEnts.size > 0);
    const coreEnts = nodeToCoreEntities.get(n.id);
    const hasCoreEnt = Boolean(coreEnts && coreEnts.size > 0);

    if (n.kind === "notebook" && !hasDomainEnt) {
      coronaSet.add(n.id);
    } else if (n.kind === "fact" && !hasDomainEnt && hasCoreEnt) {
      coronaSet.add(n.id);
    }
  }

  // Pass 2 for Zone B: events/conversations with 0 domain entities that either touch coreIds
  // directly OR exclusively evidence corona facts
  for (const n of nodes) {
    if (coreIds.has(n.id) || !isZone2(n) || coronaSet.has(n.id)) continue;
    if (n.kind !== "event" && n.kind !== "conversation") continue;
    const hasDomainEnt = Boolean(nodeToDomainEntities.get(n.id)?.size);
    if (hasDomainEnt) continue;

    const hasCoreEnt = Boolean(nodeToCoreEntities.get(n.id)?.size);
    if (hasCoreEnt) {
      coronaSet.add(n.id);
      continue;
    }

    if (n.kind === "event") {
      const cited = eventToFacts.get(n.id);
      if (cited && cited.size > 0 && [...cited].every((fid) => coronaSet.has(fid))) {
        coronaSet.add(n.id);
      }
    }
  }

  // Pass 3 for Zone B: conversations whose turns are ALL in coronaSet
  for (const n of nodes) {
    if (n.kind !== "conversation" || coronaSet.has(n.id) || !isZone2(n)) continue;
    const evs = convToEvents.get(n.id);
    if (evs && evs.size > 0 && [...evs].every((eid) => coronaSet.has(eid))) {
      coronaSet.add(n.id);
    }
  }

  for (const n of nodes) {
    if (coreIds.has(n.id) || !isZone2(n)) continue;
    if (coronaSet.has(n.id)) coronaNodes.push(n);
    else zoneCNodes.push(n);
  }

  // ---------- Zone A: Binary Supermassive Black Hole Core ----------
  const cos0 = Math.cos(baseAngle);
  const sin0 = Math.sin(baseAngle);
  if (boiserNode) {
    const bx = binaryRadius === 0 ? 0 : -binaryRadius * cos0;
    const by = binaryRadius === 0 ? 0 : -binaryRadius * sin0;
    boiserNode.homeX = bx;
    boiserNode.homeY = by;
    boiserNode.x = bx;
    boiserNode.y = by;
    boiserNode.orbit = binaryRadius;
    boiserNode.galaxyRole = "core_boiser";
    boiserNode.nebulaTopic = null;
    boiserNode.nebulaSubTopic = null;
    boiserNode.chargeScale = 0;
    boiserNode.anchorStrength = 0;
    boiserNode.radialStrength = 0;
  }
  if (hakimiNode) {
    const hx = binaryRadius === 0 ? 0 : binaryRadius * cos0;
    const hy = binaryRadius === 0 ? 0 : binaryRadius * sin0;
    hakimiNode.homeX = hx;
    hakimiNode.homeY = hy;
    hakimiNode.x = hx;
    hakimiNode.y = hy;
    hakimiNode.orbit = binaryRadius;
    hakimiNode.galaxyRole = "core_hakimi";
    hakimiNode.nebulaTopic = null;
    hakimiNode.nebulaSubTopic = null;
    hakimiNode.chargeScale = 0;
    hakimiNode.anchorStrength = 0;
    hakimiNode.radialStrength = 0;
  }

  // ---------- Zone B: Inner Accretion Corona (r in [242, 345] * coreScale) ----------
  const CORONA_MIN_R = Math.max(
    Math.round(242 * coreScale),
    exclusionRadius + Math.round(22 * coreScale),
    coronaInner
  );
  const defaultCoronaMax = Math.round(345 * coreScale);
  const CORONA_MAX_R = Number.isFinite(options.coronaOuter)
    ? Math.max(CORONA_MIN_R + Math.round(20 * coreScale), coronaOuter - 5)
    : Math.max(CORONA_MIN_R + Math.round(40 * coreScale), Math.min(defaultCoronaMax, coronaOuter - 5));

  const coronaPrimary = coronaNodes.filter((n) => n.kind !== "event" || !eventToFacts.get(n.id)?.size);
  const coronaEvidence = coronaNodes.filter((n) => n.kind === "event" && eventToFacts.get(n.id)?.size > 0);

  const kindRankB = { notebook: 0, fact: 1, conversation: 2, event: 3 };
  coronaPrimary.sort(
    (a, b) =>
      (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0) ||
      (kindRankB[a.kind] ?? 9) - (kindRankB[b.kind] ?? 9) ||
      compareId(a.id, b.id)
  );

  const coronaPlacedAngle = new Map();
  const coronaPlacedR = new Map();
  const mPrimB = coronaPrimary.length;
  for (let i = 0; i < mPrimB; i += 1) {
    const n = coronaPrimary[i];
    const t = mPrimB <= 1 ? 0.42 : i / (mPrimB - 1);
    const r = CORONA_MIN_R + (CORONA_MAX_R - CORONA_MIN_R) * Math.sqrt(t);
    const angle = baseAngle + 0.85 + i * GOLDEN_ANGLE + (nodeSeed(n) - 0.5) * 0.14;
    n.homeX = Math.cos(angle) * r;
    n.homeY = Math.sin(angle) * r;
    n.x = n.homeX;
    n.y = n.homeY;
    n.orbit = r;
    n.galaxyRole = "corona";
    n.nebulaTopic = null;
    n.nebulaSubTopic = null;
    n.anchorStrength = 0.09;
    n.chargeScale = 0.65;
    n.radialStrength = 0;
    coronaPlacedAngle.set(n.id, angle);
    coronaPlacedR.set(n.id, r);
  }

  // Place corona evidence events near their corona parent fact while remaining inside [242, 345]
  const coronaFactSlots = new Map();
  coronaEvidence.sort((a, b) => compareId(a.id, b.id));
  for (let i = 0; i < coronaEvidence.length; i += 1) {
    const ev = coronaEvidence[i];
    const cited = [...(eventToFacts.get(ev.id) || [])].sort(compareId);
    const parentId = cited.find((fid) => coronaPlacedAngle.has(fid));
    let r;
    let angle;
    if (parentId) {
      const slot = coronaFactSlots.get(parentId) || 0;
      coronaFactSlots.set(parentId, slot + 1);
      const pAng = coronaPlacedAngle.get(parentId);
      const pR = coronaPlacedR.get(parentId);
      const sign = slot % 2 === 0 ? 1 : -1;
      angle = pAng + sign * (0.09 + 0.06 * Math.floor(slot / 2));
      const evStep = Math.round(22 * coreScale);
      const evBack = Math.round(18 * coreScale);
      const evThresh = Math.round(26 * coreScale);
      r = clamp(pR + (pR + evThresh <= CORONA_MAX_R ? evStep : -evBack), CORONA_MIN_R, CORONA_MAX_R);
    } else {
      const t = (i + 0.5) / Math.max(1, coronaEvidence.length);
      r = CORONA_MIN_R + (CORONA_MAX_R - CORONA_MIN_R) * Math.sqrt(t);
      angle = baseAngle - 0.5 + (mPrimB + i) * GOLDEN_ANGLE;
    }
    ev.homeX = Math.cos(angle) * r;
    ev.homeY = Math.sin(angle) * r;
    ev.x = ev.homeX;
    ev.y = ev.homeY;
    ev.orbit = r;
    ev.galaxyRole = "corona";
    ev.nebulaTopic = null;
    ev.nebulaSubTopic = null;
    ev.anchorStrength = 0.09;
    ev.chargeScale = 0.65;
    ev.radialStrength = 0;
  }

  // ---------- Zone C: Continuous Semantic Nebulae & Entity Solar Systems ----------
  const nodeNebula = new Map();
  const entityAnchor = new Map();
  const nebulae = [];
  const z2GeomByKey = new Map();
  const z2TopicCoordByKey = new Map();
  const z2MembersByKey = new Map();
  const z2EntityIdsByKey = new Map();
  const z2EntityTokensByKey = new Map();
  const z2SunsByKey = new Map();

  if (zoneCNodes.length > 0) {
    // C1a. Extract topic groups (from topicMap.by_node or deterministic label propagation)
    const hasBackendTopics =
      Boolean(topicMap?.by_node) &&
      Number.isInteger(topicMap.group_count) &&
      topicMap.group_count >= 1 &&
      topicMap.group_count <= 128;

    let nodeTopicList = new Map();
    let groupCount = 0;
    let usingBackendTopics = false;

    if (hasBackendTopics) {
      groupCount = topicMap.group_count;
      let assignedCount = 0;
      for (const n of zoneCNodes) {
        const raw = topicMap.by_node[n.id];
        if (Array.isArray(raw)) {
          const valid = [];
          for (const gIdx of raw) {
            if (Number.isInteger(gIdx) && gIdx >= 0 && gIdx < groupCount && !valid.includes(gIdx)) {
              valid.push(gIdx);
            }
          }
          if (valid.length > 0) {
            nodeTopicList.set(n.id, valid);
            assignedCount += 1;
          }
        }
      }

      if (assignedCount > 0) {
        usingBackendTopics = true;
        // Propagate topic vote to unassigned Zone C neighbors (2 passes)
        for (let pass = 0; pass < 2; pass += 1) {
          const newlyAssigned = [];
          for (const n of zoneCNodes) {
            if (nodeTopicList.has(n.id)) continue;
            const nbrs = allAdj.get(n.id);
            if (!nbrs) continue;
            const votes = new Map();
            for (const nid of nbrs) {
              if (coreIds.has(nid)) continue;
              const nl = nodeTopicList.get(nid);
              if (!nl || nl.length === 0) continue;
              votes.set(nl[0], (votes.get(nl[0]) || 0) + 2);
              if (nl.length > 1) votes.set(nl[1], (votes.get(nl[1]) || 0) + 1);
            }
            if (votes.size > 0) {
              const sorted = [...votes.entries()]
                .sort((a, b) => b[1] - a[1] || a[0] - b[0])
                .slice(0, 2)
                .map(([t]) => t);
              newlyAssigned.push([n.id, sorted]);
            }
          }
          for (const [id, list] of newlyAssigned) nodeTopicList.set(id, list);
        }
      }
    }

    if (!usingBackendTopics) {
      const fb = detectFallbackCommunities(zoneCNodes, structuralEdges, nodeById, coreIds, effDegree);
      groupCount = fb.groupCount;
      nodeTopicList = fb.nodeTopics;
    }

    // Collect populated topic groups
    const membersByTopic = new Map();
    for (const n of zoneCNodes) {
      const list = nodeTopicList.get(n.id);
      if (list && list.length > 0) {
        const primary = list[0];
        let arr = membersByTopic.get(primary);
        if (!arr) {
          arr = [];
          membersByTopic.set(primary, arr);
        }
        arr.push(n);
      }
    }

    // Assign any remaining isolated Zone C nodes deterministically into populated topic(s)
    const activeTopicIndices = [...membersByTopic.keys()].sort((a, b) => a - b);
    if (activeTopicIndices.length === 0) {
      activeTopicIndices.push(0);
      membersByTopic.set(0, []);
    }
    for (const n of zoneCNodes) {
      if (!nodeTopicList.has(n.id)) {
        const pickIdx =
          activeTopicIndices[Math.floor(nodeSeed(n) * activeTopicIndices.length) % activeTopicIndices.length];
        nodeTopicList.set(n.id, [pickIdx]);
        membersByTopic.get(pickIdx).push(n);
      }
    }

    // Convert numeric topic IDs to string nebula keys so purity fission can cleanly split mixed buckets
    const nodeTopicKeyList = new Map();
    for (const [nid, list] of nodeTopicList) {
      nodeTopicKeyList.set(nid, list.map((tIdx) => `t${tIdx}`));
    }

    const hasBackendTopicCoords =
      usingBackendTopics &&
      Array.isArray(topicMap?.topic_coords) &&
      topicMap.topic_coords.length === topicMap.group_count;
    const rawNodeCoords = usingBackendTopics && topicMap?.node_coords ? topicMap.node_coords : null;

    // C1a-bis. Mixed-Topic Sub-Community Purity Fission (works for both topicMap.by_node and fallback!)
    const fissionQueue = activeTopicIndices.map((tIdx) => {
      let coord = null;
      if (hasBackendTopicCoords) {
        const c = topicMap.topic_coords[tIdx];
        if (Array.isArray(c) && c.length >= 2 && Number.isFinite(c[0]) && Number.isFinite(c[1])) {
          coord = [c[0], c[1]];
        }
      }
      return {
        key: `t${tIdx}`,
        origIndex: tIdx,
        coord,
        members: membersByTopic.get(tIdx) || [],
        splitDepth: 0,
      };
    });

    const splitBuckets = [];
    const MAX_ACTIVE_TOPICS = 24;
    while (fissionQueue.length > 0) {
      const bucket = fissionQueue.shift();
      const totalActiveNow = splitBuckets.length + fissionQueue.length + 1;
      let split = null;
      if (totalActiveNow < MAX_ACTIVE_TOPICS && (bucket.splitDepth || 0) < 3) {
        split = trySplitMixedTopic(bucket, {
          coreIds,
          nodeToDomainEntities,
          structuralAdj,
          effDegree,
          rawNodeCoords,
        });
      }
      if (split) {
        const [bA, bB] = split;
        for (const n of bA.members) {
          const prev = nodeTopicKeyList.get(n.id) || [];
          const rest = prev.filter((k) => k !== bucket.key && k !== bA.key);
          nodeTopicKeyList.set(n.id, [bA.key, ...rest]);
        }
        for (const n of bB.members) {
          const prev = nodeTopicKeyList.get(n.id) || [];
          const rest = prev.filter((k) => k !== bucket.key && k !== bB.key);
          nodeTopicKeyList.set(n.id, [bB.key, ...rest]);
        }
        fissionQueue.unshift(bA, bB);
      } else {
        splitBuckets.push(bucket);
      }
    }

    // C1a-ter. Project-Anchor & Same-Hub Coalescence (preserving constituent raw sub-buckets for 2-level LOD)
    const finalBuckets = coalesceRelatedNebulae(splitBuckets, {
      coreIds,
      nodeTopicKeyList,
      nodeToDomainEntities,
      entityToFacts,
      structuralEdges,
      nodeById,
      topicMap: usingBackendTopics ? topicMap : null,
    });

    // Build stable nebula descriptors with unique keys & indices
    const usedIndices = new Set();
    let nextSynthIndex = activeTopicIndices.reduce((mx, v) => Math.max(mx, v), -1) + 1;
    const topicKeyToLocal = new Map();
    const nodeRawSubIdx = new Map();
    // A topic can split into several nebulae. The primary keeps the matched
    // atlas colour, while the extra regions use distinct unused swatches.
    const hues = usingBackendTopics ? options.topicHues : null;
    const extras = [48, 86, 316, 156];
    finalBuckets.forEach((b, slot) => {
      let idx = b.origIndex;
      if (usedIndices.has(idx)) {
        idx = nextSynthIndex;
        nextSynthIndex += 1;
      }
      usedIndices.add(idx);
      topicKeyToLocal.set(b.key, slot);
      const rawSubs = Array.isArray(b._rawSubBuckets) ? b._rawSubBuckets : [];
      if (rawSubs.length >= 2) {
        rawSubs.forEach((rb, subIdx) => {
          for (const m of rb.members || []) {
            if (!nodeRawSubIdx.has(m.id)) nodeRawSubIdx.set(m.id, subIdx);
          }
        });
      }
      const sourceTopics =
        b.sourceIndices instanceof Set && b.sourceIndices.size > 0
          ? [...b.sourceIndices].filter(Number.isInteger).sort((a, c) => a - c)
          : Number.isInteger(b.origIndex)
            ? [b.origIndex]
            : [];
      const primarySourceTopic = Number.isInteger(b.origIndex)
        ? b.origIndex
        : sourceTopics.length > 0
          ? sourceTopics[0]
          : null;
      nebulae.push({
        key: b.key,
        index: idx,
        slot,
        sourceTopic: primarySourceTopic,
        sourceTopics,
        sourceIndex: primarySourceTopic,
        _sourceIndex: b.origIndex,
        _topicCoord: b.coord,
        _rawSubBuckets: rawSubs,
        name: "",
        terms: [],
        hue: (idx === b.origIndex ? hues?.get(idx) : hues && extras.shift())
          ?? NEBULA_HUES[slot % NEBULA_HUES.length],
        x: 0,
        y: 0,
        rx: 180,
        ry: 180,
        count: 0,
        primaryEntities: [],
        subClusters: [],
        members: b.members,
      });
    });

    for (const n of zoneCNodes) n.nebulaSubTopic = null;

    // C1b. Compute clean TF-IDF titles
    computeNebulaTitles(nebulae, nodeToDomainEntities, nodeById);

    // C1c. Position nebula centers (via backend topic_coords or organic spiral-arm affinity seriation)
    const minNebulaR = coronaOuter + Math.round(260 * coreScale);
    const rNebula = clamp(minNebulaR + 380 + Math.sqrt(scaleBasisCount) * 34, 860, 3200);
    const { norm: affinityNorm } = buildInterTopicAffinity(
      nebulae,
      topicKeyToLocal,
      nodeTopicKeyList,
      entityToFacts,
      structuralEdges,
      nodeById,
      usingBackendTopics ? topicMap : null
    );
    positionNebulaCenters(
      nebulae,
      usingBackendTopics ? topicMap : null,
      affinityNorm,
      rNebula,
      baseAngle,
      minNebulaR,
      coreScale
    );

    const nebulaByKey = new Map(nebulae.map((g) => [g.key, g]));
    const initialEstRx = new Map(nebulae.map((g) => [g.key, g.rx]));

    // Project a node's semantic manifold coordinate into relaxed galaxy space
    const projectNodeSemanticPos = (node) => {
      const list = nodeTopicKeyList.get(node.id) || [nebulae[0].key];
      const g1 = nebulaByKey.get(list[0]) || nebulae[0];
      const g2 = list.length > 1 ? nebulaByKey.get(list[1]) : null;
      let cx = g2 ? g1.x * 0.72 + g2.x * 0.28 : g1.x;
      let cy = g2 ? g1.y * 0.72 + g2.y * 0.28 : g1.y;

      const nc = rawNodeCoords?.[node.id];
      if (Array.isArray(nc) && nc.length >= 2 && Number.isFinite(nc[0]) && Number.isFinite(nc[1])) {
        let dx = nc[0];
        let dy = nc[1];
        if (hasBackendTopicCoords) {
          const tc1 = g1._topicCoord;
          const tc2 = g2 ? g2._topicCoord : null;
          if (Array.isArray(tc1) && Number.isFinite(tc1[0]) && Number.isFinite(tc1[1])) {
            const tx = tc2 && Array.isArray(tc2) ? tc1[0] * 0.72 + tc2[0] * 0.28 : tc1[0];
            const ty = tc2 && Array.isArray(tc2) ? tc1[1] * 0.72 + tc2[1] * 0.28 : tc1[1];
            dx = nc[0] - tx;
            dy = nc[1] - ty;
          }
        }
        const scale = g1.rx * 0.92;
        const maxOff = g1.rx * 0.85;
        cx += clamp(dx * scale, -maxOff, maxOff);
        cy += clamp(dy * scale, -maxOff, maxOff);
      }
      return { x: cx, y: cy, nebula: g1, hasCoord: Boolean(Array.isArray(nc) && nc.length >= 2) };
    };

    // C2. Non-core Entities as Local Suns (`galaxyRole = "sun"`)
    const SUN_MIN_R = Math.max(Math.round(420 * coreScale), coronaOuter + Math.round(65 * coreScale));
    const suns = zoneCNodes
      .filter((n) => n.kind === "entity")
      .sort((a, b) => effDegree(b) - effDegree(a) || compareId(a.id, b.id));

    const nebulaSunCount = new Map();
    const nebulaSubSunCount = new Map();
    const sunState = [];

    for (const ent of suns) {
      const linkedFactIds = entityToFacts.get(ent.id);
      const linkedNodeIds = linkedFactIds && linkedFactIds.size > 0 ? linkedFactIds : entityToDomainNodes.get(ent.id);

      let sumX = 0;
      let sumY = 0;
      let sumW = 0;
      const nebVotes = new Map();
      let hasAnyNodeCoord = false;

      if (linkedNodeIds && linkedNodeIds.size > 0) {
        for (const fid of linkedNodeIds) {
          const fNode = nodeById.get(fid);
          if (!fNode || coronaSet.has(fid)) continue;
          const w = fNode.is_active === false || fNode.superseded_by ? 0.45 : 1.0;
          const proj = projectNodeSemanticPos(fNode);
          sumX += proj.x * w;
          sumY += proj.y * w;
          sumW += w;
          if (proj.hasCoord) hasAnyNodeCoord = true;
          nebVotes.set(proj.nebula.key, (nebVotes.get(proj.nebula.key) || 0) + w);
        }
      }

      // Determine home nebula key
      let homeKey = null;
      if (nebVotes.size > 0) {
        homeKey = [...nebVotes.entries()].sort((a, b) => b[1] - a[1] || compareId(a[0], b[0]))[0][0];
      } else {
        const tl = nodeTopicKeyList.get(ent.id);
        const neb = tl?.length ? nebulaByKey.get(tl[0]) : nebulae[0];
        homeKey = (neb || nebulae[0]).key;
      }
      const homeNeb = nebulaByKey.get(homeKey) || nebulae[0];

      let sx;
      let sy;
      const isBridge = nebVotes.size >= 2;
      const slot = nebulaSunCount.get(homeKey) || 0;
      nebulaSunCount.set(homeKey, slot + 1);
      const geom = homeNeb._geom;

      if (isBridge && sumW > 0) {
        // Preserve Inter-Nebula Star Bridges between connected nebulae
        const jAng = nodeSeed(ent) * TAU;
        sx = sumX / sumW + Math.cos(jAng) * 14;
        sy = sumY / sumW + Math.sin(jAng) * 14;
      } else if (geom) {
        // Constellation Polyline Skeleton: anchor irregular knots along curved spiral spine P(s) & optional fork spur
        const seedKnot = hashString(`${ent.id}:ks`);
        const seedZig = hashString(`${ent.id}:zig`);
        const zigSign = slot % 2 === 0 ? 1 : -1;
        const useSpur = Boolean(geom.spur) && (slot === 3 || (slot >= 7 && slot % 5 === 3));

        if (useSpur && !(homeNeb._rawSubBuckets?.length >= 2)) {
          const spurIdx = slot === 3 ? 0 : Math.floor((slot - 3) / 5);
          const uBase =
            spurIdx === 0
              ? 0.48 + (seedKnot - 0.5) * 0.24
              : clamp(0.18 + 0.74 * (((spurIdx * 0.61803398875 + hashString(`${homeKey}:sp0`)) % 1)), 0.14, 0.94);
          const sp = evalSpurPoint(geom.spur, uBase);
          const zigMag = (0.18 + 0.46 * seedZig) * sp.width;
          sx = sp.x + sp.nx * zigSign * zigMag;
          sy = sp.y + sp.ny * zigSign * zigMag;
        } else {
          let sKnot;
          const rawSubCnt = homeNeb._rawSubBuckets?.length || 0;
          if (rawSubCnt >= 2) {
            // Separate coalesced sub-buckets along distinct curved spiral-arm spine sectors
            let subIdx = nodeRawSubIdx.get(ent.id);
            if (subIdx === undefined && linkedNodeIds && linkedNodeIds.size > 0) {
              const subVotes = new Map();
              for (const fid of linkedNodeIds) {
                const si = nodeRawSubIdx.get(fid);
                if (si !== undefined) subVotes.set(si, (subVotes.get(si) || 0) + 1);
              }
              if (subVotes.size > 0) {
                subIdx = [...subVotes.entries()].sort((a, b) => b[1] - a[1] || a[0] - b[0])[0][0];
              }
            }
            subIdx = clamp(subIdx ?? 0, 0, rawSubCnt - 1);
            const subKeySlot = `${homeKey}:${subIdx}`;
            const subSlot = nebulaSubSunCount.get(subKeySlot) || 0;
            nebulaSubSunCount.set(subKeySlot, subSlot + 1);

            let sectorCenters;
            if (rawSubCnt === 2) {
              const c0 = homeNeb._rawSubBuckets[0]?.members?.length || 1;
              const c1 = homeNeb._rawSubBuckets[1]?.members?.length || 1;
              sectorCenters = c0 > c1 * 1.6 ? [-0.30, 0.54] : [-0.46, 0.46];
            } else if (rawSubCnt === 3) {
              sectorCenters = [-0.58, 0.0, 0.58];
            } else {
              sectorCenters = [-0.66, -0.22, 0.22, 0.66];
            }
            const centerS = sectorCenters[subIdx] ?? 0;
            const halfSpan = rawSubCnt === 2 ? 0.28 : rawSubCnt === 3 ? 0.22 : 0.17;
            let localOff;
            if (subSlot === 0) {
              localOff = (seedKnot - 0.5) * halfSpan * 0.45;
            } else {
              const dir = subSlot % 2 === 1 ? 1 : -1;
              const mag = Math.min(1, 0.35 + Math.ceil(subSlot / 2) * 0.28);
              localOff = dir * mag * halfSpan + (seedKnot - 0.5) * halfSpan * 0.25;
            }
            sKnot = clamp(centerS + localOff, -0.84, 0.84);
          } else if (slot === 0) {
            sKnot = (seedKnot - 0.5) * 0.20;
          } else if (slot === 1) {
            sKnot = 0.44 + (seedKnot - 0.5) * 0.16;
          } else if (slot === 2) {
            sKnot = -0.46 + (seedKnot - 0.5) * 0.16;
          } else if (slot === 3) {
            sKnot = 0.70 + (seedKnot - 0.5) * 0.12;
          } else if (slot === 4) {
            sKnot = -0.70 + (seedKnot - 0.5) * 0.12;
          } else if (slot === 5) {
            sKnot = 0.22 + (seedKnot - 0.5) * 0.14;
          } else if (slot === 6) {
            sKnot = -0.22 + (seedKnot - 0.5) * 0.14;
          } else {
            const frac = (slot * 0.61803398875 + hashString(`${homeKey}:s0`)) % 1;
            const uCentered = frac * 2 - 1;
            sKnot = Math.sign(uCentered) * Math.pow(Math.abs(uCentered), 1.12) * 0.78;
          }

          if (sumW > 0 && hasAnyNodeCoord) {
            const semProj = projectOntoSpine(geom, sumX / sumW, sumY / sumW);
            const blend = rawSubCnt >= 2 ? 0.20 : 0.32;
            sKnot = clamp(sKnot * (1 - blend) + clamp(semProj.s, -0.82, 0.82) * blend, -0.84, 0.84);
          }

          const pt = evalSpinePoint(geom, sKnot);
          const zigFrac = slot === 0 ? 0.18 + 0.16 * seedZig : 0.18 + 0.50 * seedZig;
          const crossOff = zigSign * zigFrac * pt.width;
          sx = pt.x + pt.nx * crossOff;
          sy = pt.y + pt.ny * crossOff;
        }
      } else {
        const jAng = nodeSeed(ent) * TAU;
        sx = (sumW > 0 ? sumX / sumW : homeNeb.x) + Math.cos(jAng) * 24;
        sy = (sumW > 0 ? sumY / sumW : homeNeb.y) + Math.sin(jAng) * 24;
      }

      // Guard against bridge centroid crossing the black hole event horizon / corona
      const [safeX, safeY] = pushOutsideRadius(sx, sy, SUN_MIN_R, Math.atan2(homeNeb.y, homeNeb.x));
      const deg = effDegree(ent);
      const factCount = linkedFactIds?.size || 0;
      const isMajor = factCount >= 2 || deg >= 3;
      sunState.push({
        node: ent,
        x: safeX,
        y: safeY,
        initX: safeX,
        initY: safeY,
        homeKey,
        homeNeb,
        isBridge,
        deg,
        factCount,
        isMajor,
        rad: isMajor ? Math.sqrt(Math.min(18, factCount)) * 10 : 0,
      });
    }

    // Deterministic sibling-sun spacing relaxation via x-axis sweep-and-prune
    // (generous around hubs, compact for degree-1 leaf entities)
    const sLen = sunState.length;
    const sunIters = sLen > 240 ? 28 : 55;
    const sunOrder = Array.from({ length: sLen }, (_, idx) => idx);
    const MAX_SUN_MIN_DIST = 220;
    const dxArr = new Float64Array(sLen);
    const dyArr = new Float64Array(sLen);

    for (let iter = 0; iter < sunIters; iter += 1) {
      dxArr.fill(0);
      dyArr.fill(0);
      sunOrder.sort((ia, ib) => sunState[ia].x - sunState[ib].x || ia - ib);

      for (let oi = 0; oi < sLen; oi += 1) {
        const i = sunOrder[oi];
        const a = sunState[i];
        const ax = a.x;
        const ay = a.y;
        const aMajor = a.isMajor;
        const radA = a.rad;

        for (let oj = oi + 1; oj < sLen; oj += 1) {
          const j = sunOrder[oj];
          const b = sunState[j];
          let dx = b.x - ax;
          if (dx > MAX_SUN_MIN_DIST) break;
          let dy = b.y - ay;
          if (dy > MAX_SUN_MIN_DIST || dy < -MAX_SUN_MIN_DIST) continue;

          let minDist;
          if (aMajor && b.isMajor) {
            minDist = 138 + radA + b.rad;
            if (minDist > 220) minDist = 220;
          } else if (aMajor || b.isMajor) {
            const maxR = radA > b.rad ? radA : b.rad;
            minDist = 92 + maxR * 0.72;
            if (minDist > 148) minDist = 148;
          } else {
            minDist = 54;
          }
          if (dx > minDist || dy > minDist || dy < -minDist) continue;

          const d2 = dx * dx + dy * dy;
          if (d2 < minDist * minDist) {
            let dist = Math.sqrt(d2);
            if (dist < 1e-4) {
              const lo = i < j ? i : j;
              const hi = i < j ? j : i;
              const ang = (lo * 1.6180339 + hi * 0.731) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              dist = 1;
            }
            const push = ((minDist - dist) * 0.38) / dist;
            dxArr[i] -= dx * push;
            dyArr[i] -= dy * push;
            dxArr[j] += dx * push;
            dyArr[j] += dy * push;
          }
        }
      }

      const loyalty = iter < sunIters * 0.72 ? 0.048 : 0;
      for (let i = 0; i < sLen; i += 1) {
        const s = sunState[i];
        s.x += dxArr[i] + (s.initX - s.x) * loyalty;
        s.y += dyArr[i] + (s.initY - s.y) * loyalty;

        // Spine-local anisotropic containment keeps non-bridge suns sculpted along their curved spiral arm
        // (allow |s| <= 1.05 along the spine; soft-pull perpendicular drift only beyond crossWidth * 1.15)
        if (!s.isBridge && s.homeNeb?._geom) {
          const geom = s.homeNeb._geom;
          let handledBySpur = false;
          const proj = projectOntoSpine(geom, s.x, s.y);

          if (geom.spur) {
            const sp = projectOntoSpur(geom.spur, s.x, s.y);
            if (Math.abs(sp.dPerp) < Math.abs(proj.dPerp) && sp.u >= -0.05 && sp.u <= 1.18) {
              handledBySpur = true;
              if (sp.u > 1.05) {
                const pullAlong = (sp.u - 1.05) * geom.spur.len * 0.26;
                s.x -= sp.tx * pullAlong;
                s.y -= sp.ty * pullAlong;
              }
              const maxSpurPerp = geom.spur.width * 1.15;
              if (Math.abs(sp.dPerp) > maxSpurPerp) {
                const pullPerp = (Math.abs(sp.dPerp) - maxSpurPerp) * 0.26 * Math.sign(sp.dPerp);
                s.x -= sp.nx * pullPerp;
                s.y -= sp.ny * pullPerp;
              }
            }
          }

          if (!handledBySpur) {
            if (Math.abs(proj.s) > 1.05) {
              const pullAlong = (Math.abs(proj.s) - 1.05) * geom.spineHalfLen * 0.24 * Math.sign(proj.s);
              s.x -= proj.tx * pullAlong;
              s.y -= proj.ty * pullAlong;
            }
            const maxPerp = geom.crossWidth * 1.15;
            if (Math.abs(proj.dPerp) > maxPerp) {
              const pullPerp = (Math.abs(proj.dPerp) - maxPerp) * 0.26 * Math.sign(proj.dPerp);
              s.x -= proj.nx * pullPerp;
              s.y -= proj.ny * pullPerp;
            }
          }
        }

        const [px, py] = pushOutsideRadius(s.x, s.y, SUN_MIN_R, Math.atan2(s.initY, s.initX));
        s.x = px;
        s.y = py;
      }
    }

    const placedZoneC = new Set();
    const sunsByNebula = new Map();

    for (const s of sunState) {
      const e = s.node;
      e.homeX = s.x;
      e.homeY = s.y;
      e.x = s.x;
      e.y = s.y;
      e.orbit = Math.hypot(s.x, s.y);
      e.galaxyRole = "sun";
      e.nebulaTopic = s.homeKey;
      e.anchorStrength = 0.125;
      e.chargeScale = 1.15;
      e.radialStrength = 0;
      e.isNebulaLandmark = false;
      nodeNebula.set(e.id, s.homeKey);
      placedZoneC.add(e.id);
      let list = sunsByNebula.get(s.homeKey);
      if (!list) {
        list = [];
        sunsByNebula.set(s.homeKey, list);
      }
      list.push(s);
    }

    // Mark nebula landmarks: top 3 highest-degree entities per nebula (effDegree >= 2)
    // plus overall top 18 entities globally (effDegree >= 3); minor/leaf code-identifiers stay false
    const sortSunRank = (a, b) => b.deg - a.deg || b.factCount - a.factCount || compareId(a.node.id, b.node.id);
    for (const list of sunsByNebula.values()) {
      list.sort(sortSunRank);
      let marked = 0;
      for (const s of list) {
        if (s.deg < 2) break;
        s.node.isNebulaLandmark = true;
        marked += 1;
        if (marked >= 3) break;
      }
    }
    const globalRankedSuns = [...sunState].sort(sortSunRank);
    let globalMarked = 0;
    for (const s of globalRankedSuns) {
      if (s.deg < 3) break;
      s.node.isNebulaLandmark = true;
      globalMarked += 1;
      if (globalMarked >= 18) break;
    }

    // C3. Semantic Facts, Notes & Domain-Linked Notebooks as Orbiting Planets (`galaxyRole = "planet"`)
    const planetKindRank = { fact: 0, notebook: 1, note: 2 };
    const planets = zoneCNodes
      .filter((n) => n.kind === "fact" || n.kind === "note" || n.kind === "notebook")
      .sort(
        (a, b) =>
          (planetKindRank[a.kind] ?? 9) - (planetKindRank[b.kind] ?? 9) ||
          effDegree(b) - effDegree(a) ||
          compareId(a.id, b.id)
      );

    // Pre-group single-entity planets so semantic angles around each entity sun stay non-overlapping
    const singleEntGroups = new Map();
    const multiOrZeroPlanets = [];
    for (const p of planets) {
      const domEntIds = [...(nodeToDomainEntities.get(p.id) || [])]
        .filter((eid) => nodeById.has(eid) && !coreIds.has(eid))
        .sort(compareId);
      if (domEntIds.length === 1) {
        let arr = singleEntGroups.get(domEntIds[0]);
        if (!arr) {
          arr = [];
          singleEntGroups.set(domEntIds[0], arr);
        }
        arr.push(p);
      } else {
        multiOrZeroPlanets.push({ node: p, entIds: domEntIds });
      }
    }

    const PLANET_MIN_R = exclusionRadius + Math.round(28 * coreScale);

    // Place single-entity orbiting planets
    for (const [eid, group] of singleEntGroups) {
      const E = nodeById.get(eid);
      const baseSeedAngle = nodeSeed(E) * TAU;
      const items = group.map((p) => {
        const proj = projectNodeSemanticPos(p);
        let semAng = null;
        if (proj.hasCoord) {
          const dx = proj.x - E.homeX;
          const dy = proj.y - E.homeY;
          if (Math.hypot(dx, dy) > 4) semAng = Math.atan2(dy, dx);
        }
        return { p, proj, semAng };
      });

      const anySem = items.some((it) => it.semAng !== null);
      if (anySem) {
        items.sort((a, b) => {
          const aa = a.semAng ?? hashString(a.p.id) * TAU - Math.PI;
          const bb = b.semAng ?? hashString(b.p.id) * TAU - Math.PI;
          return aa - bb || compareId(a.p.id, b.p.id);
        });
      }

      const sunNeb = E.nebulaTopic ? nebulaByKey.get(E.nebulaTopic) : null;
      const sunSpinePt = sunNeb?._geom ? projectOntoSpine(sunNeb._geom, E.homeX, E.homeY) : null;
      const usedAngles = [];
      for (let slotIdx = 0; slotIdx < items.length; slotIdx += 1) {
        const { p, proj, semAng } = items[slotIdx];
        const uRad = hashString(`${p.id}:prad`);
        const rPlanet = 38 + 11 * Math.sqrt(slotIdx) + 18 * Math.pow(uRad, 1.85);
        let angle =
          semAng !== null
            ? semAng
            : baseSeedAngle + slotIdx * 2.13 + (hashString(`${p.id}:pang`) - 0.5) * 0.65;

        // Nudge angle cleanly if colliding with a prior planet at nearly identical angle
        if (usedAngles.length > 0) {
          for (let tries = 0; tries < 8; tries += 1) {
            const tooClose = usedAngles.some((ua) => {
              const diff = Math.abs(Math.atan2(Math.sin(angle - ua), Math.cos(angle - ua)));
              return diff < 0.34;
            });
            if (!tooClose) break;
            angle += 0.38;
          }
        }
        usedAngles.push(angle);

        let px;
        let py;
        if (sunSpinePt) {
          const dAlong = Math.cos(angle) * rPlanet * 1.16;
          const dCross = Math.sin(angle) * rPlanet * 0.86;
          px = E.homeX + sunSpinePt.tx * dAlong + sunSpinePt.nx * dCross;
          py = E.homeY + sunSpinePt.ty * dAlong + sunSpinePt.ny * dCross;
        } else {
          px = E.homeX + Math.cos(angle) * rPlanet;
          py = E.homeY + Math.sin(angle) * rPlanet;
        }
        // If somehow clipping event horizon, flip angle outward from origin around E
        if (Math.hypot(px, py) < PLANET_MIN_R) {
          const outAng = Math.atan2(E.homeY, E.homeX) + ((slotIdx % 2 === 0 ? 1 : -1) * 0.35 * Math.ceil((slotIdx + 1) / 2));
          px = E.homeX + Math.cos(outAng) * rPlanet;
          py = E.homeY + Math.sin(outAng) * rPlanet;
          [px, py] = pushOutsideRadius(px, py, PLANET_MIN_R, outAng);
        }

        const nebKey = proj.nebula?.key || E.nebulaTopic || nebulae[0].key;
        p.homeX = px;
        p.homeY = py;
        p.x = px;
        p.y = py;
        p.orbit = Math.hypot(px, py);
        p.galaxyRole = "planet";
        p.nebulaTopic = nebKey;
        p.anchorStrength = 0.085;
        p.chargeScale = 0.78;
        p.radialStrength = 0;
        nodeNebula.set(p.id, nebKey);
        entityAnchor.set(p.id, E.id);
        placedZoneC.add(p.id);
      }
    }

    // Place multi-entity (2+) and zero-entity planets
    for (const { node: p, entIds } of multiOrZeroPlanets) {
      const proj = projectNodeSemanticPos(p);
      let px;
      let py;

      if (entIds.length >= 2) {
        let sumX = 0;
        let sumY = 0;
        let sumW = 0;
        let bestEnt = null;
        let bestW = -1;

        for (const eid of entIds) {
          const E = nodeById.get(eid);
          const w = 1 / Math.pow(Math.max(1, effDegree(E)), 0.55);
          sumX += E.homeX * w;
          sumY += E.homeY * w;
          sumW += w;
          if (w > bestW || (Math.abs(w - bestW) <= 1e-9 && compareId(eid, bestEnt?.id) < 0)) {
            bestW = w;
            bestEnt = E;
          }
        }

        let bx = sumX / sumW;
        let by = sumY / sumW;
        const jitterR = 14 + nodeSeed(p) * 16;
        const jitterAng = hashString(`${p.id}:jit`) * TAU;
        px = bx + Math.cos(jitterAng) * jitterR;
        py = by + Math.sin(jitterAng) * jitterR;

        // If opposite-side entities put the barycenter inside the black hole exclusion zone,
        // pull safely toward the highest-specificity entity outside the horizon.
        if (Math.hypot(px, py) < PLANET_MIN_R && bestEnt) {
          px = bestEnt.homeX * 0.72 + bx * 0.28 + Math.cos(jitterAng) * jitterR;
          py = bestEnt.homeY * 0.72 + by * 0.28 + Math.sin(jitterAng) * jitterR;
          [px, py] = pushOutsideRadius(px, py, PLANET_MIN_R, Math.atan2(bestEnt.homeY, bestEnt.homeX));
        }
        if (bestEnt) entityAnchor.set(p.id, bestEnt.id);
      } else {
        // 0 non-core entities: check tag_affinity to a placed Zone C fact first, else Pleiades / tidal tail / semantic coord
        const linkedFacts = [...(tagFactLinks.get(p.id) || [])]
          .map((fid) => nodeById.get(fid))
          .filter((fn) => fn && Number.isFinite(fn.homeX) && !coronaSet.has(fn.id));
        const neb = proj.nebula || nebulae[0];

        if (linkedFacts.length > 0) {
          const f0 = linkedFacts[0];
          const ang = hashString(`${p.id}:tag`) * TAU;
          const rad = 36 + 34 * Math.pow(nodeSeed(p), 1.65);
          px = f0.homeX + Math.cos(ang) * rad;
          py = f0.homeY + Math.sin(ang) * rad;
          [px, py] = softDampToSpine(px, py, neb, false);
        } else if (hashString(`${p.id}:tail`) < 0.17) {
          [px, py] = sampleTidalTailPoint(neb, p.id, PLANET_MIN_R);
        } else if (proj.hasCoord) {
          const jAng = hashString(`${p.id}:nc`) * TAU;
          px = proj.x + Math.cos(jAng) * 14;
          py = proj.y + Math.sin(jAng) * 14;
          [px, py] = softDampToSpine(px, py, neb, false);
        } else {
          [px, py] = samplePleiadesPoint(neb, p.id, sunsByNebula.get(neb.key) || [], PLANET_MIN_R);
        }
        [px, py] = pushOutsideRadius(px, py, PLANET_MIN_R, Math.atan2(proj.y, proj.x));
      }

      const nebKey = proj.nebula?.key || nebulae[0].key;
      p.homeX = px;
      p.homeY = py;
      p.x = px;
      p.y = py;
      p.orbit = Math.hypot(px, py);
      p.galaxyRole = "planet";
      p.nebulaTopic = nebKey;
      p.anchorStrength = 0.085;
      p.chargeScale = 0.78;
      p.radialStrength = 0;
      nodeNebula.set(p.id, nebKey);
      placedZoneC.add(p.id);
    }

    // C4. Raw Events & Conversations as Low-Mass Moons (`galaxyRole = "moon"`)
    const MOON_MIN_R = exclusionRadius + Math.round(24 * coreScale);
    const moonChargeScale = scaleBasisCount > 1500 ? 0.08 : 0.11;
    const moonAnchorStrength = 0.115;

    const zoneCEvents = zoneCNodes
      .filter((n) => n.kind === "event")
      .sort(
        (a, b) =>
          compareId(a.meta?.conversation_key || "", b.meta?.conversation_key || "") ||
          (Number(a.meta?.conversation_index) || 0) - (Number(b.meta?.conversation_index) || 0) ||
          compareId(a.id, b.id)
      );

    const citedEvents = [];
    const uncitedEvents = [];
    for (const ev of zoneCEvents) {
      const citedFacts = [...(eventToFacts.get(ev.id) || [])].filter(
        (fid) => nodeById.has(fid) && !coronaSet.has(fid) && Number.isFinite(nodeById.get(fid).homeX)
      );
      if (citedFacts.length > 0) citedEvents.push({ ev, citedFacts });
      else uncitedEvents.push(ev);
    }

    // C4a. Cited events sit tightly beside parent fact (28..54px), radiating along entity -> fact
    const factMoonSlot = new Map();
    const placedEventIds = new Set();

    for (const { ev, citedFacts } of citedEvents) {
      citedFacts.sort((a, b) => {
        const fa = nodeById.get(a);
        const fb = nodeById.get(b);
        const actA = fa.is_active === false || fa.superseded_by ? 1 : 0;
        const actB = fb.is_active === false || fb.superseded_by ? 1 : 0;
        return actA - actB || (factMoonSlot.get(a) || 0) - (factMoonSlot.get(b) || 0) || compareId(a, b);
      });

      const primaryFact = nodeById.get(citedFacts[0]);
      const anchorEntId = entityAnchor.get(primaryFact.id);
      const anchorEnt = anchorEntId ? nodeById.get(anchorEntId) : null;

      let outAngle;
      if (anchorEnt) {
        const vx = primaryFact.homeX - anchorEnt.homeX;
        const vy = primaryFact.homeY - anchorEnt.homeY;
        outAngle = Math.hypot(vx, vy) > 1e-3 ? Math.atan2(vy, vx) : Math.atan2(primaryFact.homeY, primaryFact.homeX);
      } else {
        outAngle = Math.atan2(primaryFact.homeY, primaryFact.homeX);
      }

      const slot = factMoonSlot.get(primaryFact.id) || 0;
      factMoonSlot.set(primaryFact.id, slot + 1);

      const fanIdx = Math.ceil(slot / 2);
      const fanSign = slot === 0 ? 0 : slot % 2 === 1 ? 1 : -1;
      const fanOffset = clamp(fanSign * fanIdx * 0.42, -1.35, 1.35) + (nodeSeed(ev) - 0.5) * 0.12;
      const rMoon = clamp(28 + Math.sqrt(slot) * 8.5 + nodeSeed(ev) * 6.5, 28, 54);

      let mx = primaryFact.homeX + Math.cos(outAngle + fanOffset) * rMoon;
      let my = primaryFact.homeY + Math.sin(outAngle + fanOffset) * rMoon;
      [mx, my] = pushOutsideRadius(mx, my, MOON_MIN_R, outAngle);

      const nebKey = primaryFact.nebulaTopic || projectNodeSemanticPos(ev).nebula.key;
      ev.homeX = mx;
      ev.homeY = my;
      ev.x = mx;
      ev.y = my;
      ev.orbit = Math.hypot(mx, my);
      ev.galaxyRole = "moon";
      ev.nebulaTopic = nebKey;
      ev.anchorStrength = moonAnchorStrength;
      ev.chargeScale = moonChargeScale;
      ev.radialStrength = 0;
      nodeNebula.set(ev.id, nebKey);
      placedEventIds.add(ev.id);
      placedZoneC.add(ev.id);
    }

    // Compute conversation centroids from placed cited turns in their primary nebula (preventing cross-topic origin pull!)
    const convCentroids = new Map();
    const zoneCConvs = zoneCNodes
      .filter((n) => n.kind === "conversation")
      .sort((a, b) => compareId(a.id, b.id));

    const allConvIds = new Set(zoneCConvs.map((c) => c.id));
    for (const ev of uncitedEvents) {
      const cid = eventToConv.get(ev.id);
      if (cid) allConvIds.add(cid);
    }

    for (const cid of [...allConvIds].sort(compareId)) {
      const evIds = [...(convToEvents.get(cid) || [])];
      const nebVotes = new Map();
      const citedInConv = [];

      for (const eid of evIds) {
        if (!placedEventIds.has(eid)) continue;
        const ev = nodeById.get(eid);
        citedInConv.push(ev);
        if (ev.nebulaTopic) nebVotes.set(ev.nebulaTopic, (nebVotes.get(ev.nebulaTopic) || 0) + 1);
      }

      if (citedInConv.length > 0) {
        const bestNebKey =
          [...nebVotes.entries()].sort((a, b) => b[1] - a[1] || compareId(a[0], b[0]))[0]?.[0] || nebulae[0].key;
        let sumX = 0;
        let sumY = 0;
        let count = 0;
        for (const ev of citedInConv) {
          if (ev.nebulaTopic === bestNebKey) {
            sumX += ev.homeX;
            sumY += ev.homeY;
            count += 1;
          }
        }
        if (count === 0) {
          for (const ev of citedInConv) {
            sumX += ev.homeX;
            sumY += ev.homeY;
            count += 1;
          }
        }
        const bestNeb = nebulaByKey.get(bestNebKey) || nebulae[0];
        const [cx, cy] = softDampToSpine(sumX / count, sumY / count, bestNeb, false);
        convCentroids.set(cid, { x: cx, y: cy, nebKey: bestNebKey, hasCited: true });
      } else {
        const convNode = nodeById.get(cid);
        const refNode = convNode || (evIds.length ? nodeById.get(evIds[0]) : null);
        const proj = refNode
          ? projectNodeSemanticPos(refNode)
          : { x: nebulae[0].x, y: nebulae[0].y, nebula: nebulae[0], hasCoord: false };
        const neb = proj.nebula || nebulae[0];
        let cx;
        let cy;
        if (proj.hasCoord) {
          [cx, cy] = softDampToSpine(proj.x, proj.y, neb, false);
          [cx, cy] = pushOutsideRadius(cx, cy, MOON_MIN_R, Math.atan2(neb.y, neb.x));
        } else {
          [cx, cy] = samplePleiadesPoint(neb, cid, sunsByNebula.get(neb.key) || [], MOON_MIN_R);
        }
        convCentroids.set(cid, { x: cx, y: cy, nebKey: neb.key, hasCited: false });
      }
    }

    // Place conversation header nodes
    const tidalTailIds = new Set();
    for (const conv of zoneCConvs) {
      const info = convCentroids.get(conv.id);
      const nebKey = info?.nebKey || projectNodeSemanticPos(conv).nebula.key;
      const homeNeb = nebulaByKey.get(nebKey) || nebulae[0];
      let cx;
      let cy;
      if (!info?.hasCited && hashString(`${conv.id}:tail`) < 0.17) {
        [cx, cy] = sampleTidalTailPoint(homeNeb, conv.id, MOON_MIN_R);
        tidalTailIds.add(conv.id);
      } else {
        const ang = hashString(`${conv.id}:hdr`) * TAU;
        const offset = info?.hasCited ? 20 : 12;
        cx = (info ? info.x : homeNeb.x) + Math.cos(ang) * offset;
        cy = (info ? info.y : homeNeb.y) + Math.sin(ang) * offset;
        [cx, cy] = softDampToSpine(cx, cy, homeNeb, false);
        [cx, cy] = pushOutsideRadius(cx, cy, MOON_MIN_R, ang);
      }

      conv.homeX = cx;
      conv.homeY = cy;
      conv.x = cx;
      conv.y = cy;
      conv.orbit = Math.hypot(cx, cy);
      conv.galaxyRole = "moon";
      conv.nebulaTopic = nebKey;
      conv.anchorStrength = moonAnchorStrength;
      conv.chargeScale = moonChargeScale;
      conv.radialStrength = 0;
      nodeNebula.set(conv.id, nebKey);
      placedZoneC.add(conv.id);
    }

    // C4b. Place uncited events with Pleiades core-dense power-law falloff + ~17% curved tidal stream tails
    for (const ev of uncitedEvents) {
      const cid = eventToConv.get(ev.id);
      const info = cid ? convCentroids.get(cid) : null;
      const ownKeys = nodeTopicKeyList.get(ev.id);
      const ownNebKey = ownKeys?.length && nebulaByKey.has(ownKeys[0]) ? ownKeys[0] : null;
      let mx;
      let my;
      let nebKey;

      // Prefer an already-placed immediate sequential neighbor in the SAME nebula (skipping tidal-tail stars)
      let placedNeighbor = null;
      const seqNbrs = eventSeqAdj.get(ev.id);
      if (seqNbrs) {
        for (const nid of seqNbrs) {
          if (!placedEventIds.has(nid) || tidalTailIds.has(nid)) continue;
          const cand = nodeById.get(nid);
          if (ownNebKey && cand.nebulaTopic && cand.nebulaTopic !== ownNebKey) continue;
          placedNeighbor = cand;
          break;
        }
      }

      const projFallback = () => {
        const proj = projectNodeSemanticPos(ev);
        return (ownNebKey && nebulaByKey.get(ownNebKey)) || proj.nebula || nebulae[0];
      };

      const isTidalTail = hashString(`${ev.id}:tail`) < 0.17;
      if (isTidalTail) {
        const homeNeb =
          (ownNebKey && nebulaByKey.get(ownNebKey)) ||
          (placedNeighbor?.nebulaTopic && nebulaByKey.get(placedNeighbor.nebulaTopic)) ||
          (info?.nebKey && nebulaByKey.get(info.nebKey)) ||
          projFallback();
        nebKey = homeNeb.key;
        [mx, my] = sampleTidalTailPoint(homeNeb, ev.id, MOON_MIN_R);
        tidalTailIds.add(ev.id);
      } else if (placedNeighbor) {
        nebKey = placedNeighbor.nebulaTopic || ownNebKey || info?.nebKey || nebulae[0].key;
        const homeNeb = nebulaByKey.get(nebKey) || nebulae[0];
        const geom = homeNeb._geom;
        const uR = hashString(`${ev.id}:nr`);
        const ang = hashString(`${ev.id}:na`) * TAU;
        const spread = 14 + 62 * Math.pow(uR, 1.95);
        if (geom) {
          const sp = projectOntoSpine(geom, placedNeighbor.homeX, placedNeighbor.homeY);
          mx = placedNeighbor.homeX + sp.tx * Math.cos(ang) * spread * 1.32 + sp.nx * Math.sin(ang) * spread * 0.68;
          my = placedNeighbor.homeY + sp.ty * Math.cos(ang) * spread * 1.32 + sp.ny * Math.sin(ang) * spread * 0.68;
        } else {
          mx = placedNeighbor.homeX + Math.cos(ang) * spread;
          my = placedNeighbor.homeY + Math.sin(ang) * spread;
        }
        [mx, my] = softDampToSpine(mx, my, homeNeb, false);
        [mx, my] = pushOutsideRadius(mx, my, MOON_MIN_R, Math.atan2(my || 1, mx || 1));
      } else if (info && (!ownNebKey || info.nebKey === ownNebKey)) {
        nebKey = info.nebKey;
        const homeNeb = nebulaByKey.get(nebKey) || nebulae[0];
        const geom = homeNeb._geom;
        const uR = hashString(`${ev.id}:cr`);
        const ang = hashString(`${ev.id}:ca`) * TAU;
        const spread = 14 + 68 * Math.pow(uR, 1.95);
        if (geom) {
          const sp = projectOntoSpine(geom, info.x, info.y);
          mx = info.x + sp.tx * Math.cos(ang) * spread * 1.34 + sp.nx * Math.sin(ang) * spread * 0.68;
          my = info.y + sp.ty * Math.cos(ang) * spread * 1.34 + sp.ny * Math.sin(ang) * spread * 0.68;
        } else {
          mx = info.x + Math.cos(ang) * spread;
          my = info.y + Math.sin(ang) * spread;
        }
        [mx, my] = softDampToSpine(mx, my, homeNeb, false);
        [mx, my] = pushOutsideRadius(mx, my, MOON_MIN_R, Math.atan2(my || 1, mx || 1));
      } else {
        const proj = projectNodeSemanticPos(ev);
        const neb = (ownNebKey && nebulaByKey.get(ownNebKey)) || proj.nebula || nebulae[0];
        nebKey = neb.key;
        if (proj.hasCoord && proj.nebula.key === neb.key) {
          const ang = nodeSeed(ev) * TAU;
          mx = proj.x + Math.cos(ang) * 14;
          my = proj.y + Math.sin(ang) * 14;
          [mx, my] = softDampToSpine(mx, my, neb, false);
          [mx, my] = pushOutsideRadius(mx, my, MOON_MIN_R, Math.atan2(my || 1, mx || 1));
        } else {
          [mx, my] = samplePleiadesPoint(neb, ev.id, sunsByNebula.get(neb.key) || [], MOON_MIN_R);
        }
      }

      ev.homeX = mx;
      ev.homeY = my;
      ev.x = mx;
      ev.y = my;
      ev.orbit = Math.hypot(mx, my);
      ev.galaxyRole = "moon";
      ev.nebulaTopic = nebKey;
      ev.anchorStrength = moonAnchorStrength;
      ev.chargeScale = moonChargeScale;
      ev.radialStrength = 0;
      nodeNebula.set(ev.id, nebKey);
      placedEventIds.add(ev.id);
      placedZoneC.add(ev.id);
    }

    // C4c. Place any remaining Zone C nodes (e.g. episodes or custom kinds)
    for (const n of zoneCNodes) {
      if (placedZoneC.has(n.id)) continue;
      let px;
      let py;
      let nebKey;
      if (n.kind === "episode") {
        const evIds = [...(episodeToEvents.get(n.id) || [])].filter(
          (eid) => nodeById.has(eid) && Number.isFinite(nodeById.get(eid).homeX)
        );
        if (evIds.length > 0) {
          let sx = 0;
          let sy = 0;
          const nebVotes = new Map();
          for (const eid of evIds) {
            const ev = nodeById.get(eid);
            sx += ev.homeX;
            sy += ev.homeY;
            if (ev.nebulaTopic) nebVotes.set(ev.nebulaTopic, (nebVotes.get(ev.nebulaTopic) || 0) + 1);
          }
          px = sx / evIds.length;
          py = sy / evIds.length;
          nebKey = [...nebVotes.entries()].sort((a, b) => b[1] - a[1] || compareId(a[0], b[0]))[0]?.[0];
        }
      }
      if (!Number.isFinite(px) || !Number.isFinite(py)) {
        const proj = projectNodeSemanticPos(n);
        const ang = nodeSeed(n) * TAU;
        px = proj.x + Math.cos(ang) * 46;
        py = proj.y + Math.sin(ang) * 46;
        nebKey = proj.nebula.key;
      }
      [px, py] = pushOutsideRadius(px, py, PLANET_MIN_R, Math.atan2(py || 1, px || 1));
      nebKey = nebKey || nebulae[0].key;
      n.homeX = px;
      n.homeY = py;
      n.x = px;
      n.y = py;
      n.orbit = Math.hypot(px, py);
      n.galaxyRole = "planet";
      n.nebulaTopic = nebKey;
      n.anchorStrength = 0.085;
      n.chargeScale = 0.78;
      n.radialStrength = 0;
      nodeNebula.set(n.id, nebKey);
    }

    // Recompute final nebula bounding envelopes, curved spines, and irregular volumetric mist lobes
    const membersByKey = new Map(nebulae.map((g) => [g.key, []]));
    for (const n of zoneCNodes) {
      const k = nodeNebula.get(n.id);
      if (k && membersByKey.has(k)) {
        membersByKey.get(k).push(n);
      }
    }

    const minCentroidR = Math.max(Math.round(400 * coreScale), coronaOuter + Math.round(45 * coreScale));
    for (const neb of nebulae) {
      const members = membersByKey.get(neb.key) || [];
      neb.count = members.length;

      const entMembers = members
        .filter((n) => n.kind === "entity")
        .sort((a, b) => effDegree(b) - effDegree(a) || compareId(a.id, b.id));
      neb.primaryEntities = entMembers
        .slice(0, 4)
        .map((e) => cleanDisplayName(e.meta?.entity_name || e.label))
        .filter(Boolean);

      const geom = neb._geom;
      const rot = Number.isFinite(geom?.rot) ? geom.rot : 0;
      const tx = Math.cos(rot);
      const ty = Math.sin(rot);
      const nx = -ty;
      const ny = tx;

      if (members.length > 0) {
        // Weight core stars (suns & planets) strongly so Tier-1 (core-only) and Tier-2 (full) centers stay locked
        let sumX = 0;
        let sumY = 0;
        let sumW = 0;
        for (const n of members) {
          const w = n.galaxyRole === "sun" ? 2.8 : n.galaxyRole === "planet" ? 1.4 : 0.08;
          sumX += n.homeX * w;
          sumY += n.homeY * w;
          sumW += w;
        }
        const cx = sumX / sumW;
        const cy = sumY / sumW;
        if (Math.hypot(cx, cy) >= minCentroidR) {
          neb.x = cx;
          neb.y = cy;
        }

        const absAlong = [];
        const absCross = [];
        let varAlong = 0;
        let varCross = 0;
        for (const n of members) {
          const dx = n.homeX - neb.x;
          const dy = n.homeY - neb.y;
          const a = Math.abs(dx * tx + dy * ty);
          const c = Math.abs(dx * nx + dy * ny);
          absAlong.push(a);
          absCross.push(c);
          varAlong += a * a;
          varCross += c * c;
        }
        absAlong.sort((a, b) => a - b);
        absCross.sort((a, b) => a - b);
        const p92Idx = Math.min(members.length - 1, Math.floor(members.length * 0.92));
        const p90Idx = Math.min(members.length - 1, Math.floor(members.length * 0.90));
        const stdAlong = Math.sqrt(varAlong / members.length);
        const stdCross = Math.sqrt(varCross / members.length);

        const baseHalfLen = geom ? geom.spineHalfLen : initialEstRx.get(neb.key) || 260;
        const baseCrossW = geom ? geom.crossWidth : Math.round(baseHalfLen / 2.3);
        const maxAlongR = Math.min(620, Math.round(baseHalfLen * 1.20 + 42));
        const maxCrossR = Math.min(285, Math.round(baseCrossW * 1.38 + 38));
        // Principal-axis bounding envelope WITHOUT artificial 1.45 circular clamp
        const rx = clamp(
          Math.max(stdAlong * 1.52 + 62, absAlong[p92Idx] + 46, baseHalfLen * 1.14),
          160,
          maxAlongR
        );
        const ry = clamp(
          Math.max(stdCross * 1.48 + 42, absCross[p90Idx] + 30, baseCrossW * 0.86),
          78,
          maxCrossR
        );
        neb.rx = Math.round(rx);
        neb.ry = Math.round(ry);
      }

      neb.rot = Math.round(rot * 10000) / 10000;
      if (geom) {
        const round1 = (v) => Math.round(v * 10) / 10;
        neb.spineLen = Math.round(geom.spineHalfLen * 2);
        neb.crossWidth = Math.round(geom.crossWidth);
        neb.spine = {
          p0: [round1(geom.p0[0]), round1(geom.p0[1])],
          p1: [round1(geom.p1[0]), round1(geom.p1[1])],
          p2: [round1(geom.p2[0]), round1(geom.p2[1])],
        };
        neb.spur = geom.spur
          ? {
              p0: [round1(geom.spur.p0[0]), round1(geom.spur.p0[1])],
              p1: [round1(geom.spur.p1[0]), round1(geom.spur.p1[1])],
              p2: [round1(geom.spur.p2[0]), round1(geom.spur.p2[1])],
              width: Math.round(geom.spur.width),
              rot: Math.round(geom.spur.rot * 1000) / 1000,
            }
          : null;
        neb.lobes = fitNebulaLobes(neb, members, geom);
      } else {
        neb.spine = { p0: [neb.x - neb.rx, neb.y], p1: [neb.x, neb.y], p2: [neb.x + neb.rx, neb.y] };
        neb.lobes = [
          { dx: 0, dy: 0, rx: neb.rx, ry: neb.ry, rot: neb.rot, alpha: 0.9, hueShift: 0 },
          { dx: -neb.rx * 0.45, dy: 0, rx: Math.round(neb.rx * 0.55), ry: Math.round(neb.ry * 0.85), rot: neb.rot, alpha: 0.72, hueShift: -12 },
          { dx: neb.rx * 0.45, dy: 0, rx: Math.round(neb.rx * 0.55), ry: Math.round(neb.ry * 0.85), rot: neb.rot, alpha: 0.72, hueShift: 12 },
          { dx: neb.rx * 0.85, dy: 0, rx: Math.round(neb.rx * 0.35), ry: Math.round(neb.ry * 0.5), rot: neb.rot, alpha: 0.46, hueShift: 18 },
        ];
      }

      // Build hierarchical 2-level zoom LOD subClusters from placed member coordinates
      neb.subClusters = buildNebulaSubClusters(neb, members, {
        coreIds,
        nodeToDomainEntities,
        eventToFacts,
        nodeById,
        effDegree,
      });

      // Snapshot Zone-2 nebula geometry, coordinates, and entity profiles for Plan A Self Homing
      if (neb._geom) z2GeomByKey.set(neb.key, neb._geom);
      if (Array.isArray(neb._topicCoord)) z2TopicCoordByKey.set(neb.key, neb._topicCoord);
      z2MembersByKey.set(neb.key, members);
      z2SunsByKey.set(neb.key, sunsByNebula.get(neb.key) || []);
      const entIdSet = new Set();
      const entTokSet = new Set();
      for (const m of members) {
        if (m.kind === "entity" && !coreIds.has(m.id)) entIdSet.add(m.id);
        const domEnts = nodeToDomainEntities.get(m.id);
        if (domEnts) {
          for (const eid of domEnts) {
            if (!coreIds.has(eid)) entIdSet.add(eid);
          }
        }
        if (m.kind === "entity" || m.kind === "fact" || m.kind === "note" || m.kind === "notebook") {
          for (const tok of collectNonCoreNodeTokens(m)) entTokSet.add(tok);
        }
      }
      z2EntityIdsByKey.set(neb.key, entIdSet);
      z2EntityTokensByKey.set(neb.key, entTokSet);

      // Remove internal temporary fields before exposing clean public object
      delete neb._geom;
      delete neb._rawSubBuckets;
      delete neb.members;
      delete neb.slot;
      delete neb._sourceIndex;
      delete neb._topicCoord;
    }
  }

  // Compute main galactic chartRadius before placing Self stars & outer clusters
  let maxZoneR = 0;
  for (const n of nodes) {
    if (coreIds.has(n.id) || !isZone2(n)) continue;
    const r = Math.hypot(n.homeX || 0, n.homeY || 0);
    if (r > maxZoneR) maxZoneR = r;
  }
  for (const neb of nebulae) {
    const r = Math.hypot(neb.x, neb.y) + Math.max(neb.rx, neb.ry) * 0.65;
    if (r > maxZoneR) maxZoneR = r;
  }

  // ---------- Zone S: Plan A Hybrid Topic Homing + Unchained 360° Self Companion Clouds ----------
  const hakimiAngle =
    hakimiNode && Math.hypot(hakimiNode.homeX || 0, hakimiNode.homeY || 0) > 1
      ? Math.atan2(hakimiNode.homeY, hakimiNode.homeX)
      : baseAngle;
  const minSelfNebR = Math.max(
    Math.round(435 * coreScale),
    coronaOuter + Math.round(92 * coreScale),
    exclusionRadius + Math.round(160 * coreScale)
  );
  const SELF_MIN_R = Math.max(
    coronaOuter + Math.round(34 * coreScale),
    exclusionRadius + Math.round(68 * coreScale)
  );

  // S1. Partition selfNodes into homed (mapped onto placed Zone-2 nebulae) vs independent companion clouds
  const z2Nebulae = nebulae.slice();
  const z2NebulaByKey = new Map(z2Nebulae.map((g) => [g.key, g]));
  const homedByNebKey = new Map();
  const independentSelfNodes = [];
  const homingCtx = {
    z2NebulaByKey,
    nodeNebula,
    nodeById,
    selfToProjectionFacts,
    lineageToZ2Facts,
    z2EntityIdsByKey,
    z2EntityTokensByKey,
    z2TopicCoordByKey,
    nodeToDomainEntities,
    coreIds,
    effDegree,
  };

  for (const sf of selfNodes) {
    const resolved = resolveTargetNebulaForSelf(sf, z2Nebulae, homingCtx);
    if (resolved && resolved.targetNeb) {
      let arr = homedByNebKey.get(resolved.targetNeb.key);
      if (!arr) {
        arr = [];
        homedByNebKey.set(resolved.targetNeb.key, arr);
      }
      arr.push({ sf, targetNeb: resolved.targetNeb, anchorFact: resolved.anchorFact, homingSource: resolved.homingSource });
    } else {
      independentSelfNodes.push(sf);
    }
  }

  // S2. Place homed `self_fact` stars organically inside/around their target Zone-2 nebula (zero piling, Z2 stars untouched)
  for (const targetNeb of z2Nebulae) {
    const homedItems = homedByNebKey.get(targetNeb.key);
    if (!homedItems || homedItems.length === 0) continue;

    homedItems.sort((a, b) => selfNodeBrightness(b.sf) - selfNodeBrightness(a.sf) || compareId(a.sf.id, b.sf.id));

    const geom = z2GeomByKey.get(targetNeb.key) || null;
    const dampTarget = geom ? { _geom: geom } : null;
    const topicCoord = z2TopicCoordByKey.get(targetNeb.key) || null;
    const existingMembers = z2MembersByKey.get(targetNeb.key) || [];
    const nebSuns = z2SunsByKey.get(targetNeb.key) || [];
    const rot = Number.isFinite(targetNeb.rot) ? targetNeb.rot : 0;
    const cosRot = Math.cos(rot);
    const sinRot = Math.sin(rot);
    const nebNormX = -sinRot;
    const nebNormY = cosRot;
    const nebFallbackAng = Math.atan2(targetNeb.y || 1, targetNeb.x || 1);

    // Build quick token -> sun lookup inside this nebula to bias entity-matched homed stars along the right arm section
    const sunByToken = new Map();
    for (const sunEntry of nebSuns) {
      const sunNode = sunEntry?.node;
      if (!sunNode) continue;
      for (const tok of collectNonCoreNodeTokens(sunNode)) {
        if (!sunByToken.has(tok)) sunByToken.set(tok, sunNode);
      }
    }

    const placedHomed = [];
    for (let idx = 0; idx < homedItems.length; idx += 1) {
      const { sf, anchorFact } = homedItems[idx];
      let px;
      let py;

      if (anchorFact && Number.isFinite(anchorFact.homeX) && Number.isFinite(anchorFact.homeY)) {
        // Keep cross-zone projection bridges short and intuitive beside the linked Zone-2 fact
        const rad = 46 + (idx % 3) * 9 + hashString(`${sf.id}:hpr`) * 14;
        const localAng = (hashString(`${sf.id}:hpa`) - 0.5) * 1.05;
        if (geom) {
          const sp = projectOntoSpine(geom, anchorFact.homeX, anchorFact.homeY);
          const outSign =
            Math.abs(sp.dPerp) >= 4
              ? sp.dPerp >= 0
                ? 1
                : -1
              : hashString(`${sf.id}:hpsign`) < 0.5
                ? 1
                : -1;
          px = anchorFact.homeX + (sp.nx * outSign * Math.cos(localAng) + sp.tx * Math.sin(localAng)) * rad;
          py = anchorFact.homeY + (sp.ny * outSign * Math.cos(localAng) + sp.ty * Math.sin(localAng)) * rad;
          [px, py] = softDampToSpine(px, py, dampTarget, false);
        } else {
          const baseAng =
            Math.hypot(anchorFact.homeX - targetNeb.x, anchorFact.homeY - targetNeb.y) > 4
              ? Math.atan2(anchorFact.homeY - targetNeb.y, anchorFact.homeX - targetNeb.x)
              : hashString(`${sf.id}:hpa`) * TAU;
          px = anchorFact.homeX + Math.cos(baseAng + localAng * 0.5) * rad;
          py = anchorFact.homeY + Math.sin(baseAng + localAng * 0.5) * rad;
        }
      } else if (geom) {
        // Place organically along the host Zone-2 nebula's curved spine / outer rim halo
        const frac = homedItems.length > 1 ? idx / (homedItems.length - 1) : 0.5;
        let s = -0.78 + frac * 1.56 + (hashString(`${sf.id}:hs`) - 0.5) * 0.24;
        let rimSign = idx % 2 === 0 ? 1 : -1;

        const sfCoord =
          Array.isArray(sf.meta?.semantic_coord) &&
          sf.meta.semantic_coord.length >= 2 &&
          Number.isFinite(sf.meta.semantic_coord[0]) &&
          Number.isFinite(sf.meta.semantic_coord[1])
            ? sf.meta.semantic_coord
            : null;
        if (sfCoord && Array.isArray(topicCoord) && topicCoord.length >= 2) {
          const dcx = sfCoord[0] - topicCoord[0];
          const dcy = sfCoord[1] - topicCoord[1];
          const alongBias = dcx * geom.tx + dcy * geom.ty;
          const crossBias = dcx * geom.nx + dcy * geom.ny;
          s = s * 0.62 + clamp(alongBias * 1.25, -0.88, 0.88) * 0.38;
          if (Math.abs(crossBias) > 0.06) rimSign = crossBias >= 0 ? 1 : -1;
        } else {
          let matchedSun = null;
          for (const tok of collectNonCoreNodeTokens(sf)) {
            if (sunByToken.has(tok)) {
              matchedSun = sunByToken.get(tok);
              break;
            }
          }
          if (matchedSun && Number.isFinite(matchedSun.homeX) && Number.isFinite(matchedSun.homeY)) {
            const eProj = projectOntoSpine(geom, matchedSun.homeX, matchedSun.homeY);
            s = s * 0.5 + clamp(eProj.s, -0.84, 0.84) * 0.5;
            if (Math.abs(eProj.dPerp) >= 6) rimSign = eProj.dPerp >= 0 ? 1 : -1;
          }
        }

        s = clamp(s, -0.94, 0.94);
        const pt = evalSpinePoint(geom, s);
        const rimFrac = 0.54 + 0.44 * hashString(`${sf.id}:hrim`);
        const crossOff = rimSign * pt.width * rimFrac;
        px = pt.x + pt.nx * crossOff;
        py = pt.y + pt.ny * crossOff;
        [px, py] = softDampToSpine(px, py, dampTarget, false);
      } else {
        const ang = (idx * GOLDEN_ANGLE + hashString(`${sf.id}:hang`) * 0.8) % TAU;
        const along = Math.cos(ang) * Math.max(84, (targetNeb.rx || 160) * 0.72);
        const cross = Math.sin(ang) * Math.max(54, (targetNeb.ry || 110) * 0.78);
        px = targetNeb.x + cosRot * along + nebNormX * cross;
        py = targetNeb.y + sinRot * along + nebNormY * cross;
      }

      [px, py] = pushOutsideRadius(px, py, SELF_MIN_R, nebFallbackAng);
      sf.homeX = px;
      sf.homeY = py;
      sf.x = px;
      sf.y = py;
      placedHomed.push({ sf, anchorFact });
    }

    // Deterministic separation pass against nearby Zone-2 stars (read-only) and sibling homed Self stars
    const minHomedPairSep = 38;
    const minFixedCoreSep = 34;
    const minFixedMoonSep = 20;
    const fixedObstaclesInNeb = existingMembers.filter(
      (m) => m && Number.isFinite(m.homeX) && Number.isFinite(m.homeY)
    );

    for (let pass = 0; pass < 14; pass += 1) {
      // Pairwise repulsion among sibling homed Self stars inside the same nebula
      for (let a = 0; a < placedHomed.length; a += 1) {
        const na = placedHomed[a].sf;
        for (let b = a + 1; b < placedHomed.length; b += 1) {
          const nb = placedHomed[b].sf;
          let dx = nb.homeX - na.homeX;
          let dy = nb.homeY - na.homeY;
          let d = Math.hypot(dx, dy);
          if (d < minHomedPairSep) {
            if (d < 1e-4) {
              const ang = hashString(`${na.id}:${nb.id}:${pass}`) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              d = 1;
            }
            const push = ((minHomedPairSep - d) * 0.45) / d;
            na.homeX -= dx * push;
            na.homeY -= dy * push;
            nb.homeX += dx * push;
            nb.homeY += dy * push;
          }
        }
      }

      // Push ONLY the homed Self star away from nearby placed Zone-2 stars (never perturb Z2 stars!)
      for (let a = 0; a < placedHomed.length; a += 1) {
        const na = placedHomed[a].sf;
        let fx = 0;
        let fy = 0;
        for (let k = 0; k < fixedObstaclesInNeb.length; k += 1) {
          const ob = fixedObstaclesInNeb[k];
          const minSep = ob.galaxyRole === "moon" ? minFixedMoonSep : minFixedCoreSep;
          let dx = na.homeX - ob.homeX;
          if (dx > minSep || dx < -minSep) continue;
          let dy = na.homeY - ob.homeY;
          if (dy > minSep || dy < -minSep) continue;
          let d = Math.hypot(dx, dy);
          if (d < minSep) {
            if (d < 1e-4) {
              const ang = hashString(`${na.id}:${ob.id}:${pass}`) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              d = 1;
            }
            const push = ((minSep - d) * 0.56) / d;
            fx += dx * push;
            fy += dy * push;
          }
        }
        na.homeX += clamp(fx, -44, 44);
        na.homeY += clamp(fy, -44, 44);
        if (dampTarget && pass < 12) {
          [na.homeX, na.homeY] = softDampToSpine(na.homeX, na.homeY, dampTarget, false);
        }
        [na.homeX, na.homeY] = pushOutsideRadius(na.homeX, na.homeY, SELF_MIN_R, nebFallbackAng);
      }
    }

    // Finalize homed Self star fields, subCluster membership, and gentle host envelope expansion
    const subList = Array.isArray(targetNeb.subClusters) ? targetNeb.subClusters : [];
    const subByKey = new Map(subList.map((sc) => [sc.key, sc]));
    let maxAlong = 0;
    let maxCross = 0;

    for (const { sf, anchorFact } of placedHomed) {
      sf.x = sf.homeX;
      sf.y = sf.homeY;
      sf.orbit = Math.hypot(sf.homeX, sf.homeY);
      sf.galaxyRole = "planet";
      sf.nebulaTopic = targetNeb.key;
      sf.selfHomingMode = "homed";
      sf.anchorStrength = 0.11;
      sf.chargeScale = 0.78;
      sf.radialStrength = 0;
      nodeNebula.set(sf.id, targetNeb.key);

      let chosenSub = null;
      if (anchorFact?.nebulaSubTopic && subByKey.has(anchorFact.nebulaSubTopic)) {
        chosenSub = subByKey.get(anchorFact.nebulaSubTopic);
      } else if (subList.length > 0) {
        let bestD = Infinity;
        for (const sub of subList) {
          const d = Math.hypot(sf.homeX - (sub.x || targetNeb.x), sf.homeY - (sub.y || targetNeb.y));
          if (d < bestD) {
            bestD = d;
            chosenSub = sub;
          }
        }
      }
      if (chosenSub) {
        sf.nebulaSubTopic = chosenSub.key;
        if (chosenSub.memberIds instanceof Set) chosenSub.memberIds.add(sf.id);
        if (Array.isArray(chosenSub.members)) chosenSub.members.push(sf);
        chosenSub.count = (chosenSub.count || 0) + 1;
      } else {
        sf.nebulaSubTopic = null;
      }

      const dx = sf.homeX - targetNeb.x;
      const dy = sf.homeY - targetNeb.y;
      maxAlong = Math.max(maxAlong, Math.abs(dx * cosRot + dy * sinRot));
      maxCross = Math.max(maxCross, Math.abs(dx * nebNormX + dy * nebNormY));
      if (sf.orbit > maxZoneR) maxZoneR = sf.orbit;
    }

    targetNeb.count = (targetNeb.count || 0) + placedHomed.length;
    targetNeb.selfCount = (targetNeb.selfCount || 0) + placedHomed.length;
    if (maxAlong + 32 > (targetNeb.rx || 0)) {
      targetNeb.rx = Math.round(Math.min(640, Math.max(targetNeb.rx || 160, maxAlong + 32)));
    }
    if (maxCross + 26 > (targetNeb.ry || 0)) {
      targetNeb.ry = Math.round(Math.min(310, Math.max(targetNeb.ry || 78, maxCross + 26)));
    }
    const nebOuter = Math.hypot(targetNeb.x, targetNeb.y) + Math.max(targetNeb.rx, targetNeb.ry) * 0.65;
    if (nebOuter > maxZoneR) maxZoneR = nebOuter;
  }

  // S3. Place remaining `independent` Self stars in unchained 360° open-pocket companion clouds
  const selfClusters = groupSelfNodesIntoClusters(independentSelfNodes);

  if (selfClusters.length > 0) {
    // Collect obstacle capsules from all already-placed Zone 2 nebulae so Self nebulae fit into open pockets
    const fixedObstacles = [];
    let z2RadiusSum = 0;
    for (const zNeb of nebulae) {
      z2RadiusSum += Math.hypot(zNeb.x || 0, zNeb.y || 0);
      const zCross = Math.max(72, Number(zNeb.crossWidth || 0), Number(zNeb.ry || 0) * 0.92);
      if (
        zNeb.spine &&
        Array.isArray(zNeb.spine.p0) &&
        Array.isArray(zNeb.spine.p1) &&
        Array.isArray(zNeb.spine.p2)
      ) {
        const [x0, y0] = zNeb.spine.p0;
        const [x1, y1] = zNeb.spine.p1;
        const [x2, y2] = zNeb.spine.p2;
        for (const tVal of [0.06, 0.28, 0.5, 0.72, 0.94]) {
          const om = 1 - tVal;
          const bx = om * om * x0 + 2 * om * tVal * x1 + tVal * tVal * x2;
          const by = om * om * y0 + 2 * om * tVal * y1 + tVal * tVal * y2;
          const taper = 1 - 0.34 * Math.pow((tVal - 0.5) * 2, 2);
          fixedObstacles.push({ x: bx, y: by, r: zCross * taper * 0.96 });
        }
      } else {
        fixedObstacles.push({
          x: zNeb.x || 0,
          y: zNeb.y || 0,
          r: Math.max(zNeb.rx || 140, zNeb.ry || 100) * 0.88,
        });
      }
    }

    const z2AvgR = nebulae.length > 0 ? z2RadiusSum / nebulae.length : minSelfNebR + Math.round(70 * coreScale);
    const baseSelfR =
      nebulae.length > 0
        ? clamp(z2AvgR * 0.92, minSelfNebR + 36, minSelfNebR + Math.round(280 * coreScale))
        : minSelfNebR + Math.round(64 * coreScale);
    const selfDustLane = Math.round((selfClusters.length >= 6 ? 76 : 88) * coreScale);
    const selfSiblingLane = Math.round((selfClusters.length >= 6 ? 56 : 64) * coreScale);
    const outerTier1 = Math.max(
      maxZoneR + Math.round(115 * coreScale),
      baseSelfR + Math.round(460 * coreScale)
    );
    const radialCandidates = [
      baseSelfR,
      baseSelfR + Math.round(105 * coreScale),
      baseSelfR + Math.round(215 * coreScale),
      baseSelfR + Math.round(330 * coreScale),
      outerTier1,
      outerTier1 + Math.round(145 * coreScale),
    ];

    const placedSelfSpecs = [];
    const selfEstRadii = selfClusters.map((c) => clamp(78 + Math.sqrt(c.members.length) * 24, 88, 210));
    const evalMaxOverlap = (caps, otherCapsList, lanePad) => {
      let worst = 0;
      for (const ca of caps) {
        for (const ob of otherCapsList) {
          const d = Math.hypot(ob.x - ca.x, ob.y - ca.y);
          const pen = ca.r + ob.r + lanePad - d;
          if (pen > worst) worst = pen;
        }
      }
      return worst;
    };

    const idealSelfSector = TAU / Math.max(4, selfClusters.length);
    for (let idx = 0; idx < selfClusters.length; idx += 1) {
      const cluster = selfClusters[idx];
      const estR = selfEstRadii[idx];
      const nebKey = `self:${cluster.id}`;
      const existingSelfObs = placedSelfSpecs.flatMap((s) => s.caps);
      const allObs = fixedObstacles.concat(existingSelfObs);
      const { angle: preferredAngle, explicit: hasExplicitAffinityAngle } =
        computePreferredIndependentSelfAngle(cluster, placedSelfSpecs, hakimiAngle, nebKey);
      const anglePrefWeight = hasExplicitAffinityAngle ? 115 : 42;
      const crowdAngleThreshold = hasExplicitAffinityAngle
        ? Math.min(0.48, idealSelfSector * 0.62)
        : Math.min(0.62, idealSelfSector * 0.78);

      let bestCand = null;
      const angleSteps = 72;
      for (const rCand of radialCandidates) {
        for (let ai = 0; ai < angleSteps; ai += 1) {
          const ang = -Math.PI + (ai / angleSteps) * TAU;
          const cx = Math.cos(ang) * rCand;
          const cy = Math.sin(ang) * rCand;
          const geom = buildSelfNebulaSpineGeom(cx, cy, estR, nebKey);
          const caps = sampleSpineCapsules(geom);

          const pen = evalMaxOverlap(caps, allObs, selfDustLane);
          let tipInwardPen = 0;
          const minTipR = Math.max(coronaOuter + Math.round(42 * coreScale), exclusionRadius + Math.round(88 * coreScale));
          for (const cap of caps) {
            const cr = Math.hypot(cap.x, cap.y) - cap.r * 0.55;
            if (cr < minTipR) tipInwardPen = Math.max(tipInwardPen, minTipR - cr);
          }

          let angularCrowdCost = 0;
          for (const prev of placedSelfSpecs) {
            const dAng = Math.abs(wrapAngleDiff(ang, prev.ang));
            if (dAng < crowdAngleThreshold) {
              const rDiff = Math.abs(rCand - (prev.r ?? Math.hypot(prev.cx, prev.cy)));
              const radialRelief = rDiff > 160 ? 0.45 : 1.0;
              angularCrowdCost += (crowdAngleThreshold - dAng) * 260 * radialRelief;
            }
          }

          const score =
            pen * 28 +
            tipInwardPen * 20 +
            Math.abs(wrapAngleDiff(ang, preferredAngle)) * anglePrefWeight +
            Math.max(0, rCand - baseSelfR) * 0.62 +
            angularCrowdCost;

          if (!bestCand || score < bestCand.score) {
            bestCand = { ang, r: rCand, cx, cy, geom, caps, pen, score };
          }
        }
      }

      placedSelfSpecs.push({
        cluster,
        nebKey,
        estR,
        r: bestCand.r,
        cx: bestCand.cx,
        cy: bestCand.cy,
        ang: bestCand.ang,
        geom: bestCand.geom,
        caps: bestCand.caps,
      });
    }

    // Gentle spine-capsule clearance relaxation against fixed Zone 2 obstacles & sibling Self nebulae (full 360° freedom)
    const minTipSelfR = Math.max(coronaOuter + Math.round(44 * coreScale), exclusionRadius + Math.round(90 * coreScale));
    for (let iter = 0; iter < 30; iter += 1) {
      if (iter > 0 && iter % 3 === 0) {
        for (const spec of placedSelfSpecs) {
          spec.geom = buildSelfNebulaSpineGeom(spec.cx, spec.cy, spec.estR, spec.nebKey);
          spec.caps = sampleSpineCapsules(spec.geom);
        }
      }
      for (let i = 0; i < placedSelfSpecs.length; i += 1) {
        const si = placedSelfSpecs[i];
        let fx = 0;
        let fy = 0;
        // Push away from fixed Zone 2 obstacles
        for (const ca of si.caps) {
          for (const ob of fixedObstacles) {
            let dx = ca.x - ob.x;
            let dy = ca.y - ob.y;
            let d = Math.hypot(dx, dy);
            const req = ca.r + ob.r + selfDustLane;
            if (d < req) {
              if (d < 1e-4) {
                const a = Math.atan2(si.cy || 1, si.cx || 1);
                dx = Math.cos(a);
                dy = Math.sin(a);
                d = 1;
              }
              const push = ((req - d) * 0.32) / d;
              fx += dx * push;
              fy += dy * push;
            }
          }
        }
        // Push away from sibling Self nebulae
        for (let j = 0; j < placedSelfSpecs.length; j += 1) {
          if (i === j) continue;
          const sj = placedSelfSpecs[j];
          for (const ca of si.caps) {
            for (const cb of sj.caps) {
              let dx = ca.x - cb.x;
              let dy = ca.y - cb.y;
              let d = Math.hypot(dx, dy);
              const req = ca.r + cb.r + selfSiblingLane;
              if (d < req) {
                if (d < 1e-4) {
                  const a = si.ang + (i - j) * 0.45;
                  dx = Math.cos(a);
                  dy = Math.sin(a);
                  d = 1;
                }
                const push = ((req - d) * 0.24) / d;
                fx += dx * push;
                fy += dy * push;
              }
            }
          }
        }
        si.cx += clamp(fx, -60, 60);
        si.cy += clamp(fy, -60, 60);
        // Keep outside inner corona while allowing free 360° settling into open pockets
        const curAng = Math.atan2(si.cy || 0, si.cx || 1);
        const curR = Math.max(minSelfNebR, Math.hypot(si.cx, si.cy));
        si.cx = Math.cos(curAng) * curR;
        si.cy = Math.sin(curAng) * curR;
        si.ang = curAng;
        si.r = curR;
      }
    }

    // Final guarantee: step radially outward if any capsule still overlaps Zone 2 or dips into inner corona
    for (let i = 0; i < placedSelfSpecs.length; i += 1) {
      const spec = placedSelfSpecs[i];
      const prevObs = fixedObstacles.concat(placedSelfSpecs.slice(0, i).flatMap((p) => p.caps));
      for (let step = 0; step < 24; step += 1) {
        spec.geom = buildSelfNebulaSpineGeom(spec.cx, spec.cy, spec.estR, spec.nebKey);
        spec.caps = sampleSpineCapsules(spec.geom);
        const pen = evalMaxOverlap(spec.caps, prevObs, Math.round(64 * coreScale));
        let tipPen = 0;
        for (const cap of spec.caps) {
          const cr = Math.hypot(cap.x, cap.y) - cap.r * 0.5;
          if (cr < minTipSelfR) tipPen = Math.max(tipPen, minTipSelfR - cr);
        }
        if (pen <= 0 && tipPen <= 0) break;
        const curR = Math.hypot(spec.cx, spec.cy) || minSelfNebR;
        const nextR = curR + Math.max(44, Math.min(95, Math.max(pen, tipPen) * 0.65));
        const ang = Math.atan2(spec.cy || 0, spec.cx || 1);
        spec.cx = Math.cos(ang) * nextR;
        spec.cy = Math.sin(ang) * nextR;
        spec.ang = ang;
        spec.r = nextR;
      }
      spec.geom = buildSelfNebulaSpineGeom(spec.cx, spec.cy, spec.estR, spec.nebKey);
      spec.caps = sampleSpineCapsules(spec.geom);
    }

    const SELF_BASE_HUES = [296, 314, 280, 330, 268, 304, 340, 288, 274, 322];
    const SELF_WORLD_HUES = [160, 174, 148, 186, 138, 168, 194, 154, 142, 180];
    const round1 = (v) => Math.round(v * 10) / 10;

    for (let ci = 0; ci < placedSelfSpecs.length; ci += 1) {
      const spec = placedSelfSpecs[ci];
      const { cluster, nebKey, geom } = spec;
      const members = cluster.members;
      const baseHue = SELF_BASE_HUES[ci % SELF_BASE_HUES.length];
      const worldHue = SELF_WORLD_HUES[ci % SELF_WORLD_HUES.length];

      const neb = {
        key: nebKey,
        index: nebulae.length,
        name: cluster.name,
        terms: cluster.terms.slice(),
        hue: baseHue,
        baseHue,
        worldHue,
        isSelfNebula: true,
        zone: "self",
        x: spec.cx,
        y: spec.cy,
        rx: Math.round(geom.spineHalfLen),
        ry: Math.round(geom.crossWidth),
        rot: Math.round(geom.rot * 10000) / 10000,
        spineLen: Math.round(geom.spineHalfLen * 2),
        crossWidth: Math.round(geom.crossWidth),
        primaryEntities: [],
        count: members.length,
        selfCount: members.length,
        subClusters: [],
        _geom: geom,
      };

      // Place top 1-2 brightest Self stars as Pleiades sun knots along the inner curved spine
      const sunCount = Math.min(2, members.length);
      const selfSuns = [];
      for (let mIdx = 0; mIdx < members.length; mIdx += 1) {
        const sf = members[mIdx];
        const isSun = mIdx < sunCount;
        let px;
        let py;
        if (isSun) {
          const sBase = sunCount === 1 ? 0 : mIdx === 0 ? -0.26 : 0.26;
          const sJit = (hashString(`${sf.id}:ss`) - 0.5) * 0.16;
          const pt = evalSpinePoint(geom, clamp(sBase + sJit, -0.58, 0.58));
          const perp = (hashString(`${sf.id}:sp`) - 0.5) * pt.width * 0.44;
          px = pt.x + pt.nx * perp;
          py = pt.y + pt.ny * perp;
          [px, py] = pushOutsideRadius(px, py, SELF_MIN_R, Math.atan2(neb.y || 1, neb.x || 1));
          selfSuns.push({ x: px, y: py, deg: Math.max(2, selfNodeBrightness(sf)) });
        } else {
          // Organic curved-spine + Gaussian-like perpendicular scatter blended with Pleiades knot feathering
          const usePleiadesKnot = hashString(`${sf.id}:smode`) < 0.46;
          if (usePleiadesKnot && selfSuns.length > 0) {
            [px, py] = samplePleiadesPoint(neb, sf.id, selfSuns, SELF_MIN_R);
          } else {
            const relIdx = mIdx - sunCount;
            const remCount = Math.max(1, members.length - sunCount);
            const frac = remCount > 1 ? relIdx / (remCount - 1) : 0.5;
            const sAlong = clamp(
              -0.86 + frac * 1.72 + (hashString(`${sf.id}:sa`) - 0.5) * 0.34,
              -1.08,
              1.08
            );
            const pt = evalSpinePoint(geom, sAlong);
            // Approximate Gaussian perpendicular dispersion via Irwin-Hall (sum of 3 uniform hashes)
            const gPerp =
              (hashString(`${sf.id}:g1`) + hashString(`${sf.id}:g2`) + hashString(`${sf.id}:g3`) - 1.5) /
              0.78;
            const crossOff = gPerp * pt.width * 0.68;
            px = pt.x + pt.nx * crossOff;
            py = pt.y + pt.ny * crossOff;
            [px, py] = softDampToSpine(px, py, neb, false);
            [px, py] = pushOutsideRadius(px, py, SELF_MIN_R, Math.atan2(neb.y || 1, neb.x || 1));
          }
        }
        sf.homeX = px;
        sf.homeY = py;
        sf.x = px;
        sf.y = py;
        sf.galaxyRole = isSun ? "sun" : "planet";
        sf.nebulaTopic = neb.key;
        sf.nebulaSubTopic = null;
        sf.selfHomingMode = "independent";
        sf.anchorStrength = isSun ? 0.14 : 0.10;
        sf.chargeScale = 0.78;
        sf.radialStrength = 0;
        nodeNebula.set(sf.id, neb.key);
      }

      // Gentle deterministic separation pass inside each Self cloud so stars form airy 2D Pleiades clouds (zero piling)
      const minStarSep = 38;
      for (let pass = 0; pass < 14 && members.length > 1; pass += 1) {
        for (let a = 0; a < members.length; a += 1) {
          for (let b = a + 1; b < members.length; b += 1) {
            const na = members[a];
            const nb = members[b];
            let dx = nb.homeX - na.homeX;
            let dy = nb.homeY - na.homeY;
            let d = Math.hypot(dx, dy);
            if (d < minStarSep) {
              if (d < 1e-4) {
                const ang = hashString(`${na.id}:${nb.id}`) * TAU;
                dx = Math.cos(ang);
                dy = Math.sin(ang);
                d = 1;
              }
              const push = ((minStarSep - d) * 0.42) / d;
              na.homeX -= dx * push;
              na.homeY -= dy * push;
              nb.homeX += dx * push;
              nb.homeY += dy * push;
            }
          }
        }
        for (const sf of members) {
          [sf.homeX, sf.homeY] = softDampToSpine(sf.homeX, sf.homeY, neb, false);
          [sf.homeX, sf.homeY] = pushOutsideRadius(
            sf.homeX,
            sf.homeY,
            SELF_MIN_R,
            Math.atan2(neb.y || 1, neb.x || 1)
          );
          sf.x = sf.homeX;
          sf.y = sf.homeY;
          sf.orbit = Math.hypot(sf.homeX, sf.homeY);
        }
      }

      // Finalize Self nebula bounding envelope, curved spine, and volumetric lobes
      const tx = Math.cos(geom.rot);
      const ty = Math.sin(geom.rot);
      const nx = -ty;
      const ny = tx;
      let maxAlong = 0;
      let maxCross = 0;
      for (const sf of members) {
        sf.orbit = Math.hypot(sf.homeX, sf.homeY);
        const dx = sf.homeX - neb.x;
        const dy = sf.homeY - neb.y;
        maxAlong = Math.max(maxAlong, Math.abs(dx * tx + dy * ty));
        maxCross = Math.max(maxCross, Math.abs(dx * nx + dy * ny));
      }
      neb.rx = Math.round(clamp(Math.max(geom.spineHalfLen * 1.06, maxAlong + 42), 96, 300));
      neb.ry = Math.round(clamp(Math.max(geom.crossWidth * 0.92, maxCross + 32), 54, 164));
      neb.spine = {
        p0: [round1(geom.p0[0]), round1(geom.p0[1])],
        p1: [round1(geom.p1[0]), round1(geom.p1[1])],
        p2: [round1(geom.p2[0]), round1(geom.p2[1])],
      };
      neb.spur = null;
      neb.lobes = fitNebulaLobes(neb, members, geom);
      delete neb._geom;

      nebulae.push(neb);
      const nebOuter = Math.hypot(neb.x, neb.y) + Math.max(neb.rx, neb.ry) * 0.65;
      if (nebOuter > maxZoneR) maxZoneR = nebOuter;
      for (const sf of members) {
        if (sf.orbit > maxZoneR) maxZoneR = sf.orbit;
      }
    }
  }

  const chartRadius = Math.max(620, Math.round(maxZoneR + 75));

  // ---------- Zone D: Zone 1 Social Sessions (`galaxyRole = "satellite_session"`) ----------
  sessionNodes.sort((a, b) => compareId(a.id, b.id));
  const kSess = sessionNodes.length;
  const sessArcStep = Math.min(0.11, 1.1 / Math.max(1, kSess));
  const sessRadius = chartRadius + 170;
  for (let i = 0; i < kSess; i += 1) {
    const s = sessionNodes[i];
    const ang = 0.68 + (i - (kSess - 1) / 2) * sessArcStep;
    s.homeX = Math.cos(ang) * sessRadius;
    s.homeY = Math.sin(ang) * sessRadius;
    s.x = s.homeX;
    s.y = s.homeY;
    s.orbit = sessRadius;
    s.galaxyRole = "satellite_session";
    s.nebulaTopic = null;
    s.nebulaSubTopic = null;
    s.anchorStrength = 0.16;
    s.chargeScale = 0.8;
    s.radialStrength = 0;
  }

  // ---------- Zone W: Standalone Unfolded Zone 0 Public Experiences (Organic Outer Cloud) ----------
  worldNodes.sort((a, b) => compareId(a.id, b.id));
  const kWorld = worldNodes.length;
  if (kWorld > 0) {
    const worldCenterAng = hakimiAngle - 0.58;
    const worldBaseR = chartRadius + 125;
    const wcx = Math.cos(worldCenterAng) * worldBaseR;
    const wcy = Math.sin(worldCenterAng) * worldBaseR;
    const wRot = worldCenterAng + Math.PI * 0.5 - 0.16;
    const wtx = Math.cos(wRot);
    const wty = Math.sin(wRot);
    const wnx = -wty;
    const wny = wtx;
    const cloudSpan = clamp(42 + Math.sqrt(kWorld) * 32, 48, 150);

    for (let i = 0; i < kWorld; i += 1) {
      const wn = worldNodes[i];
      const uR = hashString(`${wn.id}:wr`);
      const ang = i * GOLDEN_ANGLE + hashString(`${wn.id}:wa`) * 0.9;
      const rad = kWorld === 1 ? 0 : 18 + cloudSpan * Math.pow(uR, 0.78);
      const along = Math.cos(ang) * rad * 1.28;
      const cross = Math.sin(ang) * rad * 0.64;
      wn.homeX = wcx + wtx * along + wnx * cross;
      wn.homeY = wcy + wty * along + wny * cross;
      wn.x = wn.homeX;
      wn.y = wn.homeY;
      wn.galaxyRole = "planet";
      wn.nebulaTopic = null;
      wn.nebulaSubTopic = null;
      wn.anchorStrength = 0.15;
      wn.chargeScale = 0.78;
      wn.radialStrength = 0;
    }

    // Gentle separation so standalone public stars form a natural feathered cluster (never overlapping or linear)
    const minWorldSep = 36;
    for (let pass = 0; pass < 12 && kWorld > 1; pass += 1) {
      for (let a = 0; a < kWorld; a += 1) {
        for (let b = a + 1; b < kWorld; b += 1) {
          const na = worldNodes[a];
          const nb = worldNodes[b];
          let dx = nb.homeX - na.homeX;
          let dy = nb.homeY - na.homeY;
          let d = Math.hypot(dx, dy);
          if (d < minWorldSep) {
            if (d < 1e-4) {
              const ang = hashString(`${na.id}:${nb.id}`) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              d = 1;
            }
            const push = ((minWorldSep - d) * 0.4) / d;
            na.homeX -= dx * push;
            na.homeY -= dy * push;
            nb.homeX += dx * push;
            nb.homeY += dy * push;
          }
        }
      }
    }
    for (const wn of worldNodes) {
      wn.x = wn.homeX;
      wn.y = wn.homeY;
      wn.orbit = Math.hypot(wn.homeX, wn.homeY);
    }
  }

  // ---------- Preserve Previous Positions & Pins + Enforce radialStrength = 0 ----------
  for (const n of nodes) {
    n.radialStrength = 0;
    if (!Number.isFinite(n.vx)) n.vx = 0;
    if (!Number.isFinite(n.vy)) n.vy = 0;
    const prev = prevMap.get(n.id);
    if (prev) {
      if (prev.pinnedPos) {
        if (Number.isFinite(prev.x)) n.x = prev.x;
        if (Number.isFinite(prev.y)) n.y = prev.y;
        n.pinnedPos = true;
        n.fx = Number.isFinite(prev.fx) ? prev.fx : n.x;
        n.fy = Number.isFinite(prev.fy) ? prev.fy : n.y;
      } else if (
        shouldPreserveUnpinnedGalaxyPos(n, prev, {
          requireHomeMeta: !options?.driftAwarePreserve,
        })
      ) {
        n.x = prev.x;
        n.y = prev.y;
      }
    }
  }

  const result = {
    chartRadius,
    core: {
      boiserNode,
      hakimiNode,
      binaryRadius,
      coreScale,
      exclusionRadius,
      coronaInner,
      coronaOuter,
      baseAngle,
      omega,
      currentAngle: baseAngle,
      coreIds,
    },
    nebulae,
    nodeNebula,
    entityAnchor,
    knowledgeRing: null,
  };
  return applyKnowledgeRingNodes(result, knowledgeNodes, knowledgeEdges, nodes, prevMap);
}

/* ---------- 2b. Drift-Aware Progressive Position Preservation ---------- */

/**
 * Decide whether an unpinned Galaxy node may keep its prior `(prev.x, prev.y)`
 * across progressive tier upgrades (`core -> galaxy -> full`) or refreshes.
 *
 * Keeps stationary Stage-1 stars rock-steady when their semantic home/nebula
 * stayed put, while refusing stale coordinates whenever a nebula or home anchor
 * shifted (preventing nodes from freezing hundreds/thousands of px off-target
 * once prewarm completes with `alpha = 0`).
 *
 * @param {object} node
 * @param {object} prev
 * @returns {boolean}
 */
export function shouldPreserveUnpinnedGalaxyPos(node, prev, { requireHomeMeta = false } = {}) {
  if (!node || !prev || isKnowledgeNode(node)) return false;
  if (!Number.isFinite(prev.x) || !Number.isFinite(prev.y)) return false;
  if (!Number.isFinite(node.homeX) || !Number.isFinite(node.homeY)) return true;
  if (
    prev.nebulaTopic != null &&
    node.nebulaTopic != null &&
    prev.nebulaTopic !== node.nebulaTopic
  ) {
    return false;
  }
  const posGap = Math.hypot(node.homeX - prev.x, node.homeY - prev.y);
  if (Number.isFinite(prev.homeX) && Number.isFinite(prev.homeY)) {
    const homeDrift = Math.hypot(node.homeX - prev.homeX, node.homeY - prev.homeY);
    return homeDrift <= 18 && posGap <= 110;
  }
  if (requireHomeMeta) return true;
  return posGap <= 90;
}

/* ---------- 3. Binary Core Orbital Stepping ---------- */

/**
 * Advance unpinned binary black hole core protagonists smoothly along their binary orbit.
 *
 * @param {object} galaxyState
 * @param {number} clockSeconds
 * @param {boolean} [reducedMotion=false]
 * @param {boolean} [physicsPaused=false]
 * @param {number} [orbitRadius] Optional display radius at overview zoom. The
 *   layout's exclusion zone and the worker snapshot stay in world coordinates.
 */
export function stepBinaryCoreOrbit(
  galaxyState, clockSeconds, reducedMotion = false, physicsPaused = false, orbitRadius = galaxyState?.core?.binaryRadius
) {
  const core = galaxyState?.core;
  if (!core) return 0;

  const t = Number.isFinite(clockSeconds) ? clockSeconds : 0;
  const theta = core.baseAngle + (reducedMotion || physicsPaused ? 0 : t * core.omega);
  core.currentAngle = theta;

  const r = Number.isFinite(orbitRadius) ? orbitRadius : 0;
  const cos = Math.cos(theta);
  const sin = Math.sin(theta);

  const isPinned = (n) => Boolean(n.pinnedPos) || (n.fx !== null && n.fx !== undefined);

  if (core.boiserNode && !isPinned(core.boiserNode)) {
    const bx = r === 0 ? 0 : -r * cos;
    const by = r === 0 ? 0 : -r * sin;
    core.boiserNode.x = bx;
    core.boiserNode.y = by;
    core.boiserNode.homeX = bx;
    core.boiserNode.homeY = by;
    core.boiserNode.vx = 0;
    core.boiserNode.vy = 0;
  }

  if (core.hakimiNode && !isPinned(core.hakimiNode)) {
    const hx = r === 0 ? 0 : r * cos;
    const hy = r === 0 ? 0 : r * sin;
    core.hakimiNode.x = hx;
    core.hakimiNode.y = hy;
    core.hakimiNode.homeX = hx;
    core.hakimiNode.homeY = hy;
    core.hakimiNode.vx = 0;
    core.hakimiNode.vy = 0;
  }

  return theta;
}

/* ---------- 4. Semantic Galaxy Forces (Zero Radial Type Rings!) ---------- */

/**
 * Apply event-horizon exclusion, semantic spring attraction (ignoring binary core edges),
 * and gentle home-gravity anchoring to active nodes.
 *
 * @param {Array<object>} activeNodes
 * @param {Array<object>} edges
 * @param {object} galaxyState
 * @param {number} alpha
 * @param {Map<string,object>} [activeIndex] Stable endpoints during worker pre-warm,
 *   including fixed anchors which need no gravity of their own.
 */
export function applyGalaxyForces(activeNodes, edges, galaxyState, alpha, activeIndex) {
  if (!Array.isArray(activeNodes) || activeNodes.length === 0) return;
  if (!Number.isFinite(alpha) || alpha <= 0) return;

  const core = galaxyState?.core;
  const coreIds = core?.coreIds instanceof Set ? core.coreIds : new Set();
  const exclusionRadius = Number.isFinite(core?.exclusionRadius) ? core.exclusionRadius : 220;
  const nodeNebula = galaxyState?.nodeNebula;

  const activeById = activeIndex ?? new Map();
  for (const n of activeNodes) {
    if (!Number.isFinite(n.vx)) n.vx = 0;
    if (!Number.isFinite(n.vy)) n.vy = 0;
    if (!activeIndex) activeById.set(n.id, n);
  }

  // 1) Event Horizon Exclusion Barrier & Soft Outer Galactic Containment
  const outerLimit =
    Number.isFinite(galaxyState?.chartRadius) && galaxyState.chartRadius > 0
      ? galaxyState.chartRadius * 1.05
      : 0;

  for (const n of activeNodes) {
    if (coreIds.has(n.id) || isKnowledgeNode(n)) continue;
    const x = Number.isFinite(n.x) ? n.x : 0;
    const y = Number.isFinite(n.y) ? n.y : 0;
    const r = Math.hypot(x, y);
    if (r < exclusionRadius) {
      let ux;
      let uy;
      if (r > 1e-4) {
        ux = x / r;
        uy = y / r;
      } else {
        const ang = nodeSeed(n) * TAU;
        ux = Math.cos(ang);
        uy = Math.sin(ang);
      }
      const push = (exclusionRadius - r) * 0.24 * alpha;
      n.vx += ux * push;
      n.vy += uy * push;
    } else if (outerLimit > 0 && n.galaxyRole !== "satellite_session" && (isZone2(n) || isSelfNode(n))) {
      const homeR =
        Number.isFinite(n.homeX) && Number.isFinite(n.homeY) ? Math.hypot(n.homeX, n.homeY) : 0;
      const nodeOuterLimit = Math.max(outerLimit, homeR);
      if (r > nodeOuterLimit && r > 1e-4) {
        const pull = (r - nodeOuterLimit) * 0.16 * alpha;
        n.vx -= (x / r) * pull;
        n.vy -= (y / r) * pull;
      }
    }
  }

  // 2) Springs on non-xray_only, non-episode_thread edges (SKIPPING ALL binary core & cross-nebula turn edges!)
  if (Array.isArray(edges)) {
    for (const e of edges) {
      if (
        !e ||
        e.xray_only ||
        e.kind === "episode_thread" ||
        e.kind === "projection" ||
        isKnowledgeEdge(e) ||
        e.kind === "knowledge_memory"
      ) {
        continue;
      }
      const [srcId, dstId] = resolveEdgeEndpointIds(e);
      if (!srcId || !dstId || srcId === dstId) continue;
      if (coreIds.has(srcId) || coreIds.has(dstId)) continue;

      const src = activeById.get(srcId);
      const dst = activeById.get(dstId);
      if (!src || !dst) continue;
      if (isKnowledgeNode(src) || isKnowledgeNode(dst)) continue;

      const dx = dst.x - src.x;
      const dy = dst.y - src.y;
      const rawDist = Math.hypot(dx, dy);

      let rest = 96;
      let k = 0.02;
      let wSrc = 0.5;
      let wDst = 0.5;

      switch (e.kind) {
        case "has_entity":
          rest = 56;
          k = 0.095;
          if (dst.kind === "entity" && src.kind !== "entity") {
            wSrc = 0.78;
            wDst = 0.22;
          } else if (src.kind === "entity" && dst.kind !== "entity") {
            wSrc = 0.22;
            wDst = 0.78;
          }
          break;
        case "fact_link":
        case "supersedes":
          rest = 68;
          k = 0.072;
          break;
        case "evidence":
          rest = 38;
          k = 0.088;
          if (dst.kind === "event" && src.kind !== "event") {
            wSrc = 0.15;
            wDst = 0.85;
          } else if (src.kind === "event" && dst.kind !== "event") {
            wSrc = 0.85;
            wDst = 0.15;
          }
          break;
        case "conversation_start":
        case "next_turn":
        case "reply_version":
        case "followup": {
          const nebA = src.nebulaTopic ?? nodeNebula?.get(src.id) ?? null;
          const nebB = dst.nebulaTopic ?? nodeNebula?.get(dst.id) ?? null;
          // Completely skip cross-nebula or long-range conversation springs so nebulae never tug together
          if (((nebA !== null || nebB !== null) && nebA !== nebB) || rawDist > 260) {
            continue;
          }
          rest = 34;
          k = 0.036;
          break;
        }
        case "tag_affinity":
          rest = 110;
          k = 0.014;
          break;
        default:
          break;
      }

      const dist = rawDist || 1;
      const disp = clamp(dist - rest, -90, 140) * k * alpha;
      const ux = dx / dist;
      const uy = dy / dist;

      src.vx += ux * disp * wSrc;
      src.vy += uy * disp * wSrc;
      dst.vx -= ux * disp * wDst;
      dst.vy -= uy * disp * wDst;
    }
  }

  // 3) Gentle semantic home gravity (ZERO radialStrength!)
  for (const n of activeNodes) {
    if (coreIds.has(n.id)) continue;
    const anchor = Number.isFinite(n.anchorStrength) ? n.anchorStrength : 0.05;
    if (anchor > 0 && Number.isFinite(n.homeX) && Number.isFinite(n.homeY)) {
      n.vx += (n.homeX - n.x) * anchor * alpha;
      n.vy += (n.homeY - n.y) * anchor * alpha;
    }
  }
}

/* ---------- 5. Single-Topic Focused Solar System Seeder ---------- */

/**
 * Entity-centric solar system layout for single-topic focus view (`TopicAtlas.focus`).
 * Places local non-core entities as well-spaced suns, orbits facts around their
 * connected entities, and clusters events beside their evidenced facts.
 *
 * @param {Array<object>} localNodes
 * @param {Map<string, Set<string>>} adjacency
 * @param {Map<string, object>} localById
 * @returns {number} layout radius
 */
export function seedFocusedTopicSolarSystem(localNodes, adjacency, localById) {
  if (!Array.isArray(localNodes) || localNodes.length === 0) return 180;

  const byId = localById instanceof Map ? localById : new Map(localNodes.map((n) => [n.id, n]));
  const { coreIds } = resolveBinaryCore(localNodes);

  const localDegree = (n) => {
    const adj = adjacency?.get(n.id);
    if (!adj) return Number(n.degree) || 0;
    let cnt = 0;
    for (const id of adj) {
      if (byId.has(id)) cnt += 1;
    }
    return cnt;
  };

  const suns = localNodes
    .filter((n) => n.kind === "entity" && !coreIds.has(n.id))
    .sort((a, b) => localDegree(b) - localDegree(a) || (Number(b.degree) || 0) - (Number(a.degree) || 0) || compareId(a.id, b.id));
  const coreLocal = localNodes
    .filter((n) => coreIds.has(n.id))
    .sort((a, b) => compareId(a.id, b.id));
  const planets = localNodes
    .filter((n) => n.kind === "fact" || n.kind === "note" || n.kind === "notebook" || n.kind === "episode")
    .sort((a, b) => localDegree(b) - localDegree(a) || compareId(a.id, b.id));
  const moons = localNodes
    .filter((n) => n.kind === "event" || n.kind === "conversation")
    .sort(
      (a, b) =>
        compareId(a.meta?.conversation_key || "", b.meta?.conversation_key || "") ||
        (Number(a.meta?.conversation_index) || 0) - (Number(b.meta?.conversation_index) || 0) ||
        compareId(a.id, b.id)
    );
  const others = localNodes.filter(
    (n) =>
      n.kind !== "entity" &&
      n.kind !== "fact" &&
      n.kind !== "note" &&
      n.kind !== "notebook" &&
      n.kind !== "episode" &&
      n.kind !== "event" &&
      n.kind !== "conversation"
  );

  // 1) Place local non-core entities as well-spaced suns
  const sunSet = new Set(suns.map((s) => s.id));
  const sunPos = suns.map((s, idx) => {
    if (idx === 0) return { node: s, x: 0, y: 0 };
    const r = 160 + 62 * Math.sqrt(idx);
    const ang = idx * GOLDEN_ANGLE + nodeSeed(s) * 0.25;
    return { node: s, x: Math.cos(ang) * r, y: Math.sin(ang) * r };
  });

  for (let iter = 0; iter < 40; iter += 1) {
    for (let i = 0; i < sunPos.length; i += 1) {
      for (let j = i + 1; j < sunPos.length; j += 1) {
        let dx = sunPos[j].x - sunPos[i].x;
        let dy = sunPos[j].y - sunPos[i].y;
        let dist = Math.hypot(dx, dy);
        const minDist = 158;
        if (dist < minDist) {
          if (dist < 1e-4) {
            const ang = (i * 1.618 + j * 0.73) * TAU;
            dx = Math.cos(ang);
            dy = Math.sin(ang);
            dist = 1;
          }
          const push = ((minDist - dist) * 0.4) / dist;
          sunPos[i].x -= dx * push;
          sunPos[i].y -= dy * push;
          sunPos[j].x += dx * push;
          sunPos[j].y += dy * push;
        }
      }
    }
  }

  // Re-center sun archipelago around (0, 0)
  if (sunPos.length >= 2) {
    const cx = sunPos.reduce((s, p) => s + p.x, 0) / sunPos.length;
    const cy = sunPos.reduce((s, p) => s + p.y, 0) / sunPos.length;
    for (const p of sunPos) {
      p.x -= cx;
      p.y -= cy;
    }
  }

  let sunMaxR = 0;
  for (const p of sunPos) {
    p.node.homeX = p.x;
    p.node.homeY = p.y;
    p.node.x = p.x;
    p.node.y = p.y;
    p.node.galaxyRole = "sun";
    const r = Math.hypot(p.x, p.y);
    if (r > sunMaxR) sunMaxR = r;
  }

  // 2) Place planets around connected local entities
  const entitySlot = new Map();
  const localAnchor = new Map();
  let freePlanetIdx = 0;

  for (const p of planets) {
    const nbrs = adjacency?.get(p.id);
    const connectedSuns = [];
    if (nbrs) {
      for (const nid of nbrs) {
        if (sunSet.has(nid)) connectedSuns.push(byId.get(nid));
      }
    }
    connectedSuns.sort((a, b) => compareId(a.id, b.id));

    if (connectedSuns.length === 1) {
      const E = connectedSuns[0];
      const slot = entitySlot.get(E.id) || 0;
      entitySlot.set(E.id, slot + 1);
      const r = 48 + 15 * Math.sqrt(slot);
      const ang = nodeSeed(E) * TAU + slot * GOLDEN_ANGLE;
      p.homeX = E.homeX + Math.cos(ang) * r;
      p.homeY = E.homeY + Math.sin(ang) * r;
      localAnchor.set(p.id, E);
    } else if (connectedSuns.length >= 2) {
      let sx = 0;
      let sy = 0;
      let sw = 0;
      let bestE = connectedSuns[0];
      let bestW = -1;
      for (const E of connectedSuns) {
        const w = 1 / Math.pow(Math.max(1, localDegree(E)), 0.55);
        sx += E.homeX * w;
        sy += E.homeY * w;
        sw += w;
        if (w > bestW) {
          bestW = w;
          bestE = E;
        }
      }
      const jitR = 14 + nodeSeed(p) * 16;
      const jitAng = hashString(`${p.id}:fjit`) * TAU;
      p.homeX = sx / sw + Math.cos(jitAng) * jitR;
      p.homeY = sy / sw + Math.sin(jitAng) * jitR;
      localAnchor.set(p.id, bestE);
    } else {
      const r = (sunPos.length > 0 ? sunMaxR + 72 : 34) + 26 * Math.sqrt(freePlanetIdx);
      const ang = freePlanetIdx * GOLDEN_ANGLE + nodeSeed(p) * 0.4;
      freePlanetIdx += 1;
      p.homeX = Math.cos(ang) * r;
      p.homeY = Math.sin(ang) * r;
    }
    p.x = p.homeX;
    p.y = p.homeY;
    p.galaxyRole = "planet";
  }

  // 3) Cluster events beside their evidenced facts (and conversations near their turns)
  const planetSet = new Set(planets.map((p) => p.id));
  const factMoonSlots = new Map();
  const placedMoons = new Set();
  const uncitedMoons = [];

  for (const m of moons) {
    if (m.kind !== "event") {
      uncitedMoons.push(m);
      continue;
    }
    const nbrs = adjacency?.get(m.id);
    const parentFacts = [];
    if (nbrs) {
      for (const nid of nbrs) {
        if (planetSet.has(nid)) {
          const pn = byId.get(nid);
          if (pn.kind === "fact" || pn.kind === "episode") parentFacts.push(pn);
        }
      }
    }
    parentFacts.sort((a, b) => (factMoonSlots.get(a.id) || 0) - (factMoonSlots.get(b.id) || 0) || compareId(a.id, b.id));

    if (parentFacts.length > 0) {
      const F = parentFacts[0];
      const E = localAnchor.get(F.id);
      const outAng = E
        ? Math.atan2(F.homeY - E.homeY, F.homeX - E.homeX)
        : Math.atan2(F.homeY || 1, F.homeX || 1);
      const slot = factMoonSlots.get(F.id) || 0;
      factMoonSlots.set(F.id, slot + 1);
      const fanSign = slot === 0 ? 0 : slot % 2 === 1 ? 1 : -1;
      const fanOff = clamp(fanSign * Math.ceil(slot / 2) * 0.44, -1.35, 1.35);
      const rMoon = clamp(28 + Math.sqrt(slot) * 8 + nodeSeed(m) * 6, 28, 52);
      m.homeX = F.homeX + Math.cos(outAng + fanOff) * rMoon;
      m.homeY = F.homeY + Math.sin(outAng + fanOff) * rMoon;
      m.x = m.homeX;
      m.y = m.homeY;
      m.galaxyRole = "moon";
      placedMoons.add(m.id);
    } else {
      uncitedMoons.push(m);
    }
  }

  let freeMoonIdx = 0;
  let curMaxR = 0;
  for (const n of [...suns, ...planets]) {
    const r = Math.hypot(n.homeX || 0, n.homeY || 0);
    if (r > curMaxR) curMaxR = r;
  }
  for (const id of placedMoons) {
    const n = byId.get(id);
    const r = Math.hypot(n.homeX || 0, n.homeY || 0);
    if (r > curMaxR) curMaxR = r;
  }

  for (const m of uncitedMoons) {
    const nbrs = adjacency?.get(m.id);
    let sx = 0;
    let sy = 0;
    let cnt = 0;
    if (nbrs) {
      for (const nid of nbrs) {
        if (placedMoons.has(nid)) {
          const pn = byId.get(nid);
          sx += pn.homeX;
          sy += pn.homeY;
          cnt += 1;
        }
      }
    }
    if (cnt > 0) {
      const ang = nodeSeed(m) * TAU;
      const rad = 24 + (freeMoonIdx % 3) * 8;
      m.homeX = sx / cnt + Math.cos(ang) * rad;
      m.homeY = sy / cnt + Math.sin(ang) * rad;
    } else {
      const r = Math.max(90, curMaxR + 42) + 18 * Math.sqrt(freeMoonIdx);
      const ang = freeMoonIdx * GOLDEN_ANGLE + nodeSeed(m) * 0.4;
      m.homeX = Math.cos(ang) * r;
      m.homeY = Math.sin(ang) * r;
    }
    freeMoonIdx += 1;
    m.x = m.homeX;
    m.y = m.homeY;
    m.galaxyRole = "moon";
    placedMoons.add(m.id);
  }

  // 4) Place any local core protagonists or remaining nodes cleanly at outer rim
  let maxR = 0;
  for (const n of localNodes) {
    if (Number.isFinite(n.homeX) && Number.isFinite(n.homeY)) {
      const r = Math.hypot(n.homeX, n.homeY);
      if (r > maxR) maxR = r;
    }
  }

  const tailNodes = [...coreLocal, ...others];
  for (let i = 0; i < tailNodes.length; i += 1) {
    const n = tailNodes[i];
    const r = suns.length === 0 && tailNodes.length === 1 ? 0 : Math.max(120, maxR + 68);
    const ang = -0.42 + (i * TAU) / Math.max(1, tailNodes.length);
    n.homeX = Math.cos(ang) * r;
    n.homeY = Math.sin(ang) * r;
    n.x = n.homeX;
    n.y = n.homeY;
    n.galaxyRole = coreIds.has(n.id) ? "core" : "planet";
  }

  // Finalize uniform fields & return layout radius
  let finalMaxR = 0;
  for (const n of localNodes) {
    n.x = n.homeX;
    n.y = n.homeY;
    n.orbit = Math.hypot(n.homeX, n.homeY);
    n.radialStrength = 0;
    n.anchorStrength = n.orbit === 0 ? 0.55 : 0.16;
    if (!Number.isFinite(n.vx)) n.vx = 0;
    if (!Number.isFinite(n.vy)) n.vy = 0;
    if (n.orbit > finalMaxR) finalMaxR = n.orbit;
  }

  return Math.max(180, Math.round(finalMaxR + 48));
}
