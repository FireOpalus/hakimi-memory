import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import {
  applyGalaxyForces,
  seedSemanticGalaxy,
} from "../src/hakimi_memory/inspector_ui/galaxy_layout.js";
import {
  isKnowledgeEdge,
  isKnowledgeNode,
  layoutKnowledgeRing,
  partitionKnowledgeGraph,
  sanitizePreviewDataUrl,
} from "../src/hakimi_memory/inspector_ui/knowledge_ring.js";
import { placeLabels } from "../src/hakimi_memory/inspector_ui/nebula_labels.js";
import { parseHash, serializeRoute } from "../src/hakimi_memory/inspector_ui/router.js";
import { TopicAtlas } from "../src/hakimi_memory/inspector_ui/topic_map.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const UI_DIR = path.resolve(__dirname, "../src/hakimi_memory/inspector_ui");
const TAU = Math.PI * 2;

function angularDiff(a, b) {
  let d = (a - b) % TAU;
  while (d > Math.PI) d -= TAU;
  while (d <= -Math.PI) d += TAU;
  return Math.abs(d);
}

function makeInnerFixture() {
  const nodes = [
    { id: "entity:boiser", raw_id: "boiser", kind: "entity", zone: 2, label: "@BOISER", degree: 40, is_active: true, tags: [], entities: [], meta: {}, radius: 18 },
    { id: "entity:hakimi", raw_id: "hakimi", kind: "entity", zone: 2, label: "@哈基米", degree: 38, is_active: true, tags: [], entities: [], meta: {}, radius: 18 },
    { id: "notebook:core", raw_id: "core", kind: "notebook", zone: 2, label: "核心约定", pinned: true, degree: 2, is_active: true, tags: [], entities: [], meta: {}, radius: 12 },
    // Topic 0: Memory / DX4600
    { id: "entity:dx4600", raw_id: "dx4600", kind: "entity", zone: 2, label: "@DX4600", degree: 10, is_active: true, tags: [], entities: [], meta: {}, radius: 14 },
    { id: "fact:mem1", raw_id: "mem1", kind: "fact", zone: 2, label: "双时态检索", degree: 4, is_active: true, tags: ["memory"], entities: ["DX4600"], meta: {}, radius: 10 },
    { id: "fact:mem2", raw_id: "mem2", kind: "fact", zone: 2, label: "SQLite FTS5", degree: 4, is_active: true, tags: ["memory"], entities: ["DX4600"], meta: {}, radius: 10 },
    { id: "event:ev_mem1", raw_id: "ev_mem1", kind: "event", zone: 2, label: "讨论FTS5", degree: 2, is_active: true, tags: [], entities: [], meta: {}, radius: 8 },
    // Topic 1: Thesis / Optimization
    { id: "entity:thesis", raw_id: "thesis", kind: "entity", zone: 2, label: "@InSituAVE", degree: 9, is_active: true, tags: [], entities: [], meta: {}, radius: 14 },
    { id: "fact:th1", raw_id: "th1", kind: "fact", zone: 2, label: "约束优化公式", degree: 4, is_active: true, tags: ["thesis"], entities: ["InSituAVE"], meta: {}, radius: 10 },
    { id: "fact:th2", raw_id: "th2", kind: "fact", zone: 2, label: "消融实验", degree: 3, is_active: true, tags: ["thesis"], entities: ["InSituAVE"], meta: {}, radius: 10 },
    { id: "event:ev_th1", raw_id: "ev_th1", kind: "event", zone: 2, label: "讨论论文公式", degree: 2, is_active: true, tags: [], entities: [], meta: {}, radius: 8 },
    // Topic 2: Sefa Novel
    { id: "entity:sefa", raw_id: "sefa", kind: "entity", zone: 2, label: "@Sefa", degree: 8, is_active: true, tags: [], entities: [], meta: {}, radius: 14 },
    { id: "fact:sf1", raw_id: "sf1", kind: "fact", zone: 2, label: "火漆信匣", degree: 3, is_active: true, tags: ["novel"], entities: ["Sefa"], meta: {}, radius: 10 },
    { id: "event:ev_sf1", raw_id: "ev_sf1", kind: "event", zone: 2, label: "小说大纲", degree: 2, is_active: true, tags: [], entities: [], meta: {}, radius: 8 },
    // Zone 1 session
    { id: "session:qq1", raw_id: "qq1", kind: "session", zone: 1, label: "QQ群聊", degree: 1, is_active: true, tags: [], entities: [], meta: {}, radius: 12 },
  ];

  const edges = [
    { id: "e1", source: "fact:mem1", target: "entity:dx4600", kind: "has_entity" },
    { id: "e2", source: "fact:mem2", target: "entity:dx4600", kind: "has_entity" },
    { id: "e3", source: "fact:mem1", target: "event:ev_mem1", kind: "evidence" },
    { id: "e4", source: "fact:th1", target: "entity:thesis", kind: "has_entity" },
    { id: "e5", source: "fact:th2", target: "entity:thesis", kind: "has_entity" },
    { id: "e6", source: "fact:th1", target: "event:ev_th1", kind: "evidence" },
    { id: "e7", source: "fact:sf1", target: "entity:sefa", kind: "has_entity" },
    { id: "e8", source: "fact:sf1", target: "event:ev_sf1", kind: "evidence" },
  ];

  const topicMap = {
    version: 1,
    group_count: 3,
    topic_coords: [
      [0.85, 0.2],
      [-0.75, 0.55],
      [-0.1, -0.9],
    ],
    by_node: {
      "entity:dx4600": [0],
      "fact:mem1": [0],
      "fact:mem2": [0],
      "event:ev_mem1": [0],
      "entity:thesis": [1],
      "fact:th1": [1],
      "fact:th2": [1],
      "event:ev_th1": [1],
      "entity:sefa": [2],
      "fact:sf1": [2],
      "event:ev_sf1": [2],
    },
  };

  return { nodes, edges, topicMap };
}

function makeKnowledgeFixture() {
  const knowledgeNodes = [
    {
      id: "knowledge:doc_mem_card",
      raw_id: "doc_mem_card",
      kind: "knowledge_card",
      zone: 4,
      label: "gemini-embedding-2 批融合根因与处方",
      text: "google-genai list[str] 触发多模态批融合，必须包装为 list[types.Content]",
      tags: ["embedding", "architecture"],
      entities: ["DX4600"],
      pinned: true,
      meta: {
        doc_id: "doc_mem_card",
        origin: "auto_distilled",
        category: "engineering_pitfall",
        modality: "markdown",
        chunk_count: 2,
        source_uri: "distill://events/ev_mem1",
        pinned: true,
        preview_data_url: null,
        evidence_event_ids: ["ev_mem1"],
        primary_topic_id: 0,
        topic_affinity_angle: null,
      },
    },
    {
      id: "knowledge:doc_thesis_pdf",
      raw_id: "doc_thesis_pdf",
      kind: "knowledge_doc",
      zone: 4,
      label: "InSituAVE 第四章约束优化论文.pdf",
      text: "完整定义域证明与代码对齐消融",
      tags: ["thesis", "optimization"],
      entities: ["InSituAVE"],
      pinned: false,
      meta: {
        doc_id: "doc_thesis_pdf",
        origin: "imported_file",
        category: "thesis",
        modality: "pdf",
        chunk_count: 4,
        source_uri: "/papers/insituave_ch4.pdf",
        pinned: false,
        preview_data_url: null,
        evidence_event_ids: ["ev_th1"],
        primary_topic_id: 1,
        topic_affinity_angle: null,
      },
    },
    {
      id: "knowledge:doc_fig_img",
      raw_id: "doc_fig_img",
      kind: "knowledge_doc",
      zone: 4,
      label: "三路召回消融曲线.svg",
      text: "emb001 vs emb2 Recall@5 消融对比图",
      tags: ["research", "figure"],
      entities: ["DX4600"],
      pinned: false,
      meta: {
        doc_id: "doc_fig_img",
        origin: "imported_file",
        category: "research",
        modality: "image",
        chunk_count: 1,
        source_uri: "/figures/ablation.svg",
        pinned: false,
        preview_data_url:
          "data:image/svg+xml;base64," +
          Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle cx="5" cy="5" r="4"/></svg>').toString("base64"),
        evidence_event_ids: ["ev_mem1"],
        primary_topic_id: null,
        topic_affinity_angle: null,
      },
    },
    {
      id: "knowledge:doc_sefa_idea",
      raw_id: "doc_sefa_idea",
      kind: "knowledge_card",
      zone: 4,
      label: "叙事伏笔拓扑构想",
      text: "基于火漆信匣与时间线交织的结构构想",
      tags: ["idea"],
      entities: ["Sefa"],
      pinned: false,
      meta: {
        doc_id: "doc_sefa_idea",
        origin: "manual_note",
        category: "idea",
        modality: "markdown",
        chunk_count: 1,
        source_uri: "",
        pinned: false,
        preview_data_url: null,
        evidence_event_ids: [],
        primary_topic_id: 2,
        topic_affinity_angle: null,
      },
    },
  ];

  const knowledgeEdges = [
    { id: "ke1", source: "knowledge:doc_mem_card", target: "event:ev_mem1", kind: "knowledge_evidence" },
    { id: "ke2", source: "knowledge:doc_mem_card", target: "entity:dx4600", kind: "knowledge_entity" },
    { id: "ke3", source: "knowledge:doc_thesis_pdf", target: "event:ev_th1", kind: "knowledge_evidence" },
    { id: "ke4", source: "knowledge:doc_thesis_pdf", target: "entity:thesis", kind: "knowledge_entity" },
    { id: "ke5", source: "knowledge:doc_fig_img", target: "event:ev_mem1", kind: "knowledge_evidence" },
    { id: "ke6", source: "knowledge:doc_sefa_idea", target: "entity:sefa", kind: "knowledge_entity" },
  ];

  return { knowledgeNodes, knowledgeEdges };
}

test("partitionKnowledgeGraph isolates Zone K and yields bit-for-bit identical (0.0000 delta) inner galaxy layout and forces", () => {
  const baseA = makeInnerFixture();
  const baseB = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();

  const part = partitionKnowledgeGraph(
    [...baseB.nodes, ...knowledgeNodes],
    [...baseB.edges, ...knowledgeEdges]
  );
  assert.equal(part.innerNodes.length, baseA.nodes.length);
  assert.equal(part.knowledgeNodes.length, knowledgeNodes.length);
  assert.equal(part.innerEdges.length, baseA.edges.length);
  assert.equal(part.knowledgeEdges.length, knowledgeEdges.length);
  assert(part.knowledgeNodes.every((n) => isKnowledgeNode(n)));
  assert(part.innerNodes.every((n) => !isKnowledgeNode(n)));
  assert(part.knowledgeEdges.every((e) => isKnowledgeEdge(e)));

  const galaxyWithoutK = seedSemanticGalaxy(baseA.nodes, baseA.edges, baseA.topicMap);
  const combinedNodes = [...baseB.nodes, ...knowledgeNodes];
  const combinedEdges = [...baseB.edges, ...knowledgeEdges];
  const galaxyWithK = seedSemanticGalaxy(combinedNodes, combinedEdges, baseB.topicMap);

  assert.equal(galaxyWithoutK.knowledgeRing, null);
  assert(galaxyWithK.knowledgeRing && galaxyWithK.knowledgeRing.count === knowledgeNodes.length);
  assert.equal(galaxyWithK.chartRadius, galaxyWithoutK.chartRadius);
  assert.equal(galaxyWithK.core.coreScale, galaxyWithoutK.core.coreScale);
  assert.equal(galaxyWithK.core.exclusionRadius, galaxyWithoutK.core.exclusionRadius);
  assert.equal(galaxyWithK.nebulae.length, galaxyWithoutK.nebulae.length);

  for (let i = 0; i < galaxyWithoutK.nebulae.length; i += 1) {
    const a = galaxyWithoutK.nebulae[i];
    const b = galaxyWithK.nebulae[i];
    assert.equal(b.key, a.key);
    assert.equal(b.x, a.x);
    assert.equal(b.y, a.y);
    assert.equal(b.rx, a.rx);
    assert.equal(b.ry, a.ry);
  }

  // Every single inner node must have 0.0000 coordinate delta!
  const mapA = new Map(baseA.nodes.map((n) => [n.id, n]));
  for (const nb of baseB.nodes) {
    const na = mapA.get(nb.id);
    assert.equal(Math.abs(nb.homeX - na.homeX), 0);
    assert.equal(Math.abs(nb.homeY - na.homeY), 0);
    assert.equal(Math.abs(nb.x - na.x), 0);
    assert.equal(Math.abs(nb.y - na.y), 0);
    assert.equal(nb.orbit, na.orbit);
    assert.equal(nb.galaxyRole, na.galaxyRole);
    assert.equal(nb.nebulaTopic, na.nebulaTopic);
  }

  // Physics forces on inner nodes must also remain bit-for-bit identical (0.0000 delta)
  applyGalaxyForces(baseA.nodes, baseA.edges, galaxyWithoutK, 0.75);
  applyGalaxyForces(combinedNodes, combinedEdges, galaxyWithK, 0.75);
  for (const nb of baseB.nodes) {
    const na = mapA.get(nb.id);
    assert.equal(Math.abs(nb.vx - na.vx), 0);
    assert.equal(Math.abs(nb.vy - na.vy), 0);
  }
  // Knowledge nodes carry chargeScale=0 so Coulomb repulsion never perturbs inner galaxy
  for (const kn of knowledgeNodes) {
    assert.equal(kn.chargeScale, 0);
    assert.equal(kn.radialStrength, 0);
    assert.equal(kn.galaxyRole, "knowledge_ring");
  }
});

test("all knowledge nodes sit cleanly outside outerGalaxyRadius on proper radial tracks with zero overlapping pairs", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const innerLayout = seedSemanticGalaxy(nodes, edges, topicMap);

  // Stress test: 36 dense knowledge nodes, including 14 targeting the SAME topic sector!
  const denseKnowledge = [];
  const denseEdges = [];
  const categories = ["thesis", "research", "engineering_pitfall", "architecture", "concept", "idea"];
  const modalities = ["markdown", "pdf", "latex", "image", "code"];
  for (let i = 0; i < 36; i += 1) {
    const isDoc = i % 2 === 1;
    const topicId = i < 14 ? 0 : i < 24 ? 1 : i < 30 ? 2 : null;
    const id = `knowledge:dense_${String(i).padStart(2, "0")}`;
    denseKnowledge.push({
      id,
      raw_id: `dense_${i}`,
      kind: isDoc ? "knowledge_doc" : "knowledge_card",
      zone: 4,
      label: `条目 ${i}`,
      meta: {
        doc_id: `dense_${i}`,
        origin: isDoc ? "imported_file" : i % 4 === 0 ? "auto_distilled" : "manual_note",
        category: categories[i % categories.length],
        modality: isDoc ? modalities[1 + (i % 4)] : "markdown",
        chunk_count: 1 + (i % 4),
        primary_topic_id: topicId,
        topic_affinity_angle: topicId === null && i % 3 === 0 ? 1.15 : null,
      },
    });
    if (i < 14) {
      denseEdges.push({ id: `kde_${i}`, source: id, target: "event:ev_mem1", kind: "knowledge_evidence" });
    }
  }

  const { positions, ringMeta } = layoutKnowledgeRing(denseKnowledge, denseEdges, innerLayout, {
    innerNodes: nodes,
  });

  assert.equal(positions.size, denseKnowledge.length);
  assert(ringMeta.innerR >= Math.floor(ringMeta.outerGalaxyRadius * 1.24));
  assert(ringMeta.outerR >= Math.floor(ringMeta.outerGalaxyRadius * 1.44));
  assert(ringMeta.midR > ringMeta.innerR && ringMeta.midR < ringMeta.outerR);

  const coords = [];
  for (const kn of denseKnowledge) {
    const pos = positions.get(kn.id);
    assert(pos, `missing position for ${kn.id}`);
    assert(Number.isFinite(pos.x) && Number.isFinite(pos.y));
    const r = Math.hypot(pos.x, pos.y);
    assert(
      r >= ringMeta.innerR && r <= ringMeta.outerR,
      `node ${kn.id} radius ${r} outside [${ringMeta.innerR}, ${ringMeta.outerR}]`
    );
    assert(r > ringMeta.outerGalaxyRadius * 1.2, `node ${kn.id} not cleanly outside outerGalaxyRadius`);
    if (kn.kind === "knowledge_card") {
      assert(r <= ringMeta.midR, `card ${kn.id} should stay on luminous inner astrolabe track`);
    } else {
      assert(r >= ringMeta.midR, `doc ${kn.id} should stay on outer archive codex track`);
    }
    coords.push({ id: kn.id, x: pos.x, y: pos.y });
  }

  // Zero overlapping pairs (strictly separated beyond 32px in world coordinates)
  let minPairDist = Infinity;
  for (let i = 0; i < coords.length; i += 1) {
    for (let j = i + 1; j < coords.length; j += 1) {
      const d = Math.hypot(coords[i].x - coords[j].x, coords[i].y - coords[j].y);
      if (d < minPairDist) minPairDist = d;
    }
  }
  assert(
    minPairDist >= 32,
    `expected zero overlapping pairs (minDist >= 32), got ${minPairDist.toFixed(2)}`
  );
});

test("topic-matched and provenance-linked knowledge nodes align angularly near their matched inner nebula sector", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();
  const combinedNodes = [...nodes, ...knowledgeNodes];
  const combinedEdges = [...edges, ...knowledgeEdges];

  const galaxy = seedSemanticGalaxy(combinedNodes, combinedEdges, topicMap);
  const nebByIndex = new Map(galaxy.nebulae.map((n) => [n.index, n]));

  // Topic 0 card (`primary_topic_id: 0`) aligns with nebula 0
  const memCard = combinedNodes.find((n) => n.id === "knowledge:doc_mem_card");
  const neb0 = nebByIndex.get(0);
  const neb0Angle = Math.atan2(neb0.y, neb0.x);
  assert(
    angularDiff(memCard.ringAngle, neb0Angle) < 0.35,
    `expected memCard near nebula 0 (${neb0Angle.toFixed(2)}), got ${memCard.ringAngle.toFixed(2)}`
  );

  // Topic 1 PDF (`primary_topic_id: 1`) aligns with nebula 1
  const thPdf = combinedNodes.find((n) => n.id === "knowledge:doc_thesis_pdf");
  const neb1 = nebByIndex.get(1);
  const neb1Angle = Math.atan2(neb1.y, neb1.x);
  assert(
    angularDiff(thPdf.ringAngle, neb1Angle) < 0.35,
    `expected thPdf near nebula 1 (${neb1Angle.toFixed(2)}), got ${thPdf.ringAngle.toFixed(2)}`
  );

  // Provenance-only figure (`primary_topic_id: null`, linked to `event:ev_mem1`) aligns near `event:ev_mem1`!
  const figImg = combinedNodes.find((n) => n.id === "knowledge:doc_fig_img");
  const evMem1 = combinedNodes.find((n) => n.id === "event:ev_mem1");
  const evAngle = Math.atan2(evMem1.y, evMem1.x);
  assert(
    angularDiff(figImg.ringAngle, evAngle) < 0.45,
    `expected figImg aligned to ev_mem1 (${evAngle.toFixed(2)}), got ${figImg.ringAngle.toFixed(2)}`
  );
});

test("ConstellationGraph showKnowledgeRing toggle, focusNodeById, and fitToView respect Zone K visibility cleanly", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();

  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    visibleKinds: new Set([
      "entity",
      "fact",
      "conversation",
      "episode",
      "notebook",
      "note",
      "event",
      "session",
      "knowledge_card",
      "knowledge_doc",
    ]),
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    selectedId: null,
    hoveredId: null,
    hoveredEdge: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    width: 1440,
    height: 900,
    autoFit: true,
    physicsPaused: false,
    reducedMotion: true,
    cam: { x: 0, y: 0, scale: 1 },
    callbacks: {},
    viewportInsets: { top: 70, right: 16, bottom: 80, left: 16 },
    _requestRender() {},
  });

  graph.setData(
    { nodes: [...nodes, ...knowledgeNodes], edges: [...edges, ...knowledgeEdges], topic_map: topicMap },
    { preservePositions: false }
  );

  assert.equal(graph.getKnowledgeCount(), knowledgeNodes.length);
  const visOn = graph.getVisibleCounts();
  assert.equal(visOn.nodes, nodes.length + knowledgeNodes.length);
  const scaleWithRingOn = graph.cam.scale;

  // Toggling OFF hides all Zone K nodes & edges cleanly and tightens camera fit to inner galaxy
  graph.setShowKnowledgeRing(false);
  const visOff = graph.getVisibleCounts();
  assert.equal(visOff.nodes, nodes.length);
  for (const kn of knowledgeNodes) {
    assert.equal(graph.isNodeVisible(graph.nodeById.get(kn.id)), false);
  }
  for (const e of graph.edges) {
    if (isKnowledgeEdge(e)) assert.equal(graph.isEdgeVisible(e), false);
  }
  graph.fitToView(false);
  assert(
    graph.cam.scale > scaleWithRingOn,
    `expected tighter inner zoom when ring OFF (${graph.cam.scale} > ${scaleWithRingOn})`
  );

  // focusNodeById auto-enables showKnowledgeRing when hidden and selects the node
  const focused = graph.focusNodeById("knowledge:doc_thesis_pdf", { fly: false });
  assert.equal(focused, true);
  assert.equal(graph.showKnowledgeRing, true);
  assert.equal(graph.selectedId, "knowledge:doc_thesis_pdf");
  assert.equal(graph.isNodeVisible(graph.nodeById.get("knowledge:doc_thesis_pdf")), true);
});

test("router.js supports #/knowledge and #/knowledge/<docId> with ?ev= preservation", () => {
  assert.deepEqual(parseHash("#/knowledge"), { view: "knowledge" });
  assert.equal(serializeRoute({ view: "knowledge" }), "#/knowledge");

  assert.deepEqual(parseHash("#/knowledge/doc_42"), { view: "knowledge", docId: "doc_42" });
  assert.equal(serializeRoute({ view: "knowledge", docId: "doc_42" }), "#/knowledge/doc_42");

  assert.deepEqual(parseHash("#/knowledge/doc%3A99?ev=ev_123"), {
    view: "knowledge",
    docId: "doc:99",
    ev: "ev_123",
  });
  assert.equal(
    serializeRoute({ view: "knowledge", docId: "doc:99", ev: "ev_123" }),
    "#/knowledge/doc%3A99?ev=ev_123"
  );

  // Existing routes stay 100% compatible
  assert.deepEqual(parseHash("#/node/knowledge%3Adoc_42"), {
    view: "graph",
    nodeId: "knowledge:doc_42",
  });
  assert.deepEqual(parseHash("#/explorer/facts/f_1"), {
    view: "explorer",
    subtab: "facts",
    factId: "f_1",
  });
});

test("sanitizePreviewDataUrl and static CSP security audit enforce ZERO unsafe HTML sinks", () => {
  const validPng = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
  const validSvg =
    "data:image/svg+xml;base64," +
    Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>').toString("base64");
  const xssSvgScript =
    "data:image/svg+xml;base64," +
    Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>').toString("base64");
  const xssSvgOnload =
    "data:image/svg+xml;base64," +
    Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>').toString("base64");

  assert.equal(sanitizePreviewDataUrl(validPng), validPng);
  assert.equal(sanitizePreviewDataUrl(validSvg), validSvg);
  assert.equal(sanitizePreviewDataUrl(xssSvgScript), null);
  assert.equal(sanitizePreviewDataUrl(xssSvgOnload), null);
  assert.equal(sanitizePreviewDataUrl("javascript:alert(1)"), null);
  assert.equal(sanitizePreviewDataUrl("https://evil.example/a.png"), null);
  assert.equal(sanitizePreviewDataUrl("data:image/png;base64," + "A".repeat(95000)), null);

  const forbiddenDomSinks =
    /\b(?:innerHTML|outerHTML|insertAdjacentHTML)\s*=|\binsertAdjacentHTML\s*\(|\bdocument\.write\s*\(|\beval\s*\(/;
  for (const file of [
    "knowledge_ring.js",
    "galaxy_layout.js",
    "constellation.js",
    "graph_hud.js",
    "router.js",
    "app.js",
    "nebula_labels.js",
    "sky_motion.js",
    "activity_window.js",
    "explorer_controls.js",
  ]) {
    const src = fs.readFileSync(path.join(UI_DIR, file), "utf8");
    assert.equal(forbiddenDomSinks.test(src), false, `Unsafe HTML/eval sink found in ${file}`);
  }

  const indexHtml = fs.readFileSync(path.join(UI_DIR, "index.html"), "utf8");
  assert.equal(/\bon[a-z]+\s*=/i.test(indexHtml), false, "Inline on*= event attribute found in index.html");
  assert.equal(
    indexHtml.includes('id="toggle-knowledge-ring"'),
    false,
    "Permanent Knowledge Star Ring must not render a #toggle-knowledge-ring button"
  );
});

test("Galaxy setData pre-settles equilibrium (alpha=0) and projects stars strictly outside-inward without mutating coords", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();

  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    visibleKinds: new Set([
      "entity",
      "fact",
      "conversation",
      "episode",
      "notebook",
      "note",
      "event",
      "session",
      "knowledge_card",
      "knowledge_doc",
    ]),
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    selectedId: null,
    hoveredId: null,
    hoveredEdge: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    width: 1440,
    height: 900,
    autoFit: true,
    physicsPaused: false,
    reducedMotion: false,
    cam: { x: 0, y: 0, scale: 1 },
    callbacks: {},
    viewportInsets: { top: 70, right: 16, bottom: 80, left: 16 },
    _requestRender() {},
  });

  graph.setData(
    { nodes: [...nodes, ...knowledgeNodes], edges: [...edges, ...knowledgeEdges], topic_map: topicMap },
    { preservePositions: false }
  );

  // Settled before first paint -> zero post-load Coulomb outward explosion
  assert.equal(graph.alpha, 0);
  assert.equal(graph.inflowActive, true);
  assert.equal(graph.showKnowledgeRing, true);

  const coreIds = graph.galaxyState.core.coreIds;
  const settledCoords = new Map();
  let checkedNonCore = 0;
  for (const n of graph.nodes) {
    settledCoords.set(n.id, { x: n.x, y: n.y });
    if (coreIds.has(n.id)) {
      assert.equal(n._inflow, null);
      continue;
    }
    assert(n._inflow, `expected outside-inward inflow on ${n.id}`);
    const rDest = Math.hypot(n.x, n.y);
    const rStart = Math.hypot(n._inflow.fromX, n._inflow.fromY);
    assert(
      rStart > rDest,
      `expected ${n.id} to spawn outside its orbit (${rStart.toFixed(1)} > ${rDest.toFixed(1)})`
    );
    checkedNonCore += 1;
  }
  assert(checkedNonCore >= 10);

  // Mid-flight paint projects inward while restoring exact settled coordinates after paint
  let observedMidFlight = false;
  graph._paintWithInflow(1000, () => {});
  graph._paintWithInflow(1320, () => {
    for (const n of graph.nodes) {
      if (coreIds.has(n.id)) continue;
      const dest = settledCoords.get(n.id);
      if (Math.hypot(n.x, n.y) > Math.hypot(dest.x, dest.y)) {
        observedMidFlight = true;
        break;
      }
    }
  });
  assert.equal(observedMidFlight, true, "expected mid-flight stars to converge from outside inward");
  for (const n of graph.nodes) {
    const dest = settledCoords.get(n.id);
    assert.equal(n.x, dest.x);
    assert.equal(n.y, dest.y);
  }

  // Once finished, inflowActive clears cleanly and bloomAlpha restores to 1
  graph._paintWithInflow(3000, () => {});
  assert.equal(graph.inflowActive, false);
  for (const n of graph.nodes) {
    assert.equal(n._inflow, null);
    assert.equal(n.bloomAlpha, 1);
    assert.equal(n._bloomScale, 1);
  }
});

test("merged Observatory outer nebula labels clear the Zone K astrolabe ring on desktop viewports", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();
  const galaxyWithK = seedSemanticGalaxy([...nodes, ...knowledgeNodes], [...edges, ...knowledgeEdges], topicMap);
  const ringOuterR = galaxyWithK.knowledgeRing.outerR;
  assert(ringOuterR > galaxyWithK.chartRadius);

  const bounds = { left: 16, top: 70, right: 1424, bottom: 820 };
  const center = { x: (bounds.left + bounds.right) / 2, y: (bounds.top + bounds.bottom) / 2 };
  const availH = bounds.bottom - bounds.top - 48;
  const scale = Math.min(availH / (2 * (ringOuterR + 64)), 1.45);
  const ringScreenR = ringOuterR * scale;

  const items = galaxyWithK.nebulae.map((neb, slot) => ({
    slot,
    neb,
    name: neb.name || `星云 ${slot + 1}`,
    count: 20 - slot,
    x: center.x + neb.x * scale,
    y: center.y + neb.y * scale,
  }));
  const measure = (text, font = 16) =>
    [...text].reduce((w, ch) => w + (ch.charCodeAt(0) < 128 ? 0.6 : 1) * font, 0);

  const placed = placeLabels(items, bounds, center, ringScreenR, measure);
  assert.equal(placed.length, items.length);
  for (const p of placed) {
    const dy = Math.abs(p.pinY - center.y);
    const ringChordHalfWidth =
      dy < ringScreenR ? Math.sqrt(Math.max(0, ringScreenR * ringScreenR - dy * dy)) : 0;
    assert(
      Math.abs(p.pinX - center.x) > ringChordHalfWidth,
      `expected outer label "${p.name}" pinX (${p.pinX.toFixed(1)}) outside Zone K ring chord (${ringChordHalfWidth.toFixed(1)})`
    );
  }
});
