import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { ConstellationGraph, extractCheckupOverlay } from "../src/hakimi_memory/inspector_ui/constellation.js";
import {
  applyGalaxyForces,
  seedSemanticGalaxy,
  synthesizeBinaryCoreTidalEdges,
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
    "constellation_core.js",
    "constellation_render.js",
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

test("Stage-1 -> Stage-2 progressive moons realigns unpinned Zone K stars onto Stage-2 ring while keeping pinned stars fixed", () => {
  const { nodes, edges, topicMap } = makeInnerFixture();
  const { knowledgeNodes, knowledgeEdges } = makeKnowledgeFixture();

  // Stage 1: core only (omit events and sessions so provenance-linked figImg has no event target yet)
  const stage1Nodes = [
    ...nodes.filter((n) => n.kind !== "event" && n.kind !== "session"),
    ...knowledgeNodes.map((n) => ({ ...n, meta: { ...n.meta } })),
  ];
  const stage1Ids = new Set(stage1Nodes.map((n) => n.id));
  const stage1Edges = [...edges, ...knowledgeEdges].filter(
    (e) => stage1Ids.has(e.source) && stage1Ids.has(e.target)
  );

  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    coreAffinityAdjacency: new Map(),
    coreIds: new Set(),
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
    { tier: "core", nodes: stage1Nodes, edges: stage1Edges, topic_map: topicMap },
    { preservePositions: false }
  );

  const stage1Fig = graph.nodeById.get("knowledge:doc_fig_img");
  const stage1Pinned = graph.nodeById.get("knowledge:doc_mem_card");
  assert(stage1Fig && stage1Pinned);
  const stage1FigPos = { x: stage1Fig.x, y: stage1Fig.y };

  // Pin doc_mem_card to a custom user coordinate before Stage 2 arrives
  stage1Pinned.pinnedPos = true;
  stage1Pinned.x = 777;
  stage1Pinned.y = -555;
  stage1Pinned.fx = 777;
  stage1Pinned.fy = -555;

  // Stage 2: full payload adds events (including event:ev_mem1) + extra facts expanding the galaxy
  const extraStage2Nodes = [];
  const extraStage2Edges = [];
  const extraTopicByNode = { ...topicMap.by_node };
  for (let i = 0; i < 40; i += 1) {
    const fid = `fact:extra_${i}`;
    extraStage2Nodes.push({
      id: fid,
      raw_id: `extra_${i}`,
      kind: "fact",
      zone: 2,
      label: `扩展事实 ${i}`,
      degree: 3,
      is_active: true,
      tags: ["memory"],
      entities: ["DX4600"],
      meta: {},
      radius: 10,
    });
    extraStage2Edges.push({ id: `ex_e_${i}`, source: fid, target: "entity:dx4600", kind: "has_entity" });
    extraTopicByNode[fid] = [i % 3];
  }
  const stage2TopicMap = { ...topicMap, by_node: extraTopicByNode };

  graph.setData(
    {
      tier: "full",
      truncated: { events: false },
      nodes: [...nodes, ...extraStage2Nodes, ...knowledgeNodes.map((n) => ({ ...n, meta: { ...n.meta } }))],
      edges: [...edges, ...extraStage2Edges, ...knowledgeEdges],
      topic_map: stage2TopicMap,
    },
    { preservePositions: true, progressiveStage: "moons" }
  );

  const stage2Fig = graph.nodeById.get("knowledge:doc_fig_img");
  const stage2Pinned = graph.nodeById.get("knowledge:doc_mem_card");
  const ringMeta = graph.galaxyState.knowledgeRing;
  assert(stage2Fig && stage2Pinned && ringMeta);

  // Unpinned Zone K star MUST move to its new Stage-2 homeX/homeY on the expanded ring (not stale Stage-1 pos)
  assert.equal(stage2Fig.x, stage2Fig.homeX);
  assert.equal(stage2Fig.y, stage2Fig.homeY);
  const figDistMoved = Math.hypot(stage2Fig.x - stage1FigPos.x, stage2Fig.y - stage1FigPos.y);
  assert(figDistMoved > 5, `expected unpinned Zone K star to move onto Stage-2 ring (delta=${figDistMoved.toFixed(2)})`);
  const figR = Math.hypot(stage2Fig.x, stage2Fig.y);
  assert(
    figR >= ringMeta.innerR - 1 && figR <= ringMeta.outerR + 1,
    `expected unpinned Zone K star radius ${figR.toFixed(1)} inside Stage-2 ring [${ringMeta.innerR}, ${ringMeta.outerR}]`
  );

  // Pinned Zone K star MUST keep its exact user-pinned coordinates
  assert.equal(stage2Pinned.pinnedPos, true);
  assert.equal(stage2Pinned.x, 777);
  assert.equal(stage2Pinned.y, -555);
  assert.equal(stage2Pinned.fx, 777);
  assert.equal(stage2Pinned.fy, -555);
});

test("sanitizePreviewDataUrl allows safe UTF-8 SVG text containing 'one = 1' while rejecting SMIL, event attrs, and nested SVG data URLs", () => {
  const b64Svg = (markup) => "data:image/svg+xml;base64," + Buffer.from(markup, "utf8").toString("base64");

  const safeTextEq = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 40"><text x="8" y="24">中文标注: one = 1, only = 2</text></svg>'
  );
  assert.equal(sanitizePreviewDataUrl(safeTextEq), safeTextEq);

  const badSet = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"><set attributeName="onmouseover" to="alert(1)"/></rect></svg>'
  );
  const badAnimate = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="href" values="javascript:alert(1)"/></svg>'
  );
  const badAnimateMotion = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><animateMotion path="M0,0 L10,10"/></svg>'
  );
  const badForeign = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject width="10" height="10"><div/></foreignObject></svg>'
  );
  const badNestedSvg = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><image href="data:image/svg+xml;base64,PHN2Zz48c2NyaXB0Lz48L3N2Zz4="/></svg>'
  );
  const badAttrAfterQuotedGt = b64Svg(
    '<svg xmlns="http://www.w3.org/2000/svg"><g data-expr="a > b" onclick="alert(1)"/></svg>'
  );

  assert.equal(sanitizePreviewDataUrl(badSet), null);
  assert.equal(sanitizePreviewDataUrl(badAnimate), null);
  assert.equal(sanitizePreviewDataUrl(badAnimateMotion), null);
  assert.equal(sanitizePreviewDataUrl(badForeign), null);
  assert.equal(sanitizePreviewDataUrl(badNestedSvg), null);
  assert.equal(sanitizePreviewDataUrl(badAttrAfterQuotedGt), null);
});

test("qq_group Stage-1 guard, superseded fact_count exclusion, core_affinity adjacency isolation, and @Hakimi Spotlight 1-hop matching", () => {
  const nodes = [
    { id: "entity:boiser", raw_id: "boiser", kind: "entity", zone: 2, label: "@BOISER", degree: 2, meta: { fact_ids: ["f_active", "f_old"] } },
    { id: "entity:hakimi", raw_id: "hakimi", kind: "entity", zone: 2, label: "@哈基米", degree: 2, meta: { fact_ids: [] } },
    { id: "fact:f_active", raw_id: "f_active", kind: "fact", zone: 2, label: "显式事实", text: "BOISER 现行规则", category: "fact", source: "events:1", is_active: true, superseded_by: null },
    { id: "fact:f_old", raw_id: "f_old", kind: "fact", zone: 2, label: "旧偏好", text: "用户偏好旧方案", category: "preference", source: "events:2", is_active: false, superseded_by: "f_active" },
    { id: "fact:f_pref_ok", raw_id: "f_pref_ok", kind: "fact", zone: 2, label: "现行偏好", text: "喜欢深蓝星空", category: "preference", source: "events:3", is_active: true, superseded_by: null },
    { id: "fact:f_qq_pref", raw_id: "f_qq_pref", kind: "fact", zone: 2, label: "群聊偏好", text: "群友偏好奶茶", category: "preference", source: "qq_group", is_active: true, superseded_by: null },
    { id: "fact:f_qq_asst", raw_id: "f_qq_asst", kind: "fact", zone: 2, label: "助手群聊复盘", text: "助手随后核查了群聊消息", category: "fact", source: "qq_group", is_active: true, superseded_by: null },
    { id: "fact:f_sup_asst", raw_id: "f_sup_asst", kind: "fact", zone: 2, label: "旧助手协作", text: "助手协助完成旧迁移", category: "fact", source: "events:4", is_active: false, superseded_by: "f_active" },
    { id: "fact:f_hakimi_hop", raw_id: "f_hakimi_hop", kind: "fact", zone: 2, label: "哈基米记忆规则", text: "星图检索联动", category: "fact", source: "events:5", is_active: true, superseded_by: null },
  ];
  const rawEdges = [
    { id: "e_ex_b", source: "fact:f_active", target: "entity:boiser", kind: "has_entity" },
    { id: "e_ex_h1", source: "fact:f_active", target: "entity:hakimi", kind: "has_entity" },
    { id: "e_ex_h2", source: "fact:f_hakimi_hop", target: "entity:hakimi", kind: "has_entity" },
  ];

  const synth = synthesizeBinaryCoreTidalEdges(nodes, rawEdges);
  const hasSynth = (src, dst) => synth.some((e) => e.source === src && e.target === dst && e.kind === "core_affinity");

  // Stage-1 qq_group facts (no event nodes loaded) MUST be guarded for both preference and ASST_COLLAB_RE
  assert.equal(hasSynth("fact:f_qq_pref", "entity:boiser"), false);
  assert.equal(hasSynth("fact:f_qq_asst", "entity:hakimi"), false);
  assert.equal(hasSynth("fact:f_pref_ok", "entity:boiser"), true);

  // Superseded facts excluded from coreNode.meta.fact_count
  const boiser = nodes.find((n) => n.id === "entity:boiser");
  const hakimi = nodes.find((n) => n.id === "entity:hakimi");
  assert.equal(boiser.meta.fact_count, 2); // f_active + f_pref_ok (excludes f_old!)
  assert.equal(boiser.meta.fact_ids.includes("f_old"), false);
  assert.equal(hakimi.meta.fact_count, 2); // f_active + f_hakimi_hop (excludes f_sup_asst!)
  assert.equal(hakimi.meta.fact_ids.includes("f_sup_asst"), false);

  // ConstellationGraph isolates core_affinity from this.adjacency and matches @Hakimi Spotlight via_entity="哈基米"
  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(),
    nodes: [],
    nodeById: new Map(),
    edges: [],
    adjacency: new Map(),
    coreAffinityAdjacency: new Map(),
    coreIds: new Set(),
    visibleKinds: new Set(["entity", "fact"]),
    showKnowledgeRing: true,
    onlyIssues: false,
    xrayMode: false,
    asOfTs: null,
    selectedId: null,
    hoveredId: null,
    hoveredEdge: null,
    pointer: { down: false, mode: null, clickedNode: null, clickedEdge: null },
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

  graph.setData(
    {
      tier: "full",
      truncated: { events: true },
      nodes: nodes.map((n) => ({ ...n, meta: { ...n.meta } })),
      edges: rawEdges.map((e) => ({ ...e })),
      topic_map: {
        version: 1,
        group_count: 2,
        by_node: {
          "fact:f_active": [0],
          "fact:f_pref_ok": [1],
          "fact:f_hakimi_hop": [0],
          "entity:boiser": [0],
          "entity:hakimi": [0],
        },
      },
    },
    { preservePositions: false }
  );

  // core_affinity stays OUT of graph.adjacency and lives in graph.coreAffinityAdjacency
  assert.equal(graph.adjacency.get("entity:boiser")?.has("fact:f_pref_ok") || false, false);
  assert.equal(graph.coreAffinityAdjacency.get("entity:boiser")?.has("fact:f_pref_ok") || false, true);

  // Pointer & hover rebinding on subsequent setData({ preservePositions: true })
  const oldNode = graph.nodeById.get("fact:f_active");
  const oldEdge = graph.edges.find((e) => e.id === "e_ex_b");
  Object.assign(graph.pointer, { down: true, mode: "node", clickedNode: oldNode });
  graph.pointer.clickedEdge = oldEdge;
  graph.hoveredEdge = oldEdge;
  graph.setData(
    {
      tier: "full",
      truncated: { events: true },
      nodes: nodes.map((n) => ({ ...n, meta: { ...n.meta } })),
      edges: rawEdges.map((e) => ({ ...e })),
      topic_map: graph.atlas.data,
    },
    { preservePositions: true }
  );
  assert.equal(graph.pointer.clickedNode, graph.nodeById.get("fact:f_active"));
  assert.notEqual(graph.pointer.clickedNode, oldNode);
  assert.equal(graph.pointer.clickedNode.fx, null);
  assert.equal(graph.pointer.clickedNode.fy, null);
  assert.notEqual(graph.pointer.clickedEdge, oldEdge);
  assert.equal(graph.pointer.clickedEdge?.id, "e_ex_b");
  assert.notEqual(graph.hoveredEdge, oldEdge);
  assert.equal(graph.hoveredEdge?.id, "e_ex_b");
  Object.assign(graph.pointer, { down: false, mode: null, clickedNode: null, clickedEdge: null });

  // relayout() preserves dataTier and dataTruncated
  graph.relayout();
  assert.equal(graph.dataTier, "full");
  assert.deepEqual(graph.dataTruncated, { events: true });

  // setAsOfTimestamp aligns newlyBorn with getNodeTemporalState(n, before).visible cutoff
  graph.reducedMotion = false;
  const fAct = graph.nodeById.get("fact:f_active");
  fAct.valid_from = 100.5;
  fAct.created_at = 100.5;
  graph.setAsOfTimestamp(100);
  assert.equal(graph.getNodeTemporalState(fAct, 100).visible, true);
  graph.setAsOfTimestamp(105);
  assert.equal(fAct._inflow, null, "already-visible fact within (before, before + 1] must not re-inflow");
  graph.setAsOfTimestamp(null);
  graph.reducedMotion = true;

  // applyCheckupOverlay uses canonical edge IDs and fits view when onlyIssues && autoFit receives issue nodes
  let fitCount = 0;
  const origFit = graph.fitToView.bind(graph);
  graph.fitToView = (anim) => {
    fitCount += 1;
    return origFit(anim);
  };
  graph.onlyIssues = true;
  graph.autoFit = true;
  graph.applyCheckupOverlay({
    checks: [
      {
        id: "duplicate_facts",
        severity: "warn",
        items: [{ duplicate_fact_id: "f_pref_ok", canonical_fact_id: "f_active", similarity: 0.94, match_type: "semantic" }],
      },
    ],
  });
  assert.equal(fitCount, 1);
  assert.ok(graph.edges.some((e) => e.id === "e:dup:f_pref_ok:f_active"));
  const covOverlay = extractCheckupOverlay({
    checks: [
      {
        id: "embedding_coverage",
        severity: "warn",
        items: [
          { layer: "notes", item_id: "note_uuid_1", node_id: "note:thesis-notes", detail: "legacy_hash" },
          { layer: "notebook", item_id: "nb_1", detail: "none" },
        ],
      },
    ],
  });
  assert.equal(covOverlay.issuesByNode.get("note:thesis-notes")?.length, 1);
  assert.equal(covOverlay.issuesByNode.get("notebook:nb_1")?.length, 1);
  graph.onlyIssues = false;
  graph.fitToView = origFit;

  // Spotlight 1-hop via_entity="哈基米" matches entity node whose display label was renamed to "@Hakimi"
  graph.setSearchOverlay(
    {
      results: [
        { layer: "facts", id: "f_active", rank: 1, score: 0.9, via_hop: 0, score_breakdown: {} },
        {
          layer: "facts",
          id: "f_hakimi_hop",
          rank: 2,
          score: 0.7,
          via_hop: 1,
          score_breakdown: { graph_paths: [{ seed_fact_id: "f_active", via_entity: "哈基米", hop_score: 0.2 }] },
        },
      ],
    },
    { fly: false }
  );
  assert.equal(graph.searchPathEdges.has("e_ex_h1"), true);
  assert.equal(graph.searchPathEdges.has("e_ex_h2"), true);

  // Cached coreIds works in TopicAtlas (galaxyState === null) under onlyIssues
  graph.setTopicView(true);
  assert.equal(graph.galaxyState, null);
  graph.setOnlyIssues(true);
  assert.equal(graph.inBaseLayer(graph.nodeById.get("entity:boiser")), false);
  assert.equal(
    graph.edges.filter((e) => e.kind === "core_affinity").every((e) => !graph.isEdgeVisible(e)),
    true
  );
  // Only the 1 X-Ray duplicate edge (f_pref_ok -> f_active) is visible; core_affinity is excluded
  assert.equal(graph.getVisibleCounts().edges, 1);
});

test("isKnowledgeEdge, partitionKnowledgeGraph, and layoutKnowledgeRing align knowledge_memory links with strong weights", () => {
  assert.equal(isKnowledgeEdge({ kind: "knowledge_evidence" }), true);
  assert.equal(isKnowledgeEdge({ kind: "knowledge_entity" }), true);
  assert.equal(isKnowledgeEdge({ kind: "knowledge_memory" }), true);
  assert.equal(isKnowledgeEdge({ kind: "has_entity" }), false);

  const baseA = makeInnerFixture();
  const baseB = makeInnerFixture();

  const portraitManual = {
    id: "knowledge:doc_portrait_manual",
    raw_id: "doc_portrait_manual",
    kind: "knowledge_doc",
    zone: 4,
    label: "哈基米立绘.png",
    meta: {
      doc_id: "doc_portrait_manual",
      origin: "imported_file",
      category: "idea",
      modality: "image",
      primary_topic_id: 2, // Sefa sector, should be overridden by manual knowledge_memory link to thesis fact
      related_memory_ids: ["fact:th1"],
    },
  };
  const crossModalImg = {
    id: "knowledge:doc_cross_modal",
    raw_id: "doc_cross_modal",
    kind: "knowledge_doc",
    zone: 4,
    label: "跨模态关联图.png",
    meta: {
      doc_id: "doc_cross_modal",
      origin: "imported_file",
      category: "research",
      modality: "image",
      primary_topic_id: null,
    },
  };
  const memEdges = [
    {
      id: "km_manual",
      source: "knowledge:doc_portrait_manual",
      target: "fact:th1",
      kind: "knowledge_memory",
      meta: { link_source: "manual", target_kind: "fact" },
    },
    {
      id: "km_cross",
      source: "knowledge:doc_cross_modal",
      target: "fact:mem1",
      kind: "knowledge_memory",
      meta: { link_source: "cross_modal", target_kind: "fact", similarity: 0.74 },
    },
  ];

  // partitionKnowledgeGraph strictly isolates knowledge_memory edges with 0.0000 inner galaxy shift
  const part = partitionKnowledgeGraph(
    [...baseB.nodes, portraitManual, crossModalImg],
    [...baseB.edges, ...memEdges]
  );
  assert.equal(part.innerEdges.length, baseA.edges.length);
  assert.equal(part.knowledgeEdges.length, 2);

  const galaxyWithout = seedSemanticGalaxy(baseA.nodes, baseA.edges, baseA.topicMap);
  const combinedNodes = [...baseB.nodes, portraitManual, crossModalImg];
  const combinedEdges = [...baseB.edges, ...memEdges];
  const galaxyWith = seedSemanticGalaxy(combinedNodes, combinedEdges, baseB.topicMap);

  const mapA = new Map(baseA.nodes.map((n) => [n.id, n]));
  for (const nb of baseB.nodes) {
    const na = mapA.get(nb.id);
    assert.equal(Math.abs(nb.homeX - na.homeX), 0);
    assert.equal(Math.abs(nb.homeY - na.homeY), 0);
  }
  assert.equal(galaxyWith.chartRadius, galaxyWithout.chartRadius);

  // Manual knowledge_memory link (weight 1.55) orbits near fact:th1 sector
  const th1 = combinedNodes.find((n) => n.id === "fact:th1");
  const th1Angle = Math.atan2(th1.y, th1.x);
  assert(
    angularDiff(portraitManual.ringAngle, th1Angle) < 0.35,
    `expected manual portrait (${portraitManual.ringAngle.toFixed(2)}) near fact:th1 (${th1Angle.toFixed(2)})`
  );

  // Cross-modal knowledge_memory link (weight 1.25) orbits near fact:mem1 sector
  const mem1 = combinedNodes.find((n) => n.id === "fact:mem1");
  const mem1Angle = Math.atan2(mem1.y, mem1.x);
  assert(
    angularDiff(crossModalImg.ringAngle, mem1Angle) < 0.35,
    `expected cross-modal image (${crossModalImg.ringAngle.toFixed(2)}) near fact:mem1 (${mem1Angle.toFixed(2)})`
  );

  // Weight comparison: manual knowledge_memory (1.55) outweighs knowledge_entity (1.0)
  const syntheticInner = [
    { id: "notebook:main", homeX: 400, homeY: 0 }, // angle 0
    { id: "entity:other", homeX: 0, homeY: 400 }, // angle pi/2
  ];
  const kNode = {
    id: "knowledge:weight_check",
    kind: "knowledge_doc",
    zone: 4,
    meta: { category: "idea", modality: "image", primary_topic_id: null },
  };
  const { positions } = layoutKnowledgeRing(
    [kNode],
    [
      {
        id: "km_w",
        source: "knowledge:weight_check",
        target: "notebook:main",
        kind: "knowledge_memory",
        meta: { link_source: "manual" },
      },
      {
        id: "ke_w",
        source: "knowledge:weight_check",
        target: "entity:other",
        kind: "knowledge_entity",
      },
    ],
    { chartRadius: 500, nebulae: [] },
    { innerNodes: syntheticInner }
  );
  const pos = positions.get("knowledge:weight_check");
  assert(pos, "missing weight_check position");
  // Expected atan2(1.0, 1.55) ~= 0.573 rad, strictly closer to 0 (notebook:main) than pi/4 (~0.785)
  assert(
    pos.angle > 0.3 && pos.angle < Math.PI / 4,
    `expected manual knowledge_memory weight (1.55) to pull angle closer to 0 than pi/4, got ${pos.angle.toFixed(3)}`
  );
});
