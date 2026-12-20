import assert from "node:assert/strict";
import { performance } from "node:perf_hooks";
import test from "node:test";
import {
  applyGalaxyForces,
  resolveBinaryCore,
  resolveTargetNebulaForSelf,
  seedFocusedTopicSolarSystem,
  seedSemanticGalaxy,
  stepBinaryCoreOrbit,
  synthesizeBinaryCoreTidalEdges,
} from "../src/hakimi_memory/inspector_ui/galaxy_layout.js";
import {
  computeGalaxyLayoutSnapshot,
  hydrateGalaxyLayoutSnapshot,
} from "../src/hakimi_memory/inspector_ui/galaxy_worker_client.js";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import {
  describeSelfHoming,
  formatKnowledgeMemoryRelation,
} from "../src/hakimi_memory/inspector_ui/graph_hud.js";
import { TopicAtlas } from "../src/hakimi_memory/inspector_ui/topic_map.js";

function dist(a, b) {
  return Math.hypot((a.x ?? a.homeX) - (b.x ?? b.homeX), (a.y ?? a.homeY) - (b.y ?? b.homeY));
}

function makeNode(id, kind, extra = {}) {
  const [, raw = id] = id.split(":");
  return {
    id,
    raw_id: raw,
    kind,
    zone: kind === "session" ? 1 : 2,
    label: kind === "entity" ? `@${raw}` : raw,
    degree: 2,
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

/**
 * Full physics settlement harness mirroring ConstellationGraph._stepPhysics() in Galaxy mode:
 * chargeScale-weighted Coulomb repulsion + applyGalaxyForces + 0.84 damping + speed cap 18.
 */
function simulateGalaxyPhysics(nodes, edges, galaxyState, steps = 110, startAlpha = 0.92) {
  let alpha = startAlpha;
  const repulseBase = 3900;
  const range = 360;

  for (let step = 0; step < steps && alpha > 0.0025; step += 1) {
    const active = [...nodes].sort((a, b) => a.x - b.x);
    const nLen = active.length;
    for (let i = 0; i < nLen; i += 1) {
      const ni = active[i];
      const ci = ni.chargeScale ?? 1;
      if (ci === 0) continue;
      for (let j = i + 1; j < nLen; j += 1) {
        const nj = active[j];
        const cj = nj.chargeScale ?? 1;
        if (cj === 0) continue;
        let dx = nj.x - ni.x;
        if (dx > range) break;
        let dy = nj.y - ni.y;
        let d2 = dx * dx + dy * dy;
        if (d2 > range * range) continue;
        if (d2 < 1) {
          dx = 0.7;
          dy = -0.7;
          d2 = 1.98;
        }
        const d = Math.sqrt(d2);
        const ux = dx / d;
        const uy = dy / d;
        const charge = ci * cj;
        const force = (repulseBase / Math.max(520, d2)) * alpha * charge;
        ni.vx -= ux * force;
        ni.vy -= uy * force;
        nj.vx += ux * force;
        nj.vy += uy * force;

        const minSep = (ni.radius || 10) + (nj.radius || 10) + (ni.galaxyRole === "sun" || nj.galaxyRole === "sun" ? 44 : 28);
        if (d < minSep) {
          const push = (minSep - d) * 0.14 * alpha * charge;
          ni.vx -= ux * push;
          ni.vy -= uy * push;
          nj.vx += ux * push;
          nj.vy += uy * push;
        }
      }
    }

    applyGalaxyForces(nodes, edges, galaxyState, alpha);

    for (const n of nodes) {
      if (galaxyState.core.coreIds.has(n.id)) continue;
      if (n.fx !== null && n.fx !== undefined) {
        n.x = n.fx;
        n.y = n.fy;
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
}

function buildMultiNebulaFixture({ withCoords = true } = {}) {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    // Inner corona pure-bond memories
    makeNode("notebook:contract", "notebook", { label: "核心约定", pinned: true, degree: 2 }),
    makeNode("fact:bond1", "fact", { label: "BOISER与哈基米的羁绊", entities: ["BOISER", "哈基米"], degree: 3 }),
    makeNode("event:bond_ev1", "event", { label: "晚安对话", degree: 1 }),
    // Topic 0: Hakimi Memory (entities DX4600, FTS5)
    makeNode("entity:dx4600", "entity", { label: "@DX4600", degree: 8 }),
    makeNode("entity:fts5", "entity", { label: "@SQLite FTS5", degree: 5 }),
    // Topic 1: Antigravity (semantically close to Topic 0)
    makeNode("entity:agy", "entity", { label: "@Antigravity", degree: 7 }),
    makeNode("entity:ramdisk", "entity", { label: "@RamDisk", degree: 5 }),
    // Topic 2: Sefa Novel (orthogonal topic)
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 8 }),
    makeNode("entity:tavern", "entity", { label: "@火漆信匣", degree: 5 }),
    // Zone 1 sessions
    makeNode("session:qq1", "session", { label: "QQ群聊", zone: 1, degree: 1 }),
    makeNode("session:tg1", "session", { label: "TG群聊", zone: 1, degree: 1 }),
  ];

  const edges = [
    makeEdge("fact:bond1", "entity:boiser", "has_entity"),
    makeEdge("fact:bond1", "entity:hakimi", "has_entity"),
    makeEdge("fact:bond1", "event:bond_ev1", "evidence"),
  ];

  const by_node = {
    "entity:dx4600": [0],
    "entity:fts5": [0],
    "entity:agy": [1, 0],
    "entity:ramdisk": [1],
    "entity:sefa": [2],
    "entity:tavern": [2],
  };

  const node_coords = {};

  // Topic 0 facts & cited events
  for (let i = 0; i < 4; i += 1) {
    const fid = `fact:mem_${i}`;
    const eid = `event:mem_ev_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `DX4600 记忆架构 ${i}`,
        entities: ["BOISER", "DX4600"],
        tags: ["系统", "DX4600"],
        degree: 3,
      }),
      makeNode(eid, "event", {
        label: `DX4600 讨论 ${i}`,
        meta: { conversation_key: "conv_mem", conversation_index: i },
        degree: 2,
      })
    );
    edges.push(
      makeEdge(fid, "entity:dx4600", "has_entity"),
      makeEdge(fid, "entity:boiser", "has_entity"),
      makeEdge(fid, eid, "evidence")
    );
    by_node[fid] = [0];
    by_node[eid] = [0];
    node_coords[fid] = [0.78 + i * 0.02, 0.08 + i * 0.015];
    node_coords[eid] = [0.79 + i * 0.02, 0.09 + i * 0.015];
  }
  nodes.push(
    makeNode("conversation:conv_mem", "conversation", { label: "DX4600 会话", degree: 2 }),
    makeNode("fact:mem_fts", "fact", { label: "FTS5 混合检索", entities: ["SQLite FTS5"], tags: ["FTS5"], degree: 2 }),
    makeNode("fact:mem_bridge", "fact", {
      label: "DX4600 与 FTS5 联动",
      entities: ["DX4600", "SQLite FTS5"],
      degree: 3,
    })
  );
  edges.push(
    makeEdge("conversation:conv_mem", "event:mem_ev_0", "conversation_start"),
    makeEdge("event:mem_ev_0", "event:mem_ev_1", "next_turn"),
    makeEdge("fact:mem_fts", "entity:fts5", "has_entity"),
    makeEdge("fact:mem_bridge", "entity:dx4600", "has_entity"),
    makeEdge("fact:mem_bridge", "entity:fts5", "has_entity")
  );
  by_node["conversation:conv_mem"] = [0];
  by_node["fact:mem_fts"] = [0];
  by_node["fact:mem_bridge"] = [0];
  node_coords["fact:mem_fts"] = [0.74, 0.04];
  node_coords["fact:mem_bridge"] = [0.76, 0.06];

  // Topic 1 facts & events (high co-membership & cross-link affinity with Topic 0)
  for (let i = 0; i < 4; i += 1) {
    const fid = `fact:agy_${i}`;
    const eid = `event:agy_ev_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `Antigravity 插件 ${i}`,
        entities: ["哈基米", "Antigravity"],
        tags: ["配置", "Antigravity"],
        degree: 3,
      }),
      makeNode(eid, "event", {
        label: `AGY 对话 ${i}`,
        meta: { conversation_key: "conv_agy", conversation_index: i },
        degree: 2,
      })
    );
    edges.push(
      makeEdge(fid, "entity:agy", "has_entity"),
      makeEdge(fid, "entity:hakimi", "has_entity"),
      makeEdge(fid, eid, "evidence")
    );
    by_node[fid] = i < 2 ? [1, 0] : [1];
    by_node[eid] = [1];
    node_coords[fid] = [0.72 + i * 0.015, 0.24 + i * 0.015];
    node_coords[eid] = [0.73 + i * 0.015, 0.25 + i * 0.015];
  }
  nodes.push(
    makeNode("fact:ram_0", "fact", { label: "RamDisk 缓存", entities: ["RamDisk"], tags: ["RamDisk"], degree: 2 })
  );
  edges.push(
    makeEdge("fact:ram_0", "entity:ramdisk", "has_entity"),
    makeEdge("fact:agy_0", "fact:mem_0", "fact_link"),
    makeEdge("fact:agy_1", "entity:dx4600", "has_entity")
  );
  by_node["fact:ram_0"] = [1];
  node_coords["fact:ram_0"] = [0.68, 0.28];

  // Topic 2 facts & events (orthogonal Sefa novel)
  for (let i = 0; i < 4; i += 1) {
    const fid = `fact:sefa_${i}`;
    const eid = `event:sefa_ev_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `Sefa 世界观 ${i}`,
        entities: ["Sefa"],
        tags: ["Sefa", "奇幻"],
        degree: 3,
      }),
      makeNode(eid, "event", {
        label: `Sefa 灵感 ${i}`,
        meta: { conversation_key: "conv_sefa", conversation_index: i },
        degree: 2,
      })
    );
    edges.push(
      makeEdge(fid, "entity:sefa", "has_entity"),
      makeEdge(fid, eid, "evidence")
    );
    by_node[fid] = [2];
    by_node[eid] = [2];
    node_coords[fid] = [-0.82 + i * 0.015, -0.18 - i * 0.015];
    node_coords[eid] = [-0.83 + i * 0.015, -0.19 - i * 0.015];
  }
  nodes.push(
    makeNode("fact:tavern_0", "fact", { label: "火漆信匣章节", entities: ["火漆信匣"], tags: ["火漆信匣"], degree: 2 }),
    makeNode("episode:ep_sefa", "episode", { label: "Sefa 归档", degree: 2 })
  );
  edges.push(
    makeEdge("fact:tavern_0", "entity:tavern", "has_entity"),
    makeEdge("episode:ep_sefa", "event:sefa_ev_0", "evidence")
  );
  by_node["fact:tavern_0"] = [2];
  by_node["episode:ep_sefa"] = [2];
  node_coords["fact:tavern_0"] = [-0.76, -0.25];

  const topicMap = {
    version: 1,
    group_count: 3,
    secondary_ratio: 0.55,
    by_node,
    ...(withCoords
      ? {
          topic_coords: [
            [0.82, 0.08],
            [0.74, 0.25],
            [-0.82, -0.18],
          ],
          topic_affinity: [
            [1.0, 0.78, 0.04],
            [0.78, 1.0, 0.03],
            [0.04, 0.03, 1.0],
          ],
          node_coords,
        }
      : {}),
  };

  return { nodes, edges, topicMap };
}

/* ---------- Test 1: Binary Core Resolution & Orbital Stepping ---------- */

test("resolveBinaryCore prefers canonical BOISER & 哈基米 over aliases and Zone 1/non-entity nodes", () => {
  const nodes = [
    makeNode("entity:master", "entity", { label: "@主人", degree: 90 }),
    makeNode("entity:boiser_lo", "entity", { label: "@boiser", degree: 12 }),
    makeNode("entity:boiser_hi", "entity", { label: "  BOISER  ", degree: 35 }),
    makeNode("entity:hakimi_en", "entity", { label: "@Hakimi", degree: 99 }),
    makeNode("entity:hakimi_cn", "entity", { label: "@哈基米", degree: 24 }),
    makeNode("entity:boiser_z1", "entity", { label: "@BOISER", zone: 1, degree: 500 }),
    makeNode("fact:boiser", "fact", { label: "BOISER", degree: 500 }),
  ];

  const { boiserNode, hakimiNode, coreIds } = resolveBinaryCore(nodes);
  assert.equal(boiserNode?.id, "entity:boiser_hi");
  assert.equal(hakimiNode?.id, "entity:hakimi_cn");
  assert.deepEqual([...coreIds].sort(), ["entity:boiser_hi", "entity:hakimi_cn"]);

  // Alias fallback (主人 + 咕咕噜·吉米尼·吉米奈 via raw_id/label)
  const aliasRes = resolveBinaryCore([
    makeNode("entity:m", "entity", { label: "主人", degree: 10 }),
    makeNode("entity:g", "entity", { label: "@咕咕噜·吉米尼·吉米奈", degree: 15 }),
  ]);
  assert.equal(aliasRes.boiserNode?.id, "entity:m");
  assert.equal(aliasRes.hakimiNode?.id, "entity:g");
  assert.equal(aliasRes.coreIds.size, 2);

  // Zero protagonists
  const emptyRes = resolveBinaryCore([makeNode("entity:dx4600", "entity", { label: "@DX4600" })]);
  assert.equal(emptyRes.boiserNode, null);
  assert.equal(emptyRes.hakimiNode, null);
  assert.equal(emptyRes.coreIds.size, 0);
});

test("binary core places BOISER & 哈基米 opposite at r=68, steps smoothly, pauses on reducedMotion, respects pins", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture();
  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  const { boiserNode, hakimiNode, binaryRadius, baseAngle, omega } = state.core;

  assert.equal(state.core.coreScale, 1.0);
  assert.equal(binaryRadius, 68);
  assert.equal(boiserNode.galaxyRole, "core_boiser");
  assert.equal(hakimiNode.galaxyRole, "core_hakimi");
  assert.equal(boiserNode.chargeScale, 0);
  assert.equal(hakimiNode.chargeScale, 0);
  assert.equal(boiserNode.anchorStrength, 0);
  assert.equal(hakimiNode.anchorStrength, 0);
  assert.equal(boiserNode.radialStrength, 0);
  assert.equal(hakimiNode.radialStrength, 0);

  // Opposite positions at r = 68
  assert(Math.abs(Math.hypot(boiserNode.x, boiserNode.y) - 68) < 1e-6);
  assert(Math.abs(Math.hypot(hakimiNode.x, hakimiNode.y) - 68) < 1e-6);
  assert(Math.abs(boiserNode.x + hakimiNode.x) < 1e-6);
  assert(Math.abs(boiserNode.y + hakimiNode.y) < 1e-6);
  assert(Math.abs(boiserNode.x - -68 * Math.cos(baseAngle)) < 1e-6);
  assert(Math.abs(boiserNode.y - -68 * Math.sin(baseAngle)) < 1e-6);

  // Paused when reducedMotion = true
  const bx0 = boiserNode.x;
  const by0 = boiserNode.y;
  stepBinaryCoreOrbit(state, 15, true, false);
  assert.equal(state.core.currentAngle, baseAngle);
  assert.equal(boiserNode.x, bx0);
  assert.equal(boiserNode.y, by0);

  // Paused when physicsPaused = true
  stepBinaryCoreOrbit(state, 15, false, true);
  assert.equal(state.core.currentAngle, baseAngle);
  assert.equal(boiserNode.x, bx0);

  // Advances smoothly when active
  stepBinaryCoreOrbit(state, 10, false, false);
  const expectedTheta = baseAngle + 10 * omega;
  assert(Math.abs(state.core.currentAngle - expectedTheta) < 1e-9);
  assert(Math.abs(boiserNode.x - -68 * Math.cos(expectedTheta)) < 1e-6);
  assert(Math.abs(hakimiNode.y - 68 * Math.sin(expectedTheta)) < 1e-6);
  assert.equal(boiserNode.homeX, boiserNode.x);
  assert.equal(hakimiNode.homeY, hakimiNode.y);

  // Respects pinned core node
  boiserNode.pinnedPos = true;
  boiserNode.fx = 12;
  boiserNode.fy = -34;
  boiserNode.x = 12;
  boiserNode.y = -34;
  stepBinaryCoreOrbit(state, 20, false, false);
  assert.equal(boiserNode.x, 12);
  assert.equal(boiserNode.y, -34);
  assert(Math.abs(hakimiNode.x - 68 * Math.cos(baseAngle + 20 * omega)) < 1e-6);

  // Single protagonist lands at (0, 0) with binaryRadius = 0
  const soloNodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 10 }),
    makeNode("entity:dx", "entity", { label: "@DX4600", degree: 3 }),
    makeNode("fact:f1", "fact", { entities: ["DX4600"] }),
  ];
  const soloState = seedSemanticGalaxy(soloNodes, [makeEdge("fact:f1", "entity:dx", "has_entity")], null);
  assert.equal(soloState.core.binaryRadius, 0);
  assert.equal(soloState.core.boiserNode.x, 0);
  assert.equal(soloState.core.boiserNode.y, 0);
  stepBinaryCoreOrbit(soloState, 12, false, false);
  assert.equal(soloState.core.boiserNode.x, 0);
  assert.equal(soloState.core.boiserNode.y, 0);
});

/* ---------- Test 2: Event Horizon Exclusion, Corona, Sessions & Zero Type Rings ---------- */

test("all non-core nodes have radialStrength=0 and settle outside event horizon (r >= 200)", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });
  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  // Every node must have radialStrength === 0
  for (const n of nodes) {
    assert.equal(n.radialStrength, 0, `expected radialStrength=0 on ${n.id}`);
    assert(Number.isFinite(n.x) && Number.isFinite(n.y), `non-finite coords on ${n.id}`);
  }

  // Verify Zone B corona placement
  const contract = nodes.find((n) => n.id === "notebook:contract");
  const bondFact = nodes.find((n) => n.id === "fact:bond1");
  const bondEvent = nodes.find((n) => n.id === "event:bond_ev1");
  for (const cn of [contract, bondFact, bondEvent]) {
    const r = Math.hypot(cn.homeX, cn.homeY);
    assert.equal(cn.galaxyRole, "corona", `${cn.id} should be in inner corona`);
    assert(r >= 242 - 1e-6 && r <= 345 + 1e-6, `${cn.id} corona radius ${r} out of [242, 345]`);
    assert.equal(cn.anchorStrength, 0.09);
    assert.equal(cn.chargeScale, 0.65);
  }

  // Verify Zone D satellite sessions
  for (const sid of ["session:qq1", "session:tg1"]) {
    const s = nodes.find((n) => n.id === sid);
    assert.equal(s.galaxyRole, "satellite_session");
    assert(Math.abs(Math.hypot(s.homeX, s.homeY) - (state.chartRadius + 170)) < 1e-4);
    assert.equal(s.anchorStrength, 0.16);
    assert.equal(s.chargeScale, 0.8);
  }

  // Artificially shove a non-core node inside the event horizon before settling
  bondFact.x = 45;
  bondFact.y = -30;

  simulateGalaxyPhysics(nodes, edges, state, 120, 0.95);

  for (const n of nodes) {
    if (state.core.coreIds.has(n.id)) continue;
    const r = Math.hypot(n.x, n.y);
    assert(r >= 200, `non-core node ${n.id} (${n.galaxyRole}) breached event horizon at r=${r.toFixed(1)}`);
  }
});

/* ---------- Test 3: Entity-Centric Proximity & Zero Concentric Type Segregation ---------- */

test("facts settle dramatically closer to their connected entity sun than to unrelated entities", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });
  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  const dx = nodes.find((n) => n.id === "entity:dx4600");
  const sefa = nodes.find((n) => n.id === "entity:sefa");
  const fts = nodes.find((n) => n.id === "entity:fts5");
  const memFacts = [0, 1, 2, 3].map((i) => nodes.find((n) => n.id === `fact:mem_${i}`));
  const sefaFacts = [0, 1, 2, 3].map((i) => nodes.find((n) => n.id === `fact:sefa_${i}`));
  const bridge = nodes.find((n) => n.id === "fact:mem_bridge");

  // Check initial seeded proximity
  for (const f of memFacts) {
    assert(dist(f, dx) < dist(f, sefa) * 0.25, `${f.id} should seed right around DX4600`);
  }
  for (const f of sefaFacts) {
    assert(dist(f, sefa) < dist(f, dx) * 0.25, `${f.id} should seed right around Sefa`);
  }

  // Run full physics settling and re-verify!
  simulateGalaxyPhysics(nodes, edges, state, 110, 0.9);

  for (const f of memFacts) {
    const dOwn = dist(f, dx);
    const dOther = dist(f, sefa);
    assert(dOwn < 180, `${f.id} drifted too far from DX4600 (${dOwn.toFixed(1)}px)`);
    assert(dOwn < dOther * 0.3, `${f.id} not closer to DX4600 (${dOwn.toFixed(1)}) than Sefa (${dOther.toFixed(1)})`);
  }
  for (const f of sefaFacts) {
    const dOwn = dist(f, sefa);
    const dOther = dist(f, dx);
    assert(dOwn < 180, `${f.id} drifted too far from Sefa (${dOwn.toFixed(1)}px)`);
    assert(dOwn < dOther * 0.3, `${f.id} not closer to Sefa (${dOwn.toFixed(1)}) than DX4600 (${dOther.toFixed(1)})`);
  }

  // Multi-entity bridge fact sits closer to both DX4600 and FTS5 than to Sefa
  const bridgeMid = { x: (dx.x + fts.x) / 2, y: (dx.y + fts.y) / 2 };
  assert(dist(bridge, bridgeMid) < dist(bridge, sefa) * 0.35);
});

/* ---------- Test 4: Evidence Moons Orbit Cited Facts Tightly & Never Blow Apart Solar Systems ---------- */

test("evidence moons radiate tightly beside cited facts and low-mass crowds never shatter solar systems", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });

  // Add 180 uncited events in the same conversation to verify low chargeScale (0.11) stability
  for (let i = 0; i < 180; i += 1) {
    const evId = `event:crowd_${i}`;
    nodes.push(
      makeNode(evId, "event", {
        label: `闲聊 ${i}`,
        meta: { conversation_key: "conv_mem", conversation_index: 10 + i },
        degree: 1,
      })
    );
    edges.push(makeEdge(i === 0 ? "event:mem_ev_1" : `event:crowd_${i - 1}`, evId, "next_turn"));
    topicMap.by_node[evId] = [0];
  }

  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  const memFact0 = nodes.find((n) => n.id === "fact:mem_0");
  const memEv0 = nodes.find((n) => n.id === "event:mem_ev_0");
  const sefaFact0 = nodes.find((n) => n.id === "fact:sefa_0");
  const dx = nodes.find((n) => n.id === "entity:dx4600");

  assert.equal(memEv0.galaxyRole, "moon");
  assert.equal(memEv0.chargeScale, 0.11);
  assert.equal(memEv0.anchorStrength, 0.115);

  // Seeded distance must be within [28, 54] (plus small floating tolerance)
  const seededDist = dist(memEv0, memFact0);
  assert(seededDist >= 27.5 && seededDist <= 55.5, `seeded moon distance ${seededDist.toFixed(1)} out of [28, 54]`);

  // Primary moon radiates outward along entity -> fact vector
  const dotOut =
    (memEv0.homeX - memFact0.homeX) * (memFact0.homeX - dx.homeX) +
    (memEv0.homeY - memFact0.homeY) * (memFact0.homeY - dx.homeY);
  assert(dotOut > 0, "primary evidence moon should radiate outward along entity -> fact vector");

  // After physics settling with 180 crowd events, evidence moon still sits much tighter to cited fact than unrelated fact,
  // and DX4600's facts still stay anchored near DX4600!
  simulateGalaxyPhysics(nodes, edges, state, 95, 0.85);
  assert(dist(memEv0, memFact0) < dist(memEv0, sefaFact0) * 0.25);
  assert(dist(memFact0, dx) < 200, `crowd events blew apart DX4600 solar system (${dist(memFact0, dx).toFixed(1)}px)`);
});

/* ---------- Test 5: Semantic Proximity Preservation (v2 topic_coords, live v1 affinity, fallback null) ---------- */

test("semantically close topics sit closer than orthogonal topics with backend topic_coords", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });
  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  assert.equal(state.nebulae.length, 3);
  const t0 = state.nebulae.find((g) => g.index === 0);
  const t1 = state.nebulae.find((g) => g.index === 1);
  const t2 = state.nebulae.find((g) => g.index === 2);

  // Titles exclude BOISER, 哈基米, and generic stopwords like 系统 / 配置
  for (const neb of state.nebulae) {
    assert(neb.name && neb.name.length > 0);
    assert(!["boiser", "哈基米", "系统", "配置"].includes(neb.name.toLowerCase()));
    assert(Math.hypot(neb.x, neb.y) >= 400);
    assert(neb.count > 0);
    assert(Array.isArray(neb.primaryEntities));
  }

  const d01 = dist(t0, t1);
  const d02 = dist(t0, t2);
  const d12 = dist(t1, t2);
  assert(d01 < d02 * 0.72, `close topics d01=${d01.toFixed(1)} should be much smaller than orthogonal d02=${d02.toFixed(1)}`);
  assert(d01 < d12 * 0.72, `close topics d01=${d01.toFixed(1)} should be much smaller than orthogonal d12=${d12.toFixed(1)}`);
});

test("live DX4600 v1 topic_map without topic_coords orders and clusters related topics via affinity", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: false });
  assert.equal(topicMap.topic_coords, undefined);
  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  assert.equal(state.nebulae.length, 3);
  const t0 = state.nebulae.find((g) => g.index === 0);
  const t1 = state.nebulae.find((g) => g.index === 1);
  const t2 = state.nebulae.find((g) => g.index === 2);

  const d01 = dist(t0, t1);
  const d02 = dist(t0, t2);
  const d12 = dist(t1, t2);
  assert(d01 < d02, `v1 affinity: d01=${d01.toFixed(1)} should be < d02=${d02.toFixed(1)}`);
  assert(d01 < d12, `v1 affinity: d01=${d01.toFixed(1)} should be < d12=${d12.toFixed(1)}`);
});

test("fallback label propagation works deterministically when topicMap is null/empty", () => {
  const { nodes, edges } = buildMultiNebulaFixture({ withCoords: false });
  const stateA = seedSemanticGalaxy(nodes, edges, null);
  const snapA = nodes.map((n) => [n.id, n.homeX, n.homeY, n.nebulaTopic]);

  // Re-run on same node objects to verify idempotence & determinism (including episode nodes!)
  const stateB = seedSemanticGalaxy(nodes, edges, null);
  const snapB = nodes.map((n) => [n.id, n.homeX, n.homeY, n.nebulaTopic]);

  assert(stateA.nebulae.length >= 2 && stateA.nebulae.length <= 8);
  assert.deepEqual(snapA, snapB);
  for (const n of nodes) {
    assert(Number.isFinite(n.homeX) && Number.isFinite(n.homeY));
    assert(n.galaxyRole, `missing galaxyRole on ${n.id}`);
  }
});

test("edge cases: k=1 single topic_coords=[[0,0]] and 8 dense nebulae remain finite and well spaced", () => {
  // k = 1
  const n1 = [
    makeNode("entity:boiser", "entity", { label: "@BOISER" }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米" }),
    makeNode("entity:solo", "entity", { label: "@SoloProj" }),
    makeNode("fact:s1", "fact", { entities: ["SoloProj"] }),
  ];
  const e1 = [makeEdge("fact:s1", "entity:solo", "has_entity")];
  const tm1 = {
    version: 1,
    group_count: 1,
    by_node: { "entity:solo": [0], "fact:s1": [0] },
    topic_coords: [[0, 0]],
    node_coords: { "fact:s1": [0, 0] },
  };
  const st1 = seedSemanticGalaxy(n1, e1, tm1);
  assert.equal(st1.nebulae.length, 1);
  assert(Math.hypot(st1.nebulae[0].x, st1.nebulae[0].y) >= 480);

  // k = 8 dense nebulae
  const n8 = [
    makeNode("entity:boiser", "entity", { label: "@BOISER" }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米" }),
  ];
  const e8 = [];
  const by8 = {};
  const tc8 = [];
  for (let k = 0; k < 8; k += 1) {
    const ang = (k / 8) * Math.PI * 2;
    tc8.push([Math.cos(ang) * 0.75, Math.sin(ang) * 0.75]);
    const eid = `entity:t${k}`;
    n8.push(makeNode(eid, "entity", { label: `@TopicEnt${k}`, degree: 4 }));
    by8[eid] = [k];
    for (let f = 0; f < 3; f += 1) {
      const fid = `fact:t${k}_${f}`;
      n8.push(makeNode(fid, "fact", { entities: [`TopicEnt${k}`], degree: 2 }));
      e8.push(makeEdge(fid, eid, "has_entity"));
      by8[fid] = [k];
    }
  }
  const st8 = seedSemanticGalaxy(n8, e8, { version: 1, group_count: 8, by_node: by8, topic_coords: tc8 });
  assert.equal(st8.nebulae.length, 8);
  for (let i = 0; i < 8; i += 1) {
    assert(Math.hypot(st8.nebulae[i].x, st8.nebulae[i].y) >= 480);
    for (let j = i + 1; j < 8; j += 1) {
      assert(dist(st8.nebulae[i], st8.nebulae[j]) > 260);
    }
  }
});

/* ---------- Test 6: Binary Core Edges Exert ZERO Pull During applyGalaxyForces ---------- */

test("applyGalaxyForces skips all binary core edges, xray/thread edges, and cross-nebula turn springs", () => {
  const boiser = makeNode("entity:boiser", "entity", { label: "@BOISER" });
  const hakimi = makeNode("entity:hakimi", "entity", { label: "@哈基米" });
  const ent = makeNode("entity:dx", "entity", { label: "@DX4600" });
  const fact = makeNode("fact:f1", "fact", { entities: ["BOISER", "哈基米", "DX4600"] });

  const nodes = [boiser, hakimi, ent, fact];
  const edges = [
    makeEdge("fact:f1", "entity:boiser", "has_entity"),
    makeEdge("fact:f1", "entity:hakimi", "has_entity"),
    makeEdge("fact:f1", "entity:dx", "duplicate", { xray_only: true }),
    makeEdge("fact:f1", "entity:dx", "episode_thread"),
  ];

  const state = seedSemanticGalaxy(nodes, edges, null);

  // Place fact & entity exactly at their homes far outside exclusionRadius so home gravity = 0
  fact.x = fact.homeX = 900;
  fact.y = fact.homeY = 0;
  ent.x = ent.homeX = 1100;
  ent.y = ent.homeY = 0;
  for (const n of nodes) {
    n.vx = 0;
    n.vy = 0;
  }

  applyGalaxyForces(nodes, edges, state, 0.95);

  assert.equal(fact.vx, 0, "binary core edges must exert ZERO x-pull on domain fact");
  assert.equal(fact.vy, 0, "binary core edges must exert ZERO y-pull on domain fact");
  assert.equal(ent.vx, 0, "xray/episode_thread edges must exert ZERO pull");
  assert.equal(boiser.vx, 0);
  assert.equal(hakimi.vx, 0);

  // Verify asymmetric has_entity ratio (fact moves 0.78, entity moves 0.22)
  const hasEntEdge = [makeEdge("fact:f1", "entity:dx", "has_entity")];
  applyGalaxyForces(nodes, hasEntEdge, state, 1.0);
  assert(fact.vx > 0 && ent.vx < 0);
  const ratio = Math.abs(fact.vx / ent.vx);
  assert(Math.abs(ratio - 0.78 / 0.22) < 1e-6, `expected 0.78/0.22 ratio, got ${ratio}`);

  // Verify cross-nebula next_turn spring exerts ZERO force while intra-nebula stays active
  const evA = makeNode("event:a", "event", { x: 600, y: 0, homeX: 600, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
  const evB = makeNode("event:b", "event", { x: 750, y: 0, homeX: 750, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
  applyGalaxyForces([evA, evB], [makeEdge("event:a", "event:b", "next_turn")], state, 1.0);
  const intraForce = evA.vx;
  assert(intraForce > 0, `expected positive intra-nebula next_turn spring force, got ${intraForce}`);

  const evC = makeNode("event:c", "event", { x: 600, y: 0, homeX: 600, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
  const evD = makeNode("event:d", "event", { x: 750, y: 0, homeX: 750, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t1" });
  applyGalaxyForces([evC, evD], [makeEdge("event:c", "event:d", "next_turn")], state, 1.0);

  assert.equal(evC.vx, 0, `expected ZERO cross-nebula next_turn force on src, got ${evC.vx}`);
  assert.equal(evD.vx, 0, `expected ZERO cross-nebula next_turn force on dst, got ${evD.vx}`);
});

/* ---------- Test 7: Zero Input Mutation & Pinned Position Preservation ---------- */

test("seedSemanticGalaxy never mutates topicMap or edges and preserves previous positions & pins", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });
  const origTopicJson = JSON.stringify(topicMap);
  const origEdgesJson = JSON.stringify(edges);
  const origOrder = nodes.map((n) => n.id);

  const previous = new Map([
    ["fact:mem_0", { x: 412, y: -288, pinnedPos: true, fx: 412, fy: -288 }],
    ["fact:sefa_0", { x: -510, y: 310, pinnedPos: false, fx: null, fy: null }],
  ]);

  seedSemanticGalaxy(nodes, edges, topicMap, previous);

  assert.equal(JSON.stringify(topicMap), origTopicJson, "topicMap must NEVER be mutated");
  assert.equal(JSON.stringify(edges), origEdgesJson, "edges must NEVER be mutated");
  assert.deepEqual(nodes.map((n) => n.id), origOrder, "nodes array order must NEVER be mutated");

  const pinned = nodes.find((n) => n.id === "fact:mem_0");
  assert.equal(pinned.x, 412);
  assert.equal(pinned.y, -288);
  assert.equal(pinned.fx, 412);
  assert.equal(pinned.fy, -288);
  assert.equal(pinned.pinnedPos, true);

  const moved = nodes.find((n) => n.id === "fact:sefa_0");
  assert.equal(moved.x, -510);
  assert.equal(moved.y, 310);
  assert(!moved.pinnedPos);
});

/* ---------- Test 8: Single-Topic Focused Solar System ---------- */

test("seedFocusedTopicSolarSystem builds an entity-centric solar system with orbiting facts and evidence moons", () => {
  const localNodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:a", "entity", { label: "@AlphaSun", degree: 6 }),
    makeNode("entity:b", "entity", { label: "@BetaSun", degree: 5 }),
    makeNode("fact:a1", "fact", { label: "Alpha Fact 1" }),
    makeNode("fact:a2", "fact", { label: "Alpha Fact 2" }),
    makeNode("fact:b1", "fact", { label: "Beta Fact 1" }),
    makeNode("event:e1", "event", { label: "Alpha Ev 1" }),
    makeNode("event:e2", "event", { label: "Beta Ev 1" }),
  ];

  const adjacency = new Map(localNodes.map((n) => [n.id, new Set()]));
  const link = (a, b) => {
    adjacency.get(a).add(b);
    adjacency.get(b).add(a);
  };
  link("fact:a1", "entity:a");
  link("fact:a2", "entity:a");
  link("fact:b1", "entity:b");
  link("fact:a1", "event:e1");
  link("fact:b1", "event:e2");
  link("fact:a1", "entity:boiser");

  const byId = new Map(localNodes.map((n) => [n.id, n]));
  const radius = seedFocusedTopicSolarSystem(localNodes, adjacency, byId);

  assert(Number.isFinite(radius) && radius >= 180);
  for (const n of localNodes) {
    assert.equal(n.radialStrength, 0);
    assert(Number.isFinite(n.homeX) && Number.isFinite(n.homeY));
    assert(Math.hypot(n.homeX, n.homeY) <= radius);
  }

  const entA = byId.get("entity:a");
  const entB = byId.get("entity:b");
  const fA1 = byId.get("fact:a1");
  const fB1 = byId.get("fact:b1");
  const ev1 = byId.get("event:e1");
  const ev2 = byId.get("event:e2");

  assert(dist(entA, entB) >= 150, "local entity suns must be comfortably spaced");
  assert(dist(fA1, entA) < dist(fA1, entB), "Alpha fact must orbit Alpha sun");
  assert(dist(fB1, entB) < dist(fB1, entA), "Beta fact must orbit Beta sun");
  assert(dist(ev1, fA1) < dist(ev1, fB1), "ev1 moon must cluster beside its evidenced fact");
  assert(dist(ev2, fB1) < dist(ev2, fA1), "ev2 moon must cluster beside its evidenced fact");
});

/* ---------- Test 9: 3,500-Node Scale-Adaptive Core, Spacious Dust Lanes & Bounded Cohesion ---------- */

test("3500-node galaxy scales core adaptively, spaces nebulae cleanly, avoids outlier explosion, and seeds in <150ms", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 420 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 400 }),
  ];
  const edges = [];
  const by_node = {};
  const topic_coords = [];

  for (let i = 0; i < 16; i += 1) {
    nodes.push(makeNode(`notebook:c_${i}`, "notebook", { label: `核心约定 ${i}`, pinned: true, degree: 2 }));
  }
  for (let i = 0; i < 12; i += 1) {
    const fid = `fact:bond_${i}`;
    nodes.push(makeNode(fid, "fact", { label: `羁绊 ${i}`, entities: ["BOISER", "哈基米"], degree: 3 }));
    edges.push(makeEdge(fid, "entity:boiser", "has_entity"), makeEdge(fid, "entity:hakimi", "has_entity"));
  }

  const numTopics = 9;
  const factsByTopic = Array.from({ length: numTopics }, () => []);
  for (let t = 0; t < numTopics; t += 1) {
    const ang = (t / numTopics) * Math.PI * 2;
    const rad = 0.62 + (t % 3) * 0.12;
    topic_coords.push([Math.cos(ang) * rad, Math.sin(ang) * rad]);

    const hubs = [];
    for (let h = 0; h < 6; h += 1) {
      const id = `entity:t${t}_h${h}`;
      hubs.push(id);
      nodes.push(makeNode(id, "entity", { label: `@Domain${t}Hub${h}`, degree: 14 - h, meta: { entity_name: `Domain${t}Hub${h}` } }));
      by_node[id] = [t];
    }
    for (let s = 0; s < 20; s += 1) {
      const id = `entity:t${t}_sub${s}`;
      nodes.push(makeNode(id, "entity", { label: `@Domain${t}Sub${s}`, degree: 2, meta: { entity_name: `Domain${t}Sub${s}` } }));
      by_node[id] = [t];
    }
    for (let f = 0; f < 52; f += 1) {
      const fid = `fact:t${t}_f${f}`;
      factsByTopic[t].push(fid);
      nodes.push(
        makeNode(fid, "fact", {
          label: `Topic ${t} Fact ${f}`,
          entities: [`Domain${t}Hub${f % 6}`, `Domain${t}Hub${(f + 1) % 6}`],
          tags: [`domain_${t}`],
          degree: 4,
        })
      );
      edges.push(
        makeEdge(fid, hubs[f % 6], "has_entity"),
        makeEdge(fid, hubs[(f + 1) % 6], "has_entity"),
        makeEdge(fid, `entity:t${t}_sub${f % 20}`, "has_entity")
      );
      by_node[fid] = [t];

      if (f < 20) {
        const lid = `entity:t${t}_leaf_${f}`;
        nodes.push(makeNode(lid, "entity", { label: `@leaf_code_${t}_${f}`, degree: 1, meta: { entity_name: `leaf_code_${t}_${f}` } }));
        edges.push(makeEdge(fid, lid, "has_entity"));
        by_node[lid] = [t];
      }
    }
  }

  // 200 multi-turn conversations (2,400 events + 200 conv headers = 2,600 moons, including 45 cross-topic!)
  for (let c = 0; c < 200; c += 1) {
    const cid = `conversation:c${c}`;
    const t0 = c % numTopics;
    nodes.push(makeNode(cid, "conversation", { label: `对话 ${c}`, degree: 2, meta: { turn_count: 12 } }));
    by_node[cid] = [t0];
    let prev = null;
    for (let k = 0; k < 12; k += 1) {
      const t = c < 45 ? (t0 + Math.floor(k / 4)) % numTopics : t0;
      const eid = `event:c${c}_k${k}`;
      nodes.push(
        makeNode(eid, "event", {
          label: `Turn ${c}_${k}`,
          degree: 2,
          meta: { conversation_key: `c${c}`, conversation_index: k },
        })
      );
      by_node[eid] = [t];
      if (k === 0) edges.push(makeEdge(cid, eid, "conversation_start"));
      if (prev) edges.push(makeEdge(prev, eid, "next_turn"));
      if (k % 4 === 0) edges.push(makeEdge(factsByTopic[t][(c + k) % factsByTopic[t].length], eid, "evidence"));
      prev = eid;
    }
  }

  for (let s = 0; s < 4; s += 1) {
    nodes.push(makeNode(`session:s${s}`, "session", { label: `群聊 ${s}`, zone: 1, degree: 1 }));
  }

  assert(nodes.length >= 3450, `expected ~3500 nodes, got ${nodes.length}`);

  const topicMap = { version: 1, group_count: numTopics, by_node, topic_coords };
  const t0 = performance.now();
  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  const elapsedMs = performance.now() - t0;

  assert(elapsedMs < 150, `3500-node seed took ${elapsedMs.toFixed(1)}ms (budget < 150ms)`);
  assert(state.core.coreScale >= 1.9 && state.core.coreScale <= 2.05, `unexpected coreScale=${state.core.coreScale}`);
  assert(state.core.exclusionRadius >= 400, `expected scaled exclusionRadius >= 400, got ${state.core.exclusionRadius}`);
  assert(state.core.binaryRadius >= 128, `expected scaled binaryRadius >= 128, got ${state.core.binaryRadius}`);
  assert.equal(state.nebulae.length, numTopics);

  // Verify spacious non-overlapping nebula centers and generous dark dust lanes
  for (let i = 0; i < state.nebulae.length; i += 1) {
    const ni = state.nebulae[i];
    assert(Math.hypot(ni.x, ni.y) >= state.core.coronaOuter + 400, `nebula ${ni.key} too close to corona`);
    for (let j = i + 1; j < state.nebulae.length; j += 1) {
      const nj = state.nebulae[j];
      const centerDist = dist(ni, nj);
      const haloSum = Math.max(ni.rx, ni.ry) + Math.max(nj.rx, nj.ry);
      assert(centerDist > haloSum + 180, `nebulae ${ni.key} & ${nj.key} too crowded (${centerDist.toFixed(1)} vs ${haloSum})`);
    }
  }

  // Verify bounded outer radius (zero moon outlier explosion) & low moon chargeScale (0.08)
  const nebByKey = new Map(state.nebulae.map((g) => [g.key, g]));
  let maxZone2R = 0;
  for (const n of nodes) {
    assert(Number.isFinite(n.homeX) && Number.isFinite(n.homeY));
    if (n.zone === 2 && !state.core.coreIds.has(n.id)) {
      const r = Math.hypot(n.homeX, n.homeY);
      if (r > maxZone2R) maxZone2R = r;
      assert(r >= state.core.exclusionRadius, `${n.id} breached scaled event horizon at r=${r.toFixed(1)}`);
    }
    if (n.galaxyRole === "moon") {
      assert.equal(n.chargeScale, 0.08);
      assert.equal(n.anchorStrength, 0.115);
      const neb = nebByKey.get(n.nebulaTopic);
      assert(neb, `moon ${n.id} missing home nebula`);
      const off = Math.hypot(n.homeX - neb.x, n.homeY - neb.y);
      assert(off < neb.rx * 1.35 + 60, `moon ${n.id} exploded ${off.toFixed(1)}px from nebula ${neb.key} (rx=${neb.rx})`);
    }
  }
  assert(maxZone2R <= 3800 && state.chartRadius <= 3900, `outer radius exploded: maxZone2R=${maxZone2R.toFixed(1)}, chartRadius=${state.chartRadius}`);
});

/* ---------- Test 10: Mixed-Cluster Purity Fission ---------- */

test("purity fission cleanly splits mixed thesis + Sefa bucket into two pure sibling nebulae without mutating topicMap", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 50 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 48 }),
  ];
  const edges = [];
  const by_node = {};
  const node_coords = {};

  // Mixed bucket 0: 硕士论文/InSituAVE/LaTeX + Sefa/小说创作/火漆信匣 placed in SAME by_node bucket [0]!
  const thesisEnts = ["硕士论文", "InSituAVE", "LaTeX"];
  const sefaEnts = ["Sefa", "小说创作", "火漆信匣"];
  thesisEnts.forEach((name, i) => {
    const id = `entity:thesis_${i}`;
    nodes.push(makeNode(id, "entity", { label: `@${name}`, degree: 7, meta: { entity_name: name } }));
    by_node[id] = [0];
  });
  sefaEnts.forEach((name, i) => {
    const id = `entity:sefa_${i}`;
    nodes.push(makeNode(id, "entity", { label: `@${name}`, degree: 7, meta: { entity_name: name } }));
    by_node[id] = [0];
  });

  for (let i = 0; i < 10; i += 1) {
    const tf = `fact:thesis_${i}`;
    const te = `event:thesis_ev_${i}`;
    nodes.push(
      makeNode(tf, "fact", {
        label: `硕士论文 LaTeX 实验 ${i}`,
        entities: [thesisEnts[i % 3], thesisEnts[(i + 1) % 3]],
        tags: ["硕士论文", "LaTeX"],
        degree: 4,
      }),
      makeNode(te, "event", {
        label: `论文盲审讨论 ${i}`,
        meta: { conversation_key: "conv_thesis", conversation_index: i },
        degree: 2,
      })
    );
    edges.push(
      makeEdge(tf, `entity:thesis_${i % 3}`, "has_entity"),
      makeEdge(tf, `entity:thesis_${(i + 1) % 3}`, "has_entity"),
      makeEdge(tf, te, "evidence")
    );
    by_node[tf] = [0];
    by_node[te] = [0];
    node_coords[tf] = [0.72 + i * 0.004, 0.14 + i * 0.003];

    const sf = `fact:sefa_${i}`;
    const se = `event:sefa_ev_${i}`;
    nodes.push(
      makeNode(sf, "fact", {
        label: `Sefa 小说创作章节 ${i}`,
        entities: [sefaEnts[i % 3], sefaEnts[(i + 1) % 3]],
        tags: ["小说创作", "Sefa"],
        degree: 4,
      }),
      makeNode(se, "event", {
        label: `Sefa 灵感 ${i}`,
        meta: { conversation_key: "conv_sefa", conversation_index: i },
        degree: 2,
      })
    );
    edges.push(
      makeEdge(sf, `entity:sefa_${i % 3}`, "has_entity"),
      makeEdge(sf, `entity:sefa_${(i + 1) % 3}`, "has_entity"),
      makeEdge(sf, se, "evidence")
    );
    by_node[sf] = [0];
    by_node[se] = [0];
    node_coords[sf] = [0.77 + i * 0.004, 0.24 + i * 0.003];
  }

  // Cohesive control bucket 1: DX4600 / FTS5 / SQLite / Docker / Tailscale / Inspector all interconnected -> must NOT split!
  const memEnts = ["DX4600", "FTS5", "SQLite", "Docker", "Tailscale", "Inspector"];
  memEnts.forEach((name, i) => {
    const id = `entity:mem_${i}`;
    nodes.push(makeNode(id, "entity", { label: `@${name}`, degree: 8, meta: { entity_name: name } }));
    by_node[id] = [1];
  });
  for (let i = 0; i < 18; i += 1) {
    const mf = `fact:mem_${i}`;
    nodes.push(
      makeNode(mf, "fact", {
        label: `DX4600 记忆库 ${i}`,
        entities: [memEnts[0], memEnts[(i % 5) + 1]],
        tags: ["DX4600"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(mf, "entity:mem_0", "has_entity"),
      makeEdge(mf, `entity:mem_${(i % 5) + 1}`, "has_entity")
    );
    by_node[mf] = [1];
    node_coords[mf] = [-0.74 + i * 0.003, -0.22 + i * 0.002];
  }

  const topicMap = {
    version: 1,
    group_count: 2,
    by_node,
    topic_coords: [
      [0.75, 0.19],
      [-0.74, -0.22],
    ],
    node_coords,
  };
  const origJson = JSON.stringify(topicMap);

  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  assert.equal(JSON.stringify(topicMap), origJson, "purity fission must NEVER mutate topicMap");
  assert.equal(state.nebulae.length, 3, `expected bucket 0 to split into 2 + cohesive bucket 1 = 3, got ${state.nebulae.length}`);

  const thesisFactTopics = new Set(nodes.filter((n) => n.id.startsWith("fact:thesis_")).map((n) => n.nebulaTopic));
  const sefaFactTopics = new Set(nodes.filter((n) => n.id.startsWith("fact:sefa_")).map((n) => n.nebulaTopic));
  const memFactTopics = new Set(nodes.filter((n) => n.id.startsWith("fact:mem_")).map((n) => n.nebulaTopic));

  assert.equal(thesisFactTopics.size, 1, "all thesis facts must land in one pure sibling nebula");
  assert.equal(sefaFactTopics.size, 1, "all Sefa facts must land in one pure sibling nebula");
  assert.equal(memFactTopics.size, 1, "cohesive memory bucket must stay unsplit");

  const thesisKey = [...thesisFactTopics][0];
  const sefaKey = [...sefaFactTopics][0];
  assert.notEqual(thesisKey, sefaKey, "thesis and Sefa must split into distinct nebulae");
  assert(thesisKey.startsWith("t0") && sefaKey.startsWith("t0"), `expected sibling keys t0a/t0b, got ${thesisKey} & ${sefaKey}`);

  const thesisNeb = state.nebulae.find((g) => g.key === thesisKey);
  const sefaNeb = state.nebulae.find((g) => g.key === sefaKey);
  assert(
    ["硕士论文", "InSituAVE", "LaTeX"].includes(thesisNeb.name),
    `expected pure thesis nebula name, got ${thesisNeb.name}`
  );
  assert(
    ["Sefa", "小说创作", "火漆信匣"].includes(sefaNeb.name),
    `expected pure Sefa/novel nebula name, got ${sefaNeb.name}`
  );
  assert(!thesisNeb.terms.some((t) => sefaEnts.includes(t)), `thesis nebula contaminated by Sefa terms: ${thesisNeb.terms}`);
  assert(!sefaNeb.terms.some((t) => thesisEnts.includes(t)), `Sefa nebula contaminated by thesis terms: ${sefaNeb.terms}`);
  assert(dist(thesisNeb, sefaNeb) > 380, "split sibling nebulae must separate with a clear dust lane");
});

/* ---------- Test 11: isNebulaLandmark Marking ---------- */

test("isNebulaLandmark marks top entities per nebula true and degree=1 leaf code-identifiers false", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 60 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 55 }),
  ];
  const edges = [];
  const by_node = {};

  // 7 topics x (5 domain entities of varying degrees + 2 degree=1 leaf code identifiers)
  const leafNames = ["DEF-spine", "LIGHT_NLF", "run_gvhmr_shot_04", "shader_pass_03"];
  let leafCounter = 0;

  for (let t = 0; t < 7; t += 1) {
    const entIds = [];
    const degs = [12, 9, 7, 2, 2];
    for (let e = 0; e < degs.length; e += 1) {
      const id = `entity:t${t}_e${e}`;
      entIds.push(id);
      nodes.push(makeNode(id, "entity", { label: `@Hub_${t}_${e}`, degree: degs[e], meta: { entity_name: `Hub_${t}_${e}` } }));
      by_node[id] = [t];
    }
    for (let f = 0; f < 6; f += 1) {
      const fid = `fact:t${t}_f${f}`;
      nodes.push(makeNode(fid, "fact", { label: `Fact ${t}_${f}`, entities: [`Hub_${t}_0`], degree: 3 }));
      edges.push(makeEdge(fid, entIds[f % 3], "has_entity"));
      if (f < 2) edges.push(makeEdge(fid, entIds[3 + f], "has_entity"));
      by_node[fid] = [t];
    }
    // Attach two degree=1 leaf code-identifier entities per nebula
    for (let l = 0; l < 2; l += 1) {
      const lname = leafCounter < leafNames.length ? leafNames[leafCounter] : `leaf_ident_${leafCounter}`;
      leafCounter += 1;
      const lid = `entity:leaf_${t}_${l}`;
      nodes.push(makeNode(lid, "entity", { label: `@${lname}`, degree: 1, meta: { entity_name: lname } }));
      edges.push(makeEdge(`fact:t${t}_f${l}`, lid, "has_entity"));
      by_node[lid] = [t];
    }
  }

  seedSemanticGalaxy(nodes, edges, { version: 1, group_count: 7, by_node });

  for (let t = 0; t < 7; t += 1) {
    // Top 3 entities per nebula (degrees 12, 9, 7) MUST be landmarks
    for (let e = 0; e < 3; e += 1) {
      const ent = nodes.find((n) => n.id === `entity:t${t}_e${e}`);
      assert.equal(ent.isNebulaLandmark, true, `expected top-${e + 1} entity ${ent.id} to be landmark`);
    }
    // Minor entities (degree 2, ranked 4th & 5th in nebula, below global top 18 with effDegree >= 3) MUST be false
    for (let e = 3; e < 5; e += 1) {
      const ent = nodes.find((n) => n.id === `entity:t${t}_e${e}`);
      assert.equal(ent.isNebulaLandmark, false, `expected minor entity ${ent.id} to NOT be landmark`);
    }
    // Leaf degree=1 code-identifier entities (DEF-spine, LIGHT_NLF, etc.) MUST be false
    for (let l = 0; l < 2; l += 1) {
      const leaf = nodes.find((n) => n.id === `entity:leaf_${t}_${l}`);
      assert.equal(leaf.isNebulaLandmark, false, `expected degree=1 leaf ${leaf.label} to have isNebulaLandmark=false`);
    }
  }
});

/* ---------- Test 12: Cross-Nebula & Long-Range Conversation Springs + Outer Containment ---------- */

test("applyGalaxyForces exerts ZERO force on cross-nebula or long-range conversation edges and contains stray Zone 2 stars", () => {
  const { nodes, edges, topicMap } = buildMultiNebulaFixture({ withCoords: true });
  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  for (const kind of ["next_turn", "followup", "conversation_start", "reply_version"]) {
    // Cross-nebula endpoints at close distance (120px) -> ZERO force!
    const a = makeNode("event:cross_a", "event", { x: 600, y: 0, homeX: 600, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
    const b = makeNode("event:cross_b", "event", { x: 720, y: 0, homeX: 720, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t1" });
    applyGalaxyForces([a, b], [makeEdge(a.id, b.id, kind)], state, 1.0);
    assert.equal(a.vx, 0, `cross-nebula ${kind} must exert ZERO vx on src`);
    assert.equal(a.vy, 0, `cross-nebula ${kind} must exert ZERO vy on src`);
    assert.equal(b.vx, 0, `cross-nebula ${kind} must exert ZERO vx on dst`);
    assert.equal(b.vy, 0, `cross-nebula ${kind} must exert ZERO vy on dst`);

    // Same-nebula endpoints beyond 260px (dist = 320px) -> ZERO force!
    const c = makeNode("event:far_c", "event", { x: 500, y: 0, homeX: 500, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
    const d = makeNode("event:far_d", "event", { x: 820, y: 0, homeX: 820, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
    applyGalaxyForces([c, d], [makeEdge(c.id, d.id, kind)], state, 1.0);
    assert.equal(c.vx, 0, `long-range (>260px) ${kind} must exert ZERO vx on src`);
    assert.equal(d.vx, 0, `long-range (>260px) ${kind} must exert ZERO vx on dst`);

    // Same-nebula endpoints within 260px (dist = 120px) -> positive attractive force!
    const e = makeNode("event:near_e", "event", { x: 600, y: 0, homeX: 600, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
    const f = makeNode("event:near_f", "event", { x: 720, y: 0, homeX: 720, homeY: 0, vx: 0, vy: 0, nebulaTopic: "t0" });
    applyGalaxyForces([e, f], [makeEdge(e.id, f.id, kind)], state, 1.0);
    assert(e.vx > 0 && f.vx < 0, `intra-nebula short-range ${kind} should exert attractive spring force`);
  }

  // Soft outer galactic containment beyond chartRadius * 1.05 pulls stray Zone 2 stars inward,
  // while leaving Zone 1 satellite_session nodes untouched
  const stray = makeNode("event:stray", "event", {
    x: state.chartRadius * 1.35,
    y: 0,
    homeX: 600,
    homeY: 0,
    anchorStrength: 0,
    vx: 0,
    vy: 0,
    galaxyRole: "moon",
    nebulaTopic: "t0",
  });
  const sat = makeNode("session:sat_outer", "session", {
    zone: 1,
    x: state.chartRadius * 1.35,
    y: 0,
    homeX: state.chartRadius * 1.35,
    homeY: 0,
    anchorStrength: 0,
    vx: 0,
    vy: 0,
    galaxyRole: "satellite_session",
  });
  applyGalaxyForces([stray, sat], [], state, 1.0);
  assert(stray.vx < 0, `expected outer containment inward force on stray Zone 2 star, got vx=${stray.vx}`);
  assert.equal(sat.vx, 0, `Zone 1 satellite_session must be exempt from outer containment, got vx=${sat.vx}`);
});

/* ---------- Test 13: Curved Spiral-Arm Morphology, Pleiades Density, Tidal Tails & Volumetric Lobes ---------- */

function buildTieredGalaxyFixture({ includeMoons = true, withTopicCoords = true } = {}) {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 380 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 360 }),
  ];
  const edges = [];
  const by_node = {};
  const topic_coords = [];

  for (let i = 0; i < 10; i += 1) {
    nodes.push(makeNode(`notebook:nb_${i}`, "notebook", { label: `常青约定 ${i}`, pinned: true, degree: 2 }));
  }
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:core_bond_${i}`;
    nodes.push(makeNode(fid, "fact", { label: `核心羁绊 ${i}`, entities: ["BOISER", "哈基米"], degree: 3 }));
    edges.push(makeEdge(fid, "entity:boiser", "has_entity"), makeEdge(fid, "entity:hakimi", "has_entity"));
  }

  const numTopics = 8;
  const factsByTopic = Array.from({ length: numTopics }, () => []);
  for (let t = 0; t < numTopics; t += 1) {
    const ang = (t / numTopics) * Math.PI * 2 + 0.12;
    const rad = 0.62 + (t % 3) * 0.12;
    topic_coords.push([Math.cos(ang) * rad, Math.sin(ang) * rad]);

    const hubs = [];
    for (let h = 0; h < 6; h += 1) {
      const id = `entity:g${t}_h${h}`;
      hubs.push(id);
      nodes.push(
        makeNode(id, "entity", {
          label: `@Arm${t}Hub${h}`,
          degree: 15 - h,
          meta: { entity_name: `Arm${t}Hub${h}` },
        })
      );
      by_node[id] = [t];
    }
    for (let s = 0; s < 12; s += 1) {
      const id = `entity:g${t}_sub${s}`;
      nodes.push(
        makeNode(id, "entity", {
          label: `@Arm${t}Sub${s}`,
          degree: 2,
          meta: { entity_name: `Arm${t}Sub${s}` },
        })
      );
      by_node[id] = [t];
    }
    for (let f = 0; f < 40; f += 1) {
      const fid = `fact:g${t}_f${f}`;
      factsByTopic[t].push(fid);
      nodes.push(
        makeNode(fid, "fact", {
          label: `Arm ${t} Fact ${f}`,
          entities: [`Arm${t}Hub${f % 6}`],
          tags: [`arm_${t}`],
          degree: 3,
        })
      );
      edges.push(
        makeEdge(fid, hubs[f % 6], "has_entity"),
        makeEdge(fid, hubs[(f + 1) % 6], "has_entity")
      );
      if (f < 24) edges.push(makeEdge(fid, `entity:g${t}_sub${f % 12}`, "has_entity"));
      by_node[fid] = [t];
    }
    for (let p = 0; p < 6; p += 1) {
      const pid = `note:g${t}_free_${p}`;
      nodes.push(makeNode(pid, "note", { label: `Free Note ${t}_${p}`, degree: 1 }));
      by_node[pid] = [t];
    }
  }

  if (includeMoons) {
    for (let c = 0; c < 208; c += 1) {
      const cid = `conversation:g_c${c}`;
      const t0 = c % numTopics;
      nodes.push(makeNode(cid, "conversation", { label: `对话 ${c}`, degree: 2, meta: { turn_count: 12 } }));
      by_node[cid] = [t0];
      let prev = null;
      for (let k = 0; k < 12; k += 1) {
        const eid = `event:g_c${c}_k${k}`;
        nodes.push(
          makeNode(eid, "event", {
            label: `Turn ${c}_${k}`,
            degree: 2,
            meta: { conversation_key: `g_c${c}`, conversation_index: k },
          })
        );
        by_node[eid] = [t0];
        if (k === 0) edges.push(makeEdge(cid, eid, "conversation_start"));
        if (prev) edges.push(makeEdge(prev, eid, "next_turn"));
        if (k % 4 === 0) {
          edges.push(makeEdge(factsByTopic[t0][(c + k) % factsByTopic[t0].length], eid, "evidence"));
        }
        prev = eid;
      }
    }
    for (let s = 0; s < 4; s += 1) {
      nodes.push(makeNode(`session:g_s${s}`, "session", { label: `群聊 ${s}`, zone: 1, degree: 1 }));
    }
  }

  const topicMap = {
    version: 1,
    group_count: numTopics,
    by_node,
    ...(withTopicCoords ? { topic_coords } : {}),
  };
  return { nodes, edges, topicMap };
}

test("populated spiral-arm nebulae exhibit elongated PCA aspect >= 1.65, Pleiades core density > 2.0x outer halo, valid lobes/spine, and <120ms 3200-node seeding", () => {
  const { nodes, edges, topicMap } = buildTieredGalaxyFixture({ includeMoons: true, withTopicCoords: true });
  assert(nodes.length >= 3200, `expected >= 3200 nodes, got ${nodes.length}`);

  const t0 = performance.now();
  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  const elapsedMs = performance.now() - t0;

  assert(elapsedMs < 120, `3200-node seeding took ${elapsedMs.toFixed(1)}ms (budget < 120ms)`);
  assert.equal(state.nebulae.length, 8);

  // Zero event-horizon violations across all non-core Zone 2 stars (including tidal stream tails!)
  for (const n of nodes) {
    assert(Number.isFinite(n.homeX) && Number.isFinite(n.homeY), `non-finite coords on ${n.id}`);
    if (n.zone === 2 && !state.core.coreIds.has(n.id)) {
      const r = Math.hypot(n.homeX, n.homeY);
      assert(
        r >= state.core.exclusionRadius,
        `${n.id} (${n.galaxyRole}) breached event horizon at r=${r.toFixed(1)} < ${state.core.exclusionRadius}`
      );
    }
  }

  for (const neb of state.nebulae) {
    // Valid spine, rotation, and 4..6 finite volumetric lobes
    assert(Number.isFinite(neb.rot), `nebula ${neb.key} missing finite rot`);
    assert(neb.spine && Array.isArray(neb.spine.p0) && Array.isArray(neb.spine.p1) && Array.isArray(neb.spine.p2));
    for (const pt of [neb.spine.p0, neb.spine.p1, neb.spine.p2]) {
      assert.equal(pt.length, 2);
      assert(Number.isFinite(pt[0]) && Number.isFinite(pt[1]), `non-finite spine point on ${neb.key}`);
    }
    assert(Array.isArray(neb.lobes), `nebula ${neb.key} missing lobes array`);
    assert(
      neb.lobes.length >= 4 && neb.lobes.length <= 6,
      `nebula ${neb.key} expected 4..6 lobes, got ${neb.lobes.length}`
    );
    for (const lobe of neb.lobes) {
      for (const field of ["dx", "dy", "rx", "ry", "rot", "alpha", "hueShift"]) {
        assert(Number.isFinite(lobe[field]), `nebula ${neb.key} lobe missing finite ${field}`);
      }
      assert(lobe.rx > 0 && lobe.ry > 0, `nebula ${neb.key} lobe radii must be positive`);
      assert(lobe.alpha > 0 && lobe.alpha <= 1, `nebula ${neb.key} lobe alpha out of (0, 1]`);
    }

    // Populated nebulae must have elongated non-circular principal-axis aspect ratio >= 1.65
    const mems = nodes.filter((n) => n.nebulaTopic === neb.key);
    assert(mems.length >= 200);
    assert(
      neb.rx / neb.ry >= 1.65,
      `nebula ${neb.key} envelope aspect ${(neb.rx / neb.ry).toFixed(2)} < 1.65 (rx=${neb.rx}, ry=${neb.ry})`
    );

    let mx = 0;
    let my = 0;
    for (const n of mems) {
      mx += n.homeX;
      my += n.homeY;
    }
    mx /= mems.length;
    my /= mems.length;
    let sxx = 0;
    let syy = 0;
    let sxy = 0;
    for (const n of mems) {
      const dx = n.homeX - mx;
      const dy = n.homeY - my;
      sxx += dx * dx;
      syy += dy * dy;
      sxy += dx * dy;
    }
    sxx /= mems.length;
    syy /= mems.length;
    sxy /= mems.length;
    const tr = sxx + syy;
    const det = sxx * syy - sxy * sxy;
    const disc = Math.sqrt(Math.max(0, (tr * tr) / 4 - det));
    const pcaAspect = Math.sqrt((tr / 2 + disc) / Math.max(1e-6, tr / 2 - disc));
    assert(
      pcaAspect >= 1.65,
      `nebula ${neb.key} star cloud PCA principal-axis aspect ${pcaAspect.toFixed(2)} < 1.65`
    );

    // Pleiades core area density must exceed 2.0x outer halo area density (no sharp circular rim)
    const tx = Math.cos(neb.rot);
    const ty = Math.sin(neb.rot);
    const nx = -ty;
    const ny = tx;
    let coreCnt = 0;
    let midCnt = 0;
    let haloCnt = 0;
    let tailCnt = 0;
    const halfSpine = (neb.spineLen || neb.rx * 2) * 0.5;
    for (const n of mems) {
      const dx = n.homeX - neb.x;
      const dy = n.homeY - neb.y;
      const a = dx * tx + dy * ty;
      const c = dx * nx + dy * ny;
      const q = Math.hypot(a / neb.rx, c / neb.ry);
      if (q <= 0.45) coreCnt += 1;
      else if (q <= 0.65) midCnt += 1;
      else if (q <= 1.15) haloCnt += 1;
      if (Math.abs(a) > halfSpine * 0.84) tailCnt += 1;
    }
    const coreDensity = coreCnt / (Math.PI * 0.45 * 0.45);
    const haloDensity = haloCnt / (Math.PI * (1.15 * 1.15 - 0.65 * 0.65));
    assert(
      coreDensity > haloDensity * 2.0,
      `nebula ${neb.key} Pleiades core density (${coreDensity.toFixed(1)}) not > 2.0x outer halo (${haloDensity.toFixed(1)})`
    );
    assert(tailCnt >= 10, `nebula ${neb.key} expected tidal stream tail stars beyond 0.84*spineHalfLen, got ${tailCnt}`);
    // Anti-rim sanity: outer halo must not pile up denser than middle zone
    const midDensity = midCnt / (Math.PI * (0.65 * 0.65 - 0.45 * 0.45));
    assert(
      haloDensity < midDensity * 1.15,
      `nebula ${neb.key} outer halo density (${haloDensity.toFixed(1)}) spiked above mid zone (${midDensity.toFixed(1)})`
    );
  }
});

test("expectedNodeCount keeps coreScale, event horizon, core star positions, and nebula centers invariant between Tier-1 core and Tier-2 full loads", () => {
  const full = buildTieredGalaxyFixture({ includeMoons: true, withTopicCoords: true });
  const core = buildTieredGalaxyFixture({ includeMoons: false, withTopicCoords: true });

  const stateFull = seedSemanticGalaxy(full.nodes, full.edges, full.topicMap);
  const stateCore = seedSemanticGalaxy(core.nodes, core.edges, core.topicMap, new Map(), {
    expectedNodeCount: full.nodes.length,
  });

  // Exact binary-core & exclusion scale invariance
  assert.equal(stateCore.core.coreScale, stateFull.core.coreScale);
  assert.equal(stateCore.core.binaryRadius, stateFull.core.binaryRadius);
  assert.equal(stateCore.core.exclusionRadius, stateFull.core.exclusionRadius);
  assert.equal(stateCore.core.coronaInner, stateFull.core.coronaInner);
  assert.equal(stateCore.core.coronaOuter, stateFull.core.coronaOuter);
  assert.equal(stateCore.nebulae.length, stateFull.nebulae.length);

  // Every Tier-1 core node (suns, facts, notebooks, notes) keeps identical home coordinates in Tier-2
  const fullById = new Map(full.nodes.map((n) => [n.id, n]));
  for (const cn of core.nodes) {
    const fn = fullById.get(cn.id);
    assert(fn, `missing core node ${cn.id} in full set`);
    const drift = Math.hypot(cn.homeX - fn.homeX, cn.homeY - fn.homeY);
    assert(drift < 1e-6, `core node ${cn.id} jumped ${drift.toFixed(2)}px between Tier-1 and Tier-2`);
  }

  // Nebula centers & orientations stay rock-solid across Tier-1 -> Tier-2
  const fullNebByKey = new Map(stateFull.nebulae.map((g) => [g.key, g]));
  for (const cn of stateCore.nebulae) {
    const fn = fullNebByKey.get(cn.key);
    assert(fn, `missing nebula ${cn.key} in full set`);
    const centerDrift = Math.hypot(cn.x - fn.x, cn.y - fn.y);
    assert(centerDrift < 30, `nebula ${cn.key} center drifted ${centerDrift.toFixed(1)}px between Tier-1 and Tier-2`);
    assert(Math.abs(cn.rot - fn.rot) < 1e-4, `nebula ${cn.key} rotation jumped between Tier-1 and Tier-2`);
  }

  // Also verify v1 (no topic_coords) keeps coreScale and nebula centers consistent
  const fullV1 = buildTieredGalaxyFixture({ includeMoons: true, withTopicCoords: false });
  const coreV1 = buildTieredGalaxyFixture({ includeMoons: false, withTopicCoords: false });
  const stFullV1 = seedSemanticGalaxy(fullV1.nodes, fullV1.edges, fullV1.topicMap);
  const stCoreV1 = seedSemanticGalaxy(coreV1.nodes, coreV1.edges, coreV1.topicMap, new Map(), {
    expectedNodeCount: fullV1.nodes.length,
  });
  assert.equal(stCoreV1.core.coreScale, stFullV1.core.coreScale);
  assert.equal(stCoreV1.core.exclusionRadius, stFullV1.core.exclusionRadius);
  assert.equal(stCoreV1.nebulae.length, stFullV1.nebulae.length);
});

test("synthesizeBinaryCoreTidalEdges bridges preferences/decisions/persona/notebooks, rejects noise & qq_group, and hides in Topic Atlas", () => {
  const boiser = makeNode("entity:boiser", "entity", {
    label: "@BOISER",
    degree: 1,
    meta: { entity_name: "BOISER", fact_ids: ["f_existing"], fact_count: 1 },
  });
  const hakimi = makeNode("entity:hakimi", "entity", {
    label: "@哈基米",
    degree: 1,
    meta: { entity_name: "哈基米", fact_ids: ["f_existing_h"], fact_count: 1 },
  });
  const dx = makeNode("entity:dx4600", "entity", { label: "@DX4600", degree: 4 });

  const nodes = [
    boiser,
    hakimi,
    dx,
    makeNode("fact:f_existing", "fact", { label: "已有显式事实", text: "BOISER 显式事实", category: "fact", source: "events:1" }),
    makeNode("fact:f_existing_h", "fact", { label: "哈基米曲库进度", text: "哈基米唱了新歌", category: "milestone", source: "events:1" }),
    makeNode("fact:f_pref", "fact", {
      label: "互动风格偏好:重力展开",
      text: "用户主动要求并非常喜欢助手展现“重力展开”式的深情占有欲互动风格。",
      category: "preference",
      source: "events:2",
      entities: [],
    }),
    makeNode("fact:f_dec", "fact", {
      label: "切换主模型决策",
      text: "用户决定将 DX4600 主模型切换至 Helium。",
      category: "decision",
      source: "events:3",
      entities: ["DX4600"],
    }),
    makeNode("fact:f_user_subj", "fact", {
      label: "用户本机配置",
      text: "用户本机 Mac 为 16 GB 内存。",
      category: "fact",
      source: "events:4",
      entities: ["DX4600"],
    }),
    makeNode("fact:f_alias", "fact", {
      label: "gemini-anniversary-birthday",
      text: "一周年纪念日。",
      category: "event",
      source: "events:5",
      entities: ["吉米奈"],
    }),
    makeNode("fact:f_asst", "fact", {
      label: "盲审核查记录",
      text: "经助手核查论文全文并给出了修改清单。",
      category: "fact",
      source: "events:6",
      entities: ["DX4600"],
    }),
    makeNode("fact:f_log_recap", "fact", {
      label: "telegram_turn",
      text: "用户喜欢聊天，助手回应。",
      category: "turn_recap",
      source: "chat:telegram",
    }),
    makeNode("fact:f_mc_log", "fact", {
      label: "MC 日志",
      text: "用户决定盖房子，助手帮忙。",
      category: "decision",
      source: "minecraft",
    }),
    makeNode("fact:f_path_noise", "fact", {
      label: "目录配置",
      text: "脚本位于 /Users/boiser/Projects/hakimi-memory，哈基米记忆中枢目录。",
      category: "fact",
      source: "events:7",
      entities: ["DX4600"],
    }),
    makeNode("fact:f_qq_group", "fact", {
      label: "群友发言偏好",
      text: "用户喜欢喝咖啡。",
      category: "fact",
      source: "events:8",
      evidence_event_ids: ["ev_qqg"],
    }),
    makeNode("event:ev_qqg", "event", {
      raw_id: "ev_qqg",
      label: "群聊原话",
      source: "qq_group",
    }),
    makeNode("notebook:nb_soul", "notebook", {
      label: "专属灵魂契约·郁娇与暖光猫",
      text: "BOISER 与哈基米定下无条件温暖之约。",
      pinned: true,
    }),
    makeNode("notebook:nb_legacy", "notebook", {
      label: "legacy_index_row",
      text: "legacy",
      pinned: false,
    }),
  ];

  const rawEdges = [
    makeEdge("fact:f_existing", "entity:boiser", "has_entity"),
    makeEdge("fact:f_existing_h", "entity:hakimi", "has_entity"),
    makeEdge("fact:f_dec", "entity:dx4600", "has_entity"),
    makeEdge("fact:f_user_subj", "entity:dx4600", "has_entity"),
    makeEdge("fact:f_asst", "entity:dx4600", "has_entity"),
    makeEdge("fact:f_path_noise", "entity:dx4600", "has_entity"),
  ];
  const rawEdgesSnapshot = JSON.stringify(rawEdges);

  const synth = synthesizeBinaryCoreTidalEdges(nodes, rawEdges);
  assert.equal(JSON.stringify(rawEdges), rawEdgesSnapshot, "must never mutate rawEdges");

  const hasSynth = (src, dst) => synth.some((e) => e.source === src && e.target === dst && e.kind === "core_affinity");
  // Expected BOISER links
  assert.equal(hasSynth("fact:f_pref", "entity:boiser"), true);
  assert.equal(hasSynth("fact:f_dec", "entity:boiser"), true);
  assert.equal(hasSynth("fact:f_user_subj", "entity:boiser"), true);
  assert.equal(hasSynth("notebook:nb_soul", "entity:boiser"), true);
  // Expected HAKIMI links
  assert.equal(hasSynth("fact:f_pref", "entity:hakimi"), true);
  assert.equal(hasSynth("fact:f_alias", "entity:hakimi"), true);
  assert.equal(hasSynth("fact:f_asst", "entity:hakimi"), true);
  assert.equal(hasSynth("notebook:nb_soul", "entity:hakimi"), true);
  // Rejected noise / duplicates / legacy / qq_group
  assert.equal(hasSynth("fact:f_existing", "entity:boiser"), false);
  assert.equal(hasSynth("fact:f_existing_h", "entity:hakimi"), false);
  assert.equal(hasSynth("fact:f_log_recap", "entity:boiser"), false);
  assert.equal(hasSynth("fact:f_log_recap", "entity:hakimi"), false);
  assert.equal(hasSynth("fact:f_mc_log", "entity:boiser"), false);
  assert.equal(hasSynth("fact:f_path_noise", "entity:boiser"), false);
  assert.equal(hasSynth("fact:f_path_noise", "entity:hakimi"), false);
  assert.equal(hasSynth("fact:f_qq_group", "entity:boiser"), false);
  assert.equal(hasSynth("notebook:nb_legacy", "entity:boiser"), false);
  assert.equal(hasSynth("notebook:nb_legacy", "entity:hakimi"), false);

  // Summary metadata updated cleanly on cloned nodes
  assert.equal(boiser.meta.explicit_fact_count, 1);
  assert.equal(boiser.meta.tidal_fact_count, 3);
  assert.equal(boiser.meta.tidal_notebook_count, 1);
  assert.equal(hakimi.meta.explicit_fact_count, 1);
  assert.equal(hakimi.meta.tidal_fact_count, 3);
  assert.equal(hakimi.meta.tidal_notebook_count, 1);

  // Domain-free personal preference enters Zone B corona while domain-anchored decision stays in Zone C
  const galaxy = seedSemanticGalaxy(nodes, [...rawEdges, ...synth], null);
  const prefPlaced = nodes.find((n) => n.id === "fact:f_pref");
  const decPlaced = nodes.find((n) => n.id === "fact:f_dec");
  assert.equal(prefPlaced.galaxyRole, "corona");
  assert.notEqual(decPlaced.galaxyRole, "corona");
  assert(galaxy.core.coreIds.has("entity:boiser") && galaxy.core.coreIds.has("entity:hakimi"));

  // In ConstellationGraph.setData: caller payload stays immutable & Topic Atlas hides core_affinity edges
  const inputPayload = {
    nodes: [
      makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 1, meta: { fact_ids: ["f_existing"] } }),
      makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 1, meta: { fact_ids: [] } }),
      makeNode("fact:f_existing", "fact", { label: "已有", text: "已有", category: "fact", source: "events:1" }),
      makeNode("fact:f_pref", "fact", { label: "偏好", text: "用户喜欢暖光猫", category: "preference", source: "events:2" }),
      makeNode("notebook:nb_soul", "notebook", { label: "永恒契约", text: "永恒契约", pinned: true }),
    ],
    edges: [makeEdge("fact:f_existing", "entity:boiser", "has_entity")],
    topic_map: {
      version: 1,
      group_count: 2,
      by_node: {
        "fact:f_existing": [0],
        "fact:f_pref": [1],
        "entity:boiser": [0],
        "entity:hakimi": [1],
      },
    },
  };
  const payloadSnapshot = JSON.stringify(inputPayload);

  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    visibleKinds: new Set(["entity", "fact", "conversation", "episode", "notebook", "note", "event", "session"]),
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    selectedId: null,
    hoveredId: null,
    hoveredEdge: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    width: 1200,
    height: 800,
    autoFit: true,
    physicsPaused: false,
    reducedMotion: true,
    cam: { x: 0, y: 0, scale: 1 },
    callbacks: {},
    viewportInsets: { top: 60, right: 16, bottom: 60, left: 16 },
    _requestRender() {},
  });

  graph.setData(inputPayload, { preservePositions: false });
  assert.equal(JSON.stringify(inputPayload), payloadSnapshot, "setData must not mutate caller payload");
  const coreEdges = graph.edges.filter((e) => e.kind === "core_affinity");
  assert(coreEdges.length >= 3, "expected synthesized core_affinity edges in Galaxy mode");
  assert(coreEdges.every((e) => graph.isEdgeVisible(e)), "core_affinity visible in Galaxy mode");

  graph.setTopicView(true);
  assert(coreEdges.every((e) => !graph.isEdgeVisible(e)), "core_affinity hidden in Topic Atlas view");
});

test("Plan A homing places homed self_fact stars (topic + projection fallback) inside matching Zone-2 nebulae without overlap or spurious Self clusters", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 6, meta: { entity_name: "BOISER" } }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 6, meta: { entity_name: "哈基米" } }),
    // Topic 0: Blender / 3D
    makeNode("entity:blender", "entity", { label: "@Blender", degree: 8, meta: { entity_name: "Blender" } }),
    makeNode("fact:b1", "fact", { label: "Blender 3D 绑骨", entities: ["Blender"], degree: 3 }),
    makeNode("fact:b2", "fact", { label: "Blender 摄像机追踪", entities: ["Blender"], degree: 3 }),
    makeNode("fact:b3", "fact", { label: "Blender 渲染管线", entities: ["Blender"], degree: 3 }),
    // Topic 1: Sefa / Novel
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 8, meta: { entity_name: "Sefa" } }),
    makeNode("fact:s1", "fact", { label: "Sefa 小说主线", entities: ["Sefa"], degree: 4 }),
    makeNode("fact:s2", "fact", { label: "Sefa 角色设定", entities: ["Sefa"], degree: 3 }),
    makeNode("fact:s3", "fact", { label: "Sefa 章节脉络", entities: ["Sefa"], degree: 3 }),
    // Homed Self facts via explicit primary_topic_id -> Topic 0
    makeNode("self:h_sem1", "self_fact", {
      zone: "self",
      label: "研究 Blender 角色骨骼绑定",
      source: "bilibili",
      entities: ["Blender"],
      heat: 4,
      meta: {
        homing_mode: "homed",
        homing_source: "semantic",
        primary_topic_id: 0,
        topic_affinity_score: 0.74,
        semantic_coord: [-0.75, 0.2],
        has_public_lens: true,
      },
    }),
    makeNode("self:h_sem2", "self_fact", {
      zone: "self",
      label: "学习 Blender 镜头语言",
      source: "bilibili",
      entities: ["Blender"],
      heat: 3,
      meta: {
        homing_mode: "homed",
        homing_source: "semantic",
        primary_topic_id: 0,
        topic_affinity_score: 0.68,
        semantic_coord: [-0.7, 0.3],
      },
    }),
    makeNode("self:h_sem3", "self_fact", {
      zone: "self",
      label: "整理 Blender 节点着色笔记",
      source: "bilibili",
      entities: ["Blender"],
      heat: 2,
      meta: {
        homing_mode: "homed",
        homing_source: "entity",
        primary_topic_id: 0,
        topic_affinity_score: 0.62,
      },
    }),
    // Legacy/no-homing_mode Self fact connected by projection edge -> fallback homed to Topic 1
    makeNode("self:h_proj_fallback", "self_fact", {
      zone: "self",
      label: "跨区投影的 Sefa 灵感",
      source: "patrol_diary",
      heat: 3,
      meta: { lineage_id: "lin_sefa_1" },
    }),
    // Explicit homed with primary_topic_id=0 BUT projection edge to Topic 1 fact -> projection edge wins
    makeNode("self:h_proj_wins", "self_fact", {
      zone: "self",
      label: "由 Sefa 事实投影出的自身感受",
      source: "patrol_diary",
      heat: 3,
      meta: {
        homing_mode: "homed",
        homing_source: "lineage",
        primary_topic_id: 0,
        lineage_id: "lin_sefa_2",
      },
    }),
  ];

  const edges = [
    makeEdge("fact:b1", "entity:blender", "has_entity"),
    makeEdge("fact:b2", "entity:blender", "has_entity"),
    makeEdge("fact:b3", "entity:blender", "has_entity"),
    makeEdge("fact:s1", "entity:sefa", "has_entity"),
    makeEdge("fact:s2", "entity:sefa", "has_entity"),
    makeEdge("fact:s3", "entity:sefa", "has_entity"),
    makeEdge("fact:s1", "self:h_proj_fallback", "projection", { meta: { lineage_id: "lin_sefa_1" } }),
    makeEdge("fact:s2", "self:h_proj_wins", "projection", { meta: { lineage_id: "lin_sefa_2" } }),
  ];

  const topicMap = {
    version: 2,
    group_count: 2,
    topic_coords: [
      [-0.8, 0.25],
      [0.82, -0.3],
    ],
    by_node: {
      "entity:blender": [0],
      "fact:b1": [0],
      "fact:b2": [0],
      "fact:b3": [0],
      "entity:sefa": [1],
      "fact:s1": [1],
      "fact:s2": [1],
      "fact:s3": [1],
    },
  };

  const galaxy = seedSemanticGalaxy(nodes, edges, topicMap);
  const byId = new Map(nodes.map((n) => [n.id, n]));

  // Zero spurious Self companion clusters when all self_fact stars are homed
  const selfNebulae = galaxy.nebulae.filter((g) => g.isSelfNebula);
  assert.equal(selfNebulae.length, 0, "all-homed self_fact set must not create spurious Self companion clouds");

  const neb0 = galaxy.nebulae.find((g) => g.sourceTopics?.includes(0));
  const neb1 = galaxy.nebulae.find((g) => g.sourceTopics?.includes(1));
  assert(neb0 && neb1 && neb0.key !== neb1.key, "expected two distinct Zone-2 nebulae");
  assert.equal(neb0.name, "Blender", "must not mutate Zone-2 nebula title");
  assert.equal(neb1.name, "Sefa", "must not mutate Zone-2 nebula title");
  assert.equal(neb0.selfCount, 3);
  assert.equal(neb1.selfCount, 2);
  assert.equal(neb0.count, 4 + 3);
  assert.equal(neb1.count, 4 + 2);

  const homedT0 = ["self:h_sem1", "self:h_sem2", "self:h_sem3"].map((id) => byId.get(id));
  for (const sf of homedT0) {
    assert.equal(sf.nebulaTopic, neb0.key);
    assert.equal(galaxy.nodeNebula.get(sf.id), neb0.key);
    assert.equal(sf.selfHomingMode, "homed");
    assert.equal(sf.galaxyRole, "planet");
    assert(sf.orbit > galaxy.core.exclusionRadius + 50, `${sf.id} must stay clear of inner core`);
    assert(
      Math.hypot(sf.homeX - neb0.x, sf.homeY - neb0.y) <= Math.max(neb0.rx, neb0.ry) * 1.45,
      `${sf.id} should sit inside/adjacent to host nebula ${neb0.key}`
    );
  }

  // Pairwise non-overlapping spacing among homed stars and nearby Zone-2 stars in neb0
  const z2InNeb0 = ["entity:blender", "fact:b1", "fact:b2", "fact:b3"].map((id) => byId.get(id));
  for (let i = 0; i < homedT0.length; i += 1) {
    for (let j = i + 1; j < homedT0.length; j += 1) {
      const d = dist(homedT0[i], homedT0[j]);
      assert(d >= 26, `homed self stars piled together (${d.toFixed(1)}px)`);
    }
    for (const z2 of z2InNeb0) {
      const d = dist(homedT0[i], z2);
      assert(d >= 22, `homed self star ${homedT0[i].id} overlapped Z2 star ${z2.id} (${d.toFixed(1)}px)`);
    }
  }

  // Projection fallback & projection precedence land in neb1 close to their linked facts
  const sfFallback = byId.get("self:h_proj_fallback");
  const sfProjWins = byId.get("self:h_proj_wins");
  assert.equal(sfFallback.nebulaTopic, neb1.key);
  assert.equal(sfFallback.selfHomingMode, "homed");
  assert.equal(sfProjWins.nebulaTopic, neb1.key);
  assert.equal(sfProjWins.selfHomingMode, "homed");
  assert(dist(sfFallback, byId.get("fact:s1")) < 150, "projection fallback star should sit close to linked fact");
  assert(dist(sfProjWins, byId.get("fact:s2")) < 150, "projection-homed star should sit close to linked fact");
});

test("resolveTargetNebulaForSelf disambiguates purity-split siblings and falls back gracefully on unresolved/empty Zone 2", () => {
  const nebA = {
    key: "t0a",
    sourceTopic: 0,
    sourceTopics: [0],
    count: 10,
    primaryEntities: ["Thesis"],
    terms: ["Thesis", "LaTeX"],
    _topicCoord: [-0.8, 0.2],
  };
  const nebB = {
    key: "t0b",
    sourceTopic: 0,
    sourceTopics: [0],
    count: 25,
    primaryEntities: ["Sefa"],
    terms: ["Sefa", "Novel"],
    _topicCoord: [0.85, -0.25],
  };

  // 1. Disambiguate by shared non-core entity token
  const resEnt = resolveTargetNebulaForSelf(
    makeNode("self:e1", "self_fact", {
      zone: "self",
      entities: ["Thesis"],
      meta: { homing_mode: "homed", primary_topic_id: 0, semantic_coord: [0.7, -0.2] },
    }),
    [nebA, nebB]
  );
  assert.equal(resEnt?.targetNeb?.key, "t0a");

  // 2. Disambiguate by closest semantic_coord when no shared entity
  const resCoord = resolveTargetNebulaForSelf(
    makeNode("self:c1", "self_fact", {
      zone: "self",
      meta: { homing_mode: "homed", primary_topic_id: 0, semantic_coord: [-0.72, 0.15] },
    }),
    [nebA, nebB]
  );
  assert.equal(resCoord?.targetNeb?.key, "t0a");

  // 3. Disambiguate by largest nebula when neither entity nor semantic_coord distinguishes
  const resSize = resolveTargetNebulaForSelf(
    makeNode("self:s1", "self_fact", {
      zone: "self",
      meta: { homing_mode: "homed", primary_topic_id: 0 },
    }),
    [nebA, nebB]
  );
  assert.equal(resSize?.targetNeb?.key, "t0b");

  // 4. Explicit independent always stays null even when projection context exists
  const resInd = resolveTargetNebulaForSelf(
    makeNode("self:ind", "self_fact", {
      zone: "self",
      meta: { homing_mode: "independent", primary_topic_id: 0 },
    }),
    [nebA, nebB]
  );
  assert.equal(resInd, null);

  // 5. Empty Zone-2 graph + unresolved primary_topic_id gracefully fall back to independent Self companion clouds
  const selfOnlyNodes = [
    makeNode("self:solo1", "self_fact", {
      zone: "self",
      source: "minecraft",
      label: "MC 独自建家",
      meta: { homing_mode: "homed", primary_topic_id: 99, source: "minecraft" },
    }),
    makeNode("self:solo2", "self_fact", {
      zone: "self",
      source: "minecraft",
      label: "MC 探索地牢",
      meta: { source: "minecraft" },
    }),
  ];
  const emptyZ2Galaxy = seedSemanticGalaxy(selfOnlyNodes, [], null);
  const soloClouds = emptyZ2Galaxy.nebulae.filter((g) => g.isSelfNebula);
  assert.equal(soloClouds.length, 1);
  assert.equal(selfOnlyNodes[0].selfHomingMode, "independent");
  assert.equal(selfOnlyNodes[0].nebulaTopic, soloClouds[0].key);
  assert.equal(selfOnlyNodes[1].selfHomingMode, "independent");
});

test("independent self_fact semantic clusters (8 same-source clouds > old 4-cap) distribute across 360° open pockets by self_cluster_angle with zero overlap", () => {
  const baseAngle = -0.42; // hakimiAngle === -0.42
  const wrapDiff = (a, b) => {
    let d = a - b;
    while (d > Math.PI) d -= Math.PI * 2;
    while (d < -Math.PI) d += Math.PI * 2;
    return d;
  };

  const clusterSpecs = [
    { cid: "self_topic_0", key: "self:topic_0", label: "LPL · 电竞", terms: ["LPL", "BLG", "Faker"], angle: -2.75, count: 4 },
    { cid: "self_topic_1", key: "self:topic_1", label: "GPT-6.3 · DeepSeek", terms: ["GPT-6.3", "DeepSeek", "Agent"], angle: -1.96, count: 3 },
    { cid: "self_topic_2", key: "self:topic_2", label: "动漫番剧 · 音乐", terms: ["新番", "OP", "手书"], angle: -1.18, count: 3 },
    { cid: "self_topic_3", key: "self:topic_3", label: "GPU · 硬件评测", terms: ["RTX 5080", "CUDA", "显存"], angle: -0.38, count: 3 },
    { cid: "self_topic_4", key: "self:topic_4", label: "Minecraft · 建筑", terms: ["MC", "红石", "光影"], angle: 0.42, count: 2 },
    { cid: "self_topic_5", key: "self:topic_5", label: "独立游戏 · 实况", terms: ["空洞骑士", "肉鸽"], angle: 1.22, count: 2 },
    { cid: "self_topic_6", key: "self:topic_6", label: "航天科普 · 物理", terms: ["火箭", "轨道力学"], angle: 2.02, count: 2 },
    { cid: "self_topic_7", key: "self:topic_7", label: "猫猫日常 · 萌宠", terms: ["橘猫", "呼噜"], angle: 2.78, count: 2 },
  ];

  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 8, meta: { entity_name: "BOISER" } }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 8, meta: { entity_name: "哈基米" } }),
    // Two Zone-2 nebulae sitting in @Hakimi's right-hand hemisphere
    makeNode("entity:alpha", "entity", { label: "@Alpha", degree: 6, meta: { entity_name: "Alpha" } }),
    makeNode("fact:a1", "fact", { label: "Alpha 1", entities: ["Alpha"] }),
    makeNode("fact:a2", "fact", { label: "Alpha 2", entities: ["Alpha"] }),
    makeNode("entity:beta", "entity", { label: "@Beta", degree: 6, meta: { entity_name: "Beta" } }),
    makeNode("fact:b1", "fact", { label: "Beta 1", entities: ["Beta"] }),
    makeNode("fact:b2", "fact", { label: "Beta 2", entities: ["Beta"] }),
  ];

  for (const spec of clusterSpecs) {
    for (let k = 0; k < spec.count; k += 1) {
      nodes.push(
        makeNode(`self:${spec.cid}_${k}`, "self_fact", {
          zone: "self",
          source: "bilibili_surf", // ALL share the exact same source!
          label: `${spec.label} 笔记 ${k + 1}`,
          heat: 4 - (k % 3),
          meta: {
            homing_mode: "independent",
            source: "bilibili_surf",
            self_cluster_id: spec.cid,
            self_cluster_label: spec.label,
            self_cluster_terms: spec.terms,
            self_cluster_angle: spec.angle,
            // Conflicting topic_affinity_angle near Hakimi on cluster 0 to confirm self_cluster_angle wins
            topic_affinity_angle: spec.cid === "self_topic_0" ? baseAngle : undefined,
            topic_affinity_score: 0.41,
          },
        })
      );
    }
  }

  const edges = [
    makeEdge("fact:a1", "entity:alpha", "has_entity"),
    makeEdge("fact:a2", "entity:alpha", "has_entity"),
    makeEdge("fact:b1", "entity:beta", "has_entity"),
    makeEdge("fact:b2", "entity:beta", "has_entity"),
  ];

  const topicMap = {
    version: 2,
    group_count: 2,
    topic_coords: [
      [0.85, -0.55],
      [0.82, 0.35],
    ],
    by_node: {
      "entity:alpha": [0],
      "fact:a1": [0],
      "fact:a2": [0],
      "entity:beta": [1],
      "fact:b1": [1],
      "fact:b2": [1],
    },
  };

  const galaxy = seedSemanticGalaxy(nodes, edges, topicMap, new Map(), { baseAngle });
  const z2Nebs = galaxy.nebulae.filter((g) => !g.isSelfNebula);
  const selfNebs = galaxy.nebulae.filter((g) => g.isSelfNebula);
  assert.equal(selfNebs.length, 8, "8 semantic clusters with same source='bilibili_surf' must stay 8 distinct Self clouds (no 4-bucket cap)");

  const selfNebByKey = new Map(selfNebs.map((g) => [g.key, g]));
  const baseHues = new Set();
  const worldHues = new Set();
  let farFromHakimiCount = 0;
  let totalAngleErr = 0;

  for (const spec of clusterSpecs) {
    const neb = selfNebByKey.get(spec.key);
    assert(neb, `expected semantic Self cloud ${spec.key} (no self:self_ double prefix)`);
    assert.equal(neb.name, spec.label);
    assert.deepEqual(neb.terms, spec.terms);
    assert.equal(neb.count, spec.count);
    assert.equal(neb.selfCount, spec.count);
    baseHues.add(neb.baseHue);
    worldHues.add(neb.worldHue);

    const ang = Math.atan2(neb.y, neb.x);
    if (Math.abs(wrapDiff(ang, baseAngle)) > 1.25) farFromHakimiCount += 1;
    totalAngleErr += Math.abs(wrapDiff(ang, spec.angle));
  }

  assert.equal(baseHues.size, 8, "8 independent Self clouds should receive 8 distinct orchid/violet base hues");
  assert.equal(worldHues.size, 8, "8 independent Self clouds should receive 8 distinct emerald/teal world hues");
  assert(farFromHakimiCount >= 4, `expected clouds distributed across full 360° outside ±1.08 rad Hakimi clamp, got ${farFromHakimiCount}`);
  const meanAngleErr = totalAngleErr / clusterSpecs.length;
  assert(meanAngleErr < 0.75, `expected clouds to orient near self_cluster_angle (mean err=${meanAngleErr.toFixed(2)} rad)`);

  // Cluster 0 specifically had self_cluster_angle=-2.75 vs conflicting topic_affinity_angle=-0.42: self_cluster_angle must win
  const neb0 = selfNebByKey.get("self:topic_0");
  const neb0Ang = Math.atan2(neb0.y, neb0.x);
  assert(
    Math.abs(wrapDiff(neb0Ang, -2.75)) < Math.abs(wrapDiff(neb0Ang, baseAngle)),
    `expected self_cluster_angle (-2.75) to take priority over topic_affinity_angle (${baseAngle}), got ${neb0Ang.toFixed(2)}`
  );

  // All 8 companion clouds must maintain clean clearance against Zone-2 nebulae and each other
  for (let i = 0; i < selfNebs.length; i += 1) {
    const sn = selfNebs[i];
    for (const zn of z2Nebs) {
      const d = Math.hypot(sn.x - zn.x, sn.y - zn.y);
      assert(d >= 165, `Self companion ${sn.key} collided with Zone-2 nebula ${zn.key} (${d.toFixed(1)}px)`);
    }
    for (let j = i + 1; j < selfNebs.length; j += 1) {
      const sn2 = selfNebs[j];
      const d = Math.hypot(sn.x - sn2.x, sn.y - sn2.y);
      assert(d >= 145, `Sibling Self companions ${sn.key} & ${sn2.key} overlapped (${d.toFixed(1)}px)`);
    }
  }

  // Every self_fact node maps cleanly to its semantic Self nebula and HUD shows crisp semantic pill
  for (const sf of nodes.filter((n) => n.kind === "self_fact")) {
    const expectedKey = `self:${sf.meta.self_cluster_id.slice(5)}`;
    assert.equal(sf.selfHomingMode, "independent");
    assert.equal(sf.nebulaTopic, expectedKey);
    assert.equal(galaxy.nodeNebula.get(sf.id), expectedKey);
    assert(sf.orbit > galaxy.core.exclusionRadius + 40);
    const pill = describeSelfHoming(sf, { galaxyState: galaxy });
    assert.equal(pill.mode, "independent");
    assert.equal(pill.label, `独立主题 · ${sf.meta.self_cluster_label}`);
    assert.equal(pill.topicName, sf.meta.self_cluster_label);
  }
});

test("legacy independent self_fact nodes without self_cluster_id merge into one generic '哈基米自身记忆' fallback cloud across mixed sources (zero hardcoded buckets)", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 6, meta: { entity_name: "BOISER" } }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 6, meta: { entity_name: "哈基米" } }),
    makeNode("entity:alpha", "entity", { label: "@Alpha", degree: 5, meta: { entity_name: "Alpha" } }),
    makeNode("fact:a1", "fact", { label: "Alpha 1", entities: ["Alpha"] }),
    makeNode("self:legacy_mc", "self_fact", {
      zone: "self",
      source: "minecraft",
      visibility_tier: "self_personal",
      label: "MC 探险记录",
      meta: { source: "minecraft", visibility_tier: "self_personal" },
    }),
    makeNode("self:legacy_bili", "self_fact", {
      zone: "self",
      source: "bilibili",
      label: "B站刷视频记录",
      meta: { source: "bilibili" },
    }),
    makeNode("self:legacy_social", "self_fact", {
      zone: "self",
      source: "minecraft",
      visibility_tier: "self_social",
      label: "服友约定",
      meta: { source: "minecraft", visibility_tier: "self_social" },
    }),
    makeNode("self:legacy_song", "self_fact", {
      zone: "self",
      source: "song_studio",
      category: "creative",
      label: "唱见练声",
      meta: { source: "song_studio", category: "creative" },
    }),
    makeNode("self:legacy_diary", "self_fact", {
      zone: "self",
      source: "patrol_diary",
      label: "漫游随笔",
      meta: { homing_mode: "independent", self_cluster_id: "self_general", self_cluster_label: "哈基米自身记忆" },
    }),
  ];
  const edges = [makeEdge("fact:a1", "entity:alpha", "has_entity")];
  const topicMap = {
    version: 1,
    group_count: 1,
    by_node: { "entity:alpha": [0], "fact:a1": [0] },
  };

  const galaxy = seedSemanticGalaxy(nodes, edges, topicMap);
  const selfNebs = galaxy.nebulae.filter((g) => g.isSelfNebula);
  assert.equal(selfNebs.length, 1, "legacy mixed-source nodes without semantic self_cluster_id must merge into 1 generic cloud");
  assert.equal(selfNebs[0].key, "self:general");
  assert.equal(selfNebs[0].name, "哈基米自身记忆");
  assert.deepEqual(selfNebs[0].terms, ["个人阅历", "独立记忆"]);
  assert.equal(selfNebs[0].count, 5);

  for (const sf of nodes.filter((n) => n.kind === "self_fact")) {
    assert.equal(sf.nebulaTopic, "self:general");
    assert.equal(galaxy.nodeNebula.get(sf.id), "self:general");
    assert.equal(sf.selfHomingMode, "independent");
    const pill = describeSelfHoming(sf, { galaxyState: galaxy });
    assert.equal(pill.mode, "independent");
    assert.equal(pill.label, "独立伴星云");
  }
});

test("five-view nebula shownCounts, knowledge_memory bridges, and HUD homing/relation badges work cleanly together", () => {
  const payload = {
    nodes: [
      makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 4, meta: { entity_name: "BOISER" } }),
      makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 4, meta: { entity_name: "哈基米" } }),
      makeNode("entity:blender", "entity", { label: "@Blender", degree: 5, meta: { entity_name: "Blender" } }),
      makeNode("fact:b1", "fact", { label: "Blender 管线", entities: ["Blender"] }),
      makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 5, meta: { entity_name: "Sefa" } }),
      makeNode("fact:s1", "fact", { label: "Sefa 章节", entities: ["Sefa"] }),
      makeNode("notebook:main", "notebook", { label: "小本本", pinned: true }),
      makeNode("self:homed_pub", "self_fact", {
        zone: "self",
        label: "Blender 公开心得",
        source: "bilibili",
        has_public_lens: true,
        meta: {
          homing_mode: "homed",
          homing_source: "semantic",
          primary_topic_id: 0,
          topic_affinity_score: 0.68,
          has_public_lens: true,
        },
      }),
      makeNode("self:ind_priv", "self_fact", {
        zone: "self",
        label: "MC 私有日记",
        source: "minecraft",
        has_public_lens: false,
        meta: {
          homing_mode: "independent",
          source: "minecraft",
          has_public_lens: false,
        },
      }),
      makeNode("knowledge_doc:portrait", "knowledge_doc", {
        zone: 4,
        label: "哈基米立绘.png",
        meta: { modality: "image", origin: "imported_file", category: "concept" },
      }),
    ],
    edges: [
      makeEdge("fact:b1", "entity:blender", "has_entity"),
      makeEdge("fact:s1", "entity:sefa", "has_entity"),
      makeEdge("knowledge_doc:portrait", "notebook:main", "knowledge_memory", {
        relation: "手动关联",
        meta: { link_source: "manual", target_kind: "notebook" },
      }),
      makeEdge("knowledge_doc:portrait", "self:homed_pub", "knowledge_memory", {
        relation: "跨模态关联 71%",
        meta: { link_source: "cross_modal", similarity: 0.71, target_kind: "self_fact" },
      }),
    ],
    topic_map: {
      version: 1,
      group_count: 2,
      by_node: {
        "entity:blender": [0],
        "fact:b1": [0],
        "entity:sefa": [1],
        "fact:s1": [1],
      },
    },
  };

  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    visibleKinds: new Set([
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
    ]),
    domainView: "all",
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    selectedId: null,
    hoveredId: null,
    hoveredEdge: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    width: 1200,
    height: 800,
    autoFit: true,
    physicsPaused: false,
    reducedMotion: true,
    cam: { x: 0, y: 0, scale: 1 },
    callbacks: {},
    viewportInsets: { top: 60, right: 16, bottom: 60, left: 16 },
    _requestRender() {},
    _clearNebulaSpriteCache() {},
    _bumpVisibilityRev() {},
    wakeAmbient() {},
    reheat() {},
  });

  graph.setData(payload, { preservePositions: false });
  const neb0 = graph.galaxyState.nebulae.find((g) => g.sourceTopics?.includes(0));
  const neb1 = graph.galaxyState.nebulae.find((g) => g.sourceTopics?.includes(1));
  const selfNeb = graph.galaxyState.nebulae.find((g) => g.isSelfNebula);
  assert(neb0 && neb1 && selfNeb);

  // "self" view: neb0 (has homed self_fact) stays shownCount=1, neb1 hides (shownCount=0), selfNeb stays shownCount=1
  graph.setDomainView("self");
  graph.setVisibleKinds(new Set(["self_fact"]));
  assert.equal(neb0.shownCount, 1);
  assert.equal(neb1.shownCount, 0);
  assert.equal(selfNeb.shownCount, 1);

  // "world" view: only public-lens homed self_fact is visible -> neb0 stays shownCount=1, neb1 & private selfNeb hide
  graph.setDomainView("world");
  graph.setVisibleKinds(new Set(["public_experience"]));
  assert.equal(neb0.shownCount, 1);
  assert.equal(neb1.shownCount, 0);
  assert.equal(selfNeb.shownCount, 0);

  // Restore "all" view & verify knowledge_memory edge visibility, adjacency, and zero spring force
  graph.setDomainView("all");
  graph.setVisibleKinds(
    new Set(["entity", "fact", "self_fact", "notebook", "knowledge_doc", "public_experience"])
  );
  const kmEdges = graph.edges.filter((e) => e.kind === "knowledge_memory");
  assert.equal(kmEdges.length, 2);
  assert(kmEdges.every((e) => graph.isEdgeVisible(e)), "knowledge_memory edges must be visible with knowledge ring on");
  assert(graph.adjacency.get("knowledge_doc:portrait")?.has("notebook:main"));
  assert(graph.adjacency.get("notebook:main")?.has("knowledge_doc:portrait"));
  assert(graph.adjacency.get("self:homed_pub")?.has("knowledge_doc:portrait"));

  graph.setShowKnowledgeRing(false);
  assert(kmEdges.every((e) => !graph.isEdgeVisible(e)), "knowledge_memory edges must hide when knowledge ring is off");
  graph.setShowKnowledgeRing(true);

  // Verify HUD helper badges & relation labels
  const homedNode = graph.nodeById.get("self:homed_pub");
  const indNode = graph.nodeById.get("self:ind_priv");
  const homedBadge = describeSelfHoming(homedNode, graph);
  assert.equal(homedBadge.mode, "homed");
  assert.equal(homedBadge.label, "话题归巢 · 相关度 68%");
  assert.equal(homedBadge.topicName, neb0.name);

  const lineageBadge = describeSelfHoming(
    { kind: "self_fact", meta: { homing_mode: "homed", homing_source: "lineage" } },
    graph
  );
  assert.equal(lineageBadge.label, "跨区投影归巢");

  const indBadge = describeSelfHoming(indNode, graph);
  assert.equal(indBadge.mode, "independent");
  assert.equal(indBadge.label, "独立伴星云");

  const semanticIndBadge = describeSelfHoming(
    {
      kind: "self_fact",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_topic_0",
        self_cluster_label: "LPL · 电竞",
      },
    },
    graph
  );
  assert.equal(semanticIndBadge.mode, "independent");
  assert.equal(semanticIndBadge.label, "独立主题 · LPL · 电竞");
  assert.equal(semanticIndBadge.topicName, "LPL · 电竞");

  const genericSelfLabelBadge = describeSelfHoming(
    {
      kind: "self_fact",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_general",
        self_cluster_label: "哈基米自身记忆",
      },
    },
    graph
  );
  assert.equal(genericSelfLabelBadge.mode, "independent");
  assert.equal(genericSelfLabelBadge.label, "独立伴星云");

  assert.equal(formatKnowledgeMemoryRelation({ kind: "knowledge_memory", meta: { link_source: "manual" } }), "手动关联");
  assert.equal(
    formatKnowledgeMemoryRelation({ kind: "knowledge_memory", meta: { link_source: "cross_modal", similarity: 0.71 } }),
    "跨模态关联 71%"
  );
  assert.equal(
    formatKnowledgeMemoryRelation({ kind: "knowledge_memory", meta: { link_source: "semantic", similarity: 0.64 } }),
    "语义关联 64%"
  );
  assert.equal(formatKnowledgeMemoryRelation({ kind: "knowledge_memory" }), "记忆关联");
});

test("Web Worker layout round-trip preserves selfHomingMode (incl. homed->independent fallback), nebula selfCount/sourceTopics, top-level lineage_id, and knowledge_memory edges with 0 drift", () => {
  const buildNodes = () => [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 6, meta: { entity_name: "BOISER" } }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 6, meta: { entity_name: "哈基米" } }),
    makeNode("entity:blender", "entity", { label: "@Blender", degree: 8, meta: { entity_name: "Blender" } }),
    makeNode("fact:b1", "fact", {
      label: "Blender 管线",
      entities: ["Blender"],
      lineage_id: "lin_top_only",
      meta: {},
    }),
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 8, meta: { entity_name: "Sefa" } }),
    makeNode("fact:s1", "fact", { label: "Sefa 主线", entities: ["Sefa"] }),
    makeNode("notebook:nb_primary", "notebook", { label: "小本本", pinned: true }),
    // Homed via primary_topic_id -> Topic 1
    makeNode("self:worker_homed", "self_fact", {
      zone: "self",
      label: "Sefa 剧情随想",
      source: "patrol_diary",
      meta: {
        homing_mode: "homed",
        homing_source: "semantic",
        primary_topic_id: 1,
        topic_affinity_score: 0.77,
      },
    }),
    // Homed via top-level lineage_id (NOT in meta) -> Topic 0
    makeNode("self:worker_lineage_top", "self_fact", {
      zone: "self",
      label: "顶级 lineage_id 归巢",
      source: "bilibili",
      lineage_id: "lin_top_only",
      meta: { homing_mode: "homed", homing_source: "lineage" },
    }),
    // Homed with unresolved primary_topic_id=99 -> MUST fall back to independent companion cloud
    makeNode("self:worker_fallback_ind", "self_fact", {
      zone: "self",
      label: "未命中话题回退独立云",
      source: "minecraft",
      meta: {
        homing_mode: "homed",
        homing_source: "semantic",
        primary_topic_id: 99,
        topic_affinity_score: 0.72,
        source: "minecraft",
      },
    }),
    // Semantic independent Self clusters with same source -> must round-trip cleanly through Worker with 0 drift
    makeNode("self:worker_sem_esports", "self_fact", {
      zone: "self",
      label: "LPL 赛后复盘",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        source: "bilibili_surf",
        self_cluster_id: "self_topic_0",
        self_cluster_label: "LPL · 电竞",
        self_cluster_terms: ["LPL", "BLG", "Faker"],
        self_cluster_angle: -2.4,
      },
    }),
    makeNode("self:worker_sem_ai", "self_fact", {
      zone: "self",
      label: "GPT-6.3 推理评测",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        source: "bilibili_surf",
        self_cluster_id: "self_topic_1",
        self_cluster_label: "GPT-6.3 · DeepSeek",
        self_cluster_terms: ["GPT-6.3", "DeepSeek"],
        self_cluster_angle: 1.9,
      },
    }),
    // Knowledge doc linked to notebook & homed self_fact via knowledge_memory
    makeNode("knowledge_doc:kd_art", "knowledge_doc", {
      zone: 4,
      label: "立绘设定.png",
      meta: { modality: "image", origin: "imported_file", category: "concept", primary_topic_id: 1 },
    }),
  ];

  const edges = [
    makeEdge("fact:b1", "entity:blender", "has_entity"),
    makeEdge("fact:s1", "entity:sefa", "has_entity"),
    makeEdge("knowledge_doc:kd_art", "notebook:nb_primary", "knowledge_memory", {
      relation: "手动关联",
      meta: { link_source: "manual", target_kind: "notebook" },
    }),
    makeEdge("knowledge_doc:kd_art", "self:worker_homed", "knowledge_memory", {
      relation: "跨模态关联 69%",
      meta: { link_source: "cross_modal", similarity: 0.69, target_kind: "self_fact" },
    }),
  ];

  const topicMap = {
    version: 2,
    group_count: 2,
    topic_coords: [
      [-0.75, 0.25],
      [0.78, -0.2],
    ],
    by_node: {
      "entity:blender": [0],
      "fact:b1": [0],
      "entity:sefa": [1],
      "fact:s1": [1],
    },
  };

  // Reference direct main-thread seedSemanticGalaxy
  const directNodes = buildNodes();
  const directState = seedSemanticGalaxy(directNodes, edges, topicMap);
  const directById = new Map(directNodes.map((n) => [n.id, n]));

  // Worker snapshot -> structuredClone -> hydrateGalaxyLayoutSnapshot (prewarmSteps=0 for exact 0-drift check)
  const workerInputNodes = buildNodes();
  const snapshot = computeGalaxyLayoutSnapshot({
    nodes: workerInputNodes,
    edges,
    topicMap,
    options: { prewarmSteps: 0 },
  });
  const transferred = structuredClone(snapshot);
  const liveNodes = buildNodes();
  const liveById = new Map(liveNodes.map((n) => [n.id, n]));
  const hydratedState = hydrateGalaxyLayoutSnapshot(liveNodes, liveById, transferred);

  assert.ok(hydratedState, "hydrated worker state must be non-null");
  assert.equal(hydratedState.nebulae.length, directState.nebulae.length);

  // Exact 0-drift node coordinates, roles, nebulaTopic, and selfHomingMode
  for (const dn of directNodes) {
    const ln = liveById.get(dn.id);
    assert.ok(ln, `missing live node ${dn.id}`);
    const drift = Math.hypot(dn.homeX - ln.homeX, dn.homeY - ln.homeY);
    assert(drift < 1e-2, `Worker round-trip drifted ${drift.toFixed(4)}px for ${dn.id}`);
    assert.equal(ln.galaxyRole, dn.galaxyRole, `galaxyRole mismatch for ${dn.id}`);
    assert.equal(ln.nebulaTopic, dn.nebulaTopic, `nebulaTopic mismatch for ${dn.id}`);
    assert.equal(ln.selfHomingMode, dn.selfHomingMode, `selfHomingMode mismatch for ${dn.id}`);
  }

  // Verify specific homing outcomes & HUD badge after Worker hydration
  const homedLive = liveById.get("self:worker_homed");
  const topLineageLive = liveById.get("self:worker_lineage_top");
  const fallbackLive = liveById.get("self:worker_fallback_ind");
  const semEsportsLive = liveById.get("self:worker_sem_esports");
  const semAiLive = liveById.get("self:worker_sem_ai");
  assert.equal(homedLive.selfHomingMode, "homed");
  assert.equal(topLineageLive.selfHomingMode, "homed");
  assert.equal(fallbackLive.selfHomingMode, "independent");
  assert.equal(semEsportsLive.selfHomingMode, "independent");
  assert.equal(semEsportsLive.nebulaTopic, "self:topic_0");
  assert.equal(semAiLive.selfHomingMode, "independent");
  assert.equal(semAiLive.nebulaTopic, "self:topic_1");

  const fallbackBadge = describeSelfHoming(fallbackLive, { galaxyState: hydratedState });
  assert.equal(fallbackBadge.mode, "independent");
  assert.equal(fallbackBadge.label, "独立伴星云");

  const esportsBadge = describeSelfHoming(semEsportsLive, { galaxyState: hydratedState });
  assert.equal(esportsBadge.mode, "independent");
  assert.equal(esportsBadge.label, "独立主题 · LPL · 电竞");

  // Verify nebula labels, terms, selfCount, sourceTopic, sourceTopics, sourceIndex survived Worker round-trip
  const directNebByKey = new Map(directState.nebulae.map((g) => [g.key, g]));
  for (const hNeb of hydratedState.nebulae) {
    const dNeb = directNebByKey.get(hNeb.key);
    assert.ok(dNeb, `unexpected hydrated nebula ${hNeb.key}`);
    assert.equal(hNeb.name, dNeb.name, `name mismatch on ${hNeb.key}`);
    assert.deepEqual(hNeb.terms, dNeb.terms, `terms mismatch on ${hNeb.key}`);
    assert.equal(hNeb.isSelfNebula, dNeb.isSelfNebula, `isSelfNebula mismatch on ${hNeb.key}`);
    assert.equal(hNeb.baseHue, dNeb.baseHue, `baseHue mismatch on ${hNeb.key}`);
    assert.equal(hNeb.worldHue, dNeb.worldHue, `worldHue mismatch on ${hNeb.key}`);
    assert.equal(hNeb.selfCount, dNeb.selfCount, `selfCount mismatch on ${hNeb.key}`);
    assert.equal(hNeb.sourceTopic, dNeb.sourceTopic, `sourceTopic mismatch on ${hNeb.key}`);
    assert.deepEqual(hNeb.sourceTopics, dNeb.sourceTopics, `sourceTopics mismatch on ${hNeb.key}`);
    assert.equal(hNeb.sourceIndex, dNeb.sourceIndex, `sourceIndex mismatch on ${hNeb.key}`);
  }
  const hydratedEsportsNeb = hydratedState.nebulae.find((g) => g.key === "self:topic_0");
  const hydratedAiNeb = hydratedState.nebulae.find((g) => g.key === "self:topic_1");
  assert.equal(hydratedEsportsNeb?.name, "LPL · 电竞");
  assert.deepEqual(hydratedEsportsNeb?.terms, ["LPL", "BLG", "Faker"]);
  assert.equal(hydratedAiNeb?.name, "GPT-6.3 · DeepSeek");
  assert.deepEqual(hydratedAiNeb?.terms, ["GPT-6.3", "DeepSeek"]);

  // Verify Worker physics prewarm keeps knowledge_memory edge endpoints finite & outer ring intact
  const prewarmSnap = computeGalaxyLayoutSnapshot({
    nodes: buildNodes(),
    edges,
    topicMap,
    options: { prewarmSteps: 24 },
  });
  const prewarmLive = buildNodes();
  const prewarmById = new Map(prewarmLive.map((n) => [n.id, n]));
  const prewarmState = hydrateGalaxyLayoutSnapshot(prewarmLive, prewarmById, structuredClone(prewarmSnap));
  const kdLive = prewarmById.get("knowledge_doc:kd_art");
  const nbLive = prewarmById.get("notebook:nb_primary");
  assert.equal(kdLive.galaxyRole, "knowledge_ring");
  assert(Math.hypot(kdLive.x, kdLive.y) >= prewarmState.knowledgeRing.innerR - 1);
  assert(Math.hypot(nbLive.x, nbLive.y) < prewarmState.knowledgeRing.innerR - 50);
});
