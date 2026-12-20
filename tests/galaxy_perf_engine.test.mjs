import assert from "node:assert/strict";
import test from "node:test";

import { activityWindow } from "../src/hakimi_memory/inspector_ui/activity_window.js";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import {
  applyGalaxyForces,
  seedSemanticGalaxy,
  shouldPreserveUnpinnedGalaxyPos,
} from "../src/hakimi_memory/inspector_ui/galaxy_layout.js";
import {
  computeAdaptiveDpr,
  ScreenOccupancyGrid,
  SpatialNodeGrid,
} from "../src/hakimi_memory/inspector_ui/spatial_index.js";
import {
  computeGalaxyLayoutSnapshot,
  GalaxyLayoutWorkerClient,
  hydrateGalaxyLayoutSnapshot,
  NODE_COORD_STRIDE,
} from "../src/hakimi_memory/inspector_ui/galaxy_worker_client.js";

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

function hashString(str) {
  let h = 2166136261;
  const s = String(str ?? "");
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function makeNode(id, kind, extra = {}) {
  const [, raw = id] = id.split(":");
  return {
    id,
    raw_id: raw,
    kind,
    zone:
      kind === "session"
        ? 1
        : kind === "self_fact"
          ? "self"
          : kind === "public_experience"
            ? 0
            : kind === "knowledge_card" || kind === "knowledge_doc"
              ? 4
              : 2,
    label: kind === "entity" ? `@${raw}` : raw,
    degree: 2,
    heat: 2,
    is_active: true,
    tags: [],
    entities: [],
    meta: {},
    radius: kind === "entity" ? 14 : kind === "event" ? 8 : 10,
    ...extra,
  };
}

function makeEdge(source, target, kind, extra = {}) {
  return { id: `${source}->${target}:${kind}`, source, target, kind, ...extra };
}

function buildRichGalaxyFixture({ includeEvents = true } = {}) {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 42 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 40 }),
    // Inner corona
    makeNode("notebook:contract", "notebook", { label: "核心约定", pinned: true, degree: 2 }),
    makeNode("fact:bond1", "fact", {
      label: "BOISER与哈基米的羁绊",
      entities: ["BOISER", "哈基米"],
      degree: 3,
    }),
    // Coalescing umbrella project hub (Topics 0 + 1 -> 1 unified nebula with 2 subClusters)
    makeNode("entity:hm", "entity", {
      label: "@hakimi-memory",
      degree: 24,
      meta: { entity_name: "hakimi-memory" },
    }),
    makeNode("entity:dx4600", "entity", { label: "@DX4600", degree: 12, meta: { entity_name: "DX4600" } }),
    makeNode("entity:fts5", "entity", { label: "@SQLite FTS5", degree: 10, meta: { entity_name: "SQLite FTS5" } }),
    makeNode("entity:agy", "entity", { label: "@Antigravity", degree: 11, meta: { entity_name: "Antigravity" } }),
    makeNode("entity:mcp", "entity", { label: "@MCP", degree: 8, meta: { entity_name: "MCP" } }),
    // Topic 2: Sefa Novel
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 10, meta: { entity_name: "Sefa" } }),
    makeNode("entity:tavern", "entity", { label: "@火漆信匣", degree: 7, meta: { entity_name: "火漆信匣" } }),
    // Zone S: Self facts (creates organic Self nebula)
    makeNode("self:mc_1", "self_fact", {
      label: "MC 自主探险搭建小屋",
      source: "minecraft",
      visibility_tier: "self_personal",
      heat: 4,
      degree: 2,
      meta: { source: "minecraft", visibility_tier: "self_personal" },
    }),
    makeNode("self:mc_2", "self_fact", {
      label: "MC 下矿采集钻石",
      source: "minecraft",
      visibility_tier: "self_personal",
      heat: 3,
      degree: 1,
      meta: { source: "minecraft", visibility_tier: "self_personal" },
    }),
    makeNode("self:mc_3", "self_fact", {
      label: "MC 夜晚巡逻观察星空",
      source: "minecraft",
      visibility_tier: "self_personal",
      heat: 2,
      degree: 1,
      meta: { source: "minecraft", visibility_tier: "self_personal" },
    }),
    // Zone 1: Sessions
    makeNode("session:qq1", "session", { label: "QQ群聊", degree: 1 }),
    // Zone 0: Public experience
    makeNode("pub:world1", "public_experience", { label: "公开见闻", degree: 1 }),
    // Zone K: Knowledge Vault nodes
    makeNode("knowledge_card:kc_mem", "knowledge_card", {
      label: "SQLite WAL 架构总结",
      category: "architecture",
      meta: { category: "architecture", primary_topic_id: 0, origin: "auto_distilled" },
    }),
    makeNode("knowledge_doc:kd_sefa", "knowledge_doc", {
      label: "Sefa 设定集.md",
      category: "concept",
      meta: { category: "concept", primary_topic_id: 2, origin: "imported_file", modality: "markdown" },
    }),
  ];

  const edges = [
    makeEdge("fact:bond1", "entity:boiser", "has_entity"),
    makeEdge("fact:bond1", "entity:hakimi", "has_entity"),
    makeEdge("knowledge_card:kc_mem", "entity:dx4600", "knowledge_entity"),
    makeEdge("knowledge_doc:kd_sefa", "entity:sefa", "knowledge_entity"),
  ];

  const by_node = {
    "entity:hm": [0, 1],
    "entity:dx4600": [0],
    "entity:fts5": [0],
    "entity:agy": [1],
    "entity:mcp": [1],
    "entity:sefa": [2],
    "entity:tavern": [2],
  };

  const node_coords = {};

  // Bucket 0: hakimi-memory + DX4600 / SQLite FTS5
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:dx_${i}`;
    const entId = i % 2 === 0 ? "entity:dx4600" : "entity:fts5";
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory DX4600 部署规则 ${i}`,
        entities: ["hakimi-memory", i % 2 === 0 ? "DX4600" : "SQLite FTS5"],
        tags: ["hakimi-memory", "DX4600"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(fid, "entity:hm", "has_entity"),
      makeEdge(fid, entId, "has_entity")
    );
    by_node[fid] = [0];
    node_coords[fid] = [0.76 + i * 0.006, 0.10 + (i % 4) * 0.01];
  }

  // Bucket 1: hakimi-memory + Antigravity / MCP (coalesces into subCluster of hakimi-memory)
  for (let i = 0; i < 7; i += 1) {
    const fid = `fact:agy_${i}`;
    const entId = i % 2 === 0 ? "entity:agy" : "entity:mcp";
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory Antigravity 插件 ${i}`,
        entities: ["hakimi-memory", i % 2 === 0 ? "Antigravity" : "MCP"],
        tags: ["hakimi-memory", "Antigravity"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(fid, "entity:hm", "has_entity"),
      makeEdge(fid, entId, "has_entity")
    );
    by_node[fid] = [1];
    node_coords[fid] = [0.70 + i * 0.006, 0.22 + (i % 4) * 0.01];
  }

  // Bucket 2: Sefa Novel
  for (let i = 0; i < 6; i += 1) {
    const fid = `fact:sefa_${i}`;
    const ent = i % 2 === 0 ? "entity:sefa" : "entity:tavern";
    nodes.push(
      makeNode(fid, "fact", {
        label: `Sefa 世界观设定 ${i}`,
        entities: [i % 2 === 0 ? "Sefa" : "火漆信匣"],
        tags: ["Sefa", "小说"],
        degree: 2,
      })
    );
    edges.push(makeEdge(fid, ent, "has_entity"));
    by_node[fid] = [2];
    node_coords[fid] = [-0.78 + i * 0.01, -0.22 + (i % 3) * 0.01];
  }

  // Optional raw event moons (used for Stage-1 vs Stage-2 progressive test)
  if (includeEvents) {
    nodes.push(makeNode("conversation:conv_dx", "conversation", { label: "DX4600 会话", degree: 2 }));
    by_node["conversation:conv_dx"] = [0];
    for (let i = 0; i < 12; i += 1) {
      const eid = `event:dx_ev_${i}`;
      const fid = i < 6 ? `fact:dx_${i}` : `fact:agy_${i - 6}`;
      nodes.push(
        makeNode(eid, "event", {
          label: `原始对话轮次 ${i}`,
          meta: { conversation_key: "conv_dx", conversation_index: i },
          degree: 2,
        })
      );
      edges.push(makeEdge(fid, eid, "evidence"));
      if (i === 0) edges.push(makeEdge("conversation:conv_dx", eid, "conversation_start"));
      else edges.push(makeEdge(`event:dx_ev_${i - 1}`, eid, "next_turn"));
      by_node[eid] = [i < 6 ? 0 : 1];
      node_coords[eid] = [0.72 + i * 0.004, 0.14];
    }
    for (let i = 0; i < 4; i += 1) {
      const eid = `event:sefa_ev_${i}`;
      nodes.push(
        makeNode(eid, "event", {
          label: `Sefa 灵感记录 ${i}`,
          meta: { conversation_key: "conv_sefa", conversation_index: i },
          degree: 1,
        })
      );
      edges.push(makeEdge(`fact:sefa_${i}`, eid, "evidence"));
      by_node[eid] = [2];
    }
  }

  const topicMap = {
    version: 1,
    group_count: 3,
    secondary_ratio: 0.55,
    by_node,
    topic_coords: [
      [0.78, 0.10],
      [0.72, 0.22],
      [-0.78, -0.20],
    ],
    topic_affinity: [
      [1.0, 0.84, 0.04],
      [0.84, 1.0, 0.04],
      [0.04, 0.04, 1.0],
    ],
    node_coords,
  };

  return { nodes, edges, topicMap };
}

/* ---------- 1. Adaptive DPR Tests ---------- */

test("computeAdaptiveDpr respects 4.2M pixel budget across laptop, 4K, and 5K viewports", () => {
  // 1280x800 -> area = 1,024,000; sqrt(4.2e6 / 1.024e6) ≈ 2.025 -> capped at rawDpr=2
  assert.equal(computeAdaptiveDpr(1280, 800, 2), 2);
  // Raw DPR 3 still capped at default maxDpr = 2
  assert.equal(computeAdaptiveDpr(1280, 800, 3), 2);
  // Raw DPR 1 stays 1
  assert.equal(computeAdaptiveDpr(1280, 800, 1), 1);

  // 1440x900 -> area = 1,296,000; sqrt(4.2e6 / 1.296e6) ≈ 1.8002 -> 1.8
  assert.equal(computeAdaptiveDpr(1440, 900, 2), 1.8);

  // 3840x2160 (4K) -> area = 8,294,400; sqrt(4.2e6 / 8.2944e6) ≈ 0.71 -> clamped to min 1
  assert.equal(computeAdaptiveDpr(3840, 2160, 2), 1);

  // 5120x2880 (5K) -> area = 14,745,600; sqrt(4.2e6 / 14.7456e6) ≈ 0.53 -> clamped to min 1
  assert.equal(computeAdaptiveDpr(5120, 2880, 2), 1);
  assert.equal(computeAdaptiveDpr(5120, 2880, 3), 1);

  // Guard against degenerate/zero/NaN inputs
  assert.equal(computeAdaptiveDpr(0, 0, 2), 2);
  assert.equal(computeAdaptiveDpr(NaN, undefined, NaN), 1);
  assert.equal(computeAdaptiveDpr(1920, 1080, 2, 4_200_000, 2), 1.42);
});

/* ---------- 2. SpatialNodeGrid Parity Tests ---------- */

test("SpatialNodeGrid.hitTest matches brute-force reverse loop bit-for-bit across 2,000 stars, ties, and binary core", () => {
  const rng = mulberry32(20261220);
  const nodes = [];

  // Place binary core protagonists at indices 17 and 1500
  const boiser = { id: "entity:boiser", x: -75, y: 40, radius: 22, visible: true };
  const hakimi = { id: "entity:hakimi", x: 75, y: -40, radius: 22, visible: true };
  const coreIds = new Set([boiser.id, hakimi.id]);

  for (let i = 0; i < 2000; i += 1) {
    if (i === 17) {
      nodes.push(boiser);
      continue;
    }
    if (i === 1500) {
      nodes.push(hakimi);
      continue;
    }
    // Inject deliberate overlapping stacks & symmetric equidistant tie pairs
    if (i >= 100 && i < 120) {
      nodes.push({
        id: `stack_same_${i}`,
        x: 320.5,
        y: -180.25,
        radius: 10 + (i % 5),
        visible: i % 3 !== 0,
      });
      continue;
    }
    if (i === 200) {
      nodes.push({ id: "tie_left_low", x: -500 - 4, y: 400, radius: 12, visible: true });
      continue;
    }
    if (i === 1800) {
      nodes.push({ id: "tie_right_high", x: -500 + 4, y: 400, radius: 12, visible: true });
      continue;
    }
    // Inject one non-finite node to verify safe skipping
    if (i === 250) {
      nodes.push({ id: "nan_star", x: NaN, y: 50, radius: 12, visible: true });
      continue;
    }
    nodes.push({
      id: `star_${i}`,
      x: (rng() - 0.5) * 4800,
      y: (rng() - 0.5) * 4800,
      radius: 6 + rng() * 18,
      visible: rng() > 0.15,
    });
  }

  const grid = new SpatialNodeGrid(96);
  grid.rebuild(nodes, coreIds);

  const isVisible = (n) => Boolean(n.visible);
  const coreScale = 1.45;

  const bruteForceHitTest = (wx, wy, camScale, getCoreBaseRadius) => {
    const safeScale = Math.max(0.05, Number(camScale) || 1);
    const pad = Math.max(6, 8 / safeScale);
    let best = null;
    let bestDist = Infinity;
    for (let i = nodes.length - 1; i >= 0; i -= 1) {
      const n = nodes[i];
      if (!isVisible(n)) continue;
      const isCore = Boolean(coreIds.has(n.id));
      const baseR = isCore ? getCoreBaseRadius(n) : (n.radius || 12);
      const hitR = baseR + pad;
      const d = Math.hypot(wx - n.x, wy - n.y);
      if (d <= hitR && d < bestDist) {
        best = n;
        bestDist = d;
      }
    }
    return best;
  };

  for (const camScale of [0.25, 1.0, 3.5]) {
    const coreRH = Math.max(23 * coreScale, 13 / Math.max(0.05, camScale));
    const getCoreBaseRadius = (n) => Math.max(28 * coreScale, coreRH * 1.35, n.radius || 22);

    // Explicit tie-breaking assertions
    const stackedHit = grid.hitTest(320.5, -180.25, camScale, isVisible, getCoreBaseRadius);
    assert.equal(stackedHit?.id, "stack_same_119", "stacked exact tie must prefer highest visible index");

    const symTieHit = grid.hitTest(-500, 400, camScale, isVisible, getCoreBaseRadius);
    assert.equal(symTieHit?.id, "tie_right_high", "equidistant symmetric tie must prefer higher index");

    // Probe 400 query points: random points, star centers, offsets near core, and empty space
    const queries = [
      [boiser.x + 12, boiser.y - 10],
      [hakimi.x - 45, hakimi.y + 30],
      [boiser.x + 70, boiser.y],
      [0, 0],
      [99999, 99999],
    ];
    for (let q = 0; q < 200; q += 1) {
      const sample = nodes[Math.floor(rng() * nodes.length)];
      if (Number.isFinite(sample.x) && Number.isFinite(sample.y)) {
        queries.push([sample.x + (rng() - 0.5) * 30, sample.y + (rng() - 0.5) * 30]);
      }
    }
    for (let q = 0; q < 200; q += 1) {
      queries.push([(rng() - 0.5) * 5200, (rng() - 0.5) * 5200]);
    }

    for (const [wx, wy] of queries) {
      const expected = bruteForceHitTest(wx, wy, camScale, getCoreBaseRadius);
      const actual = grid.hitTest(wx, wy, camScale, isVisible, getCoreBaseRadius);
      assert.equal(
        actual?.id ?? null,
        expected?.id ?? null,
        `hitTest mismatch at scale=${camScale} (${wx.toFixed(2)}, ${wy.toFixed(2)}): got ${actual?.id}, expected ${expected?.id}`
      );
    }
  }

  grid.clear();
  assert.equal(grid.hitTest(320.5, -180.25, 1.0, isVisible), null);
});

/* ---------- 3. ScreenOccupancyGrid Parity Tests ---------- */

test("ScreenOccupancyGrid matches brute-force overlapsRect and coversCircle across 500 rects and 500 stars", () => {
  const rng = mulberry32(99887766);
  const grid = new ScreenOccupancyGrid(28);
  grid.reset(1440, 900);

  const rects = [];
  const circles = [];

  for (let i = 0; i < 500; i += 1) {
    const r = {
      x: -100 + rng() * 1640,
      y: -60 + rng() * 1020,
      w: 18 + rng() * 160,
      h: 12 + rng() * 28,
    };
    rects.push(r);
    grid.insertRect(r.x, r.y, r.w, r.h);
  }
  // Exact boundary test rect
  const boundaryRect = { x: 200, y: 300, w: 80, h: 20 };
  rects.push(boundaryRect);
  grid.insertRect(boundaryRect.x, boundaryRect.y, boundaryRect.w, boundaryRect.h);

  for (let i = 0; i < 500; i += 1) {
    const c = {
      x: -80 + rng() * 1600,
      y: -80 + rng() * 1060,
      r: i === 0 ? 0 : 1.5 + rng() * 26,
    };
    circles.push(c);
    grid.insertCircle(c.x, c.y, c.r);
  }

  const bruteOverlaps = (x, y, w, h, padX, padY) =>
    rects.some(
      (r) =>
        x < r.x + r.w + padX &&
        x + w + padX > r.x &&
        y < r.y + r.h + padY &&
        y + h + padY > r.y
    );

  const bruteCovers = (x, y, w, h) =>
    circles.some(
      (p) => x < p.x + p.r && x + w > p.x - p.r && y < p.y + p.r && y + h > p.y - p.r
    );

  // Test exact boundary touching (strict `<` means exact touch is false)
  assert.equal(
    grid.overlapsRect(288, 300, 50, 20, 8, 5),
    bruteOverlaps(288, 300, 50, 20, 8, 5)
  );
  assert.equal(
    grid.overlapsRect(287.99, 300, 50, 20, 8, 5),
    bruteOverlaps(287.99, 300, 50, 20, 8, 5)
  );

  for (let q = 0; q < 600; q += 1) {
    const x = -120 + rng() * 1680;
    const y = -80 + rng() * 1060;
    const w = 16 + rng() * 140;
    const h = 12 + rng() * 26;
    const padX = q % 2 === 0 ? 8 : 0;
    const padY = q % 2 === 0 ? 5 : 0;

    assert.equal(
      grid.overlapsRect(x, y, w, h, padX, padY),
      bruteOverlaps(x, y, w, h, padX, padY),
      `overlapsRect parity mismatch at query ${q}`
    );
    assert.equal(
      grid.coversCircle(x, y, w, h),
      bruteCovers(x, y, w, h),
      `coversCircle parity mismatch at query ${q}`
    );
  }

  grid.reset(1440, 900);
  assert.equal(grid.overlapsRect(200, 300, 80, 20, 8, 5), false);
  assert.equal(grid.coversCircle(0, 0, 1440, 900), false);
});

/* ---------- 4. Galaxy Worker Snapshot, Transferable Roundtrip & Physics Parity ---------- */

test("computeGalaxyLayoutSnapshot + structuredClone transfer + hydrateGalaxyLayoutSnapshot roundtrip preserves full galaxyState", () => {
  const { nodes, edges, topicMap } = buildRichGalaxyFixture({ includeEvents: true });
  const beforeNodesJson = JSON.stringify(nodes);
  const beforeEdgesJson = JSON.stringify(edges);

  const snapshot = computeGalaxyLayoutSnapshot({
    nodes,
    edges,
    topicMap,
    prevPosEntries: [],
    options: { expectedNodeCount: nodes.length, prewarmSteps: 30 },
  });

  // Inputs must never be mutated
  assert.equal(JSON.stringify(nodes), beforeNodesJson);
  assert.equal(JSON.stringify(edges), beforeEdgesJson);

  assert.equal(NODE_COORD_STRIDE, 10);
  assert.ok(snapshot.coords instanceof Float32Array);
  assert.equal(snapshot.coords.length, nodes.length * NODE_COORD_STRIDE);
  assert.equal(snapshot.roles.length, nodes.length);
  assert.equal(snapshot.nodeIds.length, nodes.length);
  assert.ok(Number.isFinite(snapshot.chartRadius) && snapshot.chartRadius >= 620);

  // Verify every packed float is finite
  for (let i = 0; i < snapshot.coords.length; i += 1) {
    assert.ok(Number.isFinite(snapshot.coords[i]), `non-finite float at coords[${i}]`);
  }

  // Simulate zero-copy Worker postMessage transfer of Float32Array ArrayBuffer
  const transferred = structuredClone(snapshot, { transfer: [snapshot.coords.buffer] });
  assert.equal(snapshot.coords.byteLength, 0, "original Float32Array buffer should be detached after transfer");
  assert.equal(transferred.coords.length, nodes.length * NODE_COORD_STRIDE);

  // Hydrate onto fresh live node objects
  const liveNodes = nodes.map((n) => ({ ...n, x: 0, y: 0, vx: 0, vy: 0 }));
  const nodeById = new Map(liveNodes.map((n) => [n.id, n]));
  const galaxyState = hydrateGalaxyLayoutSnapshot(liveNodes, nodeById, transferred);

  assert.ok(galaxyState, "hydrated galaxyState must be non-null");
  assert.equal(galaxyState.chartRadius, transferred.chartRadius);

  // Binary core references & Set
  assert.ok(galaxyState.core.coreIds instanceof Set);
  assert.equal(galaxyState.core.coreIds.size, 2);
  assert.ok(galaxyState.core.coreIds.has("entity:boiser"));
  assert.ok(galaxyState.core.coreIds.has("entity:hakimi"));
  assert.equal(galaxyState.core.boiserNode, nodeById.get("entity:boiser"));
  assert.equal(galaxyState.core.hakimiNode, nodeById.get("entity:hakimi"));

  // Maps reconstructed
  assert.ok(galaxyState.nodeNebula instanceof Map);
  assert.ok(galaxyState.entityAnchor instanceof Map);
  assert.ok(galaxyState.nodeNebula.size > 0);
  assert.ok(galaxyState.entityAnchor.size > 0);

  // Nebulae hydrated with live members, geometry, Self nebula fields & subClusters
  assert.ok(Array.isArray(galaxyState.nebulae) && galaxyState.nebulae.length >= 3);
  let sawSelfNebula = false;
  let sawSubClusters = false;
  for (const neb of galaxyState.nebulae) {
    assert.ok(Array.isArray(neb.members) && neb.members.length > 0, `nebula ${neb.key} should have live members`);
    for (const m of neb.members) {
      assert.equal(m, nodeById.get(m.id), "nebula member must be exact live node instance");
    }
    assert.ok(neb.spine && Array.isArray(neb.spine.p0), `nebula ${neb.key} should keep spine`);
    assert.ok(Array.isArray(neb.lobes) && neb.lobes.length > 0, `nebula ${neb.key} should keep lobes`);
    if (neb.isSelfNebula) {
      sawSelfNebula = true;
      assert.equal(neb.zone, "self");
      assert.ok(Number.isFinite(neb.baseHue) && Number.isFinite(neb.worldHue));
    }
    if (Array.isArray(neb.subClusters) && neb.subClusters.length >= 2) {
      sawSubClusters = true;
      for (const sub of neb.subClusters) {
        assert.ok(sub.memberIds instanceof Set, "subCluster.memberIds must hydrate back to Set");
        assert.ok(Array.isArray(sub.members) && sub.members.length > 0);
        for (const sm of sub.members) {
          assert.equal(sm, nodeById.get(sm.id), "subCluster member must be exact live node instance");
          assert.ok(sub.memberIds.has(sm.id));
        }
      }
    }
  }
  assert.ok(sawSelfNebula, "expected Self nebula to roundtrip cleanly");
  assert.ok(sawSubClusters, "expected multi-entity nebula subClusters to roundtrip with Set + live refs");

  // Knowledge Ring metadata & node ring fields
  assert.ok(galaxyState.knowledgeRing, "expected knowledgeRing metadata");
  assert.equal(galaxyState.knowledgeRing.count, 2);
  assert.ok(galaxyState.knowledgeRing.innerR < galaxyState.knowledgeRing.outerR);
  const kc = nodeById.get("knowledge_card:kc_mem");
  const kd = nodeById.get("knowledge_doc:kd_sefa");
  assert.equal(kc.galaxyRole, "knowledge_ring");
  assert.equal(kd.galaxyRole, "knowledge_ring");
  assert.equal(kc.ringTrack, "inner");
  assert.equal(kd.ringTrack, "outer");
  assert.ok(Number.isFinite(kc.ringAngle) && Number.isFinite(kd.ringAngle));
  assert.equal(kc.chargeScale, 0);
  assert.equal(kc.radialStrength, 0);
});

test("computeGalaxyLayoutSnapshot matches direct seedSemanticGalaxy + ConstellationGraph Galaxy physics", () => {
  const { nodes, edges, topicMap } = buildRichGalaxyFixture({ includeEvents: true });

  // Reference direct simulation mirroring ConstellationGraph._stepPhysics Galaxy branch
  const refNodes = nodes.map((n) => ({
    ...n,
    idSeed: hashString(n.id),
    x: 0,
    y: 0,
    vx: 0,
    vy: 0,
    fx: null,
    fy: null,
    pinnedPos: false,
  }));
  const refById = new Map(refNodes.map((n) => [n.id, n]));
  const refEdges = edges.map((e) => ({
    ...e,
    srcNode: refById.get(e.source),
    dstNode: refById.get(e.target),
  }));
  const refState = seedSemanticGalaxy(refNodes, refEdges, topicMap, new Map(), {
    expectedNodeCount: refNodes.length,
  });

  let alpha = 0.95;
  const steps = 25;
  for (let step = 0; step < steps; step += 1) {
    const active = refNodes.slice().sort((a, b) => a.x - b.x);
    for (let i = 0; i < active.length; i += 1) {
      const ni = active[i];
      const ci = ni.chargeScale ?? 1;
      if (ci === 0) continue;
      const iMoon = ni.galaxyRole === "moon";
      const iSun = ni.galaxyRole === "sun";
      for (let j = i + 1; j < active.length; j += 1) {
        const nj = active[j];
        let dx = nj.x - ni.x;
        if (dx > 132) break;
        let dy = nj.y - ni.y;
        if (Math.abs(dy) > 132) continue;
        const cj = nj.chargeScale ?? 1;
        if (cj === 0) continue;
        const jMoon = nj.galaxyRole === "moon";
        if (iMoon && jMoon && (dx > 38 || Math.abs(dy) > 38)) continue;
        let d2 = dx * dx + dy * dy;
        if (d2 > 132 * 132) continue;
        if (d2 < 1) {
          dx = (hashString(ni.id + nj.id) - 0.5) * 2;
          dy = (hashString(nj.id + ni.id) - 0.5) * 2;
          d2 = dx * dx + dy * dy + 1;
        }
        const dist = Math.sqrt(d2);
        const ux = dx / dist;
        const uy = dy / dist;
        const chargeFactor = ci * cj;
        const force = (3900 / Math.max(520, d2)) * alpha * chargeFactor;
        ni.vx -= ux * force;
        ni.vy -= uy * force;
        nj.vx += ux * force;
        nj.vy += uy * force;
        const jSun = nj.galaxyRole === "sun";
        const pad = iMoon && jMoon ? 10 : iMoon || jMoon ? 14 : iSun && jSun ? 48 : 22;
        const minSep = ni.radius + nj.radius + pad;
        if (dist < minSep) {
          const push = (minSep - dist) * 0.16 * alpha * chargeFactor;
          ni.vx -= ux * push;
          ni.vy -= uy * push;
          nj.vx += ux * push;
          nj.vy += uy * push;
        }
      }
    }
    applyGalaxyForces(active, refEdges, refState, alpha);
    for (const n of active) {
      if (refState.core.coreIds.has(n.id)) {
        n.vx = 0;
        n.vy = 0;
      } else {
        n.vx *= 0.84;
        n.vy *= 0.84;
        const sp = Math.hypot(n.vx, n.vy);
        if (sp > 18) {
          n.vx = (n.vx / sp) * 18;
          n.vy = (n.vy / sp) * 18;
        }
        n.x += n.vx;
        n.y += n.vy;
      }
    }
    alpha *= 0.986;
  }

  const snapshot = computeGalaxyLayoutSnapshot({
    nodes,
    edges,
    topicMap,
    prevPosEntries: [],
    options: { expectedNodeCount: nodes.length, prewarmSteps: steps, startAlpha: 0.95 },
  });
  const liveNodes = nodes.map((n) => ({ ...n }));
  const liveById = new Map(liveNodes.map((n) => [n.id, n]));
  hydrateGalaxyLayoutSnapshot(liveNodes, liveById, snapshot);

  for (const rn of refNodes) {
    const ln = liveById.get(rn.id);
    assert.ok(
      Math.abs(ln.x - rn.x) < 1e-3 && Math.abs(ln.y - rn.y) < 1e-3,
      `physics parity mismatch on ${rn.id}: got (${ln.x}, ${ln.y}), ref (${rn.x}, ${rn.y})`
    );
    assert.equal(ln.galaxyRole, rn.galaxyRole);
    assert.equal(ln.nebulaTopic, rn.nebulaTopic);
    assert.equal(ln.nebulaSubTopic, rn.nebulaSubTopic);
  }
});

test("incremental worker preserves full-sweep velocities with fixed anchors and filtered endpoints", () => {
  const { nodes, edges, topicMap } = buildRichGalaxyFixture();
  const visible = new Set(nodes.filter((_, i) => i % 9 !== 6).map(n => n.id));
  const prev = new Map();
  for (const [i, n] of nodes.entries()) {
    if (n.kind !== "event" || i % 3 === 0) continue;
    // Coincident x positions and anchors on both sides of a band boundary.
    const x = 363;
    const y = i % 2 ? 143 : 145;
    prev.set(n.id, {x, y, fx: x, fy: y, pinnedPos: true});
  }
  const steps = 8;
  const snapshot = computeGalaxyLayoutSnapshot({
    nodes, edges, topicMap, prevPosEntries: prev,
    options: {isProgressiveMoons: true, visibleNodeIds: visible, prewarmSteps: steps, strictPrewarmSteps: true},
  });
  // The interactive solver retains the original full x sweep. Compare at
  // worker wire precision, including the velocities used after handoff.
  const live = nodes.map(n => ({
    ...n, idSeed: hashString(n.id), x: 0, y: 0, vx: 0, vy: 0, fx: null, fy: null, pinnedPos: false,
  }));
  const byId = new Map(live.map(n => [n.id, n]));
  const links = edges.map(e => ({...e, srcNode: byId.get(e.source), dstNode: byId.get(e.target)}));
  const state = seedSemanticGalaxy(live, links, topicMap, prev, {driftAwarePreserve: true});
  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes: live, edges: links, galaxyState: state, alpha: 0.28, isNodeVisible: n => visible.has(n.id),
  });
  for (let step = 0; step < steps; step++) graph._stepPhysics();
  for (const [i, n] of live.entries()) {
    const offset = i * NODE_COORD_STRIDE;
    const coords = snapshot.coords;
    assert.deepEqual(
      [coords[offset], coords[offset + 1], coords[offset + 4], coords[offset + 5]],
      [n.x, n.y, n.vx, n.vy].map(Math.fround),
      n.id
    );
  }
});

test("isProgressiveMoons locks settled Stage-1 stars at exact prevPos while settling new moons", () => {
  const stage1 = buildRichGalaxyFixture({ includeEvents: false });
  const stage2 = buildRichGalaxyFixture({ includeEvents: true });

  const snap1 = computeGalaxyLayoutSnapshot({
    nodes: stage1.nodes,
    edges: stage1.edges,
    topicMap: stage1.topicMap,
    prevPosEntries: [],
    options: { expectedNodeCount: stage2.nodes.length },
  });
  const stage1Live = stage1.nodes.map((n) => ({ ...n, fx: null, fy: null, pinnedPos: false }));
  const stage1ById = new Map(stage1Live.map((n) => [n.id, n]));
  hydrateGalaxyLayoutSnapshot(stage1Live, stage1ById, snap1);

  const prevPosEntries = stage1Live.map((n) => [
    n.id,
    { x: n.x, y: n.y, fx: null, fy: null, pinnedPos: false },
  ]);

  const snap2 = computeGalaxyLayoutSnapshot({
    nodes: stage2.nodes,
    edges: stage2.edges,
    topicMap: stage2.topicMap,
    prevPosEntries,
    options: {
      expectedNodeCount: stage2.nodes.length,
      isProgressiveMoons: true,
    },
  });
  const stage2Live = stage2.nodes.map((n) => ({ ...n, fx: null, fy: null, pinnedPos: false }));
  const stage2ById = new Map(stage2Live.map((n) => [n.id, n]));
  const state2 = hydrateGalaxyLayoutSnapshot(stage2Live, stage2ById, snap2);

  // All non-knowledge Stage-1 nodes stay locked at their exact Stage-1 coordinates
  for (const prev of stage1Live) {
    if (prev.kind === "knowledge_card" || prev.kind === "knowledge_doc") continue;
    const after = stage2ById.get(prev.id);
    assert.ok(after, `missing Stage-1 node ${prev.id}`);
    assert.ok(
      Math.hypot(after.x - prev.x, after.y - prev.y) < 1e-3,
      `Stage-1 node ${prev.id} drifted during progressive moons: (${prev.x},${prev.y}) -> (${after.x},${after.y})`
    );
    assert.equal(after.fx, null, "temporary progressive pin must not persist on live node");
    assert.equal(after.fy, null, "temporary progressive pin must not persist on live node");
  }

  // Newly arrived raw event moons must settle cleanly outside event horizon
  const excl = state2.core.exclusionRadius;
  let newMoonCount = 0;
  for (const n of stage2Live) {
    if (n.kind !== "event") continue;
    newMoonCount += 1;
    assert.equal(n.galaxyRole, "moon");
    assert.ok(Number.isFinite(n.x) && Number.isFinite(n.y));
    assert.ok(
      Math.hypot(n.x, n.y) >= excl * 0.85,
      `moon ${n.id} fell too deep inside horizon (r=${Math.hypot(n.x, n.y).toFixed(1)}, excl=${excl})`
    );
  }
  assert.ok(newMoonCount >= 16);
});

test("GalaxyLayoutWorkerClient falls back cleanly in Node, supersedes stale requests, and recovers from worker error", async () => {
  const { nodes, edges, topicMap } = buildRichGalaxyFixture({ includeEvents: false });

  // 1. Default Node.js fallback (Worker unavailable)
  const fallbackClient = new GalaxyLayoutWorkerClient();
  const snap = await fallbackClient.compute({
    nodes,
    edges,
    topicMap,
    prevPosEntries: [],
    options: { prewarmSteps: 10 },
  });
  assert.ok(snap && snap.coords instanceof Float32Array);
  assert.equal(snap.coords.length, nodes.length * NODE_COORD_STRIDE);
  fallbackClient.destroy();
  assert.equal(await fallbackClient.compute({ nodes, edges, topicMap }), null);

  // 2. Mock Web Worker superseding + transferable reply + destroy semantics
  const posted = [];
  let terminated = false;
  let mockWorker;
  const workerClient = new GalaxyLayoutWorkerClient({
    workerFactory: () => {
      mockWorker = {
        onmessage: null,
        onerror: null,
        postMessage(msg) {
          posted.push(msg);
        },
        terminate() {
          terminated = true;
        },
      };
      return mockWorker;
    },
  });

  const p1 = workerClient.compute({ nodes, edges, topicMap, options: { prewarmSteps: 5 } });
  const p2 = workerClient.compute({ nodes, edges, topicMap, options: { prewarmSteps: 8 } });
  assert.equal(posted.length, 2);
  assert.equal(await p1, null, "superseded earlier worker request must resolve to null");

  // Deliver stale reply for reqId=1 first (must be ignored), then reqId=2
  const out2 = computeGalaxyLayoutSnapshot(posted[1].params);
  mockWorker.onmessage({ data: { reqId: posted[0].reqId, ok: true, snapshot: out2 } });
  const transferred2 = structuredClone(out2, { transfer: [out2.coords.buffer] });
  mockWorker.onmessage({ data: { reqId: posted[1].reqId, ok: true, snapshot: transferred2 } });
  const res2 = await p2;
  assert.ok(res2 && res2.coords.length === nodes.length * NODE_COORD_STRIDE);

  // In-flight request settles to null when destroyed
  const p3 = workerClient.compute({ nodes, edges, topicMap, options: { prewarmSteps: 4 } });
  workerClient.destroy();
  assert.equal(terminated, true);
  assert.equal(await p3, null);

  // 3. Worker error seamlessly falls back to synchronous compute
  let errWorker;
  const recoverClient = new GalaxyLayoutWorkerClient({
    workerFactory: () => {
      errWorker = {
        onmessage: null,
        onerror: null,
        postMessage() {
          queueMicrotask(() => errWorker.onerror?.(new Error("simulated worker crash")));
        },
        terminate() {},
      };
      return errWorker;
    },
  });
  const recovered = await recoverClient.compute({ nodes, edges, topicMap, options: { prewarmSteps: 4 } });
  assert.ok(recovered && recovered.coords instanceof Float32Array);
  assert.equal(recovered.coords.length, nodes.length * NODE_COORD_STRIDE);
  recoverClient.destroy();
});

test("galaxy_worker.js module handler posts transferable Float32Array buffer", async () => {
  const { nodes, edges, topicMap } = buildRichGalaxyFixture({ includeEvents: false });
  const replies = [];
  const prevSelf = globalThis.self;
  const mockSelf = {
    onmessage: null,
    postMessage(payload, transfer) {
      replies.push({ payload, transfer });
    },
  };
  globalThis.self = mockSelf;
  try {
    await import(`../src/hakimi_memory/inspector_ui/galaxy_worker.js?test=${Date.now()}`);
    assert.equal(typeof mockSelf.onmessage, "function");
    mockSelf.onmessage({
      data: {
        reqId: 42,
        params: { nodes, edges, topicMap, prevPosEntries: [], options: { prewarmSteps: 6 } },
      },
    });
    assert.equal(replies.length, 1);
    assert.equal(replies[0].payload.reqId, 42);
    assert.equal(replies[0].payload.ok, true);
    assert.ok(replies[0].payload.snapshot.coords instanceof Float32Array);
    assert.equal(replies[0].transfer.length, 1);
    assert.equal(replies[0].transfer[0], replies[0].payload.snapshot.coords.buffer);
  } finally {
    if (prevSelf === undefined) delete globalThis.self;
    else globalThis.self = prevSelf;
  }
});

test("ConstellationGraph.getVisibleCounts and activityWindow match 100% between tier=galaxy and tier=full across all filters", () => {
  const nowTs = 1797700000;
  const fullNodes = [
    {
      id: "entity:boiser",
      raw_id: "boiser",
      kind: "entity",
      zone: 2,
      label: "@BOISER",
      entities: ["BOISER"],
      heat: 10,
      created_at: nowTs - 86400 * 5,
      valid_from: nowTs - 86400 * 5,
      meta: { entity_name: "BOISER", fact_ids: ["f1"] },
    },
    {
      id: "entity:hakimi",
      raw_id: "hakimi",
      kind: "entity",
      zone: 2,
      label: "@哈基米",
      entities: ["哈基米"],
      heat: 10,
      created_at: nowTs - 86400 * 5,
      valid_from: nowTs - 86400 * 5,
      meta: { entity_name: "哈基米", fact_ids: ["f1"] },
    },
    {
      id: "fact:f1",
      raw_id: "f1",
      kind: "fact",
      zone: 2,
      label: "偏好测试事实",
      text: "BOISER 偏好极速星图体验",
      category: "preference",
      source: "antigravity_mac",
      entities: ["BOISER"],
      heat: 6,
      created_at: nowTs - 3600 * 4,
      valid_from: nowTs - 3600 * 4,
      is_active: true,
      evidence_event_ids: ["e1", "e2"],
      issues: [],
      meta: {},
    },
    {
      id: "fact:f_qq",
      raw_id: "f_qq",
      kind: "fact",
      zone: 2,
      label: "群聊事实",
      text: "用户喜欢安静的星图",
      category: "preference",
      source: "archive",
      entities: [],
      heat: 4,
      created_at: nowTs - 3600 * 3,
      valid_from: nowTs - 3600 * 3,
      is_active: true,
      evidence_event_ids: ["e3"],
      issues: [],
      meta: {},
    },
    {
      id: "conversation:c1",
      raw_id: "c1",
      kind: "conversation",
      zone: 2,
      label: "星图讨论会话",
      source: "antigravity_mac",
      heat: 4,
      created_at: nowTs - 3600 * 5,
      valid_from: nowTs - 3600 * 5,
      issues: [],
      meta: { turn_count: 2 },
    },
    {
      id: "event:e1",
      raw_id: "e1",
      kind: "event",
      zone: 2,
      label: "第一轮原话",
      source: "antigravity_mac",
      heat: 3,
      created_at: nowTs - 3600 * 5,
      valid_from: nowTs - 3600 * 5,
      issues: [],
      meta: { conversation_key: "c1" },
    },
    {
      id: "event:e2",
      raw_id: "e2",
      kind: "event",
      zone: 2,
      label: "第二轮原话",
      source: "antigravity_mac",
      heat: 3,
      created_at: nowTs - 3600 * 2,
      valid_from: nowTs - 3600 * 2,
      issues: [],
      meta: { conversation_key: "c1" },
    },
    {
      id: "event:e3",
      raw_id: "e3",
      kind: "event",
      zone: 2,
      label: "群聊原话",
      source: "qq_group",
      heat: 2,
      created_at: nowTs - 3600 * 1,
      valid_from: nowTs - 3600 * 1,
      issues: [],
      meta: {},
    },
    {
      id: "knowledge_card:kc1",
      raw_id: "kc1",
      kind: "knowledge_card",
      zone: 4,
      label: "星环架构卡",
      heat: 5,
      created_at: nowTs - 3600 * 6,
      valid_from: nowTs - 3600 * 6,
      issues: [],
      meta: {},
    },
    {
      id: "self:sf1",
      raw_id: "sf1",
      kind: "self_fact",
      zone: "self",
      label: "MC探险",
      has_public_lens: true,
      public_summary: "公开探险",
      heat: 4,
      created_at: nowTs - 3600 * 4,
      valid_from: nowTs - 3600 * 4,
      issues: [],
      meta: { has_public_lens: true },
    },
  ];
  const fullEdges = [
    { id: "e_he", source: "fact:f1", target: "entity:boiser", kind: "has_entity", xray_only: false, meta: {} },
    { id: "e_cs", source: "conversation:c1", target: "event:e1", kind: "conversation_start", xray_only: false, meta: { conversation_key: "c1" } },
    { id: "e_nt", source: "event:e1", target: "event:e2", kind: "next_turn", xray_only: false, meta: { conversation_key: "c1" } },
    { id: "e_fu", source: "event:e2", target: "event:e3", kind: "followup", xray_only: false, meta: {} },
    { id: "e_ev1", source: "fact:f1", target: "event:e1", kind: "evidence", xray_only: false, meta: {} },
    { id: "e_ev2", source: "fact:f1", target: "event:e2", kind: "evidence", xray_only: false, meta: {} },
    { id: "e_ev3", source: "fact:f_qq", target: "event:e3", kind: "evidence", xray_only: false, meta: {} },
    { id: "e_kev", source: "knowledge_card:kc1", target: "event:e1", kind: "knowledge_evidence", xray_only: false, meta: {} },
  ];

  // Build matching tier=galaxy payload mirroring _slice_galaxy_from_full
  const galaxyNodes = fullNodes
    .filter((n) => n.kind !== "event")
    .map((n) =>
      n.id === "fact:f_qq"
        ? { ...n, meta: { ...n.meta, all_qq_group_evidence: true } }
        : { ...n, meta: { ...n.meta } }
    );
  const galaxyEdges = [
    fullEdges[0],
    {
      id: "proj_ev:f1:c1",
      source: "fact:f1",
      target: "conversation:c1",
      kind: "evidence",
      relation: "evidenced_in",
      weight: 0.55,
      directed: true,
      xray_only: false,
      meta: { projected_conversation: true },
    },
  ];
  const galaxyPayload = {
    tier: "galaxy",
    expected_node_count: fullNodes.length,
    time_range: { min_ts: nowTs - 86400 * 6, max_ts: nowTs, now_ts: nowTs },
    nodes: galaxyNodes,
    edges: galaxyEdges,
    deferred_telemetry: {
      event_births: [nowTs - 3600 * 5, nowTs - 3600 * 2, nowTs - 3600 * 1],
      event_only_edges: [
        [0, 1, 1], // e_nt (conversation_key)
        [1, 2, 0], // e_fu (followup)
      ],
      kept_to_event_edges: [
        ["conversation:c1", 0, 1], // e_cs
        ["fact:f1", 0, 0], // e_ev1
        ["fact:f1", 1, 0], // e_ev2
        ["fact:f_qq", 2, 0], // e_ev3
        ["knowledge_card:kc1", 0, 2], // e_kev (knowledge_evidence)
      ],
      event_issue_indices: [],
    },
  };
  const fullPayload = {
    tier: "full",
    expected_node_count: fullNodes.length,
    time_range: { min_ts: nowTs - 86400 * 6, max_ts: nowTs, now_ts: nowTs },
    nodes: structuredClone(fullNodes),
    edges: structuredClone(fullEdges),
  };

  const makeGraph = (payload) => {
    const g = Object.assign(Object.create(ConstellationGraph.prototype), {
      nodes: [],
      nodeById: new Map(),
      edges: [],
      adjacency: new Map(),
      coreAffinityAdjacency: new Map(),
      duplicateNodes: new Set(),
      visibleKinds: new Set(["fact", "entity", "conversation", "event", "knowledge_card", "self_fact"]),
      domainView: "all",
      showKnowledgeRing: true,
      xrayMode: false,
      onlyIssues: false,
      asOfTs: null,
      autoFit: false,
      reducedMotion: true,
      physicsPaused: true,
      width: 1200,
      height: 800,
      dpr: 1,
      cam: { x: 600, y: 400, scale: 1 },
      fitScale: 1,
      callbacks: {},
      atlas: {
      enabled: false,
      key: "orbit",
      data: null,
      focus: null,
      index: null,
      saved: new Map(),
      update(topicMap) {
        this.data = topicMap || null;
      },
      reveal() {},
    },
      fitToView() {},
      _requestRender() {},
      _setHovered() {},
      _clearNebulaSpriteCache() {},
      _bumpVisibilityRev() {},
      _refreshNebulaShownCounts() {},
      wakeAmbient() {},
    });
    g.setData(payload, { preservePositions: false, topics: false });
    return g;
  };

  const gGal = makeGraph(galaxyPayload);
  const gFull = makeGraph(fullPayload);

  const assertParity = (label) => {
    assert.deepEqual(gGal.getVisibleCounts(), gFull.getVisibleCounts(), `Count mismatch for: ${label}`);
  };

  // 1. Default all visible
  assertParity("default all visible");
  assert.equal(gGal.getVisibleCounts().nodes, fullNodes.length);

  // 2. Activity window 14-day counts parity before zoom-in
  const actGal = activityWindow(gGal);
  const actFull = activityWindow(gFull);
  assert.equal(actGal.events, actFull.events);
  assert.equal(actGal.facts, actFull.facts);
  assert.equal(actGal.recent[0]?.events.size, actFull.recent[0]?.events.size);

  // 3. Uncheck event layer
  gGal.visibleKinds.delete("event");
  gFull.visibleKinds.delete("event");
  assertParity("event unchecked");
  gGal.visibleKinds.add("event");
  gFull.visibleKinds.add("event");

  // 4. Uncheck conversation layer
  gGal.visibleKinds.delete("conversation");
  gFull.visibleKinds.delete("conversation");
  assertParity("conversation unchecked");
  gGal.visibleKinds.add("conversation");
  gFull.visibleKinds.add("conversation");

  // 5. Domain world view
  gGal.domainView = "world";
  gFull.domainView = "world";
  assertParity("domainView=world");
  gGal.domainView = "all";
  gFull.domainView = "all";

  // 6. Hide Zone K knowledge ring
  gGal.showKnowledgeRing = false;
  gFull.showKnowledgeRing = false;
  assertParity("showKnowledgeRing=false");
  gGal.showKnowledgeRing = true;
  gFull.showKnowledgeRing = true;

  // 7. Time-travel cutoff between e1 and e2
  gGal.asOfTs = nowTs - 3600 * 3;
  gFull.asOfTs = nowTs - 3600 * 3;
  assertParity("asOfTs historical cutoff");
  gGal.asOfTs = null;
  gFull.asOfTs = null;

  // 8. onlyIssues after checkup overlay marks fact:f1
  const fakeCheckup = {
    checks: [
      { id: "fragmented_facts", severity: "warn", items: [{ fact_id: "f1", reasons: ["short"] }] },
    ],
  };
  gGal.applyCheckupOverlay(fakeCheckup);
  gFull.applyCheckupOverlay(fakeCheckup);
  gGal.onlyIssues = true;
  gFull.onlyIssues = true;
  assertParity("onlyIssues=true after applyCheckupOverlay");
});

test("progressive moons & refresh never freeze shifted unpinned stars, keep pins locked, and glide deterministically to exact targets", () => {
  const stage1 = buildRichGalaxyFixture({ includeEvents: false });
  const stage2 = buildRichGalaxyFixture({ includeEvents: true });

  // Simulate a real multi-tier nebula shift (like core->galaxy or galaxy->full on live archives)
  const shiftedTopicMap = {
    ...stage2.topicMap,
    topic_coords: [
      [-0.85, -0.52],
      [-0.75, -0.60],
      [0.88, 0.45],
    ],
  };

  // 1) Worker/snapshot path: shifted unpinned stars MUST settle to new Stage-2 equilibrium, NOT freeze at stale Stage-1 coords
  const snap1 = computeGalaxyLayoutSnapshot({
    nodes: stage1.nodes,
    edges: stage1.edges,
    topicMap: stage1.topicMap,
    prevPosEntries: [],
    options: { expectedNodeCount: stage2.nodes.length },
  });
  const s1Live = stage1.nodes.map((n) => ({ ...n, fx: null, fy: null, pinnedPos: false }));
  hydrateGalaxyLayoutSnapshot(s1Live, new Map(s1Live.map((n) => [n.id, n])), snap1);

  // Pin one fact at a custom user coordinate
  const pinnedRef = s1Live.find((n) => n.id === "fact:sefa_0");
  assert.ok(pinnedRef);
  pinnedRef.pinnedPos = true;
  pinnedRef.x = 1234;
  pinnedRef.y = -987;
  pinnedRef.fx = 1234;
  pinnedRef.fy = -987;

  const prevPosEntries = s1Live.map((n) => [
    n.id,
    {
      x: n.x,
      y: n.y,
      homeX: n.homeX,
      homeY: n.homeY,
      nebulaTopic: n.nebulaTopic ?? null,
      pinnedPos: Boolean(n.pinnedPos),
      fx: n.fx ?? null,
      fy: n.fy ?? null,
    },
  ]);

  const snap2Prog = computeGalaxyLayoutSnapshot({
    nodes: stage2.nodes,
    edges: stage2.edges,
    topicMap: shiftedTopicMap,
    prevPosEntries,
    options: { expectedNodeCount: stage2.nodes.length, isProgressiveMoons: true, prewarmSteps: 24 },
  });
  const snap2Fresh = computeGalaxyLayoutSnapshot({
    nodes: stage2.nodes,
    edges: stage2.edges,
    topicMap: shiftedTopicMap,
    prevPosEntries: [],
    options: { expectedNodeCount: stage2.nodes.length },
  });

  const s2Prog = stage2.nodes.map((n) => ({ ...n, fx: null, fy: null, pinnedPos: false }));
  const s2Fresh = stage2.nodes.map((n) => ({ ...n, fx: null, fy: null, pinnedPos: false }));
  const s2ProgById = new Map(s2Prog.map((n) => [n.id, n]));
  const s2FreshById = new Map(s2Fresh.map((n) => [n.id, n]));
  hydrateGalaxyLayoutSnapshot(s2Prog, s2ProgById, snap2Prog);
  hydrateGalaxyLayoutSnapshot(s2Fresh, s2FreshById, snap2Fresh);

  // Pinned star stays locked at exact user coordinates
  const pinnedAfter = s2ProgById.get("fact:sefa_0");
  assert.equal(pinnedAfter.x, 1234);
  assert.equal(pinnedAfter.y, -987);

  // Shifted unpinned stars must settle close to fresh Stage-2 equilibrium (zero frozen >150px off-home!)
  let checkedShifted = 0;
  for (const prev of s1Live) {
    if (prev.id === "fact:sefa_0" || prev.id === "entity:boiser" || prev.id === "entity:hakimi") continue;
    const after = s2ProgById.get(prev.id);
    const fresh = s2FreshById.get(prev.id);
    assert.ok(after && fresh);
    const homeShift = Math.hypot(after.homeX - prev.homeX, after.homeY - prev.homeY);
    if (homeShift > 100) {
      checkedShifted += 1;
      assert.equal(shouldPreserveUnpinnedGalaxyPos(after, prev), false);
      const distFromFresh = Math.hypot(after.x - fresh.x, after.y - fresh.y);
      assert.ok(
        distFromFresh < 120,
        `shifted unpinned star ${prev.id} froze off-target: distFromFresh=${distFromFresh.toFixed(1)}px (homeShift=${homeShift.toFixed(1)}px)`
      );
    }
  }
  assert.ok(checkedShifted >= 6, `expected >= 6 shifted stars in test fixture, got ${checkedShifted}`);

  // 2) ConstellationGraph smooth deterministic visual glide on moons & refresh (including mid-inflow handoff!)
  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    coreAffinityAdjacency: new Map(),
    duplicateNodes: new Set(),
    visibleKinds: new Set(["entity", "fact", "notebook", "event", "conversation", "self_fact"]),
    domainView: "all",
    showKnowledgeRing: true,
    xrayMode: false,
    onlyIssues: false,
    asOfTs: null,
    autoFit: false,
    reducedMotion: false,
    physicsPaused: false,
    width: 1200,
    height: 800,
    dpr: 1,
    cam: { x: 600, y: 400, scale: 1 },
    fitScale: 1,
    callbacks: {},
    _inflowClockMs: 0,
    _labelLayoutCache: { sig: "stale" },
    _positionsDirty: false,
    atlas: {
      enabled: false,
      key: "orbit",
      data: null,
      focus: null,
      index: null,
      saved: new Map(),
      update(topicMap) {
        this.data = topicMap || null;
      },
      reveal() {},
    },
    fitToView() {},
    _requestRender() {},
    _setHovered() {},
    _clearNebulaSpriteCache() {},
    _bumpVisibilityRev() {},
    _refreshNebulaShownCounts() {},
    wakeAmbient() {},
  });

  // Stage 1 initial load (starts willBloom inflow)
  g.setData(
    { tier: "core", nodes: stage1.nodes, edges: stage1.edges, topic_map: stage1.topicMap, expected_node_count: stage2.nodes.length },
    { preservePositions: false }
  );
  assert.equal(g.inflowActive, true);
  assert.equal(g.alpha, 0);

  // Advance inflow halfway so Stage-1 stars are visibly mid-flight when Stage-2 arrives
  g._inflowClockMs = 0;
  g._paintWithInflow(0, () => {});
  g._inflowClockMs = 360;
  g._paintWithInflow(360, () => {});
  const midStage1Node = g.nodeById.get("fact:dx_0");
  assert.ok(midStage1Node?._inflow, "expected fact:dx_0 to still be mid-inflow at t=360ms");
  const expectedMidVis = g._evalPrevVisualState(midStage1Node, 360);
  assert.equal(expectedMidVis.active, true);
  assert.equal(expectedMidVis.started, true);

  // Stage 2 progressive moons arrives mid-flight with shifted topic coords
  g.setData(
    { tier: "full", nodes: stage2.nodes, edges: stage2.edges, topic_map: shiftedTopicMap, expected_node_count: stage2.nodes.length },
    { preservePositions: true, progressiveStage: "moons" }
  );
  assert.equal(g.alpha, 0);
  assert.equal(g.inflowActive, true);

  const handedOff = g.nodeById.get("fact:dx_0");
  assert.ok(handedOff._inflow, "expected moved star to smoothly glide from mid-inflow position");
  assert.ok(
    Math.hypot(handedOff._inflow.fromX - expectedMidVis.x, handedOff._inflow.fromY - expectedMidVis.y) < 1e-3,
    "mid-inflow handoff must start from exact live visual coordinate"
  );
  const settledTargetX = handedOff.x;
  const settledTargetY = handedOff.y;

  // Run inflow to completion: MUST reach exact target with inflowActive=false and refreshed caches
  g._paintWithInflow(400, () => {});
  g._labelLayoutCache = { sig: "mid" };
  g._positionsDirty = false;
  let paintedFinalX = null;
  let paintedFinalY = null;
  g._paintWithInflow(2500, () => {
    paintedFinalX = handedOff.x;
    paintedFinalY = handedOff.y;
  });
  assert.equal(g.inflowActive, false);
  assert.equal(handedOff._inflow, null);
  assert.equal(paintedFinalX, settledTargetX);
  assert.equal(paintedFinalY, settledTargetY);
  assert.equal(g._labelLayoutCache, null);
  assert.equal(g._positionsDirty, true);

  // Refresh transition also glides moved unpinned stars deterministically (keepVisible=true)
  const settledBeforeRefresh = { x: handedOff.x, y: handedOff.y };
  g.setData(
    { tier: "full", nodes: stage2.nodes, edges: stage2.edges, topic_map: stage1.topicMap, expected_node_count: stage2.nodes.length },
    { preservePositions: true, progressiveStage: "refresh" }
  );
  const afterRefresh = g.nodeById.get("fact:dx_0");
  assert.ok(Math.hypot(afterRefresh.x - settledBeforeRefresh.x, afterRefresh.y - settledBeforeRefresh.y) > 50);
  assert.equal(g.inflowActive, true);
  assert.ok(afterRefresh._inflow && afterRefresh._inflow.keepVisible === true);
  assert.equal(afterRefresh._inflow.fromX, settledBeforeRefresh.x);
  assert.equal(afterRefresh._inflow.fromY, settledBeforeRefresh.y);
});

test("_tick forces Base Canvas redraw on final physics tick (alpha crossing <= 0.0025) and final camAnim tick", () => {
  let sawForceRedraw = false;
  let renderCalls = 0;
  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    running: true,
    suspended: false,
    _docHidden: false,
    rafId: 1,
    _lastFrameTime: 100,
    _inflowClockMs: 0,
    clock: 0,
    reducedMotion: false,
    physicsPaused: false,
    alpha: 0.00252, // > 0.0025 before step, <= 0.0025 after (* 0.986 = 0.00248472)
    inflowActive: false,
    flight: null,
    camAnim: null,
    cam: { x: 0, y: 0, scale: 1 },
    _forceBaseRedraw: false,
    _stepPhysics() {
      this.alpha *= 0.986;
    },
    _render() {
      renderCalls += 1;
      sawForceRedraw = this._forceBaseRedraw;
      this._forceBaseRedraw = false;
    },
    _scheduleNextFrame() {},
  });

  g._tick(116);
  assert.equal(renderCalls, 1);
  assert.ok(g.alpha <= 0.0025, "alpha must have crossed settle threshold on this tick");
  assert.equal(sawForceRedraw, true, "final physics tick must force Base Canvas redraw instead of skipping");

  // Also verify final camAnim completion tick forces Base Canvas redraw
  sawForceRedraw = false;
  g.alpha = 0;
  g.camAnim = {
    startTime: 0,
    duration: 100,
    from: { x: 0, y: 0, scale: 1 },
    to: { x: 10, y: 20, scale: 1.5 },
  };
  g._notifyZoomChange = () => {};
  g._tick(132);
  assert.equal(g.camAnim, null, "camAnim must finish on tick");
  assert.equal(sawForceRedraw, true, "final camAnim tick must force Base Canvas redraw");
});

test("setVisibleKinds and setOnlyIssues avoid spurious reheat in settled Galaxy mode while keeping Topic Atlas reheat", () => {
  let renderRequested = 0;
  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes: [],
    nodeById: new Map(),
    edges: [],
    visibleKinds: new Set(["fact", "entity"]),
    onlyIssues: false,
    xrayMode: false,
    alpha: 0,
    searchHits: new Set(),
    galaxyState: { nebulae: [] },
    atlas: { enabled: false, reveal() {} },
    _refreshNebulaShownCounts() {},
    _bumpVisibilityRev() {},
    wakeAmbient() {},
    _requestRender() {
      renderRequested += 1;
    },
  });

  g.setVisibleKinds(new Set(["fact"]));
  assert.equal(g.alpha, 0, "settled Galaxy view switch must not perturb physics");
  assert.equal(renderRequested, 1);

  g.setOnlyIssues(true);
  assert.equal(g.alpha, 0, "settled Galaxy onlyIssues toggle must not perturb physics");
  assert.equal(renderRequested, 2);

  // Topic Atlas mode still reheats as before
  g.atlas.enabled = true;
  g.setVisibleKinds(new Set(["fact", "entity"]));
  assert.ok(g.alpha >= 0.32, "Topic Atlas mode should still reheat on visible kind change");
});

test("setData arriving mid-flight captures live flight coordinates for smooth handoff instead of snapping", () => {
  const stage1 = buildRichGalaxyFixture({ includeEvents: false });
  const stage2 = buildRichGalaxyFixture({ includeEvents: true });

  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    coreAffinityAdjacency: new Map(),
    duplicateNodes: new Set(),
    visibleKinds: new Set(["entity", "fact", "notebook", "event", "conversation", "self_fact"]),
    domainView: "all",
    showKnowledgeRing: true,
    xrayMode: false,
    onlyIssues: false,
    asOfTs: null,
    autoFit: false,
    reducedMotion: false,
    physicsPaused: false,
    width: 1200,
    height: 800,
    dpr: 1,
    cam: { x: 600, y: 400, scale: 1 },
    fitScale: 1,
    callbacks: {},
    _inflowClockMs: 0,
    atlas: {
      enabled: false,
      key: "orbit",
      data: null,
      focus: null,
      index: null,
      saved: new Map(),
      update(topicMap) {
        this.data = topicMap || null;
      },
      reveal() {},
    },
    fitToView() {},
    _requestRender() {},
    _setHovered() {},
    _clearNebulaSpriteCache() {},
    _bumpVisibilityRev() {},
    _refreshNebulaShownCounts() {},
    wakeAmbient() {},
  });

  g.setData(
    { tier: "galaxy", nodes: stage1.nodes, edges: stage1.edges, topic_map: stage1.topicMap, expected_node_count: stage2.nodes.length },
    { preservePositions: false }
  );
  // Finish initial inflow
  g._paintWithInflow(0, () => {});
  g._paintWithInflow(5000, () => {});
  const targetNode = g.nodeById.get("fact:dx_0");
  assert.ok(targetNode);

  // Simulate an active mid-flight transition (at t=50%, node visually halfway from screen (0,0) -> world (-600,-400))
  const now = performance.now();
  g.flight = {
    start: now - 320,
    points: [{ node: targetNode, fromX: 0, fromY: 0 }],
  };
  g.setData(
    { tier: "full", nodes: stage2.nodes, edges: stage2.edges, topic_map: stage2.topicMap, expected_node_count: stage2.nodes.length },
    { preservePositions: true, progressiveStage: "moons" }
  );

  assert.equal(g.flight, null);
  const after = g.nodeById.get("fact:dx_0");
  assert.equal(g.inflowActive, true);
  assert.ok(after._inflow && after._inflow.keepVisible === true, "mid-flight node must smoothly hand off to deterministic glide");
  const expectedFromX = targetNode.x + (-600 - targetNode.x) * 0.5;
  assert.ok(
    Math.abs(after._inflow.fromX - expectedFromX) < 35,
    `expected flight handoff near midpoint ${expectedFromX.toFixed(1)}, got ${after._inflow.fromX.toFixed(1)}`
  );
});


