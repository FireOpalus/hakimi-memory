/**
 * Hakimi Memory — Binary Supermassive Black Hole & Continuous Semantic Galaxy Layout Engine.
 *
 * Pure ES module with ZERO DOM/window/document dependencies so it runs identically
 * in browsers and Node.js (`node --test`). Never mutates `topicMap` or input arrays.
 */

const TAU = Math.PI * 2;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));

const NEBULA_HUES = [196, 268, 33, 158, 338, 218, 48, 294, 178, 12, 86, 312, 140, 244];

const CORE_BOISER_PRIMARY = "boiser";
const CORE_BOISER_ALIASES = new Set(["主人"]);
const CORE_HAKIMI_PRIMARY = "哈基米";
const CORE_HAKIMI_ALIASES = new Set(["hakimi", "咕咕噜·吉米尼·吉米奈", "吉米奈"]);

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

function isZone2(node) {
  return Boolean(node) && node.kind !== "session" && (node.zone === undefined || node.zone === 2);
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

  const sameName = new Map();
  for (const neb of nebulae) {
    const entries = [...(perNebula.get(neb)?.values() || [])];
    const score = (t) =>
      t.count * Math.log(1 + Math.max(1, totalDocs) / Math.max(1, globalDf.get(t.key) || 1)) * (t.isEntity ? 1.15 : 1.0);
    entries.sort((a, b) => score(b) - score(a) || compareId(a.key, b.key));
    neb.terms = entries.slice(0, 4).map((t) => t.name);
    neb.name = neb.terms[0] || `星云 ${neb.slot + 1}`;
    const nameKey = neb.name.toLowerCase();
    let list = sameName.get(nameKey);
    if (!list) {
      list = [];
      sameName.set(nameKey, list);
    }
    list.push(neb);
  }

  for (const group of sameName.values()) {
    if (group.length < 2) continue;
    group.forEach((neb, i) => {
      neb.name = `${neb.name} ${i + 1}`;
    });
  }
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
  if (!Array.isArray(members) || members.length < 22) return null;

  const activeFacts = [];
  const topicEntities = [];
  for (const n of members) {
    if (n.kind === "fact" && n.is_active !== false && !n.superseded_by) {
      activeFacts.push(n);
    } else if (n.kind === "entity" && !coreIds.has(n.id)) {
      topicEntities.push(n);
    }
  }
  if (activeFacts.length < 16 || topicEntities.length < 6) return null;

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

  // Rank topic entities by local active-fact degree (require >= 2 active facts for a valid seed hub)
  const localFactDeg = (e) => entActiveFacts.get(e.id)?.size || 0;
  const rankedEntities = topicEntities
    .filter((e) => localFactDeg(e) >= 2)
    .sort((a, b) => localFactDeg(b) - localFactDeg(a) || effDegree(b) - effDegree(a) || compareId(a.id, b.id));

  if (rankedEntities.length < 2) return null;

  // Find the 2 highest-degree entities (eA, eB) with cooc(eA, eB) === 0 and neighbor Jaccard < 0.08
  const scanLimit = Math.min(rankedEntities.length, 28);
  let seedA = null;
  let seedB = null;
  let bestPairScore = -1;
  let bestMinDeg = -1;

  for (let i = 0; i < scanLimit; i += 1) {
    const eA = rankedEntities[i];
    const degA = localFactDeg(eA);
    const nbrA = cooc.get(eA.id);
    for (let j = i + 1; j < scanLimit; j += 1) {
      const eB = rankedEntities[j];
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
      if (jaccard >= 0.08) continue;

      const degB = localFactDeg(eB);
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
    // Pass 3: deterministic seed fallback for truly isolated nodes
    for (const u of stillUnresolved) {
      if (sideOfIdx[u] === -1) {
        sideOfIdx[u] = nodeSeed(sortedMembers[u]) < 0.5 ? 0 : 1;
      }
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

  if (activeFactsA < 6 || activeFactsB < 6) return null;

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

function positionNebulaCenters(nebulae, topicMap, affinityNorm, rNebula, baseAngle, minNebulaR = 500, coreScale = 1.0) {
  const m = nebulae.length;
  if (m === 0) return;

  // Estimate nebula core radius primarily from sun/planet members (not letting 2,000+ moons bloat estRadii)
  const estRadii = nebulae.map((g) => {
    let coreCount = 0;
    let moonCount = 0;
    for (const n of g.members) {
      if (n.kind === "event" || n.kind === "conversation") moonCount += 1;
      else coreCount += 1;
    }
    const effSize = Math.max(1, coreCount + moonCount * 0.12);
    return clamp(140 + Math.sqrt(effSize) * 26, 155, 355);
  });

  const dustLane = Math.round(185 * coreScale);
  const affinityPad = Math.round(70 * coreScale);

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

    // Deterministic repulsion relaxation preserving relative semantic proximity & generous dark dust lanes
    for (let iter = 0; iter < 95; iter += 1) {
      const dxArr = new Float64Array(m);
      const dyArr = new Float64Array(m);
      for (let i = 0; i < m; i += 1) {
        for (let j = i + 1; j < m; j += 1) {
          let dx = nebulae[j].x - nebulae[i].x;
          let dy = nebulae[j].y - nebulae[i].y;
          let dist = Math.hypot(dx, dy);
          const minDist = estRadii[i] + estRadii[j] + dustLane;
          if (dist < minDist) {
            if (dist < 1e-4) {
              const ang = (i * 1.6180339 + j * 0.731) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              dist = 1;
            }
            const push = ((minDist - dist) * 0.44) / dist;
            dxArr[i] -= dx * push;
            dyArr[i] -= dy * push;
            dxArr[j] += dx * push;
            dyArr[j] += dy * push;
          }
        }
      }

      // Mild semantic loyalty during early iterations so topology never flips
      const loyalty = iter < 50 ? 0.045 * (1 - iter / 50) : 0;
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
      }
    }
  } else {
    // Live DX4600 v1 topic_map or fallback communities: circular seriation + organic multi-depth spiral arms
    const order = seriateTopicsCircular(nebulae, affinityNorm);
    const sizes = nebulae.map((g) => g.members.length);
    const minSize = Math.min(...sizes);
    const maxSize = Math.max(...sizes);

    // Allocate angular wedge proportional to estimated radius so larger nebulae breathe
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

    // Affinity-guided attraction + strict dark-dust-lane separation
    for (let iter = 0; iter < 95; iter += 1) {
      const dxArr = new Float64Array(m);
      const dyArr = new Float64Array(m);

      for (let i = 0; i < m; i += 1) {
        for (let j = i + 1; j < m; j += 1) {
          let dx = nebulae[j].x - nebulae[i].x;
          let dy = nebulae[j].y - nebulae[i].y;
          let dist = Math.hypot(dx, dy);
          const minDist = estRadii[i] + estRadii[j] + dustLane;
          const aff = affinityNorm[i][j];

          if (dist < minDist) {
            if (dist < 1e-4) {
              const ang = (i * 1.6180339 + j * 0.731) * TAU;
              dx = Math.cos(ang);
              dy = Math.sin(ang);
              dist = 1;
            }
            const push = ((minDist - dist) * 0.45) / dist;
            dxArr[i] -= dx * push;
            dyArr[i] -= dy * push;
            dxArr[j] += dx * push;
            dyArr[j] += dy * push;
          } else if (iter < 60 && aff > 0.05) {
            const desired = minDist + affinityPad;
            if (dist > desired) {
              const pull = ((dist - desired) * 0.085 * aff) / dist;
              dxArr[i] += dx * pull;
              dyArr[i] += dy * pull;
              dxArr[j] -= dx * pull;
              dyArr[j] -= dy * pull;
            }
          } else if (iter < 55 && aff <= 0.02) {
            const orthoFloor = minDist * 1.32;
            if (dist < orthoFloor) {
              const push = ((orthoFloor - dist) * 0.14) / Math.max(1, dist);
              dxArr[i] -= dx * push;
              dyArr[i] -= dy * push;
              dxArr[j] += dx * push;
              dyArr[j] += dy * push;
            }
          }
        }
      }

      for (let i = 0; i < m; i += 1) {
        nebulae[i].x += dxArr[i];
        nebulae[i].y += dyArr[i];
        const [px, py] = pushOutsideRadius(
          nebulae[i].x,
          nebulae[i].y,
          minNebulaR,
          baseAngle + (i * TAU) / Math.max(1, m)
        );
        nebulae[i].x = px;
        nebulae[i].y = py;
      }
    }
  }

  for (let i = 0; i < m; i += 1) {
    nebulae[i].rx = estRadii[i];
    nebulae[i].ry = estRadii[i];
  }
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
export function seedSemanticGalaxy(nodes, edges, topicMap, previous = new Map(), options = {}) {
  const prevMap = previous instanceof Map ? previous : new Map();
  const nodeCount = Array.isArray(nodes) ? nodes.length : 0;
  const coreScale = clamp(Math.pow(Math.max(1, nodeCount) / 260, 0.30), 1.0, 2.05);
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

  if (!Array.isArray(nodes) || nodes.length === 0) {
    return {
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
    };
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

  for (const e of Array.isArray(edges) ? edges : []) {
    if (!e || e.xray_only || e.kind === "episode_thread") continue;
    const [srcId, dstId] = resolveEdgeEndpointIds(e);
    const src = nodeById.get(srcId);
    const dst = nodeById.get(dstId);
    if (!src || !dst || src === dst) continue;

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

    // Entity connections (has_entity or tag_affinity to an entity)
    if (e.kind === "has_entity" || e.kind === "tag_affinity") {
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

  // Also index conversation membership via meta.conversation_key
  for (const n of nodes) {
    if (n.kind === "event" && n.meta?.conversation_key) {
      const cid = `conversation:${n.meta.conversation_key}`;
      if (nodeById.has(cid)) {
        addMapSet(convToEvents, cid, n.id);
        if (!eventToConv.has(n.id)) eventToConv.set(n.id, cid);
      }
    }
  }

  const effDegree = (n) => Math.max(Number(n?.degree) || 0, allAdj.get(n?.id)?.size || 0);

  // Step 3: Partition into Zones A, B, C, D
  const sessionNodes = [];
  const coronaSet = new Set();
  const coronaNodes = [];
  const zoneCNodes = [];

  // Pass 1 for Zone B: notebooks without domain entity + facts connecting ONLY to coreIds
  for (const n of nodes) {
    if (coreIds.has(n.id)) continue;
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
    ev.anchorStrength = 0.09;
    ev.chargeScale = 0.65;
    ev.radialStrength = 0;
  }

  // ---------- Zone C: Continuous Semantic Nebulae & Entity Solar Systems ----------
  const nodeNebula = new Map();
  const entityAnchor = new Map();
  const nebulae = [];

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

    const finalBuckets = [];
    const MAX_ACTIVE_TOPICS = 14;
    while (fissionQueue.length > 0) {
      const bucket = fissionQueue.shift();
      const totalActiveNow = finalBuckets.length + fissionQueue.length + 1;
      let split = null;
      if (totalActiveNow < MAX_ACTIVE_TOPICS && (bucket.splitDepth || 0) < 2) {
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
        finalBuckets.push(bucket);
      }
    }

    // Build stable nebula descriptors with unique keys & indices
    const usedIndices = new Set();
    let nextSynthIndex = activeTopicIndices.reduce((mx, v) => Math.max(mx, v), -1) + 1;
    const topicKeyToLocal = new Map();
    finalBuckets.forEach((b, slot) => {
      let idx = b.origIndex;
      if (usedIndices.has(idx)) {
        idx = nextSynthIndex;
        nextSynthIndex += 1;
      }
      usedIndices.add(idx);
      topicKeyToLocal.set(b.key, slot);
      nebulae.push({
        key: b.key,
        index: idx,
        slot,
        _sourceIndex: b.origIndex,
        _topicCoord: b.coord,
        name: "",
        terms: [],
        hue: NEBULA_HUES[slot % NEBULA_HUES.length],
        x: 0,
        y: 0,
        rx: 180,
        ry: 180,
        count: 0,
        primaryEntities: [],
        members: b.members,
      });
    });

    // C1b. Compute clean TF-IDF titles
    computeNebulaTitles(nebulae, nodeToDomainEntities, nodeById);

    // C1c. Position nebula centers (via backend topic_coords or organic spiral-arm affinity seriation)
    const minNebulaR = coronaOuter + Math.round(260 * coreScale);
    const rNebula = clamp(minNebulaR + 380 + Math.sqrt(nodes.length) * 34, 860, 3200);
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
      const maxSpread = Math.max(85, homeNeb.rx * 0.78);

      if (sumW > 0) {
        sx = sumX / sumW;
        sy = sumY / sumW;
        // Spread sibling single-nebula entities cleanly inside their nebula island
        if (!isBridge) {
          const rawSpreadR = hasAnyNodeCoord
            ? slot === 0
              ? 12
              : 30 + Math.sqrt(slot) * 24
            : slot === 0
              ? 18
              : 68 + Math.sqrt(slot) * 44;
          const spreadR = Math.min(maxSpread, rawSpreadR);
          const spreadAng = slot * GOLDEN_ANGLE + nodeSeed(ent) * TAU;
          sx += Math.cos(spreadAng) * spreadR;
          sy += Math.sin(spreadAng) * spreadR;
        } else {
          const jAng = nodeSeed(ent) * TAU;
          sx += Math.cos(jAng) * 14;
          sy += Math.sin(jAng) * 14;
        }
      } else {
        const spreadR = Math.min(maxSpread, slot === 0 ? 24 : 74 + Math.sqrt(slot) * 40);
        const spreadAng = slot * GOLDEN_ANGLE + nodeSeed(ent) * TAU;
        sx = homeNeb.x + Math.cos(spreadAng) * spreadR;
        sy = homeNeb.y + Math.sin(spreadAng) * spreadR;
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

        // Keep non-bridge suns cohesive inside their own nebula island so dark dust lanes stay clean
        if (!s.isBridge && s.homeNeb) {
          const ndx = s.x - s.homeNeb.x;
          const ndy = s.y - s.homeNeb.y;
          const nd = Math.hypot(ndx, ndy);
          const maxSunR = Math.max(120, s.homeNeb.rx * 0.96);
          if (nd > maxSunR && nd > 1e-4) {
            const pull = ((nd - maxSunR) * 0.24) / nd;
            s.x -= ndx * pull;
            s.y -= ndy * pull;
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

      const usedAngles = [];
      for (let slotIdx = 0; slotIdx < items.length; slotIdx += 1) {
        const { p, proj, semAng } = items[slotIdx];
        const rPlanet = 42 + 13 * Math.sqrt(slotIdx);
        let angle = semAng !== null ? semAng : baseSeedAngle + slotIdx * GOLDEN_ANGLE;

        // Nudge angle cleanly if colliding with a prior planet at nearly identical angle
        if (semAng !== null && usedAngles.length > 0) {
          for (let tries = 0; tries < 10; tries += 1) {
            const tooClose = usedAngles.some((ua) => {
              const diff = Math.abs(Math.atan2(Math.sin(angle - ua), Math.cos(angle - ua)));
              return diff < 0.34;
            });
            if (!tooClose) break;
            angle += 0.36;
          }
        }
        usedAngles.push(angle);

        let px = E.homeX + Math.cos(angle) * rPlanet;
        let py = E.homeY + Math.sin(angle) * rPlanet;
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
    const nebulaFreeSlot = new Map();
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
        // 0 non-core entities: check tag_affinity to a placed Zone C fact first, else semantic coord / nebula spiral
        const linkedFacts = [...(tagFactLinks.get(p.id) || [])]
          .map((fid) => nodeById.get(fid))
          .filter((fn) => fn && Number.isFinite(fn.homeX) && !coronaSet.has(fn.id));

        if (linkedFacts.length > 0) {
          const f0 = linkedFacts[0];
          const ang = hashString(`${p.id}:tag`) * TAU;
          const rad = 44 + nodeSeed(p) * 20;
          px = f0.homeX + Math.cos(ang) * rad;
          py = f0.homeY + Math.sin(ang) * rad;
        } else if (proj.hasCoord) {
          const jAng = hashString(`${p.id}:nc`) * TAU;
          px = proj.x + Math.cos(jAng) * 14;
          py = proj.y + Math.sin(jAng) * 14;
        } else {
          const neb = proj.nebula || nebulae[0];
          const slot = nebulaFreeSlot.get(neb.key) || 0;
          nebulaFreeSlot.set(neb.key, slot + 1);
          const rLocal = Math.min((neb.rx || 180) * 0.72, 38 + 18 * Math.sqrt(slot));
          const ang = slot * GOLDEN_ANGLE + nodeSeed(p) * 0.5;
          px = neb.x + Math.cos(ang) * rLocal;
          py = neb.y + Math.sin(ang) * rLocal;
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
    const moonChargeScale = nodes.length > 1500 ? 0.08 : 0.11;
    const moonAnchorStrength = 0.115;

    // Soft radial fold keeps uncited moons nestled naturally within neb.rx * maxFrac (zero ring artifact!)
    const clampToNebula = (x, y, neb, maxFrac, seed) => {
      if (!neb) return [x, y];
      const maxR = Math.max(48, (neb.rx || 180) * maxFrac);
      const dx = x - neb.x;
      const dy = y - neb.y;
      const d = Math.hypot(dx, dy);
      if (d <= maxR) return [x, y];
      const foldedR = maxR * (0.46 + 0.52 * Math.sqrt(clamp(seed, 0, 1)));
      return [neb.x + (dx / d) * foldedR, neb.y + (dy / d) * foldedR];
    };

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

    const nebulaConvSlot = new Map();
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
        const [cx, cy] = clampToNebula(sumX / count, sumY / count, bestNeb, 0.72, hashString(cid));
        convCentroids.set(cid, { x: cx, y: cy, nebKey: bestNebKey, hasCited: true });
      } else {
        const convNode = nodeById.get(cid);
        const refNode = convNode || (evIds.length ? nodeById.get(evIds[0]) : null);
        const proj = refNode
          ? projectNodeSemanticPos(refNode)
          : { x: nebulae[0].x, y: nebulae[0].y, nebula: nebulae[0], hasCoord: false };
        const neb = proj.nebula || nebulae[0];
        const slot = nebulaConvSlot.get(neb.key) || 0;
        nebulaConvSlot.set(neb.key, slot + 1);
        const ang = slot * GOLDEN_ANGLE + hashString(cid) * 0.6;
        const rimR = Math.min(neb.rx * 0.64, neb.rx * 0.24 + Math.sqrt(slot + 1) * 18);
        let cx = proj.hasCoord ? proj.x : neb.x + Math.cos(ang) * rimR;
        let cy = proj.hasCoord ? proj.y : neb.y + Math.sin(ang) * rimR;
        [cx, cy] = clampToNebula(cx, cy, neb, 0.72, hashString(cid));
        [cx, cy] = pushOutsideRadius(cx, cy, MOON_MIN_R, Math.atan2(neb.y, neb.x));
        convCentroids.set(cid, { x: cx, y: cy, nebKey: neb.key, hasCited: false });
      }
    }

    // Place conversation header nodes
    for (const conv of zoneCConvs) {
      const info = convCentroids.get(conv.id);
      const nebKey = info?.nebKey || projectNodeSemanticPos(conv).nebula.key;
      const homeNeb = nebulaByKey.get(nebKey) || nebulae[0];
      const ang = hashString(`${conv.id}:hdr`) * TAU;
      const offset = info?.hasCited ? 22 : 12;
      let cx = (info ? info.x : homeNeb.x) + Math.cos(ang) * offset;
      let cy = (info ? info.y : homeNeb.y) + Math.sin(ang) * offset;
      [cx, cy] = clampToNebula(cx, cy, homeNeb, 0.72, nodeSeed(conv));
      [cx, cy] = pushOutsideRadius(cx, cy, MOON_MIN_R, ang);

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

    // C4b. Place uncited events compactly inside their home nebula (strictly clamped within neb.rx * 0.72)
    const convUncitedSlot = new Map();
    const nebUncitedSlot = new Map();

    for (const ev of uncitedEvents) {
      const cid = eventToConv.get(ev.id);
      const info = cid ? convCentroids.get(cid) : null;
      const ownKeys = nodeTopicKeyList.get(ev.id);
      const ownNebKey = ownKeys?.length && nebulaByKey.has(ownKeys[0]) ? ownKeys[0] : null;
      let mx;
      let my;
      let nebKey;

      // Prefer an already-placed immediate sequential neighbor in the SAME nebula
      let placedNeighbor = null;
      const seqNbrs = eventSeqAdj.get(ev.id);
      if (seqNbrs) {
        for (const nid of seqNbrs) {
          if (!placedEventIds.has(nid)) continue;
          const cand = nodeById.get(nid);
          if (ownNebKey && cand.nebulaTopic && cand.nebulaTopic !== ownNebKey) continue;
          placedNeighbor = cand;
          break;
        }
      }

      if (placedNeighbor) {
        const slot = convUncitedSlot.get(placedNeighbor.id) || 0;
        convUncitedSlot.set(placedNeighbor.id, slot + 1);
        const ang = slot * GOLDEN_ANGLE + nodeSeed(ev) * TAU;
        const rad = 18 + Math.min(48, Math.sqrt(slot + 1) * 9);
        mx = placedNeighbor.homeX + Math.cos(ang) * rad;
        my = placedNeighbor.homeY + Math.sin(ang) * rad;
        nebKey = placedNeighbor.nebulaTopic || ownNebKey || info?.nebKey || nebulae[0].key;
      } else if (info && (!ownNebKey || info.nebKey === ownNebKey)) {
        const slot = convUncitedSlot.get(cid) || 0;
        convUncitedSlot.set(cid, slot + 1);
        const ang = slot * GOLDEN_ANGLE + nodeSeed(ev) * 0.4;
        const rad = 18 + Math.min(54, Math.sqrt(slot + 1) * 10);
        mx = info.x + Math.cos(ang) * rad;
        my = info.y + Math.sin(ang) * rad;
        nebKey = info.nebKey;
      } else {
        const proj = projectNodeSemanticPos(ev);
        const neb = (ownNebKey && nebulaByKey.get(ownNebKey)) || proj.nebula || nebulae[0];
        nebKey = neb.key;
        if (proj.hasCoord && proj.nebula.key === neb.key) {
          const ang = nodeSeed(ev) * TAU;
          mx = proj.x + Math.cos(ang) * 14;
          my = proj.y + Math.sin(ang) * 14;
        } else {
          const slot = nebUncitedSlot.get(neb.key) || 0;
          nebUncitedSlot.set(neb.key, slot + 1);
          const ang = slot * GOLDEN_ANGLE + nodeSeed(ev) * 0.4;
          const rad = Math.min(neb.rx * 0.68, neb.rx * 0.22 + Math.sqrt(slot + 1) * 14);
          mx = neb.x + Math.cos(ang) * rad;
          my = neb.y + Math.sin(ang) * rad;
        }
      }

      const homeNeb = nebulaByKey.get(nebKey) || nebulae[0];
      [mx, my] = clampToNebula(mx, my, homeNeb, 0.72, nodeSeed(ev));
      [mx, my] = pushOutsideRadius(mx, my, MOON_MIN_R, Math.atan2(my || 1, mx || 1));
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

    // Recompute final nebula bounding ellipses from actual placed Zone C nodes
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

      if (members.length > 0) {
        let sumX = 0;
        let sumY = 0;
        let sumW = 0;
        for (const n of members) {
          const w = n.galaxyRole === "sun" ? 2.4 : n.galaxyRole === "planet" ? 1.2 : 0.45;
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

        const absDx = [];
        const absDy = [];
        let varX = 0;
        let varY = 0;
        for (const n of members) {
          const dx = Math.abs(n.homeX - neb.x);
          const dy = Math.abs(n.homeY - neb.y);
          absDx.push(dx);
          absDy.push(dy);
          varX += dx * dx;
          varY += dy * dy;
        }
        absDx.sort((a, b) => a - b);
        absDy.sort((a, b) => a - b);
        const p90Idx = Math.min(members.length - 1, Math.floor(members.length * 0.9));
        const stdX = Math.sqrt(varX / members.length);
        const stdY = Math.sqrt(varY / members.length);
        const maxHaloR = Math.min(480, Math.round((initialEstRx.get(neb.key) || 340) * 1.32));
        let rx = clamp(Math.max(stdX * 1.48 + 82, absDx[p90Idx] + 58), 130, maxHaloR);
        let ry = clamp(Math.max(stdY * 1.48 + 82, absDy[p90Idx] + 58), 130, maxHaloR);
        // Keep organic astronomical aspect ratio
        if (rx > ry * 1.45) ry = rx / 1.45;
        else if (ry > rx * 1.45) rx = ry / 1.45;
        neb.rx = Math.round(rx);
        neb.ry = Math.round(ry);
      }
      // Remove internal temporary fields before exposing clean public object
      delete neb.members;
      delete neb.slot;
      delete neb._sourceIndex;
      delete neb._topicCoord;
    }
  }

  // Compute main galactic chartRadius before placing Zone D outer sessions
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
  const chartRadius = Math.max(620, Math.round(maxZoneR + 75));

  // ---------- Zone D: Zone 1 Group Sessions (`galaxyRole = "satellite_session"`) ----------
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
    s.anchorStrength = 0.16;
    s.chargeScale = 0.8;
    s.radialStrength = 0;
  }

  // ---------- Preserve Previous Positions & Pins + Enforce radialStrength = 0 ----------
  for (const n of nodes) {
    n.radialStrength = 0;
    if (!Number.isFinite(n.vx)) n.vx = 0;
    if (!Number.isFinite(n.vy)) n.vy = 0;
    const prev = prevMap.get(n.id);
    if (prev) {
      if (Number.isFinite(prev.x)) n.x = prev.x;
      if (Number.isFinite(prev.y)) n.y = prev.y;
      if (prev.pinnedPos) {
        n.pinnedPos = true;
        n.fx = Number.isFinite(prev.fx) ? prev.fx : n.x;
        n.fy = Number.isFinite(prev.fy) ? prev.fy : n.y;
      }
    }
  }

  return {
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
  };
}

/* ---------- 3. Binary Core Orbital Stepping ---------- */

/**
 * Advance unpinned binary black hole core protagonists smoothly along their binary orbit.
 *
 * @param {object} galaxyState
 * @param {number} clockSeconds
 * @param {boolean} [reducedMotion=false]
 * @param {boolean} [physicsPaused=false]
 */
export function stepBinaryCoreOrbit(galaxyState, clockSeconds, reducedMotion = false, physicsPaused = false) {
  const core = galaxyState?.core;
  if (!core) return 0;

  const t = Number.isFinite(clockSeconds) ? clockSeconds : 0;
  const theta = core.baseAngle + (reducedMotion || physicsPaused ? 0 : t * core.omega);
  core.currentAngle = theta;

  const r = Number.isFinite(core.binaryRadius) ? core.binaryRadius : 0;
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
 */
export function applyGalaxyForces(activeNodes, edges, galaxyState, alpha) {
  if (!Array.isArray(activeNodes) || activeNodes.length === 0) return;
  if (!Number.isFinite(alpha) || alpha <= 0) return;

  const core = galaxyState?.core;
  const coreIds = core?.coreIds instanceof Set ? core.coreIds : new Set();
  const exclusionRadius = Number.isFinite(core?.exclusionRadius) ? core.exclusionRadius : 220;
  const nodeNebula = galaxyState?.nodeNebula;

  const activeById = new Map();
  for (const n of activeNodes) {
    if (!Number.isFinite(n.vx)) n.vx = 0;
    if (!Number.isFinite(n.vy)) n.vy = 0;
    activeById.set(n.id, n);
  }

  // 1) Event Horizon Exclusion Barrier & Soft Outer Galactic Containment
  const outerLimit =
    Number.isFinite(galaxyState?.chartRadius) && galaxyState.chartRadius > 0
      ? galaxyState.chartRadius * 1.05
      : 0;

  for (const n of activeNodes) {
    if (coreIds.has(n.id)) continue;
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
    } else if (outerLimit > 0 && n.galaxyRole !== "satellite_session" && isZone2(n)) {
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
      if (!e || e.xray_only || e.kind === "episode_thread") continue;
      const [srcId, dstId] = resolveEdgeEndpointIds(e);
      if (!srcId || !dstId || srcId === dstId) continue;
      if (coreIds.has(srcId) || coreIds.has(dstId)) continue;

      const src = activeById.get(srcId);
      const dst = activeById.get(dstId);
      if (!src || !dst) continue;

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
