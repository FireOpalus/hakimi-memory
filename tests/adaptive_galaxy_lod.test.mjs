import assert from "node:assert/strict";
import test from "node:test";
import { seedSemanticGalaxy } from "../src/hakimi_memory/inspector_ui/galaxy_layout.js";
import { indexTopics, nameTopics } from "../src/hakimi_memory/inspector_ui/topic_map.js";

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

function assertSubClusterContract(neb) {
  assert(Array.isArray(neb.subClusters), `nebula ${neb.key} missing subClusters array`);
  const seenKeys = new Set();
  const seenNames = new Set();
  const parentLower = neb.name.toLowerCase();

  for (let i = 0; i < neb.subClusters.length; i += 1) {
    const sub = neb.subClusters[i];
    assert.equal(typeof sub.key, "string");
    assert(sub.key.startsWith(`${neb.key}:sub`), `unexpected sub.key=${sub.key}`);
    assert(!seenKeys.has(sub.key), `duplicate sub.key=${sub.key}`);
    seenKeys.add(sub.key);

    assert.equal(sub.parentKey, neb.key);
    assert.equal(sub.parentName, neb.name);
    assert.equal(sub.slot, i);

    assert.equal(typeof sub.name, "string");
    assert(sub.name.length > 0, "sub.name must be non-empty");
    assert.notEqual(sub.name.toLowerCase(), parentLower, `sub.name must NEVER equal parent bare name (${neb.name})`);
    assert(!/\s+[12]$/.test(sub.name), `sub.name must NEVER have mechanical " 1"/" 2" suffix: ${sub.name}`);
    assert(!seenNames.has(sub.name.toLowerCase()), `duplicate sub.name=${sub.name} inside ${neb.name}`);
    seenNames.add(sub.name.toLowerCase());

    assert(Array.isArray(sub.terms) && sub.terms.length >= 1 && sub.terms.length <= 3);
    assert(Number.isFinite(sub.hue) && sub.hue >= 0 && sub.hue < 360);
    assert(Number.isFinite(sub.x) && Number.isFinite(sub.y));
    assert(Number.isFinite(sub.rx) && sub.rx >= 95 && sub.rx <= Math.max(95, neb.rx * 0.72) + 1);
    assert(Number.isFinite(sub.ry) && sub.ry >= 75 && sub.ry <= Math.max(75, neb.ry * 0.85) + 1);
    assert(sub.memberIds instanceof Set);
    assert(Array.isArray(sub.members));
    assert.equal(sub.count, sub.members.length);
    assert.equal(sub.memberIds.size, sub.members.length);
    for (const m of sub.members) {
      assert.equal(m.nebulaTopic, neb.key);
      assert.equal(m.nebulaSubTopic, sub.key);
      assert(sub.memberIds.has(m.id));
    }
  }
}

test("split hakimi-memory buckets coalesce into 1 unified nebula with 2 crisp subClusters and zero numeric suffixes", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    makeNode("entity:hm", "entity", { label: "@hakimi-memory", degree: 22, meta: { entity_name: "hakimi-memory" } }),
    makeNode("entity:dx", "entity", { label: "@DX4600", degree: 10, meta: { entity_name: "DX4600" } }),
    makeNode("entity:sqlite", "entity", { label: "@SQLite", degree: 6, meta: { entity_name: "SQLite" } }),
    makeNode("entity:agy", "entity", { label: "@Antigravity", degree: 10, meta: { entity_name: "Antigravity" } }),
    makeNode("entity:mcp", "entity", { label: "@MCP", degree: 6, meta: { entity_name: "MCP" } }),
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 8, meta: { entity_name: "Sefa" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:hm": [0, 1],
    "entity:dx": [0],
    "entity:sqlite": [0],
    "entity:agy": [1],
    "entity:mcp": [1],
    "entity:sefa": [2],
  };

  // Bucket 0: hakimi-memory + DX4600 / SQLite
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:hm_dx_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory DX4600 部署 ${i}`,
        entities: ["hakimi-memory", i % 2 === 0 ? "DX4600" : "SQLite"],
        tags: ["hakimi-memory", "DX4600"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(fid, "entity:hm", "has_entity"),
      makeEdge(fid, i % 2 === 0 ? "entity:dx" : "entity:sqlite", "has_entity")
    );
    by_node[fid] = [0];
  }

  // Bucket 1: hakimi-memory + Antigravity / MCP
  for (let i = 0; i < 7; i += 1) {
    const fid = `fact:hm_agy_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory Antigravity 集成 ${i}`,
        entities: ["hakimi-memory", i % 2 === 0 ? "Antigravity" : "MCP"],
        tags: ["hakimi-memory", "Antigravity"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(fid, "entity:hm", "has_entity"),
      makeEdge(fid, i % 2 === 0 ? "entity:agy" : "entity:mcp", "has_entity")
    );
    by_node[fid] = [1];
  }

  // Bucket 2: orthogonal Sefa novel (must stay completely separate)
  for (let i = 0; i < 6; i += 1) {
    const fid = `fact:sefa_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `Sefa 章节 ${i}`,
        entities: ["Sefa"],
        tags: ["Sefa", "奇幻"],
        degree: 2,
      })
    );
    edges.push(makeEdge(fid, "entity:sefa", "has_entity"));
    by_node[fid] = [2];
  }

  const topicMap = {
    version: 1,
    group_count: 3,
    by_node,
    topic_coords: [
      [0.75, 0.12],
      [0.68, 0.24],
      [-0.82, -0.20],
    ],
    topic_affinity: [
      [1.0, 0.62, 0.02],
      [0.62, 1.0, 0.01],
      [0.02, 0.01, 1.0],
    ],
  };
  const snapshot = JSON.stringify(topicMap);

  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  assert.equal(JSON.stringify(topicMap), snapshot, "coalescence must NEVER mutate topicMap");

  assert.equal(state.nebulae.length, 2, `expected 2 nebulae (hakimi-memory + Sefa), got ${state.nebulae.map((g) => g.name)}`);
  assert(!state.nebulae.some((g) => /\s+[12]$/.test(g.name)), `unexpected numeric suffix in ${state.nebulae.map((g) => g.name)}`);

  const hmNeb = state.nebulae.find((g) => g.name.toLowerCase() === "hakimi-memory");
  const sefaNeb = state.nebulae.find((g) => g.name === "Sefa");
  assert(hmNeb, `missing unified hakimi-memory nebula: ${state.nebulae.map((g) => g.name)}`);
  assert(sefaNeb, `missing separate Sefa nebula: ${state.nebulae.map((g) => g.name)}`);

  assert.equal(hmNeb.subClusters.length, 2, `expected 2 subClusters under hakimi-memory, got ${hmNeb.subClusters.length}`);
  assertSubClusterContract(hmNeb);
  const subNames = hmNeb.subClusters.map((s) => s.name);
  assert(subNames.includes("DX4600"), `expected DX4600 subCluster, got ${subNames}`);
  assert(subNames.includes("Antigravity"), `expected Antigravity subCluster, got ${subNames}`);

  // Standalone Sefa has no subClusters and null nebulaSubTopic on its members
  assert.equal(sefaNeb.subClusters.length, 0);
  for (const n of nodes.filter((x) => x.id.startsWith("fact:sefa_"))) {
    assert.equal(n.nebulaTopic, sefaNeb.key);
    assert.equal(n.nebulaSubTopic, null);
  }
});

test("WDC absorbs into InSituAVE as a subCluster while zero-overlap stronghold-solver splits out independently", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    // Bucket 0 mixes flagship InSituAVE (16 active facts) + independent small project stronghold-solver (4 active facts)
    makeNode("entity:insitu", "entity", { label: "@InSituAVE", degree: 18, meta: { entity_name: "InSituAVE" } }),
    makeNode("entity:thesis", "entity", { label: "@硕士论文", degree: 14, meta: { entity_name: "硕士论文" } }),
    makeNode("entity:latex", "entity", { label: "@LaTeX", degree: 8, meta: { entity_name: "LaTeX" } }),
    makeNode("entity:stronghold", "entity", { label: "@stronghold-solver", degree: 6, meta: { entity_name: "stronghold-solver" } }),
    // Bucket 1: subordinate dataset WDC (6 active facts) sharing 硕士论文 / InSituAVE tags
    makeNode("entity:wdc", "entity", { label: "@WDC", degree: 8, meta: { entity_name: "WDC" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:insitu": [0],
    "entity:thesis": [0],
    "entity:latex": [0],
    "entity:stronghold": [0],
    "entity:wdc": [1],
  };

  for (let i = 0; i < 16; i += 1) {
    const fid = `fact:insitu_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `InSituAVE 实验 ${i}`,
        entities: ["InSituAVE", i % 2 === 0 ? "硕士论文" : "LaTeX"],
        tags: ["InSituAVE", "硕士论文"],
        degree: 3,
      })
    );
    edges.push(
      makeEdge(fid, "entity:insitu", "has_entity"),
      makeEdge(fid, i % 2 === 0 ? "entity:thesis" : "entity:latex", "has_entity")
    );
    by_node[fid] = [0];
  }

  for (let i = 0; i < 4; i += 1) {
    const fid = `fact:sh_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `stronghold-solver 几何定位 ${i}`,
        entities: ["stronghold-solver"],
        tags: ["stronghold-solver", "三角定位"],
        degree: 2,
      })
    );
    edges.push(makeEdge(fid, "entity:stronghold", "has_entity"));
    by_node[fid] = [0];
  }

  for (let i = 0; i < 6; i += 1) {
    const fid = `fact:wdc_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `WDC 数据集评测 ${i}`,
        entities: ["WDC"],
        tags: i < 4 ? ["WDC", "硕士论文", "InSituAVE"] : ["WDC", "评测"],
        degree: 2,
      })
    );
    edges.push(makeEdge(fid, "entity:wdc", "has_entity"));
    by_node[fid] = [1];
  }

  const topicMap = {
    version: 1,
    group_count: 2,
    by_node,
    topic_coords: [
      [0.72, 0.18],
      [0.64, 0.34],
    ],
    topic_affinity: [
      [1.0, 0.48],
      [0.48, 1.0],
    ],
  };

  const state = seedSemanticGalaxy(nodes, edges, topicMap);

  // Expect exactly 2 top-level nebulae: InSituAVE (with WDC subCluster) and stronghold-solver
  assert.equal(state.nebulae.length, 2, `expected [InSituAVE, stronghold-solver], got ${state.nebulae.map((g) => g.name)}`);

  const insituNeb = state.nebulae.find((g) => g.name === "InSituAVE" || g.name === "硕士论文");
  const shNeb = state.nebulae.find((g) => g.name === "stronghold-solver");
  assert(insituNeb, `missing InSituAVE nebula: ${state.nebulae.map((g) => g.name)}`);
  assert(shNeb, `stronghold-solver failed to split out as independent nebula: ${state.nebulae.map((g) => g.name)}`);
  assert(!state.nebulae.some((g) => g.name === "WDC"), "WDC should be absorbed into InSituAVE, not top-level");

  assert.equal(insituNeb.subClusters.length, 2, `expected 2 subClusters in InSituAVE, got ${insituNeb.subClusters.length}`);
  assertSubClusterContract(insituNeb);
  assert(
    insituNeb.subClusters.some((s) => s.name === "WDC"),
    `expected WDC in InSituAVE.subClusters, got ${insituNeb.subClusters.map((s) => s.name)}`
  );

  // stronghold-solver must NOT contaminate InSituAVE terms or members
  assert(!insituNeb.terms.includes("stronghold-solver"));
  assert.equal(shNeb.subClusters.length, 0);
  for (const n of nodes.filter((x) => x.id.startsWith("fact:sh_"))) {
    assert.equal(n.nebulaTopic, shNeb.key);
    assert.equal(n.nebulaSubTopic, null);
  }
});

test("sibling repos hakimi-memory and hakimi-surf are strictly protected from coalescing", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    makeNode("entity:hm", "entity", { label: "@hakimi-memory", degree: 20, meta: { entity_name: "hakimi-memory" } }),
    makeNode("entity:dx", "entity", { label: "@DX4600", degree: 8, meta: { entity_name: "DX4600" } }),
    makeNode("entity:sqlite", "entity", { label: "@SQLite", degree: 8, meta: { entity_name: "SQLite" } }),
    makeNode("entity:hs", "entity", { label: "@hakimi-surf", degree: 12, meta: { entity_name: "hakimi-surf" } }),
    makeNode("entity:pw", "entity", { label: "@Playwright", degree: 6, meta: { entity_name: "Playwright" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:hm": [0],
    "entity:dx": [0],
    "entity:sqlite": [0],
    "entity:hs": [1],
    "entity:pw": [1],
  };

  for (let i = 0; i < 18; i += 1) {
    const fid = `fact:hm_${i}`;
    const subEnt = i % 2 === 0 ? "DX4600" : "SQLite";
    const subId = i % 2 === 0 ? "entity:dx" : "entity:sqlite";
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory 检索 ${i}`,
        entities: ["hakimi-memory", subEnt],
        tags: ["hakimi-memory", subEnt],
        degree: 3,
      })
    );
    edges.push(makeEdge(fid, "entity:hm", "has_entity"), makeEdge(fid, subId, "has_entity"));
    by_node[fid] = [0];
  }

  // Even when hakimi-surf frequently mentions hakimi-memory and has high cosine affinity, sibling repos MUST NOT merge!
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:hs_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-surf 浏览器代理 ${i}`,
        entities: ["hakimi-surf", "Playwright"],
        tags: i < 5 ? ["hakimi-surf", "hakimi-memory"] : ["hakimi-surf"],
        degree: 3,
      })
    );
    edges.push(makeEdge(fid, "entity:hs", "has_entity"), makeEdge(fid, "entity:pw", "has_entity"));
    by_node[fid] = [1];
  }

  const topicMap = {
    version: 1,
    group_count: 2,
    by_node,
    topic_coords: [
      [0.72, 0.10],
      [0.68, 0.22],
    ],
    topic_affinity: [
      [1.0, 0.76],
      [0.76, 1.0],
    ],
  };

  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  assert.equal(state.nebulae.length, 2, `sibling repos must stay separate, got ${state.nebulae.map((g) => g.name)}`);
  const names = state.nebulae.map((g) => g.name.toLowerCase()).sort();
  assert.deepEqual(names, ["hakimi-memory", "hakimi-surf"]);
});

test("topic_map.js nameTopics disambiguates duplicate top terms via secondary term (·) instead of numeric suffixes", () => {
  const nodes = [
    // Group 0: Python dominates top-1; PyTorch is top-2 distinguisher
    makeNode("fact:g0_1", "fact", { entities: ["Python", "PyTorch"], tags: ["Python"] }),
    makeNode("fact:g0_2", "fact", { entities: ["Python", "PyTorch"], tags: ["Python"] }),
    makeNode("fact:g0_3", "fact", { entities: ["Python", "CUDA"], tags: ["Python"] }),
    makeNode("fact:g0_4", "fact", { entities: ["Python"], tags: ["Python"] }),
    makeNode("fact:g0_5", "fact", { entities: ["Python"], tags: ["Python"] }),
    // Group 1: Python dominates top-1; FastAPI is top-2 distinguisher
    makeNode("fact:g1_1", "fact", { entities: ["Python", "FastAPI"], tags: ["Python"] }),
    makeNode("fact:g1_2", "fact", { entities: ["Python", "FastAPI"], tags: ["Python"] }),
    makeNode("fact:g1_3", "fact", { entities: ["Python", "SQLite"], tags: ["Python"] }),
    makeNode("fact:g1_4", "fact", { entities: ["Python"], tags: ["Python"] }),
    makeNode("fact:g1_5", "fact", { entities: ["Python"], tags: ["Python"] }),
    // Group 2 & 3: Truly indistinguishable single-term tie -> allowed to fall back to " 1" / " 2"
    makeNode("fact:g2_1", "fact", { entities: ["SoloOnly"], tags: [] }),
    makeNode("fact:g3_1", "fact", { entities: ["SoloOnly"], tags: [] }),
  ];

  const by_node = {
    "fact:g0_1": [0],
    "fact:g0_2": [0],
    "fact:g0_3": [0],
    "fact:g0_4": [0],
    "fact:g0_5": [0],
    "fact:g1_1": [1],
    "fact:g1_2": [1],
    "fact:g1_3": [1],
    "fact:g1_4": [1],
    "fact:g1_5": [1],
    "fact:g2_1": [2],
    "fact:g3_1": [3],
  };

  const index = indexTopics({ version: 1, group_count: 4, by_node }, nodes);
  nameTopics(index.groups, () => true);

  const g0 = index.byNode.get("fact:g0_1")[0];
  const g1 = index.byNode.get("fact:g1_1")[0];
  const g2 = index.byNode.get("fact:g2_1")[0];
  const g3 = index.byNode.get("fact:g3_1")[0];

  assert.equal(g0.name, "Python · PyTorch");
  assert.equal(g1.name, "Python · FastAPI");
  assert(!/\s+[12]$/.test(g0.name) && !/\s+[12]$/.test(g1.name));

  // Fallback to " 1" / " 2" ONLY when zero distinguishing secondary terms exist
  assert.deepEqual([g2.name, g3.name].sort(), ["SoloOnly 1", "SoloOnly 2"]);
});

test("monolithic large flagship nebula internally splits into distinct subClusters satisfying contract", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 50 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 48 }),
    makeNode("entity:hm", "entity", { label: "@hakimi-memory", degree: 30, meta: { entity_name: "hakimi-memory" } }),
    makeNode("entity:dx", "entity", { label: "@DX4600", degree: 14, meta: { entity_name: "DX4600" } }),
    makeNode("entity:agy", "entity", { label: "@Antigravity", degree: 14, meta: { entity_name: "Antigravity" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:hm": [0],
    "entity:dx": [0],
    "entity:agy": [0],
  };

  // 1 giant unified bucket: 26 active facts + 12 events = 41 members (>= 24 active facts, >= 36 members)
  for (let i = 0; i < 13; i += 1) {
    const fid = `fact:m_dx_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory DX4600 架构 ${i}`,
        entities: ["hakimi-memory", "DX4600"],
        tags: ["hakimi-memory", "DX4600"],
        degree: 3,
      })
    );
    edges.push(makeEdge(fid, "entity:hm", "has_entity"), makeEdge(fid, "entity:dx", "has_entity"));
    by_node[fid] = [0];
    if (i < 6) {
      const eid = `event:m_dx_ev_${i}`;
      nodes.push(makeNode(eid, "event", { label: `DX4600 讨论 ${i}`, degree: 1 }));
      edges.push(makeEdge(fid, eid, "evidence"));
      by_node[eid] = [0];
    }
  }
  for (let i = 0; i < 13; i += 1) {
    const fid = `fact:m_agy_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        label: `hakimi-memory Antigravity 插件 ${i}`,
        entities: ["hakimi-memory", "Antigravity"],
        tags: ["hakimi-memory", "Antigravity"],
        degree: 3,
      })
    );
    edges.push(makeEdge(fid, "entity:hm", "has_entity"), makeEdge(fid, "entity:agy", "has_entity"));
    by_node[fid] = [0];
    if (i < 6) {
      const eid = `event:m_agy_ev_${i}`;
      nodes.push(makeNode(eid, "event", { label: `Antigravity 讨论 ${i}`, degree: 1 }));
      edges.push(makeEdge(fid, eid, "evidence"));
      by_node[eid] = [0];
    }
  }

  const state = seedSemanticGalaxy(nodes, edges, { version: 1, group_count: 1, by_node, topic_coords: [[0.7, 0.2]] });
  assert.equal(state.nebulae.length, 1);
  const neb = state.nebulae[0];
  assert.equal(neb.name.toLowerCase(), "hakimi-memory");
  assert.equal(neb.subClusters.length, 2, `expected 2 internal sub-knots, got ${neb.subClusters.length}`);
  assertSubClusterContract(neb);
  assert.deepEqual(neb.subClusters.map((s) => s.name).sort(), ["Antigravity", "DX4600"]);
});

test("computeNebulaTitles disambiguates non-coalescing top-term ties via secondary term and tiny fragments absorb only with overlap", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    // Two distinct buckets sharing only 1 weak string tag ("Python") with low cosine and many distinct entities -> do NOT coalesce
    // but still tie on top-1 term -> disambiguated as "Python · PyTorch" & "Python · FastAPI" (no " 1"/" 2")
    makeNode("entity:tiny_in", "entity", { label: "@FastAPI", degree: 4, meta: { entity_name: "FastAPI" } }),
    makeNode("entity:tiny_iso", "entity", { label: "@Blender", degree: 3, meta: { entity_name: "Blender" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:tiny_in": [1],
    "entity:tiny_iso": [3],
  };

  for (let i = 0; i < 10; i += 1) {
    const f0 = `fact:p0_${i}`;
    const uniq0 = `MLMod${i}`;
    nodes.push(
      makeNode(f0, "fact", {
        entities: i < 2 ? ["PyTorch", uniq0] : [uniq0],
        tags: ["Python"],
        degree: 2,
      })
    );
    by_node[f0] = [0];

    const f1 = `fact:p1_${i}`;
    const uniq1 = `WebMod${i}`;
    nodes.push(
      makeNode(f1, "fact", {
        entities: i < 1 ? ["FastAPI", uniq1] : [uniq1],
        tags: ["Python"],
        degree: 2,
      })
    );
    if (i < 1) edges.push(makeEdge(f1, "entity:tiny_in", "has_entity"));
    by_node[f1] = [1];
  }

  // Bucket 2: tiny 2-fact fragment overlapping heavily with Bucket 1 (FastAPI + Python) -> absorbs into Bucket 1!
  for (let i = 0; i < 2; i += 1) {
    const fid = `fact:frag_ov_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["FastAPI"], tags: ["Python"], degree: 2 }));
    edges.push(makeEdge(fid, "entity:tiny_in", "has_entity"));
    by_node[fid] = [2];
  }

  // Bucket 3: tiny 2-fact zero-overlap island (Blender) -> stays independent!
  for (let i = 0; i < 2; i += 1) {
    const fid = `fact:frag_iso_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["Blender"], tags: ["3D"], degree: 2 }));
    edges.push(makeEdge(fid, "entity:tiny_iso", "has_entity"));
    by_node[fid] = [3];
  }

  const topicMap = {
    version: 1,
    group_count: 4,
    by_node,
    topic_affinity: [
      [1.0, 0.05, 0.05, 0.01],
      [0.05, 1.0, 0.65, 0.01],
      [0.05, 0.65, 1.0, 0.01],
      [0.01, 0.01, 0.01, 1.0],
    ],
  };

  const state = seedSemanticGalaxy(nodes, edges, topicMap);
  assert.equal(state.nebulae.length, 3, `expected 3 nebulae after tiny overlap absorption, got ${state.nebulae.map((g) => g.name)}`);
  const names = state.nebulae.map((g) => g.name).sort();
  assert(names.includes("Blender"), `zero-overlap tiny island Blender must stay independent, got ${names}`);
  assert(names.some((n) => n.startsWith("Python · PyTorch")), `expected secondary-term disambiguation for PyTorch, got ${names}`);
  assert(names.some((n) => n.startsWith("Python · FastAPI")), `expected secondary-term disambiguation for FastAPI, got ${names}`);
  assert(!names.some((n) => /\s+[12]$/.test(n)), `unexpected numeric suffix in ${names}`);
});

test("cross-cutting infra hubs (DX4600, Antigravity) never cause Rule (b) to swallow unrelated projects (Codex, Hermes, GPT, Gemini)", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 60 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 55 }),
    makeNode("entity:hm", "entity", { label: "@hakimi-memory", degree: 25, meta: { entity_name: "hakimi-memory" } }),
    makeNode("entity:dx", "entity", { label: "@DX4600", degree: 24, meta: { entity_name: "DX4600" } }),
    makeNode("entity:ts", "entity", { label: "@Tailscale", degree: 8, meta: { entity_name: "Tailscale" } }),
    makeNode("entity:codex", "entity", { label: "@Codex", degree: 12, meta: { entity_name: "Codex" } }),
    makeNode("entity:hermes", "entity", { label: "@Hermes", degree: 10, meta: { entity_name: "Hermes" } }),
    makeNode("entity:agy", "entity", { label: "@Antigravity", degree: 24, meta: { entity_name: "Antigravity" } }),
    makeNode("entity:gpt", "entity", { label: "@GPT", degree: 10, meta: { entity_name: "GPT" } }),
    makeNode("entity:gemini", "entity", { label: "@Gemini", degree: 10, meta: { entity_name: "Gemini" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:hm": [0],
    "entity:dx": [1],
    "entity:ts": [1],
    "entity:codex": [2],
    "entity:hermes": [3],
    "entity:agy": [4],
    "entity:gpt": [5],
    "entity:gemini": [6],
  };

  // t0: hakimi-memory (18 facts, DX4600 is top-2)
  for (let i = 0; i < 18; i += 1) {
    const fid = `fact:hm_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: i < 10 ? ["hakimi-memory", "DX4600"] : ["hakimi-memory"], tags: ["hakimi-memory"] }));
    edges.push(makeEdge(fid, "entity:hm", "has_entity"));
    if (i < 10) edges.push(makeEdge(fid, "entity:dx", "has_entity"));
    by_node[fid] = [0];
  }
  // t1: DX4600/Tailscale infra (8 facts)
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:dx_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["DX4600", "Tailscale"], tags: ["DX4600"] }));
    edges.push(makeEdge(fid, "entity:dx", "has_entity"), makeEdge(fid, "entity:ts", "has_entity"));
    by_node[fid] = [1];
  }
  // t2: Codex (8 facts, 4 mentioning DX4600 -> 50%!)
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:codex_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: i < 4 ? ["Codex", "DX4600"] : ["Codex"], tags: ["Codex"] }));
    edges.push(makeEdge(fid, "entity:codex", "has_entity"));
    by_node[fid] = [2];
  }
  // t3: Hermes (7 facts, 3 mentioning DX4600 -> 43%!)
  for (let i = 0; i < 7; i += 1) {
    const fid = `fact:hermes_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: i < 3 ? ["Hermes", "DX4600"] : ["Hermes"], tags: ["Hermes"] }));
    edges.push(makeEdge(fid, "entity:hermes", "has_entity"));
    by_node[fid] = [3];
  }
  // t4: Antigravity (18 facts)
  for (let i = 0; i < 18; i += 1) {
    const fid = `fact:agy_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["Antigravity"], tags: ["Antigravity"] }));
    edges.push(makeEdge(fid, "entity:agy", "has_entity"));
    by_node[fid] = [4];
  }
  // t5: GPT (8 facts, 4 mentioning Antigravity -> 50%!)
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:gpt_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: i < 4 ? ["GPT", "Antigravity"] : ["GPT"], tags: ["GPT"] }));
    edges.push(makeEdge(fid, "entity:gpt", "has_entity"));
    by_node[fid] = [5];
  }
  // t6: Gemini (7 facts, 3 mentioning Antigravity -> 43%!)
  for (let i = 0; i < 7; i += 1) {
    const fid = `fact:gem_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: i < 3 ? ["Gemini", "Antigravity"] : ["Gemini"], tags: ["Gemini"] }));
    edges.push(makeEdge(fid, "entity:gemini", "has_entity"));
    by_node[fid] = [6];
  }

  const aff = Array.from({ length: 7 }, (_, i) =>
    Array.from({ length: 7 }, (_, j) => (i === j ? 1.0 : 0.36))
  );
  const state = seedSemanticGalaxy(nodes, edges, { version: 1, group_count: 7, by_node, topic_affinity: aff });
  assert.equal(
    state.nebulae.length,
    7,
    `cross-cutting hubs must NOT swallow unrelated projects, got ${state.nebulae.map((g) => g.name)}`
  );
  const names = new Set(state.nebulae.map((g) => g.name.toLowerCase()));
  for (const expected of ["hakimi-memory", "codex", "hermes", "antigravity", "gpt", "gemini"]) {
    assert(names.has(expected), `missing independent nebula ${expected} in ${[...names]}`);
  }
});

test("same-source purity split of WDC + InSituAVE sharing umbrella 硕士论文 re-coalesces into 1 nebula with WDC & InSituAVE subClusters", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    // Single source topic t0 (af=15) containing WDC (11 facts) and InSituAVE (4 facts) with cooc=0 on entities
    // but sharing bucket-specific tag 硕士论文 -> splits during fission, then re-coalesces via Rule (d)!
    makeNode("entity:wdc", "entity", { label: "@WDC", degree: 12, meta: { entity_name: "WDC" } }),
    makeNode("entity:insitu", "entity", { label: "@InSituAVE", degree: 6, meta: { entity_name: "InSituAVE" } }),
    makeNode("entity:latex", "entity", { label: "@LaTeX", degree: 5, meta: { entity_name: "LaTeX" } }),
    // Control topic t1: Sefa
    makeNode("entity:sefa", "entity", { label: "@Sefa", degree: 8, meta: { entity_name: "Sefa" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:wdc": [0],
    "entity:insitu": [0],
    "entity:latex": [0],
    "entity:sefa": [1],
  };

  for (let i = 0; i < 11; i += 1) {
    const fid = `fact:wdc_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        entities: ["WDC"],
        tags: i < 8 ? ["硕士论文", "实验结果"] : ["实验结果"],
      })
    );
    edges.push(makeEdge(fid, "entity:wdc", "has_entity"));
    by_node[fid] = [0];
  }
  for (let i = 0; i < 4; i += 1) {
    const fid = `fact:insitu_${i}`;
    nodes.push(
      makeNode(fid, "fact", {
        entities: ["InSituAVE", "LaTeX"],
        tags: ["硕士论文", "LaTeX"],
      })
    );
    edges.push(makeEdge(fid, "entity:insitu", "has_entity"), makeEdge(fid, "entity:latex", "has_entity"));
    by_node[fid] = [0];
  }
  for (let i = 0; i < 6; i += 1) {
    const fid = `fact:sefa_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["Sefa"], tags: ["小说创作"] }));
    edges.push(makeEdge(fid, "entity:sefa", "has_entity"));
    by_node[fid] = [1];
  }

  const state = seedSemanticGalaxy(nodes, edges, { version: 1, group_count: 2, by_node });
  assert.equal(state.nebulae.length, 2, `expected 2 nebulae (硕士论文 + Sefa), got ${state.nebulae.map((g) => g.name)}`);
  assert(!state.nebulae.some((g) => g.name === "WDC"), `WDC should not be a top-level nebula: ${state.nebulae.map((g) => g.name)}`);

  const thesisNeb = state.nebulae.find((g) => g.name !== "Sefa");
  assert(thesisNeb);
  assert.equal(thesisNeb.subClusters.length, 2, `expected 2 subClusters (WDC & InSituAVE), got ${thesisNeb.subClusters.length}`);
  assertSubClusterContract(thesisNeb);
  const subNames = thesisNeb.subClusters.map((s) => s.name);
  assert(subNames.includes("WDC"), `expected WDC subCluster, got ${subNames}`);
  assert(subNames.includes("InSituAVE") || subNames.includes("LaTeX"), `expected InSituAVE/LaTeX subCluster, got ${subNames}`);
});

test("buildNebulaSubClusters deduplicates whitespace-variant names like B站 vs B 站", () => {
  const nodes = [
    makeNode("entity:boiser", "entity", { label: "@BOISER", degree: 40 }),
    makeNode("entity:hakimi", "entity", { label: "@哈基米", degree: 38 }),
    makeNode("entity:hs", "entity", { label: "@hakimi-surf", degree: 30, meta: { entity_name: "hakimi-surf" } }),
    makeNode("entity:bili1", "entity", { label: "@B站", degree: 12, meta: { entity_name: "B站" } }),
    makeNode("entity:bili2", "entity", { label: "@B 站", degree: 10, meta: { entity_name: "B 站" } }),
    makeNode("entity:pw", "entity", { label: "@Playwright", degree: 12, meta: { entity_name: "Playwright" } }),
  ];
  const edges = [];
  const by_node = {
    "entity:hs": [0],
    "entity:bili1": [0],
    "entity:bili2": [0],
    "entity:pw": [0],
  };

  for (let i = 0; i < 10; i += 1) {
    const fid = `fact:b1_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["hakimi-surf", "B站"], tags: ["hakimi-surf", "B站"] }));
    edges.push(makeEdge(fid, "entity:hs", "has_entity"), makeEdge(fid, "entity:bili1", "has_entity"));
    by_node[fid] = [0];
    if (i < 4) {
      const eid = `event:b1_ev_${i}`;
      nodes.push(makeNode(eid, "event", { label: `B站抓取 ${i}` }));
      edges.push(makeEdge(fid, eid, "evidence"));
      by_node[eid] = [0];
    }
  }
  for (let i = 0; i < 8; i += 1) {
    const fid = `fact:b2_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["hakimi-surf", "B 站"], tags: ["hakimi-surf", "B 站"] }));
    edges.push(makeEdge(fid, "entity:hs", "has_entity"), makeEdge(fid, "entity:bili2", "has_entity"));
    by_node[fid] = [0];
    if (i < 4) {
      const eid = `event:b2_ev_${i}`;
      nodes.push(makeNode(eid, "event", { label: `B 站抓取 ${i}` }));
      edges.push(makeEdge(fid, eid, "evidence"));
      by_node[eid] = [0];
    }
  }
  for (let i = 0; i < 10; i += 1) {
    const fid = `fact:pw_${i}`;
    nodes.push(makeNode(fid, "fact", { entities: ["hakimi-surf", "Playwright"], tags: ["hakimi-surf", "Playwright"] }));
    edges.push(makeEdge(fid, "entity:hs", "has_entity"), makeEdge(fid, "entity:pw", "has_entity"));
    by_node[fid] = [0];
    if (i < 4) {
      const eid = `event:pw_ev_${i}`;
      nodes.push(makeNode(eid, "event", { label: `Playwright 讨论 ${i}` }));
      edges.push(makeEdge(fid, eid, "evidence"));
      by_node[eid] = [0];
    }
  }

  const state = seedSemanticGalaxy(nodes, edges, { version: 1, group_count: 1, by_node });
  assert.equal(state.nebulae.length, 1);
  const neb = state.nebulae[0];
  assert.equal(neb.subClusters.length, 2, `expected 2 deduplicated subClusters, got ${neb.subClusters.map((s) => s.name)}`);
  assertSubClusterContract(neb);
  const normNames = neb.subClusters.map((s) => s.name.toLowerCase().replace(/\s+/g, ""));
  assert.equal(new Set(normNames).size, normNames.length, `whitespace-duplicate subClusters emitted: ${neb.subClusters.map((s) => s.name)}`);
  assert.deepEqual(normNames.sort(), ["b站", "playwright"]);
});
